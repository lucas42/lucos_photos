"""Tests for sweep_contact_display_names in lucos_photos_common.jobs."""

from unittest.mock import MagicMock, patch

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from lucos_photos_common.jobs import sweep_contact_display_names
from lucos_photos_common.models import Person


def _make_person(db_session, *, contact_id, display_name=None):
    person = Person(contact_id=contact_id, display_name=display_name)
    db_session.add(person)
    db_session.commit()
    db_session.refresh(person)
    return person


class TestSweepContactDisplayNames:

    def test_no_double_slash_when_url_has_trailing_slash(self, db_session, monkeypatch):
        """LUCOS_CONTACTS_ORIGIN with a trailing slash must not produce double-slash URLs."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu/")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")

        person = _make_person(db_session, contact_id="42", display_name="Old Name")

        captured_urls = []

        def mock_get(url, **kwargs):
            captured_urls.append(url)
            mock_response = MagicMock()
            mock_response.raise_for_status.return_value = None
            mock_response.json.return_value = {"name": "Old Name"}
            return mock_response

        with patch("httpx.get", side_effect=mock_get):
            sweep_contact_display_names()

        assert len(captured_urls) == 1
        assert "//" not in captured_urls[0].replace("https://", "")

    def test_sends_system_user_agent(self, db_session, monkeypatch):
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")
        monkeypatch.setenv("SYSTEM", "lucos_photos")
        _make_person(db_session, contact_id="42", display_name="Name")

        with patch("httpx.get") as mock_get:
            mock_get.return_value.json.return_value = {"name": "Name"}
            sweep_contact_display_names()

        assert mock_get.call_args.kwargs["headers"]["User-Agent"] == "lucos_photos"

    def test_returns_false_when_not_configured(self, db_session, monkeypatch):
        monkeypatch.delenv("LUCOS_CONTACTS_ORIGIN", raising=False)
        assert sweep_contact_display_names() is False

    def test_returns_false_on_transient_fetch_failure(self, db_session, monkeypatch):
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")
        _make_person(db_session, contact_id="42", display_name="Name")

        with patch("httpx.get", side_effect=httpx.ConnectError("down")):
            assert sweep_contact_display_names() is False

    def test_returns_false_on_5xx(self, db_session, monkeypatch):
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")
        _make_person(db_session, contact_id="42", display_name="Name")

        resp = httpx.Response(503, request=httpx.Request("GET", "https://contacts.l42.eu/people/42"))
        with patch("httpx.get", return_value=resp):
            assert sweep_contact_display_names() is False

    def test_returns_true_despite_permanent_404(self, db_session, monkeypatch):
        """One permanently-404ing contact must not keep the sweep 'incomplete' forever."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")
        _make_person(db_session, contact_id="42", display_name="Name")

        resp = httpx.Response(404, request=httpx.Request("GET", "https://contacts.l42.eu/people/42"))
        with patch("httpx.get", return_value=resp):
            assert sweep_contact_display_names() is True

    def test_returns_true_on_success(self, db_session, monkeypatch):
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")
        _make_person(db_session, contact_id="42", display_name="Name")

        with patch("httpx.get") as mock_get:
            mock_get.return_value.json.return_value = {"name": "Name"}
            assert sweep_contact_display_names() is True

    def test_updates_display_name_when_different(self, db_session, monkeypatch):
        """display_name is updated when the contacts API returns a different name."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu/")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")

        person = _make_person(db_session, contact_id="126", display_name="Old Name")

        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"name": "New Name"}

        with patch("httpx.get", return_value=mock_response):
            sweep_contact_display_names()

        db_session.refresh(person)
        assert person.display_name == "New Name"

    def test_skips_when_name_unchanged(self, db_session, monkeypatch):
        """display_name is not updated when contacts API returns the same name."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")

        person = _make_person(db_session, contact_id="42", display_name="Same Name")

        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"name": "Same Name"}

        with patch("httpx.get", return_value=mock_response):
            sweep_contact_display_names()

        db_session.refresh(person)
        assert person.display_name == "Same Name"

    def test_skips_persons_without_contact_id(self, db_session, monkeypatch):
        """Persons with no contact_id are not queried."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")

        _make_person(db_session, contact_id=None, display_name="No Contact")

        with patch("httpx.get") as mock_get:
            sweep_contact_display_names()

        mock_get.assert_not_called()

    def test_skips_entirely_when_url_not_set(self, db_session, monkeypatch):
        """Sweep is a no-op when LUCOS_CONTACTS_ORIGIN is not configured."""
        monkeypatch.delenv("LUCOS_CONTACTS_ORIGIN", raising=False)
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")

        _make_person(db_session, contact_id="1")

        with patch("httpx.get") as mock_get:
            sweep_contact_display_names()

        mock_get.assert_not_called()

    def test_continues_after_individual_fetch_failure(self, db_session, monkeypatch):
        """A 404 for one contact should not stop the sweep for others."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")

        person1 = _make_person(db_session, contact_id="1", display_name="Person One")
        person2 = _make_person(db_session, contact_id="2", display_name="Person Two")

        def side_effect(url, **kwargs):
            if "1" in url:
                raise httpx.HTTPStatusError(
                    "404", request=MagicMock(), response=MagicMock(status_code=404)
                )
            mock_response = MagicMock()
            mock_response.raise_for_status.return_value = None
            mock_response.json.return_value = {"name": "Updated Two"}
            return mock_response

        with patch("httpx.get", side_effect=side_effect):
            sweep_contact_display_names()

        db_session.refresh(person1)
        db_session.refresh(person2)
        assert person1.display_name == "Person One"  # unchanged — fetch failed
        assert person2.display_name == "Updated Two"


