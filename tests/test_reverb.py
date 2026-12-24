"""The Reverb setting, its room files, and the mixes made with them (SIG-258)."""

import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from pydantic import ValidationError
from scipy.signal import butter, sosfiltfilt

from scripts.reverb.generate_rooms import ROOMS, write_rooms
from src.backend import reverb_audio, songs
from src.backend.app_help import APP_HELP
from src.backend.audio_mix import MixTrackSource, render_mix_to_wav
from src.backend.reverb import (
    DEFAULT_REVERB, DRY, ReverbChange, ReverbSetting, changed, from_stored, of_player,
)
from src.backend.reverb_audio import RoomUnavailableError, apply_room, require_room
from src.backend.sing_all_mix import Stem, balanced_mix
from src.mcp.tools import list_tools
from tests.test_app_help import _ScriptedClient
from tests.test_backend_api import (  # noqa: F401 - pytest fixtures
    _create_session, _upload_score, client, client_with_env,
)
from tests.test_score_job_history import workspace  # noqa: F401 - pytest fixture
from tests.test_songs_backend import _mix, _upload

OWNER = "reverb-owner"
ROOT = Path(__file__).resolve().parents[1]
SERVER_ROOMS = ROOT / "src/backend/reverb_rooms/v1"
CHURCH = ReverbSetting(space="church", amount_percent=40)
ENABLED = {"BACKEND_REVERB_ENABLED": "true"}
EXPORT_ENABLED = {**ENABLED, "BACKEND_EXPORT_MIX_ENABLED": "true"}


# --- The setting -------------------------------------------------------------------------------

@pytest.mark.parametrize("stored", [
    None, {}, "church", {"space": "garage", "amountPercent": 40, "presetVersion": "v1"},
    {"space": "church", "amountPercent": 101, "presetVersion": "v1"},
    {"space": "church", "amountPercent": 40, "presetVersion": "v9"},
])
def test_a_song_without_a_usable_setting_stays_dry(stored):
    assert from_stored(stored) == DRY == ReverbSetting(
        space="off", amount_percent=30, preset_version="v1")


def test_a_song_turned_off_stays_off():
    off = ReverbSetting(space="off", amount_percent=30)
    assert from_stored(off.stored()) == off
    assert not off.active and not DRY.active


def test_a_setting_reads_back_as_saved_and_belongs_to_its_score():
    assert CHURCH.stored() == {"space": "church", "amountPercent": 40, "presetVersion": "v1"}
    assert from_stored(CHURCH.stored()) == CHURCH
    player = {"scoreId": "score", "reverb": CHURCH.stored()}
    assert of_player(player, "score") == CHURCH
    assert of_player(player, "another-score") == of_player(None, "score") == DRY


@pytest.mark.parametrize("space,amount,active", [
    ("off", 80, False), ("church", 0, False), ("church", 1, True),
])
def test_off_and_zero_are_both_dry(space, amount, active):
    assert ReverbSetting(space=space, amount_percent=amount).active is active


@pytest.mark.parametrize("current,change,expected", [
    (("off", 30), {"space": "church", "amount_percent": 40}, ("church", 40)),
    (("off", 45), {"space": "studio"}, ("studio", 45)),
    (("church", 45), {"space": "off"}, ("off", 45)),
    (("church", 45), {"amount_change": -10}, ("church", 35)),
    (("church", 5), {"amount_change": -10}, ("church", 0)),
    (("church", 95), {"amount_change": 10}, ("church", 100)),
    (("church", 45), {"amount_percent": 0}, ("church", 0)),
    (("church", 45), {}, ("church", 45)),
    # Off, and only an amount named: nobody has chosen a room yet.
    (("off", 45), {"amount_percent": 60}, None),
    (("off", 45), {"amount_change": 10}, None),
])
def test_a_chat_request_changes_only_what_it_names(current, change, expected):
    result = changed(ReverbSetting(space=current[0], amount_percent=current[1]),
                     ReverbChange.model_validate(change))
    assert (result and (result.space, result.amount_percent)) == expected


@pytest.mark.parametrize("bad", [
    {"space": "garage", "amount_percent": 30, "preset_version": "v1"},
    {"space": "church", "amount_percent": 30.5, "preset_version": "v1"},
    {"space": "church", "amount_percent": True, "preset_version": "v1"},
    {"space": "church", "amount_percent": -1, "preset_version": "v1"},
    {"space": "church", "amount_percent": 30, "preset_version": "v2"},
])
def test_a_page_cannot_save_an_unknown_room_amount_or_version(bad):
    with pytest.raises(ValidationError):
        _mix("score", reverb=bad)


