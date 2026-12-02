"""Нейромодули: обращение к языковой модели (описание кадров, отчёты, поиск).

Работает с любым OpenAI-совместимым API — облачным (OpenAI и совместимые) или
локальным (Ollama, LM Studio, vLLM: данные не уходят наружу). Настраиваются адрес
(base_url), модель и ключ в общих настройках. Выключено — функции неактивны.

Содержит:
- клиент: describe_image (vision), chat (текст), embed (эмбеддинги описаний);
- фоновый аннотатор событий (очередь, как у вебхуков).
"""
import base64
import logging
import queue
import threading
import time

import httpx

from . import config
from .settings_store import RuntimeSettings

log = logging.getLogger("skud.neuro")

DEFAULT_PROMPT = (
    "Ты — ассистент видеонаблюдения. Опиши, что происходит на кадре с камеры, коротко и по делу. "
    "Ответь на русском строго в формате:\n"
    "Действие: <что происходит>\n"
    "Безопасность: <да — всё спокойно / нет — есть нарушение или опасность>\n"
    "Людей в кадре: <число>\n"
    "Описание: <одно-два предложения>"
)


class NeuroError(RuntimeError):
    pass


def available(settings: RuntimeSettings) -> bool:
    """Настроена ли языковая модель (можно ли вызывать)."""
    return bool(settings.neuro_enabled and settings.neuro_base_url and settings.neuro_model)


def annotation_available(settings: RuntimeSettings) -> bool:
    """Можно ли вообще описывать события: есть языковая модель или детектор объектов (YOLO)."""
    from .recognition import model_store
    return available(settings) or model_store.objects_present()


def facts_line(facts: dict | None) -> str:
    """Факты детекции в строку: «человек ×6, стул ×5»."""
    if not facts:
        return ""
    return ", ".join(f"{name} ×{count}" for name, count in facts.items())


def structured_text(facts: dict | None) -> str:
    """Структурное описание из одних фактов детекции (когда языковой модели нет)."""
    line = facts_line(facts)
    return f"Объекты в кадре: {line}." if line else "Объекты в кадре не распознаны."


def embeddings_available(settings: RuntimeSettings) -> bool:
    return bool(available(settings) and settings.neuro_embed_model)


def _endpoint(settings: RuntimeSettings, path: str) -> str:
    return settings.neuro_base_url.rstrip("/") + path


def _headers(settings: RuntimeSettings) -> dict:
    headers = {"Content-Type": "application/json"}
    if settings.neuro_api_key:
        headers["Authorization"] = f"Bearer {settings.neuro_api_key}"
    return headers


def _post(settings: RuntimeSettings, path: str, payload: dict) -> dict:
    try:
        response = httpx.post(
            _endpoint(settings, path), json=payload, headers=_headers(settings), timeout=config.NEURO_TIMEOUT
        )
    except httpx.HTTPError as exc:
        raise NeuroError(f"Нет связи с моделью: {type(exc).__name__}: {exc}"[:512])
    if response.status_code >= 300:
        raise NeuroError(f"Модель ответила ошибкой {response.status_code}: {response.text[:300]}")
    try:
        return response.json()
    except ValueError:
        raise NeuroError("Модель вернула неразборчивый ответ")


def _content(data: dict) -> str:
    try:
        return (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        raise NeuroError("В ответе модели нет текста")


def describe_image(settings: RuntimeSettings, jpeg: bytes, prompt: str | None = None, facts: dict | None = None) -> str:
    """Описание кадра языковой моделью по картинке (vision).

    Если переданы `facts` (объекты, найденные YOLO), они даются модели как опора —
    чтобы описание держалось фактов, а не выдумывало.
    """
    text_prompt = prompt or settings.neuro_prompt or DEFAULT_PROMPT
    if facts:
        text_prompt = (
            f"Детектор объектов нашёл на кадре: {facts_line(facts)}. "
            "Опирайся на эти факты и не добавляй объектов, которых нет.\n\n" + text_prompt
        )
    data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
    payload = {
        "model": settings.neuro_model,
        "max_tokens": 400,
        "temperature": 0.2,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text_prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    return _content(_post(settings, "/chat/completions", payload))


def chat(settings: RuntimeSettings, prompt: str, system: str | None = None) -> str:
    """Текстовый запрос к модели (для отчётов и поиска)."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {"model": settings.neuro_model, "temperature": 0.3, "messages": messages}
    return _content(_post(settings, "/chat/completions", payload))


def embed(settings: RuntimeSettings, texts: list[str]) -> list[list[float]]:
    """Векторные представления текстов (для семантического нейропоиска)."""
    payload = {"model": settings.neuro_embed_model, "input": texts}
    data = _post(settings, "/embeddings", payload)
    try:
        return [item["embedding"] for item in data["data"]]
    except (KeyError, TypeError):
        raise NeuroError("В ответе эмбеддингов нет данных")


# --- Фоновый аннотатор событий ---
class Annotator:
    """Очередь описания событий: один фоновый поток обращается к модели по очереди."""

    def __init__(self):
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="neuro-annotator", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            self._queue.put(None)
            self._thread.join(timeout=10)
        self._thread = None

    def enqueue(self, event_id: int) -> None:
        self._queue.put(event_id)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Ждёт опустошения очереди (для тестов)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.02)
        return False

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._annotate(item)
            except NeuroError as exc:
                log.warning("Не удалось описать событие %s: %s", item, exc)
            except Exception:
                log.exception("Сбой аннотирования события %s", item)
            finally:
                self._queue.task_done()

    def _annotate(self, event_id: int) -> None:
        # Ленивая загрузка — чтобы не было кольцевых импортов (events импортирует neuro).
        from . import events, models, storage
        from .db import SessionLocal
        from .settings_store import get_settings

        path = storage.event_file(event_id, "full")
        if path is None:
            return
        jpeg = path.read_bytes()
        with SessionLocal() as db:
            settings = get_settings(db)
        if not annotation_available(settings):
            return
        facts = detect_objects(jpeg)
        # Проза языковой модели (с опорой на факты); при сбое/таймауте — структурный текст,
        # чтобы факты YOLO всё равно сохранились.
        text = None
        if available(settings):
            try:
                text = describe_image(settings, jpeg, facts=facts)
            except NeuroError as exc:
                log.warning("Языковая модель не ответила по событию %s: %s — оставляю факты детекции", event_id, exc)
        if not text:
            text = structured_text(facts)
        vector = None
        if available(settings) and embeddings_available(settings) and text:
            try:
                import numpy as np

                vector = np.asarray(embed(settings, [text])[0], dtype=np.float32).tobytes()
            except NeuroError as exc:
                log.warning("Не удалось получить эмбеддинг описания события %s: %s", event_id, exc)
        with SessionLocal() as db:
            event = db.get(models.FaceEvent, event_id)
            if event is None:
                return
            event.description = text
            event.objects = facts or None
            if vector is not None:
                event.description_embedding = vector
            db.commit()
            events.publish_event(db, event, created=False)


def detect_objects(jpeg: bytes) -> dict:
    """Счётчики объектов на кадре по детектору YOLO (пусто, если модели нет)."""
    from .recognition import objects as objdet

    detector = objdet.get_objects()
    if detector is None:
        return {}
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return {}
    return objdet.counts(detector.detect(img))


annotator = Annotator()
