"""Sing All boundary for mixed-engine jobs. No billing or synthesis side effects."""

import asyncio

from src.backend.synthesis_pricing import credits_for_duration

from .catalog import digest, enabled, unit
from .engine import bind_price


def voices(banks):
    return [v for v in banks if v.get("engine") != "chimera" or enabled(sing_all=True)]


def is_native(item):
    return item.get("type") == "take" and item.get("engine") == "chimera"


def _price(item, plan):
    secs = item["estimatedSeconds"]
    price = max(1, credits_for_duration(secs, unit()))
    frozen = bind_price(plan, secs, price, item_id=item["itemId"])
    item.update(
        engine="chimera",
        unitSeconds=unit(),
        creditsReserved=price,
        pricingVersion=frozen["pricingVersion"],
        pricingDigest=frozen["pricingDigest"],
        chimeraPlan=frozen,
    )


async def bind_items(
    orchestrator,
    items,
    rows,
    banks,
    style,
    score,
    summary,
    uid,
    sid,
    language,
    verse,
    repeats,
):
    native = {b["id"]: b for b in banks if b.get("engine") == "chimera"}
    if not native:
        return
    selected = {
        r["rowId"]: r for r in rows if r.get("include") and r["voice"] in native
    }
    parts = {p["part_id"]: p for p in summary.get("parts", [])}

    async def plan_all():
        for item in items:
            if item["type"] != "take" or item["rowId"] not in selected:
                continue
            row = selected[item["rowId"]]
            pid = row.get("partId") or row["sourcePartId"]
            if row.get("split") or item["mode"] != "lyrics" or pid not in parts:
                raise ValueError(
                    "Prepare the part first and select written lyrics for CHIMERA"
                )
            selection = next(
                (
                    l
                    for l in parts[pid].get("lyric_selections", [])
                    if str(l.get("number")) == str(verse)
                ),
                None,
            )
            if not selection or selection != score.get("selected_lyric_selection"):
                raise ValueError("Load the selected lyric line before quoting CHIMERA")
            controls = style.get("controls", {}).get(row["rowId"], {})
            args = dict(
                voicebank=row["voice"],
                language=language,
                expand_repeats=repeats,
                part_id=pid,
                lyric_selection=selection,
                **controls,
            )
            plan = await orchestrator._plan_native_take(
                args, score, sid, uid, parent=True
            )
            if not plan:
                raise ValueError("Singer unavailable")
            item["lyricSelection"] = selection
            _price(item, plan)

    await asyncio.wait_for(plan_all(), 5)


def refresh_retry(original, items):
    from src.api.voicebank_cache import get_manifest_voicebank_metadata

    from .engine import revision

    requested = [i for i in items if is_native(i) and not i.get("carried")]
    if not requested:
        return None
    for item in requested:
        plan = item["chimeraPlan"]
        profile = get_manifest_voicebank_metadata(plan["singer"])
        if (
            not enabled(sing_all=True)
            or not profile.get("enabled")
            or digest(profile) != plan["profile"]
            or revision() != plan["revision"]
        ):
            raise ValueError("CHIMERA singer has changed")
        _price(item, plan)
    return digest(
        [
            original["jobId"],
            original["finalScoreVersion"],
            [
                (i["itemId"], i["creditsReserved"], i.get("pricingDigest"))
                for i in items
            ],
        ]
    )


def price_fields(item):
    if is_native(item):
        return {k: item[k] for k in ("engine", "pricingVersion", "pricingDigest")}
    return None
