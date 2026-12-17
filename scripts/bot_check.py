"""Bot check (PLAN_FINALS step 2): prove the factory acts on GitHub as the BOT account, then clean up.

Run:  .venv/bin/python scripts/bot_check.py
Needs GH_BOT_TOKEN (classic PAT on the bot account: repo, delete_repo) and GH_BOT_USER in .env. Never prints them.

Steps (each printed as PASS/FAIL):
 1. the token belongs to GH_BOT_USER (refuses to go on otherwise)
 2. create a private test repo bot-check-<time> under the bot
 3. open issue #1 in it as the bot
 4. commit "#1 run=bot-check-<time>" as the bot and push it
 5. GitHub reports the repo owner, issue author, commit author and committer as the bot, and the commit names the issue
 6. delete the test repo (always, even after a failure) and confirm it is gone
Exit code 0 only if every step passed.
"""
from __future__ import annotations

import sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness.gh import GHError, GitHub, bot_credentials  # noqa: E402


def run(gh: GitHub, out=print, remote_for=None) -> bool:
    """remote_for(repo) -> git remote URL (tests pass a local bare repo; default github.com)."""
    results: list[tuple[str, bool, str]] = []

    def step(name, ok, detail=""):
        results.append((name, ok, detail))
        out(f"{'PASS' if ok else 'FAIL'}  {name}{'  - ' + detail if detail else ''}")
        return ok

    try:
        gh.verify_identity()
    except GHError as e:
        step("token belongs to GH_BOT_USER", False, str(e))
        return False
    step("token belongs to GH_BOT_USER", True, gh.login)

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    repo, run_id = f"bot-check-{stamp}", f"bot-check-{stamp}"
    created = False
    try:
        r = gh.create_repo(repo, private=True, description="temporary: factory bot check, deleted by the script")
        created = True
        step("create test repo", r.get("owner", {}).get("login", "").lower() == gh.login.lower(), r.get("full_name", ""))

        issue = gh.create_issue(repo, "Bot check: commit must name this issue", f"run={run_id}")
        n = issue["number"]
        step("open issue as the bot", issue.get("user", {}).get("login", "").lower() == gh.login.lower(), f"#{n}")

        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            gh.git(wd, "init", "-q", "-b", "main")
            (wd / "README.md").write_text(f"# {repo}\n\nTemporary repo for the factory bot check ({run_id}).\n")
            gh.git(wd, "add", "README.md")
            gh.git(wd, "commit", "-q", "-m", f"#{n} run={run_id}: bot check commit")
            sha = gh.git(wd, "rev-parse", "HEAD")
            remote = remote_for(repo) if remote_for else gh.remote_url(repo)
            gh.git(wd, "push", "-q", remote, "main", auth=True)
        step("commit and push as the bot", True, sha[:12])

        c = gh.get_commit(repo, sha)
        a_login = (c.get("author") or {}).get("login", "")
        c_login = (c.get("committer") or {}).get("login", "")
        msg = (c.get("commit") or {}).get("message", "")
        step("GitHub: commit author is the bot", a_login.lower() == gh.login.lower(), a_login or "unlinked author")
        step("GitHub: committer is the bot", c_login.lower() == gh.login.lower(), c_login or "unlinked committer")
        step("commit names issue and run", msg.startswith(f"#{n} run={run_id}"), msg.splitlines()[0] if msg else "")
    except GHError as e:
        step("unexpected error", False, str(e))
    finally:
        if created:
            try:
                gh.delete_repo(repo)
                gone = gh.http.get(f"/repos/{gh.login}/{repo}").status_code == 404
                step("delete test repo", gone, repo if gone else f"{repo} still exists: delete it by hand")
            except GHError as e:
                step("delete test repo", False, f"{e}; delete {repo} by hand")
    ok = all(r[1] for r in results)
    out(f"\nBOT CHECK {'PASSED' if ok else 'FAILED'} ({sum(r[1] for r in results)}/{len(results)} steps)")
    return ok


def main() -> int:
    try:
        token, user = bot_credentials()
    except GHError as e:
        print(f"FAIL  {e}")
        return 1
    return 0 if run(GitHub(token, user)) else 1


if __name__ == "__main__":
    sys.exit(main())
