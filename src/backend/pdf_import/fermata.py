"""Synchronous client for the private Fermata PDF reader."""

from __future__ import annotations

import logging
import math
import os

import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from pydantic import BaseModel, Field, ValidationError

from .logs import log_error


class FermataUnavailable(RuntimeError):
    """The reader could not be reached or failed to serve the request."""


class FermataUnreadable(ValueError):
    """The reader rejected the document or returned an invalid result."""


class PdfTooLarge(ValueError):
    """The PDF exceeds the reader's body limit."""


class Refusal(BaseModel):
    reason: str


Box = tuple[float, float, float, float]


class StaffBar(BaseModel):
    number: str
    staff: str
    bbox: Box


class Page(BaseModel):
    page: int
    width_pt: float
    height_pt: float
    systems: int
    bars: list[StaffBar]


class Unread(BaseModel):
    bar: int
    staff: str
    reason: str


class BarText(BaseModel):
    staff: str
    bar: str
    fmn: str


class Choice(BaseModel):
    label: str
    rewrite: list[BarText]


class Question(BaseModel):
    id: str
    bar: str
    bars: list[str]
    staves: list[str]
    kind: str
    ask: str
    why: str
    page: int  # Copyist questions use zero-based pages, unlike Page.page.
    spot: list[Box]
    choices: list[Choice]
    draft: list[BarText] = Field(default_factory=list)


class Stats(BaseModel):
    ms: int
    systems: int
    bars: int
    notes: int
    syllables: int


class FermataReview(BaseModel):
    copyist_rev: str = Field(alias="copyistRev")
    reader_version: str = Field(alias="readerVersion")
    refusal: Refusal | None
    musicxml: str
    fmn: str
    pages: list[Page]
    unread: list[Unread]
    questions: list[Question]
    latent: list[Question]
    stats: Stats

    @property
    def music_pages(self) -> int:
        return sum(page.systems > 0 for page in self.pages)

    @property
    def staff_bars(self) -> int:
        return sum(len(page.bars) for page in self.pages)

    @property
    def unread_staff_bars(self) -> int:
        return len(self.unread)


def _headers(url: str) -> dict[str, str]:
    headers = {"Content-Type": "application/pdf"}
    auth = os.getenv("FERMATA_READER_AUTH", "id_token")
    if auth == "id_token":
        try:
            token = id_token.fetch_id_token(Request(), url)
        except (GoogleAuthError, OSError, ValueError) as exc:
            raise FermataUnavailable("Cannot authenticate to Fermata") from exc
        headers["Authorization"] = f"Bearer {token}"
    elif auth != "none":
        raise FermataUnavailable("Invalid FERMATA_READER_AUTH")
    return headers


def _post(path: str, pdf: bytes) -> dict:
    url = os.getenv("FERMATA_READER_URL", "").strip().rstrip("/")
    if not url:
        raise FermataUnavailable("FERMATA_READER_URL is unset")
    try:
        timeout = float(os.getenv("FERMATA_READER_TIMEOUT_SECONDS", "30"))
    except ValueError as exc:
        raise FermataUnavailable("Invalid Fermata timeout") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise FermataUnavailable("Invalid Fermata timeout")

    headers = _headers(url)
    for attempt in range(2):
        try:
            response = httpx.post(
                url + path, content=pdf, headers=headers, timeout=timeout
            )
        except (httpx.NetworkError, httpx.TimeoutException) as exc:
            log_error("reader_unreachable", exc, logging.WARNING, path=path, attempt=attempt + 1)
            if attempt == 0:
                continue
            raise FermataUnavailable("Cannot reach Fermata") from exc
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            raise FermataUnavailable("Fermata request failed") from exc
        if not response.is_server_error:
            break
    answer = f"{path} {response.status_code}: {response.text[:1500]}"
    if response.status_code == 413:
        raise PdfTooLarge("Fermata PDF limit exceeded")
    if response.is_client_error:
        raise FermataUnreadable(f"Fermata rejected PDF ({answer})")
    if not response.is_success:
        raise FermataUnavailable(f"Fermata failed ({answer})")
    try:
        data = response.json()
    except ValueError as exc:
        raise FermataUnreadable("Invalid Fermata JSON") from exc
    if not isinstance(data, dict):
        raise FermataUnreadable("Expected a Fermata JSON object")
    return data


def read(pdf: bytes) -> FermataReview:
    """Return the draft or a normal refusal, including copyist's review data."""
    try:
        return FermataReview.model_validate(_post("/read", pdf))
    except ValidationError as exc:
        raise FermataUnreadable("Invalid Fermata review") from exc


def facts(pdf: bytes) -> dict:
    """Return the original PDF facts for the validator."""
    data = _post("/facts", pdf)
    for key in ("pages", "systems"):
        items = data.get(key)
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            raise FermataUnreadable(f"Invalid Fermata facts field {key}")
    return data
