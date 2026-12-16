import hashlib
import io
import shutil
import threading
import time
from unittest.mock import patch

from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.routers.photos as photos_module
from app.database import get_db
from app.main import app
from lucos_photos_common.database import Base
from lucos_photos_common.models import MediaItem

AUTH_HEADER = {"Authorization": "Bearer validkey"}


def _jpeg():
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _upload(client, content, results):
    try:
        response = client.post("/photos", files={"file": ("photo.jpg", content, "image/jpeg")}, headers=AUTH_HEADER)
        results.append(response.status_code)
    except Exception as e:
        results.append(e)


@patch("app.routers.photos.enqueue_process_media")
@patch("app.routers.photos.emit_loganne_event")
def test_upload_does_not_block_other_requests(_loganne, _enqueue, client):
    started = threading.Event()
    real_disk_usage = shutil.disk_usage

    def slow_disk_usage(path):
        started.set()
        time.sleep(1.0)
        return real_disk_usage(path)

    results = []
    with patch("app.routers.photos.shutil.disk_usage", slow_disk_usage), \
         patch("app.routers.photos.MIN_FREE_DISK_SPACE", 0):
        upload = threading.Thread(target=_upload, args=(client, _jpeg(), results))
        upload.start()
        assert started.wait(timeout=5)
        start = time.monotonic()
        response = client.get("/_info")
        elapsed = time.monotonic() - start
        upload.join()

    assert results == [201]
    assert response.status_code == 200
    assert elapsed < 0.5


@patch("app.routers.photos.enqueue_process_media")
@patch("app.routers.photos.emit_loganne_event")
def test_concurrent_uploads_of_the_same_file_keep_the_file(_loganne, _enqueue, client, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/concurrent.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)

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

    content = _jpeg()
    results = []
    with patch.object(Session, "commit", slow_commit), \
         patch("app.routers.photos.MIN_FREE_DISK_SPACE", 0):
        first = threading.Thread(target=_upload, args=(client, content, results))
        first.start()
        assert committing.wait(timeout=5)
        second = threading.Thread(target=_upload, args=(client, content, results))
        second.start()
        first.join()
        second.join()
    engine.dispose()

    assert sorted(results, key=str) == [200, 201]
    assert (photos_module.UPLOADS_DIR / f"{hashlib.sha256(content).hexdigest()}.jpg").read_bytes() == content


@patch("app.routers.photos.emit_loganne_event")
def test_repair_releases_the_lock_before_enqueueing(_loganne, client, db_session):
    content = _jpeg()
    db_session.add(MediaItem(sha256_hash=hashlib.sha256(content).hexdigest(), file_extension="jpg"))
    db_session.commit()
    locked_during_enqueue = []

    def record(*args, **kwargs):
        locked_during_enqueue.append(photos_module._upload_store_lock.locked())

    results = []
    with patch("app.routers.photos.enqueue_process_media", record), \
         patch("app.routers.photos.MIN_FREE_DISK_SPACE", 0):
        _upload(client, content, results)

    assert results == [201]
    assert locked_during_enqueue == [False]
