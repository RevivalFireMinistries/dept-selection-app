"""Welcome email when a member is linked to the central directory.

When an admin links a previously-unlinked local member to rfm-database, the
member should get a welcome email telling them they can sign in now. The
wording adapts to whether they already have a password.
"""
import json

import pytest

from models import Member


@pytest.fixture
def admin_login(db, client, make_member, settings_value):
    admin = make_member(full_name="Admin Person", password="pw")
    admin.leadership_roles = json.dumps(["admin"])
    db.commit()
    settings_value("adminPassword", "admin123")
    r = client.post("/admin/login",
                    data={"phone": admin.phone, "password": "admin123"},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    yield admin
    client.cookies.clear()


def test_confirm_welcomes_a_newly_linked_member(client, db, make_member, admin_login, monkeypatch):
    import routers.api as api
    called = []
    monkeypatch.setattr(api, "_send_member_linked_welcome", lambda m, db: called.append(m.id))

    m = make_member(full_name="Fresh Link")  # unlinked
    r = client.post("/api/admin/rfm-sync/confirm",
                    json={"member_id": m.id, "external_member_id": "EXT-NEW-1"})
    assert r.status_code == 200, r.text
    assert called == [m.id]


def test_confirm_does_not_rewelcome_already_linked(client, db, make_member, admin_login, monkeypatch):
    import routers.api as api
    called = []
    monkeypatch.setattr(api, "_send_member_linked_welcome", lambda m, db: called.append(m.id))

    m = make_member(full_name="Already Linked")
    m.external_member_id = "EXT-OLD"
    db.commit()
    r = client.post("/api/admin/rfm-sync/confirm",
                    json={"member_id": m.id, "external_member_id": "EXT-OLD-2"})
    assert r.status_code == 200, r.text
    assert called == []  # already linked before → no re-welcome


def test_welcome_email_adapts_to_whether_a_password_is_set(db, make_member, monkeypatch):
    import routers.api as api
    sent = []

    class FakeChannel:
        def is_configured(self):
            return True

        def send(self, **kw):
            sent.append(kw)
            return (True, None)

    monkeypatch.setattr("notifications.channels.rfm_notify.RfmNotifyChannel", FakeChannel)

    with_pw = make_member(full_name="Has Password", password="secret123")
    with_pw.external_member_id = "EXT-A"
    db.commit()
    api._send_member_linked_welcome(with_pw, db)
    assert sent, "a configured channel should receive the welcome"
    assert "password" in sent[0]["body"].lower()
    assert "sign in now" in sent[0]["subject"].lower()

    sent.clear()
    no_pw = make_member(full_name="No Password")  # password_hash is None
    no_pw.external_member_id = "EXT-B"
    db.commit()
    api._send_member_linked_welcome(no_pw, db)
    assert sent
    assert "forgot password" in sent[0]["body"].lower()


def test_welcome_is_a_no_op_without_email(db, make_member, monkeypatch):
    import routers.api as api
    sent = []

    class FakeChannel:
        def is_configured(self):
            return True

        def send(self, **kw):
            sent.append(kw)
            return (True, None)

    monkeypatch.setattr("notifications.channels.rfm_notify.RfmNotifyChannel", FakeChannel)
    m = make_member(full_name="No Email", email="")
    m.external_member_id = "EXT-C"
    db.commit()
    api._send_member_linked_welcome(m, db)
    assert sent == []
