"""Видеопотоки с камер: сервер сам подключается к камере, читает кадры и создаёт события.

У каждой включённой камеры свой поток выполнения. Отдельный поток-читатель держит
только самый свежий кадр, поэтому распознавание никогда не отстаёт от реального времени:
кадры, которые не успели обработать, пропускаются. При обрыве связи камера
переподключается сама.
"""
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

# RTSP по TCP: по UDP кадры на загруженной сети приходят битыми. Задаётся до первого подключения.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

import cv2
import numpy as np
from sqlalchemy import select

from .. import access, config, events, matching, models
from ..db import SessionLocal
from ..recognition import engine as eng, poses
from ..settings_store import get_settings
from .analytics import CameraAnalytics
from .people_stream import PeopleWatcher
from .security import SecurityWatcher
from .processor import TrackResult
from .quality import face_quality
from .tracker import FaceTracker, StreamSettings, Track

log = logging.getLogger("skud.streams")

URL_SCHEMES = ("rtsp", "rtsps", "http", "https", "rtmp")
OPEN_TIMEOUT_MS = 10_000
READ_TIMEOUT = 10.0  # секунд без кадров — поток считается оборванным
RETRY_DELAYS = (2, 5, 10, 30)  # паузы между попытками подключения, секунд
MASK = "***"


def is_webcam(url: str) -> bool:
    return bool(re.fullmatch(r"\d", url))


def is_network(url: str) -> bool:
    return urlsplit(url).scheme.lower() in URL_SCHEMES


def validate_url(url: str) -> str:
    """Проверяет адрес источника. Возвращает очищенный адрес или вызывает ValueError."""
    url = url.strip()
    if is_webcam(url):
        return url  # номер веб-камеры, подключённой к серверу
    if is_network(url):
        if not urlsplit(url).hostname:
            raise ValueError("В адресе потока не указан узел")
        return url
    if config.CAMERA_FILE_SOURCES and Path(url).is_file():
        return url  # видеофайл на сервере, проигрывается по кругу (для проверки и демонстрации)
    raise ValueError(
        "Адрес потока должен начинаться с rtsp://, rtsps://, http://, https:// или rtmp://; "
        "для веб-камеры сервера укажите её номер (0, 1, ...)"
    )


def mask_url(url: str) -> str:
    """Скрывает пароль в адресе: rtsp://user:***@host/..."""
    if not is_network(url):
        return url
    parts = urlsplit(url)
    if parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port:
        host += f":{parts.port}"
    return urlunsplit(parts._replace(netloc=f"{parts.username or ''}:{MASK}@{host}"))


def open_source(url: str) -> cv2.VideoCapture:
    if is_webcam(url):
        return cv2.VideoCapture(int(url))
    if is_network(url):
        return cv2.VideoCapture(
            url, cv2.CAP_FFMPEG,
            [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MS, cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(READ_TIMEOUT * 1000)],
        )
    return cv2.VideoCapture(url)


class _Reader(threading.Thread):
    """Читает кадры без остановки и хранит только последний."""

    def __init__(self, capture: cv2.VideoCapture, pace: float):
        super().__init__(name="camera-reader", daemon=True)
        self.capture, self.pace = capture, pace
        self.cond = threading.Condition()
        self.frame: np.ndarray | None = None
        self.seq = 0
        self.ended = False
        self.stop_flag = False

    def run(self) -> None:
        try:
            while not self.stop_flag:
                ok, frame = self.capture.read()
                if not ok:
                    break
                with self.cond:
                    self.frame, self.seq = frame, self.seq + 1
                    self.cond.notify_all()
                if self.pace:
                    time.sleep(self.pace)
        except Exception:
            log.exception("Сбой чтения кадров")
        finally:
            with self.cond:
                self.ended = True
                self.cond.notify_all()
            self.capture.release()

    def next(self, last_seq: int, timeout: float) -> tuple[np.ndarray | None, int]:
        """Ждёт кадр новее last_seq. Возвращает (None, seq), если поток кончился или молчит."""
        with self.cond:
            self.cond.wait_for(lambda: self.seq != last_seq or self.ended, timeout)
            if self.seq == last_seq:
                return None, last_seq
            return self.frame, self.seq


