"""Детекция объектов на кадре (YOLOv8n, набор COCO, 80 классов).

Нужна для структурной аннотации события: сколько и каких объектов в кадре
(люди, транспорт, сумки/рюкзаки, предметы). Работает на процессоре через ONNX
Runtime. Выход модели — [1, 84, 8400]: 4 координаты рамки + 80 оценок классов.
"""
import threading
from collections import Counter
from dataclasses import dataclass

import cv2
import numpy as np

from .. import config
from . import model_store

DET_SIZE = 640
DET_CONF = 0.35
DET_NMS = 0.5

# Названия 80 классов COCO по-русски (в стандартном порядке набора).
COCO_RU = [
    "человек", "велосипед", "автомобиль", "мотоцикл", "самолёт", "автобус", "поезд", "грузовик",
    "лодка", "светофор", "пожарный гидрант", "знак стоп", "паркомат", "скамейка", "птица", "кошка",
    "собака", "лошадь", "овца", "корова", "слон", "медведь", "зебра", "жираф", "рюкзак", "зонт",
    "сумка", "галстук", "чемодан", "фрисби", "лыжи", "сноуборд", "мяч", "воздушный змей", "бита",
    "бейсбольная перчатка", "скейтборд", "доска для сёрфинга", "теннисная ракетка", "бутылка",
    "бокал", "чашка", "вилка", "нож", "ложка", "миска", "банан", "яблоко", "сэндвич", "апельсин",
    "брокколи", "морковь", "хот-дог", "пицца", "пончик", "торт", "стул", "диван", "растение в горшке",
    "кровать", "обеденный стол", "унитаз", "телевизор", "ноутбук", "мышь", "пульт", "клавиатура",
    "телефон", "микроволновка", "духовка", "тостер", "раковина", "холодильник", "книга", "часы",
    "ваза", "ножницы", "плюшевый мишка", "фен", "зубная щётка",
]


@dataclass
class ObjectBox:
    cls: int
    name: str
    score: float
    bbox: tuple[int, int, int, int]  # left, top, right, bottom в пикселях


def _session(file_name: str):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    # Детектор объектов (аннотирование) работает в фоне — ограничиваем ядра, чтобы не
    # отбирать процессор у распознавания лиц и онлайн-видео.
    opts.intra_op_num_threads = config.INFERENCE_THREADS if config.INFERENCE_THREADS > 0 else config.BACKGROUND_THREADS
    session = ort.InferenceSession(str(model_store.models_dir() / file_name), opts, providers=["CPUExecutionProvider"])
    return session, session.get_inputs()[0].name


class ObjectDetector:
    def __init__(self):
        self._det = _session(model_store.OBJECTS_FILE)

    def detect(self, image: np.ndarray, conf: float = DET_CONF) -> list[ObjectBox]:
        session, input_name = self._det
        height, width = image.shape[:2]
        scale = DET_SIZE / max(height, width)
        nh, nw = int(round(height * scale)), int(round(width * scale))
        canvas = np.full((DET_SIZE, DET_SIZE, 3), 114, np.uint8)
        canvas[:nh, :nw] = cv2.resize(image, (nw, nh))
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = session.run(None, {input_name: blob})[0][0].T  # [8400, 84]

        coords, class_scores = out[:, :4], out[:, 4:]
        cls = class_scores.argmax(1)
        best = class_scores.max(1)
        mask = best >= conf
        if not mask.any():
            return []
        coords, cls, best = coords[mask], cls[mask], best[mask]
        boxes = []
        for (cx, cy, bw, bh) in coords:
            x1, y1 = (cx - bw / 2) / scale, (cy - bh / 2) / scale
            boxes.append([x1, y1, (bw) / scale, (bh) / scale])  # x, y, w, h для NMS
        keep = cv2.dnn.NMSBoxes(boxes, best.tolist(), conf, DET_NMS)
        result = []
        for i in np.array(keep).reshape(-1):
            x, y, w, h = boxes[i]
            c = int(cls[i])
            result.append(ObjectBox(
                c, COCO_RU[c] if c < len(COCO_RU) else str(c), float(best[i]),
                (max(0, int(x)), max(0, int(y)), min(width, int(x + w)), min(height, int(y + h))),
            ))
        return result


_detector: ObjectDetector | None = None
_lock = threading.Lock()


def get_objects() -> ObjectDetector | None:
    """Единственный экземпляр; None, если модели нет."""
    global _detector
    if _detector is None:
        if not model_store.objects_present():
            return None
        with _lock:
            if _detector is None:
                _detector = ObjectDetector()
    return _detector


def counts(objs: list[ObjectBox]) -> dict[str, int]:
    """Счётчики по классам: {название: количество}, по убыванию."""
    c = Counter(o.name for o in objs)
    return dict(sorted(c.items(), key=lambda kv: -kv[1]))
