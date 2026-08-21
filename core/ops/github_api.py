"""Thin GitHub REST client.

Every call site used to inline `requests.<verb>(url, headers={...}, timeout=N)` in a
blanket try/except.  These helpers keep that shape but return the same
`(ok, error, payload)` triple everywhere, so callers stop re-deriving error strings.

Like the rest of `core/ops`, nothing here raises — failures come back as `ok=False`
with a human-readable `error`.
"""
from __future__ import annotations

import requests

API_ROOT = "https://api.github.com"


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _error_from(resp) -> str:
    """GitHub returns {"message": ...} on error; fall back to the status code."""
    try:
        body = resp.json()
        if isinstance(body, dict):
            msg = body.get("message")
            if msg:
                errs = body.get("errors") or []
                detail = "; ".join(
                    e.get("message", "") for e in errs
                    if isinstance(e, dict) and e.get("message")
                )
                return f"{msg} ({detail})" if detail else msg
    except Exception:
        pass
    return f"HTTP {resp.status_code}"


def request(
    method: str,
    path: str,
    token: str,
    *,
    json: dict | None = None,
    params: dict | None = None,
    timeout: int = 15,
    ok_codes: tuple = (200, 201, 202, 204),
) -> tuple[bool, str, object]:
    """
    Call the GitHub API.  Returns (ok, error, payload).

    `path` is either a full URL or a path relative to the API root ("/repos/x/y").
    `payload` is the decoded JSON body, or {} when there is no body (e.g. 204).
    """
    url = path if path.startswith("http") else f"{API_ROOT}{path}"
    try:
        resp = requests.request(
            method, url, headers=_headers(token),
            json=json, params=params, timeout=timeout,
        )
    except requests.exceptions.Timeout:
        return False, "GitHub took too long to respond — check your connection.", {}
    except requests.exceptions.ConnectionError:
        return False, "Couldn't reach GitHub — check your connection.", {}
    except Exception as e:
        return False, str(e), {}

    if resp.status_code not in ok_codes:
        return False, _error_from(resp), {}

    if resp.status_code == 204 or not (resp.content or b"").strip():
        return True, "", {}
    try:
        return True, "", resp.json()
    except Exception:
        return False, "GitHub sent a response we couldn't read.", {}


def get(path: str, token: str, **kw) -> tuple[bool, str, object]:
    return request("GET", path, token, ok_codes=kw.pop("ok_codes", (200,)), **kw)


def post(path: str, token: str, **kw) -> tuple[bool, str, object]:
    return request("POST", path, token, ok_codes=kw.pop("ok_codes", (200, 201, 202)), **kw)


def patch(path: str, token: str, **kw) -> tuple[bool, str, object]:
    return request("PATCH", path, token, ok_codes=kw.pop("ok_codes", (200,)), **kw)


def put(path: str, token: str, **kw) -> tuple[bool, str, object]:
    return request("PUT", path, token, ok_codes=kw.pop("ok_codes", (200, 201, 204)), **kw)


def get_all(path: str, token: str, *, per_page: int = 100, max_pages: int = 10,
            params: dict | None = None, timeout: int = 15) -> tuple[bool, str, list]:
    """
    GET a paginated collection, following pages until exhausted or `max_pages`.

    Running out of pages is reported as a failure *with* the partial list — the same
    shape already used when a page errors mid-way. It used to return `ok=True` and
    the short list, which made a truncated answer indistinguishable from a complete
    one: a caller would render 1000 of 1200 pull requests and say nothing. The commit
    graph already treats exactly this situation as something to surface rather than
    swallow (see `_TruncationBanner`); this brings the API helper into line.

    The partial list still comes back, so a caller that would rather show what it has
    than show nothing can choose to.
    """
    out: list = []
    page = 1
    while page <= max_pages:
        p = dict(params or {})
        p.update({"per_page": per_page, "page": page})
        ok, err, body = get(path, token, params=p, timeout=timeout)
        if not ok:
            return False, err, out
        if not isinstance(body, list):
            return False, "Unexpected response from GitHub.", out
        out.extend(body)
        if len(body) < per_page:
            return True, "", out
        page += 1
    # Every page came back full, so there is at least one more we never fetched.
    return False, (f"Only the first {len(out)} items could be loaded — there are "
                   f"more than this view can show."), out