class _PoseWorker(threading.Thread):
    """Считает позы людей в отдельном потоке — чтобы тяжёлый инференс YOLO-pose не
    тормозил ни анализ лиц, ни онлайн-картинку. Берёт самый свежий кадр читателя и
    держит последний результат; рисует его накладкой snapshot().
    """

    MIN_PERIOD = 0.15  # не чаще ~6 раз/с, чтобы оставить ядро анализу лиц

    def __init__(self, detector: "poses.PoseDetector", reader: "_Reader", stream: "CameraStream"):
        super().__init__(name="camera-poses", daemon=True)
        self.detector, self.reader, self.stream = detector, reader, stream
        self.poses: list = []  # (рамка, точки|None, подпись)
        self.stop_flag = False

    def run(self) -> None:
        last_seq = -1
        try:
            while not self.stop_flag:
                # Позы нужны только тем зрителям, кто включил геометрию/силуэты: пока
                # таких нет, не тратим процессор на инференс — ядра достаются анализу лиц.
                if self.stream.pose_viewers <= 0:
                    self.poses = []
                    time.sleep(0.3)
                    continue
                reader = self.reader
                with reader.cond:
                    reader.cond.wait_for(
                        lambda: reader.seq != last_seq or reader.ended or self.stop_flag, 0.5
                    )
                    frame, last_seq, ended = reader.frame, reader.seq, reader.ended
                if self.stop_flag or ended:
                    break
                if frame is None:
                    continue
                started = time.monotonic()
                try:
                    detected = self.detector.detect(frame)
                    colors = _assign_pose_colors([p.bbox for p in detected])
                    result = []
                    for p, color in zip(detected, colors):
                        if p.good() >= poses.MIN_GOOD_KP:
                            result.append((p.bbox, p.keypoints, poses.classify(p.keypoints), color))
                        else:
                            result.append((p.bbox, None, "", color))  # позу не разобрать — прямоугольник
                    self.poses = result
                except Exception:
                    log.exception("Сбой оценки поз в онлайн-видео")
                time.sleep(max(0.0, self.MIN_PERIOD - (time.monotonic() - started)))
        finally:
            self.poses = []


# Палитра цветов поз (BGR). Первый — привычный голубой: его получают одиночные люди.
# Рядом стоящим/пересекающимся соседям назначаются разные цвета, чтобы их позы не сливались.
POSE_PALETTE = [
    (230, 190, 40),   # голубой
    (40, 150, 250),   # оранжевый
    (90, 215, 95),    # зелёный
    (205, 95, 230),   # розово-фиолетовый
    (55, 230, 240),   # жёлтый
    (240, 130, 90),   # синий
]
KEYPOINT_DOT = (255, 255, 255)  # точки суставов — белые, видны на линии любого цвета


def _boxes_near(a: tuple, b: tuple, margin: float = 0.12) -> bool:
    """Близки ли рамки людей: пересекаются или почти касаются (с запасом margin от размера)."""
    amx, amy = (a[2] - a[0]) * margin, (a[3] - a[1]) * margin
    bmx, bmy = (b[2] - b[0]) * margin, (b[3] - b[1]) * margin
    return not (a[2] + amx < b[0] - bmx or b[2] + bmx < a[0] - amx
                or a[3] + amy < b[1] - bmy or b[3] + bmy < a[1] - amy)


def _assign_pose_colors(boxes: list[tuple]) -> list[tuple]:
    """Жадная раскраска: близким людям — разные цвета, одиночным — первый (голубой)."""
    order = sorted(range(len(boxes)), key=lambda i: (boxes[i][0], boxes[i][1]))
    idx = [0] * len(boxes)
    for pos, i in enumerate(order):
        used = {idx[j] for j in order[:pos] if _boxes_near(boxes[i], boxes[j])}
        c = 0
        while c in used:
            c += 1
        idx[i] = c
    return [POSE_PALETTE[i % len(POSE_PALETTE)] for i in idx]


