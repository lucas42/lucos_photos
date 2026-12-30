"""Routes for person management: list, create, get, profile picture, contact link/unlink."""

import logging
import os
import re
import time
import uuid
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Annotated, Optional

import mimeparse
import numpy as np
from anyio import from_thread
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from loganne import updateLoganne
from rdflib import Graph, URIRef
from rdflib.namespace import FOAF
from sqlalchemy import exists, func, insert, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import verify_depictions_key, verify_session_or_key, verify_session_or_key_for_embedded_image
from app.database import get_db
from app.db_lock import serialised
from app.serializers import DERIVATIVES_DIR, person_profile_picture_url, person_to_dict, photo_to_dict
from app.services import emit_loganne_event, fetch_contact_name
from lucos_photos_common.models import Face, FaceEmbedding, FacePersonRejection, MediaItem, Person, PhotoPerson, ProcessingState, ProcessingStatus

router = APIRouter()

# lucos_contacts IDs are positive integers. They end up in URLs, so nothing else is accepted
CONTACT_ID_PATTERN = re.compile(r"[1-9][0-9]*")


def parse_contact_id(value) -> str:
    if not CONTACT_ID_PATTERN.fullmatch(str(value)):
        raise HTTPException(status_code=422, detail="contactId must be an integer contact ID")
    return str(value)


log = logging.getLogger(__name__)


@contextmanager
def _timed(label: str):
    """Log how long the wrapped block took, at INFO."""
    start = time.monotonic()
    try:
        yield
    finally:
        log.info("merge_people %s took %.3fs", label, time.monotonic() - start)

TEMPLATES_DIR = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

PEOPLE_SORT_ORDER = [
    Person.profile_photo_id.is_(None).asc(),
    Person.display_name.asc().nullslast(),
    Person.id.asc(),
]


@router.get("/people")
def list_people(
    request: Request,
    _: Annotated[None, Depends(verify_session_or_key)],
    includePhotoCounts: bool = False,
    limit: int = 100,
    offset: int = 0,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
):
    base_filter = Person.is_background == False  # noqa: E712
    if not search:
        # Persons emptied by a face label stay for a grace period (undo) but aren't listed.
        base_filter = base_filter & ~(Person.emptied_at.isnot(None) & ~exists().where(Face.person_id == Person.id))
    if search:
        # Powers the "move to another person" search-as-you-type lightbox
        # (lucas42/lucos_photos#471) as well as any other name lookup.
        base_filter = base_filter & Person.display_name.ilike(f"%{search}%")
    total = db.query(func.count(Person.id)).filter(base_filter).scalar()

    if includePhotoCounts:
        # Join with PhotoPerson to count photos
        query = db.query(
            Person,
            func.count(PhotoPerson.photo_id).label("photo_count")
        ).filter(base_filter).outerjoin(PhotoPerson, PhotoPerson.person_id == Person.id).group_by(Person.id).order_by(*PEOPLE_SORT_ORDER)

        people_with_counts = query.offset(offset).limit(limit).all()
        people_data = [person_to_dict(p, count) for p, count in people_with_counts]
    else:
        people = db.query(Person).filter(base_filter).order_by(*PEOPLE_SORT_ORDER).offset(offset).limit(limit).all()
        people_data = [person_to_dict(p) for p in people]

    accept_header = request.headers.get("accept", "*/*")
    best_match = mimeparse.best_match(["text/html", "application/json"], accept_header)
    if best_match == "text/html":
        prev_offset = max(0, offset - limit) if offset > 0 else None
        next_offset = offset + limit if offset + limit < total else None
        return templates.TemplateResponse(request, "people.html", {
            "people": people_data,
            "current_page": "people",
            "offset": offset,
            "limit": limit,
            "total": total,
            "prev_offset": prev_offset,
            "next_offset": next_offset,
        }, headers={"Vary": "Accept"})

    return JSONResponse(content={"people": people_data, "total": total, "offset": offset, "limit": limit}, headers={"Vary": "Accept"})


