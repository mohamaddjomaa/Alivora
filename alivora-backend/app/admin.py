"""Owner console. Changes are POST-only and audited in the mutation transaction."""

import hashlib
import hmac
import re
import secrets
import time
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, select
from starlette.datastructures import FormData

from .api import DB
from .audio import lock, release
from .db import (
    AdminSession,
    Audit,
    Config,
    Device,
    Model,
    Provider,
    Recording,
    Route,
    Usage,
    audit,
    now,
)
from .policy import FLAGS, GUARDS, PLANS, config, digest, throttle
from .settings import IDS, ROOT

admin = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=ROOT / "templates")
PAGES = (
    "dashboard",
    "providers",
    "routes",
    "config",
    "lines",
    "names",
    "devices",
    "audit",
)


def redirect(page):
    return RedirectResponse("/admin/" + page, 303)


def cookie(cfg):
    return "__Host-alivora" if cfg.secure else "alivora_local"


def session_hash(cfg, raw):
    return hmac.new(cfg.password.encode(), raw.encode(), hashlib.sha256).hexdigest()


def logged(request, db):
    cfg = request.app.state.cfg
    raw = request.cookies.get(cookie(cfg), "")
    if not re.fullmatch("[A-Za-z0-9_-]{43}", raw):
        return None
    key = session_hash(cfg, raw)
    row = db.get(AdminSession, key)
    if not row or row.expires <= time.time():
        return None
    return key, digest("csrf/" + raw)


async def posted(request: Request):
    return await request.form()


Posted = Annotated[FormData, Depends(posted)]


def check(condition):
    if not condition:
        raise ValueError()


def page(request, db, name, csrf="", notice="", status=200):
    cfg = request.app.state.cfg
    context = {"page": name, "pages": PAGES, "csrf": csrf, "notice": notice}
    if name == "dashboard":
        cols = [
            func.sum(c)
            for c in (
                Usage.chat_requests,
                Usage.tokens_in,
                Usage.tokens_out,
                Usage.tts_chars,
                Usage.speak_requests,
                Usage.speak_chars,
            )
        ]
        rows = db.execute(
            select(Usage.date, *cols)
            .where(Usage.date >= now().date() - timedelta(days=29))
            .group_by(Usage.date)
            .order_by(Usage.date.desc())
        ).all()
        a, b, c = cfg.prices
        context.update(
            rows=[
                (d, n, i, o, t, (i * a + o * b) / 1e6 + t * c / 1000)
                for d, n, i, o, t, _, _ in rows
            ],
            speak_priced=bool(c),
            speak_rows=[
                (d, requests, chars, chars * c / 1000)
                for d, _, _, _, _, requests, chars in rows
            ],
            priced=any(cfg.prices),
            devices=db.scalar(select(func.count()).select_from(Device)),
            clips=db.scalar(select(func.count()).where(Recording.kind == "name")),
            replies=db.scalar(select(func.count()).where(Recording.kind == "reply")),
            cfg=config(db),
        )
    if name in ("providers", "routes"):
        providers = list(db.scalars(select(Provider).order_by(Provider.id)))
        models = list(
            db.scalars(
                select(Model).order_by(Model.kind, Model.provider_id, Model.model_id)
            )
        )
        context.update(
            providers=providers,
            keys=cfg.urls,
            models=models,
            names={p.id: p.name for p in providers},
            configured={p.id: bool(cfg.key(p)) for p in providers},
            routes=list(db.scalars(select(Route).order_by(Route.feature))),
        )
    if name in ("lines", "config"):
        context.update(cfg=config(db), plans=PLANS, ids=IDS)
    if name in ("audit", "devices", "names"):
        index = int(request.path_params.get("index", 0))
        if index < 0 or index > 100000:
            raise HTTPException(404)
        q = {
            "audit": select(Audit).order_by(Audit.id.desc()),
            "devices": select(Device).order_by(Device.last_seen.desc(), Device.id),
            "names": select(
                Recording.cache_key,
                Recording.created_at,
                Recording.content_type,
                func.length(Recording.bytes),
            )
            .where(Recording.kind == "name")
            .order_by(Recording.created_at.desc(), Recording.cache_key),
        }[name]
        result = db.execute(q.limit(51).offset(index * 50))
        rows = result.all() if name == "names" else result.scalars().all()
        context.update(
            rows=rows[:50], index=index, more=len(rows) > 50, plans=PLANS + ("blocked",)
        )
    return templates.TemplateResponse(
        request=request, name="panel.html", context=context, status_code=status
    )


