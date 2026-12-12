"""Recovery resend of leadership + outcome emails.

The resend must (a) reuse the exact idempotency keys the publish path used, so
the notification service skips anyone already emailed, and (b) stop at the
provider's daily cap and resume on the next pass until everything is sent.
"""
import json

import pytest

from models import Department, DepartmentSelection, NotificationConfig
from notifications.channels.rfm_notify import RfmNotifyChannel
from notifications.dispatcher import (build_idempotency_key, is_rate_limit_error,
                                      resend_email)
from notifications.events import EventType
from routers.api import _leadership_email_jobs, _resend_leadership_emails


class FakeNotify:
    """Models rfm-notify: a key seen before replays for free (no quota); new
    keys consume the day's budget until the cap, then rate-limit."""
    def __init__(self, cap):
        self.cap = cap
        self.seen = set()
        self.new_today = 0
        self.calls = []

    def new_day(self):
        self.new_today = 0

    def send(self, recipient, subject, body, **kw):
        key = kw.get("idempotency_key")
        self.calls.append(key)
        if key in self.seen:
            return True, None                      # already-sent replay
        if self.new_today >= self.cap:
            return False, "HTTP 429: rate limit exceeded (daily quota)"
        self.seen.add(key)
        self.new_today += 1
        return True, None


@pytest.fixture
def published_dept(db, make_member, settings_value):
    settings_value("selectionYear", "2033")
    leader = make_member(full_name="Resend Leader", phone="0820000061")
    vice = make_member(full_name="Resend Vice", phone="0820000062")
    m1 = make_member(full_name="Resend Approved", phone="0820000063")
    m2 = make_member(full_name="Resend Rejected", phone="0820000064")
    d = Department(name="Resend Dept", hod_member_id=leader.id, vice_member_id=vice.id)
    db.add(d)
    db.commit()
    db.refresh(d)
    db.add(DepartmentSelection(year=2033, member_id=m1.id, department_id=d.id,
                               status="approved", source="member"))
    db.add(DepartmentSelection(year=2033, member_id=m2.id, department_id=d.id,
                               status="rejected", source="member", admin_note="full"))
    db.commit()
    yield d, leader, vice, m1, m2
    db.query(DepartmentSelection).filter(DepartmentSelection.department_id == d.id).delete()
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
    db.commit()


def test_rate_limit_detector():
    assert is_rate_limit_error("HTTP 429: too many requests")
    assert is_rate_limit_error("You have reached your daily quota")
    assert is_rate_limit_error("rate limit exceeded")
    assert not is_rate_limit_error("recipient has no email")
    assert not is_rate_limit_error(None)


def test_jobs_use_the_publish_idempotency_keys(db, published_dept):
    d, leader, vice, m1, m2 = published_dept
    jobs = _leadership_email_jobs(db, 2033)

    keys = {build_idempotency_key(j["event_type"], j["recipient"], j["data"]["idem_scope"])
            for j in jobs}
    # Exactly the keys the publish side-effects produced for 2033.
    assert f"portal:selection_finalized:{m1.id}:finalized:2033" in keys
    assert f"portal:selection_finalized:{m2.id}:finalized:2033" in keys
    assert f"portal:leader_appointed:{leader.id}:leader-appointed:2033:{d.id}:{leader.id}:leader" in keys
    assert f"portal:leader_appointed:{vice.id}:leader-appointed:2033:{d.id}:{vice.id}:vice" in keys


def test_resend_stops_at_cap_then_finishes_next_day(db, published_dept, monkeypatch):
    fake = FakeNotify(cap=2)
    monkeypatch.setattr(RfmNotifyChannel, "is_configured", lambda self: True)
    monkeypatch.setattr(RfmNotifyChannel, "send",
                        lambda self, r, s, b, **kw: fake.send(r, s, b, **kw))

    total = len(_leadership_email_jobs(db, 2033))
    assert total == 4

    # Day 1: cap of 2 → two go out, the third trips the daily limit.
    day1 = _resend_leadership_emails(db, 2033)
    assert day1["ok"] == 2
    assert day1["rate_limited"] == 1
    assert day1["done"] is False
    assert len(fake.seen) == 2

    # Day 2: fresh budget. The two already-sent replay for free, the rest send.
    fake.new_day()
    day2 = _resend_leadership_emails(db, 2033)
    assert day2["rate_limited"] == 0
    assert day2["done"] is True
    assert len(fake.seen) == total          # every recipient sent exactly once
    # No idempotency key was ever consumed as a NEW send twice.
    assert len(fake.seen) == len(set(fake.seen))


def test_resend_respects_per_event_toggle(db, published_dept, monkeypatch):
    fake = FakeNotify(cap=100)
    monkeypatch.setattr(RfmNotifyChannel, "is_configured", lambda self: True)
    monkeypatch.setattr(RfmNotifyChannel, "send",
                        lambda self, r, s, b, **kw: fake.send(r, s, b, **kw))
    db.add(NotificationConfig(event_type="selection_finalized", email_enabled=0))
    db.commit()
    try:
        jobs = _leadership_email_jobs(db, 2033)
        outcome = next(j for j in jobs if j["event_type"] == EventType.SELECTION_FINALIZED)
        ok, err = resend_email(db, outcome["event_type"], outcome["data"], outcome["recipient"])
        assert ok is False
        assert "disabled" in (err or "")
        assert not fake.calls  # never reached the channel
    finally:
        db.query(NotificationConfig).filter(
            NotificationConfig.event_type == "selection_finalized").delete()
        db.commit()


def test_resend_endpoint(db, client, published_dept, make_member, settings_value, monkeypatch):
    fake = FakeNotify(cap=100)
    monkeypatch.setattr(RfmNotifyChannel, "is_configured", lambda self: True)
    monkeypatch.setattr(RfmNotifyChannel, "send",
                        lambda self, r, s, b, **kw: fake.send(r, s, b, **kw))

    admin = make_member(full_name="Resend Admin", password="pw", phone="0820000069")
    admin.leadership_roles = json.dumps(["admin"])
    db.commit()
    settings_value("adminPassword", "admin123")
    r = client.post("/admin/login", data={"phone": admin.phone, "password": "admin123"},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    try:
        resp = client.post("/api/admin/leadership/resend")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["year"] == 2033
        assert body["ok"] == 4
        assert body["pending"] is False
        status = client.get("/api/admin/leadership/resend/status").json()
        assert status["pending"] is False
    finally:
        client.cookies.clear()
