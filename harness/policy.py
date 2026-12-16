"""Versioned refund policy. All money in US cents. The rules code reads ONLY from a Policy object."""
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Policy:
    version: str              # release version that serves it ("1.0.0" / "1.1.0")
    policy_id: str            # "v1" / "v2"
    full_refund_days: int = 30          # R1 window
    holiday_full_refund_days: int = 30  # R1 window for deliveries Nov 15 - Dec 31 (v2: 45)
    late_window_days: int = 60          # R2: day 31..60 -> store credit / exchange
    late_credit_bonus_pct: int = 0      # v2: +10% on late-return credit, after label fee
    label_fee_cents: int = 800          # R1: $8 return label, once per return
    missing_parts_pct: int = 15         # R7
    defect_days: int = 365              # R3
    approval_limit_cents: int = 25000   # R10: amount > limit waits; == limit does not
    returns_limit_90d: int = 3          # R11: more than 3 returns in 90 days -> person

    def full_refund_window(self, delivered: date) -> int:
        holiday = (delivered.month == 11 and delivered.day >= 15) or delivered.month == 12
        return self.holiday_full_refund_days if holiday else self.full_refund_days


POLICY_V1 = Policy(version="1.0.0", policy_id="v1")
POLICY_V2 = Policy(version="1.1.0", policy_id="v2", holiday_full_refund_days=45,
                   late_credit_bonus_pct=10, approval_limit_cents=15000)
