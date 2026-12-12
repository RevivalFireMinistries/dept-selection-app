"""Once a campaign year is published (it IS the live year and the cycle is
closed), the campaign is locked: the state reports phase 'published' and a new
publish request is refused. The UI uses the same phase to hide the setup +
publish controls."""
import json

import pytest

from models import Department, DepartmentSelection


@pytest.fixture
def admin_login(db, client, make_member, settings_value):
    admin = make_member(full_name="Pub Admin", password="pw")
    admin.leadership_roles = json.dumps(["admin"])
    db.commit()
    settings_value("adminPassword", "admin123")
    r = client.post("/admin/login",
                    data={"phone": admin.phone, "password": "admin123"},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    yield admin
    client.cookies.clear()


@pytest.fixture
def published_year(db, make_member, settings_value):
    # Live year == campaign year, cycle closed → published.
    settings_value("selectionYear", "2050")
    settings_value("selectionCampaignYear", "2050")
    settings_value("selectionCampaignOpen", "false")
    settings_value("selectionReviewStarted", "false")
    m = make_member(full_name="Pub Member", phone="0820000081")
    d = Department(name="Pub Dept")
    db.add(d)
    db.commit()
    db.refresh(d)
    db.add(DepartmentSelection(year=2050, member_id=m.id, department_id=d.id,
                               status="approved", source="member"))
    db.commit()
    yield d
    db.query(DepartmentSelection).filter(DepartmentSelection.department_id == d.id).delete()
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
    db.commit()


def test_state_reports_published_phase(client, published_year, admin_login):
    s = client.get("/api/admin/selection/state").json()
    assert s["phase"] == "published"
    assert s["campaign_year"] == 2050
    assert s["live_year"] == 2050


def test_publish_request_refused_when_already_published(client, published_year, admin_login):
    r = client.post("/api/admin/selection/publish/request")
    assert r.status_code == 400, r.text
    assert "already published" in r.json()["detail"].lower()


def test_review_phase_still_allows_request(db, client, make_member, settings_value, admin_login):
    # Campaign year != live year, in review → NOT published, request allowed.
    settings_value("selectionYear", "2050")
    settings_value("selectionCampaignYear", "2051")
    settings_value("selectionCampaignOpen", "false")
    settings_value("selectionReviewStarted", "true")
    m = make_member(full_name="Review Member", phone="0820000082")
    d = Department(name="Review Phase Dept")
    db.add(d)
    db.commit()
    db.refresh(d)
    db.add(DepartmentSelection(year=2051, member_id=m.id, department_id=d.id,
                               status="approved", source="member"))
    db.commit()
    try:
        s = client.get("/api/admin/selection/state").json()
        assert s["phase"] == "review"
        r = client.post("/api/admin/selection/publish/request")
        assert r.status_code == 200, r.text
        assert r.json()["year"] == 2051
        client.post("/api/admin/selection/publish/cancel")
    finally:
        db.query(DepartmentSelection).filter(DepartmentSelection.department_id == d.id).delete()
        obj = db.query(Department).filter(Department.id == d.id).first()
        if obj:
            db.delete(obj)
        db.commit()
