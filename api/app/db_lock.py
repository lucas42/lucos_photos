"""Serialises the DB sections of handlers which read, check and then write."""

import threading
from contextlib import contextmanager

from sqlalchemy.orm import Session

_lock = threading.Lock()


@contextmanager
def serialised(db: Session):
    """Hold from the first query until the last commit. Never hold across Redis or HTTP calls."""
    with _lock:
        try:
            yield
        except BaseException:
            db.rollback()  # drop any row locks before the next handler gets in
            raise
