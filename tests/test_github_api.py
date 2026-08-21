"""
The shared GitHub HTTP wrapper.

This replaced ten hand-rolled `requests.get(...)` call sites, each with its own idea
of what an error looked like. The value is entirely in the consistency, so that is
what's tested: every failure mode has to come back as (False, something-a-human-can-read).

The network is mocked here — the thing under test is response handling, and a suite
that needed GitHub to be up wouldn't be runnable.
"""
from __future__ import annotations

import json as jsonlib

import pytest
import requests

from core.ops import github_api as gh


class FakeResponse:
    def __init__(self, status_code=200, body=None, content=None):
        self.status_code = status_code
        self._body = body
        self.content = (
            content if content is not None
            else (b"" if body is None else jsonlib.dumps(body).encode())
        )

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def fake_request(monkeypatch):
    """Capture the outgoing call and return whatever the test queues up."""
    calls = []

    def _install(response=None, raises=None):
        def _fake(method, url, **kw):
            calls.append({"method": method, "url": url, **kw})
            if raises is not None:
                raise raises
            return response
        monkeypatch.setattr(gh.requests, "request", _fake)
        return calls

    return _install


# ── Success paths ─────────────────────────────────────────────────────────────

def test_returns_the_decoded_body(fake_request):
    fake_request(FakeResponse(200, {"login": "octocat"}))
    ok, err, body = gh.get("/user", "tok")
    assert (ok, err) == (True, "")
    assert body == {"login": "octocat"}


def test_relative_path_is_joined_to_the_api_root(fake_request):
    calls = fake_request(FakeResponse(200, {}))
    gh.get("/repos/a/b", "tok")
    assert calls[0]["url"] == f"{gh.API_ROOT}/repos/a/b"


def test_absolute_url_is_left_alone(fake_request):
    calls = fake_request(FakeResponse(200, {}))
    gh.get("https://api.github.com/anything?page=2", "tok")
    assert calls[0]["url"] == "https://api.github.com/anything?page=2"


def test_sends_bearer_auth_and_api_version(fake_request):
    calls = fake_request(FakeResponse(200, {}))
    gh.get("/user", "sekrit")
    headers = calls[0]["headers"]
    assert headers["Authorization"] == "Bearer sekrit"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"


def test_204_is_success_with_an_empty_payload(fake_request):
    """
    A 204 means "done, nothing to say" — used by the collaborator endpoints. Treating
    the empty body as a parse failure would report a successful invite as an error.
    """
    fake_request(FakeResponse(204, None, content=b""))
    ok, err, body = gh.put("/repos/a/b/collaborators/c", "tok", ok_codes=(201, 204))
    assert (ok, err, body) == (True, "", {})


def test_empty_200_body_is_also_fine(fake_request):
    fake_request(FakeResponse(200, None, content=b"   "))
    ok, err, body = gh.get("/whatever", "tok")
    assert (ok, err, body) == (True, "", {})


def test_post_accepts_a_201(fake_request):
    fake_request(FakeResponse(201, {"number": 7}))
    ok, _err, body = gh.post("/repos/a/b/pulls", "tok", json={"title": "x"})
    assert ok is True
    assert body["number"] == 7


# ── Failure paths ─────────────────────────────────────────────────────────────

def test_surfaces_githubs_own_message(fake_request):
    fake_request(FakeResponse(422, {"message": "Validation Failed"}))
    ok, err, body = gh.post("/repos/a/b/pulls", "tok")
    assert ok is False
    assert err == "Validation Failed"
    assert body == {}


def test_appends_the_detailed_errors(fake_request):
    fake_request(FakeResponse(422, {
        "message": "Validation Failed",
        "errors": [{"message": "No commits between main and feature"}],
    }))
    _ok, err, _body = gh.post("/repos/a/b/pulls", "tok")
    assert err == "Validation Failed (No commits between main and feature)"


def test_unparseable_error_falls_back_to_the_status_code(fake_request):
    fake_request(FakeResponse(500, None, content=b"<html>nope</html>"))
    _ok, err, _body = gh.get("/user", "tok")
    assert err == "HTTP 500"


def test_status_outside_ok_codes_is_a_failure(fake_request):
    fake_request(FakeResponse(200, {"ok": True}))
    ok, _err, _body = gh.request("GET", "/user", "tok", ok_codes=(201,))
    assert ok is False


def test_timeout_is_explained_in_plain_language(fake_request):
    fake_request(raises=requests.exceptions.Timeout())
    ok, err, _body = gh.get("/user", "tok")
    assert ok is False
    assert "took too long" in err
    assert "Timeout" not in err, "an exception class name is not a user-facing message"


def test_connection_error_is_explained_in_plain_language(fake_request):
    fake_request(raises=requests.exceptions.ConnectionError())
    ok, err, _body = gh.get("/user", "tok")
    assert ok is False
    assert "Couldn't reach GitHub" in err


def test_unreadable_json_is_reported_not_raised(fake_request):
    fake_request(FakeResponse(200, None, content=b"not json"))
    ok, err, _body = gh.get("/user", "tok")
    assert ok is False
    assert "couldn't read" in err.lower()


def test_never_raises_whatever_goes_wrong(fake_request):
    fake_request(raises=RuntimeError("something odd"))
    ok, err, body = gh.get("/user", "tok")
    assert (ok, body) == (False, {})
    assert "something odd" in err


# ── Pagination ────────────────────────────────────────────────────────────────

def test_get_all_walks_pages_until_a_short_one(monkeypatch):
    pages = [
        [{"id": n} for n in range(100)],
        [{"id": 100}, {"id": 101}],
    ]
    seen = []

    def _fake(method, url, **kw):
        seen.append(kw.get("params", {}).get("page"))
        idx = len(seen) - 1
        return FakeResponse(200, pages[idx] if idx < len(pages) else [])

    monkeypatch.setattr(gh.requests, "request", _fake)

    ok, err, items = gh.get_all("/repos/a/b/collaborators", "tok")
    assert (ok, err) == (True, "")
    assert len(items) == 102
    assert seen == [1, 2], "should stop as soon as a page comes back short"


def test_get_all_says_so_when_it_runs_out_of_pages(monkeypatch):
    """
    Every page comes back full, so there is always another one. `get_all` used to
    stop at `max_pages` and return ok=True with the short list, making a truncated
    answer indistinguishable from a complete one — a caller would render 1000 of
    1200 pull requests and say nothing about the rest.

    Found by a live test that had quietly depended on the test repo staying under the
    cap, and began failing once it grew past it. The two `get_all` tests around this
    one both stop early on a short page, so neither had ever reached this branch.
    """
    def _fake(method, url, **kw):
        return FakeResponse(200, [{"id": kw["params"]["page"]}])   # always full

    monkeypatch.setattr(gh.requests, "request", _fake)

    ok, err, items = gh.get_all("/repos/a/b/collaborators", "tok",
                                per_page=1, max_pages=3)

    assert ok is False, "a truncated collection was reported as complete"
    assert len(items) == 3, "the partial results should still be returned"
    assert "more" in err.lower(), f"the message should explain why: {err!r}"


def test_get_all_reports_a_mid_walk_failure(monkeypatch):
    def _fake(method, url, **kw):
        if kw.get("params", {}).get("page") == 1:
            return FakeResponse(200, [{"id": n} for n in range(100)])
        return FakeResponse(403, {"message": "API rate limit exceeded"})

    monkeypatch.setattr(gh.requests, "request", _fake)

    ok, err, _items = gh.get_all("/repos/a/b/collaborators", "tok")
    assert ok is False
    assert "rate limit" in err