def _draw_skeleton(frame: np.ndarray, bbox: tuple, kps, label: str, color: tuple, thick: int) -> None:
    """Рисует геометрию позы: линии скелета (своим цветом), точки суставов и подпись."""
    for a, b in poses.SKELETON:
        if kps[a, 2] >= poses.KP_CONF and kps[b, 2] >= poses.KP_CONF:
            cv2.line(frame, (int(kps[a, 0]), int(kps[a, 1])), (int(kps[b, 0]), int(kps[b, 1])), color, thick)
    for x, y, c in kps:
        if c >= poses.KP_CONF:
            cv2.circle(frame, (int(x), int(y)), max(2, thick), KEYPOINT_DOT, -1)
    if label:
        cv2.putText(frame, label, (bbox[0], max(14, bbox[1] - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, max(1, thick - 1))


def _draw_silhouette(frame: np.ndarray, bbox: tuple, color: tuple, thick: int) -> None:
    """Рисует силуэт человека — прямоугольник вокруг фигуры (своим цветом)."""
    cv2.rectangle(frame, (bbox[0], bbox[1]), (bbox[2], bbox[3]), color, thick)


class CameraStream:
    GRAY_REFRESH = 2.0  # как часто перепроверять «серые» рамки (вдруг человека внесли в картотеку), секунд

    def __init__(self, camera_id: int, url: str, group_id: int, settings: StreamSettings):
        self.camera_id, self.url, self.group_id, self.settings = camera_id, url, group_id, settings
        self.state, self.message = "CONNECTING", ""
        self.frames_processed = 0
        self.events_created = 0
        self.last_frame_date: datetime | None = None
        self.width = self.height = 0
        self._last_frame: np.ndarray | None = None
        self._reader: "_Reader | None" = None  # поток-читатель кадров: онлайн берёт свежий кадр отсюда
        self._overlay: list[tuple[tuple[int, int, int, int], str]] = []  # (рамка лица, цвет) для онлайн-видео
        self._alerts: dict[int, str] = {}  # track_id → цвет рамки: green (из картотеки) / gray (нет в картотеке) / red (тревога)
        self._alerts_time: dict[int, float] = {}  # track_id → когда последний раз определяли цвет (для перепроверки серых)
        self._pose_worker: "_PoseWorker | None" = None  # отдельный поток оценки поз (если включено)
        self._viewers = 0  # сколько клиентов сейчас смотрят онлайн-видео этой камеры
        self._pose_viewers = 0  # из них — сколько запросили геометрию/силуэты (нужна оценка поз)
        self._viewers_lock = threading.Lock()
        self.analytics = CameraAnalytics(camera_id)
        self.people = PeopleWatcher(camera_id, group_id)
        self.security = SecurityWatcher(camera_id)
        self._times: deque[float] = deque(maxlen=50)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"camera-{camera_id}", daemon=True)

    # --- Управление ---
    def start(self) -> None:
        self._thread.start()

    def stop(self, wait: float = 3.0) -> None:
        self._stop.set()
        self._thread.join(timeout=wait)

    @property
    def pose_viewers(self) -> int:
        """Сколько клиентов сейчас смотрят с запросом геометрии/силуэтов (нужна оценка поз)."""
        return self._pose_viewers

    def watch(self, poses: bool = False) -> None:
        """Клиент открыл онлайн-видео камеры. poses=True — ему нужны геометрия/силуэты,
        тогда включается оценка поз (пока такой зритель есть)."""
        with self._viewers_lock:
            self._viewers += 1
            if poses:
                self._pose_viewers += 1

    def unwatch(self, poses: bool = False) -> None:
        """Клиент закрыл онлайн-видео камеры (poses — с теми же флагами, что и watch)."""
        with self._viewers_lock:
            self._viewers = max(0, self._viewers - 1)
            if poses:
                self._pose_viewers = max(0, self._pose_viewers - 1)

    @property
    def fps(self) -> float:
        times = list(self._times)
        if len(times) < 2 or time.monotonic() - times[-1] > 5:
            return 0.0
        return round((len(times) - 1) / max(times[-1] - times[0], 1e-6), 1)

    def snapshot(self, max_side: int = 960, *, faces: bool = False,
                 geometry: bool = False, silhouettes: bool = False) -> bytes | None:
        # Онлайн-видео берёт самый свежий кадр читателя (частота камеры), а не последний
        # проанализированный (частота анализа). Так картинка плавная даже когда анализ
        # идёт медленно; наложения берутся из последнего анализа и чуть отстают.
        # Слои выбираются вызывающим: лица (рамки), геометрия (скелет), силуэты (прямоугольник).
        reader = self._reader
        frame = reader.frame if reader is not None and reader.frame is not None else self._last_frame
        if frame is None:
            return None
        worker = self._pose_worker
        poses_now = worker.poses if (worker is not None and (geometry or silhouettes)) else []
        if (faces and self._overlay) or poses_now:
            frame = frame.copy()
            thick = max(2, round(frame.shape[1] / 480))
            for bbox, kps, label, color in poses_now:
                if geometry and kps is not None:
                    _draw_skeleton(frame, bbox, kps, label, color, thick)
                if silhouettes:
                    _draw_silhouette(frame, bbox, color, thick)
            if faces:
                for (left, top, right, bottom), mark in self._overlay:
                    # BGR: зелёный — из картотеки, серый — нет в картотеке, красный — тревога.
                    color = {"green": (60, 200, 70), "red": (40, 40, 230)}.get(mark, (150, 150, 150))
                    cv2.rectangle(frame, (left, top), (right, bottom), color, thick)
        scale = max_side / max(frame.shape[:2])
        if scale < 1:
            frame = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        return eng.encode_jpeg(frame, 80)

    def _set_state(self, state: str, message: str = "") -> None:
        if self._stop.is_set() or (state, message) == (self.state, self.message):
            return
        self.state, self.message = state, message
        with SessionLocal() as db:
            camera = db.get(models.Camera, self.camera_id)
            if camera is not None:
                camera.state, camera.state_message = state, message[:1024]
                db.commit()

    # --- Работа ---
    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            self._set_state("CONNECTING", self.message)
            try:
                engine = eng.get_engine()
                capture = open_source(self.url)
                if not capture.isOpened():
                    capture.release()
                    raise ConnectionError("Не удалось подключиться к камере: проверьте адрес, логин и пароль")
                got_frames = self._session(engine, capture)
                error = "Поток прервался, переподключение"
            except (ConnectionError, eng.ModelsMissing) as exc:
                got_frames, error = False, str(exc)
            except Exception as exc:
                log.exception("Сбой камеры %s", self.camera_id)
                got_frames, error = False, f"Внутренняя ошибка: {exc}"
            if self._stop.is_set():
                return
            attempt = 0 if got_frames else attempt + 1
            if got_frames and not is_webcam(self.url) and not is_network(self.url):
                continue  # видеофайл закончился — проигрываем заново
            self._set_state("ERROR", error)
            self._stop.wait(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1] if attempt else RETRY_DELAYS[0])

    def _session(self, engine: eng.FaceEngine, capture: cv2.VideoCapture) -> bool:
        """Одно подключение к камере: от первого кадра до обрыва. Возвращает, были ли кадры."""
        pace = 0.0
        if not is_webcam(self.url) and not is_network(self.url):
            fps = capture.get(cv2.CAP_PROP_FPS)
            pace = 1.0 / fps if fps and 0 < fps <= 240 else 0.04
        reader = _Reader(capture, pace)
        reader.start()
        self._reader = reader
        with SessionLocal() as db:
            rt = get_settings(db)
        # Удержание человека: трек держится hold_seconds даже когда лицо на время пропало.
        tracker = FaceTracker(
            self.settings, hold_seconds=rt.dedup_window, hold_threshold=rt.face_confidence_threshold
        )
        self.analytics.new_session()
        self.people.new_session()
        self.security.new_session()
        # Новое подключение (в т.ч. новый круг видеофайла) — номера треков начинаются заново,
        # поэтому старую разметку цвета сбрасываем, иначе цвет «прилипнет» к переиспользованному id.
        self._alerts.clear()
        self._alerts_time.clear()
        self._overlay = []
        # Позы считает отдельный поток: он не тормозит анализ лиц и берёт самый свежий
        # кадр читателя, поэтому скелеты не отстают от движущейся картинки.
        detector = poses.get_poses() if rt.draw_poses else None
        if detector is not None:
            self._pose_worker = _PoseWorker(detector, reader, self)
            self._pose_worker.start()
        interval = 1.0 / self.settings.process_fps
        started_wall, started = models.utcnow(), time.monotonic()
        seq, got = 0, False
        try:
            while not self._stop.is_set():
                frame, seq = reader.next(seq, READ_TIMEOUT)
                if frame is None:
                    break
                tick = time.monotonic()
                now = tick - started
                if not got:
                    got = True
                    self.height, self.width = frame.shape[:2]
                    self._set_state("ONLINE")
                faces = [(face, face_quality(frame, face)) for face in engine.detect(frame)]
                finished = tracker.update(frame, faces, now, engine)
                self._update_overlay(engine, tracker.tracks, now)
                self.analytics.on_frame(
                    frame, [face for face, _ in faces], tracker.tracks + finished, now, started_wall + timedelta(seconds=now)
                )
                self._register(engine, finished, started_wall)
                self.people.on_frame(frame, now, started_wall + timedelta(seconds=now))
                self.security.on_frame(frame, now, started_wall + timedelta(seconds=now))
                self._last_frame = frame
                self.frames_processed += 1
                self.last_frame_date = models.utcnow()
                self._times.append(time.monotonic())
                self._stop.wait(max(0.0, interval - (time.monotonic() - tick)))
            if got and not self._stop.is_set():
                self._register(engine, tracker.flush(), started_wall)
                self.people.finish(started_wall)
        finally:
            if self._pose_worker is not None:
                self._pose_worker.stop_flag = True
                self._pose_worker = None
            reader.stop_flag = True
            self._reader = None
        return got

    def _update_overlay(self, engine: eng.FaceEngine, live: list[Track], now: float) -> None:
        """Готовит рамки лиц для онлайн-видео.

        Зелёная — человек из картотеки (совпадение с карточкой) без тревоги.
        Серая — кого в картотеке нет. Красная — тревога (список-запрет, отказ в проходе).
        Зелёный/красный (решение по личности) кэшируются, серый периодически перепроверяется —
        человека могли внести в картотеку уже после появления в кадре.
        """
        try:
            for track in live:
                if track.best_face is None or track.best_quality < self.settings.min_quality:
                    continue
                cached = self._alerts.get(track.id)
                if cached in ("green", "red"):
                    continue  # личность уже определена — не пересчитываем
                if cached == "gray" and time.monotonic() - self._alerts_time.get(track.id, 0.0) < self.GRAY_REFRESH:
                    continue  # серый перепроверяем не чаще раза в GRAY_REFRESH секунд
                if track.best_face.embedding is None:
                    engine.extract(track.best_frame, [track.best_face])
                vector = np.asarray(track.best_face.embedding, dtype=np.float32)
                with SessionLocal() as db:
                    group = db.get(models.CameraGroup, self.group_id)
                    settings = get_settings(db)
                    match = matching.find_match(db, vector, models.utcnow(), group, settings)
                    alert = match is not None and any(wl.access_policy == "deny" for wl in match.watch_lists)
                    if group is not None and group.access_control:
                        decision, _ = access.decide(match, models.utcnow())
                        alert = alert or decision == "denied"
                # Красный — тревога; зелёный — из картотеки; серый — кого в картотеке нет.
                self._alerts[track.id] = "red" if alert else ("green" if match is not None else "gray")
                self._alerts_time[track.id] = time.monotonic()
        except Exception:
            log.exception("Сбой разметки лиц в онлайн-видео камеры %s", self.camera_id)
        self._overlay = [(tuple(int(v) for v in t.bbox), self._alerts.get(t.id, "gray"))
                         for t in live if t.last_time == now]
        alive_ids = {t.id for t in live}
        for track_id in [k for k in self._alerts if k not in alive_ids]:
            self._alerts.pop(track_id, None)
            self._alerts_time.pop(track_id, None)

    def _register(self, engine: eng.FaceEngine, tracks: list[Track], started_wall: datetime) -> None:
        for track in tracks:
            if track.frames < self.settings.min_track_frames or track.best_quality < self.settings.min_quality:
                self.analytics.on_track_finished(track, track.successor_id, None, None)
                continue
            if track.best_face.embedding is None:
                engine.extract(track.best_frame, [track.best_face])
            result = TrackResult(
                track_id=track.id, face=track.best_face, frame=track.best_frame, quality=track.best_quality,
                time=track.best_time, first_time=track.first_time, duration=track.duration, frames=track.frames,
            )
            with SessionLocal() as db:
                reg = events.process_track(
                    db, result,
                    created_date=started_wall + timedelta(seconds=track.best_time),
                    camera_group_id=self.group_id, camera_id=self.camera_id,
                )
                db.commit()
                if reg.event is not None:
                    self.events_created += 1
                    events.publish_event(db, reg.event, created=True)
            self.analytics.on_track_finished(
                track, track.successor_id, reg.event.id if reg.event else None, reg.match.card.id if reg.match else None
            )


