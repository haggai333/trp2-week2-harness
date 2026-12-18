import pytest
from harness import world, config


@pytest.fixture(autouse=True)
def fast_and_offline(monkeypatch, tmp_path):
    monkeypatch.setattr(world, "RETRY_DELAYS", [0, 0, 0, 0])
    monkeypatch.setattr(config, "GROQ_API_KEY", "")     # tests never call a model
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    for name in ("DELIVERIES", "LOGS", "DOCS", "CONVERSATIONS", "MOLDS", "LEDGER", "PRODUCTS"):
        d = tmp_path / name.lower(); d.mkdir()
        monkeypatch.setattr(config, name, d)
    monkeypatch.setattr(config, "RELEASES_MD", tmp_path / "RELEASES.md")
    monkeypatch.setattr(config, "RESULTS_MD", tmp_path / "RESULTS.md")
    from harness import budget
    budget.reset()                      # per-run budget counters start empty in every test
    monkeypatch.setenv("HIDDEN_CHECKS_DIR", str(tmp_path / "no-hidden-checks"))   # a test opts in to a checks dir
    from harness import gh

    def no_bot():                       # tests never use the real bot token in .env (no GitHub calls from tests)
        raise gh.GHError("bot credentials disabled in tests")
    monkeypatch.setattr(gh, "bot_credentials", no_bot)
