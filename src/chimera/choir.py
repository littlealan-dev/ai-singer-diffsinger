"""Sing All boundary for mixed-engine jobs. No billing or synthesis side effects."""

from src.backend.synthesis_pricing import credits_for_duration

from .catalog import digest, enabled, unit
from .engine import bind_price


def voices(banks):
    return [
        v
        for v in banks
        if v.get("engine") not in ("chimera", "chimera_soulx")
        or enabled(sing_all=True, engine=v["engine"])
    ]


def is_native(item):
    return item.get("type") == "take" and item.get("engine") in (
        "chimera",
        "chimera_soulx",
    )


def _price(item, plan):
    secs = item["estimatedSeconds"]
    price = max(1, credits_for_duration(secs, unit(plan["engine"])))
    frozen = bind_price(plan, secs, price, item_id=item["itemId"])
    item.update(
        engine=plan["engine"],
        unitSeconds=unit(plan["engine"]),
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
    summary,
    uid,
    sid,
    language,
):
    native = {
        b["id"]: b for b in banks if b.get("engine") in ("chimera", "chimera_soulx")
    }
    if not native:
        return
    selected = {
        r["rowId"]: r for r in rows if r.get("include") and r["voice"] in native
    }
    parts = {p["part_id"]: p for p in summary.get("parts", [])}

    for item in items:
        if item["type"] != "take" or item["rowId"] not in selected:
            continue
        row = selected[item["rowId"]]
        pid = row.get("partId") or row["sourcePartId"]
        if row.get("split") or item["mode"] != "lyrics" or pid not in parts:
            raise ValueError(
                "Prepare the part first and select written lyrics for CHIMERA"
            )
        # The shared runner resolves the requested verse when starting the take.
        args = dict(
            voicebank=row["voice"],
            language=language,
            part_id=pid,
            **style.get("controls", {}).get(row["rowId"], {}),
        )
        settings = await orchestrator._resolve_native_take(
            args, None, sid, uid, duration=item["estimatedSeconds"], parent=True
        )
        if not settings:
            raise ValueError("Singer unavailable")
        _price(item, settings)


def refresh_retry(original, items):
    from src.api.voicebank_cache import get_manifest_voicebank_metadata

    from . import composite
    from .engine import revision

    requested = [i for i in items if is_native(i) and not i.get("carried")]
    if not requested:
        return None
    for item in requested:
        plan = item["chimeraPlan"]
        profile = get_manifest_voicebank_metadata(plan["singer"])
        if (
            not enabled(sing_all=True, engine=plan["engine"])
            or not profile.get("enabled")
            or digest(profile) != plan["profile"]
            or (
                composite.revision()
                if plan["engine"] == composite.ENGINE
                else revision()
            )
            != plan["revision"]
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
