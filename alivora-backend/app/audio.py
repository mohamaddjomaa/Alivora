import base64
import time
import uuid

from sqlalchemy import delete

from .db import Job, Recording, insert
from .policy import cache_key, count, reserve, speech_key
from .recordings import lookup, maintain
from .settings import LINES


def lock(db, key):
    # This reservation is shared across workers. Never hold a transaction over network I/O.
    tick = int(time.time())
    owner = str(uuid.uuid4())
    db.execute(delete(Job).where(Job.cache_key == key, Job.expires < tick))
    ok = db.scalar(
        insert(db, Job)
        .values(cache_key=key, owner=owner, expires=tick + 600)
        .on_conflict_do_nothing()
        .returning(Job.owner)
    )
    db.commit()
    return ok


def release(db, key, owner):
    db.execute(delete(Job).where(Job.cache_key == key, Job.owner == owner))
    db.commit()


def response(line, row, status, voice):
    return {
        **({"id": line} if line is not None else {}),
        "status": status,
        "voice_id": voice,
        "content_type": row.content_type,
        "audio_base64": base64.b64encode(row.bytes).decode("ascii"),
    }


def generate(db, gw, route, cfg, device, name, language, line_id):
    status = {"id": line_id, "status": "unknown"}
    line = LINES.get((language, line_id))
    if not line or not line["usesName"]:
        return status
    if line_id in cfg["disabled_line_ids"]:
        return {**status, "status": "disabled"}
    words = line["text"].replace("{name}", name)
    candidates = [(t, cache_key(name, t.voice, language, line_id)) for t in route]
    return render(
        db, gw, candidates, cfg, device, words, language, "name", line_id=line_id
    )


def speak(db, gw, route, cfg, device, words, language, kind, day):
    candidates = [(t, speech_key(words, t.voice, language, t.model)) for t in route]
    return render(db, gw, candidates, cfg, device, words, language, kind, day=day)


def render(
    db, gw, candidates, cfg, device, words, language, kind, line_id=None, day=None
):
    identity = {"id": line_id} if line_id is not None else {}
    # Reuse a prior fallback success even after the primary recovers.
    for t, key in candidates:
        cached = lookup(db, key, kind)
        if cached:
            return response(line_id, cached, "cached", t.voice)
    db.commit()
    for t, key in candidates:
        if not gw.cfg.key(t.provider):
            continue
        owner = lock(db, key)
        if not owner:
            if kind == "name":
                return {**identity, "status": "pending"}
            # Dynamic clients have no pending status. Coalesce short requests
            # without keeping a database connection checked out during waits.
            for delay in (0.05, 0.1, 0.2, 0.4, 0.5):
                time.sleep(delay)
                cached = lookup(db, key, kind)
                db.commit()
                if cached:
                    return response(None, cached, "cached", t.voice)
            return {"status": "unavailable"}
        try:
            cached = lookup(db, key, kind)
            if cached:
                return response(line_id, cached, "cached", t.voice)
            charged = reserve(db, device, cfg, "tts_chars", len(words), day)
            if not charged:
                return {**identity, "status": "limit"}
            try:
                result = gw.audio(t, words, language)
            except Exception:  # noqa: BLE001 - redact all provider failures
                # Never surface a provider exception, even if it echoes the text.
                result = None
            if result is None:
                count(db, device, charged, tts_chars=-len(words))
                continue
            data, mime = result
            row = Recording(cache_key=key, bytes=data, content_type=mime, kind=kind)
            maintain(db, gw.cfg.cache_bytes, row)
            if kind == "name":
                db.commit()
            else:
                count(db, device, charged, speak_chars=len(words))
            return response(line_id, row, "generated", t.voice)
        finally:
            db.rollback()
            release(db, key, owner)
    return {**identity, "status": "unavailable"}
