"""Оценка поз людей (YOLOv8n-pose, набор COCO, 17 ключевых точек).

Для каждого человека даёт рамку и 17 точек скелета (нос, глаза, уши, плечи, локти,
запястья, бёдра, колени, лодыжки). По геометрии точек грубо определяется поза:
стоит / сидит / лежит / руки подняты. Если точек мало или они неуверенные —
позу не определяем (тогда человека просто обводят прямоугольником).
"""
import threading
from dataclasses import dataclass

import cv2
import numpy as np

from .. import config
from . import model_store

DET_SIZE = 640
DET_CONF = 0.35
DET_NMS = 0.5
KP_CONF = 0.3          # порог уверенности отдельной точки
MIN_GOOD_KP = 5        # меньше уверенных точек — позу не рисуем, только рамка

# Пары точек скелета COCO (для линий).
SKELETON = [
    (5, 6), (5, 7), (7, 9), (6, 8), (8, 10), (5, 11), (6, 12), (11, 12),
    (11, 13), (13, 15), (12, 14), (14, 16), (0, 5), (0, 6), (0, 1), (0, 2), (1, 3), (2, 4),
]
# Индексы точек COCO.
NOSE, L_SH, R_SH, L_HIP, R_HIP, L_KNEE, R_KNEE, L_ANK, R_ANK, L_WR, R_WR = 0, 5, 6, 11, 12, 13, 14, 15, 16, 9, 10


@dataclass
class Pose:
    bbox: tuple[int, int, int, int]  # left, top, right, bottom
    score: float
    keypoints: np.ndarray  # [17, 3] — x, y, уверенность (в пикселях исходного кадра)

    def good(self) -> int:
        return int((self.keypoints[:, 2] >= KP_CONF).sum())


def _session(file_name: str):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    # Оценка поз идёт в фоне параллельно с распознаванием лиц — ограничиваем число ядер,
    # иначе две сети насыщают процессор, тормозят друг друга и онлайн-видео встаёт.
    opts.intra_op_num_threads = config.INFERENCE_THREADS if config.INFERENCE_THREADS > 0 else config.BACKGROUND_THREADS
    session = ort.InferenceSession(str(model_store.models_dir() / file_name), opts, providers=["CPUExecutionProvider"])
    return session, session.get_inputs()[0].name


class PoseDetector:
    def __init__(self):
        self._det = _session(model_store.POSE_FILE)

    def detect(self, image: np.ndarray, conf: float = DET_CONF) -> list[Pose]:
        session, input_name = self._det
        height, width = image.shape[:2]
        scale = DET_SIZE / max(height, width)
        nh, nw = int(round(height * scale)), int(round(width * scale))
        canvas = np.full((DET_SIZE, DET_SIZE, 3), 114, np.uint8)
        canvas[:nh, :nw] = cv2.resize(image, (nw, nh))
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = session.run(None, {input_name: blob})[0][0].T  # [8400, 56]

        obj = out[:, 4]
        mask = obj >= conf
        if not mask.any():
            return []
        rows = out[mask]
        boxes, scores, kpts = [], [], []
        for r in rows:
            cx, cy, bw, bh = r[0], r[1], r[2], r[3]
            boxes.append([(cx - bw / 2) / scale, (cy - bh / 2) / scale, bw / scale, bh / scale])
            scores.append(float(r[4]))
            kp = r[5:].reshape(17, 3).copy()
            kp[:, 0] /= scale
            kp[:, 1] /= scale
            kpts.append(kp)
        keep = cv2.dnn.NMSBoxes(boxes, scores, conf, DET_NMS)
        result = []
        for i in np.array(keep).reshape(-1):
            x, y, w, h = boxes[i]
            result.append(Pose(
                (max(0, int(x)), max(0, int(y)), min(width, int(x + w)), min(height, int(y + h))),
                scores[i], kpts[i],
            ))
        return result


# Подписи поз: ключ (латиницей, для отрисовки OpenCV) → русское название.
POSE_RU = {"standing": "стоит", "sitting": "сидит", "lying": "лежит", "hands up": "руки подняты"}


def classify(kp: np.ndarray) -> str:
    """Грубая поза по геометрии точек. Возвращает ключ (standing/sitting/lying/hands up) или пусто."""
    def pt(i):
        return kp[i] if kp[i, 2] >= KP_CONF else None

    sh = [p for p in (pt(L_SH), pt(R_SH)) if p is not None]
    hip = [p for p in (pt(L_HIP), pt(R_HIP)) if p is not None]
    knee = [p for p in (pt(L_KNEE), pt(R_KNEE)) if p is not None]
    ank = [p for p in (pt(L_ANK), pt(R_ANK)) if p is not None]
    if not sh or not hip:
        return ""
    sh_y = np.mean([p[1] for p in sh])
    hip_y = np.mean([p[1] for p in hip])
    sh_x = np.mean([p[0] for p in sh])
    hip_x = np.mean([p[0] for p in hip])

    # Руки подняты: запястье выше плеч.
    wr = [p for p in (pt(L_WR), pt(R_WR)) if p is not None]
    if wr and min(p[1] for p in wr) < sh_y - abs(hip_y - sh_y) * 0.3:
        return "hands up"

    # Лежит: туловище скорее горизонтальное (разброс по X заметно больше, чем по Y).
    dy = abs(hip_y - sh_y)
    dx = abs(hip_x - sh_x)
    if dx > dy * 2.0:
        return "lying"

    if knee:
        knee_y = np.mean([p[1] for p in knee])
        torso = max(abs(hip_y - sh_y), 1.0)
        # Сидит: колени почти на высоте бёдер (бедро горизонтально).
        if abs(knee_y - hip_y) < torso * 0.6:
            return "sitting"
        # Стоит: колени заметно ниже бёдер.
        if knee_y > hip_y + torso * 0.6:
            return "standing"
    return ""


_detector: PoseDetector | None = None
_lock = threading.Lock()


def get_poses() -> PoseDetector | None:
    """Единственный экземпляр; None, если модели нет."""
    global _detector
    if _detector is None:
        if not model_store.pose_present():
            return None
        with _lock:
            if _detector is None:
                _detector = PoseDetector()
    return _detector
