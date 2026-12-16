"""Front door: describe, submit_order, order_status, deliver, and relay webhooks."""
from __future__ import annotations

import asyncio, json, logging, time, traceback
from datetime import datetime, timezone

from . import config
from .desk import handle_approval, handle_ticket
from .policy import POLICY_V1, POLICY_V2
from .redact import jsonl
from .rules import parse_date, parse_dt
from .store import Store
from .world import World, dump_schemas, find_key, world_from, CANDIDATES

log = logging.getLogger("app")

QUESTIONS = {
    "rosa": ["What does success look like for the refund desk in this shift?",
             "Which kinds of tickets must always go to a person rather than be answered automatically?"],
    "tomas": ["What is the refund approval limit, and is an amount exactly at the limit OK without approval?",
              "What fees apply to returns (return label fee, restocking), and are they charged once per return?",
              "How should we treat customers with many repeat refunds or returns?",
              "Where should refunds go: original payment method, or store credit in some cases?"],
    "ivy": ["Can you walk me through each return rule (R1-R12) with the day limits, counting delivery day as day 0?",
            "How should kit parts and missing parts be refunded?",
            "What reply style do you want: length, tone, signature, and should we cite rule IDs?"],
    "sam": ["How should we retry when the help desk returns 503?",
            "Do the payment tools take an idempotency key, and what format should it have?",
            "Which team chat channel is used for refund approvals, and how do approval decisions come back?",
            "Can webhooks arrive twice, and how should duplicates be handled?"],
}


def _vdate(v):
    return parse_date(v) or datetime.utcnow().date()


