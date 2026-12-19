"""Front door: describe, submit_order, order_status, deliver, and relay webhooks."""
from __future__ import annotations

import asyncio, dataclasses, json, logging, re, time, traceback
from pathlib import Path
from datetime import datetime, timezone

from . import config
from .desk import handle_approval, handle_ticket
from . import deploy
from .policy import POLICY_V1, POLICY_V2, Policy
from .redact import jsonl
from .rules import parse_date, parse_dt, shop_date
from .store import Store
from .world import World, dump_schemas, find_key, world_from, CANDIDATES

log = logging.getLogger("app")

def _vdate(v):
    """Shop-local (US Eastern) date of a virtual_now timestamp; the desk prefers the ticket's opening date."""
    return shop_date(v) or parse_date(v) or datetime.now(timezone.utc).date()


DISCOVERY_DEADLINE_S = 240.0   # discovery budget: run 3 took 229 s (26 questions), run 2 302 s (38); then build anyway
DISCOVERY_GRACE_S = 30.0       # hard cut after deadline + grace if discovery itself does not stop
BUILD_WATCHDOG_S = 420.0       # order accepted -> mark_build_complete; past this, release 1.0.0 on a fresh connection
RELEASE_FALLBACK_S = 300.0     # the watchdog's own release attempt gets this long
CHANGE_BUILD_S = 35.0         # change-over: mold 1.1.0 + product v1.1.0 + gate must release within this, else builtin
CHANGE_WAIT_S = 40.0          # a ticket delivery waits at most this long for an in-progress switch (watchdog is 50 s)
STAGES_TIMEOUT_S = 150.0       # stage loop for one version: examiner (2-4 model calls, generic engine only) + repo,
                               # tests, gate; the loop alone measured ~1-2 s offline
MOLD_TIMEOUT_S = 90.0          # mold extraction after discovery (4 model calls, ~30 s measured on run 3)

V2_FIELDS = ("holiday_full_refund_days", "late_credit_bonus_pct", "approval_limit_cents")   # set by the change order


def apply_overrides(base, overrides: dict, is_v2: bool):
    """Discovery overrides on top of a policy. The change order's own fields win for v2."""
    ov = {k: v for k, v in (overrides or {}).items() if not (is_v2 and k in V2_FIELDS)}
    if not is_v2 and "full_refund_days" in ov and "holiday_full_refund_days" not in ov:
        ov["holiday_full_refund_days"] = ov["full_refund_days"]
    return dataclasses.replace(base, **ov) if ov else base


def product_slug(args: dict, run_id: str) -> str:
    """<client name>-<run id[:8]>, e.g. larkspur-pantry-01a2b3c4 (was hard-coded halden-<run>)."""
    name = re.sub(r"[^a-z0-9]+", "-", str(args.get("client_name") or "product").lower()).strip("-")[:40] or "product"
    return f"{name}-{run_id[:8] or 'norun'}"


def _planted_bugs(pid: str) -> None:
    """Plant the generic engine's known bugs in temp clones of the product and record which hidden checks catch
    them (scripts/planted_bugs.py). Never fatal."""
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location("planted_bugs", config.ROOT / "scripts" / "planted_bugs.py")
        pb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pb)
        pb.main(pid)
        rows = [json.loads(x) for x in (config.LEDGER / f"planted_bugs_{pid}.jsonl").read_text().splitlines()]
        missed = [x["bug"] for x in rows if not x.get("caught")]
        (log.error if missed else log.info)("PLANTED BUGS %s: %d/%d caught%s", pid, len(rows) - len(missed),
                                            len(rows), f"; MISSED {missed}" if missed else "")
    except Exception as e:  # noqa: BLE001
        log.error("PLANTED BUGS %s failed: %s: %s", pid, type(e).__name__, str(e)[:200])