@router.post("/people", status_code=status.HTTP_201_CREATED)
def create_person(
    body: dict,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    name = body.get("name")
    face_id_strs = body.get("faceIds")
    if face_id_strs is not None and not isinstance(face_id_strs, list):
        raise HTTPException(status_code=422, detail="faceIds must be a list")

    # name is only optional when creating a person from a face selection — the
    # "move to new group" flow allows an unnamed group ("Create new (unnamed) person").
    if not name and not face_id_strs:
        raise HTTPException(status_code=422, detail="name is required")

    contact_id = body.get("contactId")
    if contact_id is not None:
        contact_id = parse_contact_id(contact_id)

    if contact_id:
        contact_name = from_thread.run(fetch_contact_name, contact_id)
        if contact_name:
            name = contact_name

    faces = []
    face_uuids = []
    if face_id_strs:
        for fid in face_id_strs:
            try:
                face_uuids.append(uuid.UUID(str(fid)))
            except (ValueError, AttributeError):
                raise HTTPException(status_code=422, detail=f"Invalid face ID: {fid!r}")
    with serialised(db):
        if face_uuids:
            faces = db.query(Face).filter(Face.id.in_(face_uuids)).all()
            if len(faces) != len(set(face_uuids)):
                found_ids = {f.id for f in faces}
                missing = [str(u) for u in face_uuids if u not in found_ids]
                raise HTTPException(status_code=404, detail=f"Face(s) not found: {', '.join(missing)}")

        person = Person(display_name=name, contact_id=contact_id)
        db.add(person)
        try:
            db.flush()
        except IntegrityError as e:
            db.rollback()
            # Handle unique constraint for contact_id if it already exists (Postgres code 23505, with SQLite fallback for tests)
            is_unique_violation = (e.orig and hasattr(e.orig, 'pgcode') and e.orig.pgcode == '23505') or \
                                  ("UNIQUE constraint failed" in str(e))
            if is_unique_violation:
                raise HTTPException(status_code=409, detail="A person with this contactId already exists")
            raise
        except Exception:
            db.rollback()
            raise

        needs_regen = {person.id}
        if faces:
            needs_regen = move_faces_to_person(db, faces, person)

        db.commit()
        db.refresh(person)
        result = person_to_dict(person)
        label = person.display_name or person.id

    if faces:
        for pid in needs_regen:
            _enqueue_profile_picture(str(pid))
        from_thread.run(partial(emit_loganne_event, "peopleSplit", f"{len(faces)} face(s) split into new person {label} in lucos_photos"))
    else:
        from_thread.run(partial(emit_loganne_event, "personCreated", f"{label} created in lucos_photos"))

    return result


@router.get("/people/profile-pictures")
def list_profile_pictures(
    _: Annotated[None, Depends(verify_depictions_key)],
    db: Session = Depends(get_db),
):
    """Which contacts have a profile picture, as Turtle, for lucos_arachne (lucas42/lucos_photos#738).
    Holds nothing but contact and picture URLs."""
    contacts_origin = os.environ["LUCOS_CONTACTS_ORIGIN"].rstrip("/")
    app_origin = os.environ["APP_ORIGIN"].rstrip("/")
    graph = Graph()
    graph.bind("foaf", FOAF)
    for person_id, contact_id in db.query(Person.id, Person.contact_id).filter(Person.contact_id.isnot(None)):
        # contact_id is free text which users can set, so only lucos_contacts IDs are used
        if not CONTACT_ID_PATTERN.fullmatch(contact_id):
            continue
        if not (DERIVATIVES_DIR / f"{person_id}_profile.jpg").exists():
            continue
        graph.add((
            URIRef(f"{contacts_origin}/people/{contact_id}"),
            FOAF.depiction,
            URIRef(f"{app_origin}/people/by-contact/{contact_id}/profile-picture"),
        ))
    return Response(graph.serialize(format="turtle"), media_type="text/turtle", headers={"Cache-Control": "private, no-cache"})


@router.get("/people/by-contact/{contact_id}/profile-picture")
def get_profile_picture_by_contact(
    contact_id: str,
    _: Annotated[None, Depends(verify_session_or_key_for_embedded_image)],
    db: Session = Depends(get_db),
):
    """A linked contact's profile picture, for embedding in lucos_contacts (lucas42/lucos_photos#666).
    401 rather than a login redirect when not signed in, since it is loaded as a cross-origin image."""
    person = db.query(Person).filter(Person.contact_id == contact_id).first()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")
    profile_path = DERIVATIVES_DIR / f"{person.id}_profile.jpg"
    if not profile_path.exists():
        raise HTTPException(status_code=404, detail="Profile picture not yet generated")
    return FileResponse(
        str(profile_path),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-cache", "Vary": "Cookie, Authorization", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/people/by-contact/{contact_id}")
def redirect_to_person_by_contact(
    contact_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Send a lucos_contacts id to that person's page (lucas42/lucos_photos#666)."""
    person = db.query(Person).filter(Person.contact_id == contact_id).first()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")
    return RedirectResponse(f"/people/{person.id}", status_code=302)


@router.get("/people/link-contacts")
def link_contacts_page(
    request: Request,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Bulk-link page: every named, non-ignored person with faces and no contact link (lucas42/lucos_photos#649)."""
    people = (
        db.query(Person)
        .filter(
            Person.contact_id.is_(None),
            Person.is_background == False,  # noqa: E712
            Person.display_name.isnot(None),
            func.trim(Person.display_name) != "",
            exists().where(Face.person_id == Person.id),
        )
        .order_by(func.lower(Person.display_name).asc(), Person.id.asc())
        .all()
    )
    return templates.TemplateResponse(request, "link_contacts.html", {
        "people": [person_to_dict(p) for p in people],
        "arachne_key": os.environ.get("KEY_LUCOS_ARACHNE", ""),
        "current_page": "people",
    }, headers={"Vary": "Accept"})


@router.get("/people/{person_id}")
def get_person(
    person_id: str,
    request: Request,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    person = db.query(Person).filter(Person.id == person_uuid).first()
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")

    face_count = db.query(Face).filter(Face.person_id == person_uuid).count()

    # Get photos assigned to this person (via PhotoPerson), only fully processed ones
    photos = (
        db.query(MediaItem)
        .join(PhotoPerson, PhotoPerson.photo_id == MediaItem.id)
        .join(ProcessingStatus, MediaItem.id == ProcessingStatus.photo_id)
        .filter(PhotoPerson.person_id == person_uuid)
        .filter(ProcessingStatus.state == ProcessingState.complete)
        .order_by(MediaItem.taken_at.desc().nullslast(), MediaItem.uploaded_at.desc())
        .all()
    )

    # Map photo_id -> this person's face_id on that photo, so the "select photos to
    # move" UI can submit a set of face_ids rather than photo_ids (lucas42/lucos_photos#471).
    # A person could in principle have more than one face on the same photo; any one
    # of them identifies the same correction, so the first found is used.
    face_id_by_photo_id = {
        f.photo_id: str(f.id)
        for f in db.query(Face).filter(Face.person_id == person_uuid).all()
    }

    data = person_to_dict(person)
    data["faceCount"] = face_count
    data["photos"] = [
        {**photo_to_dict(p), "faceId": face_id_by_photo_id.get(p.id)}
        for p in photos
    ]

    accept_header = request.headers.get("accept", "*/*")
    best_match = mimeparse.best_match(["text/html", "application/json"], accept_header)
    if best_match == "text/html":
        contacts_url = os.environ.get("LUCOS_CONTACTS_ORIGIN", "").rstrip("/")
        arachne_key = os.environ.get("KEY_LUCOS_ARACHNE", "")
        contact_page_url = f"{contacts_url}/people/{person.contact_id}" if person.contact_id and contacts_url else None
        return templates.TemplateResponse(request, "person.html", {
            "person": data,
            "contact_page_url": contact_page_url,
            "arachne_key": arachne_key,
            "current_page": "people",
        }, headers={"Vary": "Accept"})

    return JSONResponse(content=data, headers={"Vary": "Accept"})


# Median cosine distance above which an unconfirmed face is listed as a likely mistag.
# Separate from FACE_SIMILARITY_THRESHOLD: that is pairwise, this is a median over many faces.
LIKELY_MISTAG_THRESHOLD = 0.7
LIKELY_MISTAG_MIN_FACES = 10
LIKELY_MISTAG_SAMPLE_SIZE = 500
LIKELY_MISTAG_MAX_RESULTS = 240


@router.get("/people/{person_id}/likely-mistags")
def get_likely_mistags(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Unconfirmed faces of this person that are unlike the rest, most unlike first (lucas42/lucos_photos#623).

    score = median cosine distance from the face to a seeded sample of the person's other faces.
    """
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")
    if not db.query(Person.id).filter(Person.id == person_uuid).first():
        raise HTTPException(status_code=404, detail="Person not found")

    rows = (
        db.query(Face.id, Face.person_confirmed, FaceEmbedding.embedding)
        .join(FaceEmbedding, FaceEmbedding.face_id == Face.id)
        .filter(Face.person_id == person_uuid)
        .all()
    )
    result = {"eligible": len(rows) >= LIKELY_MISTAG_MIN_FACES, "threshold": LIKELY_MISTAG_THRESHOLD, "totalAboveThreshold": 0, "faces": []}
    if not result["eligible"]:
        return result

    ids = np.array([str(r.id) for r in rows])
    confirmed = np.array([r.person_confirmed for r in rows])
    vectors = np.array([np.asarray(r.embedding, dtype=np.float32) for r in rows])
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)

    rng = np.random.default_rng(person_uuid.int % (2**32))
    sample_idx = np.sort(rng.choice(len(rows), size=min(LIKELY_MISTAG_SAMPLE_SIZE, len(rows)), replace=False))
    unconfirmed_idx = np.flatnonzero(~confirmed)
    if len(unconfirmed_idx) == 0:
        return result

    distances = 1.0 - vectors[unconfirmed_idx] @ vectors[sample_idx].T
    distances[unconfirmed_idx[:, None] == sample_idx[None, :]] = np.nan  # a face isn't its own reference
    scores = np.nanmedian(distances, axis=1)

    above = np.flatnonzero(scores >= LIKELY_MISTAG_THRESHOLD)
    result["totalAboveThreshold"] = int(len(above))
    top = above[np.argsort(-scores[above])][:LIKELY_MISTAG_MAX_RESULTS]
    if len(top) == 0:
        return result

    score_by_face_id = {ids[unconfirmed_idx[i]]: float(scores[i]) for i in top}
    faces = db.query(Face).filter(Face.id.in_([uuid.UUID(f) for f in score_by_face_id])).all()
    photos = {p.id: p for p in db.query(MediaItem).filter(MediaItem.id.in_({f.photo_id for f in faces})).all()}
    result["faces"] = sorted(
        (
            {
                "id": str(f.id),
                "photoId": str(f.photo_id),
                "boundingBox": {"x": f.bbox_x, "y": f.bbox_y, "width": f.bbox_width, "height": f.bbox_height},
                "thumbnailUrl": photo_to_dict(photos[f.photo_id])["thumbnailUrl"],
                "takenAtDisplay": photo_to_dict(photos[f.photo_id])["takenAtDisplay"],
                "score": score_by_face_id[str(f.id)],
            }
            for f in faces
        ),
        key=lambda d: -d["score"],
    )
    return result


@router.get("/people/{person_id}/profile-picture")
def get_person_profile_picture(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
):
    """Serve a person's profile picture derivative file."""
    try:
        safe_id = str(uuid.UUID(person_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    profile_path = DERIVATIVES_DIR / f"{safe_id}_profile.jpg"
    if not profile_path.exists():
        raise HTTPException(status_code=404, detail="Profile picture not yet generated")

    return FileResponse(str(profile_path), media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@router.put("/people/{person_id}/contact")
def link_person_contact(
    person_id: str,
    body: dict,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    contact_id = body.get("contactId")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")
        if not contact_id:
            raise HTTPException(status_code=422, detail="contactId is required")
        contact_id = parse_contact_id(contact_id)

        person.contact_id = contact_id
        try:
            db.commit()
        except IntegrityError as e:
            db.rollback()
            is_unique_violation = (e.orig and hasattr(e.orig, 'pgcode') and e.orig.pgcode == '23505') or \
                                  ("UNIQUE constraint failed" in str(e))
            if is_unique_violation:
                existing = db.query(Person).filter(Person.contact_id == contact_id).first()
                existing_person_id = str(existing.id) if existing else None
                raise HTTPException(
                    status_code=409,
                    detail={"message": "A person with this contactId already exists", "existingPersonId": existing_person_id},
                )
            raise
        db.refresh(person)

    contact_name = from_thread.run(fetch_contact_name, contact_id)
    if contact_name:
        with serialised(db):
            person.display_name = contact_name
            db.commit()
            db.refresh(person)
    else:
        logging.warning(
            "link_person_contact: failed to fetch name for contact %s (person %s); "
            "display_name will be corrected by the next contact name sweep",
            contact_id, person_uuid,
        )

    from_thread.run(partial(emit_loganne_event, "personContactLinked", f"{person.display_name or str(person_uuid)} linked to contact {contact_id} in lucos_photos"))

    return person_to_dict(person)


@router.delete("/people/{person_id}/contact", status_code=status.HTTP_204_NO_CONTENT)
def unlink_person_contact(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        person.contact_id = None
        label = person.display_name or str(person_uuid)
        db.commit()

    from_thread.run(partial(emit_loganne_event, "personContactUnlinked", f"{label} unlinked from contact in lucos_photos"))


@router.post("/people/merge")
def merge_people(
    body: dict,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Merge two or more people into one.

    Accepts a JSON body with a ``personIds`` list. The person with a contact
    link (if any) is kept as the winner; all others are deleted after their
    faces are reassigned to the winner.

    Returns ``{"mergedPersonId": "<uuid>"}`` on success.
    Responds with 409 if more than one of the persons is linked to a contact.
    """
    person_id_strs = body.get("personIds", [])
    if not isinstance(person_id_strs, list) or len(person_id_strs) < 2:
        raise HTTPException(status_code=422, detail="personIds must be a list of at least 2 person IDs")

    # Parse and validate UUIDs
    person_uuids = []
    for pid in person_id_strs:
        try:
            person_uuids.append(uuid.UUID(str(pid)))
        except (ValueError, AttributeError):
            raise HTTPException(status_code=422, detail=f"Invalid person ID: {pid!r}")

    # Deduplicate while preserving order
    seen = set()
    unique_uuids = []
    for u in person_uuids:
        if u not in seen:
            seen.add(u)
            unique_uuids.append(u)
    person_uuids = unique_uuids

    if len(person_uuids) < 2:
        raise HTTPException(status_code=422, detail="personIds must contain at least 2 distinct person IDs")

    # Load all persons
    persons = db.query(Person).filter(Person.id.in_(person_uuids)).all()
    if len(persons) != len(person_uuids):
        found_ids = {p.id for p in persons}
        missing = [str(u) for u in person_uuids if u not in found_ids]
        raise HTTPException(status_code=404, detail=f"Person(s) not found: {', '.join(missing)}")

    # Check contact constraint: at most one may be linked to a contact
    linked = [p for p in persons if p.contact_id is not None]
    if len(linked) > 1:
        raise HTTPException(
            status_code=409,
            detail="Cannot merge: more than one of the selected people is linked to a contact",
        )

    # Pick the winner: prefer the one with a contact link, otherwise use the first in the request order
    person_map = {p.id: p for p in persons}
    if linked:
        winner = linked[0]
    else:
        winner = person_map[person_uuids[0]]

    losers = [p for p in persons if p.id != winner.id]

    loser_ids = {p.id for p in losers}
    # A face that would end up on a person it rejected is detached rather than confirmed.
    merging_ids = loser_ids | {winner.id}
    with _timed("conflict faces"):
        conflict_face_ids = [
            row[0] for row in db.query(FacePersonRejection.face_id)
            .join(Face, Face.id == FacePersonRejection.face_id)
            .filter(Face.person_id.in_(merging_ids), FacePersonRejection.person_id.in_(merging_ids))
            .distinct()
        ]

    # Moved to the winner before the losers go, as the cascade would otherwise drop them.
    with _timed("rejection move"):
        already_rejected = (
            select(FacePersonRejection.face_id)
            .where(FacePersonRejection.person_id == winner.id)
            .subquery()
        )
        db.execute(
            insert(FacePersonRejection).from_select(
                ["face_id", "person_id"],
                select(FacePersonRejection.face_id, literal(winner.id, FacePersonRejection.person_id.type))
                .where(
                    FacePersonRejection.person_id.in_(loser_ids),
                    FacePersonRejection.face_id.not_in(select(already_rejected.c.face_id)),
                )
                .distinct(),
            )
        )
        db.query(FacePersonRejection).filter(FacePersonRejection.person_id.in_(loser_ids)).delete(synchronize_session=False)
        db.flush()

    # Marked confirmed so the assignment survives reprocessing (detect_and_save_faces only keeps confirmed ones).
    with _timed("face update"):
        db.query(Face).filter(Face.person_id.in_(loser_ids), ~Face.id.in_(conflict_face_ids)).update(
            {Face.person_id: winner.id, Face.person_confirmed: True},
            synchronize_session=False,
        )
        if conflict_face_ids:
            db.query(Face).filter(Face.id.in_(conflict_face_ids)).update(
                {Face.person_id: None, Face.person_confirmed: False},
                synchronize_session=False,
            )

    with _timed("person delete and commit"):
        for loser in losers:
            db.delete(loser)

        db.commit()

    _enqueue_profile_picture(str(winner.id))

    loser_names = ", ".join(p.display_name or str(p.id) for p in losers)
    updateLoganne(
        type="peopleMerged",
        humanReadable=f"Merged {loser_names} into {winner.display_name or str(winner.id)} in lucos_photos",
        level="routine",
        url=None,
    )

    return {"mergedPersonId": str(winner.id), "detachedCount": len(conflict_face_ids)}


@router.put("/people/{person_id}/background", status_code=status.HTTP_200_OK)
def mark_person_background(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Mark a person as a background face (hides them from the people list)."""
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        person.is_background = True
        db.commit()
        db.refresh(person)

    from_thread.run(partial(emit_loganne_event, "personMarkedBackground", f"{person.display_name or str(person_uuid)} marked as background face in lucos_photos"))

    return person_to_dict(person)


@router.delete("/people/{person_id}/background", status_code=status.HTTP_200_OK)
def unmark_person_background(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Unmark a person as a background face (shows them in the people list again)."""
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        person.is_background = False
        db.commit()
        db.refresh(person)

    from_thread.run(partial(emit_loganne_event, "personUnmarkedBackground", f"{person.display_name or str(person_uuid)} unmarked as background face in lucos_photos"))

    return person_to_dict(person)


@router.put("/people/{person_id}/flag", status_code=status.HTTP_200_OK)
def flag_person(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Flag a person's grouping as wrong (standing "needs attention" marker). Manual
    unflag only — nothing auto-resolves this, since correcting some faces doesn't mean
    the whole grouping is now right."""
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        person.flagged_at = func.now()
        db.commit()
        db.refresh(person)

    from_thread.run(partial(emit_loganne_event, "personFlagged", f"{person.display_name or str(person_uuid)} flagged in lucos_photos"))

    return person_to_dict(person)


@router.delete("/people/{person_id}/flag", status_code=status.HTTP_200_OK)
def unflag_person(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Clear a person's flag."""
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        person.flagged_at = None
        db.commit()
        db.refresh(person)

    from_thread.run(partial(emit_loganne_event, "personUnflagged", f"{person.display_name or str(person_uuid)} unflagged in lucos_photos"))

    return person_to_dict(person)


@router.put("/people/{person_id}/profile-picture", status_code=status.HTTP_200_OK)
def set_profile_picture(
    person_id: str,
    body: dict,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Pin a specific photo as a person's profile picture (lucas42/lucos_photos#473).

    Validates the chosen photo actually contains a face belonging to this person —
    otherwise an unrelated photo could be pinned deliberately. The crop itself is
    generated by the worker (generate_manual_profile_picture): cropping/re-encoding an
    image is exactly the "image compression" work this API process must not do per
    this repo's API/worker boundary, so this endpoint only writes the DB override and
    enqueues the job.
    """
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        photo_id_str = body.get("photoId")
        if not photo_id_str:
            raise HTTPException(status_code=422, detail="photoId is required")
        try:
            photo_uuid = uuid.UUID(str(photo_id_str))
        except ValueError:
            raise HTTPException(status_code=422, detail="photoId must be a valid UUID")

        face_exists = db.query(Face).filter(Face.person_id == person_uuid, Face.photo_id == photo_uuid).first()
        if not face_exists:
            raise HTTPException(status_code=422, detail="Chosen photo does not contain a face belonging to this person")

        person.profile_photo_id = photo_uuid
        person.profile_auto_generated = False
        db.commit()
        db.refresh(person)

    _enqueue_generate_manual_profile_picture(str(person_uuid), str(photo_uuid))

    from_thread.run(partial(emit_loganne_event, "profilePictureSet", f"Profile picture manually set for {person.display_name or str(person_uuid)} in lucos_photos"))

    return person_to_dict(person)


@router.delete("/people/{person_id}/profile-picture", status_code=status.HTTP_200_OK)
def revert_profile_picture(
    person_id: str,
    _: Annotated[None, Depends(verify_session_or_key)],
    db: Session = Depends(get_db),
):
    """Revert a manually-pinned profile picture back to automatic selection."""
    try:
        person_uuid = uuid.UUID(person_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Person not found")

    with serialised(db):
        person = db.query(Person).filter(Person.id == person_uuid).first()
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")

        person.profile_auto_generated = None
        db.commit()
        db.refresh(person)

    _enqueue_profile_picture(str(person_uuid))

    from_thread.run(partial(emit_loganne_event, "profilePictureReverted", f"Profile picture reverted to automatic for {person.display_name or str(person_uuid)} in lucos_photos"))

    return person_to_dict(person)


def _enqueue_profile_picture(person_id: str) -> None:
    """Enqueue generate_profile_picture for a person. Non-fatal on Redis errors."""
    try:
        from app.redis_client import get_redis
        from rq import Queue
        from lucos_photos_common.jobs import enqueue_profile_picture
        redis_conn = get_redis()
        queue = Queue("photos", connection=redis_conn)
        enqueue_profile_picture(queue, person_id)
    except Exception as exc:
        print(f"Warning: failed to enqueue generate_profile_picture for {person_id}: {exc}", flush=True)


def _enqueue_generate_manual_profile_picture(person_id: str, photo_id: str) -> None:
    """Enqueue generate_manual_profile_picture for a manually-pinned photo. Non-fatal
    on Redis errors."""
    try:
        from app.redis_client import get_redis
        from rq import Queue
        from rq.job import Retry
        from lucos_photos_common.jobs import generate_manual_profile_picture
        redis_conn = get_redis()
        queue = Queue("photos", connection=redis_conn)
        queue.enqueue(generate_manual_profile_picture, person_id, photo_id, retry=Retry(max=3, interval=[10, 30, 60]))
    except Exception as exc:
        print(f"Warning: failed to enqueue generate_manual_profile_picture for {person_id}: {exc}", flush=True)


def delete_person_if_emptied(db: Session, person_id) -> bool:
    """Delete a person left with zero faces, unless it carries a contact link (deleting
    would silently destroy the link). Returns True if deleted. Does not commit."""
    if db.query(Face).filter(Face.person_id == person_id).count() > 0:
        return False
    person = db.query(Person).filter(Person.id == person_id).first()
    if person is None or person.contact_id is not None:
        return False
    db.delete(person)
    return True


def unpin_if_untagged(db: Session, person_id, photo_id) -> None:
    """Reset a manually pinned profile picture to automatic when the person is no longer
    tagged anywhere on the pinned photo. Call after flushing the face change; does not commit."""
    if db.query(Face).filter(Face.person_id == person_id, Face.photo_id == photo_id).count() > 0:
        return
    db.query(Person).filter(
        Person.id == person_id,
        Person.profile_photo_id == photo_id,
        Person.profile_auto_generated.is_(False),
    ).update({Person.profile_auto_generated: None}, synchronize_session=False)


def move_faces_to_person(db: Session, faces: list[Face], destination: Person) -> set:
    """Reassign a set of faces to `destination`, implementing the transactional
    contract shared by the bulk face-move endpoint (lucas42/lucos_photos#471) and
    creating a new person from a face selection:

    1. Mark every moved face as person_confirmed=True — the durable manual-correction
       signal (detect_and_save_faces only snapshots confirmed assignments before
       re-detecting; without this, a reprocess would silently lose the move).
    2. Emptied-source policy: a source person left with zero faces is deleted if it
       has no contact link (deleting also drops its flagged_at state, which is
       correct — no separate flag-cleanup step needed); kept if contact-linked, since
       deleting would silently destroy the contact link.

    Does not commit and does not enqueue anything — the caller commits, then enqueues
    profile-picture regeneration for every person_id in the returned set (destination
    plus any source person that survived).
    """
    source_person_ids = {f.person_id for f in faces if f.person_id is not None and f.person_id != destination.id}
    moved_from = {f.id: f.person_id for f in faces if f.person_id is not None and f.person_id != destination.id}

    for face in faces:
        face.person_id = destination.id
        face.person_confirmed = True
    db.flush()

    for face in faces:
        if face.id in moved_from:
            unpin_if_untagged(db, moved_from[face.id], face.photo_id)

    needs_regen = {destination.id}
    for source_id in source_person_ids:
        if delete_person_if_emptied(db, source_id):
            continue  # deleted — no regen needed
        needs_regen.add(source_id)

    return needs_regen