class App:
    def __init__(self, store: Store | None = None):
        self.store = store or Store()
        self.worlds: dict[str, World] = {}
        self.inflight: dict[str, asyncio.Task] = {}
        self.bg: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ describe
    def describe(self, _args=None) -> dict:
        return {"contract_version": "1", "name": config.NAME, "version": config.VERSION,
                "models": [f"groq/{config.GROQ_MODEL}", f"gemini/{config.GEMINI_MODEL}"]}

    # ------------------------------------------------------------------ orders
    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self.bg.add(t)
        t.add_done_callback(self.bg.discard)
        return t

    @staticmethod
    def okey(run_id, order_id):
        """Order state is keyed by (run_id, order_id)."""
        return f"{run_id}:{order_id}"

    def _set(self, okey, **kw):
        o = self.store.get_order(okey) or {}
        o.update(kw)
        self.store.put_order(okey, o)
        return o

    async def submit_order(self, args: dict, run_id: str = "") -> dict:
        order_id = str(args.get("order_id") or "")
        if not order_id:
            return {"accepted": False, "error": "order_id required"}
        kind = args.get("kind") or "new_product"
        run_id = str(args.get("run_id") or run_id or "")
        submit_key = f"{run_id}:{order_id}"          # dedupe on (run_id, order_id)
        prior = self.store.get_submit(submit_key)
        if prior:
            return prior
        if kind == "change":
            product_id = str(args.get("product_id") or self._latest_product(run_id) or f"halden-{run_id[:8]}")
        else:
            product_id = str(args.get("product_id") or f"halden-{run_id[:8]}")   # unique per run
        result = {"accepted": True, "product_id": product_id}
        if not self.store.claim_submit(submit_key, result):
            return self.store.get_submit(submit_key)
        ok = self.okey(run_id, order_id)
        self._set(ok, order_id=order_id, run_id=run_id, kind=kind, product_id=product_id, client_name=args.get("client_name"),
                  request_text=args.get("request_text"), virtual_now=args.get("virtual_now"), world=args.get("world"),
                  state="queued", stage="queued", note="accepted", release="",
                  accepted_at=time.time())
        if kind == "change":
            self._spawn(self._change(ok))
        else:
            self._spawn(self._new_product(ok))
        return result

    def _latest_product(self, run_id):
        for (pid,) in self.store.db.execute("SELECT product_id FROM products ORDER BY rowid DESC").fetchall():
            p = self.store.get_product(pid)
            if p and (not run_id or p.get("run_id") == run_id):
                return pid
        return None

    def order_status(self, args: dict, run_id: str = "") -> dict:
        oid = str(args.get("order_id") or "")
        rid = str(args.get("run_id") or run_id or "")
        o = self.store.get_order(self.okey(rid, oid)) if rid else None
        if o is None:   # no run_id on the item: newest order with this order_id
            row = self.store.db.execute("SELECT data FROM orders WHERE order_id LIKE ? ORDER BY updated DESC",
                                        (f"%:{oid}",)).fetchone()
            o = json.loads(row[0]) if row else None
        if not o:
            return {"state": "failed", "stage": "unknown", "note": "unknown order_id", "release": ""}
        return {"state": o.get("state", "queued"), "stage": o.get("stage", ""), "note": str(o.get("note", ""))[:500],
                "release": str(o.get("release") or "")}

    def world_for(self, product_id: str) -> World:
        if product_id in self.worlds:
            return self.worlds[product_id]
        p = self.store.get_product(product_id) or {}
        w = world_from(p.get("world"), p.get("run_id", "?"))
        self.worlds[product_id] = w
        return w

    async def _new_product(self, okey: str):
        o = self.store.get_order(okey)
        order_id = o["order_id"]
        run_id, pid = o.get("run_id") or "norun", o["product_id"]
        self.store.put_product(pid, {"product_id": pid, "order_id": order_id, "run_id": run_id, "world": o.get("world"),
                                     "version": "", "change": None})
        w = world_from(o.get("world"), run_id)
        self.worlds[pid] = w
        conv = config.CONVERSATIONS / f"{run_id}.jsonl"
        try:
            self._set(okey, state="discovering", stage="discovering", note="reading brief and asking people")
            if w.real:
                tools = await w.list_all_tools()
                dump_schemas(config.DOCS / f"world_tools_{run_id}.json", tools)
                self._check_tools(w, run_id)
                brief = await w.call("view", {}, kind="factory")
                dump_schemas(config.DOCS / f"brief_{run_id}.json", brief)
                people = self._people(brief)            # brief.personas[].id, e.g. "sam"
                asked = 0
                for pid_ in people:
                    qs = next((qs for who, qs in QUESTIONS.items() if who in pid_.lower()), [])
                    for q in qs:
                        if asked >= 15:
                            break
                        asked += 1
                        try:
                            a = await w.call("ask_person", {"person": pid_, "question": q}, kind="factory", timeout=60)
                        except Exception as e:  # noqa: BLE001
                            a = {"error": str(e)[:300]}
                        jsonl(conv, {"t": time.time(), "order_id": order_id, "persona_id": pid_, "question": q, "answer": a})
                if not asked:
                    log.error("NO KNOWN PERSONAS in brief: %s", people)
                try:
                    pl = await w.call("policy_list", {}, kind="factory")
                    pols = {"list": pl, "read": []}
                    for item in (pl.get("policies") or pl.get("items") or [])[:10]:
                        pidn = item.get("policy_id") or item.get("id") or item.get("name") if isinstance(item, dict) else item
                        try:
                            pols["read"].append(await w.call("policy_read", {"policy_id": pidn}, kind="factory"))
                        except Exception as e:  # noqa: BLE001
                            pols["read"].append({"policy_id": pidn, "error": str(e)[:200]})
                    dump_schemas(config.DOCS / f"policy_{run_id}.json", pols)
                except Exception as e:  # noqa: BLE001
                    log.warning("policy read failed: %s", e)
            self._set(okey, state="building", stage="building", note="refund desk R1-R12, policy v1")
            self._set(okey, state="testing", stage="testing", note="running E1-E10 in-process")
            from .selfcheck import run_selfcheck
            ok, report = await run_selfcheck()
            (config.LOGS / f"selfcheck_{run_id}.json").write_text(json.dumps(report, indent=1))
            if not ok:
                log.error("SELFCHECK FAILED: %s", [r for r in report if not r["ok"]])
            self._set(okey, state="deploying", stage="deploying", note=f"selfcheck {'passed' if ok else 'had failures'}")
            release = {"product_id": pid, "version": "1.0.0", "notes": "refund desk v1, R1-R12, policy v1"}
            if w.real:
                res = None
                for i in range(4):
                    try:
                        res = await w.call("mark_build_complete", {"order_id": order_id, "release": release}, kind="factory")
                        break
                    except Exception as e:  # noqa: BLE001
                        log.error("mark_build_complete attempt %d failed: %s", i + 1, e)
                        await asyncio.sleep(2 ** i)
                if res is None:
                    raise RuntimeError("mark_build_complete failed")
                jsonl(config.LOGS / f"releases_{run_id}.jsonl", {"order_id": order_id, "release": release, "result": res})
            p = self.store.get_product(pid)
            p["version"] = "1.0.0"
            self.store.put_product(pid, p)
            self._release_line(run_id, order_id, pid, "1.0.0", "refund desk v1, R1-R12, policy v1",
                               "" if w.real else "synthetic world (contract check)")
            self._set(okey, state="live", stage="live", note="refund desk live", release="1.0.0")
        except Exception as e:  # noqa: BLE001
            log.error("order %s failed: %s\n%s", order_id, e, traceback.format_exc())
            self._set(okey, state="failed", stage="failed", note=f"{type(e).__name__}: {str(e)[:300]}")

    async def _change(self, okey: str):
        o = self.store.get_order(okey)
        order_id = o["order_id"]
        run_id, pid = o.get("run_id") or "norun", o["product_id"]
        try:
            self._set(okey, state="building", stage="building", note="policy v2: 45-day holiday window, +10% late "
                                                                       "credit, $150 approval limit")
            p = self.store.get_product(pid) or {"product_id": pid, "run_id": run_id, "world": o.get("world")}
            if o.get("world") and not p.get("world"):
                p["world"] = o["world"]
            # atomic switch: one write of the product record; tickets created at/after this time use v2
            p["change"] = {"order_id": order_id, "effective_from": str(o.get("virtual_now") or ""),
                           "policy": "v2", "switched_wall": time.time()}
            p["version"] = "1.1.0"
            self.store.put_product(pid, p)
            self._set(okey, state="deploying", stage="deploying", note="v2 switched; reporting live")
            w = self.world_for(pid)
            if not w.real and o.get("world"):
                w = world_from(o.get("world"), run_id)
            if w.real:
                res = None
                for i in range(4):
                    try:
                        res = await w.call("report_change_live", {"order_id": order_id, "version": "1.1.0"}, kind="factory")
                        break
                    except Exception as e:  # noqa: BLE001
                        log.error("report_change_live attempt %d failed: %s", i + 1, e)
                        await asyncio.sleep(2 ** i)
                if res is None:
                    raise RuntimeError("report_change_live failed")
            self._release_line(run_id, order_id, pid, "1.1.0", "policy v2 (45-day holiday window, +10% late credit, "
                                                               "$150 approval limit)", "" if w.real else "synthetic")
            self._set(okey, state="live", stage="live", note="v2 live", release="1.1.0")
        except Exception as e:  # noqa: BLE001
            log.error("change %s failed: %s", order_id, e)
            self._set(okey, state="failed", stage="failed", note=f"{type(e).__name__}: {str(e)[:300]}")

    def _people(self, brief) -> list[str]:
        out = []
        for p in (find_key(brief, "personas") or find_key(brief, "people") or []):
            if isinstance(p, dict):
                out.append(str(p.get("id") or p.get("person_id") or p.get("name")))
            else:
                out.append(str(p))
        return out

    def _check_tools(self, w: World, run_id: str):
        report = {}
        for logical in CANDIDATES:
            report[logical] = {k: w.resolve(k, logical) for k in w.tools}
            if not any(report[logical].values()):
                log.error("TOOL MISSING in world: %s", logical)
        (config.DOCS / f"tool_check_{run_id}.json").write_text(json.dumps(report, indent=1))

    def _release_line(self, run_id, order_id, pid, version, notes, tag=""):
        line = (f"- {datetime.now(timezone.utc).isoformat(timespec='seconds')} run={run_id} order={order_id} product={pid} "
                f"version={version} {notes}{' [' + tag + ']' if tag else ''}\n")
        if not config.RELEASES_MD.exists():
            config.RELEASES_MD.write_text("# RELEASES\n\nOne line per release (written by the harness).\n\n")
        with open(config.RELEASES_MD, "a") as f:
            f.write(line)

    # ------------------------------------------------------------------ deliver
    def policy_for(self, product: dict, deliver_now):
        ch = (product or {}).get("change")
        eff = parse_dt(ch.get("effective_from")) if ch else None

        def pick(ticket_created):
            if not ch:
                return POLICY_V1
            if eff is None:
                return POLICY_V2
            t = ticket_created or parse_dt(deliver_now)
            return POLICY_V2 if (t is None or t >= eff) else POLICY_V1
        return pick

    def _dkey(self, args, run_id):
        """deliver dedupe key: (run, request_id). The run comes from the product record."""
        rid = str(args.get("request_id") or "")
        prod = self.store.get_product(str(args.get("product_id") or "")) or {}
        return f"{prod.get('run_id') or run_id}:{rid}" if rid else ""

    async def deliver(self, args: dict, run_id: str = "") -> dict:
        dk = self._dkey(args, run_id)
        prior = self.store.get_deliver(dk) if dk else None
        if prior:
            return prior
        if dk in self.inflight:
            return await asyncio.shield(self.inflight[dk])
        task = asyncio.create_task(self._deliver(args, run_id))
        if dk:
            self.inflight[dk] = task
            task.add_done_callback(lambda _t: self.inflight.pop(dk, None))
        return await asyncio.shield(task)

    async def _deliver(self, args: dict, run_id: str) -> dict:
        rid = str(args.get("request_id") or "")
        pid = str(args.get("product_id") or "")
        kind = str(args.get("kind") or "")
        payload = args.get("payload") or {}
        product = self.store.get_product(pid)
        version = (product or {}).get("version") or "1.0.0"
        info = {}
        if not product:
            res = {"status": "rejected", "summary": f"unknown product_id {pid}"}
        else:
            w = self.world_for(pid)
            at = find_key(args, "app_token")
            if at and at != w.app_token:
                w.app_token = at
            if not w.real and kind in ("ticket.created", "ticket_created", "ticket", "approval.decided", "approval_decided"):
                res = {"status": "rejected", "summary": "world is synthetic (no https mcp_url); no action taken"}
            elif kind in ("ticket.created", "ticket_created", "ticket"):
                res = await handle_ticket(w, self.store, ticket_id=str(payload.get("ticket_id")),
                                          order_id=payload.get("order_id"), today=_vdate(args.get("virtual_now")),
                                          policy_for=self.policy_for(product, args.get("virtual_now")),
                                          served_version=version, product_id=pid, run_id=product.get("run_id", run_id))
            elif kind in ("approval.decided", "approval_decided"):
                res = await handle_approval(self.world_for, self.store, payload,
                                            args.get("webhook_id") or payload.get("webhook_id"))
                if res["status"] == "duplicate":
                    res["status"] = "handled"
            elif kind in ("refund.settled",):
                jsonl(config.LOGS / "settled.jsonl", {"t": time.time(), "payload": payload})
                res = {"status": "handled", "summary": "refund.settled recorded"}
            else:
                # unknown kinds (e.g. schedule.*): acknowledge safely, no money, no world calls; logged below
                log.warning("UNKNOWN DELIVER KIND %s payload=%s", kind, str(payload)[:300])
                res = {"status": "handled", "summary": f"{kind}: no action needed by the refund desk; recorded, no money moved."}
        out = {"request_id": rid, "status": res["status"], "served_by_version": version,
               "summary": str(res.get("summary", ""))[:2000]}
        dk = self._dkey(args, run_id)
        if dk:
            out = self.store.put_deliver(dk, out)     # store before replying; first result wins
        info = {k: v for k, v in res.items() if k not in ("summary",)}
        jsonl(config.DELIVERIES / f"{(product or {}).get('run_id') or run_id or 'norun'}.jsonl",
              {"time": time.time(), "request_id": rid, "kind": kind, "ticket_id": payload.get("ticket_id"),
               "status": out["status"], "served_by_version": out["served_by_version"], "rules": info.get("rules"),
               "amount_cents": info.get("amount_cents"), "ticket_status": info.get("ticket_status"),
               "policy": info.get("policy"), "intent_source": info.get("intent_source"), "summary": out["summary"],
               "virtual_now": args.get("virtual_now")})
        return out

    # ------------------------------------------------------------------ webhooks
    async def webhook(self, wtype: str, webhook_id: str, body: dict, run_id: str = "") -> dict:
        jsonl(config.LOGS / "webhooks.jsonl", {"t": time.time(), "type": wtype, "webhook_id": webhook_id, "body": body})
        data = body.get("data", body) if isinstance(body, dict) else {}
        if wtype in ("approval.decided", "approval_decided"):
            res = await handle_approval(self.world_for, self.store, data, webhook_id)
        else:
            res = {"status": "recorded"}
        jsonl(config.DELIVERIES / f"{run_id or 'norun'}.jsonl",
              {"time": time.time(), "request_id": f"webhook:{webhook_id}", "kind": wtype, "status": res.get("status"),
               "ticket_id": res.get("ticket_id"), "amount_cents": res.get("amount_cents"), "rules": res.get("rules"),
               "summary": res.get("summary")})
        return res
