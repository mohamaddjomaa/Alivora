import json
import os

import httpx
from sqlalchemy import select
from test_api import BATCH, compat, sound

from app.admin import PAGES
from app.db import AdminSession, Provider, Recording
from app.policy import FLAGS, PLANS


def config_form(**changes):
    return {
        **{"f_" + k: "on" for k in FLAGS},
        "min_app_version": "0.7.0",
        **{
            plan + "_" + metric: str(value)
            for plan in PLANS
            for metric, value in [("chat_requests", 4), ("tts_chars", 500)]
        },
        **changes,
    }


def test_login_rate_limit(site):
    c = site.client
    assert (
        c.get("/admin/providers", follow_redirects=False).headers["location"]
        == "/admin/login"
    )
    assert c.post("/admin/login", data={"password": site.password}).status_code == 403
    c.headers["Origin"] = site.origin
    for _ in range(3):
        assert c.post("/admin/login", data={"password": "wrong"}).status_code == 401
    assert c.post("/admin/login", data={"password": site.password}).status_code == 429


def test_owner_pages_cookie_logout_csrf(owner):
    c = owner.client
    raw = c.cookies["__Host-alivora"]
    with owner.sessions() as db:
        assert db.scalar(select(AdminSession.token_hash)) != raw
    for tab in PAGES:
        r = c.get("/admin/" + tab)
        assert r.status_code == 200, (tab, r.text[:80])
        assert r.headers["cache-control"] == "no-store"
        assert all(
            k not in r.text
            for k in (owner.password, raw, owner.token, os.getenv("GEMINI_API_KEY"))
        )
    assert c.post("/admin/config", data=config_form()).status_code == 403
    assert (
        c.post(
            "/admin/config",
            headers={"origin": "https://example.com"},
            data={"csrf": owner.csrf},
        ).status_code
        == 403
    )
    owner.submit("logout")
    assert c.get("/admin/devices", follow_redirects=False).status_code == 303
    assert owner.submit("devices", plan="paid", id=owner.id).status_code == 403


def test_kill_and_flags(owner):
    c = owner.client
    assert (
        owner.submit(
            "config", **config_form(kill_switch="on", g_driving="on")
        ).status_code
        == 200
    )
    cfg = c.get("/v1/config").json()
    assert cfg["kill_switch"] and cfg["guards"]["driving"]
    assert c.post("/v1/device/register").status_code == 503
    assert c.post("/v1/chat", json={"message": "hi"}).status_code == 503
    assert c.post("/v1/name-lines", json=BATCH).status_code == 503
    assert not owner.calls
    form = config_form()
    form.pop("f_chat")
    owner.submit("config", **form)
    assert c.post("/v1/chat", json={"message": "hi"}).status_code == 503
    assert not c.get("/v1/config").json()["kill_switch"]


def test_block_and_audit(owner):
    c = owner.client
    owner.submit("devices", id=owner.id, plan="paid")
    assert c.get("/v1/config").json()["plan"] == "paid"
    owner.submit("devices", id=owner.id, plan="blocked")
    assert c.get("/v1/config").status_code == 403
    assert c.post("/v1/chat", json={"message": "hello"}).status_code == 403
    assert "device.plan" in c.get("/admin/audit").text


def test_owner_provider_live_route(owner, monkeypatch):
    d = owner
    monkeypatch.setenv("CUSTOM_API_KEY", d.token)
    for key in ["ADMIN_PASSWORD", "FAKE_API_KEY"]:
        assert (
            d.submit(
                "providers",
                action="add",
                name="Extra",
                type="openai_compatible",
                key_env_name=key,
            ).status_code
            == 422
        )
    assert (
        d.submit(
            "providers",
            action="add",
            name="Extra",
            type="openai_compatible",
            key_env_name="CUSTOM_API_KEY",
        ).status_code
        == 200
    )
    with d.sessions() as db:
        pid = db.scalar(select(Provider.id).where(Provider.name == "Extra"))
    d.respond = compat
    r = d.submit("providers", action="test", id=pid)
    assert "Connection successful" in r.text and d.token not in r.text
    assert d.calls[0].url.path == "/v1/models"
    d.submit("providers", action="model", kind="chat", model_id="new/v2", id=pid)
    assert (
        d.submit(
            "routes",
            feature="chat",
            primary=f"{pid}:new/v2",
            fallback="",
            temperature="0.42",
            max_tokens="17",
            token_field="max_completion_tokens",
        ).status_code
        == 200
    )
    assert (
        d.client.post("/v1/chat", json={"message": "hey"}).json()["reply"]
        == "Hi there!"
    )
    req = json.loads(d.calls[-1].content)
    assert req["temperature"] == 0.42 and req["max_completion_tokens"] == 17
    assert str(d.calls[-1].url) == "https://vendor.example/v1/chat/completions"
    d.submit("providers", action="toggle", id=pid)
    assert (
        d.client.post("/v1/chat", json={"message": "hey"}).json()["status"]
        == "fallback"
    )
    assert len(d.calls) == 2
    assert "0.00002" in d.client.get("/admin/dashboard").text


