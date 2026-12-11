"""Stage 6 — membership-change notifications + authz hardening.

Adding/removing a department member notifies the member, the department's
leader + vice, and all admins. The roster endpoints now require admin.
"""
import json

import pytest

from models import Department, MemberDepartment


@pytest.fixture
def admin_login(db, client, make_member, settings_value):
    admin = make_member(full_name="Admin Person", email="admin@example.com", password="pw")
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
def led_department(db, make_member):
    leader = make_member(full_name="Dept Leader", email="leader@example.com")
    vice = make_member(full_name="Dept Vice", email="vice@example.com")
    d = Department(name="Notify Dept", hod_member_id=leader.id, vice_member_id=vice.id)
    db.add(d)
    db.commit()
    db.refresh(d)
    yield d, leader, vice
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
        db.commit()


@pytest.fixture
def capture(monkeypatch):
    import notifications.dispatcher as dispatcher
    events = []
    monkeypatch.setattr(dispatcher, "dispatch_event",
                        lambda db, event_type, data, recipients=None: events.append(
                            {"type": event_type, "data": data, "recipients": recipients or []}))
    return events


def _membership_events(events):
    from notifications.events import EventType
    return [e for e in events if e["type"] == EventType.MEMBERSHIP_CHANGED]


def test_adding_a_member_notifies_member_leader_vice_admins(db, client, led_department, make_member, admin_login, capture):
    dept, leader, vice = led_department
    target = make_member(full_name="New Member", email="new@example.com")

    r = client.post(f"/api/admin/departments/{dept.id}/members", json={"member_id": target.id})
    assert r.status_code == 200, r.text

    evs = _membership_events(capture)
    self_ev = next((e for e in evs if e["data"].get("is_self")), None)
    staff_ev = next((e for e in evs if not e["data"].get("is_self")), None)
    assert self_ev is not None and staff_ev is not None
    assert self_ev["data"]["action"] == "added"
    assert any(r_["id"] == target.id for r_ in self_ev["recipients"])

    staff_ids = {r_["id"] for r_ in staff_ev["recipients"]}
    assert leader.id in staff_ids
    assert vice.id in staff_ids
    assert admin_login.id in staff_ids     # all admins
    assert target.id not in staff_ids      # the member isn't double-notified here

    db.query(MemberDepartment).filter(MemberDepartment.department_id == dept.id).delete()
    db.commit()


def test_removing_a_member_notifies(db, client, led_department, make_member, admin_login, capture):
    dept, leader, vice = led_department
    target = make_member(full_name="Leaving Member", email="leave@example.com")
    db.add(MemberDepartment(member_id=target.id, department_id=dept.id,
                            source="admin", status="approved"))
    db.commit()
    capture.clear()

    r = client.delete(f"/api/admin/departments/{dept.id}/members/{target.id}")
    assert r.status_code == 200, r.text
    evs = _membership_events(capture)
    assert any(e["data"]["action"] == "removed" and e["data"].get("is_self") for e in evs)
    assert any(not e["data"].get("is_self") for e in evs)


def test_readding_active_member_does_not_renotify(db, client, led_department, make_member, admin_login, capture):
    dept, leader, vice = led_department
    target = make_member(full_name="Already In", email="already@example.com")
    db.add(MemberDepartment(member_id=target.id, department_id=dept.id,
                            source="admin", status="approved"))
    db.commit()
    capture.clear()

    r = client.post(f"/api/admin/departments/{dept.id}/members", json={"member_id": target.id})
    assert r.status_code == 200, r.text
    assert _membership_events(capture) == []   # no state change → no notification

    db.query(MemberDepartment).filter(MemberDepartment.department_id == dept.id).delete()
    db.commit()


def test_roster_endpoints_require_admin(db, client, led_department, make_member):
    dept, leader, vice = led_department
    target = make_member(full_name="Unauthorized Add")
    client.cookies.clear()
    add = client.post(f"/api/admin/departments/{dept.id}/members", json={"member_id": target.id})
    assert add.status_code in (401, 403)
    rem = client.delete(f"/api/admin/departments/{dept.id}/members/{target.id}")
    assert rem.status_code in (401, 403)
