"""Stage 7 — leadership exports (PDF + spreadsheet) from one shared builder.

Both show each department's Leader, Vice-Leader (distinct) and members.
"""
import io
import json

import pytest

from openpyxl import load_workbook

from models import Department, MemberDepartment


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
