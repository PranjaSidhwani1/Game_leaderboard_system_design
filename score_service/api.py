import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from score_service.ddb import Store
from score_service.service import ScoreError, ScoreService

store = Store()
service = ScoreService(store)


@asynccontextmanager
async def lifespan(_app):
    store.ensure_tables()
    yield


app = FastAPI(title="Score Service", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok", "port": int(os.environ.get("PORT", "8000"))}


class StartRequest(BaseModel):
    attempt_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class StageRequest(BaseModel):
    score: int = Field(ge=0)


class ScoreCorrection(BaseModel):
    total_score: int = Field(ge=0)


def player(x_user_id: str = Header(..., alias="X-User-Id")):
    return x_user_id


def admin(x_user_id: str = Header(..., alias="X-User-Id"), x_role: str = Header(..., alias="X-Role")):
    if x_role.lower() != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    return x_user_id


@app.exception_handler(ScoreError)
def score_error(_request, exc: ScoreError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail})


@app.post("/v1/calendars/{calendar_id}/games/{game_id}/occurrences/{occurrence_id}/attempts", status_code=201)
def start_attempt(calendar_id: str, game_id: str, occurrence_id: str, body: StartRequest, response: Response, user_id: str = Depends(player)):
    done = service.start(user_id, calendar_id, game_id, occurrence_id, body.attempt_id)
    response.status_code = done.status
    return done.body


@app.put("/v1/calendars/{calendar_id}/attempts/{attempt_id}/stages/{stage_id}")
def submit_stage(calendar_id: str, attempt_id: str, stage_id: str, body: StageRequest, user_id: str = Depends(player)):
    return service.submit_stage(user_id, calendar_id, attempt_id, stage_id, body.score).body


@app.post("/v1/calendars/{calendar_id}/attempts/{attempt_id}/complete")
def complete_attempt(calendar_id: str, attempt_id: str, user_id: str = Depends(player)):
    return service.complete(user_id, calendar_id, attempt_id).body


@app.post("/v1/calendars/{calendar_id}/admin/users/{user_id}/games/{game_id}/score")
def correct_score(calendar_id: str, user_id: str, game_id: str, body: ScoreCorrection, actor: str = Depends(admin)):
    return service.correct_score(actor, calendar_id, user_id, game_id, body.total_score).body


@app.post("/v1/calendars/{calendar_id}/admin/users/{user_id}/disqualify")
def disqualify(calendar_id: str, user_id: str, actor: str = Depends(admin)):
    return service.disqualify(actor, calendar_id, user_id, removed=False).body


@app.post("/v1/calendars/{calendar_id}/admin/users/{user_id}/remove")
def remove_user(calendar_id: str, user_id: str, actor: str = Depends(admin)):
    return service.disqualify(actor, calendar_id, user_id, removed=True).body
