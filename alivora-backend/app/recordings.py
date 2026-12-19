"""Shared retention and byte budget for local recording rows."""

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from .db import Recording, now

REPLY_TTL = timedelta(hours=24)


def lookup(db, key, kind):
    cutoff = now() - REPLY_TTL
    row = db.scalar(
        select(Recording)
        .where(
            Recording.cache_key == key,
            (Recording.kind != "reply") | (Recording.created_at > cutoff),
        )
        .execution_options(populate_existing=True)
    )
    if row and kind == "reminder" and row.kind == "reply":
        # Both kinds share a key. Only a live clip may be promoted.
        promoted = db.execute(
            update(Recording)
            .where(Recording.cache_key == key, Recording.created_at > cutoff)
            .values(kind="reminder")
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if not promoted.rowcount:
            return None
    return row


def expire(db):
    db.execute(
        delete(Recording)
        .where(Recording.kind == "reply", Recording.created_at <= now() - REPLY_TTL)
        .execution_options(synchronize_session=False)
    )


def maintain(db, budget, row=None):
    # Serialize just the eviction + insert transaction across workers.
    # On SQLite the DELETE takes the writer lock even with zero matches.
    if db.bind.dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(17091412)))
    expire(db)
    size = func.length(Recording.bytes)
    required = len(row.bytes) if row is not None else 0
    if required > budget:
        # Serve a successful synthesis without displacing the entire cache.
        return
    used = db.scalar(select(func.sum(size))) or 0
    excess = used + required - budget
    if excess > 0:
        fifo = select(
            Recording.cache_key,
            (
                func.sum(size).over(
                    order_by=(Recording.created_at, Recording.cache_key)
                )
                - size
            ).label("before_bytes"),
        ).subquery()
        oldest = select(fifo.c.cache_key).where(fifo.c.before_bytes < excess)
        db.execute(
            delete(Recording)
            .where(Recording.cache_key.in_(oldest))
            .execution_options(synchronize_session=False)
        )
    if row is not None:
        db.add(row)


def sweep(sessions, budget, startup=False):
    try:
        with sessions.begin() as db:
            if startup:
                maintain(db, budget)
            else:
                expire(db)
    except SQLAlchemyError:
        logging.getLogger("alivora").warning("Recording cleanup deferred")


async def cleanup(sessions, budget):
    await asyncio.to_thread(sweep, sessions, budget, True)
    while True:
        await asyncio.sleep(60)
        await asyncio.to_thread(sweep, sessions, budget)
