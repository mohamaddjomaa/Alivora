import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor

import httpx
from sqlalchemy import select

from app.db import Config, Device, Recording, Usage
from app.policy import CRISIS, FALLBACK, GUARDS, cache_key

AUDIO = b"ID3" + b"a" * 512
BATCH = {"name": "Salma", "language": "en", "line_ids": ["morning_03"]}


def sound(req):
    return httpx.Response(200, content=AUDIO, headers={"Content-Type": "audio/mpeg"})


def answer(req):
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": "Good morning!"}]}}],
            "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 4},
        },
    )


def compat(req):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "Hi there!"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        },
    )


def test_auth_reg_limits_and_config(site):
    c = site.client
    assert c.get("/health").json() == {"status": "ok"}
    for p in ["/docs", "/openapi.json", "/"]:
        assert c.get(p).status_code == 404
    assert c.get("/v1/config").status_code == 401
    assert c.post("/v1/chat", json={"message": "hi"}).status_code == 401
    assert c.post("/v1/name-lines", json=BATCH).status_code == 401
    a = c.post("/v1/device/register", json={}).json()
    with site.sessions() as db:
        assert db.get(Device, a["device_id"]).token_hash != a["token"]
    cfg = c.get("/v1/config", headers={"Authorization": "Bearer " + a["token"]}).json()
    assert len(cfg["enabled_line_ids"]) == 156 and cfg["guards"] == dict.fromkeys(
        GUARDS, False
    )
    assert cfg["plan"] == "free" and not cfg["kill_switch"]
    for _ in range(3):
        assert c.post("/v1/device/register").status_code == 201
    assert c.post("/v1/device/register").status_code == 429


def test_chat_routing_caps_and_privacy(device, caplog):
    d = device
    d.respond = answer
    message = "A very private sentence"
    summary = "A long day with an early start"
    r = d.client.post(
        "/v1/chat",
        json={"message": message, "day_summary": summary, "max_tokens": 1000},
    )
    assert r.json() == {"reply": "Good morning!", "status": "ok"}
    call = d.calls[0]
    req = json.loads(call.content)
    assert call.headers["x-goog-api-key"] == os.environ["GEMINI_API_KEY"]
    assert (
        "systemInstruction" in req and summary in req["contents"][0]["parts"][0]["text"]
    )
    assert req["generationConfig"]["maxOutputTokens"] == 256
    with d.sessions() as db:
        row = db.scalar(select(Usage))
        assert (row.chat_requests, row.tokens_in, row.tokens_out) == (1, 15, 4)
        from app.db import Base

        for table in Base.metadata.sorted_tables:
            dump = str(db.execute(select(table)).all())
            for secret in (message, summary, os.environ["GEMINI_API_KEY"], d.token):
                assert secret not in dump and secret not in caplog.text


def test_fallback_and_breaker(device, caplog):
    d = device
    d.app.state.cfg.retries = 1

    def mock(req):
        if "googleapis" in req.url.host:
            raise httpx.ReadTimeout(d.password)
        return compat(req)

    d.respond = mock
    for i in range(3):
        assert (
            d.client.post("/v1/chat", json={"message": "hi", "max_tokens": 22}).json()[
                "reply"
            ]
            == "Hi there!"
        )
    assert len(d.calls) == 7
    assert json.loads(d.calls[-1].content)["max_tokens"] == 22
    d.respond = lambda req: httpx.Response(400, text=d.password)
    r = d.client.post("/v1/chat", json={"message": "hi"})
    assert r.json()["reply"] == FALLBACK and d.password not in r.text + caplog.text


def test_crisis_local(device):
    for msg in ["I want to kill myself", "suicidal thoughts", "بدي موت"]:
        assert (
            device.client.post("/v1/chat", json={"message": msg}).json()["reply"]
            == CRISIS
        )
    assert not device.calls


def test_no_telemetry_or_validation_echo(device):
    c = device.client
    for k in (
        "location",
        "motion",
        "coordinates",
        "day_state",
        "system",
        "latitude",
        "provider",
    ):
        assert c.post("/v1/device/register", json={k: "bad"}).status_code == 422
        for path, body in [
            ("chat", {"message": "secret message"}),
            ("name-lines", BATCH),
        ]:
            res = c.post("/v1/" + path, json={**body, k: "secret value"})
            assert res.status_code == 422 and "secret" not in res.text
    for s in [
        "a\nb",
        "x\r",
        {"state": "IN_VEHICLE"},
        "GPS 51.2,40.2",
        "33.78, 35.22",
        '{"location":"x"}',
    ]:
        assert (
            c.post("/v1/chat", json={"message": "hi", "day_summary": s}).status_code
            == 422
        )
    assert c.get("/v1/config?motion=foo").status_code == 400
    assert not device.calls


def test_plan_cap_atomic(device):
    d = device
    d.respond = answer
    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(
            pool.map(
                lambda _: d.client.post("/v1/chat", json={"message": "hi"}).status_code,
                range(9),
            )
        )
    assert sorted(codes) == [200] * 5 + [429] * 4
    with d.sessions() as db:
        assert db.scalar(select(Usage.chat_requests)) == 5
        token = db.get(Device, d.id)
        token.plan = "trial"
        db.commit()
    assert d.client.post("/v1/chat", json={"message": "hi"}).status_code == 200


