import asyncio
import os
import sys
from unittest.mock import patch, MagicMock, AsyncMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# main.py instancia SentinelBrain/SheetsConnector/DataSanitizer a nivel de
# módulo (líneas 1 vez al arrancar). Se mockean ANTES de importar para poder
# testear la lógica de autorización sin credenciales reales de Google/Gemini.
with patch("brain.SentinelBrain"), patch("sheets_connector.SheetsConnector"), patch("sanitizer.DataSanitizer"):
    import main


def _fake_update(chat_id):
    update = MagicMock()
    update.effective_chat.id = chat_id
    return update


def test_is_authorized_true_when_chat_id_matches(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_CHAT_ID", "12345")
    assert main._is_authorized(_fake_update(12345)) is True
    assert main._is_authorized(_fake_update("12345")) is True


def test_is_authorized_false_when_chat_id_differs(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_CHAT_ID", "12345")
    assert main._is_authorized(_fake_update(99999)) is False


def test_is_authorized_false_when_not_configured():
    """
    Sin ALLOWED_CHAT_ID configurado, Sentinel debe rechazar a todo el mundo
    por defecto (fail-closed) en vez de aceptar a cualquiera.
    """
    with patch.object(main, "ALLOWED_CHAT_ID", None):
        assert main._is_authorized(_fake_update(12345)) is False


def test_is_authorized_false_without_effective_chat(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_CHAT_ID", "12345")
    update = MagicMock()
    update.effective_chat = None
    assert main._is_authorized(update) is False


def test_handle_financial_question_respects_category_yearly_average():
    update = MagicMock()
    msg_mock = MagicMock()
    msg_mock.edit_text = AsyncMock()
    update.message.reply_text = AsyncMock(return_value=msg_mock)

    main.sheets.get_category_yearly_average.reset_mock()
    main.sheets.get_category_spending.reset_mock()
    main.sheets.get_category_yearly_average.return_value = {
        "category": "Supermercado",
        "total_anual": 1800.0,
        "media_mensual": 150.0,
        "meses_computados": 12,
        "meses_con_movimiento": 12,
        "media_meses_con_movimiento": 150.0,
    }
    main.brain.format_query_response.return_value = "Media anual"

    asyncio.run(
        main.handle_financial_question(
            update,
            "Media anual gasto en supermercados",
            {"intent": "query", "query_type": "yearly_average", "category": "Supermercados"},
        )
    )

    main.sheets.get_category_yearly_average.assert_called_once_with("Supermercados", None)
    main.sheets.get_category_spending.assert_not_called()


def test_health_endpoints_return_200_without_external_calls():
    from aiohttp import test_utils

    factory = MagicMock()
    lazy = main._LazySheets(factory)
    main.brain.reset_mock()

    async def _run():
        app = main.build_web_app(MagicMock())
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        try:
            for method, path in (
                (client.get, "/health"),
                (client.head, "/health"),
                (client.get, "/"),
                (client.head, "/"),
            ):
                resp = await method(path)
                assert resp.status == 200
        finally:
            await client.close()

    asyncio.run(_run())
    factory.assert_not_called()
    assert lazy._instance is None


def test_lazy_sheets_defers_init_and_retries_after_failure():
    attempts = 0
    fake_instance = MagicMock()
    fake_instance.ping.return_value = "ok"

    def flaky_factory():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient error")
        return fake_instance

    lazy = main._LazySheets(flaky_factory)
    assert attempts == 0

    try:
        lazy.ping()
        assert False, "Expected RuntimeError on first access"
    except RuntimeError:
        pass

    # No debe quedar cacheado tras fallo para permitir reintento
    assert lazy._instance is None
    assert lazy.ping() == "ok"
    assert attempts == 2
    assert lazy.ping() == "ok"
    assert attempts == 2


def test_telegram_webhook_enqueues_update_and_returns_ok():
    from aiohttp import test_utils

    async def _run():
        ptb_app = MagicMock()
        ptb_app.bot = MagicMock()
        ptb_app.update_queue = asyncio.Queue()

        ready = asyncio.Event()
        ready.set()
        app = main.build_web_app(ptb_app, ready, webhook_secret="my-secret-token")
        client = test_utils.TestClient(test_utils.TestServer(app))
        await client.start_server()
        try:
            # Sin cabecera o con secreto erróneo debe devolver 403 sin encolar
            r_missing = await client.post("/webhook", json={"update_id": 1})
            assert r_missing.status == 403
            r_bad = await client.post(
                "/webhook",
                json={"update_id": 2},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
            assert r_bad.status == 403
            assert ptb_app.update_queue.empty()

            # Con cabecera válida encola el update y devuelve 200
            with patch.object(main.Update, "de_json", return_value="fake_update") as mock_de_json:
                resp = await client.post(
                    "/webhook",
                    json={"update_id": 42},
                    headers={"X-Telegram-Bot-Api-Secret-Token": "my-secret-token"},
                )
                assert resp.status == 200
                mock_de_json.assert_called_once_with({"update_id": 42}, ptb_app.bot)
                assert ptb_app.update_queue.get_nowait() == "fake_update"
        finally:
            await client.close()

    asyncio.run(_run())


def test_derive_webhook_secret_is_deterministic_and_valid_for_telegram(monkeypatch):
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    s1 = main._derive_webhook_secret("123:ABC")
    s2 = main._derive_webhook_secret("123:ABC")
    assert s1 == s2
    assert len(s1) == 64
    assert s1 != main._derive_webhook_secret("999:XYZ")

    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "custom_secret-1")
    assert main._derive_webhook_secret("123:ABC") == "custom_secret-1"


