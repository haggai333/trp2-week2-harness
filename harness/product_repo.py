"""A product's own git repository, built by the harness (PLAN_FINALS steps 3 and 5).

Local first: products/<product_id>/ is a separate git repo (gitignored in the harness repo) with a numbered issue
list (.factory/issues.json). Publishing to GitHub as the bot (step 3) creates the repo, creates the issues in the same
order (so the numbers match) and pushes the same commits; nothing is rewritten.
* Every commit message starts "#<issue> run=<run_id>"; commit() refuses a message without them.
* Author and committer = the bot (GH_BOT_USER with its noreply email) when the bot credentials exist, else
  "factory-bot (local)"; publish() refuses to push commits whose author is not the bot.
* Friday guard: refuses to create a repo for a shop on the guard list before its opening time.
"""
from __future__ import annotations

import json, os, re, subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import config

LOCAL_NAME, LOCAL_EMAIL = "factory-bot (local)", "factory-bot@localhost"
# No product commit for these shops before the time (Final 3 gate: Friday-product commits before Fri 06:00 UTC = 1)
NOT_BEFORE = {"larkspur": datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)}
COMMIT_RE = re.compile(r"^#(\d+) run=(\S+)")


class RepoError(RuntimeError):
    pass


_BOT_ID: dict = {}


def bot_identity() -> tuple[str, str]:
    """(name, email) of the bot if GH_BOT_USER/GH_BOT_TOKEN are configured, else the local placeholder. The email is
    GitHub's id-prefixed noreply address (<id>+<login>@users.noreply.github.com, read once from /user), the form
    GitHub links to the bot account; offline it falls back to <login>@users.noreply.github.com."""
    try:
        from .gh import bot_credentials
        token, user = bot_credentials()
    except Exception:  # noqa: BLE001
        return LOCAL_NAME, LOCAL_EMAIL
    if user not in _BOT_ID:
        try:
            from .gh import GitHub
            g = GitHub(token, user)
            g.verify_identity()
            _BOT_ID[user] = (g.login, g.noreply_email)
        except Exception:  # noqa: BLE001
            return user, f"{user}@users.noreply.github.com"
    return _BOT_ID[user]


def guard(product_id: str, now: datetime | None = None, shop: str = "") -> None:
    now = now or datetime.now(timezone.utc)
    for prefix, t in NOT_BEFORE.items():
        if (product_id.startswith(prefix) or prefix in (shop or "").lower()) and now < t:
            raise RepoError(f"{product_id}: no product repo before {t.isoformat()} (Friday gate)")


