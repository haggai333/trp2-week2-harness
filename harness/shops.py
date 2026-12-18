"""Per-scenario facts known before discovery (config/shops.json), e.g. Larkspur Pantry's time zone Europe/Dublin.

The time zone here wins over what the mold read from people (a person may say "Irish time", which is not a zone
name): mold.build_mold writes it into the mold's shop_timezone with the reason, and the generic desk, examiner and
packing report pass it to plan.context / parse_cutoffs. Nothing in the harness hard-codes a shop's time zone.
"""
from __future__ import annotations

import json
from functools import lru_cache
from zoneinfo import ZoneInfo

from . import config

PATH = config.ROOT / "config" / "shops.json"


@lru_cache(maxsize=1)
def _conf() -> dict:
    try:
        return json.loads(PATH.read_text())
    except Exception:  # noqa: BLE001
        return {"default": {"max_questions": 60}, "by_scenario": {}}


def shop(scenario: str | None) -> dict:
    c = _conf()
    return {**(c.get("default") or {}), **((c.get("by_scenario") or {}).get(str(scenario or "")) or {})}


def timezone_name(scenario: str | None) -> str | None:
    """The configured IANA zone for this shop, or None. An invalid name raises (a config error must be loud)."""
    name = shop(scenario).get("timezone")
    if name:
        ZoneInfo(name)
    return name or None


def max_questions(scenario: str | None) -> int:
    return int(shop(scenario).get("max_questions") or 60)


def people_hints(scenario: str | None) -> dict:
    return {str(k).lower(): str(v) for k, v in (shop(scenario).get("people") or {}).items()}
