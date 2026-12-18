from __future__ import annotations

from src.models import RepoRaw, ScoredRepo
from src.verify import apply_details, verify_repos, verify_scored


def _details(name: str, **over) -> dict:
    data = {
        "full_name": name,
        "html_url": f"https://github.com/{name}",
        "description": "Свежее описание",
        "stargazers_count": 2500,
        "forks_count": 240,
        "language": "Rust",
        "license": {"spdx_id": "MIT"},
        "pushed_at": "2026-10-23T10:00:00Z",
        "archived": False,
        "disabled": False,
        "fork": False,
    }
    data.update(over)
    return data


class FakeClient:
    def __init__(self, probes):
        self.probes = probes

    def repo_probe(self, full_name: str):
        return self.probes.get(full_name, (None, None))


def test_deleted_repo_is_dropped(make_repo):
    client = FakeClient({"gone/repo": (404, None)})
    alive, dropped = verify_repos([make_repo("gone/repo")], client)
    assert alive == [] and dropped == [("gone/repo", "HTTP 404")]


def test_blocked_dmca_repo_is_dropped(make_repo):
    client = FakeClient({"dmca/repo": (451, None)})
    alive, dropped = verify_repos([make_repo("dmca/repo")], client)
    assert alive == [] and "451" in dropped[0][1]


def test_archived_disabled_fork_are_dropped(make_repo):
    client = FakeClient(
        {
            "a/arch": (200, _details("a/arch", archived=True)),
            "b/dis": (200, _details("b/dis", disabled=True)),
            "c/fork": (200, _details("c/fork", fork=True)),
        }
    )
    repos = [make_repo("a/arch"), make_repo("b/dis"), make_repo("c/fork"), make_repo("d/live")]
    client.probes["d/live"] = (200, _details("d/live"))
    alive, dropped = verify_repos(repos, client)
    assert [r.full_name for r in alive] == ["d/live"]
    assert dict(dropped) == {"a/arch": "архивный", "b/dis": "отключён", "c/fork": "форк"}


def test_transient_error_keeps_repo(make_repo):
    client = FakeClient({"net/err": (None, None)})
    raw = make_repo("net/err")
    alive, dropped = verify_repos([raw], client)
    assert alive == [raw] and dropped == []


def test_details_refresh_metrics(make_repo):
    raw = make_repo("fresh/repo", stars=100, forks=5)
    fresh = apply_details(raw, _details("fresh/repo"))
    assert fresh.stars == 2500 and fresh.forks == 240 and fresh.language == "Rust"


def test_verify_scored_updates_raw_and_keeps_order(make_repo, make_analysis, passed_security):
    client = FakeClient({"a/one": (200, _details("a/one")), "b/two": (404, None)})
    items = [
        ScoredRepo(raw=make_repo("a/one"), security=passed_security, analysis=make_analysis("a/one"), final_score=3.5),
        ScoredRepo(raw=make_repo("b/two"), security=passed_security, analysis=make_analysis("b/two"), final_score=3.4),
    ]
    kept, dropped = verify_scored(items, client)
    assert [i.raw.full_name for i in kept] == ["a/one"]
    assert kept[0].raw.stars == 2500
    assert dropped == [("b/two", "HTTP 404")]


def test_fallback_client_without_repo_probe(make_repo):
    class OldClient:
        def repo_details(self, full_name: str):
            return None

    alive, dropped = verify_repos([make_repo("x/y")], OldClient())
    assert len(alive) == 1 and dropped == []
