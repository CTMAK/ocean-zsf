import os

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

def migrate(connection):
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


if supplied := context.config.attributes.get("connection"):
    migrate(supplied)
else:
    dsn = os.environ["OCEAN_DATABASE_URL"]
    if dsn.startswith("postgresql://"):
        dsn = dsn.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(dsn, poolclass=NullPool, hide_parameters=True,
                           connect_args={"connect_timeout": 5})
    with engine.connect() as connection:
        migrate(connection)