def test_saving_the_mix_keeps_the_room_when_an_older_page_leaves_it_out(workspace):  # noqa: F811
    store, _, _ = workspace

    async def scenario():
        sid = (await store.create_session(OWNER)).id
        score_id = await _upload(store, sid)
        other = (await store.create_session(OWNER)).id
        other_score = await _upload(store, other)
        await store.save_mix(sid, OWNER, _mix(score_id, reverb=CHURCH.model_dump()))
        await store.save_mix(sid, OWNER, _mix(score_id))
        assert (await store.get_player(sid, OWNER))["reverb"] == CHURCH.stored()

        # The chat changes the same record.
        assert await store.change_reverb(sid, OWNER, ReverbChange(amount_change=-10)) == ReverbSetting(
            space="church", amount_percent=30)
        revision = (await store.get_player(sid, OWNER))["revision"]
        await store.change_reverb(sid, OWNER, ReverbChange(space="church"))
        assert (await store.get_player(sid, OWNER))["revision"] == revision
        with pytest.raises(PermissionError):
            await store.change_reverb(sid, "someone-else", ReverbChange(space="off"))

        # Another Song is not touched: its amount is still counted from the default.
        assert of_player(await store.get_player(other, OWNER), other_score) == DEFAULT_REVERB
        assert await store.change_reverb(other, OWNER, ReverbChange(amount_change=10)) == ReverbSetting(
            space="studio", amount_percent=40)
        # Off, an amount alone names no room, and nothing is saved.
        await store.change_reverb(other, OWNER, ReverbChange(space="off"))
        assert await store.change_reverb(other, OWNER, ReverbChange(amount_change=10)) is None
        assert of_player(await store.get_player(other, OWNER), other_score) == ReverbSetting(
            space="off", amount_percent=40)

        # A new score starts with the default.
        new_score = await _upload(store, sid)
        response = songs.player_response(await store.get_player(sid, OWNER), score_id=new_score)
        assert response["reverb"] == DEFAULT_REVERB.model_dump()

    asyncio.run(scenario())


def _forget_the_room(store, sid):
    """Leave the Song's player as an upload saved it before rooms."""
    if hasattr(store, "_player_ref"):
        from google.cloud.firestore import DELETE_FIELD
        store._player_ref(sid).update({"reverb": DELETE_FIELD})
    else:
        store._sessions[sid].player.pop("reverb")


def test_a_song_from_before_rooms_stays_off_until_its_owner_chooses(workspace):  # noqa: F811
    store, _, _ = workspace

    async def scenario():
        sid = (await store.create_session(OWNER)).id
        score_id = await _upload(store, sid)
        _forget_the_room(store, sid)
        assert songs.player_response(
            await store.get_player(sid, OWNER), score_id=score_id)["reverb"] == DRY.model_dump()
        # Changing the volumes, or asking for "more", does not pick a room for them.
        await store.save_mix(sid, OWNER, _mix(score_id))
        assert await store.change_reverb(sid, OWNER, ReverbChange(amount_change=10)) is None
        assert of_player(await store.get_player(sid, OWNER), score_id) == DRY
        assert await store.change_reverb(sid, OWNER, ReverbChange(space="studio")) == DEFAULT_REVERB

    asyncio.run(scenario())


# --- The rooms ---------------------------------------------------------------------------------

def test_the_player_and_the_server_have_the_same_room_files():
    names = {path.name for path in SERVER_ROOMS.iterdir()}
    website = ROOT / "ui/public/reverb/v1"
    assert names == {path.name for path in website.iterdir()}
    assert len(names) == 9
    for name in names:
        assert (SERVER_ROOMS / name).read_bytes() == (website / name).read_bytes(), name
    manifest = json.loads((SERVER_ROOMS / "rooms.json").read_text())
    for space, room in manifest["rooms"].items():
        for rate, entry in room["files"].items():
            path = SERVER_ROOMS / entry["file"]
            info = sf.info(str(path))
            assert (info.samplerate, info.frames, info.channels) == (int(rate), entry["frames"], 2)
            assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"], (space, rate)


def test_the_v1_rooms_are_the_approved_ones():
    """Approved by ear on 2026-12-23. Saved Songs name v1, so a new sound is a new version."""
    listed = hashlib.sha256((SERVER_ROOMS / "rooms.json").read_bytes()).hexdigest()
    assert listed == "1f55aa80c2e5752981f3c3c07a052763462e6c8ccef8aa2c54c00e33c378a190"


