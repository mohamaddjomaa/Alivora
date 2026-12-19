import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import httpx
import pytest
from sqlalchemy import func, select
from test_admin import config_form
from test_api import AUDIO, BATCH, sound

from app.db import Audit, Base, Device, Job, Provider, Recording, Route, Usage, now
from app.policy import speech_key
from app.recordings import sweep
from app.seed import seed


def post(site, text="Take a break", kind="reply", **changes):
    return site.client.post(
        "/v1/speak", json={"text": text, "kind": kind, "language": "en", **changes}
    )


def usage(site):
    with site.sessions() as db:
        return db.execute(
            select(Usage.speak_requests, Usage.speak_chars, Usage.tts_chars).where(
                Usage.device_id == site.id
            )
        ).one()


def test_normalization_and_free_cache_hit(device):
    device.respond = sound
    for text, status in [
        ("   Take \u2002 a  break ", "generated"),
        ("Take a break", "cached"),
    ]:
        reply = post(device, text)
        assert reply.status_code == 200
        assert reply.json() == {
            "status": status,
            "voice_id": "voiceOne",
            "audio_base64": base64.b64encode(AUDIO).decode(),
            "content_type": "audio/mpeg",
        }
        assert reply.headers["cache-control"] == "no-store"
    assert len(device.calls) == 1
    req = device.calls[0]
    assert req.url.host == "api.elevenlabs.io"
    assert req.url.path.endswith("/text-to-speech/voiceOne")
    assert json.loads(req.content)["text"] == "Take a break"
    assert usage(device) == (2, 12, 12)
    with device.sessions() as db:
        row = db.scalars(select(Recording)).one()
        assert row.cache_key == speech_key(
            "Take a break", "voiceOne", "en", "eleven_multilingual_v2"
        )
        assert row.kind == "reply"


@pytest.mark.parametrize(
    "invalid",
    [
        {"text": ""},
        {"text": "  "},
        {"text": "a" * 301},
        {"text": 123},
        {"text": None},
        {"text": "\tbefore"},
        {"text": "end\n"},
        {"text": "a\x00b"},
        {"text": "a\x7fb"},
        {"text": "a\x85b"},
        {"text": "a\u202eb"},
        {"kind": "other"},
        {"language": "fr"},
        {"debug": True},
    ],
)
def test_invalid_speech(device, invalid):
    r = post(device, **invalid)
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid request"}
    assert not device.calls
    with device.sessions() as db:
        assert not db.scalar(select(Usage))


def test_speech_auth_and_block(device):
    assert post(device).status_code == 200
    with device.sessions.begin() as db:
        db.get(Device, device.id).plan = "blocked"
    assert post(device).status_code == 403
    device.client.headers.pop("Authorization")
    assert post(device).status_code == 401
    assert len(device.calls) == 1


def test_speech_switches_apply_to_cached_audio(owner):
    owner.respond = sound
    assert post(owner).json()["status"] == "generated"
    assert owner.client.get("/v1/config").json()["feature_flags"]["speak"]
    form = config_form()
    del form["f_speak"]
    assert owner.submit("config", **form).status_code == 200
    with owner.sessions() as db:
        seed(db)
    flags = owner.client.get("/v1/config").json()["feature_flags"]
    assert not flags["speak"] and flags["name_tts"]
    for settings in (None, config_form(kill_switch="on")):
        if settings:
            assert owner.submit("config", **settings).status_code == 200
        r = post(owner)
        assert r.status_code == 503 and r.json() == {"status": "disabled"}
    assert len(owner.calls) == 1
    assert usage(owner) == (1, 12, 12)


def test_quota_refund_and_shared_limit(owner):
    owner.submit("config", **config_form(free_tts_chars=300))
    words = "é" * 300
    owner.respond = lambda req: httpx.Response(403)
    assert post(owner, words).json() == {"status": "unavailable"}
    assert usage(owner) == (1, 0, 0)
    owner.respond = sound
    assert post(owner, words).json()["status"] == "generated"
    assert post(owner, words).json()["status"] == "cached"
    assert post(owner, "x").json() == {"status": "limit"}
    assert (
        owner.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]
        == "limit"
    )
    assert len(owner.calls) == 2
    assert usage(owner) == (4, 300, 300)
    owner.submit("devices", id=owner.id, plan="paid")
    assert post(owner, "x").json()["status"] == "generated"
    assert usage(owner) == (5, 301, 301)