class TestSweepFollowsContactRedirects:

    @pytest.fixture(autouse=True)
    def contacts_server(self, monkeypatch):
        """Contact 7 has been merged into 99; goes through a real httpx client so the redirect is followed."""
        monkeypatch.setenv("LUCOS_CONTACTS_ORIGIN", "https://contacts.l42.eu")
        monkeypatch.setenv("KEY_LUCOS_CONTACTS", "testkey")
        self.requests = []

        def handler(request):
            self.requests.append((request.url.path, request.headers.get("Authorization")))
            if request.url.path == "/people/7":
                return httpx.Response(302, headers={"Location": "/people/99"})
            return httpx.Response(200, json={"id": 99, "name": "Canonical Name"})

        def get(url, follow_redirects=False, **kwargs):
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                return client.get(url, follow_redirects=follow_redirects, **kwargs)

        with patch("httpx.get", side_effect=get):
            yield

    def test_updates_contact_id_and_display_name(self, db_session):
        person = _make_person(db_session, contact_id="7", display_name="Old Name")

        assert sweep_contact_display_names() is True

        db_session.refresh(person)
        assert person.contact_id == "99"
        assert person.display_name == "Canonical Name"
        assert self.requests == [("/people/7", "Bearer testkey"), ("/people/99", "Bearer testkey")]

    def test_updates_contact_id_when_name_is_unchanged(self, db_session):
        person = _make_person(db_session, contact_id="7", display_name="Canonical Name")

        sweep_contact_display_names()

        db_session.refresh(person)
        assert person.contact_id == "99"

    def test_leaves_contact_id_alone_if_another_person_has_the_canonical_one(self, db_session, caplog):
        canonical = _make_person(db_session, contact_id="99", display_name="Canonical Name")
        stale = _make_person(db_session, contact_id="7", display_name="Old Name")

        assert sweep_contact_display_names() is True

        db_session.refresh(stale)
        db_session.refresh(canonical)
        assert stale.contact_id == "7"
        assert stale.display_name == "Canonical Name"
        assert canonical.contact_id == "99"
        assert "already linked" in caplog.text

    def test_commits_healed_contact_id_before_the_next_fetch(self, db_session):
        _make_person(db_session, contact_id="7", display_name="Old Name")
        _make_person(db_session, contact_id="42", display_name="Other")

        def record_commit(session):
            self.requests.append("commit")

        event.listen(Session, "after_commit", record_commit)
        try:
            sweep_contact_display_names()
        finally:
            event.remove(Session, "after_commit", record_commit)

        events = [e if e == "commit" else e[0] for e in self.requests]
        assert events[:4] == ["/people/7", "/people/99", "commit", "/people/42"]
