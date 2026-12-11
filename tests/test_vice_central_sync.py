"""Stage 4 — leadership (leader + vice) syncs to rfm-database (source of truth).

Setting/removing a leader or vice pushes leader_id/vice_id up to central;
an unlinked member is reported rather than clobbering central; and
refresh-linked reconciles leader/vice DOWN from central.
"""
import json
import uuid
from types import SimpleNamespace

import pytest

from models import Department, Member


def _ok(data=None):
    return SimpleNamespace(ok=True, data=data, error=None, disabled=False, status=200)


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
def central_on(monkeypatch):
    """Enable the central client and capture update_department calls."""
    import routers.api as api
    calls = []
    monkeypatch.setattr(api._rfm, "is_enabled", lambda db=None: True)
    monkeypatch.setattr(api._rfm, "is_configured", lambda db=None: True)

    def fake_update_department(dept_ext_id, fields, db=None):
        calls.append({"dept": dept_ext_id, "fields": fields})
        return _ok({"id": dept_ext_id, **fields})

    monkeypatch.setattr(api._rfm, "update_department", fake_update_department)
    return calls


@pytest.fixture
def linked_department(db):
    d = Department(name="Central Sync Dept", external_department_id="DEPT-EXT-1")
    db.add(d)
    db.commit()
    db.refresh(d)
    yield d
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
        db.commit()


def test_set_hod_pushes_leader_id_to_central(db, client, linked_department, make_member, central_on, admin_login):
    leader = make_member(full_name="Linked Leader")
    leader.external_member_id = "MEM-EXT-LEADER"
    db.commit()
    r = client.post(f"/api/admin/departments/{linked_department.id}/set-hod",
                    json={"member_id": leader.id})
    assert r.status_code == 200, r.text
    assert any(c["dept"] == "DEPT-EXT-1" and c["fields"].get("leader_id") == "MEM-EXT-LEADER"
               for c in central_on)


def test_set_vice_pushes_vice_id_to_central(db, client, linked_department, make_member, central_on, admin_login):
    vice = make_member(full_name="Linked Vice")
    vice.external_member_id = "MEM-EXT-VICE"
    db.commit()
    r = client.post(f"/api/admin/departments/{linked_department.id}/set-vice",
                    json={"member_id": vice.id})
    assert r.status_code == 200, r.text
    assert any(c["fields"].get("vice_id") == "MEM-EXT-VICE" for c in central_on)
    body = r.json()
    assert body["central_sync"]["ok"] is True
    assert body["central_sync"]["unlinked"] == []


def test_unlinked_member_is_reported_not_pushed(db, client, linked_department, make_member, central_on, admin_login):
    leader = make_member(full_name="Unlinked Leader")  # no external_member_id
    db.commit()
    r = client.post(f"/api/admin/departments/{linked_department.id}/set-hod",
                    json={"member_id": leader.id})
    assert r.status_code == 200, r.text
    sync = r.json()["central_sync"]
    assert any(u["role"] == "leader" for u in sync["unlinked"])
    # leader_id must NOT have been pushed (we don't clobber central with a guess).
    assert all("leader_id" not in c["fields"] for c in central_on)


def test_remove_vice_clears_it_centrally(db, client, linked_department, make_member, central_on, admin_login):
    vice = make_member(full_name="Vice To Remove")
    vice.external_member_id = "MEM-EXT-RMV"
    db.commit()
    linked_department.vice_member_id = vice.id
    db.commit()
    r = client.delete(f"/api/admin/departments/{linked_department.id}/remove-vice")
    assert r.status_code == 200, r.text
    # last push should set vice_id to None
    assert any(c["fields"].get("vice_id", "x") is None for c in central_on)


def test_refresh_linked_reconciles_leadership_down(db, client, linked_department, make_member, monkeypatch, admin_login):
    import routers.api as api
    leader = make_member(full_name="Central Leader Down")
    leader.external_member_id = "MEM-EXT-DOWN"
    db.commit()
    assert linked_department.hod_member_id is None

    monkeypatch.setattr(api._rfm, "is_enabled", lambda db=None: True)
    monkeypatch.setattr(api._rfm, "is_configured", lambda db=None: True)
    monkeypatch.setattr(api._rfm, "get_member", lambda mid, db=None: _ok({}))
    monkeypatch.setattr(api._rfm, "list_departments",
                        lambda include_inactive=False, assembly_id=None, db=None: _ok([
                            {"id": "DEPT-EXT-1", "leader_id": "MEM-EXT-DOWN", "vice_id": None}
                        ]))

    r = client.post("/api/admin/rfm-sync/refresh-linked", json={})
    assert r.status_code == 200, r.text
    db.refresh(linked_department)
    assert linked_department.hod_member_id == leader.id
    assert r.json()["summary"]["departments"]["updated"] >= 1
