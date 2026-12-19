"""Insert missing defaults only. Run after alembic upgrade head."""

import os

from sqlalchemy import select

from .db import Config, Model, Provider, Route, audit, connect
from .policy import DEFAULTS
from .settings import BUILTINS


def seed(db):
    changed = False
    ids = []
    for name, typ, key, kind, model in [
        (
            "Gemini",
            "gemini",
            "GEMINI_API_KEY",
            "chat",
            os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        ),
        (
            "OpenAI",
            "openai_compatible",
            "OPENAI_API_KEY",
            "chat",
            os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        ),
        (
            "ElevenLabs",
            "elevenlabs",
            "ELEVENLABS_API_KEY",
            "tts",
            os.getenv("ELEVENLABS_MODEL", "eleven_multilingual_v2"),
        ),
    ]:
        p = db.scalar(select(Provider).where(Provider.name == name))
        if p is None:
            p = Provider(name=name, type=typ, base_url=BUILTINS[key], key_env_name=key)
            db.add(p)
            db.flush()
            changed = True
        if not db.get(Model, (p.id, model)):
            db.add(Model(provider_id=p.id, model_id=model, kind=kind))
            changed = True
        ids.append((p.id, model))
    for feature, index, backup, params in [
        ("chat", 0, 1, {}),
        ("name_tts", 2, None, {"voice_id": os.getenv("ELEVENLABS_VOICE_ID", "")}),
    ]:
        if not db.get(Route, feature):
            db.add(
                Route(
                    feature=feature,
                    primary_provider=ids[index][0],
                    primary_model=ids[index][1],
                    fallback_provider=ids[backup][0] if backup else None,
                    fallback_model=ids[backup][1] if backup else None,
                    max_tokens=256,
                    temperature=0.6,
                    params_json=params,
                )
            )
            changed = True
    if not db.get(Route, "speak"):
        names = db.get(Route, "name_tts")
        provider, model = ids[2]
        voice = os.getenv("ELEVENLABS_VOICE_ID", "")
        if db.get(Provider, names.primary_provider).type == "elevenlabs":
            provider, model = names.primary_provider, names.primary_model
            voice = names.params_json.get("voice_id") or voice
        db.add(
            Route(
                feature="speak",
                primary_provider=provider,
                primary_model=model,
                max_tokens=256,
                temperature=0.6,
                params_json={"voice_id": voice},
            )
        )
        changed = True
    flags = db.get(Config, "feature_flags")
    if flags and "speak" not in flags.value_json:
        flags.value_json = {
            **flags.value_json,
            "speak": DEFAULTS["feature_flags"]["speak"],
        }
        changed = True
    for k, v in DEFAULTS.items():
        if not db.get(Config, k):
            db.add(Config(key=k, value_json=v))
            changed = True
    if changed:
        audit(db, "seed", "Missing defaults created")
    db.commit()


if __name__ == "__main__":
    engine, sessions = connect()
    with sessions() as db:
        seed(db)
    engine.dispose()
