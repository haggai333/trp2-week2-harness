"""GitHub as the factory's BOT account (never the owner's account).

* Token and login come from .env (GH_BOT_TOKEN, GH_BOT_USER), are held in memory only and never printed.
* Every client first checks that the token really belongs to GH_BOT_USER (refuses otherwise), so a personal
  token put in GH_BOT_TOKEN by mistake can never create repos, issues or commits.
* git pushes get the token through environment-only git config (GIT_CONFIG_*), never in argv, a URL or .git/config.
* Commits are authored and committed as the bot, with its GitHub noreply email, so GitHub links them to the bot.
"""
from __future__ import annotations

import base64, os, subprocess
from pathlib import Path

import httpx
from dotenv import dotenv_values

from . import config
from .redact import add_secret

API = "https://api.github.com"


class GHError(RuntimeError):
    pass


def bot_credentials() -> tuple[str, str]:
    env = {**dotenv_values(config.ROOT / ".env"), **{k: v for k, v in os.environ.items() if k.startswith("GH_BOT_")}}
    token, user = (env.get("GH_BOT_TOKEN") or "").strip(), (env.get("GH_BOT_USER") or "").strip()
    if not token or not user:
        raise GHError("GH_BOT_TOKEN and GH_BOT_USER must both be set in .env")
    add_secret(token)
    return token, user


class GitHub:
    def __init__(self, token: str, user: str, client: httpx.Client | None = None):
        self._token, self.user = token, user
        self.http = client or httpx.Client(base_url=API, timeout=30)
        self.http.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                  "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "factory-bot"})
        self.login, self.user_id = "", 0

    def _req(self, method: str, path: str, ok=(200, 201, 204), **kw) -> dict:
        r = self.http.request(method, path, **kw)
        if r.status_code not in ok:
            msg = r.text.replace(self._token, "[REDACTED]")[:300]
            raise GHError(f"{method} {path} -> {r.status_code}: {msg}")
        return r.json() if r.content else {}

    def verify_identity(self) -> dict:
        """The token must belong to GH_BOT_USER. Returns the /user record."""
        me = self._req("GET", "/user")
        self.login, self.user_id = me.get("login", ""), int(me.get("id") or 0)
        if self.login.lower() != self.user.lower():
            raise GHError(f"GH_BOT_TOKEN belongs to {self.login!r}, not GH_BOT_USER {self.user!r}: refusing")
        return me

    @property
    def noreply_email(self) -> str:
        return f"{self.user_id}+{self.login}@users.noreply.github.com"

    def create_repo(self, name: str, private: bool, description: str = "") -> dict:
        return self._req("POST", "/user/repos", json={"name": name, "private": private, "description": description,
                                                     "auto_init": False, "has_issues": True})

    def delete_repo(self, name: str) -> None:
        self._req("DELETE", f"/repos/{self.login}/{name}", ok=(204, 404))

    def create_issue(self, repo: str, title: str, body: str = "") -> dict:
        return self._req("POST", f"/repos/{self.login}/{repo}/issues", json={"title": title, "body": body})

    def list_issues(self, repo: str) -> list[dict]:
        """All issues (not pull requests), oldest first."""
        out, page = [], 1
        while True:
            got = self.http.get(f"/repos/{self.login}/{repo}/issues",
                                params={"state": "all", "per_page": 100, "page": page, "direction": "asc",
                                        "sort": "created"})
            if got.status_code != 200:
                raise GHError(f"GET issues -> {got.status_code}")
            items = [i for i in got.json() if "pull_request" not in i]
            out += items
            if len(got.json()) < 100:
                return sorted(out, key=lambda i: i["number"])
            page += 1

    def close_issue(self, repo: str, number: int, note: str) -> None:
        if note:
            self._req("POST", f"/repos/{self.login}/{repo}/issues/{number}/comments", json={"body": note})
        self._req("PATCH", f"/repos/{self.login}/{repo}/issues/{number}", json={"state": "closed"})

    def repo_exists(self, repo: str) -> bool:
        r = self.http.get(f"/repos/{self.login}/{repo}")
        if r.status_code not in (200, 404):
            raise GHError(f"GET repo -> {r.status_code}")
        return r.status_code == 200

    def get_issue(self, repo: str, number: int) -> dict:
        return self._req("GET", f"/repos/{self.login}/{repo}/issues/{number}")

    def get_commit(self, repo: str, sha: str) -> dict:
        return self._req("GET", f"/repos/{self.login}/{repo}/commits/{sha}")

    def remote_url(self, repo: str) -> str:
        return f"https://github.com/{self.login}/{repo}.git"

    def git(self, workdir: Path, *args: str, auth: bool = False) -> str:
        """Run git in workdir as the bot. With auth, the token goes in via environment-only config."""
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0",
               "GIT_AUTHOR_NAME": self.login, "GIT_AUTHOR_EMAIL": self.noreply_email,
               "GIT_COMMITTER_NAME": self.login, "GIT_COMMITTER_EMAIL": self.noreply_email}
        if auth:
            basic = base64.b64encode(f"{self.login}:{self._token}".encode()).decode()
            env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})
        p = subprocess.run(["git", *args], cwd=workdir, env=env, capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            err = (p.stderr + p.stdout).replace(self._token, "[REDACTED]")
            raise GHError(f"git {args[0]} failed: {err[:400]}")
        return p.stdout.strip()
