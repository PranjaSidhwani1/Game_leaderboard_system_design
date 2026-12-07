import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response

from query_service.boards import BoardClients
from query_service.service import QueryError, QueryService
from query_service.store import Store

store = Store()
boards = BoardClients()
service = QueryService(store, boards)


@asynccontextmanager
async def lifespan(_app):
    store.ensure_tables()
    boards.connect()
    yield
    boards.close()


app = FastAPI(title="Query Service", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok", "port": int(os.environ.get("QUERY_PORT", "8002"))}
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.exception_handler(QueryError)
def query_error(_request, exc: QueryError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail})


@app.get("/v1/calendars/{calendar_id}/leaderboards/unified")
def unified_board(calendar_id: str, page: int = Query(...), if_none_match: str | None = Header(default=None, alias="If-None-Match")):
    return page_response(service.page(calendar_id, "unified", page, if_none_match))


@app.get("/v1/calendars/{calendar_id}/leaderboards/games/{game_id}")
def game_board(calendar_id: str, game_id: str, page: int = Query(...), if_none_match: str | None = Header(default=None, alias="If-None-Match")):
    return page_response(service.page(calendar_id, game_id, page, if_none_match))


@app.get("/v1/calendars/{calendar_id}/users/{user_id}")
def user_summary(calendar_id: str, user_id: str):
    return service.user(calendar_id, user_id)


def page_response(result):
    headers = {"Cache-Control": "private, max-age=0, must-revalidate"}
    if result.etag:
        headers["ETag"] = f'"{result.etag}"'
    if result.stale:
        headers["X-Leaderboard-Stale"] = "true"
    if result.status == 304:
        return Response(status_code=304, headers=headers)
    return JSONResponse(result.body, status_code=result.status, headers=headers)
