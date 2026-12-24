"""The Song ZIP with a room on its mixes: identity, reuse, charges and failures (SIG-258)."""

import asyncio
import json
import zipfile
from pathlib import Path

import numpy as np
import pytest

from src.backend import reverb_audio, sing_all_package as package
from src.backend.reverb import DEFAULT_REVERB, ReverbSetting
from src.backend.sing_all_mix import FULL_INSTRUMENTS_DB, PART_DOMINANT_INSTRUMENTS_DB, Stem, balanced_mix
from tests.test_song_zip import workspace  # noqa: F401 - pytest fixture
from tests.test_song_zip_credits import _balance, _reservations

ROOT_NAME = "Practice - Sing All/"


def _set(w, space, amount):
    w.player["reverb"] = ReverbSetting(space=space, amount_percent=amount).stored()


async def _build(w):
    quote = await w.quote()
    status, _ = await w.start(quote)
    return quote, (await w.work(quote) if status == 202 else w.export(quote["export_id"]).get().to_dict())


def test_a_room_is_on_every_mix_and_on_nothing_else(workspace):  # noqa: F811
    w = workspace
    w.instruments()
    lyrics = w.take("Soprano", "P1")
    solfege = w.take("Soprano", "P1", mode="solfege")
    w.parent([lyrics, solfege], mixes="all")
    _set(w, "church", 40)

    async def scenario():
        # The package's own mixes are dry, so all four are made again.
        quote, record = await _build(w)
        assert quote["credits"] == 4
        assert json.loads(record["manifest"])["reverb"] == {
            "space": "church", "amountPercent": 40, "presetVersion": "v1"}
        with zipfile.ZipFile(record["zipPath"]) as archive:
            for take, mode in ((lyrics, "lyrics"), (solfege, "solfège")):
                source = Path(w.jobs[take]["losslessOutputPath"])
                assert archive.read(f"{ROOT_NAME}1 Solo vocals/Soprano ({mode}).wav") == source.read_bytes()
                expected, _ = balanced_mix(
                    [Stem("Soprano", package._read_wav(source)[0])],
                    np.full((16000, 2), 0.012, dtype=np.float32), FULL_INSTRUMENTS_DB, 16000,
                    ReverbSetting(space="church", amount_percent=40))
                mix = np.frombuffer(archive.read(f"{ROOT_NAME}3 Full mixes/Full mix ({mode}).mp3"), np.float32)
                np.testing.assert_allclose(mix, expected.ravel())

    asyncio.run(scenario())


def test_every_mix_of_a_new_song_has_the_default_room_and_the_solo_tracks_stay_dry(workspace):  # noqa: F811
    w = workspace
    w.instruments()
    takes = {"Soprano": w.take("Soprano", "P1"), "Alto": w.take("Alto", "P2")}
    w.parent(list(takes.values()), mixes="all")
    w.player["reverb"] = DEFAULT_REVERB.stored()

    async def scenario():
        quote, record = await _build(w)
        assert quote["credits"] == 3
        assert json.loads(record["manifest"])["reverb"] == {
            "space": "studio", "amountPercent": 30, "presetVersion": "v1"}
        with zipfile.ZipFile(record["zipPath"]) as archive:
            names = archive.namelist()
            stems = {}
            for part, take in takes.items():
                source = Path(w.jobs[take]["losslessOutputPath"])
                solo = next(name for name in names if "1 Solo vocals/" in name and part in name)
                assert archive.read(solo) == source.read_bytes()
                stems[part] = Stem(part, package._read_wav(source)[0])
            instruments = np.full((16000, 2), 0.012, dtype=np.float32)
            mixes = [name for name in names if name.endswith(".mp3")]
            assert len(mixes) == 3
            for name in mixes:
                part = next((part for part in stems if part in name), None)
                made = np.frombuffer(archive.read(name), np.float32)
                chosen = [stems[part]] if part else list(stems.values())
                level = PART_DOMINANT_INSTRUMENTS_DB if part else FULL_INSTRUMENTS_DB
                expected, _ = balanced_mix(chosen, instruments, level, 16000, DEFAULT_REVERB)
                np.testing.assert_allclose(made, expected.ravel())

    asyncio.run(scenario())


