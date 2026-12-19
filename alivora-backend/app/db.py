from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    create_engine,
    event,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .settings import database_url


def now():
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Provider(Base):
    __tablename__ = "providers"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), nullable=False, unique=True)
    type = Column(String(30), nullable=False)
    base_url = Column(String(500), nullable=False)
    key_env_name = Column(String(120), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    __table_args__ = (
        CheckConstraint("type IN ('gemini','openai_compatible','elevenlabs')"),
    )


class Model(Base):
    __tablename__ = "models"
    provider_id = Column(ForeignKey("providers.id"), primary_key=True)
    model_id = Column(String(160), primary_key=True)
    kind = Column(String(8), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    __table_args__ = (CheckConstraint("kind IN ('chat','tts')"),)


class Route(Base):
    __tablename__ = "routes"
    feature = Column(String(12), primary_key=True)
    primary_provider = Column(ForeignKey("providers.id"), nullable=False)
    primary_model = Column(String(160), nullable=False)
    fallback_provider = Column(ForeignKey("providers.id"))
    fallback_model = Column(String(160))
    max_tokens = Column(Integer, nullable=False)
    temperature = Column(Float, nullable=False)
    params_json = Column(JSON, nullable=False, default=dict)
    __table_args__ = (
        CheckConstraint(
            "feature IN ('chat','name_tts','speak')", name="ck_routes_feature"
        ),
    )


class Config(Base):
    __tablename__ = "config"
    key = Column(String(80), primary_key=True)
    value_json = Column(JSON, nullable=False)
    updated_at = Column(
        DateTime(timezone=True), default=now, onupdate=now, nullable=False
    )


class Device(Base):
    __tablename__ = "devices"
    id = Column(String(36), primary_key=True)
    token_hash = Column(String(64), unique=True, nullable=False)
    plan = Column(String(12), nullable=False, default="free")
    created_at = Column(DateTime(timezone=True), default=now, nullable=False)
    last_seen = Column(DateTime(timezone=True), default=now, nullable=False)
    __table_args__ = (CheckConstraint("plan IN ('free','trial','paid','blocked')"),)


class Usage(Base):
    __tablename__ = "usage_daily"
    device_id = Column(ForeignKey("devices.id"), primary_key=True)
    date = Column(Date, primary_key=True)
    chat_requests = Column(Integer, default=0, nullable=False)
    tokens_in = Column(Integer, default=0, nullable=False)
    tokens_out = Column(Integer, default=0, nullable=False)
    tts_chars = Column(Integer, default=0, nullable=False)
    speak_requests = Column(Integer, server_default="0", nullable=False)
    speak_chars = Column(Integer, server_default="0", nullable=False)


class Recording(Base):
    __tablename__ = "name_lines"
    __table_args__ = (Index("ix_recording_expiry", "kind", "created_at"),)
    kind = Column(String(8), nullable=False, server_default="name")
    cache_key = Column(String(64), primary_key=True)
    bytes = Column(LargeBinary, nullable=False)
    content_type = Column(String(40), nullable=False)
    created_at = Column(DateTime(timezone=True), default=now, nullable=False)


class Audit(Base):
    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    ts = Column(DateTime(timezone=True), nullable=False, default=now)
    action = Column(String(60), nullable=False)
    detail = Column(String(250), nullable=False)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    token_hash = Column(String(64), primary_key=True)
    expires = Column(Integer, nullable=False)


class Throttle(Base):
    __tablename__ = "rate_limits"
    bucket = Column(String(64), primary_key=True)
    expires = Column(Integer, nullable=False)
    hits = Column(Integer, nullable=False)


class Job(Base):
    __tablename__ = "name_jobs"
    cache_key = Column(String(64), primary_key=True)
    expires = Column(Integer, nullable=False)
    owner = Column(String(36), nullable=False)


def connect(url=None):
    url = url or database_url()
    engine = create_engine(
        url,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"check_same_thread": False, "timeout": 15}
        if url.startswith("sqlite")
        else {},
    )
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def fk(c, _):
            c.execute("PRAGMA foreign_keys=ON")

    return engine, sessionmaker(engine, expire_on_commit=False)


def insert(db, table):
    return (sqlite_insert if db.bind.dialect.name == "sqlite" else pg_insert)(table)


def audit(db, action, detail=""):
    db.add(Audit(action=action, detail=detail))