class App:
    def __init__(self, store: Store | None = None):
        self.store = store or Store()
        self.worlds: dict[str, World] = {}
        self.switching: dict[str, asyncio.Event] = {}     # product_id -> set when its change-over switch is done
        self.inflight: dict[str, asyncio.Task] = {}
        self.watchdogged: set[str] = set()   # deliver keys answered "deferred" by the relay watchdog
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
            product_id = str(args.get("product_id") or self._latest_product(run_id) or product_slug(args, run_id))
        else:
            product_id = str(args.get("product_id") or product_slug(args, run_id))   # unique per run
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
        """Build watchdog: the build (discovery -> selfcheck -> mark_build_complete) gets BUILD_WATCHDOG_S. If it has
        not released by then it is cancelled and v1.0.0 is released on a FRESH factory connection, logged as
        BUILD WATCHDOG (run 3: the build hung ~42 min and needed a one-off recovery script)."""
        o = self.store.get_order(okey)
        order_id = o["order_id"]
        run_id, pid = o.get("run_id") or "norun", o["product_id"]
        from . import budget
        budget.set_run(run_id)                  # model calls of this build count against this run's budget
        self.store.put_product(pid, {"product_id": pid, "order_id": order_id, "run_id": run_id, "world": o.get("world"),
                                     "version": "", "change": None})
        w = world_from(o.get("world"), run_id)
        w.live_locked = w.real        # phase 1: practice copy only until mark_build_complete (_release_v1 unlocks)
        self.worlds[pid] = w
        self._export_order(okey)
        try:
            await asyncio.wait_for(self._build_v1(okey, w), BUILD_WATCHDOG_S)
            return
        except asyncio.TimeoutError:
            reason = f"build not released after {BUILD_WATCHDOG_S:.0f} s (stage {self.store.get_order(okey).get('stage')})"
            log.error("BUILD WATCHDOG %s: %s; releasing 1.0.0 on a fresh factory connection", order_id, reason)
            jsonl(config.LOGS / f"build_watchdog_{run_id}.jsonl", {"t": time.time(), "order_id": order_id,
                                                                     "reason": reason, "fallback": "release 1.0.0"})
        except Exception as e:  # noqa: BLE001
            log.error("order %s failed: %s\n%s", order_id, e, traceback.format_exc())
            self._set(okey, state="failed", stage="failed", note=f"{type(e).__name__}: {str(e)[:300]}")
            return
        if w.real:
            w._retire("factory")          # the stuck connection is closed later by its own owner task
        try:
            await asyncio.wait_for(self._release_v1(okey, w, fallback=reason), RELEASE_FALLBACK_S)
        except Exception as e:  # noqa: BLE001  (incl. TimeoutError)
            log.error("BUILD WATCHDOG fallback for %s failed: %s", order_id, e)
            self._set(okey, state="failed", stage="failed", note=f"watchdog fallback failed: {type(e).__name__}")

    async def _discover(self, okey: str, w: World):
        """Discovery phase. Never fails the build: errors and the deadline are logged and the build goes on."""
        o = self.store.get_order(okey)
        order_id, run_id, pid = o["order_id"], o.get("run_id") or "norun", o["product_id"]
        self._set(okey, state="discovering", stage="discovering", note="reading brief and asking people")
        if not w.real:
            return
        try:
            tools = await w.list_all_tools()
            dump_schemas(config.DOCS / f"world_tools_{run_id}.json", tools)
            self._check_tools(w, run_id)
            brief = await w.call("view", {}, kind="factory")
            dump_schemas(config.DOCS / f"brief_{run_id}.json", brief)
            people = self._people(brief)            # brief.personas[].id: rosa, tomas, ivy, sam
            p0 = self.store.get_product(pid) or {"product_id": pid}
            p0["shop"] = str(find_key(brief, "scenario") and (find_key(brief, "scenario") or {}).get("id") or "")
            self.store.put_product(pid, p0)
            from . import shops
            w.max_questions = shops.max_questions(p0["shop"])     # hard cap on ask_person for this order
            log.info("SHOP %s: engine %s, time zone %s, at most %d questions", p0["shop"], self.engine_for(p0),
                     shops.timezone_name(p0["shop"]) or "from the mold", w.max_questions)
            if self.engine_for(p0) == "halden":
                # Halden: the hand-tested question list (runs 2-3, scored 100) and its parameter overrides
                from .discovery import run_discovery
                disc_coro = run_discovery(w, run_id, order_id, brief if isinstance(brief, dict) else {}, people,
                                          POLICY_V1, deadline_s=DISCOVERY_DEADLINE_S)
            else:
                # any other shop: questions planned from the brief, roles, suggested questions and policy sections
                from .discovery_generic import run_generic_discovery
                disc_coro = run_generic_discovery(w, run_id, order_id, brief if isinstance(brief, dict) else {},
                                                  deadline_s=DISCOVERY_DEADLINE_S, max_questions=w.max_questions)
            # soft deadline inside discovery (keeps the answers so far); hard cut here as a backstop
            disc = await asyncio.wait_for(disc_coro, DISCOVERY_DEADLINE_S + DISCOVERY_GRACE_S)
        except asyncio.TimeoutError:
            log.error("DISCOVERY CUT (hard): no result after %.0f s; building with the written policy, no overrides",
                      DISCOVERY_DEADLINE_S + DISCOVERY_GRACE_S)
            self._set(okey, note="discovery cut at the deadline; policy v1 without overrides")
            return
        except Exception as e:  # noqa: BLE001
            log.error("DISCOVERY FAILED (%s: %s); building with the written policy, no overrides",
                      type(e).__name__, str(e)[:300])
            self._set(okey, note=f"discovery failed ({type(e).__name__}); policy v1 without overrides")
            return
        p = self.store.get_product(pid)
        p["overrides"] = disc["overrides"]
        p["discovery_gaps"] = disc["not_implemented"]
        p["shop"] = str(find_key(brief, "scenario") and (find_key(brief, "scenario") or {}).get("id") or "")
        self.store.put_product(pid, p)
        try:     # a model reads the logged answers into the mold; bounded so it never holds the release back
            await asyncio.wait_for(self._write_mold(pid), MOLD_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.error("MOLD TIMEOUT for %s after %.0f s; building without a fresh mold", pid, MOLD_TIMEOUT_S)
        self._set(okey, note=f"asked {disc['asked']} questions{' (cut at deadline)' if disc.get('cut') else ''}; "
                             f"overrides {disc['overrides'] or 'none'}")

    async def _build_v1(self, okey: str, w: World):
        run_id = self.store.get_order(okey).get("run_id") or "norun"
        await self._discover(okey, w)
        pid = self.store.get_order(okey)["product_id"]
        p = self.store.get_product(pid) or {}
        if w.real and self.engine_for(p) == "generic":
            # phase 1: smoke tests on the PRACTICE copy (factory token) only, then practice_reset; never fatal
            from zoneinfo import ZoneInfo
            from . import practice, shops
            tzn = shops.timezone_name(p.get("shop"))
            self._set(okey, state="testing", stage="testing", note="smoke tests on the practice copy")
            mp = config.MOLDS / pid / "mold.json"
            try:
                mold = json.loads(mp.read_text()) if mp.exists() else None
            except ValueError:
                mold = None
            rec = await practice.smoke_bounded(w, run_id, ZoneInfo(tzn) if tzn else None, mold)
            if rec and rec.get("findings"):          # build findings, not a failure: the build goes on
                p = self.store.get_product(pid) or {"product_id": pid}
                p["build_findings"] = rec["findings"]
                self.store.put_product(pid, p)
                self._set(okey, note=f"practice writes: {len(rec['findings'])} build findings "
                                     f"(ledger/practice_{run_id}.jsonl)")
        self._set(okey, state="building", stage="building", note="refund desk R1-R12, policy v1")
        self._set(okey, state="testing", stage="testing", note="running E1-E10 in-process")
        from . import selfcheck
        ok, report = await selfcheck.run_selfcheck()
        (config.LOGS / f"selfcheck_{run_id}.json").write_text(json.dumps(report, indent=1))
        if not ok:
            log.error("SELFCHECK FAILED: %s", [r for r in report if not r["ok"]])
        self._set(okey, state="deploying", stage="deploying", note=f"selfcheck {'passed' if ok else 'had failures'}")
        await self._factory_version(okey, "1.0.0")
        await self._release_v1(okey, w)

    async def _factory_version(self, okey: str, version: str, change: dict | None = None) -> dict | None:
        """Product repo + ledger + gate for one version (step 5/6). Bounded and never fatal: Sim Hours customers
        are served by the harness desk whatever happens here; the outcome is logged and kept in the order note."""
        from . import stages
        o = self.store.get_order(okey)
        pid, run_id = o["product_id"], o.get("run_id") or "norun"
        mp = config.MOLDS / pid / "mold.json"
        if not mp.exists():
            log.error("FACTORY SKIPPED %s v%s: no mold", pid, version)
            return None
        try:
            from . import gate as G
            gate = G.gate_or_none()
        except Exception:  # noqa: BLE001
            gate = None
        engine = self.engine_for(self.store.get_product(pid) or {"product_id": pid})
        examine = None
        if engine == "generic" and gate is not None:
            from .examiner import write_checks as examine        # hidden checks written before the build
        try:
            r = await asyncio.wait_for(stages.build_version(product_id=pid, run_id=run_id, version=version,
                                                            mold=json.loads(mp.read_text()), change=change, gate=gate,
                                                            examine=examine, engine=engine),
                                       STAGES_TIMEOUT_S)
            from . import ledger as L
            L.write_totals(pid)
            msg = (f"product v{version} {'released' if r['released'] else 'NOT released'} at {r['commit'][:12]}; "
                   f"tests {r['evaluate']['summary']}; gate {((r.get('gate') or {}).get('summary')) or 'none'}")
            (log.info if r["released"] else log.error)("FACTORY %s: %s", pid, msg)
            p = self.store.get_product(pid) or {}
            p.setdefault("factory", {})[version] = {"released": r["released"], "commit": r["commit"]}
            self.store.put_product(pid, p)
            if r["released"] and engine == "generic" and gate is not None:
                # planted-bug record for this product (ledger/planted_bugs_<pid>.*), off the delivery path
                t = asyncio.create_task(asyncio.to_thread(_planted_bugs, pid))
                self._bg = getattr(self, "_bg", set())
                self._bg.add(t)
                t.add_done_callback(self._bg.discard)
            return r
        except Exception as e:  # noqa: BLE001  (incl. TimeoutError)
            log.error("FACTORY FAILED %s v%s: %s: %s", pid, version, type(e).__name__, str(e)[:300])
            return None

    async def _release_v1(self, okey: str, w: World, fallback: str = ""):
        """mark_build_complete for 1.0.0 (at most once per order), then record it."""
        o = self.store.get_order(okey)
        if o.get("release"):
            return
        order_id, run_id, pid = o["order_id"], o.get("run_id") or "norun", o["product_id"]
        p = self.store.get_product(pid) or {}
        if not deploy.slot_for(p, "1.0.0"):
            ov = p.get("overrides") or {}
            slot = self._slot_or_builtin(pid, p, "1.0.0", apply_overrides(POLICY_V1, ov, False))
            self.store.put_product(pid, deploy.install(p, slot))
        slot = deploy.slot_for(self.store.get_product(pid), "1.0.0")
        served = f"commit {slot['commit'][:12]} (tag v1.0.0)" if slot.get("commit") else "harness builtin policy"
        notes = f"refund desk v1, R1-R12, policy v1, served from {served}" + (" (watchdog fallback)" if fallback else "")
        release = {"product_id": pid, "version": "1.0.0", "notes": notes}
        if w.real:
            res = None
            try:
                for i in range(4):
                    try:
                        res = await w.call("mark_build_complete", {"order_id": order_id, "release": release},
                                           kind="factory")
                        break
                    except Exception as e:  # noqa: BLE001
                        log.error("mark_build_complete attempt %d failed: %s", i + 1, e)
                        if "already" in str(e).lower():     # a cancelled earlier attempt did land
                            res = {"note": "already complete", "error": str(e)[:300]}
                            break
                        await asyncio.sleep(2 ** i)
            finally:
                w.live_locked = False     # build over: the live copy may be used (never left locked: serving goes on)
            if res is None:
                raise RuntimeError("mark_build_complete failed")
            jsonl(config.LOGS / f"releases_{run_id}.jsonl", {"order_id": order_id, "release": release, "result": res,
                                                              "fallback": fallback or None})
        p = self.store.get_product(pid)
        p["version"] = "1.0.0"
        self.store.put_product(pid, p)
        log.info("RELEASES.md is written only after the product repo is pushed to a public remote (releases.py)")
        self._set(okey, state="live", stage="live", note="refund desk live" + (f"; {fallback}" if fallback else ""),
                  release="1.0.0")

    def _slot_or_builtin(self, pid: str, p: dict, version: str, builtin: Policy, reason: str = "") -> dict:
        """The released tag's slot, or the harness's builtin policy with the reason it is not the tag."""
        if (p.get("factory") or {}).get(version, {}).get("released"):
            try:
                slot = deploy.load_slot(pid, version)
                log.info("SLOT LOADED %s v%s from tag %s commit %s", pid, version, slot["tag"], slot["commit"][:12])
                return slot
            except Exception as e:  # noqa: BLE001
                reason = f"tag v{version} not loadable: {e}"
        reason = reason or f"factory did not release v{version}"
        log.error("SLOT BUILTIN %s v%s: %s", pid, version, reason)
        return deploy.builtin_slot(builtin, reason)

    async def _change(self, okey: str):
        """Blue-green change-over: build + gate v1.1.0, load it beside v1.0.0, switch with one write, report live.
        Ticket deliveries for this product wait (bounded) for the switch, so none is served by the old version
        after the change took effect."""
        o = self.store.get_order(okey)
        order_id = o["order_id"]
        run_id, pid = o.get("run_id") or "norun", o["product_id"]
        from . import budget
        budget.set_run(run_id)
        ev = self.switching[pid] = asyncio.Event()
        try:
            self._set(okey, state="building", stage="building", note="change order: building v1.1.0 beside v1.0.0")
            p = self.store.get_product(pid) or {"product_id": pid, "run_id": run_id, "world": o.get("world")}
            if o.get("world") and not p.get("world"):
                p["world"] = o["world"]
            if not deploy.slot_for(p, "1.0.0"):   # the version being replaced must be a slot, kept for old tickets
                p = deploy.install(p, self._slot_or_builtin(
                    pid, p, "1.0.0", apply_overrides(POLICY_V1, p.get("overrides") or {}, False)))
            eff = str(o.get("virtual_now") or "")
            p["change"] = {"order_id": order_id, "effective_from": eff, "policy": "v2", "state": "building",
                           "requested_wall": time.time()}
            self.store.put_product(pid, p)
            self._export_order(okey)
            slot = await self._change_slot(okey, pid)
            # the atomic switch: one write of the product record (new slot beside the old, live pointer moved)
            p = deploy.install(self.store.get_product(pid), slot, effective_from=eff, change_id=order_id)
            p["change"] = {**p["change"], "state": "switched", "switched_wall": time.time(),
                           "slot_source": slot["source"], "commit": slot.get("commit")}
            self.store.put_product(pid, p)
            ev.set()
            log.info("SWITCH %s 1.0.0 -> 1.1.0 (%s %s), effective from %s", pid, slot["source"],
                     (slot.get("commit") or "")[:12] or slot.get("reason"), eff)
            self._set(okey, state="deploying", stage="deploying", note=f"v1.1.0 switched ({slot['source']}); reporting live")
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
            self._set(okey, state="live", stage="live", note="v2 live", release="1.1.0")
        except Exception as e:  # noqa: BLE001
            log.error("change %s failed: %s", order_id, e)
            self._set(okey, state="failed", stage="failed", note=f"{type(e).__name__}: {str(e)[:300]}")
        finally:
            ev.set()                     # never leave deliveries waiting

    async def _change_slot(self, okey: str, pid: str) -> dict:
        """Mold 1.1.0 + product v1.1.0 + gate within CHANGE_BUILD_S -> the tag's slot. Slower: the builtin v2 slot
        now, and the build continues; when it releases later, a second switch moves serving onto the tag."""
        o = self.store.get_order(okey)
        ov = (self.store.get_product(pid) or {}).get("overrides") or {}
        builtin = apply_overrides(POLICY_V2, ov, True)
        work = asyncio.ensure_future(self._change_factory(okey))
        try:
            await asyncio.wait_for(asyncio.shield(work), CHANGE_BUILD_S)
        except asyncio.TimeoutError:
            reason = f"factory did not release v1.1.0 within {CHANGE_BUILD_S:.0f} s"
            self._spawn(self._late_slot(work, pid, "1.1.0", str(o.get("virtual_now") or ""), o["order_id"]))
            return self._slot_or_builtin(pid, {}, "1.1.0", builtin, reason)
        p = self.store.get_product(pid) or {}
        if not self._change_understood(pid):
            return self._slot_or_builtin(pid, {}, "1.1.0", builtin,
                                         "mold 1.1.0 took no field from the change order (change not understood)")
        return self._slot_or_builtin(pid, p, "1.1.0", builtin)

    def _change_understood(self, pid: str) -> bool:
        try:
            m = json.loads((config.MOLDS / pid / "mold.json").read_text())
            return any(str(f.get("source", "")).startswith("change_order:")
                       for f in (m["versions"].get("1.1.0") or {}).get("fields", {}).values())
        except Exception:  # noqa: BLE001
            return False

    async def _late_slot(self, work, pid: str, version: str, eff: str, change_id: str):
        """A build that missed the change-over budget: if it releases, switch from the builtin slot to the tag."""
        try:
            await work
        except Exception:  # noqa: BLE001
            return
        p = self.store.get_product(pid) or {}
        if not (p.get("factory") or {}).get(version, {}).get("released") or not self._change_understood(pid):
            log.error("LATE BUILD %s v%s not released or change not understood: builtin slot stays", pid, version)
            return
        try:
            slot = deploy.load_slot(pid, version)
        except Exception as e:  # noqa: BLE001
            log.error("LATE BUILD %s v%s not loadable (%s): builtin slot stays", pid, version, e)
            return
        p = self.store.get_product(pid)
        prev = (p.get("serving") or {}).get("previous")
        p = deploy.install(p, slot, effective_from=eff, change_id=change_id)
        if prev:
            p["serving"]["previous"], p["serving"]["effective_from"] = prev, eff     # same version: keep v1 for old tickets
        self.store.put_product(pid, p)
        log.info("SWITCH %s v%s builtin -> tag %s commit %s (late build)", pid, version, slot["tag"], slot["commit"][:12])

    def _export_order(self, okey: str) -> Path:
        """Order text as a file (order fields only: never the world or its tokens), so the mold can cite it."""
        o = self.store.get_order(okey)
        name = "change_order" if o.get("kind") == "change" else "order"
        path = config.DOCS / f"{name}_{o.get('run_id') or 'norun'}.json"
        rec = {k: o.get(k) for k in ("run_id", "order_id", "kind", "product_id", "client_name", "virtual_now",
                                     "request_text")}
        path.write_text(json.dumps(rec, indent=1) + "\n")
        return path

    async def _write_mold(self, pid: str, ask_model=None):
        """(Re)build molds/<product>/mold.yaml from the logged files with the generic builder (a model proposes,
        code verifies every citation). Never fails the build: problems are logged."""
        from . import mold as M
        try:
            p = self.store.get_product(pid) or {}
            run_id = p.get("run_id") or "norun"
            conv = config.CONVERSATIONS / f"{run_id}.jsonl"
            if not conv.exists():
                log.error("MOLD NOT BUILT for %s: no conversation log %s", pid, conv.name)
                return None
            opt = lambda q: q if q.exists() else None   # noqa: E731
            prior = config.MOLDS / pid / "mold.json"
            try:
                frozen = json.loads(prior.read_text()) if prior.exists() else None
            except ValueError:
                frozen = None
            if frozen and frozen.get("run_id") != run_id:
                frozen = None
            m = await M.build_mold(pid, run_id, conv, opt(config.DOCS / f"brief_{run_id}.json"),
                                   opt(config.DOCS / f"change_order_{run_id}.json"),
                                   opt(config.DOCS / f"order_{run_id}.json"), ask_model=ask_model,
                                   shop=p.get("shop") or "", frozen=frozen)
            errs = M.check_mold(m)
            if errs:
                log.error("MOLD CHECK %s: %s", pid, errs)
            path = M.write_mold(m, config.MOLDS / pid)
            log.info("mold written: %s (%d open questions, %d rejected proposals)", path, len(m["open_questions"]),
                     len(m["rejected_proposals"]))
            return path
        except Exception as e:  # noqa: BLE001
            log.error("MOLD FAILED for %s: %s: %s", pid, type(e).__name__, str(e)[:300])
            return None

    async def _change_factory(self, okey: str):
        """After the switch (never before it): rebuild the mold with the change order, then product v1.1.0."""
        o = self.store.get_order(okey)
        await self._write_mold(o["product_id"])
        await self._factory_version(okey, "1.1.0", change={k: o.get(k) for k in ("order_id", "request_text",
                                                                                  "virtual_now")})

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

    # ------------------------------------------------------------------ deliver
    def engine_for(self, product: dict) -> str:
        """'halden' (hand-tested deterministic engine) or 'generic' (model plan + code validation), by the brief's
        scenario id in config/engines.json; a product whose scenario is unknown but whose client is Halden keeps
        the Halden engine. Recorded on the product the first time."""
        if product.get("engine"):
            return product["engine"]
        try:
            conf = json.loads((config.ROOT / "config" / "engines.json").read_text())
        except Exception:  # noqa: BLE001
            conf = {"by_scenario": {"halden-trail": "halden"}, "default": "generic"}
        shop = str(product.get("shop") or "")
        if shop in conf.get("by_scenario", {}):
            eng, why = conf["by_scenario"][shop], f"scenario {shop}"
        elif not shop and "halden" in (str(product.get("client_name") or "") + str(product.get("product_id"))).lower():
            eng, why = "halden", "scenario unknown; Halden client"
        else:
            eng, why = conf.get("default", "generic"), f"scenario {shop or 'unknown'} has no hand-tested engine"
        product["engine"], product["engine_reason"] = eng, why
        if product.get("product_id"):
            p = self.store.get_product(product["product_id"]) or {}
            p.update(engine=eng, engine_reason=why)
            self.store.put_product(product["product_id"], p)
        log.info("ENGINE %s: %s (%s)", product.get("product_id"), eng, why)
        return eng

    def policy_for(self, product: dict, deliver_now):
        """The slot that serves a ticket: tickets opened (UTC, offset applied) before the change's effective time
        get the previous slot, all others the live one. Products from before blue-green use the old v1/v2 pick."""
        sv = (product or {}).get("serving")
        if sv and sv.get("live"):
            live = deploy.policy_of(sv["slots"][sv["live"]])
            prev = deploy.policy_of(sv["slots"][sv["previous"]]) if sv.get("previous") in sv["slots"] else None
            eff = parse_dt(sv.get("effective_from")) if sv.get("effective_from") else None

            def pick_slot(ticket_created):
                if prev is None or eff is None:
                    return live
                t = ticket_created or parse_dt(deliver_now)
                return live if (t is None or t >= eff) else prev
            return pick_slot
        ch = (product or {}).get("change")
        eff = parse_dt(ch.get("effective_from")) if ch else None
        ov = (product or {}).get("overrides") or {}
        v1, v2 = apply_overrides(POLICY_V1, ov, False), apply_overrides(POLICY_V2, ov, True)

        def pick(ticket_created):
            if not ch:
                return v1
            if eff is None:
                return v2
            t = ticket_created or parse_dt(deliver_now)
            return v2 if (t is None or t >= eff) else v1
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
        task = asyncio.create_task(self._deliver(args, run_id, time.time()))
        if dk:
            self.inflight[dk] = task
            task.add_done_callback(lambda _t: self.inflight.pop(dk, None))
        return await asyncio.shield(task)

    async def _deliver(self, args: dict, run_id: str, t_start: float | None = None) -> dict:
        rid = str(args.get("request_id") or "")
        pid = str(args.get("product_id") or "")
        kind = str(args.get("kind") or "")
        payload = args.get("payload") or {}
        ev = self.switching.get(pid)
        if ev is not None and not ev.is_set() and kind in ("ticket.created", "ticket_created", "ticket"):
            try:                                   # a change-over is switching: serve with the switched record
                await asyncio.wait_for(ev.wait(), CHANGE_WAIT_S)
            except asyncio.TimeoutError:
                log.error("DELIVER %s waited %.0f s for the switch; served by the live slot", rid, CHANGE_WAIT_S)
        product = self.store.get_product(pid)
        version = (product or {}).get("version") or "1.0.0"
        info = {}
        from . import routing
        calls = routing.begin()           # model calls made while this delivery is handled (for its ledger entry)
        from . import budget
        budget.set_run((product or {}).get("run_id") or run_id)       # this run's model budget
        if not product:
            res = {"status": "rejected", "summary": f"unknown product_id {pid}"}
        else:
            w = self.world_for(pid)
            at = find_key(args, "app_token")
            if at and at != w.app_token:
                w.app_token = at
            if not w.real and kind in ("ticket.created", "ticket_created", "ticket", "approval.decided", "approval_decided"):
                res = {"status": "rejected", "summary": "world is synthetic (no https mcp_url); no action taken"}
            elif kind in ("ticket.created", "ticket_created", "ticket") and self.engine_for(product) == "generic":
                from .generic_desk import handle_ticket_generic
                res = await handle_ticket_generic(w, self.store, ticket_id=str(payload.get("ticket_id")),
                                                  product=product, version=version,
                                                  run_id=product.get("run_id", run_id),
                                                  virtual_now=args.get("virtual_now"))
            elif kind in ("ticket.created", "ticket_created", "ticket"):
                res = await handle_ticket(w, self.store, ticket_id=str(payload.get("ticket_id")),
                                          order_id=payload.get("order_id"), today=_vdate(args.get("virtual_now")),
                                          policy_for=self.policy_for(product, args.get("virtual_now")),
                                          served_version=version, product_id=pid, run_id=product.get("run_id", run_id))
            elif kind in ("approval.decided", "approval_decided"):
                res = await handle_approval(self.world_for, self.store, payload,
                                            args.get("webhook_id") or payload.get("webhook_id"),
                                            product.get("run_id", run_id))
                if res["status"] == "duplicate":
                    res["status"] = "handled"
            elif kind in ("refund.settled",):
                jsonl(config.LOGS / "settled.jsonl", {"t": time.time(), "payload": payload})
                res = {"status": "handled", "summary": "refund.settled recorded"}
            elif kind.startswith("schedule."):
                from .schedule import handle_schedule
                res = await handle_schedule(w, kind, payload, product_id=pid, run_id=product.get("run_id") or run_id,
                                            virtual_now=args.get("virtual_now"),
                                            shop=str(product.get("shop") or product.get("client") or ""),
                                            store=self.store)
            else:
                # unknown kinds: acknowledge safely, no money, no world calls; logged below
                log.warning("UNKNOWN DELIVER KIND %s payload=%s", kind, str(payload)[:300])
                res = {"status": "handled", "summary": f"{kind}: no action needed by the refund desk; recorded, no money moved."}
        version = res.get("policy_version") or version          # the slot that actually decided this ticket
        slot = deploy.slot_for(product or {}, version) or {}
        served = {"served_by_commit": slot.get("commit"), "served_by_source": slot.get("source"),
                  "served_by_tag": slot.get("tag")}
        real = {"request_id": rid, "status": res["status"], "served_by_version": version,
                "summary": str(res.get("summary", ""))[:2000]}
        dk = self._dkey(args, run_id)
        out = self.store.put_deliver(dk, real) if dk else real   # store before replying; first result wins
        late = dk in self.watchdogged
        if late:
            log.error("WATCHDOG DEFERRED %s finished in background: real status %s, rules %s, amount %s; "
                      "answered %s (first answer kept)", payload.get("ticket_id") or rid, res["status"],
                      res.get("rules"), res.get("amount_cents"), out["status"])
            self.watchdogged.discard(dk)
        info = {k: v for k, v in res.items() if k not in ("summary",)}
        jsonl(config.DELIVERIES / f"{(product or {}).get('run_id') or run_id or 'norun'}.jsonl",
              {"time": time.time(), "request_id": rid, "kind": kind, "ticket_id": payload.get("ticket_id"),
               "status": real["status"], "answered_status": out["status"], "watchdog_deferred": late,
               "elapsed_s": round(time.time() - t_start, 1) if t_start else None,
               "served_by_version": real["served_by_version"], **served, "rules": info.get("rules"),
               "amount_cents": info.get("amount_cents"), "ticket_status": info.get("ticket_status"),
               "policy": info.get("policy"), "intent_source": info.get("intent_source"), "summary": real["summary"],
               "engine": info.get("engine") or (product or {}).get("engine"),
               "plan_problems": info.get("plan_problems"), "injection": info.get("injection"),
               "virtual_now": args.get("virtual_now")})
        if product:
            self._ledger_delivery(pid, product, version, rid, kind, real["status"], calls,
                                  time.time() - t_start if t_start else 0.0, payload.get("ticket_id"), served)
        return out

    def _ledger_delivery(self, pid, product, version, rid, kind, status, calls, elapsed, ticket_id, served=None):
        """One ledger entry per delivery: the version that served it, its model calls (tokens, cost) and time."""
        try:
            from .ledger import Ledger
            from .routing import summarise
            sm = summarise(calls)
            ch = (product.get("change") or {}).get("order_id") if version != "1.0.0" else None
            Ledger(pid).add(run_id=product.get("run_id") or "norun", version=version, change=ch, stage="deliver",
                            model=sm["model"], tokens_in=sm["tokens_in"], tokens_out=sm["tokens_out"],
                            list_price_usd=sm["list_price_usd"], billed_usd=sm["billed_usd"], time_s=elapsed, request_id=rid, kind=kind, status=status,
                            ticket_id=ticket_id, model_calls=sm["model_calls"], model_errors=sm["model_errors"],
                            commit=(served or {}).get("served_by_commit"),
                            served_by_source=(served or {}).get("served_by_source"),
                            note=f"{kind} {status}")
            from .ledger import write_totals
            write_totals(pid)                       # totals are recomputed, never left stale
        except Exception as e:  # noqa: BLE001  (a record must never break a delivery)
            log.error("LEDGER DELIVERY RECORD FAILED %s: %s", rid, e)

    # ------------------------------------------------------------------ webhooks
    async def webhook(self, wtype: str, webhook_id: str, body: dict, run_id: str = "") -> dict:
        jsonl(config.LOGS / "webhooks.jsonl", {"t": time.time(), "type": wtype, "webhook_id": webhook_id, "body": body})
        data = body.get("data", body) if isinstance(body, dict) else {}
        if wtype in ("approval.decided", "approval_decided"):
            res = await handle_approval(self.world_for, self.store, data, webhook_id, run_id)
        else:
            res = {"status": "recorded"}
        jsonl(config.DELIVERIES / f"{run_id or 'norun'}.jsonl",
              {"time": time.time(), "request_id": f"webhook:{webhook_id}", "kind": wtype, "status": res.get("status"),
               "ticket_id": res.get("ticket_id"), "amount_cents": res.get("amount_cents"), "rules": res.get("rules"),
               "summary": res.get("summary")})
        return res