def test_validate_names(device):
    for name in (
        "",
        "  ",
        "A\nB",
        "N1",
        "A" * 41,
        "Unacceptable",
        "FUCK",
        "<break/>",
        "Sam/Smith",
        "😀",
        "a--a",
        "Hay!",
    ):
        r = device.client.post("/v1/name-lines", json={**BATCH, "name": name})
        assert r.status_code == 422
    assert not device.calls
    device.respond = sound
    for name in ("Élodie", "O’Neil", "محمد"):
        assert (
            device.client.post("/v1/name-lines", json={**BATCH, "name": name}).json()[
                "lines"
            ][0]["status"]
            == "generated"
        )


def test_cache_and_status(device):
    d = device
    d.respond = sound
    b = {**BATCH, "line_ids": ["morning_03", "morning_01", "missing_id"]}
    for status in ["generated", "cached"]:
        rows = d.client.post("/v1/name-lines", json=b).json()["lines"]
        assert [r["status"] for r in rows] == [status, "unknown", "unknown"]
        assert base64.b64decode(rows[0]["audio_base64"]) == AUDIO
    assert len(d.calls) == 1
    words = json.loads(d.calls[0].content)["text"]
    assert "Salma" in words
    with d.sessions() as db:
        assert db.scalar(select(Usage.tts_chars)) == len(words)
        assert db.scalar(select(Recording.cache_key)) == cache_key(
            "Salma", "voiceOne", "en", "morning_03"
        )


def test_failed_tts_releases_quota_and_limits(device):
    d = device
    d.respond = lambda req: httpx.Response(200, content=b"not audio")
    assert (
        d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]
        == "unavailable"
    )
    with d.sessions() as db:
        assert db.scalar(select(Usage.tts_chars)) == 0
        config = db.get(Config, "daily_caps")
        config.value_json = {
            **config.value_json,
            "free": {"tts_chars": 1, "chat_requests": 0},
        }
        db.commit()
    assert (
        d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]
        == "limit"
    )
    assert len(d.calls) == 1


def test_concurrent_cache(device):
    import time

    def slow(req):
        time.sleep(0.12)
        return sound(req)

    device.respond = slow
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: device.client.post("/v1/name-lines", json=BATCH).json()[
                    "lines"
                ][0]["status"],
                range(4),
            )
        )
    assert results.count("generated") == 1 and set(results) <= {
        "generated",
        "pending",
        "cached",
    }
    assert len(device.calls) == 1


def test_malformed_and_redirect_never_forward_credentials(device):
    d = device
    d.respond = lambda req: httpx.Response(
        302, headers={"Location": "https://untrusted.example"}
    )
    r = d.client.post("/v1/chat", json={"message": "hi"})
    assert r.json()["reply"] == FALLBACK
    assert [req.url.host for req in d.calls] == [
        "generativelanguage.googleapis.com",
        "api.openai.com",
    ]
    d.respond = lambda req: httpx.Response(200, content=b"invalid json")
    assert d.client.post("/v1/chat", json={"message": "hi"}).json()["reply"] == FALLBACK


def test_safety_block_never_sent_to_fallback(device):
    d = device
    d.respond = lambda req: httpx.Response(
        200, json={"promptFeedback": {"blockReason": "SAFETY"}}
    )
    assert d.client.post("/v1/chat", json={"message": "hi"}).json()["reply"] == FALLBACK
    assert len(d.calls) == 1


def test_cache_key_android_and_missing_key(device, monkeypatch):
    import hashlib

    assert (
        cache_key("Salma", "voiceOne", "en", "morning_03")
        == hashlib.sha256(b"5:Salma8:voiceOne2:en10:morning_03").hexdigest()
    )
    d = device
    d.respond = sound
    assert (
        d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]
        == "generated"
    )
    monkeypatch.delenv("ELEVENLABS_API_KEY")
    assert (
        d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]
        == "cached"
    )
    assert (
        d.client.post("/v1/name-lines", json={**BATCH, "name": "Alex"}).json()["lines"][
            0
        ]["status"]
        == "unavailable"
    )
    assert len(d.calls) == 1


def test_invalid_token_limits_and_summary(device):
    for fields in [
        {"max_tokens": 0},
        {"max_tokens": 2049},
        {"max_tokens": 1.25},
        {"day_summary": "AT_WORK"},
        {"day_summary": "a" * 181},
        {"day_summary": "motion=vehicle"},
    ]:
        assert (
            device.client.post("/v1/chat", json={"message": "hi", **fields}).status_code
            == 422
        )
    assert (
        device.client.get(
            "/v1/config", headers={"Authorization": "Bearer " + "a" * 43}
        ).status_code
        == 401
    )
    assert (
        device.client.post("/v1/chat", json={"message": "a" * 40000}).status_code == 413
    )
    assert (
        device.client.get("/v1/config", headers={"host": "example.org"}).status_code
        == 400
    )
    assert not device.calls


def test_no_plaintext_name_or_token_in_audit_or_logs(device, caplog):
    from app.db import Base

    device.respond = sound
    name = "Amelia"
    result = device.client.post("/v1/name-lines", json={**BATCH, "name": name})
    assert result.status_code == 200
    with device.sessions() as db:
        for table in Base.metadata.sorted_tables:
            values = str(db.execute(select(table)).all())
            for secret in [name, device.token, os.getenv("ELEVENLABS_API_KEY")]:
                assert secret not in values and secret not in caplog.text
