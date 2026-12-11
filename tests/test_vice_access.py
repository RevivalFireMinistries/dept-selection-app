"""Stage 3 — a vice-leader has the same operational access as the leader,
while staying a distinct role.
"""
import pytest

from models import Department


@pytest.fixture
def led_department(db, make_member):
    """A department with a distinct leader and vice."""
    leader = make_member(full_name="Lead Person")
    vice = make_member(full_name="Vice Person")
    d = Department(name="Access Test Dept", hod_member_id=leader.id, vice_member_id=vice.id)
    db.add(d)
    db.commit()
    db.refresh(d)
    yield d, leader, vice
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
        db.commit()


def test_vice_sees_their_department_team(client, led_department):
    d, leader, vice = led_department
    data = client.get(f"/api/hod/departments?phone={vice.phone}").json()
    dept = next((x for x in data["departments"] if x["id"] == d.id), None)
    assert dept is not None, "a vice must see their department's team"
    assert dept["my_role"] == "vice"


def test_leader_still_sees_their_department_as_leader(client, led_department):
    d, leader, vice = led_department
    data = client.get(f"/api/hod/departments?phone={leader.phone}").json()
    dept = next((x for x in data["departments"] if x["id"] == d.id), None)
    assert dept is not None
    assert dept["my_role"] == "leader"   # regression: unchanged for leaders


def test_vice_is_hod_on_portal_me_with_distinct_role(client, db, led_department):
    from routers.pages import MEMBER_COOKIE_NAME, _sign_member_session
    d, leader, vice = led_department
    client.cookies.set(MEMBER_COOKIE_NAME, _sign_member_session(vice.id))
    try:
        me = client.get("/api/portal/me").json()
    finally:
        client.cookies.clear()
    lead = me["leadership"]
    assert lead["is_hod"] is True                       # equal access
    dep = next((x for x in lead["hod_departments"] if x["id"] == d.id), None)
    assert dep is not None
    assert dep["role"] == "vice"                         # distinct identity


def test_leader_portal_me_role_is_leader(client, db, led_department):
    from routers.pages import MEMBER_COOKIE_NAME, _sign_member_session
    d, leader, vice = led_department
    client.cookies.set(MEMBER_COOKIE_NAME, _sign_member_session(leader.id))
    try:
        me = client.get("/api/portal/me").json()
    finally:
        client.cookies.clear()
    lead = me["leadership"]
    assert lead["is_hod"] is True
    dep = next((x for x in lead["hod_departments"] if x["id"] == d.id), None)
    assert dep["role"] == "leader"


def test_non_leader_has_no_department_access(client, make_member, led_department):
    d, leader, vice = led_department
    outsider = make_member(full_name="Outsider")
    data = client.get(f"/api/hod/departments?phone={outsider.phone}").json()
    assert all(x["id"] != d.id for x in data["departments"])