def test_names_invalidate_line_disable(owner):
    d = owner
    d.respond = sound

    def call():
        return d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]

    assert call() == "generated"
    with d.sessions() as db:
        key = db.scalar(select(Recording.cache_key))
    assert key in d.client.get("/admin/names").text
    assert BATCH["name"] not in d.client.get("/admin/names").text
    assert (
        d.submit("names", action="regenerate", cache_key=key, confirm="on").status_code
        == 200
    )
    assert len(d.calls) == 1
    with d.sessions() as db:
        assert db.get(Recording, key) is None
    assert call() == "generated" and len(d.calls) == 2
    assert d.submit("lines", catalog="present", off="morning_03").status_code == 200
    assert (
        call() == "disabled"
        and "morning_03" not in d.client.get("/v1/config").json()["enabled_line_ids"]
    )
    assert (
        d.submit("names", action="delete", cache_key=key, confirm="on").status_code
        == 200
    )
    assert BATCH["name"] not in d.client.get("/admin/audit").text
    assert d.submit("lines", catalog="present", off="unknown").status_code == 422


def test_tts_fallback_cache(owner):
    d = owner
    with d.sessions() as db:
        a, b = db.scalars(
            select(Provider)
            .where(Provider.type.in_(["elevenlabs", "openai_compatible"]))
            .order_by(Provider.name)
        )
    d.submit("providers", action="model", kind="tts", model_id="speech", id=b.id)
    assert (
        d.submit(
            "routes",
            feature="name_tts",
            primary=f"{a.id}:eleven_multilingual_v2",
            fallback=f"{b.id}:speech",
            voice_id="V1",
            fallback_voice_id="V2",
            temperature=".4",
            max_tokens="160",
        ).status_code
        == 200
    )
    d.respond = lambda req: (
        httpx.Response(403) if "elevenlabs" in req.url.host else sound(req)
    )
    for status in ("generated", "cached"):
        line = d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]
        assert line["voice_id"] == "V2" and line["status"] == status
    assert len(d.calls) == 2


def test_session_expiry(owner):
    with owner.sessions() as db:
        db.scalar(select(AdminSession)).expires = 1
        db.commit()
    assert owner.client.get("/admin/audit", follow_redirects=False).status_code == 303
    assert owner.submit("config", **config_form()).status_code == 403


def test_route_kind_and_model_toggle(owner):
    d = owner
    with d.sessions() as db:
        p = db.scalar(select(Provider).where(Provider.type == "elevenlabs"))
    assert (
        d.submit(
            "routes",
            feature="chat",
            primary=f"{p.id}:eleven_multilingual_v2",
            max_tokens=250,
            temperature=1,
        ).status_code
        == 422
    )
    assert (
        d.submit(
            "providers",
            id=p.id,
            action="model_toggle",
            model_id="eleven_multilingual_v2",
        ).status_code
        == 200
    )
    assert (
        d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]["status"]
        == "unavailable"
    )
    assert not d.calls


def test_gemini_tts(owner):
    import base64

    d = owner
    with d.sessions() as db:
        p = db.scalar(select(Provider).where(Provider.type == "gemini"))
    d.submit("providers", action="model", id=p.id, model_id="mock-tts", kind="tts")
    assert (
        d.submit(
            "routes",
            feature="name_tts",
            primary=f"{p.id}:mock-tts",
            temperature=0.5,
            max_tokens=400,
            voice_id="VoiceA",
        ).status_code
        == 200
    )
    inline = {
        "mimeType": "audio/L16;codec=pcm;rate=24000",
        "data": base64.b64encode(b"ab" * 300).decode(),
    }
    d.respond = lambda req: httpx.Response(
        200, json={"candidates": [{"content": {"parts": [{"inlineData": inline}]}}]}
    )
    row = d.client.post("/v1/name-lines", json=BATCH).json()["lines"][0]
    assert (
        row["content_type"] == "audio/wav"
        and base64.b64decode(row["audio_base64"])[:4] == b"RIFF"
    )
