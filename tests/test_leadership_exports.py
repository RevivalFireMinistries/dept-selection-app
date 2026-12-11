"""Stage 7 — leadership exports (PDF + spreadsheet) from one shared builder.

Both show each department's Leader, Vice-Leader (distinct) and members.
"""
import io
import json

import pytest

from openpyxl import load_workbook

from models import Department, MemberDepartment, DepartmentSelection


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
def staffed_department(db, make_member):
    leader = make_member(full_name="Export Leader", phone="0820000011")
    vice = make_member(full_name="Export Vice", phone="0820000012")
    member = make_member(full_name="Export Member", phone="0820000013")
    d = Department(name="Export Dept", hod_member_id=leader.id, vice_member_id=vice.id)
    db.add(d)
    db.commit()
    db.refresh(d)
    db.add(MemberDepartment(member_id=member.id, department_id=d.id,
                            source="admin", status="approved"))
    db.commit()
    yield d, leader, vice, member
    db.query(MemberDepartment).filter(MemberDepartment.department_id == d.id).delete()
    obj = db.query(Department).filter(Department.id == d.id).first()
    if obj:
        db.delete(obj)
    db.commit()


def test_xlsx_export_has_leader_vice_member_rows(client, staffed_department, admin_login):
    d, leader, vice, member = staffed_department
    r = client.get("/api/admin/leadership/export.xlsx")
    assert r.status_code == 200, r.text
    assert "spreadsheetml" in r.headers["content-type"]

    wb = load_workbook(io.BytesIO(r.content))
    ws = wb.active
    header = [c.value for c in next(ws.iter_rows(max_row=1))]
    assert header == ["Year", "Department", "Role", "Full Name", "Phone"]

    rows = [[c.value for c in row] for row in ws.iter_rows(min_row=2)]
    dept_rows = [row for row in rows if row[1] == "Export Dept"]
    roles = {(row[2], row[3]) for row in dept_rows}
    assert ("Leader", "Export Leader") in roles
    assert ("Vice-Leader", "Export Vice") in roles
    assert ("Member", "Export Member") in roles
    # phone column populated
    assert any(row[4] == "0820000011" for row in dept_rows)


def test_pdf_export_returns_a_pdf(client, staffed_department, admin_login):
    r = client.get("/api/admin/leadership/export.pdf")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    assert r.content[:5] == b"%PDF-"
    assert len(r.content) > 800  # a real document, not an empty shell


def test_leadership_exports_require_auth(client):
    client.cookies.clear()
    assert client.get("/api/admin/leadership/export.xlsx").status_code in (401, 403)
    assert client.get("/api/admin/leadership/export.pdf").status_code in (401, 403)


def test_default_export_shows_the_campaign_DRAFT_not_the_previous_year(
        db, client, make_member, settings_value, admin_login):
    """During an open campaign, the default export must reflect what publishing
    WILL make live (staged leaders + approved campaign picks) — not the current
    (previous) live year's roster."""
    settings_value("selectionYear", "2040")           # current live
    settings_value("selectionCampaignYear", "2041")   # open campaign
    settings_value("selectionCampaignOpen", "true")

    leader_2040 = make_member(full_name="Old Year Leader", phone="0820000041")
    member_2040 = make_member(full_name="Old Year Member", phone="0820000042")
    incoming_2041 = make_member(full_name="New Year Leader", phone="0820000043")
    joiner_2041 = make_member(full_name="New Year Joiner", phone="0820000044")

    d = Department(name="Draft Test Dept", hod_member_id=leader_2040.id)
    db.add(d)
    db.commit()
    db.refresh(d)
    db.add(MemberDepartment(member_id=member_2040.id, department_id=d.id,
                            source="member", status="approved"))      # 2040 live roster
    d.pending_hod_member_id = incoming_2041.id                         # staged 2041 leader
    db.add(DepartmentSelection(year=2041, member_id=joiner_2041.id, department_id=d.id,
                               status="approved", source="member"))    # approved 2041 pick
    db.commit()

    try:
        r = client.get("/api/admin/leadership/export.xlsx")  # no year → draft
        assert r.status_code == 200, r.text
        assert "draft" in r.headers["content-disposition"]
        wb = load_workbook(io.BytesIO(r.content))
        ws = wb.active
        rows = [[c.value for c in row] for row in ws.iter_rows(min_row=2)]
        dept_rows = [row for row in rows if row[1] == "Draft Test Dept"]
        pairs = {(row[2], row[3]) for row in dept_rows}
        assert ("Leader", "New Year Leader") in pairs        # staged 2041 leader shown
        assert ("Member", "New Year Joiner") in pairs        # approved 2041 pick shown
        assert ("Leader", "Old Year Leader") not in pairs    # NOT the previous year's
        assert ("Member", "Old Year Member") not in pairs
        assert all(row[0] == 2041 for row in dept_rows)      # year column is 2041
    finally:
        db.query(DepartmentSelection).filter(DepartmentSelection.department_id == d.id).delete()
        db.query(MemberDepartment).filter(MemberDepartment.department_id == d.id).delete()
        obj = db.query(Department).filter(Department.id == d.id).first()
        if obj:
            db.delete(obj)
        db.commit()


def test_draft_export_during_approval_review_phase(
        db, client, make_member, settings_value, admin_login):
    """Publishing happens from the approval/review phase, where the campaign is
    LOCKED (open=false) not 'open'. The cross-check export must still show the
    campaign draft then — this is the phase shown on the Finalize & publish card."""
    settings_value("selectionYear", "2040")
    settings_value("selectionCampaignYear", "2041")
    settings_value("selectionCampaignOpen", "false")       # locked
    settings_value("selectionReviewStarted", "true")       # in review/approval

    incoming = make_member(full_name="Review Leader", phone="0820000051")
    joiner = make_member(full_name="Review Joiner", phone="0820000052")
    d = Department(name="Review Draft Dept")
    db.add(d)
    db.commit()
    db.refresh(d)
    d.pending_hod_member_id = incoming.id
    db.add(DepartmentSelection(year=2041, member_id=joiner.id, department_id=d.id,
                               status="approved", source="member"))
    db.commit()

    try:
        r = client.get("/api/admin/leadership/export.xlsx")   # no year → should be the 2041 draft
        assert r.status_code == 200, r.text
        assert "draft" in r.headers["content-disposition"]
        wb = load_workbook(io.BytesIO(r.content))
        rows = [[c.value for c in row] for row in wb.active.iter_rows(min_row=2)]
        dept_rows = [row for row in rows if row[1] == "Review Draft Dept"]
        assert dept_rows, "the department should appear in the draft export during review"
        pairs = {(row[2], row[3]) for row in dept_rows}
        assert ("Leader", "Review Leader") in pairs
        assert ("Member", "Review Joiner") in pairs
        assert all(row[0] == 2041 for row in dept_rows)
    finally:
        db.query(DepartmentSelection).filter(DepartmentSelection.department_id == d.id).delete()
        obj = db.query(Department).filter(Department.id == d.id).first()
        if obj:
            db.delete(obj)
        db.commit()
