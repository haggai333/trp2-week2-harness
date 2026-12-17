"""Step 9: schedule.* deliveries. daily_summary is built from deliveries/ only, posted to team chat only to a known
channel, never moves money; other schedule jobs are acknowledged and logged."""
import json

from harness import config, schedule
from harness.app import App
from fake_mcp_world import FakeMCPWorld
from test_build_hang import _build, _wait_live, fast  # noqa: F401  (fixture)

RUN = "run-hang-1"


def write_deliveries(run=RUN):
    rows = [  # one outside the 24 h window, then the day's work
        {"kind": "ticket.created", "status": "handled", "ticket_status": "solved", "amount_cents": 9999,
         "served_by_version": "1.0.0", "virtual_now": "2026-12-13T10:00:00Z"},
        {"kind": "ticket.created", "status": "handled", "ticket_status": "solved", "amount_cents": 4200,
         "served_by_version": "1.0.0", "virtual_now": "2026-12-14T10:00:00Z"},
        {"kind": "ticket.created", "status": "handled", "ticket_status": "solved", "amount_cents": 800,
         "served_by_version": "1.1.0", "virtual_now": "2026-12-14T15:00:00Z"},
        {"kind": "ticket.created", "status": "deferred", "ticket_status": "deferred", "amount_cents": 0,
         "served_by_version": "1.1.0", "virtual_now": "2026-12-14T16:00:00Z"},
        {"kind": "ticket.created", "status": "handled", "ticket_status": "with_person",
         "served_by_version": "1.1.0", "virtual_now": "2026-12-14T17:00:00Z"},
        {"kind": "refund.settled", "status": "recorded", "virtual_now": "2026-12-14T17:30:00Z"},
    ]
    config.DELIVERIES.mkdir(parents=True, exist_ok=True)
    (config.DELIVERIES / f"{run}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_summary_figures_come_from_the_deliveries_of_the_last_24_virtual_hours():
    write_deliveries()
    text, f = schedule.daily_summary_text(RUN, "2026-12-15T09:00:00Z", "Halden Trail")
    assert (f["tickets"], f["solved"], f["waiting_approval"], f["with_person"]) == (4, 2, 1, 1)
    assert f["paid_cents_on_solved"] == 5000 and f["versions"] == ["1.0.0", "1.1.0"]
    assert "$50.00" in text and f["source"] == f"deliveries/{RUN}.jsonl"


async def test_daily_summary_posts_once_to_the_payload_channel_and_moves_no_money(fast):  # noqa: F811
    with FakeMCPWorld(ask_hangs=False) as fw:
        app = await _build(fw)
        await _wait_live(app, 30)
        pid = next(iter(app.worlds))                                  # the one product this build made
        write_deliveries()
        args = {"product_id": pid, "request_id": "sched-1", "kind": "schedule.daily_summary", "run_id": RUN,
                "virtual_now": "2026-12-15T09:00:00Z", "payload": {"job": "daily_summary", "channel": "#desk-summary"}}
        r = await app.deliver(args)
        r2 = await app.deliver(args)                                  # resend: same answer, nothing new posted
        posts = [c for n, c in fw.calls if n == "teamchat_post"]
        assert r["status"] == "handled" and r2 == r and len(posts) == 1, (r, posts)
        assert posts[0]["channel"] == "desk-summary" and "2 solved ($50.00" in posts[0]["text"]
        assert posts[0]["idempotency_key"] == f"{RUN}:daily_summary:2026-12-15"
        assert app.store.db.execute("SELECT count(*) FROM money").fetchone()[0] == 0

        n = len(fw.calls)
        r = await app.deliver({**args, "request_id": "sched-2", "payload": {"job": "daily_summary"}})
        assert "not posted (no channel" in r["summary"] and len(fw.calls) == n      # no guessed channel
        r = await app.deliver({**args, "request_id": "sched-3", "kind": "schedule.weekly_cleanup", "payload": {}})
        assert r["status"] == "handled" and "no scheduled job" in r["summary"] and len(fw.calls) == n
        kinds = [json.loads(l)["kind"] for l in (config.DELIVERIES / f"{RUN}.jsonl").read_text().splitlines()]
        assert kinds.count("schedule.daily_summary") == 2 and "schedule.weekly_cleanup" in kinds
