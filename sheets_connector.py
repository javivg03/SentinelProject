import gspread
import os
import json
import datetime
import traceback
import unicodedata
import re
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

load_dotenv()


def _normalize_text(text: str) -> str:
    """Normaliza texto eliminando acentos, caracteres especiales y convirtiendo a minúsculas."""
    if not text:
        return ""
    text = str(text).strip().lower()
    # Eliminar diacríticos (tildes)
    nfkd_form = unicodedata.normalize('NFKD', text)
    cleaned = "".join([c for c in nfkd_form if not unicodedata.combining(c)])
    # Limpiar espacios múltiples
    return re.sub(r'\s+', ' ', cleaned).strip()


class SheetsConnector:
    """
    Conector con Google Sheets para Sentinel adaptado a 'Finanzas_JVG_2026'.

    Pestañas gestionadas:
    1. '📊 Registro Mensual' (Matriz principal):
       - Columnas: Categoría (A), Concepto (B), Enero (C) ... Diciembre (N), Total Anual (O), Media/Mes (P).
       - Filas: Ingresos, Gastos Vitales, Ocio y Extras, Inversión y Ahorro, Resumen y Patrimonio.
    2. '🏦 Patrimonio y Objetivos':
       - Contiene el desglose de cubos y metas a largo plazo, enlazadas por fórmulas nativas a la Pestaña 1.
    3. 'Transacciones' (Log de auditoría - Opción B):
       - Histórico append-only con [Fecha, Concepto, Categoría, Importe, Tipo].
    4. Pestaña de Presupuesto ('🎯 Presupuesto Septiembre' o similar):
       - Objetivos de gasto mensual para alertas automáticas.
    """

    # 'drive.file' (no 'drive' completo): acceso solo a los ficheros que la
    # cuenta de servicio crea o que se le comparten explícitamente, en vez de
    # a todo el Google Drive del usuario (principio de mínimo privilegio).
    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive.file",
    ]

    MONTH_NAMES = [
        "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
        "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
    ]

    # Filas fijas del resumen en '📊 Registro Mensual' (1-indexed)
    ROW_TOTAL_INGRESOS = 8
    ROW_TOTAL_VITALES = 19
    ROW_TOTAL_OCIO = 38
    ROW_TOTAL_INVERSION = 43
    ROW_AHORRO_NETO = 50
    ROW_TASA_AHORRO = 51

    # Filas de Patrimonio en '📊 Registro Mensual' (1-indexed)
    ROW_PATRIMONIO_TR = 54
    ROW_PATRIMONIO_MSCI = 55
    ROW_PATRIMONIO_BTC = 56
    ROW_PATRIMONIO_UNICAJA = 57
    ROW_PATRIMONIO_TOTAL = 58

    # Filas de categorías por sección, para desglosar Vitales/Ocio/Inversión
    # (distinto de get_top_categories, que mezcla todas las categorías de
    # gasto juntas para un ranking global).
    SECTION_ROWS = {
        "vitales": (range(11, 19), "Gastos Vitales"),
        "ocio": (range(22, 38), "Ocio y Extras"),
        "inversion": (range(41, 43), "Inversión y Ahorro"),
    }

    def __init__(self):
        try:
            # ── 1. Autenticación dual (local vs nube) ──────────────────────
            if os.path.exists("service_account.json"):
                self.creds = Credentials.from_service_account_file(
                    "service_account.json", scopes=self.SCOPES
                )
                print("🔑 Sentinel [Sheets]: Usando service_account.json local.")
            else:
                env_creds = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
                if not env_creds:
                    raise EnvironmentError(
                        "❌ No se encontró 'service_account.json' ni "
                        "la variable 'GOOGLE_SERVICE_ACCOUNT_JSON'."
                    )
                info = json.loads(env_creds)
                self.creds = Credentials.from_service_account_info(
                    info, scopes=self.SCOPES
                )
                print("☁️ Sentinel [Sheets]: Usando credenciales de variable de entorno.")

            self.client = gspread.authorize(self.creds)

            # ── 2. Apertura del libro ─────────────────────────────────────
            spreadsheet_id = os.getenv("SPREADSHEET_ID")
            if not spreadsheet_id:
                raise ValueError("❌ La variable 'SPREADSHEET_ID' no está definida.")

            # Limpiar posibles caracteres extraños o sufijos
            spreadsheet_id = spreadsheet_id.strip()
            self.spreadsheet = self.client.open_by_key(spreadsheet_id)

            # ── 3. Localizar pestañas con búsqueda flexible ───────────────
            worksheets = self.spreadsheet.worksheets()
            ws_map = {ws.title: ws for ws in worksheets}

            # Pestaña 1: Matriz principal (busca 'Registro' o primer worksheet)
            self.matrix_sheet = None
            for title, ws in ws_map.items():
                if "registro" in title.lower():
                    self.matrix_sheet = ws
                    break
            if not self.matrix_sheet:
                # Fallback al primer worksheet
                self.matrix_sheet = worksheets[0]

            # Alias para compatibilidad con código antiguo
            self.sheet = self.matrix_sheet

            # Pestaña 2: Patrimonio
            self.patrimony_sheet = None
            for title, ws in ws_map.items():
                if "patrimonio" in title.lower():
                    self.patrimony_sheet = ws
                    break

            # Pestaña 3: Presupuesto (para alertas)
            self.budget_sheet = None
            for title, ws in ws_map.items():
                if "presupuesto" in title.lower():
                    self.budget_sheet = ws
                    break

            # Pestaña Auxiliar: Log de auditoría ('Transacciones')
            self.transactions_sheet = None
            for title, ws in ws_map.items():
                if "transacciones" in title.lower() or "movimientos" in title.lower():
                    self.transactions_sheet = ws
                    break

            if not self.transactions_sheet:
                try:
                    self.transactions_sheet = self.spreadsheet.add_worksheet(
                        title="Transacciones", rows="5000", cols="5"
                    )
                    self.transactions_sheet.append_row(
                        ["Fecha", "Concepto", "Categoría", "Importe", "Tipo"]
                    )
                    print("✨ Pestaña 'Transacciones' creada automáticamente.")
                except Exception as e:
                    print(f"⚠️ No se pudo crear pestaña 'Transacciones': {e}")

            # ── 4. Mapeo de Columnas de Mes ──────────────────────────────
            # Enero=Col 3 (C), Febrero=Col 4 (D), ..., Diciembre=Col 14 (N)
            self.month_columns = {m: m + 2 for m in range(1, 13)}

            # ── 5. Mapeo de Categorías (Columna B de Registro Mensual) ────
            self._load_category_mappings()

            # ── 6. Cargar límites de presupuesto para alertas ────────────
            self.budget_limits = self._load_budget_limits()

            # ── 7. Verificar que las filas fijas (ROW_*) siguen alineadas ──
            # con la estructura real del Sheet. No es fatal: solo avisa, para
            # que un cambio manual en el Excel no produzca ceros silenciosos.
            self._validate_matrix_layout()

            print(
                f"✅ Conexión establecida con '{self.spreadsheet.title}'. "
                f"Pestaña matriz: '{self.matrix_sheet.title}'. "
                f"Categorías indexadas: {len(self.category_map)}."
            )

        except Exception as e:
            print(f"❌ Error crítico en SheetsConnector: {e}")
            traceback.print_exc()
            raise

    # ─────────────────────────────────────────────────────────────────────────
    # INICIALIZACIÓN Y CACHÉ
    # ─────────────────────────────────────────────────────────────────────────

    def _load_category_mappings(self):
        """
        Escanea la columna B ('Concepto') de '📊 Registro Mensual' y crea
        un diccionario de mapeo a fila (1-indexed), incluyendo sinónimos comunes.
        """
        self.category_map = {}
        self.category_display_names = {}
        # Fila -> nombre canónico tal cual aparece en el Sheet. Se usa para
        # que el log de auditoría ('Transacciones') siempre escriba el mismo
        # nombre de categoría sin importar si vino de Gemini, de un alias o
        # de un botón manual con una etiqueta distinta.
        self.row_display_name = {}
        # 'Otros' existe tanto en Ingresos (fila 6) como en Ocio y Extras (fila 32).
        # Guardamos la fila de Ingresos aparte para enrutar ingresos correctamente.
        self.income_otros_row = None

        try:
            # Leemos las primeras 50 filas de la columna B (Concepto)
            col_b = self.matrix_sheet.col_values(2)

            for i, val in enumerate(col_b):
                row_idx = i + 1
                concept = str(val).strip()
                if not concept or concept.lower() == "concepto":
                    continue

                clean_key = _normalize_text(concept)
                if clean_key == "otros" and row_idx < self.ROW_TOTAL_INGRESOS:
                    self.income_otros_row = row_idx
                self.category_map[clean_key] = row_idx
                self.category_display_names[clean_key] = concept
                self.row_display_name[row_idx] = concept

            # Mapear sinónimos / alias habituales para mayor tolerancia
            synonyms = {
                "super": "supermercado",
                "mercadona": "supermercado",
                "carrefour": "supermercado",
                "lidl": "supermercado",
                "alcampo": "supermercado",
                "compra": "supermercado",
                "gasoil": "gasolina",
                "combustible": "gasolina",
                "repostaje": "gasolina",
                "farmacia": "farmacia / salud",
                "salud": "farmacia / salud",
                "medicamentos": "farmacia / salud",
                "electricidad + gas": "facturas",
                "electricidad": "facturas",
                "luz": "facturas",
                "gas": "facturas",
                "disney": "suscripciones",
                "suscripcion disney": "suscripciones",
                "netflix": "suscripciones",
                "spotify": "suscripciones",
                "suscripcion": "suscripciones",
                "suscripciones": "suscripciones",
                "bar": "tomar algo",
                "cerveza": "tomar algo",
                "cervezas": "tomar algo",
                "copas": "tomar algo",
                "alcohol": "tomar algo",
                "restaurante": "comer fuera",
                "restaurantes": "comer fuera",
                "cena": "comer fuera",
                "cenar": "comer fuera",
                "comida": "comer fuera",
                "almuerzo": "comer fuera",
                "clases": "clases particulares",
                "entrenador": "entrenador personal",
                "pt": "entrenador personal",
                "personal trainer": "entrenador personal",
                "msci world": "dca msci world (tr)",
                "msci": "dca msci world (tr)",
                "sp500": "dca msci world (tr)",
                "s&p 500": "dca msci world (tr)",
                "s&p500": "dca msci world (tr)",
                "btc": "dca btc (tr)",
                "bitcoin": "dca btc (tr)",
                "nomina": "nomina",
                "ingreso nomina": "nomina",
                "ingreso de nomina": "nomina",
                "salario": "nomina",
                "sueldo": "nomina",
                "paga": "nomina",
            }

            for alias, target in synonyms.items():
                norm_target = _normalize_text(target)
                if norm_target in self.category_map:
                    self.category_map[_normalize_text(alias)] = self.category_map[norm_target]

        except Exception as e:
            print(f"⚠️ Error cargando categorías de la matriz: {e}")

    def _load_budget_limits(self) -> dict:
        """
        Lee los límites de gasto mensual fijados en la pestaña de Presupuesto.
        Devuelve dict: {clean_category_name: limit_float}.
        """
        limits = {}
        if not self.budget_sheet:
            return limits

        try:
            all_vals = self.budget_sheet.get_all_values()
            # La tabla tiene Columna B (Concepto) y Columna C (Presupuesto)
            for row in all_vals[7:]:  # Empezar desde fila 8
                if len(row) < 3:
                    continue
                concept = row[1].strip()
                budget_val = row[2].strip()
                if not concept or not budget_val:
                    continue

                clean_concept = _normalize_text(concept)
                amt = self._clean_value(budget_val)
                if amt > 0:
                    limits[clean_concept] = amt

        except Exception as e:
            print(f"⚠️ Error cargando límites de presupuesto: {e}")

        return limits

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS PRIVADOS
    # ─────────────────────────────────────────────────────────────────────────

    def _clean_value(self, val) -> float:
        """Normaliza cualquier celda a float positivo operable."""
        if val is None:
            return 0.0
        if isinstance(val, (int, float)):
            return float(val)
        try:
            s = str(val).replace("€", "").replace("%", "").replace(" ", "").strip()
            if not s or s.lower() in ("none", "#error!", "#ref!", "#value!", "—", "-"):
                return 0.0
            if "," in s and "." in s:
                s = s.replace(".", "").replace(",", ".")
            elif "," in s:
                s = s.replace(",", ".")
            return float(s)
        except (ValueError, TypeError):
            return 0.0

    def _parse_month(self, fecha_str: str = None) -> int:
        """
        Extrae un mes válido (1-12) de una fecha 'YYYY-MM' o 'YYYY-MM-DD'.
        Si la fecha es inválida, no es parseable o el mes está fuera de
        rango (ej. Gemini alucina un "13"), cae de forma explícita al mes
        actual en vez de a una columna fija arbitraria, y deja aviso en logs
        para que el desvío sea visible en vez de silencioso.
        """
        if fecha_str:
            try:
                parts = str(fecha_str).split("-")
                if len(parts) >= 2:
                    month = int(parts[1])
                    if 1 <= month <= 12:
                        return month
                    print(
                        f"⚠️ Mes fuera de rango en fecha '{fecha_str}' ({month}); "
                        "usando el mes actual."
                    )
            except (IndexError, ValueError):
                print(f"⚠️ No se pudo interpretar la fecha '{fecha_str}'; usando el mes actual.")
        return datetime.datetime.now().month

    def _get_month_col(self, fecha_str: str = None) -> int:
        """Devuelve el número de columna (1-indexed) correspondiente al mes."""
        month = self._parse_month(fecha_str)
        return self.month_columns.get(month, month + 2)

    def _get_month_idx(self, fecha_str: str = None) -> int:
        """Devuelve el número del mes (1 a 12)."""
        return self._parse_month(fecha_str)

    def _today(self) -> str:
        """Devuelve la fecha actual en formato YYYY-MM-DD."""
        return datetime.datetime.now().strftime("%Y-%m-%d")

    def _find_row_for_category(self, category: str, tipo: str = None) -> int:
        """Busca el número de fila para una categoría con búsqueda difusa."""
        clean = _normalize_text(category)
        is_income = bool(tipo and str(tipo).strip().upper() == "INGRESO") or clean == "otros ingresos"
        if is_income and clean in ("otros", "otros ingresos") and getattr(self, "income_otros_row", None):
            return self.income_otros_row

        if clean in self.category_map:
            return self.category_map[clean]

        # Búsqueda por contención
        for key, row in self.category_map.items():
            if key in clean or clean in key:
                return row

        # Si no se encuentra, buscar fila 'Otros'
        return self.category_map.get("otros", 31)

    def _canonical_category_name(self, category: str) -> str:
        """
        Devuelve el nombre de categoría EXACTO tal como aparece en el Sheet,
        resolviendo alias y coincidencias difusas (ej. "Farmacia" -> "Farmacia
        / Salud", "Suscripción Disney" -> "Suscripciones"). Se usa para que
        la matriz y el log de auditoría 'Transacciones' registren siempre el
        mismo nombre, sin importar si la categoría vino de Gemini, de un
        alias o de un botón manual con una etiqueta distinta.
        """
        row = self._find_row_for_category(category)
        return self.row_display_name.get(row, category)

    def _validate_matrix_layout(self) -> None:
        """
        Comprueba que las filas fijas (ROW_*) siguen apuntando a las
        etiquetas esperadas en '📊 Registro Mensual'. Si alguien inserta o
        borra una fila a mano en el Excel, estas constantes quedarían
        desalineadas y el bot leería/escribiría silenciosamente en la celda
        equivocada. Esto no es fatal (no interrumpe el arranque): solo deja
        un aviso claro en los logs para que el desglose se note de inmediato
        en vez de manifestarse como un "0,00€" inexplicable.
        """
        expected_keywords = {
            self.ROW_TOTAL_INGRESOS: "ingreso",
            self.ROW_TOTAL_VITALES: "vital",
            self.ROW_TOTAL_OCIO: "ocio",
            self.ROW_TOTAL_INVERSION: "inversion",
            self.ROW_AHORRO_NETO: "ahorro",
            self.ROW_TASA_AHORRO: "tasa",
            self.ROW_PATRIMONIO_TOTAL: "patrimonio",
        }
        try:
            col_a = self.matrix_sheet.col_values(1)
            col_b = self.matrix_sheet.col_values(2)
            for row_idx, keyword in expected_keywords.items():
                idx = row_idx - 1
                label = " ".join(
                    [
                        col_a[idx] if idx < len(col_a) else "",
                        col_b[idx] if idx < len(col_b) else "",
                    ]
                )
                if keyword not in _normalize_text(label):
                    print(
                        f"⚠️ ALERTA DE INTEGRIDAD: la fila {row_idx} de "
                        f"'{self.matrix_sheet.title}' no contiene '{keyword}' "
                        f"(contenido leído: '{label.strip() or 'vacío'}'). "
                        "La estructura del Sheet pudo cambiar — revisa las "
                        "constantes ROW_* en sheets_connector.py."
                    )
        except Exception as e:
            print(f"⚠️ No se pudo validar la estructura de la matriz: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # ESCRITURA — log_expense y batch_log_expenses (OPCIÓN B)
    # ─────────────────────────────────────────────────────────────────────────

    def log_expense(
        self, concept: str, category: str, amount, fecha: str = None, tipo: str = None
    ) -> dict:
        """
        Registra una transacción siguiendo la Arquitectura Opción B:
        1. Acumula el importe en la matriz '📊 Registro Mensual' en la celda (categoría, mes).
        2. Añade fila en la pestaña auxiliar 'Transacciones' (log de auditoría).
        3. Evalúa si se supera el presupuesto asignado para alertar al usuario.

        Returns:
            dict con {
                "success": bool,
                "category": str,
                "amount": float,
                "new_total": float,
                "month_name": str,
                "budget_alert": str | None
            }
        """
        try:
            amount_to_add = abs(self._clean_value(amount))
            month_idx = self._get_month_idx(fecha)
            month_col = self._get_month_col(fecha)
            month_name = self.MONTH_NAMES[month_idx - 1]
            timestamp = fecha if fecha else self._today()

            target_row = self._find_row_for_category(category, tipo=tipo)
            # Nombre canónico exacto del Sheet (evita que "Farmacia" y
            # "Farmacia / Salud", o "Suscripción Disney" y "Suscripciones",
            # convivan como etiquetas distintas en el log de auditoría).
            canonical_cat = self.row_display_name.get(target_row, category)
            clean_cat = _normalize_text(canonical_cat)

            # Determinar tipo
            if not tipo:
                if clean_cat in ("nomina", "regalos/extras", "otros ingresos") or (
                    getattr(self, "income_otros_row", None) and target_row == self.income_otros_row
                ):
                    tipo = "INGRESO"
                elif "dca" in clean_cat or "inversion" in clean_cat:
                    tipo = "AHORRO"
                else:
                    tipo = "GASTO"

            # 1. Leer valor actual de la celda de la matriz y acumular
            current_cell_val = self._clean_value(self.matrix_sheet.cell(target_row, month_col).value)
            new_total = round(current_cell_val + amount_to_add, 2)
            self.matrix_sheet.update_cell(target_row, month_col, new_total)

            # 2. Append en pestaña 'Transacciones' (Auditoría)
            if self.transactions_sheet:
                try:
                    self.transactions_sheet.append_row(
                        [timestamp, concept, canonical_cat, amount_to_add, tipo]
                    )
                except Exception as e_log:
                    print(f"⚠️ Error añadiendo fila a Transacciones: {e_log}")

            # 3. Comprobar alerta de presupuesto
            budget_alert = None
            budget_limit = self.budget_limits.get(clean_cat)
            if budget_limit and new_total > budget_limit:
                budget_alert = (
                    f"⚠️ <b>Atención: Presupuesto excedido en {canonical_cat}</b>\n"
                    f"Llevas <b>{new_total:.2f}€</b> gastados de <b>{budget_limit:.2f}€</b> presupuestados "
                    f"({(new_total / budget_limit) * 100:.0f}%)."
                )

            print(f"💰 Registro exitoso: {canonical_cat} ({month_name}) | {current_cell_val}€ → {new_total}€")
            return {
                "success": True,
                "category": canonical_cat,
                "amount": amount_to_add,
                "new_total": new_total,
                "month_name": month_name,
                "budget_alert": budget_alert,
            }

        except Exception as e:
            print(f"❌ Error al registrar gasto en Sheets: {e}")
            traceback.print_exc()
            return {"success": False, "error": str(e)}

    def batch_log_expenses(self, parsed_items: list) -> int:
        """
        Registra un lote masivo de movimientos (extractos bancarios):
        1. Vuelca todas las filas en 'Transacciones'.
        2. Agrupa por (mes, categoría) y actualiza las celdas en la matriz.
        """
        if not parsed_items:
            return 0

        try:
            rows_to_append = []
            aggregated = {}  # (target_row, month_col) -> float

            for item in parsed_items:
                f = item.get("fecha") or self._today()
                cat = item.get("categoria", "Otros")
                c = item.get("concepto", "Sin concepto")
                amt = abs(self._clean_value(item.get("importe", 0)))
                tipo = item.get("tipo", "GASTO")

                target_row = self._find_row_for_category(cat, tipo=tipo)
                canonical_cat = self.row_display_name.get(target_row, cat)
                rows_to_append.append([f, c, canonical_cat, amt, tipo])

                month_col = self._get_month_col(f)
                key = (target_row, month_col)
                aggregated[key] = aggregated.get(key, 0.0) + amt

            # Volcar a Transacciones
            if self.transactions_sheet and rows_to_append:
                self.transactions_sheet.append_rows(rows_to_append)

            # Actualizar celdas en la matriz
            cells_to_update = []
            for (target_row, month_col), amt_to_add in aggregated.items():
                current_val = self._clean_value(self.matrix_sheet.cell(target_row, month_col).value)
                new_total = round(current_val + amt_to_add, 2)
                cells_to_update.append(
                    gspread.Cell(row=target_row, col=month_col, value=new_total)
                )

            if cells_to_update:
                self.matrix_sheet.update_cells(cells_to_update)

            return len(parsed_items)

        except Exception as e:
            print(f"❌ Error en batch_log_expenses: {e}")
            return 0

    # ─────────────────────────────────────────────────────────────────────────
    # LECTURA DETERMINISTA — Consultas Financieras sin Alucinaciones
    # ─────────────────────────────────────────────────────────────────────────

    def get_category_spending(self, category: str, month: int = None) -> dict:
        """
        Consulta determinista: devuelve el total gastado en una categoría exacta
        para el mes indicado (por defecto el mes actual) y su presupuesto si existe.
        """
        try:
            month = month or datetime.datetime.now().month
            month_col = self.month_columns.get(month, month + 2)
            month_name = self.MONTH_NAMES[month - 1]

            target_row = self._find_row_for_category(category)
            clean_cat = _normalize_text(category)

            val_raw = self.matrix_sheet.cell(target_row, month_col).value
            spent = self._clean_value(val_raw)
            budget = self.budget_limits.get(clean_cat)

            display_name = self.category_display_names.get(clean_cat, category)

            return {
                "category": display_name,
                "month": month,
                "month_name": month_name,
                "spent": spent,
                "budget": budget,
            }
        except Exception as e:
            print(f"❌ Error en get_category_spending: {e}")
            return {"error": str(e)}

    def get_income_breakdown(self, month: int = None) -> dict:
        """
        Consulta determinista: devuelve el desglose de ingresos (Nómina, Otros, Regalos/Extras, Total)
        para el mes indicado.
        """
        try:
            month = month or datetime.datetime.now().month
            month_col = self.month_columns.get(month, month + 2)
            month_name = self.MONTH_NAMES[month - 1]

            col_data = self.matrix_sheet.col_values(month_col)

            def val_at(r):
                idx = r - 1
                return self._clean_value(col_data[idx]) if idx < len(col_data) else 0.0

            nomina = val_at(5)
            otros = val_at(6)
            regalos = val_at(7)
            total = val_at(8)

            if total == 0.0 and (nomina > 0 or otros > 0 or regalos > 0):
                total = round(nomina + otros + regalos, 2)

            return {
                "month": month,
                "month_name": month_name,
                "nomina": nomina,
                "otros": otros,
                "regalos_extras": regalos,
                "total_ingresos": total,
            }
        except Exception as e:
            print(f"❌ Error en get_income_breakdown: {e}")
            return {"error": str(e)}

    def get_monthly_summary(self, month: int = None) -> dict:
        """
        Consulta determinista: lee las filas de resumen calculadas por fórmulas
        en '📊 Registro Mensual' para el mes solicitado.
        """
        try:
            month = month or datetime.datetime.now().month
            month_col = self.month_columns.get(month, month + 2)
            month_name = self.MONTH_NAMES[month - 1]

            # Leer celdas calculadas por fórmulas nativas
            col_data = self.matrix_sheet.col_values(month_col)

            def safe_get(row_idx):
                idx = row_idx - 1
                return self._clean_value(col_data[idx]) if idx < len(col_data) else 0.0

            total_ingresos = safe_get(self.ROW_TOTAL_INGRESOS)
            total_vitales = safe_get(self.ROW_TOTAL_VITALES)
            total_ocio = safe_get(self.ROW_TOTAL_OCIO)
            total_inversion = safe_get(self.ROW_TOTAL_INVERSION)
            ahorro_neto = safe_get(self.ROW_AHORRO_NETO)
            # La celda ya viene formateada como porcentaje por Sheets (ej. "29,3%"
            # -> _clean_value la deja en 29.3), así que NO hay que volver a
            # multiplicar por 100 — eso duplicaba la escala y daba tasas
            # absurdas como "2930%".
            tasa_ahorro = safe_get(self.ROW_TASA_AHORRO)

            # Si tasa de ahorro es 0 y hay ingresos, calcularla directamente
            if tasa_ahorro == 0.0 and total_ingresos > 0:
                tasa_ahorro = round((ahorro_neto / total_ingresos) * 100, 1)

            return {
                "month": month,
                "month_name": month_name,
                "total_ingresos": total_ingresos,
                "total_gastos_vitales": total_vitales,
                "total_gastos_ocio": total_ocio,
                "total_gastos": round(total_vitales + total_ocio, 2),
                "total_inversion": total_inversion,
                "ahorro_neto": ahorro_neto,
                "tasa_ahorro": round(tasa_ahorro, 1),
            }
        except Exception as e:
            print(f"❌ Error en get_monthly_summary: {e}")
            return {"error": str(e)}

    def get_patrimony(self) -> dict:
        """
        Consulta determinista: lee las filas 54-58 de '📊 Registro Mensual'
        buscando el mes más reciente con datos reales de patrimonio.
        Optimizado: lee la fila 58 de totales en 1 sola llamada para identificar el mes.
        """
        try:
            row_total = self.matrix_sheet.row_values(self.ROW_PATRIMONIO_TOTAL)

            # Buscar desde diciembre hacia enero el mes con patrimonio > 0
            for m in range(12, 0, -1):
                col_idx = self.month_columns.get(m)  # m + 2
                val_total = (
                    self._clean_value(row_total[col_idx - 1])
                    if col_idx - 1 < len(row_total)
                    else 0.0
                )
                if val_total > 0:
                    col_data = self.matrix_sheet.col_values(col_idx)

                    def val_at(r):
                        idx = r - 1
                        return self._clean_value(col_data[idx]) if idx < len(col_data) else 0.0

                    return {
                        "month_name": self.MONTH_NAMES[m - 1],
                        "cuenta_tr_remunerada": val_at(self.ROW_PATRIMONIO_TR),
                        "fondo_msci_world": val_at(self.ROW_PATRIMONIO_MSCI),
                        "bitcoin": val_at(self.ROW_PATRIMONIO_BTC),
                        "cuenta_unicaja": val_at(self.ROW_PATRIMONIO_UNICAJA),
                        "patrimonio_total": val_total,
                    }

            return {
                "month_name": "Actual",
                "cuenta_tr_remunerada": 0.0,
                "fondo_msci_world": 0.0,
                "bitcoin": 0.0,
                "cuenta_unicaja": 0.0,
                "patrimonio_total": 0.0,
            }
        except Exception as e:
            print(f"❌ Error en get_patrimony: {e}")
            return {"error": str(e)}

    def get_recent_transactions(self, limit: int = 5) -> list | None:
        """Devuelve las últimas N transacciones del log de auditoría (None si falla la lectura)."""
        if not self.transactions_sheet:
            return []
        try:
            all_rows = self.transactions_sheet.get_all_values()
            data_rows = all_rows[1:] if len(all_rows) > 1 else []
            last_n = data_rows[-limit:] if len(data_rows) >= limit else data_rows
            last_n.reverse()
            return [
                {
                    "fecha": r[0] if len(r) > 0 else "",
                    "concepto": r[1] if len(r) > 1 else "",
                    "categoria": r[2] if len(r) > 2 else "",
                    "importe": self._clean_value(r[3]) if len(r) > 3 else 0.0,
                    "tipo": r[4] if len(r) > 4 else "GASTO",
                }
                for r in last_n
            ]
        except Exception as e:
            print(f"❌ Error en get_recent_transactions: {e}")
            return None

    def search_transactions(self, keyword: str, limit: int = 5) -> list | None:
        """
        Busca en el log de auditoría 'Transacciones' los movimientos cuyo
        concepto contenga 'keyword' (sin acentos ni mayúsculas). Devuelve los
        más recientes primero. None si falla la lectura, [] si no hay
        coincidencias.
        """
        if not self.transactions_sheet:
            return []
        try:
            clean_keyword = _normalize_text(keyword)
            if not clean_keyword:
                return []

            all_rows = self.transactions_sheet.get_all_values()
            data_rows = all_rows[1:] if len(all_rows) > 1 else []

            matches = []
            for r in data_rows:
                concepto = r[1] if len(r) > 1 else ""
                if clean_keyword in _normalize_text(concepto):
                    matches.append(
                        {
                            "fecha": r[0] if len(r) > 0 else "",
                            "concepto": concepto,
                            "categoria": r[2] if len(r) > 2 else "",
                            "importe": self._clean_value(r[3]) if len(r) > 3 else 0.0,
                            "tipo": r[4] if len(r) > 4 else "GASTO",
                        }
                    )

            matches.reverse()  # 'Transacciones' es append-only: el final es lo más reciente
            return matches[:limit]
        except Exception as e:
            print(f"❌ Error en search_transactions: {e}")
            return None

    def get_top_categories(self, month: int = None, limit: int = 5) -> list | None:
        """Devuelve las categorías con mayor gasto en el mes indicado (None si falla la lectura)."""
        try:
            month = month or datetime.datetime.now().month
            month_col = self.month_columns.get(month, month + 2)
            col_b = self.matrix_sheet.col_values(2)
            col_data = self.matrix_sheet.col_values(month_col)

            gastos = []
            # Categorías de gasto: Vitales y Ocio (definidas dinámicamente en SECTION_ROWS)
            expense_rows = list(self.SECTION_ROWS["vitales"][0]) + list(self.SECTION_ROWS["ocio"][0])
            for r in expense_rows:
                idx = r - 1
                cat = col_b[idx] if idx < len(col_b) else ""
                val = self._clean_value(col_data[idx]) if idx < len(col_data) else 0.0
                if cat and val > 0:
                    gastos.append({"categoria": cat, "total": val})

            gastos.sort(key=lambda x: x["total"], reverse=True)
            return gastos[:limit]
        except Exception as e:
            print(f"❌ Error en get_top_categories: {e}")
            return None

    def get_section_breakdown(self, section: str, month: int = None) -> dict:
        """
        Desglose por categoría de una sección completa (Vitales/Ocio/
        Inversión) para el mes indicado — ej. "desglosa los gastos
        vitales". Devuelve TODAS las categorías de la sección (incluidas
        las de 0€), ordenadas de mayor a menor gasto.
        """
        try:
            section = (section or "").strip().lower()
            if section not in self.SECTION_ROWS:
                return {"error": f"Sección desconocida: '{section}'"}

            rows, section_name = self.SECTION_ROWS[section]
            month = month or datetime.datetime.now().month
            month_col = self.month_columns.get(month, month + 2)
            month_name = self.MONTH_NAMES[month - 1]

            col_b = self.matrix_sheet.col_values(2)
            col_data = self.matrix_sheet.col_values(month_col)

            items = []
            total = 0.0
            for r in rows:
                idx = r - 1
                cat = col_b[idx] if idx < len(col_b) else ""
                val = self._clean_value(col_data[idx]) if idx < len(col_data) else 0.0
                if cat:
                    items.append({"categoria": cat.strip(), "total": val})
                    total += val

            items.sort(key=lambda x: x["total"], reverse=True)
            return {
                "month": month,
                "month_name": month_name,
                "section_name": section_name,
                "items": items,
                "total": round(total, 2),
            }
        except Exception as e:
            print(f"❌ Error en get_section_breakdown: {e}")
            return {"error": str(e)}

    def get_expenses_breakdown(self, month: int = None) -> dict:
        """
        Desglose completo de gastos (Vitales + Ocio) para el mes indicado.
        Devuelve las categorías de cada sección, subtotales y total general de gastos.
        """
        try:
            month = month or datetime.datetime.now().month
            month_col = self.month_columns.get(month, month + 2)
            month_name = self.MONTH_NAMES[month - 1]

            col_b = self.matrix_sheet.col_values(2)
            col_data = self.matrix_sheet.col_values(month_col)

            def _get_items(rows):
                items = []
                subtotal = 0.0
                for r in rows:
                    idx = r - 1
                    cat = col_b[idx] if idx < len(col_b) else ""
                    val = self._clean_value(col_data[idx]) if idx < len(col_data) else 0.0
                    if cat:
                        items.append({"categoria": cat.strip(), "total": val})
                        subtotal += val
                items.sort(key=lambda x: x["total"], reverse=True)
                return items, round(subtotal, 2)

            vit_rows, vit_name = self.SECTION_ROWS["vitales"]
            ocio_rows, ocio_name = self.SECTION_ROWS["ocio"]

            vit_items, vit_total = _get_items(vit_rows)
            ocio_items, ocio_total = _get_items(ocio_rows)

            return {
                "month": month,
                "month_name": month_name,
                "vitales": {
                    "section_name": vit_name,
                    "items": vit_items,
                    "total": vit_total,
                },
                "ocio": {
                    "section_name": ocio_name,
                    "items": ocio_items,
                    "total": ocio_total,
                },
                "total_gastos": round(vit_total + ocio_total, 2),
            }
        except Exception as e:
            print(f"❌ Error en get_expenses_breakdown: {e}")
            return {"error": str(e)}

    def get_yearly_average(self, upto_month: int = None) -> dict:
        """
        Promedio mensual de ingresos y gastos desde enero hasta el mes
        indicado (por defecto el actual), usando SOLO los meses que ya
        tienen ingresos registrados — así un mes futuro vacío (ej. octubre
        sin datos aún) no diluye la media con ceros.
        """
        try:
            upto_month = upto_month or datetime.datetime.now().month
            row_ingresos = self.matrix_sheet.row_values(self.ROW_TOTAL_INGRESOS)
            row_vitales = self.matrix_sheet.row_values(self.ROW_TOTAL_VITALES)
            row_ocio = self.matrix_sheet.row_values(self.ROW_TOTAL_OCIO)

            def val_at(row_values, col_idx):
                return self._clean_value(row_values[col_idx - 1]) if col_idx - 1 < len(row_values) else 0.0

            meses_con_datos = 0
            total_ingresos = 0.0
            total_gastos = 0.0

            for m in range(1, upto_month + 1):
                col_idx = self.month_columns.get(m, m + 2)
                ingreso_m = val_at(row_ingresos, col_idx)
                if ingreso_m <= 0:
                    continue  # mes sin datos reales todavía

                meses_con_datos += 1
                total_ingresos += ingreso_m
                total_gastos += val_at(row_vitales, col_idx) + val_at(row_ocio, col_idx)

            if meses_con_datos == 0:
                return {"meses_computados": 0, "media_ingresos": 0.0, "media_gastos": 0.0, "media_ahorro": 0.0}

            media_ingresos = round(total_ingresos / meses_con_datos, 2)
            media_gastos = round(total_gastos / meses_con_datos, 2)
            return {
                "meses_computados": meses_con_datos,
                "media_ingresos": media_ingresos,
                "media_gastos": media_gastos,
                "media_ahorro": round(media_ingresos - media_gastos, 2),
            }
        except Exception as e:
            print(f"❌ Error en get_yearly_average: {e}")
            return {"error": str(e)}

    def get_category_yearly_average(self, category: str, upto_month: int = None) -> dict:
        """
        Promedio mensual y total acumulado anual de una categoría concreta
        desde enero hasta upto_month (por defecto el mes actual), usando los
        meses que ya tienen actividad (ingresos o gastos > 0) para no diluir
        la media con meses futuros vacíos.
        """
        try:
            upto_month = upto_month or datetime.datetime.now().month
            target_row = self._find_row_for_category(category)
            display_name = self.row_display_name.get(target_row, category)

            row_cat = self.matrix_sheet.row_values(target_row)
            row_ingresos = self.matrix_sheet.row_values(self.ROW_TOTAL_INGRESOS)
            row_vitales = self.matrix_sheet.row_values(self.ROW_TOTAL_VITALES)
            row_ocio = self.matrix_sheet.row_values(self.ROW_TOTAL_OCIO)

            def val_at(row_values, col_idx):
                return self._clean_value(row_values[col_idx - 1]) if col_idx - 1 < len(row_values) else 0.0

            meses_activos = 0
            meses_con_movimiento = 0
            total_anual = 0.0

            for m in range(1, upto_month + 1):
                col_idx = self.month_columns.get(m, m + 2)
                val_m = val_at(row_cat, col_idx)
                is_active = (
                    val_at(row_ingresos, col_idx) > 0
                    or val_at(row_vitales, col_idx) > 0
                    or val_at(row_ocio, col_idx) > 0
                    or val_m > 0
                )
                if not is_active:
                    continue

                meses_activos += 1
                total_anual += val_m
                if val_m > 0:
                    meses_con_movimiento += 1

            total_anual = round(total_anual, 2)
            media_mensual = round(total_anual / meses_activos, 2) if meses_activos > 0 else 0.0
            media_mov = round(total_anual / meses_con_movimiento, 2) if meses_con_movimiento > 0 else 0.0

            return {
                "category": display_name,
                "total_anual": total_anual,
                "media_mensual": media_mensual,
                "meses_computados": meses_activos,
                "meses_con_movimiento": meses_con_movimiento,
                "media_meses_con_movimiento": media_mov,
            }
        except Exception as e:
            print(f"❌ Error en get_category_yearly_average: {e}")
            return {"error": str(e)}

    def get_monthly_notes(self, month: int = None) -> dict:
        """
        Consulta las notas del mes (filas 61 a 72, columna B).
        """
        try:
            month = month or datetime.datetime.now().month
            row_idx = 60 + month  # Enero (1) -> 61, ..., Septiembre (9) -> 69
            month_name = self.MONTH_NAMES[month - 1]

            val = self.matrix_sheet.cell(row_idx, 2).value
            return {
                "month": month,
                "month_name": month_name,
                "notes": str(val or "").strip(),
            }
        except Exception as e:
            print(f"❌ Error en get_monthly_notes: {e}")
            return {"error": str(e)}

    def append_monthly_note(self, note_text: str, month: int = None) -> dict:
        """
        Añade una nota al final de la celda de notas del mes (filas 61 a 72, columna B).
        """
        try:
            month = month or datetime.datetime.now().month
            row_idx = 60 + month
            month_name = self.MONTH_NAMES[month - 1]

            current = str(self.matrix_sheet.cell(row_idx, 2).value or "").strip()
            if current.lower() == "none":
                current = ""
            clean_note = note_text.strip()
            if not clean_note:
                return {"success": False, "error": "El texto de la nota está vacío."}

            if current:
                new_val = f"{current} | {clean_note}"
            else:
                new_val = clean_note

            self.matrix_sheet.update_cell(row_idx, 2, new_val)
            print(f"📝 Nota añadida a {month_name}: {clean_note}")
            return {
                "success": True,
                "month": month,
                "month_name": month_name,
                "notes": new_val,
                "added": clean_note,
            }
        except Exception as e:
            print(f"❌ Error en append_monthly_note: {e}")
            return {"success": False, "error": str(e)}

    def delete_monthly_note(self, keyword: str, month: int = None) -> dict:
        """
        Elimina la(s) nota(s) del mes cuyo texto contenga 'keyword' (sin
        acentos ni mayúsculas). Si varias notas coinciden, se eliminan todas
        y se informa cuáles, para que el usuario pueda revisarlo — nunca se
        adivina "cuál" en silencio.
        """
        try:
            month = month or datetime.datetime.now().month
            row_idx = 60 + month
            month_name = self.MONTH_NAMES[month - 1]

            clean_keyword = _normalize_text(keyword)
            if not clean_keyword:
                return {"success": False, "error": "No especificaste qué nota borrar."}

            current = str(self.matrix_sheet.cell(row_idx, 2).value or "").strip()
            if current.lower() == "none":
                current = ""
            if not current:
                return {"success": False, "error": f"No hay notas registradas en {month_name}."}

            bullets = [b.strip() for b in current.split(" | ") if b.strip()]
            removed = [b for b in bullets if clean_keyword in _normalize_text(b)]
            remaining = [b for b in bullets if clean_keyword not in _normalize_text(b)]

            if not removed:
                return {
                    "success": False,
                    "error": f"No encontré ninguna nota que contenga '{keyword}' en {month_name}.",
                }

            new_val = " | ".join(remaining)
            self.matrix_sheet.update_cell(row_idx, 2, new_val)
            print(f"🗑️ Nota(s) eliminada(s) de {month_name}: {removed}")
            return {
                "success": True,
                "month": month,
                "month_name": month_name,
                "removed": removed,
                "notes": new_val,
            }
        except Exception as e:
            print(f"❌ Error en delete_monthly_note: {e}")
            return {"success": False, "error": str(e)}

    # ─────────────────────────────────────────────────────────────────────────
    # COMPATIBILIDAD CON CÓDIGO ANTERIOR
    # ─────────────────────────────────────────────────────────────────────────

    def get_full_budget_data(self) -> dict:
        """Devuelve un dict simplificado para debug o compatibilidad previa."""
        m = datetime.datetime.now().month
        return {
            "resumen_mes_actual": self.get_monthly_summary(m),
            "patrimonio": self.get_patrimony(),
            "top_gastos": self.get_top_categories(m),
        }