"""The web app: health check, phone webhooks and the family page."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis import Redis

from app import db, errand_types
from app.channels import routes as channel_routes
from app.config import settings
from app.web import routes as web_routes

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    errand_types.load()
    yield


app = FastAPI(title="Assistant", lifespan=lifespan)
app.include_router(channel_routes.router)
app.include_router(web_routes.router)


def _ping_postgres() -> None:
    with db.transaction() as tx:
        tx.execute("select 1 from people limit 1")


def _ping_redis() -> None:
    with Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2) as redis:
        redis.ping()


@app.get("/healthz")
def healthz() -> JSONResponse:
    status = {}
    for name, ping in {"postgres": _ping_postgres, "redis": _ping_redis}.items():
        try:
            ping()
            status[name] = "ok"
        except Exception:
            log.exception("%s is not reachable", name)
            status[name] = "unreachable"
    return JSONResponse(status, 200 if set(status.values()) == {"ok"} else 503)
