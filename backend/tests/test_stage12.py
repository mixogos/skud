"""Нейромодули: настройки, аннотирование событий, нейроотчёты, нейропоиск (с мок-моделью)."""
from datetime import timedelta

import numpy as np

from app import events, models, neuro, storage
from app.db import SessionLocal
from app.settings_store import get_settings


def _vec(seed=1):
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(512).astype(np.float32)
    return v / np.linalg.norm(v)


FAKE_JPEG = b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"
from pathlib import Path
GROUP_PHOTO = Path(__file__).parent / "data" / "t1.jpg"  # шесть человек


def make_event(description=None, embedding_vec=None, created=None, frame=FAKE_JPEG):
    """Создаёт событие лица с сохранённым полным кадром. Камеры/группы нет (FK = None)."""
    with SessionLocal() as db:
        e = models.FaceEvent(
            camera_group_id=None, camera_id=None, embedding=_vec().tobytes(),
            matched=False, description=description,
            created_date=created or models.utcnow(),
        )
        if embedding_vec is not None:
            e.description_embedding = np.asarray(embedding_vec, dtype=np.float32).tobytes()
        db.add(e)
        db.commit()
        db.refresh(e)
        eid = e.id
    storage.save_event_file(eid, "full", frame)
    return eid


def enable_neuro(embed_model=""):
    with SessionLocal() as db:
        from app.settings_store import update_settings
        update_settings(db, {
            "neuro_enabled": True, "neuro_base_url": "http://localhost:11434/v1",
            "neuro_model": "test-vlm", "neuro_api_key": "secret-key", "neuro_embed_model": embed_model,
            "neuro_annotate_events": True,
        })
        db.commit()


# --- Настройки и статус ---
def test_neuro_status_and_key_masking(client, admin):
    assert client.get("/neuro/status/", headers=admin).json()["configured"] is False

    r = client.patch("/settings/", headers=admin, json={
        "neuro_enabled": True, "neuro_base_url": "http://host/v1", "neuro_model": "m", "neuro_api_key": "secret",
    })
    assert r.status_code == 200
    assert r.json()["neuro_api_key"] == "***"  # ключ не раскрывается
    assert client.get("/settings/", headers=admin).json()["neuro_api_key"] == "***"

    status = client.get("/neuro/status/", headers=admin).json()
    assert status["configured"] is True and status["model"] == "m"

    # Маска вместо ключа — ключ не стирается.
    client.patch("/settings/", headers=admin, json={"neuro_api_key": "***", "neuro_model": "m2"})
    with SessionLocal() as db:
        s = get_settings(db)
    assert s.neuro_api_key == "secret" and s.neuro_model == "m2"


# --- Аннотирование ---
def test_annotate_structured_without_vlm(client, admin):
    # YOLO есть (модель в tests/data/models), VLM не настроена → структурное описание из фактов.
    import app.recognition.model_store as ms
    if not ms.objects_present():
        import pytest
        pytest.skip("нет модели детекции объектов")
    eid = make_event()  # фейковый кадр → объектов нет
    r = client.post(f"/neuro/events/{eid}/annotate/", headers=admin)
    assert r.status_code == 200 and r.json()["description"].startswith("Объекты в кадре")


def test_annotate_detects_objects(client, admin):
    import app.recognition.model_store as ms
    if not ms.objects_present():
        import pytest
        pytest.skip("нет модели детекции объектов")
    eid = make_event(frame=GROUP_PHOTO.read_bytes())  # шесть человек на кадре
    r = client.post(f"/neuro/events/{eid}/annotate/", headers=admin)
    assert r.status_code == 200
    objs = r.json()["objects"]
    assert objs.get("человек", 0) >= 4  # детектор видит людей
    assert "человек" in r.json()["description"]
    got = client.get(f"/events/faces/{eid}/", headers=admin).json()
    assert got["objects"].get("человек", 0) >= 4


def test_annotate_event(client, admin, monkeypatch):
    enable_neuro()
    monkeypatch.setattr(neuro, "describe_image", lambda s, jpeg, prompt=None, facts=None: "Действие: человек у двери\nЛюдей в кадре: 1")
    eid = make_event()
    r = client.post(f"/neuro/events/{eid}/annotate/", headers=admin)
    assert r.status_code == 200 and "человек у двери" in r.json()["description"]
    got = client.get(f"/events/faces/{eid}/", headers=admin).json()
    assert got["description"].startswith("Действие:")


def test_annotator_enqueues_on_publish(client, admin, monkeypatch):
    enable_neuro()
    calls = []
    monkeypatch.setattr(neuro.annotator, "enqueue", lambda eid: calls.append(eid))
    with SessionLocal() as db:
        e = models.FaceEvent(embedding=_vec().tobytes(), matched=False)
        db.add(e)
        db.commit()
        events.publish_event(db, e, created=True)
    assert calls == [e.id]


# --- Нейроотчёты ---
def test_neuro_report(client, admin, monkeypatch):
    enable_neuro()
    monkeypatch.setattr(neuro, "chat", lambda s, prompt, system=None: "- Спокойная обстановка\n- 2 события")
    now = models.utcnow()
    make_event(description="Действие: человек идёт", created=now - timedelta(minutes=5))
    make_event(description="Действие: пустой двор", created=now - timedelta(minutes=2))
    r = client.post("/neuro/reports/", headers=admin, json={
        "period_start": (now - timedelta(hours=1)).isoformat(), "period_end": now.isoformat(),
    })
    assert r.status_code == 201, r.text
    assert r.json()["events_count"] == 2 and "2 события" in r.json()["text"]
    assert client.get("/neuro/reports/", headers=admin).json()["count"] == 1


def test_report_requires_config(client, admin):
    now = models.utcnow()
    r = client.post("/neuro/reports/", headers=admin, json={
        "period_start": (now - timedelta(hours=1)).isoformat(), "period_end": now.isoformat(),
    })
    assert r.status_code == 409


# --- Нейропоиск ---
def test_search_keyword(client, admin):
    make_event(description="человек открывает дверь")
    make_event(description="пустой двор, никого нет")
    res = client.get("/events/faces/", headers=admin, params={"q": "дверь"}).json()
    assert res["count"] == 1 and "дверь" in res["results"][0]["description"]


def _keyword_vec(text):
    # Простой «эмбеддинг»: ось 0 — про дверь, ось 1 — про двор.
    t = text.lower()
    return [1.0 if ("двер" in t) else 0.0, 1.0 if ("двор" in t) else 0.0, 0.1]


def test_search_semantic(client, admin, monkeypatch):
    enable_neuro(embed_model="test-embed")
    monkeypatch.setattr(neuro, "embed", lambda s, texts: [_keyword_vec(t) for t in texts])
    make_event(description="человек открывает дверь", embedding_vec=_keyword_vec("дверь"))
    make_event(description="пустой двор", embedding_vec=_keyword_vec("двор"))
    res = client.get("/events/faces/", headers=admin, params={"q": "кто-то у двери"}).json()
    assert res["count"] == 2  # ранжирование, не фильтр
    assert "дверь" in res["results"][0]["description"]  # самый похожий — первым
    assert res["results"][0]["search_score"] >= res["results"][1]["search_score"]
