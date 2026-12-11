"""Two-person publish: one admin requests, a DIFFERENT admin approves."""
import json

import pytest

from models import Department, DepartmentSelection, Settings


def _login_admin(client, db, settings_value, make_member, name):
    admin = make_member(full_name=name, password="pw")
    admin.leadership_roles = json.dumps(["admin"])
    db.commit()
    settings_value("adminPassword", "admin123")
    r = client.post("/admin/login",
                    data={"phone": admin.phone, "password": "admin123"},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return admin


def _clear_request(db):
    for k in ("publishRequestedBy", "publishRequestedByName",
              "publishRequestedAt", "publishRequestYear"):
        row = db.query(Settings).filter(Settings.key == k).first()
        if row:
            row.value = ""
    db.commit()


@pytest.fixture
def campaign_with_approved(db, make_member, settings_value):
    settings_value("selectionYear", "2040")
    settings_value("selectionCampaignYear", "2041")
    settings_value("selectionCampaignOpen", "true")
    d = Department(name="Dual Control Dept")
    db.add(d)
    db.commit()
    db.refresh(d)
    m = make_member(full_name="DC Joiner")
    db.add(DepartmentSelection(year=2041, member_id=m.id, department_id=d.id,
                               status="approved", source="member"))
    db.commit()
    yield d
    db.query(DepartmentSelection).filter(DepartmentSelection.department_id == d.id).delete()
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
    _clear_request(db)


def test_requester_cannot_approve_their_own_request(client, db, campaign_with_approved,
                                                    make_member, settings_value):
    _login_admin(client, db, settings_value, make_member, "Solo Admin")
    assert client.post("/api/admin/selection/publish/request").status_code == 200
    # Same admin tries to approve — refused (two-person rule).
    r = client.post("/api/admin/selection/publish/approve")
    assert r.status_code == 403
    client.post("/api/admin/selection/publish/cancel")
    client.cookies.clear()


def test_a_second_admin_can_approve(client, db, campaign_with_approved, make_member, settings_value):
    _login_admin(client, db, settings_value, make_member, "First Admin")
    assert client.post("/api/admin/selection/publish/request").status_code == 200
    _login_admin(client, db, settings_value, make_member, "Second Admin")
    r = client.post("/api/admin/selection/publish/approve")
    assert r.status_code == 200, r.text
    assert r.json()["year"] == 2041
    client.cookies.clear()


def test_approve_without_a_request_is_rejected(client, db, make_member, settings_value):
    _login_admin(client, db, settings_value, make_member, "Lonely Admin")
    _clear_request(db)
    r = client.post("/api/admin/selection/publish/approve")
    assert r.status_code == 400
    client.cookies.clear()


def test_request_requires_approved_selections(client, db, make_member, settings_value):
    settings_value("selectionCampaignYear", "2042")  # no approved rows for 2042
    settings_value("selectionCampaignOpen", "true")
    _login_admin(client, db, settings_value, make_member, "NoApproved Admin")
    r = client.post("/api/admin/selection/publish/request")
    assert r.status_code == 400
    client.cookies.clear()


def test_state_exposes_request_and_cancel_clears_it(client, db, campaign_with_approved,
                                                    make_member, settings_value):
    _login_admin(client, db, settings_value, make_member, "Req Admin")
    assert client.post("/api/admin/selection/publish/request").status_code == 200
    st = client.get("/api/admin/selection/state").json()
    assert st["publish_request"] and st["publish_request"]["year"] == 2041
    assert client.post("/api/admin/selection/publish/cancel").status_code == 200
    assert client.get("/api/admin/selection/state").json()["publish_request"] is None
    client.cookies.clear()
