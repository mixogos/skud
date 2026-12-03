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


def test_pose_colors_by_proximity():
    # Близким людям — разные цвета (чтобы позы не сливались), одиночным — первый (голубой).
    from app.video.streams import _assign_pose_colors, POSE_PALETTE

    far = _assign_pose_colors([(0, 0, 50, 100), (500, 0, 550, 100)])
    assert far[0] == far[1] == POSE_PALETTE[0]
    near = _assign_pose_colors([(0, 0, 100, 200), (50, 0, 150, 200)])
    assert near[0] != near[1]


def test_viewer_counter():
    # Позы считаются только для зрителей, запросивших геометрию/силуэты (poses=True).
    from app.video.streams import CameraStream
    from app.video.tracker import StreamSettings

    stream = CameraStream(1, "0", 1, StreamSettings())
    assert stream.pose_viewers == 0
    stream.watch(poses=False)  # смотрит только лица — позы не нужны
    assert stream.pose_viewers == 0
    stream.watch(poses=True)
    stream.watch(poses=True)
    assert stream.pose_viewers == 2
    stream.unwatch(poses=True)
    assert stream.pose_viewers == 1
    stream.unwatch(poses=True)
    stream.unwatch(poses=True)  # лишний unwatch не делает счётчик отрицательным
    assert stream.pose_viewers == 0
