"""Calls to Google Cloud's REST APIs, as this process's own service account.

GOOGLE_API_STUB_URL sends every call to scripts/google_api_stub.py instead, for local dev and tests: the same requests,
to https://HOST/PATH as STUB/HOST/PATH.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache

SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class GoogleApiError(RuntimeError):
    """`status` is the HTTP status, or None when no answer came."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def stub() -> str:
    url = os.getenv("GOOGLE_API_STUB_URL", "").strip().rstrip("/")
    if url and os.getenv("APP_ENV") != "dev":
        raise GoogleApiError("GOOGLE_API_STUB_URL is for local dev only (APP_ENV=dev)")
    return url


@lru_cache(maxsize=4)
def _credentials(project):
    from google.auth import default

    credentials = default(scopes=[SCOPE])[0]
    return credentials.with_quota_project(project) if project else credentials


def _session(project):
    import requests
    from google.auth.transport.requests import AuthorizedSession

    if stub():
        session = requests.Session()
        session.headers["Authorization"] = "Bearer stub"
    else:
        session = AuthorizedSession(_credentials(project))
    return session


def _problem(status: int, data: bytes) -> str:
    try:
        error = json.loads(data)["error"]
        return f"{status} {error.get('status', '')}: {error.get('message', '')}"[:500]
    except (ValueError, KeyError, TypeError, AttributeError):
        return f"{status} {data[:200].decode('utf-8', 'replace')}"


def call(
    method: str,
    url: str,
    body: dict | None = None,
    *,
    timeout: float = 30,
    max_reply: int = 1024 * 1024,
    project: str | None = None,
) -> dict:
    """The answer's JSON. Raises GoogleApiError with Google's own message. `project`: the one the call counts for, when
    that is not our account's own."""
    import requests
    from google.auth.exceptions import GoogleAuthError

    address = f"{stub()}/{url.removeprefix('https://')}" if stub() else url
    try:
        with (
            _session(project) as session,
            session.request(method, address, json=body, timeout=(10, timeout), stream=True) as reply,
        ):
            data = bytearray()
            for piece in reply.iter_content(65536):
                data += piece
                if len(data) > max_reply:
                    raise GoogleApiError("the answer is too long", reply.status_code)
            status = reply.status_code
    except (requests.RequestException, GoogleAuthError) as exc:
        raise GoogleApiError(f"{type(exc).__name__}: {exc}"[:500]) from exc
    if not 200 <= status < 300:
        raise GoogleApiError(_problem(status, bytes(data)), status)
    try:
        answer = json.loads(data or b"{}")
    except ValueError as exc:
        raise GoogleApiError("the answer is not JSON", status) from exc
    if not isinstance(answer, dict):
        raise GoogleApiError("the answer is not a JSON object", status)
    return answer
