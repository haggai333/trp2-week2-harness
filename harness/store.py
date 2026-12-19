"""sqlite state: orders, deliver results, money calls (idempotency), pending approvals, seen ids."""
from __future__ import annotations

import json, sqlite3, threading, time

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(order_id TEXT PRIMARY KEY, data TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS submits(order_id TEXT PRIMARY KEY, result TEXT);
CREATE TABLE IF NOT EXISTS products(product_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS delivers(request_id TEXT PRIMARY KEY, result TEXT, created REAL);
CREATE TABLE IF NOT EXISTS money(idem_key TEXT PRIMARY KEY, status TEXT, result TEXT, created REAL);
CREATE TABLE IF NOT EXISTS pending(approval_id TEXT PRIMARY KEY, ticket_id TEXT, data TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, created REAL);
CREATE TABLE IF NOT EXISTS claims(target TEXT, ticket_id TEXT, cents INTEGER, state TEXT, created REAL,
                                  PRIMARY KEY(target, ticket_id));
CREATE TABLE IF NOT EXISTS replies(message_id TEXT PRIMARY KEY, output TEXT, created REAL);
"""


class Store:
    def __init__(self, path=None):
        self.db = sqlite3.connect(str(path or config.DB_PATH), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        self.lock = threading.Lock()

    def _get(self, sql, *a):
        with self.lock:
            r = self.db.execute(sql, a).fetchone()
        return json.loads(r[0]) if r and r[0] is not None else None

    def _put(self, sql, *a):
        with self.lock:
            self.db.execute(sql, a)

    # --- orders / products
    def get_order(self, oid): return self._get("SELECT data FROM orders WHERE order_id=?", oid)
    def put_order(self, oid, d): self._put("INSERT OR REPLACE INTO orders VALUES(?,?,?)", oid, json.dumps(d), time.time())

    def get_submit(self, oid): return self._get("SELECT result FROM submits WHERE order_id=?", oid)

    def claim_submit(self, oid, result) -> bool:
        """Insert the first result for an order_id. False if it already existed."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO submits VALUES(?,?)", (oid, json.dumps(result)))
        return cur.rowcount == 1

    def get_product(self, pid): return self._get("SELECT data FROM products WHERE product_id=?", pid)
    def put_product(self, pid, d): self._put("INSERT OR REPLACE INTO products VALUES(?,?)", pid, json.dumps(d))

    # --- deliver idempotency
    def get_deliver(self, rid): return self._get("SELECT result FROM delivers WHERE request_id=?", rid)

    def put_deliver(self, rid, result) -> dict:
        """Store the first result; return whatever is stored (first one wins)."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO delivers VALUES(?,?,?)", (rid, json.dumps(result), time.time()))
            r = self.db.execute("SELECT result FROM delivers WHERE request_id=?", (rid,)).fetchone()
        return json.loads(r[0])

    # --- money idempotency
    def money_done(self, k): return self._get("SELECT result FROM money WHERE idem_key=? AND status='done'", k)
    def money_record(self, k, status, result):
        self._put("INSERT OR REPLACE INTO money VALUES(?,?,?,?)", k, status, json.dumps(result), time.time())

    # --- approvals
    def put_pending(self, approval_id, ticket_id, data):
        self._put("INSERT OR REPLACE INTO pending VALUES(?,?,?,?)", approval_id, ticket_id, json.dumps(data), "pending")

    def find_pending(self, approval_id=None, ticket_id=None):
        with self.lock:
            r = None
            if approval_id:
                r = self.db.execute("SELECT approval_id, data, state FROM pending WHERE approval_id=?", (approval_id,)).fetchone()
            if not r and ticket_id:
                r = self.db.execute("SELECT approval_id, data, state FROM pending WHERE ticket_id=? ORDER BY rowid DESC",
                                    (ticket_id,)).fetchone()
        return (r[0], json.loads(r[1]), r[2]) if r else None

    def all_pending(self):
        with self.lock:
            rows = self.db.execute("SELECT approval_id, ticket_id, data FROM pending WHERE state='pending'").fetchall()
        return [(a, t, json.loads(d)) for a, t, d in rows]

    def set_pending_state(self, approval_id, state):
        self._put("UPDATE pending SET state=? WHERE approval_id=?", state, approval_id)

    # --- money claims per order line (generic engine): who asked for / paid money on "<order_id>:<line_id>"
    def claim_line(self, target, ticket_id, cents, state):
        """state: pending (approval asked) | done (paid) | rejected. A rejected claim no longer blocks a later ticket."""
        self._put("INSERT OR REPLACE INTO claims VALUES(?,?,?,?,?)", target, ticket_id, int(cents), state, time.time())

    def claims_for_order(self, order_id) -> list[tuple[str, str, int, str]]:
        with self.lock:
            rows = self.db.execute("SELECT target, ticket_id, cents, state FROM claims WHERE target LIKE ? "
                                   "ORDER BY created", (f"{order_id}:%",)).fetchall()
        return [tuple(r) for r in rows]

    # --- dedupe
    def first_seen(self, ident) -> bool:
        """True the first time an id is seen (webhook-id, approval_id...)."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (ident, time.time()))
        return cur.rowcount == 1

    def unsee(self, ident):
        self._put("DELETE FROM seen WHERE id=?", ident)

    def get_reply(self, mid): return self._get("SELECT output FROM replies WHERE message_id=?", mid)
    def put_reply(self, mid, out): self._put("INSERT OR REPLACE INTO replies VALUES(?,?,?)", mid, json.dumps(out), time.time())
