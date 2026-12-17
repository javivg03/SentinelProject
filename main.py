import asyncio
import hashlib
import hmac
import os
import sys
import logging
import datetime
import re
import threading
import uuid
import tempfile

# Fijar UTF-8 en la consola de Windows para evitar crasheos con emojis en los logs
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
    PicklePersistence,
)
from telegram.constants import ParseMode
from dotenv import load_dotenv

from sanitizer import DataSanitizer
from brain import SentinelBrain
from sheets_connector import SheetsConnector
from document_parser import parse_document

# ─────────────────────────────────────────────────────────────────────────────
# 1. CONFIGURACIÓN INICIAL
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
load_dotenv()

TOKEN = os.getenv("TELEGRAM_TOKEN")
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL")
ALLOWED_CHAT_ID = os.getenv("ALLOWED_CHAT_ID")

if not ALLOWED_CHAT_ID:
    logger.warning(
        "⚠️ ALLOWED_CHAT_ID no está configurado. Sentinel rechazará TODOS los "
        "mensajes hasta que definas tu chat_id en las variables de entorno "
        "(privacidad/zero-trust: el bot es personal, no debe responder a nadie más)."
    )

class _LazySheets:
    """Inicializa SheetsConnector bajo demanda para no bloquear el arranque HTTP."""

    def __init__(self, factory):
        self._factory = factory
        self._instance = None
        self._lock = threading.Lock()

    def _get(self):
        if self._instance is None:
            with self._lock:
                if self._instance is None:
                    self._instance = self._factory()
        return self._instance

    def __getattr__(self, name):
        return getattr(self._get(), name)


# Módulos compartidos — instanciados una sola vez al arrancar
sanitizer = DataSanitizer()
brain = SentinelBrain()
sheets = _LazySheets(SheetsConnector)

# Lock para serializar escrituras en Google Sheets y evitar condiciones de
# carrera si llegan dos updates casi simultáneos (ej. webhook con varias
# peticiones concurrentes en Render).
sheets_write_lock = asyncio.Lock()

# Importe mínimo (€) para solicitar revisión manual en categoría "Otros"
REVIEW_THRESHOLD = 5.0

# Categorías disponibles para el teclado inline de revisión
REVIEW_KEYBOARD_ROWS = [
    ["Supermercado", "Comer fuera", "Desayuno"],
    ["Antojos", "Ropa", "Clases particulares"],
    ["Alcohol", "Tabaco", "Fiesta"],
    ["Viajes", "Cine", "Transporte"],
    ["Gasolina", "Coche", "Gimnasio"],
    ["Farmacia", "Peluquero", "Efectivo"],
    ["Alquiler", "Facturas", "Regalos"],
    ["Nómina", "Suscripción Disney", "Otros"],
    ["Entrenador personal", "⏭️ Ignorar (no registrar)"],
]


# ─────────────────────────────────────────────────────────────────────────────
# 1b. AUTORIZACIÓN — Sentinel es un bot personal, no debe atender a terceros
# ─────────────────────────────────────────────────────────────────────────────

def _is_authorized(update: Update) -> bool:
    """
    Verifica que el mensaje/callback proviene del chat autorizado.

    Sentinel maneja patrimonio y datos financieros personales; sin este check
    cualquier usuario que descubra el bot en Telegram podría leerlos o escribir
    en la hoja de cálculo.
    """
    if not ALLOWED_CHAT_ID or not update.effective_chat:
        return False
    return str(update.effective_chat.id) == str(ALLOWED_CHAT_ID)


async def _reject_unauthorized(update: Update) -> None:
    """Registra el intento y, si es posible, informa al remitente."""
    chat = update.effective_chat
    logger.warning(
        f"🚫 Acceso no autorizado bloqueado — chat_id={chat.id if chat else 'desconocido'}"
    )
    if update.message:
        await update.message.reply_text(
            "🚫 Este bot es de uso personal y no está disponible para tu cuenta."
        )
    elif update.callback_query:
        await update.callback_query.answer(
            "🚫 No autorizado.", show_alert=True
        )


# ─────────────────────────────────────────────────────────────────────────────
# 2. HELPERS DE REVISIÓN MANUAL (Botones Inline)
# ─────────────────────────────────────────────────────────────────────────────

