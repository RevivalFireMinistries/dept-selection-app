"""Self-registration vs the central rfm-database.

When the central create fails because the person already exists there (an admin
had added them), the portal should LINK the local row to that existing central
member instead of emailing admins an 'action required' notice. A genuine
failure (no match) still alerts.
"""
from types import SimpleNamespace

import pytest

from models import Member


def _ok(data):
    return SimpleNamespace(ok=True, data=data, error=None, disabled=False, status=200)


def _fail(err):
    return SimpleNamespace(ok=False, data=None, error=err, disabled=False, status=409)


def _patch_central(monkeypatch, *, create_result, match_result):
    import routers.api as api
    monkeypatch.setattr(api._rfm, "is_enabled", lambda db=None: True)
    monkeypatch.setattr(api._rfm, "is_configured", lambda db=None: True)
    monkeypatch.setattr(api._rfm, "list_assemblies",
                        lambda db=None: _ok([{"id": "ASM-1", "name": "Test Assembly"}]))
    monkeypatch.setattr(api._rfm, "to_sa_canonical_mobile", lambda raw: "+27751714999")
    monkeypatch.setattr(api._rfm, "create_member", lambda payload, db=None: create_result)
    monkeypatch.setattr(api._rfm, "match_local_member", lambda probe, db=None: match_result)
    alerted = []
    monkeypatch.setattr(api, "_notify_admin_central_sync_failed",
                        lambda member, error, db: alerted.append(member.id))
    return alerted


def test_duplicate_links_to_existing_and_does_not_alert(client, db, monkeypatch):
    alerted = _patch_central(
        monkeypatch,
        create_result=_fail("A member named Kailee Nyakamha (+27751714999) already exists in this assembly."),
        match_result={"status": "matched", "external_id": "EXT-123", "assembly_id": "ASM-1"},
    )
    phone = "0751714999"
    r = client.post("/api/auth/register", json={
        "full_name": "Kailee Nyakamha", "phone": phone, "email": "kailee@example.com",
        "password": "secret123", "assembly_id": "ASM-1",
    })
    assert r.status_code == 200, r.text
    assert r.json()["central_synced"] is True

    m = db.query(Member).filter(Member.phone == phone).first()
    try:
        assert m is not None
        assert m.external_member_id == "EXT-123"
        assert m.external_match_status == "matched"
        assert alerted == []  # linked, so no admin "action required" email
    finally:
        if m:
            db.delete(m)
            db.commit()


def test_real_failure_with_no_match_still_alerts(client, db, monkeypatch):
    alerted = _patch_central(
        monkeypatch,
        create_result=_fail("central unreachable"),
        match_result={"status": "unmatched"},
    )
    phone = "0760000000"
    r = client.post("/api/auth/register", json={
        "full_name": "No Match", "phone": phone, "email": "nomatch@example.com",
        "password": "secret123", "assembly_id": "ASM-1",
    })
    assert r.status_code == 200, r.text
    assert r.json()["central_synced"] is False

    m = db.query(Member).filter(Member.phone == phone).first()
    try:
        assert m is not None
        assert m.external_member_id is None
        assert alerted == [m.id]  # genuine failure → admin is told
    finally:
        if m:
            db.delete(m)
            db.commit()


def test_ambiguous_match_does_not_link(client, db, monkeypatch):
    # Phone matches but names disagree → we must NOT auto-link; alert instead.
    alerted = _patch_central(
        monkeypatch,
        create_result=_fail("already exists"),
        match_result={"status": "ambiguous", "candidates": [{"id": "X"}]},
    )
    phone = "0761111111"
    r = client.post("/api/auth/register", json={
        "full_name": "Someone Else", "phone": phone, "email": "else@example.com",
        "password": "secret123", "assembly_id": "ASM-1",
    })
    assert r.status_code == 200, r.text
    m = db.query(Member).filter(Member.phone == phone).first()
    try:
        assert m.external_member_id is None
        assert alerted == [m.id]
    finally:
        if m:
            db.delete(m)
            db.commit()
