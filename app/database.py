import os
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncAttrs
from sqlalchemy.orm import DeclarativeBase

DATABASE_URL = os.getenv(
    "DATABASE_URL", 
    "postgresql+asyncpg://postgres:postgres@db:5432/ambershell"
)

# SQL_ECHO=0 - do not print every SQL query (the worker polls the queue every 3 sec - the log would drown)
engine = create_async_engine(DATABASE_URL, echo=os.getenv("SQL_ECHO", "1") == "1")
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)

class Base(AsyncAttrs, DeclarativeBase):
    pass

async def get_db():
    async with async_session_maker() as session:
        yield session