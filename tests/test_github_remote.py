"""The bot's GitHub remote, offline: a fake GitHub client records what would be sent."""
import pytest

from harness.gh import GHError
from harness.github_remote import GitHubRemote


class FakeGH:
    login, user_id = "factory-bot", 7

    def __init__(self, issues=()):
        self.repos, self.issues, self.calls = set(), list(issues), []

    def repo_exists(self, r): return r in self.repos
    def create_repo(self, r, private, description=""): self.repos.add(r); self.calls.append(("create", r, private))
    def list_issues(self, r): return list(self.issues)
    def create_issue(self, r, title, body=""):
        i = {"number": len(self.issues) + 1, "title": title, "state": "open"}
        self.issues.append(i)
        return i
    def close_issue(self, r, n, note): self.calls.append(("close", n, note)); self.issues[n - 1]["state"] = "closed"
    def remote_url(self, r): return f"https://github.com/{self.login}/{r}.git"
    def git(self, wd, *a, auth=False): self.calls.append(("git", a, auth))


def test_repo_issue_numbers_and_closing_match_the_product():
    gh = FakeGH()
    rem = GitHubRemote(gh)
    assert rem.public_url and rem.url_for("p1") == "https://github.com/factory-bot/p1"
    assert rem.ensure_repo("p1").endswith("p1.git") and ("create", "p1", False) in gh.calls
    local = [{"number": 1, "title": "Build", "state": "closed", "closed_note": "released v1.0.0"},
             {"number": 2, "title": "Mold"}]
    rem.sync_issues("p1", local)
    rem.sync_issues("p1", local)                                    # again: nothing new
    assert [i["title"] for i in gh.issues] == ["Build", "Mold"] and gh.calls.count(("close", 1, "released v1.0.0")) == 1


def test_a_github_issue_with_another_title_is_refused():
    rem = GitHubRemote(FakeGH(issues=[{"number": 1, "title": "Something else", "state": "open"}]))
    with pytest.raises(GHError, match="#1"):
        rem.sync_issues("p1", [{"number": 1, "title": "Build"}])


def test_private_remote_has_no_public_url():
    assert GitHubRemote(FakeGH(), private=True).url_for("p1") is None