def test_the_generator_still_makes_these_rooms(tmp_path):
    manifest = write_rooms((tmp_path,))
    assert set(manifest["rooms"]) == set(ROOMS)
    for path in SERVER_ROOMS.glob("*.wav"):
        # Another machine's FFT may differ in the last bit, so samples and not bytes.
        ours, _ = sf.read(str(path), always_2d=True)
        again, _ = sf.read(str(tmp_path / path.name), always_2d=True)
        np.testing.assert_allclose(again, ours, atol=2 ** -21, err_msg=path.name)


@pytest.mark.parametrize("space,seconds", [
    ("studio", 0.55), ("concert_hall", 1.85), ("church", 3.05), ("cathedral", 4.90),
])
def test_each_room_rings_for_its_stated_time(space, seconds):
    audio, rate = sf.read(str(SERVER_ROOMS / f"{space}-48000.wav"), always_2d=True)
    left, right = np.sum(audio ** 2, axis=0)
    assert 10 * np.log10(left / right) == pytest.approx(0, abs=0.1)
    # The stated time is that of the middle octaves, 500 and 1000 Hz.
    audio = sosfiltfilt(butter(4, (354, 1414), "band", fs=rate, output="sos"), audio, axis=0)
    remaining = 10 * np.log10(np.cumsum(np.sum(audio ** 2, axis=1)[::-1])[::-1] / np.sum(audio ** 2) + 1e-12)
    fall = (np.argmax(remaining < -35) - np.argmax(remaining < -5)) / rate
    assert 2 * fall == pytest.approx(seconds, rel=0.05)


# --- Putting a mix in a room -------------------------------------------------------------------

@pytest.mark.parametrize("rate", [44_100, 48_000])
@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("setting", [ReverbSetting(space="off", amount_percent=70),
                                     ReverbSetting(space="church", amount_percent=0)])
