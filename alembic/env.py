from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config
import asyncio
from lab3_backend.models import Base
from lab3_backend.database import DATABASE_URL
config = context.config
config.set_main_option("sqlalchemy.url", DATABASE_URL)
target_metadata = Base.metadata
def offline():
 context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata, literal_binds=True, dialect_opts={"paramstyle": "named"})
 with context.begin_transaction(): context.run_migrations()
def run_sync(connection):
 context.configure(connection=connection, target_metadata=target_metadata)
 with context.begin_transaction(): context.run_migrations()
async def run_async():
 connectable = async_engine_from_config(config.get_section(config.config_ini_section), prefix="sqlalchemy.", poolclass=pool.NullPool)
 async with connectable.connect() as connection: await connection.run_sync(run_sync)
 await connectable.dispose()
if context.is_offline_mode(): offline()
else: asyncio.run(run_async())
