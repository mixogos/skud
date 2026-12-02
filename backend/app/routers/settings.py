from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session as DbSession

from .. import audit, models
from ..db import get_db
from ..deps import current_user, require
from ..settings_store import RuntimeSettings, get_settings, update_settings

router = APIRouter(prefix="/settings", tags=["Общие настройки"])


MASK = "***"  # чем подменяется ключ API в ответе, чтобы не раскрывать его


class SettingsUpdate(BaseModel):
    face_confidence_threshold: float | None = None
    unmatched_events_enabled: bool | None = None
    unmatched_acknowledge: bool | None = None
    liveness_threshold: float | None = None
    dedup_window: int | None = None
    unmatched_liveness_filter: bool | None = None
    unmatched_liveness_min: float | None = None
    episode_event_timeout: int | None = None
    episode_max_duration: int | None = None
    neuro_enabled: bool | None = None
    neuro_base_url: str | None = None
    neuro_model: str | None = None
    neuro_api_key: str | None = None
    neuro_embed_model: str | None = None
    neuro_prompt: str | None = None
    neuro_annotate_events: bool | None = None
    draw_poses: bool | None = None


def _masked(settings: RuntimeSettings) -> RuntimeSettings:
    # Ключ API наружу не отдаём: показываем маску, если он задан.
    return settings.model_copy(update={"neuro_api_key": MASK if settings.neuro_api_key else ""})


@router.get("/", response_model=RuntimeSettings)
def read_settings(db: DbSession = Depends(get_db), _: models.User = Depends(current_user)):
    return _masked(get_settings(db))


@router.patch("/", response_model=RuntimeSettings)
def change_settings(
    data: SettingsUpdate,
    request: Request,
    db: DbSession = Depends(get_db),
    actor: models.User = Depends(require("change_runtimesetting")),
):
    changes = data.model_dump(exclude_none=True)
    # Маска вместо ключа означает «не менять ключ».
    if changes.get("neuro_api_key") == MASK:
        changes.pop("neuro_api_key")
    try:
        result = update_settings(db, changes)
    except ValidationError as exc:
        raise HTTPException(422, [f"{e['loc'][0]}: {e['msg']}" for e in exc.errors()])
    if changes:
        logged = {**changes, "neuro_api_key": MASK} if "neuro_api_key" in changes else changes
        audit.log(db, request, actor, "update", "runtimesetting", "", logged)
        db.commit()
    return _masked(result)