@admin.get("")
def home():
    return redirect("dashboard")


@admin.get("/style.css")
def css():
    return FileResponse(ROOT / "style.css", media_type="text/css")


@admin.post("/login")
def login(request: Request, db: DB, f: Posted):
    cfg = request.app.state.cfg
    throttle(db, request.client.host, "login", cfg.login, 60)
    if not hmac.compare_digest(f.get("password", "").encode(), cfg.password.encode()):
        audit(db, "login.denied")
        db.commit()
        return page(
            request, db, "login", notice="Check the password and try again.", status=401
        )
    tick = int(time.time())
    token = secrets.token_urlsafe(32)
    db.execute(delete(AdminSession).where(AdminSession.expires <= tick))
    previous = logged(request, db)
    if previous:
        db.delete(db.get(AdminSession, previous[0]))
    db.add(AdminSession(token_hash=session_hash(cfg, token), expires=tick + cfg.ttl))
    audit(db, "login")
    db.commit()
    response = redirect("dashboard")
    response.set_cookie(
        cookie(cfg),
        token,
        max_age=cfg.ttl,
        httponly=True,
        secure=cfg.secure,
        samesite="strict",
        path="/",
    )
    return response


@admin.get("/{name}")
@admin.get("/{name}/{index:int}")
def show(request: Request, db: DB, name: str):
    auth = logged(request, db)
    if name == "login":
        return redirect("dashboard") if auth else page(request, db, name)
    if name not in PAGES:
        raise HTTPException(404)
    if not auth:
        return redirect("login")
    return page(request, db, name, auth[1])


def chosen(db, value, kind):
    pid, model = value.split(":", 1)
    p = db.get(Provider, int(pid))
    m = db.get(Model, (int(pid), model))
    check(p and m and m.kind == kind)
    return p.id, m.model_id


def update_route(db, f):
    r = db.get(Route, f["feature"])
    check(r)
    chat = r.feature == "chat"
    kind = "chat" if chat else "tts"
    primary = chosen(db, f["primary"], kind)
    fallback = chosen(db, f["fallback"], kind) if f.get("fallback") else (None, None)
    r.primary_provider, r.primary_model = primary
    r.fallback_provider, r.fallback_model = fallback
    r.max_tokens = int(f["max_tokens"])
    r.temperature = float(f["temperature"])
    check(1 <= r.max_tokens <= 2048 and 0 <= r.temperature <= 2)
    if chat:
        field = f.get("token_field", "max_tokens")
        check(field in ("max_tokens", "max_completion_tokens") and primary != fallback)
        r.params_json = {"token_field": field}
    else:
        params = {
            "voice_id": f["voice_id"].strip(),
            "fallback_voice_id": f.get("fallback_voice_id", "").strip(),
        }
        check(
            all(re.fullmatch("[a-zA-Z0-9_-]{1,120}", v) for v in params.values() if v)
        )
        check(params["voice_id"] and (not fallback[0] or params["fallback_voice_id"]))
        check(primary != fallback or params["voice_id"] != params["fallback_voice_id"])
        r.params_json = params
    audit(
        db, "route.save", r.feature + " " + str(primary[0]) + " / " + str(fallback[0])
    )


