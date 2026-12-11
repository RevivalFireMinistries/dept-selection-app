"""Stage 1 — department Vice-Leader: schema + staged (incoming) assignment.

The vice mirrors the HOD: a live vice_member_id and a staged
pending_vice_member_id applied at publish. A distinct role from the leader,
and a person can't be staged as both leader and vice of the same department.
"""
import json

import pytest

from models import Department, DepartmentLeadership, Member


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


@pytest.fixture
def department(db):
    d = Department(name="Worship Vice Test")
    db.add(d)
    db.commit()
    db.refresh(d)
    yield d
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
        db.commit()


def _find(groups, dept_id):
    for d in groups.get("uncategorized", []):
        if d["id"] == dept_id:
            return d
    for c in groups.get("categories", []):
        for d in c.get("departments", []):
            if d["id"] == dept_id:
                return d
    return None


def test_departments_api_carries_vice_fields(client, department):
    d = _find(client.get("/api/departments?include_inactive=true").json(), department.id)
    assert d is not None
    assert d["vice"] is None
    assert d["pendingVice"] is None


def test_admin_can_stage_and_clear_incoming_vice(db, client, department, make_member, admin_login):
    vice = make_member(full_name="Vera Vice")
    r = client.post(f"/api/admin/departments/{department.id}/set-pending-vice",
                    json={"member_id": vice.id})
    assert r.status_code == 200, r.text
    db.refresh(department)
    assert department.pending_vice_member_id == vice.id

    d = _find(client.get("/api/departments?include_inactive=true").json(), department.id)
    assert d["pendingVice"]["id"] == vice.id

    r = client.delete(f"/api/admin/departments/{department.id}/pending-vice")
    assert r.status_code == 200, r.text
    db.refresh(department)
    assert department.pending_vice_member_id is None


def test_same_person_cannot_be_incoming_leader_and_vice(db, client, department, make_member, admin_login):
    person = make_member(full_name="Clash Person")
    assert client.post(f"/api/admin/departments/{department.id}/set-pending-hod",
                       json={"member_id": person.id}).status_code == 200
    # Staging the same person as vice is refused.
    r = client.post(f"/api/admin/departments/{department.id}/set-pending-vice",
                    json={"member_id": person.id})
    assert r.status_code == 400

    # And the other direction: stage a vice, then try them as leader.
    other = make_member(full_name="Other Person")
    assert client.post(f"/api/admin/departments/{department.id}/set-pending-vice",
                       json={"member_id": other.id}).status_code == 200
    r2 = client.post(f"/api/admin/departments/{department.id}/set-pending-hod",
                     json={"member_id": other.id})
    assert r2.status_code == 400


def test_setting_vice_requires_authentication(client, department, make_member):
    vice = make_member(full_name="No Auth Vice")
    client.cookies.clear()
    r = client.post(f"/api/admin/departments/{department.id}/set-pending-vice",
                    json={"member_id": vice.id})
    assert r.status_code in (401, 403)


def test_department_leadership_history_table_usable(db, department, make_member):
    # The year-stamped history store exists and accepts a row.
    leader = make_member(full_name="Hist Leader")
    vice = make_member(full_name="Hist Vice")
    row = DepartmentLeadership(year=2026, department_id=department.id,
                               leader_member_id=leader.id, vice_member_id=vice.id)
    db.add(row)
    db.commit()
    db.refresh(row)
    assert row.id is not None
    got = db.query(DepartmentLeadership).filter(
        DepartmentLeadership.department_id == department.id,
        DepartmentLeadership.year == 2026).first()
    assert got.leader_member_id == leader.id
    assert got.vice_member_id == vice.id
    db.delete(got)
    db.commit()
