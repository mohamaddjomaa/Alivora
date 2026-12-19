import re
import secrets
import unicodedata
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text

from .audio import generate, speak
from .db import Device, now
from .policy import (
    CRISIS,
    FALLBACK,
    config,
    count,
    crisis,
    digest,
    normalize_name,
    record_speak_request,
    reserve,
    throttle,
)
from .providers import targets

api = APIRouter()


def session(request: Request):
    with request.app.state.sessions() as db:
        yield db


DB = Annotated[object, Depends(session)]


def auth(request: Request, db: DB):
    raw = request.headers.get("authorization", "")
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", raw):
        raise HTTPException(401, "Device token required")
    device = db.scalar(select(Device).where(Device.token_hash == digest(raw[7:])))
    if not device:
        raise HTTPException(401, "Invalid device")
    if device.plan == "blocked":
        raise HTTPException(403, "Device blocked")
    device.last_seen = now()
    db.commit()
    return device


Authenticated = Annotated[Device, Depends(auth)]


def available(cfg, feature):
    return not cfg["kill_switch"] and cfg["feature_flags"][feature]


def enabled(db, feature):
    cfg = config(db)
    if not available(cfg, feature):
        raise HTTPException(503, "Feature unavailable")
    return cfg


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Registration(Strict):
    pass


class Chat(Strict):
    message: str = Field(min_length=1, max_length=4000)
    day_summary: str | None = Field(default=None, min_length=1, max_length=180)
    max_tokens: int = Field(default=2048, ge=1, le=2048)

    @field_validator("day_summary", mode="before")
    @classmethod
    def one_line(cls, s):
        if isinstance(s, str) and (
            len(s.splitlines()) != 1
            or not s.isprintable()
            or s.strip().casefold()
            in {
                "asleep",
                "travelling",
                "walking",
                "vehicle",
                "still",
                "home",
                "away",
                "work",
            }
            or re.search(
                r"[{}\[\]]|\b(location|day[_ ]?state|motion|coordinates|at_work|free_at_home|away_social|just_woke|winding_down|off_schedule|in_vehicle|latitude|longitude|lat|lng|lon|gps|place)\b|[-+]?\d{1,3}\.\d+\s*[,; ]\s*[-+]?\d{1,3}\.\d+",
                s,
                re.IGNORECASE,
            )
        ):
            raise ValueError()
        return s


class Speech(Strict):
    text: str = Field(min_length=1, max_length=300, repr=False)
    language: Literal["en"]
    kind: Literal["reminder", "reply"]

    @field_validator("text", mode="before")
    @classmethod
    def normalize(cls, value):
        if not isinstance(value, str) or len(value) > 300:
            raise ValueError()
        if any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value):
            raise ValueError()
        return " ".join(value.split())


class Batch(Strict):
    name: str = Field(min_length=1, max_length=80)
    language: str = Field(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]+)?$", max_length=12)
    line_ids: list[Annotated[str, Field(pattern=r"^[a-z0-9_]{1,80}$")]] = Field(
        min_length=1, max_length=52
    )

    @field_validator("line_ids")
    @classmethod
    def unique(cls, items):
        if len(items) != len(set(items)):
            raise ValueError()
        return items


@api.get("/health")
def health(db: DB):
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


@api.post("/v1/device/register", status_code=201)
def register(request: Request, db: DB, body: Registration | None = None):
    throttle(db, request.client.host, "registration", request.app.state.cfg.reg, 3600)
    if config(db)["kill_switch"]:
        raise HTTPException(503, "Registration paused")
    token = secrets.token_urlsafe(32)
    device = Device(id=str(uuid.uuid4()), token_hash=digest(token))
    db.add(device)
    db.commit()
    return {"device_id": device.id, "token": token}


@api.get("/v1/config")
def remote(db: DB, device: Authenticated):
    return {**config(db), "plan": device.plan}


@api.post("/v1/chat")
def chat(body: Chat, request: Request, db: DB, device: Authenticated):
    cfg = enabled(db, "chat")
    day = reserve(db, device, cfg, "chat_requests", 1)
    if not day:
        raise HTTPException(429, "Daily chat limit reached")
    if crisis(body.message) or crisis(body.day_summary or ""):
        return {"reply": CRISIS, "status": "safety"}
    for t in targets(db, "chat"):
        result = request.app.state.gateway.chat(
            t, body.message, body.day_summary, body.max_tokens
        )
        if result:
            answer, a, b = result
            count(db, device, day, tokens_in=a, tokens_out=b)
            return {
                "reply": answer,
                "status": "fallback" if answer == FALLBACK else "ok",
            }
    return {"reply": FALLBACK, "status": "fallback"}


@api.post("/v1/name-lines")
def names(body: Batch, request: Request, db: DB, device: Authenticated):
    cfg = enabled(db, "name_tts")
    gw = request.app.state.gateway
    try:
        name = normalize_name(body.name, gw.cfg.banned)
    except ValueError:
        raise HTTPException(422, "Please use a short first name") from None
    route = targets(db, "name_tts")
    results = []
    for line in body.line_ids:
        results.append(generate(db, gw, route, cfg, device, name, body.language, line))
    return {"lines": results}


@api.post("/v1/speak")
def speech(body: Speech, request: Request, db: DB, device: Authenticated):
    cfg = config(db)
    if not available(cfg, "speak"):
        return JSONResponse({"status": "disabled"}, status_code=503)
    day = record_speak_request(db, device)
    return speak(
        db,
        request.app.state.gateway,
        targets(db, "speak"),
        cfg,
        device,
        body.text,
        body.language,
        body.kind,
        day,
    )
