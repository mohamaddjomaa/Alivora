from alembic import context

from app.db import Base, connect

engine, _ = connect()
with engine.connect() as connection:
    context.configure(
        connection=connection, target_metadata=Base.metadata, compare_type=True
    )
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