class StreamManager:
    """Запускает и останавливает потоки камер вслед за изменениями в базе."""

    def __init__(self):
        self._streams: dict[int, CameraStream] = {}
        self._lock = threading.Lock()
        self._running = False

    def start(self) -> None:
        with SessionLocal() as db:
            cameras = db.scalars(select(models.Camera).where(models.Camera.external_detector.is_(False))).all()
            ids = [c.id for c in cameras]
        self._running = True
        for camera_id in ids:
            self.sync(camera_id)

    def stop(self) -> None:
        self._running = False
        with self._lock:
            streams, self._streams = list(self._streams.values()), {}
        for stream in streams:
            stream._stop.set()
        for stream in streams:
            stream.stop()

    def sync(self, camera_id: int) -> None:
        """Приводит поток камеры в соответствие с записью в базе (после создания, правки, удаления)."""
        with self._lock:
            old = self._streams.pop(camera_id, None)
            if old is not None:
                old.stop()
            with SessionLocal() as db:
                camera = db.get(models.Camera, camera_id)
                if camera is None or camera.external_detector:
                    return
                wanted = self._running and camera.active and bool(camera.url)
                camera.state = "CONNECTING" if wanted else "DISABLED"
                camera.state_message = ""
                db.commit()
                if not wanted:
                    return
                stream = CameraStream(
                    camera.id, camera.url, camera.group_id, StreamSettings(**(camera.stream_settings or {}))
                )
            self._streams[camera_id] = stream
            stream.start()

    def refresh_analytics(self, camera_id: int) -> None:
        """Счётчики или линии камеры изменились: поток перечитает их на следующем кадре."""
        stream = self._streams.get(camera_id)
        if stream is not None:
            stream.analytics.dirty = True

    def refresh_security(self, camera_id: int) -> None:
        """Правила охранной аналитики изменились: поток перечитает их на следующем кадре."""
        stream = self._streams.get(camera_id)
        if stream is not None:
            stream.security.dirty = True

    def get(self, camera_id: int) -> CameraStream | None:
        return self._streams.get(camera_id)


stream_manager = StreamManager()
