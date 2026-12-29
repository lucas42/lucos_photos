"""GET /people/profile-pictures: which contacts have a profile picture, for lucos_arachne."""

import pytest
from rdflib import Graph, URIRef
from rdflib.namespace import FOAF

import app.routers.people as people_module
from lucos_photos_common.models import Person

PATH = "/people/profile-pictures"
SCOPED = {"Authorization": "Bearer scopedkey"}


@pytest.fixture(autouse=True)
def environment(client, monkeypatch, tmp_path):
    monkeypatch.setenv("CLIENT_KEYS", "wide:test=widekey;other:test=otherkey|photos:read;arachne:test=scopedkey|photos:depictions:read")
    monkeypatch.setenv("APP_ORIGIN", "https://photos.l42.eu")
    monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu/")
    monkeypatch.setattr(people_module, "DERIVATIVES_DIR", tmp_path)


def add_person(db_session, tmp_path, contact_id, picture=True):
    person = Person(contact_id=contact_id, display_name="Someone")
    db_session.add(person)
    db_session.commit()
    if picture:
        (tmp_path / f"{person.id}_profile.jpg").write_bytes(b"jpg")


def triples(response):
    return set(Graph().parse(data=response.text, format="turtle"))


def depiction(contact_id):
    return (
        URIRef(f"https://contacts.l42.eu/people/{contact_id}"),
        FOAF.depiction,
        URIRef(f"https://photos.l42.eu/people/by-contact/{contact_id}/profile-picture"),
    )


@pytest.mark.parametrize("scheme", ["Bearer", "key"])
def test_lists_only_linked_people_with_a_picture_and_a_valid_contact_id(client, db_session, tmp_path, scheme):
    add_person(db_session, tmp_path, "1")
    add_person(db_session, tmp_path, "23")
    add_person(db_session, tmp_path, "4", picture=False)
    add_person(db_session, tmp_path, None)
    for invalid in ["", "abc", "05", "6 7", "8/9", "10>", "11\n", "١٢"]:
        add_person(db_session, tmp_path, invalid)

    response = client.get(PATH, headers={"Authorization": f"{scheme} scopedkey"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/turtle")
    assert triples(response) == {depiction("1"), depiction("23")}


def test_no_pictures_gives_empty_turtle(client):
    response = client.get(PATH, headers=SCOPED)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/turtle")
    assert triples(response) == set()


@pytest.mark.parametrize("headers, expected", [
    ({}, 401),
    ({"Authorization": "Bearer wrong"}, 401),
    ({"Authorization": "Basic scopedkey"}, 401),
    ({"Authorization": "Bearer scopedkey|photos:depictions:read"}, 401),
    ({"Authorization": "Bearer widekey"}, 403),
    ({"Authorization": "Bearer otherkey"}, 403),
])
def test_other_keys_and_anonymous_requests_are_refused(client, headers, expected):
    assert client.get(PATH, headers=headers, follow_redirects=False).status_code == expected


def test_session_is_refused(authenticated_client):
    authenticated_client.cookies.set("aithne_session", "a-session")
    assert authenticated_client.get(PATH, follow_redirects=False).status_code == 401


def test_scope_opens_nothing_else(client):
    assert client.get("/photos", headers=SCOPED, follow_redirects=False).status_code in (302, 401, 403)


@pytest.mark.parametrize("entry", ["emptykey|", "emptykey|,"])
def test_a_scoped_entry_with_no_scopes_opens_nothing(client, monkeypatch, entry):
    monkeypatch.setenv("CLIENT_KEYS", f"empty:test={entry}")
    headers = {"Authorization": "Bearer emptykey"}
    assert client.get(PATH, headers=headers).status_code == 401
    assert client.get("/photos", headers=headers, follow_redirects=False).status_code != 200
