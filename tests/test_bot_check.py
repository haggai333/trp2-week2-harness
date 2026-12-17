"""scripts/bot_check.py offline: a fake GitHub API (httpx.MockTransport) and a local bare git remote."""
import importlib.util, json, subprocess
from pathlib import Path

import httpx

from harness.gh import GitHub

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("bot_check", ROOT / "scripts" / "bot_check.py")
bot_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot_check)

TOKEN = "test-token-not-real-0123456789"


def fake_github(bare: Path, login="factory-bot", fail_issue=False):
    state = {"repos": set(), "deleted": [], "calls": []}

    def handler(req: httpx.Request):
        p, m = req.url.path, req.method
        state["calls"].append((m, p))
        if p == "/user":
            return httpx.Response(200, json={"login": login, "id": 4242})
        if m == "POST" and p == "/user/repos":
            name = json.loads(req.content)["name"]
            state["repos"].add(name)
            return httpx.Response(201, json={"full_name": f"{login}/{name}", "owner": {"login": login}})
        parts = p.strip("/").split("/")          # repos/<owner>/<repo>/...
        repo = parts[2] if len(parts) > 2 else ""
        if m == "POST" and p.endswith("/issues"):
            if fail_issue:
                return httpx.Response(500, json={"message": f"boom {TOKEN}"})
            return httpx.Response(201, json={"number": 1, "user": {"login": login}})
        if m == "GET" and "/commits/" in p:
            sha = parts[-1]
            msg = subprocess.run(["git", "log", "-1", "--format=%B", sha], cwd=bare, capture_output=True,
                                 text=True).stdout
            email = subprocess.run(["git", "log", "-1", "--format=%ae", sha], cwd=bare, capture_output=True,
                                   text=True).stdout.strip()
            who = {"login": login} if email == f"4242+{login}@users.noreply.github.com" else None
            return httpx.Response(200, json={"sha": sha, "author": who, "committer": who, "commit": {"message": msg}})
        if m == "DELETE":
            state["repos"].discard(repo)
            state["deleted"].append(repo)
            return httpx.Response(204)
        if m == "GET" and len(parts) == 3:
            return httpx.Response(200 if repo in state["repos"] else 404, json={})
        return httpx.Response(404, json={})

    return state, httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler))


def _bare(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def test_bot_check_passes_and_deletes_repo(tmp_path):
    bare = _bare(tmp_path)
    state, client = fake_github(bare)
    out: list[str] = []
    ok = bot_check.run(GitHub(TOKEN, "factory-bot", client), out=out.append, remote_for=lambda r: str(bare))
    text = "\n".join(out)
    assert ok, text
    assert "FAIL" not in text and "BOT CHECK PASSED" in text
    assert len(state["deleted"]) == 1 and not state["repos"]
    log = subprocess.run(["git", "log", "-1", "--format=%an|%ae|%cn|%s"], cwd=bare, capture_output=True, text=True).stdout
    assert log.startswith("factory-bot|4242+factory-bot@users.noreply.github.com|factory-bot|#1 run=bot-check-")
    assert TOKEN not in text


def test_bot_check_refuses_a_token_of_another_account(tmp_path):
    state, client = fake_github(_bare(tmp_path), login="my-personal-account")
    out: list[str] = []
    assert not bot_check.run(GitHub(TOKEN, "factory-bot", client), out=out.append)
    assert "refusing" in "\n".join(out)
    assert ("POST", "/user/repos") not in state["calls"]          # nothing was created


def test_bot_check_deletes_repo_after_a_failure_and_hides_token(tmp_path):
    bare = _bare(tmp_path)
    state, client = fake_github(bare, fail_issue=True)
    out: list[str] = []
    assert not bot_check.run(GitHub(TOKEN, "factory-bot", client), out=out.append, remote_for=lambda r: str(bare))
    text = "\n".join(out)
    assert len(state["deleted"]) == 1 and "PASS  delete test repo" in text
    assert TOKEN not in text and "[REDACTED]" in text
