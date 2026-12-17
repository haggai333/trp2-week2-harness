"""Paths and settings. Secrets are read from .env into memory only; never logged."""
import os
from pathlib import Path
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
_ENV = {**dotenv_values(ROOT / ".env"), **{k: v for k, v in os.environ.items() if k.startswith(("GROQ", "GEMINI", "SIMHOURS"))}}

RELAY_URL = os.environ.get("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay")
RELAY_KEY = _ENV.get("SIMHOURS_RELAY_KEY") or ""
GROQ_API_KEY = _ENV.get("GROQ_API_KEY") or ""
GEMINI_API_KEY = _ENV.get("GEMINI_API_KEY") or ""
GROQ_MODEL = _ENV.get("GROQ_MODEL") or "openai/gpt-oss-120b"
GEMINI_MODELS = [m for m in (_ENV.get("GEMINI_MODEL") or "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest").split(",") if m]
GEMINI_MODEL = GEMINI_MODELS[0]

NAME = "haggai-harness"
VERSION = "0.1.0"
POLLERS = int(os.environ.get("RELAY_POLLERS", "4"))   # platform limit is 4 waiting polls; use all 4

DB_PATH = Path(os.environ.get("HARNESS_DB", ROOT / "state.db"))
LOGS = ROOT / "logs"
DOCS = ROOT / "docs"
CONVERSATIONS = ROOT / "conversations"
DELIVERIES = ROOT / "deliveries"
LEDGER = ROOT / "ledger"         # ledger/<product_id>.jsonl (+ .totals.json), prices.json
PRODUCTS = ROOT / "products"     # products/<product_id>/: each product's own git repo (gitignored here)
MOLDS = ROOT / "molds"           # molds/<product_id>/mold.yaml (copied into the product repo from step 3)
RELEASES_MD = ROOT / "RELEASES.md"
for d in (LOGS, DOCS, CONVERSATIONS, DELIVERIES, MOLDS, LEDGER, PRODUCTS):
    d.mkdir(exist_ok=True)

SECRETS = [s for s in (RELAY_KEY, GROQ_API_KEY, GEMINI_API_KEY) if s]

WATCHDOG_S = 50.0   # a deliver not finished this many seconds after sent_at is answered "deferred"; work continues