def test_provider_exception_and_privacy(owner, monkeypatch, caplog):
    sample = "Private-Speech-Marker"

    def fails(*args):
        raise RuntimeError(sample + owner.token)

    with monkeypatch.context() as patch:
        patch.setattr(owner.app.state.gateway, "audio", fails)
        r = post(owner, sample)
        assert r.json() == {"status": "unavailable"}
        assert usage(owner) == (1, 0, 0)
    owner.respond = sound
    assert post(owner, sample).json()["status"] == "generated"
    assert post(owner, sample + "\n").json() == {"detail": "Invalid request"}
    with owner.sessions() as db:
        for table in Base.metadata.sorted_tables:
            assert sample not in str(db.execute(select(table)).all())
    for page in ("names", "dashboard", "audit"):
        assert sample not in owner.client.get("/admin/" + page).text
    assert sample not in caplog.text and owner.token not in caplog.text


def test_expiry_at_24_hours_and_idle_sweep(device, monkeypatch):
    device.respond = sound
    fixed = now()
    monkeypatch.setattr("app.recordings.now", lambda: fixed)
    for kind in ("reply", "reminder"):
        assert post(device, kind, kind).json()["status"] == "generated"
    with device.sessions.begin() as db:
        for row in db.scalars(select(Recording)):
            row.created_at = fixed - timedelta(hours=24) + timedelta(seconds=1)
    assert post(device, "reply").json()["status"] == "cached"
    fixed += timedelta(seconds=1)
    assert post(device, "reply").json()["status"] == "generated"
    assert post(device, "reminder", "reminder").json()["status"] == "cached"
    fixed += timedelta(hours=25)
    sweep(device.sessions, device.app.state.cfg.cache_bytes)
    with device.sessions() as db:
        assert db.scalars(select(Recording.kind)).all() == ["reminder"]
    assert len(device.calls) == 3


def test_clear_only_replies_and_promote_reminders(owner):
    owner.respond = sound
    assert post(owner, "first").json()["status"] == "generated"
    assert post(owner, "first", "reminder").json()["status"] == "cached"
    assert post(owner, "first").json()["status"] == "cached"
    assert post(owner, "second").json()["status"] == "generated"
    owner.client.post("/v1/name-lines", json=BATCH)
    with owner.sessions() as db:
        key = db.scalar(select(Recording.cache_key).where(Recording.kind == "reply"))
    assert key not in owner.client.get("/admin/names").text
    assert (
        owner.submit("names", action="delete", cache_key=key, confirm="on").status_code
        == 422
    )
    dash = owner.client.get("/admin/dashboard").text
    assert "Clear reply cache" in dash
    assert "<td>4</td><td>11</td><td>0.01100</td>" in dash
    form = {"action": "clear_replies", "confirm": "on"}
    assert owner.submit("dashboard", csrf="bad", **form).status_code == 403
    assert owner.submit("dashboard", action="clear_replies").status_code == 422
    assert "Reply recordings removed: 1" in owner.submit("dashboard", **form).text
    with owner.sessions() as db:
        assert sorted(db.scalars(select(Recording.kind))) == ["name", "reminder"]
        assert (
            db.scalar(select(Audit.detail).where(Audit.action == "speak.clear_replies"))
            == "1"
        )
    assert post(owner, "first").json()["status"] == "cached"
    assert post(owner, "second").json()["status"] == "generated"


def test_fifo_across_recording_types_and_budget_reduction(device):
    device.respond = sound
    cfg = device.app.state.cfg
    cfg.cache_bytes = len(AUDIO) * 2
    post(device, "old", "reminder")
    post(device, "new")
    assert post(device, "old", "reminder").json()["status"] == "cached"
    device.client.post("/v1/name-lines", json=BATCH)
    with device.sessions() as db:
        assert sorted(db.scalars(select(Recording.kind))) == ["name", "reply"]
    sweep(device.sessions, len(AUDIO), startup=True)
    with device.sessions() as db:
        assert db.scalars(select(Recording.kind)).all() == ["name"]
    assert post(device, "old", "reminder").json()["status"] == "generated"


