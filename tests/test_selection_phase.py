"""The 'in review / approval' campaign phase.

Between open-for-selection and published, admins can lock the cycle: members
can no longer select, but results are not yet published.
"""
import json

import pytest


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


def test_start_approval_locks_selections_without_publishing(db, client, admin_login, settings_value):
    settings_value("selectionCampaignYear", "2031")
    settings_value("selectionCampaignOpen", "true")

    r = client.post("/api/admin/selection/start-approval")
    assert r.status_code == 200, r.text
    assert r.json()["phase"] == "review"

    state = client.get("/api/admin/selection/state").json()
    assert state["phase"] == "review"
    assert state["campaign_open"] is False
    assert state["review"] is True
    # Not published: the live year has not advanced to the campaign year.
    assert state["live_year"] != state["campaign_year"]


def test_reopening_returns_to_selecting(db, client, admin_login, settings_value):
    settings_value("selectionCampaignYear", "2031")
    settings_value("selectionCampaignOpen", "true")
    client.post("/api/admin/selection/start-approval")

    r = client.post("/api/admin/selection/campaign",
                    json={"year": 2031, "open": True})
    assert r.status_code == 200, r.text
    state = client.get("/api/admin/selection/state").json()
    assert state["phase"] == "selecting"
    assert state["campaign_open"] is True
    assert state["review"] is False


def test_member_cannot_select_during_review(db, client, make_member, settings_value):
    from routers.pages import MEMBER_COOKIE_NAME, _sign_member_session
    settings_value("selectionCampaignYear", "2031")
    settings_value("selectionCampaignOpen", "false")
    settings_value("selectionReviewStarted", "true")
    member = make_member(full_name="Blocked Member")

    client.cookies.set(MEMBER_COOKIE_NAME, _sign_member_session(member.id))
    try:
        got = client.get("/api/portal/selection").json()
        submit = client.post("/api/portal/selection", json={"department_ids": []})
    finally:
        client.cookies.clear()

    assert got["phase"] == "review"
    assert got["in_review"] is True
    assert got["campaign_open"] is False
    # Submitting a selection while locked is refused.
    assert submit.status_code >= 400


def test_start_approval_requires_authentication(client, settings_value):
    settings_value("selectionCampaignYear", "2031")
    client.cookies.clear()
    r = client.post("/api/admin/selection/start-approval")
    assert r.status_code in (401, 403)
