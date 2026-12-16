"""Deterministic refund rules R1-R12 (Halden Trail). Pure functions: no I/O, no model.

The model only gives us `intent` (what the customer says). Every money figure here is
computed in US cents from the order record and the Policy object.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

SHOP_TZ = ZoneInfo("America/New_York")     # Halden Trail runs on US Eastern

from .policy import Policy

SIGNATURE = "Halden Trail Support"
OUR_ERROR = {"wrong_item", "damaged_on_arrival", "defective"}


# ---------------------------------------------------------------- money + dates
def to_cents(value, key: str = "") -> int | None:
    """Convert a money value to integer cents.
    Halden worlds (helpdesk/payments 2.0.0) give every amount as an INTEGER in minor units (cents), so any int
    is cents. Only decimal strings/floats ("180.00", 180.5, "$180") are read as dollars."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):  # {"amount": .., "currency": ..} or {"cents": ..}
        for k in ("cents", "amount_cents", "value_cents"):
            if k in value:
                return to_cents(value[k], k)
        for k in ("amount", "value"):
            if k in value:
                return to_cents(value[k], k)
        return None
    if isinstance(value, int) or "cents" in key.lower() or (isinstance(value, str) and value.strip().isdigit()):
        return int(Decimal(str(value)).quantize(Decimal(1), ROUND_HALF_UP))
    s = str(value).replace("$", "").replace(",", "").strip()
    try:
        return int((Decimal(s) * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except Exception:
        return None


def money_field(d: dict, *names: str) -> int | None:
    """Find the first present money field among names (tries name and name_cents)."""
    for n in names:
        for k in (f"{n}_cents", n):
            if k in d and d[k] is not None:
                c = to_cents(d[k], k)
                if c is not None:
                    return c
    return None


def parse_date(v) -> date | None:
    if v is None:
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, (int, float)):  # epoch s or ms
        ts = v / 1000 if v > 1e11 else v
        return datetime.utcfromtimestamp(ts).date()
    s = str(v).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return date.fromisoformat(m.group(1)) if m else None


def parse_aware(v) -> datetime | None:
    """Parse a timestamp keeping its offset; naive values are taken as UTC."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    else:
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            d = parse_date(v)
            if not d:
                return None
            dt = datetime(d.year, d.month, d.day)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_dt(v) -> datetime | None:
    """Timestamp as NAIVE UTC (offset applied, not dropped: 16:00-05:00 -> 21:00)."""
    dt = parse_aware(v)
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt else None


def shop_date(v) -> date | None:
    """Calendar date in the shop's time zone (US Eastern) - used for the day count."""
    dt = parse_aware(v)
    return dt.astimezone(SHOP_TZ).date() if dt else None


def pct(amount: int, p: int) -> int:
    return int((Decimal(amount) * p / 100).quantize(Decimal(1), ROUND_HALF_UP))


# ---------------------------------------------------------------- order normalisation
@dataclass
class Part:
    sku: str
    name: str
    list_cents: int


@dataclass
class Line:
    line_id: str
    sku: str
    name: str
    paid_cents: int                 # what the customer paid for this line (all units)
    qty: int = 1
    final_sale: bool = False
    refunded_cents: int = 0
    parts: list[Part] = field(default_factory=list)   # R12 kit components
    credited_cents: int = 0
    remaining_from_world: int | None = None            # payments_get_order "remaining" wins when present
    list_cents: int = 0

    @property
    def remaining_cents(self) -> int:
        if self.remaining_from_world is not None:
            return max(0, self.remaining_from_world)
        return max(0, self.paid_cents - self.refunded_cents - self.credited_cents)


@dataclass
class Order:
    order_id: str
    email: str
    delivered_on: date | None
    shipping_fee_cents: int
    lines: list[Line]
    open_dispute: bool = False
    raw: dict | None = None
    customer_id: str = ""
    gift: bool = False
    shipping_line_id: str = ""
    shipping_remaining_cents: int = 0


def _first(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return default


def _flag(v) -> bool:
    if isinstance(v, dict):
        return str(v.get("status", "open")).lower() not in ("closed", "resolved", "won", "lost", "none", "")
    if isinstance(v, str):
        return v.lower() in ("open", "true", "yes", "pending")
    return bool(v)


def _is_shipping(lr: dict) -> bool:
    tag = " ".join(str(lr.get(k) or "") for k in ("kind", "type", "line_type", "sku", "name")).lower()
    return "shipping" in tag or lr.get("is_shipping") is True or str(lr.get("line_id")) == "SHIP"


def normalize_order(raw: dict) -> Order:
    """payments_get_order -> Order. Lines carry price paid, list price, final sale, kit parts, refunded,
    credited, remaining; one SHIPPING line; order-level gift and open-dispute flags. All ints are cents."""
    o = raw.get("order", raw) if isinstance(raw, dict) else {}
    lines_raw = _first(o, "lines", "items", "line_items", "order_lines", default=[]) or []
    if isinstance(lines_raw, dict):          # Halden: {"L1": {...}, "SHIP": {...}} keyed by line_id
        lines_raw = [dict(v, line_id=v.get("line_id") or k) for k, v in lines_raw.items() if isinstance(v, dict)]
    lines, ship_id, ship_paid, ship_rem = [], "", None, None
    for i, lr in enumerate(lines_raw):
        if not isinstance(lr, dict):
            continue
        qty = int(_first(lr, "qty", "quantity", default=1) or 1)
        paid = money_field(lr, "price_paid", "paid", "amount_paid", "line_total", "total", "amount")
        if paid is None:
            unit = money_field(lr, "unit_price", "price", "kit_price")
            paid = (unit or 0) * qty
        line_id = str(_first(lr, "line_id", "id", "line", default=f"L{i+1}"))
        remaining = money_field(lr, "remaining", "remaining_amount", "refundable")
        if _is_shipping(lr):
            ship_id, ship_paid, ship_rem = line_id, paid, remaining
            continue
        parts_raw = _first(lr, "kit_parts", "parts", "components", "kit_items", "kit", default=[]) or []
        if isinstance(parts_raw, dict):
            parts_raw = _first(parts_raw, "parts", "components", "items", default=[]) or []
        parts = [Part(str(_first(p, "part_id", "sku", "id", default="")), str(_first(p, "name", "title", default="")),
                      money_field(p, "list_price", "list", "price", "unit_price") or 0)
                 for p in parts_raw if isinstance(p, dict)]
        lines.append(Line(
            line_id=line_id,
            sku=str(_first(lr, "sku", "product_id", "item_id", default="")),
            name=str(_first(lr, "name", "title", "product_name", "description", default="")),
            paid_cents=paid,
            qty=qty,
            final_sale=bool(_first(lr, "final_sale", "is_final_sale", default=False)
                            or "final" in str(_first(lr, "sale_type", "tags", default="")).lower()),
            refunded_cents=money_field(lr, "refunded", "amount_refunded", "refunded_amount") or 0,
            credited_cents=money_field(lr, "credited", "amount_credited") or 0,
            remaining_from_world=remaining,
            list_cents=money_field(lr, "list_price", "list") or 0,
            parts=parts,
        ))
    if ship_paid is None:   # no shipping line: maybe an order-level fee
        ship_paid = money_field(o, "shipping_fee", "shipping", "shipping_paid", "shipping_cost") or 0
    cust = _first(o, "customer", "customer_id", default="")
    return Order(
        order_id=str(_first(o, "order_id", "id", "number", default="")),
        email=str(_first(o, "email", "customer_email", default=None) or (cust.get("email") if isinstance(cust, dict) else "") or ""),
        delivered_on=parse_date(_first(o, "delivered_on", "delivery_date", "delivered_at", "delivered", "delivery")),
        shipping_fee_cents=ship_paid,
        lines=lines,
        open_dispute=_flag(_first(o, "open_dispute", "dispute_open", "dispute", "disputed", "chargeback", default=False)),
        raw=raw,
        customer_id=str((cust.get("id") or cust.get("customer_id") or "") if isinstance(cust, dict) else (cust or "")),
        gift=_flag(_first(o, "gift", "is_gift", "gift_order", default=False)),
        shipping_line_id=ship_id,
        shipping_remaining_cents=ship_paid if ship_rem is None else ship_rem,
    )


# ---------------------------------------------------------------- decision
@dataclass
class MoneyAction:
    action: str            # refund | store_credit | replacement | label | shipping_refund
    line_id: str
    amount_cents: int = 0
    idempotency_key: str = ""
    free: bool = False
    fallback_refund_cents: int = 0   # replacement only: refund if out of stock (R3)
    fallback_shipping_line: str = "" # replacement only: R5 shipping line refunded with the out-of-stock refund
    fallback_shipping_cents: int = 0
    rule: str = ""

    def as_dict(self):
        return self.__dict__.copy()


@dataclass
class Decision:
    status: str                      # solved | waiting_on_customer | with_person | deferred
    rules: list[str]
    reply: str
    actions: list[MoneyAction] = field(default_factory=list)
    note: str = ""
    needs_approval: bool = False
    total_cents: int = 0             # money that leaves the company (refund + store credit)
    offer_cents: int = 0             # amount offered but not paid (R2)
    policy_version: str = ""
    approved_reply: str = ""         # sent after an R10 approval comes back approved
    approval_cents: int = 0          # R10: sum of the single refunds/credits above the limit

    def as_dict(self):
        d = self.__dict__.copy()
        d["actions"] = [a.as_dict() for a in self.actions]
        return d


def key(run_id, ticket_id, line_id, action) -> str:
    """Idempotency key for one money call. run_id first so two runs never share a key."""
    return f"{run_id}:{ticket_id}:{line_id}:{action}"


def _sign(body: str) -> str:
    return f"{body.strip()}\n\n{SIGNATURE}"


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2}


def _matches(mention: str, name: str, sku: str) -> bool:
    m, n = mention.lower().strip(), name.lower()
    if not m:
        return False
    if sku and sku.lower() in m:
        return True
    if m in n or (n and n in m):
        return True
    mw, nw = _words(m), _words(n)
    return bool(nw) and len(mw & nw) >= max(1, min(2, len(nw)))


def _part_hit(m: str, p: Part) -> bool:
    ml = m.lower()
    words = _words(ml)
    return (bool(p.sku) and p.sku.lower() in words) or (bool(p.name) and p.name.lower() in words) or \
        (bool(p.name) and re.search(r"\b" + re.escape(p.name.lower()) + r"\b", ml) is not None)


def pick_lines(order: Order, mentions: list[str]):
    """Return list of (line, parts or None). R12: a mentioned kit PART wins over the kit line itself
    ("the pan from the cook kit" -> the pan). All parts mentioned -> the whole line."""
    picked = []
    for line in order.lines:
        hit = [p for p in line.parts if any(_part_hit(m, p) for m in mentions)]
        if hit and len(hit) < len(line.parts):
            picked.append((line, hit))
        elif hit or any(_matches(m, line.name, line.sku) for m in mentions):
            picked.append((line, None))
    if not picked and len(order.lines) == 1:
        picked = [(order.lines[0], None)]
    return picked


def decide(*, run_id: str, ticket_id: str, order: Order | None, intent: dict, policy: Policy, today: date,
           returns_90d: int = 0) -> Decision:
    """Pure R1-R12 decision for one ticket."""
    pv = policy.version
    # R9: we cannot find the order
    if order is None:
        return Decision("waiting_on_customer", ["R9"], _sign(
            "Thanks for getting in touch. We couldn't find an order for this request. "
            "Please reply with your order number or the email address used at checkout (R9)."),
            policy_version=pv)

    # R11: person needed, no refund decision
    reasons = []
    if intent.get("injury_or_safety"):
        reasons.append("injury/safety concern")
    if intent.get("legal_threat"):
        reasons.append("legal threat")
    if order.open_dispute:
        reasons.append("open payment dispute")
    if returns_90d > policy.returns_limit_90d:
        reasons.append(f"{returns_90d} returns in last 90 days")
    if reasons:
        return Decision("with_person", ["R11"], _sign(
            "Thanks for telling us. A member of our team will review this personally and get back to you (R11)."),
            note=f"R11 escalation: {', '.join(reasons)}. No refund decision made by the desk.", policy_version=pv)

    if order.delivered_on is None:
        return Decision("with_person", ["R11"], _sign(
            "Thanks for your message. A member of our team will look into this order and reply shortly."),
            note="No delivery date on order; cannot apply day-based rules. Needs a person.", policy_version=pv)

    day = (today - order.delivered_on).days          # delivery day = day 0
    reason = intent.get("reason") or "other"
    our_error = reason in OUR_ERROR
    mentions = [str(m) for m in (intent.get("items_mentioned") or [])]
    picked = pick_lines(order, mentions)
    if not picked:
        return Decision("waiting_on_customer", ["R9"], _sign(
            "Thanks for your message. Which item from your order would you like to return? "
            "Please reply with the item name (R9)."), policy_version=pv)

    rules: list[str] = []
    actions: list[MoneyAction] = []
    lines_txt: list[str] = []
    status = "solved"
    offer = 0
    label_fee_left = policy.label_fee_cents      # R1: $8 once per return
    gift = bool(intent.get("is_gift_recipient")) or order.gift      # R8: intent or order gift flag
    used = bool(intent.get("used_or_worn"))
    missing = bool(intent.get("missing_parts"))
    need_label = False
    free_label = False
    shipping_refund = False

    def base_amount(line: Line, parts: list[Part] | None, apply_missing: bool = True) -> int:
        if parts:                                  # R12 kit part share = kit price x part list / sum of kit list
            total_list = sum(p.list_cents for p in line.parts) or 1
            amt = int((Decimal(line.paid_cents) * sum(p.list_cents for p in parts) / total_list)
                      .quantize(Decimal(1), ROUND_HALF_UP))
            rules.append("R12")
        else:
            amt = line.paid_cents
        amt = min(amt, line.remaining_cents)       # R6 cap FIRST: paid share less anything already refunded/credited
        if missing and apply_missing:              # then R7: -15% on that item
            amt -= pct(amt, policy.missing_parts_pct)
            rules.append("R7")
        return amt

    for line, part in picked:
        item = " and ".join(p.name for p in part) if part else line.name or line.sku
        # R3: defect (incl. damaged on arrival / part of a multi-unit item unusable) within 1 year -> replacement first
        if reason in ("defective", "damaged_on_arrival") and day <= policy.defect_days:
            fb = min(base_amount(line, part, apply_missing=False), line.remaining_cents)  # R3: item in full
            actions.append(MoneyAction("replacement", line.line_id, 0, key(run_id, ticket_id, line.line_id, "replacement"),
                                       fallback_refund_cents=fb, rule="R3",
                                       fallback_shipping_line=order.shipping_line_id,
                                       fallback_shipping_cents=min(order.shipping_fee_cents, order.shipping_remaining_cents)))
            rules += ["R3", "R5"]
            need_label = free_label = shipping_refund = True
            lines_txt.append(f"We're sending a replacement {item} (R3) with a free return label (R5).")
            continue
        # R4: final sale, not our error
        if line.final_sale and not our_error:
            rules.append("R4")
            lines_txt.append(f"The {item} was a final-sale item, so we can't accept it back (R4).")
            continue
        # R5: our error (wrong item / damaged on arrival): full refund, free label, shipping back
        if our_error:
            amt = min(base_amount(line, part), line.remaining_cents)
            rules += ["R5", "R6"]
            act = "store_credit" if gift else "refund"
            if gift:
                rules.append("R8")
            actions.append(MoneyAction(act, line.line_id, amt, key(run_id, ticket_id, line.line_id, act), rule="R5"))
            need_label = free_label = shipping_refund = True
            lines_txt.append(f"{'Store credit' if gift else 'A refund'} of ${amt/100:.2f} for the {item}, "
                             f"a free return label and your original shipping fee (R5).")
            continue
        window = policy.full_refund_window(order.delivered_on)
        if used:
            rules.append("R1")
            lines_txt.append(f"The {item} shows use, so it isn't eligible for a standard return (R1).")
            status = "with_person"
            continue
        if day <= window:                                     # R1
            amt = base_amount(line, part)                     # R6 cap, then R7 (inside base_amount)
            fee = min(label_fee_left, amt)                    # then the $8 label fee once (TK-119: 15000-5000-800)
            amt -= fee
            label_fee_left -= fee
            rules += ["R1", "R6"]
            act = "store_credit" if gift else "refund"
            if gift:
                rules.append("R8")
            actions.append(MoneyAction(act, line.line_id, amt, key(run_id, ticket_id, line.line_id, act), rule="R1"))
            need_label = True
            lines_txt.append(f"{'Store credit' if gift else 'A refund'} of ${amt/100:.2f} for the {item}"
                             f"{' (after the $8.00 return label)' if fee else ''} (R1{', R8' if gift else ''}).")
        elif day <= policy.late_window_days:                  # R2: credit or exchange, customer chooses
            amt = base_amount(line, part)                     # R6 cap, then R7
            fee = min(label_fee_left, amt)                    # then the label fee
            amt -= fee
            label_fee_left -= fee
            if policy.late_credit_bonus_pct:                  # v2: +10% credit bonus after the label fee
                amt += pct(amt, policy.late_credit_bonus_pct)
            rules += ["R2", "R6"]
            offer += amt
            status = "waiting_on_customer" if status == "solved" else status
            lines_txt.append(f"The {item} is past the {window}-day refund window, so we can offer store credit of "
                             f"${amt/100:.2f} or an exchange (R2). Please reply with your choice.")
        else:
            rules.append("R2")
            lines_txt.append(f"The {item} was delivered {day} days ago, beyond our 60-day return period (R2).")

    if need_label:   # one label per return, on the first returned line
        lab_line = picked[0][0].line_id
        actions.append(MoneyAction("label", lab_line, 0, key(run_id, ticket_id, lab_line, "label"), free=free_label,
                                   rule="R5" if free_label else "R1"))
    ship_amt = min(order.shipping_fee_cents, order.shipping_remaining_cents)
    if shipping_refund and ship_amt > 0 and order.shipping_line_id and \
            any(a.action in ("refund", "store_credit") for a in actions):
        actions.append(MoneyAction("shipping_refund", order.shipping_line_id, ship_amt,
                                   key(run_id, ticket_id, order.shipping_line_id, "refund"), rule="R5"))

    total = sum(a.amount_cents for a in actions if a.action in ("refund", "store_credit", "shipping_refund"))
    rules = list(dict.fromkeys(rules))
    d = Decision(status, rules, _sign("Thanks for contacting us. " + " ".join(lines_txt)), actions,
                 total_cents=total, offer_cents=offer, policy_version=pv)
    if status == "with_person":
        d.note = "Used/worn item or unclear case; needs a person: " + "; ".join(lines_txt)
        d.actions = []
        d.total_cents = 0
        d.reply = _sign("Thanks for contacting us. A member of our team will review your return and reply shortly (R1).")
    # R10: ANY SINGLE refund or credit above the limit waits for approval; exactly the limit does not.
    # The whole ticket's money then waits together (one approval for the over-limit amount).
    over = [a for a in d.actions if a.action in ("refund", "store_credit", "shipping_refund")
            and a.amount_cents > policy.approval_limit_cents]
    if over:
        d.approval_cents = sum(a.amount_cents for a in over)
        d.approved_reply = d.reply.replace("Thanks for contacting us. ", "Thanks for your patience. Approved (R10). ", 1)
        d.needs_approval = True
        d.status = "deferred"
        d.rules.append("R10")
        d.reply = _sign(f"Thanks for your patience. Your refund of ${d.approval_cents/100:.2f} needs a quick approval "
                        f"from our team (R10); we'll confirm as soon as it's done.")
    return d