def test_duplicate_generation_and_exact_charge(device):
    start = Barrier(6)

    def slow(req):
        time.sleep(0.12)
        return sound(req)

    def submit(_):
        start.wait(timeout=5)
        return post(device).json()["status"]

    device.respond = slow
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit, range(6)))
    assert sorted(results) == ["cached"] * 5 + ["generated"]
    assert len(device.calls) == 1
    assert usage(device) == (6, 12, 12)
    with device.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Job)) == 0


def test_routes_are_independent_and_cache_follows_model_and_voice(owner):
    assert 'name="feature" value="speak"' in owner.client.get("/admin/routes").text
    owner.respond = sound
    assert post(owner).json()["voice_id"] == "voiceOne"
    with owner.sessions() as db:
        names = db.get(Route, "name_tts")
        speech = db.get(Route, "speak")
        assert speech.primary_provider == names.primary_provider
        assert speech.params_json["voice_id"] == names.params_json["voice_id"]
        compat = db.scalar(select(Provider).where(Provider.type == "openai_compatible"))
    for provider, model, voice in [
        (speech.primary_provider, speech.primary_model, "other"),
        (speech.primary_provider, "another_model", "other"),
        (compat.id, "compatible_model", "other"),
    ]:
        if model != speech.primary_model:
            assert (
                owner.submit(
                    "providers", action="model", id=provider, kind="tts", model_id=model
                ).status_code
                == 200
            )
        assert (
            owner.submit(
                "routes",
                feature="speak",
                primary=f"{provider}:{model}",
                voice_id=voice,
                max_tokens=256,
                temperature=".5",
            ).status_code
            == 200
        )
        with owner.sessions() as db:
            seed(db)
            assert db.get(Route, "name_tts").params_json["voice_id"] == "voiceOne"
        r = post(owner).json()
        assert r["status"] == "generated" and r["voice_id"] == voice
    assert owner.calls[-1].url.path.endswith("/audio/speech")
    assert post(owner).json()["status"] == "cached"
    assert len(owner.calls) == 4


def test_concurrent_new_clips_share_one_budget(owner):
    owner.submit("config", **config_form(free_tts_chars=20))
    owner.app.state.cfg.cache_bytes = len(AUDIO) * 2
    owner.respond = sound
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda i: post(owner, f"clip{i}").json()["status"], range(8))
        )
    assert results.count("generated") == 4 and results.count("limit") == 4
    assert usage(owner) == (8, 20, 20)
    with owner.sessions() as db:
        assert db.scalar(select(func.sum(func.length(Recording.bytes)))) == 2 * len(
            AUDIO
        )


def test_multi_row_eviction_and_oversize(device):
    cfg = device.app.state.cfg
    cfg.cache_bytes = len(AUDIO) * 3
    device.respond = sound
    for i in range(3):
        assert post(device, str(i)).json()["status"] == "generated"

    def bigger(req):
        return httpx.Response(
            200, content=AUDIO * 2, headers={"Content-Type": "audio/mpeg"}
        )

    device.respond = bigger
    assert post(device, "bigger").json()["status"] == "generated"
    assert post(device, "2").json()["status"] == "cached"
    with device.sessions() as db:
        assert (
            db.scalar(select(func.sum(func.length(Recording.bytes)))) == cfg.cache_bytes
        )
    cfg.cache_bytes = len(AUDIO)
    sweep(device.sessions, cfg.cache_bytes, startup=True)
    assert post(device, "too large").json()["status"] == "generated"
    with device.sessions() as db:
        assert not db.scalar(select(Recording))


def test_speak_fallback_refunds_and_reuses_clip(owner):
    with owner.sessions() as db:
        primary = db.get(Route, "speak")
        other = db.scalar(select(Provider).where(Provider.type == "openai_compatible"))
    owner.submit(
        "providers", action="model", id=other.id, kind="tts", model_id="speech"
    )
    owner.submit(
        "routes",
        feature="speak",
        primary=f"{primary.primary_provider}:{primary.primary_model}",
        fallback=f"{other.id}:speech",
        voice_id="voiceOne",
        fallback_voice_id="backup",
        max_tokens=256,
        temperature=".6",
    )
    owner.submit("config", **config_form(free_tts_chars=12))
    owner.respond = lambda req: (
        httpx.Response(503) if req.url.host == "api.elevenlabs.io" else sound(req)
    )
    for status in ("generated", "cached"):
        clip = post(owner).json()
        assert clip["status"] == status and clip["voice_id"] == "backup"
    assert len(owner.calls) == 2
    assert usage(owner) == (2, 12, 12)
