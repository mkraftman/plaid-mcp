"""Tests for the auth, history-depth and richer-transaction changes."""

from __future__ import annotations

import asyncio
import json

import pytest
from click.testing import CliRunner

from plaid_mcp.auth import BearerAuthMiddleware, PathSecretMiddleware

TOKEN = "t" * 40


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _call(app, headers):
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


# ---------- auth middleware ----------

def test_rejects_missing_token():
    assert _call(BearerAuthMiddleware(_ok_app, TOKEN), []) == 401


def test_rejects_wrong_token():
    app = BearerAuthMiddleware(_ok_app, TOKEN)
    assert _call(app, [(b"authorization", b"Bearer " + b"x" * 40)]) == 401


def test_rejects_token_without_bearer_prefix():
    app = BearerAuthMiddleware(_ok_app, TOKEN)
    assert _call(app, [(b"authorization", TOKEN.encode())]) == 401


def test_accepts_correct_token():
    app = BearerAuthMiddleware(_ok_app, TOKEN)
    assert _call(app, [(b"Authorization", f"Bearer {TOKEN}".encode())]) == 200


def test_short_token_refused():
    with pytest.raises(ValueError):
        BearerAuthMiddleware(_ok_app, "short")


def test_lifespan_passes_through():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    asyncio.run(BearerAuthMiddleware(app, TOKEN)({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


# ---------- serve refuses to run without auth ----------

def _serve(monkeypatch, args, token=None):
    from plaid_mcp import __main__ as cli

    monkeypatch.setenv("PLAID_CLIENT_ID", "id")
    monkeypatch.setenv("PLAID_SECRET", "secret")
    monkeypatch.setenv("PLAID_ENV", "sandbox")
    if token is None:
        monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    started = {}

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.update(app=app, **kw))
    result = CliRunner().invoke(cli.main, ["serve", *args])
    return result, started


def test_serve_refuses_without_token(monkeypatch):
    result, started = _serve(monkeypatch, ["--host", "0.0.0.0"])
    assert result.exit_code != 0 and not started
    assert "MCP_AUTH_TOKEN is not set" in result.output


def test_serve_refuses_no_auth_flag_on_public_host(monkeypatch):
    result, started = _serve(monkeypatch, ["--host", "0.0.0.0", "--allow-no-auth"])
    assert result.exit_code != 0 and not started


def test_serve_allows_no_auth_on_loopback_with_flag(monkeypatch):
    result, started = _serve(monkeypatch, ["--allow-no-auth"])
    assert result.exit_code == 0 and started
    assert not isinstance(started["app"], BearerAuthMiddleware)


def test_serve_refuses_short_token(monkeypatch):
    result, started = _serve(monkeypatch, [], token="short")
    assert result.exit_code != 0 and not started


def test_serve_defaults_to_path_secret(monkeypatch):
    result, started = _serve(monkeypatch, ["--host", "0.0.0.0"], token=TOKEN)
    assert result.exit_code == 0
    assert isinstance(started["app"], PathSecretMiddleware)
    assert started["timeout_keep_alive"] == 305


def test_serve_header_mode(monkeypatch):
    result, started = _serve(monkeypatch, ["--host", "0.0.0.0", "--auth", "header"], token=TOKEN)
    assert result.exit_code == 0
    assert isinstance(started["app"], BearerAuthMiddleware)


# ---------- path-secret middleware ----------

def _path_call(path, method="POST"):
    seen = {}

    async def app(scope, receive, send):
        seen["path"] = scope["path"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    sent = []

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": method, "path": path, "headers": []}
    asyncio.run(PathSecretMiddleware(app, TOKEN)(scope, None, send))
    return sent[0]["status"], seen.get("path")


def test_path_secret_correct_is_rewritten():
    assert _path_call(f"/mcp/{TOKEN}") == (200, "/mcp")
    assert _path_call(f"/mcp/{TOKEN}/") == (200, "/mcp/")


@pytest.mark.parametrize(
    "path", ["/mcp", "/mcp/", "/mcp/wrong", f"/mcp/{TOKEN}x", f"/x/{TOKEN}", "/"]
)
def test_path_secret_wrong_is_404_never_401(path):
    status, seen = _path_call(path)
    assert status == 404 and seen is None


def test_health_is_open():
    assert _path_call("/health", "GET") == (200, None)


# ---------- richer transaction output ----------

RAW = {
    "transaction_id": "tx1",
    "account_id": "acc1",
    "amount": 44.64,
    "iso_currency_code": "USD",
    "date": "2026-11-27",
    "authorized_date": "2026-11-26",
    "name": "Deliveroo",
    "merchant_name": "Deliveroo",
    "original_description": "AplPay DELIVEROO LONDON GB",
    "merchant_entity_id": "ent_123",
    "pending_transaction_id": "ptx0",
    "personal_finance_category": {
        "primary": "FOOD_AND_DRINK",
        "detailed": "FOOD_AND_DRINK_RESTAURANT",
        "confidence_level": "VERY_HIGH",
    },
    "location": {"city": "London", "country": "GB", "lat": None},
    "counterparties": [{"name": "Deliveroo", "type": "marketplace", "entity_id": "ent_9"}],
    "pending": False,
    "payment_channel": "online",
}


def test_query_transactions_lifts_plaid_fields(tmp_path):
    from plaid_mcp.storage import Storage

    s = Storage(tmp_path / "t.db")
    s.upsert_transaction("item1", RAW)
    [row] = s.query_transactions()
    assert row["original_description"] == "AplPay DELIVEROO LONDON GB"
    assert row["merchant_entity_id"] == "ent_123"
    assert row["pending_transaction_id"] == "ptx0"
    assert row["category_confidence"] == "VERY_HIGH"
    assert row["location"] == {"city": "London", "country": "GB"}
    assert row["counterparties"][0]["type"] == "marketplace"
    assert "raw" not in row
    json.dumps(row)  # must stay JSON-serialisable for MCP


def test_query_transactions_include_raw(tmp_path):
    from plaid_mcp.storage import Storage

    s = Storage(tmp_path / "t.db")
    s.upsert_transaction("item1", RAW)
    [row] = s.query_transactions(include_raw=True)
    assert row["raw"]["merchant_entity_id"] == "ent_123"


# ---------- history depth + original description requested ----------

def test_link_requests_two_years(monkeypatch, tmp_path):
    from plaid_mcp import link as link_mod
    from plaid_mcp.config import Config
    from plaid_mcp.storage import Storage

    captured = {}

    class FakeClient:
        def link_token_create(self, req):
            captured["req"] = req
            return {"link_token": "lt", "hosted_link_url": "https://x", "expiration": "e"}

    monkeypatch.setattr(link_mod, "get_client", lambda: FakeClient())
    cfg = Config(client_id="id", secret="s", env="sandbox")
    link_mod.create_hosted_link(Storage(tmp_path / "t.db"), cfg)
    assert captured["req"].transactions.days_requested == 730


def test_sync_requests_original_description():
    from plaid_mcp import tools_transactions as tt

    captured = {}

    class FakeClient:
        def transactions_sync(self, req):
            captured["req"] = req
            return {}

    tt._sync_one_page(FakeClient(), "access-tok", None)
    assert captured["req"].options.include_original_description is True
