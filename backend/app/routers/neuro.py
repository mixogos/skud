"""Нейромодули: статус, описание события по запросу, нейроотчёты."""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from .. import audit, events, models, neuro, storage
from ..db import get_db
from ..deps import require
from ..schemas import Page
from ..settings_store import get_settings

router = APIRouter(prefix="/neuro", tags=["Нейромодули"])

REPORT_MAX_EVENTS = 300  # сколько событий максимум отдаём модели для отчёта


class NeuroStatus(BaseModel):
    enabled: bool
    configured: bool
    annotate_events: bool
    embeddings: bool
    objects: bool
    model: str


class ReportRequest(BaseModel):
    period_start: datetime
    period_end: datetime
    camera_groups: list[int] | None = None


class ReportOut(BaseModel):
    id: int
    created_date: datetime
    period_start: datetime
    period_end: datetime
    camera_groups: list[int]
    events_count: int
    text: str


def _naive(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo else value


@router.get("/status/", response_model=NeuroStatus)
def status_(db: DbSession = Depends(get_db), _: models.User = Depends(require("faceevent:view"))):
    from ..recognition import model_store
    s = get_settings(db)
    return NeuroStatus(
        enabled=s.neuro_enabled,
        configured=neuro.available(s),
        annotate_events=s.neuro_annotate_events,
        embeddings=neuro.embeddings_available(s),
        objects=model_store.objects_present(),
        model=s.neuro_model,
    )


@router.post("/events/{event_id}/annotate/", response_model=dict)
def annotate_event(
    event_id: int,
    request: Request,
    db: DbSession = Depends(get_db),
    actor: models.User = Depends(require("faceevent:change")),
):
    """Описать событие языковой моделью прямо сейчас (синхронно)."""
    event = db.get(models.FaceEvent, event_id)
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Событие не найдено")
    settings = get_settings(db)
    if not neuro.annotation_available(settings):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ни детектор объектов, ни языковая модель не настроены")
    path = storage.event_file(event_id, "full")
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Кадр события не найден")
    jpeg = path.read_bytes()
    facts = neuro.detect_objects(jpeg)
    if neuro.available(settings):
        try:
            text = neuro.describe_image(settings, jpeg, facts=facts)
        except neuro.NeuroError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
        # Эмбеддинг описания — чтобы событие попадало и в семантический нейропоиск.
        if neuro.embeddings_available(settings) and text:
            import numpy as np
            try:
                event.description_embedding = np.asarray(neuro.embed(settings, [text])[0], dtype=np.float32).tobytes()
            except neuro.NeuroError:
                pass
    else:
        text = neuro.structured_text(facts)
    event.description = text
    event.objects = facts or None
    audit.log(db, request, actor, "annotate", "faceevent", event.id)
    db.commit()
    events.publish_event(db, event, created=False)
    return {"id": event.id, "description": text, "objects": facts}


def _build_report(db: DbSession, period_start: datetime, period_end: datetime, groups: list[int] | None) -> tuple[str, int]:
    """Собирает события периода и строит текстовый отчёт языковой моделью. Возвращает (текст, число событий)."""
    E = models.FaceEvent
    conds = [E.created_date >= period_start, E.created_date <= period_end]
    if groups:
        conds.append(E.camera_group_id.in_(groups))
    total = db.scalar(select(func.count()).select_from(E).where(*conds)) or 0
    matched = db.scalar(select(func.count()).select_from(E).where(*conds, E.matched.is_(True))) or 0
    rows = db.scalars(
        select(E).where(*conds).order_by(E.created_date.desc()).limit(REPORT_MAX_EVENTS)
    ).all()
    names = events.card_names(db, rows)

    lines = []
    for e in rows:
        who = names.get(e.matched_card_id, "неизвестный") if e.matched else "нет совпадения"
        desc = (e.description or "").replace("\n", " ")
        lines.append(f"- {e.created_date:%d.%m %H:%M} камера {e.camera_id or '-'}, {who}. {desc}".strip())

    settings = get_settings(db)
    prompt = (
        f"Ниже события видеонаблюдения за период с {period_start:%d.%m.%Y %H:%M} по {period_end:%d.%m.%Y %H:%M}.\n"
        f"Всего событий: {total}, из них с совпадением по картотеке: {matched}.\n\n"
        + "\n".join(lines)
        + "\n\nСоставь краткий отчёт на русском: ключевые события и тревоги, повторяющиеся люди, "
        "аномалии и всплески активности, общая обстановка. Пиши по делу, маркированным списком."
    )
    text = neuro.chat(settings, prompt, system="Ты — аналитик службы безопасности, составляешь отчёты по видеонаблюдению.")
    return text, total


@router.post("/reports/", response_model=ReportOut, status_code=status.HTTP_201_CREATED)
async def create_report(
    data: ReportRequest,
    request: Request,
    db: DbSession = Depends(get_db),
    actor: models.User = Depends(require("faceevent:view")),
):
    """Строит нейроотчёт за период по событиям (обращение к модели может занять время)."""
    settings = get_settings(db)
    if not neuro.available(settings):
        raise HTTPException(status.HTTP_409_CONFLICT, "Нейромодель не настроена")
    start, end = _naive(data.period_start), _naive(data.period_end)
    if end <= start:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Конец периода должен быть позже начала")
    try:
        text, count = await run_in_threadpool(_build_report, db, start, end, data.camera_groups)
    except neuro.NeuroError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
    report = models.NeuroReport(
        period_start=start, period_end=end, camera_groups=data.camera_groups or [], events_count=count, text=text
    )
    db.add(report)
    audit.log(db, request, actor, "create", "neuroreport", "", {"events": count})
    db.commit()
    db.refresh(report)
    return report


@router.get("/reports/", response_model=Page[ReportOut])
def list_reports(
    limit: int = 50,
    offset: int = 0,
    db: DbSession = Depends(get_db),
    _: models.User = Depends(require("faceevent:view")),
):
    R = models.NeuroReport
    count = db.scalar(select(func.count()).select_from(R))
    rows = db.scalars(
        select(R).order_by(R.created_date.desc()).limit(max(1, min(limit, 200))).offset(max(0, offset))
    ).all()
    return {"count": count, "results": rows}


@router.get("/reports/{report_id}/", response_model=ReportOut)
def get_report(report_id: int, db: DbSession = Depends(get_db), _: models.User = Depends(require("faceevent:view"))):
    report = db.get(models.NeuroReport, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Отчёт не найден")
    return report


@router.delete("/reports/{report_id}/", status_code=status.HTTP_204_NO_CONTENT)
def delete_report(
    report_id: int,
    request: Request,
    db: DbSession = Depends(get_db),
    actor: models.User = Depends(require("faceevent:change")),
):
    report = db.get(models.NeuroReport, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Отчёт не найден")
    db.delete(report)
    audit.log(db, request, actor, "delete", "neuroreport", report_id)
    db.commit()
