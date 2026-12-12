"""Stage 5 — publish transition for leadership.

Publishing a campaign: applies staged (incoming) leader AND vice, snapshots
per-year leadership history, sends role-specific congratulations, and (bug fix)
the outcome emails actually dispatch (they used member.name / an unimported
EventType before).
"""
import json

import pytest

from models import (Department, DepartmentSelection, DepartmentLeadership,
                    MemberDepartment)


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


def test_publish_applies_vice_snapshots_history_and_congratulates(
        db, client, make_member, settings_value, monkeypatch):
    import notifications.dispatcher as dispatcher
    events = []
    monkeypatch.setattr(dispatcher, "dispatch_event",
                        lambda db, event_type, data, recipients=None: events.append(
                            {"type": event_type, "data": data}))

    settings_value("selectionYear", "2030")           # outgoing live year
    settings_value("selectionCampaignYear", "2031")   # campaign year
    settings_value("selectionCampaignOpen", "true")

    dept = Department(name="Publish Leadership Dept")
    db.add(dept)
    db.commit()
    db.refresh(dept)
    leader = make_member(full_name="Incoming Leader 5")
    vice = make_member(full_name="Incoming Vice 5")
    joiner = make_member(full_name="Joiner Five")
    dept.pending_hod_member_id = leader.id
    dept.pending_vice_member_id = vice.id
    db.add(DepartmentSelection(year=2031, member_id=joiner.id, department_id=dept.id,
                               status="approved", source="member"))
    db.commit()

    try:
        # Two-person publish: one admin requests, a DIFFERENT admin approves.
        _login_admin(client, db, settings_value, make_member, "Requester Admin")
        req = client.post("/api/admin/selection/publish/request")
        assert req.status_code == 200, req.text
        _login_admin(client, db, settings_value, make_member, "Approver Admin")
        r = client.post("/api/admin/selection/publish/approve")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["year"] == 2031
        # side-effects (emails/sync) run in a background task the TestClient
        # executes before returning, so the captured events below are populated.

        # Staged leader + vice applied; staging cleared.
        db.refresh(dept)
        assert dept.hod_member_id == leader.id
        assert dept.vice_member_id == vice.id
        assert dept.pending_hod_member_id is None
        assert dept.pending_vice_member_id is None

        # Published year's leadership recorded as history.
        hist = db.query(DepartmentLeadership).filter(
            DepartmentLeadership.department_id == dept.id,
            DepartmentLeadership.year == 2031).first()
        assert hist is not None
        assert hist.leader_member_id == leader.id
        assert hist.vice_member_id == vice.id

        from notifications.events import EventType
        congrats = [e for e in events if e["type"] == EventType.LEADER_APPOINTED]
        roles = {(e["data"]["member_id"], e["data"]["role"]) for e in congrats}
        assert (leader.id, "leader") in roles
        assert (vice.id, "vice") in roles
        # idempotency key present so a re-publish can't double-send.
        assert all(e["data"].get("idem_scope") for e in congrats)

        # Outcome email now dispatches (was failing on member.name + missing EventType).
        finalized = [e for e in events if e["type"] == EventType.SELECTION_FINALIZED]
        assert any(e["data"]["member_name"] == "Joiner Five" for e in finalized)
    finally:
        db.query(DepartmentLeadership).filter(
            DepartmentLeadership.department_id == dept.id).delete()
        db.query(DepartmentSelection).filter(
            DepartmentSelection.department_id == dept.id).delete()
        db.query(MemberDepartment).filter(
            MemberDepartment.department_id == dept.id).delete()
        obj = db.query(Department).filter(Department.id == dept.id).first()
        if obj:
            db.delete(obj)
        db.commit()
        client.cookies.clear()
