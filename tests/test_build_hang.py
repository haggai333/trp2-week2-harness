"""Run 3 (01a27ed8) discovery hang: three ask_person timeouts retired the factory connection, the retired
connection was closed from ANOTHER task, and the build never reached mark_build_complete.

These tests use a real local MCP server (tests/fake_mcp_world.py) so the real MCPConn code is exercised."""
import asyncio, logging, tempfile

import pytest

from harness import app as app_mod, discovery, mcpconn, world
from harness.app import App
from harness.store import Store

from fake_mcp_world import FakeMCPWorld

THREE_QUESTIONS = [("ivy", "R1", "R1 Return window?"), ("ivy", "R2", "R2 Late returns?"),
                   ("tomas", "approval_limit", "Approval limit?")]


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(world.World, "real", property(lambda self: bool(self.url)))   # local http world counts as real
    monkeypatch.setattr(world, "RETRY_DELAYS", [])          # one attempt per call: each timeout retires at once
    monkeypatch.setattr(world, "CALL_TIMEOUT", 0.5)
    monkeypatch.setattr(world, "RETIRE_CLOSE_AFTER_S", 0.2)  # run 3: 60 s; short here so the close happens mid-build
    monkeypatch.setattr(discovery, "QUESTIONS", THREE_QUESTIONS)
    monkeypatch.setattr(discovery, "RULE_TITLES", {})       # no pass-2 re-asks


async def _build(fw: FakeMCPWorld) -> App:
    app = App(Store(tempfile.mktemp(suffix=".db")))
    r = await app.submit_order({"order_id": "halden-order-1", "kind": "new_product", "run_id": "run-hang-1",
                                "world": {"mcp_url": fw.url, "factory_token": "tok"}})
    assert r["accepted"]
    return app


async def _wait_live(app: App, limit: float) -> dict:
    loop = asyncio.get_running_loop()
    t_end = loop.time() + limit
    while loop.time() < t_end:
        st = app.order_status({"order_id": "halden-order-1", "run_id": "run-hang-1"})
        if st["state"] in ("live", "failed"):
            return st
        await asyncio.sleep(0.05)
    return app.order_status({"order_id": "halden-order-1", "run_id": "run-hang-1"})


async def test_three_ask_person_timeouts_and_retire_still_reach_mark_build_complete(fast, caplog):
    caplog.set_level(logging.INFO)
    with FakeMCPWorld(ask_hangs=True) as fw:
        app = await _build(fw)
        st = await _wait_live(app, 90)   # returns as soon as live; the stage loop runs before release (slow under load)
        await asyncio.sleep(0.5)                                  # let the retired connections close
        names = fw.names()
        assert names.count("ask_person") == 3                     # the three hung questions were asked
        assert "mark_build_complete" in names, names
        assert names.count("mark_build_complete") == 1
        assert st["state"] == "live" and st["release"] == "1.0.0", st
        # the factory stages ran on the live path too: product repo tagged, ledger release entry on that commit
        from harness.ledger import Ledger
        from harness.product_repo import ProductRepo
        pid = app.store.get_order("run-hang-1:halden-order-1")["product_id"]
        rel = [e for e in Ledger(pid).entries() if e["stage"] == "release"]
        assert rel and ProductRepo(pid).tags() == {"v1.0.0": rel[0]["commit"]}
        # every retired connection was closed by its own owner task
        for w in app.worlds.values():
            assert not w._retired_tasks
            await w.close()


@pytest.mark.parametrize("scenario", ["halden-trail", "unknown-shop"])     # Halden questions / generic discovery
async def test_discovery_deadline_cuts_discovery_and_logs_fallback(fast, monkeypatch, caplog, scenario):
    """Discovery that runs past its overall deadline is cut; the build still releases, with a logged fallback."""
    monkeypatch.setattr(world, "CALL_TIMEOUT", 5.0)               # the hung ask would hold discovery 5 s per question
    monkeypatch.setattr(app_mod, "DISCOVERY_DEADLINE_S", 1.0)
    caplog.set_level(logging.INFO)
    with FakeMCPWorld(ask_hangs=True, scenario=scenario) as fw:
        app = await _build(fw)
        st = await _wait_live(app, 90)
        assert "mark_build_complete" in fw.names()
        assert st["state"] == "live", st
        assert "DISCOVERY CUT" in caplog.text
        for w in app.worlds.values():
            await w.close()


async def test_build_watchdog_releases_with_logged_fallback(fast, monkeypatch, caplog):
    """If the build path itself stalls (here: the selfcheck hangs), the watchdog releases v1.0.0 and logs why."""
    monkeypatch.setattr(app_mod, "BUILD_WATCHDOG_S", 1.5)
    monkeypatch.setattr(discovery, "QUESTIONS", [])

    async def stuck():
        await asyncio.sleep(60)
    monkeypatch.setattr("harness.selfcheck.run_selfcheck", stuck)
    caplog.set_level(logging.INFO)
    with FakeMCPWorld(ask_hangs=False) as fw:
        app = await _build(fw)
        st = await _wait_live(app, 90)
        assert st["state"] == "live" and st["release"] == "1.0.0", st
        assert fw.names().count("mark_build_complete") == 1
        assert "BUILD WATCHDOG" in caplog.text
        for w in app.worlds.values():
            await w.close()


async def test_mcpconn_close_from_another_task_is_safe():
    """close() may be called from any task: it only signals the owner task, which exits the contexts itself."""
    with FakeMCPWorld(ask_hangs=False) as fw:
        c = await mcpconn.MCPConn(fw.url, "tok", "t").open()
        assert (await c.call("view", {}))["personas"]
        await asyncio.get_running_loop().create_task(c.close())   # a different task
        assert c.session is None and c._owner.done() and c._owner.exception() is None
