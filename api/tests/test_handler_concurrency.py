import inspect
import threading
import time
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import db_lock
from app.database import get_db
from app.main import app
from app.routers import app_release, faces, people, photos, telemetry, webhooks
from lucos_photos_common.database import Base
from lucos_photos_common.models import Face, FacePersonRejection, MediaItem, Person


def _person_with_face(db):
    photo = MediaItem(sha256_hash=uuid.uuid4().hex, file_extension="jpg")
    person = Person(display_name="Alice", contact_id=None)
    db.add_all([photo, person])
    db.flush()
    face = Face(photo_id=photo.id, person_id=person.id, bbox_x=0, bbox_y=0, bbox_width=1, bbox_height=1)
    db.add(face)
    db.commit()
    return person.id, face.id, photo.id


def test_only_known_route_handlers_are_async():
    """An async def handler runs on the event loop, so it must not do sync DB or Redis work."""
    allowed = {"get_app_latest", "app_page", "loganne_webhook"}
    found = {
        route.endpoint.__name__
        for module in (app_release, faces, people, photos, telemetry, webhooks)
        for route in module.router.routes
        if inspect.iscoroutinefunction(route.endpoint)
    }
    assert found == allowed


@patch("app.routers.people.emit_loganne_event")
def test_slow_handler_does_not_block_other_requests(_loganne, authenticated_client, db_session):
    person_id, _, _ = _person_with_face(db_session)
    started = threading.Event()

    def slow_enqueue(person_id):
        started.set()
        time.sleep(1.0)

    results = []
    with patch("app.routers.people._enqueue_profile_picture", slow_enqueue):
        request = threading.Thread(
            target=lambda: results.append(authenticated_client.delete(f"/people/{person_id}/profile-picture").status_code)
        )
        request.start()
        assert started.wait(timeout=5)
        start = time.monotonic()
        response = authenticated_client.get("/_info")
        elapsed = time.monotonic() - start
        request.join()

    assert results == [200]
    assert response.status_code == 200
    assert elapsed < 0.5


ENQUEUEING_REQUESTS = {
    "faces_not_person": lambda p, f, ph: ("POST", "/faces/not-person", {"personId": str(p), "faceIds": [str(f)]}),
    "faces_not_a_face": lambda p, f, ph: ("POST", "/faces/not-a-face", {"faceIds": [str(f)]}),
    "assign_person": lambda p, f, ph: ("PUT", f"/faces/{f}/person", {"personId": str(p)}),
    "bulk_assign_person": lambda p, f, ph: ("PUT", "/faces/person", {"personId": str(p), "faceIds": [str(f)]}),
    "create_person": lambda p, f, ph: ("POST", "/people", {"faceIds": [str(f)]}),
    "set_profile_picture": lambda p, f, ph: ("PUT", f"/people/{p}/profile-picture", {"photoId": str(ph)}),
    "revert_profile_picture": lambda p, f, ph: ("DELETE", f"/people/{p}/profile-picture", None),
    "delete_photo": lambda p, f, ph: ("DELETE", f"/photos/{ph}", None),
}


@pytest.mark.parametrize("handler", ENQUEUEING_REQUESTS)
def test_lock_is_not_held_while_enqueueing(handler, authenticated_client, db_session):
    person_id, face_id, photo_id = _person_with_face(db_session)
    if handler == "delete_photo":
        # Regeneration is only enqueued for a surviving person whose picture came from this photo
        person = db_session.get(Person, person_id)
        person.profile_photo_id = photo_id
        person.contact_id = "42"
        db_session.commit()
    locked = []

    def record(*args):
        locked.append(db_lock._lock.locked())

    targets = [
        "app.routers.faces._enqueue_profile_picture",
        "app.routers.people._enqueue_profile_picture",
        "app.routers.photos._enqueue_profile_picture",
        "app.routers.people._enqueue_generate_manual_profile_picture",
    ]
    patches = [patch(t, record) for t in targets] + [
        patch(f"app.routers.{m}.emit_loganne_event") for m in ("faces", "people", "photos")
    ]
    for p in patches:
        p.start()
    try:
        method, path, body = ENQUEUEING_REQUESTS[handler](person_id, face_id, photo_id)
        response = authenticated_client.request(method, path, json=body)
    finally:
        for p in patches:
            p.stop()

    assert response.status_code < 300, response.text
    assert locked and not any(locked)


@patch("app.routers.faces._enqueue_profile_picture")
@patch("app.routers.faces.emit_loganne_event")
def test_concurrent_rejections_of_the_same_face_are_serialised(_loganne, _enqueue, authenticated_client, tmp_path):
    """The second request must see the first one's commit and get the stale-page 409."""
    engine = create_engine(f"sqlite:///{tmp_path}/concurrent.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)
    with TestSession() as db:
        person_id, face_id, _ = _person_with_face(db)

    def session_per_request():
        with TestSession() as session:
            yield session

    app.dependency_overrides[get_db] = session_per_request
    committing = threading.Event()
    real_commit = Session.commit

    def slow_commit(self):
        committing.set()
        time.sleep(0.5)
        real_commit(self)

    results = []

    def reject():
        try:
            response = authenticated_client.post("/faces/not-person", json={"personId": str(person_id), "faceIds": [str(face_id)]})
            results.append(response.status_code)
        except Exception as e:
            results.append(e)

    with patch.object(Session, "commit", slow_commit):
        first = threading.Thread(target=reject)
        first.start()
        assert committing.wait(timeout=5)
        second = threading.Thread(target=reject)
        second.start()
        first.join()
        second.join()

    with TestSession() as db:
        assert db.query(FacePersonRejection).count() == 1
    engine.dispose()
    assert sorted(results, key=str) == [200, 409]


def test_unlink_succeeds_if_the_person_is_deleted_once_the_lock_is_released(authenticated_client, db_session):
    person_id, _, _ = _person_with_face(db_session)

    @contextmanager
    def serialised_then_delete(db):
        with db_lock.serialised(db):
            yield
        with Session(db.get_bind()) as other:
            other.query(Face).filter(Face.person_id == person_id).delete()
            other.query(Person).filter(Person.id == person_id).delete()
            other.commit()

    with patch("app.routers.people.serialised", serialised_then_delete), \
         patch("app.routers.people.emit_loganne_event") as loganne:
        response = authenticated_client.delete(f"/people/{person_id}/contact")

    assert response.status_code == 204
    assert "Alice unlinked" in loganne.call_args.args[1]
