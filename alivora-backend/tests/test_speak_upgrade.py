"""Exercise a populated pre-speech database, including the old route CHECK."""

from alembic import command
from alembic.config import Config as Alembic
from sqlalchemy import MetaData, Table, select

from app.db import (
    Config,
    Device,
    Model,
    Provider,
    Recording,
    Route,
    Usage,
    connect,
    now,
)
from app.seed import seed
from app.settings import BUILTINS


def test_populated_upgrade(empty_database, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "unusedDefault")
    migration = Alembic("alembic.ini")
    command.upgrade(migration, "0001")
    engine, sessions = connect()
    with sessions.begin() as db:
        p = Provider(
            name="ElevenLabs",
            type="elevenlabs",
            key_env_name="ELEVENLABS_API_KEY",
            base_url=BUILTINS["ELEVENLABS_API_KEY"],
        )
        db.add(p)
        db.add(Device(id="legacy", token_hash="0" * 64, plan="paid"))
        db.add(
            Config(key="feature_flags", value_json={"chat": False, "name_tts": True})
        )
        db.flush()
        db.add(Model(provider_id=p.id, model_id="original", kind="tts"))
        db.add(
            Route(
                feature="name_tts",
                primary_provider=p.id,
                primary_model="original",
                max_tokens=120,
                temperature=0.2,
                params_json={"voice_id": "chosenVoice"},
            )
        )
        recordings = Table("name_lines", MetaData(), autoload_with=db.connection())
        usage = Table("usage_daily", MetaData(), autoload_with=db.connection())
        db.execute(
            recordings.insert().values(
                cache_key="a" * 64,
                bytes=b"legacy clip",
                content_type="audio/mpeg",
                created_at=now(),
            )
        )
        db.execute(
            usage.insert().values(
                device_id="legacy",
                date=now().date(),
                chat_requests=2,
                tokens_in=20,
                tokens_out=10,
                tts_chars=70,
            )
        )
    command.upgrade(migration, "head")
    with sessions() as db:
        seed(db)
        seed(db)
        for feature in ("speak", "name_tts"):
            route = db.get(Route, feature)
            assert route.primary_provider == p.id and route.primary_model == "original"
            assert route.params_json["voice_id"] == "chosenVoice"
        flags = db.get(Config, "feature_flags").value_json
        assert flags["speak"] and not flags["chat"]
        recording = db.scalars(select(Recording)).one()
        assert recording.kind == "name" and recording.bytes == b"legacy clip"
        used = db.scalars(select(Usage)).one()
        assert (
            used.chat_requests,
            used.tts_chars,
            used.speak_requests,
            used.speak_chars,
        ) == (2, 70, 0, 0)
    engine.dispose()
    command.check(migration)
