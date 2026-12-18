"""The bot's GitHub remote for product repos (Final 3: product repos created by the harness under the bot's identity).

* Every call goes through harness/gh.py, whose client refuses a token that does not belong to GH_BOT_USER.
* ensure_repo: creates <bot>/<product_id> (public unless private=True) if it does not exist.
* sync_issues: the product repo's issues (.factory/issues.json) become GitHub issues with the SAME numbers, in order,
  so "#n" in every commit names the right GitHub issue; an existing issue with another title is an error; closed
  issues are closed on GitHub with their closing note.
* push: main + tags as the bot (token only in the git process's environment, never in a URL or on disk).
publish() (product_repo.py) refuses to push to it unless every commit is authored by the bot.
"""
from __future__ import annotations

from .gh import GHError, GitHub, bot_credentials
from .product_repo import ProductRepo, Remote


class GitHubRemote(Remote):
    def __init__(self, gh: GitHub | None = None, private: bool = False, description: str = ""):
        if gh is None:
            token, user = bot_credentials()
            gh = GitHub(token, user)
        if not gh.login:
            gh.verify_identity()
        self.gh, self.private, self.description = gh, private, description
        self.public_url = None if private else f"https://github.com/{gh.login}"

    def url_for(self, product_id: str) -> str | None:
        return None if self.private else f"https://github.com/{self.gh.login}/{product_id}"

    def ensure_repo(self, product_id: str) -> str:
        if not self.gh.repo_exists(product_id):
            self.gh.create_repo(product_id, self.private, self.description or f"Product {product_id}, built by the factory")
        return self.gh.remote_url(product_id)

    def sync_issues(self, product_id: str, issues: list[dict]) -> None:
        have = {i["number"]: i for i in self.gh.list_issues(product_id)}
        for it in sorted(issues, key=lambda i: i["number"]):
            n = it["number"]
            gi = have.get(n)
            if gi is None:
                gi = self.gh.create_issue(product_id, it["title"], it.get("body") or "")
                if gi["number"] != n:
                    raise GHError(f"{product_id}: issue '{it['title']}' became #{gi['number']} on GitHub, not #{n}")
            elif gi["title"] != it["title"]:
                raise GHError(f"{product_id}: GitHub issue #{n} is '{gi['title']}', the product's is '{it['title']}'")
            if it.get("state") == "closed" and gi.get("state") != "closed":
                self.gh.close_issue(product_id, n, it.get("closed_note") or "")

    def push(self, repo: ProductRepo, url: str) -> None:
        self.gh.git(repo.dir, "push", "-q", url, "main", "--tags", auth=True)
