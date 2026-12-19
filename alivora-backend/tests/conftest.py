import os
import re
import secrets
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.main import create_app
from app.seed import seed
from app.settings import database_url


class Site(SimpleNamespace):
    def __repr__(self):
        return "<isolated fixture>"


@pytest.fixture()
def empty_database(tmp_path, monkeypatch):
    url = os.getenv("TEST_POSTGRES_URL")
    if url:
        monkeypatch.setenv("DATABASE_URL", url)
        root = create_engine(database_url())
        schema = "test_" + secrets.token_hex(8)
        with root.begin() as c:
            c.execute(text("CREATE SCHEMA " + schema))
        monkeypatch.setenv(
            "DATABASE_URL",
            make_url(database_url())
            .update_query_dict({"options": "-csearch_path=" + schema})
            .render_as_string(hide_password=False),
        )
    else:
        monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(tmp_path / "test.db"))
    yield
    if url:
        with root.begin() as c:
            c.execute(text("DROP SCHEMA " + schema + " CASCADE"))
        root.dispose()


@pytest.fixture()
def site(empty_database, monkeypatch):
    origin = "https://testserver"
    monkeypatch.setenv("PUBLIC_URL", origin)
    password = secrets.token_urlsafe(24)
    monkeypatch.setenv("ADMIN_PASSWORD", password)
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.setenv(name, secrets.token_urlsafe(30))
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voiceOne")
    monkeypatch.setenv("PROVIDER_RETRIES", "0")
    monkeypatch.setenv("LOGIN_ATTEMPTS_PER_MINUTE", "3")
    monkeypatch.setenv("REGISTRATIONS_PER_HOUR", "4")
    monkeypatch.setenv("NAME_BLOCKLIST", "unacceptable")
    monkeypatch.setenv("BREAKER_FAILURES", "2")
    monkeypatch.setenv("CHAT_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("CHAT_OUTPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("TTS_USD_PER_THOUSAND", "1")
    monkeypatch.setenv(
        "EXTRA_PROVIDER_URLS", '{"CUSTOM_API_KEY":"https://vendor.example/v1"}'
    )
    from alembic import command
    from alembic.config import Config

    command.upgrade(Config("alembic.ini"), "head")
    data = Site(password=password, calls=[], origin=origin)

    def handler(request):
        data.calls.append(request)
        return data.respond(request)

    data.respond = lambda req: httpx.Response(503)
    app = create_app(httpx.MockTransport(handler))
    data.app = app
    data.sessions = app.state.sessions
    with data.sessions() as db:
        seed(db)
        seed(db)
    with TestClient(app, base_url=origin) as client:
        data.client = client
        yield data


@pytest.fixture()
def device(site):
    r = site.client.post("/v1/device/register")
    assert r.status_code == 201, r.text
    site.id = r.json()["device_id"]
    site.token = r.json()["token"]
    site.client.headers["Authorization"] = "Bearer " + site.token
    return site


@pytest.fixture()
def owner(device):
    c = device.client
    c.headers["Origin"] = device.origin
    r = c.post("/admin/login", data={"password": device.password})
    assert r.status_code == 200, r.text
    device.csrf = re.search('name="csrf" value="([^"]+)"', r.text)[1]

    def submit(route, **fields):
        return c.post("/admin/" + route, data={"csrf": device.csrf, **fields})

    device.submit = submit
    return device