def save_config(db, f):
    check(re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", f["min_app_version"]))
    caps = {
        p: {k: int(f[p + "_" + k]) for k in ("chat_requests", "tts_chars")}
        for p in PLANS
    }
    check(all(0 <= v <= 10000000 for plan in caps.values() for v in plan.values()))
    speech_cap = int(
        f.get("speech_daily_cap", db.get(Config, "speech_daily_cap").value_json)
    )
    check(1 <= speech_cap <= 1000)
    data = {
        "speech_daily_cap": speech_cap,
        "min_app_version": f["min_app_version"],
        "kill_switch": "kill_switch" in f,
        "daily_caps": caps,
        "guards": {k: "g_" + k in f for k in GUARDS},
        "feature_flags": {k: "f_" + k in f for k in FLAGS},
    }
    for k, v in data.items():
        row = db.get(Config, k)
        if row.value_json != v:
            row.value_json = v
            audit(db, "config.change", k)
    audit(db, "config.save", "paused" if data["kill_switch"] else "active")


def provider_action(request, db, f):
    cfg = request.app.state.cfg
    action = f["action"]
    if action == "add":
        name = f["name"].strip()
        typ = f["type"]
        key = f["key_env_name"]
        check(
            re.fullmatch("[a-zA-Z0-9 ._-]{1,70}", name)
            and key in cfg.urls
            and typ in ("gemini", "openai_compatible", "elevenlabs")
        )
        check(not db.scalar(select(Provider.id).where(Provider.name == name)))
        p = Provider(
            name=name, type=typ, key_env_name=key, base_url=cfg.urls[key], enabled=True
        )
        db.add(p)
        db.flush()
        audit(db, "provider.add", str(p.id))
        return
    p = db.get(Provider, int(f["id"]))
    check(p)
    if action == "test":
        db.commit()
        ok = request.app.state.gateway.test(p)
        audit(db, "provider.test", f"{p.id} {'success' if ok else 'failed'}")
        return (
            "Connection successful."
            if ok
            else "Connection failed. Check access, endpoint and credentials."
        )
    if action == "toggle":
        p.enabled = not p.enabled
        audit(db, "provider.toggle", f"{p.id} enabled={p.enabled}")
    elif action == "model":
        model = f["model_id"].strip()
        kind = f["kind"]
        check(
            re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,159}", model)
            and ".." not in model
        )
        check(kind in ("chat", "tts") and (p.type != "elevenlabs" or kind == "tts"))
        check(not db.get(Model, (p.id, model)))
        db.add(Model(provider_id=p.id, model_id=model, kind=kind))
        audit(db, "model.add", f"{p.id} {model}")
    elif action == "model_toggle":
        m = db.get(Model, (p.id, f["model_id"]))
        check(m)
        m.enabled = not m.enabled
        audit(db, "model.toggle", f"{p.id} {m.model_id} enabled={m.enabled}")
    else:
        raise ValueError()


@admin.post("/{name}")
def change(name: str, request: Request, db: DB, f: Posted):
    auth = logged(request, db)
    if not auth or not hmac.compare_digest(
        auth[1].encode(), f.get("csrf", "").encode()
    ):
        raise HTTPException(403, "Sign in again")
    notice = None
    try:
        if name == "logout":
            db.delete(db.get(AdminSession, auth[0]))
            audit(db, "logout")
            db.commit()
            response = redirect("login")
            response.delete_cookie(
                cookie(request.app.state.cfg),
                secure=request.app.state.cfg.secure,
                path="/",
            )
            return response
        if name == "dashboard":
            check(f["action"] == "clear_replies" and f.get("confirm") == "on")
            removed = db.execute(delete(Recording).where(Recording.kind == "reply"))
            audit(db, "speak.clear_replies", str(removed.rowcount))
            notice = f"Reply recordings removed: {removed.rowcount}."
        elif name == "providers":
            notice = provider_action(request, db, f)
        elif name == "routes":
            update_route(db, f)
        elif name == "config":
            save_config(db, f)
        elif name == "lines":
            disabled = set(f.getlist("off"))
            check(disabled <= set(IDS) and f["catalog"] == "present")
            row = db.get(Config, "disabled_line_ids")
            for k in sorted(disabled ^ set(row.value_json)):
                audit(db, "line.disable" if k in disabled else "line.enable", k)
            row.value_json = sorted(disabled)
        elif name == "devices":
            d = db.get(Device, f["id"])
            check(d and f["plan"] in PLANS + ("blocked",))
            d.plan = f["plan"]
            audit(db, "device.plan", d.id + " " + d.plan)
        elif name == "names":
            notice = name_action(db, f)
        else:
            raise HTTPException(404)
        db.commit()
    except (KeyError, ValueError, TypeError, OverflowError):
        db.rollback()
        return page(
            request, db, name, auth[1], "Check the submitted values and try again.", 422
        )
    if notice:
        return page(request, db, name, auth[1], notice)
    return redirect(name)


def name_action(db, f):
    key = f["cache_key"]
    check(f["action"] in ("delete", "regenerate") and re.fullmatch("[a-f0-9]{64}", key))
    check(f.get("confirm") == "on")
    owner = lock(db, key)
    if not owner:
        return "This recording is busy. Try again shortly."
    try:
        row = db.get(Recording, key)
        check(row and row.kind == "name")
        db.delete(row)
        audit(db, "name." + f["action"], "Cache entry " + key[:12])
        db.commit()
    finally:
        release(db, key, owner)
    if f["action"] == "regenerate":
        return (
            "Removed. The next eligible app request will generate this recording again."
        )
    return "Recording deleted."