def build_review_keyboard() -> InlineKeyboardMarkup:
    """Construye el teclado inline con todas las categorías disponibles."""
    keyboard = [
        [InlineKeyboardButton(cat, callback_data=f"CAT:{cat}") for cat in row]
        for row in REVIEW_KEYBOARD_ROWS
    ]
    return InlineKeyboardMarkup(keyboard)


async def ask_next_pending(
    target, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Presenta la siguiente transacción pendiente de revisión al usuario.

    - Si target es un CallbackQuery: edita el mensaje actual (flujo limpio sin spam)
    - Si target es un Update: envía un mensaje nuevo (primera llamada del flujo)
    """
    pending = context.user_data.get("pending_review", [])

    if not pending:
        text = "✅ ¡Revisión completada! Todas las transacciones han sido procesadas."
        if isinstance(target, CallbackQuery):
            await target.edit_message_text(text)
        else:
            await target.message.reply_text(text)
        return

    item = pending[0]
    n = len(pending)
    text = (
        f"❓ <b>Transacción sin categorizar ({n} pendiente{'s' if n > 1 else ''}):</b>\n\n"
        f"📝 <b>{item['concepto']}</b>\n"
        f"💸 {item['importe']}€\n"
        f"📅 {item.get('fecha', 'Sin fecha')}\n\n"
        "Selecciona la categoría correcta o ignórala:"
    )
    keyboard = build_review_keyboard()

    if isinstance(target, CallbackQuery):
        await target.edit_message_text(
            text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
    else:
        await target.message.reply_text(
            text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )


# ─────────────────────────────────────────────────────────────────────────────
# 3. HELPERS DE CONSULTAS FINANCIERAS
# ─────────────────────────────────────────────────────────────────────────────

MONTH_NAMES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril",
    5: "mayo", 6: "junio", 7: "julio", 8: "agosto",
    9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}


async def handle_financial_question(
    update: Update, user_question: str, intent_data: dict = None, context: ContextTypes.DEFAULT_TYPE = None
) -> None:
    """
    Ejecuta la consulta determinista en Google Sheets y devuelve la respuesta
    formateada con las cifras reales (sin alucinaciones numéricas).
    """
    msg = await update.message.reply_text("📊 Consultando tus datos financieros...")

    intent_data = intent_data or {}
    query_type = intent_data.get("query_type")
    month = intent_data.get("month")
    category = intent_data.get("category")
    note_text = intent_data.get("note_text")
    search_term = intent_data.get("search_term")
    section = intent_data.get("section")

    data = None
    recognized = True

    # Si se especificó una categoría concreta (ej. Nómina, Gasolina), priorizarla
    # salvo cuando la consulta pide explícitamente su media anual.
    if category and query_type == "yearly_average":
        data = sheets.get_category_yearly_average(category, month)
    elif category:
        data = sheets.get_category_spending(category, month)
        query_type = "category_total"
    elif query_type == "income_breakdown" or ("desglos" in user_question.lower() and "ingres" in user_question.lower()):
        data = sheets.get_income_breakdown(month)
        query_type = "income_breakdown"
    elif query_type == "expenses_breakdown" or (
        "desglos" in user_question.lower()
        and (
            "gasto" in user_question.lower()
            or ("vital" in user_question.lower() and "ocio" in user_question.lower())
            or "todo" in user_question.lower()
        )
    ):
        data = sheets.get_expenses_breakdown(month)
        query_type = "expenses_breakdown"
    elif query_type == "patrimony":
        data = sheets.get_patrimony()
    elif query_type == "monthly_expenses":
        data = sheets.get_monthly_summary(month)
    elif query_type in ("monthly_summary", "monthly_savings", "monthly_income"):
        data = sheets.get_monthly_summary(month)
    elif query_type == "section_breakdown":
        section = (section or "").strip().lower()
        if section in ("todos", "gastos", "vitales y ocio", "vitales_ocio", "all"):
            data = sheets.get_expenses_breakdown(month)
            query_type = "expenses_breakdown"
        elif section == "ingresos":
            data = sheets.get_income_breakdown(month)
            query_type = "income_breakdown"
        else:
            data = sheets.get_section_breakdown(section, month)
    elif query_type == "yearly_average":
        data = sheets.get_yearly_average(month)
    elif query_type == "top_categories":
        data = sheets.get_top_categories(month)
    elif query_type == "last_transactions":
        data = sheets.get_recent_transactions()
    elif query_type == "search_transaction":
        keyword = search_term or note_text or user_question
        data = sheets.search_transactions(keyword)
    elif query_type == "get_notes":
        data = sheets.get_monthly_notes(month)
    elif query_type == "add_note":
        raw_note = note_text
        if not raw_note:
            if ":" in user_question:
                raw_note = user_question.split(":", 1)[1].strip()
            else:
                raw_note = re.sub(
                    r"^(añade|agrega|pon|guarda|apunta|anota)\s+(una\s+)?nota(\s+(a|en)\s+\w+)?:\s*",
                    "",
                    user_question,
                    flags=re.IGNORECASE,
                ).strip()
        async with sheets_write_lock:
            data = sheets.append_monthly_note(raw_note, month)
    elif query_type == "delete_note":
        keyword = note_text
        if not keyword:
            if ":" in user_question:
                keyword = user_question.split(":", 1)[1].strip()
            else:
                keyword = re.sub(
                    r"^(borra|borrar|elimina|eliminar|quita|quitar)\s+(la\s+)?nota(\s+(de|sobre))?\s*",
                    "",
                    user_question,
                    flags=re.IGNORECASE,
                ).strip()
                keyword = re.sub(r"^(de|del|en)\s+\w+\s*", "", keyword, flags=re.IGNORECASE).strip()
        async with sheets_write_lock:
            data = sheets.delete_monthly_note(keyword, month)
    else:
        recognized = False

    if not recognized:
        # No fingir un resumen que el usuario no pidió: mejor admitir que no
        # se entendió la consulta que inventarse una respuesta plausible.
        await msg.edit_text(
            "🤔 No entendí bien qué querías consultar o hacer. Prueba a reformularlo, por ejemplo:\n"
            "<i>'¿cuánto llevo en gasolina?'</i>, <i>'¿cuál es mi patrimonio?'</i>, "
            "<i>'¿cuándo compré X?'</i> o <i>'¿qué notas tengo en septiembre?'</i>.",
            parse_mode=ParseMode.HTML,
        )
        return

    answer = brain.format_query_response(query_type, data, user_question)
    await msg.edit_text(answer, parse_mode=ParseMode.HTML)

    # Registrar en historial para permitir preguntas de seguimiento contextual ("Desglosado", "Solo nómina", etc.)
    if context and "history" in context.user_data:
        m_name = (sheets.MONTH_NAMES[month - 1] if month else "actual")
        context.user_data["history"].append(f"Usuario: {user_question}")
        context.user_data["history"].append(f"Sentinel: consulta {query_type} de {m_name}")
        context.user_data["history"] = context.user_data["history"][-6:]


# ─────────────────────────────────────────────────────────────────────────────
# 4. HANDLERS PRINCIPALES
# ─────────────────────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /start — presenta las funcionalidades del bot."""
    if not _is_authorized(update):
        await _reject_unauthorized(update)
        return

    await update.message.reply_text(
        "🛡️ <b>Sentinel: Auditor Financiero Personal</b>\n\n"
        "Puedo ayudarte con:\n\n"
        "📝 <b>Registro de gastos</b>: Escríbeme un gasto y lo registro en tu presupuesto.\n"
        "    <i>'Me he gastado 20€ en cena'</i>\n\n"
        "📎 <b>Extractos bancarios</b>: Adjunta tu Excel o PDF del banco.\n"
        "    Formatos: <code>.xls, .xlsx, .csv, .pdf</code>\n\n"
        "📊 <b>Consultas financieras</b>: Pregúntame por tus datos.\n"
        "    <i>'¿Cuánto llevo en gasolina?'</i>\n"
        "    <i>'¿Cuánto he ahorrado este mes?'</i>\n"
        "    <i>'Dime los ingresos del mes pasado desglosados'</i>\n\n"
        "📌 <b>Notas y recordatorios mensuales</b>:\n"
        "    <i>'¿Qué notas tengo este mes?'</i>\n"
        "    <i>'Añade nota a septiembre: pendiente 25€ de fianza'</i>",
        parse_mode=ParseMode.HTML,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Procesa la pulsación de un botón de categoría para una transacción pendiente.
    Solo gestiona callbacks con prefijo 'CAT:'.
    """
    query = update.callback_query
    await query.answer()  # Elimina el spinner de carga del botón en Telegram

    if not _is_authorized(update):
        await _reject_unauthorized(update)
        return

    if not query.data.startswith("CAT:"):
        return

    chosen_category = query.data[4:]
    pending = context.user_data.get("pending_review", [])

    if not pending:
        await query.edit_message_text("✅ No hay más transacciones pendientes.")
        return

    item = pending.pop(0)
    context.user_data["pending_review"] = pending

    if chosen_category == "⏭️ Ignorar (no registrar)":
        logger.info(f"Ignorado por el usuario: {item['concepto']} ({item['importe']}€)")
    else:
        async with sheets_write_lock:
            sheets.log_expense(
                item["concepto"],
                chosen_category,
                str(item["importe"]),
                item.get("fecha"),
            )
        logger.info(
            f"Categorizado manualmente: {item['concepto']} → {chosen_category} ({item['importe']}€)"
        )

    await ask_next_pending(query, context)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Procesador principal de mensajes de texto.

    Pipeline de 2 pasos:
    1. classify_intent() determina si el usuario quiere registrar, consultar o analizar
    2. Se enruta al handler apropiado según la intención detectada
    """
    if not _is_authorized(update):
        await _reject_unauthorized(update)
        return

    raw_text = update.message.text
    if "history" not in context.user_data:
        context.user_data["history"] = []

    clean_text = sanitizer.clean(raw_text)
    history_str = "\n".join(context.user_data["history"])

    # ── Paso 1: Clasificar intención (usando historial para preguntas de seguimiento) ──
    intent_data = await asyncio.to_thread(brain.classify_intent, clean_text, history=history_str)
    intent = intent_data.get("intent", "log")

    # ── Paso 2: Enrutar según intención ─────────────────────────────────────
    if intent == "query":
        await handle_financial_question(update, clean_text, intent_data, context)
        return


    if intent == "unknown":
        await update.message.reply_text(
            "🤔 No estoy seguro de lo que quieres hacer.\n"
            "Puedes registrar un gasto (<i>'25€ en Mercadona'</i>) "
            "o consultarme algo (<i>'¿cuánto llevo en gasolina?'</i> o <i>'¿cuál es mi patrimonio?'</i>).\n\n"
            "Si tu mensaje mezclaba dos cosas a la vez (ej. registrar un gasto Y "
            "añadir una nota), mándamelas en dos mensajes separados — así no me "
            "arriesgo a hacer solo una y que la otra se pierda.",
            parse_mode=ParseMode.HTML,
        )
        return

    if intent == "error":
        # Ni el clasificador rápido ni Gemini pudieron interpretar el
        # mensaje (típicamente cuota de la API agotada). Antes esto caía
        # silenciosamente en "log" y el bot se quedaba sin responder nada.
        await update.message.reply_text(
            "⚠️ No pude entender tu mensaje ahora mismo — el servicio de IA "
            "no está disponible (posible límite de cuota o fallo temporal). "
            "Inténtalo de nuevo en un minuto."
        )
        return

    # ── intent == "log": registrar transacción ───────────────────────────────
    history_str = "\n".join(context.user_data["history"])
    resultado, status = await asyncio.to_thread(brain.process_transaction, clean_text, history=history_str)

    if status == "DOUBT":
        context.user_data["history"].append(f"Usuario: {clean_text}")
        context.user_data["history"] = context.user_data["history"][-4:]
        await update.message.reply_text(resultado)
        return

    if status == "ERROR":
        # process_transaction también depende de Gemini: si falla (cuota,
        # red...) hay que avisar, nunca dejar el mensaje sin respuesta.
        await update.message.reply_text(
            "⚠️ No pude registrar tu movimiento ahora mismo (error de IA). "
            f"Inténtalo de nuevo en un minuto.\n<code>{str(resultado)[:300]}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if status == "SUCCESS":
        if not resultado:
            # Gemini decidió que no había nada que registrar (ej. un
            # movimiento ignorable). No es un fallo técnico — distinto del
            # caso "se intentó registrar y falló al escribir en Sheets" de
            # más abajo, así que el mensaje debe dejarlo claro.
            await update.message.reply_text(
                "🤔 No he detectado ningún movimiento que deba registrarse en tu "
                "mensaje. Si querías registrar un gasto o ingreso, intenta ser "
                "más específico (ej. <i>'Nómina 2369,49€'</i>, <i>'Pagué 20€ en Mercadona'</i>).",
                parse_mode=ParseMode.HTML,
            )
            return

        final_response = "🛡️ <b>Registro de Sentinel</b>\n\n"
        registrados = 0
        fallidos = 0
        budget_alerts = []

        for item in resultado:
            async with sheets_write_lock:
                res = sheets.log_expense(
                    item["concepto"],
                    item["categoria"],
                    str(item["importe"]),
                    item.get("fecha"),
                    item.get("tipo"),
                )
            if isinstance(res, dict) and res.get("success"):
                registrados += 1
                new_tot = res.get("new_total", 0.0)
                m_name = res.get("month_name", "")
                item_tipo = (item.get("tipo") or "GASTO").upper()
                amount_icon = "💵" if item_tipo == "INGRESO" else ("📈" if item_tipo == "AHORRO" else "📉")
                final_response += (
                    f"💰 <b>{item['concepto']}</b>\n"
                    f"🏷️ {item['categoria']} ({m_name})\n"
                    f"{amount_icon} {item['importe']}€ (acumulado mes: {new_tot:.2f}€)\n\n"
                )
                if res.get("budget_alert"):
                    budget_alerts.append(res["budget_alert"])
            else:
                fallidos += 1
                final_response += (
                    f"❌ <b>Fallo:</b> {item['concepto']}\n"
                    f"🏷️ {item['categoria']} (error al escribir en Sheets)\n"
                    f"📉 {item['importe']}€\n\n"
                )

        context.user_data["history"] = []

        # Si hay alertas de presupuesto, añadirlas
        if budget_alerts:
            final_response += "\n".join(budget_alerts) + "\n\n"

        if registrados > 0 and fallidos == 0:
            # Sin línea de confirmación extra: el desglose de arriba ya deja
            # claro que se registró. Solo se avisa explícitamente en caso de
            # error (parcial o total), más abajo.
            await update.message.reply_text(
                final_response.rstrip(),
                parse_mode=ParseMode.HTML,
            )
        elif registrados > 0:
            await update.message.reply_text(
                final_response + "⚠️ Registrado parcialmente. Revisa los errores.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_text(
                final_response + "❌ No se pudo registrar ningún movimiento.",
                parse_mode=ParseMode.HTML,
            )


async def handle_document(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Maneja la recepción de extractos bancarios (Excel o PDF).

    Pipeline:
    1. Descarga y valida el formato del archivo
    2. Extrae texto con document_parser
    3. Sanitiza datos sensibles (Zero-Trust)
    4. Envía a Gemini para categorización masiva
    5. Registra automáticamente lo categorizable
    6. Encola en 'pending_review' lo que va a 'Otros' (>REVIEW_THRESHOLD€)
    """
    if not _is_authorized(update):
        await _reject_unauthorized(update)
        return

    document = update.message.document
    # os.path.basename() evita path traversal si el nombre de archivo enviado
    # por Telegram contiene "../" u otros separadores de directorio.
    safe_file_name = os.path.basename(document.file_name)
    ext = safe_file_name.split(".")[-1].lower()

    if ext not in ["xls", "xlsx", "csv", "pdf"]:
        await update.message.reply_text(
            "❌ Formato no soportado.\n"
            "Formatos aceptados: <code>.xls, .xlsx, .csv, .pdf</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    msg = await update.message.reply_text("📥 Descargando y procesando documento...")
    local_path = os.path.join(
        tempfile.gettempdir(), f"sentinel_{uuid.uuid4().hex}.{ext}"
    )

    try:
        file_obj = await context.bot.get_file(document.file_id)
        await file_obj.download_to_drive(local_path)

        raw_text = parse_document(local_path)

        # Sanitizamos datos sensibles ANTES de enviar a la IA (Zero-Trust)
        raw_text = sanitizer.clean(raw_text)

        # Limitamos el texto para evitar superar el contexto de Gemini
        if len(raw_text) > 15000:
            raw_text = raw_text[:15000] + "\n[... documento truncado ...]"

        await msg.edit_text("🧠 Analizando transacciones con IA...")
        resultado, status = await asyncio.to_thread(brain.process_raw_document, raw_text)

        # Borramos el archivo temporal inmediatamente (Zero-Trust)
        if os.path.exists(local_path):
            os.remove(local_path)

        if status != "SUCCESS" or not resultado:
            await msg.edit_text(
                "⚠️ La IA no encontró transacciones procesables en el documento.\n"
                f"Status: {status}. Revisa los logs de Render para más detalle."
            )
            return

        # Separar: revisión manual vs. registro automático
        to_review = [
            m for m in resultado
            if m.get("categoria", "").lower() == "otros"
            and float(m.get("importe", 0)) > REVIEW_THRESHOLD
        ]
        to_register = [m for m in resultado if m not in to_review]

        await msg.edit_text(
            f"📦 Registrando {len(to_register)} transacciones en Google Sheets..."
        )
        async with sheets_write_lock:
            total_insertados = sheets.batch_log_expenses(to_register)

        if to_review:
            context.user_data["pending_review"] = to_review
            await msg.edit_text(
                f"✅ Registradas <b>{total_insertados}</b> transacciones automáticamente.\n\n"
                f"❓ Hay <b>{len(to_review)}</b> en 'Otros' (>{REVIEW_THRESHOLD}€) "
                "que necesitan tu confirmación:",
                parse_mode=ParseMode.HTML,
            )
            await ask_next_pending(update, context)
        else:
            await msg.edit_text(
                f"✅ ¡Éxito! Se han registrado <b>{total_insertados}</b> "
                "transacciones en tu presupuesto.",
                parse_mode=ParseMode.HTML,
            )

    except Exception as e:
        logger.error(f"Error en handle_document: {e}", exc_info=True)
        await msg.edit_text(
            f"❌ Error técnico: <code>{str(e)}</code>", parse_mode=ParseMode.HTML
        )
        if os.path.exists(local_path):
            os.remove(local_path)


# ─────────────────────────────────────────────────────────────────────────────
# 5. REGISTRO DE HANDLERS
# ─────────────────────────────────────────────────────────────────────────────

async def debug_sheet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Comando /debug — muestra estado de conexión y datos clave en tiempo real."""
    if not _is_authorized(update):
        await _reject_unauthorized(update)
        return

    now_m = datetime.datetime.now().month
    summary = sheets.get_monthly_summary(now_m)
    patrimony = sheets.get_patrimony()

    text = (
        f"<b>🔍 Debug — Sentinel en vivo</b>\n\n"
        f"<b>Libro:</b> {sheets.spreadsheet.title}\n"
        f"<b>Pestaña activa:</b> {sheets.matrix_sheet.title}\n\n"
        f"<b>Mes actual ({summary.get('month_name', 'N/A')}):</b>\n"
        f"  • Ingresos: {summary.get('total_ingresos', 0):.2f}€\n"
        f"  • Gastos vitales: {summary.get('total_gastos_vitales', 0):.2f}€\n"
        f"  • Gastos ocio: {summary.get('total_gastos_ocio', 0):.2f}€\n"
        f"  • Ahorro neto: {summary.get('ahorro_neto', 0):.2f}€\n\n"
        f"<b>Patrimonio ({patrimony.get('month_name', 'N/A')}):</b>\n"
        f"  • Total: {patrimony.get('patrimonio_total', 0):.2f}€"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


def register_handlers(app) -> None:
    """Registra todos los handlers en la aplicación de PTB."""
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("debug", debug_sheet))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(CallbackQueryHandler(handle_callback, pattern="^CAT:"))
    logger.info("🚀 Handlers registrados correctamente.")



# ─────────────────────────────────────────────────────────────────────────────
# 6. ARRANQUE — Webhook personalizado con Health Check en /health y /
# ─────────────────────────────────────────────────────────────────────────────

def _derive_webhook_secret(token: str | None) -> str | None:
    """Devuelve el secret_token para X-Telegram-Bot-Api-Secret-Token."""
    explicit = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if explicit:
        return explicit.strip()
    if not token:
        return None
    return hashlib.sha256(f"sentinel-webhook:{token}".encode()).hexdigest()


def build_web_app(
    ptb_app,
    ptb_ready_event: asyncio.Event | None = None,
    webhook_secret: str | None = None,
) -> web.Application:
    """
    Construye el servidor aiohttp con rutas ligeras de salud y webhook de Telegram.

    - GET /health y GET / → 200 OK inmediato (sin tocar Sheets, Gemini ni Telegram)
    - POST /webhook       → valida secret_token (si configurado), encola el update y responde 200 OK
    """

    async def health_check(request: web.Request) -> web.Response:
        """Responde 200 OK ultraligero para Render y cron-job.org."""
        return web.Response(text="OK")

    async def telegram_webhook(request: web.Request) -> web.Response:
        """Recibe el update de Telegram y lo encola en PTB."""
        if webhook_secret:
            provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(provided, webhook_secret):
                logger.warning("🚫 Petición a /webhook rechazada: secret_token inválido o ausente.")
                return web.Response(status=403, text="Forbidden")

        if ptb_ready_event is not None and not ptb_ready_event.is_set():
            try:
                await asyncio.wait_for(ptb_ready_event.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                return web.Response(status=503, text="Starting up")

        data = await request.json()
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.update_queue.put(update)
        return web.Response(text="OK")

    aio_app = web.Application()
    aio_app.router.add_get("/health", health_check)
    aio_app.router.add_get("/", health_check)
    aio_app.router.add_post("/webhook", telegram_webhook)
    return aio_app


async def run_webhook_server(ptb_app, port: int, webhook_url: str) -> None:
    """
    Servidor de producción: abre el puerto HTTP primero para que Render y
    cron-job.org reciban 200 OK inmediato en /health, e inicializa PTB,
    el webhook y Google Sheets en segundo plano sin bloquear el arranque.
    """
    ptb_ready_event = asyncio.Event()
    webhook_secret = _derive_webhook_secret(TOKEN)
    aio_app = build_web_app(ptb_app, ptb_ready_event, webhook_secret=webhook_secret)

    # Abrir puerto HTTP inmediatamente (evita 503 ~26s en cold start de Render)
    runner = web.AppRunner(aio_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🌐 Servidor HTTP escuchando en puerto {port} (/health y / activos)")

    async def _startup_warmup() -> None:
        await ptb_app.initialize()
        await ptb_app.start()
        ptb_ready_event.set()
        logger.info("🤖 PTB inicializado y listo para recibir updates.")

        try:
            await ptb_app.bot.set_webhook(
                url=webhook_url,
                drop_pending_updates=False,
                secret_token=webhook_secret,
            )
            logger.info(f"🔗 Webhook registrado en Telegram: {webhook_url}")
        except Exception as e:
            logger.warning(f"⚠️ No se pudo registrar el webhook al arrancar: {e}")

        try:
            await asyncio.to_thread(sheets._get)
            logger.info("📊 SheetsConnector precalentado en segundo plano.")
        except Exception as e:
            logger.warning(
                f"⚠️ Fallo al precalentar Google Sheets (se reintentará bajo demanda): {e}"
            )

    startup_task = asyncio.create_task(_startup_warmup())

    try:
        # Mantener el proceso vivo indefinidamente
        await asyncio.Event().wait()
    finally:
        logger.info("🛑 Apagando Sentinel...")
        if not startup_task.done():
            startup_task.cancel()
        if getattr(ptb_app, "running", False):
            await ptb_app.stop()
        await ptb_app.shutdown()
        await runner.cleanup()


# ─────────────────────────────────────────────────────────────────────────────
# 7. PUNTO DE ENTRADA
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    persistence = PicklePersistence(filepath="sentinel_data.pickle")
    ptb_app = ApplicationBuilder().token(TOKEN).persistence(persistence).build()
    register_handlers(ptb_app)

    if RENDER_URL:
        # ── PRODUCCIÓN (Render): Servidor aiohttp con webhook + health check
        logger.info(f"🌐 Iniciando en modo WEBHOOK → {RENDER_URL}/webhook")
        PORT = int(os.environ.get("PORT", 10000))
        asyncio.run(
            run_webhook_server(
                ptb_app=ptb_app,
                port=PORT,
                webhook_url=f"{RENDER_URL}/webhook",
            )
        )
    else:
        # ── DESARROLLO LOCAL: Polling (no requiere URL pública)
        logger.info("💻 Iniciando en modo POLLING (desarrollo local).")
        try:
            ptb_app.run_polling(drop_pending_updates=True)
        except KeyboardInterrupt:
            pass