def test_off_and_zero_leave_the_mix_untouched(rate, channels, setting):
    mix = np.random.default_rng(1).normal(0, 0.1, (rate // 10, channels)).astype(np.float32)
    assert apply_room(mix, rate, setting) is mix


@pytest.mark.parametrize("rate", [44_100, 48_000])
def test_an_impulse_comes_back_as_dry_plus_the_scaled_room(rate):
    room, _ = sf.read(str(SERVER_ROOMS / f"church-{rate}.wav"), dtype="float32", always_2d=True)
    impulse = np.zeros((100, 1), dtype=np.float32)
    impulse[10] = 1
    wet = apply_room(impulse, rate, CHURCH)
    assert wet.shape == (100 + len(room) - 1, 2)
    expected = np.zeros_like(wet)
    expected[10:10 + len(room)] = room * 0.4
    expected[10] += 1
    np.testing.assert_allclose(wet, expected, atol=1e-6)


def test_left_and_right_go_through_their_own_side_of_the_room():
    mix = np.zeros((200, 2), dtype=np.float32)
    mix[0, 0] = 1
    wet = apply_room(mix, 48_000, CHURCH)
    assert np.max(np.abs(wet[:, 0])) == pytest.approx(1)
    assert np.max(np.abs(wet[:, 1])) < 1e-6


@pytest.mark.parametrize("rate", [22_050, 32_000, 88_200, 96_000])
def test_other_rates_have_the_same_level_and_length(rate):
    def level(at):
        tone = np.sin(2 * np.pi * 500 * np.arange(at * 3) / at).astype(np.float32)
        steady = apply_room(tone[:, None], at, ReverbSetting(space="studio", amount_percent=100))
        wet = steady[:len(tone)] - tone[:, None]
        return np.sqrt(np.mean(wet[at:2 * at] ** 2)), len(steady) / at

    amount, seconds = level(rate)
    expected, expected_seconds = level(48_000)
    assert 20 * np.log10(amount / expected) == pytest.approx(0, abs=0.1)
    assert seconds == pytest.approx(expected_seconds, abs=0.001)


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_a_wet_mix_fails_when_its_room_cannot_be_trusted(monkeypatch, tmp_path, damage):
    folder = tmp_path / "v1"
    folder.mkdir()
    (folder / "rooms.json").write_bytes((SERVER_ROOMS / "rooms.json").read_bytes())
    if damage == "changed":
        (folder / "church-48000.wav").write_bytes(b"not the room")
    monkeypatch.setattr(reverb_audio, "ROOMS_DIR", tmp_path)
    reverb_audio._room.cache_clear()
    mix = np.zeros((10, 2), dtype=np.float32)
    with pytest.raises(RoomUnavailableError):
        require_room(CHURCH)
    with pytest.raises(RoomUnavailableError):
        apply_room(mix, 48_000, CHURCH)
    require_room(ReverbSetting())
    assert apply_room(mix, 48_000, ReverbSetting()) is mix


def _tone(rate, seconds, amplitude=0.1):
    return (amplitude * np.sin(2 * np.pi * 330 * np.arange(int(rate * seconds)) / rate)).astype(np.float32)


def test_the_package_mix_keeps_its_loudness_peak_limit_and_whole_tail():
    rate = 44_100
    stems = [Stem("Soprano", _tone(rate, 4))]
    dry, _ = balanced_mix(stems, None, -6.0, rate)
    remembered, _ = balanced_mix(stems, None, -6.0, rate, ReverbSetting(space="off", amount_percent=80))
    np.testing.assert_array_equal(dry, remembered)
    cathedral = ReverbSetting(space="cathedral", amount_percent=100)
    wet, stats = balanced_mix(stems, None, -6.0, rate, cathedral)
    room_frames = sf.info(str(SERVER_ROOMS / f"cathedral-{rate}.wav")).frames
    assert len(wet) == len(dry) + room_frames - 1
    assert stats["mix"]["peak_db"] <= -0.99
    assert np.max(np.abs(wet[len(dry) + rate:])) > 1e-3


def test_the_export_mix_adds_the_room_before_it_clips(tmp_path):
    rate = 48_000
    source, output = tmp_path / "take.wav", tmp_path / "mix.wav"
    sf.write(source, _tone(rate, 1), rate, subtype="FLOAT")
    result = render_mix_to_wav([MixTrackSource("id:P1", "P1", "Soprano", source, 1.0)], output, reverb=CHURCH)
    audio, _ = sf.read(output, dtype="float32", always_2d=True)
    expected = apply_room(_tone(rate, 1)[:, None], rate, CHURCH)
    assert result["channels"] == 2
    assert result["duration_seconds"] == round(len(expected) / rate, 3)
    np.testing.assert_allclose(audio, expected, atol=1e-4)


# --- API, share page and chat ------------------------------------------------------------------

def _save_mix(http, session_id, score_id, reverb):
    return http.put(f"/songs/{session_id}/player/mix", json={
        "score_id": score_id, "vocals": [], "instruments": [],
        "bus": {"muted": False, "solo": False, "level_db": 0}, "reverb": reverb})


@pytest.mark.parametrize("client_with_env", [ENABLED], indirect=True)
def test_the_room_is_saved_and_restored_with_the_song(client_with_env):  # noqa: F811
    http, _ = client_with_env
    session_id = _create_session(http)
    upload = _upload_score(http, session_id).json()
    default = {"space": "studio", "amount_percent": 30, "preset_version": "v1"}
    assert upload["reverb"] == default
    assert http.get(f"/songs/{session_id}/player").json()["reverb"] == default
    assert _save_mix(http, session_id, upload["score_id"], CHURCH.model_dump()).status_code == 200
    for path in ("player", "workspace"):
        body = http.get(f"/songs/{session_id}/{path}").json()
        assert body.get("player", body)["reverb"] == CHURCH.model_dump()
    refused = _save_mix(http, session_id, upload["score_id"], {**CHURCH.model_dump(), "space": "garage"})
    assert refused.status_code == 400


def test_with_rooms_turned_off_the_choice_is_kept_but_not_offered(client):  # noqa: F811
    http, app = client
    session_id = _create_session(http)
    upload = _upload_score(http, session_id).json()
    assert upload["reverb"] is None
    _save_mix(http, session_id, upload["score_id"], CHURCH.model_dump())
    assert http.get(f"/songs/{session_id}/player").json()["reverb"] is None
    assert app.state.sessions._sessions[session_id].player["reverb"] == CHURCH.stored()


def _chat(client_pair, reverb, first, message="made-up request"):
    http, app = client_pair
    session_id = _create_session(http)
    score_id = _upload_score(http, session_id).json()["score_id"]
    _save_mix(http, session_id, score_id, reverb.model_dump())
    scripted = _ScriptedClient(first)
    app.state.llm_client = app.state.orchestrator._llm_client = scripted
    response = http.post(f"/sessions/{session_id}/chat", json={"message": message})
    assert response.status_code == 200
    return response.json(), scripted, app.state.sessions._sessions[session_id]


def _set_reverb(**arguments):
    return {"tool_calls": [{"name": "set_reverb", "arguments": arguments}], "final_message": ""}


@pytest.mark.parametrize("client_with_env", [ENABLED], indirect=True)
def test_the_chat_sets_the_room_and_tells_the_player(client_with_env, monkeypatch):  # noqa: F811
    def no_credits(*_args, **_kwargs):
        raise AssertionError("A room change must not touch credits.")

    monkeypatch.setattr("src.backend.credits.reserve_credits", no_credits)
    body, scripted, state = _chat(
        client_with_env, ReverbSetting(), _set_reverb(space="church", amount_percent=40))
    assert body["message"] == "Made-up follow-up."
    assert body["reverb"] == CHURCH.model_dump()
    assert body["type"] == "chat_text" and "job_id" not in body
    assert state.player["reverb"] == CHURCH.stored()
    assert scripted.followups == [{"status": "reverb_set", "space": "church", "amount_percent": 40}]
    assert '"set_reverb"' in scripted.prompts[0]


@pytest.mark.parametrize("client_with_env", [ENABLED], indirect=True)
def test_the_chat_asks_which_room_when_none_is_chosen(client_with_env):  # noqa: F811
    body, scripted, state = _chat(
        client_with_env, ReverbSetting(amount_percent=45), _set_reverb(amount_change=10))
    assert "reverb" not in body
    assert state.player["reverb"]["amountPercent"] == 45
    assert scripted.followups == [{
        "status": "room_required", "rooms": ["studio", "concert_hall", "church", "cathedral"]}]


@pytest.mark.parametrize("client_with_env", [ENABLED], indirect=True)
def test_the_chat_refuses_an_amount_out_of_range_to_the_model(client_with_env):  # noqa: F811
    body, scripted, state = _chat(client_with_env, CHURCH, _set_reverb(amount_percent=140))
    assert "reverb" not in body
    assert state.player["reverb"] == CHURCH.stored()
    assert scripted.followups[0]["status"] == "invalid_reverb"


@pytest.mark.parametrize("client_with_env,offered", [(ENABLED, True), ({}, False)],
                         indirect=["client_with_env"])
def test_the_chat_offers_rooms_and_their_help_only_when_they_are_on(client_with_env, offered):  # noqa: F811
    _, scripted, _ = _chat(client_with_env, ReverbSetting(), {
        "tool_calls": [{"name": "app_help", "arguments": {"topic": "reverb"}}], "final_message": ""})
    assert ('"set_reverb"' in scripted.prompts[0]) is offered
    assert scripted.followups == [
        {"topic": "reverb", "help": APP_HELP["reverb"]} if offered
        else {"topic": "reverb", "status": "not_available"}]


def test_the_tool_tells_the_model_not_to_guess_a_room():
    [tool] = list_tools({"set_reverb"})
    assert "never choose a room from the kind of choir, score or style" in tool["description"]
    assert "never prepare a quote" in tool["description"]
    assert tool["inputSchema"]["additionalProperties"] is False


@pytest.mark.parametrize("client_with_env", [EXPORT_ENABLED], indirect=True)
def test_a_wet_server_export_fails_before_charging_when_the_room_is_missing(
    client_with_env, monkeypatch, tmp_path,  # noqa: F811
):
    http, _ = client_with_env
    session_id = _create_session(http)
    score_id = _upload_score(http, session_id).json()["score_id"]
    _save_mix(http, session_id, score_id, CHURCH.model_dump())

    def no_credits(*_args, **_kwargs):
        raise AssertionError("The room is missing, so nothing may be reserved.")

    monkeypatch.setattr("src.backend.credits.reserve_credits", no_credits)
    monkeypatch.setattr(reverb_audio, "ROOMS_DIR", tmp_path)
    reverb_audio._room.cache_clear()
    # One track alone is no reason to skip the mix: with a room it sounds different.
    response = http.post(f"/sessions/{session_id}/export-mix", json={
        "format": "wav", "billing_reference_job_id": "job-1",
        "tracks": [{"job_id": "job-1", "part_id": "part-1", "volume": 1, "muted": False, "solo": False}]})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "room_unavailable"


def test_the_setting_loads_without_the_audio_libraries():
    """The share service has neither numpy nor scipy."""
    code = ("import sys; import src.backend.songs; "
            "assert not {'numpy', 'scipy', 'soundfile'} & set(sys.modules)")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)
