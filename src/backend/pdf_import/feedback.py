"""The user's rating of a converted score, and the credits it gives back (docs/specs/sig-246-feedback-spec.md)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from google.api_core.exceptions import GoogleAPICallError
from google.cloud import firestore

from src.backend import credits
from src.backend.billing_config import _env_datetime
from src.backend.feedback import FeedbackError, normalize_feedback_comment

from .logs import log_error
from .records import ImportErrorCode, event, now, read

CLAIM_LIFE = timedelta(days=30)  # after the conversion
MAX_COMMENT = 1000


def _percent():
    """The share of the price a rating gives back. None: no form."""
    text = os.getenv("PDF_IMPORT_FEEDBACK_PERCENT", "").strip()
    if not text:
        return None
    percent = int(text)
    if not 0 <= percent <= 100:
        raise ValueError(f"PDF_IMPORT_FEEDBACK_PERCENT is {percent}, not 0 to 100")
    return percent


def offer(charged):
    """What a rating of this conversion gives back while the campaign runs, fixed when the conversion is done."""
    try:
        percent = _percent()
    except ValueError as exc:  # a wrong setting must not stop a score that is ready
        log_error("feedback_setting", exc)
        return None
    if percent is None:
        return None
    amount = -(-charged * percent // 100)
    return dict(credits=amount, percent=percent, until=(now() + CLAIM_LIFE).isoformat() if amount else None)


def _claimable(offered):
    """The credits a rating gives back now, and until when: (0, None) once the 30 days or the campaign are over.

    PDF_IMPORT_FEEDBACK_ENDS_AT is the campaign's end. It is read each time, so it counts for every conversion.
    """
    if not offered["until"]:
        return 0, None
    until = datetime.fromisoformat(offered["until"])
    try:
        campaign_end = _env_datetime("PDF_IMPORT_FEEDBACK_ENDS_AT")
    except ValueError as exc:
        log_error("feedback_setting", exc)
        return 0, None
    if campaign_end:
        until = min(until, campaign_end)
    return (offered["credits"], until.isoformat()) if now() < until else (0, None)


def view(record):
    """What the browser gets: null when there is no form. The text never goes back."""
    offered, given = record.get("feedbackOffer"), record.get("feedbackGiven")
    if not offered or record.get("status") != "done":
        return None
    if given:
        return dict(credits=given["credits"], until=None, rating=given["rating"])
    amount, until = _claimable(offered)
    return dict(credits=amount, until=until, rating=None)


def checked(body):
    """The rating, the text, and whether the button promised credits.

    The text is only ever stored: never run, shown or given to a model.
    """
    rating, comment, claim = body.get("rating"), body.get("comment", ""), body.get("claim", False)
    if type(rating) is not int or not 0 <= rating <= 100 or not isinstance(comment, str) or type(claim) is not bool:
        raise ImportErrorCode(400, "feedback_invalid")
    try:
        return rating, normalize_feedback_comment(comment, limit=MAX_COMMENT, remove_control_chars=True), claim
    except FeedbackError as exc:
        raise ImportErrorCode(400, "feedback_invalid") from exc


def _app_version(body):
    """Only for our own study: whatever is wrong with it, the rating is saved."""
    version = body.get("appVersion")
    if not isinstance(version, str):
        return None
    return normalize_feedback_comment(version[:40], remove_control_chars=True) or None


def submit(store, record, body):
    """Save the rating and give the credits back in one write, once per conversion.

    A claim that arrives after the deadline saves nothing: the user decides whether to rate without credits.
    """
    rating, comment, claim = checked(body)
    quote = store.quote(record["repair"]["quoteId"]) if record.get("repair") else {}
    ref, saved = store.db.collection("pdfImportFeedback").document(record["id"]), store.ref(record["id"])

    @firestore.transactional
    def write(tx):
        already = ref.get(transaction=tx).exists
        current = read(saved, tx)
        if already:
            return current, None
        offered = current.get("feedbackOffer")
        if current.get("status") != "done" or not offered:
            raise ImportErrorCode(409, "feedback_closed")
        repair, result, at = current["repair"], current["result"], now()
        amount, _ = _claimable(offered)
        if claim and not amount:
            raise ImportErrorCode(409, "feedback_offer_expired")
        # The last reads and the first writes are in here.
        split = credits.give_back_credits_in_transaction(
            tx, store.db, current["uid"], repair["reservationId"], amount, at,
            ledger_id=f"feedback_credit_pdf-import-{current['id']}", ledger_type="feedback_credit",
            session_id=current["sessionId"],
        ) if amount else dict(planCredits=0, packCredits=0)
        versions = repair.get("versions") or {}
        tx.create(ref, dict(
            importId=current["id"],
            uid=current["uid"],
            sessionId=current["sessionId"],
            rating=rating,
            comment=comment,
            commentLength=len(comment),
            createdAt=at,
            creditsCharged=result["charged"],
            creditsClaimed=amount,
            bars=result["bars"],
            circledBars=quote.get("circledBars"),
            doubts=len(result["doubts"]),
            model=versions.get("model"),
            prompt=versions.get("prompt"),
            copyistRev=(current.get("fermata") or {}).get("copyistRev"),
            appVersion=_app_version(body),
        ))
        given = dict(rating=rating, credits=amount, at=at.isoformat())
        tx.update(saved, dict(feedbackGiven=given))
        return current | dict(feedbackGiven=given), split

    try:
        current, split = write(store.db.transaction())
    except GoogleAPICallError as exc:  # asking again is safe
        raise ImportErrorCode(503, "feedback_unavailable") from exc
    if split is not None:
        given = current["feedbackGiven"]
        event(current, "feedback", rating=rating, commentLength=len(comment), credits=given["credits"],
              planCredits=split["planCredits"], packCredits=split["packCredits"])
    return current
