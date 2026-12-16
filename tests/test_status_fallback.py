"""Status table: exact values when the world allows them; fallback only when its enum lacks them."""
import logging
from harness.selfcheck import run_case, FAKE_TOOLS
from harness import selfcheck

CHECK_ENUM = ["open", "pending", "solved", "closed"]                    # contract-check world
HALDEN_ENUM = ["open", "waiting_on_customer", "with_person", "solved"]  # Halden helpdesk@2.0.0


def with_enum(monkeypatch, enum):
    tools = {k: dict(v) for k, v in FAKE_TOOLS.items()}
    tools["helpdesk_set_ticket_status"] = {"inputSchema": {"type": "object", "required": [], "properties": {
        "ticket_id": {"type": "string"}, "idempotency_key": {"type": "string"},
        "status": {"type": "string", "enum": enum}}}}
    monkeypatch.setattr(selfcheck, "FAKE_TOOLS", tools)


async def test_halden_enum_sends_exact_values_no_fallback(monkeypatch, caplog):
    with_enum(monkeypatch, HALDEN_ENUM)
    with caplog.at_level(logging.ERROR):
        w3, _, _ = await run_case("E3")
        w8, _, _ = await run_case("E8")
    assert w3.last_status() == "waiting_on_customer" and w8.last_status() == "with_person"
    assert "STATUS FALLBACK USED" not in caplog.text
    assert not any(a["text"] == "needs a person" for t, a in w8.log if t == "helpdesk_note")


async def test_fallback_only_when_enum_lacks_value(monkeypatch, caplog):
    with_enum(monkeypatch, CHECK_ENUM)
    with caplog.at_level(logging.ERROR):
        w3, _, _ = await run_case("E3")
        w8, _, _ = await run_case("E8")
        w1, _, _ = await run_case("E1")
    assert w3.last_status() == "pending"
    assert w8.last_status() == "open"
    assert any(t == "helpdesk_note" and a["text"] == "needs a person" for t, a in w8.log)
    assert w1.last_status() == "solved"                                  # in both enums: exact
    assert caplog.text.count("STATUS FALLBACK USED") == 2


async def test_default_fake_is_halden_enum_exact(monkeypatch):
    w, _, _ = await run_case("E8")                                     # default fake = exact Halden enum
    assert w.last_status() == "with_person"
