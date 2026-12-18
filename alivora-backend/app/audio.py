import base64
import time
import uuid

from sqlalchemy import delete

from .db import Job, Recording, insert
from .policy import cache_key, count, reserve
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
        "id": line,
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
    # Reuse a prior fallback success even after the primary recovers.
    for t, key in candidates:
        cached = db.get(Recording, key)
        if cached:
            return response(line_id, cached, "cached", t.voice)
    db.commit()
    for t, key in candidates:
        if not gw.cfg.key(t.provider):
            continue
        owner = lock(db, key)
        if not owner:
            return {**status, "status": "pending"}
        try:
            cached = db.get(Recording, key, populate_existing=True)
            if cached:
                return response(line_id, cached, "cached", t.voice)
            day = reserve(db, device, cfg, "tts_chars", len(words))
            if not day:
                return {**status, "status": "limit"}
            result = gw.audio(t, words, language)
            if result is None:
                count(db, device, day, tts_chars=-len(words))
                continue
            data, mime = result
            row = Recording(cache_key=key, bytes=data, content_type=mime)
            db.add(row)
            db.commit()
            return response(line_id, row, "generated", t.voice)
        finally:
            release(db, key, owner)
    return {**status, "status": "unavailable"}