class ProductRepo:
    def __init__(self, product_id: str, root: Path | None = None, identity: tuple[str, str] | None = None):
        self.product_id = product_id
        self.dir = (root or config.PRODUCTS) / product_id
        self.name, self.email = identity or bot_identity()

    # ------------------------------------------------------------------ git
    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": self.name, "GIT_AUTHOR_EMAIL": self.email,
               "GIT_COMMITTER_NAME": self.name, "GIT_COMMITTER_EMAIL": self.email, "GIT_TERMINAL_PROMPT": "0"}
        p = subprocess.run(["git", *args], cwd=self.dir, env=env, capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RepoError(f"git {' '.join(args[:2])}: {(p.stderr or p.stdout)[:300]}")
        return p.stdout.strip()

    def ensure(self, now: datetime | None = None, shop: str = "") -> "ProductRepo":
        if (self.dir / ".git").exists():
            return self
        guard(self.product_id, now, shop)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        (self.dir / ".factory").mkdir(exist_ok=True)
        self._save_issues([])
        return self

    def write(self, rel: str, text: str) -> Path:
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def commit(self, message: str, issue: int, run_id: str) -> str:
        """Commit everything as the bot; the message is prefixed '#<issue> run=<run_id>'. Returns the sha."""
        if not any(i["number"] == issue for i in self.issues()):
            raise RepoError(f"commit names issue #{issue}, which does not exist")
        msg = f"#{issue} run={run_id}: {message}"
        assert COMMIT_RE.match(msg)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def tag(self, version: str, sha: str, message: str) -> None:
        self.git("tag", "-a", f"v{version}", sha, "-m", message)

    def commits(self) -> list[dict]:
        if not (self.dir / ".git").exists():
            return []
        out = self.git("log", "--format=%H%x1f%an%x1f%ae%x1f%s", "--reverse")
        rows = []
        for line in out.splitlines():
            sha, an, ae, subj = line.split("\x1f")
            m = COMMIT_RE.match(subj)
            rows.append({"sha": sha, "author": an, "email": ae, "subject": subj,
                         "issue": int(m.group(1)) if m else None, "run": m.group(2).rstrip(":") if m else None})
        return rows

    def tags(self) -> dict[str, str]:
        out = self.git("tag", "--list", "v*", "--format=%(refname:short) %(*objectname)")
        return {t: s for t, s in (l.split() for l in out.splitlines() if l.strip())}

    # ------------------------------------------------------------------ issues (local until published)
    def _issues_path(self) -> Path:
        return self.dir / ".factory" / "issues.json"

    def issues(self) -> list[dict]:
        p = self._issues_path()
        return json.loads(p.read_text()) if p.exists() else []

    def _save_issues(self, items: list[dict]) -> None:
        self._issues_path().write_text(json.dumps(items, indent=1, ensure_ascii=False) + "\n")

    def open_issue(self, title: str, body: str, labels: list[str] | None = None) -> int:
        """Numbered like GitHub issues in a new repo (1, 2, 3...). Same title -> same issue (idempotent)."""
        items = self.issues()
        for i in items:
            if i["title"] == title:
                return i["number"]
        n = len(items) + 1
        items.append({"number": n, "title": title, "body": body, "labels": labels or [], "state": "open"})
        self._save_issues(items)
        return n

    def close_issue(self, number: int, note: str) -> None:
        items = self.issues()
        for i in items:
            if i["number"] == number:
                i["state"], i["closed_note"] = "closed", note
        self._save_issues(items)


# ---------------------------------------------------------------------------------------------------- remotes
class Remote:
    """Where a product repo is published. The bot's GitHub remote (step 3) implements the same three methods.
    public_url is None for a remote graders cannot open: RELEASES.md lines are only written for public remotes."""
    public_url: str | None = None

    def ensure_repo(self, product_id: str) -> str:            # -> git URL to push to
        raise NotImplementedError

    def sync_issues(self, product_id: str, issues: list[dict]) -> None:   # same numbers, same order
        raise NotImplementedError

    def url_for(self, product_id: str) -> str | None:
        return None

    def push(self, repo: "ProductRepo", url: str) -> None:   # GitHub remote adds the bot's auth here
        repo.git("push", "-q", url, "main", "--tags")


class LocalRemote(Remote):
    """A bare git repo per product under products/_remotes/ (offline stand-in; not public)."""

    def __init__(self, root: Path | None = None):
        self.root = (root or config.PRODUCTS) / "_remotes"

    def ensure_repo(self, product_id: str) -> str:
        bare = self.root / f"{product_id}.git"
        if not bare.exists():
            bare.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        return str(bare)

    def sync_issues(self, product_id: str, issues: list[dict]) -> None:
        (self.root / f"{product_id}.issues.json").write_text(json.dumps(issues, indent=1, ensure_ascii=False) + "\n")


def publish(repo: ProductRepo, remote: Remote) -> dict:
    """Push main + tags. Refuses commits not authored by the bot when the remote is public. Returns
    {"url", "public_url", "pushed": [shas]}."""
    commits = repo.commits()
    if remote.public_url and any(c["author"] != repo.name or repo.name == LOCAL_NAME for c in commits):
        raise RepoError("public remote: every commit must be authored by the bot; rebuild the product with the bot "
                        "identity first")
    url = remote.ensure_repo(repo.product_id)
    remote.sync_issues(repo.product_id, repo.issues())
    remote.push(repo, url)
    return {"url": url, "public_url": remote.url_for(repo.product_id), "pushed": [c["sha"] for c in commits]}
