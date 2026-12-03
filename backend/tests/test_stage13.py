"""Оценка поз людей (YOLOv8-pose) и переключатель отрисовки."""
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.recognition import model_store, poses

GROUP_PHOTO = Path(__file__).parent / "data" / "t1.jpg"
needs_pose = pytest.mark.skipif(not model_store.pose_present(), reason="нет модели оценки поз")


@needs_pose
def test_pose_detects_people():
    det = poses.get_poses()
    assert det is not None
    img = cv2.imdecode(np.frombuffer(GROUP_PHOTO.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    found = det.detect(img)
    assert len(found) >= 5  # на фото шесть человек
    for p in found:
        assert p.keypoints.shape == (17, 3)
        assert len(p.bbox) == 4
        # Классификатор возвращает ключ или пусто, но не падает.
        assert poses.classify(p.keypoints) in ("", "standing", "sitting", "lying", "hands up")


def test_classify_standing():
    # Собираем вертикальную фигуру: плечи выше бёдер, колени ниже, лодыжки ещё ниже.
    kp = np.zeros((17, 3), np.float32)
    for i, y in [(poses.L_SH, 100), (poses.R_SH, 100), (poses.L_HIP, 200), (poses.R_HIP, 200),
                 (poses.L_KNEE, 300), (poses.R_KNEE, 300), (poses.L_ANK, 400), (poses.R_ANK, 400)]:
        kp[i] = [150, y, 0.9]
    assert poses.classify(kp) == "standing"


def test_draw_poses_setting(client, admin):
    assert client.get("/settings/", headers=admin).json()["draw_poses"] is False
    r = client.patch("/settings/", headers=admin, json={"draw_poses": True})
    assert r.status_code == 200 and r.json()["draw_poses"] is True


def test_viewer_counter():
    # Позы считаются только пока камеру смотрят — счётчик зрителей не уходит ниже нуля.
    from app.video.streams import CameraStream
    from app.video.tracker import StreamSettings

    stream = CameraStream(1, "0", 1, StreamSettings())
    assert stream.viewers == 0
    stream.watch()
    stream.watch()
    assert stream.viewers == 2
    stream.unwatch()
    assert stream.viewers == 1
    stream.unwatch()
    stream.unwatch()  # лишний unwatch не делает счётчик отрицательным
    assert stream.viewers == 0
