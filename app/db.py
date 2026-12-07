from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from .config import get_settings


def build_engine_args(raw_url: str) -> tuple[str, dict]:
    """Adapta URLs de proveedores (Neon, Render) a asyncpg.

    asyncpg no entiende ?sslmode=require ni ?channel_binding=require, que Neon pone
    por defecto; se quitan de la URL y el SSL se pasa por connect_args.
    """
    url = make_url(raw_url)
    query = dict(url.query)
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    connect_args: dict = {}
    if sslmode and sslmode != "disable":
        connect_args["ssl"] = "require"
    if url.host and "-pooler" in url.host:
        # El pooler de Neon (PgBouncer) no soporta prepared statements cacheados
        connect_args["statement_cache_size"] = 0
    return url.set(query=query).render_as_string(hide_password=False), connect_args


_url, _connect_args = build_engine_args(get_settings().database_url)
engine = create_async_engine(
    _url, pool_pre_ping=True, pool_recycle=300, connect_args=_connect_args
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


class Base(DeclarativeBase):
    pass


async def get_session():
    async with SessionLocal() as session:
        yield session