def test_a_song_from_before_rooms_reuses_its_dry_mixes_for_free(workspace):  # noqa: F811
    w = workspace
    w.parent([w.take("Soprano", "P1")])

    async def scenario():
        _set(w, "off", 30)
        off, _ = await _build(w)
        spent = _balance(w)
        w.player.pop("reverb")
        quote = await w.quote()
        assert (quote["manifest_hash"], quote["credits"]) == (off["manifest_hash"], 0)
        assert _balance(w) == spent

    asyncio.run(scenario())


def test_one_take_without_instruments_still_gets_a_wet_mix(workspace):  # noqa: F811
    w = workspace
    w.parent([w.take("Soprano", "P1")], mixes="full")
    _set(w, "studio", 30)

    async def scenario():
        quote, record = await _build(w)
        assert quote["credits"] == 1
        assert record["mixes"][0]["reused"] is False

    asyncio.run(scenario())


def test_each_room_and_amount_is_its_own_mix_and_dry_is_the_original(workspace):  # noqa: F811
    w = workspace
    w.parent([w.take("Soprano", "P1")])

    async def scenario():
        dry_quote, dry = await _build(w)
        assert "reverb" not in json.loads(dry["manifest"])
        identities = {dry["mixes"][0]["identityHash"]}
        for space, amount in (("church", 40), ("church", 41), ("cathedral", 40)):
            _set(w, space, amount)
            quote, record = await _build(w)
            assert quote["credits"] == 1
            identities.add(record["mixes"][0]["identityHash"])
            ready = await w.quote()
            assert (ready["state"], ready["credits"]) == ("ready", 0)
        assert len(identities) == 4
        spent = _balance(w)

        # Back to a mix already made, and to dry by Off, by 0% and with rooms turned off: all free.
        _set(w, "church", 40)
        assert (await w.quote())["credits"] == 0
        for space, amount in (("off", 40), ("cathedral", 0)):
            _set(w, space, amount)
            assert (await w.quote())["manifest_hash"] == dry_quote["manifest_hash"]
        _set(w, "church", 40)
        w.settings.reverb_enabled = False
        assert (await w.quote())["manifest_hash"] == dry_quote["manifest_hash"]
        assert _balance(w) == spent

    asyncio.run(scenario())


def test_a_change_after_the_quote_needs_a_new_quote_and_one_after_the_start_does_not(workspace):  # noqa: F811
    w = workspace
    w.parent([w.take("Soprano", "P1")])
    _set(w, "church", 40)

    async def scenario():
        stale = await w.quote()
        _set(w, "church", 60)
        status, current = await w.start(stale)
        assert status == 409 and current["manifest_hash"] != stale["manifest_hash"]
        assert not _reservations(w)
        assert (await w.start(current))[0] == 202
        _set(w, "off", 60)
        record = await w.work(current)
        assert json.loads(record["manifest"])["reverb"]["amountPercent"] == 60

    asyncio.run(scenario())


@pytest.mark.parametrize("when", ["before the start", "during the build"])
def test_a_missing_room_never_charges_or_ships_a_dry_mix(workspace, monkeypatch, tmp_path, when):  # noqa: F811
    w = workspace
    w.parent([w.take("Soprano", "P1")])
    _set(w, "church", 40)
    before = _balance(w)

    def lose_the_rooms():
        monkeypatch.setattr(reverb_audio, "ROOMS_DIR", tmp_path / "no-rooms")
        reverb_audio._room.cache_clear()

    async def scenario():
        quote = await w.quote()
        if when == "before the start":
            lose_the_rooms()
            assert await w.start(quote) == (409, {"code": "room_unavailable"})
            assert not _reservations(w)
        else:
            assert (await w.start(quote))[0] == 202
            lose_the_rooms()
            from src.backend import song_zip
            await song_zip.run_song_zip(quote["export_id"], w.orchestrator)
            record = w.export(quote["export_id"]).get().to_dict()
            assert (record["state"], record["error"]) == ("failed", "room_unavailable")
        assert _balance(w) == before
        monkeypatch.undo()
        reverb_audio._room.cache_clear()

    asyncio.run(scenario())
