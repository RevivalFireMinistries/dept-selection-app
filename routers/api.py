from fastapi import APIRouter, Depends, HTTPException, Query, Body, Response, Request, BackgroundTasks
from fastapi.responses import StreamingResponse, JSONResponse
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, or_, and_
from typing import Optional, Dict, Any, List, Tuple
from io import BytesIO
from datetime import datetime, date, timedelta, timezone
import os
import re
import uuid
import json

from database import get_db
from models import Category, Department, Member, MemberDepartment, DepartmentSelection, DepartmentLeadership, Settings, Appeal, Meeting, MeetingRSVP, NotificationConfig, NotificationLog, PosterRequest, ServiceProgram, ProgramTemplate, ServiceSchedule, AdminAuditLog, HomeChurch, HomeChurchProgramType, HomeChurchRoster, HomeChurchAttendance, Survey, SurveyQuestion, SurveyResponse, SurveyAnswer, MemberChangeRequest, Announcement
from schemas import (
    CategoryCreate, CategoryUpdate, CategoryResponse,
    DepartmentCreate, DepartmentUpdate, DepartmentResponse, DepartmentInCategory,
    MemberSubmission, MemberResponse,
    SettingUpdate, DepartmentsGroupedResponse,
    ReviewStatusUpdate, ReplaceDepartmentRequest, AssignDepartmentRequest,
    AppealCreate, AppealResolve,
    SetHODRequest,
    MeetingCreate, MeetingUpdate, RSVPRequest,
    SMTPSettingsUpdate, NotificationConfigUpdate, TestEmailRequest,
    PosterRequestCreate, PosterRequestResponse,
    ServiceProgramCreate, ServiceProgramUpdate, ServiceProgramResponse,
    ProgramTemplateCreate, ProgramTemplateUpdate,
    ServiceScheduleCreate, ServiceScheduleUpdate
)

router = APIRouter()

# Shared default for the clarifying note members see when they tick a confusing
# department. Admins flag a department with "use default note" rather than
# retyping this each time; {department} is filled with the department's name.
# The wording/severity are overridable in Settings (selectionNoteDefaultTemplate
# / selectionNoteDefaultSeverity).
DEFAULT_SELECTION_NOTE_TEMPLATE = (
    "“{department}” is a leadership / committee position — not the same as "
    "simply being part of the ministry. Please choose it only if you are taking "
    "on that role."
)
DEFAULT_SELECTION_NOTE_SEVERITY = "warning"


def _resolve_selection_note(dept, default_template: str, default_severity: str):
    """Effective (note_text, severity) for a department's selection prompt.

    A custom selection_note always wins. Otherwise, if use_default_note is set,
    the shared default is rendered with the department's name. Else no note.
    """
    custom = (dept.selection_note or "").strip()
    if custom:
        return custom, (dept.note_severity or "info")
    if bool(getattr(dept, "use_default_note", False)):
        text = (default_template or DEFAULT_SELECTION_NOTE_TEMPLATE).replace(
            "{department}", dept.name or "")
        return text, (default_severity or DEFAULT_SELECTION_NOTE_SEVERITY)
    return "", "info"


# ── Department leadership: leader OR vice have equal operational rights ──
# A vice-leader can do everything a leader can within their department, while
# staying a distinct role (see _dept_role_for). These helpers are used wherever
# leadership grants access/visibility so both roles are honoured consistently.
def _leads_dept_filter(member_id):
    """SQLAlchemy condition: member currently leads a department (leader OR vice)."""
    return or_(Department.hod_member_id == member_id,
               Department.vice_member_id == member_id)


def _leads_pending_dept_filter(member_id):
    """SQLAlchemy condition: member is the INCOMING leader OR vice of a department."""
    return or_(Department.pending_hod_member_id == member_id,
               Department.pending_vice_member_id == member_id)


def _dept_role_for(dept, member_id):
    """'leader' | 'vice' | None — the member's current role in this department."""
    if dept.hod_member_id == member_id:
        return "leader"
    if dept.vice_member_id == member_id:
        return "vice"
    return None


def _dept_pending_role_for(dept, member_id):
    """'leader' | 'vice' | None — the member's INCOMING (staged) role."""
    if dept.pending_hod_member_id == member_id:
        return "leader"
    if dept.pending_vice_member_id == member_id:
        return "vice"
    return None


def validate_phone(phone: str) -> bool:
    """Validate phone number is exactly 10 digits"""
    digits = re.sub(r'\D', '', phone)
    return len(digits) == 10


def check_selections_locked(db: Session):
    """Raise 403 if results are published (selections are locked for non-admins)"""
    setting = db.query(Settings).filter(Settings.key == "resultsPublished").first()
    if setting and setting.value == "true":
        raise HTTPException(
            status_code=403,
            detail="Department selections are locked. Results have been published."
        )


# ============ AUTHENTICATION ============

import bcrypt
import secrets

def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def _verify_password(password: str, hashed: str) -> bool:
    if not hashed:
        return False
    return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))


def _push_credential_to_sso(member, plain_password: str) -> bool:
    """Mirror a newly-set password to the identity provider.

    Called wherever the portal sets a password so the member ends up with
    ONE credential that works across every RFM app — which is the whole
    point of an invite creating an identity rather than a portal login.

    Best-effort: a member who has just set a password must not see an
    error because a downstream service was slow. The local hash is written
    either way, so they can always sign in here.
    """
    import json as _json
    import logging as _logging
    import os as _os
    import urllib.request as _urlreq

    log = _logging.getLogger(__name__)
    external_id = getattr(member, "external_member_id", None)
    if not external_id:
        log.info("[sso] member %s is not linked centrally — password stays local", member.id)
        return False

    base = (_os.environ.get("SSO_INTERNAL_URL") or _os.environ.get("RFM_API_URL") or "").rstrip("/")
    api_key = _os.environ.get("RFM_API_KEY") or ""
    if not base or not api_key:
        return False

    req = _urlreq.Request(
        f"{base}/api/v1/auth/member-credential",
        data=_json.dumps({
            "external_member_id": external_id,
            "password": plain_password,
            "full_name": member.full_name,
            "email": member.email or None,
            "phone": member.phone or None,
        }).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "X-API-Key": api_key},
    )
    try:
        with _urlreq.urlopen(req, timeout=10) as resp:
            log.info("[sso] credential synced for member %s (HTTP %s)", member.id, resp.status)
            return True
    except Exception as e:
        log.warning("[sso] could not sync credential for member %s: %s", member.id, e)
        return False


def _mask_email(email: str) -> str:
    """Mask email for display: j***n@example.com"""
    if not email or '@' not in email:
        return email or ""
    local, domain = email.split('@', 1)
    if len(local) <= 2:
        masked = local[0] + '***'
    else:
        masked = local[0] + '***' + local[-1]
    return f"{masked}@{domain}"


def _send_password_setup_email(db, member, token: str):
    """Send a password setup email to a member who doesn't have a password yet."""
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel

        channel = RfmNotifyChannel()
        if not channel.is_configured():
            print("rfm-notify not configured — cannot send password setup email")
            return

        base_url = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
        if base_url and not base_url.startswith("http"):
            base_url = f"https://{base_url}"
        if not base_url:
            base_url = os.environ.get("BASE_URL", "http://localhost:8000")
        reset_url = f"{base_url}/reset-password?token={token}"

        FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
        html = f"""
        <div style="max-width:480px;margin:0 auto;font-family:{FONT};color:#111827;">
            <div style="border-top:3px solid #6366f1;padding:32px 0 16px;">
                <h1 style="font-size:20px;margin:0 0 8px;">Set Up Your Password</h1>
                <p style="color:#6b7280;font-size:14px;margin:0 0 8px;">
                    Hi {member.full_name},
                </p>
                <p style="color:#6b7280;font-size:14px;margin:0 0 24px;">
                    The Revival Fire Ministries Portal now requires a password to sign in. Click below to set up your password.
                </p>
                <a href="{reset_url}" style="display:inline-block;padding:12px 32px;background:#6366f1;color:#ffffff;text-decoration:none;border-radius:8px;font-weight:600;font-size:14px;">
                    Set My Password
                </a>
                <p style="color:#9ca3af;font-size:12px;margin:24px 0 0;">
                    This link expires in 24 hours. If you didn't try to log in, you can safely ignore this email.
                </p>
            </div>
            <div style="border-top:1px solid #e5e7eb;padding:16px 0;margin-top:24px;">
                <p style="color:#9ca3af;font-size:11px;margin:0;">Revival Fire Ministries Portal</p>
            </div>
        </div>
        """

        success, error = channel.send(
            member.email,
            "Set Up Your Password - Revival Fire Ministries Portal",
            html,
            event_code="member.password_setup",
            recipient_id=getattr(member, "id", None),
            recipient_name=getattr(member, "full_name", None),
            idempotency_key=f"password_setup:{getattr(member, 'id', member.email)}:{token}",
            priority="high",  # transactional, not marketing
        )
        if not success:
            print(f"Failed to send password setup email: {error}")
        else:
            print(f"Sent password setup email to {member.email}")

    except Exception as e:
        print(f"Error sending password setup email: {e}")


def _split_full_name(full_name: str) -> Tuple[str, str]:
    """Split 'John Doe' → ('John', 'Doe'). Single-word names go to first
    name and last is a placeholder so the central API accepts it."""
    parts = [p for p in (full_name or "").strip().split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], "-"
    return parts[0], " ".join(parts[1:])


def _portal_base_url(request: Request) -> str:
    """Best guess at the portal's public URL for verification links."""
    env_url = os.getenv("APP_URL") or os.getenv("PUBLIC_APP_URL")
    if env_url:
        return env_url.rstrip("/")
    railway = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    if railway:
        return f"https://{railway.rstrip('/')}"
    # Fall back to whatever the request was made against
    return f"{request.url.scheme}://{request.url.netloc}".rstrip("/")


def _send_verification_email(request: Request, member: Member, token: str) -> None:
    """Send the welcome / verify-your-email message. Best-effort — never
    fails the registration."""
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        if not ch.is_configured():
            print("[register] rfm-notify not configured — skipping verification email")
            return
        link = f"{_portal_base_url(request)}/verify-email?token={token}"
        subject = "Confirm your RFM portal account"
        html = f"""
        <p>Hi {member.full_name.split(' ')[0] or 'there'},</p>
        <p>Thanks for signing up to the Revival Fire Ministries portal. Please confirm
        your email address by clicking the button below — the link is valid
        for 24 hours.</p>
        <p><a href="{link}" style="display:inline-block;padding:10px 18px;background:#b8541c;color:#fff;text-decoration:none;border-radius:8px;font-weight:600;">Confirm email</a></p>
        <p>If the button doesn't work, paste this into your browser:<br>
        <a href="{link}">{link}</a></p>
        <p>— Revival Fire Ministries</p>
        """.strip()
        ok, err = ch.send(
            recipient=member.email,
            subject=subject,
            body=html,
            event_code="portal.email_verification",
            recipient_id=member.id,
            recipient_name=member.full_name,
            idempotency_key=f"verify-email:{member.id}:{token[:10]}",
        )
        if not ok:
            print(f"[register] verification email failed: {err}")
    except Exception as e:
        print(f"[register] verification email error: {e}")


def _admin_member_emails(db: Session) -> List[Tuple[int, str, str]]:
    """All members flagged as admins — i.e. their leadership_roles JSON
    array contains 'admin'. Returns [(id, full_name, email), ...] with
    non-empty email only. Used to fan out admin notifications."""
    out: List[Tuple[int, str, str]] = []
    for m in db.query(Member).filter(Member.email != "").all():
        if not m.leadership_roles:
            continue
        try:
            roles = (
                json.loads(m.leadership_roles)
                if isinstance(m.leadership_roles, str)
                else list(m.leadership_roles)
            )
        except (ValueError, TypeError):
            continue
        if "admin" not in [str(r).lower() for r in roles]:
            continue
        if m.email and m.email.strip():
            out.append((m.id, m.full_name, m.email.strip()))
    return out


def _notify_admin_central_sync_failed(member: Member, error: str, db: Session) -> None:
    """Tell admins that a registration was saved locally but didn't make it
    into the central rfm-database. Fans out to every member tagged as
    'admin' in leadership_roles. Best-effort."""
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        if not ch.is_configured():
            return
        recipients = _admin_member_emails(db)
        if not recipients:
            print("[register] no admin members with email to notify about central-sync failure")
            return
        subject = "Action required: new portal sign-up didn't reach central database"
        html = f"""
        <p>A new member registered on the portal but the central rfm-database
        create call failed. The local record has been saved — please add them
        to central manually or retry the link from the admin members page.</p>
        <ul>
          <li><b>Name:</b> {member.full_name}</li>
          <li><b>Phone:</b> {member.phone}</li>
          <li><b>Email:</b> {member.email or '—'}</li>
          <li><b>Local member id:</b> {member.id}</li>
          <li><b>Error:</b> {error}</li>
        </ul>
        """.strip()
        for admin_id, admin_name, admin_email in recipients:
            ch.send(
                recipient=admin_email,
                subject=subject,
                body=html,
                event_code="portal.central_sync_failed",
                recipient_id=admin_id,
                recipient_name=admin_name,
                idempotency_key=f"central-sync-failed:{member.id}:{admin_id}",
            )
    except Exception as e:
        print(f"[register] admin notify error: {e}")


def _send_member_linked_welcome(member: Member, db: Session) -> None:
    """Welcome a member once their portal account is linked to the central
    directory, so they know they can sign in. Adapts to whether they've set a
    password yet. Best-effort; idempotent per (member, external id)."""
    try:
        if not member or not (member.email or "").strip():
            return
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        if not ch.is_configured():
            return
        app_url = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or os.getenv("APP_URL") or "").strip()
        if app_url and not app_url.startswith("http"):
            app_url = "https://" + app_url
        app_url = app_url.rstrip("/")
        link = f'<a href="{app_url}/">{app_url}</a>' if app_url else "the members' portal"
        if member.password_hash:
            how = (f"<p>You can sign in now at {link} using your phone number "
                   f"(<b>{member.phone}</b>) and your password.</p>")
        else:
            how = (f"<p>To start, open {link}, choose <b>Forgot password</b>, and "
                   f"enter your phone number (<b>{member.phone}</b>). We'll email you "
                   f"a link to set a password, and then you can sign in.</p>")
        subject = "Welcome to the RFM Members' Portal — you can sign in now"
        html = f"""
        <p>Hi {member.full_name or 'there'},</p>
        <p>Your membership is now connected to the RFM Members' Portal. 🎉</p>
        {how}
        <p>From the portal you can choose the departments you serve in, see your
        meetings, and keep your details up to date.</p>
        """.strip()
        ch.send(
            recipient=member.email.strip(),
            subject=subject,
            body=html,
            event_code="portal.member_linked_welcome",
            recipient_id=member.id,
            recipient_name=member.full_name,
            idempotency_key=f"linked-welcome:{member.id}:{member.external_member_id}",
        )
    except Exception as e:
        print(f"[link] welcome email error: {e}")


@router.get("/public/assemblies")
def public_list_assemblies(db: Session = Depends(get_db)):
    """Assemblies available for registration. Pulled live from the central
    rfm-database. Returns a flat array of {id, name, suburb?}. Public — no
    auth — because we call it from the unauthenticated /register page."""
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return []
    r = _rfm.list_assemblies(db=db)
    if not r.ok:
        return []
    items = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
    out = []
    for a in items:
        aid = a.get("id")
        name = (a.get("name") or "").strip()
        if not aid or not name:
            continue
        out.append({
            "id": str(aid),
            "name": name,
            "suburb": (a.get("suburb") or "").strip(),
            "city": (a.get("city") or "").strip(),
        })
    out.sort(key=lambda x: (x["name"] or "").lower())
    return out


@router.post("/auth/register")
def register_member(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db)
):
    """Register a new member account.

    Flow:
      1. Validate basic fields + assembly_id (from rfm-database list).
      2. Reject if phone already exists locally.
      3. Try to create the member in the central rfm-database. On success
         we store external_member_id/external_assembly_id locally.
      4. On central failure we still create locally and email an admin so
         the central record can be added/retried manually.
      5. Generate an email verification token (24h) and send the verify
         email. Account is created with email_verified_at = null — the
         portal banner will nudge them until they click the link.
    """
    full_name = (data.get("full_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip()
    address = (data.get("address") or "").strip()
    password = data.get("password") or ""
    assembly_id = (data.get("assembly_id") or "").strip()

    if not full_name:
        raise HTTPException(status_code=400, detail="Full name is required")
    if not phone or not validate_phone(phone):
        raise HTTPException(status_code=400, detail="Valid 10-digit phone number is required")
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="A valid email is required")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    if not assembly_id:
        raise HTTPException(status_code=400, detail="Please choose your assembly")

    # Validate assembly_id against the central list
    if _rfm.is_enabled(db) and _rfm.is_configured(db):
        ar = _rfm.list_assemblies(db=db)
        if ar.ok:
            items = ar.data if isinstance(ar.data, list) else (ar.data or {}).get("data") or []
            valid_ids = {str(a.get("id")) for a in items if a.get("id")}
            if valid_ids and assembly_id not in valid_ids:
                raise HTTPException(status_code=400, detail="That assembly isn't recognised — please pick from the list.")

    # Phone uniqueness — same loop as before, but limited to active rows
    normalized = phone.strip().replace(" ", "").replace("-", "")
    existing = db.query(Member).all()
    for m in existing:
        m_normalized = (m.phone or "").strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized:
            raise HTTPException(status_code=400, detail="An account with this phone number already exists. Try logging in or use Forgot Password.")

    first_name, last_name = _split_full_name(full_name)

    # Attempt central create
    external_member_id: Optional[str] = None
    external_assembly_id: Optional[str] = assembly_id or None
    central_error: Optional[str] = None
    linked_existing = False
    if _rfm.is_enabled(db) and _rfm.is_configured(db) and assembly_id:
        canonical_phone = _rfm.to_sa_canonical_mobile(phone) or phone
        payload = {
            "assembly_id": assembly_id,
            "first_name": first_name or full_name,
            "last_name": last_name or "-",
            "phone": canonical_phone,
            "email": email,
        }
        if address:
            payload["physical_address"] = address
        try:
            result = _rfm.create_member(payload, db=db)
            if result.ok:
                new_record = result.data
                if isinstance(new_record, dict) and "data" in new_record:
                    new_record = new_record["data"]
                new_id = (new_record or {}).get("id")
                if new_id:
                    external_member_id = str(new_id)
            else:
                central_error = result.error or "Central API rejected the request"
        except Exception as e:
            central_error = str(e)

        # The create fails when the person ALREADY exists centrally (common:
        # someone an admin added to rfm-database, now self-registering). That's
        # not an error to escalate — link the local row to the existing central
        # record instead of emailing admins. Only a confident phone+name match
        # links; an ambiguous hit still falls through to the admin notice.
        if central_error and not external_member_id:
            try:
                from types import SimpleNamespace
                probe = SimpleNamespace(phone=phone, full_name=full_name, email=email)
                m = _rfm.match_local_member(probe, db=db)
                if m.get("status") == "matched" and m.get("external_id"):
                    external_member_id = str(m["external_id"])
                    if m.get("assembly_id"):
                        external_assembly_id = str(m["assembly_id"])
                    central_error = None  # resolved by linking — no alert needed
                    linked_existing = True
            except Exception as e:
                print(f"[register] central match-after-duplicate failed: {e}")

    # Build local row
    token = secrets.token_urlsafe(32)
    member = Member(
        full_name=full_name,
        phone=phone,
        email=email,
        address=address or "",
        password_hash=_hash_password(password),
        is_active=True,  # Allow login; banner will nag until verified
        external_member_id=external_member_id,
        external_assembly_id=external_assembly_id,
        external_match_status="matched" if external_member_id else "unmatched",
        external_synced_at=datetime.utcnow() if external_member_id else None,
        email_verification_token=token,
        email_verification_expires=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    db.add(member)
    db.flush()
    note = "New self-registration"
    if central_error:
        note += f" (central sync FAILED: {central_error[:200]})"
    elif linked_existing:
        note += f" — linked to EXISTING central member {external_member_id}"
    elif external_member_id:
        note += f" — linked to central {external_member_id}"
    _log_member_action(request, db, member, "register", "member", member.id, note)
    db.commit()
    db.refresh(member)

    # Fire-and-forget: verification email + admin notice on central failure
    _send_verification_email(request, member, token)
    if central_error:
        _notify_admin_central_sync_failed(member, central_error, db)

    return {
        "success": True,
        "central_synced": bool(external_member_id),
        "message": (
            "Account created. We've sent a verification link to your email — "
            "please confirm it within 24 hours."
        ),
    }


@router.post("/auth/verify-email")
def verify_email(data: dict = Body(...), db: Session = Depends(get_db)):
    """Consume an email verification token. Idempotent — if the user is
    already verified, returns success."""
    token = (data.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Missing verification token")
    member = (
        db.query(Member)
        .filter(Member.email_verification_token == token)
        .first()
    )
    if not member:
        # Maybe they already verified and we cleared the token — accept
        # silently rather than show a scary error.
        raise HTTPException(status_code=404, detail="This verification link isn't valid. Try resending the email.")
    now = datetime.now(timezone.utc)
    expires = member.email_verification_expires
    if expires is not None:
        # Promote naive expiries (older rows) to UTC so the comparison is
        # always aware-vs-aware.
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires < now:
            raise HTTPException(status_code=400, detail="This verification link has expired. Please request a new one.")
    if not member.email_verified_at:
        member.email_verified_at = now
    member.email_verification_token = None
    member.email_verification_expires = None
    db.commit()
    return {"success": True, "full_name": member.full_name}


@router.post("/auth/resend-verification")
def resend_verification(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Generate a fresh verification token + email it. Looks up by phone
    or email. Always returns success to avoid leaking which addresses are
    registered."""
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip().lower()
    member = None
    if phone:
        normalized = phone.replace(" ", "").replace("-", "")
        for m in db.query(Member).all():
            if (m.phone or "").replace(" ", "").replace("-", "") == normalized:
                member = m
                break
    if not member and email:
        member = (
            db.query(Member)
            .filter(func.lower(Member.email) == email)
            .first()
        )
    if member and not member.email_verified_at and member.email:
        token = secrets.token_urlsafe(32)
        member.email_verification_token = token
        member.email_verification_expires = datetime.now(timezone.utc) + timedelta(hours=24)
        db.commit()
        _send_verification_email(request, member, token)
    return {"success": True}


@router.post("/auth/login")
def login_member(
    data: dict = Body(...),
    db: Session = Depends(get_db)
):
    """Login with phone + password"""
    phone = (data.get("phone") or "").strip()
    password = data.get("password") or ""

    if not phone:
        raise HTTPException(status_code=400, detail="Phone number is required")

    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    # Fallback: maybe this member only exists in the central rfm-database
    # (e.g. recently added there but never backfilled to the portal). Try a
    # central lookup by phone and auto-provision a local mirror so they can
    # log in straight away.
    if not member and _rfm.is_enabled(db) and _rfm.is_configured(db):
        try:
            # Search on the national significant number — the last nine
            # digits, no leading 0 and no +27. rfm-database stores phones
            # canonically as +27XXXXXXXXX and the search is a substring
            # ILIKE, so looking up the local "0XX…" form matched NOTHING:
            # this whole fallback never once fired, and every member who
            # existed only in the directory was told "no account found".
            # The nine digits are a substring of both forms.
            target_last9 = normalized[-9:] if len(normalized) >= 9 else normalized
            r = _rfm.search_members(phone=target_last9, db=db)
            if r.ok:
                items = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
                match = None
                for c in items:
                    c_phone_raw = (c.get("phone") or "").strip()
                    c_phone_digits = re.sub(r"\D", "", c_phone_raw)
                    if c_phone_digits and c_phone_digits[-9:] == target_last9:
                        match = c
                        break
                if match:
                    canonical_phone = _rfm.to_sa_canonical_mobile(match.get("phone")) or normalized
                    full_name = " ".join(
                        filter(None, [match.get("first_name"), match.get("last_name")])
                    ).strip() or "Member"
                    address_parts = [match.get("physical_address"), match.get("suburb")]
                    address = ", ".join(p for p in (s and s.strip() for s in address_parts) if p) or ""
                    new_member = Member(
                        full_name=full_name[:200],
                        phone=canonical_phone,
                        email=(match.get("email") or "").strip(),
                        address=address,
                        external_member_id=str(match.get("id")) if match.get("id") else None,
                        external_assembly_id=str(match.get("assembly_id")) if match.get("assembly_id") else None,
                        external_match_status="matched",
                        external_synced_at=datetime.utcnow(),
                        is_active=True,
                        password_hash=None,  # falls into first-time-sign-in path below
                    )
                    db.add(new_member)
                    db.commit()
                    db.refresh(new_member)
                    member = new_member
        except Exception:
            logger.exception("[login] central lookup failed for %s", normalized)

    if not member:
        raise HTTPException(status_code=401, detail="No account found with this phone number")

    # ── Single sign-on, tried FIRST ───────────────────────────────────────
    # Before any local-password logic, because the two populations differ:
    #
    #   existing members  have a local hash and keep using it — the local
    #                     check below still runs if this doesn't match.
    #   new members       have a central credential and NO local hash. If
    #                     the first-time branch ran first they'd be told
    #                     "use your phone number as your password" and be
    #                     locked out of an account whose password is
    #                     perfectly valid.
    #
    # Whichever credential the person actually has, one of the two paths
    # lets them in. Nobody is denied for holding the "wrong" one.
    sso_cookies: list[str] = []
    sso_ok = False
    if password:
        try:
            import sso_auth
            if sso_auth.is_configured():
                sso_ok, sso_cookies = sso_auth.start_session(
                    phone=member.phone, email=member.email, password=password
                )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "[auth] SSO sign-in failed, falling back to the local password"
            )

    if sso_ok and not member.password_hash:
        # Their password lives centrally and this portal has never held one.
        # Mirror it so a future outage of the identity provider can't lock
        # them out of a portal they were signing into a minute ago.
        member.password_hash = _hash_password(password)
        db.commit()

    # First-time login: member has no password yet — phone number is the default password
    if not sso_ok and not member.password_hash:
        # Verify they entered their phone number as the password
        phone_digits = member.phone.strip().replace(" ", "").replace("-", "")
        password_digits = password.strip().replace(" ", "").replace("-", "")
        if not password or password_digits != phone_digits:
            raise HTTPException(status_code=401, detail="First time signing in? Use your phone number as your password")

        # Generate token and redirect to set-password page
        token = secrets.token_urlsafe(32)
        member.reset_token = token
        member.reset_token_expires = datetime.utcnow() + timedelta(hours=2)
        db.commit()

        has_email = bool(member.email and member.email.strip())

        return JSONResponse(
            status_code=200,
            content={
                "needs_password": True,
                "token": token,
                "has_email": has_email,
                "full_name": member.full_name
            }
        )

    # Password provided — verify it
    if not password:
        raise HTTPException(status_code=401, detail="Please enter your password")

    # SSO was already attempted above. The local hash is the other way in:
    # an existing member whose password never left this portal signs in
    # exactly as they always have.
    if not sso_ok and not _verify_password(password, member.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect password")

    # Check if account is active (admin approved)
    if not member.is_active:
        raise HTTPException(status_code=403, detail="Your account is pending admin approval. You will be notified once approved.")

    # An admin reset them to a temporary password. They have proved they
    # hold it — now make them replace it before they get a session.
    #
    # Deliberately checked here, after BOTH sign-in paths have run, so it
    # applies whether they authenticated centrally or against the local
    # hash. Putting it inside either branch would let single sign-on being
    # on or off decide whether a forced change actually happens.
    if member.must_change_password:
        token = secrets.token_urlsafe(32)
        member.reset_token = token
        member.reset_token_expires = datetime.utcnow() + timedelta(hours=2)
        db.commit()
        return JSONResponse(status_code=200, content={
            # Same shape the first-time-login branch returns, so the sign-in
            # page's existing redirect handles it with no new UI.
            "needs_password": True,
            "token": token,
            "has_email": bool(member.email and member.email.strip()),
            "full_name": member.full_name,
            "reason": "reset_by_admin",
        })

    # Create response with session cookie
    from routers.pages import _sign_member_session, MEMBER_COOKIE_NAME, SESSION_MAX_AGE
    token = _sign_member_session(member.id)
    response = JSONResponse(content={
        "success": True,
        "member_id": member.id,
        "phone": member.phone,
        "full_name": member.full_name
    })
    response.set_cookie(
        key=MEMBER_COOKIE_NAME,
        value=token,
        httponly=True,
        max_age=SESSION_MAX_AGE,
        samesite="lax"
    )
    # Pass the identity provider's session cookie on to the browser. The
    # provider set it on our server-side call, so unless we re-emit it the
    # member is signed in here but nowhere else — which would make this
    # single sign-on in name only.
    for cookie in sso_cookies:
        response.raw_headers.append((b"set-cookie", cookie.encode()))
    return response


# ---------------------------------------------------------------------------
# Portal invite (admin-driven)
# ---------------------------------------------------------------------------
#
# Admin in church-manager clicks "Invite to portal" on a member's profile —
# we land here. The endpoint:
#
#   1. Authenticates the caller via PORTAL_INVITE_API_KEY (shared secret
#      with church-manager). Members never hit this directly.
#   2. Finds-or-creates the portal Member row, linked to the central
#      member by external_member_id (so the eventual login resolves to
#      one identity across both systems).
#   3. Issues a 7-day setup-password token (same reset_token column the
#      forgot-password flow uses — no extra schema needed) and emails
#      the member a welcome message with the setup link.
#
# Idempotent: re-inviting an already-invited member just refreshes the
# token + expiry and re-fires the email, so the admin can resend if
# the member didn't get the first one.


def _require_portal_invite_key(request: Request) -> None:
    """Service-to-service auth: church-manager presents the shared secret
    via X-Portal-Invite-Key. We don't reuse the rfm-notify or rfm-db
    keys to keep credential blast radius tight — leak of either of
    those shouldn't grant invite-creation here.
    """
    expected = os.getenv("PORTAL_INVITE_API_KEY", "").strip()
    if not expected:
        # Unconfigured = feature disabled (fail-closed); reduces the
        # risk of an unexpected production deploy without the secret
        # set silently letting through anonymous calls.
        raise HTTPException(
            status_code=503,
            detail="Portal invites are not configured on this deployment.",
        )
    provided = (request.headers.get("x-portal-invite-key") or "").strip()
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid invite key")


def _send_portal_invite_email(
    request: Request, member: Member, token: str, *, has_password: bool
) -> tuple[bool, str | None]:
    """Welcome / set-password email.

    Adapts to whether the member already has a portal account
    (``has_password=True`` — matched via phone or email from a prior
    self-registration):

      - **No password yet**: standard welcome. Button reads
        "Set up my account →" and points at /setup-password.
      - **Already has a password**: friendlier copy that surfaces both
        options. The link is the same — the landing page itself
        switches between "set" and "reset" UX based on the same flag.
        This avoids the awkward "Welcome to the portal — set up your
        password" email landing on someone who's been logging in for
        months.
    """
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        if not ch.is_configured():
            return False, "rfm-notify not configured"
        link = f"{_portal_base_url(request)}/setup-password?token={token}"
        # Portal's login form is on the landing page ("/"), not "/login"
        # — the latter would 404. The trailing slash on the URL is
        # important because some email clients drop bare-host links;
        # keeping it explicit avoids surprises.
        login_link = f"{_portal_base_url(request)}/"
        first = (member.full_name or "there").split()[0]

        if has_password:
            subject = "Your RFM portal account — log in or reset password"
            heading = "You already have a portal account"
            intro = (
                f"Hi {first}, an administrator has linked your RFM portal "
                "account to your latest profile. You can log in with your "
                "existing password, or reset it via the link below."
            )
            cta_line = (
                "If you've forgotten your password, the link below lets "
                "you reset it. Otherwise, just log in as usual — the link "
                "is valid for 7 days."
            )
            button_text = "Reset my password"
            login_block = f"""
            <p style="margin:0 0 12px;">
              <a href="{login_link}" style="display:inline-block;padding:12px 32px;
                background:#2E7D32;color:#ffffff;text-decoration:none;
                border-radius:8px;font-weight:600;font-size:14px;">
                Log in →
              </a>
            </p>
            <p style="color:#6b7280;font-size:12px;margin:0 0 16px;text-align:center;">
              — or —
            </p>
            """
        else:
            subject = "Welcome to the RFM portal — set up your account"
            heading = "Welcome to the RFM portal"
            intro = (
                f"Hi {first}, an administrator has invited you to access "
                "the RFM portal — where you can see your giving history, "
                "pledges, family info, attendance, and more."
            )
            cta_line = (
                "Tap the button below to set your password and log in. "
                "The link is valid for 7 days."
            )
            button_text = "Set up my account →"
            login_block = ""

        FONT = (
            "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, "
            "'Helvetica Neue', Arial, sans-serif"
        )
        html = f"""
        <div style="max-width:480px;margin:0 auto;font-family:{FONT};color:#111827;">
          <div style="border-top:3px solid #2E7D32;padding:32px 0 16px;">
            <h1 style="font-size:20px;margin:0 0 12px;">{heading}</h1>
            <p style="color:#374151;font-size:14px;margin:0 0 16px;">{intro}</p>
            <p style="color:#374151;font-size:14px;margin:0 0 24px;">{cta_line}</p>
            {login_block}
            <p style="margin:0 0 24px;">
              <a href="{link}" style="display:inline-block;padding:12px 32px;
                background:#2E7D32;color:#ffffff;text-decoration:none;
                border-radius:8px;font-weight:600;font-size:14px;">
                {button_text}
              </a>
            </p>
            <p style="color:#9ca3af;font-size:12px;margin:0 0 0;">
              Button not working? Paste this URL into your browser:<br>
              <a href="{link}" style="color:#6b7280;">{link}</a>
            </p>
          </div>
          <div style="border-top:1px solid #e5e7eb;padding:16px 0;margin-top:24px;">
            <p style="color:#9ca3af;font-size:11px;margin:0;">Revival Fire Ministries Portal</p>
          </div>
        </div>
        """.strip()
        ok, err = ch.send(
            recipient=member.email,
            subject=subject,
            body=html,
            event_code="portal.invite",
            recipient_id=member.id,
            recipient_name=member.full_name,
            # Idempotency keyed off the token so re-sending the SAME
            # invite (which would only happen on a webhook retry) is a
            # no-op upstream. Admin clicking "Resend" generates a new
            # token, which gets its own idempotency key.
            idempotency_key=f"portal-invite:{member.id}:{token[:10]}",
            priority="high",
        )
        return ok, err
    except Exception as e:
        return False, str(e)


# Note: this router is mounted with prefix="/api" in main.py, so the
# path here is "/portal/..." (NOT "/api/portal/..."). Using
# "/api/portal/..." would resolve to "/api/api/portal/..." and 404.
@router.post("/portal/invite-member")
def portal_invite_member(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Admin-driven invite: church-manager calls this with a member's
    central UUID + contact details, we issue a setup-password token and
    email the welcome message.
    """
    _require_portal_invite_key(request)

    external_member_id = (data.get("external_member_id") or "").strip() or None
    full_name = (data.get("full_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip()

    if not full_name:
        raise HTTPException(status_code=400, detail="full_name is required")
    if not email:
        raise HTTPException(status_code=400, detail="email is required — member has no email on file")

    # Lookup priority — pick the strongest match and stop, so we never
    # create a duplicate when the member previously self-registered
    # (the common case: members register with their phone before an
    # admin invites them, leaving the email + external link unset).
    #
    #   1. external_member_id — anchored to the central UUID, rock-solid.
    #   2. email              — usually unique, good when the admin has
    #                            an email on the central record.
    #   3. phone              — covers the self-registered case where
    #                            email may not have been provided yet.
    #
    # We compare phone as a digit-only suffix because users type it
    # half a dozen ways (082 123 4567, +27 82 ..., 0821234567).
    member: Member | None = None
    if external_member_id:
        member = (
            db.query(Member)
            .filter(Member.external_member_id == external_member_id)
            .first()
        )
    if member is None and email:
        member = (
            db.query(Member)
            .filter(Member.email == email)
            .first()
        )
    if member is None and phone:
        # Match on the last 9 digits — covers SA mobile + landline +
        # international suffix, ignoring formatting noise. We don't
        # use phonenumbers here because the local Member.phone column
        # isn't strictly E.164 yet; the suffix compare is forgiving.
        import re as _re
        target = _re.sub(r"\D", "", phone)[-9:]
        if target:
            for m in db.query(Member).all():
                if _re.sub(r"\D", "", m.phone or "")[-9:] == target:
                    member = m
                    break

    # Distinguish three states for the email copy:
    #   - has_password=True  → existing portal user; offer login + reset
    #   - has_password=False → new invite, no password yet — set one up
    # (We previously called this "is_resend" but it conflated "admin
    # clicked the button twice" with "member self-registered ages ago".)
    has_password = bool(member and member.password_hash)

    if member is None:
        # Brand new portal record. Mirror the field shape from /register
        # so downstream attendance/giving sync logic finds what it
        # expects — name, phone, email, external link.
        first, last = _split_full_name(full_name)
        member = Member(
            full_name=full_name,
            first_name=first,
            last_name=last,
            phone=phone,
            email=email,
            password_hash=None,         # set when they hit /setup-password
            external_member_id=external_member_id,
            external_match_status="matched" if external_member_id else "unmatched",
            external_synced_at=datetime.utcnow() if external_member_id else None,
        )
        db.add(member)
        db.flush()  # populate member.id before token assignment
    else:
        # Update the record so any field drift since the last sync is
        # reconciled — particularly the external link, which is the
        # anchor we'd use on subsequent lookups.
        if full_name and member.full_name != full_name:
            member.full_name = full_name
            first, last = _split_full_name(full_name)
            member.first_name, member.last_name = first, last
        if phone and not member.phone:
            member.phone = phone
        if email and not member.email:
            member.email = email
        if external_member_id and not member.external_member_id:
            member.external_member_id = external_member_id
            member.external_match_status = "matched"
            member.external_synced_at = datetime.utcnow()

    # Mint a fresh setup-password token. 7-day expiry — comfortable for
    # someone who doesn't check email daily, short enough that a leaked
    # link from a stale inbox isn't a permanent backdoor.
    token = secrets.token_urlsafe(32)
    member.reset_token = token
    member.reset_token_expires = datetime.utcnow() + timedelta(days=7)
    db.commit()
    db.refresh(member)

    ok, err = _send_portal_invite_email(request, member, token, has_password=has_password)
    if not ok:
        # Don't roll back the token — admin can retry sending without
        # re-issuing. Surface the error so church-manager logs it.
        return {
            "status": "token_created_email_failed",
            "member_id": member.id,
            "error": err,
        }

    return {
        # "linked" = matched an existing portal account that already has
        # a password; the email tells them they can log in OR reset.
        # "invited" = brand-new portal record, must set a password.
        "status": "linked" if has_password else "invited",
        "member_id": member.id,
        "has_existing_password": has_password,
        "expires_at": member.reset_token_expires.isoformat(),
    }


def _find_member_for_admin(db: Session, data: dict):
    """Locate a member from what church-manager knows about them.

    Central id first because it is unambiguous, then phone, then email —
    the same order used everywhere else in this stack.
    """
    external_id = (data.get("external_member_id") or "").strip() or None
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip().lower()

    if external_id:
        found = db.query(Member).filter(Member.external_member_id == external_id).first()
        if found:
            return found
    if phone:
        wanted = re.sub(r"\D", "", phone)[-9:]
        if wanted:
            for candidate in db.query(Member).all():
                if re.sub(r"\D", "", candidate.phone or "")[-9:] == wanted:
                    return candidate
    if email:
        return db.query(Member).filter(func.lower(Member.email) == email).first()
    return None


@router.post("/portal/admin/reset-link")
def portal_admin_reset_link(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Issue a password-reset link for a member who is stuck.

    Returns the LINK as well as emailing it. That is the point: when mail
    delivery is broken — or the member's address is wrong, which is often
    exactly why they're stuck — an admin who cannot see the link has no way
    to help them. With it, they can read it out or send it over WhatsApp.

    Works the same whether single sign-on is on or off: the reset page
    writes the local hash and pushes the same password centrally, so the
    member ends up with one working credential either way.
    """
    _require_portal_invite_key(request)

    member = _find_member_for_admin(db, data)
    if not member:
        raise HTTPException(status_code=404, detail="No portal account found for that member")

    token = secrets.token_urlsafe(32)
    member.reset_token = token
    member.reset_token_expires = datetime.utcnow() + timedelta(hours=int(data.get("hours") or 24))
    db.commit()

    base = _portal_base_url(request)
    link = f"{base}/reset-password?token={token}"

    emailed, email_error = False, None
    if data.get("send_email", True) and (member.email or "").strip():
        ok, err = _send_portal_invite_email(request, member, token,
                                            has_password=bool(member.password_hash))
        emailed, email_error = ok, err
    elif data.get("send_email", True):
        email_error = "No email address on file"

    return {
        "member_id": member.id,
        "full_name": member.full_name,
        "email": (member.email or "").strip() or None,
        "reset_url": link,
        "expires_at": member.reset_token_expires.isoformat(),
        "emailed": emailed,
        "email_error": email_error,
    }


@router.post("/portal/admin/reset-to-phone")
def portal_admin_reset_to_phone(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Set a member's password to their phone number, for one use only.

    For the member on the phone right now who cannot receive email. They
    sign in with their own number and are made to choose a real password
    before they get a session — the reset page already refuses a password
    equal to their phone number, so they cannot simply keep this one.

    The temporary password is written BOTH locally and to the identity
    provider, so it works with single sign-on on or off. If the provider
    is unreachable the local hash still stands, which is the same
    fallback every other password write in this app relies on.
    """
    _require_portal_invite_key(request)

    member = _find_member_for_admin(db, data)
    if not member:
        raise HTTPException(status_code=404, detail="No portal account found for that member")

    digits = re.sub(r"\D", "", member.phone or "")
    if len(digits) < 6:
        raise HTTPException(
            status_code=400,
            detail="That member has no usable phone number to reset to.",
        )

    member.password_hash = _hash_password(digits)
    member.must_change_password = True
    # Any outstanding reset link is void — two ways in at once is one more
    # than anyone needs.
    member.reset_token = None
    member.reset_token_expires = None
    db.commit()

    pushed = _push_credential_to_sso(member, digits)

    return {
        "member_id": member.id,
        "full_name": member.full_name,
        "temporary_password": digits,
        "must_change_password": True,
        "pushed_to_sso": pushed,
    }


@router.get("/portal/invite/info")
def portal_invite_info(
    token: str,
    db: Session = Depends(get_db),
):
    """Read-only token introspection for the /setup-password page.

    The page calls this on load to decide whether to render the
    set-password form (no password yet) or the choose-your-path panel
    ("log in with existing password OR reset it"). No PII beyond the
    member's first name is returned — enough to personalise the
    greeting without leaking anything to a stranger who guessed a
    token URL.

    Failure modes are explicit so the page can render the right
    message rather than a generic error:
      - 404 ``token_not_found``   → bad / consumed / unknown token
      - 410 ``token_expired``     → past the 7-day window
    """
    if not token or len(token) < 16:
        raise HTTPException(status_code=404, detail="token_not_found")

    member = (
        db.query(Member).filter(Member.reset_token == token).first()
    )
    if not member:
        raise HTTPException(status_code=404, detail="token_not_found")

    expires = member.reset_token_expires
    if expires:
        # reset_token_expires is a tz-aware DateTime; utcnow() is naive.
        # Coerce both to naive UTC before comparing so we don't trip
        # over the Python "can't compare offset-naive and offset-aware"
        # quirk that's bitten us in this codebase before.
        try:
            cutoff = expires.replace(tzinfo=None) if expires.tzinfo else expires
        except AttributeError:
            cutoff = expires
        if datetime.utcnow() > cutoff:
            raise HTTPException(status_code=410, detail="token_expired")

    first = (member.first_name or member.full_name or "there").split()[0]
    has_password = bool(member.password_hash)
    return {
        "first_name": first,
        "has_existing_password": has_password,
        # Useful so the page can pre-fill the login form's phone field
        # if the member wants to log in instead of reset. We mask all
        # but the last 4 digits so a token leak doesn't reveal the
        # full number to a malicious peeker.
        "phone_hint": _mask_phone(member.phone) if has_password else None,
    }


def _mask_phone(phone: str | None) -> str | None:
    """Show only the last 4 digits, the rest as bullets. Used as a
    hint on the choose-your-path panel so the member recognises the
    account without exposing the full number to whoever opened the link.
    """
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 4:
        return None
    return "•••• " + digits[-4:]


# ---------------------------------------------------------------------------
# Self-service auth endpoints (existing)
# ---------------------------------------------------------------------------


@router.post("/auth/forgot-password")
def forgot_password(
    data: dict = Body(...),
    db: Session = Depends(get_db)
):
    """Send password reset email"""
    phone = (data.get("phone") or "").strip()

    if not phone:
        raise HTTPException(status_code=400, detail="Phone number is required")

    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        # Don't reveal whether the phone exists
        return {"success": True, "message": "If an account exists with this phone number, a reset link has been sent to the registered email."}

    if not (member.email or "").strip():
        raise HTTPException(
            status_code=400,
            detail="No email address on file. Please reach out to an admin to help you reset your password.")

    # Generate reset token
    token = secrets.token_urlsafe(32)
    member.reset_token = token
    member.reset_token_expires = datetime.utcnow() + timedelta(hours=2)
    db.commit()

    # Send email
    try:
        from notifications.dispatcher import get_email_settings

        settings_dict = {}
        for s in db.query(Settings).all():
            settings_dict[s.key] = s.value

        email_settings = get_email_settings(settings_dict)

        from notifications.channels.rfm_notify import RfmNotifyChannel
        channel = RfmNotifyChannel()
        if not channel.is_configured():
            print("rfm-notify not configured for password reset")
            return {"success": True, "message": "If an account exists with this phone number, a reset link has been sent to the registered email."}

        # Build reset URL
        base_url = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
        if base_url and not base_url.startswith("http"):
            base_url = f"https://{base_url}"
        if not base_url:
            base_url = os.environ.get("BASE_URL", "http://localhost:8000")
        reset_url = f"{base_url}/reset-password?token={token}"

        FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
        html = f"""
        <div style="max-width:480px;margin:0 auto;font-family:{FONT};color:#111827;">
            <div style="border-top:3px solid #6366f1;padding:32px 0 16px;">
                <h1 style="font-size:20px;margin:0 0 8px;">Reset Your Password</h1>
                <p style="color:#6b7280;font-size:14px;margin:0 0 24px;">
                    We received a request to reset your password for the Revival Fire Ministries Portal.
                </p>
                <a href="{reset_url}" style="display:inline-block;padding:12px 32px;background:#6366f1;color:#ffffff;text-decoration:none;border-radius:8px;font-weight:600;font-size:14px;">
                    Reset Password
                </a>
                <p style="color:#9ca3af;font-size:12px;margin:24px 0 0;">
                    This link expires in 2 hours. If you didn't request this, you can safely ignore this email.
                </p>
            </div>
            <div style="border-top:1px solid #e5e7eb;padding:16px 0;margin-top:24px;">
                <p style="color:#9ca3af;font-size:11px;margin:0;">Revival Fire Ministries Portal</p>
            </div>
        </div>
        """

        success, error = channel.send(
            member.email,
            "Reset Your Password - Revival Fire Ministries Portal",
            html,
            event_code="member.password_reset",
            recipient_id=getattr(member, "id", None),
            recipient_name=getattr(member, "full_name", None),
            idempotency_key=f"password_reset:{getattr(member, 'id', member.email)}:{token}",
            priority="high",
        )
        if not success:
            print(f"Failed to send reset email: {error}")

    except Exception as e:
        print(f"Error sending reset email: {e}")

    return {"success": True, "message": "If an account exists with this phone number, a reset link has been sent to the registered email."}


@router.post("/auth/reset-password")
def reset_password(
    data: dict = Body(...),
    db: Session = Depends(get_db)
):
    """Reset password using token from email"""
    token = (data.get("token") or "").strip()
    new_password = data.get("password") or ""

    if not token:
        raise HTTPException(status_code=400, detail="Reset token is required")
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    member = db.query(Member).filter(
        Member.reset_token == token,
        Member.reset_token_expires > datetime.utcnow()
    ).first()

    if not member:
        raise HTTPException(status_code=400, detail="Invalid or expired reset link. Please request a new one.")

    # Don't allow phone number as password
    phone_digits = member.phone.strip().replace(" ", "").replace("-", "")
    password_digits = new_password.strip().replace(" ", "").replace("-", "")
    if password_digits == phone_digits:
        raise HTTPException(status_code=400, detail="Your password cannot be your phone number. Please choose a different password.")

    member.password_hash = _hash_password(new_password)
    member.reset_token = None
    member.reset_token_expires = None
    # They have chosen their own password, so the obligation is discharged.
    member.must_change_password = False

    # Allow updating email if provided (for members who didn't have one)
    new_email = (data.get("email") or "").strip()
    if new_email:
        member.email = new_email

    db.commit()

    # Push it to the identity provider so this is the member's password
    # everywhere, not only here. Both are written: the local hash stays as
    # the fallback while SSO is being rolled out, and the two are the same
    # value so neither can drift.
    _push_credential_to_sso(member, new_password)

    return {"success": True, "message": "Password has been set successfully. You can now sign in."}


@router.get("/auth/me")
def get_current_user(request: Request, db: Session = Depends(get_db)):
    """Check if user is logged in and return their info including departments"""
    from routers.pages import get_current_member
    member = get_current_member(request, db)
    if not member:
        return {"logged_in": False}

    roles = []
    if member.leadership_roles:
        try:
            roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
        except (ValueError, TypeError):
            roles = []

    # Get approved departments with category info
    member_with_depts = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department).joinedload(Department.category)
    ).filter(Member.id == member.id).first()

    departments = []
    if member_with_depts:
        for md in member_with_depts.departments:
            if md.status == "approved":
                dept_name = md.department.name if md.department else ""
                cat_name = md.department.category.name if md.department and md.department.category else ""
                departments.append({"id": md.department.id, "name": dept_name, "category": cat_name})

    # Check if member still needs to set up a password
    needs_password_setup = not member.password_hash

    return {
        "logged_in": True,
        "member_id": member.id,
        "full_name": member.full_name,
        "phone": member.phone,
        "email": member.email,
        "leadership_roles": roles,
        "departments": departments,
        "needs_password_setup": needs_password_setup,
        "can_create_surveys": bool(getattr(member, "can_create_surveys", False)),
        "is_hc_leader": db.query(HomeChurch).filter(HomeChurch.leader_member_id == member.id).count() > 0,
    }


# ============ AUDIT LOGGING ============

def _log_admin_action(request: Request, db: Session, action: str, entity_type: str = None, entity_id: int = None, details: str = None):
    """Log an admin action for audit trail"""
    from routers.pages import get_admin_identity
    admin = get_admin_identity(request)
    log = AdminAuditLog(
        admin_member_id=admin["member_id"] if admin else None,
        admin_name=admin["name"] if admin else "Unknown",
        actor_type="admin",
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
        ip_address=request.client.host if request.client else None
    )
    db.add(log)


def _log_member_action(request: Request, db: Session, member, action: str, entity_type: str = None, entity_id: int = None, details: str = None):
    """Log a member/user action for audit trail"""
    log = AdminAuditLog(
        admin_member_id=member.id if member else None,
        admin_name=member.full_name if member else "Unknown",
        actor_type="member",
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
        ip_address=request.client.host if request.client else None
    )
    db.add(log)


def _log_system_action(db: Session, action: str, entity_type: str = None, entity_id: int = None, details: str = None):
    """Log a system/automated action for audit trail"""
    log = AdminAuditLog(
        admin_member_id=None,
        admin_name="System",
        actor_type="system",
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
        ip_address=None
    )
    db.add(log)


@router.get("/admin/identity")
def get_admin_identity_endpoint(request: Request):
    """Get the current admin's identity from cookie"""
    from routers.pages import get_admin_identity
    admin = get_admin_identity(request)
    if not admin:
        return {"authenticated": False}
    return {"authenticated": True, "member_id": admin["member_id"], "name": admin["name"]}


@router.get("/admin/audit-log")
def get_audit_log(
    limit: int = Query(100),
    offset: int = Query(0),
    actor_type: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    member_id: Optional[int] = Query(None),
    search: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """Get audit log entries with filtering"""
    query = db.query(AdminAuditLog)

    if actor_type:
        query = query.filter(AdminAuditLog.actor_type == actor_type)
    if action:
        query = query.filter(AdminAuditLog.action == action)
    if member_id:
        query = query.filter(AdminAuditLog.admin_member_id == member_id)
    if search:
        query = query.filter(
            or_(
                AdminAuditLog.admin_name.ilike(f"%{search}%"),
                AdminAuditLog.details.ilike(f"%{search}%"),
                AdminAuditLog.action.ilike(f"%{search}%")
            )
        )
    if date_from:
        query = query.filter(AdminAuditLog.created_at >= date_from)
    if date_to:
        query = query.filter(AdminAuditLog.created_at <= date_to + "T23:59:59")

    total = query.count()
    logs = query.order_by(AdminAuditLog.created_at.desc()).offset(offset).limit(limit).all()

    # Get distinct actors and actions for filter dropdowns
    all_actors = db.query(AdminAuditLog.admin_name, AdminAuditLog.admin_member_id, AdminAuditLog.actor_type)\
        .distinct().order_by(AdminAuditLog.admin_name).all()
    all_actions = db.query(AdminAuditLog.action).distinct().order_by(AdminAuditLog.action).all()

    return {
        "total": total,
        "actors": [{"name": a[0], "id": a[1], "actor_type": a[2]} for a in all_actors],
        "actions": [a[0] for a in all_actions],
        "logs": [{
            "id": l.id,
            "admin_name": l.admin_name,
            "admin_member_id": l.admin_member_id,
            "actor_type": l.actor_type if hasattr(l, 'actor_type') and l.actor_type else "admin",
            "action": l.action,
            "entity_type": l.entity_type,
            "entity_id": l.entity_id,
            "details": l.details,
            "ip_address": l.ip_address,
            "created_at": l.created_at.isoformat() if l.created_at else None
        } for l in logs]
    }


# ============ ADMIN: MEMBER APPROVAL ============

@router.get("/admin/pending-registrations")
def get_pending_registrations(db: Session = Depends(get_db)):
    """Admin: get all inactive (pending approval) members"""
    pending = db.query(Member).filter(Member.is_active == False).order_by(Member.created_at.desc()).all()
    return [{
        "id": m.id,
        "full_name": m.full_name,
        "phone": m.phone,
        "email": m.email,
        "created_at": m.created_at.isoformat() if m.created_at else None
    } for m in pending]


@router.post("/admin/approve-member/{member_id}")
def approve_member(member_id: int, request: Request = None, db: Session = Depends(get_db)):
    """Admin: approve a pending member registration"""
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    member.is_active = True
    if request:
        _log_admin_action(request, db, "approve_member", "member", member_id, f"Approved registration for {member.full_name}")
    db.commit()

    # Send approval email
    try:
        from notifications.dispatcher import get_email_settings
        settings_dict = {}
        for s in db.query(Settings).all():
            settings_dict[s.key] = s.value
        email_settings = get_email_settings(settings_dict)

        from notifications.channels.rfm_notify import RfmNotifyChannel
        channel = RfmNotifyChannel()

        if channel.is_configured() and member.email:
            base_url = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
            if base_url and not base_url.startswith("http"):
                base_url = f"https://{base_url}"
            if not base_url:
                base_url = os.environ.get("BASE_URL", "http://localhost:8000")

            FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
            html = f"""
            <div style="max-width:480px;margin:0 auto;font-family:{FONT};color:#111827;">
                <div style="border-top:3px solid #059669;padding:32px 0 16px;">
                    <h1 style="font-size:20px;margin:0 0 8px;">Account Approved!</h1>
                    <p style="color:#6b7280;font-size:14px;margin:0 0 24px;">
                        Hi {member.full_name}, your Revival Fire Ministries Portal account has been approved. You can now log in.
                    </p>
                    <a href="{base_url}" style="display:inline-block;padding:12px 32px;background:#059669;color:#ffffff;text-decoration:none;border-radius:8px;font-weight:600;font-size:14px;">
                        Log In Now
                    </a>
                </div>
                <div style="border-top:1px solid #e5e7eb;padding:16px 0;margin-top:24px;">
                    <p style="color:#9ca3af;font-size:11px;margin:0;">Revival Fire Ministries Portal</p>
                </div>
            </div>
            """
            channel.send(
                member.email,
                "Account Approved - Revival Fire Ministries Portal",
                html,
                event_code="member.account_approved",
                recipient_id=getattr(member, "id", None),
                recipient_name=getattr(member, "full_name", None),
                idempotency_key=f"account_approved:{getattr(member, 'id', member.email)}",
            )
    except Exception as e:
        print(f"Error sending approval email: {e}")

    return {"success": True}


@router.post("/admin/reject-member/{member_id}")
def reject_member(member_id: int, request: Request = None, db: Session = Depends(get_db)):
    """Admin: reject and delete a pending member registration"""
    member = db.query(Member).filter(Member.id == member_id, Member.is_active == False).first()
    if not member:
        raise HTTPException(status_code=404, detail="Pending member not found")
    member_name = member.full_name
    if request:
        _log_admin_action(request, db, "reject_member", "member", member_id, f"Rejected registration for {member_name}")
    db.delete(member)
    db.commit()
    return {"success": True}


# ============ DEPARTMENTS ============

@router.get("/departments")
def get_departments(include_inactive: bool = Query(False), public_only: bool = Query(False),
                    db: Session = Depends(get_db)):
    """Get all departments grouped by category.

    By default only ACTIVE departments are returned, so dropped departments
    disappear from every picker (member selection, meetings, posters, …).
    Admin curation views pass include_inactive=true to see and restore
    dropped ones.

    public_only=true additionally drops admin-assigned-only departments — used
    by the member self-selection picker so members only see what they may opt
    into themselves.
    """
    categories = db.query(Category).options(
        joinedload(Category.departments).joinedload(Department.hod),
        joinedload(Category.departments).joinedload(Department.pending_hod),
        joinedload(Category.departments).joinedload(Department.vice),
        joinedload(Category.departments).joinedload(Department.pending_vice),
    ).order_by(Category.name).all()

    def _keep(d):
        if not include_inactive and not d.is_active:
            return False
        if public_only and not d.public_selectable:
            return False
        return True

    uncat_q = db.query(Department).options(
        joinedload(Department.hod), joinedload(Department.pending_hod),
        joinedload(Department.vice), joinedload(Department.pending_vice),
    ).filter(Department.category_id == None)
    if not include_inactive:
        uncat_q = uncat_q.filter(Department.is_active == True)  # noqa: E712
    if public_only:
        uncat_q = uncat_q.filter(Department.public_selectable == True)  # noqa: E712
    uncategorized = uncat_q.order_by(Department.name).all()

    def _person(m):
        return {"id": m.id, "fullName": m.full_name, "phone": m.phone} if m else None

    default_template = _get_setting_value(
        db, "selectionNoteDefaultTemplate", DEFAULT_SELECTION_NOTE_TEMPLATE)
    default_severity = _get_setting_value(
        db, "selectionNoteDefaultSeverity", DEFAULT_SELECTION_NOTE_SEVERITY)

    def dept_dict(d):
        note_text, note_sev = _resolve_selection_note(d, default_template, default_severity)
        return {
            "id": d.id, "name": d.name, "categoryId": d.category_id,
            "isActive": bool(d.is_active),
            "publicSelectable": bool(d.public_selectable),
            # Effective note shown to members (custom text, else the rendered default).
            "selectionNote": note_text,
            "noteSeverity": note_sev,
            # Admin-only state so the editor can show which mode a department is in.
            "customNote": d.selection_note or "",
            "useDefaultNote": bool(getattr(d, "use_default_note", False)),
            "hod": _person(d.hod),
            "pendingHod": _person(d.pending_hod),
            "vice": _person(d.vice),
            "pendingVice": _person(d.pending_vice),
        }

    def _depts_for(cat):
        depts = [d for d in cat.departments if _keep(d)]
        return [dept_dict(d) for d in sorted(depts, key=lambda x: x.name)]

    return {
        "categories": [
            {
                "id": cat.id,
                "name": cat.name,
                "maxSelections": cat.max_selections,
                "createdAt": cat.created_at.isoformat() if cat.created_at else None,
                "departments": _depts_for(cat),
            }
            for cat in categories
        ],
        "uncategorized": [
            dept_dict(d)
            for d in uncategorized
        ],
        # Shared default note (editable by admins), surfaced so the campaign
        # editor can show and tweak the wording every "use default" department
        # inherits. Members ignore these top-level keys.
        "noteDefaultTemplate": default_template,
        "noteDefaultSeverity": default_severity,
    }


def _sync_member_departments_to_central(member_id: int, db: Session) -> dict:
    """Best-effort propagation of a member's APPROVED department assignments
    to the central API. Used after assign / approve / reject / replace so
    the central record's department_ids stays in lockstep with our local
    member_departments rows.

    Returns a status dict for inclusion in the calling endpoint's response.
    Failures never block the local commit (kill switch / unreachable / member
    not linked / departments not yet synced are all silently no-op'd)."""
    status = {"attempted": False, "ok": False, "department_count": 0, "skipped_unlinked": 0, "error": None}
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return status

    member = db.query(Member).filter(Member.id == member_id).first()
    if not member or not member.external_member_id:
        return status

    # Approved (or admin-source) member_department rows
    rows = db.query(MemberDepartment).options(
        joinedload(MemberDepartment.department)
    ).filter(
        MemberDepartment.member_id == member_id,
        MemberDepartment.status == "approved",
    ).all()

    ext_ids = []
    skipped = 0
    for md in rows:
        dept = md.department
        if dept and dept.external_department_id:
            ext_ids.append(str(dept.external_department_id))
        else:
            skipped += 1

    status["attempted"] = True
    status["department_count"] = len(ext_ids)
    status["skipped_unlinked"] = skipped
    try:
        result = _rfm.update_member(
            member.external_member_id,
            {"department_ids": ext_ids},
            db=db,
        )
        status["ok"] = result.ok
        if not result.ok:
            status["error"] = result.error
    except Exception as exc:
        status["error"] = f"unexpected: {exc}"
    return status


def _push_department_to_central(department: Department, request: Request, db: Session, *, action: str) -> dict:
    """Best-effort propagation of a department CRUD change to the central API.
    Returns a small status dict the caller can include in its response.
    Failures are logged + ignored so the local commit always wins."""
    status = {"attempted": False, "ok": False, "fields": [], "error": None}
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return status

    try:
        if action == "delete":
            if not department.external_department_id:
                return status
            status["attempted"] = True
            r = _rfm.delete_department(department.external_department_id, db=db)
            status["ok"] = r.ok
            if not r.ok:
                status["error"] = r.error
            return status

        # Resolve assembly id; same priority chain as members
        assembly_id = _resolve_default_assembly_id(db)
        if not assembly_id:
            status["error"] = "could not resolve assembly_id; central sync skipped"
            return status

        if action == "create" or not department.external_department_id:
            # Try create. If the API rejects "name already exists" because
            # someone created the same dept centrally, fall back to matching
            # by name so we still link.
            payload = {
                "assembly_id": str(assembly_id),
                "name": department.name,
                "sort_order": department.id,
            }
            status["attempted"] = True
            r = _rfm.create_department(payload, db=db)
            if r.ok and isinstance(r.data, dict):
                rec = r.data.get("data", r.data) if "data" in r.data else r.data
                ext_id = rec.get("id") if isinstance(rec, dict) else None
                if ext_id:
                    department.external_department_id = str(ext_id)
                    from datetime import datetime as _dt
                    department.external_synced_at = _dt.utcnow()
                    db.commit()
                    status["ok"] = True
                    status["fields"] = ["created"]
                    return status
            # Try matching by name
            ls = _rfm.list_departments(assembly_id=str(assembly_id), include_inactive=True, db=db)
            if ls.ok and ls.data:
                items = ls.data if isinstance(ls.data, list) else ls.data.get("data") or []
                for d in items:
                    if _rfm.names_match_dept(department.name, d.get("name") or ""):
                        department.external_department_id = str(d.get("id"))
                        from datetime import datetime as _dt
                        department.external_synced_at = _dt.utcnow()
                        db.commit()
                        status["ok"] = True
                        status["fields"] = ["linked-by-name"]
                        return status
            status["error"] = r.error if not r.ok else "could not create or match dept centrally"
            return status

        # Update path
        status["attempted"] = True
        r = _rfm.update_department(department.external_department_id, {"name": department.name}, db=db)
        status["ok"] = r.ok
        status["fields"] = ["name"] if r.ok else []
        if not r.ok:
            status["error"] = r.error
        return status
    except Exception as exc:
        status["error"] = f"unexpected: {exc}"
        return status


def _push_department_leadership_to_central(department: Department, db: Session) -> dict:
    """Best-effort propagation of a department's leader + vice to the central API
    (rfm-database is the source of truth for both). Resolves each local member to
    their external_member_id. A role that is cleared (None) is pushed as null; a
    role held by a member who isn't linked to central yet is reported in
    `unlinked` and left untouched (so we never clobber central with a wrong/null
    value). Failures never block the local commit.

    Returns a status dict for the caller's response, so admins can see when a
    leader/vice still needs to be linked to central."""
    status = {"attempted": False, "ok": False, "unlinked": [], "error": None}
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return status
    if not department.external_department_id:
        return status  # department not linked centrally yet — nothing to push to

    payload = {}
    for field, member_id, role in (
        ("leader_id", department.hod_member_id, "leader"),
        ("vice_id", department.vice_member_id, "vice"),
    ):
        if member_id is None:
            payload[field] = None  # cleared
            continue
        m = db.query(Member).filter(Member.id == member_id).first()
        if m and m.external_member_id:
            payload[field] = str(m.external_member_id)
        else:
            # Can't represent this person centrally yet — don't push the field.
            status["unlinked"].append({
                "member_id": member_id,
                "name": m.full_name if m else None,
                "role": role,
            })

    if not payload:
        return status
    status["attempted"] = True
    try:
        r = _rfm.update_department(department.external_department_id, payload, db=db)
        status["ok"] = r.ok
        if not r.ok:
            status["error"] = r.error
    except Exception as exc:
        status["error"] = f"unexpected: {exc}"
    return status


def _notify_membership_change(db: Session, member: Member, dept: Department, action: str) -> None:
    """Tell the affected member, the department's leader + vice, and all admins
    that a membership change happened. action: 'added' | 'removed'. Two emails:
    one to the member ('you have been …'), one to the stakeholders ('<member>
    has been …'). Best-effort; never blocks the committed change."""
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType
        now = datetime.now()
        stamp = now.strftime("%Y%m%d%H%M")  # minute granularity dedups retries
        base = {
            "department_name": dept.name,
            "member_name": member.full_name,
            "action": action,
            "effective_date": now.strftime("%Y-%m-%d"),
        }
        # 1) The affected member.
        if getattr(member, "email", None):
            try:
                dispatch_event(db, EventType.MEMBERSHIP_CHANGED, {
                    **base, "is_self": True,
                    "member_id": member.id, "member_email": member.email,
                    "idem_scope": f"membership:{action}:{dept.id}:{member.id}:self:{stamp}",
                }, recipients=[{"id": member.id, "email": member.email,
                                "name": member.full_name, "phone": member.phone}])
            except Exception as e:
                print(f"[membership change] member email failed: {e}")
        # 2) Leader + vice + all admins (never the affected member twice).
        stakeholders = {}
        for lead in (dept.hod, dept.vice):
            if lead and getattr(lead, "email", None) and lead.id != member.id:
                stakeholders[lead.id] = {"id": lead.id, "email": lead.email,
                                         "name": lead.full_name, "phone": lead.phone}
        for aid, aname, aemail in _admin_member_emails(db):
            if aid != member.id and aid not in stakeholders:
                stakeholders[aid] = {"id": aid, "email": aemail, "name": aname}
        if stakeholders:
            try:
                dispatch_event(db, EventType.MEMBERSHIP_CHANGED, {
                    **base, "is_self": False,
                    "idem_scope": f"membership:{action}:{dept.id}:{member.id}:staff:{stamp}",
                }, recipients=list(stakeholders.values()))
            except Exception as e:
                print(f"[membership change] stakeholder email failed: {e}")
    except Exception as e:
        print(f"[membership change] notify failed: {e}")


def _home_church_payload(hc: HomeChurch, db: Session, *, assembly_id: str) -> dict:
    """Map a local HomeChurch into the central schema. The local model
    splits suburb/address/meeting_day/meeting_time/whatsapp_link, none of
    which map 1:1 to central — we put the structured bits into metadata
    and combine address+suburb into the human-facing 'location' string."""
    location_parts = [p for p in [hc.address, hc.suburb] if p]
    location = ", ".join(location_parts) if location_parts else None

    leader_id = None
    leader_name = None
    if hc.leader_member_id:
        leader = db.query(Member).filter(Member.id == hc.leader_member_id).first()
        if leader:
            leader_name = leader.full_name
            if leader.external_member_id:
                leader_id = str(leader.external_member_id)

    metadata = {
        "meeting_day": int(hc.meeting_day) if hc.meeting_day is not None else 0,
        "meeting_time": hc.meeting_time or "19:00",
        "whatsapp_link": hc.whatsapp_link or "",
        "suburb": hc.suburb or "",
        "address": hc.address or "",
        "local_id": hc.id,
    }
    payload = {
        "assembly_id": str(assembly_id),
        "name": hc.name,
        "leader_name": leader_name,
        "location": location,
        "notes": hc.notes,
        "sort_order": hc.id,
        "metadata": metadata,
    }
    if leader_id:
        payload["leader_id"] = leader_id
    return payload


def _push_home_church_to_central(hc: HomeChurch, request: Request, db: Session, *, action: str) -> dict:
    """Best-effort push of a HomeChurch CRUD change to the central API.
    Same pattern as departments: failures are logged + ignored, local commit wins."""
    status = {"attempted": False, "ok": False, "fields": [], "error": None}
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return status

    try:
        if action == "delete":
            if not hc.external_home_church_id:
                return status
            status["attempted"] = True
            r = _rfm.delete_home_church(hc.external_home_church_id, db=db)
            status["ok"] = r.ok
            if not r.ok:
                status["error"] = r.error
            return status

        assembly_id = _resolve_default_assembly_id(db)
        if not assembly_id:
            status["error"] = "could not resolve assembly_id; central sync skipped"
            return status

        if action == "create" or not hc.external_home_church_id:
            payload = _home_church_payload(hc, db, assembly_id=assembly_id)
            status["attempted"] = True
            r = _rfm.create_home_church(payload, db=db)
            if r.ok and isinstance(r.data, dict):
                rec = r.data.get("data", r.data) if "data" in r.data else r.data
                ext_id = rec.get("id") if isinstance(rec, dict) else None
                if ext_id:
                    hc.external_home_church_id = str(ext_id)
                    from datetime import datetime as _dt
                    hc.external_synced_at = _dt.utcnow()
                    db.commit()
                    status["ok"] = True
                    status["fields"] = ["created"]
                    return status
            # Fall back: link by name if a record already exists centrally
            ls = _rfm.list_home_churches(assembly_id=str(assembly_id), include_inactive=True, db=db)
            if ls.ok and ls.data:
                items = ls.data if isinstance(ls.data, list) else ls.data.get("data") or []
                for d in items:
                    if _rfm.names_match_home_church(hc.name, d.get("name") or ""):
                        hc.external_home_church_id = str(d.get("id"))
                        from datetime import datetime as _dt
                        hc.external_synced_at = _dt.utcnow()
                        db.commit()
                        status["ok"] = True
                        status["fields"] = ["linked-by-name"]
                        return status
            status["error"] = r.error if not r.ok else "could not create or match home church centrally"
            return status

        # Update path
        payload = _home_church_payload(hc, db, assembly_id=assembly_id)
        # central PUT only accepts mutable fields (no assembly_id)
        update_fields = {k: v for k, v in payload.items() if k != "assembly_id"}
        update_fields["is_active"] = bool(hc.is_active)
        status["attempted"] = True
        r = _rfm.update_home_church(hc.external_home_church_id, update_fields, db=db)
        status["ok"] = r.ok
        status["fields"] = list(update_fields.keys()) if r.ok else []
        if not r.ok:
            status["error"] = r.error
        if r.ok:
            from datetime import datetime as _dt
            hc.external_synced_at = _dt.utcnow()
            db.commit()
        return status
    except Exception as exc:
        status["error"] = f"unexpected: {exc}"
        return status


@router.post("/departments")
def create_department(data: DepartmentCreate, request: Request, db: Session = Depends(get_db)):
    """Create a new department"""
    if not data.name:
        raise HTTPException(status_code=400, detail="Name is required")

    department = Department(name=data.name, category_id=data.category_id)
    db.add(department)
    db.commit()
    db.refresh(department)

    api_sync = _push_department_to_central(department, request, db, action="create")

    log_msg = f"Created department '{department.name}'"
    if api_sync["attempted"]:
        log_msg += f" (central: {'synced' if api_sync['ok'] else 'failed - ' + (api_sync['error'] or '?')})"
    _log_admin_action(request, db, "create_department", "department", department.id, log_msg)
    db.commit()

    return {
        "id": department.id, "name": department.name, "categoryId": department.category_id,
        "external_department_id": department.external_department_id,
        "api_sync": api_sync,
    }


@router.put("/departments")
def update_department(data: DepartmentUpdate, request: Request, db: Session = Depends(get_db)):
    """Update an existing department"""
    if not data.id or not data.name:
        raise HTTPException(status_code=400, detail="ID and name are required")

    department = db.query(Department).filter(Department.id == data.id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")

    old_name = department.name
    department.name = data.name
    department.category_id = data.category_id
    db.commit()

    api_sync = {"attempted": False, "ok": False, "fields": [], "error": None}
    if old_name != department.name or not department.external_department_id:
        api_sync = _push_department_to_central(department, request, db, action="update")

    log_msg = f"Updated department '{old_name}' → '{department.name}'"
    if api_sync["attempted"]:
        log_msg += f" (central: {'synced' if api_sync['ok'] else 'failed - ' + (api_sync['error'] or '?')})"
    _log_admin_action(request, db, "update_department", "department", department.id, log_msg)
    db.commit()

    return {
        "id": department.id, "name": department.name, "categoryId": department.category_id,
        "external_department_id": department.external_department_id,
        "api_sync": api_sync,
    }


@router.delete("/departments")
def delete_department(id: int = Query(...), request: Request = None, db: Session = Depends(get_db)):
    """Delete a department"""
    department = db.query(Department).filter(Department.id == id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")

    dept_name = department.name
    api_sync = _push_department_to_central(department, request, db, action="delete")

    db.delete(department)
    db.commit()

    if request:
        log_msg = f"Deleted department '{dept_name}'"
        if api_sync["attempted"]:
            log_msg += f" (central: {'soft-deleted' if api_sync['ok'] else 'failed - ' + (api_sync['error'] or '?')})"
        _log_admin_action(request, db, "delete_department", "department", id, log_msg)
        db.commit()

    return {"success": True, "api_sync": api_sync}


@router.post("/departments/drop")
def drop_department(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Soft-drop a department: hide it from every picker and from new
    assignments, but KEEP the row and all year-scoped service history. This is
    the safe alternative to DELETE, which cascades and erases history."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == data.get("id")).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    dept.is_active = False
    db.commit()
    _log_admin_action(request, db, "drop_department", "department", dept.id,
                      f"Dropped department '{dept.name}' (history preserved)")
    db.commit()
    return {"success": True, "id": dept.id, "is_active": False}


@router.post("/departments/restore")
def restore_department(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Bring a dropped department back into the active set."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == data.get("id")).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    dept.is_active = True
    db.commit()
    _log_admin_action(request, db, "restore_department", "department", dept.id,
                      f"Restored department '{dept.name}'")
    db.commit()
    return {"success": True, "id": dept.id, "is_active": True}


@router.post("/departments/set-public")
def set_department_public(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Flag whether a department is self-selectable by members (public) or
    assigned only by the admin team. Admin-only departments are hidden from the
    member picker but admins can still assign members to them."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == data.get("id")).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    dept.public_selectable = bool(data.get("public"))
    db.commit()
    _log_admin_action(request, db, "set_department_public", "department", dept.id,
                      f"'{dept.name}' set to {'public self-select' if dept.public_selectable else 'admin-only'}")
    db.commit()
    return {"success": True, "id": dept.id, "public_selectable": dept.public_selectable}


@router.post("/departments/set-note")
def set_department_note(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Set (or clear) the clarifying prompt shown to members when they select a
    department, with its severity. Use for easily-confused departments, e.g.
    'Couples Ministry Committee' being a leadership role rather than joining
    Couples Ministry. An empty note clears it."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == data.get("id")).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    note = (data.get("note") or "").strip()
    severity = (data.get("severity") or "info").strip().lower()
    if severity not in ("info", "warning"):
        severity = "info"
    use_default = bool(data.get("use_default"))
    dept.selection_note = note or None
    dept.note_severity = severity
    dept.use_default_note = use_default
    db.commit()
    if note:
        detail = f"Set custom selection note ({severity}) on '{dept.name}'"
    elif use_default:
        detail = f"Enabled the default selection note on '{dept.name}'"
    else:
        detail = f"Cleared selection note on '{dept.name}'"
    _log_admin_action(request, db, "set_department_note", "department", dept.id, detail)
    db.commit()
    return {"success": True, "id": dept.id, "selection_note": dept.selection_note or "",
            "note_severity": dept.note_severity, "use_default_note": dept.use_default_note}


@router.post("/departments/note-default")
def set_default_selection_note(data: dict = Body(...), request: Request = None,
                               db: Session = Depends(get_db)):
    """Edit the shared default note that every 'use default note' department
    inherits (tailored with its own name via the {department} placeholder) and
    its severity. One change updates all of them at once."""
    _require_committee_or_admin(request, db)
    template = (data.get("template") or "").strip()
    if not template:
        template = DEFAULT_SELECTION_NOTE_TEMPLATE
    severity = (data.get("severity") or DEFAULT_SELECTION_NOTE_SEVERITY).strip().lower()
    if severity not in ("info", "warning"):
        severity = DEFAULT_SELECTION_NOTE_SEVERITY
    _set_setting_value(db, "selectionNoteDefaultTemplate", template)
    _set_setting_value(db, "selectionNoteDefaultSeverity", severity)
    db.commit()
    _log_admin_action(request, db, "set_default_selection_note", "settings", 0,
                      f"Updated shared default selection note ({severity})")
    db.commit()
    return {"success": True, "template": template, "severity": severity}


@router.post("/admin/departments/{department_id}/set-pending-hod")
def set_department_pending_hod(department_id: int, data: dict = Body(...),
                               request: Request = None, db: Session = Depends(get_db)):
    """Stage the INCOMING head of department for the running campaign. Does not
    touch the current HOD (so their team visibility is undisturbed) — applied
    at publish."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    member = db.query(Member).filter(Member.id == data.get("member_id")).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    if dept.pending_vice_member_id and dept.pending_vice_member_id == member.id:
        raise HTTPException(status_code=400, detail="This member is already the incoming vice — pick a different person for leader.")
    changed = dept.pending_hod_member_id != member.id
    dept.pending_hod_member_id = member.id
    db.commit()
    _log_admin_action(request, db, "set_pending_hod", "department", dept.id,
                      f"Staged {member.full_name} as incoming HOD of '{dept.name}'")
    db.commit()
    # Email the new incoming HOD so they know, and can start reviewing their
    # department's incoming members (pending included) right away. Only on a
    # genuine change, so re-saving the same person doesn't re-notify.
    if changed:
        try:
            from notifications.dispatcher import dispatch_event
            from notifications.events import EventType
            camp = _campaign_state(db)
            dispatch_event(db, EventType.HOD_ASSIGNED, {
                "member_id": member.id,
                "member_name": member.full_name,
                "member_email": member.email,
                "department_name": dept.name,
                "incoming": True,
                "year": camp.get("year"),
                "idem_scope": f"pending-hod:{dept.id}:{member.id}",
            })
        except Exception as e:
            print(f"Failed to dispatch HOD_ASSIGNED (pending): {e}")
    return {"success": True, "department": dept.name, "pending_hod_name": member.full_name}


@router.delete("/admin/departments/{department_id}/pending-hod")
def clear_department_pending_hod(department_id: int, request: Request = None, db: Session = Depends(get_db)):
    """Clear a staged incoming HOD (the current HOD then stays on at publish)."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    dept.pending_hod_member_id = None
    db.commit()
    _log_admin_action(request, db, "clear_pending_hod", "department", dept.id,
                      f"Cleared incoming HOD for '{dept.name}'")
    db.commit()
    return {"success": True}


@router.post("/admin/departments/{department_id}/set-pending-vice")
def set_department_pending_vice(department_id: int, data: dict = Body(...),
                                request: Request = None, db: Session = Depends(get_db)):
    """Stage the INCOMING vice-leader for the running campaign. Mirrors the HOD
    staging: does not touch the current vice, applied at publish. The vice has
    the same operational rights as the leader but is a distinct role."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    member = db.query(Member).filter(Member.id == data.get("member_id")).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    if dept.pending_hod_member_id and dept.pending_hod_member_id == member.id:
        raise HTTPException(status_code=400, detail="This member is already the incoming leader — pick a different person for vice.")
    changed = dept.pending_vice_member_id != member.id
    dept.pending_vice_member_id = member.id
    db.commit()
    _log_admin_action(request, db, "set_pending_vice", "department", dept.id,
                      f"Staged {member.full_name} as incoming vice-leader of '{dept.name}'")
    db.commit()
    if changed:
        try:
            from notifications.dispatcher import dispatch_event
            from notifications.events import EventType
            camp = _campaign_state(db)
            dispatch_event(db, EventType.HOD_ASSIGNED, {
                "member_id": member.id,
                "member_name": member.full_name,
                "member_email": member.email,
                "department_name": dept.name,
                "role": "vice",
                "incoming": True,
                "year": camp.get("year"),
                "idem_scope": f"pending-vice:{dept.id}:{member.id}",
            })
        except Exception as e:
            print(f"Failed to dispatch HOD_ASSIGNED (pending vice): {e}")
    return {"success": True, "department": dept.name, "pending_vice_name": member.full_name}


@router.delete("/admin/departments/{department_id}/pending-vice")
def clear_department_pending_vice(department_id: int, request: Request = None, db: Session = Depends(get_db)):
    """Clear a staged incoming vice-leader (the current vice stays on at publish)."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    dept.pending_vice_member_id = None
    db.commit()
    _log_admin_action(request, db, "clear_pending_vice", "department", dept.id,
                      f"Cleared incoming vice-leader for '{dept.name}'")
    db.commit()
    return {"success": True}


# ============ CATEGORIES ============

@router.get("/categories")
def get_categories(db: Session = Depends(get_db)):
    """Get all categories with their departments"""
    categories = db.query(Category).options(
        joinedload(Category.departments)
    ).order_by(Category.name).all()

    return [
        {
            "id": cat.id,
            "name": cat.name,
            "maxSelections": cat.max_selections,
            "createdAt": cat.created_at.isoformat() if cat.created_at else None,
            "departments": [
                {"id": d.id, "name": d.name, "categoryId": d.category_id}
                for d in sorted(cat.departments, key=lambda x: x.name)
            ]
        }
        for cat in categories
    ]


@router.post("/categories")
def create_category(data: CategoryCreate, request: Request, db: Session = Depends(get_db)):
    """Create a new category"""
    if not data.name:
        raise HTTPException(status_code=400, detail="Name is required")

    category = Category(name=data.name, max_selections=data.max_selections)
    db.add(category)
    db.commit()
    db.refresh(category)

    _log_admin_action(request, db, "create_category", "category", category.id, f"Created category '{category.name}' (max: {category.max_selections})")
    db.commit()

    return {"id": category.id, "name": category.name, "maxSelections": category.max_selections}


@router.put("/categories")
def update_category(data: CategoryUpdate, request: Request, db: Session = Depends(get_db)):
    """Update an existing category"""
    if not data.id or not data.name:
        raise HTTPException(status_code=400, detail="ID and name are required")

    category = db.query(Category).filter(Category.id == data.id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")

    old_name = category.name
    category.name = data.name
    category.max_selections = data.max_selections
    db.commit()

    _log_admin_action(request, db, "update_category", "category", category.id, f"Updated category '{old_name}' → '{category.name}'")
    db.commit()

    return {"id": category.id, "name": category.name, "maxSelections": category.max_selections}


@router.delete("/categories")
def delete_category(id: int = Query(...), request: Request = None, db: Session = Depends(get_db)):
    """Delete a category (departments become uncategorized)"""
    category = db.query(Category).filter(Category.id == id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")

    cat_name = category.name
    db.delete(category)
    db.commit()

    if request:
        _log_admin_action(request, db, "delete_category", "category", id, f"Deleted category '{cat_name}'")
        db.commit()

    return {"success": True}


# ============ MEMBERS ============

@router.get("/members")
def get_members(db: Session = Depends(get_db)):
    """Get all members with their departments"""
    members = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department).joinedload(Department.category)
    ).order_by(Member.created_at.desc()).all()

    return [
        {
            "id": m.id,
            "fullName": _title_case_name(m.full_name),
            "titledName": _get_titled_name(m),
            "phone": m.phone,
            "email": m.email,
            "address": m.address,
            "createdAt": m.created_at.isoformat() if m.created_at else None,
            "departments": [
                {
                    "id": md.id,
                    "memberId": md.member_id,
                    "departmentId": md.department_id,
                    "createdAt": md.created_at.isoformat() if md.created_at else None,
                    "department": {
                        "id": md.department.id,
                        "name": md.department.name,
                        "categoryId": md.department.category_id,
                        "category": {
                            "id": md.department.category.id,
                            "name": md.department.category.name
                        } if md.department.category else None
                    }
                }
                for md in m.departments
            ]
        }
        for m in members
    ]


@router.delete("/members")
def delete_member(id: int = Query(None), db: Session = Depends(get_db)):
    """Delete a member or all members if id=all"""
    if id is None:
        raise HTTPException(status_code=400, detail="Member ID is required")

    member = db.query(Member).filter(Member.id == id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    db.delete(member)
    db.commit()

    return {"success": True}


@router.delete("/members/purge")
def purge_all_members(db: Session = Depends(get_db)):
    """Delete all member submissions"""
    count = db.query(Member).count()
    db.query(MemberDepartment).delete()
    db.query(Member).delete()
    db.commit()

    return {"success": True, "deleted": count}


@router.get("/members/lookup")
def lookup_member_by_phone(phone: str = Query(...), db: Session = Depends(get_db)):
    """Lookup a member by phone number"""
    # Normalize phone - remove spaces and common formatting
    normalized = phone.strip().replace(" ", "").replace("-", "")

    # Try exact match first
    member = db.query(Member).filter(Member.phone == phone).first()

    # Try normalized match
    if not member:
        members = db.query(Member).all()
        for m in members:
            m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
            if m_normalized == normalized:
                member = m
                break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    return {
        "id": member.id,
        "fullName": member.full_name,
        "phone": member.phone
    }


@router.get("/members/{member_id}")
def get_member_by_id(member_id: int, db: Session = Depends(get_db)):
    """Get a single member by ID with their departments"""
    member = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department)
    ).filter(Member.id == member_id).first()

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    return {
        "id": member.id,
        "fullName": member.full_name,
        "phone": member.phone,
        "email": member.email,
        "address": member.address,
        "createdAt": member.created_at.isoformat() if member.created_at else None,
        "departments": [
            {
                "id": md.id,
                "departmentId": md.department_id,
                "department": {
                    "id": md.department.id,
                    "name": md.department.name
                }
            }
            for md in member.departments
        ]
    }


@router.put("/members/{member_id}")
def update_member(member_id: int, data: dict, source: Optional[str] = Query(None), db: Session = Depends(get_db)):
    """Update a member's information and department selections"""
    if source != "desk":
        check_selections_locked(db)
        # While a new selection cycle is open, members must not edit the LIVE
        # (current-year) assignments — they pick for the new year on their
        # dashboard instead. Desk/admin can still edit the live set.
        _camp = _campaign_state(db)
        if _camp["open"] and _camp["year"]:
            raise HTTPException(
                status_code=409,
                detail=f"Selection for {_camp['year']} is open — choose your departments for {_camp['year']} on your dashboard. Your current departments stay as they are until results are published.")

    member = db.query(Member).filter(Member.id == member_id).first()

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Update basic info
    if "full_name" in data:
        member.full_name = _title_case_name(data["full_name"])
    if "email" in data:
        member.email = data["email"]
    if "address" in data:
        member.address = data["address"]

    # Update departments if provided
    if "selected_departments" in data:
        selected = data["selected_departments"]

        # Validate max departments
        max_setting = db.query(Settings).filter(Settings.key == "maxDepartments").first()
        max_departments = int(max_setting.value) if max_setting else 3

        if len(selected) > max_departments:
            raise HTTPException(
                status_code=400,
                detail=f"You can only select up to {max_departments} departments"
            )

        # Validate per-category limits
        departments = db.query(Department).options(
            joinedload(Department.category)
        ).filter(Department.id.in_(selected)).all()

        category_selections: Dict[int, list] = {}
        for dept in departments:
            if dept.category_id:
                if dept.category_id not in category_selections:
                    category_selections[dept.category_id] = []
                category_selections[dept.category_id].append(dept.id)

        for category_id, selected_dept_ids in category_selections.items():
            category = db.query(Category).filter(Category.id == category_id).first()
            max_allowed = category.max_selections if category else 1
            if len(selected_dept_ids) > max_allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"You can only select up to {max_allowed} department(s) from '{category.name}'"
                )

        # Get existing department associations with their statuses
        existing_mds = db.query(MemberDepartment).filter(
            MemberDepartment.member_id == member_id
        ).all()

        # Build a map of existing department_id -> MemberDepartment for status preservation
        existing_map = {md.department_id: md for md in existing_mds}
        existing_dept_ids = set(existing_map.keys())
        new_dept_ids = set(selected)

        # Departments to remove (in existing but not in new selection)
        to_remove = existing_dept_ids - new_dept_ids
        # Departments to add (in new selection but not existing)
        to_add = new_dept_ids - existing_dept_ids
        # Departments to keep (in both) - preserve their status
        to_keep = existing_dept_ids & new_dept_ids

        # Delete only the removed departments
        if to_remove:
            db.query(MemberDepartment).filter(
                MemberDepartment.member_id == member_id,
                MemberDepartment.department_id.in_(to_remove)
            ).delete(synchronize_session=False)

        # Create new associations only for newly added departments (with pending status)
        for dept_id in to_add:
            md = MemberDepartment(
                member_id=member_id,
                department_id=dept_id,
                source="member",
                status="pending"
            )
            db.add(md)

    db.commit()

    return {"success": True, "memberId": member_id}


# ============ SETTINGS ============

@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    """Get all settings as key-value pairs"""
    settings = db.query(Settings).all()
    return {s.key: s.value for s in settings}


@router.put("/settings")
def update_setting(data: SettingUpdate, request: Request = None, db: Session = Depends(get_db)):
    """Update or create a setting"""
    if not data.key or data.value is None:
        raise HTTPException(status_code=400, detail="Key and value are required")

    setting = db.query(Settings).filter(Settings.key == data.key).first()
    if setting:
        setting.value = str(data.value)
    else:
        setting = Settings(key=data.key, value=str(data.value))
        db.add(setting)

    # Don't log password values
    safe_value = "****" if "password" in data.key.lower() else str(data.value)
    if request:
        _log_admin_action(request, db, "update_settings", "settings", None, f"Updated {data.key} = {safe_value}")
    db.commit()

    return {"success": True}


# ============ SUBMIT ============

@router.post("/submit")
def submit_form(data: MemberSubmission, request: Request, source: Optional[str] = Query(None), db: Session = Depends(get_db)):
    """Submit member department selection form"""
    if source != "desk":
        check_selections_locked(db)

    # Validate required fields
    if not data.full_name or not data.phone or not data.address:
        raise HTTPException(status_code=400, detail="Full name, phone, and address are required")

    # Validate phone format (10 digits)
    if not validate_phone(data.phone):
        raise HTTPException(status_code=400, detail="Phone number must be 10 digits (e.g., 0711234456)")

    if not data.selected_departments or len(data.selected_departments) == 0:
        raise HTTPException(status_code=400, detail="Please select at least one department")

    # Check max departments limit
    max_setting = db.query(Settings).filter(Settings.key == "maxDepartments").first()
    max_departments = int(max_setting.value) if max_setting else 3

    if len(data.selected_departments) > max_departments:
        raise HTTPException(
            status_code=400,
            detail=f"You can only select up to {max_departments} departments"
        )

    # Check per-category selection limits
    departments = db.query(Department).options(
        joinedload(Department.category)
    ).filter(
        Department.id.in_(data.selected_departments)
    ).all()

    # Count selections per category
    category_selections: Dict[int, list] = {}
    for dept in departments:
        if dept.category_id:
            if dept.category_id not in category_selections:
                category_selections[dept.category_id] = []
            category_selections[dept.category_id].append(dept.id)

    # Validate against each category's max_selections
    for category_id, selected_dept_ids in category_selections.items():
        category = db.query(Category).filter(Category.id == category_id).first()
        max_allowed = category.max_selections if category else 1
        if len(selected_dept_ids) > max_allowed:
            raise HTTPException(
                status_code=400,
                detail=f"You can only select up to {max_allowed} department(s) from '{category.name}'"
            )

    # Create member
    member = Member(
        full_name=_title_case_name(data.full_name),
        phone=data.phone,
        email=data.email or "",
        address=data.address
    )
    db.add(member)
    db.flush()

    # Create member-department associations
    dept_names = [d.name for d in departments]
    for dept_id in data.selected_departments:
        md = MemberDepartment(member_id=member.id, department_id=dept_id)
        db.add(md)

    _log_member_action(request, db, member, "submit_selection", "member", member.id,
        f"Selected {len(data.selected_departments)} dept(s): {', '.join(dept_names)}")
    db.commit()
    db.refresh(member)

    return {"success": True, "memberId": member.id}


# ============ SEED ============

@router.api_route("/seed", methods=["GET", "POST"])
def seed_database(db: Session = Depends(get_db)):
    """Initialize database with default data"""
    # Check if already seeded
    existing = db.query(Settings).first()
    if existing:
        return {"message": "Database already seeded", "seeded": False}

    # Create default settings
    db.add(Settings(key="maxDepartments", value="3"))
    db.add(Settings(key="adminPassword", value="admin123"))
    db.add(Settings(key="deskPassword", value="desk123"))
    db.add(Settings(key="resultsPublished", value="false"))
    db.add(Settings(key="publishedAt", value=""))
    db.add(Settings(key="appealWindowOpen", value="false"))
    db.add(Settings(key="selectionYear", value="2026"))

    # Create categories with departments
    music = Category(name="Music Ministry")
    db.add(music)
    db.flush()
    db.add(Department(name="Choir", category_id=music.id))
    db.add(Department(name="Praise Team", category_id=music.id))
    db.add(Department(name="Sound & Media", category_id=music.id))

    children = Category(name="Children's Ministry")
    db.add(children)
    db.flush()
    db.add(Department(name="Sunday School Teachers", category_id=children.id))
    db.add(Department(name="Nursery", category_id=children.id))

    outreach = Category(name="Outreach")
    db.add(outreach)
    db.flush()
    db.add(Department(name="Evangelism Team", category_id=outreach.id))
    db.add(Department(name="Community Service", category_id=outreach.id))

    # Create uncategorized departments
    db.add(Department(name="Ushering"))
    db.add(Department(name="Prayer Team"))
    db.add(Department(name="Hospitality"))

    db.commit()

    return {"message": "Database seeded successfully", "seeded": True}


# ============ STATS ============

@router.get("/stats/departments")
def get_department_stats(db: Session = Depends(get_db)):
    """Get member count per department, grouped by category"""
    # Get all departments with their member counts
    departments = db.query(Department).options(
        joinedload(Department.category)
    ).all()

    # Count members per department
    dept_counts = {}
    member_depts = db.query(MemberDepartment).all()
    for md in member_depts:
        dept_counts[md.department_id] = dept_counts.get(md.department_id, 0) + 1

    # Group by category
    categories_data = {}
    uncategorized = []

    for dept in departments:
        count = dept_counts.get(dept.id, 0)
        dept_info = {
            "id": dept.id,
            "name": dept.name,
            "memberCount": count
        }

        if dept.category_id:
            if dept.category_id not in categories_data:
                categories_data[dept.category_id] = {
                    "id": dept.category.id,
                    "name": dept.category.name,
                    "departments": []
                }
            categories_data[dept.category_id]["departments"].append(dept_info)
        else:
            uncategorized.append(dept_info)

    # Sort departments by member count (descending)
    for cat_id in categories_data:
        categories_data[cat_id]["departments"].sort(key=lambda x: x["memberCount"], reverse=True)
    uncategorized.sort(key=lambda x: x["memberCount"], reverse=True)

    return {
        "categories": list(categories_data.values()),
        "uncategorized": uncategorized
    }


@router.get("/stats/departments/{department_id}")
def get_department_members(department_id: int, db: Session = Depends(get_db)):
    """Get all members who selected a specific department"""
    department = db.query(Department).filter(Department.id == department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")

    # Get members who selected this department
    member_depts = db.query(MemberDepartment).filter(
        MemberDepartment.department_id == department_id
    ).all()

    member_ids = [md.member_id for md in member_depts]
    members = db.query(Member).filter(Member.id.in_(member_ids)).order_by(Member.full_name).all()

    return {
        "department": {
            "id": department.id,
            "name": department.name,
            "categoryId": department.category_id
        },
        "members": [
            {
                "id": m.id,
                "fullName": m.full_name,
                "phone": m.phone,
                "email": m.email,
                "address": m.address
            }
            for m in members
        ],
        "totalCount": len(members)
    }


# ============ EXPORT ============

def sanitize_sheet_name(name: str) -> str:
    """Sanitize string for Excel sheet name"""
    # Remove invalid characters
    sanitized = re.sub(r'[\[\]:*?/\\]', '', name)
    # Limit to 31 characters
    return sanitized[:31]


@router.get("/export")
def export_data(
    type: str = Query("department"),
    approved_only: bool = Query(False),
    db: Session = Depends(get_db)
):
    """Export data to Excel file. Use approved_only=true to export only approved selections."""
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    today = datetime.now().strftime("%Y-%m-%d")
    suffix = "-approved" if approved_only else ""

    if type == "member":
        # Export by member
        ws = wb.active
        ws.title = "Members"

        # Get all departments for headers
        all_departments = db.query(Department).order_by(Department.name).all()
        dept_names = [d.name for d in all_departments]
        dept_ids = [d.id for d in all_departments]

        # Headers
        headers = ["Full Name", "Phone", "Email", "Address", "Submitted On"] + dept_names
        for col, header in enumerate(headers, 1):
            ws.cell(row=1, column=col, value=header)

        # Get all members
        members = db.query(Member).options(
            joinedload(Member.departments)
        ).order_by(Member.created_at.desc()).all()

        for row, member in enumerate(members, 2):
            ws.cell(row=row, column=1, value=member.full_name)
            ws.cell(row=row, column=2, value=member.phone)
            ws.cell(row=row, column=3, value=member.email)
            ws.cell(row=row, column=4, value=member.address)
            ws.cell(row=row, column=5, value=member.created_at.strftime("%Y-%m-%d %H:%M") if member.created_at else "")

            # Filter by status if approved_only
            if approved_only:
                member_dept_ids = {md.department_id for md in member.departments if md.status == "approved"}
            else:
                member_dept_ids = {md.department_id for md in member.departments}

            for i, dept_id in enumerate(dept_ids):
                ws.cell(row=row, column=6 + i, value="Yes" if dept_id in member_dept_ids else "")

        # Set column widths
        for col in range(1, len(headers) + 1):
            ws.column_dimensions[get_column_letter(col)].width = 15

        # Summary sheet
        ws_summary = wb.create_sheet("Summary")
        ws_summary.cell(row=1, column=1, value="Department")
        ws_summary.cell(row=1, column=2, value="Member Count")

        for row, dept in enumerate(all_departments, 2):
            if approved_only:
                count = db.query(MemberDepartment).filter(
                    MemberDepartment.department_id == dept.id,
                    MemberDepartment.status == "approved"
                ).count()
            else:
                count = db.query(MemberDepartment).filter(MemberDepartment.department_id == dept.id).count()
            ws_summary.cell(row=row, column=1, value=dept.name)
            ws_summary.cell(row=row, column=2, value=count)

        filename = f"members-report{suffix}-{today}.xlsx"

    else:
        # Export by department
        departments = db.query(Department).options(
            joinedload(Department.category),
            joinedload(Department.member_departments).joinedload(MemberDepartment.member)
        ).order_by(Department.name).all()

        # Summary sheet
        ws = wb.active
        ws.title = "Summary"
        ws.cell(row=1, column=1, value="Department")
        ws.cell(row=1, column=2, value="Category")
        ws.cell(row=1, column=3, value="Member Count")

        for row, dept in enumerate(departments, 2):
            if approved_only:
                filtered_mds = [md for md in dept.member_departments if md.status == "approved"]
            else:
                filtered_mds = dept.member_departments
            ws.cell(row=row, column=1, value=dept.name)
            ws.cell(row=row, column=2, value=dept.category.name if dept.category else "Uncategorized")
            ws.cell(row=row, column=3, value=len(filtered_mds))

        # One sheet per department
        for dept in departments:
            if approved_only:
                filtered_mds = [md for md in dept.member_departments if md.status == "approved"]
            else:
                filtered_mds = dept.member_departments

            sheet_name = sanitize_sheet_name(dept.name)
            ws_dept = wb.create_sheet(sheet_name)

            # Header info
            ws_dept.cell(row=1, column=1, value="Department:")
            ws_dept.cell(row=1, column=2, value=dept.name)
            ws_dept.cell(row=2, column=1, value="Category:")
            ws_dept.cell(row=2, column=2, value=dept.category.name if dept.category else "Uncategorized")
            ws_dept.cell(row=3, column=1, value="Total Members:")
            ws_dept.cell(row=3, column=2, value=len(filtered_mds))

            # Column headers
            ws_dept.cell(row=5, column=1, value="Full Name")
            ws_dept.cell(row=5, column=2, value="Phone")
            ws_dept.cell(row=5, column=3, value="Email")
            ws_dept.cell(row=5, column=4, value="Address")
            ws_dept.cell(row=5, column=5, value="Submitted On")

            # Members
            for row, md in enumerate(filtered_mds, 6):
                ws_dept.cell(row=row, column=1, value=md.member.full_name)
                ws_dept.cell(row=row, column=2, value=md.member.phone)
                ws_dept.cell(row=row, column=3, value=md.member.email)
                ws_dept.cell(row=row, column=4, value=md.member.address)
                ws_dept.cell(row=row, column=5, value=md.member.created_at.strftime("%Y-%m-%d %H:%M") if md.member.created_at else "")

            # Set column widths
            for col in range(1, 6):
                ws_dept.column_dimensions[get_column_letter(col)].width = 20

        filename = f"departments-report{suffix}-{today}.xlsx"

    # Save to BytesIO
    output = BytesIO()
    wb.save(output)
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ============ ADMIN APPROVAL ENDPOINTS ============

@router.get("/admin/reviews")
def get_all_reviews(db: Session = Depends(get_db)):
    """Get all members with their department selections for review"""
    members = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department).joinedload(Department.category)
    ).order_by(Member.created_at.desc()).all()

    result = []
    for m in members:
        selections = []
        for md in m.departments:
            selections.append({
                "id": md.id,
                "member_id": md.member_id,
                "department_id": md.department_id,
                "department_name": md.department.name,
                "category_name": md.department.category.name if md.department.category else None,
                "source": md.source or "member",
                "status": md.status or "pending",
                "admin_note": md.admin_note,
                "created_at": md.created_at.isoformat() if md.created_at else None,
                "status_changed_at": md.status_changed_at.isoformat() if md.status_changed_at else None,
                "replaced_by_id": md.replaced_by_id
            })

        result.append({
            "id": m.id,
            "full_name": m.full_name,
            "phone": m.phone,
            "email": m.email,
            "address": m.address,
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "selections": selections
        })

    return result


@router.put("/admin/reviews/{member_department_id}")
def update_review_status(
    member_department_id: int,
    data: ReviewStatusUpdate,
    request: Request = None,
    db: Session = Depends(get_db)
):
    """Approve or reject a single department selection"""
    md = db.query(MemberDepartment).options(
        joinedload(MemberDepartment.member),
        joinedload(MemberDepartment.department).joinedload(Department.category)
    ).filter(MemberDepartment.id == member_department_id).first()
    if not md:
        raise HTTPException(status_code=404, detail="Selection not found")

    if data.status not in ["approved", "rejected"]:
        raise HTTPException(status_code=400, detail="Status must be 'approved' or 'rejected'")

    md.status = data.status
    md.admin_note = data.admin_note
    md.status_changed_at = datetime.now()
    action = "review_approve" if data.status == "approved" else "review_reject"
    db.commit()

    # Status change might add or remove from approved bucket; resync.
    api_sync = _sync_member_departments_to_central(md.member_id, db)
    if request:
        log_msg = f"{'Approved' if data.status == 'approved' else 'Rejected'} {md.member.full_name} for {md.department.name}"
        if api_sync["attempted"]:
            log_msg += f" (central: {'synced ' + str(api_sync['department_count']) + ' depts' if api_sync['ok'] else 'failed - ' + (api_sync['error'] or '?')})"
        _log_admin_action(request, db, action, "member_department", member_department_id, log_msg)
        db.commit()

    # Dispatch notification
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        event_type = EventType.MEMBER_APPROVED if data.status == "approved" else EventType.MEMBER_REJECTED
        dispatch_event(db, event_type, {
            "member_id": md.member.id,
            "member_name": md.member.full_name,
            "member_email": md.member.email,
            "department_name": md.department.name,
            "category_name": md.department.category.name if md.department.category else None,
            "admin_note": data.admin_note,
            "idem_scope": str(member_department_id),
        })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    return {"success": True, "id": member_department_id, "status": data.status, "api_sync": api_sync}


@router.post("/admin/reviews/{member_department_id}/replace")
def replace_department(
    member_department_id: int,
    data: ReplaceDepartmentRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    """Replace a selection with a different department (reject original, create admin-assigned)"""
    md = db.query(MemberDepartment).filter(MemberDepartment.id == member_department_id).first()
    if not md:
        raise HTTPException(status_code=404, detail="Selection not found")

    # Check new department exists
    new_dept = db.query(Department).filter(Department.id == data.new_department_id).first()
    if not new_dept:
        raise HTTPException(status_code=404, detail="New department not found")

    # Reject the original
    md.status = "rejected"
    md.admin_note = data.admin_note or f"Replaced with {new_dept.name}"
    md.status_changed_at = datetime.now()

    # Create new admin-assigned selection
    new_md = MemberDepartment(
        member_id=md.member_id,
        department_id=data.new_department_id,
        source="admin",
        status="approved",
        admin_note=f"Replacement for {md.department.name}",
        status_changed_at=datetime.now()
    )
    db.add(new_md)
    db.flush()

    # Link original to replacement
    md.replaced_by_id = new_md.id
    db.commit()

    _log_admin_action(request, db, "replace_department", "member_department", member_department_id,
                      f"Replaced '{md.department.name}' with '{new_dept.name}' for member #{md.member_id}")
    db.commit()

    return {"success": True, "original_id": member_department_id, "new_id": new_md.id}


@router.post("/admin/members")
def admin_create_member(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Admin: create a new member without requiring department selections"""
    full_name = _title_case_name((data.get("full_name") or "").strip())
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip()
    address = (data.get("address") or "").strip()

    if not full_name or not phone:
        raise HTTPException(status_code=400, detail="Full name and phone are required")

    # Validate phone format (10 digits)
    if not validate_phone(phone):
        raise HTTPException(status_code=400, detail="Phone number must be 10 digits (e.g., 0711234456)")

    # Check if member with same phone and name already exists
    existing = db.query(Member).filter(
        Member.phone == phone,
        func.lower(Member.full_name) == full_name.lower()
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="A member with this name and phone already exists")

    member = Member(
        full_name=full_name,
        phone=phone,
        email=email,
        address=address
    )
    db.add(member)
    db.commit()
    db.refresh(member)

    if request:
        _log_admin_action(request, db, "create_member", "member", member.id, f"Created member '{member.full_name}' ({member.phone})")
        db.commit()

    return {
        "id": member.id,
        "fullName": member.full_name,
        "phone": member.phone,
        "email": member.email,
        "address": member.address
    }


@router.put("/admin/members/{member_id}")
def admin_update_member(member_id: int, data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Admin: update a member's personal details (name, phone, email, address).
    If the member is linked to a central rfm-database record, the same changes
    are propagated up so the central directory stays in sync. Local saves
    always succeed even if the API push fails (e.g. central DB unreachable);
    failure is reported in the response so admin knows."""
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Capture before-state so we know what actually changed
    before = {
        "full_name": member.full_name,
        "phone": member.phone,
        "email": member.email or "",
        "address": member.address or "",
    }

    if "full_name" in data and data["full_name"].strip():
        member.full_name = _title_case_name(data["full_name"].strip())
    if "phone" in data and data["phone"].strip():
        # Check for phone conflict
        existing = db.query(Member).filter(Member.phone == data["phone"].strip(), Member.id != member_id).first()
        if existing:
            # Allow shared phones (family members)
            pass
        member.phone = data["phone"].strip()
    if "email" in data:
        member.email = (data["email"] or "").strip()
    if "address" in data:
        member.address = (data["address"] or "").strip()

    db.commit()
    db.refresh(member)

    # ---- Central DB propagation ----
    # Only attempt when the member is linked AND integration is on. Build the
    # PATCH payload from fields that actually changed; fall through with
    # api_push details so the UI can show "✓ also synced to central" or
    # surface failures without blocking the local save.
    api_push = {"attempted": False, "ok": False, "fields": [], "error": None}
    try:
        if member.external_member_id and _rfm.is_enabled(db) and _rfm.is_configured(db):
            payload = {}
            if before["full_name"] != member.full_name:
                first, last = _rfm.derive_first_last_from_full(member.full_name)
                if first:
                    payload["first_name"] = first
                if last:
                    payload["last_name"] = last
            if before["phone"] != member.phone:
                canonical = _rfm.to_sa_canonical_mobile(member.phone or "")
                if canonical:
                    payload["phone"] = canonical
                # If new phone isn't a valid SA mobile we silently skip the push
                # for that field — local save still happened.
            if before["email"] != (member.email or ""):
                v = (member.email or "").strip()
                if not v:
                    # Allow clearing — but only push if the request actually
                    # sent an empty string (vs not sending the field at all).
                    if "email" in data:
                        payload["email"] = ""
                elif "@" in v and "." in v.split("@")[-1]:
                    payload["email"] = v
            if before["address"] != (member.address or ""):
                # Local has a single string; the API splits across 4 fields.
                # We just push the whole thing into physical_address since we
                # don't have structured suburb/city/postal from the local UI.
                payload["physical_address"] = member.address or ""

            if payload:
                api_push["attempted"] = True
                api_push["fields"] = list(payload.keys())
                push_result = _rfm.update_member(member.external_member_id, payload, db=db)
                api_push["ok"] = push_result.ok
                if not push_result.ok:
                    api_push["error"] = push_result.error
    except Exception as exc:
        api_push["error"] = f"unexpected: {exc}"

    if request:
        log_msg = f"Updated member '{member.full_name}'"
        if api_push["attempted"]:
            if api_push["ok"]:
                log_msg += f" (synced to central: {', '.join(api_push['fields'])})"
            else:
                log_msg += f" (central sync failed: {api_push['error']})"
        _log_admin_action(request, db, "update_member", "member", member_id, log_msg)
        db.commit()

    return {
        "id": member.id,
        "full_name": member.full_name,
        "phone": member.phone,
        "email": member.email,
        "address": member.address,
        "api_sync": api_push,
    }


@router.delete("/admin/members/{member_id}")
def admin_delete_member(member_id: int, request: Request = None, db: Session = Depends(get_db)):
    """Admin permanently deletes a member and all related records"""
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    member_name = member.full_name
    if request:
        _log_admin_action(request, db, "delete_member", "member", member_id, f"Permanently deleted member {member_name}")

    # Clear HOD references on departments
    db.query(Department).filter(Department.hod_member_id == member_id).update(
        {"hod_member_id": None}, synchronize_session=False
    )

    # Clear SET NULL references to avoid FK issues with SQLAlchemy
    from models import ServiceProgram, ServiceSchedule, Meeting, NotificationLog, PosterRequest
    db.query(ServiceProgram).filter(ServiceProgram.created_by_member_id == member_id).update(
        {"created_by_member_id": None}, synchronize_session=False
    )
    db.query(ServiceSchedule).filter(ServiceSchedule.service_manager_id == member_id).update(
        {"service_manager_id": None}, synchronize_session=False
    )
    db.query(Meeting).filter(Meeting.created_by_id == member_id).update(
        {"created_by_id": None}, synchronize_session=False
    )
    db.query(NotificationLog).filter(NotificationLog.recipient_id == member_id).update(
        {"recipient_id": None}, synchronize_session=False
    )
    db.query(PosterRequest).filter(PosterRequest.acknowledged_by_id == member_id).update(
        {"acknowledged_by_id": None}, synchronize_session=False
    )

    # Delete the member (CASCADE handles member_departments, appeals, meeting_rsvps, poster_requests)
    db.delete(member)
    db.commit()

    return {"success": True, "message": f"Member '{member_name}' has been permanently deleted"}


@router.post("/admin/members/{member_id}/assign")
def assign_department(
    member_id: int,
    data: AssignDepartmentRequest,
    request: Request = None,
    db: Session = Depends(get_db)
):
    """Admin assigns an additional department to a member"""
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    dept = db.query(Department).options(
        joinedload(Department.category)
    ).filter(Department.id == data.department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")

    # Check if already assigned
    existing = db.query(MemberDepartment).filter(
        MemberDepartment.member_id == member_id,
        MemberDepartment.department_id == data.department_id
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="Department already assigned to this member")

    # Create admin-assigned selection
    md = MemberDepartment(
        member_id=member_id,
        department_id=data.department_id,
        source="admin",
        status="approved",
        admin_note=data.admin_note,
        status_changed_at=datetime.now()
    )
    db.add(md)
    db.commit()
    db.refresh(md)

    # Propagate to central (best-effort) — admin-assigned == approved status
    api_sync = _sync_member_departments_to_central(member_id, db)
    if request:
        log_msg = f"Assigned {dept.name} to {member.full_name}"
        if api_sync["attempted"]:
            log_msg += f" (central: {'synced ' + str(api_sync['department_count']) + ' depts' if api_sync['ok'] else 'failed - ' + (api_sync['error'] or '?')})"
            if api_sync["skipped_unlinked"]:
                log_msg += f"; {api_sync['skipped_unlinked']} dept(s) not yet linked"
        _log_admin_action(request, db, "assign_department", "member", member_id, log_msg)
        db.commit()

    # Dispatch notification
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        dispatch_event(db, EventType.DEPARTMENT_ASSIGNED, {
            "member_id": member.id,
            "member_name": member.full_name,
            "member_email": member.email,
            "department_name": dept.name,
            "category_name": dept.category.name if dept.category else None,
            "admin_note": data.admin_note,
            "idem_scope": str(md.id),
        })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    return {"success": True, "id": md.id, "api_sync": api_sync}


@router.post("/admin/reviews/bulk-approve")
def bulk_approve_pending(request: Request = None, db: Session = Depends(get_db)):
    """Approve all pending selections (including null status from before workflow)"""
    count = db.query(MemberDepartment).filter(
        or_(MemberDepartment.status == "pending", MemberDepartment.status.is_(None))
    ).update({
        MemberDepartment.status: "approved",
        MemberDepartment.status_changed_at: datetime.now()
    }, synchronize_session='fetch')
    if request:
        _log_admin_action(request, db, "bulk_approve", "member_department", None, f"Bulk approved {count} pending selections")
    db.commit()

    return {"success": True, "approved_count": count}


# ============ LEADERSHIP ROLES ============

@router.get("/admin/members/{member_id}/leadership-roles")
def get_member_leadership_roles(member_id: int, db: Session = Depends(get_db)):
    """Get leadership roles for a member"""
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    roles = []
    if member.leadership_roles:
        try:
            roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
        except (ValueError, TypeError):
            roles = []

    # Check if member is HOD of any department
    hod_depts = db.query(Department).filter(_leads_dept_filter(member_id)).all()
    is_hod = len(hod_depts) > 0

    return {
        "member_id": member_id,
        "roles": roles,
        "is_hod": is_hod,
        "hod_departments": [{"id": d.id, "name": d.name} for d in hod_depts]
    }


@router.put("/admin/members/{member_id}/leadership-roles")
def update_member_leadership_roles(
    member_id: int,
    roles: List[str] = Body(..., embed=True),
    request: Request = None,
    db: Session = Depends(get_db)
):
    """Update leadership roles for a member (deacon, elder, etc.)"""
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Validate roles
    valid_roles = ["pastor", "deacon", "elder", "service_manager", "admin", "dr", "mr", "mrs"]  # HOD is derived from departments
    invalid = [r for r in roles if r not in valid_roles]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Invalid roles: {invalid}. Valid roles are: {valid_roles}")

    if request:
        _log_admin_action(request, db, "update_leadership_roles", "member", member_id,
            f"Updated roles for {member.full_name}: {', '.join(roles) if roles else 'none'}")
    member.leadership_roles = json.dumps(roles) if roles else None
    db.commit()

    return {"success": True, "roles": roles}


@router.get("/admin/leadership-roles")
def get_all_leadership_roles(db: Session = Depends(get_db)):
    """Get all members with their leadership roles for management"""
    members = db.query(Member).all()

    result = []
    for member in members:
        roles = []
        if member.leadership_roles:
            try:
                roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
            except (ValueError, TypeError):
                roles = []

        # Check if member is HOD
        hod_depts = db.query(Department).filter(_leads_dept_filter(member.id)).all()
        if hod_depts:
            roles = ["hod"] + roles  # leader or vice → HOD role, shown first

        result.append({
            "id": member.id,
            "full_name": member.full_name,
            "phone": member.phone,
            "email": member.email,
            "roles": roles,
            "hod_departments": [{"id": d.id, "name": d.name} for d in hod_depts]
        })

    # Sort by name
    result.sort(key=lambda x: x["full_name"])

    return {"members": result}


# ============ PUBLISH ENDPOINTS ============

@router.get("/admin/preview")
def preview_publish(db: Session = Depends(get_db)):
    """Preview what members will see after publishing"""
    members = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department)
    ).all()

    # Include null status as "pending" (for records created before approval workflow)
    pending_count = db.query(MemberDepartment).filter(
        or_(MemberDepartment.status == "pending", MemberDepartment.status.is_(None))
    ).count()
    total_approved = db.query(MemberDepartment).filter(MemberDepartment.status == "approved").count()

    members_preview = []
    for m in members:
        approved_depts = [
            md.department.name
            for md in m.departments
            if md.status == "approved"
        ]
        if approved_depts:
            members_preview.append({
                "id": m.id,
                "full_name": m.full_name,
                "phone": m.phone,
                "approved_departments": approved_depts
            })

    return {
        "total_members": len(members_preview),
        "total_approved_assignments": total_approved,
        "pending_count": pending_count,
        "members_preview": members_preview
    }


@router.post("/admin/publish")
def publish_results(request: Request = None, db: Session = Depends(get_db)):
    """Publish results - make approved selections visible to members"""
    if request:
        _log_admin_action(request, db, "publish_results", "settings", None, "Published department selection results")
    now = datetime.now().isoformat()

    # Update resultsPublished setting
    setting = db.query(Settings).filter(Settings.key == "resultsPublished").first()
    if setting:
        setting.value = "true"
    else:
        db.add(Settings(key="resultsPublished", value="true"))

    # Update publishedAt
    pub_setting = db.query(Settings).filter(Settings.key == "publishedAt").first()
    if pub_setting:
        pub_setting.value = now
    else:
        db.add(Settings(key="publishedAt", value=now))

    db.commit()

    # Dispatch notification to all members with approved selections
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        # Get all members with at least one approved selection
        members_with_approved = db.query(Member).join(MemberDepartment).filter(
            MemberDepartment.status == "approved"
        ).distinct().all()

        # Get year
        year_setting = db.query(Settings).filter(Settings.key == "selectionYear").first()
        year = year_setting.value if year_setting else "2026"

        # Build recipients list
        recipients = [
            {"id": m.id, "email": m.email, "phone": m.phone}
            for m in members_with_approved
            if m.email  # Only include members with email
        ]

        if recipients:
            dispatch_event(db, EventType.RESULTS_PUBLISHED, {
                "year": year,
                "idem_scope": str(year),
                "recipients": recipients
            })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    return {"success": True, "published_at": now}


@router.post("/admin/unpublish")
def unpublish_results(request: Request = None, db: Session = Depends(get_db)):
    """Unpublish results - hide from members"""
    if request:
        _log_admin_action(request, db, "unpublish_results", "settings", None, "Unpublished department selection results")
    setting = db.query(Settings).filter(Settings.key == "resultsPublished").first()
    if setting:
        setting.value = "false"
    db.commit()

    return {"success": True}


# ============ YEAR-STAMPED DEPARTMENT SELECTION (new cycle + history) ============
#
# `member_departments` stays the single LIVE operational set. A new cycle (e.g.
# 2027) is built and reviewed in `department_selections` WITHOUT touching the
# live set; on publish, the approved rows for the campaign year are swapped into
# `member_departments` (and the outgoing year is snapshotted as history).

SELECTION_CAMPAIGN_YEAR_KEY = "selectionCampaignYear"
SELECTION_CAMPAIGN_OPEN_KEY = "selectionCampaignOpen"
# "In review": selections are locked (members can no longer pick) while admins
# approve, but results are NOT yet published. A middle phase between open and
# published. Cleared when a cycle is (re)opened or published.
SELECTION_REVIEW_STARTED_KEY = "selectionReviewStarted"


def _get_setting_value(db: Session, key: str, default: str = "") -> str:
    row = db.query(Settings).filter(Settings.key == key).first()
    return row.value if (row and row.value is not None) else default


def _set_setting_value(db: Session, key: str, value: str) -> None:
    row = db.query(Settings).filter(Settings.key == key).first()
    if row:
        row.value = value
    else:
        db.add(Settings(key=key, value=value))


def _current_live_year(db: Session) -> int:
    try:
        return int(_get_setting_value(db, "selectionYear", "2026") or "2026")
    except (ValueError, TypeError):
        return 2026


def _campaign_state(db: Session) -> dict:
    open_ = _get_setting_value(db, SELECTION_CAMPAIGN_OPEN_KEY, "false") == "true"
    review = _get_setting_value(db, SELECTION_REVIEW_STARTED_KEY, "false") == "true"
    try:
        year = int(_get_setting_value(db, SELECTION_CAMPAIGN_YEAR_KEY, "") or 0) or None
    except (ValueError, TypeError):
        year = None
    # Phase: members may pick only while "selecting"; "review" means locked for
    # approval, not yet published; "published" means this year's campaign went
    # live (it IS the current live year and the cycle is closed) — nothing more
    # to set up or publish; "idle" means no cycle running.
    live_year = _current_live_year(db)
    published = bool(year and not open_ and not review and year == live_year)
    if published:
        phase = "published"
    elif open_:
        phase = "selecting"
    elif review:
        phase = "review"
    else:
        phase = "idle"
    return {"open": open_, "year": year, "review": review, "phase": phase,
            "published": published, "live_year": live_year}


def _validate_department_choice(db: Session, dept_ids: list) -> list:
    """Shared maxDepartments + per-category validation (mirrors submit_form)."""
    max_setting = db.query(Settings).filter(Settings.key == "maxDepartments").first()
    max_departments = int(max_setting.value) if (max_setting and max_setting.value) else 3
    if len(dept_ids) > max_departments:
        raise HTTPException(status_code=400, detail=f"You can only select up to {max_departments} departments")
    depts = db.query(Department).options(joinedload(Department.category)).filter(Department.id.in_(dept_ids)).all()
    if len(depts) != len(set(dept_ids)):
        raise HTTPException(status_code=400, detail="One or more selected departments don't exist")
    dropped = [d.name for d in depts if not d.is_active]
    if dropped:
        raise HTTPException(status_code=400,
                            detail=f"These departments are no longer available: {', '.join(dropped)}")
    admin_only = [d.name for d in depts if not d.public_selectable]
    if admin_only:
        raise HTTPException(status_code=400,
                            detail=f"These departments are assigned by the admin team, not self-selected: {', '.join(admin_only)}")
    category_selections: Dict[int, list] = {}
    for d in depts:
        if d.category_id:
            category_selections.setdefault(d.category_id, []).append(d.id)
    for category_id, selected in category_selections.items():
        category = db.query(Category).filter(Category.id == category_id).first()
        max_allowed = category.max_selections if category else 1
        if len(selected) > max_allowed:
            raise HTTPException(
                status_code=400,
                detail=f"You can only select up to {max_allowed} department(s) from '{category.name if category else ''}'")
    return depts


def _upsert_selection(db: Session, year: int, member_id: int, department_id: int, *,
                      source: str, status: str, admin_note: Optional[str] = None) -> DepartmentSelection:
    """Find-or-create a (member, department, year) selection row (respects the
    unique constraint) and set its status/source."""
    row = db.query(DepartmentSelection).filter(
        DepartmentSelection.member_id == member_id,
        DepartmentSelection.department_id == department_id,
        DepartmentSelection.year == year,
    ).first()
    if row:
        row.status = status
        row.source = source
        if admin_note is not None:
            row.admin_note = admin_note
        row.status_changed_at = datetime.now()
        return row
    row = DepartmentSelection(year=year, member_id=member_id, department_id=department_id,
                              source=source, status=status, admin_note=admin_note,
                              status_changed_at=datetime.now())
    db.add(row)
    db.flush()
    return row


def _upsert_department_leadership(db: Session, year: int, department_id: int,
                                  leader_member_id, vice_member_id):
    """Find-or-create a (department, year) leadership history row and set its
    leader + vice. Used at publish to snapshot each year's leadership so past
    years stay viewable."""
    row = db.query(DepartmentLeadership).filter(
        DepartmentLeadership.department_id == department_id,
        DepartmentLeadership.year == year,
    ).first()
    if row:
        row.leader_member_id = leader_member_id
        row.vice_member_id = vice_member_id
        return row
    row = DepartmentLeadership(year=year, department_id=department_id,
                               leader_member_id=leader_member_id,
                               vice_member_id=vice_member_id)
    db.add(row)
    db.flush()
    return row


# ---- Member-facing ----

@router.get("/portal/selection")
def portal_selection(request: Request, db: Session = Depends(get_db)):
    """The member's own view during a selection cycle: their current (live)
    departments (read-only) + their draft picks for the campaign year."""
    member = _require_logged_in_member(request, db)
    state = _campaign_state(db)
    live = db.query(MemberDepartment).options(
        joinedload(MemberDepartment.department).joinedload(Department.category)
    ).filter(MemberDepartment.member_id == member.id, MemberDepartment.status == "approved").all()
    current = [{
        "department_id": md.department_id,
        "department_name": md.department.name,
        "category_name": md.department.category.name if md.department.category else None,
    } for md in live]
    my_selection = []
    if state["year"]:
        rows = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.department).joinedload(Department.category)
        ).filter(DepartmentSelection.member_id == member.id, DepartmentSelection.year == state["year"]).all()
        my_selection = [{
            "id": s.id, "department_id": s.department_id, "department_name": s.department.name,
            "category_name": s.department.category.name if s.department.category else None,
            "status": s.status or "pending", "source": s.source or "member", "admin_note": s.admin_note,
        } for s in rows]
    is_approved = any(s["status"] == "approved" for s in my_selection)
    return {
        "campaign_open": state["open"],
        "phase": state["phase"],              # selecting | review | idle
        "in_review": state["review"],         # locked for approval, not published
        "year": state["year"],
        "live_year": _current_live_year(db),
        "current_departments": current,
        "my_selection": my_selection,
        "is_approved": is_approved,           # locked for free editing once approved
        "has_selection": len(my_selection) > 0,
        "max_departments": int(_get_setting_value(db, "maxDepartments", "3") or 3),
    }


@router.post("/portal/selection")
def portal_selection_submit(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Member submits/updates their draft picks for the open campaign year.
    Writes ONLY to department_selections — the live set is never touched."""
    member = _require_logged_in_member(request, db)
    state = _campaign_state(db)
    if not state["open"] or not state["year"]:
        raise HTTPException(status_code=400, detail="Department selection isn't open right now.")
    year = state["year"]
    # Once a member's selection is approved it's locked — they must "request a
    # change" (reopen) before editing, so an approval can't be silently undone.
    already_approved = db.query(DepartmentSelection).filter(
        DepartmentSelection.member_id == member.id, DepartmentSelection.year == year,
        DepartmentSelection.status == "approved").count()
    if already_approved:
        raise HTTPException(
            status_code=409,
            detail=f"Your {year} selection has been approved. Tap “Request a change” to edit it.")
    try:
        dept_ids = [int(x) for x in (data.get("selected_departments") or [])]
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid department selection")
    depts = _apply_draft_selection(db, member.id, year, dept_ids)
    db.commit()
    _log_member_action(request, db, member, "submit_year_selection", "member", member.id,
                       f"Selected {len(depts)} dept(s) for {year}: {', '.join(d.name for d in depts)}")
    db.commit()
    return {"success": True, "year": year}


def _apply_draft_selection(db: Session, member_id: int, year: int, dept_ids: list):
    """Shared diff for a member's campaign-year draft (used by the member's own
    submit and the info desk submitting on their behalf): validate, remove
    dropped member-sourced picks (admin-added rows are kept), add new ones as
    pending. Returns the validated Department objects. Does NOT commit."""
    dept_ids = list(dict.fromkeys(int(x) for x in dept_ids))  # dedupe, keep order
    if not dept_ids:
        raise HTTPException(status_code=400, detail="Please select at least one department")
    depts = _validate_department_choice(db, dept_ids)
    existing = db.query(DepartmentSelection).filter(
        DepartmentSelection.member_id == member_id, DepartmentSelection.year == year).all()
    existing_map = {s.department_id: s for s in existing}
    new_set = set(dept_ids)
    for did, s in existing_map.items():
        if did not in new_set and (s.source or "member") == "member":
            db.delete(s)
    for did in dept_ids:
        if did not in existing_map:
            db.add(DepartmentSelection(year=year, member_id=member_id, department_id=did,
                                       source="member", status="pending"))
    return depts


@router.post("/portal/selection/reopen")
def portal_selection_reopen(request: Request, db: Session = Depends(get_db)):
    """Member petitions to change an already-approved selection: reopens their
    approved campaign picks back to pending so they (and the admin) can revise
    them. Only affects the member's own rows; never touches the live set."""
    member = _require_logged_in_member(request, db)
    state = _campaign_state(db)
    if not state["open"] or not state["year"]:
        raise HTTPException(status_code=400, detail="Department selection isn't open right now.")
    rows = db.query(DepartmentSelection).filter(
        DepartmentSelection.member_id == member.id, DepartmentSelection.year == state["year"],
        DepartmentSelection.status == "approved").all()
    for s in rows:
        s.status = "pending"
        s.admin_note = ((s.admin_note + " · ") if s.admin_note else "") + "Change requested by member"
        s.status_changed_at = datetime.now()
    db.commit()
    _log_member_action(request, db, member, "reopen_year_selection", "member", member.id,
                       f"Requested a change to their {state['year']} selection ({len(rows)} reopened)")
    db.commit()
    return {"success": True, "reopened": len(rows)}


@router.get("/portal/selection/history")
def portal_selection_history(request: Request, db: Session = Depends(get_db)):
    """The member's approved department service, grouped by year."""
    member = _require_logged_in_member(request, db)
    rows = db.query(DepartmentSelection).options(joinedload(DepartmentSelection.department)).filter(
        DepartmentSelection.member_id == member.id, DepartmentSelection.status == "approved"
    ).order_by(DepartmentSelection.year.desc()).all()
    by_year: Dict[int, list] = {}
    for s in rows:
        by_year.setdefault(s.year, []).append(s.department.name)
    history = [{"year": y, "departments": sorted(names)} for y, names in sorted(by_year.items(), reverse=True)]
    return {"history": history, "live_year": _current_live_year(db)}


# ---- Info desk: select on a member's behalf (central-first) ----

def _require_desk_or_admin(request: Request, db: Session):
    """Allow the info desk (desk cookie) OR an admin. Returns the acting admin
    member when it's an admin, else None (the desk has no member identity)."""
    from routers.pages import is_desk_authenticated, is_authenticated, get_admin_identity
    if is_desk_authenticated(request):
        return None
    if is_authenticated(request):
        identity = get_admin_identity(request)
        if identity and identity.get("member_id"):
            return db.query(Member).filter(Member.id == identity["member_id"]).first()
    raise HTTPException(status_code=401, detail="Info desk or admin access required")


@router.get("/desk/members/search")
def desk_members_search(request: Request, q: str = Query(..., min_length=2), db: Session = Depends(get_db)):
    """Member search for the info desk, CENTRAL-FIRST.

    rfm-database is the source of truth, so when it's enabled we search the
    central directory and return each person's external_member_id plus the
    local_member_id if we already mirror them. When central is off/unconfigured
    (e.g. local dev), we fall back to searching the local members table so the
    desk still works."""
    _require_desk_or_admin(request, db)
    central_on = _rfm.is_enabled(db) and _rfm.is_configured(db)
    results = []
    if central_on:
        tokens = _rfm._significant_name_tokens(q)
        phone_norm = _rfm.normalise_phone(q)
        if phone_norm and len(phone_norm) >= 6 and phone_norm not in tokens:
            tokens.append(phone_norm)
        if not tokens:
            tokens = [q.strip()]
        # Map already-linked externals to local ids in one pass.
        linked = {m.external_member_id: m.id for m in db.query(Member).filter(
            Member.external_member_id.isnot(None)).all()}
        seen = set()
        for token in tokens:
            r = _rfm.search_members(search=token, page=1, size=50, db=db)
            if not r.ok or not r.data:
                continue
            items = r.data if isinstance(r.data, list) else (r.data.get("data") or [])
            for item in items:
                ext_id = item.get("id")
                if not ext_id or ext_id in seen:
                    continue
                seen.add(ext_id)
                results.append({
                    "external_member_id": ext_id,
                    "local_member_id": linked.get(ext_id),
                    "full_name": _rfm.fullname_from_member(item),
                    "phone": _rfm._clean_phone_for_display(item.get("phone")) or item.get("phone") or "",
                    "email": item.get("email") or "",
                    "_score": _rfm.name_match_score(q, item),
                })
        results.sort(key=lambda r: (-r.get("_score", 0), (r.get("full_name") or "").lower()))
        return {"source": "central", "query": q, "results": results}

    # Local fallback
    ql = q.strip().lower()
    qdigits = re.sub(r"\D", "", q)
    for m in db.query(Member).all():
        name = (m.full_name or "").lower()
        phone_digits = re.sub(r"\D", "", m.phone or "")
        if ql in name or (qdigits and qdigits in phone_digits):
            results.append({
                "external_member_id": m.external_member_id,
                "local_member_id": m.id,
                "full_name": m.full_name,
                "phone": m.phone or "",
                "email": m.email or "",
            })
    results.sort(key=lambda r: (r.get("full_name") or "").lower())
    return {"source": "local", "query": q, "results": results[:50]}


@router.post("/desk/members/resolve")
def desk_members_resolve(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Find-or-create the LOCAL member row for a central member the desk picked.
    Returns the local member_id to act on. For the local-fallback case the desk
    already has a local_member_id and won't call this."""
    _require_desk_or_admin(request, db)
    external_id = (data.get("external_member_id") or "").strip()
    if external_id:
        existing = db.query(Member).filter(Member.external_member_id == external_id).first()
        if existing:
            return {"member_id": existing.id, "created": False}
        if not (_rfm.is_enabled(db) and _rfm.is_configured(db)):
            raise HTTPException(status_code=400, detail="Central directory is not available")
        member = _create_local_member_from_external(db, external_id, data.get("phone"))
        db.commit()
        return {"member_id": member.id, "created": True}
    # No external id — a local member id must be supplied.
    mid = data.get("member_id")
    m = db.query(Member).filter(Member.id == mid).first() if mid else None
    if not m:
        raise HTTPException(status_code=404, detail="Member not found")
    return {"member_id": m.id, "created": False}


def _member_selection_view(db: Session, member: "Member") -> dict:
    """Campaign-selection view for one member (desk mirror of portal_selection)."""
    state = _campaign_state(db)
    live = db.query(MemberDepartment).options(
        joinedload(MemberDepartment.department).joinedload(Department.category)
    ).filter(MemberDepartment.member_id == member.id, MemberDepartment.status == "approved").all()
    current = [{"department_id": md.department_id, "department_name": md.department.name,
                "category_name": md.department.category.name if md.department.category else None}
               for md in live]
    my_selection = []
    if state["year"]:
        rows = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.department).joinedload(Department.category)
        ).filter(DepartmentSelection.member_id == member.id, DepartmentSelection.year == state["year"]).all()
        my_selection = [{
            "id": s.id, "department_id": s.department_id, "department_name": s.department.name,
            "category_name": s.department.category.name if s.department.category else None,
            "status": s.status or "pending", "source": s.source or "member", "admin_note": s.admin_note,
        } for s in rows]
    is_approved = any(s["status"] == "approved" for s in my_selection)
    return {
        "campaign_open": state["open"], "year": state["year"], "live_year": _current_live_year(db),
        "member": {"id": member.id, "full_name": member.full_name, "phone": member.phone},
        "current_departments": current, "my_selection": my_selection,
        "is_approved": is_approved, "has_selection": len(my_selection) > 0,
        "max_departments": int(_get_setting_value(db, "maxDepartments", "3") or 3),
    }


@router.get("/desk/selection")
def desk_selection_get(request: Request, member_id: int = Query(...), db: Session = Depends(get_db)):
    """The campaign-selection view for a member, for the info desk."""
    _require_desk_or_admin(request, db)
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    return _member_selection_view(db, member)


@router.post("/desk/selection")
def desk_selection_submit(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Info desk records a member's campaign-year draft picks on their behalf.
    Writes ONLY to department_selections — the live set is never touched."""
    acting = _require_desk_or_admin(request, db)
    member = db.query(Member).filter(Member.id == data.get("member_id")).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    state = _campaign_state(db)
    if not state["open"] or not state["year"]:
        raise HTTPException(status_code=400, detail="Department selection isn't open right now.")
    year = state["year"]
    already_approved = db.query(DepartmentSelection).filter(
        DepartmentSelection.member_id == member.id, DepartmentSelection.year == year,
        DepartmentSelection.status == "approved").count()
    if already_approved:
        raise HTTPException(
            status_code=409,
            detail=f"{member.full_name}'s {year} selection is already approved — ask an admin to reopen it to change it.")
    try:
        dept_ids = [int(x) for x in (data.get("selected_departments") or [])]
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid department selection")
    depts = _apply_draft_selection(db, member.id, year, dept_ids)
    db.commit()
    who = acting.full_name if acting else "Info desk"
    _log_admin_action(request, db, "desk_year_selection", "member", member.id,
                      f"{who} selected {len(depts)} dept(s) for {member.full_name} ({year}): "
                      f"{', '.join(d.name for d in depts)}")
    db.commit()
    return {"success": True, "year": year, "member_id": member.id}


# ---- Admin: campaign controls, progress, review ----

@router.get("/admin/selection/state")
def admin_selection_state(request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    return {
        "campaign_open": state["open"],
        "campaign_year": state["year"],
        "phase": state["phase"],
        "review": state["review"],
        "live_year": _current_live_year(db),
        "published_at": _get_setting_value(db, "publishedAt", ""),
        "publish_request": _publish_request_state(db),
    }


@router.post("/admin/selection/campaign")
def admin_selection_campaign(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Open/close the selection cycle and set its year."""
    _require_committee_or_admin(request, db)
    if data.get("year"):
        try:
            _set_setting_value(db, SELECTION_CAMPAIGN_YEAR_KEY, str(int(data["year"])))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="year must be a number")
    if "open" in data:
        opening = bool(data.get("open"))
        _set_setting_value(db, SELECTION_CAMPAIGN_OPEN_KEY, "true" if opening else "false")
        # Opening (or reopening) a cycle always returns it to the selecting phase.
        if opening:
            _set_setting_value(db, SELECTION_REVIEW_STARTED_KEY, "false")
    db.commit()
    state = _campaign_state(db)
    _log_admin_action(request, db, "selection_campaign_update", "settings", None,
                      f"Campaign year={state['year']} open={state['open']}")
    db.commit()
    return {"success": True, "campaign_open": state["open"], "campaign_year": state["year"],
            "phase": state["phase"]}


@router.post("/admin/selection/start-approval")
def admin_selection_start_approval(request: Request = None, db: Session = Depends(get_db)):
    """Lock the cycle for approval: members can no longer select, but results are
    NOT published yet. Moves the campaign from 'selecting' to 'review'."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    if not state["year"]:
        raise HTTPException(status_code=400, detail="No campaign to lock")
    _set_setting_value(db, SELECTION_CAMPAIGN_OPEN_KEY, "false")
    _set_setting_value(db, SELECTION_REVIEW_STARTED_KEY, "true")
    db.commit()
    _log_admin_action(request, db, "selection_start_approval", "settings", None,
                      f"Locked campaign {state['year']} for approval (no more selections)")
    db.commit()
    state = _campaign_state(db)
    return {"success": True, "phase": state["phase"], "campaign_year": state["year"]}


@router.get("/admin/selection/progress")
def admin_selection_progress(request: Request, db: Session = Depends(get_db)):
    """Who has selected + per-department counts for the campaign year."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    total_members = db.query(Member).count()
    year = state["year"]
    if not year:
        return {"year": None, "members_selected": 0, "total_members": total_members,
                "pending": 0, "approved": 0, "rejected": 0, "by_department": []}
    rows = db.query(DepartmentSelection).filter(DepartmentSelection.year == year).all()
    from collections import defaultdict
    dcount = defaultdict(lambda: {"pending": 0, "approved": 0, "rejected": 0})
    pending = approved = rejected = 0
    for r in rows:
        st = r.status or "pending"
        if st not in dcount[r.department_id]:
            st = "pending"
        dcount[r.department_id][st] += 1
        if st == "approved":
            approved += 1
        elif st == "rejected":
            rejected += 1
        else:
            pending += 1

    # Include EVERY active department (even with zero joins so far) plus any
    # department that has selections, so the stats read as a complete roster.
    all_depts = db.query(Department).all()
    dmeta = {d.id: d for d in all_depts}
    dept_ids = {d.id for d in all_depts if d.is_active} | set(dcount.keys())
    by_department = []
    for did in dept_ids:
        d = dmeta.get(did)
        c = dcount.get(did, {"pending": 0, "approved": 0, "rejected": 0})
        joined = c["approved"] + c["pending"] + c["rejected"]
        by_department.append({
            "department_id": did,
            "department_name": d.name if d else "?",
            "public": bool(d.public_selectable) if d else True,
            "is_active": bool(d.is_active) if d else False,
            "joined": joined,
            **c,
        })
    # Most-subscribed first, then name.
    by_department.sort(key=lambda x: (-(x["joined"]), x["department_name"].lower()))

    public_depts = sum(1 for d in all_depts if d.is_active and d.public_selectable)
    admin_only_depts = sum(1 for d in all_depts if d.is_active and not d.public_selectable)
    return {
        "year": year,
        "campaign_open": state["open"],
        "members_selected": len({r.member_id for r in rows}),
        "total_members": total_members,
        "pending": pending, "approved": approved, "rejected": rejected,
        "public_departments": public_depts,
        "admin_only_departments": admin_only_depts,
        "by_department": by_department,
    }


@router.get("/admin/selection/reviews")
def admin_selection_reviews(request: Request, db: Session = Depends(get_db)):
    """Per-member selections for the campaign year (for approve/reject/replace)."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    year = state["year"]
    if not year:
        return []
    rows = db.query(DepartmentSelection).options(
        joinedload(DepartmentSelection.department).joinedload(Department.category),
        joinedload(DepartmentSelection.member),
    ).filter(DepartmentSelection.year == year).all()
    by_member: Dict[int, dict] = {}
    for s in rows:
        m = s.member
        entry = by_member.setdefault(m.id, {
            "id": m.id, "full_name": m.full_name, "phone": m.phone, "email": m.email, "selections": []})
        entry["selections"].append({
            "id": s.id, "member_id": s.member_id, "department_id": s.department_id,
            "department_name": s.department.name,
            "category_name": s.department.category.name if s.department.category else None,
            "source": s.source or "member", "status": s.status or "pending", "admin_note": s.admin_note,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "status_changed_at": s.status_changed_at.isoformat() if s.status_changed_at else None,
            "replaced_by_id": s.replaced_by_id,
        })
    return list(by_member.values())


@router.get("/admin/selection/member-search")
def admin_selection_member_search(q: str = Query(...), request: Request = None,
                                  db: Session = Depends(get_db)):
    """Search EVERY member by name or phone and return each with their
    campaign-year selections (an empty list if they haven't selected). Lets an
    admin pull up anyone — including people who selected nothing — to view and
    approve/reject or assign a department."""
    _require_committee_or_admin(request, db)
    q = (q or "").strip()
    if len(q) < 2:
        return {"year": _campaign_state(db)["year"], "members": []}
    year = _campaign_state(db)["year"]
    like = f"%{q}%"
    conds = [Member.full_name.ilike(like)]
    digits = re.sub(r"\D", "", q)
    if digits:
        conds.append(Member.phone.ilike(f"%{digits}%"))
    members = db.query(Member).filter(or_(*conds)).order_by(Member.full_name).limit(25).all()
    if not members:
        return {"year": year, "members": []}

    member_ids = [m.id for m in members]
    sel_by_member: Dict[int, list] = {}
    if year:
        rows = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.department).joinedload(Department.category),
        ).filter(
            DepartmentSelection.year == year,
            DepartmentSelection.member_id.in_(member_ids),
        ).all()
        for s in rows:
            sel_by_member.setdefault(s.member_id, []).append({
                "id": s.id, "member_id": s.member_id, "department_id": s.department_id,
                "department_name": s.department.name,
                "category_name": s.department.category.name if s.department.category else None,
                "source": s.source or "member", "status": s.status or "pending",
                "admin_note": s.admin_note,
            })

    order = {"pending": 0, "approved": 1, "rejected": 2}
    out = []
    for m in members:
        sels = sel_by_member.get(m.id, [])
        sels.sort(key=lambda x: (order.get(x["status"], 3), x["department_name"]))
        out.append({
            "id": m.id, "full_name": m.full_name, "phone": m.phone,
            "email": m.email, "selections": sels,
        })
    return {"year": year, "members": out}


@router.get("/admin/selection/export")
def admin_selection_export(request: Request = None, db: Session = Depends(get_db)):
    """Download the open campaign as an Excel workbook: a Summary sheet plus one
    worksheet per department listing everyone who selected it (status + source)."""
    _require_committee_or_admin(request, db)
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from collections import defaultdict

    state = _campaign_state(db)
    year = state["year"]

    rows = []
    if year:
        rows = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.member),
            joinedload(DepartmentSelection.department).joinedload(Department.category),
        ).filter(DepartmentSelection.year == year).all()

    by_dept: Dict[int, list] = defaultdict(list)
    for s in rows:
        by_dept[s.department_id].append(s)

    # Every active department + any department that has selections, so the book
    # reads as a complete roster. Alphabetical.
    all_depts = db.query(Department).options(joinedload(Department.category)).all()
    dmeta = {d.id: d for d in all_depts}
    dept_ids = sorted(
        {d.id for d in all_depts if d.is_active} | set(by_dept.keys()),
        key=lambda i: (dmeta[i].name.lower() if i in dmeta else ""),
    )

    status_order = {"pending": 0, "approved": 1, "rejected": 2}
    wb = Workbook()
    bold = Font(bold=True)

    # --- Summary sheet ---
    ws = wb.active
    ws.title = "Summary"
    ws.append([f"Campaign {year or '—'} — department selections"])
    ws["A1"].font = bold
    ws.append([])
    summary_headers = ["Department", "Category", "Joined", "Approved", "Pending", "Rejected"]
    ws.append(summary_headers)
    for c in range(1, len(summary_headers) + 1):
        ws.cell(row=3, column=c).font = bold
    for did in dept_ids:
        d = dmeta.get(did)
        sels = by_dept.get(did, [])
        counts = {"approved": 0, "pending": 0, "rejected": 0}
        for s in sels:
            st = s.status or "pending"
            counts[st if st in counts else "pending"] += 1
        ws.append([
            d.name if d else "?",
            d.category.name if (d and d.category) else "Uncategorized",
            len(sels), counts["approved"], counts["pending"], counts["rejected"],
        ])
    for col, width in zip("ABCDEF", (30, 22, 10, 12, 10, 10)):
        ws.column_dimensions[col].width = width

    # --- One sheet per department ---
    used_names = set()
    for did in dept_ids:
        d = dmeta.get(did)
        base = sanitize_sheet_name(d.name if d else f"Dept {did}") or f"Dept {did}"
        name = base
        n = 2
        while name.lower() in used_names:  # keep sheet names unique
            suffix = f" ({n})"
            name = base[:31 - len(suffix)] + suffix
            n += 1
        used_names.add(name.lower())
        wsd = wb.create_sheet(name)

        wsd.append([d.name if d else "?"])
        wsd["A1"].font = bold
        wsd.append([f"Category: {d.category.name if (d and d.category) else 'Uncategorized'}"])
        sels = sorted(
            by_dept.get(did, []),
            key=lambda s: (status_order.get(s.status or "pending", 3),
                           (s.member.full_name if s.member else "")),
        )
        wsd.append([f"Total who selected: {len(sels)}"])
        wsd.append([])
        cols = ["Full Name", "Phone"]
        wsd.append(cols)
        hdr_row = wsd.max_row
        for c in range(1, len(cols) + 1):
            wsd.cell(row=hdr_row, column=c).font = bold
        if sels:
            for s in sels:
                m = s.member
                wsd.append([
                    m.full_name if m else "",
                    m.phone if m else "",
                ])
        else:
            wsd.append(["No selections yet"])
        for col, width in zip("AB", (30, 18)):
            wsd.column_dimensions[col].width = width

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    today = datetime.now().strftime("%Y-%m-%d")
    filename = f"campaign-{year or 'draft'}-selections-{today}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _leadership_report_data(db: Session, year: Optional[int] = None) -> dict:
    """Shared source for the leadership PDF + spreadsheet: each active department
    with its leader, vice and approved members. Defaults to the current live
    year (Department.hod/vice + live roster); a past year is read from the
    leadership + selection history snapshots. Both exports use this so they can
    never diverge."""
    live_year = _current_live_year(db)
    camp = _campaign_state(db)
    # A campaign is "in progress" (not yet published) while it's open for
    # selection OR locked for approval/review — in BOTH phases the cross-check
    # must show the campaign-year DRAFT, not the outgoing live year. Once
    # published, neither flag is set, so we fall back to the live structure.
    in_progress = bool(camp.get("open") or camp.get("review"))
    camp_year = camp["year"] if in_progress else None
    # Default (no explicit year): the in-progress campaign draft; else live.
    yr = year or camp_year or live_year
    draft = (camp_year is not None and yr == camp_year)

    def _person(m):
        return {"name": m.full_name, "phone": m.phone or ""} if m else None

    rows = []
    if draft:
        # What publishing <yr> WILL make live: the staged (incoming) leader/vice,
        # falling back to the current one where nothing is staged, and the
        # approved <yr> campaign picks as members. This is what admins must
        # cross-check BEFORE publishing — not the outgoing year's live roster.
        depts = db.query(Department).options(
            joinedload(Department.hod), joinedload(Department.vice),
            joinedload(Department.pending_hod), joinedload(Department.pending_vice),
        ).filter(Department.is_active == True).order_by(Department.name).all()  # noqa: E712
        sels = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.member)
        ).filter(DepartmentSelection.year == yr, DepartmentSelection.status == "approved").all()
        by_dept: Dict[int, list] = {}
        for s in sels:
            if s.member:
                by_dept.setdefault(s.department_id, []).append(s.member)
        for d in depts:
            leader = d.pending_hod or d.hod
            vice = d.pending_vice or d.vice
            lead_ids = {m.id for m in (leader, vice) if m}
            members = sorted(
                [_person(m) for m in by_dept.get(d.id, []) if m.id not in lead_ids],
                key=lambda x: (x["name"] or "").lower())
            rows.append({"department": d.name, "leader": _person(leader),
                         "vice": _person(vice), "members": members})
    elif yr == live_year:
        depts = db.query(Department).options(
            joinedload(Department.hod), joinedload(Department.vice),
            joinedload(Department.member_departments).joinedload(MemberDepartment.member),
        ).filter(Department.is_active == True).order_by(Department.name).all()  # noqa: E712
        for d in depts:
            lead_ids = {m.id for m in (d.hod, d.vice) if m}
            members = sorted(
                [_person(md.member) for md in d.member_departments
                 if (md.status or "") == "approved" and md.member and md.member.id not in lead_ids],
                key=lambda x: (x["name"] or "").lower())
            rows.append({"department": d.name, "leader": _person(d.hod),
                         "vice": _person(d.vice), "members": members})
    else:
        leadership = {l.department_id: l for l in db.query(DepartmentLeadership).options(
            joinedload(DepartmentLeadership.leader), joinedload(DepartmentLeadership.vice)
        ).filter(DepartmentLeadership.year == yr).all()}
        sels = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.member)
        ).filter(DepartmentSelection.year == yr, DepartmentSelection.status == "approved").all()
        by_dept: Dict[int, list] = {}
        for s in sels:
            if s.member:
                by_dept.setdefault(s.department_id, []).append(s.member)
        # Historical view: show every department that HAD leadership or members
        # that year, even if it has since been dropped (is_active=False), so a
        # past-year export matches what was snapshotted.
        dept_ids = set(leadership.keys()) | set(by_dept.keys())
        depts = (db.query(Department).filter(Department.id.in_(dept_ids))
                 .order_by(Department.name).all()) if dept_ids else []
        for d in depts:
            lead = leadership.get(d.id)
            leader = lead.leader if lead else None
            vice = lead.vice if lead else None
            lead_ids = {m.id for m in (leader, vice) if m}
            members = sorted(
                [_person(m) for m in by_dept.get(d.id, []) if m.id not in lead_ids],
                key=lambda x: (x["name"] or "").lower())
            rows.append({"department": d.name, "leader": _person(leader),
                         "vice": _person(vice), "members": members})
    return {"year": yr, "draft": draft, "departments": rows}


@router.get("/admin/leadership/export.xlsx")
def admin_leadership_export_xlsx(year: Optional[int] = Query(None),
                                 request: Request = None, db: Session = Depends(get_db)):
    """Download the department leadership structure (leader, vice, members) as a
    filter/sort-friendly spreadsheet: Year | Department | Role | Full Name | Phone."""
    _require_committee_or_admin(request, db)
    from openpyxl import Workbook
    from openpyxl.styles import Font
    data = _leadership_report_data(db, year)
    yr = data["year"]
    draft = data.get("draft")
    wb = Workbook()
    ws = wb.active
    ws.title = f"Leadership {yr}{' (draft)' if draft else ''}"[:31]
    ws.append(["Year", "Department", "Role", "Full Name", "Phone"])
    for c in range(1, 6):
        ws.cell(row=1, column=c).font = Font(bold=True)
    for d in data["departments"]:
        if d["leader"]:
            ws.append([yr, d["department"], "Leader", d["leader"]["name"], d["leader"]["phone"]])
        if d["vice"]:
            ws.append([yr, d["department"], "Vice-Leader", d["vice"]["name"], d["vice"]["phone"]])
        for m in d["members"]:
            ws.append([yr, d["department"], "Member", m["name"], m["phone"]])
    for col, width in zip("ABCDE", (8, 28, 14, 28, 16)):
        ws.column_dimensions[col].width = width
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    today = datetime.now().strftime("%Y-%m-%d")
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=leadership-{yr}{'-draft' if draft else ''}-{today}.xlsx"},
    )


@router.get("/admin/leadership/export.pdf")
def admin_leadership_export_pdf(year: Optional[int] = Query(None),
                                request: Request = None, db: Session = Depends(get_db)):
    """Download the department leadership structure as a formatted PDF: each
    department with its Leader and Vice-Leader highlighted (and distinct) and
    the full member list, with page breaks and page numbers."""
    _require_committee_or_admin(request, db)
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle, KeepTogether)

    data = _leadership_report_data(db, year)
    yr = data["year"]
    draft = data.get("draft")
    title = f"{yr} Department Leadership" + (" (draft)" if draft else "")
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=16 * mm, bottomMargin=16 * mm, title=title)
    styles = getSampleStyleSheet()
    h_dept = ParagraphStyle("hdept", parent=styles["Heading2"], spaceBefore=8, spaceAfter=2)
    story = [
        Paragraph(f"<b>{title}</b>", styles["Title"]),
        Paragraph(
            (f"<font color='#b45309'><b>Draft — not yet published.</b></font> " if draft else "")
            + f"Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} · "
            f"{len(data['departments'])} departments", styles["Normal"]),
        Spacer(1, 6 * mm),
    ]
    for d in data["departments"]:
        trows = [["Role", "Name", "Phone"]]
        if d["leader"]:
            trows.append(["Leader", d["leader"]["name"], d["leader"]["phone"]])
        if d["vice"]:
            trows.append(["Vice-Leader", d["vice"]["name"], d["vice"]["phone"]])
        for m in d["members"]:
            trows.append(["Member", m["name"], m["phone"]])
        if len(trows) == 1:
            trows.append(["—", "No one assigned yet", ""])
        t = Table(trows, colWidths=[32 * mm, 86 * mm, 40 * mm], repeatRows=1)
        tstyle = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d1d5db")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]
        r = 1
        if d["leader"]:
            tstyle += [("BACKGROUND", (0, r), (-1, r), colors.HexColor("#e0e7ff")),
                       ("FONTNAME", (0, r), (0, r), "Helvetica-Bold")]
            r += 1
        if d["vice"]:
            tstyle += [("BACKGROUND", (0, r), (-1, r), colors.HexColor("#ede9fe")),
                       ("FONTNAME", (0, r), (0, r), "Helvetica-Bold")]
        t.setStyle(TableStyle(tstyle))
        story.append(KeepTogether([Paragraph(d["department"], h_dept), t, Spacer(1, 4 * mm)]))

    def _page(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(A4[0] - 14 * mm, 8 * mm, f"Page {doc_.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_page, onLaterPages=_page)
    buf.seek(0)
    today = datetime.now().strftime("%Y-%m-%d")
    return StreamingResponse(
        buf, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=leadership-{yr}{'-draft' if draft else ''}-{today}.pdf"},
    )


@router.post("/admin/leadership/resend")
def admin_leadership_resend(request: Request = None, db: Session = Depends(get_db)):
    """Recovery resend of the published year's leader/vice congratulations and
    member outcome emails — e.g. when they were dropped because the notification
    routes weren't configured at publish time. Safe to run repeatedly: reuses
    the original idempotency keys, so anyone who already received the email is
    skipped by the notification service (no duplicates, no provider quota used).

    Sends until the provider's daily cap (100/day) is hit, then flags the year
    so the nightly job retries the remainder each morning until it's done."""
    _require_committee_or_admin(request, db)
    year = _current_live_year(db)
    _set_setting_value(db, "leadershipResendYear", str(year))
    _set_setting_value(db, "leadershipResendAttempts", "0")
    db.commit()

    summary = _resend_leadership_emails(db, year)
    _set_setting_value(db, "leadershipResendAttempts", "1")
    if summary["done"]:
        _set_setting_value(db, "leadershipResendYear", "")
    db.commit()

    _log_admin_action(request, db, "leadership_resend", "settings", None,
                      f"Resend {year}: ok={summary['ok']} failed={summary['failed']} "
                      f"rate_limited={summary['rate_limited']} done={summary['done']}")
    db.commit()
    return {**summary, "attempts": 1, "pending": not summary["done"]}


@router.get("/admin/leadership/resend/status")
def admin_leadership_resend_status(request: Request = None, db: Session = Depends(get_db)):
    """Is a leadership-email resend still working through the daily cap?"""
    _require_committee_or_admin(request, db)
    year_s = (_get_setting_value(db, "leadershipResendYear", "") or "").strip()
    attempts = _get_setting_value(db, "leadershipResendAttempts", "0") or "0"
    return {"pending": bool(year_s), "year": year_s or None, "attempts": int(attempts)}


@router.put("/admin/selection/reviews/{selection_id}")
def admin_selection_update_status(selection_id: int, data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Approve/reject a draft selection. Never touches the live set or central."""
    _require_committee_or_admin(request, db)
    s = db.query(DepartmentSelection).filter(DepartmentSelection.id == selection_id).first()
    if not s:
        raise HTTPException(status_code=404, detail="Selection not found")
    status = (data.get("status") or "").strip()
    if status not in ("approved", "rejected", "pending"):
        raise HTTPException(status_code=400, detail="status must be approved, rejected or pending")
    s.status = status
    if "admin_note" in data:
        s.admin_note = data.get("admin_note")
    s.status_changed_at = datetime.now()
    db.commit()
    _log_admin_action(request, db, "selection_review", "department_selection", s.id,
                      f"{status} member {s.member_id} dept {s.department_id} year {s.year}")
    db.commit()
    return {"success": True}


@router.post("/admin/selection/reviews/{selection_id}/replace")
def admin_selection_replace(selection_id: int, data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Reject a draft pick and add an admin replacement (approved), linked."""
    _require_committee_or_admin(request, db)
    s = db.query(DepartmentSelection).filter(DepartmentSelection.id == selection_id).first()
    if not s:
        raise HTTPException(status_code=404, detail="Selection not found")
    new_dept = db.query(Department).filter(Department.id == data.get("new_department_id")).first()
    if not new_dept:
        raise HTTPException(status_code=404, detail="New department not found")
    orig_name = s.department.name
    s.status = "rejected"
    s.admin_note = data.get("admin_note") or f"Replaced with {new_dept.name}"
    s.status_changed_at = datetime.now()
    new_s = _upsert_selection(db, s.year, s.member_id, new_dept.id,
                              source="admin", status="approved", admin_note=f"Replacement for {orig_name}")
    if new_s.id != s.id:
        s.replaced_by_id = new_s.id
    db.commit()
    _log_admin_action(request, db, "selection_replace", "department_selection", s.id,
                      f"Replaced dept {s.department_id} with {new_dept.id} for member {s.member_id} year {s.year}")
    db.commit()
    return {"success": True}


@router.post("/admin/selection/members/{member_id}/assign")
def admin_selection_assign(member_id: int, data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Admin adds an approved department to a member's draft for the campaign year."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    year = state["year"]
    if not year:
        raise HTTPException(status_code=400, detail="No active campaign year")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    dept = db.query(Department).filter(Department.id == data.get("department_id")).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    _upsert_selection(db, year, member_id, dept.id, source="admin", status="approved", admin_note=data.get("admin_note"))
    db.commit()
    _log_admin_action(request, db, "selection_assign", "department_selection", None,
                      f"Assigned {dept.name} to member {member_id} year {year}")
    db.commit()
    return {"success": True}


@router.post("/admin/selection/bulk-approve")
def admin_selection_bulk_approve(request: Request = None, db: Session = Depends(get_db)):
    """Approve every pending draft selection for the campaign year."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    year = state["year"]
    if not year:
        raise HTTPException(status_code=400, detail="No active campaign year")
    count = db.query(DepartmentSelection).filter(
        DepartmentSelection.year == year,
        or_(DepartmentSelection.status == "pending", DepartmentSelection.status.is_(None)),
    ).update({DepartmentSelection.status: "approved", DepartmentSelection.status_changed_at: datetime.now()},
             synchronize_session="fetch")
    db.commit()
    _log_admin_action(request, db, "selection_bulk_approve", "department_selection", None,
                      f"Bulk-approved {count} selections for {year}")
    db.commit()
    return {"approved": count}


@router.get("/admin/selection/publish-preview")
def admin_selection_publish_preview(request: Request, db: Session = Depends(get_db)):
    """What a publish would do: how many approved assignments move in, how many
    members currently serving would be cleared (fresh start)."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    year = state["year"]
    if not year:
        return {"year": None, "approved_assignments": 0, "members_in": 0, "members_cleared": 0}
    approved = db.query(DepartmentSelection).filter(
        DepartmentSelection.year == year, DepartmentSelection.status == "approved").all()
    members_in = {s.member_id for s in approved}
    live_member_ids = {row[0] for row in db.query(MemberDepartment.member_id).distinct().all()}
    return {
        "year": year,
        "approved_assignments": len(approved),
        "members_in": len(members_in),
        "members_cleared": len(live_member_ids - members_in),
        "outgoing_year": _current_live_year(db),
    }


# ── Two-person publish: one admin requests, a DIFFERENT admin approves ──
PUBLISH_REQ_BY_KEY = "publishRequestedBy"
PUBLISH_REQ_NAME_KEY = "publishRequestedByName"
PUBLISH_REQ_AT_KEY = "publishRequestedAt"
PUBLISH_REQ_YEAR_KEY = "publishRequestYear"


def _publish_request_state(db: Session):
    rid = _get_setting_value(db, PUBLISH_REQ_BY_KEY, "")
    if not rid:
        return None
    try:
        year = int(_get_setting_value(db, PUBLISH_REQ_YEAR_KEY, "") or 0) or None
    except (ValueError, TypeError):
        year = None
    return {
        "requested_by": rid,
        "requested_by_name": _get_setting_value(db, PUBLISH_REQ_NAME_KEY, ""),
        "requested_at": _get_setting_value(db, PUBLISH_REQ_AT_KEY, ""),
        "year": year,
    }


def _clear_publish_request(db: Session):
    for k in (PUBLISH_REQ_BY_KEY, PUBLISH_REQ_NAME_KEY, PUBLISH_REQ_AT_KEY, PUBLISH_REQ_YEAR_KEY):
        _set_setting_value(db, k, "")


def _identified_admin(request, db):
    """The acting admin as a Member — required for the two-person publish rule so
    we can tell requester and approver apart. Admins log in with their phone, so
    this is normally set; reject if it isn't."""
    actor = _require_committee_or_admin(request, db)
    if actor is None or getattr(actor, "id", None) is None:
        raise HTTPException(status_code=403,
                            detail="Publish approval needs an identified admin — please sign in with your phone number.")
    return actor


@router.post("/admin/selection/publish/request")
def admin_selection_publish_request(request: Request = None, db: Session = Depends(get_db)):
    """Step 1 of a two-person publish: an admin REQUESTS publication. Validates
    there's something to publish and records who asked — it does NOT go live. A
    DIFFERENT admin must approve. Cross-check the preview + the PDF/spreadsheet
    exports before approving."""
    actor = _identified_admin(request, db)
    state = _campaign_state(db)
    campaign_year = state["year"]
    if not campaign_year:
        raise HTTPException(status_code=400, detail="No active campaign year to publish")
    if state.get("published"):
        raise HTTPException(status_code=400,
                            detail=f"{campaign_year} is already published and live. "
                                   "Open a new cycle to publish a different year.")
    approved = db.query(DepartmentSelection).filter(
        DepartmentSelection.year == campaign_year, DepartmentSelection.status == "approved").count()
    if not approved:
        raise HTTPException(status_code=400,
                            detail="No approved selections for this year — approve some before publishing.")
    _set_setting_value(db, PUBLISH_REQ_BY_KEY, str(actor.id))
    _set_setting_value(db, PUBLISH_REQ_NAME_KEY, actor.full_name or "")
    _set_setting_value(db, PUBLISH_REQ_AT_KEY, datetime.now().isoformat())
    _set_setting_value(db, PUBLISH_REQ_YEAR_KEY, str(campaign_year))
    db.commit()
    _log_admin_action(request, db, "selection_publish_request", "settings", None,
                      f"Requested publish of {campaign_year} ({approved} approved) — awaiting a second admin")
    db.commit()
    return {"success": True, "status": "awaiting_approval",
            "requested_by_name": actor.full_name, "year": campaign_year, "approved": approved}


@router.post("/admin/selection/publish/cancel")
def admin_selection_publish_cancel(request: Request = None, db: Session = Depends(get_db)):
    """Withdraw a pending publish request."""
    _require_committee_or_admin(request, db)
    _clear_publish_request(db)
    db.commit()
    _log_admin_action(request, db, "selection_publish_cancel", "settings", None,
                      "Cancelled pending publish request")
    db.commit()
    return {"success": True}


@router.post("/admin/selection/publish/approve")
def admin_selection_publish_approve(request: Request = None,
                                    background_tasks: BackgroundTasks = None,
                                    db: Session = Depends(get_db)):
    """Step 2: a SECOND admin approves and it goes live. The approver must be a
    different admin than the requester (two-person rule)."""
    actor = _identified_admin(request, db)
    req = _publish_request_state(db)
    if not req:
        raise HTTPException(status_code=400,
                            detail="No publish request is pending — an admin must request publish first.")
    if str(req.get("requested_by")) == str(actor.id):
        raise HTTPException(status_code=403,
                            detail="A second admin must approve — the person who requested the publish cannot approve it.")
    state = _campaign_state(db)
    if req.get("year") and state["year"] and req["year"] != state["year"]:
        _clear_publish_request(db)
        db.commit()
        raise HTTPException(status_code=409,
                            detail="The campaign year changed since the request — request was cancelled. Please request publish again.")
    result = _execute_publish(request, db, background_tasks)
    _clear_publish_request(db)
    db.commit()
    result["approved_by_name"] = actor.full_name
    result["requested_by_name"] = req.get("requested_by_name", "")
    return result


def _execute_publish(request, db, background_tasks=None):
    """Finalize & publish the campaign year: snapshot the outgoing year as
    history, then REPLACE the live member_departments with the approved campaign
    selections (fresh start — non-participants are cleared). Titles are untouched.
    Idempotent for the same campaign year. Runs only after request+approve. The
    slow best-effort follow-up (central sync + emails) is deferred to a
    background task so this returns promptly."""
    _require_committee_or_admin(request, db)
    state = _campaign_state(db)
    campaign_year = state["year"]
    if not campaign_year:
        raise HTTPException(status_code=400, detail="No active campaign year to publish")
    outgoing_year = _current_live_year(db)

    approved = db.query(DepartmentSelection).filter(
        DepartmentSelection.year == campaign_year, DepartmentSelection.status == "approved").all()
    if not approved:
        raise HTTPException(status_code=400,
                            detail="No approved selections for this year — approve some before publishing.")

    # 1. Snapshot the current LIVE approved roster as the outgoing year's history
    #    (captures mid-year admin changes). Skipped when re-publishing the same year.
    if outgoing_year != campaign_year:
        live_rows = db.query(MemberDepartment).filter(MemberDepartment.status == "approved").all()
        for md in live_rows:
            _upsert_selection(db, outgoing_year, md.member_id, md.department_id,
                              source=md.source or "member", status="approved", admin_note=md.admin_note)
        # Snapshot the OUTGOING year's leadership (leader + vice per department)
        # into history before the new year's staged leaders are applied below.
        for dept in db.query(Department).all():
            if dept.hod_member_id or dept.vice_member_id:
                _upsert_department_leadership(db, outgoing_year, dept.id,
                                              dept.hod_member_id, dept.vice_member_id)
        db.flush()

    # 2. Who had a live assignment before (so we can re-sync cleared members too).
    prior_member_ids = {row[0] for row in db.query(MemberDepartment.member_id).distinct().all()}

    # 3. Replace the live set with the approved campaign selections (fresh start).
    db.query(MemberDepartment).delete(synchronize_session="fetch")
    new_member_ids = set()
    now = datetime.now()
    for s in approved:
        db.add(MemberDepartment(member_id=s.member_id, department_id=s.department_id,
                                source=s.source or "member", status="approved",
                                admin_note=s.admin_note, status_changed_at=now))
        new_member_ids.add(s.member_id)

    # 4. Apply any staged (incoming) leaders AND vices now the new year is going
    #    live, then clear the staging fields. Until this point the current
    #    leader/vice stayed on so their team visibility was undisturbed. Collect
    #    which departments changed (for central sync) and every appointed person
    #    (for congratulatory emails).
    hod_changes = 0
    leadership_changed_depts = []
    for dept in db.query(Department).filter(
        or_(Department.pending_hod_member_id.isnot(None),
            Department.pending_vice_member_id.isnot(None))
    ).all():
        changed = False
        if dept.pending_hod_member_id is not None and dept.hod_member_id != dept.pending_hod_member_id:
            dept.hod_member_id = dept.pending_hod_member_id
            changed = True
        if dept.pending_vice_member_id is not None and dept.vice_member_id != dept.pending_vice_member_id:
            dept.vice_member_id = dept.pending_vice_member_id
            changed = True
        dept.pending_hod_member_id = None
        dept.pending_vice_member_id = None
        if changed:
            hod_changes += 1
            leadership_changed_depts.append(dept.id)

    # Record the NEW (published) year's leadership into history too, so the
    # current year's leaders/vices are queryable alongside past years.
    for dept in db.query(Department).all():
        if dept.hod_member_id or dept.vice_member_id:
            _upsert_department_leadership(db, campaign_year, dept.id,
                                          dept.hod_member_id, dept.vice_member_id)

    # 5. Advance the live year, close the campaign, stamp publishedAt.
    _set_setting_value(db, "selectionYear", str(campaign_year))
    _set_setting_value(db, SELECTION_CAMPAIGN_OPEN_KEY, "false")
    _set_setting_value(db, SELECTION_REVIEW_STARTED_KEY, "false")  # cycle is done
    _set_setting_value(db, "publishedAt", now.isoformat())
    db.commit()

    # The authoritative swap is committed. The remaining work — central sync for
    # every affected member, plus outcome + congratulations emails — is slow
    # (one external call each) and best-effort, so it runs in the BACKGROUND.
    # Returning now means publish can't appear to "do nothing" because a gateway
    # timed the request out mid-sync.
    affected = sorted(prior_member_ids | new_member_ids)
    members_cleared = len(prior_member_ids - new_member_ids)
    _log_admin_action(request, db, "selection_publish", "settings", None,
                      f"Published {campaign_year}: {len(approved)} assignments across {len(new_member_ids)} members; "
                      f"snapshotted {outgoing_year}; {hod_changes} leadership changes; "
                      f"{len(affected)} members to sync + emails queued (background)")
    db.commit()

    side_args = (campaign_year, affected, list(leadership_changed_depts))
    if background_tasks is not None:
        background_tasks.add_task(_publish_side_effects, *side_args)
        side_effects = "processing"
    else:
        _publish_side_effects(*side_args)  # synchronous fallback (scripts/tests w/o bg)
        side_effects = "done"

    return {
        "success": True, "year": campaign_year,
        "assignments": len(approved), "members_in": len(new_member_ids),
        "members_cleared": members_cleared, "hod_changes": hod_changes,
        "side_effects": side_effects,
    }


def _leadership_email_jobs(db, year):
    """Build the publish-time email job list for `year`: one per member outcome
    (SELECTION_FINALIZED) and one per active department leader/vice
    (LEADER_APPOINTED). Each job is {event_type, data, recipient} with the
    data carrying the SAME `idem_scope` the publish path used, so a resend
    reproduces identical idempotency keys (no duplicate deliveries).
    Shared by _publish_side_effects and _resend_leadership_emails."""
    from notifications.events import EventType
    jobs = []

    # Member outcome emails (approved + not-approved).
    outcome_rows = db.query(DepartmentSelection).options(
        joinedload(DepartmentSelection.member),
        joinedload(DepartmentSelection.department),
    ).filter(DepartmentSelection.year == year,
             DepartmentSelection.status.in_(("approved", "rejected"))).all()
    by_member: Dict[int, dict] = {}
    for s in outcome_rows:
        if not s.member or not s.department:
            continue
        entry = by_member.setdefault(s.member_id, {"member": s.member, "approved": [], "rejected": []})
        if s.status == "approved":
            entry["approved"].append(s.department.name)
        else:
            entry["rejected"].append({"name": s.department.name, "note": s.admin_note or ""})
    for mid, entry in sorted(by_member.items()):
        member = entry["member"]
        if not getattr(member, "email", None):
            continue
        jobs.append({
            "event_type": EventType.SELECTION_FINALIZED,
            "data": {
                "year": str(year), "member_id": member.id,
                "member_name": member.full_name, "member_email": member.email,
                "member_phone": member.phone,
                "approved_departments": sorted(entry["approved"]),
                "rejected_items": sorted(entry["rejected"], key=lambda it: it["name"]),
                "idem_scope": f"finalized:{year}",
            },
            "recipient": {"id": member.id, "email": member.email,
                          "name": member.full_name, "phone": member.phone},
        })

    # Leader + vice congratulations (active departments only).
    for dept in db.query(Department).options(
        joinedload(Department.hod), joinedload(Department.vice)
    ).filter(Department.is_active == True).order_by(Department.id).all():  # noqa: E712
        for role, mem in (("leader", dept.hod), ("vice", dept.vice)):
            if not mem or not getattr(mem, "email", None):
                continue
            jobs.append({
                "event_type": EventType.LEADER_APPOINTED,
                "data": {
                    "member_id": mem.id, "member_name": mem.full_name,
                    "member_email": mem.email, "member_phone": mem.phone,
                    "department_name": dept.name, "role": role, "year": year,
                    "idem_scope": f"leader-appointed:{year}:{dept.id}:{mem.id}:{role}",
                },
                "recipient": {"id": mem.id, "email": mem.email,
                              "name": mem.full_name, "phone": mem.phone},
            })
    return jobs


def _resend_leadership_emails(db, year):
    """Recovery resend of the published year's leadership + outcome emails.

    Re-fires every job from _leadership_email_jobs with its original
    idempotency key. rfm-notify replays already-delivered ones for free (no
    duplicate, no provider quota) and actually sends the ones that were
    dropped. STOPS at the first provider rate-limit (the 100/day cap), leaving
    the remainder for the next daily pass. Never touches the publish swap.

    Returns {year, total, ok, failed, rate_limited, done}. `done` is True when
    the pass finished without hitting the cap (nothing left to retry tomorrow)."""
    from notifications.dispatcher import resend_email, is_rate_limit_error
    jobs = _leadership_email_jobs(db, year)
    ok = failed = rate_limited = 0
    hit_cap = False
    for job in jobs:
        success, error = resend_email(db, job["event_type"], job["data"], job["recipient"])
        if success:
            ok += 1
        elif is_rate_limit_error(error):
            rate_limited += 1
            hit_cap = True
            print(f"[LeadershipResend] {year}: daily cap reached after {ok} sent — "
                  f"stopping, will retry remainder tomorrow")
            break
        else:
            failed += 1
            print(f"[LeadershipResend] {year}: send failed ({job['event_type'].value} "
                  f"→ {job['recipient'].get('email')}): {error}")
    return {"year": year, "total": len(jobs), "ok": ok, "failed": failed,
            "rate_limited": rate_limited, "done": not hit_cap}


def _publish_side_effects(campaign_year, affected, changed_dept_ids):
    """Best-effort post-publish work on its OWN session (the request's is closed
    by the time a background task runs): central sync for affected members and
    changed departments, members' outcome emails, and leaders'/vices' congrats.
    Never raises — each piece is isolated so one failure can't stop the rest."""
    from database import SessionLocal
    from notifications.dispatcher import dispatch_event
    from notifications.events import EventType
    db = SessionLocal()
    try:
        for mid in affected:
            try:
                _sync_member_departments_to_central(mid, db)
            except Exception as e:
                print(f"[publish side-effects] central sync failed for member {mid}: {e}")
        for dept_id in changed_dept_ids:
            try:
                dept = db.query(Department).filter(Department.id == dept_id).first()
                if dept:
                    _push_department_leadership_to_central(dept, db)
            except Exception as e:
                print(f"[publish side-effects] leadership sync failed for dept {dept_id}: {e}")

        # Members' outcome + leaders'/vices' congrats. Built from the shared
        # job list so a later recovery resend reuses identical idempotency keys.
        # dispatch_event (not resend_email) so push fan-out still fires here.
        try:
            for job in _leadership_email_jobs(db, campaign_year):
                try:
                    dispatch_event(db, job["event_type"], job["data"],
                                   recipients=[job["recipient"]])
                except Exception as e:
                    print(f"[publish side-effects] email failed "
                          f"({job['event_type'].value} → {job['recipient'].get('email')}): {e}")
        except Exception as e:
            print(f"[publish side-effects] email step failed: {e}")
        db.commit()
    finally:
        db.close()


@router.get("/admin/members/{member_id}/service-history")
def admin_member_service_history(member_id: int, request: Request, db: Session = Depends(get_db)):
    """A member's approved department service, grouped by year (for admin profile)."""
    _require_committee_or_admin(request, db)
    rows = db.query(DepartmentSelection).options(joinedload(DepartmentSelection.department)).filter(
        DepartmentSelection.member_id == member_id, DepartmentSelection.status == "approved"
    ).order_by(DepartmentSelection.year.desc()).all()
    by_year: Dict[int, list] = {}
    for s in rows:
        by_year.setdefault(s.year, []).append(s.department.name)
    history = [{"year": y, "departments": sorted(names)} for y, names in sorted(by_year.items(), reverse=True)]
    return {"member_id": member_id, "history": history, "live_year": _current_live_year(db)}


# ============ MEMBER RESULTS ENDPOINT ============

@router.get("/results")
def get_member_results(phone: str = Query(...), db: Session = Depends(get_db)):
    """Lookup results by phone number - returns all members with that phone (for families)"""
    # Check if results are published
    pub_setting = db.query(Settings).filter(Settings.key == "resultsPublished").first()
    is_published = pub_setting and pub_setting.value == "true"

    # Check appeal window
    appeal_setting = db.query(Settings).filter(Settings.key == "appealWindowOpen").first()
    appeal_open = appeal_setting and appeal_setting.value == "true"

    # Get year
    year_setting = db.query(Settings).filter(Settings.key == "selectionYear").first()
    year = year_setting.value if year_setting else "2026"

    # Normalize phone
    normalized = phone.strip().replace(" ", "").replace("-", "")

    # Find ALL members with this phone number (family members)
    all_members = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department).joinedload(Department.category)
    ).all()

    matching_members = []
    for m in all_members:
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            matching_members.append(m)

    if not matching_members:
        return {
            "published": is_published,
            "appeal_window_open": appeal_open,
            "year": year,
            "members": [],
            "message": "No submission found for this phone number."
        }

    # Build member data with all their selections
    members_data = []
    for member in matching_members:
        # Get all department selections with full status info
        selections = []
        for md in member.departments:
            selections.append({
                "id": md.id,
                "department_id": md.department.id,
                "department_name": md.department.name,
                "category_name": md.department.category.name if md.department.category else None,
                "status": md.status or "pending",
                "source": md.source or "member",  # "member" or "admin"
                "admin_note": md.admin_note,
                "created_at": md.created_at.isoformat() if md.created_at else None
            })

        # Separate by status for convenience
        approved = [s for s in selections if s["status"] == "approved"]
        pending = [s for s in selections if s["status"] == "pending" or s["status"] is None]
        rejected = [s for s in selections if s["status"] == "rejected"]

        # Check for admin-added departments that haven't been accepted (source=admin)
        admin_added = [s for s in selections if s["source"] == "admin"]

        # Parse leadership roles
        member_leadership_roles = []
        if member.leadership_roles:
            try:
                member_leadership_roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
            except (ValueError, TypeError):
                member_leadership_roles = []

        is_hc_leader = db.query(HomeChurch).filter(HomeChurch.leader_member_id == member.id).count() > 0

        members_data.append({
            "id": member.id,
            "full_name": member.full_name,
            "email": member.email,
            "leadership_roles": member_leadership_roles,
            "all_selections": selections,
            "approved_departments": approved,
            "pending_departments": pending,
            "rejected_departments": rejected,
            "admin_added_departments": admin_added,
            "is_hc_leader": is_hc_leader,
        })

    return {
        "published": is_published,
        "appeal_window_open": appeal_open,
        "year": year,
        "members": members_data,
        "is_family": len(members_data) > 1
    }


@router.post("/results/accept/{member_department_id}")
def accept_admin_assignment(
    member_department_id: int,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Member accepts an admin-added department assignment"""
    # Find the member department
    md = db.query(MemberDepartment).options(
        joinedload(MemberDepartment.member)
    ).filter(MemberDepartment.id == member_department_id).first()

    if not md:
        raise HTTPException(status_code=404, detail="Selection not found")

    # Verify phone matches
    normalized_input = phone.strip().replace(" ", "").replace("-", "")
    normalized_member = md.member.phone.strip().replace(" ", "").replace("-", "")

    if normalized_input != normalized_member:
        raise HTTPException(status_code=403, detail="Phone number does not match")

    # Only allow accepting admin-added departments
    if md.source != "admin":
        raise HTTPException(status_code=400, detail="This selection was not added by admin")

    # Mark as accepted by updating source to "accepted" or adding a note
    md.admin_note = (md.admin_note or "") + " [Accepted by member]"
    md.status_changed_at = datetime.now()
    db.commit()

    _log_member_action(request, db, md.member, "accept_assignment", "member_department", member_department_id,
                       f"Accepted admin-assigned department")
    db.commit()

    return {"success": True, "message": "Department assignment accepted"}


# ============ APPEAL ENDPOINTS ============

@router.post("/appeals")
def submit_appeal(data: AppealCreate, request: Request, db: Session = Depends(get_db)):
    """Submit an appeal (public endpoint)"""
    # Check results are published
    pub_setting = db.query(Settings).filter(Settings.key == "resultsPublished").first()
    if not pub_setting or pub_setting.value != "true":
        raise HTTPException(status_code=400, detail="Results are not yet published")

    # Check appeal window is open
    appeal_setting = db.query(Settings).filter(Settings.key == "appealWindowOpen").first()
    if not appeal_setting or appeal_setting.value != "true":
        raise HTTPException(status_code=400, detail="Appeal window is currently closed")

    # Find member - by ID if provided (for families/info desk), otherwise by phone
    member = None
    if data.member_id:
        member = db.query(Member).filter(Member.id == data.member_id).first()
        # Verify phone matches for security
        if member:
            normalized_input = data.phone.strip().replace(" ", "").replace("-", "")
            normalized_member = member.phone.strip().replace(" ", "").replace("-", "")
            if normalized_input != normalized_member:
                raise HTTPException(status_code=403, detail="Phone number does not match member")
    else:
        # Find member by phone only
        normalized = data.phone.strip().replace(" ", "").replace("-", "")
        members = db.query(Member).all()
        for m in members:
            m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
            if m_normalized == normalized or m.phone == data.phone:
                member = m
                break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Get department names for notification
    unwanted_dept = None
    wanted_dept = None
    if data.unwanted_department_id:
        unwanted_dept = db.query(Department).filter(Department.id == data.unwanted_department_id).first()
    if data.wanted_department_id:
        wanted_dept = db.query(Department).filter(Department.id == data.wanted_department_id).first()

    # Create appeal
    appeal = Appeal(
        member_id=member.id,
        unwanted_department_id=data.unwanted_department_id,
        wanted_department_id=data.wanted_department_id,
        reason=data.reason,
        status="pending"
    )
    db.add(appeal)
    db.flush()
    unwanted_name = unwanted_dept.name if unwanted_dept else "none"
    wanted_name = wanted_dept.name if wanted_dept else "none"
    _log_member_action(request, db, member, "submit_appeal", "appeal", appeal.id,
        f"Appeal: remove {unwanted_name}, want {wanted_name}")
    db.commit()
    db.refresh(appeal)

    # Dispatch notification to admin
    try:
        from notifications.dispatcher import dispatch_to_admins
        from notifications.events import EventType

        dispatch_to_admins(db, EventType.APPEAL_SUBMITTED, {
            "appeal_id": appeal.id,
            "member_name": member.full_name,
            "member_phone": member.phone,
            "unwanted_department": unwanted_dept.name if unwanted_dept else None,
            "wanted_department": wanted_dept.name if wanted_dept else None,
            "reason": data.reason
        })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    return {"success": True, "appeal_id": appeal.id}


@router.get("/admin/appeals")
def get_all_appeals(db: Session = Depends(get_db)):
    """Get all appeals for admin review"""
    appeals = db.query(Appeal).options(
        joinedload(Appeal.member),
        joinedload(Appeal.unwanted_department),
        joinedload(Appeal.wanted_department)
    ).order_by(Appeal.created_at.desc()).all()

    return [
        {
            "id": a.id,
            "member_id": a.member_id,
            "member_name": a.member.full_name,
            "member_phone": a.member.phone,
            "unwanted_department_id": a.unwanted_department_id,
            "unwanted_department_name": a.unwanted_department.name if a.unwanted_department else None,
            "wanted_department_id": a.wanted_department_id,
            "wanted_department_name": a.wanted_department.name if a.wanted_department else None,
            "reason": a.reason,
            "status": a.status,
            "admin_response": a.admin_response,
            "created_at": a.created_at.isoformat() if a.created_at else None,
            "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None
        }
        for a in appeals
    ]


@router.put("/admin/appeals/{appeal_id}")
def resolve_appeal(
    appeal_id: int,
    data: AppealResolve,
    request: Request = None,
    db: Session = Depends(get_db)
):
    """Resolve an appeal (approve or reject)"""
    appeal = db.query(Appeal).options(
        joinedload(Appeal.member),
        joinedload(Appeal.unwanted_department),
        joinedload(Appeal.wanted_department)
    ).filter(Appeal.id == appeal_id).first()
    if not appeal:
        raise HTTPException(status_code=404, detail="Appeal not found")

    if data.status not in ["approved", "rejected"]:
        raise HTTPException(status_code=400, detail="Status must be 'approved' or 'rejected'")

    appeal.status = data.status
    appeal.admin_response = data.admin_response
    appeal.resolved_at = datetime.now()
    if request:
        _log_admin_action(request, db, "resolve_appeal", "appeal", appeal_id,
            f"{'Approved' if data.status == 'approved' else 'Rejected'} appeal from {appeal.member.full_name}")

    # If approved, update the member's departments
    if data.status == "approved":
        # Remove unwanted department if specified
        if appeal.unwanted_department_id:
            md = db.query(MemberDepartment).filter(
                MemberDepartment.member_id == appeal.member_id,
                MemberDepartment.department_id == appeal.unwanted_department_id,
                MemberDepartment.status == "approved"
            ).first()
            if md:
                md.status = "rejected"
                md.admin_note = "Removed via approved appeal"
                md.status_changed_at = datetime.now()

        # Add wanted department if specified
        if appeal.wanted_department_id:
            # Check not already assigned
            existing = db.query(MemberDepartment).filter(
                MemberDepartment.member_id == appeal.member_id,
                MemberDepartment.department_id == appeal.wanted_department_id
            ).first()
            if not existing:
                new_md = MemberDepartment(
                    member_id=appeal.member_id,
                    department_id=appeal.wanted_department_id,
                    source="admin",
                    status="approved",
                    admin_note="Added via approved appeal",
                    status_changed_at=datetime.now()
                )
                db.add(new_md)

    db.commit()

    # Dispatch notification to member
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        dispatch_event(db, EventType.APPEAL_RESOLVED, {
            "member_id": appeal.member.id,
            "member_name": appeal.member.full_name,
            "member_email": appeal.member.email,
            "status": data.status,
            "unwanted_department": appeal.unwanted_department.name if appeal.unwanted_department else None,
            "wanted_department": appeal.wanted_department.name if appeal.wanted_department else None,
            "admin_response": data.admin_response,
            "idem_scope": str(appeal_id),
        })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    return {"success": True, "appeal_id": appeal_id, "status": data.status}


@router.post("/admin/appeals/window")
def toggle_appeal_window(open: bool = Query(...), request: Request = None, db: Session = Depends(get_db)):
    """Open or close the appeal window"""
    setting = db.query(Settings).filter(Settings.key == "appealWindowOpen").first()
    if setting:
        setting.value = "true" if open else "false"
    else:
        db.add(Settings(key="appealWindowOpen", value="true" if open else "false"))

    if request:
        _log_admin_action(request, db, "toggle_appeal_window", "settings", None,
            f"{'Opened' if open else 'Closed'} the appeal window")
    db.commit()

    return {"success": True, "appeal_window_open": open}


# ============ HOD / ELDER ENDPOINTS ============


def _find_member_by_phone(db: Session, phone: str):
    """Find a member by phone number (normalized)"""
    normalized = phone.strip().replace(" ", "").replace("-", "")
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            return m
    return None


def _is_elder(member: "Member") -> bool:
    """Check if a member has the elder or pastor leadership role.

    leadership_roles may be stored as a JSON string or a Python list, and
    casing is inconsistent — normalise both before checking. Pastors count
    as elders for access purposes (they are senior to elders)."""
    import json as _json
    roles = member.leadership_roles or []
    if isinstance(roles, str):
        try:
            roles = _json.loads(roles)
        except (ValueError, TypeError):
            roles = []
    roles_lower = [str(r).lower() for r in (roles or [])]
    return "elder" in roles_lower or "pastor" in roles_lower


def _is_prayer_group_leader(member: "Member", db: Session) -> bool:
    """True if this member leads a group in the currently published prayer
    set — gates the leader-only 'My prayer group' portal menu item."""
    ext = getattr(member, "external_member_id", None)
    if not ext:
        return False
    try:
        from routers.prayer_groups import member_leads_published_group
        return member_leads_published_group(str(ext), db)
    except Exception:
        return False


def _is_prayer_request_recipient(member: "Member", db: Session) -> bool:
    """True if this member is an assigned prayer-request recipient — gates the
    'Prayer requests inbox' portal menu item."""
    try:
        from routers.prayer_requests import member_is_prayer_recipient
        return member_is_prayer_recipient(member, db)
    except Exception:
        return False


def _get_accessible_departments(db: Session, member: "Member"):
    """Get departments a member can manage meetings for (HOD depts + all depts if elder)"""
    if _is_elder(member):
        # Elders can access all departments
        return db.query(Department).options(
            joinedload(Department.category),
            joinedload(Department.member_departments).joinedload(MemberDepartment.member)
        ).order_by(Department.name).all()
    else:
        # HODs can only access their own departments
        return db.query(Department).options(
            joinedload(Department.category),
            joinedload(Department.member_departments).joinedload(MemberDepartment.member)
        ).filter(_leads_dept_filter(member.id)).order_by(Department.name).all()


def _can_manage_department(db: Session, member: "Member", department_id: int) -> bool:
    """Check if member can manage a department (is HOD of it or is an Elder)"""
    if _is_elder(member):
        return True
    department = db.query(Department).filter(Department.id == department_id).first()
    return department and _dept_role_for(department, member.id) is not None

@router.post("/admin/departments/{department_id}/set-hod")
def set_department_hod(
    department_id: int,
    data: SetHODRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    """Assign a member as Head of Department"""
    _require_committee_or_admin(request, db)
    department = db.query(Department).filter(Department.id == department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")

    member = db.query(Member).filter(Member.id == data.member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    if department.vice_member_id and department.vice_member_id == member.id:
        raise HTTPException(status_code=400, detail="This member is already the vice-leader — pick a different person for leader.")
    changed = department.hod_member_id != member.id
    department.hod_member_id = member.id
    db.commit()

    # rfm-database is the source of truth for leadership — push the change up
    # only when it actually changed (no network round-trip on a no-op re-save).
    central = (_push_department_leadership_to_central(department, db) if changed
               else {"attempted": False, "ok": False, "unlinked": [], "error": None})

    _log_admin_action(request, db, "set_hod", "department", department_id, f"Set {member.full_name} as HOD of '{department.name}'")
    db.commit()

    if changed:
        try:
            from notifications.dispatcher import dispatch_event
            from notifications.events import EventType
            dispatch_event(db, EventType.HOD_ASSIGNED, {
                "member_id": member.id,
                "member_name": member.full_name,
                "member_email": member.email,
                "department_name": department.name,
                "incoming": False,
                "idem_scope": f"hod:{department.id}:{member.id}",
            })
        except Exception as e:
            print(f"Failed to dispatch HOD_ASSIGNED: {e}")

    return {
        "success": True,
        "message": "HOD assigned",
        "department": department.name,
        "hod_name": member.full_name,
        "central_sync": central,
    }


@router.post("/admin/departments/{department_id}/set-vice")
def set_department_vice(department_id: int, data: SetHODRequest, request: Request,
                        db: Session = Depends(get_db)):
    """Assign a member as the department's Vice-Leader (same rights as the leader,
    distinct role). rfm-database is the source of truth, so the change is pushed
    up to central."""
    _require_committee_or_admin(request, db)
    department = db.query(Department).filter(Department.id == department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")
    member = db.query(Member).filter(Member.id == data.member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    if department.hod_member_id and department.hod_member_id == member.id:
        raise HTTPException(status_code=400, detail="This member is already the leader — pick a different person for vice.")
    changed = department.vice_member_id != member.id
    department.vice_member_id = member.id
    db.commit()

    central = (_push_department_leadership_to_central(department, db) if changed
               else {"attempted": False, "ok": False, "unlinked": [], "error": None})

    _log_admin_action(request, db, "set_vice", "department", department_id,
                      f"Set {member.full_name} as vice-leader of '{department.name}'")
    db.commit()

    if changed:
        try:
            from notifications.dispatcher import dispatch_event
            from notifications.events import EventType
            dispatch_event(db, EventType.HOD_ASSIGNED, {
                "member_id": member.id,
                "member_name": member.full_name,
                "member_email": member.email,
                "department_name": department.name,
                "role": "vice",
                "incoming": False,
                "idem_scope": f"vice:{department.id}:{member.id}",
            })
        except Exception as e:
            print(f"Failed to dispatch HOD_ASSIGNED (vice): {e}")

    return {
        "success": True,
        "message": "Vice-leader assigned",
        "department": department.name,
        "vice_name": member.full_name,
        "central_sync": central,
    }


@router.delete("/admin/departments/{department_id}/remove-vice")
def remove_department_vice(department_id: int, request: Request, db: Session = Depends(get_db)):
    """Remove the vice-leader assignment from a department (also cleared centrally)."""
    _require_committee_or_admin(request, db)
    department = db.query(Department).filter(Department.id == department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")
    department.vice_member_id = None
    db.commit()
    central = _push_department_leadership_to_central(department, db)
    _log_admin_action(request, db, "remove_vice", "department", department_id,
                      f"Removed vice-leader from '{department.name}'")
    db.commit()
    return {"success": True, "message": "Vice-leader removed", "central_sync": central}


@router.delete("/admin/departments/{department_id}/remove-hod")
def remove_department_hod(
    department_id: int,
    request: Request,
    db: Session = Depends(get_db)
):
    """Remove the HOD assignment from a department"""
    _require_committee_or_admin(request, db)
    department = db.query(Department).filter(Department.id == department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")

    department.hod_member_id = None
    db.commit()

    central = _push_department_leadership_to_central(department, db)
    _log_admin_action(request, db, "remove_hod", "department", department_id, f"Removed HOD from '{department.name}'")
    db.commit()

    return {"success": True, "message": "HOD removed", "central_sync": central}


def _ensure_local_member_from_external(external_id: str, db: Session, hint: dict = None) -> Optional[Member]:
    """Return the local Member for a central rfm-database id, creating a linked
    local row from the central record if one doesn't exist yet. Used by admin
    'add member' pickers that search the central directory. Returns None only
    if central integration is off/unreachable and there's no local match."""
    external_id = (external_id or "").strip()
    if not external_id:
        return None
    m = db.query(Member).filter(Member.external_member_id == external_id).first()
    if m:
        return m
    if not (_rfm.is_enabled(db) and _rfm.is_configured(db)):
        return None
    hint = hint or {}
    rec = {}
    try:
        r = _rfm.get_member(external_id, db=db)
        if r.ok and isinstance(r.data, dict):
            rec = r.data
    except Exception:
        rec = {}
    full_name = _rfm.fullname_from_member(rec) or (hint.get("full_name") or "").strip() or "Unknown"
    phone = _rfm._clean_phone_for_display(rec.get("phone")) or (hint.get("phone") or "").strip() or ""
    email = (rec.get("email") or hint.get("email") or "").strip()
    address = _rfm.address_from_member(rec) or (hint.get("address") or "").strip() or ""
    from datetime import datetime as _dt
    m = Member(
        full_name=full_name, phone=phone, email=email, address=address, is_active=True,
        external_member_id=external_id, external_assembly_id=rec.get("assembly_id"),
        external_match_status="manual", external_synced_at=_dt.utcnow(),
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


@router.get("/admin/departments/{department_id}/members")
def list_department_members(department_id: int, request: Request, db: Session = Depends(get_db)):
    """Approved members of a department (for the admin 'manage members' view)."""
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")
    rows = (
        db.query(Member)
        .join(MemberDepartment, MemberDepartment.member_id == Member.id)
        .filter(MemberDepartment.department_id == department_id,
                MemberDepartment.status == "approved")
        .order_by(Member.full_name)
        .all()
    )
    return [{"id": m.id, "full_name": m.full_name, "phone": m.phone, "email": m.email,
             "external_member_id": m.external_member_id} for m in rows]


@router.post("/admin/departments/{department_id}/members")
def add_department_member(department_id: int, request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Admin adds a member to a department — immediately active (approved).

    Accepts a local `member_id`, or an `external_member_id` from the central
    directory (a local member is created/linked on the fly if needed)."""
    _require_committee_or_admin(request, db)
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")

    member = None
    if data.get("member_id") not in (None, ""):
        try:
            member = db.query(Member).filter(Member.id == int(data["member_id"])).first()
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="member_id must be an integer")
    elif (data.get("external_member_id") or "").strip():
        member = _ensure_local_member_from_external(
            data["external_member_id"], db,
            hint={"full_name": data.get("full_name"), "phone": data.get("phone"),
                  "email": data.get("email"), "address": data.get("address")})
        if not member:
            raise HTTPException(status_code=400, detail="Central member directory is unavailable — try again, or search a local member.")
    else:
        raise HTTPException(status_code=400, detail="member_id or external_member_id required")

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    member_id = member.id

    md = db.query(MemberDepartment).filter(
        MemberDepartment.member_id == member_id,
        MemberDepartment.department_id == department_id,
    ).first()
    changed = False
    if md:
        # Already linked — just make sure it's active.
        if md.status != "approved":
            md.status = "approved"
            md.source = "admin"
            md.status_changed_at = datetime.now()
            changed = True
    else:
        db.add(MemberDepartment(
            member_id=member_id, department_id=department_id,
            source="admin", status="approved", status_changed_at=datetime.now(),
        ))
        changed = True
    db.commit()

    # Keep the central record in step (best-effort) — admin-added == approved.
    api_sync = _sync_member_departments_to_central(member_id, db)
    log_msg = f"Added {member.full_name} to '{dept.name}' (active)"
    if api_sync.get("attempted"):
        log_msg += f" (central: {'synced' if api_sync['ok'] else 'failed'})"
    _log_admin_action(request, db, "add_department_member", "department", department_id, log_msg)
    db.commit()

    # Notify the member, the dept's leader + vice, and admins — only on a real
    # change (so retrying an add that's already active doesn't re-notify).
    if changed:
        _notify_membership_change(db, member, dept, "added")
    return {"success": True, "member": {"id": member.id, "full_name": member.full_name,
                                        "phone": member.phone, "email": member.email}}


@router.delete("/admin/departments/{department_id}/members/{member_id}")
def remove_department_member(department_id: int, member_id: int, request: Request, db: Session = Depends(get_db)):
    """Remove a member from a department."""
    _require_committee_or_admin(request, db)
    md = db.query(MemberDepartment).filter(
        MemberDepartment.member_id == member_id,
        MemberDepartment.department_id == department_id,
    ).first()
    member = db.query(Member).filter(Member.id == member_id).first()
    dept = db.query(Department).filter(Department.id == department_id).first()
    removed = False
    if md:
        db.delete(md)
        db.commit()
        _sync_member_departments_to_central(member_id, db)
        removed = True
    _log_admin_action(request, db, "remove_department_member", "department", department_id,
                      f"Removed {member.full_name if member else member_id} from '{dept.name if dept else department_id}'")
    db.commit()
    # Notify only when a membership actually existed (so a retry is a no-op).
    if removed and member and dept:
        _notify_membership_change(db, member, dept, "removed")
    return {"success": True}


@router.get("/hod/departments")
def get_hod_departments(phone: str = Query(...), db: Session = Depends(get_db)):
    """Get departments where this member is HOD, with member lists and statuses"""
    hod_member = _find_member_by_phone(db, phone)
    if not hod_member:
        raise HTTPException(status_code=404, detail="Member not found")

    is_elder = _is_elder(hod_member)

    # Campaign context: when a cycle is open, HODs can preview who's selecting
    # their department for the new year (the draft) alongside their live team.
    camp = _campaign_state(db)
    camp_year = camp["year"] if camp["open"] else None

    def _campaign_block(dept_id: int):
        """Draft selections for a department in the open campaign year."""
        if not camp_year:
            return None
        rows = db.query(DepartmentSelection).options(
            joinedload(DepartmentSelection.member)
        ).filter(
            DepartmentSelection.department_id == dept_id,
            DepartmentSelection.year == camp_year,
        ).all()
        members = []
        counts = {"pending": 0, "approved": 0, "rejected": 0}
        for s in rows:
            st = s.status or "pending"
            counts[st if st in counts else "pending"] += 1
            if s.member:
                members.append({
                    "id": s.member.id, "full_name": s.member.full_name,
                    "phone": s.member.phone, "status": st, "source": s.source or "member",
                })
        members.sort(key=lambda x: ({"pending": 0, "approved": 1, "rejected": 2}.get(x["status"], 3), x["full_name"]))
        return {"year": camp_year, "members": members, **counts}

    # Always show only departments where member is actual HOD (not all for elders)
    # Elder access to all departments is only for meeting booking
    departments = db.query(Department).options(
        joinedload(Department.category),
        joinedload(Department.member_departments).joinedload(MemberDepartment.member)
    ).filter(_leads_dept_filter(hod_member.id)).order_by(Department.name).all()

    # Departments this member is staged to lead NEXT (incoming leader OR vice) —
    # preview only, no live team yet. Excludes any they already lead now.
    current_ids = {d.id for d in departments}
    incoming = db.query(Department).options(joinedload(Department.category)).filter(
        _leads_pending_dept_filter(hod_member.id),
        Department.id.notin_(current_ids) if current_ids else True,
    ).order_by(Department.name).all() if camp_year else []

    if not departments and not incoming:
        return {
            "hod_name": hod_member.full_name,
            "is_elder": is_elder,
            "campaign_year": camp_year,
            "role": "pastor" if "pastor" in (hod_member.leadership_roles or []) else ("elder" if is_elder else "hod"),
            "departments": []
        }

    dept_views = []
    for dept in departments:
        members_list = []
        approved_count = 0
        pending_count = 0
        rejected_count = 0

        for md in dept.member_departments:
            status = md.status or "pending"
            if status == "approved":
                approved_count += 1
            elif status == "rejected":
                rejected_count += 1
            else:
                pending_count += 1

            members_list.append({
                "id": md.member.id,
                "full_name": md.member.full_name,
                "phone": md.member.phone,
                "email": md.member.email,
                "status": status,
                "source": md.source or "member",
                "created_at": md.created_at.isoformat() if md.created_at else None
            })

        # Sort members: pending first, then approved, then rejected
        status_order = {"pending": 0, "approved": 1, "rejected": 2}
        members_list.sort(key=lambda x: (status_order.get(x["status"], 3), x["full_name"]))

        dept_views.append({
            "id": dept.id,
            "name": dept.name,
            "category_name": dept.category.name if dept.category else None,
            "members": members_list,
            "total_members": len(members_list),
            "approved_count": approved_count,
            "pending_count": pending_count,
            "rejected_count": rejected_count,
            "is_incoming": False,
            "my_role": _dept_role_for(dept, hod_member.id),  # 'leader' | 'vice'
            "campaign": _campaign_block(dept.id),
        })

    # Incoming (staged) leader/vice departments: campaign draft only (no live team yet).
    for dept in incoming:
        dept_views.append({
            "id": dept.id,
            "name": dept.name,
            "category_name": dept.category.name if dept.category else None,
            "members": [],
            "total_members": 0,
            "approved_count": 0, "pending_count": 0, "rejected_count": 0,
            "is_incoming": True,
            "my_role": _dept_pending_role_for(dept, hod_member.id),  # 'leader' | 'vice'
            "campaign": _campaign_block(dept.id),
        })

    return {
        "hod_name": hod_member.full_name,
        "is_elder": is_elder,
        "campaign_year": camp_year,
        "role": "pastor" if "pastor" in (hod_member.leadership_roles or []) else ("elder" if is_elder else "hod"),
        "departments": dept_views
    }


# ============ MEETING ENDPOINTS ============

def slot_to_time(slot: int) -> str:
    """Convert slot number (0-47) to HH:MM format"""
    hours = slot // 2
    minutes = (slot % 2) * 30
    return f"{hours:02d}:{minutes:02d}"


def get_week_dates(reference_date: date) -> Tuple[date, date]:
    """Get Monday and Sunday of the week containing reference_date"""
    # Get Monday of the week (weekday 0 = Monday)
    monday = reference_date - timedelta(days=reference_date.weekday())
    sunday = monday + timedelta(days=6)
    return monday, sunday


def generate_recurring_dates(start_date: date, recurrence: str, end_date: date) -> List[date]:
    """
    Generate a list of dates for recurring meetings.

    Args:
        start_date: The first meeting date
        recurrence: One of 'daily', 'weekly', 'biweekly', 'monthly'
        end_date: The last possible date for meetings

    Returns:
        List of dates including the start_date
    """
    dates = [start_date]
    current = start_date

    # Limit to prevent runaway loops (max 52 occurrences)
    max_occurrences = 52

    while len(dates) < max_occurrences:
        if recurrence == 'daily':
            current = current + timedelta(days=1)
        elif recurrence == 'weekly':
            current = current + timedelta(weeks=1)
        elif recurrence == 'biweekly':
            current = current + timedelta(weeks=2)
        elif recurrence == 'monthly':
            # Add one month (handle month boundaries)
            month = current.month + 1
            year = current.year
            if month > 12:
                month = 1
                year += 1
            # Handle day overflow (e.g., Jan 31 -> Feb 28)
            day = min(current.day, 28)  # Safe for all months
            try:
                current = date(year, month, day)
            except ValueError:
                current = date(year, month, 28)
        else:
            break

        if current > end_date:
            break

        dates.append(current)

    return dates


def check_slot_availability(
    db: Session,
    department_id: int,
    meeting_date: date,
    start_slot: int,
    end_slot: int,
    exclude_meeting_id: Optional[int] = None
) -> Tuple[bool, Optional[str]]:
    """Check if time slots are available for a department's meeting.
    Returns (available, conflict_reason)"""

    # Find overlapping meetings on the same date
    query = db.query(Meeting).filter(
        Meeting.meeting_date == meeting_date,
        Meeting.start_slot < end_slot,
        Meeting.end_slot > start_slot
    )
    if exclude_meeting_id:
        query = query.filter(Meeting.id != exclude_meeting_id)

    conflicts = query.all()

    for meeting in conflicts:
        # Same department can't have overlapping meetings
        if meeting.department_id == department_id:
            return False, f"You already have a meeting scheduled at this time"

        # Get approved members of the booking department
        dept_members = set(
            md.member_id for md in db.query(MemberDepartment)
            .filter(
                MemberDepartment.department_id == department_id,
                MemberDepartment.status == "approved"
            ).all()
        )

        # Get approved members of the conflicting meeting's department
        other_members = set(
            md.member_id for md in db.query(MemberDepartment)
            .filter(
                MemberDepartment.department_id == meeting.department_id,
                MemberDepartment.status == "approved"
            ).all()
        )

        # Check for member intersection
        if dept_members & other_members:
            dept = db.query(Department).filter(Department.id == meeting.department_id).first()
            return False, f"Conflict with {dept.name if dept else 'another department'} - shared members"

    return True, None


def find_duplicate_meeting(
    db: Session,
    title: str,
    meeting_date: date,
    start_slot: int,
    end_slot: int,
    department_id: Optional[int] = None,
    target_department_ids: Optional[str] = None,
    target_member_ids: Optional[str] = None,
    target_leadership_roles: Optional[str] = None,
    is_general: int = 0,
    window_seconds: int = 120
) -> Optional[Meeting]:
    """Detect recent duplicate meeting.

    Returns an existing meeting created in the last `window_seconds` that matches
    on the dimensions that define a calendar event: title, date, slot range, and
    the target (department / multi-dept / individuals / roles / general). This
    catches double-click submissions and network retries without blocking
    legitimate identical meetings scheduled far apart.
    """
    from datetime import datetime, timezone, timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=window_seconds)

    q = db.query(Meeting).filter(
        Meeting.title == title,
        Meeting.meeting_date == meeting_date,
        Meeting.start_slot == start_slot,
        Meeting.end_slot == end_slot,
        Meeting.created_at >= cutoff,
    )

    # Match on targeting dimension (all these fields are nullable in the schema)
    if department_id is not None:
        q = q.filter(Meeting.department_id == department_id)
    else:
        q = q.filter(Meeting.department_id.is_(None))

    if target_department_ids is not None:
        q = q.filter(Meeting.target_department_ids == target_department_ids)
    else:
        q = q.filter(Meeting.target_department_ids.is_(None))

    if target_member_ids is not None:
        q = q.filter(Meeting.target_member_ids == target_member_ids)
    else:
        q = q.filter(Meeting.target_member_ids.is_(None))

    if target_leadership_roles is not None:
        q = q.filter(Meeting.target_leadership_roles == target_leadership_roles)
    else:
        q = q.filter(Meeting.target_leadership_roles.is_(None))

    q = q.filter(Meeting.is_general == is_general)

    return q.order_by(Meeting.created_at.desc()).first()


def format_meeting_response(meeting: Meeting, db: Session, member_id: Optional[int] = None) -> dict:
    """Format a meeting for API response"""
    # Get RSVP counts
    rsvp_count = db.query(MeetingRSVP).filter(MeetingRSVP.meeting_id == meeting.id).count()
    attending_count = db.query(MeetingRSVP).filter(
        MeetingRSVP.meeting_id == meeting.id,
        MeetingRSVP.response == "attending"
    ).count()

    # Get member's RSVP if member_id provided
    my_rsvp = None
    if member_id:
        rsvp = db.query(MeetingRSVP).filter(
            MeetingRSVP.meeting_id == meeting.id,
            MeetingRSVP.member_id == member_id
        ).first()
        if rsvp:
            my_rsvp = rsvp.response

    # Parse target department IDs and get names
    target_dept_ids = None
    target_dept_names = None
    if meeting.target_department_ids:
        try:
            target_dept_ids = json.loads(meeting.target_department_ids) if isinstance(meeting.target_department_ids, str) else meeting.target_department_ids
            depts = db.query(Department).filter(Department.id.in_(target_dept_ids)).all()
            target_dept_names = [d.name for d in depts]
        except (ValueError, TypeError):
            pass

    # Parse target member IDs and get count
    target_member_ids = None
    target_member_count = 0
    if meeting.target_member_ids:
        try:
            target_member_ids = json.loads(meeting.target_member_ids) if isinstance(meeting.target_member_ids, str) else meeting.target_member_ids
            target_member_count = len(target_member_ids) if target_member_ids else 0
        except (ValueError, TypeError):
            pass

    # Parse target leadership roles
    target_leadership_roles = None
    if meeting.target_leadership_roles:
        try:
            target_leadership_roles = json.loads(meeting.target_leadership_roles) if isinstance(meeting.target_leadership_roles, str) else meeting.target_leadership_roles
        except (ValueError, TypeError):
            pass

    # Determine department name for display
    if meeting.is_general:
        dept_name = "All Leaders"
    elif target_leadership_roles:
        role_labels = {"hod": "HODs", "pastor": "Pastors", "deacon": "Deacons", "elder": "Elders", "service_manager": "Service Managers"}
        dept_name = ", ".join([role_labels.get(r, r.title()) for r in target_leadership_roles])
    elif target_member_ids:
        dept_name = f"{target_member_count} Selected Members"
    elif target_dept_ids:
        dept_name = ", ".join(target_dept_names) if target_dept_names else "Multiple Departments"
    elif meeting.department:
        dept_name = meeting.department.name
    else:
        dept_name = None

    return {
        "id": meeting.id,
        "department_id": meeting.department_id,
        "department_name": dept_name,
        "title": meeting.title,
        "description": meeting.description,
        "meeting_date": meeting.meeting_date.isoformat() if meeting.meeting_date else None,
        "start_slot": meeting.start_slot,
        "end_slot": meeting.end_slot,
        "start_time": slot_to_time(meeting.start_slot),
        "end_time": slot_to_time(meeting.end_slot),
        "location": meeting.location,
        "meeting_link": meeting.meeting_link,
        "created_by_id": meeting.created_by_id,
        "created_by_name": meeting.created_by.full_name if meeting.created_by else None,
        "created_at": meeting.created_at.isoformat() if meeting.created_at else None,
        "rsvp_count": rsvp_count,
        "attending_count": attending_count,
        "my_rsvp": my_rsvp,
        "is_general": bool(meeting.is_general),
        "target_department_ids": target_dept_ids,
        "target_department_names": target_dept_names,
        "target_leadership_roles": target_leadership_roles,
        "recurrence_group_id": meeting.recurrence_group_id
    }


# --- HOD Meeting Endpoints ---

@router.get("/hod/meetings")
def get_hod_meetings(phone: str = Query(...), db: Session = Depends(get_db)):
    """Get all meetings for departments where this member is HOD or Elder"""
    hod_member = _find_member_by_phone(db, phone)
    if not hod_member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Get accessible department IDs
    departments = _get_accessible_departments(db, hod_member)
    dept_ids = [d.id for d in departments]

    if not dept_ids:
        return {"meetings": [], "total": 0}

    # Get meetings for these departments
    meetings = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(
        Meeting.department_id.in_(dept_ids),
        Meeting.meeting_date >= date.today()
    ).order_by(Meeting.meeting_date, Meeting.start_slot).all()

    return {
        "meetings": [format_meeting_response(m, db) for m in meetings],
        "total": len(meetings)
    }


@router.get("/hod/calendar")
def get_hod_calendar(
    phone: str = Query(...),
    department_id: int = Query(...),
    week_date: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """Get weekly calendar with availability for a department"""
    hod_member = _find_member_by_phone(db, phone)
    if not hod_member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Verify HOD/Elder access to this department
    if not _can_manage_department(db, hod_member, department_id):
        raise HTTPException(status_code=403, detail="You do not have access to this department")

    department = db.query(Department).filter(Department.id == department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")

    # Parse week date or use today
    if week_date:
        try:
            ref_date = date.fromisoformat(week_date)
        except ValueError:
            ref_date = date.today()
    else:
        ref_date = date.today()

    week_start, week_end = get_week_dates(ref_date)

    # Get all meetings for this week
    all_meetings = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(
        Meeting.meeting_date >= week_start,
        Meeting.meeting_date <= week_end
    ).all()

    # Build calendar
    day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    days = []

    for day_offset in range(7):
        current_date = week_start + timedelta(days=day_offset)
        day_meetings = [m for m in all_meetings if m.meeting_date == current_date]

        # Build slots (showing 6 AM to 10 PM = slots 12 to 44)
        slots = []
        for slot in range(12, 44):  # 6:00 to 22:00
            slot_time = slot_to_time(slot)

            # Check if this slot is taken by any meeting for this department
            dept_meeting = None
            for m in day_meetings:
                if m.department_id == department_id and m.start_slot <= slot < m.end_slot:
                    dept_meeting = m
                    break

            if dept_meeting:
                slots.append({
                    "slot": slot,
                    "time": slot_time,
                    "available": False,
                    "meeting": format_meeting_response(dept_meeting, db),
                    "conflict_reason": None
                })
            else:
                # Check availability (conflicts with other departments)
                available, conflict_reason = check_slot_availability(
                    db, department_id, current_date, slot, slot + 1
                )
                slots.append({
                    "slot": slot,
                    "time": slot_time,
                    "available": available,
                    "meeting": None,
                    "conflict_reason": conflict_reason
                })

        days.append({
            "date": current_date.isoformat(),
            "day_name": day_names[day_offset],
            "slots": slots
        })

    return {
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "department_id": department_id,
        "department_name": department.name,
        "days": days
    }


@router.post("/hod/meetings")
def create_hod_meeting(
    data: MeetingCreate,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Create a meeting (HOD or Elder) - supports recurring meetings"""
    hod_member = _find_member_by_phone(db, phone)
    if not hod_member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Verify HOD/Elder access
    department = db.query(Department).filter(Department.id == data.department_id).first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found")
    if not _can_manage_department(db, hod_member, data.department_id):
        raise HTTPException(status_code=403, detail="You do not have access to this department")

    # Validate slots
    if data.start_slot < 0 or data.end_slot > 48 or data.start_slot >= data.end_slot:
        raise HTTPException(status_code=400, detail="Invalid time slots")

    # Generate meeting dates (single or recurring)
    meeting_dates = [data.meeting_date]
    recurrence_group_id = None

    if data.recurrence and data.recurrence != 'none' and data.recurrence_end_date:
        if data.recurrence_end_date <= data.meeting_date:
            raise HTTPException(status_code=400, detail="Recurrence end date must be after meeting date")

        meeting_dates = generate_recurring_dates(data.meeting_date, data.recurrence, data.recurrence_end_date)
        recurrence_group_id = str(uuid.uuid4())

    # Check availability for all dates
    conflicts = []
    for mtg_date in meeting_dates:
        available, conflict_reason = check_slot_availability(
            db, data.department_id, mtg_date, data.start_slot, data.end_slot
        )
        if not available:
            conflicts.append(f"{mtg_date.isoformat()}: {conflict_reason}")

    if conflicts:
        if len(conflicts) == 1:
            raise HTTPException(status_code=409, detail=conflicts[0])
        else:
            raise HTTPException(status_code=409, detail=f"Conflicts found: {'; '.join(conflicts[:3])}" +
                                (f" and {len(conflicts) - 3} more" if len(conflicts) > 3 else ""))

    # Idempotency: detect a recent duplicate of the anchor meeting (double-click,
    # network retry). Returns the existing series instead of creating another one.
    existing_dup = find_duplicate_meeting(
        db,
        title=data.title,
        meeting_date=data.meeting_date,
        start_slot=data.start_slot,
        end_slot=data.end_slot,
        department_id=data.department_id,
        is_general=0,
    )
    if existing_dup:
        existing_full = db.query(Meeting).options(
            joinedload(Meeting.department),
            joinedload(Meeting.created_by)
        ).filter(Meeting.id == existing_dup.id).first()
        occurrence_count = 1
        if existing_dup.recurrence_group_id:
            occurrence_count = db.query(Meeting).filter(
                Meeting.recurrence_group_id == existing_dup.recurrence_group_id
            ).count()
        return {
            "success": True,
            "meeting": format_meeting_response(existing_full, db, member_id=hod_member.id),
            "meetings_created": occurrence_count,
            "recurrence_group_id": existing_dup.recurrence_group_id,
            "duplicate_suppressed": True,
        }

    # Create meetings for all dates
    created_meetings = []
    for mtg_date in meeting_dates:
        meeting = Meeting(
            department_id=data.department_id,
            created_by_id=hod_member.id,
            title=data.title,
            description=data.description,
            meeting_date=mtg_date,
            start_slot=data.start_slot,
            end_slot=data.end_slot,
            location=data.location,
            meeting_link=data.meeting_link,
            recurrence_group_id=recurrence_group_id
        )
        db.add(meeting)
        created_meetings.append(meeting)

    db.commit()

    # Refresh all meetings
    for meeting in created_meetings:
        db.refresh(meeting)

    # Reload first meeting with relationships
    first_meeting = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(Meeting.id == created_meetings[0].id).first()

    # Dispatch notification to department members and HOD
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        # Get approved members of this department
        dept_members = db.query(Member).join(MemberDepartment).filter(
            MemberDepartment.department_id == data.department_id,
            MemberDepartment.status == "approved"
        ).all()

        member_ids = set(m.id for m in dept_members)
        recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone} for m in dept_members if m.email]

        # Include HOD if not already in recipients
        if department.hod_member_id and department.hod_member_id not in member_ids:
            hod = db.query(Member).filter(Member.id == department.hod_member_id).first()
            if hod and hod.email:
                recipients.append({"id": hod.id, "name": hod.full_name, "email": hod.email, "phone": hod.phone})

        if recipients:
            recurrence_info = None
            if len(created_meetings) > 1:
                recurrence_info = f"This is a recurring meeting ({len(created_meetings)} occurrences until {meeting_dates[-1].isoformat()})"

            dispatch_event(db, EventType.MEETING_CREATED, {
                "meeting_id": first_meeting.id,
                "title": first_meeting.title,
                "description": first_meeting.description,
                "meeting_date": first_meeting.meeting_date.isoformat() if first_meeting.meeting_date else None,
                "start_time": slot_to_time(first_meeting.start_slot),
                "end_time": slot_to_time(first_meeting.end_slot),
                "location": first_meeting.location,
                "meeting_link": first_meeting.meeting_link,
                "department_name": department.name,
                "recurrence_info": recurrence_info,
                "idem_scope": str(first_meeting.id),
                "recipients": recipients
            })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    _log_member_action(request, db, hod_member, "create_meeting", "meeting", created_meetings[0].id,
                       f"Created meeting '{data.title}' for {department.name} ({len(created_meetings)} occurrence(s))")
    db.commit()

    return {
        "success": True,
        "meeting": format_meeting_response(first_meeting, db),
        "meetings_created": len(created_meetings),
        "recurrence_group_id": recurrence_group_id
    }


@router.put("/hod/meetings/{meeting_id}")
def update_hod_meeting(
    meeting_id: int,
    data: MeetingUpdate,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Update a meeting (HOD who created it or Elder)"""
    hod_member = _find_member_by_phone(db, phone)
    if not hod_member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Find meeting
    meeting = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(Meeting.id == meeting_id).first()

    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    # Verify ownership (elders can edit any meeting, HODs only their own)
    if not _is_elder(hod_member) and meeting.created_by_id != hod_member.id:
        raise HTTPException(status_code=403, detail="You can only edit meetings you created")

    # Handle date/slot changes with conflict check
    new_date = data.meeting_date if data.meeting_date else meeting.meeting_date
    new_start = data.start_slot if data.start_slot is not None else meeting.start_slot
    new_end = data.end_slot if data.end_slot is not None else meeting.end_slot

    if new_start < 0 or new_end > 48 or new_start >= new_end:
        raise HTTPException(status_code=400, detail="Invalid time slots")

    # Check availability if date or slots changed
    if new_date != meeting.meeting_date or new_start != meeting.start_slot or new_end != meeting.end_slot:
        available, conflict_reason = check_slot_availability(
            db, meeting.department_id, new_date, new_start, new_end, exclude_meeting_id=meeting_id
        )
        if not available:
            raise HTTPException(status_code=409, detail=conflict_reason or "Time slot not available")

    # Update fields
    if data.title is not None:
        meeting.title = data.title
    if data.description is not None:
        meeting.description = data.description
    if data.meeting_date is not None:
        meeting.meeting_date = data.meeting_date
    if data.start_slot is not None:
        meeting.start_slot = data.start_slot
    if data.end_slot is not None:
        meeting.end_slot = data.end_slot
    if data.location is not None:
        meeting.location = data.location
    if data.meeting_link is not None:
        meeting.meeting_link = data.meeting_link

    db.commit()
    db.refresh(meeting)

    _log_member_action(request, db, hod_member, "update_meeting", "meeting", meeting_id,
                       f"Updated meeting '{meeting.title}'")
    db.commit()

    return {"success": True, "meeting": format_meeting_response(meeting, db)}


@router.delete("/hod/meetings/{meeting_id}")
def delete_hod_meeting(
    meeting_id: int,
    request: Request,
    phone: str = Query(...),
    delete_scope: str = Query("single", description="single, future, or all"),
    db: Session = Depends(get_db)
):
    """Delete meeting(s) - supports single, future (this and future), or all in recurring series"""
    hod_member = _find_member_by_phone(db, phone)
    if not hod_member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Find meeting
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    # Verify ownership (elders can delete any meeting, HODs only their own)
    if not _is_elder(hod_member) and meeting.created_by_id != hod_member.id:
        raise HTTPException(status_code=403, detail="You can only delete meetings you created")

    deleted_count = 1

    if delete_scope in ("future", "all") and meeting.recurrence_group_id:
        # Delete multiple meetings in the recurring series
        # Elders can delete all; HODs only those they created
        query = db.query(Meeting).filter(
            Meeting.recurrence_group_id == meeting.recurrence_group_id
        )
        if not _is_elder(hod_member):
            query = query.filter(Meeting.created_by_id == hod_member.id)

        if delete_scope == "future":
            # Delete this meeting and all future ones in the series
            query = query.filter(Meeting.meeting_date >= meeting.meeting_date)

        meetings_to_delete = query.all()
        deleted_count = len(meetings_to_delete)

        for m in meetings_to_delete:
            db.delete(m)
    else:
        # Delete only this single meeting
        db.delete(meeting)

    db.commit()

    _log_member_action(request, db, hod_member, "delete_meeting", "meeting", meeting_id,
                       f"Deleted {deleted_count} meeting(s) (scope: {delete_scope})")
    db.commit()

    message = f"Deleted {deleted_count} meeting(s)" if deleted_count > 1 else "Meeting deleted"
    return {"success": True, "message": message, "deleted_count": deleted_count}


# --- Member Meeting Endpoints ---

@router.get("/meetings")
def get_member_meetings(phone: str = Query(...), db: Session = Depends(get_db)):
    """Get meetings for the current month for member's approved departments, plus general meetings"""
    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Get approved department IDs
    approved_dept_ids = set(
        md.department_id for md in db.query(MemberDepartment).filter(
            MemberDepartment.member_id == member.id,
            MemberDepartment.status == "approved"
        ).all()
    )

    # Also include departments where user is HOD
    hod_dept_ids = set(
        d.id for d in db.query(Department).filter(
            _leads_dept_filter(member.id)
        ).all()
    )

    # Combine both sets
    member_dept_ids = approved_dept_ids | hod_dept_ids

    # Get member's leadership roles
    member_roles = []
    if member.leadership_roles:
        try:
            member_roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
        except (ValueError, TypeError):
            member_roles = []
    # Add "hod" role if member is HOD of any department
    if hod_dept_ids:
        member_roles = ["hod"] + member_roles

    # Get remaining meetings for current month (from today onwards)
    today = date.today()
    # Calculate last day of month
    if today.month == 12:
        month_end = today.replace(year=today.year + 1, month=1, day=1) - timedelta(days=1)
    else:
        month_end = today.replace(month=today.month + 1, day=1) - timedelta(days=1)

    all_meetings = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(
        Meeting.meeting_date >= today,
        Meeting.meeting_date <= month_end
    ).order_by(Meeting.meeting_date, Meeting.start_slot).all()

    # Filter meetings that are relevant to this member
    relevant_meetings = []
    for meeting in all_meetings:
        # General meetings are for all approved members or HODs
        if meeting.is_general:
            if member_dept_ids:  # Only show if member has at least one department
                relevant_meetings.append(meeting)
            continue

        # Leadership role meetings - check if member has any of the target roles
        if meeting.target_leadership_roles:
            try:
                target_roles = json.loads(meeting.target_leadership_roles) if isinstance(meeting.target_leadership_roles, str) else meeting.target_leadership_roles
                if set(target_roles) & set(member_roles):  # Member has at least one target role
                    relevant_meetings.append(meeting)
            except (ValueError, TypeError):
                pass
            continue

        # Individual member meetings - check if member is in the target list
        if meeting.target_member_ids:
            try:
                target_member_list = json.loads(meeting.target_member_ids) if isinstance(meeting.target_member_ids, str) else meeting.target_member_ids
                if member.id in target_member_list:
                    relevant_meetings.append(meeting)
            except (ValueError, TypeError):
                pass
            continue

        # Multi-department meetings
        if meeting.target_department_ids:
            try:
                target_ids = json.loads(meeting.target_department_ids) if isinstance(meeting.target_department_ids, str) else meeting.target_department_ids
                if set(target_ids) & member_dept_ids:  # Member has at least one target department
                    relevant_meetings.append(meeting)
            except (ValueError, TypeError):
                pass
            continue

        # Single department meetings
        if meeting.department_id and meeting.department_id in member_dept_ids:
            relevant_meetings.append(meeting)

    return {
        "meetings": [format_meeting_response(m, db, member.id) for m in relevant_meetings],
        "total": len(relevant_meetings),
        "month": today.strftime("%B %Y"),
        "month_end": month_end.isoformat()
    }


@router.post("/meetings/{meeting_id}/rsvp")
def submit_rsvp(
    meeting_id: int,
    data: RSVPRequest,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Submit or update RSVP for a meeting"""
    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Find meeting
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    # Verify member is allowed to RSVP for this meeting
    is_allowed = False

    if meeting.is_general:
        # All Leaders meeting - member must have at least one approved department
        has_approved = db.query(MemberDepartment).filter(
            MemberDepartment.member_id == member.id,
            MemberDepartment.status == "approved"
        ).first()
        is_allowed = has_approved is not None
    elif meeting.target_leadership_roles:
        # Leadership role meeting - member must have one of the target roles
        try:
            target_roles = json.loads(meeting.target_leadership_roles) if isinstance(meeting.target_leadership_roles, str) else meeting.target_leadership_roles
        except:
            target_roles = []

        # Get member's leadership roles
        member_roles = []
        if member.leadership_roles:
            try:
                member_roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
            except:
                member_roles = []

        # Check if member is HOD for "hod" role
        if "hod" in target_roles:
            is_hod = db.query(Department).filter(_leads_dept_filter(member.id)).first()
            if is_hod:
                is_allowed = True

        # Check other roles
        if not is_allowed and set(target_roles) & set(member_roles):
            is_allowed = True
    elif meeting.target_member_ids:
        # Individual members meeting - member must be in the target list
        try:
            target_ids = json.loads(meeting.target_member_ids) if isinstance(meeting.target_member_ids, str) else meeting.target_member_ids
            is_allowed = member.id in target_ids
        except:
            is_allowed = False
    elif meeting.target_department_ids:
        # Multi-department meeting - member must be approved in one of the target departments
        try:
            target_ids = json.loads(meeting.target_department_ids) if isinstance(meeting.target_department_ids, str) else meeting.target_department_ids
        except:
            target_ids = []

        if target_ids:
            membership = db.query(MemberDepartment).filter(
                MemberDepartment.member_id == member.id,
                MemberDepartment.department_id.in_(target_ids),
                MemberDepartment.status == "approved"
            ).first()
            is_allowed = membership is not None
    elif meeting.department_id:
        # Single department meeting - member must be approved in that department OR be HOD
        membership = db.query(MemberDepartment).filter(
            MemberDepartment.member_id == member.id,
            MemberDepartment.department_id == meeting.department_id,
            MemberDepartment.status == "approved"
        ).first()

        # Also check if member is HOD of this department
        is_hod = db.query(Department).filter(
            Department.id == meeting.department_id,
            _leads_dept_filter(member.id)
        ).first()

        is_allowed = membership is not None or is_hod is not None

    if not is_allowed:
        raise HTTPException(status_code=403, detail="You are not eligible to RSVP for this meeting")

    # Validate response
    if data.response not in ["attending", "not_attending"]:
        raise HTTPException(status_code=400, detail="Response must be 'attending' or 'not_attending'")

    # Find or create RSVP
    rsvp = db.query(MeetingRSVP).filter(
        MeetingRSVP.meeting_id == meeting_id,
        MeetingRSVP.member_id == member.id
    ).first()

    if rsvp:
        rsvp.response = data.response
        rsvp.updated_at = datetime.now()
    else:
        rsvp = MeetingRSVP(
            meeting_id=meeting_id,
            member_id=member.id,
            response=data.response
        )
        db.add(rsvp)

    _log_member_action(request, db, member, "meeting_rsvp", "meeting", meeting_id,
        f"RSVP: {data.response} for {meeting.title}")
    db.commit()

    return {"success": True, "response": data.response}


# --- Admin Meeting Endpoints ---

@router.get("/admin/meetings")
def get_all_meetings(
    department_id: Optional[int] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """Get all meetings (admin)"""
    query = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    )

    if department_id:
        query = query.filter(Meeting.department_id == department_id)

    if from_date:
        try:
            from_dt = date.fromisoformat(from_date)
            query = query.filter(Meeting.meeting_date >= from_dt)
        except ValueError:
            pass

    if to_date:
        try:
            to_dt = date.fromisoformat(to_date)
            query = query.filter(Meeting.meeting_date <= to_dt)
        except ValueError:
            pass

    meetings = query.order_by(Meeting.meeting_date.desc(), Meeting.start_slot).all()

    return {
        "meetings": [format_meeting_response(m, db) for m in meetings],
        "total": len(meetings)
    }


@router.post("/admin/meetings")
def create_admin_meeting(data: MeetingCreate, request: Request = None, db: Session = Depends(get_db)):
    """Create a meeting (admin) - supports single dept, all leaders, multi-dept, individuals, and recurring"""

    if data.start_slot < 0 or data.end_slot > 48 or data.start_slot >= data.end_slot:
        raise HTTPException(status_code=400, detail="Invalid time slots")

    # Determine meeting type and validate
    is_general = data.is_general
    target_dept_ids_str = None
    target_member_ids_str = None
    target_leadership_roles_str = None
    department_id = None

    if is_general:
        # All leaders meeting - no specific department
        pass
    elif data.target_leadership_roles and len(data.target_leadership_roles) > 0:
        # Leadership roles meeting (HODs, Deacons, Elders)
        valid_roles = ["hod", "pastor", "deacon", "elder", "service_manager"]
        invalid = [r for r in data.target_leadership_roles if r not in valid_roles]
        if invalid:
            raise HTTPException(status_code=400, detail=f"Invalid roles: {invalid}. Valid roles are: {valid_roles}")
        target_leadership_roles_str = json.dumps(data.target_leadership_roles)
    elif data.target_member_ids and len(data.target_member_ids) > 0:
        # Individual members meeting
        # Validate all members exist
        for member_id in data.target_member_ids:
            member = db.query(Member).filter(Member.id == member_id).first()
            if not member:
                raise HTTPException(status_code=404, detail=f"Member {member_id} not found")
        target_member_ids_str = json.dumps(data.target_member_ids)
    elif data.target_department_ids and len(data.target_department_ids) > 0:
        # Multi-department meeting
        # Validate all departments exist
        for dept_id in data.target_department_ids:
            dept = db.query(Department).filter(Department.id == dept_id).first()
            if not dept:
                raise HTTPException(status_code=404, detail=f"Department {dept_id} not found")
        target_dept_ids_str = json.dumps(data.target_department_ids)
    elif data.department_id:
        # Single department meeting
        department = db.query(Department).filter(Department.id == data.department_id).first()
        if not department:
            raise HTTPException(status_code=404, detail="Department not found")

        department_id = data.department_id
    else:
        raise HTTPException(status_code=400, detail="Meeting must target a department, multiple departments, leadership roles, specific members, or all leaders")

    # Generate meeting dates (single or recurring)
    meeting_dates = [data.meeting_date]
    recurrence_group_id = None

    if data.recurrence and data.recurrence != 'none' and data.recurrence_end_date:
        if data.recurrence_end_date <= data.meeting_date:
            raise HTTPException(status_code=400, detail="Recurrence end date must be after meeting date")

        meeting_dates = generate_recurring_dates(data.meeting_date, data.recurrence, data.recurrence_end_date)
        recurrence_group_id = str(uuid.uuid4())

    # Check availability for all dates (only for department-based meetings)
    conflicts = []
    dept_ids_to_check = []
    if is_general:
        dept_ids_to_check = []  # No specific department to check
    elif target_member_ids_str:
        dept_ids_to_check = []  # Individual meeting - no department conflicts
    elif data.target_department_ids:
        dept_ids_to_check = data.target_department_ids
    elif department_id:
        dept_ids_to_check = [department_id]

    for meeting_date in meeting_dates:
        for dept_id in dept_ids_to_check:
            available, conflict_reason = check_slot_availability(
                db, dept_id, meeting_date, data.start_slot, data.end_slot
            )
            if not available:
                dept = db.query(Department).filter(Department.id == dept_id).first()
                conflicts.append(f"{meeting_date.isoformat()} ({dept.name if dept else 'Unknown'}): {conflict_reason}")

    if conflicts:
        if len(conflicts) == 1:
            raise HTTPException(status_code=409, detail=conflicts[0])
        else:
            raise HTTPException(status_code=409, detail=f"Conflicts found: {'; '.join(conflicts[:3])}" +
                                (f" and {len(conflicts) - 3} more" if len(conflicts) > 3 else ""))

    # Idempotency: detect a recent duplicate of the anchor meeting (double-click,
    # network retry, impatient admin). Returns the existing series instead of
    # creating another one.
    existing_dup = find_duplicate_meeting(
        db,
        title=data.title,
        meeting_date=data.meeting_date,
        start_slot=data.start_slot,
        end_slot=data.end_slot,
        department_id=department_id,
        target_department_ids=target_dept_ids_str,
        target_member_ids=target_member_ids_str,
        target_leadership_roles=target_leadership_roles_str,
        is_general=1 if is_general else 0,
    )
    if existing_dup:
        existing_full = db.query(Meeting).options(
            joinedload(Meeting.department),
            joinedload(Meeting.created_by)
        ).filter(Meeting.id == existing_dup.id).first()
        # Count occurrences in the series (if it was a recurring series)
        occurrence_count = 1
        if existing_dup.recurrence_group_id:
            occurrence_count = db.query(Meeting).filter(
                Meeting.recurrence_group_id == existing_dup.recurrence_group_id
            ).count()
        return {
            "success": True,
            "meeting": format_meeting_response(existing_full, db),
            "meetings_created": occurrence_count,
            "recurrence_group_id": existing_dup.recurrence_group_id,
            "duplicate_suppressed": True,
        }

    # Create meetings for all dates
    created_meetings = []
    for mtg_date in meeting_dates:
        meeting = Meeting(
            department_id=department_id,
            created_by_id=None,  # Admin-created
            title=data.title,
            description=data.description,
            meeting_date=mtg_date,
            start_slot=data.start_slot,
            end_slot=data.end_slot,
            location=data.location,
            meeting_link=data.meeting_link,
            is_general=1 if is_general else 0,
            target_department_ids=target_dept_ids_str,
            target_member_ids=target_member_ids_str,
            target_leadership_roles=target_leadership_roles_str,
            recurrence_group_id=recurrence_group_id
        )
        db.add(meeting)
        created_meetings.append(meeting)

    db.commit()

    # Refresh all meetings
    for meeting in created_meetings:
        db.refresh(meeting)

    # Get the first meeting with relationships for response
    first_meeting = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(Meeting.id == created_meetings[0].id).first()

    # Dispatch notification for the first meeting only (or series)
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        # Determine recipients based on meeting type
        member_ids = set()
        recipients = []
        dept_name = None
        target_dept_ids = []

        if is_general:
            # All approved members
            members = db.query(Member).join(MemberDepartment).filter(
                MemberDepartment.status == "approved"
            ).distinct().all()
            member_ids = set(m.id for m in members)
            recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone} for m in members if m.email]
            dept_name = "All Leaders"
            # Get all department IDs for HOD lookup
            all_depts = db.query(Department.id).all()
            target_dept_ids = [d[0] for d in all_depts]
        elif data.target_leadership_roles:
            # Members with specific leadership roles
            role_labels = {"hod": "HODs", "pastor": "Pastors", "deacon": "Deacons", "elder": "Elders", "service_manager": "Service Managers"}
            dept_name = ", ".join([role_labels.get(r, r.title()) for r in data.target_leadership_roles])
            members_set = set()

            for role in data.target_leadership_roles:
                if role == "hod":
                    # Get all department leaders AND vice-leaders.
                    hod_depts = db.query(Department).filter(
                        or_(Department.hod_member_id.isnot(None),
                            Department.vice_member_id.isnot(None))
                    ).all()
                    hod_ids = ([d.hod_member_id for d in hod_depts if d.hod_member_id]
                               + [d.vice_member_id for d in hod_depts if d.vice_member_id])
                    hods = db.query(Member).filter(Member.id.in_(hod_ids)).all()
                    for m in hods:
                        members_set.add(m)
                else:
                    # Get members with this role in leadership_roles JSON
                    all_members = db.query(Member).filter(Member.leadership_roles.isnot(None)).all()
                    for m in all_members:
                        try:
                            m_roles = json.loads(m.leadership_roles) if isinstance(m.leadership_roles, str) else m.leadership_roles
                            if role in m_roles:
                                members_set.add(m)
                        except (ValueError, TypeError):
                            pass

            member_ids = set(m.id for m in members_set)
            recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone} for m in members_set if m.email]
        elif data.target_member_ids:
            # Specific individual members
            members = db.query(Member).filter(Member.id.in_(data.target_member_ids)).all()
            member_ids = set(m.id for m in members)
            recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone} for m in members if m.email]
            dept_name = f"{len(members)} Selected Members"
        elif data.target_department_ids:
            # Members from specified departments
            members = db.query(Member).join(MemberDepartment).filter(
                MemberDepartment.department_id.in_(data.target_department_ids),
                MemberDepartment.status == "approved"
            ).distinct().all()
            member_ids = set(m.id for m in members)
            recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone} for m in members if m.email]
            depts = db.query(Department).filter(Department.id.in_(data.target_department_ids)).all()
            dept_name = ", ".join([d.name for d in depts])
            target_dept_ids = data.target_department_ids
        elif department_id:
            # Single department
            members = db.query(Member).join(MemberDepartment).filter(
                MemberDepartment.department_id == department_id,
                MemberDepartment.status == "approved"
            ).all()
            member_ids = set(m.id for m in members)
            recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone} for m in members if m.email]
            dept = db.query(Department).filter(Department.id == department_id).first()
            dept_name = dept.name if dept else None
            target_dept_ids = [department_id]

        # Include leaders AND vice-leaders of relevant departments if not already in recipients
        if target_dept_ids:
            hod_depts = db.query(Department).filter(
                Department.id.in_(target_dept_ids),
                or_(Department.hod_member_id.isnot(None),
                    Department.vice_member_id.isnot(None))
            ).all()
            hod_ids = [mid for d in hod_depts for mid in (d.hod_member_id, d.vice_member_id)
                       if mid and mid not in member_ids]
            if hod_ids:
                hods = db.query(Member).filter(Member.id.in_(hod_ids)).all()
                for hod in hods:
                    if hod.email:
                        recipients.append({"id": hod.id, "name": hod.full_name, "email": hod.email, "phone": hod.phone})

        if recipients:
            # Include recurrence info in notification
            recurrence_info = None
            if len(created_meetings) > 1:
                recurrence_info = f"This is a recurring meeting ({len(created_meetings)} occurrences until {meeting_dates[-1].isoformat()})"

            dispatch_event(db, EventType.MEETING_CREATED, {
                "meeting_id": first_meeting.id,
                "title": first_meeting.title,
                "description": first_meeting.description,
                "meeting_date": first_meeting.meeting_date.isoformat() if first_meeting.meeting_date else None,
                "start_time": slot_to_time(first_meeting.start_slot),
                "end_time": slot_to_time(first_meeting.end_slot),
                "location": first_meeting.location,
                "meeting_link": first_meeting.meeting_link,
                "department_name": dept_name,
                "is_general": is_general,
                "recurrence_info": recurrence_info,
                "idem_scope": str(first_meeting.id),
                "recipients": recipients
            })
    except Exception as e:
        print(f"Failed to dispatch notification: {e}")

    if request:
        _log_admin_action(request, db, "create_meeting", "meeting", created_meetings[0].id,
                          f"Created meeting '{data.title}' ({len(created_meetings)} occurrence(s))")
        db.commit()

    return {
        "success": True,
        "meeting": format_meeting_response(first_meeting, db),
        "meetings_created": len(created_meetings),
        "recurrence_group_id": recurrence_group_id
    }


@router.put("/admin/meetings/{meeting_id}")
def update_admin_meeting(
    meeting_id: int,
    data: MeetingUpdate,
    request: Request,
    db: Session = Depends(get_db)
):
    """Update any meeting (admin)"""
    meeting = db.query(Meeting).options(
        joinedload(Meeting.department),
        joinedload(Meeting.created_by)
    ).filter(Meeting.id == meeting_id).first()

    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    # Handle date/slot changes with conflict check
    new_date = data.meeting_date if data.meeting_date else meeting.meeting_date
    new_start = data.start_slot if data.start_slot is not None else meeting.start_slot
    new_end = data.end_slot if data.end_slot is not None else meeting.end_slot

    if new_start < 0 or new_end > 48 or new_start >= new_end:
        raise HTTPException(status_code=400, detail="Invalid time slots")

    if new_date != meeting.meeting_date or new_start != meeting.start_slot or new_end != meeting.end_slot:
        available, conflict_reason = check_slot_availability(
            db, meeting.department_id, new_date, new_start, new_end, exclude_meeting_id=meeting_id
        )
        if not available:
            raise HTTPException(status_code=409, detail=conflict_reason or "Time slot not available")

    if data.title is not None:
        meeting.title = data.title
    if data.description is not None:
        meeting.description = data.description
    if data.meeting_date is not None:
        meeting.meeting_date = data.meeting_date
    if data.start_slot is not None:
        meeting.start_slot = data.start_slot
    if data.end_slot is not None:
        meeting.end_slot = data.end_slot
    if data.location is not None:
        meeting.location = data.location
    if data.meeting_link is not None:
        meeting.meeting_link = data.meeting_link

    db.commit()
    db.refresh(meeting)

    _log_admin_action(request, db, "update_meeting", "meeting", meeting_id, f"Updated meeting '{meeting.title}'")
    db.commit()

    return {"success": True, "meeting": format_meeting_response(meeting, db)}


@router.delete("/admin/meetings/{meeting_id}")
def delete_admin_meeting(
    meeting_id: int,
    request: Request,
    delete_scope: str = Query("single", description="single, future, or all"),
    db: Session = Depends(get_db)
):
    """Delete meeting(s) - supports single, future (this and future), or all in recurring series"""
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    deleted_count = 1

    if delete_scope in ("future", "all") and meeting.recurrence_group_id:
        # Delete multiple meetings in the recurring series
        query = db.query(Meeting).filter(
            Meeting.recurrence_group_id == meeting.recurrence_group_id
        )

        if delete_scope == "future":
            # Delete this meeting and all future ones in the series
            query = query.filter(Meeting.meeting_date >= meeting.meeting_date)

        meetings_to_delete = query.all()
        deleted_count = len(meetings_to_delete)

        for m in meetings_to_delete:
            db.delete(m)
    else:
        # Delete only this single meeting
        db.delete(meeting)

    db.commit()

    _log_admin_action(request, db, "delete_meeting", "meeting", meeting_id,
                      f"Deleted {deleted_count} meeting(s) (scope: {delete_scope})")
    db.commit()

    message = f"Deleted {deleted_count} meeting(s)" if deleted_count > 1 else "Meeting deleted"
    return {"success": True, "message": message, "deleted_count": deleted_count}


@router.get("/admin/meetings/{meeting_id}/rsvps")
def get_meeting_rsvps(meeting_id: int, db: Session = Depends(get_db)):
    """Get all RSVPs for a meeting (admin)"""
    meeting = db.query(Meeting).options(
        joinedload(Meeting.department)
    ).filter(Meeting.id == meeting_id).first()

    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    rsvps = db.query(MeetingRSVP).options(
        joinedload(MeetingRSVP.member)
    ).filter(MeetingRSVP.meeting_id == meeting_id).all()

    return {
        "meeting_id": meeting_id,
        "meeting_title": meeting.title,
        "department_name": meeting.department.name if meeting.department else None,
        "rsvps": [
            {
                "id": r.id,
                "member_id": r.member_id,
                "member_name": r.member.full_name if r.member else None,
                "member_phone": r.member.phone if r.member else None,
                "response": r.response,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None
            }
            for r in rsvps
        ],
        "total": len(rsvps),
        "attending": sum(1 for r in rsvps if r.response == "attending"),
        "not_attending": sum(1 for r in rsvps if r.response == "not_attending")
    }


# ============ POSTER REQUEST ENDPOINTS ============

def format_poster_request(pr: PosterRequest) -> dict:
    """Format a poster request for API response"""
    import json

    # Parse speakers from JSON
    speakers = None
    if pr.speakers:
        try:
            speakers = json.loads(pr.speakers)
        except (json.JSONDecodeError, TypeError):
            speakers = None

    # Parse output_formats from JSON
    output_formats = None
    if pr.output_formats:
        try:
            output_formats = json.loads(pr.output_formats)
        except (json.JSONDecodeError, TypeError):
            output_formats = None

    return {
        "id": pr.id,
        "requester_id": pr.requester_id,
        "requester_name": pr.requester.full_name if pr.requester else None,
        "requester_email": pr.requester.email if pr.requester else None,
        "event_name": pr.event_name,
        "ministry_department": pr.ministry_department,
        "event_date": pr.event_date.isoformat() if pr.event_date else None,
        "event_time": pr.event_time,
        "venue_platform": pr.venue_platform,
        "speakers": speakers,
        "theme_tagline": pr.theme_tagline,
        "scripture": pr.scripture,
        "target_audience": pr.target_audience,
        "purpose": pr.purpose,
        "output_formats": output_formats,
        "additional_notes": pr.additional_notes,
        "status": pr.status,
        "acknowledged_by_id": pr.acknowledged_by_id,
        "acknowledged_by_name": pr.acknowledged_by.full_name if pr.acknowledged_by else None,
        "acknowledged_at": pr.acknowledged_at.isoformat() if pr.acknowledged_at else None,
        "created_at": pr.created_at.isoformat() if pr.created_at else None
    }


@router.post("/poster-requests")
def create_poster_request(
    data: PosterRequestCreate,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Submit a new poster request (requires member login)"""
    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Serialize speakers and output_formats to JSON
    import json
    speakers_json = None
    if data.speakers:
        speakers_json = json.dumps([s.model_dump() for s in data.speakers])

    output_formats_json = None
    if data.output_formats:
        output_formats_json = json.dumps(data.output_formats)

    # Create the poster request
    pr = PosterRequest(
        requester_id=member.id,
        event_name=data.event_name,
        ministry_department=data.ministry_department,
        event_date=data.event_date,
        event_time=data.event_time,
        venue_platform=data.venue_platform,
        speakers=speakers_json,
        theme_tagline=data.theme_tagline,
        scripture=data.scripture,
        target_audience=data.target_audience,
        purpose=data.purpose,
        output_formats=output_formats_json,
        additional_notes=data.additional_notes,
        status="pending"
    )
    db.add(pr)
    db.flush()
    _log_member_action(request, db, member, "create_poster_request", "poster_request", pr.id,
        f"Poster request: {data.event_name}")
    db.commit()
    db.refresh(pr)

    # Get configured department for poster requests
    dept_setting = db.query(Settings).filter(Settings.key == "poster_request_department_id").first()
    if dept_setting and dept_setting.value:
        try:
            dept_id = int(dept_setting.value)
            # Get all members of that department
            dept_members = db.query(Member).join(MemberDepartment).filter(
                MemberDepartment.department_id == dept_id,
                MemberDepartment.status == "approved"
            ).all()

            # Also include HOD
            dept = db.query(Department).filter(Department.id == dept_id).first()
            if dept and dept.hod_member_id:
                hod = db.query(Member).filter(Member.id == dept.hod_member_id).first()
                if hod and hod not in dept_members:
                    dept_members.append(hod)

            # Send email notifications
            try:
                from notifications.dispatcher import dispatch_event
                from notifications.events import EventType

                recipients = [{"id": m.id, "name": m.full_name, "email": m.email, "phone": m.phone}
                              for m in dept_members if m.email]

                # Format speakers for display
                speakers_display = None
                if speakers_json:
                    try:
                        speakers_list = json.loads(speakers_json)
                        speakers_display = ", ".join([
                            f"{s['name']} ({s['role']})" for s in speakers_list
                        ])
                    except:
                        pass

                # Format output formats for display
                output_formats_display = None
                if output_formats_json:
                    try:
                        formats_list = json.loads(output_formats_json)
                        format_labels = {'projector': 'Projector', 'social_media': 'Social Media', 'print': 'Print'}
                        output_formats_display = ", ".join([format_labels.get(f, f) for f in formats_list])
                    except:
                        pass

                if recipients:
                    dispatch_event(db, EventType.POSTER_REQUEST_SUBMITTED, {
                        "request_id": pr.id,
                        "event_name": pr.event_name,
                        "ministry_department": pr.ministry_department or "Not specified",
                        "event_date": pr.event_date.isoformat() if pr.event_date else None,
                        "event_time": pr.event_time,
                        "venue_platform": pr.venue_platform,
                        "requester_name": member.full_name,
                        "requester_email": member.email,
                        "purpose": pr.purpose,
                        "speakers_display": speakers_display,
                        "output_formats_display": output_formats_display,
                        "theme_tagline": pr.theme_tagline,
                        "scripture": pr.scripture,
                        "target_audience": pr.target_audience,
                        "additional_notes": pr.additional_notes,
                        "idem_scope": str(pr.id),
                        "recipients": recipients
                    })
            except Exception as e:
                print(f"Failed to dispatch poster request notification: {e}")

        except (ValueError, TypeError):
            pass

    return {"success": True, "request": format_poster_request(pr)}


@router.get("/poster-requests")
def get_poster_requests(
    phone: str = Query(...),
    status: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Get poster requests - for design team members shows all pending, for others shows their own"""
    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Check if member is in the poster request department
    dept_setting = db.query(Settings).filter(Settings.key == "poster_request_department_id").first()
    is_design_team = False

    if dept_setting and dept_setting.value:
        try:
            dept_id = int(dept_setting.value)
            # Check membership
            membership = db.query(MemberDepartment).filter(
                MemberDepartment.member_id == member.id,
                MemberDepartment.department_id == dept_id,
                MemberDepartment.status == "approved"
            ).first()
            if membership:
                is_design_team = True

            # Check if HOD
            dept = db.query(Department).filter(Department.id == dept_id).first()
            if dept and _dept_role_for(dept, member.id) is not None:
                is_design_team = True
        except (ValueError, TypeError):
            pass

    # Build query
    query = db.query(PosterRequest).options(
        joinedload(PosterRequest.requester),
        joinedload(PosterRequest.acknowledged_by)
    )

    if is_design_team:
        # Design team sees all requests
        if status:
            query = query.filter(PosterRequest.status == status)
    else:
        # Others see only their own requests
        query = query.filter(PosterRequest.requester_id == member.id)
        if status:
            query = query.filter(PosterRequest.status == status)

    requests = query.order_by(PosterRequest.created_at.desc()).all()

    return {
        "requests": [format_poster_request(pr) for pr in requests],
        "is_design_team": is_design_team,
        "total": len(requests)
    }


@router.put("/poster-requests/{request_id}/acknowledge")
def acknowledge_poster_request(
    request_id: int,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Acknowledge a poster request (design team only)"""
    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Check if member is in the poster request department
    dept_setting = db.query(Settings).filter(Settings.key == "poster_request_department_id").first()
    is_design_team = False

    if dept_setting and dept_setting.value:
        try:
            dept_id = int(dept_setting.value)
            membership = db.query(MemberDepartment).filter(
                MemberDepartment.member_id == member.id,
                MemberDepartment.department_id == dept_id,
                MemberDepartment.status == "approved"
            ).first()
            if membership:
                is_design_team = True

            dept = db.query(Department).filter(Department.id == dept_id).first()
            if dept and _dept_role_for(dept, member.id) is not None:
                is_design_team = True
        except (ValueError, TypeError):
            pass

    if not is_design_team:
        raise HTTPException(status_code=403, detail="Only design team members can acknowledge requests")

    # Find the request
    pr = db.query(PosterRequest).options(
        joinedload(PosterRequest.requester)
    ).filter(PosterRequest.id == request_id).first()

    if not pr:
        raise HTTPException(status_code=404, detail="Request not found")

    if pr.status != "pending":
        raise HTTPException(status_code=400, detail="Request has already been acknowledged")

    # Update the request
    pr.status = "acknowledged"
    pr.acknowledged_by_id = member.id
    pr.acknowledged_at = datetime.now()
    db.commit()
    db.refresh(pr)

    # Notify the requester
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        if pr.requester and pr.requester.email:
            dispatch_event(db, EventType.POSTER_REQUEST_ACKNOWLEDGED, {
                "request_id": pr.id,
                "event_name": pr.event_name,
                "acknowledged_by_name": member.full_name,
                "idem_scope": str(pr.id),
                "recipients": [{
                    "id": pr.requester.id,
                    "name": pr.requester.full_name,
                    "email": pr.requester.email,
                    "phone": pr.requester.phone
                }]
            })
    except Exception as e:
        print(f"Failed to dispatch acknowledgment notification: {e}")

    _log_member_action(request, db, member, "acknowledge_poster_request", "poster_request", request_id,
                       f"Acknowledged poster request '{pr.event_name}'")
    db.commit()

    return {"success": True, "request": format_poster_request(pr)}


@router.put("/poster-requests/{request_id}/complete")
def complete_poster_request(
    request_id: int,
    request: Request,
    phone: str = Query(...),
    db: Session = Depends(get_db)
):
    """Mark a poster request as complete (design team only)"""
    # Find member by phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member = None
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member = m
            break

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    # Check if member is in the poster request department
    dept_setting = db.query(Settings).filter(Settings.key == "poster_request_department_id").first()
    is_design_team = False

    if dept_setting and dept_setting.value:
        try:
            dept_id = int(dept_setting.value)
            membership = db.query(MemberDepartment).filter(
                MemberDepartment.member_id == member.id,
                MemberDepartment.department_id == dept_id,
                MemberDepartment.status == "approved"
            ).first()
            if membership:
                is_design_team = True

            dept = db.query(Department).filter(Department.id == dept_id).first()
            if dept and _dept_role_for(dept, member.id) is not None:
                is_design_team = True
        except (ValueError, TypeError):
            pass

    if not is_design_team:
        raise HTTPException(status_code=403, detail="Only design team members can complete requests")

    # Find the request
    pr = db.query(PosterRequest).options(
        joinedload(PosterRequest.requester),
        joinedload(PosterRequest.acknowledged_by)
    ).filter(PosterRequest.id == request_id).first()

    if not pr:
        raise HTTPException(status_code=404, detail="Request not found")

    if pr.status != "acknowledged":
        raise HTTPException(status_code=400, detail="Request must be in 'processing' status to mark as done")

    # Update the request
    pr.status = "completed"
    pr.completed_at = datetime.now()
    db.commit()
    db.refresh(pr)

    # Notify the requester that poster is ready
    try:
        from notifications.dispatcher import dispatch_event
        from notifications.events import EventType

        if pr.requester and pr.requester.email:
            dispatch_event(db, EventType.POSTER_REQUEST_COMPLETED, {
                "request_id": pr.id,
                "event_name": pr.event_name,
                "event_date": pr.event_date.isoformat() if pr.event_date else None,
                "completed_by_name": member.full_name,
                "idem_scope": str(pr.id),
                "recipients": [{
                    "id": pr.requester.id,
                    "name": pr.requester.full_name,
                    "email": pr.requester.email,
                    "phone": pr.requester.phone
                }]
            })
    except Exception as e:
        print(f"Failed to dispatch completion notification: {e}")

    _log_member_action(request, db, member, "complete_poster_request", "poster_request", request_id,
                       f"Completed poster request '{pr.event_name}'")
    db.commit()

    return {"success": True, "request": format_poster_request(pr)}


@router.get("/admin/poster-requests")
def get_all_poster_requests(
    status: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Admin: Get all poster requests"""
    query = db.query(PosterRequest).options(
        joinedload(PosterRequest.requester),
        joinedload(PosterRequest.acknowledged_by)
    )

    if status:
        query = query.filter(PosterRequest.status == status)

    requests = query.order_by(PosterRequest.created_at.desc()).all()

    return {
        "requests": [format_poster_request(pr) for pr in requests],
        "total": len(requests)
    }


@router.get("/admin/settings/poster-request-department")
def get_poster_request_department(db: Session = Depends(get_db)):
    """Get the configured department for handling poster requests"""
    setting = db.query(Settings).filter(Settings.key == "poster_request_department_id").first()
    dept_id = setting.value if setting else None

    dept = None
    if dept_id:
        try:
            dept = db.query(Department).filter(Department.id == int(dept_id)).first()
        except (ValueError, TypeError):
            pass

    return {
        "department_id": int(dept_id) if dept_id else None,
        "department_name": dept.name if dept else None
    }


@router.put("/admin/settings/poster-request-department")
def set_poster_request_department(
    department_id: int = Body(..., embed=True),
    request: Request = None,
    db: Session = Depends(get_db)
):
    """Set the department that handles poster requests"""
    # Validate department exists
    dept = db.query(Department).filter(Department.id == department_id).first()
    if not dept:
        raise HTTPException(status_code=404, detail="Department not found")

    # Update or create setting
    setting = db.query(Settings).filter(Settings.key == "poster_request_department_id").first()
    if setting:
        setting.value = str(department_id)
    else:
        setting = Settings(key="poster_request_department_id", value=str(department_id))
        db.add(setting)

    db.commit()

    if request:
        _log_admin_action(request, db, "update_settings", "settings", None, f"Set poster request department to '{dept.name}'")
        db.commit()

    return {"success": True, "department_id": department_id, "department_name": dept.name}


# ============ FEATURE FLAGS ============

@router.get("/admin/features/source")
def get_features_source(request: Request):
    """Return whether features are driven by church-manager or local settings."""
    import os
    cm_url = os.environ.get("CHURCH_MANAGER_URL", "")
    cm_key = os.environ.get("CHURCH_MANAGER_API_KEY", "")
    connected = bool(cm_url and cm_key)
    assembly = getattr(request.state, "assembly", {})
    return {
        "source": "church_manager" if (connected and assembly.get("id")) else "local",
        "church_manager_url": cm_url if connected else None,
        "assembly_id": assembly.get("id"),
        "multi_tenant": True,
    }


@router.get("/admin/features")
def get_feature_flags(db: Session = Depends(get_db)):
    """Return current feature flags merged with their metadata."""
    from features import FEATURES, get_features
    resolved = get_features(db)
    return [
        {
            "key": key,
            "label": meta["label"],
            "group": meta["group"],
            "description": meta["description"],
            "default": meta["default"],
            "enabled": resolved[key],
        }
        for key, meta in FEATURES.items()
    ]


@router.put("/admin/features")
def save_feature_flags(
    flags: dict = Body(...),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Save feature flag overrides.

    Body: { "kg": true, "giving": false, ... }
    Only keys present in FEATURES are accepted; unknown keys are ignored.
    """
    from features import FEATURES, invalidate_cache

    if request and not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin access required")

    from features import FEATURES as _F
    updated = []
    for key, value in flags.items():
        if key not in _F:
            continue
        db_key = f"feature_{key}"
        setting = db.query(Settings).filter(Settings.key == db_key).first()
        str_val = "true" if bool(value) else "false"
        if setting:
            setting.value = str_val
        else:
            db.add(Settings(key=db_key, value=str_val))
        updated.append(key)

    db.commit()
    invalidate_cache()

    if request:
        _log_admin_action(request, db, "update_features", "settings", None,
                          f"Updated feature flags: {', '.join(updated)}")
        db.commit()

    return {"updated": updated}


# ============ NOTIFICATION ENDPOINTS ============

@router.get("/admin/notifications/email-settings")
def get_email_settings(db: Session = Depends(get_db)):
    """Get all email settings (SMTP and Resend), passwords masked"""
    all_keys = [
        'smtp_enabled', 'smtp_host', 'smtp_port',
        'smtp_username', 'smtp_password',
        'smtp_from_name', 'smtp_from_email', 'smtp_reply_to',
        'resend_enabled', 'resend_api_key',
        'resend_from_name', 'resend_from_email', 'resend_reply_to',
        'reply_to',
    ]
    settings = db.query(Settings).filter(Settings.key.in_(all_keys)).all()
    result = {s.key: s.value for s in settings}

    # Mask secrets
    if result.get('smtp_password'):
        result['smtp_password'] = '********'
    if result.get('resend_api_key'):
        result['resend_api_key'] = '********'

    return result


@router.get("/admin/notifications/smtp-settings")
def get_smtp_settings(db: Session = Depends(get_db)):
    """Get SMTP settings (password is masked) - legacy endpoint"""
    smtp_keys = [
        'smtp_enabled', 'smtp_host', 'smtp_port',
        'smtp_username', 'smtp_password',
        'smtp_from_name', 'smtp_from_email'
    ]
    settings = db.query(Settings).filter(Settings.key.in_(smtp_keys)).all()
    result = {s.key: s.value for s in settings}

    # Mask the password
    if result.get('smtp_password'):
        result['smtp_password'] = '********' if result['smtp_password'] else ''

    return result


@router.put("/admin/notifications/smtp-settings")
def update_smtp_settings(data: SMTPSettingsUpdate, db: Session = Depends(get_db)):
    """Update SMTP / Resend settings (the form sends both through this endpoint)."""
    updates = data.model_dump(exclude_none=True)

    for key, value in updates.items():
        # Skip secret update if it's the masked value
        if key in ('smtp_password', 'resend_api_key') and value == '********':
            continue

        setting = db.query(Settings).filter(Settings.key == key).first()
        if setting:
            setting.value = value
        else:
            db.add(Settings(key=key, value=value))

    db.commit()
    return {"success": True}


@router.post("/admin/notifications/test-email")
def send_test_email(data: TestEmailRequest, db: Session = Depends(get_db)):
    """Send a test email through rfm-notify."""
    from notifications.channels.rfm_notify import RfmNotifyChannel

    channel = RfmNotifyChannel()
    if not channel.is_configured():
        raise HTTPException(
            status_code=400,
            detail="rfm-notify not configured. Set RFM_NOTIFY_URL and RFM_NOTIFY_API_KEY env vars.",
        )

    # Reachability check (hits /health, no auth)
    conn_success, conn_error = channel.test_connection()
    if not conn_success:
        raise HTTPException(status_code=400, detail=f"Connection failed: {conn_error}")

    html = (
        "<div style='font-family:system-ui,sans-serif;padding:24px'>"
        "<h2 style='color:#5b21b6'>Test email from Revival Fire Ministries Portal</h2>"
        "<p>If you received this, the portal is correctly routing email through rfm-notify.</p>"
        "</div>"
    )
    success, error = channel.send(
        data.to_email,
        "Test email from Revival Fire Ministries Portal",
        html,
        event_code="portal.test_email",
        idempotency_key=f"test_email:{data.to_email}:{int(__import__('time').time())}",
    )
    if not success:
        raise HTTPException(status_code=400, detail=f"Failed to send: {error}")

    return {"success": True, "message": f"Test email sent via rfm-notify to {data.to_email}"}


@router.get("/admin/notifications/config")
def get_notification_configs(db: Session = Depends(get_db)):
    """Get all notification event configurations"""
    from notifications.events import EventType, EVENT_LABELS, EVENT_DESCRIPTIONS

    configs = db.query(NotificationConfig).all()
    config_map = {c.event_type: c for c in configs}

    result = []
    for event_type in EventType:
        config = config_map.get(event_type.value)
        result.append({
            "event_type": event_type.value,
            "label": EVENT_LABELS.get(event_type, event_type.value),
            "description": EVENT_DESCRIPTIONS.get(event_type, ""),
            "email_enabled": bool(config.email_enabled) if config else True,
            "sms_enabled": bool(config.sms_enabled) if config else False,
            "push_enabled": bool(config.push_enabled) if config else False
        })

    return result


@router.put("/admin/notifications/config/{event_type}")
def update_notification_config(
    event_type: str,
    data: NotificationConfigUpdate,
    db: Session = Depends(get_db)
):
    """Update notification config for a specific event type"""
    from notifications.events import EventType

    # Validate event type
    valid_types = [e.value for e in EventType]
    if event_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Invalid event type: {event_type}")

    config = db.query(NotificationConfig).filter(
        NotificationConfig.event_type == event_type
    ).first()

    if not config:
        config = NotificationConfig(event_type=event_type)
        db.add(config)

    if data.email_enabled is not None:
        config.email_enabled = data.email_enabled
    if data.sms_enabled is not None:
        config.sms_enabled = data.sms_enabled
    if data.push_enabled is not None:
        config.push_enabled = data.push_enabled

    db.commit()
    return {"success": True, "event_type": event_type}


@router.get("/admin/notifications/logs")
def get_notification_logs(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    status: Optional[str] = Query(None),
    event_type: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """Get notification logs with pagination and filtering"""
    query = db.query(NotificationLog)

    if status:
        query = query.filter(NotificationLog.status == status)
    if event_type:
        query = query.filter(NotificationLog.event_type == event_type)

    total = query.count()
    logs = query.order_by(NotificationLog.created_at.desc()).offset(offset).limit(limit).all()

    return {
        "logs": [
            {
                "id": log.id,
                "event_type": log.event_type,
                "channel": log.channel,
                "recipient_email": log.recipient_email,
                "recipient_phone": log.recipient_phone,
                "subject": log.subject,
                "status": log.status,
                "error_message": log.error_message,
                "sent_at": log.sent_at.isoformat() if log.sent_at else None,
                "created_at": log.created_at.isoformat() if log.created_at else None
            }
            for log in logs
        ],
        "total": total,
        "limit": limit,
        "offset": offset
    }


# ============ SCHEDULER / REMINDERS ============

@router.get("/admin/scheduler/status")
def get_scheduler_status():
    """Get the current status of the background scheduler"""
    from scheduler import get_scheduler_status
    return get_scheduler_status()


@router.post("/admin/scheduler/reminders/trigger")
def trigger_meeting_reminders(meeting_ids: Optional[List[int]] = Query(None)):
    """
    Manually trigger meeting reminders.

    Args:
        meeting_ids: Optional list of specific meeting IDs to include.
                    If not provided, sends for all upcoming meetings (today + tomorrow).
    """
    from scheduler import send_meeting_reminders
    result = send_meeting_reminders(meeting_ids=meeting_ids)
    return result


@router.post("/admin/scheduler/weekly-digest/trigger")
def trigger_weekly_service_digest(request: Request, db: Session = Depends(get_db)):
    """Manually send the week-ahead service digest to portal admins.

    Same email the Sunday 17:00 job sends; useful after changing the roster."""
    _require_committee_or_admin(request, db)
    from scheduler import send_weekly_service_digest
    result = send_weekly_service_digest(manual=True) or {}
    _log_admin_action(request, db, "trigger_weekly_service_digest", "schedule", None,
                      f"Sent week-ahead digest to {result.get('sent', 0)} admin(s)")
    db.commit()
    return result


@router.post("/admin/scheduler/reminders/preview")
def preview_meeting_reminders(db: Session = Depends(get_db)):
    """
    Preview which meetings would get reminders.
    Shows today's meetings.
    Does not send any emails, just returns the list.
    """
    from scheduler import get_meeting_recipients, slot_to_time

    now = datetime.now()
    today = now.date()
    today_str = today.isoformat()

    # Find today's meetings
    meetings = db.query(Meeting).options(
        joinedload(Meeting.department)
    ).filter(
        Meeting.meeting_date == today_str
    ).order_by(Meeting.start_slot).all()

    preview = []
    total_recipients = 0

    for meeting in meetings:
        recipients = get_meeting_recipients(db, meeting)
        total_recipients += len(recipients)

        preview.append({
            "id": meeting.id,
            "title": meeting.title,
            "date": meeting.meeting_date,
            "time": f"{slot_to_time(meeting.start_slot)} - {slot_to_time(meeting.end_slot)}",
            "location": meeting.location,
            "department": meeting.department.name if meeting.department else "All Leaders",
            "is_general": meeting.is_general,
            "recipient_count": len(recipients),
            "recipients": [
                {"name": r["name"], "email": r["email"]}
                for r in recipients[:10]  # Limit preview to first 10
            ],
            "more_recipients": max(0, len(recipients) - 10)
        })

    return {
        "today": today_str,
        "meetings_count": len(meetings),
        "total_recipients": total_recipients,
        "meetings": preview
    }


@router.post("/admin/meetings/{meeting_id}/send-invite")
def send_meeting_invite(meeting_id: int, request: Request, db: Session = Depends(get_db)):
    """
    Manually send meeting invite (RSVP request) to all members of the meeting's department.
    """
    from scheduler import get_meeting_recipients, slot_to_time
    from notifications.dispatcher import dispatch_event
    from notifications.events import EventType

    meeting = db.query(Meeting).options(
        joinedload(Meeting.department)
    ).filter(Meeting.id == meeting_id).first()

    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    recipients = get_meeting_recipients(db, meeting)

    if not recipients:
        return {
            "success": False,
            "message": "No recipients found for this meeting",
            "emails_sent": 0
        }

    # Prepare meeting data
    meeting_data = {
        "meeting_id": meeting.id,
        "title": meeting.title,
        "description": meeting.description,
        "meeting_date": meeting.meeting_date,
        "start_time": slot_to_time(meeting.start_slot),
        "end_time": slot_to_time(meeting.end_slot),
        "location": meeting.location,
        "meeting_link": meeting.meeting_link,
        "department_name": meeting.department.name if meeting.department else "All Leaders",
        "is_general": meeting.is_general,
        "idem_scope": str(meeting.id),
    }

    # Dispatch invite notification
    dispatch_event(
        db=db,
        event_type=EventType.MEETING_CREATED,
        data=meeting_data,
        recipients=recipients
    )

    _log_admin_action(request, db, "send_meeting_invite", "meeting", meeting_id,
                      f"Sent invite for '{meeting.title}' to {len(recipients)} recipient(s)")
    db.commit()

    return {
        "success": True,
        "message": f"Meeting invite sent to {len(recipients)} recipient(s)",
        "emails_sent": len(recipients)
    }


@router.post("/admin/meetings/{meeting_id}/send-reminder")
def send_meeting_reminder(meeting_id: int, request: Request, db: Session = Depends(get_db)):
    """
    Manually send meeting reminder to all members of the meeting's department.
    """
    from scheduler import get_meeting_recipients, slot_to_time
    from notifications.dispatcher import dispatch_event
    from notifications.events import EventType

    meeting = db.query(Meeting).options(
        joinedload(Meeting.department)
    ).filter(Meeting.id == meeting_id).first()

    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    recipients = get_meeting_recipients(db, meeting)

    if not recipients:
        return {
            "success": False,
            "message": "No recipients found for this meeting",
            "emails_sent": 0
        }

    # Prepare meeting data
    meeting_data = {
        "title": meeting.title,
        "meeting_date": meeting.meeting_date,
        "start_time": slot_to_time(meeting.start_slot),
        "end_time": slot_to_time(meeting.end_slot),
        "location": meeting.location,
        "department_name": meeting.department.name if meeting.department else "All Leaders",
        "meeting_link": meeting.meeting_link,
        "description": meeting.description,
        "idem_scope": f"{meeting.id}:{meeting.meeting_date.isoformat() if meeting.meeting_date else ''}",
    }

    # Dispatch reminder notification
    dispatch_event(
        db=db,
        event_type=EventType.MEETING_REMINDER,
        data=meeting_data,
        recipients=recipients
    )

    _log_admin_action(request, db, "send_meeting_reminder", "meeting", meeting_id,
                      f"Sent reminder for '{meeting.title}' to {len(recipients)} recipient(s)")
    db.commit()

    return {
        "success": True,
        "message": f"Meeting reminder sent to {len(recipients)} recipient(s)",
        "emails_sent": len(recipients)
    }


# ============ SERVICE PROGRAM ENDPOINTS ============

def _title_case_name(name: str) -> str:
    """Normalize a name to title case (first letter uppercase, rest lowercase per word)."""
    if not name:
        return name
    return " ".join(w.capitalize() for w in name.split())


def _get_titled_name(member: "Member") -> str:
    """Get member's full name with leadership title prefix (e.g., 'Pastor John Smith')."""
    name = _title_case_name(member.full_name)
    roles = member.leadership_roles or []
    if isinstance(roles, str):
        try:
            roles = json.loads(roles)
        except (ValueError, TypeError):
            roles = []
    roles = [str(r).strip().lower() for r in (roles or [])]
    for key, title in (("pastor", "Pastor"), ("elder", "Elder"), ("deacon", "Deacon"),
                       ("dr", "Dr"), ("mr", "Mr"), ("mrs", "Mrs")):
        if key in roles:
            return f"{title} {name}"
    return name


def _program_to_dict(program: ServiceProgram, public: bool = False, db: Session = None) -> dict:
    """Convert a ServiceProgram model to response dict.
    If public=True, the Close marker item is stripped and its time is used
    to calculate the duration of the last real program item.
    If db is provided, participant names are enriched with leadership titles."""
    # Hash is the updated_at unix timestamp - changes on every edit
    ts = program.updated_at or program.created_at
    hashcode = str(int(ts.timestamp())) if ts else "0"

    def _parse_json(val):
        if isinstance(val, str):
            try:
                return json.loads(val)
            except (json.JSONDecodeError, TypeError):
                return []
        return val or []

    # Get creator info with title
    created_by_name = None
    created_by_id = getattr(program, 'created_by_member_id', None)
    if created_by_id and hasattr(program, 'created_by') and program.created_by:
        created_by_name = _get_titled_name(program.created_by)

    items = _parse_json(program.program_items)

    if public and items:
        # Find and remove the Close marker, use its time for last item duration
        close_item = None
        real_items = []
        for it in items:
            if isinstance(it, dict) and (it.get("item") or "").lower() == "close":
                close_item = it
            else:
                real_items.append(it)
        # Calculate duration for the last real item using close time
        if close_item and real_items and close_item.get("time"):
            last = real_items[-1]
            if last.get("time"):
                try:
                    from datetime import datetime as _dt
                    start = _dt.strptime(last["time"], "%H:%M")
                    end = _dt.strptime(close_item["time"], "%H:%M")
                    diff_min = int((end - start).total_seconds() // 60)
                    if diff_min > 0:
                        last["duration_minutes"] = diff_min
                except (ValueError, TypeError):
                    pass
        items = real_items

    participants = _parse_json(program.participants)

    # Enrich participant names with leadership titles
    if db and participants:
        # Collect unique plain names (strip existing titles for lookup)
        title_prefixes = ("pastor ", "elder ", "deacon ", "dr ", "mr ", "mrs ")
        plain_names = set()
        for pt in participants:
            name = (pt.get("name") or "").strip()
            name_lower = name.lower()
            # Strip existing title prefix for DB lookup
            for prefix in title_prefixes:
                if name_lower.startswith(prefix):
                    name = name[len(prefix):]
                    break
            if name:
                plain_names.add(name.lower())
        if plain_names:
            members = db.query(Member).filter(
                func.lower(Member.full_name).in_(list(plain_names))
            ).all()
            title_map = {m.full_name.lower(): _get_titled_name(m) for m in members}
            for pt in participants:
                name = (pt.get("name") or "").strip()
                name_lower = name.lower()
                # Strip existing title for lookup
                lookup_name = name_lower
                for prefix in title_prefixes:
                    if lookup_name.startswith(prefix):
                        lookup_name = lookup_name[len(prefix):]
                        break
                if lookup_name in title_map:
                    pt["name"] = title_map[lookup_name]
                else:
                    # Apply title case even for non-member names
                    pt["name"] = _title_case_name(name)

    return {
        "id": program.id,
        "hash": hashcode,
        "title": program.title,
        "service_date": program.service_date.isoformat(),
        "location_type": program.location_type or "onsite",
        "template_id": program.template_id,
        "program_items": items,
        "participants": participants,
        "admin_announcements": _parse_json(program.admin_announcements),
        "pastors_announcements": _parse_json(program.pastors_announcements),
        "prayer_points": _parse_json(program.prayer_points),
        "status": getattr(program, 'status', 'draft') or 'draft',
        "pending_confirmations": sum(1 for p in participants if (p.get("name") or "").strip() and not p.get("confirmed")),
        "created_by_member_id": created_by_id,
        "created_by_name": created_by_name,
        "created_at": program.created_at.isoformat() if program.created_at else None,
        "updated_at": program.updated_at.isoformat() if program.updated_at else None
    }


def _cleanup_past_programs(db: Session):
    """Delete programs with service_date before today"""
    today = date.today()
    deleted = db.query(ServiceProgram).filter(ServiceProgram.service_date < today).delete()
    if deleted:
        db.commit()
        print(f"[Cleanup] Deleted {deleted} past service program(s)")
    return deleted


@router.get("/programs/mine")
def get_my_programs(phone: str, db: Session = Depends(get_db)):
    """Get programs where the member (by phone) is listed as a participant"""
    _cleanup_past_programs(db)

    if not phone:
        return []

    # Find all members with this phone
    normalized = phone.strip().replace(" ", "").replace("-", "")
    member_names = set()
    for m in db.query(Member).all():
        m_normalized = m.phone.strip().replace(" ", "").replace("-", "")
        if m_normalized == normalized or m.phone == phone:
            member_names.add(m.full_name.lower())

    if not member_names:
        return []

    # Get all upcoming programs and filter by participant name match
    from sqlalchemy.orm import joinedload
    all_programs = db.query(ServiceProgram).options(
        joinedload(ServiceProgram.created_by)
    ).order_by(ServiceProgram.service_date).all()

    result = []
    for p in all_programs:
        participants = json.loads(p.participants) if isinstance(p.participants, str) else (p.participants or [])
        for pt in participants:
            if pt.get("name", "").lower() in member_names:
                result.append(_program_to_dict(p, db=db))
                break

    return result


@router.get("/programs/for-date")
def get_programs_for_date(
    request: Request,
    date: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Member-accessible: return programs for a given date so the projector
    submission form can show which program section a media item belongs to."""
    member = _require_logged_in_member(request, db)

    from datetime import date as _date
    try:
        target = _date.fromisoformat(date) if date else _date.today()
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")

    programs = (
        db.query(ServiceProgram)
        .filter(ServiceProgram.service_date == target)
        .order_by(ServiceProgram.id)
        .all()
    )

    result = []
    for p in programs:
        items = json.loads(p.program_items or "[]") if isinstance(p.program_items, str) else (p.program_items or [])
        result.append({
            "id": p.id,
            "title": p.title or "Service Program",
            "location_type": p.location_type or "onsite",
            "status": getattr(p, "status", "draft") or "draft",
            # Return every named item so the user can pick the right slot.
            # Filter out unnamed / 'Close' housekeeping markers.
            "sections": [
                {"time": it.get("time", ""), "label": it.get("item", "")}
                for it in items
                if it.get("item") and it.get("item", "").lower() not in ("close", "end")
            ],
        })
    return result


@router.get("/programs/today")
def get_todays_programs(db: Session = Depends(get_db)):
    """Public endpoint: get today's service program(s). Auto-cleans past programs."""
    _cleanup_past_programs(db)

    today = date.today()
    # Only return published onsite programs via public API
    programs = db.query(ServiceProgram).filter(
        ServiceProgram.service_date == today,
        ServiceProgram.location_type.in_(["onsite", None]),
        ServiceProgram.status == "published"
    ).order_by(ServiceProgram.id).all()

    return {
        "date": today.isoformat(),
        "programs": [_program_to_dict(p, public=True, db=db) for p in programs]
    }


# A roster-created draft stays out of the Programs list until the service is
# this close, so managers see the one that's next up instead of a pile of
# future drafts. Released drafts also trigger the "draft ready" email.
PROGRAM_DRAFT_RELEASE_DAYS = 2


def _unreleased_roster_draft_ids(db: Session) -> set:
    """Programme ids created from the service roster that aren't due yet.

    A programme is held back while it's still a draft AND its service is more
    than PROGRAM_DRAFT_RELEASE_DAYS away. Programmes a manager made themselves
    (no schedule link) and anything published are never hidden."""
    cutoff = date.today() + timedelta(days=PROGRAM_DRAFT_RELEASE_DAYS)
    rows = (
        db.query(ServiceSchedule.program_id)
        .join(ServiceProgram, ServiceSchedule.program_id == ServiceProgram.id)
        .filter(
            ServiceSchedule.program_id.isnot(None),
            ServiceProgram.status != "published",
            ServiceSchedule.service_date > cutoff,
        )
        .all()
    )
    return {r[0] for r in rows if r[0]}


@router.get("/admin/programs")
def get_all_programs(
    include_unreleased: bool = Query(False, description="Include roster drafts that aren't due yet"),
    db: Session = Depends(get_db),
):
    """Admin: list all programs (upcoming and today)"""
    _cleanup_past_programs(db)

    from sqlalchemy.orm import joinedload
    programs = db.query(ServiceProgram).options(joinedload(ServiceProgram.created_by)).order_by(ServiceProgram.service_date).all()
    if not include_unreleased:
        hidden = _unreleased_roster_draft_ids(db)
        programs = [p for p in programs if p.id not in hidden]
    return [_program_to_dict(p, db=db) for p in programs]


@router.get("/admin/programs/{program_id}")
def get_program(program_id: int, db: Session = Depends(get_db)):
    """Admin: get a single program by ID"""
    from sqlalchemy.orm import joinedload
    program = db.query(ServiceProgram).options(joinedload(ServiceProgram.created_by)).filter(ServiceProgram.id == program_id).first()
    if not program:
        raise HTTPException(status_code=404, detail="Program not found")
    return _program_to_dict(program, db=db)


def _get_prayer_points_for_role(prayer_points: list, role: str) -> list:
    """Get prayer points linked to a specific activity/role.
    Returns list of dicts {text, linked_activity} to preserve the link info for display.
    Prayer points can be plain strings (no link) or dicts with {text, linked_activity}."""
    if not prayer_points or not role:
        return []
    result = []
    role_lower = role.lower()
    for pp in prayer_points:
        if isinstance(pp, dict):
            linked = (pp.get("linked_activity") or "").lower()
            if linked and linked == role_lower:
                text = pp.get("text", "")
                if text:
                    result.append({"text": text, "linked_activity": pp.get("linked_activity", "")})
    return result


def _notify_program_participants(db: Session, program_title: str, service_date, participants: list, created_by_name: str = None, program_id: int = None, prayer_points: list = None, admin_announcements: list = None, pastors_announcements: list = None):
    """Notify programme participants about their roles.

    `participants` is the stored list of {role, name, external_member_id}.
    Recipients are resolved by external_member_id — the member's UUID in the
    central rfm-database — so the right person is emailed even when two
    members share a name, a name is stored with a title, or someone has been
    renamed centrally since the programme was saved. Participants stored
    before linking existed carry no id and still fall back to name matching.

    A person with multiple roles gets one email summarising all of them.
    Admin-role participants get admin_announcements; Preacher-role
    participants get pastors_announcements."""
    from notifications.dispatcher import dispatch_event
    from notifications.events import EventType

    if not participants:
        return

    # Strip title prefixes for the legacy name lookup
    title_prefixes = ("pastor ", "elder ", "deacon ", "dr ", "mr ", "mrs ")
    def _strip_title(name):
        lower = name.lower()
        for prefix in title_prefixes:
            if lower.startswith(prefix):
                return name[len(prefix):]
        return name

    # ── Resolve recipients ────────────────────────────────────────────────
    # Preferred: exact match on the central member UUID.
    ext_ids = {p.get("external_member_id") for p in participants if p.get("external_member_id")}
    by_ext = {}
    if ext_ids:
        for m in db.query(Member).filter(Member.external_member_id.in_(list(ext_ids))).all():
            by_ext[m.external_member_id] = m

    # Legacy only: participants saved before ids were captured. A name can
    # match several members, and we can't tell which was meant — so notify
    # every match, as this did before ids existed. Better an extra email to a
    # namesake than silence for the person actually rostered.
    by_name: dict = {}
    legacy_names = [
        _strip_title((p.get("name") or "").strip()).lower()
        for p in participants if not p.get("external_member_id")
    ]
    legacy_names = [n for n in legacy_names if n]
    if legacy_names:
        for m in db.query(Member).filter(func.lower(Member.full_name).in_(legacy_names)).all():
            by_name.setdefault(m.full_name.lower(), []).append(m)

    # Group roles per resolved member so nobody gets two emails for one
    # programme just because they serve in two slots.
    resolved = {}   # member.id -> (member, [roles])
    for p in participants:
        ext = p.get("external_member_id")
        if ext:
            matches = [by_ext[ext]] if ext in by_ext else []
        else:
            matches = by_name.get(_strip_title((p.get("name") or "").strip()).lower(), [])
        role = (p.get("role") or "").strip() or "Participant"
        for member in matches:
            entry = resolved.setdefault(member.id, (member, []))
            if role not in entry[1]:
                entry[1].append(role)

    if not resolved:
        return

    date_str = service_date.strftime("%A, %d %B %Y") if hasattr(service_date, 'strftime') else str(service_date)

    # Role keywords that qualify for announcements
    admin_keywords = {"admin", "administrator", "mc", "emcee"}
    preacher_keywords = {"preach", "preacher", "preaching", "sermon", "pastor", "word", "minister", "ministering"}

    for member, roles in resolved.values():
        if not member.email:
            continue

        # Collect prayer points linked to any of this participant's roles
        linked_prayer_points = []
        for role in roles:
            linked_prayer_points.extend(_get_prayer_points_for_role(prayer_points or [], role))
        # Deduplicate by text (prayer points are now dicts with text + linked_activity)
        seen_texts = set()
        unique_prayer_points = []
        for pp in linked_prayer_points:
            text = pp.get("text", "") if isinstance(pp, dict) else pp
            if text and text not in seen_texts:
                seen_texts.add(text)
                unique_prayer_points.append(pp)

        # Determine which announcements this participant should receive
        roles_lower = {r.lower() for r in roles}
        member_admin_ann = []
        member_pastor_ann = []
        if admin_announcements and any(kw in rl for rl in roles_lower for kw in admin_keywords):
            member_admin_ann = admin_announcements
        if pastors_announcements and any(kw in rl for rl in roles_lower for kw in preacher_keywords):
            member_pastor_ann = pastors_announcements

        titled_name = _get_titled_name(member)
        try:
            dispatch_event(
                db=db,
                event_type=EventType.PROGRAM_PARTICIPANT_ADDED,
                data={
                    "title": program_title,
                    "service_date": date_str,
                    "roles": roles,
                    "role": ", ".join(roles),
                    "member_name": titled_name,
                    "member_email": member.email,
                    "member_id": member.id,
                    "member_phone": member.phone,
                    "created_by": created_by_name or "Admin",
                    "program_id": program_id,
                    "prayer_points": unique_prayer_points,
                    "admin_announcements": member_admin_ann,
                    "pastors_announcements": member_pastor_ann,
                    "idem_scope": str(program_id),
                },
                recipients=[{
                    "id": member.id,
                    "name": titled_name,
                    "email": member.email,
                    "phone": member.phone,
                }]
            )
        except Exception as e:
            print(f"Failed to notify participant {member.full_name}: {e}")


@router.post("/admin/programs")
def create_program(data: ServiceProgramCreate, request: Request, db: Session = Depends(get_db)):
    """Admin: create a new service program"""
    if not data.title:
        raise HTTPException(status_code=400, detail="Title is required")
    if not data.program_items:
        raise HTTPException(status_code=400, detail="At least one program item is required")

    # One programme per service per date. Block a second one for the same date so
    # an autopilot draft and a hand-made programme (or two managers) never pile up
    # — the same service on the same day is the same programme. Match on the
    # template (the "service") when the new one has one, otherwise on location
    # type so an onsite + online pair on one date is still allowed. The existing
    # programme's id is returned so the UI can open it to edit instead.
    _dupe_q = db.query(ServiceProgram).filter(ServiceProgram.service_date == data.service_date)
    if data.template_id:
        _dupe = _dupe_q.filter(ServiceProgram.template_id == data.template_id).first()
    else:
        _dupe = _dupe_q.filter(ServiceProgram.location_type == (data.location_type or "onsite")).first()
    if _dupe:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "duplicate_program",
                "existing_program_id": _dupe.id,
                "message": (f"A programme already exists for this service on {data.service_date} "
                            f"(“{_dupe.title}”). Open and edit that one instead of creating a second."),
            },
        )

    # Resolve who's creating this program. Priority order:
    #   1. Explicit created_by_member_id in the request payload (portal sends this)
    #   2. The admin identity cookie (set when an admin logs in via /admin/login)
    # Without this fallback, programs created from the admin form had no
    # `created_by_member_id` and the list view couldn't show a Service Manager.
    created_by_id = data.created_by_member_id
    if not created_by_id:
        try:
            from routers.pages import get_admin_identity
            identity = get_admin_identity(request)
            if identity and identity.get("member_id"):
                created_by_id = identity["member_id"]
        except Exception:
            pass

    program = ServiceProgram(
        title=data.title,
        service_date=data.service_date,
        location_type=data.location_type or "onsite",
        program_items=json.dumps([item.model_dump() for item in data.program_items]),
        participants=json.dumps([p.model_dump() for p in (data.participants or [])]),
        admin_announcements=json.dumps(data.admin_announcements or []),
        pastors_announcements=json.dumps(data.pastors_announcements or []),
        prayer_points=json.dumps(data.prayer_points or []),
        template_id=data.template_id,
        created_by_member_id=created_by_id
    )
    db.add(program)
    db.commit()
    db.refresh(program)
    # Eager-load creator for dict conversion
    if program.created_by_member_id:
        from sqlalchemy.orm import joinedload
        program = db.query(ServiceProgram).options(joinedload(ServiceProgram.created_by)).filter(ServiceProgram.id == program.id).first()

    _log_admin_action(request, db, "create_program", "program", program.id, f"Created program '{program.title}' for {program.service_date}")
    db.commit()

    # Emails are NOT sent on create — only when the program is published
    return _program_to_dict(program, db=db)


def _check_program_edit_permission(db: Session, program: ServiceProgram, editor_member_id: int = None):
    """Check if a member has permission to edit a program.
    Returns None if allowed, raises HTTPException if not.
    If editor_member_id is None (admin panel), always allows."""
    if editor_member_id is None:
        return  # Admin panel - no restrictions

    member = db.query(Member).filter(Member.id == editor_member_id).first()
    if not member:
        raise HTTPException(status_code=403, detail="Editor not found")

    roles = []
    if member.leadership_roles:
        try:
            roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else member.leadership_roles
        except (ValueError, TypeError):
            roles = []

    # Admin role has full access
    if "admin" in roles:
        return

    # Creator can edit their own program
    if program.created_by_member_id == editor_member_id:
        return

    raise HTTPException(status_code=403, detail="You can only edit programs you created")


@router.put("/admin/programs/{program_id}")
def update_program(program_id: int, data: ServiceProgramUpdate, request: Request, editor_member_id: int = None, db: Session = Depends(get_db)):
    """Admin: update an existing program"""
    program = db.query(ServiceProgram).filter(ServiceProgram.id == program_id).first()
    if not program:
        raise HTTPException(status_code=404, detail="Program not found")

    _check_program_edit_permission(db, program, editor_member_id)

    if data.title is not None:
        program.title = data.title
    if data.service_date is not None:
        program.service_date = data.service_date
    if data.location_type is not None:
        program.location_type = data.location_type
    if data.program_items is not None:
        program.program_items = json.dumps([item.model_dump() for item in data.program_items])
    if data.participants is not None:
        program.participants = json.dumps([p.model_dump() for p in data.participants])
    if data.admin_announcements is not None:
        program.admin_announcements = json.dumps(data.admin_announcements)
    if data.pastors_announcements is not None:
        program.pastors_announcements = json.dumps(data.pastors_announcements)
    if data.prayer_points is not None:
        program.prayer_points = json.dumps(data.prayer_points)
    if data.template_id is not None:
        program.template_id = data.template_id

    # Reassigning who runs the service. Tested with model_fields_set rather
    # than "is not None" so clearing it — handing the service back to nobody
    # in particular — is distinguishable from not sending the field at all.
    if "created_by_member_id" in data.model_fields_set:
        new_manager_id = data.created_by_member_id
        if new_manager_id is not None:
            manager = db.query(Member).filter(Member.id == new_manager_id).first()
            if not manager:
                raise HTTPException(status_code=404, detail="Service manager not found")
        program.created_by_member_id = new_manager_id

    db.commit()
    db.refresh(program)

    # Eager-load creator for dict conversion
    from sqlalchemy.orm import joinedload
    program = db.query(ServiceProgram).options(joinedload(ServiceProgram.created_by)).filter(ServiceProgram.id == program.id).first()

    _log_admin_action(request, db, "update_program", "program", program_id, f"Updated program '{program.title}'")
    db.commit()

    # Emails are NOT sent on update — use publish or re-notify instead
    return _program_to_dict(program, db=db)


@router.delete("/admin/programs/{program_id}")
def delete_program(program_id: int, request: Request, editor_member_id: int = None, db: Session = Depends(get_db)):
    """Admin: delete a program"""
    program = db.query(ServiceProgram).filter(ServiceProgram.id == program_id).first()
    if not program:
        raise HTTPException(status_code=404, detail="Program not found")

    _check_program_edit_permission(db, program, editor_member_id)

    prog_title = program.title
    db.delete(program)
    db.commit()

    _log_admin_action(request, db, "delete_program", "program", program_id, f"Deleted program '{prog_title}'")
    db.commit()

    return {"success": True}


def _send_program_notifications(db: Session, program: ServiceProgram):
    """Send email notifications to participants of a program — CONFIRMED only,
    so we never email someone the manager hasn't checked with."""
    participants = json.loads(program.participants) if isinstance(program.participants, str) else (program.participants or [])
    participants = [p for p in participants if p.get("confirmed")]
    if not participants:
        return

    from sqlalchemy.orm import joinedload
    prog = db.query(ServiceProgram).options(joinedload(ServiceProgram.created_by)).filter(ServiceProgram.id == program.id).first()
    creator_name = _get_titled_name(prog.created_by) if prog and prog.created_by_member_id and prog.created_by else None

    pp = json.loads(program.prayer_points or "[]") if isinstance(program.prayer_points, str) else (program.prayer_points or [])
    admin_ann = json.loads(program.admin_announcements or "[]") if isinstance(program.admin_announcements, str) else (program.admin_announcements or [])
    pastor_ann = json.loads(program.pastors_announcements or "[]") if isinstance(program.pastors_announcements, str) else (program.pastors_announcements or [])

    _notify_program_participants(
        db, program.title, program.service_date, participants,
        created_by_name=creator_name, program_id=program.id,
        prayer_points=pp, admin_announcements=admin_ann, pastors_announcements=pastor_ann
    )


def _send_published_copy_to_manager(db: Session, program: ServiceProgram):
    """Send the service manager (creator) a copy of the finalised program."""
    if not program.created_by_member_id:
        return
    from sqlalchemy.orm import joinedload
    prog = db.query(ServiceProgram).options(joinedload(ServiceProgram.created_by)).filter(ServiceProgram.id == program.id).first()
    if not prog or not prog.created_by or not prog.created_by.email:
        return

    manager = prog.created_by
    manager_name = _get_titled_name(manager)
    manager_email = manager.email

    # Build program summary
    items = json.loads(program.program_items or "[]") if isinstance(program.program_items, str) else (program.program_items or [])
    participants = json.loads(program.participants or "[]") if isinstance(program.participants, str) else (program.participants or [])
    admin_ann = json.loads(program.admin_announcements or "[]") if isinstance(program.admin_announcements, str) else (program.admin_announcements or [])
    pastor_ann = json.loads(program.pastors_announcements or "[]") if isinstance(program.pastors_announcements, str) else (program.pastors_announcements or [])
    prayer_pts = json.loads(program.prayer_points or "[]") if isinstance(program.prayer_points, str) else (program.prayer_points or [])

    svc_date = program.service_date
    if hasattr(svc_date, 'strftime'):
        date_str = svc_date.strftime('%A, %d %B %Y')
    else:
        date_str = str(svc_date)

    FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    TEXT = "#111827"
    MUTED = "#9ca3af"
    BORDER = "#f3f4f6"

    # Build order of service rows
    items_html = ""
    for it in items:
        t = it.get("time", "")
        label = it.get("item", "")
        if label.lower() == "close":
            continue
        # Format time
        if t:
            try:
                from datetime import datetime as _dt
                items_html += f'<tr><td style="padding:4px 12px 4px 0;color:{MUTED};font-family:monospace;font-size:13px;vertical-align:top;white-space:nowrap;">{_dt.strptime(t, "%H:%M").strftime("%I:%M %p").lstrip("0")}</td><td style="padding:4px 0;color:{TEXT};font-size:14px;">{label}</td></tr>'
            except ValueError:
                items_html += f'<tr><td style="padding:4px 12px 4px 0;color:{MUTED};font-family:monospace;font-size:13px;vertical-align:top;">{t}</td><td style="padding:4px 0;color:{TEXT};font-size:14px;">{label}</td></tr>'
        else:
            items_html += f'<tr><td></td><td style="padding:4px 0;color:{TEXT};font-size:14px;">{label}</td></tr>'

    # Build participants rows
    parts_html = ""
    for pt in participants:
        parts_html += f'<tr><td style="padding:3px 12px 3px 0;color:{MUTED};font-size:13px;vertical-align:top;white-space:nowrap;">{pt.get("role", "")}</td><td style="padding:3px 0;color:{TEXT};font-size:14px;">{pt.get("name", "")}</td></tr>'

    # Build announcements
    ann_html = ""
    if admin_ann:
        ann_html += f'<p style="margin:16px 0 6px 0;font-size:11px;font-weight:600;color:{MUTED};text-transform:uppercase;letter-spacing:0.5px;">Admin Announcements</p>'
        for a in admin_ann:
            ann_html += f'<p style="margin:0 0 4px 0;color:{TEXT};font-size:14px;padding-left:12px;border-left:2px solid {BORDER};">{a}</p>'
    if pastor_ann:
        ann_html += f'<p style="margin:16px 0 6px 0;font-size:11px;font-weight:600;color:{MUTED};text-transform:uppercase;letter-spacing:0.5px;">Pastor\'s Announcements</p>'
        for a in pastor_ann:
            ann_html += f'<p style="margin:0 0 4px 0;color:{TEXT};font-size:14px;padding-left:12px;border-left:2px solid {BORDER};">{a}</p>'

    # Build prayer points
    prayer_html = ""
    if prayer_pts:
        prayer_html += f'<p style="margin:16px 0 6px 0;font-size:11px;font-weight:600;color:{MUTED};text-transform:uppercase;letter-spacing:0.5px;">Prayer Points</p>'
        for pp in prayer_pts:
            if isinstance(pp, dict):
                text = pp.get("text", "")
                linked = pp.get("linked_activity", "")
                linked_tag = f' <span style="font-size:12px;color:{MUTED};font-style:italic;">({linked})</span>' if linked else ""
                prayer_html += f'<p style="margin:0 0 4px 0;color:{TEXT};font-size:14px;padding-left:12px;border-left:2px solid {BORDER};">{text}{linked_tag}</p>'
            elif pp:
                prayer_html += f'<p style="margin:0 0 4px 0;color:{TEXT};font-size:14px;padding-left:12px;border-left:2px solid {BORDER};">{pp}</p>'

    html = f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:#ffffff;font-family:{FONT};">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;">
  <tr><td>
    <h2 style="margin:0 0 4px 0;color:{TEXT};font-size:18px;font-weight:700;">{program.title}</h2>
    <p style="margin:0 0 6px 0;color:{MUTED};font-size:14px;">{date_str}</p>
    <p style="margin:0 0 20px 0;color:#059669;font-size:13px;font-weight:600;">Published — notifications sent to all participants</p>

    <p style="margin:0 0 6px 0;font-size:11px;font-weight:600;color:{MUTED};text-transform:uppercase;letter-spacing:0.5px;">Order of Service</p>
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-bottom:8px;">{items_html}</table>

    <hr style="border:none;border-top:1px solid {BORDER};margin:16px 0;">
    <p style="margin:0 0 6px 0;font-size:11px;font-weight:600;color:{MUTED};text-transform:uppercase;letter-spacing:0.5px;">Participants</p>
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0">{parts_html}</table>

    {ann_html}
    {prayer_html}

    <hr style="border:none;border-top:1px solid {BORDER};margin:20px 0 16px 0;">
    <p style="margin:0;color:{MUTED};font-size:12px;">Revival Fire Ministries</p>
  </td></tr>
</table>
</td></tr></table>
</body></html>'''

    subject = f"Program Published: {program.title} — {date_str}"

    # Send via rfm-notify
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        channel = RfmNotifyChannel()
        if channel.is_configured():
            success, error = channel.send(
                manager_email, subject, html,
                event_code="program.published_manager_copy",
                recipient_name=manager_name,
                idempotency_key=f"program_published:{program.id}:{manager_email}",
            )
            if success:
                print(f"Sent published program copy to service manager {manager_name} ({manager_email})")
            else:
                print(f"Failed to send published copy to {manager_email}: {error}")
        else:
            print("rfm-notify not configured — skipping program-published manager copy")
    except Exception as e:
        print(f"Failed to email program copy to service manager: {e}")


@router.post("/admin/programs/{program_id}/publish")
def publish_program(program_id: int, request: Request, editor_member_id: int = None, db: Session = Depends(get_db)):
    """Admin: publish a program and send notifications to all participants"""
    program = db.query(ServiceProgram).filter(ServiceProgram.id == program_id).first()
    if not program:
        raise HTTPException(status_code=404, detail="Program not found")

    _check_program_edit_permission(db, program, editor_member_id)

    # Every participant must be confirmed before a program can be finalised —
    # stops managers publishing (and emailing) people they haven't checked with.
    _participants = json.loads(program.participants) if isinstance(program.participants, str) else (program.participants or [])
    _pending = [p for p in _participants if (p.get("name") or "").strip() and not p.get("confirmed")]
    if _pending:
        _names = ", ".join((p.get("name") or "").strip() for p in _pending[:12])
        raise HTTPException(
            status_code=400,
            detail=f"{len(_pending)} participant(s) still to be confirmed — {_names}. Mark everyone as confirmed before publishing.",
        )

    # Every prayer point must be linked to a prayer slot before publishing, so
    # the finalised programme shows which slot each point belongs to. A point is
    # "unlinked" when it's stored as a bare string, or as an object with no
    # linked_activity.
    _pp = json.loads(program.prayer_points) if isinstance(program.prayer_points, str) else (program.prayer_points or [])
    _unlinked = []
    for pp in _pp:
        if isinstance(pp, str):
            if pp.strip():
                _unlinked.append(pp.strip())
        elif isinstance(pp, dict):
            _text = (pp.get("text") or "").strip()
            if _text and not (pp.get("linked_activity") or "").strip():
                _unlinked.append(_text)
    if _unlinked:
        _preview = "; ".join((t[:40] + "…") if len(t) > 40 else t for t in _unlinked[:5])
        _items = json.loads(program.program_items) if isinstance(program.program_items, str) else (program.program_items or [])
        _has_prayer_slot = any("pray" in ((it or {}).get("item") or "").lower() for it in _items)
        if _has_prayer_slot:
            _detail = (f"{len(_unlinked)} prayer point(s) aren't linked to a prayer slot — {_preview}. "
                       f"Open the programme and pick a slot from the dropdown next to each prayer point "
                       f"(instead of “No link”) before publishing.")
        else:
            _detail = (f"{len(_unlinked)} prayer point(s) can't be published unlinked, and the order of "
                       f"service has no prayer slot to link them to. Add a prayer slot to the order of "
                       f"service (an item with “prayer” in its name), then link each prayer point before publishing.")
        raise HTTPException(status_code=400, detail=_detail)

    program.status = "published"
    db.commit()
    db.refresh(program)

    # Send notifications to all participants
    _send_program_notifications(db, program)

    # Send service manager a copy of the final program
    _send_published_copy_to_manager(db, program)

    _log_admin_action(request, db, "publish_program", "program", program_id, f"Published program '{program.title}'")
    db.commit()

    return _program_to_dict(program, db=db)


@router.post("/admin/programs/{program_id}/unpublish")
def unpublish_program(program_id: int, request: Request, editor_member_id: int = None, db: Session = Depends(get_db)):
    """Admin: unpublish a program (back to draft)"""
    program = db.query(ServiceProgram).filter(ServiceProgram.id == program_id).first()
    if not program:
        raise HTTPException(status_code=404, detail="Program not found")

    _check_program_edit_permission(db, program, editor_member_id)

    program.status = "draft"
    db.commit()
    db.refresh(program)

    _log_admin_action(request, db, "unpublish_program", "program", program_id, f"Unpublished program '{program.title}'")
    db.commit()

    return _program_to_dict(program, db=db)


@router.post("/admin/programs/{program_id}/notify")
def renotify_program(program_id: int, request: Request, editor_member_id: int = None, db: Session = Depends(get_db)):
    """Admin: re-send notifications to all participants of a published program"""
    program = db.query(ServiceProgram).filter(ServiceProgram.id == program_id).first()
    if not program:
        raise HTTPException(status_code=404, detail="Program not found")

    _check_program_edit_permission(db, program, editor_member_id)

    _send_program_notifications(db, program)

    _log_admin_action(request, db, "notify_program", "program", program_id, f"Re-sent notifications for program '{program.title}'")
    db.commit()

    return {"success": True, "message": "Notifications sent to all participants"}


# ============ PROGRAM TEMPLATE ENDPOINTS ============

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _template_to_dict(template: ProgramTemplate) -> dict:
    """Convert a ProgramTemplate model to response dict"""
    ts = template.updated_at or template.created_at
    hashcode = str(int(ts.timestamp())) if ts else "0"

    def _parse_json(val):
        if isinstance(val, str):
            try:
                return json.loads(val)
            except (json.JSONDecodeError, TypeError):
                return []
        return val or []

    return {
        "id": template.id,
        "hash": hashcode,
        "title": template.title,
        "day_of_week": template.day_of_week,
        "day_name": DAY_NAMES[template.day_of_week] if 0 <= template.day_of_week <= 6 else "Unknown",
        "program_items": _parse_json(template.program_items),
        "participants": _parse_json(template.participants),
        "admin_announcements": _parse_json(template.admin_announcements),
        "pastors_announcements": _parse_json(template.pastors_announcements),
        "prayer_points": _parse_json(template.prayer_points),
        "support_roles": _parse_json(template.support_roles),
        "role_defaults": _parse_json(getattr(template, "role_defaults", None)),
        "location_type": template.location_type or "onsite",
        "created_at": template.created_at.isoformat() if template.created_at else None,
        "updated_at": template.updated_at.isoformat() if template.updated_at else None
    }


@router.get("/programs/templates")
def get_public_templates(day: Optional[str] = Query(None), db: Session = Depends(get_db)):
    """Public endpoint: get program templates, optionally filtered by day name or number.
    Examples: /api/programs/templates?day=sunday, /api/programs/templates?day=6
    If no day param, returns all templates."""
    query = db.query(ProgramTemplate)

    if day is not None:
        # Try as day name first
        day_lower = day.strip().lower()
        day_num = None
        for i, name in enumerate(DAY_NAMES):
            if name.lower() == day_lower:
                day_num = i
                break
        # Try as number
        if day_num is None:
            try:
                day_num = int(day)
            except ValueError:
                pass

        if day_num is not None and 0 <= day_num <= 6:
            query = query.filter(ProgramTemplate.day_of_week == day_num)
        else:
            return {"templates": []}

    templates = query.order_by(ProgramTemplate.day_of_week, ProgramTemplate.title).all()
    return {"templates": [_template_to_dict(t) for t in templates]}


@router.get("/programs/templates/today")
def get_todays_templates(db: Session = Depends(get_db)):
    """Public endpoint: get templates for today's day of week."""
    today_dow = date.today().weekday()  # 0=Monday ... 6=Sunday
    templates = db.query(ProgramTemplate).filter(
        ProgramTemplate.day_of_week == today_dow
    ).order_by(ProgramTemplate.title).all()

    return {
        "date": date.today().isoformat(),
        "day_of_week": today_dow,
        "day_name": DAY_NAMES[today_dow],
        "templates": [_template_to_dict(t) for t in templates]
    }


@router.get("/admin/templates")
def get_all_templates(db: Session = Depends(get_db)):
    """Admin: list all program templates"""
    templates = db.query(ProgramTemplate).order_by(
        ProgramTemplate.day_of_week, ProgramTemplate.title
    ).all()
    return [_template_to_dict(t) for t in templates]


@router.get("/admin/templates/{template_id}")
def get_template(template_id: int, db: Session = Depends(get_db)):
    """Admin: get a single template"""
    template = db.query(ProgramTemplate).filter(ProgramTemplate.id == template_id).first()
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    return _template_to_dict(template)


@router.post("/admin/templates")
def create_template(data: ProgramTemplateCreate, request: Request, db: Session = Depends(get_db)):
    """Admin: create a new program template"""
    if not data.title:
        raise HTTPException(status_code=400, detail="Title is required")
    if data.day_of_week < 0 or data.day_of_week > 6:
        raise HTTPException(status_code=400, detail="day_of_week must be 0 (Monday) to 6 (Sunday)")

    template = ProgramTemplate(
        title=data.title,
        day_of_week=data.day_of_week,
        location_type=data.location_type or "onsite",
        program_items=json.dumps([item.model_dump() for item in (data.program_items or [])]),
        participants=json.dumps([p.model_dump() for p in (data.participants or [])]),
        admin_announcements=json.dumps(data.admin_announcements or []),
        pastors_announcements=json.dumps(data.pastors_announcements or []),
        prayer_points=json.dumps(data.prayer_points or []),
        support_roles=json.dumps(data.support_roles or []),
        role_defaults=json.dumps(data.role_defaults or [])
    )
    db.add(template)
    db.commit()
    db.refresh(template)

    _log_admin_action(request, db, "create_template", "template", template.id, f"Created template '{template.title}'")
    db.commit()

    return _template_to_dict(template)


@router.put("/admin/templates/{template_id}")
def update_template(template_id: int, data: ProgramTemplateUpdate, request: Request, db: Session = Depends(get_db)):
    """Admin: update a template"""
    template = db.query(ProgramTemplate).filter(ProgramTemplate.id == template_id).first()
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    if data.title is not None:
        template.title = data.title
    if data.day_of_week is not None:
        if data.day_of_week < 0 or data.day_of_week > 6:
            raise HTTPException(status_code=400, detail="day_of_week must be 0 (Monday) to 6 (Sunday)")
        template.day_of_week = data.day_of_week
    if data.location_type is not None:
        template.location_type = data.location_type
    if data.program_items is not None:
        template.program_items = json.dumps([item.model_dump() for item in data.program_items])
    if data.participants is not None:
        template.participants = json.dumps([p.model_dump() for p in data.participants])
    if data.admin_announcements is not None:
        template.admin_announcements = json.dumps(data.admin_announcements)
    if data.pastors_announcements is not None:
        template.pastors_announcements = json.dumps(data.pastors_announcements)
    if data.prayer_points is not None:
        template.prayer_points = json.dumps(data.prayer_points)
    if data.support_roles is not None:
        template.support_roles = json.dumps(data.support_roles)
    if data.role_defaults is not None:
        template.role_defaults = json.dumps(data.role_defaults)

    db.commit()
    db.refresh(template)

    _log_admin_action(request, db, "update_template", "template", template_id, f"Updated template '{template.title}'")
    db.commit()

    return _template_to_dict(template)


@router.delete("/admin/templates/{template_id}")
def delete_template(template_id: int, request: Request, db: Session = Depends(get_db)):
    """Admin: delete a template"""
    template = db.query(ProgramTemplate).filter(ProgramTemplate.id == template_id).first()
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    tmpl_title = template.title
    db.delete(template)
    db.commit()

    _log_admin_action(request, db, "delete_template", "template", template_id, f"Deleted template '{tmpl_title}'")
    db.commit()

    return {"success": True}


# ============ SERVICE SCHEDULE ENDPOINTS ============

DAY_LABELS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _schedule_to_dict(schedule: ServiceSchedule) -> dict:
    """Convert a ServiceSchedule model to response dict."""
    svc_date = schedule.service_date
    template = schedule.template
    manager = schedule.service_manager
    program = schedule.program

    return {
        "id": schedule.id,
        "service_date": svc_date.isoformat(),
        "day_of_week": DAY_LABELS[svc_date.weekday()] if svc_date else None,
        "template_id": schedule.template_id,
        "template_name": template.title if template else None,
        "service_manager_id": schedule.service_manager_id,
        "service_manager_name": _get_titled_name(manager) if manager else None,
        "notes": schedule.notes,
        "notified_at": schedule.notified_at.isoformat() if schedule.notified_at else None,
        "reminded_at": schedule.reminded_at.isoformat() if schedule.reminded_at else None,
        "program_id": schedule.program_id,
        "program_status": program.status if program else None,
        "has_program": schedule.program_id is not None,
        "created_at": schedule.created_at.isoformat() if schedule.created_at else None,
    }


@router.get("/admin/schedules")
def get_schedules(db: Session = Depends(get_db)):
    """Admin: list all upcoming service schedules"""
    today = date.today()
    schedules = db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.template),
        joinedload(ServiceSchedule.service_manager),
        joinedload(ServiceSchedule.program)
    ).filter(ServiceSchedule.service_date >= today).order_by(ServiceSchedule.service_date).all()
    return [_schedule_to_dict(s) for s in schedules]


@router.get("/admin/schedules/all")
def get_all_schedules(
    from_date: str = None,
    to_date: str = None,
    template_id: int = None,
    manager_id: int = None,
    status: str = None,
    db: Session = Depends(get_db)
):
    """Admin: list all service schedules with optional filters"""
    query = db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.template),
        joinedload(ServiceSchedule.service_manager),
        joinedload(ServiceSchedule.program)
    )

    if from_date:
        query = query.filter(ServiceSchedule.service_date >= from_date)
    if to_date:
        query = query.filter(ServiceSchedule.service_date <= to_date)
    if template_id:
        query = query.filter(ServiceSchedule.template_id == template_id)
    if manager_id:
        query = query.filter(ServiceSchedule.service_manager_id == manager_id)
    if status == "has_program":
        query = query.filter(ServiceSchedule.program_id != None)
    elif status == "no_program":
        query = query.filter(ServiceSchedule.program_id == None)
    elif status == "published":
        query = query.join(ServiceProgram, ServiceSchedule.program_id == ServiceProgram.id).filter(ServiceProgram.status == "published")
    elif status == "draft":
        query = query.join(ServiceProgram, ServiceSchedule.program_id == ServiceProgram.id).filter(ServiceProgram.status == "draft")

    schedules = query.order_by(ServiceSchedule.service_date.desc()).all()
    return [_schedule_to_dict(s) for s in schedules]


@router.post("/admin/schedules")
def create_schedule(data: ServiceScheduleCreate, request: Request, db: Session = Depends(get_db)):
    """Admin: schedule a future service"""
    # Validate service manager exists
    manager = db.query(Member).filter(Member.id == data.service_manager_id).first()
    if not manager:
        raise HTTPException(status_code=404, detail="Service manager not found")

    # Validate template if provided
    if data.template_id:
        template = db.query(ProgramTemplate).filter(ProgramTemplate.id == data.template_id).first()
        if not template:
            raise HTTPException(status_code=404, detail="Template not found")

    # Check for duplicate date
    existing = db.query(ServiceSchedule).filter(ServiceSchedule.service_date == data.service_date).first()
    if existing:
        raise HTTPException(status_code=400, detail="A service is already scheduled for this date")

    schedule = ServiceSchedule(
        service_date=data.service_date,
        template_id=data.template_id,
        service_manager_id=data.service_manager_id,
        notes=data.notes
    )
    db.add(schedule)
    db.commit()
    db.refresh(schedule)

    # Eager-load relationships
    schedule = db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.template),
        joinedload(ServiceSchedule.service_manager),
        joinedload(ServiceSchedule.program)
    ).filter(ServiceSchedule.id == schedule.id).first()

    _log_admin_action(request, db, "create_schedule", "schedule", schedule.id, f"Scheduled service for {data.service_date}")
    db.commit()

    return _schedule_to_dict(schedule)


@router.put("/admin/schedules/{schedule_id}")
def update_schedule(schedule_id: int, data: ServiceScheduleUpdate, request: Request, db: Session = Depends(get_db)):
    """Admin: update a service schedule"""
    schedule = db.query(ServiceSchedule).filter(ServiceSchedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    if data.service_date is not None:
        # Check duplicate
        existing = db.query(ServiceSchedule).filter(
            ServiceSchedule.service_date == data.service_date,
            ServiceSchedule.id != schedule_id
        ).first()
        if existing:
            raise HTTPException(status_code=400, detail="A service is already scheduled for this date")
        schedule.service_date = data.service_date

    if data.template_id is not None:
        schedule.template_id = data.template_id
    if data.service_manager_id is not None:
        manager = db.query(Member).filter(Member.id == data.service_manager_id).first()
        if not manager:
            raise HTTPException(status_code=404, detail="Service manager not found")
        schedule.service_manager_id = data.service_manager_id
        # Reset notification state if manager changed
        schedule.notified_at = None
        schedule.reminded_at = None
    if data.notes is not None:
        schedule.notes = data.notes

    db.commit()
    db.refresh(schedule)

    schedule = db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.template),
        joinedload(ServiceSchedule.service_manager),
        joinedload(ServiceSchedule.program)
    ).filter(ServiceSchedule.id == schedule.id).first()

    _log_admin_action(request, db, "update_schedule", "schedule", schedule_id, f"Updated schedule for {schedule.service_date}")
    db.commit()

    return _schedule_to_dict(schedule)


def _unavailable_member_ids(db: Session, on_date) -> set:
    """Members who've blocked out `on_date` (leave, travel, …).

    One shared eligibility check used by every rotation — service managers and
    programme roles alike — so autopilot never rosters someone who's away."""
    if not on_date:
        return set()
    from models import MemberUnavailability
    rows = db.query(MemberUnavailability.member_id).filter(
        MemberUnavailability.start_date <= on_date,
        MemberUnavailability.end_date >= on_date,
    ).distinct().all()
    return {r[0] for r in rows}


def _pool_members(db: Session, dept_id: int, on_date=None) -> list:
    """Active members approved into a department — the 'pool' a role draws from
    (e.g. the Home Church Preachers group). Anyone unavailable on `on_date`
    is filtered out."""
    if not dept_id:
        return []
    rows = db.query(MemberDepartment.member_id).filter(
        MemberDepartment.department_id == dept_id,
        MemberDepartment.status == "approved",
    ).distinct().all()
    ids = [r[0] for r in rows]
    if not ids:
        return []
    away = _unavailable_member_ids(db, on_date)
    if away:
        ids = [i for i in ids if i not in away]
        if not ids:
            return []
    return db.query(Member).filter(Member.id.in_(ids), Member.is_active == True).order_by(Member.full_name).all()


def _recent_role_usage(db: Session, role: str, since: date, exclude_program_id=None) -> dict:
    """name -> (times_served, last_date) for a role across recent programmes,
    so pool rotation can favour whoever is least recently used."""
    usage: dict = {}
    target = (role or "").strip().lower()
    for p in db.query(ServiceProgram).filter(ServiceProgram.service_date >= since).all():
        if exclude_program_id and p.id == exclude_program_id:
            continue
        parts = p.participants
        if isinstance(parts, str):
            try:
                parts = json.loads(parts or "[]")
            except (ValueError, TypeError):
                parts = []
        for x in (parts or []):
            if (x.get("role") or "").strip().lower() != target:
                continue
            nm = (x.get("name") or "").strip()
            if not nm:
                continue
            cnt, last = usage.get(nm, (0, None))
            d = p.service_date
            usage[nm] = (cnt + 1, d if (last is None or (d and d > last)) else last)
    return usage


def _resolve_role_defaults(tpl: ProgramTemplate, db: Session, service_date, roles: list, exclude_program_id=None, members_out: dict = None) -> dict:
    """{role: name} for template roles that carry an auto-fill rule.

    mode "fixed" -> always that member; mode "pool" -> the pool member who has
    served this role least (and least recently), so it rotates fairly.

    Pass `members_out` to also receive {role: Member} for the rules that
    resolved to a real member row. Callers that then need to notify or link
    that person should use it rather than re-matching on the returned name —
    the name is a display string (titled, and free text for member_name
    rules), so round-tripping it through a lookup loses the identity."""
    rules = getattr(tpl, "role_defaults", None)
    if isinstance(rules, str):
        try:
            rules = json.loads(rules or "[]")
        except (ValueError, TypeError):
            rules = []
    out: dict = {}
    base_date = service_date or date.today()
    lookback = base_date - timedelta(days=180)
    role_set = {r.strip().lower() for r in roles}

    for rule in (rules or []):
        role = (rule.get("role") or "").strip()
        mode = (rule.get("mode") or "").strip().lower()
        if not role or role.strip().lower() not in role_set or mode not in ("fixed", "pool"):
            continue

        if mode == "fixed":
            m = db.query(Member).filter(Member.id == rule.get("member_id")).first() if rule.get("member_id") else None
            # A fixed default still yields to leave — better an empty slot the
            # manager fills than someone rostered while they're away.
            if m and m.id in _unavailable_member_ids(db, base_date):
                continue
            if m:
                out[role] = _get_titled_name(m)
                if members_out is not None:
                    members_out[role] = m
            elif rule.get("member_name"):
                out[role] = rule["member_name"]
            continue

        pool = _pool_members(db, rule.get("pool_dept_id"), on_date=base_date)
        if not pool:
            continue
        usage = _recent_role_usage(db, role, lookback, exclude_program_id)

        def _score(m):
            titled = _get_titled_name(m)
            cnt, last = usage.get(titled, usage.get(m.full_name, (0, None)))
            return (cnt, last or date.min, (m.full_name or "").lower())

        chosen = sorted(pool, key=_score)[0]
        out[role] = _get_titled_name(chosen)
        if members_out is not None:
            members_out[role] = chosen
    return out


def _rule_service_dates(rule, tpl, start, end) -> list:
    """Every date this rule should cover between start and end.

    The weekday comes from the template; cadence_weeks spaces them out, kept in
    phase with anchor_date so a fortnightly pattern doesn't drift."""
    dow = tpl.day_of_week if tpl and tpl.day_of_week is not None else 6
    step = max(1, int(rule.cadence_weeks or 1))
    d = start + timedelta(days=(dow - start.weekday()) % 7)
    anchor = rule.anchor_date or d
    # Align the anchor onto the same weekday so the modulo below is meaningful.
    anchor = anchor + timedelta(days=(dow - anchor.weekday()) % 7)
    out = []
    while d <= end:
        weeks_from_anchor = (d - anchor).days // 7
        if (d - anchor).days % 7 == 0 and weeks_from_anchor % step == 0:
            out.append(d)
        d += timedelta(days=7)
    return out


def _autopilot_prepare_draft(db: Session, schedule, tpl):
    """Build the draft programme for an autopilot-created service and ask the
    people it auto-filled. Only ever creates — never touches an existing one."""
    if schedule.program_id:
        return None, 0

    def _jl(v):
        if isinstance(v, str):
            try:
                return json.loads(v or "[]")
            except (ValueError, TypeError):
                return []
        return v or []

    tpl_items = _jl(tpl.program_items)
    roles = [i.get("item") for i in tpl_items if i.get("requires_participant") and i.get("item")]
    roles += [r for r in _jl(tpl.support_roles) if r]
    roles = list(dict.fromkeys(roles))

    auto_members: dict = {}
    auto = _resolve_role_defaults(tpl, db, schedule.service_date, roles, members_out=auto_members)
    # Carry the central UUID of whoever autopilot chose, so downstream
    # notifications address a member id rather than re-matching a name.
    participants = [{
        "role": r,
        "name": auto.get(r, ""),
        "external_member_id": getattr(auto_members.get(r), "external_member_id", None),
        "confirmed": False,
    } for r in roles]

    program = ServiceProgram(
        title=tpl.title,
        service_date=schedule.service_date,
        location_type=tpl.location_type or "onsite",
        program_items=json.dumps([{"time": i.get("time", ""), "item": i.get("item", "")} for i in tpl_items]),
        participants=json.dumps(participants),
        admin_announcements=json.dumps(_jl(tpl.admin_announcements)),
        pastors_announcements=json.dumps(_jl(tpl.pastors_announcements)),
        prayer_points=json.dumps(_jl(tpl.prayer_points)),
        template_id=tpl.id,
        created_by_member_id=schedule.service_manager_id,
        status="draft",
    )
    db.add(program)
    db.flush()
    schedule.program_id = program.id
    db.commit()

    asked = 0
    for role, nm in auto.items():
        if not nm:
            continue
        # Prefer the member the rule actually resolved to; only fall back to
        # matching the display name for free-text member_name rules.
        m = auto_members.get(role)
        if not m:
            m = db.query(Member).filter(func.lower(Member.full_name) == _strip_name_title(nm).lower()).first()
        if not m:
            continue
        ask = _create_assignment_ask(db, kind="role", member=m, service_date=schedule.service_date,
                                     schedule=schedule, program=program, role=role)
        if _send_assignment_ask(db, ask, m):
            asked += 1
    return program, asked


AUTOPILOT_LEAD_SETTING = "autopilot_create_lead_days"
AUTOPILOT_DRAFTS_SETTING = "autopilot_auto_create_drafts"


def _autopilot_auto_create_drafts(db: Session) -> bool:
    """Whether autopilot builds the draft programme itself. Default OFF — the
    service manager creates the programme, so an autopilot draft can never
    collide with a hand-made one (the source of duplicate provisional
    programmes). Roster dates + service-manager rotation still run regardless."""
    s = db.query(Settings).filter(Settings.key == AUTOPILOT_DRAFTS_SETTING).first()
    return bool(s and str(s.value).strip().lower() in ("1", "true", "yes", "on"))


def _autopilot_create_lead_days(db: Session) -> int:
    """How many days before a service its draft programme is created. Draft
    programmes are made lazily — one at a time as each service approaches —
    rather than the whole horizon up front, so drafts don't pile up. Default 3
    (reliably at least 2 days' notice, and before the 2-days-before reminder)."""
    s = db.query(Settings).filter(Settings.key == AUTOPILOT_LEAD_SETTING).first()
    try:
        v = int(s.value) if s and s.value else 3
    except (ValueError, TypeError):
        v = 3
    return max(0, min(60, v))


def run_autopilot(db: Session) -> dict:
    """Top up the rolling roster horizon for every active rule.

    Roster dates + service-manager rotation are planned across the whole
    horizon, but the draft PROGRAMME for each service is only built once the
    service is within the creation lead window (see _autopilot_create_lead_days)
    and nobody has already made a programme for that date — so provisional
    programmes are created one at a time as services approach, not all at once.
    Existing services and manual choices are never touched."""
    from models import ServiceRule
    today = date.today()
    lead_days = _autopilot_create_lead_days(db)
    drafts_enabled = _autopilot_auto_create_drafts(db)
    summary = {"rules": 0, "created": 0, "managers": 0, "drafts": 0, "asked": 0, "unfilled": []}

    for rule in db.query(ServiceRule).filter(ServiceRule.is_active == True).all():
        tpl = db.query(ProgramTemplate).filter(ProgramTemplate.id == rule.template_id).first()
        if not tpl:
            continue
        summary["rules"] += 1
        end = today + timedelta(weeks=max(1, int(rule.horizon_weeks or 8)))
        for svc_date in _rule_service_dates(rule, tpl, today, end):
            schedule = db.query(ServiceSchedule).filter(ServiceSchedule.service_date == svc_date).first()
            if schedule is None:
                # New roster date — create the schedule and rotate in a manager.
                schedule = ServiceSchedule(service_date=svc_date, template_id=tpl.id)
                db.add(schedule)
                db.flush()
                summary["created"] += 1

                if rule.auto_assign_manager:
                    picked = _pick_service_manager(db, svc_date, exclude_schedule_id=schedule.id)
                    if picked:
                        schedule.service_manager_id = picked.id
                        db.commit()
                        summary["managers"] += 1
                        ask = _create_assignment_ask(db, kind="service_manager", member=picked,
                                                     service_date=svc_date, schedule=schedule)
                        if _send_assignment_ask(db, ask, picked):
                            summary["asked"] += 1
                    else:
                        summary["unfilled"].append({"date": svc_date.isoformat(), "what": "service manager"})
                db.commit()

            # Draft programme — created lazily, one at a time: only when the
            # service is within the lead window and no programme exists for that
            # date yet (manual programmes don't link to the schedule, so we check
            # by date too). Runs for both new and previously-created schedules.
            if drafts_enabled and rule.auto_create_draft and not schedule.program_id:
                days_out = (svc_date - today).days
                if 0 <= days_out <= lead_days:
                    existing_prog = db.query(ServiceProgram).filter(
                        ServiceProgram.service_date == svc_date).first()
                    if existing_prog is None:
                        program, asked = _autopilot_prepare_draft(db, schedule, tpl)
                        if program is not None:
                            summary["drafts"] += 1
                            summary["asked"] += asked
                    else:
                        # Someone already made one — adopt it so we never duplicate.
                        schedule.program_id = existing_prog.id
                        db.commit()

        rule.last_run_at = datetime.utcnow()
        db.commit()

    return summary


SERVICE_MANAGER_POOL_SETTING = "service_manager_pool_dept_id"
_TITLE_WORDS = ("pastor", "elder", "deacon", "dr", "mr", "mrs", "rev", "bishop", "apostle", "prophet")


def _strip_name_title(name: str) -> str:
    n = (name or "").strip()
    parts = n.split()
    if parts and parts[0].lower().rstrip(".") in _TITLE_WORDS:
        return " ".join(parts[1:]).strip()
    return n


def _service_manager_pool_dept_id(db: Session):
    s = db.query(Settings).filter(Settings.key == SERVICE_MANAGER_POOL_SETTING).first()
    try:
        return int(s.value) if s and s.value else None
    except (ValueError, TypeError):
        return None


def _recent_manager_usage(db: Session, since, exclude_schedule_id=None) -> dict:
    """member_id -> (times_managed, last_date) over recent services."""
    usage: dict = {}
    q = db.query(ServiceSchedule).filter(
        ServiceSchedule.service_date >= since,
        ServiceSchedule.service_manager_id.isnot(None),
    )
    for s in q.all():
        if exclude_schedule_id and s.id == exclude_schedule_id:
            continue
        cnt, last = usage.get(s.service_manager_id, (0, None))
        d = s.service_date
        usage[s.service_manager_id] = (cnt + 1, d if (last is None or (d and d > last)) else last)
    return usage


def _pick_service_manager(db: Session, service_date, exclude_ids=None, exclude_schedule_id=None):
    """Next service manager from the pool — least often, least recently, and
    not on leave. Returns a Member, or None when nobody is eligible."""
    dept_id = _service_manager_pool_dept_id(db)
    if not dept_id:
        return None
    pool = _pool_members(db, dept_id, on_date=service_date)
    if exclude_ids:
        skip = {int(x) for x in exclude_ids if x is not None}
        pool = [m for m in pool if m.id not in skip]
    if not pool:
        return None
    base = service_date or date.today()
    usage = _recent_manager_usage(db, base - timedelta(days=180), exclude_schedule_id)

    def _score(m):
        cnt, last = usage.get(m.id, (0, None))
        return (cnt, last or date.min, (m.full_name or "").lower())

    return sorted(pool, key=_score)[0]


def _roster_contact_gaps(db: Session, start, end) -> list:
    """Anyone on the roster between two dates who can't be emailed.

    Two failure modes worth flagging to admins: a member with no email address,
    and a participant name that doesn't match any member at all (so there's
    nobody to notify). Either quietly breaks the notification chain."""
    gaps: dict = {}

    def flag(key, name, reason, when, detail):
        entry = gaps.setdefault(key, {"name": name, "reason": reason, "slots": []})
        entry["slots"].append({"date": when.isoformat() if when else None, "detail": detail})

    schedules = db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.service_manager),
        joinedload(ServiceSchedule.program),
    ).filter(
        ServiceSchedule.service_date >= start,
        ServiceSchedule.service_date <= end,
    ).order_by(ServiceSchedule.service_date).all()

    # Index members once for participant-name matching.
    all_members = db.query(Member).all()
    by_plain = {}
    for m in all_members:
        by_plain.setdefault((m.full_name or "").strip().lower(), m)

    for s in schedules:
        mgr = s.service_manager
        if mgr and not (mgr.email or "").strip():
            flag(f"m{mgr.id}", mgr.full_name, "no_email", s.service_date, "Service manager")

        program = s.program
        if not program:
            continue
        parts = program.participants
        if isinstance(parts, str):
            try:
                parts = json.loads(parts or "[]")
            except (ValueError, TypeError):
                parts = []
        for p in (parts or []):
            nm = (p.get("name") or "").strip()
            if not nm:
                continue
            role = (p.get("role") or "").strip() or "Participant"
            match = by_plain.get(_strip_name_title(nm).lower()) or by_plain.get(nm.lower())
            if match is None:
                flag(f"n:{nm.lower()}", nm, "not_a_member", s.service_date, role)
            elif not (match.email or "").strip():
                flag(f"m{match.id}", match.full_name, "no_email", s.service_date, role)

    out = []
    for v in gaps.values():
        out.append({"name": v["name"], "reason": v["reason"], "slots": v["slots"], "count": len(v["slots"])})
    out.sort(key=lambda x: (x["reason"], (x["name"] or "").lower()))
    return out


# Inside this many days of a service, autopilot stops reshuffling on a decline
# and hands it to an admin instead — by then people have been told.
ASSIGNMENT_FREEZE_DAYS = 2
ASSIGNMENT_MAX_ATTEMPTS = 3


def _assignment_base_url() -> str:
    url = os.getenv("APP_URL") or os.getenv("PUBLIC_APP_URL") or ""
    if not url:
        rail = os.getenv("RAILWAY_PUBLIC_DOMAIN")
        if rail:
            url = rail if rail.startswith("http") else f"https://{rail}"
    return (url or "").rstrip("/")


def _create_assignment_ask(db: Session, *, kind: str, member: Member, service_date,
                           schedule=None, program=None, role=None, attempt: int = 1):
    """Record a 'can you take this?' ask and return the row (token included)."""
    from models import AssignmentResponse
    import secrets
    row = AssignmentResponse(
        token=secrets.token_urlsafe(32)[:64],
        kind=kind,
        schedule_id=schedule.id if schedule is not None else None,
        program_id=program.id if program is not None else None,
        role=role,
        service_date=service_date,
        member_id=member.id if member else None,
        member_name=_get_titled_name(member) if member else None,
        status="pending",
        attempt=attempt,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _send_assignment_ask(db: Session, resp, member: Member) -> bool:
    """Email the one-click 'I'm on / Can't make it' ask. Returns True if sent."""
    email = _member_email_with_central_fallback(member, db)
    if not email:
        print(f"[assignment] {member.full_name} has no email — cannot ask about {resp.service_date}")
        return False
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        if not ch.is_configured():
            return False
        base = _assignment_base_url()
        link = f"{base}/respond/{resp.token}" if base else ""
        slot = resp.role or "Service Manager"
        when = resp.service_date.strftime("%A, %d %B %Y")
        FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif"
        buttons = ""
        if link:
            buttons = (
                f'<a href="{link}?a=accept" style="display:inline-block;background:#059669;color:#fff;'
                f'font-family:{FONT};font-size:14px;font-weight:600;text-decoration:none;padding:10px 22px;'
                f'border-radius:10px;margin:0 8px 8px 0;">I\'m on</a>'
                f'<a href="{link}?a=decline" style="display:inline-block;background:#ffffff;color:#b45309;'
                f'border:1px solid #fde68a;font-family:{FONT};font-size:14px;font-weight:600;text-decoration:none;'
                f'padding:10px 22px;border-radius:10px;">Can\'t make it</a>'
            )
        html = f'''<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#fff;font-family:{FONT};">
<table role="presentation" width="100%"><tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" style="max-width:520px;"><tr><td>
  <h2 style="margin:0 0 4px 0;color:#111827;font-size:18px;font-weight:700;">You've been rostered</h2>
  <p style="margin:0 0 16px 0;color:#9ca3af;font-size:14px;">{when}</p>
  <p style="margin:0 0 14px 0;color:#111827;font-size:15px;">Hi <strong>{_get_titled_name(member)}</strong>,</p>
  <p style="margin:0 0 16px 0;color:#6b7280;font-size:14px;line-height:1.6;">
    You've been put down for <strong>{slot}</strong> on <strong>{when}</strong>.
    Please let us know either way — if you can't make it you can suggest someone else.
  </p>
  {buttons}
  <hr style="border:none;border-top:1px solid #f3f4f6;margin:24px 0 16px 0;">
  <p style="margin:0;color:#9ca3af;font-size:12px;">Revival Fire Ministries</p>
</td></tr></table></td></tr></table></body></html>'''
        ok, err = ch.send(
            email, f"Are you available? {slot} — {when}", html,
            event_code="program.assignment_ask",
            recipient_name=member.full_name,
            idempotency_key=f"assignment_ask:{resp.token}",
        )
        if not ok:
            print(f"[assignment] ask failed for {email}: {err}")
        return bool(ok)
    except Exception as exc:
        print(f"[assignment] ask error for {member.full_name}: {exc}")
        return False


def _notify_admins_assignment_exception(db: Session, resp, reason: str) -> None:
    """Autopilot couldn't resolve a slot — hand it to the admins, loudly."""
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        if not ch.is_configured():
            print(f"[assignment] EXCEPTION (no email configured): {reason}")
            return
        admins = _admin_member_emails(db)
        if not admins:
            return
        slot = resp.role or "Service Manager"
        when = resp.service_date.strftime("%A, %d %B %Y")
        base = _assignment_base_url()
        link = f'<a href="{base}/admin/schedules" style="color:#0d9488;">Open Service Management</a>' if base else ""
        html = f'''<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#fff;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;">
<table role="presentation" width="100%"><tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" style="max-width:520px;"><tr><td>
  <h2 style="margin:0 0 4px 0;color:#b45309;font-size:18px;font-weight:700;">Needs your attention</h2>
  <p style="margin:0 0 16px 0;color:#9ca3af;font-size:14px;">{when}</p>
  <p style="margin:0 0 16px 0;color:#111827;font-size:15px;line-height:1.6;">
    Autopilot couldn't fill <strong>{slot}</strong> for <strong>{when}</strong>.<br>
    <span style="color:#6b7280;font-size:14px;">{reason}</span>
  </p>
  {link}
  <hr style="border:none;border-top:1px solid #f3f4f6;margin:24px 0 16px 0;">
  <p style="margin:0;color:#9ca3af;font-size:12px;">Revival Fire Ministries</p>
</td></tr></table></td></tr></table></body></html>'''
        for (mid, name, email) in admins:
            ch.send(email, f"Action needed: {slot} — {when}", html,
                    event_code="program.assignment_exception",
                    recipient_id=mid, recipient_name=name,
                    idempotency_key=f"assignment_exception:{resp.id}:{email}")
    except Exception as exc:
        print(f"[assignment] exception notify failed: {exc}")


def _notify_admins_decline(db: Session, resp, outcome: dict) -> None:
    """Tell admins whenever someone turns a slot down, and what happened next.

    People don't nominate replacements — the system reassigns where it can and
    the admins stay informed either way."""
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        ch = RfmNotifyChannel()
        slot = resp.role or "Service Manager"
        when = resp.service_date.strftime("%A, %d %B %Y")
        who = resp.member_name or "Someone"
        kind = (outcome or {}).get("outcome")
        if kind == "reassigned":
            next_line = f"<strong>{(outcome or {}).get('to')}</strong> has been asked to take it instead."
            tone, headline = "#0d9488", "Slot declined — cover arranged"
        else:
            next_line = "Autopilot couldn't reassign it, so this one needs you."
            tone, headline = "#b45309", "Slot declined — needs your attention"
        reason = f'<p style="margin:8px 0 0 0;color:#6b7280;font-size:13px;">Reason given: “{resp.note}”</p>' if resp.note else ""

        if not ch.is_configured():
            print(f"[assignment] DECLINE (no email configured): {who} declined {slot} on {when}")
            return
        admins = _admin_member_emails(db)
        if not admins:
            return
        base = _assignment_base_url()
        link = f'<a href="{base}/admin/schedules" style="color:{tone};">Open Service Management</a>' if base else ""
        html = f'''<!DOCTYPE html><html><head><meta charset="UTF-8"></head>
<body style="margin:0;padding:0;background:#fff;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;">
<table role="presentation" width="100%"><tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" style="max-width:520px;"><tr><td>
  <h2 style="margin:0 0 4px 0;color:{tone};font-size:18px;font-weight:700;">{headline}</h2>
  <p style="margin:0 0 16px 0;color:#9ca3af;font-size:14px;">{when}</p>
  <p style="margin:0 0 6px 0;color:#111827;font-size:15px;line-height:1.6;">
    <strong>{who}</strong> can't take <strong>{slot}</strong> on <strong>{when}</strong>.
  </p>
  <p style="margin:0;color:#6b7280;font-size:14px;line-height:1.6;">{next_line}</p>
  {reason}
  <div style="margin-top:16px;">{link}</div>
  <hr style="border:none;border-top:1px solid #f3f4f6;margin:24px 0 16px 0;">
  <p style="margin:0;color:#9ca3af;font-size:12px;">Revival Fire Ministries</p>
</td></tr></table></td></tr></table></body></html>'''
        for (mid, name, email) in admins:
            ch.send(email, f"Declined: {slot} — {when}", html,
                    event_code="program.assignment_declined",
                    recipient_id=mid, recipient_name=name,
                    idempotency_key=f"assignment_declined:{resp.id}:{email}")
    except Exception as exc:
        print(f"[assignment] decline notify failed: {exc}")


def _apply_assignment(db: Session, resp, member: Member) -> None:
    """Write an accepted/replacement person into the schedule or programme."""
    if resp.kind == "service_manager" and resp.schedule_id:
        sc = db.query(ServiceSchedule).filter(ServiceSchedule.id == resp.schedule_id).first()
        if sc:
            sc.service_manager_id = member.id if member else None
            db.commit()
        return
    if resp.program_id and resp.role:
        prog = db.query(ServiceProgram).filter(ServiceProgram.id == resp.program_id).first()
        if not prog:
            return
        parts = prog.participants
        if isinstance(parts, str):
            try:
                parts = json.loads(parts or "[]")
            except (ValueError, TypeError):
                parts = []
        target = (resp.role or "").strip().lower()
        new_name = _get_titled_name(member) if member else ""
        replaced = False
        for p in (parts or []):
            if (p.get("role") or "").strip().lower() == target and not replaced:
                p["name"] = new_name
                p["confirmed"] = False
                replaced = True
        if not replaced and new_name:
            parts.append({"role": resp.role, "name": new_name, "confirmed": False})
        prog.participants = json.dumps(parts)
        db.commit()


def _reassign_after_decline(db: Session, resp) -> dict:
    """Work out who takes a declined slot: the suggested person, else the next
    from rotation, else escalate. Returns a summary for the response page."""
    today = date.today()
    days_out = (resp.service_date - today).days

    # Inside the freeze window we don't quietly reshuffle — a human decides.
    if days_out <= ASSIGNMENT_FREEZE_DAYS:
        _notify_admins_assignment_exception(
            db, resp,
            f"{resp.member_name or 'Someone'} declined and the service is only {days_out} day(s) away, "
            f"so it wasn't reassigned automatically.")
        return {"outcome": "escalated", "reason": "close_to_service"}

    if resp.attempt >= ASSIGNMENT_MAX_ATTEMPTS:
        _notify_admins_assignment_exception(
            db, resp, f"Tried {resp.attempt} people for this slot and all declined.")
        return {"outcome": "escalated", "reason": "too_many_attempts"}

    # Who has already been asked (and said no) for this slot?
    from models import AssignmentResponse
    prior = db.query(AssignmentResponse).filter(
        AssignmentResponse.service_date == resp.service_date,
        AssignmentResponse.role == resp.role,
        AssignmentResponse.kind == resp.kind,
    ).all()
    tried = {r.member_id for r in prior if r.member_id}

    if resp.kind == "service_manager":
        candidate = _pick_service_manager(db, resp.service_date, exclude_ids=tried,
                                          exclude_schedule_id=resp.schedule_id)
    else:
        candidate = _next_from_role_pool(db, resp, exclude_ids=tried)

    if candidate is None:
        _notify_admins_assignment_exception(
            db, resp, "Nobody else in the pool is available for this slot.")
        return {"outcome": "escalated", "reason": "pool_exhausted"}

    nxt = _create_assignment_ask(
        db, kind=resp.kind, member=candidate, service_date=resp.service_date,
        schedule=db.query(ServiceSchedule).filter(ServiceSchedule.id == resp.schedule_id).first() if resp.schedule_id else None,
        program=db.query(ServiceProgram).filter(ServiceProgram.id == resp.program_id).first() if resp.program_id else None,
        role=resp.role, attempt=(resp.attempt or 1) + 1,
    )
    # Pencil them in immediately so the roster is never blank; the ask confirms.
    _apply_assignment(db, nxt, candidate)
    sent = _send_assignment_ask(db, nxt, candidate)
    if not sent:
        _notify_admins_assignment_exception(
            db, nxt,
            f"{candidate.full_name} was rotated in but couldn't be emailed (no address on file).")
    return {"outcome": "reassigned", "to": _get_titled_name(candidate), "emailed": sent}


def _next_from_role_pool(db: Session, resp, exclude_ids=None):
    """Next eligible person for a programme role, using the template's pool rule."""
    prog = db.query(ServiceProgram).filter(ServiceProgram.id == resp.program_id).first() if resp.program_id else None
    tpl = None
    if prog is not None and prog.template_id:
        tpl = db.query(ProgramTemplate).filter(ProgramTemplate.id == prog.template_id).first()
    if tpl is None:
        return None
    rules = getattr(tpl, "role_defaults", None)
    if isinstance(rules, str):
        try:
            rules = json.loads(rules or "[]")
        except (ValueError, TypeError):
            rules = []
    target = (resp.role or "").strip().lower()
    for rule in (rules or []):
        if (rule.get("role") or "").strip().lower() != target:
            continue
        if (rule.get("mode") or "").lower() != "pool":
            return None  # a fixed default has no "next person"
        pool = _pool_members(db, rule.get("pool_dept_id"), on_date=resp.service_date)
        skip = {int(x) for x in (exclude_ids or []) if x is not None}
        pool = [m for m in pool if m.id not in skip]
        if not pool:
            return None
        usage = _recent_role_usage(db, resp.role, resp.service_date - timedelta(days=180))

        def _score(m):
            titled = _get_titled_name(m)
            cnt, last = usage.get(titled, usage.get(m.full_name, (0, None)))
            return (cnt, last or date.min, (m.full_name or "").lower())

        return sorted(pool, key=_score)[0]
    return None


@router.get("/assignment/{token}")
def get_assignment_ask(token: str, db: Session = Depends(get_db)):
    """Details behind a one-click respond link (no login)."""
    from models import AssignmentResponse
    r = db.query(AssignmentResponse).filter(AssignmentResponse.token == token).first()
    if not r:
        raise HTTPException(status_code=404, detail="This link is no longer valid.")
    return {
        "token": r.token,
        "status": r.status,
        "kind": r.kind,
        "role": r.role or "Service Manager",
        "service_date": r.service_date.isoformat(),
        "member_name": r.member_name,
    }


@router.post("/assignment/{token}")
def respond_to_assignment(token: str, data: dict = Body(default={}), db: Session = Depends(get_db)):
    """Accept or decline a rostered slot. A decline may suggest a replacement."""
    from models import AssignmentResponse
    r = db.query(AssignmentResponse).filter(AssignmentResponse.token == token).first()
    if not r:
        raise HTTPException(status_code=404, detail="This link is no longer valid.")
    if r.status != "pending":
        return {"success": True, "already": r.status, "outcome": "already_answered"}

    action = (data.get("action") or "").strip().lower()
    if action not in ("accept", "decline"):
        raise HTTPException(status_code=400, detail="action must be 'accept' or 'decline'")

    r.responded_at = datetime.utcnow()
    r.note = (data.get("note") or "").strip()[:1000] or None

    if action == "accept":
        r.status = "accepted"
        member = db.query(Member).filter(Member.id == r.member_id).first()
        if member:
            _apply_assignment(db, r, member)
        db.commit()
        return {"success": True, "outcome": "accepted"}

    # Decline — the person doesn't nominate anyone; we reassign where we can
    # and the admins are told either way.
    r.status = "declined"
    db.commit()

    result = _reassign_after_decline(db, r)
    _notify_admins_decline(db, r, result)
    return {"success": True, "outcome": "declined", **result}


def _member_assignments(db: Session, member: Member, days: int = 90) -> dict:
    """What this member is on the hook for: services they manage, programme
    slots they're named in, and any outstanding 'can you take this?' asks."""
    from models import AssignmentResponse, MemberUnavailability
    today = date.today()
    horizon = today + timedelta(days=days)

    managing = []
    for s in db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.template), joinedload(ServiceSchedule.program)
    ).filter(
        ServiceSchedule.service_manager_id == member.id,
        ServiceSchedule.service_date >= today,
        ServiceSchedule.service_date <= horizon,
    ).order_by(ServiceSchedule.service_date).all():
        managing.append({
            "schedule_id": s.id,
            "service_date": s.service_date.isoformat(),
            "template_name": s.template.title if s.template else None,
            "program_id": s.program_id,
            "program_status": s.program.status if s.program else None,
        })

    # Programme slots they're named in (participants are stored as names).
    my_names = {(member.full_name or "").strip().lower(), _get_titled_name(member).strip().lower()}
    serving = []
    for p in db.query(ServiceProgram).filter(
        ServiceProgram.service_date >= today,
        ServiceProgram.service_date <= horizon,
    ).order_by(ServiceProgram.service_date).all():
        parts = p.participants
        if isinstance(parts, str):
            try:
                parts = json.loads(parts or "[]")
            except (ValueError, TypeError):
                parts = []
        for x in (parts or []):
            nm = (x.get("name") or "").strip()
            if not nm:
                continue
            if nm.lower() in my_names or _strip_name_title(nm).lower() in my_names:
                serving.append({
                    "program_id": p.id,
                    "service_date": p.service_date.isoformat(),
                    "title": p.title,
                    "role": x.get("role"),
                    "status": p.status,
                    "confirmed": bool(x.get("confirmed")),
                })

    pending = []
    for r in db.query(AssignmentResponse).filter(
        AssignmentResponse.member_id == member.id,
        AssignmentResponse.status == "pending",
        AssignmentResponse.service_date >= today,
    ).order_by(AssignmentResponse.service_date).all():
        pending.append({
            "token": r.token,
            "kind": r.kind,
            "role": r.role or "Service manager",
            "service_date": r.service_date.isoformat(),
        })

    away = []
    for u in db.query(MemberUnavailability).filter(
        MemberUnavailability.member_id == member.id,
        MemberUnavailability.end_date >= today,
    ).order_by(MemberUnavailability.start_date).all():
        away.append({
            "id": u.id,
            "start_date": u.start_date.isoformat(),
            "end_date": u.end_date.isoformat(),
            "reason": u.reason or "",
        })

    return {"managing": managing, "serving": serving, "pending": pending, "unavailable": away,
            "has_email": bool((member.email or "").strip())}


@router.get("/portal/my-service")
def portal_my_service(request: Request, db: Session = Depends(get_db)):
    """The member's own service view: what they're rostered for, outstanding
    asks, and their booked-out dates."""
    member = _require_logged_in_member(request, db)
    return _member_assignments(db, member)


@router.post("/portal/availability")
def portal_add_unavailability(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Member blocks out a date range — rotation will skip them."""
    from models import MemberUnavailability
    member = _require_logged_in_member(request, db)
    try:
        start = date.fromisoformat(str(data.get("start_date")))
        end = date.fromisoformat(str(data.get("end_date")))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Valid start_date and end_date are required")
    if end < start:
        raise HTTPException(status_code=400, detail="The end date can't be before the start date")
    if (end - start).days > 366:
        raise HTTPException(status_code=400, detail="Please block out a year or less at a time")

    row = MemberUnavailability(
        member_id=member.id, start_date=start, end_date=end,
        reason=(data.get("reason") or "").strip()[:200] or None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"success": True, "id": row.id,
            "start_date": row.start_date.isoformat(), "end_date": row.end_date.isoformat(),
            "reason": row.reason or ""}


@router.delete("/portal/availability/{block_id}")
def portal_remove_unavailability(block_id: int, request: Request, db: Session = Depends(get_db)):
    """Member removes one of their own blocked-out ranges."""
    from models import MemberUnavailability
    member = _require_logged_in_member(request, db)
    row = db.query(MemberUnavailability).filter(
        MemberUnavailability.id == block_id,
        MemberUnavailability.member_id == member.id,
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    db.delete(row)
    db.commit()
    return {"success": True}


@router.post("/admin/schedules/{schedule_id}/auto-assign-manager")
def auto_assign_service_manager(schedule_id: int, request: Request, db: Session = Depends(get_db)):
    """Rotate the next eligible service manager into this schedule."""
    _require_committee_or_admin(request, db)
    schedule = db.query(ServiceSchedule).filter(ServiceSchedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    if not _service_manager_pool_dept_id(db):
        raise HTTPException(status_code=400, detail="No service manager pool set. Pick one in Settings first.")
    picked = _pick_service_manager(db, schedule.service_date, exclude_schedule_id=schedule.id)
    if not picked:
        raise HTTPException(status_code=400, detail="Nobody in the service manager pool is available for that date.")
    schedule.service_manager_id = picked.id
    schedule.notified_at = None
    schedule.reminded_at = None
    db.commit()

    # Ask them directly — they can accept, or decline and suggest someone else.
    ask = _create_assignment_ask(db, kind="service_manager", member=picked,
                                 service_date=schedule.service_date, schedule=schedule)
    emailed = _send_assignment_ask(db, ask, picked)

    _log_admin_action(request, db, "auto_assign_service_manager", "schedule", schedule.id,
                      f"Rotated {picked.full_name} into {schedule.service_date} (asked: {emailed})")
    db.commit()
    return {"success": True, "service_manager_id": picked.id,
            "service_manager_name": _get_titled_name(picked),
            "emailed": emailed,
            "has_email": bool((picked.email or "").strip())}


def _rule_to_dict(r, db: Session) -> dict:
    tpl = db.query(ProgramTemplate).filter(ProgramTemplate.id == r.template_id).first()
    return {
        "id": r.id, "name": r.name,
        "template_id": r.template_id,
        "template_name": tpl.title if tpl else None,
        "day_name": DAY_NAMES[tpl.day_of_week] if tpl and 0 <= tpl.day_of_week <= 6 else None,
        "cadence_weeks": r.cadence_weeks,
        "anchor_date": r.anchor_date.isoformat() if r.anchor_date else None,
        "horizon_weeks": r.horizon_weeks,
        "auto_assign_manager": bool(r.auto_assign_manager),
        "auto_create_draft": bool(r.auto_create_draft),
        "is_active": bool(r.is_active),
        "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None,
    }


@router.get("/admin/service-rules")
def list_service_rules(request: Request, db: Session = Depends(get_db)):
    """Autopilot rules + a summary of how far the roster is filled."""
    from models import ServiceRule
    _require_committee_or_admin(request, db)
    rules = db.query(ServiceRule).order_by(ServiceRule.name).all()
    today = date.today()
    last = db.query(ServiceSchedule).filter(
        ServiceSchedule.service_date >= today
    ).order_by(ServiceSchedule.service_date.desc()).first()
    return {
        "rules": [_rule_to_dict(r, db) for r in rules],
        "rostered_through": last.service_date.isoformat() if last else None,
        "pool_set": bool(_service_manager_pool_dept_id(db)),
    }


@router.post("/admin/service-rules")
def create_service_rule(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    from models import ServiceRule
    _require_committee_or_admin(request, db)
    try:
        template_id = int(data["template_id"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="template_id is required")
    tpl = db.query(ProgramTemplate).filter(ProgramTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    anchor = None
    if data.get("anchor_date"):
        try:
            anchor = date.fromisoformat(str(data["anchor_date"]))
        except ValueError:
            anchor = None
    rule = ServiceRule(
        name=(data.get("name") or tpl.title or "Service").strip()[:150],
        template_id=template_id,
        cadence_weeks=max(1, int(data.get("cadence_weeks") or 1)),
        anchor_date=anchor,
        horizon_weeks=max(1, min(52, int(data.get("horizon_weeks") or 8))),
        auto_assign_manager=bool(data.get("auto_assign_manager", True)),
        auto_create_draft=bool(data.get("auto_create_draft", True)),
        is_active=bool(data.get("is_active", True)),
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    _log_admin_action(request, db, "create_service_rule", "service_rule", rule.id, f"Autopilot rule '{rule.name}'")
    db.commit()
    return _rule_to_dict(rule, db)


@router.put("/admin/service-rules/{rule_id}")
def update_service_rule(rule_id: int, request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    from models import ServiceRule
    _require_committee_or_admin(request, db)
    rule = db.query(ServiceRule).filter(ServiceRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    if "name" in data and data["name"]:
        rule.name = str(data["name"]).strip()[:150]
    if "cadence_weeks" in data:
        rule.cadence_weeks = max(1, int(data["cadence_weeks"] or 1))
    if "horizon_weeks" in data:
        rule.horizon_weeks = max(1, min(52, int(data["horizon_weeks"] or 8)))
    if "auto_assign_manager" in data:
        rule.auto_assign_manager = bool(data["auto_assign_manager"])
    if "auto_create_draft" in data:
        rule.auto_create_draft = bool(data["auto_create_draft"])
    if "is_active" in data:
        rule.is_active = bool(data["is_active"])
    if "anchor_date" in data:
        try:
            rule.anchor_date = date.fromisoformat(str(data["anchor_date"])) if data["anchor_date"] else None
        except ValueError:
            pass
    db.commit()
    _log_admin_action(request, db, "update_service_rule", "service_rule", rule.id, f"Updated autopilot rule '{rule.name}'")
    db.commit()
    return _rule_to_dict(rule, db)


@router.delete("/admin/service-rules/{rule_id}")
def delete_service_rule(rule_id: int, request: Request, db: Session = Depends(get_db)):
    from models import ServiceRule
    _require_committee_or_admin(request, db)
    rule = db.query(ServiceRule).filter(ServiceRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    name = rule.name
    db.delete(rule)
    db.commit()
    _log_admin_action(request, db, "delete_service_rule", "service_rule", rule_id, f"Removed autopilot rule '{name}'")
    db.commit()
    return {"success": True}


@router.post("/admin/service-rules/run")
def run_autopilot_now(request: Request, db: Session = Depends(get_db)):
    """Fill the horizon now rather than waiting for the nightly run."""
    _require_committee_or_admin(request, db)
    summary = run_autopilot(db)
    _log_admin_action(request, db, "run_autopilot", "service_rule", None,
                      f"Autopilot: {summary['created']} service(s) created, {summary['drafts']} draft(s)")
    db.commit()
    return summary


@router.get("/admin/roster/contact-gaps")
def get_roster_contact_gaps(
    request: Request,
    days: int = Query(28, ge=1, le=180),
    db: Session = Depends(get_db),
):
    """People on the upcoming roster who can't be emailed — no address on file,
    or a name that matches no member. Surfaced to admins so notifications don't
    silently go nowhere."""
    _require_committee_or_admin(request, db)
    today = date.today()
    return {"days": days, "gaps": _roster_contact_gaps(db, today, today + timedelta(days=days))}


@router.get("/admin/templates/{template_id}/resolved-defaults")
def get_template_resolved_defaults(
    template_id: int,
    service_date: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Resolve a template's per-role auto-fill rules into concrete names, so the
    programme editor can pre-fill them the same way the roster flow does."""
    tpl = db.query(ProgramTemplate).filter(ProgramTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    svc_date = None
    if service_date:
        try:
            svc_date = date.fromisoformat(service_date)
        except ValueError:
            svc_date = None

    def _jl(v):
        if isinstance(v, str):
            try:
                return json.loads(v or "[]")
            except (ValueError, TypeError):
                return []
        return v or []

    items = _jl(tpl.program_items)
    roles = [i.get("item") for i in items if i.get("requires_participant") and i.get("item")]
    roles += [r for r in _jl(tpl.support_roles) if r]
    return {"defaults": _resolve_role_defaults(tpl, db, svc_date, list(dict.fromkeys(roles)))}


@router.post("/admin/schedules/{schedule_id}/draft-program")
def create_draft_program_for_schedule(
    schedule_id: int,
    request: Request,
    data: dict = Body(default={}),
    db: Session = Depends(get_db),
):
    """Admin: create (or refresh) a DRAFT program for a scheduled service.

    The person building the roster often already knows who preaches, who leads
    prayer, etc. They pick the template and fill in those names here; we build
    the programme skeleton from the template and pre-assign those participants,
    creating the draft on behalf of the service manager so it lands in their
    Programs list ready to finish."""
    schedule = db.query(ServiceSchedule).filter(ServiceSchedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    template_id = data.get("template_id") or schedule.template_id
    if not template_id:
        raise HTTPException(status_code=400, detail="Pick a template first — the draft programme is built from it.")
    tpl = db.query(ProgramTemplate).filter(ProgramTemplate.id == template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")

    def _jload(val, fallback):
        if isinstance(val, str):
            try:
                return json.loads(val or "[]")
            except (ValueError, TypeError):
                return fallback
        return val if val is not None else fallback

    tpl_items = _jload(tpl.program_items, [])
    tpl_support = _jload(tpl.support_roles, [])

    # Roles the template expects, in order: timed activities that need someone,
    # then the off-schedule support roles (Projector, Livestreaming, …).
    roles = [i.get("item") for i in tpl_items if i.get("requires_participant") and i.get("item")]
    roles += [r for r in tpl_support if r]

    # People the admin filled in: [{role, name, external_member_id}]. Extra /
    # custom roles are appended. Each entry keeps its central UUID — the
    # picker captured it, and dropping it here would put us right back to
    # identifying people by a name string.
    assigned: dict = {}
    for p in (data.get("participants") or []):
        role = (p.get("role") or "").strip()
        name = (p.get("name") or "").strip()
        if not role or not name:
            continue
        assigned.setdefault(role, []).append({
            "name": name,
            "external_member_id": p.get("external_member_id"),
        })
    for role in assigned:
        if role not in roles:
            roles.append(role)

    # Template auto-fill rules (fixed person / rotate from a pool). The admin's
    # explicit picks always win; defaults only fill what they left blank.
    auto_members: dict = {}
    auto = _resolve_role_defaults(tpl, db, schedule.service_date, roles,
                                  exclude_program_id=schedule.program_id,
                                  members_out=auto_members)
    autofilled_roles = []
    for role, nm in auto.items():
        if role not in assigned and nm:
            chosen = auto_members.get(role)
            assigned[role] = [{
                "name": nm,
                "external_member_id": getattr(chosen, "external_member_id", None),
            }]
            autofilled_roles.append((role, nm, chosen))

    # Keep every template role as a slot (empty where unassigned) so the service
    # manager sees the full skeleton, with the admin's picks already filled.
    participants = []
    for role in list(dict.fromkeys(roles)):
        for entry in (assigned.get(role) or [None]):
            participants.append({
                "role": role,
                "name": (entry or {}).get("name", ""),
                "external_member_id": (entry or {}).get("external_member_id"),
                "confirmed": False,
            })

    program_items = [{"time": i.get("time", ""), "item": i.get("item", "")} for i in tpl_items]

    existing = None
    if schedule.program_id:
        existing = db.query(ServiceProgram).filter(ServiceProgram.id == schedule.program_id).first()
    if existing and existing.status == "published":
        raise HTTPException(status_code=400, detail="That service already has a published programme — unpublish it first.")

    if existing:
        # Merge, don't clobber: keep whatever the service manager has already
        # filled in and only (re)set the roles the admin just specified.
        current = _jload(existing.participants, [])
        merged = [p for p in current if (p.get("role") or "").strip() not in assigned]
        for role in assigned:
            for entry in assigned[role]:
                merged.append({
                    "role": role,
                    "name": entry.get("name", ""),
                    "external_member_id": entry.get("external_member_id"),
                    "confirmed": False,
                })
        have = {(p.get("role") or "").strip() for p in merged}
        for role in roles:
            if role not in have:
                merged.append({"role": role, "name": "", "external_member_id": None, "confirmed": False})
        existing.participants = json.dumps(merged)
        existing.template_id = tpl.id
        program = existing
        action = "update_draft_program_for_schedule"
    else:
        program = ServiceProgram(
            title=tpl.title,
            service_date=schedule.service_date,
            location_type=tpl.location_type or "onsite",
            program_items=json.dumps(program_items),
            participants=json.dumps(participants),
            admin_announcements=json.dumps(_jload(tpl.admin_announcements, [])),
            pastors_announcements=json.dumps(_jload(tpl.pastors_announcements, [])),
            prayer_points=json.dumps(_jload(tpl.prayer_points, [])),
            template_id=tpl.id,
            created_by_member_id=schedule.service_manager_id,
            status="draft",
        )
        db.add(program)
        db.flush()
        schedule.program_id = program.id
        action = "create_draft_program_for_schedule"

    db.commit()
    db.refresh(program)

    filled = sum(1 for p in participants if p["name"])

    # Ask everyone autopilot chose (not the admin's explicit picks) whether
    # they can take it — they can decline and suggest a stand-in.
    asked = 0
    for role, nm, chosen in autofilled_roles:
        # Use the member the rule resolved to; the name lookup is only for
        # free-text member_name rules that never had a member row.
        m = chosen
        if not m:
            m = db.query(Member).filter(func.lower(Member.full_name) == _strip_name_title(nm).lower()).first()
        if not m:
            continue
        ask = _create_assignment_ask(db, kind="role", member=m,
                                     service_date=schedule.service_date,
                                     schedule=schedule, program=program, role=role)
        if _send_assignment_ask(db, ask, m):
            asked += 1

    _log_admin_action(request, db, action, "program", program.id,
                      f"Draft programme for {schedule.service_date} from '{tpl.title}' "
                      f"({filled} participant(s) pre-assigned, {asked} asked to confirm)")
    db.commit()

    return _program_to_dict(program, db=db)


@router.delete("/admin/schedules/{schedule_id}")
def delete_schedule(schedule_id: int, request: Request, db: Session = Depends(get_db)):
    """Admin: delete a service schedule"""
    schedule = db.query(ServiceSchedule).filter(ServiceSchedule.id == schedule_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    svc_date = str(schedule.service_date)
    db.delete(schedule)
    db.commit()

    _log_admin_action(request, db, "delete_schedule", "schedule", schedule_id, f"Deleted schedule for {svc_date}")
    db.commit()

    return {"success": True}


@router.get("/api/my-schedules")
def get_my_schedules(phone: str, db: Session = Depends(get_db)):
    """Get upcoming scheduled services for a service manager by phone"""
    members = db.query(Member).filter(Member.phone == phone).all()
    if not members:
        return []
    member_ids = [m.id for m in members]
    today = date.today()
    schedules = db.query(ServiceSchedule).options(
        joinedload(ServiceSchedule.template),
        joinedload(ServiceSchedule.service_manager),
        joinedload(ServiceSchedule.program)
    ).filter(
        ServiceSchedule.service_manager_id.in_(member_ids),
        ServiceSchedule.service_date >= today
    ).order_by(ServiceSchedule.service_date).all()
    return [_schedule_to_dict(s) for s in schedules]



# ============================================================================
# HOME CHURCH ROSTER
# ============================================================================

# Home Church dept matching — case-insensitive, tolerates variants like
# "Home Church Leadership" vs "Home Church Leaders", "Home Church committee"
# (lowercase c). We match by keyword so church renaming doesn't break things.
HOME_CHURCH_ROLE_KEYWORDS = {
    # role -> list of keywords that must appear (any one) alongside "home church"
    "committee": ["committee"],
    "leaders": ["leader", "leadership"],
    "preachers": ["preacher", "preaching"],
}


def _home_church_dept_ids(db: Session, role: str) -> List[int]:
    """Return department IDs for a given home-church role (committee/leaders/preachers).
    Case-insensitive match against 'home church <keyword>'."""
    keywords = HOME_CHURCH_ROLE_KEYWORDS.get(role, [])
    if not keywords:
        return []
    # Fetch all departments once and filter in Python so we can do case-insensitive
    # substring matching that works across SQLite/Postgres collations.
    ids = []
    for d in db.query(Department).all():
        name = (d.name or "").lower()
        if "home church" in name and any(k in name for k in keywords):
            ids.append(d.id)
    return ids


def _preacher_pool_dept_ids(db: Session) -> List[int]:
    """The preacher pool is a SEPARATELY-MANAGED group: only the Home Church
    Preachers department. Home church leaders and committee members are NOT
    automatically treated as preachers — the committee curates this group
    explicitly via the "Manage preachers" tool."""
    return _home_church_dept_ids(db, "preachers")


def _ensure_preachers_dept(db: Session) -> int:
    """Return the Home Church Preachers department id, creating it if missing
    so the committee always has a group to add people into. Uncategorised, to
    match the other home-church coordination departments."""
    ids = _home_church_dept_ids(db, "preachers")
    if ids:
        return ids[0]
    dept = Department(name="Home Church Preachers")
    db.add(dept)
    db.flush()
    return dept.id


def _require_hc_access(request: Request, db: Session, hc: HomeChurch) -> Optional[Member]:
    """Admins, committee members, AND home church leaders can manage members.
      - admin (admin_session cookie) -> any home church, no restrictions
      - committee member             -> any home church
      - home church leader           -> only the home church they lead

    Returns the acting Member when one is resolvable (used for audit logs),
    or None for an admin whose identity isn't tied to a local Member row.
    Raises 401/403 when access is denied."""
    from routers.pages import get_admin_identity, is_authenticated, MEMBER_COOKIE_NAME, _verify_member_session

    # Admin path — always allowed, regardless of whether a local Member row exists
    if is_authenticated(request):
        identity = get_admin_identity(request)
        if identity and identity.get("member_id"):
            m = db.query(Member).filter(Member.id == identity["member_id"]).first()
            if m:
                return m
        return None  # admin without a mapped local member — still allowed

    token = request.cookies.get(MEMBER_COOKIE_NAME)
    member_id = _verify_member_session(token)
    if not member_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if _is_committee_member(db, member):
        return member
    if hc.leader_member_id == member.id:
        return member
    raise HTTPException(status_code=403, detail="You don't have access to this home church")


def _is_committee_member(db: Session, member: Member) -> bool:
    if not member:
        return False
    dept_ids = _home_church_dept_ids(db, "committee")
    if not dept_ids:
        return False
    count = db.query(MemberDepartment).filter(
        MemberDepartment.member_id == member.id,
        MemberDepartment.department_id.in_(dept_ids),
        MemberDepartment.status == "approved",
    ).count()
    return count > 0


def _require_committee_or_admin(request: Request, db: Session) -> Optional[Member]:
    """Return acting member or raise 401/403. Admins pass through; otherwise requires committee."""
    from routers.pages import get_admin_identity, is_authenticated
    if is_authenticated(request):
        identity = get_admin_identity(request)
        if identity and identity.get("member_id"):
            m = db.query(Member).filter(Member.id == identity["member_id"]).first()
            if m:
                return m
        return None
    from routers.pages import MEMBER_COOKIE_NAME, _verify_member_session
    token = request.cookies.get(MEMBER_COOKIE_NAME)
    member_id = _verify_member_session(token)
    if not member_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member or not _is_committee_member(db, member):
        raise HTTPException(status_code=403, detail="Home Church Committee access required")
    return member


def _preacher_pool_member_ids(db: Session) -> List[int]:
    dept_ids = _preacher_pool_dept_ids(db)
    if not dept_ids:
        return []
    rows = db.query(MemberDepartment.member_id).filter(
        MemberDepartment.department_id.in_(dept_ids),
        MemberDepartment.status == "approved",
    ).distinct().all()
    return [r[0] for r in rows]


def _member_email_with_central_fallback(member: "Member", db: Session) -> str:
    """A member's email — local first, else from rfm-database. Since the
    portal now relies on rfm-database for member data, a local shadow may not
    carry the email even though the central record does. Used so home-church
    notifications aren't silently skipped for a blank local email."""
    if not member:
        return ""
    local = (getattr(member, "email", None) or "").strip()
    if local:
        return local
    ext = getattr(member, "external_member_id", None)
    if ext:
        try:
            r = _rfm.get_member(str(ext), db=db)
            if r.ok and isinstance(r.data, dict):
                return (r.data.get("email") or "").strip()
        except Exception:
            pass
    return ""


def _home_church_to_dict(hc: HomeChurch, db: Session) -> dict:
    leader = None
    if hc.leader_member_id:
        lm = db.query(Member).filter(Member.id == hc.leader_member_id).first()
        if lm:
            leader = {"id": lm.id, "full_name": lm.full_name, "phone": lm.phone, "email": lm.email}
    return {
        "id": hc.id,
        "name": hc.name,
        "leader_member_id": hc.leader_member_id,
        "leader": leader,
        "address": hc.address,
        "suburb": hc.suburb,
        "meeting_day": hc.meeting_day,
        "meeting_time": hc.meeting_time,
        "whatsapp_link": hc.whatsapp_link,
        "notes": hc.notes,
        "is_active": hc.is_active,
    }


def _program_type_to_dict(pt: HomeChurchProgramType) -> dict:
    return {
        "id": pt.id,
        "name": pt.name,
        "requires_preacher": pt.requires_preacher,
        "color": pt.color,
        "icon": pt.icon,
        "sort_order": pt.sort_order,
        "is_active": pt.is_active,
    }


def _roster_entry_to_dict(entry: HomeChurchRoster, db: Session) -> dict:
    preacher = None
    if entry.preacher_member_id:
        pm = db.query(Member).filter(Member.id == entry.preacher_member_id).first()
        if pm:
            preacher = {"id": pm.id, "full_name": pm.full_name,
                        "titled_name": _get_titled_name(pm),
                        "phone": pm.phone, "email": pm.email}
    program_type = None
    if entry.program_type_id:
        pt = db.query(HomeChurchProgramType).filter(HomeChurchProgramType.id == entry.program_type_id).first()
        if pt:
            program_type = _program_type_to_dict(pt)
    return {
        "id": entry.id,
        "home_church_id": entry.home_church_id,
        "roster_date": entry.roster_date.isoformat() if entry.roster_date else None,
        "program_type_id": entry.program_type_id,
        "program_type": program_type,
        "preacher_member_id": entry.preacher_member_id,
        "preacher": preacher,
        "notes": entry.notes,
        "status": entry.status,
        "published_at": entry.published_at.isoformat() if entry.published_at else None,
    }


def _next_weekday(d: Optional[date] = None, weekday: int = 0) -> date:
    if d is None:
        d = date.today()
    delta = (weekday - d.weekday()) % 7
    return d + timedelta(days=delta)


# ---- PROGRAM TYPES ----

@router.get("/home-church/program-types")
def list_program_types_public(db: Session = Depends(get_db)):
    types = db.query(HomeChurchProgramType).filter(
        HomeChurchProgramType.is_active == True
    ).order_by(HomeChurchProgramType.sort_order).all()
    return [_program_type_to_dict(t) for t in types]


@router.get("/admin/home-church/program-types")
def admin_list_program_types(request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    types = db.query(HomeChurchProgramType).order_by(HomeChurchProgramType.sort_order).all()
    return [_program_type_to_dict(t) for t in types]


@router.post("/admin/home-church/program-types")
def admin_create_program_type(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name required")
    pt = HomeChurchProgramType(
        name=name,
        requires_preacher=bool(data.get("requires_preacher", False)),
        color=data.get("color") or "gray",
        icon=data.get("icon") or "\U0001F4CC",
        sort_order=int(data.get("sort_order", 99)),
        is_active=bool(data.get("is_active", True)),
    )
    db.add(pt)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=409, detail="A program type with that name already exists")
    db.refresh(pt)
    _log_admin_action(request, db, "create_home_church_program_type", "home_church_program_type", pt.id, f"Created program type '{pt.name}'")
    db.commit()
    return _program_type_to_dict(pt)


@router.put("/admin/home-church/program-types/{pt_id}")
def admin_update_program_type(pt_id: int, request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    pt = db.query(HomeChurchProgramType).filter(HomeChurchProgramType.id == pt_id).first()
    if not pt:
        raise HTTPException(status_code=404, detail="Program type not found")
    for field in ("name", "color", "icon"):
        if field in data and data[field] is not None:
            setattr(pt, field, data[field])
    if "requires_preacher" in data:
        pt.requires_preacher = bool(data["requires_preacher"])
    if "sort_order" in data:
        pt.sort_order = int(data["sort_order"])
    if "is_active" in data:
        pt.is_active = bool(data["is_active"])
    db.commit()
    _log_admin_action(request, db, "update_home_church_program_type", "home_church_program_type", pt.id, f"Updated program type '{pt.name}'")
    db.commit()
    return _program_type_to_dict(pt)


@router.delete("/admin/home-church/program-types/{pt_id}")
def admin_delete_program_type(pt_id: int, request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    pt = db.query(HomeChurchProgramType).filter(HomeChurchProgramType.id == pt_id).first()
    if not pt:
        raise HTTPException(status_code=404, detail="Program type not found")
    name = pt.name
    used = db.query(HomeChurchRoster).filter(HomeChurchRoster.program_type_id == pt_id).count()
    if used > 0:
        pt.is_active = False
        db.commit()
        _log_admin_action(request, db, "deactivate_home_church_program_type", "home_church_program_type", pt_id, f"Deactivated '{name}' (referenced by {used} roster entries)")
        db.commit()
        return {"success": True, "deactivated": True}
    db.delete(pt)
    db.commit()
    _log_admin_action(request, db, "delete_home_church_program_type", "home_church_program_type", pt_id, f"Deleted program type '{name}'")
    db.commit()
    return {"success": True, "deleted": True}


# ---- HOME CHURCHES ----

@router.get("/admin/home-churches")
def admin_list_home_churches(request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    churches = db.query(HomeChurch).order_by(HomeChurch.name).all()
    return [_home_church_to_dict(c, db) for c in churches]


@router.post("/admin/home-churches")
def admin_create_home_church(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Home church name is required")
    hc = HomeChurch(
        name=name,
        leader_member_id=data.get("leader_member_id"),
        address=data.get("address"),
        suburb=data.get("suburb"),
        meeting_day=int(data.get("meeting_day", 0)),
        meeting_time=data.get("meeting_time") or "19:00",
        whatsapp_link=data.get("whatsapp_link"),
        notes=data.get("notes"),
        is_active=bool(data.get("is_active", True)),
    )
    db.add(hc)
    db.commit()
    db.refresh(hc)
    _log_admin_action(request, db, "create_home_church", "home_church", hc.id, f"Created home church '{hc.name}'")
    db.commit()
    _push_home_church_to_central(hc, request, db, action="create")
    return _home_church_to_dict(hc, db)


@router.put("/admin/home-churches/{hc_id}")
def admin_update_home_church(hc_id: int, request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    hc = db.query(HomeChurch).filter(HomeChurch.id == hc_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")
    for field in ("name", "address", "suburb", "meeting_time", "whatsapp_link", "notes"):
        if field in data:
            setattr(hc, field, data[field])
    if "leader_member_id" in data:
        hc.leader_member_id = data["leader_member_id"]
    if "meeting_day" in data and data["meeting_day"] is not None:
        hc.meeting_day = int(data["meeting_day"])
    if "is_active" in data:
        hc.is_active = bool(data["is_active"])
    db.commit()
    _log_admin_action(request, db, "update_home_church", "home_church", hc.id, f"Updated '{hc.name}'")
    db.commit()
    _push_home_church_to_central(hc, request, db, action="update")
    return _home_church_to_dict(hc, db)


@router.delete("/admin/home-churches/{hc_id}")
def admin_delete_home_church(hc_id: int, request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    hc = db.query(HomeChurch).filter(HomeChurch.id == hc_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")
    name = hc.name
    # Push delete BEFORE removing the local row so we still have the external id
    _push_home_church_to_central(hc, request, db, action="delete")
    db.delete(hc)
    db.commit()
    _log_admin_action(request, db, "delete_home_church", "home_church", hc_id, f"Deleted home church '{name}'")
    db.commit()
    return {"success": True}


# ---- PREACHER POOL ----

@router.get("/admin/home-church/preachers")
def admin_list_preachers(request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    member_ids = _preacher_pool_member_ids(db)
    if not member_ids:
        return []
    members = db.query(Member).filter(Member.id.in_(member_ids), Member.is_active == True).order_by(Member.full_name).all()
    return [{"id": m.id, "full_name": m.full_name, "titled_name": _get_titled_name(m), "phone": m.phone, "email": m.email} for m in members]


@router.post("/admin/home-church/preachers")
def admin_add_preacher(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Committee adds a member to the managed preacher group."""
    _require_committee_or_admin(request, db)
    try:
        member_id = int(data["member_id"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="member_id required")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    dept_id = _ensure_preachers_dept(db)
    existing = db.query(MemberDepartment).filter(
        MemberDepartment.member_id == member_id,
        MemberDepartment.department_id == dept_id,
    ).first()
    if existing:
        if existing.status != "approved":
            existing.status = "approved"
    else:
        db.add(MemberDepartment(
            member_id=member_id, department_id=dept_id,
            status="approved", source="admin",
        ))
    db.commit()
    _log_admin_action(request, db, "add_home_church_preacher", "member", member_id, f"Added {member.full_name} to preacher group")
    db.commit()
    return {"success": True}


@router.delete("/admin/home-church/preachers/{member_id}")
def admin_remove_preacher(member_id: int, request: Request, db: Session = Depends(get_db)):
    """Committee removes a member from the managed preacher group."""
    _require_committee_or_admin(request, db)
    dept_ids = _home_church_dept_ids(db, "preachers")
    if dept_ids:
        rows = db.query(MemberDepartment).filter(
            MemberDepartment.member_id == member_id,
            MemberDepartment.department_id.in_(dept_ids),
        ).all()
        for r in rows:
            db.delete(r)
        db.commit()
    member = db.query(Member).filter(Member.id == member_id).first()
    _log_admin_action(request, db, "remove_home_church_preacher", "member", member_id, f"Removed {member.full_name if member else member_id} from preacher group")
    db.commit()
    return {"success": True}


# ---- HOME CHURCH MEMBERSHIP (sourced from rfm-database) ----
#
# Membership lives in the central rfm-database — `church_members.home_church_id`
# points at the home_churches table. The portal here is just a UI: every read
# and write below proxies to the central API. Local data isn't used.

def _hc_member_dict(api_member: dict) -> dict:
    """Trim a central member record to the fields we render on the page."""
    if not isinstance(api_member, dict):
        return {}
    full = " ".join(filter(None, [api_member.get("first_name"), api_member.get("last_name")])).strip()
    if not full:
        full = api_member.get("full_name") or ""
    return {
        "id": api_member.get("id"),
        "full_name": full,
        "phone": (api_member.get("phone") or "").replace(" ", ""),
        "email": api_member.get("email") or "",
        "home_church_id": api_member.get("home_church_id"),
        "gender": api_member.get("gender"),
    }


def _ensure_central_synced(hc: HomeChurch, request: Request, db: Session):
    """Make sure this home church has a central UUID; auto-push if not."""
    if hc.external_home_church_id:
        return
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        raise HTTPException(
            status_code=400,
            detail="Central database integration is disabled or unconfigured."
        )
    result = _push_home_church_to_central(hc, request, db, action="create")
    if not result["ok"] or not hc.external_home_church_id:
        raise HTTPException(
            status_code=502,
            detail=f"Could not sync this home church to the central database: {result.get('error') or 'unknown error'}",
        )


@router.get("/admin/home-church/{hc_id}/members")
def admin_hc_members(hc_id: int, request: Request, db: Session = Depends(get_db)):
    """List members assigned to this home church (sourced from rfm-database)."""
    hc = db.query(HomeChurch).filter(HomeChurch.id == hc_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")
    _require_hc_access(request, db, hc)
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="Central database integration is disabled or unconfigured")
    _ensure_central_synced(hc, request, db)

    assembly_id = _resolve_default_assembly_id(db)
    members: List[dict] = []
    page = 1
    while True:
        r = _rfm.list_home_church_members(
            hc.external_home_church_id,
            assembly_id=str(assembly_id) if assembly_id else None,
            page=page, size=100, db=db,
        )
        if not r.ok:
            raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
        items = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
        members.extend([_hc_member_dict(m) for m in items])
        if not isinstance(r.data, dict):
            break
        meta = r.meta or {}
        if len(items) < 100 or page >= int(meta.get("pages") or 1):
            break
        page += 1
    members.sort(key=lambda m: (m.get("full_name") or "").lower())
    return {
        "home_church": {"id": hc.id, "name": hc.name, "external_id": hc.external_home_church_id},
        "members": members,
        "total": len(members),
    }


@router.post("/admin/home-church/{hc_id}/members")
def admin_hc_add_member(hc_id: int, payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Add a member to this home church.

    Accepts either a local `member_id` (the portal's Member.id, which we
    resolve to the central UUID) or `external_member_id` directly."""
    hc = db.query(HomeChurch).filter(HomeChurch.id == hc_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")
    actor = _require_hc_access(request, db, hc)
    _ensure_central_synced(hc, request, db)

    external_id = (payload.get("external_member_id") or "").strip() or None
    if not external_id and payload.get("member_id"):
        local = db.query(Member).filter(Member.id == int(payload["member_id"])).first()
        if not local:
            raise HTTPException(status_code=404, detail="Member not found locally")
        if not local.external_member_id:
            raise HTTPException(
                status_code=400,
                detail=f"{local.full_name} isn't synced to the central database yet. Use Member Sync first.",
            )
        external_id = local.external_member_id
    if not external_id:
        raise HTTPException(status_code=400, detail="Provide member_id or external_member_id")

    r = _rfm.update_member(external_id, {"home_church_id": hc.external_home_church_id}, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    from routers.pages import is_authenticated as _is_admin_auth
    if _is_admin_auth(request):
        _log_admin_action(request, db, "hc_add_member", "home_church", hc.id,
                          f"Added external member {external_id} to '{hc.name}'")
    else:
        _log_member_action(request, db, actor, "hc_add_member", "home_church", hc.id,
                           f"Added external member {external_id} to '{hc.name}'")
    db.commit()
    return {"success": True, "member": _hc_member_dict(r.data if isinstance(r.data, dict) else {})}


@router.delete("/admin/home-church/{hc_id}/members/{external_member_id}")
def admin_hc_remove_member(hc_id: int, external_member_id: str, request: Request, db: Session = Depends(get_db)):
    """Remove a member from this home church (sets home_church_id = null centrally)."""
    hc = db.query(HomeChurch).filter(HomeChurch.id == hc_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")
    actor = _require_hc_access(request, db, hc)

    r = _rfm.update_member(external_member_id, {"home_church_id": None}, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    from routers.pages import is_authenticated as _is_admin_auth
    if _is_admin_auth(request):
        _log_admin_action(request, db, "hc_remove_member", "home_church", hc.id,
                          f"Removed external member {external_member_id} from '{hc.name}'")
    else:
        _log_member_action(request, db, actor, "hc_remove_member", "home_church", hc.id,
                           f"Removed external member {external_member_id} from '{hc.name}'")
    db.commit()
    return {"success": True}


@router.get("/admin/home-church/membership-stats")
def admin_hc_membership_stats(request: Request, db: Session = Depends(get_db)):
    """Counts: total members, with HC, without HC, plus per-home-church count.
    Committee/admin only — leaders don't need the global view."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="Central database integration is disabled or unconfigured")

    assembly_id = _resolve_default_assembly_id(db)
    if not assembly_id:
        raise HTTPException(status_code=400, detail="Could not resolve assembly_id")

    # Total members in the assembly
    total_r = _rfm.search_members(assembly_id=str(assembly_id), page=1, size=1, db=db)
    if not total_r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {total_r.error}")
    meta = (total_r.data or {}).get("meta") or {} if isinstance(total_r.data, dict) else {}
    total_members = int(meta.get("total") or 0)

    # Per-home-church count + sum
    hcs = db.query(HomeChurch).filter(HomeChurch.external_home_church_id.isnot(None)).all()
    per_hc = []
    members_with_hc = 0
    for hc in hcs:
        r = _rfm.list_home_church_members(
            hc.external_home_church_id,
            assembly_id=str(assembly_id),
            page=1, size=1, db=db,
        )
        count = 0
        if r.ok and isinstance(r.data, dict):
            count = int(((r.meta or {}).get("total")) or 0)
        members_with_hc += count
        per_hc.append({"id": hc.id, "name": hc.name, "count": count})
    per_hc.sort(key=lambda x: x["count"], reverse=True)

    return {
        "total_members": total_members,
        "with_home_church": members_with_hc,
        "without_home_church": max(0, total_members - members_with_hc),
        "per_home_church": per_hc,
        "unsynced_home_church_count": db.query(HomeChurch).filter(HomeChurch.external_home_church_id.is_(None)).count(),
    }


# ---- ROSTER ----

@router.get("/admin/home-church/roster")
def admin_get_roster(
    request: Request,
    start_date: Optional[str] = Query(None),
    weeks: int = Query(8, ge=1, le=26),
    past_weeks: int = Query(4, ge=0, le=12),
    db: Session = Depends(get_db),
):
    _require_committee_or_admin(request, db)
    if start_date:
        try:
            start = date.fromisoformat(start_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid start_date")
    else:
        start = _next_weekday()

    # Past columns give the committee recent context (who preached + attendance)
    # right next to the upcoming roster. `start` stays the upcoming anchor so
    # navigation math is unaffected; past dates are simply prepended.
    past_dates = [start - timedelta(days=7 * (past_weeks - i)) for i in range(past_weeks)]
    future_dates = [start + timedelta(days=7 * i) for i in range(weeks)]
    dates = past_dates + future_dates
    range_start = dates[0]
    end_date = dates[-1]

    churches = db.query(HomeChurch).filter(HomeChurch.is_active == True).order_by(HomeChurch.name).all()
    entries = db.query(HomeChurchRoster).filter(
        HomeChurchRoster.roster_date >= range_start,
        HomeChurchRoster.roster_date <= end_date,
    ).all()

    entry_map = {}
    for e in entries:
        entry_map[(e.home_church_id, e.roster_date)] = e

    # Attendance reports for the range so past columns can show turnout.
    reports = db.query(HomeChurchAttendance).filter(
        HomeChurchAttendance.roster_date >= range_start,
        HomeChurchAttendance.roster_date <= end_date,
    ).all()
    att_map = {(r.home_church_id, r.roster_date): r for r in reports}

    program_types = db.query(HomeChurchProgramType).filter(HomeChurchProgramType.is_active == True).order_by(HomeChurchProgramType.sort_order).all()

    matrix = []
    for c in churches:
        row = {"home_church": _home_church_to_dict(c, db), "cells": []}
        for d in dates:
            entry = entry_map.get((c.id, d))
            report = att_map.get((c.id, d))
            row["cells"].append({
                "date": d.isoformat(),
                "entry": _roster_entry_to_dict(entry, db) if entry else None,
                "attendance": _attendance_to_dict(report, db) if report else None,
            })
        matrix.append(row)

    return {
        "start_date": start.isoformat(),
        "range_start": range_start.isoformat(),
        "end_date": end_date.isoformat(),
        "today": date.today().isoformat(),
        "dates": [d.isoformat() for d in dates],
        "weeks": weeks,
        "past_weeks": past_weeks,
        "home_churches": [_home_church_to_dict(c, db) for c in churches],
        "program_types": [_program_type_to_dict(t) for t in program_types],
        "matrix": matrix,
    }


@router.put("/admin/home-church/roster/cell")
def admin_upsert_roster_cell(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    try:
        hc_id = int(data["home_church_id"])
        roster_date = date.fromisoformat(data["roster_date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="home_church_id and roster_date required")

    program_type_id = data.get("program_type_id")
    preacher_id = data.get("preacher_member_id")
    notes = data.get("notes")

    program_type = None
    if program_type_id:
        program_type = db.query(HomeChurchProgramType).filter(HomeChurchProgramType.id == program_type_id).first()
        if not program_type:
            raise HTTPException(status_code=404, detail="Program type not found")
        if not program_type.requires_preacher:
            preacher_id = None

    if preacher_id:
        preacher = db.query(Member).filter(Member.id == preacher_id).first()
        if not preacher:
            raise HTTPException(status_code=404, detail="Preacher not found")

    entry = db.query(HomeChurchRoster).filter(
        HomeChurchRoster.home_church_id == hc_id,
        HomeChurchRoster.roster_date == roster_date,
    ).first()

    is_new = entry is None
    if is_new:
        entry = HomeChurchRoster(
            home_church_id=hc_id,
            roster_date=roster_date,
            program_type_id=program_type_id,
            preacher_member_id=preacher_id,
            notes=notes,
            status="draft",
        )
        db.add(entry)
    else:
        entry.program_type_id = program_type_id
        entry.preacher_member_id = preacher_id
        if "notes" in data:
            entry.notes = notes

    db.commit()
    db.refresh(entry)

    _log_admin_action(
        request, db,
        "upsert_home_church_roster",
        "home_church_roster",
        entry.id,
        f"{'Created' if is_new else 'Updated'} roster for home church {hc_id} on {roster_date.isoformat()}"
    )
    db.commit()

    return _roster_entry_to_dict(entry, db)


@router.delete("/admin/home-church/roster/cell")
def admin_clear_roster_cell(
    request: Request,
    home_church_id: int = Query(...),
    roster_date: str = Query(...),
    db: Session = Depends(get_db),
):
    _require_committee_or_admin(request, db)
    try:
        d = date.fromisoformat(roster_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date")
    entry = db.query(HomeChurchRoster).filter(
        HomeChurchRoster.home_church_id == home_church_id,
        HomeChurchRoster.roster_date == d,
    ).first()
    if not entry:
        return {"success": True, "removed": False}
    db.delete(entry)
    db.commit()
    _log_admin_action(request, db, "clear_home_church_roster", "home_church_roster", entry.id, f"Cleared roster for home church {home_church_id} on {d.isoformat()}")
    db.commit()
    return {"success": True, "removed": True}


@router.put("/admin/home-church/roster/week")
def admin_set_week_program(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Cascade a single program type to every active home church for a given
    date. The common case: all home churches share the same programme each
    week. Creates missing roster entries and updates existing ones. If the
    new type doesn't require a preacher, preacher assignments are cleared.
    Already-published rows are left alone unless force=true."""
    _require_committee_or_admin(request, db)

    try:
        roster_date = date.fromisoformat(data["roster_date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="roster_date required")

    program_type_id = data.get("program_type_id")
    force = bool(data.get("force", False))

    program_type = None
    if program_type_id:
        program_type = db.query(HomeChurchProgramType).filter(
            HomeChurchProgramType.id == program_type_id
        ).first()
        if not program_type:
            raise HTTPException(status_code=404, detail="Program type not found")

    churches = db.query(HomeChurch).filter(HomeChurch.is_active == True).all()
    existing = {
        e.home_church_id: e
        for e in db.query(HomeChurchRoster).filter(
            HomeChurchRoster.roster_date == roster_date
        ).all()
    }

    updated_count = 0
    created_count = 0
    skipped_published = 0

    for c in churches:
        entry = existing.get(c.id)
        if entry is None:
            entry = HomeChurchRoster(
                home_church_id=c.id,
                roster_date=roster_date,
                program_type_id=program_type_id,
                status="draft",
            )
            # Non-preaching type: no preacher
            if program_type and not program_type.requires_preacher:
                entry.preacher_member_id = None
            db.add(entry)
            created_count += 1
        else:
            if entry.status == "published" and not force:
                skipped_published += 1
                continue
            entry.program_type_id = program_type_id
            if program_type and not program_type.requires_preacher:
                entry.preacher_member_id = None
            updated_count += 1

    db.commit()

    _log_admin_action(
        request, db,
        "set_week_program",
        "home_church_roster",
        None,
        f"Set week {roster_date.isoformat()} to "
        f"{program_type.name if program_type else 'none'} "
        f"({created_count} created, {updated_count} updated, {skipped_published} published skipped)"
    )
    db.commit()

    return {
        "success": True,
        "created": created_count,
        "updated": updated_count,
        "skipped_published": skipped_published,
    }


@router.post("/admin/home-church/roster/auto-fill")
def admin_auto_fill_roster(request: Request, data: dict = Body(default={}), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    start_date_str = data.get("start_date")
    weeks = int(data.get("weeks", 4))
    # overwrite=True re-generates the whole range (used for "re-run a week"),
    # reshuffling cells that already have a preacher. Default only fills gaps.
    overwrite = bool(data.get("overwrite", False))
    if start_date_str:
        try:
            start = date.fromisoformat(start_date_str)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid start_date")
    else:
        start = _next_weekday()
    end_date = start + timedelta(days=7 * weeks)

    q = db.query(HomeChurchRoster).join(HomeChurchProgramType).filter(
        HomeChurchRoster.roster_date >= start,
        HomeChurchRoster.roster_date < end_date,
        HomeChurchProgramType.requires_preacher == True,
    )
    if not overwrite:
        q = q.filter(HomeChurchRoster.preacher_member_id.is_(None))
    entries = q.order_by(HomeChurchRoster.roster_date, HomeChurchRoster.home_church_id).all()

    if not entries:
        return {"success": True, "filled": 0, "message": "No preacher slots to fill. Set program types first."}

    member_ids = _preacher_pool_member_ids(db)
    if not member_ids:
        raise HTTPException(status_code=400, detail="No preachers available in the pool")
    preachers = db.query(Member).filter(Member.id.in_(member_ids), Member.is_active == True).all()
    if not preachers:
        raise HTTPException(status_code=400, detail="No active preachers available")

    recent_assignments = {}
    # Track how often each preacher has recently been to each specific home
    # church so we can avoid sending the same person to the same place.
    recent_hc_visits = {}
    existing = db.query(HomeChurchRoster).filter(
        HomeChurchRoster.roster_date >= start - timedelta(days=56),
        HomeChurchRoster.preacher_member_id.isnot(None),
    ).all()
    for e in existing:
        # A re-run shouldn't bias against itself — ignore assignments inside the
        # window we're about to (re)fill when building recency history.
        if overwrite and start <= e.roster_date < end_date:
            continue
        recent_assignments.setdefault(e.preacher_member_id, []).append(e.roster_date)
        recent_hc_visits[(e.preacher_member_id, e.home_church_id)] = \
            recent_hc_visits.get((e.preacher_member_id, e.home_church_id), 0) + 1

    # Clear the target cells first so scoring starts from a clean slate.
    if overwrite:
        for entry in entries:
            entry.preacher_member_id = None

    hc_leader = {hc.id: hc.leader_member_id for hc in db.query(HomeChurch).all()}

    filled = 0
    for entry in entries:
        leader_id = hc_leader.get(entry.home_church_id)

        def score(p):
            # 1) Never let a home church's own leader preach there if avoidable.
            self_preach = 1 if p.id == leader_id else 0
            # 2) Avoid sending a preacher back to the same home church — prefer
            #    someone who hasn't been here in the lookback window.
            hc_visits = recent_hc_visits.get((p.id, entry.home_church_id), 0)
            # 3) Balance overall preaching load as the final tiebreak.
            count = len(recent_assignments.get(p.id, []))
            return (self_preach, hc_visits, count)

        candidates = sorted(preachers, key=score)
        chosen = candidates[0]
        entry.preacher_member_id = chosen.id
        # A freshly-assigned preacher hasn't been announced yet — keep it draft
        # so a published week that changes is re-published (and re-notified).
        if entry.status == "published":
            entry.status = "draft"
            entry.published_at = None
            entry.notified_at = None
        recent_assignments.setdefault(chosen.id, []).append(entry.roster_date)
        recent_hc_visits[(chosen.id, entry.home_church_id)] = \
            recent_hc_visits.get((chosen.id, entry.home_church_id), 0) + 1
        filled += 1

    db.commit()
    _log_admin_action(request, db, "auto_fill_home_church_roster", "home_church_roster", None, f"Auto-filled {filled} preacher slots from {start.isoformat()} for {weeks} weeks (overwrite={overwrite})")
    db.commit()
    return {"success": True, "filled": filled}


@router.post("/admin/home-church/roster/clear-week")
def admin_clear_roster_week(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Clear every preacher assignment for a single week (program types kept)."""
    _require_committee_or_admin(request, db)
    try:
        d = date.fromisoformat(data["roster_date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="roster_date required")
    entries = db.query(HomeChurchRoster).filter(
        HomeChurchRoster.roster_date == d,
        HomeChurchRoster.preacher_member_id.isnot(None),
    ).all()
    cleared = 0
    was_published = 0
    for e in entries:
        e.preacher_member_id = None
        # A cleared slot no longer matches what leaders/preachers were told, so
        # drop it back to draft — the committee must re-publish to re-notify.
        if e.status == "published":
            was_published += 1
        e.status = "draft"
        e.published_at = None
        e.notified_at = None
        cleared += 1
    db.commit()
    _log_admin_action(request, db, "clear_home_church_roster_week", "home_church_roster", None, f"Cleared {cleared} preachers for {d.isoformat()} ({was_published} were published)")
    db.commit()
    return {"success": True, "cleared": cleared, "was_published": was_published}


# Publish emails (leader + preacher) go out only when the meeting is within
# this many days — set at publish time if already close, else swept in by the
# scheduler as the date approaches.
ROSTER_NOTIFY_DAYS_BEFORE = 3


def _send_roster_entry_notifications(db: Session, e: "HomeChurchRoster") -> None:
    """Dispatch the 'roster published' (leader) + 'preacher assigned' (preacher)
    emails for a single roster entry. Safe to call repeatedly — the dispatcher
    dedupes by (event, recipient, date)."""
    from notifications.dispatcher import dispatch_event
    from notifications.events import EventType

    hc = e.home_church
    d = e.roster_date
    if not hc:
        return
    if hc.leader:
        leader_email = _member_email_with_central_fallback(hc.leader, db)
        if leader_email:
            dispatch_event(db, EventType.HOME_CHURCH_ROSTER_PUBLISHED, {
                "leader_id": hc.leader.id,
                "leader_name": hc.leader.full_name,
                "leader_email": leader_email,
                "home_church_name": hc.name,
                "roster_date": d.isoformat(),
                "meeting_time": hc.meeting_time,
                "program_type_name": e.program_type.name if e.program_type else "Not set",
                "program_type_icon": e.program_type.icon if e.program_type else "\U0001F4CC",
                "requires_preacher": e.program_type.requires_preacher if e.program_type else False,
                "preacher_name": e.preacher.full_name if e.preacher else None,
                "preacher_phone": e.preacher.phone if e.preacher else None,
                "idem_scope": d.isoformat(),
                "recipients": [{"id": hc.leader.id, "name": hc.leader.full_name, "email": leader_email, "phone": hc.leader.phone}],
            })
        else:
            print(f"[roster] leader {hc.leader.full_name} ({hc.name}) skipped — no email locally or in rfm-database")
    if e.preacher:
        preacher_email = _member_email_with_central_fallback(e.preacher, db)
        if preacher_email:
            dispatch_event(db, EventType.HOME_CHURCH_PREACHER_ASSIGNED, {
                "preacher_id": e.preacher.id,
                "preacher_name": e.preacher.full_name,
                "preacher_email": preacher_email,
                "home_church_name": hc.name,
                "home_church_address": hc.address or "",
                "leader_name": hc.leader.full_name if hc.leader else "",
                "leader_phone": hc.leader.phone if hc.leader else "",
                "roster_date": d.isoformat(),
                "meeting_time": hc.meeting_time,
                "idem_scope": d.isoformat(),
                "recipients": [{"id": e.preacher.id, "name": e.preacher.full_name, "email": preacher_email, "phone": e.preacher.phone}],
            })
        else:
            print(f"[roster] preacher {e.preacher.full_name} skipped — no email locally or in rfm-database")


def _notify_due_roster_entries(db: Session, entries, now=None) -> int:
    """Send publish notifications for any of `entries` whose meeting is within
    ROSTER_NOTIFY_DAYS_BEFORE days and hasn't been notified yet. Marks
    notified_at so we never double-send. Returns how many were notified."""
    now = now or datetime.utcnow()
    today = date.today()
    notified = 0
    for e in entries:
        if e.status != "published" or e.notified_at is not None:
            continue
        days_until = (e.roster_date - today).days
        if not (0 <= days_until <= ROSTER_NOTIFY_DAYS_BEFORE):
            continue
        try:
            _send_roster_entry_notifications(db, e)
        except Exception as exc:
            print(f"[roster] notify failed for entry {e.id}: {exc}")
        e.notified_at = now
        notified += 1
    return notified


@router.post("/admin/home-church/roster/publish")
def admin_publish_roster(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    roster_date_str = data.get("roster_date")
    if not roster_date_str:
        raise HTTPException(status_code=400, detail="roster_date required")
    try:
        d = date.fromisoformat(roster_date_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date")

    entries = db.query(HomeChurchRoster).options(
        joinedload(HomeChurchRoster.home_church).joinedload(HomeChurch.leader),
        joinedload(HomeChurchRoster.program_type),
        joinedload(HomeChurchRoster.preacher),
    ).filter(HomeChurchRoster.roster_date == d).all()

    if not entries:
        raise HTTPException(status_code=404, detail="No roster entries found for that date")

    now = datetime.utcnow()
    published_count = 0
    for e in entries:
        if e.status != "published":
            published_count += 1
        e.status = "published"
        e.published_at = now
    db.commit()

    # Only email now if the meeting is close (<= ROSTER_NOTIFY_DAYS_BEFORE days);
    # otherwise the scheduler sends as the date approaches.
    notified = 0
    try:
        notified = _notify_due_roster_entries(db, entries, now=now)
    except Exception as exc:
        print(f"Failed to dispatch home church roster notifications: {exc}")
    db.commit()

    days_until = (d - date.today()).days
    deferred = notified == 0 and days_until > ROSTER_NOTIFY_DAYS_BEFORE

    _log_admin_action(request, db, "publish_home_church_roster", "home_church_roster", None, f"Published roster for {d.isoformat()} ({len(entries)} entries, {notified} notified, deferred={deferred})")
    db.commit()

    return {
        "success": True, "date": d.isoformat(),
        "entries_published": len(entries), "newly_published": published_count,
        "notified": notified, "deferred": deferred,
        "notify_days_before": ROSTER_NOTIFY_DAYS_BEFORE,
    }


# ---- PUBLIC (portal) ----

@router.get("/home-church/my-upcoming")
def my_upcoming_home_church(
    phone: str = Query(...),
    weeks: int = Query(8, ge=1, le=26),
    db: Session = Depends(get_db),
):
    member = _find_member_by_phone(db, phone)
    if not member:
        return {"as_leader": [], "as_preacher": []}

    today = date.today()
    horizon = today + timedelta(days=7 * weeks)

    led_churches = db.query(HomeChurch).filter(HomeChurch.leader_member_id == member.id).all()
    led_ids = [c.id for c in led_churches]
    as_leader = []
    if led_ids:
        entries = db.query(HomeChurchRoster).options(
            joinedload(HomeChurchRoster.home_church),
            joinedload(HomeChurchRoster.program_type),
            joinedload(HomeChurchRoster.preacher),
        ).filter(
            HomeChurchRoster.home_church_id.in_(led_ids),
            HomeChurchRoster.roster_date >= today,
            HomeChurchRoster.roster_date <= horizon,
            HomeChurchRoster.status == "published",
        ).order_by(HomeChurchRoster.roster_date).all()
        as_leader = [_roster_entry_to_dict(e, db) for e in entries]
        # attach home church info
        for i, e in enumerate(entries):
            as_leader[i]["home_church"] = _home_church_to_dict(e.home_church, db) if e.home_church else None

    entries = db.query(HomeChurchRoster).options(
        joinedload(HomeChurchRoster.home_church).joinedload(HomeChurch.leader),
        joinedload(HomeChurchRoster.program_type),
    ).filter(
        HomeChurchRoster.preacher_member_id == member.id,
        HomeChurchRoster.roster_date >= today,
        HomeChurchRoster.roster_date <= horizon,
        HomeChurchRoster.status == "published",
    ).order_by(HomeChurchRoster.roster_date).all()
    as_preacher = []
    for e in entries:
        d = _roster_entry_to_dict(e, db)
        hc = e.home_church
        d["home_church"] = _home_church_to_dict(hc, db) if hc else None
        as_preacher.append(d)

    return {"as_leader": as_leader, "as_preacher": as_preacher}



# ============================================================================
# HOME CHURCH ATTENDANCE (committee captures; leaders submit via WhatsApp)
# ============================================================================

def _attendance_to_dict(a: HomeChurchAttendance, db: Session) -> dict:
    submitted_by = None
    if a.submitted_by_member_id:
        m = db.query(Member).filter(Member.id == a.submitted_by_member_id).first()
        if m:
            submitted_by = {"id": m.id, "full_name": m.full_name}
    try:
        offering = float(a.offering_amount) if a.offering_amount else 0.0
    except (TypeError, ValueError):
        offering = 0.0
    return {
        "id": a.id,
        "home_church_id": a.home_church_id,
        "roster_date": a.roster_date.isoformat() if a.roster_date else None,
        "did_not_meet": bool(a.did_not_meet),
        "attendance_count": a.attendance_count or 0,
        "adults_count": a.adults_count,
        "children_count": a.children_count,
        "new_visitors_count": a.new_visitors_count or 0,
        "offering_amount": offering,
        "notes": a.notes,
        "submitted_by": submitted_by,
        "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
        "reminder_sent_at": a.reminder_sent_at.isoformat() if a.reminder_sent_at else None,
    }


@router.get("/admin/home-church/attendance")
def admin_list_attendance(
    request: Request,
    start_date: Optional[str] = Query(None),
    weeks: int = Query(8, ge=1, le=52),
    db: Session = Depends(get_db),
):
    """Return the attendance matrix for the given range: each active home church
    x each Monday, with its report (if captured) or a null placeholder."""
    _require_committee_or_admin(request, db)

    if start_date:
        try:
            start = date.fromisoformat(start_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid start_date")
    else:
        # Default: start one week in the PAST so the committee can fill
        # in last Monday's numbers, working forward.
        start = _next_weekday() - timedelta(days=7)

    dates = [start + timedelta(days=7 * i) for i in range(weeks)]
    end_date = dates[-1]

    churches = db.query(HomeChurch).filter(HomeChurch.is_active == True).order_by(HomeChurch.name).all()
    reports = db.query(HomeChurchAttendance).filter(
        HomeChurchAttendance.roster_date >= start,
        HomeChurchAttendance.roster_date <= end_date,
    ).all()

    index = {(r.home_church_id, r.roster_date): r for r in reports}

    matrix = []
    for c in churches:
        row = {"home_church": _home_church_to_dict(c, db), "cells": []}
        for d in dates:
            r = index.get((c.id, d))
            row["cells"].append({
                "date": d.isoformat(),
                "report": _attendance_to_dict(r, db) if r else None,
            })
        matrix.append(row)

    return {
        "start_date": start.isoformat(),
        "end_date": end_date.isoformat(),
        "dates": [d.isoformat() for d in dates],
        "weeks": weeks,
        "home_churches": [_home_church_to_dict(c, db) for c in churches],
        "matrix": matrix,
    }


@router.put("/admin/home-church/attendance")
def admin_upsert_attendance(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Committee captures (or updates) attendance for a given home church / date."""
    actor = _require_committee_or_admin(request, db)

    try:
        hc_id = int(data["home_church_id"])
        d = date.fromisoformat(data["roster_date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="home_church_id and roster_date required")

    hc = db.query(HomeChurch).filter(HomeChurch.id == hc_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")

    did_not_meet = bool(data.get("did_not_meet", False))
    attendance_count = 0
    adults = None
    children = None
    new_visitors = 0
    offering_str = "0"
    notes = data.get("notes")

    if not did_not_meet:
        try:
            attendance_count = int(data.get("attendance_count") or 0)
            if data.get("adults_count") not in (None, ""):
                adults = int(data["adults_count"])
            if data.get("children_count") not in (None, ""):
                children = int(data["children_count"])
            new_visitors = int(data.get("new_visitors_count") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Counts must be whole numbers")
        # Offering as plain text (we store and display; avoids float rounding)
        offering_raw = data.get("offering_amount", "0")
        if offering_raw is None:
            offering_raw = "0"
        try:
            # Validate parseable
            float(str(offering_raw).replace(",", "").strip() or "0")
        except ValueError:
            raise HTTPException(status_code=400, detail="Offering must be a number")
        offering_str = str(offering_raw)

    entry = db.query(HomeChurchAttendance).filter(
        HomeChurchAttendance.home_church_id == hc_id,
        HomeChurchAttendance.roster_date == d,
    ).first()

    is_new = entry is None
    if is_new:
        entry = HomeChurchAttendance(
            home_church_id=hc_id,
            roster_date=d,
            did_not_meet=did_not_meet,
            attendance_count=attendance_count,
            adults_count=adults,
            children_count=children,
            new_visitors_count=new_visitors,
            offering_amount=offering_str,
            notes=notes,
            submitted_by_member_id=actor.id if actor else None,
        )
        db.add(entry)
    else:
        entry.did_not_meet = did_not_meet
        entry.attendance_count = attendance_count
        entry.adults_count = adults
        entry.children_count = children
        entry.new_visitors_count = new_visitors
        entry.offering_amount = offering_str
        entry.notes = notes
        if actor:
            entry.submitted_by_member_id = actor.id

    db.commit()
    db.refresh(entry)

    _log_admin_action(
        request, db,
        "upsert_home_church_attendance",
        "home_church_attendance",
        entry.id,
        f"{'Captured' if is_new else 'Updated'} {hc.name} attendance for {d.isoformat()} (attendance={attendance_count}, offering={offering_str})"
    )
    db.commit()

    return _attendance_to_dict(entry, db)


def _notify_home_church_cancelled(db: Session, marked_hcs, roster_date, reason: Optional[str]):
    """Fan push + email to every home church leader + rostered preacher
    affected by a service-wide cancellation. Best-effort — failures don't
    block the cancellation itself."""
    recipients = []  # [{member, role, hc_name}]
    seen = set()

    for hc in marked_hcs:
        if hc.leader_member_id and hc.leader_member_id not in seen:
            leader = db.query(Member).filter(Member.id == hc.leader_member_id).first()
            if leader:
                recipients.append({"member": leader, "role": "leader", "hc_name": hc.name})
                seen.add(leader.id)
        roster = db.query(HomeChurchRoster).filter(
            HomeChurchRoster.home_church_id == hc.id,
            HomeChurchRoster.roster_date == roster_date,
            HomeChurchRoster.preacher_member_id.isnot(None),
        ).first()
        if roster and roster.preacher_member_id and roster.preacher_member_id not in seen:
            preacher = db.query(Member).filter(Member.id == roster.preacher_member_id).first()
            if preacher:
                recipients.append({"member": preacher, "role": "preacher", "hc_name": hc.name})
                seen.add(preacher.id)

    summary = {"recipients": len(recipients), "push_sent": 0, "email_sent": 0}
    if not recipients:
        return summary

    nice_date = roster_date.strftime("%A, %d %B %Y")
    short_date = roster_date.strftime("%d %b")
    title = f"Home church cancelled — {short_date}"

    # ---- Push ----
    try:
        import push_service
        if push_service.is_configured(db):
            for r in recipients:
                role_phrase = "(you lead)" if r["role"] == "leader" else "(you're rostered to preach)"
                body = f"{nice_date} — {r['hc_name']} {role_phrase}."
                if reason:
                    body += f"\n{reason}"
                result = push_service.send_to_member(
                    db, r["member"].id,
                    title=title,
                    body=body[:300],
                    url="/admin/home-churches",
                    tag=f"hc-cancel-{roster_date.isoformat()}",
                )
                summary["push_sent"] += result.sent
    except Exception:
        pass

    # ---- Email via rfm-notify ----
    try:
        from notifications.channels.rfm_notify import RfmNotifyChannel
        channel = RfmNotifyChannel()
        if channel.is_configured():
            for r in recipients:
                m = r["member"]
                if not (m.email and "@" in m.email):
                    continue
                role_phrase = (
                    "you lead this group"
                    if r["role"] == "leader"
                    else "you're rostered to preach there"
                )
                reason_html = (
                    f'<p style="margin: 0 0 14px 0; color: #4b5563; font-size: 14px; line-height: 1.6;">'
                    f"<strong>Reason:</strong> {reason}</p>"
                    if reason else ""
                )
                html = f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#fff;font-family:-apple-system,'Segoe UI',Roboto,sans-serif;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0">
<tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;">
<tr><td style="padding:0 0 24px 0;">
<h2 style="margin:0 0 4px 0;color:#111827;font-size:20px;font-weight:700;">Home church cancelled</h2>
<p style="margin:0 0 16px 0;color:#111827;font-size:15px;line-height:1.6;">Hi <strong>{m.full_name or 'there'}</strong>,</p>
<p style="margin:0 0 14px 0;color:#4b5563;font-size:14px;line-height:1.6;">
Heads up that <strong>{r['hc_name']}</strong> on <strong>{nice_date}</strong> won't be meeting — {role_phrase}.
</p>
{reason_html}
<p style="margin:0 0 14px 0;color:#4b5563;font-size:14px;line-height:1.6;">No action needed on your side — this is just a heads-up so you can let your group know.</p>
<p style="margin:24px 0 0 0;color:#9ca3af;font-size:12px;">Revival Fire Ministries</p>
</td></tr>
</table>
</td></tr>
</table>
</body></html>"""
                ok, err = channel.send(
                    recipient=m.email,
                    subject=f"Home church cancelled — {short_date}",
                    body=html,
                    event_code="home_church.bulk_cancelled",
                    recipient_name=m.full_name,
                    idempotency_key=f"hc-cancel-{roster_date.isoformat()}-{m.id}",
                )
                if ok:
                    summary["email_sent"] += 1
    except Exception:
        pass

    return summary


@router.post("/admin/home-church/attendance/bulk-cancel")
def admin_bulk_cancel_attendance(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Mark a week as 'didn't meet' for EVERY active home church in one go.

    Body:
      roster_date  (required, YYYY-MM-DD)  — meeting date (past, today, or future)
      reason       (optional, string)       — stamped into notes for each row
      notify       (optional, bool, default true) — fan push + email to
                    every leader and rostered preacher affected

    Use for service-wide suspensions: conference week, public holidays,
    Christmas break, national lockdowns, etc. Idempotent — running it
    twice on the same date is safe and updates existing rows. Inactive
    home churches are skipped.
    """
    actor = _require_committee_or_admin(request, db)
    try:
        d = date.fromisoformat(data["roster_date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="roster_date is required (YYYY-MM-DD)")
    reason = (data.get("reason") or "").strip() or None

    active_hcs = db.query(HomeChurch).filter(HomeChurch.is_active == True).all()
    if not active_hcs:
        return {"date": d.isoformat(), "marked": 0, "total": 0, "skipped": []}

    marked = 0
    marked_hcs = []  # list of HomeChurch rows we actually touched
    skipped: List[dict] = []
    for hc in active_hcs:
        existing = db.query(HomeChurchAttendance).filter(
            HomeChurchAttendance.home_church_id == hc.id,
            HomeChurchAttendance.roster_date == d,
        ).first()
        if existing and not existing.did_not_meet and (existing.attendance_count or 0) > 0:
            # Real attendance was already captured — don't blow it away;
            # caller can delete the row manually if they really mean to.
            skipped.append({"home_church_id": hc.id, "name": hc.name, "reason": "attendance already captured"})
            continue
        if existing:
            existing.did_not_meet = True
            existing.attendance_count = 0
            existing.adults_count = None
            existing.children_count = None
            existing.new_visitors_count = 0
            existing.offering_amount = "0"
            if reason and not existing.notes:
                existing.notes = reason
            elif reason:
                existing.notes = f"{existing.notes}\n{reason}".strip()
            if actor:
                existing.submitted_by_member_id = actor.id
        else:
            db.add(HomeChurchAttendance(
                home_church_id=hc.id,
                roster_date=d,
                did_not_meet=True,
                attendance_count=0,
                new_visitors_count=0,
                offering_amount="0",
                notes=reason,
                submitted_by_member_id=actor.id if actor else None,
            ))
        marked += 1
        marked_hcs.append(hc)

    db.commit()
    _log_admin_action(
        request, db, "bulk_cancel_home_churches", "home_church_attendance", None,
        f"Marked {marked} home church(es) as 'didn't meet' for {d.isoformat()}"
        + (f" — {reason}" if reason else "")
    )
    db.commit()

    # Fan push + email to the parties who need to know — leaders + rostered
    # preachers. Defaults to on; admin can pass notify=false to skip
    # (e.g. silent backfill of past cancellations).
    notify_flag = data.get("notify")
    do_notify = True if notify_flag is None else bool(notify_flag)
    notify_summary = {"recipients": 0, "push_sent": 0, "email_sent": 0}
    if do_notify and marked_hcs:
        try:
            notify_summary = _notify_home_church_cancelled(db, marked_hcs, d, reason)
        except Exception as exc:
            notify_summary = {"recipients": 0, "push_sent": 0, "email_sent": 0, "error": str(exc)[:200]}

    return {
        "date": d.isoformat(),
        "marked": marked,
        "total": len(active_hcs),
        "skipped": skipped,
        "reason": reason or "",
        "notifications": notify_summary,
    }


@router.post("/admin/home-church/attendance/bulk-uncancel")
def admin_bulk_uncancel_attendance(data: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Reverse a previous bulk-cancel for a given date. Removes only rows
    that were marked did_not_meet AND have no captured attendance — never
    deletes a row with real data on it."""
    _require_committee_or_admin(request, db)
    try:
        d = date.fromisoformat(data["roster_date"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="roster_date is required")
    rows = db.query(HomeChurchAttendance).filter(
        HomeChurchAttendance.roster_date == d,
        HomeChurchAttendance.did_not_meet == True,
    ).all()
    removed = 0
    for r in rows:
        if (r.attendance_count or 0) == 0:
            db.delete(r)
            removed += 1
    db.commit()
    _log_admin_action(
        request, db, "bulk_uncancel_home_churches", "home_church_attendance", None,
        f"Cleared {removed} 'didn't meet' row(s) for {d.isoformat()}"
    )
    db.commit()
    return {"date": d.isoformat(), "removed": removed}


@router.delete("/admin/home-church/attendance/{attendance_id}")
def admin_delete_attendance(attendance_id: int, request: Request, db: Session = Depends(get_db)):
    _require_committee_or_admin(request, db)
    entry = db.query(HomeChurchAttendance).filter(HomeChurchAttendance.id == attendance_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Not found")
    hc = entry.home_church
    d = entry.roster_date
    db.delete(entry)
    db.commit()
    _log_admin_action(request, db, "delete_home_church_attendance", "home_church_attendance", attendance_id,
                     f"Deleted attendance for {hc.name if hc else '?'} on {d.isoformat() if d else '?'}")
    db.commit()
    return {"success": True}


@router.get("/admin/home-church/attendance/stats")
def admin_attendance_stats(
    request: Request,
    end_date: Optional[str] = Query(None, description="ISO date; defaults to today. Analyses the 8 weeks ending on the Monday <= this date."),
    db: Session = Depends(get_db),
):
    """Weekly totals, monthly averages, and improving / attention flags.

    Compares the most recent 4 Mondays against the prior 4 for each home church.
    """
    _require_committee_or_admin(request, db)

    if end_date:
        try:
            end = date.fromisoformat(end_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid end_date")
    else:
        end = date.today()

    # Anchor on the most recent Monday <= end
    # Python: weekday() returns 0 for Monday
    anchor_monday = end - timedelta(days=end.weekday())

    # Get the 8 recent Mondays (anchor going backwards)
    recent = [anchor_monday - timedelta(days=7 * i) for i in range(8)]  # [0]=latest
    recent.reverse()  # oldest first
    first_day = recent[0]
    last_day = recent[-1]

    churches = db.query(HomeChurch).filter(HomeChurch.is_active == True).order_by(HomeChurch.name).all()
    reports = db.query(HomeChurchAttendance).filter(
        HomeChurchAttendance.roster_date >= first_day,
        HomeChurchAttendance.roster_date <= last_day,
    ).all()
    by_hc = {}
    for r in reports:
        by_hc.setdefault(r.home_church_id, {})[r.roster_date] = r

    # Weekly totals across all churches
    weekly_totals = []
    for d in recent:
        week = {"date": d.isoformat(), "attendance": 0, "offering": 0.0, "reporting": 0, "total": len(churches)}
        for c in churches:
            r = by_hc.get(c.id, {}).get(d)
            if r and not r.did_not_meet:
                week["attendance"] += r.attendance_count or 0
                try:
                    week["offering"] += float(r.offering_amount or 0)
                except (TypeError, ValueError):
                    pass
            if r:
                week["reporting"] += 1
        weekly_totals.append(week)

    # Per-church stats: 4-week recent vs 4-week prior, monthly average, flags
    per_church = []
    def _safe_avg(vals):
        return (sum(vals) / len(vals)) if vals else 0.0

    last4 = recent[-4:]   # most recent 4
    prior4 = recent[:4]   # the 4 before

    for c in churches:
        hc_reports = by_hc.get(c.id, {})
        # Attendance figures for last 4 (ignoring did_not_meet rows and missing rows)
        last4_att = [hc_reports[d].attendance_count for d in last4 if d in hc_reports and not hc_reports[d].did_not_meet]
        prior4_att = [hc_reports[d].attendance_count for d in prior4 if d in hc_reports and not hc_reports[d].did_not_meet]
        last4_off = []
        for d in last4:
            if d in hc_reports and not hc_reports[d].did_not_meet:
                try:
                    last4_off.append(float(hc_reports[d].offering_amount or 0))
                except (TypeError, ValueError):
                    pass

        missing_last4 = sum(1 for d in last4 if d not in hc_reports)
        last4_avg = _safe_avg(last4_att)
        prior4_avg = _safe_avg(prior4_att)

        # Change % (only meaningful if we have a prior baseline)
        change_pct = None
        if prior4_avg > 0:
            change_pct = ((last4_avg - prior4_avg) / prior4_avg) * 100

        # Flag
        flag = "steady"
        reason = None
        if missing_last4 >= 2:
            flag = "attention"
            reason = f"{missing_last4} reports missing in last 4 weeks"
        elif change_pct is not None and change_pct >= 15:
            flag = "improving"
            reason = f"+{change_pct:.0f}% vs previous 4 weeks"
        elif change_pct is not None and change_pct <= -15:
            flag = "attention"
            reason = f"{change_pct:.0f}% vs previous 4 weeks"
        elif change_pct is not None:
            reason = f"{change_pct:+.0f}% vs previous 4 weeks"

        per_church.append({
            "home_church": _home_church_to_dict(c, db),
            "last4_avg_attendance": round(last4_avg, 1),
            "prior4_avg_attendance": round(prior4_avg, 1),
            "last4_total_offering": round(sum(last4_off), 2),
            "last4_avg_offering": round(_safe_avg(last4_off), 2),
            "missing_last4": missing_last4,
            "change_pct": round(change_pct, 1) if change_pct is not None else None,
            "flag": flag,
            "reason": reason,
            # Sparkline-friendly: last 8 weeks of attendance (None when no report)
            "trend_attendance": [
                (hc_reports[d].attendance_count if d in hc_reports and not hc_reports[d].did_not_meet else None)
                for d in recent
            ],
        })

    # Grand totals for the most recent week (anchor) and last 4 weeks combined
    latest_week = weekly_totals[-1] if weekly_totals else None
    last4_total_attendance = sum(w["attendance"] for w in weekly_totals[-4:])
    last4_total_offering = sum(w["offering"] for w in weekly_totals[-4:])
    last4_avg_attendance = round(last4_total_attendance / 4, 1)
    last4_avg_offering = round(last4_total_offering / 4, 2)

    return {
        "anchor_monday": anchor_monday.isoformat(),
        "range": {"from": first_day.isoformat(), "to": last_day.isoformat()},
        "weekly_totals": weekly_totals,
        "latest_week": latest_week,
        "month_summary": {
            "total_attendance": last4_total_attendance,
            "total_offering": round(last4_total_offering, 2),
            "avg_attendance_per_week": last4_avg_attendance,
            "avg_offering_per_week": last4_avg_offering,
            "reporting_rate": round(
                100 * sum(w["reporting"] for w in weekly_totals[-4:]) / max(1, 4 * len(churches)),
                1,
            ),
        },
        "per_church": per_church,
    }


@router.get("/admin/home-church/{home_church_id}/history")
def admin_home_church_history(
    home_church_id: int,
    request: Request,
    weeks: int = Query(12, ge=4, le=52),
    db: Session = Depends(get_db),
):
    """Per-home-church history view: N weeks of attendance + offering with
    headline stats (current vs prior month, group average comparison)."""
    _require_committee_or_admin(request, db)

    hc = db.query(HomeChurch).filter(HomeChurch.id == home_church_id).first()
    if not hc:
        raise HTTPException(status_code=404, detail="Home church not found")

    today = date.today()
    # Anchor on most recent Monday <= today
    anchor = today - timedelta(days=today.weekday())
    mondays = [anchor - timedelta(days=7 * i) for i in range(weeks - 1, -1, -1)]  # oldest first
    first = mondays[0]
    last = mondays[-1]

    # This home church's reports
    own_reports = {
        r.roster_date: r
        for r in db.query(HomeChurchAttendance).filter(
            HomeChurchAttendance.home_church_id == home_church_id,
            HomeChurchAttendance.roster_date >= first,
            HomeChurchAttendance.roster_date <= last,
        ).all()
    }

    # Group reports (for average comparison)
    all_reports = db.query(HomeChurchAttendance).filter(
        HomeChurchAttendance.roster_date >= first,
        HomeChurchAttendance.roster_date <= last,
    ).all()
    group_by_date = {}
    for r in all_reports:
        if not r.did_not_meet and (r.attendance_count or 0) > 0:
            group_by_date.setdefault(r.roster_date, []).append(r)

    series = []
    for d in mondays:
        r = own_reports.get(d)
        row = {
            "date": d.isoformat(),
            "attendance": None,
            "offering": None,
            "did_not_meet": False,
            "group_avg_attendance": None,
        }
        if r:
            row["did_not_meet"] = bool(r.did_not_meet)
            if not r.did_not_meet:
                row["attendance"] = r.attendance_count or 0
                try:
                    row["offering"] = float(r.offering_amount or 0)
                except (TypeError, ValueError):
                    row["offering"] = 0.0
        # Group average for that week (across all reporting churches)
        grp = group_by_date.get(d, [])
        if grp:
            row["group_avg_attendance"] = round(sum(x.attendance_count or 0 for x in grp) / len(grp), 1)
        series.append(row)

    # Recent 4 weeks vs prior 4 weeks (same logic as the main stats)
    last4 = [s for s in series[-4:] if s["attendance"] is not None]
    prior4 = [s for s in series[-8:-4] if s["attendance"] is not None] if len(series) >= 8 else []

    def _avg(xs, field):
        vals = [x[field] for x in xs if x[field] is not None]
        return (sum(vals) / len(vals)) if vals else 0.0

    last4_avg = _avg(last4, "attendance")
    prior4_avg = _avg(prior4, "attendance")
    change_pct = None
    if prior4_avg > 0:
        change_pct = ((last4_avg - prior4_avg) / prior4_avg) * 100

    last4_total_offering = sum((s["offering"] or 0) for s in series[-4:])
    prior4_total_offering = sum((s["offering"] or 0) for s in series[-8:-4]) if len(series) >= 8 else 0

    missing_last4 = sum(1 for s in series[-4:] if s["attendance"] is None and not s["did_not_meet"])

    # Recent notes (last 4 weeks of captures with notes)
    notes = []
    for d in reversed(mondays[-4:]):
        r = own_reports.get(d)
        if r and r.notes:
            notes.append({"date": d.isoformat(), "notes": r.notes})

    return {
        "home_church": _home_church_to_dict(hc, db),
        "weeks": weeks,
        "series": series,
        "summary": {
            "last4_avg_attendance": round(last4_avg, 1),
            "prior4_avg_attendance": round(prior4_avg, 1),
            "change_pct": round(change_pct, 1) if change_pct is not None else None,
            "last4_total_offering": round(last4_total_offering, 2),
            "prior4_total_offering": round(prior4_total_offering, 2),
            "missing_last4": missing_last4,
        },
        "recent_notes": notes,
    }



# ============================================================================
# RFM-DATABASE SYNC (admin tools — Phase 2)
# ----------------------------------------------------------------------------
# Lets the admin see which local members link to the central rfm-database
# (matched), which look ambiguous, and which are orphans (no record there).
# Everything is gated by RFM_API_INTEGRATION_ENABLED.
# ============================================================================

import rfm_api_client as _rfm


@router.post("/admin/sso/export-identities")
def admin_sso_export_identities(
    request: Request,
    dry_run: bool = Query(True, description="Report what would be sent, change nothing"),
    db: Session = Depends(get_db),
):
    """One-off SSO migration: send member credentials to the identity
    provider so the password they already use here works everywhere.

    Exposed as an endpoint rather than a shell script on purpose.
    `railway run` executes on the operator's machine, which can't reach
    Railway's internal hostnames — so a script needing both this database
    and the identity provider is painful to run against production. Here,
    both are already reachable.

    Bcrypt hashes are sent verbatim, so nobody resets a password. Members
    with no password, or not yet linked to the central directory, are
    skipped and counted — an unlinked member has no person record to
    attach a login to.

    Defaults to a dry run. Idempotent — safe to re-run.
    """
    _require_committee_or_admin(request, db)

    identities: list[dict] = []
    skipped = {"no_password": 0, "not_linked": 0, "inactive": 0}
    for m in db.query(Member).all():
        if not m.password_hash:
            skipped["no_password"] += 1
            continue
        if not m.external_member_id:
            skipped["not_linked"] += 1
            continue
        if not m.is_active:
            skipped["inactive"] += 1
            continue
        identities.append({
            "external_member_id": m.external_member_id,
            "password_hash": m.password_hash,
            "full_name": m.full_name,
            "email": (m.email or "").strip() or None,
            "phone": (m.phone or "").strip() or None,
            "role": "MEMBER",
        })

    summary = {"dry_run": dry_run, "eligible": len(identities), "skipped": skipped}
    if dry_run:
        summary["would_send"] = [
            {"name": i["full_name"], "login": i["phone"] or i["email"]} for i in identities
        ]
        return summary
    if not identities:
        summary["result"] = {"created": 0, "linked": 0, "skipped": 0}
        return summary

    import json as _json
    import urllib.error as _urlerr
    import urllib.request as _urlreq

    # Report the address BEFORE using it. Two runs of this were lost to a
    # stale variable, with an error that named the failure but not the host
    # it failed to reach — so there was no way to tell a wrong value from a
    # deploy that had not landed.
    internal = os.environ.get("SSO_INTERNAL_URL")
    base = (internal or os.environ.get("RFM_API_URL") or "").rstrip("/")
    summary["provider"] = base or None
    summary["provider_from"] = "SSO_INTERNAL_URL" if internal else "RFM_API_URL"

    api_key = os.environ.get("RFM_API_KEY") or ""
    if not base or not api_key:
        summary["error"] = "RFM_API_URL / RFM_API_KEY are not configured"
        return summary

    # Exchange this service's API key for a token, rather than requiring an
    # admin password in the environment.
    try:
        req = _urlreq.Request(
            f"{base}/api/v1/auth/service-token",
            data=_json.dumps({"api_key": api_key}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with _urlreq.urlopen(req, timeout=30) as resp:
            token = (_json.loads(resp.read()).get("data") or {}).get("access_token")
    except Exception as e:
        summary["error"] = f"Could not authenticate to the identity provider: {e}"
        return summary

    try:
        # /member-credentials, not /import-identities: this one forces
        # role=MEMBER, so the portal's key can create member logins and
        # nothing else. /import-identities can set any role and is
        # deliberately superadmin-only.
        req = _urlreq.Request(
            f"{base}/api/v1/auth/member-credentials",
            data=_json.dumps({"source": "portal", "identities": identities}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        with _urlreq.urlopen(req, timeout=180) as resp:
            result = _json.loads(resp.read())
        summary["result"] = result.get("data", result)
    except _urlerr.HTTPError as e:
        summary["error"] = f"Import rejected (HTTP {e.code}): {e.read()[:300].decode(errors='replace')}"
    except Exception as e:
        summary["error"] = str(e)
    return summary


@router.get("/admin/rfm-sync/status")
def admin_rfm_sync_status(request: Request, db: Session = Depends(get_db)):
    """Summary counts + connectivity check. Used by the admin UI banner."""
    _require_committee_or_admin(request, db)

    enabled = _rfm.is_enabled(db)
    configured = _rfm.is_configured(db)

    counts = {"matched": 0, "ambiguous": 0, "unmatched": 0, "manual": 0, "pending": 0}
    for status, count in db.query(
        Member.external_match_status, func.count(Member.id)
    ).group_by(Member.external_match_status).all():
        key = status if status in counts else "pending"
        counts[key] = (counts.get(key) or 0) + count

    null_count = db.query(Member).filter(Member.external_match_status.is_(None)).count()
    counts["pending"] = null_count

    total = db.query(Member).count()

    health = None
    if enabled and configured:
        h = _rfm.health_check(db)
        health = {"ok": h.ok, "error": h.error, "status": h.status}

    return {
        "enabled": enabled,
        "configured": configured,
        "api_url": _rfm.get_api_url(db) or None,
        "ttl_seconds": _rfm.get_ttl_seconds(db),
        "counts": counts,
        "total_members": total,
        "health": health,
    }


@router.get("/admin/rfm-sync/members")
def admin_rfm_sync_list(
    request: Request,
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    _require_committee_or_admin(request, db)
    q = db.query(Member)
    if status == "pending":
        q = q.filter(Member.external_match_status.is_(None))
    elif status:
        q = q.filter(Member.external_match_status == status)
    members = q.order_by(Member.full_name).all()
    return [
        {
            "id": m.id,
            "full_name": m.full_name,
            "phone": m.phone,
            "email": m.email,
            "external_member_id": m.external_member_id,
            "external_match_status": m.external_match_status,
            "external_synced_at": m.external_synced_at.isoformat() if m.external_synced_at else None,
        }
        for m in members
    ]


@router.post("/admin/rfm-sync/match-one")
def admin_rfm_sync_match_one(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Run matching for one local member; returns candidates for the UI."""
    _require_committee_or_admin(request, db)
    member_id = data.get("member_id")
    if not member_id:
        raise HTTPException(status_code=400, detail="member_id required")
    member = db.query(Member).filter(Member.id == int(member_id)).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    result = _rfm.match_local_member(member, db=db)
    return {
        "member": {"id": member.id, "full_name": member.full_name, "phone": member.phone},
        "result": result,
    }


@router.post("/admin/rfm-sync/api-search")
def admin_rfm_sync_api_search(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Free-form search against the central database — used by the admin
    when the auto-matcher can't find someone they know is there. Takes
    `query` (any string: name, phone, email) and `member_id` (optional, the
    local member being reviewed — used to compute name match scores in the
    response so the UI can show how close each result is)."""
    _require_committee_or_admin(request, db)
    query = (data.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query required")
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="query must be at least 2 characters")

    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured")

    # If the query looks like a phone, normalise it to last-9-digits before
    # searching (so "+27 61 919 7741" still matches a stored "0619197741").
    phone_norm = _rfm.normalise_phone(query)
    search_term = phone_norm if (phone_norm and len(phone_norm) >= 9) else query

    api_result = _rfm.search_members(search=search_term, page=1, size=50, db=db)
    if api_result.disabled:
        raise HTTPException(status_code=400, detail="rfm-db integration disabled")
    if not api_result.ok:
        raise HTTPException(status_code=502, detail=api_result.error or "Central database error")

    raw = api_result.data or []
    if isinstance(raw, dict):
        raw = raw.get("data") or []

    # Score each result against the local member's name (for relative ranking)
    local_name = ""
    member_id = data.get("member_id")
    if member_id:
        m = db.query(Member).filter(Member.id == int(member_id)).first()
        if m:
            local_name = m.full_name or ""

    results = sorted(
        (_rfm._score_and_strip(item, _rfm.name_match_score(local_name, item)) for item in raw),
        key=lambda x: x["_score"], reverse=True,
    )
    return {"query": query, "count": len(results), "results": results}


@router.post("/admin/rfm-sync/match-all")
def admin_rfm_sync_match_all(request: Request, data: dict = Body(default={}), db: Session = Depends(get_db)):
    """Walk every member that hasn't been matched yet (or all, with force=true)
    and persist the matching result. Auto-matched rows store external_id;
    ambiguous and unmatched rows are flagged for review."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured (URL/key missing)")

    force = bool(data.get("force", False))
    q = db.query(Member)
    if not force:
        q = q.filter(
            (Member.external_match_status.is_(None))
            | (Member.external_match_status == "ambiguous")
            | (Member.external_match_status == "unmatched")
        )
    members = q.all()

    summary = {"matched": 0, "ambiguous": 0, "unmatched": 0, "errors": 0, "skipped": 0, "enriched": 0}
    errors_sample = []
    enrichment_sample = []
    newly_linked = []
    from datetime import datetime as _dt

    for m in members:
        result = _rfm.match_local_member(m, db=db)
        status = result.get("status")
        if status == "matched":
            was_linked = bool(m.external_member_id)
            m.external_member_id = result.get("external_id")
            m.external_assembly_id = result.get("assembly_id")
            m.external_match_status = "matched"
            m.external_synced_at = _dt.utcnow()
            summary["matched"] += 1
            if not was_linked:
                newly_linked.append(m.id)
            # Enrichment: push fields the API was missing where we have valid
            # values (validated SA mobile / email). Never pushes invalid data.
            hint = result.get("enrich_hint") or {}
            if hint:
                push = _rfm.push_enrichment(result.get("external_id"), hint, db=db)
                if push.ok:
                    summary["enriched"] += 1
                    if len(enrichment_sample) < 5:
                        enrichment_sample.append({
                            "member_id": m.id,
                            "name": m.full_name,
                            "fields": list(hint.keys()),
                        })
        elif status == "ambiguous":
            m.external_match_status = "ambiguous"
            summary["ambiguous"] += 1
        elif status == "unmatched":
            m.external_match_status = "unmatched"
            summary["unmatched"] += 1
        elif status == "disabled":
            summary["skipped"] += 1
        else:
            summary["errors"] += 1
            if len(errors_sample) < 5:
                errors_sample.append({"member_id": m.id, "error": result.get("error")})

    db.commit()
    _log_admin_action(
        request, db,
        "rfm_sync_match_all",
        "members",
        None,
        f"Matched {summary['matched']}, ambiguous {summary['ambiguous']}, "
        f"unmatched {summary['unmatched']}, errors {summary['errors']}, "
        f"enriched {summary['enriched']}"
        + (" (forced)" if force else ""),
    )
    db.commit()
    # Welcome everyone newly linked so they know they can sign in now.
    for mid in newly_linked:
        m = db.query(Member).filter(Member.id == mid).first()
        if m:
            _send_member_linked_welcome(m, db)
    return {
        "summary": summary,
        "errors_sample": errors_sample,
        "enrichment_sample": enrichment_sample,
        "scanned": len(members),
        "welcomed": len(newly_linked),
    }


@router.post("/admin/rfm-sync/refresh-linked")
def admin_rfm_sync_refresh_linked(request: Request, data: dict = Body(default={}), db: Session = Depends(get_db)):
    """Re-read every already-linked member's central record and pull the
    authoritative name / email / phone / address DOWN into the local row.

    Central is the source of truth for linked members; this repairs rows that
    were linked before confirm-match started pulling values down (e.g. a member
    still showing an old local name like "Mrs Phiri" instead of the matched
    "Kudakwashe Phiri"). One GET per linked member — a maintenance action."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured (URL/key missing)")

    from datetime import datetime as _dt
    members = db.query(Member).filter(Member.external_member_id.isnot(None)).all()
    summary = {"scanned": 0, "updated": 0, "unchanged": 0, "missing": 0, "errors": 0}
    field_counts = {"full_name": 0, "email": 0, "phone": 0, "address": 0}
    sample = []

    for m in members:
        summary["scanned"] += 1
        try:
            res = _rfm.get_member(m.external_member_id, db=db)
        except Exception:
            summary["errors"] += 1
            continue
        if not (res.ok and isinstance(res.data, dict)):
            summary["missing"] += 1  # central couldn't return this id
            continue
        rec = res.data
        changed = []
        new_name = _rfm.fullname_from_member(rec)
        if new_name and new_name != m.full_name:
            m.full_name = new_name
            changed.append("full_name")
        new_email = (rec.get("email") or "").strip()
        if new_email and new_email != (m.email or ""):
            m.email = new_email
            changed.append("email")
        new_phone = _rfm._clean_phone_for_display(rec.get("phone"))
        if new_phone and new_phone != (m.phone or ""):
            m.phone = new_phone
            changed.append("phone")
        new_addr = _rfm.address_from_member(rec)
        if new_addr and new_addr != (m.address or ""):
            m.address = new_addr
            changed.append("address")
        if changed:
            m.external_synced_at = _dt.utcnow()
            summary["updated"] += 1
            for f in changed:
                field_counts[f] += 1
            if len(sample) < 10:
                sample.append({"member_id": m.id, "name": m.full_name, "fields": changed})
        else:
            summary["unchanged"] += 1

    # Reconcile department leader + vice DOWN from central (the source of truth
    # for leadership), so an edit made in church-manager shows in the portal.
    # One list call, mapped by external ids. A central leader/vice we can't map
    # to a linked local member is left alone (never cleared on a mapping miss).
    dept_summary = {"scanned": 0, "updated": 0}
    try:
        dres = _rfm.list_departments(include_inactive=True, db=db)
        if dres.ok:
            items = dres.data if isinstance(dres.data, list) else (dres.data or {}).get("data") or []
            central_by_id = {str(d.get("id")): d for d in items if d.get("id")}
            ext_to_local = {
                str(mm.external_member_id): mm.id
                for mm in db.query(Member).filter(Member.external_member_id.isnot(None)).all()
            }

            def _resolve(present, central_uuid, current_local_id):
                # Returns (new_local_id, should_update). Only an EXPLICIT null in
                # the response clears a local leader/vice; a field that's simply
                # absent (e.g. the list serializer omits it) leaves it untouched,
                # so we never wipe leadership we can't actually see.
                if not present:
                    return current_local_id, False
                if not central_uuid:
                    return None, (current_local_id is not None)  # explicitly cleared
                mapped = ext_to_local.get(str(central_uuid))
                if mapped is None:
                    return current_local_id, False  # can't map → leave as-is
                return mapped, (mapped != current_local_id)

            for dept in db.query(Department).filter(Department.external_department_id.isnot(None)).all():
                dept_summary["scanned"] += 1
                rec = central_by_id.get(str(dept.external_department_id))
                if not rec:
                    continue
                dch = False
                new_leader, upd = _resolve("leader_id" in rec, rec.get("leader_id"), dept.hod_member_id)
                if upd:
                    dept.hod_member_id = new_leader
                    dch = True
                new_vice, upd = _resolve("vice_id" in rec, rec.get("vice_id"), dept.vice_member_id)
                if upd:
                    dept.vice_member_id = new_vice
                    dch = True
                if dch:
                    dept_summary["updated"] += 1
    except Exception as e:
        print(f"[refresh-linked] department leadership reconcile failed: {e}")
    summary["departments"] = dept_summary

    db.commit()
    _log_admin_action(
        request, db, "rfm_sync_refresh_linked", "members", None,
        f"Refreshed {summary['updated']} of {summary['scanned']} linked members from central "
        f"(names {field_counts['full_name']}, emails {field_counts['email']}, "
        f"phones {field_counts['phone']}, addresses {field_counts['address']}); "
        f"dept leadership updated {dept_summary['updated']}/{dept_summary['scanned']}",
    )
    db.commit()
    return {"summary": summary, "field_counts": field_counts, "sample": sample}


@router.post("/admin/rfm-sync/confirm")
def admin_rfm_sync_confirm(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Manually link a local member to a specific external_member_id and
    optionally push explicit field overrides (phone / first_name / last_name /
    email) up to the API. Useful when:
      * The API record has the wrong phone and the portal has the right one
      * The API has a typo in first/last name we can correct from local
      * The API record is missing phone or email entirely
    Body:
      {
        member_id: int (required),
        external_member_id: uuid (required),
        assembly_id: uuid (optional),
        overrides: {
          phone: str | null,
          first_name: str | null,
          last_name: str | null,
          email: str | null,
        }   ← when omitted, falls back to fill-only-if-empty enrichment
      }"""
    _require_committee_or_admin(request, db)
    try:
        member_id = int(data["member_id"])
        external_id = str(data["external_member_id"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="member_id and external_member_id required")
    assembly_id = data.get("assembly_id")
    overrides = data.get("overrides") or {}
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    from datetime import datetime as _dt
    was_linked = bool(member.external_member_id)
    member.external_member_id = external_id
    if assembly_id:
        member.external_assembly_id = str(assembly_id)
    member.external_match_status = "manual"
    member.external_synced_at = _dt.utcnow()
    db.commit()

    # Build the API patch payload.
    push_fields = {}
    if overrides:
        # Explicit overrides path — admin chose specific fields.
        # Validate phone (only push valid SA mobiles), light-validate email.
        if overrides.get("phone"):
            canonical = _rfm.to_sa_canonical_mobile(overrides["phone"])
            if canonical:
                push_fields["phone"] = canonical
        if overrides.get("first_name"):
            v = str(overrides["first_name"]).strip()
            if v:
                push_fields["first_name"] = v
        if overrides.get("last_name"):
            v = str(overrides["last_name"]).strip()
            if v:
                push_fields["last_name"] = v
        if overrides.get("email"):
            v = str(overrides["email"]).strip()
            if "@" in v and "." in v.split("@")[-1]:
                push_fields["email"] = v
    else:
        # Fallback: re-fetch the API record and only fill missing fields.
        if _rfm.is_enabled(db) and _rfm.is_configured(db):
            api_get = _rfm.get_member(external_id, db=db)
            if api_get.ok and isinstance(api_get.data, dict):
                push_fields = _rfm._enrich_diff(
                    api_get.data,
                    phone=member.phone or "",
                    email=member.email or "",
                )

    pushed_fields = []
    if push_fields:
        push = _rfm.push_enrichment(external_id, push_fields, db=db)
        if push.ok:
            pushed_fields = list(push_fields.keys())

    # Pull the authoritative record DOWN into the local row so the portal shows
    # the central name/details — not the old local values. Once linked, central
    # is the source of truth: for any field the admin pushed up, the API now
    # holds the local value, so re-reading keeps both sides consistent either
    # way. Without this the profile keeps rendering the stale local full_name.
    pulled_fields = []
    if _rfm.is_enabled(db) and _rfm.is_configured(db):
        fresh = _rfm.get_member(external_id, db=db)
        if fresh.ok and isinstance(fresh.data, dict):
            rec = fresh.data
            new_name = _rfm.fullname_from_member(rec)
            if new_name and new_name != member.full_name:
                member.full_name = new_name
                pulled_fields.append("full_name")
            new_email = (rec.get("email") or "").strip()
            if new_email and new_email != (member.email or ""):
                member.email = new_email
                pulled_fields.append("email")
            new_phone = _rfm._clean_phone_for_display(rec.get("phone"))
            if new_phone and new_phone != (member.phone or ""):
                member.phone = new_phone
                pulled_fields.append("phone")
            new_addr = _rfm.address_from_member(rec)
            if new_addr and new_addr != (member.address or ""):
                member.address = new_addr
                pulled_fields.append("address")
            member.external_synced_at = _dt.utcnow()

    _log_admin_action(
        request, db, "rfm_sync_manual_match", "member", member.id,
        f"Manually matched {member.full_name} -> external {external_id}"
        + (f" (pushed to API: {', '.join(pushed_fields)})" if pushed_fields else "")
        + (f" (pulled from API: {', '.join(pulled_fields)})" if pulled_fields else ""),
    )
    db.commit()
    # Newly linked → welcome them so they know they can sign in now.
    if not was_linked:
        _send_member_linked_welcome(member, db)
    return {
        "success": True,
        "member_id": member.id,
        "external_member_id": external_id,
        "pushed_fields": pushed_fields,
        "pulled_fields": pulled_fields,
        "full_name": member.full_name,
    }


def _resolve_default_assembly_id(db: Session) -> Optional[str]:
    """Best-effort assembly UUID resolver for 'create new in API' flows:
      1. RFM_ASSEMBLY_ID env var or Settings entry
      2. external_assembly_id of any locally-matched member (we already store
         this when matching, so as long as one member is matched we know it)
      3. First assembly returned by the API (works when the service key is
         scoped to a single assembly — the common production setup)
    Returns the UUID string, or None if all three fall through."""
    import os as _os
    raw = _os.getenv("RFM_ASSEMBLY_ID")
    if raw:
        return raw.strip()

    from models import Settings as _Settings
    s = db.query(_Settings).filter(_Settings.key == "rfm_assembly_id").first()
    if s and s.value:
        return s.value.strip()

    # From any matched local member
    m = (
        db.query(Member)
        .filter(Member.external_assembly_id.isnot(None))
        .order_by(Member.external_synced_at.desc().nullslast() if hasattr(Member.external_synced_at, "desc") else Member.id.desc())
        .first()
    )
    if m and m.external_assembly_id:
        return str(m.external_assembly_id)

    # Last resort — call the API
    if _rfm.is_enabled(db) and _rfm.is_configured(db):
        result = _rfm.list_assemblies(db=db)
        if result.ok and result.data:
            data = result.data
            if isinstance(data, dict):
                data = data.get("data") or []
            if isinstance(data, list) and data:
                return str(data[0].get("id"))
    return None


@router.post("/admin/rfm-sync/create-from-local")
def admin_rfm_sync_create_from_local(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Push a local-only member up to the central database, then link the
    local member to the new external record.

    Used when a member exists in the portal but not in rfm-database (orphan
    where no manual search candidate is right either). The admin reviews/
    edits the derived first/last/phone/email in the UI panel and confirms.

    Body:
      {
        member_id:   int (required) — the local member to push,
        first_name:  str (required),
        last_name:   str (required),
        phone:       str (optional),
        email:       str (optional),
        physical_address: str (optional),
      }"""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured (URL/key missing)")

    try:
        member_id = int(data["member_id"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="member_id required")

    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    first_name = str(data.get("first_name") or "").strip()
    last_name = str(data.get("last_name") or "").strip()
    if not first_name or not last_name:
        raise HTTPException(status_code=400, detail="first_name and last_name required")

    assembly_id = data.get("assembly_id") or _resolve_default_assembly_id(db)
    if not assembly_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "Could not determine the assembly UUID to create this member under. "
                "Set the RFM_ASSEMBLY_ID env var, or match at least one existing member first."
            ),
        )

    # Validate optional fields with the same rules we use for enrichment
    payload = {
        "assembly_id": str(assembly_id),
        "first_name": first_name,
        "last_name": last_name,
    }
    raw_phone = (data.get("phone") or "").strip()
    if raw_phone:
        canonical = _rfm.to_sa_canonical_mobile(raw_phone)
        if canonical:
            payload["phone"] = canonical
    raw_email = (data.get("email") or "").strip()
    if raw_email and "@" in raw_email and "." in raw_email.split("@")[-1]:
        payload["email"] = raw_email
    raw_address = (data.get("physical_address") or "").strip()
    if raw_address:
        payload["physical_address"] = raw_address

    # Push it
    result = _rfm.create_member(payload, db=db)
    if not result.ok:
        raise HTTPException(status_code=502, detail=result.error or "Failed to create in central database")

    # Unwrap the new record
    new_record = result.data
    if isinstance(new_record, dict) and "data" in new_record:
        new_record = new_record["data"]
    new_id = (new_record or {}).get("id")
    if not new_id:
        raise HTTPException(status_code=502, detail="Central database did not return a new member id")

    # Link it locally
    from datetime import datetime as _dt
    member.external_member_id = str(new_id)
    member.external_assembly_id = str(assembly_id)
    member.external_match_status = "manual"
    member.external_synced_at = _dt.utcnow()
    db.commit()

    _log_admin_action(
        request, db, "rfm_sync_create_in_api", "member", member.id,
        f"Created {member.full_name} in central database (external id {new_id})",
    )
    db.commit()

    return {
        "success": True,
        "member_id": member.id,
        "external_member_id": str(new_id),
        "assembly_id": str(assembly_id),
        "pushed_fields": list(payload.keys()),
    }


@router.get("/admin/members/external-search")
def admin_members_external_search(
    request: Request,
    q: str = Query(..., min_length=2, description="Name or phone search query"),
    db: Session = Depends(get_db),
):
    """Search the central rfm-database for members the admin can import into
    the local portal. Excludes anyone already linked locally (their
    external_member_id matches an existing local row) so we don't show
    duplicates. Used by the admin Members page to surface central-only
    matches alongside local search results."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        return {"enabled": False, "results": []}
    if not _rfm.is_configured(db):
        return {"enabled": True, "configured": False, "results": []}

    # Search by each significant token of the query (matches the auto-matcher
    # behaviour — phone or name substring matches per-field on the API).
    tokens = _rfm._significant_name_tokens(q)
    # Phone-only searches (digits) get added as-is too
    phone_norm = _rfm.normalise_phone(q)
    if phone_norm and len(phone_norm) >= 6 and phone_norm not in tokens:
        tokens.append(phone_norm)
    if not tokens:
        tokens = [q.strip()]

    seen_ids = set()
    raw_results = []
    for token in tokens:
        api_result = _rfm.search_members(search=token, page=1, size=50, db=db)
        if not api_result.ok or not api_result.data:
            continue
        items = api_result.data
        if isinstance(items, dict):
            items = items.get("data") or []
        for item in items:
            ext_id = item.get("id")
            if ext_id and ext_id not in seen_ids:
                seen_ids.add(ext_id)
                raw_results.append(item)

    # Drop ones already imported locally
    if seen_ids:
        already_linked = {
            row[0] for row in db.query(Member.external_member_id)
            .filter(Member.external_member_id.in_(list(seen_ids))).all()
        }
    else:
        already_linked = set()

    results = []
    for item in raw_results:
        if item.get("id") in already_linked:
            continue
        results.append(_rfm._score_and_strip(item, _rfm.name_match_score(q, item)))
    # Sort: best name-score first, then alphabetical
    results.sort(key=lambda r: (-r.get("_score", 0), (r.get("full_name") or "").lower()))

    return {
        "enabled": True,
        "configured": True,
        "query": q,
        "count": len(results),
        "results": results,
    }


@router.get("/admin/members/directory-search")
def admin_members_directory_search(
    request: Request,
    q: str = Query(..., min_length=2, description="Name or phone search query"),
    db: Session = Depends(get_db),
):
    """Live search of the central rfm-database member directory.

    Unlike /external-search, this does NOT exclude members already linked
    locally — it's the directory used by "add/assign a member" pickers
    (home-church add, one-off preacher, etc.) where you want to find ANY
    member regardless of portal status. Returns each member's
    external_member_id so callers attach by central UUID, never a local id.
    """
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        return {"enabled": False, "configured": False, "query": q, "results": []}
    if not _rfm.is_configured(db):
        return {"enabled": True, "configured": False, "query": q, "results": []}

    tokens = _rfm._significant_name_tokens(q)
    phone_norm = _rfm.normalise_phone(q)
    if phone_norm and len(phone_norm) >= 6 and phone_norm not in tokens:
        tokens.append(phone_norm)
    if not tokens:
        tokens = [q.strip()]

    seen: set = set()
    results: list = []
    for token in tokens:
        r = _rfm.search_members(search=token, page=1, size=50, db=db)
        if not r.ok or not r.data:
            continue
        items = r.data if isinstance(r.data, list) else (r.data.get("data") or [])
        for item in items:
            ext_id = item.get("id")
            if not ext_id or ext_id in seen:
                continue
            seen.add(ext_id)
            results.append({
                "external_member_id": ext_id,
                "full_name": _rfm.fullname_from_member(item),
                "phone": item.get("phone") or item.get("mobile") or "",
                "email": item.get("email") or "",
                "address": _rfm.address_from_member(item),
                "_score": _rfm.name_match_score(q, item),
            })

    results.sort(key=lambda r: (-r.get("_score", 0), (r.get("full_name") or "").lower()))
    return {
        "enabled": True,
        "configured": True,
        "query": q,
        "count": len(results),
        "results": results,
    }


def _create_local_member_from_external(db: Session, external_id: str, phone_override: str = None) -> Member:
    """Fetch a central member record and create the local mirror row for it.

    Shared by the import and resolve endpoints so both build the local row
    the same way. Caller is responsible for having already checked that no
    local row links to this external_id.
    """
    api_result = _rfm.get_member(external_id, db=db)
    if not api_result.ok or not isinstance(api_result.data, dict):
        raise HTTPException(
            status_code=502,
            detail=api_result.error or "Could not fetch central member record",
        )
    rec = api_result.data

    full_name = _rfm.fullname_from_member(rec) or "Unknown"
    central_phone = _rfm._clean_phone_for_display(rec.get("phone"))
    override = (phone_override or "").strip()
    if override:
        phone = _rfm.to_sa_canonical_mobile(override) or override
    else:
        phone = central_phone
    if not phone:
        raise HTTPException(
            status_code=400,
            detail="Central record has no phone — provide one in the request body",
        )

    from datetime import datetime as _dt
    member = Member(
        full_name=full_name,
        phone=phone,
        email=(rec.get("email") or "").strip() or "",
        address=_rfm.address_from_member(rec) or "",
        is_active=True,
        external_member_id=external_id,
        external_assembly_id=rec.get("assembly_id"),
        external_match_status="manual",
        external_synced_at=_dt.utcnow(),
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


@router.post("/admin/members/resolve-from-external")
def admin_members_resolve_from_external(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Find-or-create the local member row for a central rfm-database member.

    Pickers that must end up with a LOCAL member id (service manager,
    created_by, anything with an FK to members.id) call this after the admin
    picks someone from the central directory. rfm-database stays the source
    of truth for who the person is; the local row is just the mirror that
    satisfies the foreign key — the same pattern church-manager uses for
    assemblies.

    Unlike /import-from-external this is idempotent: an already-linked
    member resolves to their existing local row instead of 409-ing, which is
    what a picker needs since the directory lists linked and unlinked people
    alike.

    Body: external_member_id (required), phone (optional override)
    Returns: {member_id, external_member_id, full_name, created}
    """
    _require_committee_or_admin(request, db)

    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured")

    external_id = (data.get("external_member_id") or "").strip()
    if not external_id:
        raise HTTPException(status_code=400, detail="external_member_id required")

    existing = db.query(Member).filter(Member.external_member_id == external_id).first()
    if existing:
        return {
            "member_id": existing.id,
            "external_member_id": external_id,
            "full_name": existing.full_name,
            "created": False,
        }

    member = _create_local_member_from_external(db, external_id, data.get("phone"))
    _log_admin_action(
        request, db, "resolve_member_from_external", "member", member.id,
        f"Linked {member.full_name} from central database (external {external_id})",
    )
    db.commit()
    return {
        "member_id": member.id,
        "external_member_id": external_id,
        "full_name": member.full_name,
        "created": True,
    }


@router.post("/admin/members/import-from-external")
def admin_members_import_from_external(
    request: Request,
    data: dict = Body(...),
    db: Session = Depends(get_db),
):
    """Import a member from the central database into the local portal,
    optionally assigning them to a department in the same call.

    Body:
      external_member_id: UUID (required) — the central record to import
      department_id:      int (optional) — if set, assign immediately
      phone:              str (optional) — required when central record has
                                           no phone (local schema requires it)

    Behaviour:
      * Refuses if a local row already links to this external_id (use the
        admin Members page to find the existing one and assign there)
      * Pulls the central record fresh
      * Builds local fields: full_name from first+last, phone from central
        (canonicalised) or override, email/address joined
      * Creates the local Member with status='approved' source='admin' and
        the link pre-populated
      * If department_id given, creates an approved MemberDepartment row
    """
    actor = _require_committee_or_admin(request, db)

    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured")

    external_id = (data.get("external_member_id") or "").strip()
    if not external_id:
        raise HTTPException(status_code=400, detail="external_member_id required")

    # Reject duplicate links
    existing = db.query(Member).filter(Member.external_member_id == external_id).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Already imported as local member id {existing.id} ({existing.full_name})",
        )

    member = _create_local_member_from_external(db, external_id, data.get("phone"))

    assigned_department = None
    department_id = data.get("department_id")
    if department_id:
        try:
            department_id_int = int(department_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="department_id must be an integer")
        dept = db.query(Department).options(joinedload(Department.category)).filter(
            Department.id == department_id_int
        ).first()
        if not dept:
            # Don't roll back the import — admin can assign later
            assigned_department = {"error": "Department not found, member imported without assignment"}
        else:
            md = MemberDepartment(
                member_id=member.id,
                department_id=dept.id,
                status="approved",
                source="admin",
                status_changed_at=_dt.utcnow(),
            )
            db.add(md)
            db.commit()
            assigned_department = {"id": dept.id, "name": dept.name}

    _log_admin_action(
        request, db, "import_member_from_external", "member", member.id,
        f"Imported {member.full_name} from central database (external {external_id})"
        + (f"; assigned to {assigned_department['name']}" if assigned_department and assigned_department.get('name') else ""),
    )
    db.commit()

    return {
        "success": True,
        "member_id": member.id,
        "external_member_id": external_id,
        "assigned_department": assigned_department,
    }


@router.post("/admin/rfm-sync/memberships/sync-all")
def admin_rfm_sync_memberships_all(request: Request, db: Session = Depends(get_db)):
    """Push every locally-linked member's approved department assignments
    to the central API. Idempotent — safe to run as many times as needed.
    Members not yet linked, and assignments to departments not yet linked,
    are silently skipped (with counts surfaced in the summary)."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured")

    summary = {
        "members_scanned": 0,
        "members_synced": 0,
        "members_unlinked": 0,
        "members_no_changes": 0,
        "errors": 0,
        "total_assignments_pushed": 0,
        "skipped_unlinked_depts": 0,
    }
    errors_sample = []

    # Only members with an external_member_id can be synced; others are orphans
    # and must be matched / imported first via the rfm-sync UI.
    linked_members = db.query(Member).filter(Member.external_member_id.isnot(None)).all()
    summary["members_scanned"] = len(linked_members)

    for m in linked_members:
        result = _sync_member_departments_to_central(m.id, db)
        if not result["attempted"]:
            summary["members_unlinked"] += 1
            continue
        if result["ok"]:
            summary["members_synced"] += 1
            summary["total_assignments_pushed"] += result["department_count"]
            summary["skipped_unlinked_depts"] += result["skipped_unlinked"]
        else:
            summary["errors"] += 1
            if len(errors_sample) < 5:
                errors_sample.append({
                    "member_id": m.id,
                    "name": m.full_name,
                    "error": result["error"],
                })

    # Members who weren't linked don't count as errors — they're just not
    # ready yet (need to go through the matcher first).
    summary["members_unlinked"] = summary["members_scanned"] - summary["members_synced"] - summary["errors"]

    _log_admin_action(
        request, db, "rfm_sync_memberships", "members", None,
        f"Synced {summary['members_synced']}/{summary['members_scanned']} members "
        f"({summary['total_assignments_pushed']} dept assignments pushed, "
        f"{summary['errors']} errors, {summary['skipped_unlinked_depts']} dept(s) not yet linked)",
    )
    db.commit()

    return {"summary": summary, "errors_sample": errors_sample}


@router.post("/admin/rfm-sync/departments/sync-all")
def admin_rfm_sync_departments_all(request: Request, db: Session = Depends(get_db)):
    """Push every local department up to the central database, linking by
    name where the central record already exists. Idempotent — running twice
    is safe; already-linked departments are skipped."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured")

    summary = {"linked": 0, "created": 0, "errors": 0, "skipped": 0}
    errors_sample = []

    departments = db.query(Department).all()
    for d in departments:
        if d.external_department_id:
            summary["skipped"] += 1
            continue
        result = _push_department_to_central(d, request, db, action="create")
        if result["ok"]:
            if "created" in result["fields"]:
                summary["created"] += 1
            else:
                summary["linked"] += 1
        else:
            summary["errors"] += 1
            if len(errors_sample) < 5:
                errors_sample.append({"department_id": d.id, "name": d.name, "error": result["error"]})

    _log_admin_action(
        request, db, "rfm_sync_departments", "departments", None,
        f"Linked {summary['linked']}, created {summary['created']}, "
        f"skipped {summary['skipped']}, errors {summary['errors']}",
    )
    db.commit()
    return {"summary": summary, "errors_sample": errors_sample, "scanned": len(departments)}


@router.post("/admin/rfm-sync/home-churches/sync-all")
def admin_rfm_sync_home_churches_all(request: Request, db: Session = Depends(get_db)):
    """Push every local home church up to the central database. Idempotent —
    already-linked rows are refreshed (PUT) so updates flow up too."""
    _require_committee_or_admin(request, db)
    if not _rfm.is_enabled(db):
        raise HTTPException(status_code=400, detail="rfm-db integration is disabled")
    if not _rfm.is_configured(db):
        raise HTTPException(status_code=400, detail="rfm-db API not configured")

    summary = {"linked": 0, "created": 0, "updated": 0, "errors": 0, "skipped": 0}
    errors_sample = []

    rows = db.query(HomeChurch).all()
    for hc in rows:
        action = "update" if hc.external_home_church_id else "create"
        result = _push_home_church_to_central(hc, request, db, action=action)
        if result["ok"]:
            if "created" in result["fields"]:
                summary["created"] += 1
            elif "linked-by-name" in result["fields"]:
                summary["linked"] += 1
            else:
                summary["updated"] += 1
        elif not result["attempted"]:
            summary["skipped"] += 1
        else:
            summary["errors"] += 1
            if len(errors_sample) < 5:
                errors_sample.append({"home_church_id": hc.id, "name": hc.name, "error": result["error"]})

    _log_admin_action(
        request, db, "rfm_sync_home_churches", "home_churches", None,
        f"Linked {summary['linked']}, created {summary['created']}, "
        f"updated {summary['updated']}, skipped {summary['skipped']}, errors {summary['errors']}",
    )
    db.commit()
    return {"summary": summary, "errors_sample": errors_sample, "scanned": len(rows)}


@router.post("/admin/rfm-sync/unlink")
def admin_rfm_sync_unlink(request: Request, data: dict = Body(...), db: Session = Depends(get_db)):
    """Remove the link for a local member; resets to pending."""
    _require_committee_or_admin(request, db)
    try:
        member_id = int(data["member_id"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="member_id required")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    member.external_member_id = None
    member.external_match_status = None
    member.external_synced_at = None
    member.external_assembly_id = None
    db.commit()
    _log_admin_action(
        request, db, "rfm_sync_unlink", "member", member.id,
        f"Unlinked {member.full_name} from external database",
    )
    db.commit()
    return {"success": True}


# ============ SURVEYS ============
#
# Permission model
#   - admin (admin_session cookie)              -> full control of all surveys + creator allowlist
#   - member with can_create_surveys=True       -> CRUD their OWN surveys, view their OWN responses
#   - public (no auth)                          -> view active survey by slug, submit one response
#
# Anonymity guarantee
#   When survey.is_anonymous is True, the response endpoint NEVER stores
#   respondent_member_id and NEVER stores respondent_name. Server-side enforced.

VALID_QUESTION_TYPES = {"text", "long_text", "single_choice", "multi_choice", "rating", "yes_no"}


def _is_admin(request: Request) -> bool:
    from routers.pages import is_authenticated
    return is_authenticated(request)


def _current_member(request: Request, db: Session) -> Optional[Member]:
    from routers.pages import get_current_member
    return get_current_member(request, db)


def _can_manage_survey(request: Request, db: Session, survey: Survey) -> bool:
    if _is_admin(request):
        return True
    member = _current_member(request, db)
    if not member or not getattr(member, "can_create_surveys", False):
        return False
    return survey.created_by_member_id == member.id


def _generate_survey_slug(db: Session) -> str:
    """Short, URL-safe, unguessable slug. Re-tries on the (extremely rare) collision."""
    import secrets
    for _ in range(5):
        slug = secrets.token_urlsafe(8).replace("_", "").replace("-", "")[:12].lower()
        if not slug:
            continue
        exists = db.query(Survey).filter(Survey.slug == slug).first()
        if not exists:
            return slug
    # Last-resort fallback
    return uuid.uuid4().hex[:12]


def _serialize_question(q: SurveyQuestion, *, include_answers: bool = False) -> dict:
    options = []
    if q.options:
        try:
            options = json.loads(q.options) or []
        except (ValueError, TypeError):
            options = []
    return {
        "id": q.id,
        "position": q.position,
        "question_text": q.question_text,
        "question_type": q.question_type,
        "options": options,
        "required": bool(q.required),
    }


def _serialize_survey(s: Survey, *, include_questions: bool = True, include_counts: bool = False, db: Session = None) -> dict:
    out = {
        "id": s.id,
        "title": s.title,
        "description": s.description or "",
        "slug": s.slug,
        "is_anonymous": bool(s.is_anonymous),
        "is_active": bool(s.is_active),
        "allow_multiple_responses": bool(getattr(s, "allow_multiple_responses", False)),
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "closed_at": s.closed_at.isoformat() if s.closed_at else None,
        "created_by": {
            "id": s.created_by.id,
            "full_name": s.created_by.full_name,
        } if s.created_by else None,
    }
    if include_questions:
        out["questions"] = [_serialize_question(q) for q in sorted(s.questions, key=lambda x: x.position)]
    if include_counts and db is not None:
        out["response_count"] = db.query(SurveyResponse).filter(SurveyResponse.survey_id == s.id).count()
    return out


def _validate_question_payload(q: dict) -> Tuple[Optional[dict], Optional[str]]:
    """Returns (clean_dict, error). clean_dict has fields ready for the model."""
    text = (q.get("question_text") or "").strip()
    qtype = (q.get("question_type") or "").strip()
    if not text:
        return None, "Question text is required"
    if qtype not in VALID_QUESTION_TYPES:
        return None, f"Unknown question type: {qtype}"
    options = q.get("options") or []
    if qtype in ("single_choice", "multi_choice"):
        clean_opts = [str(o).strip() for o in options if str(o).strip()]
        if len(clean_opts) < 2:
            return None, f"'{text[:40]}': choice questions need at least 2 options"
        options_json = json.dumps(clean_opts)
    else:
        options_json = None
    return {
        "question_text": text,
        "question_type": qtype,
        "options": options_json,
        "required": bool(q.get("required", False)),
    }, None


@router.get("/surveys")
def list_surveys(request: Request, db: Session = Depends(get_db)):
    """List surveys: admin sees all, creators see their own."""
    if _is_admin(request):
        rows = db.query(Survey).options(joinedload(Survey.created_by)).order_by(Survey.created_at.desc()).all()
        scope = "admin"
    else:
        member = _current_member(request, db)
        if not member or not getattr(member, "can_create_surveys", False):
            raise HTTPException(status_code=403, detail="You don't have permission to manage surveys")
        rows = (
            db.query(Survey)
            .options(joinedload(Survey.created_by))
            .filter(Survey.created_by_member_id == member.id)
            .order_by(Survey.created_at.desc())
            .all()
        )
        scope = "creator"
    return {
        "scope": scope,
        "surveys": [_serialize_survey(s, include_questions=False, include_counts=True, db=db) for s in rows],
    }


@router.post("/surveys")
def create_survey(payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Create a survey. Admin or any member with can_create_surveys."""
    creator_member_id = None
    if _is_admin(request):
        from routers.pages import get_admin_identity
        identity = get_admin_identity(request)
        creator_member_id = (identity or {}).get("member_id")
    else:
        member = _current_member(request, db)
        if not member or not getattr(member, "can_create_surveys", False):
            raise HTTPException(status_code=403, detail="You don't have permission to create surveys")
        creator_member_id = member.id

    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")

    questions_payload = payload.get("questions") or []
    if not isinstance(questions_payload, list) or len(questions_payload) == 0:
        raise HTTPException(status_code=400, detail="At least one question is required")

    # Validate questions before any DB writes
    cleaned: List[dict] = []
    for q in questions_payload:
        clean, err = _validate_question_payload(q)
        if err:
            raise HTTPException(status_code=400, detail=err)
        cleaned.append(clean)

    survey = Survey(
        title=title[:300],
        description=(payload.get("description") or "").strip() or None,
        slug=_generate_survey_slug(db),
        is_anonymous=bool(payload.get("is_anonymous", True)),
        is_active=bool(payload.get("is_active", True)),
        allow_multiple_responses=bool(payload.get("allow_multiple_responses", False)),
        created_by_member_id=creator_member_id,
    )
    db.add(survey)
    db.flush()
    for idx, c in enumerate(cleaned):
        db.add(SurveyQuestion(
            survey_id=survey.id,
            position=idx,
            question_text=c["question_text"],
            question_type=c["question_type"],
            options=c["options"],
            required=c["required"],
        ))
    db.commit()
    db.refresh(survey)
    return _serialize_survey(survey, include_questions=True)


@router.get("/surveys/{survey_id}")
def get_survey(survey_id: int, request: Request, db: Session = Depends(get_db)):
    survey = db.query(Survey).options(joinedload(Survey.created_by)).filter(Survey.id == survey_id).first()
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")
    return _serialize_survey(survey, include_questions=True, include_counts=True, db=db)


@router.put("/surveys/{survey_id}")
def update_survey(survey_id: int, payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    survey = db.query(Survey).filter(Survey.id == survey_id).first()
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")

    # Top-level fields
    if "title" in payload:
        title = (payload.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")
        survey.title = title[:300]
    if "description" in payload:
        survey.description = (payload.get("description") or "").strip() or None
    if "is_anonymous" in payload:
        # Once responses exist, lock the anonymity setting to preserve guarantees.
        existing_response_count = db.query(SurveyResponse).filter(SurveyResponse.survey_id == survey.id).count()
        if existing_response_count > 0 and bool(payload["is_anonymous"]) != bool(survey.is_anonymous):
            raise HTTPException(status_code=400, detail="Cannot change anonymity after responses have been collected")
        survey.is_anonymous = bool(payload["is_anonymous"])
    if "is_active" in payload:
        survey.is_active = bool(payload["is_active"])
        survey.closed_at = None if survey.is_active else datetime.utcnow()
    if "allow_multiple_responses" in payload:
        survey.allow_multiple_responses = bool(payload["allow_multiple_responses"])

    # Questions: full replace if provided
    if "questions" in payload:
        questions_payload = payload.get("questions") or []
        if not isinstance(questions_payload, list) or len(questions_payload) == 0:
            raise HTTPException(status_code=400, detail="At least one question is required")
        cleaned: List[dict] = []
        for q in questions_payload:
            clean, err = _validate_question_payload(q)
            if err:
                raise HTTPException(status_code=400, detail=err)
            cleaned.append(clean)
        # If responses already exist, we keep historical questions intact by
        # blocking question edits — first iteration: keep it simple.
        existing_response_count = db.query(SurveyResponse).filter(SurveyResponse.survey_id == survey.id).count()
        if existing_response_count > 0:
            raise HTTPException(status_code=400, detail="Cannot edit questions after responses have been collected")
        # wipe & recreate
        db.query(SurveyQuestion).filter(SurveyQuestion.survey_id == survey.id).delete()
        for idx, c in enumerate(cleaned):
            db.add(SurveyQuestion(
                survey_id=survey.id,
                position=idx,
                question_text=c["question_text"],
                question_type=c["question_type"],
                options=c["options"],
                required=c["required"],
            ))

    db.commit()
    db.refresh(survey)
    return _serialize_survey(survey, include_questions=True, include_counts=True, db=db)


@router.delete("/surveys/{survey_id}")
def delete_survey(survey_id: int, request: Request, db: Session = Depends(get_db)):
    survey = db.query(Survey).filter(Survey.id == survey_id).first()
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")
    db.delete(survey)
    db.commit()
    return {"success": True}


@router.get("/surveys/{survey_id}/responses")
def get_survey_responses(survey_id: int, request: Request, db: Session = Depends(get_db)):
    survey = (
        db.query(Survey)
        .options(joinedload(Survey.questions))
        .filter(Survey.id == survey_id)
        .first()
    )
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")

    responses = (
        db.query(SurveyResponse)
        .options(joinedload(SurveyResponse.answers))
        .filter(SurveyResponse.survey_id == survey_id)
        .order_by(SurveyResponse.submitted_at.desc())
        .all()
    )

    questions_sorted = sorted(survey.questions, key=lambda q: q.position)
    q_lookup = {q.id: q for q in questions_sorted}

    rows = []
    for r in responses:
        answers_by_q = {}
        for a in r.answers:
            opts = []
            if a.answer_options:
                try:
                    opts = json.loads(a.answer_options) or []
                except (ValueError, TypeError):
                    opts = []
            answers_by_q[a.question_id] = {
                "answer_text": a.answer_text or "",
                "answer_options": opts,
            }
        rows.append({
            "id": r.id,
            "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
            # NEVER include identity for anonymous surveys
            "respondent_name": (r.respondent_name if not survey.is_anonymous else None),
            "answers": answers_by_q,
        })

    # Per-question summary stats (counts for choice/yes_no/rating, sample texts otherwise)
    summaries = []
    for q in questions_sorted:
        qsum: dict = {"question_id": q.id, "question_text": q.question_text, "question_type": q.question_type}
        if q.question_type in ("single_choice", "yes_no", "rating"):
            counts: dict = {}
            for r in responses:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_text:
                    counts[a.answer_text] = counts.get(a.answer_text, 0) + 1
            qsum["counts"] = counts
        elif q.question_type == "multi_choice":
            counts = {}
            for r in responses:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_options:
                    try:
                        for opt in json.loads(a.answer_options) or []:
                            counts[opt] = counts.get(opt, 0) + 1
                    except (ValueError, TypeError):
                        pass
            qsum["counts"] = counts
        else:
            samples = []
            for r in responses[:50]:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_text:
                    samples.append(a.answer_text)
            qsum["samples"] = samples
        summaries.append(qsum)

    return {
        "survey": _serialize_survey(survey, include_questions=True, include_counts=False),
        "is_anonymous": bool(survey.is_anonymous),
        "responses": rows,
        "summaries": summaries,
        "total": len(responses),
    }


# --- Public endpoints ---

@router.get("/surveys/public/{slug}")
def get_public_survey(slug: str, db: Session = Depends(get_db)):
    """Return survey + questions for the public response page."""
    survey = db.query(Survey).filter(Survey.slug == slug).first()
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not survey.is_active:
        return {
            "closed": True,
            "title": survey.title,
            "description": survey.description or "",
            "is_anonymous": bool(survey.is_anonymous),
        }
    return {
        "closed": False,
        "id": survey.id,
        "title": survey.title,
        "description": survey.description or "",
        "is_anonymous": bool(survey.is_anonymous),
        "allow_multiple_responses": bool(getattr(survey, "allow_multiple_responses", False)),
        "questions": [_serialize_question(q) for q in sorted(survey.questions, key=lambda x: x.position)],
    }


@router.post("/surveys/public/{slug}/respond")
def submit_public_response(slug: str, payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Public response submission. Anonymity is enforced server-side."""
    survey = (
        db.query(Survey)
        .options(joinedload(Survey.questions))
        .filter(Survey.slug == slug)
        .first()
    )
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not survey.is_active:
        raise HTTPException(status_code=400, detail="This survey is closed")

    answers_payload = payload.get("answers") or {}  # { question_id: {answer_text?, answer_options?} }
    if not isinstance(answers_payload, dict):
        raise HTTPException(status_code=400, detail="Invalid answers payload")

    questions_by_id = {q.id: q for q in survey.questions}

    # Validate required + structure
    for q in survey.questions:
        a = answers_payload.get(str(q.id)) or answers_payload.get(q.id) or {}
        text = (a.get("answer_text") or "").strip() if isinstance(a, dict) else ""
        opts = a.get("answer_options") if isinstance(a, dict) else None
        has_value = bool(text) or (isinstance(opts, list) and len(opts) > 0)
        if q.required and not has_value:
            raise HTTPException(status_code=400, detail=f"'{q.question_text[:60]}' is required")
        if q.question_type in ("single_choice", "yes_no", "rating") and text:
            # accept anything for text in 'rating' (numeric string)
            if q.question_type in ("single_choice",):
                allowed = []
                try:
                    allowed = json.loads(q.options) if q.options else []
                except (ValueError, TypeError):
                    allowed = []
                if allowed and text not in allowed:
                    raise HTTPException(status_code=400, detail=f"Invalid choice for '{q.question_text[:60]}'")
        if q.question_type == "multi_choice" and isinstance(opts, list):
            try:
                allowed = json.loads(q.options) if q.options else []
            except (ValueError, TypeError):
                allowed = []
            for o in opts:
                if allowed and o not in allowed:
                    raise HTTPException(status_code=400, detail=f"Invalid option for '{q.question_text[:60]}'")

    # SERVER-ENFORCED ANONYMITY: ignore identity fields entirely if anonymous.
    respondent_member_id = None
    respondent_name = None
    if not survey.is_anonymous:
        # Allow optional self-identification on non-anonymous surveys.
        member = _current_member(request, db)
        if member:
            respondent_member_id = member.id
            respondent_name = member.full_name
        else:
            # accept a name string from the form (no auth)
            name = (payload.get("respondent_name") or "").strip()
            respondent_name = name[:200] if name else None

    response = SurveyResponse(
        survey_id=survey.id,
        respondent_member_id=respondent_member_id,
        respondent_name=respondent_name,
    )
    db.add(response)
    db.flush()

    for q in survey.questions:
        a = answers_payload.get(str(q.id)) or answers_payload.get(q.id) or {}
        text = (a.get("answer_text") or "").strip() if isinstance(a, dict) else ""
        opts = a.get("answer_options") if isinstance(a, dict) else None
        opts_json = None
        if isinstance(opts, list) and opts:
            cleaned_opts = [str(o) for o in opts]
            opts_json = json.dumps(cleaned_opts)
        if not text and not opts_json:
            continue
        db.add(SurveyAnswer(
            response_id=response.id,
            question_id=q.id,
            answer_text=text or None,
            answer_options=opts_json,
        ))

    db.commit()
    return {"success": True}


# --- Admin: manage who can create surveys ---

@router.delete("/surveys/{survey_id}/responses/{response_id}")
def delete_survey_response(survey_id: int, response_id: int, request: Request, db: Session = Depends(get_db)):
    """Delete a single response. Admin or the survey creator only."""
    survey = db.query(Survey).filter(Survey.id == survey_id).first()
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")
    resp = (
        db.query(SurveyResponse)
        .filter(SurveyResponse.id == response_id, SurveyResponse.survey_id == survey_id)
        .first()
    )
    if not resp:
        raise HTTPException(status_code=404, detail="Response not found")
    db.delete(resp)
    db.commit()
    return {"success": True}


@router.delete("/surveys/{survey_id}/responses")
def delete_all_survey_responses(survey_id: int, request: Request, db: Session = Depends(get_db)):
    """Wipe every response on a survey (keeps the survey & its questions)."""
    survey = db.query(Survey).filter(Survey.id == survey_id).first()
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")
    deleted = db.query(SurveyResponse).filter(SurveyResponse.survey_id == survey_id).delete()
    db.commit()
    return {"success": True, "deleted": deleted}


@router.get("/surveys/{survey_id}/export.pdf")
def export_survey_responses_pdf(survey_id: int, request: Request, db: Session = Depends(get_db)):
    """PDF export of all responses with per-question summaries.
    Uses ReportLab if available; falls back to a clean printable HTML otherwise."""
    survey = (
        db.query(Survey)
        .options(joinedload(Survey.questions))
        .filter(Survey.id == survey_id)
        .first()
    )
    if not survey:
        raise HTTPException(status_code=404, detail="Survey not found")
    if not _can_manage_survey(request, db, survey):
        raise HTTPException(status_code=403, detail="Not allowed")

    responses = (
        db.query(SurveyResponse)
        .options(joinedload(SurveyResponse.answers))
        .filter(SurveyResponse.survey_id == survey_id)
        .order_by(SurveyResponse.submitted_at.desc())
        .all()
    )
    questions_sorted = sorted(survey.questions, key=lambda q: q.position)

    # Build summaries
    summaries = []
    for q in questions_sorted:
        s = {"q": q, "counts": None, "samples": None}
        if q.question_type in ("single_choice", "yes_no", "rating"):
            counts: dict = {}
            for r in responses:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_text:
                    counts[a.answer_text] = counts.get(a.answer_text, 0) + 1
            s["counts"] = counts
        elif q.question_type == "multi_choice":
            counts = {}
            for r in responses:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_options:
                    try:
                        for opt in json.loads(a.answer_options) or []:
                            counts[opt] = counts.get(opt, 0) + 1
                    except (ValueError, TypeError):
                        pass
            s["counts"] = counts
        else:
            samples = []
            for r in responses:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_text:
                    samples.append(a.answer_text)
            s["samples"] = samples
        summaries.append(s)

    # Try ReportLab; otherwise fall back to a printable HTML page.
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib import colors
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
        )
    except Exception:
        # Fallback: HTML the browser can print to PDF.
        return _survey_pdf_html_fallback(survey, questions_sorted, summaries, responses)

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=18 * mm, bottomMargin=18 * mm,
        title=f"Survey: {survey.title}",
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=18, textColor=colors.HexColor("#4f46e5"), spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontSize=13, textColor=colors.HexColor("#1f2937"), spaceBefore=12, spaceAfter=4)
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=10, leading=13)
    small = ParagraphStyle("small", parent=styles["BodyText"], fontSize=8, textColor=colors.HexColor("#6b7280"))
    qstyle = ParagraphStyle("q", parent=styles["BodyText"], fontSize=11, textColor=colors.HexColor("#111827"), spaceBefore=8, spaceAfter=2, leading=14)

    flow = []
    flow.append(Paragraph(survey.title, h1))
    flow.append(Paragraph(
        f"{'Anonymous · ' if survey.is_anonymous else ''}"
        f"{len(responses)} response{'s' if len(responses) != 1 else ''} · "
        f"Created {survey.created_at.strftime('%d %b %Y') if survey.created_at else ''}",
        small,
    ))
    if survey.description:
        flow.append(Spacer(1, 4))
        flow.append(Paragraph(survey.description, body))

    # Summary section
    flow.append(Paragraph("Summary", h2))
    for s in summaries:
        q = s["q"]
        flow.append(Paragraph(f"<b>{q.question_text}</b> <font size=8 color='#6b7280'>({q.question_type.replace('_', ' ')})</font>", qstyle))
        if s["counts"] is not None:
            counts = s["counts"]
            total = sum(counts.values()) or 1
            rows = [["Option", "Count", "%"]]
            for opt, n in sorted(counts.items(), key=lambda kv: -kv[1]):
                rows.append([opt, str(n), f"{round((n / total) * 100)}%"])
            if len(rows) == 1:
                flow.append(Paragraph("<i>No answers yet.</i>", small))
            else:
                t = Table(rows, hAlign="LEFT", colWidths=[80 * mm, 25 * mm, 25 * mm])
                t.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2ff")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#3730a3")),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                    ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f9fafb")]),
                ]))
                flow.append(t)
        else:
            samples = s["samples"] or []
            if not samples:
                flow.append(Paragraph("<i>No answers yet.</i>", small))
            else:
                for txt in samples[:200]:
                    flow.append(Paragraph(f"• {txt}", body))

    # Per-response detail
    if responses:
        flow.append(PageBreak())
        flow.append(Paragraph("Individual responses", h2))
        for idx, r in enumerate(responses, 1):
            who = "Anonymous" if survey.is_anonymous else (r.respondent_name or "—")
            when = r.submitted_at.strftime("%d %b %Y %H:%M") if r.submitted_at else ""
            flow.append(Paragraph(f"<b>#{idx}</b> &nbsp; {who} &nbsp; <font color='#6b7280'>· {when}</font>", qstyle))
            for q in questions_sorted:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_options:
                    try:
                        ans = ", ".join(json.loads(a.answer_options) or [])
                    except (ValueError, TypeError):
                        ans = "—"
                elif a and a.answer_text:
                    ans = a.answer_text
                else:
                    ans = "—"
                flow.append(Paragraph(f"<font color='#6b7280'>{q.question_text}</font>", small))
                flow.append(Paragraph(ans, body))
            flow.append(Spacer(1, 6))

    doc.build(flow)
    buf.seek(0)
    safe_title = re.sub(r"[^A-Za-z0-9._-]+", "_", survey.title or "survey").strip("_") or "survey"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_title}_responses.pdf"'},
    )


def _survey_pdf_html_fallback(survey: Survey, questions_sorted: list, summaries: list, responses: list) -> Response:
    """Printable HTML fallback when ReportLab isn't installed.
    Browsers' Print-to-PDF produces a clean PDF from this."""
    from html import escape
    rows = []
    rows.append(f"<h1 style='color:#4f46e5;margin:0 0 4px 0'>{escape(survey.title)}</h1>")
    rows.append(f"<p style='color:#6b7280;margin:0 0 12px 0;font-size:12px'>"
                f"{'Anonymous · ' if survey.is_anonymous else ''}{len(responses)} response(s) · "
                f"Created {survey.created_at.strftime('%d %b %Y') if survey.created_at else ''}</p>")
    if survey.description:
        rows.append(f"<p>{escape(survey.description)}</p>")

    rows.append("<h2 style='margin-top:24px;color:#1f2937'>Summary</h2>")
    for s in summaries:
        q = s["q"]
        rows.append(f"<p style='margin:14px 0 4px 0'><b>{escape(q.question_text)}</b> "
                    f"<span style='font-size:11px;color:#6b7280'>({q.question_type.replace('_', ' ')})</span></p>")
        if s["counts"] is not None:
            counts = s["counts"]
            total = sum(counts.values()) or 1
            if not counts:
                rows.append("<p style='color:#9ca3af'><i>No answers yet.</i></p>")
            else:
                rows.append("<table border='1' cellspacing='0' cellpadding='6' style='border-collapse:collapse;font-size:12px;width:100%;border-color:#e5e7eb'>")
                rows.append("<tr style='background:#eef2ff;color:#3730a3'><th align='left'>Option</th><th>Count</th><th>%</th></tr>")
                for opt, n in sorted(counts.items(), key=lambda kv: -kv[1]):
                    rows.append(f"<tr><td>{escape(opt)}</td><td align='center'>{n}</td><td align='center'>{round((n / total) * 100)}%</td></tr>")
                rows.append("</table>")
        else:
            samples = s["samples"] or []
            if not samples:
                rows.append("<p style='color:#9ca3af'><i>No answers yet.</i></p>")
            else:
                rows.append("<ul>" + "".join(f"<li>{escape(t)}</li>" for t in samples[:200]) + "</ul>")

    if responses:
        rows.append("<h2 style='margin-top:24px;color:#1f2937;page-break-before:always'>Individual responses</h2>")
        for idx, r in enumerate(responses, 1):
            who = "Anonymous" if survey.is_anonymous else (r.respondent_name or "—")
            when = r.submitted_at.strftime("%d %b %Y %H:%M") if r.submitted_at else ""
            rows.append(f"<div style='margin-top:12px'><b>#{idx}</b> &nbsp; {escape(who)} "
                        f"<span style='color:#6b7280'>· {when}</span></div>")
            for q in questions_sorted:
                a = next((x for x in r.answers if x.question_id == q.id), None)
                if a and a.answer_options:
                    try:
                        ans = ", ".join(json.loads(a.answer_options) or [])
                    except (ValueError, TypeError):
                        ans = "—"
                elif a and a.answer_text:
                    ans = a.answer_text
                else:
                    ans = "—"
                rows.append(f"<p style='margin:6px 0 2px;color:#6b7280;font-size:11px'>{escape(q.question_text)}</p>"
                            f"<p style='margin:0 0 4px;font-size:13px'>{escape(ans)}</p>")

    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{escape(survey.title)} — responses</title>"
        "<style>body{font-family:Inter,Arial,sans-serif;max-width:800px;margin:24px auto;padding:0 16px;color:#111827}"
        "@media print{body{margin:0}}</style>"
        "<script>window.onload=()=>setTimeout(()=>window.print(),300)</script>"
        "</head><body>" + "".join(rows) + "</body></html>"
    )
    return Response(content=html, media_type="text/html")


@router.get("/admin/survey-creators")
def list_survey_creators(request: Request, db: Session = Depends(get_db)):
    if not _is_admin(request):
        raise HTTPException(status_code=403, detail="Admin only")
    rows = db.query(Member).filter(Member.can_create_surveys == True).order_by(Member.full_name).all()
    return [
        {"id": m.id, "full_name": m.full_name, "phone": m.phone, "email": m.email}
        for m in rows
    ]


@router.put("/admin/survey-creators/{member_id}")
def set_survey_creator(member_id: int, payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    if not _is_admin(request):
        raise HTTPException(status_code=403, detail="Admin only")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    can = bool(payload.get("can_create_surveys", False))
    member.can_create_surveys = can
    _log_admin_action(
        request, db, "survey_creator_toggle", "member", member.id,
        f"{'Granted' if can else 'Revoked'} survey-creator for {member.full_name}",
    )
    db.commit()
    return {"id": member.id, "full_name": member.full_name, "can_create_surveys": can}


# ============ MEMBER PORTAL (member-centric) ============
#
# These endpoints power the redesigned portal. Each call requires a logged-in
# member. The portal aggregates local data with a best-effort fetch from the
# central rfm-database for ministries and home church (which live there).

def _require_logged_in_member(request: Request, db: Session) -> Member:
    from routers.pages import get_current_member
    member = get_current_member(request, db)
    if not member:
        raise HTTPException(status_code=401, detail="Please log in")
    return member


def _portal_kg_enrollment_facts(member: Member, db: Session) -> dict:
    """Single round-trip to KG that drives every member-side KG card on
    the portal home:

    * ``pending_invites`` — INVITED rows, used by the "You're invited"
      banner so members without email can accept in-portal.
    * ``can_request_to_join`` — True only when the member has no
      enrollment that's already INVITED / ENROLLED / EXAM_READY /
      FAILED / COMPLETED / EXEMPTED. WITHDRAWN doesn't block — a
      member who pulled out should be able to ask again. We trust KG
      directly here rather than the central rfm-database status,
      because the central status is eventually consistent and
      momentarily-stale UI was confusingly showing the "Request to
      join" card alongside an active enrollment.
    * ``exam_ready`` — ``{cycle_id}`` when the member has an
      EXAM_READY (or FAILED — retake) enrollment whose
      ``exam_available_at`` is already in the past (or unset, meaning
      legacy attendance-only unlock). Drives the prominent "Take exam
      now" card at the top of the dashboard.

    Falls back to the empty/default shape when KG is disabled /
    unreachable / the member isn't linked — callers already handle.
    """
    out = {
        "pending_invites": [],
        "can_request_to_join": True,
        "exam_ready": None,
        "exam_result": None,
    }
    if not member.external_member_id:
        return out
    try:
        import kingdom_gateway_client as _kg
        if not _kg.is_enabled(db):
            return out
        r = _kg.list_my_enrollments(
            external_member_id=member.external_member_id, db=db,
        )
        if not r.ok:
            return out
        rows = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []

        blocking = {
            "INVITED", "ENROLLED", "EXAM_READY",
            "FAILED", "COMPLETED", "EXEMPTED",
        }
        from datetime import datetime as _dt, timezone as _tz
        now = _dt.now(_tz.utc)

        # Look up the member's most recent attempt up-front — drives both
        # the "Take exam now" card (hide if attempted) and the new
        # "View results" card (show if attempted).
        latest_attempt: dict | None = None
        try:
            ar = _kg.list_exam_attempts(
                external_member_id=member.external_member_id,
                page=1, size=1, db=db,
            )
            if ar.ok:
                arows = (
                    ar.data if isinstance(ar.data, list)
                    else (ar.data or {}).get("data") or []
                )
                if arows:
                    latest_attempt = arows[0]
        except Exception:
            latest_attempt = None

        has_attempt = latest_attempt is not None

        for e in rows:
            status = e.get("status")
            if status == "INVITED":
                out["pending_invites"].append({
                    "enrollment_id": e.get("id"),
                    "cycle_id": e.get("cycle_id"),
                    "status": status,
                })
            if status in blocking:
                out["can_request_to_join"] = False

            # Surface the most-recently-opened exam (KG sorts created_at
            # desc so the first match wins). Honour exam_available_at:
            # a future timestamp means the member sees "scheduled for X"
            # — no Take-exam card yet. And once they've attempted, we
            # no longer pester them to take it — the dashboard pivots to
            # showing the result instead.
            if (
                out["exam_ready"] is None
                and not has_attempt
                and status in ("EXAM_READY", "FAILED")
            ):
                avail = (e.get("exam_available_at") or "").strip()
                is_open = True
                if avail:
                    try:
                        when = _dt.fromisoformat(avail.replace("Z", "+00:00"))
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=_tz.utc)
                        is_open = when <= now
                    except ValueError:
                        is_open = True
                if is_open and e.get("cycle_id"):
                    out["exam_ready"] = {
                        "cycle_id": e.get("cycle_id"),
                        "enrollment_id": e.get("id"),
                        "status": status,
                    }

        if has_attempt:
            out["exam_result"] = {
                "attempt_id": latest_attempt.get("id"),
                "status": latest_attempt.get("status"),
                "percent": latest_attempt.get("percent"),
                "passed": latest_attempt.get("passed"),
                "cycle_id": latest_attempt.get("cycle_id"),
            }
    except Exception:
        # Never break the portal home over a KG hiccup — pretend the
        # member can request; the worst case is a duplicate request
        # that the team can reject.
        pass
    return out


def _portal_kg_pending_invites(member: Member, db: Session) -> list[dict]:
    """Back-compat shim — older call sites still expect just the list.
    Prefer ``_portal_kg_enrollment_facts`` so we don't round-trip KG
    twice on the same request."""
    return _portal_kg_enrollment_facts(member, db)["pending_invites"]


def _portal_central_lookup(member: Member, db: Session) -> dict:
    """Best-effort fetch of ministries + home church + assembly from the central
    API. Returns {} on any failure — never raises so the portal always loads."""
    out: dict = {
        "ministries": [], "home_church": None,
        "central_synced": False, "assembly_name": None,
        # Kingdom Gateway badge — surfaced on portal home + profile +
        # admin member profile so anyone reviewing a member's record can
        # see at a glance whether they've completed the new-members
        # course (either through this system or marked as a legacy
        # completion).
        "kingdom_gateway_status": None,
        "kingdom_gateway_completed_at": None,
    }
    if not member.external_member_id:
        return out
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return out
    try:
        r = _rfm.get_member(member.external_member_id, db=db)
        if not r.ok or not isinstance(r.data, dict):
            return out
        api_member = r.data
        out["central_synced"] = True
        out["kingdom_gateway_status"] = api_member.get("kingdom_gateway_status")
        out["kingdom_gateway_completed_at"] = api_member.get("kingdom_gateway_completed_at")
        # Resolve assembly name. The central member API carries assembly_id
        # (a UUID) but no assembly_name, so we look it up against list_assemblies.
        # We match by the member's OWN assembly_id rather than just taking the
        # first assembly in the list — that was the previous bug when an admin
        # key returned multiple assemblies.
        assembly_id = api_member.get("assembly_id") or member.external_assembly_id
        if assembly_id:
            try:
                ar = _rfm.list_assemblies(db=db)
                if ar.ok:
                    items = ar.data if isinstance(ar.data, list) else (ar.data or {}).get("data") or []
                    target = str(assembly_id)
                    match = next((a for a in items if str(a.get("id") or "") == target), None)
                    if match:
                        out["assembly_name"] = match.get("name") or None
                    elif items:
                        # Last-ditch fallback (single-assembly scoped keys)
                        out["assembly_name"] = items[0].get("name") or None
            except Exception:
                pass
        # Persist the assembly_id locally if we just learnt it (helps next time)
        if assembly_id and member.external_assembly_id != str(assembly_id):
            try:
                member.external_assembly_id = str(assembly_id)
                db.commit()
            except Exception:
                db.rollback()
        ministries_raw = api_member.get("ministries") or []
        ministries: List[dict] = []
        for m in ministries_raw:
            if isinstance(m, str):
                ministries.append({"name": m})
            elif isinstance(m, dict):
                ministries.append({"id": m.get("id"), "name": m.get("name") or ""})
        out["ministries"] = ministries
        hc_id = api_member.get("home_church_id")
        hc_name = api_member.get("home_church_name") or api_member.get("home_church")
        if hc_id or hc_name:
            local_hc = None
            if hc_id:
                local_hc = db.query(HomeChurch).filter(HomeChurch.external_home_church_id == str(hc_id)).first()
            if not local_hc and hc_name:
                local_hc = db.query(HomeChurch).filter(HomeChurch.name == hc_name).first()
            out["home_church"] = {
                "id": local_hc.id if local_hc else None,
                "external_id": str(hc_id) if hc_id else None,
                "name": (local_hc.name if local_hc else hc_name) or "",
                "meeting_day": local_hc.meeting_day if local_hc else None,
                "meeting_time": local_hc.meeting_time if local_hc else None,
                "address": local_hc.address if local_hc else None,
                "suburb": local_hc.suburb if local_hc else None,
            }
    except Exception:
        pass
    return out


@router.get("/portal/me")
def portal_me(request: Request, db: Session = Depends(get_db)):
    """Comprehensive member-centric snapshot for the redesigned portal."""
    member = _require_logged_in_member(request, db)

    member = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department).joinedload(Department.category)
    ).filter(Member.id == member.id).first()

    approved_departments = []
    pending_departments = []
    rejected_departments = []
    for md in member.departments:
        if not md.department:
            continue
        record = {
            "id": md.id,
            "department_id": md.department.id,
            "department_name": md.department.name,
            "category_name": md.department.category.name if md.department.category else None,
            "status": md.status or "pending",
            "source": md.source or "member",
            "admin_note": md.admin_note,
        }
        if record["status"] == "approved":
            approved_departments.append(record)
        elif record["status"] == "rejected":
            rejected_departments.append(record)
        else:
            pending_departments.append(record)

    leadership_roles: List[str] = []
    if member.leadership_roles:
        try:
            leadership_roles = json.loads(member.leadership_roles) if isinstance(member.leadership_roles, str) else list(member.leadership_roles)
        except (ValueError, TypeError):
            leadership_roles = []

    is_hc_leader = db.query(HomeChurch).filter(HomeChurch.leader_member_id == member.id).count() > 0
    led_home_churches = [
        {"id": hc.id, "name": hc.name}
        for hc in db.query(HomeChurch).filter(HomeChurch.leader_member_id == member.id).all()
    ]
    is_committee = _is_committee_member(db, member)
    hod_departments = [
        {"id": d.id, "name": d.name, "incoming": False, "role": _dept_role_for(d, member.id)}
        for d in db.query(Department).filter(_leads_dept_filter(member.id)).all()
    ]
    # During an open campaign, a staged INCOMING leader/vice gets their tools too,
    # so they can start reviewing who's joining their department (pending
    # included) before publish. Flagged incoming so the UI can label it.
    _camp = _campaign_state(db)
    _camp_year = _camp["year"] if _camp.get("open") else None
    if _camp_year:
        _current_hod_ids = {d["id"] for d in hod_departments}
        for d in db.query(Department).filter(
            _leads_pending_dept_filter(member.id)
        ).order_by(Department.name).all():
            if d.id not in _current_hod_ids:
                hod_departments.append({"id": d.id, "name": d.name, "incoming": True,
                                        "role": _dept_pending_role_for(d, member.id)})

        # Campaign joiner counts per HOD department (pending included), so the
        # dashboard can show "N joining for <year>" without a second request.
        if hod_departments:
            _dep_ids = [d["id"] for d in hod_departments]
            _rows = db.query(DepartmentSelection).filter(
                DepartmentSelection.year == _camp_year,
                DepartmentSelection.department_id.in_(_dep_ids),
            ).all()
            _counts: Dict[int, dict] = {}
            for s in _rows:
                c = _counts.setdefault(s.department_id, {"joining": 0, "pending": 0})
                c["joining"] += 1
                if (s.status or "pending") == "pending":
                    c["pending"] += 1
            for d in hod_departments:
                c = _counts.get(d["id"], {"joining": 0, "pending": 0})
                d["joining"] = c["joining"]
                d["pending"] = c["pending"]

    central = _portal_central_lookup(member, db)
    kg_facts = _portal_kg_enrollment_facts(member, db)

    open_change_requests = (
        db.query(MemberChangeRequest)
        .filter(MemberChangeRequest.member_id == member.id, MemberChangeRequest.status == "pending")
        .count()
    )

    return {
        "member": {
            "id": member.id,
            "full_name": member.full_name,
            "phone": member.phone,
            "email": member.email or "",
            "address": member.address or "",
            "leadership_roles": leadership_roles,
            "external_synced": bool(member.external_member_id),
            "email_verified": bool(getattr(member, "email_verified_at", None)),
            "kg_manager": bool(getattr(member, "kg_manager", False)),
            "kg_interested": bool(getattr(member, "kg_interested", False)),
            # The central rfm-database UUID. The template uses this to
            # tell "your pledge" apart from "spouse's pledge" on the
            # family-pledges card and the pay modal — previously not
            # surfaced, so the comparison silently fell through.
            "external_id": str(member.external_member_id) if member.external_member_id else None,
        },
        "departments": {
            "approved": approved_departments,
            "pending": pending_departments,
            "rejected": rejected_departments,
        },
        "ministries": central.get("ministries", []),
        "home_church": central.get("home_church"),
        "central_synced": central.get("central_synced", False),
        "assembly_name": central.get("assembly_name") or "",
        "kingdom_gateway_status": central.get("kingdom_gateway_status"),
        "kingdom_gateway_completed_at": central.get("kingdom_gateway_completed_at"),
        "kg_pending_invites": kg_facts["pending_invites"],
        "kg_can_request_to_join": kg_facts["can_request_to_join"],
        "kg_exam_ready": kg_facts["exam_ready"],
        "kg_exam_result": kg_facts["exam_result"],
        "leadership": {
            "is_hc_leader": is_hc_leader,
            "led_home_churches": led_home_churches,
            "is_hc_committee": is_committee,
            "is_hod": len(hod_departments) > 0,
            "hod_departments": hod_departments,
            "hod_campaign_year": _camp_year,
            "can_create_surveys": bool(getattr(member, "can_create_surveys", False)),
            "is_elder": _is_elder(member),
            "is_prayer_group_leader": _is_prayer_group_leader(member, db),
            "is_prayer_request_recipient": _is_prayer_request_recipient(member, db),
        },
        "open_change_requests": open_change_requests,
    }


def _serialize_change_request(cr: MemberChangeRequest) -> dict:
    payload = None
    if cr.payload:
        try:
            payload = json.loads(cr.payload)
        except (ValueError, TypeError):
            payload = None
    return {
        "id": cr.id,
        "member_id": cr.member_id,
        "member_name": cr.member.full_name if cr.member else "",
        "member_phone": cr.member.phone if cr.member else "",
        "change_type": cr.change_type,
        "summary": cr.summary,
        "details": cr.details,
        "payload": payload,
        "status": cr.status,
        "admin_response": cr.admin_response,
        "reviewed_by_id": cr.reviewed_by_id,
        "reviewed_by_name": cr.reviewed_by.full_name if cr.reviewed_by else None,
        "reviewed_at": cr.reviewed_at.isoformat() if cr.reviewed_at else None,
        "created_at": cr.created_at.isoformat() if cr.created_at else None,
    }


@router.get("/portal/change-requests")
def portal_my_change_requests(request: Request, db: Session = Depends(get_db)):
    member = _require_logged_in_member(request, db)
    rows = (
        db.query(MemberChangeRequest)
        .options(joinedload(MemberChangeRequest.reviewed_by))
        .filter(MemberChangeRequest.member_id == member.id)
        .order_by(MemberChangeRequest.created_at.desc())
        .all()
    )
    return [_serialize_change_request(r) for r in rows]


@router.post("/portal/change-requests")
def portal_create_change_request(payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    member = _require_logged_in_member(request, db)
    change_type = (payload.get("change_type") or "").strip().lower()
    summary = (payload.get("summary") or "").strip()
    details = (payload.get("details") or "").strip() or None
    structured = payload.get("payload") or None

    valid_types = {"profile", "department", "ministry", "home_church", "other"}
    if change_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Unknown change_type")
    if not summary:
        raise HTTPException(status_code=400, detail="Summary is required")
    if len(summary) > 300:
        summary = summary[:300]

    cr = MemberChangeRequest(
        member_id=member.id,
        change_type=change_type,
        summary=summary,
        details=details,
        payload=json.dumps(structured) if structured else None,
        status="pending",
    )
    db.add(cr)
    db.commit()
    db.refresh(cr)
    _log_member_action(
        request, db, member, "submit_change_request", "change_request", cr.id,
        f"{change_type}: {summary[:120]}",
    )
    db.commit()
    return _serialize_change_request(cr)


@router.get("/admin/change-requests")
def admin_list_change_requests(
    status: Optional[str] = Query(None),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Admin only: list change requests, optionally filtered by status."""
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    q = db.query(MemberChangeRequest).options(
        joinedload(MemberChangeRequest.member),
        joinedload(MemberChangeRequest.reviewed_by),
    )
    if status:
        q = q.filter(MemberChangeRequest.status == status)
    rows = q.order_by(MemberChangeRequest.created_at.desc()).all()
    return [_serialize_change_request(r) for r in rows]


@router.put("/admin/change-requests/{cr_id}")
def admin_resolve_change_request(
    cr_id: int,
    payload: dict = Body(...),
    request: Request = None,
    db: Session = Depends(get_db),
):
    from routers.pages import is_authenticated, get_admin_identity
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    cr = db.query(MemberChangeRequest).filter(MemberChangeRequest.id == cr_id).first()
    if not cr:
        raise HTTPException(status_code=404, detail="Change request not found")

    new_status = (payload.get("status") or "").strip().lower()
    if new_status not in {"approved", "rejected", "applied", "pending"}:
        raise HTTPException(status_code=400, detail="Invalid status")
    cr.status = new_status
    cr.admin_response = (payload.get("admin_response") or "").strip() or None
    identity = get_admin_identity(request) or {}
    cr.reviewed_by_id = identity.get("member_id")
    cr.reviewed_at = datetime.utcnow()
    _log_admin_action(
        request, db, "change_request_resolve", "change_request", cr.id,
        f"{new_status} — {cr.summary[:120]}",
    )
    db.commit()
    db.refresh(cr)
    return _serialize_change_request(cr)


# ============ MEMBER GIVING (portal proxy to central contributions API) ============
#
# The central API's CONTRIBUTION_VIEW_ROLES doesn't include regular members,
# so we cannot hand member credentials directly to it. Instead the portal
# calls the central API using its scoped service key after verifying the
# logged-in member matches the requested member_id. Members only ever see
# their OWN giving here.

def _require_member_with_central_link(request: Request, db: Session) -> Member:
    member = _require_logged_in_member(request, db)
    if not member.external_member_id:
        raise HTTPException(
            status_code=400,
            detail="Your member record isn't linked to the central database yet. Ask an admin to run Member Sync.",
        )
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        raise HTTPException(
            status_code=503,
            detail="Giving information isn't available right now (central database integration is disabled).",
        )
    return member


def _serialize_contribution(c: dict, *, viewer_external_id: str | None = None) -> dict:
    """Trim a central contribution record for the portal.

    `viewer_external_id` is the logged-in member's central UUID. When the
    spouse's view folds in their partner's contributions (include_spouse
    on the central API), every row carries the *real* contributor's
    member_id — comparing that to the viewer's id tells the UI whether
    to render a "by ${spouse_name}" badge. Without that information the
    husband's R500 and the wife's R200 look indistinguishable on the
    ledger, which defeats the point of the family fold-in.
    """
    if not isinstance(c, dict):
        return {}
    contributor_id = c.get("member_id")
    contributor_name = c.get("member_name") or None
    paid_by_self = bool(
        viewer_external_id and contributor_id
        and str(contributor_id) == str(viewer_external_id)
    )
    return {
        "id": c.get("id"),
        "category": c.get("category") or "",
        "custom_label": c.get("custom_label") or None,
        "amount": c.get("amount"),
        "currency": c.get("currency") or "ZAR",
        "contribution_date": c.get("contribution_date"),
        "payment_method": c.get("payment_method") or None,
        "reference": c.get("reference") or None,
        "notes": c.get("notes") or None,
        "receipt_sent": bool(c.get("receipt_sent")),
        "receipt_sent_at": c.get("receipt_sent_at"),
        # Project linkage — surfaced so the portal can offer a project
        # filter on the contributions list. Non-project gifts (tithes,
        # general offerings) carry no project_id.
        "project_id": c.get("project_id") or None,
        "project_name": c.get("project_name") or None,
        # Family-aware attribution. paid_by_self is the cheap UI flag;
        # contributor_name is shown as a "by ${name}" badge when false.
        "contributor_id": contributor_id,
        "contributor_name": contributor_name,
        "paid_by_self": paid_by_self,
    }


@router.get("/portal/giving/summary")
def portal_giving_summary(
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Per-category rollup for the logged-in member.

    Includes the spouse's contributions when the member is part of a
    HEAD↔SPOUSE family pair — so married couples see one shared giving
    total. Children/siblings are never auto-merged.
    """
    member = _require_member_with_central_link(request, db)
    r = _rfm.member_contribution_summary(
        member.external_member_id,
        from_date=from_date, to_date=to_date,
        include_spouse=True,
        db=db,
    )
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    rows = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
    total = 0.0
    out_rows = []
    for row in rows:
        try:
            amt = float(row.get("total_amount") or 0)
        except (TypeError, ValueError):
            amt = 0.0
        total += amt
        out_rows.append({
            "category": row.get("category") or "",
            "total_amount": amt,
            "count": int(row.get("count") or 0),
        })
    out_rows.sort(key=lambda x: x["total_amount"], reverse=True)
    return {
        "from_date": from_date,
        "to_date": to_date,
        "rows": out_rows,
        "total_amount": total,
        "currency": "ZAR",
    }


@router.get("/portal/giving/recent")
def portal_giving_recent(
    limit: int = Query(20, ge=1, le=100),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Recent contributions for the logged-in member.

    Includes the spouse's contributions when the member is part of a
    HEAD↔SPOUSE family pair — so when Mrs X logs in she sees the same
    family ledger as Mr X. Each contribution row appears exactly once;
    no double counting.
    """
    member = _require_member_with_central_link(request, db)
    r = _rfm.list_member_contributions(
        member.external_member_id, page=1, size=limit,
        include_spouse=True,
        db=db,
    )
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    items = []
    if isinstance(r.data, list):
        items = r.data
    elif isinstance(r.data, dict):
        items = r.data.get("data") or []
    viewer_id = getattr(member, "external_member_id", None)
    return {
        "items": [_serialize_contribution(c, viewer_external_id=viewer_id) for c in items],
        "count": len(items),
    }


# ---------------------------------------------------------------------------
# Finance projects & pledges (portal-facing)
# ---------------------------------------------------------------------------


@router.get("/portal/projects")
def portal_list_projects(request: Request = None, db: Session = Depends(get_db)):
    """List active finance projects the logged-in member can pledge to.

    Returns a slim shape — just the fields the modal needs — so we
    don't ship every metadata blob the central API knows about.
    """
    member = _require_logged_in_member(request, db)
    assembly_id = member.external_assembly_id or _resolve_default_assembly_id(db)
    r = _rfm.list_projects(assembly_id=assembly_id, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    items_raw = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
    items = [
        {
            "id": p.get("id"),
            "name": p.get("name"),
            "description": p.get("description"),
            "kind": p.get("kind"),
            "target_amount": p.get("target_amount"),
            "end_date": p.get("end_date"),
        }
        for p in (items_raw or [])
        if (p.get("status") or "ACTIVE") == "ACTIVE"
    ]
    return {"items": items, "count": len(items)}


@router.get("/portal/pledges")
def portal_list_pledges(
    include_spouse: bool = Query(False),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Pledges the logged-in member has open.

    days_until_due is computed server-side so the template doesn't
    redo date math (and we avoid the inevitable "Sunday-as-day-0"
    JavaScript timezone bugs).

    When ``include_spouse=true`` the response also includes the
    member's spouse's open pledges — used by the pay modal so a
    wife paying via Yoco can see (and settle) her husband's pledges
    in one tap. The response carries member_id + member_name on each
    row so the UI can label "Your pledge" vs "Mr X's pledge".
    """
    member = _require_member_with_central_link(request, db)
    r = _rfm.list_member_pledges(
        member.external_member_id, include_spouse=include_spouse, db=db,
    )
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    items_raw = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
    items = []
    for p in items_raw or []:
        items.append({
            "id": p.get("id"),
            "project_id": p.get("project_id"),
            "project_name": p.get("project_name"),
            "member_id": p.get("member_id"),
            "member_name": p.get("member_name"),
            "amount_pledged": p.get("amount_pledged"),
            "promised_date": p.get("promised_date"),
            "status": p.get("status"),
            "source": p.get("source"),
            "paid_total": p.get("paid_total") or 0,
            "outstanding": p.get("outstanding") or 0,
            "days_until_due": p.get("days_until_due"),
            "notes": p.get("notes"),
        })
    return {"items": items, "count": len(items)}


@router.post("/portal/contributions/manual")
async def portal_create_manual_contribution(
    request: Request,
    db: Session = Depends(get_db),
):
    """Member-claimed EFT / bank deposit / cash, with optional POP.

    multipart/form-data body:
      - amount, payment_method, contribution_date (required)
      - project_id, pledge_id, reference, notes (optional)
      - pop_file (optional file upload — image or PDF, ≤10MB)

    Security: member_id is NEVER taken from the form — pinned to the
    authenticated session's external_member_id, same as the self-pledge
    flow. Prevents a logged-in member from spoofing a payment on
    someone else's behalf.

    Lands in rfm-database as verification_status='PENDING' so the
    assembly's Pastor/Administrator gets emailed to reconcile against
    the bank statement before it counts as audited revenue. Pledge
    progress recomputes immediately so the member sees instant
    feedback in the portal.
    """
    from fastapi import HTTPException as _HTTPException

    member = _require_member_with_central_link(request, db)
    form = await request.form()

    amount_raw = (form.get("amount") or "").strip()
    payment_method = (form.get("payment_method") or "").strip().upper()
    contribution_date = (form.get("contribution_date") or "").strip()
    project_id = (form.get("project_id") or "").strip() or None
    pledge_id = (form.get("pledge_id") or "").strip() or None
    reference = (form.get("reference") or "").strip() or None
    notes = (form.get("notes") or "").strip() or None
    # Set by the UI on a re-submit after the "looks like a duplicate?"
    # prompt — tells us the member has confirmed it's a separate gift.
    confirm_duplicate = (form.get("confirm_duplicate") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )

    try:
        amount = float(amount_raw or 0)
    except (TypeError, ValueError):
        raise _HTTPException(status_code=400, detail="amount must be a number")
    if amount <= 0:
        raise _HTTPException(status_code=400, detail="amount must be greater than 0")

    if payment_method not in ("EFT", "BANK_DEPOSIT", "CASH", "OTHER"):
        raise _HTTPException(
            status_code=400,
            detail="payment_method must be EFT, BANK_DEPOSIT, CASH, or OTHER",
        )
    if not contribution_date:
        raise _HTTPException(status_code=400, detail="contribution_date is required")

    # Optional file upload. The central side enforces the 10MB ceiling +
    # content-type allow-list, but we cap here too so we don't waste
    # bandwidth shuffling a 50MB JPEG over the wire just to reject it.
    pop_file_bytes = None
    pop_filename = None
    pop_content_type = None
    pop_file = form.get("pop_file")
    if pop_file is not None and hasattr(pop_file, "read"):
        pop_file_bytes = await pop_file.read()
        if len(pop_file_bytes) > 10 * 1024 * 1024:
            raise _HTTPException(
                status_code=400,
                detail="Proof of payment is too large (max 10MB). Please compress.",
            )
        pop_filename = getattr(pop_file, "filename", None) or "pop"
        pop_content_type = getattr(pop_file, "content_type", None) or "application/octet-stream"

    # Duplicate guard: people sometimes tap submit twice, or re-log a gift
    # they already captured earlier the same day. If the member already has
    # a contribution with the SAME amount + payment method on this date, ask
    # them to confirm it isn't a duplicate (409) rather than silently
    # creating a second row. They can legitimately give the same amount
    # twice, so this is a confirm-to-continue, not a hard block.
    if not confirm_duplicate:
        existing = _rfm.list_member_contributions(
            member_id=str(member.external_member_id),
            from_date=contribution_date,
            to_date=contribution_date,
            size=50,
            db=db,
        )
        if existing.ok:
            data = existing.data or {}
            rows = data.get("items") or data.get("data") or []
            for row in rows:
                try:
                    same_amount = round(float(row.get("amount") or 0), 2) == round(amount, 2)
                except (TypeError, ValueError):
                    same_amount = False
                same_method = (row.get("payment_method") or "").upper() == payment_method
                if same_amount and same_method:
                    raise _HTTPException(
                        status_code=409,
                        detail={
                            "code": "POSSIBLE_DUPLICATE",
                            "message": (
                                f"You already logged R{amount:,.2f} by "
                                f"{payment_method.replace('_', ' ').title()} on this date. "
                                "If this is a separate gift, confirm to continue — "
                                "otherwise it looks like a duplicate."
                            ),
                        },
                    )

    r = _rfm.create_manual_contribution(
        member_id=str(member.external_member_id),
        amount=amount,
        payment_method=payment_method,
        contribution_date=contribution_date,
        project_id=project_id,
        pledge_id=pledge_id,
        reference=reference,
        notes=notes,
        pop_file_bytes=pop_file_bytes,
        pop_filename=pop_filename,
        pop_content_type=pop_content_type,
        db=db,
    )
    if not r.ok:
        raise _HTTPException(
            status_code=502 if (r.status or 0) >= 500 else 400,
            detail=f"Central API error: {r.error}",
        )
    return r.data or {}


@router.post("/portal/pledges")
def portal_create_pledge(
    payload: dict = Body(...),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Self-pledge from the portal.

    Security: member_id is NEVER taken from the client — we pin it to
    the authenticated session's external_member_id so a malicious caller
    can't pledge on someone else's behalf. source is forced to SELF so
    the central side picks the "thank you for committing" template
    rather than the admin-captured one.
    """
    member = _require_member_with_central_link(request, db)
    if not payload or not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Body required")
    project_id = payload.get("project_id")
    amount_pledged = payload.get("amount_pledged")
    promised_date = payload.get("promised_date")
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id is required")
    try:
        amt = float(amount_pledged or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="amount_pledged must be a number")
    if amt <= 0:
        raise HTTPException(status_code=400, detail="amount_pledged must be > 0")
    if not promised_date:
        raise HTTPException(status_code=400, detail="promised_date is required")

    body = {
        "project_id": project_id,
        "member_id": member.external_member_id,
        "amount_pledged": amt,
        "promised_date": promised_date,
        "notes": (payload.get("notes") or None),
        "source": "SELF",
    }
    r = _rfm.create_pledge(body, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    return r.data or {}


@router.get("/admin/debug/central-member/{member_id}")
def admin_debug_central_member(member_id: int, request: Request, db: Session = Depends(get_db)):
    """Admin diagnostic: dump the raw central API response for a local member.
    Useful when something the portal expects (ministries, home_church_id…)
    isn't surfacing — we can see exactly what the central API returned."""
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    member = db.query(Member).filter(Member.id == member_id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Local member not found")
    out = {
        "local": {
            "id": member.id,
            "full_name": member.full_name,
            "phone": member.phone,
            "external_member_id": member.external_member_id,
            "external_assembly_id": member.external_assembly_id,
            "external_match_status": member.external_match_status,
        },
        "central": None,
        "central_error": None,
    }
    if not member.external_member_id:
        out["central_error"] = "Member is not linked to the central database (run Member Sync)."
        return out
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        out["central_error"] = "Central API integration disabled or unconfigured."
        return out
    r = _rfm.get_member(member.external_member_id, db=db)
    if not r.ok:
        out["central_error"] = r.error
    else:
        out["central"] = r.data
    return out


@router.get("/portal/attendance")
def portal_attendance(year: Optional[int] = Query(None), request: Request = None, db: Session = Depends(get_db)):
    """Attendance dashboard for the logged-in member, sourced from the
    central rfm-database. Returns the API's payload as-is so the portal
    UI is tolerant of fields we add later."""
    member = _require_member_with_central_link(request, db)
    if not year:
        year = datetime.utcnow().year
    r = _rfm.member_attendance_dashboard(member.external_member_id, year=year, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    return {
        "year": year,
        "data": r.data,
    }


# ── Elder Attendance Report ───────────────────────────────────────────────────
#
# Two-step UI:
#   1. Pick a month → GET /portal/elder/attendance/service-types returns the
#      canonical service groups recorded that month so the Elder can choose.
#   2. Pick a service → GET /portal/elder/attendance/report returns every
#      member with attended/total distinct service dates for that group.
#
# Data is sourced from rfm-database's member_attendance table (the curated,
# assembly-scoped check-in mirror) via the /api/v1/attendance/assembly/*
# endpoints. The portal forwards the logged-in member's assembly so the
# central API scopes the query correctly.
#
# Access: Elders/Pastors (via _is_elder) or any admin session.


def _elder_report_assembly_id(request: Request, db: Session) -> str:
    """Authorise the caller (Elder/Pastor or admin) and resolve the assembly
    UUID to report on. Raises HTTPException on failure."""
    from routers.pages import is_authenticated
    member = _require_logged_in_member(request, db)
    if not _is_elder(member) and not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Elder or admin access required")

    # Prefer the member's own central assembly link; fall back to request state.
    assembly_id = getattr(member, "external_assembly_id", None)
    if not assembly_id:
        assembly = getattr(request.state, "assembly", {}) or {}
        assembly_id = assembly.get("id")
    if not assembly_id:
        raise HTTPException(status_code=422, detail="No assembly link found for your account. Please ask an admin to run Member Sync.")
    return str(assembly_id)


@router.get("/portal/elder/attendance/service-types")
def elder_attendance_service_types(
    month: str = Query(..., description="YYYY-MM"),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Canonical service groups recorded for this assembly in the given month.
    Data sourced from rfm-database member_attendance."""
    assembly_id = _elder_report_assembly_id(request, db)
    r = _rfm.assembly_attendance_service_types(assembly_id, month, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    return r.data or []


@router.get("/portal/elder/attendance/report")
def elder_attendance_report(
    month: str = Query(..., description="YYYY-MM"),
    service_type: str = Query("Sunday", description="Canonical service group"),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Monthly attendance roll-up for all assembly members, by service group.
    Sorted most-absent first. Data sourced from rfm-database member_attendance."""
    assembly_id = _elder_report_assembly_id(request, db)
    r = _rfm.assembly_attendance_report(assembly_id, month, service_type, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    return r.data or {}


@router.get("/portal/giving/banking")
def portal_giving_banking(request: Request, db: Session = Depends(get_db)):
    """Banking details for the church.

    Source-of-truth order (each field falls back independently):
      1. Assembly.metadata in the central rfm-database — keyed by the
         member's external_assembly_id. Recognised keys: bank_name,
         account_holder, account_number, branch_code, account_type,
         swift, reference_hint, online_giving_url.
      2. Local Settings table (the previous behaviour) so existing
         deployments keep working until the central record is filled in.
    """
    member = _require_logged_in_member(request, db)

    def _s(key: str) -> str:
        row = db.query(Settings).filter(Settings.key == key).first()
        return (row.value or "").strip() if row else ""

    # Local fallbacks
    central: dict = {}
    central_source = None

    # Source of truth: the LOGGED-IN MEMBER'S assembly. Each member belongs
    # to a specific branch, and the banking they see must be that branch's
    # banking — not some portal-wide default. The default resolver is only
    # used as a last-ditch fallback for members whose record hasn't been
    # synced yet (no external_assembly_id) so they at least see *some*
    # bank details rather than an unhelpful blank state.
    #   assembly.metadata.banking_details — the canonical location
    # Top-level metadata keys are tolerated for backward compatibility.
    candidate_assembly_ids = []
    if _rfm.is_enabled(db) and _rfm.is_configured(db):
        if member.external_assembly_id:
            candidate_assembly_ids.append(str(member.external_assembly_id))
        # Fallback only if the member has no central link yet
        try:
            primary = _resolve_default_assembly_id(db)
            if primary and str(primary) not in candidate_assembly_ids:
                candidate_assembly_ids.append(str(primary))
        except Exception:
            pass

    for assembly_id_for_banking in candidate_assembly_ids:
        try:
            r = _rfm.get_assembly(assembly_id_for_banking, db=db)
            if not (r.ok and isinstance(r.data, dict)):
                continue
            meta = r.data.get("metadata") or r.data.get("extra_metadata") or {}
            if not isinstance(meta, dict):
                continue
            bank_block = meta.get("banking_details")
            if not isinstance(bank_block, dict):
                bank_block = meta  # backward-compat: top-level keys
            norm = {
                str(k).lower(): str(v).strip()
                for k, v in bank_block.items()
                if v not in (None, "")
            }
            if any(norm.get(k) for k in ("bank_name", "account_number", "online_giving_url")):
                central = norm
                central_source = "central"
                break  # first assembly with banking data wins
        except Exception:
            continue

    def pick(*keys, fallback_setting=None):
        # Try central first (any matching key), then a local Settings key
        for k in keys:
            v = central.get(k)
            if v:
                return v
        if fallback_setting:
            return _s(fallback_setting)
        return ""

    # Map central -> response, with local Settings as a fallback per-field
    response = {
        "bank_name":         pick("bank_name", "bank",                 fallback_setting="bank_name"),
        "account_holder":    pick("account_holder", "account_name",    fallback_setting="bank_account_holder"),
        "account_number":    pick("account_number",                    fallback_setting="bank_account_number"),
        "branch_code":       pick("branch_code", "branch",             fallback_setting="bank_branch_code"),
        "account_type":      pick("account_type",                      fallback_setting="bank_account_type"),
        "swift":             pick("swift", "swift_code", "bic",        fallback_setting="bank_swift"),
        "reference_hint":    pick("reference_hint", "reference",       fallback_setting="bank_reference_hint")
                             or "Use your full name as reference",
        "online_giving_url": pick("online_giving_url", "give_url",     fallback_setting="online_giving_url"),
        "source": central_source or ("local" if any([
            _s("bank_name"), _s("bank_account_number"), _s("online_giving_url")
        ]) else None),
    }
    return response


# ============ ANNOUNCEMENTS ============

def _serialize_announcement(a: Announcement) -> dict:
    return {
        "id": a.id,
        "title": a.title,
        "body": a.body or "",
        "pinned": bool(a.pinned),
        "is_active": bool(a.is_active),
        "starts_at": a.starts_at.isoformat() if a.starts_at else None,
        "ends_at": a.ends_at.isoformat() if a.ends_at else None,
        "link_url": a.link_url or None,
        "link_label": a.link_label or None,
        "created_by": (
            {"id": a.created_by.id, "full_name": a.created_by.full_name}
            if a.created_by else None
        ),
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }


def _is_visible_now(a: Announcement, now: datetime) -> bool:
    if not a.is_active:
        return False
    if a.starts_at and a.starts_at > now:
        return False
    if a.ends_at and a.ends_at < now:
        return False
    return True


# ============ VERSE OF THE DAY ============
# Curated rotation, day-of-year indexed so every member sees the same verse
# on the same day and the rotation feels intentional rather than random.

_VERSE_OF_DAY: List[dict] = [
    {"text": "Be still, and know that I am God.", "ref": "Psalm 46:10"},
    {"text": "The Lord is my shepherd, I shall not want.", "ref": "Psalm 23:1"},
    {"text": "I can do all things through Christ who strengthens me.", "ref": "Philippians 4:13"},
    {"text": "For God so loved the world that he gave his one and only Son.", "ref": "John 3:16"},
    {"text": "Trust in the Lord with all your heart, and lean not on your own understanding.", "ref": "Proverbs 3:5"},
    {"text": "The Lord is close to the brokenhearted and saves those who are crushed in spirit.", "ref": "Psalm 34:18"},
    {"text": "Cast all your anxiety on him because he cares for you.", "ref": "1 Peter 5:7"},
    {"text": "But those who hope in the Lord will renew their strength.", "ref": "Isaiah 40:31"},
    {"text": "And we know that in all things God works for the good of those who love him.", "ref": "Romans 8:28"},
    {"text": "Greater love has no one than this: to lay down one's life for one's friends.", "ref": "John 15:13"},
    {"text": "The thief comes only to steal and kill and destroy; I have come that they may have life, and have it to the full.", "ref": "John 10:10"},
    {"text": "Therefore, if anyone is in Christ, the new creation has come: The old has gone, the new is here!", "ref": "2 Corinthians 5:17"},
    {"text": "Come to me, all you who are weary and burdened, and I will give you rest.", "ref": "Matthew 11:28"},
    {"text": "Do not be anxious about anything, but in every situation, by prayer and petition, with thanksgiving, present your requests to God.", "ref": "Philippians 4:6"},
    {"text": "The Lord your God is with you, the Mighty Warrior who saves.", "ref": "Zephaniah 3:17"},
    {"text": "Now faith is confidence in what we hope for and assurance about what we do not see.", "ref": "Hebrews 11:1"},
    {"text": "Above all else, guard your heart, for everything you do flows from it.", "ref": "Proverbs 4:23"},
    {"text": "If we confess our sins, he is faithful and just and will forgive us our sins.", "ref": "1 John 1:9"},
    {"text": "Be strong and courageous. Do not be afraid; do not be discouraged, for the Lord your God will be with you wherever you go.", "ref": "Joshua 1:9"},
    {"text": "Delight yourself in the Lord, and he will give you the desires of your heart.", "ref": "Psalm 37:4"},
    {"text": "Therefore go and make disciples of all nations.", "ref": "Matthew 28:19"},
    {"text": "Whoever dwells in the shelter of the Most High will rest in the shadow of the Almighty.", "ref": "Psalm 91:1"},
    {"text": "Love is patient, love is kind.", "ref": "1 Corinthians 13:4"},
    {"text": "Rejoice in the Lord always. I will say it again: Rejoice!", "ref": "Philippians 4:4"},
    {"text": "The Lord is my light and my salvation — whom shall I fear?", "ref": "Psalm 27:1"},
    {"text": "Weeping may stay for the night, but rejoicing comes in the morning.", "ref": "Psalm 30:5"},
    {"text": "Your word is a lamp for my feet, a light on my path.", "ref": "Psalm 119:105"},
    {"text": "Have I not commanded you? Be strong and courageous.", "ref": "Joshua 1:9"},
    {"text": "I have learned to be content whatever the circumstances.", "ref": "Philippians 4:11"},
    {"text": "Taste and see that the Lord is good; blessed is the one who takes refuge in him.", "ref": "Psalm 34:8"},
    {"text": "The name of the Lord is a fortified tower; the righteous run to it and are safe.", "ref": "Proverbs 18:10"},
    {"text": "Let your light shine before others, that they may see your good deeds and glorify your Father in heaven.", "ref": "Matthew 5:16"},
    {"text": "The fear of the Lord is the beginning of wisdom.", "ref": "Proverbs 9:10"},
    {"text": "Seek first his kingdom and his righteousness, and all these things will be given to you as well.", "ref": "Matthew 6:33"},
    {"text": "Be kind and compassionate to one another, forgiving each other, just as in Christ God forgave you.", "ref": "Ephesians 4:32"},
    {"text": "He gives strength to the weary and increases the power of the weak.", "ref": "Isaiah 40:29"},
    {"text": "Let us hold unswervingly to the hope we profess, for he who promised is faithful.", "ref": "Hebrews 10:23"},
    {"text": "Do not be overcome by evil, but overcome evil with good.", "ref": "Romans 12:21"},
    {"text": "For where two or three gather in my name, there am I with them.", "ref": "Matthew 18:20"},
    {"text": "And without faith it is impossible to please God.", "ref": "Hebrews 11:6"},
]


@router.get("/portal/calendar/upcoming")
def portal_calendar_upcoming(
    range: str = Query("week", description="week | month"),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Upcoming events from the configured Google Calendar, filtered to the
    caller's ministries.

    range=week  -> from now through end of this Sunday (default)
    range=month -> from now through end of the current month

    Events whose title contains a ministry keyword (Men, Ladies, Couples,
    Singles, Teens, Youth, Young Adults) are only shown to members of
    that ministry. General events pass through.
    """
    member = _require_logged_in_member(request, db)
    import google_calendar as _cal
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    from calendar import monthrange as _mr

    # Resolve the upper bound. Done server-side so we don't ship the
    # full month to the client when only the week is needed.
    now = _dt.now(_tz.utc)
    if (range or "week").lower() == "month":
        last_day = _mr(now.year, now.month)[1]
        end = now.replace(day=last_day, hour=23, minute=59, second=59, microsecond=0)
        max_results = 60
    else:
        # End of this week (Sunday 23:59 UTC). Python weekday: Mon=0..Sun=6.
        days_to_sunday = 6 - now.weekday()
        end = (now + _td(days=days_to_sunday)).replace(hour=23, minute=59, second=59, microsecond=0)
        max_results = 30
    time_max_iso = end.strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_events = _cal.upcoming_events(db, max_results=max_results, time_max_iso=time_max_iso)

    # Build the full audience bucket set for this caller. Includes:
    #  - ministry-derived buckets from the central rfm-database
    #  - 'hod' if the member is head of any local department
    #  - 'serving' if the member has any approved local department
    buckets: set = set()
    try:
        central = _portal_central_lookup(member, db)
        ministry_names = [
            m.get("name", "")
            for m in (central.get("ministries") or [])
            if m.get("name")
        ]
        buckets |= _cal.member_ministry_buckets(ministry_names)
    except Exception:
        ministry_names = []

    try:
        is_hod = db.query(Department).filter(Department.hod_member_id == member.id).count() > 0
        if is_hod:
            buckets.add("hod")
        has_approved_dept = db.query(MemberDepartment).filter(
            MemberDepartment.member_id == member.id,
            MemberDepartment.status == "approved",
        ).count() > 0
        if has_approved_dept:
            buckets.add("serving")
    except Exception:
        pass

    filtered = _cal.filter_events_by_buckets(raw_events, buckets)

    return {
        "configured": _cal.is_configured(db),
        "range": "month" if (range or "week").lower() == "month" else "week",
        "time_max": time_max_iso,
        "events": filtered,
        "filtered": bool(buckets),
    }


@router.get("/admin/google-calendar/config")
def admin_get_google_calendar_config(request: Request, db: Session = Depends(get_db)):
    """Returns the calendar id (visible) and a masked preview of the API
    key. Used to populate the admin settings form."""
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")

    def _s(key):
        row = db.query(Settings).filter(Settings.key == key).first()
        return (row.value or "").strip() if row else ""

    cal_id = _s("google_calendar_id")
    api_key = _s("google_calendar_api_key")
    masked = ""
    if api_key:
        masked = api_key[:6] + "•" * max(0, len(api_key) - 10) + api_key[-4:] if len(api_key) > 10 else "•" * len(api_key)
    return {
        "google_calendar_id": cal_id,
        "google_calendar_api_key_set": bool(api_key),
        "google_calendar_api_key_masked": masked,
    }


@router.put("/admin/google-calendar/config")
def admin_save_google_calendar_config(payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Save or update the calendar id / API key. Sending '••••' for the
    api key leaves the saved value alone."""
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")

    def _set(key, value):
        row = db.query(Settings).filter(Settings.key == key).first()
        if row:
            row.value = value
        else:
            db.add(Settings(key=key, value=value))

    if "google_calendar_id" in payload:
        _set("google_calendar_id", (payload.get("google_calendar_id") or "").strip())
    if "google_calendar_api_key" in payload:
        val = (payload.get("google_calendar_api_key") or "").strip()
        # Don't overwrite a stored key with the masked placeholder
        if val and "•" not in val:
            _set("google_calendar_api_key", val)
    db.commit()
    # Drop the cache so the next /portal/calendar/upcoming refetches
    try:
        import google_calendar as _cal
        _cal.clear_cache()
    except Exception:
        pass
    return {"success": True}


@router.post("/admin/google-calendar/test")
def admin_test_google_calendar(request: Request, db: Session = Depends(get_db)):
    """Hit the configured calendar right now and report what came back —
    useful when the admin's setting up to verify the keys work."""
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    import google_calendar as _cal
    if not _cal.is_configured(db):
        return {"ok": False, "error": "google_calendar_id and google_calendar_api_key must both be set"}
    # Force a refresh
    _cal.clear_cache()
    events = _cal.upcoming_events(db, max_results=3)
    return {
        "ok": True,
        "event_count": len(events),
        "sample": events[:3],
    }


@router.get("/portal/verse-of-the-day")
def portal_verse_of_the_day():
    """Today's verse. Day-of-year indexed so the rotation is stable and
    every member sees the same verse on the same day."""
    today = date.today()
    idx = (today.toordinal()) % len(_VERSE_OF_DAY)
    v = _VERSE_OF_DAY[idx]
    return {
        "date": today.isoformat(),
        "text": v["text"],
        "reference": v["ref"],
    }


def _profile_missing_for(member: Member, db: Session) -> dict:
    """Compute which profile fields are missing for a member. Combines:
      - missing_fields from the central rfm-database (email, gender, address, …)
      - home_church_id check (we want every member affiliated with one)

    Returns a prioritised list — most useful first — for the progressive
    profile prompt on the portal Home tab.
    """
    out = {
        "central_synced": False,
        "missing": [],  # list of field codes in display order
        "current": {},  # current value per field (for pre-fill / 'looks right?' UX)
    }
    if not member.external_member_id:
        # Without a central link we can't enrich; the portal UI hides the card
        return out
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        return out
    try:
        r = _rfm.get_member(member.external_member_id, db=db)
        if not r.ok or not isinstance(r.data, dict):
            return out
    except Exception:
        return out

    central = r.data
    out["central_synced"] = True
    out["current"] = {
        "email": (central.get("email") or "").strip(),
        "gender": central.get("gender") or "",
        "physical_address": (central.get("physical_address") or "").strip(),
        "suburb": (central.get("suburb") or "").strip(),
        "city": (central.get("city") or "").strip(),
        "date_of_birth": central.get("date_of_birth") or "",
        "marital_status": central.get("marital_status") or "",
        "home_church_id": str(central.get("home_church_id") or "") or "",
        "family_id": str(central.get("family_id") or "") or "",
    }

    # Display order — most useful first
    ordered: List[str] = []
    if not out["current"]["email"]:
        ordered.append("email")
    if not out["current"]["gender"]:
        ordered.append("gender")
    if not out["current"]["home_church_id"]:
        ordered.append("home_church")
    if not out["current"]["physical_address"]:
        ordered.append("address")
    if not out["current"]["date_of_birth"]:
        ordered.append("date_of_birth")
    if not out["current"]["marital_status"]:
        ordered.append("marital_status")
    # Married but not yet linked to a family — invite them to set up
    # a family record by picking their spouse from the directory.
    if (out["current"]["marital_status"] or "").upper() == "MARRIED" and not out["current"]["family_id"]:
        ordered.append("spouse")

    out["missing"] = ordered
    return out


@router.get("/portal/profile/full")
def portal_profile_full(request: Request, db: Session = Depends(get_db)):
    """Comprehensive profile snapshot for the /portal/profile page —
    pulls everything we know about the caller from local + central."""
    member = _require_logged_in_member(request, db)

    # ---- Local: departments, HoD status, leadership flags ----
    member = db.query(Member).options(
        joinedload(Member.departments).joinedload(MemberDepartment.department).joinedload(Department.category)
    ).filter(Member.id == member.id).first()

    approved_departments = []
    pending_departments = []
    for md in member.departments:
        if not md.department:
            continue
        record = {
            "department_name": md.department.name,
            "category_name": md.department.category.name if md.department.category else None,
            "status": md.status or "pending",
        }
        if (md.status or "") == "approved":
            approved_departments.append(record)
        elif (md.status or "") == "pending":
            pending_departments.append(record)

    leadership_roles: List[str] = []
    if member.leadership_roles:
        try:
            leadership_roles = (
                json.loads(member.leadership_roles)
                if isinstance(member.leadership_roles, str)
                else list(member.leadership_roles)
            )
        except (ValueError, TypeError):
            leadership_roles = []

    hod_departments = [
        {"name": d.name, "role": _dept_role_for(d, member.id)}
        for d in db.query(Department).filter(_leads_dept_filter(member.id)).all()
    ]
    led_home_churches = [
        {"id": hc.id, "name": hc.name}
        for hc in db.query(HomeChurch).filter(HomeChurch.leader_member_id == member.id).all()
    ]

    # ---- Central: personal + faith info ----
    central_info: dict = {}
    family_info = None
    assembly_name = None
    home_church_info = None

    if member.external_member_id and _rfm.is_enabled(db) and _rfm.is_configured(db):
        try:
            r = _rfm.get_member(member.external_member_id, db=db)
            if r.ok and isinstance(r.data, dict):
                c = r.data
                central_info = {
                    "first_name": (c.get("first_name") or "").strip(),
                    "last_name": (c.get("last_name") or "").strip(),
                    "preferred_name": (c.get("preferred_name") or "").strip(),
                    "phone": (c.get("phone") or "").strip(),
                    "alternate_phone": (c.get("alternate_phone") or "").strip(),
                    "email": (c.get("email") or "").strip(),
                    "gender": c.get("gender") or "",
                    "date_of_birth": c.get("date_of_birth") or "",
                    "marital_status": c.get("marital_status") or "",
                    "physical_address": (c.get("physical_address") or "").strip(),
                    "suburb": (c.get("suburb") or "").strip(),
                    "city": (c.get("city") or "").strip(),
                    "postal_code": (c.get("postal_code") or "").strip(),
                    "occupation": (c.get("occupation") or "").strip(),
                    "membership_status": c.get("membership_status") or "",
                    "membership_date": c.get("membership_date") or "",
                    "emergency_contact_name": (c.get("emergency_contact_name") or "").strip(),
                    "emergency_contact_phone": (c.get("emergency_contact_phone") or "").strip(),
                    "ministries": [
                        {"id": m.get("id"), "name": m.get("name") or ""}
                        for m in (c.get("ministries") or [])
                        if (m.get("name") or "").strip()
                    ],
                    "is_profile_complete": bool(c.get("is_profile_complete")),
                    "missing_fields": c.get("missing_fields") or [],
                }

                # Resolve home church via local mirror so we get meeting day/time
                hc_id = c.get("home_church_id")
                if hc_id:
                    local_hc = db.query(HomeChurch).filter(
                        HomeChurch.external_home_church_id == str(hc_id)
                    ).first()
                    if local_hc:
                        home_church_info = {
                            "id": local_hc.id,
                            "name": local_hc.name,
                            "suburb": local_hc.suburb or "",
                            "address": local_hc.address or "",
                            "meeting_day": local_hc.meeting_day,
                            "meeting_time": local_hc.meeting_time or "",
                            "leader_name": local_hc.leader.full_name if local_hc.leader else None,
                        }

                # Family info — fetch the full family so we can show partner
                if c.get("family_id"):
                    try:
                        fr = _rfm.get_family(str(c["family_id"]), db=db)
                        if fr.ok and isinstance(fr.data, dict):
                            fam = fr.data
                            members_payload = fam.get("members") or []
                            others = [
                                {
                                    "id": m.get("id"),
                                    "full_name": " ".join(filter(None, [m.get("first_name"), m.get("last_name")])).strip() or "—",
                                    "family_role": (m.get("family_role") or "").strip(),
                                }
                                for m in members_payload
                                if str(m.get("id") or "") != str(member.external_member_id)
                            ]
                            family_info = {
                                "id": fam.get("id"),
                                "name": fam.get("name") or "",
                                "my_role": c.get("family_role") or "",
                                "others": others,
                            }
                    except Exception:
                        pass

                # Assembly name lookup (used for header chip)
                try:
                    ar = _rfm.list_assemblies(db=db)
                    if ar.ok:
                        items = ar.data if isinstance(ar.data, list) else (ar.data or {}).get("data") or []
                        target = str(c.get("assembly_id") or member.external_assembly_id or "")
                        if target:
                            for a in items:
                                if str(a.get("id") or "") == target:
                                    assembly_name = a.get("name")
                                    break
                except Exception:
                    pass
        except Exception:
            pass

    return {
        "member_id": member.id,
        "full_name": member.full_name,
        "phone": central_info.get("phone") or member.phone,
        "email": central_info.get("email") or (member.email or ""),
        "address": central_info.get("physical_address") or (member.address or ""),
        "central_synced": bool(member.external_member_id and central_info),
        "assembly_name": assembly_name or "",
        "personal": {
            "preferred_name": central_info.get("preferred_name", ""),
            "alternate_phone": central_info.get("alternate_phone", ""),
            "gender": central_info.get("gender", ""),
            "date_of_birth": central_info.get("date_of_birth", ""),
            "marital_status": central_info.get("marital_status", ""),
            "suburb": central_info.get("suburb", ""),
            "city": central_info.get("city", ""),
            "postal_code": central_info.get("postal_code", ""),
            "occupation": central_info.get("occupation", ""),
            "membership_status": central_info.get("membership_status", ""),
            "membership_date": central_info.get("membership_date", ""),
            "emergency_contact_name": central_info.get("emergency_contact_name", ""),
            "emergency_contact_phone": central_info.get("emergency_contact_phone", ""),
        },
        "ministries": central_info.get("ministries", []),
        "home_church": home_church_info,
        "family": family_info,
        "departments": {
            "approved": approved_departments,
            "pending": pending_departments,
            "hod": hod_departments,
        },
        "led_home_churches": led_home_churches,
        "leadership_roles": leadership_roles,
        "missing_fields": central_info.get("missing_fields", []),
    }


@router.get("/portal/profile/missing")
def portal_profile_missing(request: Request, db: Session = Depends(get_db)):
    """Returns the prioritised list of missing profile fields for the
    logged-in member. Used by the 'help us serve you better' prompt
    on the portal Home tab."""
    member = _require_logged_in_member(request, db)
    return _profile_missing_for(member, db)


@router.get("/portal/home-churches")
def portal_home_churches(request: Request, db: Session = Depends(get_db)):
    """Public-to-logged-in-members list of home churches the member can
    pick from for the 'add my home church' prompt. We only show active
    ones that are linked to a central record (so the enrich step has a
    UUID to send)."""
    _require_logged_in_member(request, db)
    rows = (
        db.query(HomeChurch)
        .filter(HomeChurch.is_active == True)
        .order_by(HomeChurch.name)
        .all()
    )
    return [
        {
            "id": hc.id,
            "external_id": hc.external_home_church_id,
            "name": hc.name,
            "suburb": hc.suburb or "",
            "meeting_day": hc.meeting_day,
            "meeting_time": hc.meeting_time or "",
        }
        for hc in rows
        if hc.external_home_church_id  # need a central UUID for the PATCH
    ]


_VALID_ENRICH_FIELDS = {
    # central API field name -> local mirror field name (for local sync too)
    "email": "email",
    "physical_address": "address",
    "suburb": None,
    "gender": None,
    "date_of_birth": None,
    "marital_status": None,
    "home_church_id": None,
    # Pseudo-field: 'spouse' creates a family centrally instead of PATCHing
    # the member directly. Handled in a separate branch below.
    "spouse": None,
}


@router.get("/portal/profile/spouse-search")
def portal_spouse_search(
    q: str = Query(..., min_length=2),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Look up potential spouses by name or phone in the central database.
    Excludes the caller themselves; returns lightweight rows for the picker."""
    member = _require_logged_in_member(request, db)
    if not member.external_member_id:
        raise HTTPException(status_code=400, detail="Your record isn't linked to the central database yet.")
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        raise HTTPException(status_code=503, detail="Search isn't available right now.")

    assembly_id = member.external_assembly_id or _resolve_default_assembly_id(db)
    r = _rfm.search_members(
        search=q.strip(),
        assembly_id=str(assembly_id) if assembly_id else None,
        page=1, size=15, db=db,
    )
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")
    items = r.data if isinstance(r.data, list) else (r.data or {}).get("data") or []
    my_id = str(member.external_member_id)
    out = []
    for c in items:
        cid = str(c.get("id") or "")
        if not cid or cid == my_id:
            continue
        out.append({
            "external_member_id": cid,
            "full_name": " ".join(filter(None, [c.get("first_name"), c.get("last_name")])).strip() or "—",
            "phone": (c.get("phone") or "").strip().replace(" ", ""),
            "gender": c.get("gender") or "",
            "suburb": (c.get("suburb") or "").strip(),
            "marital_status": c.get("marital_status") or "",
            "has_family": bool(c.get("family_id")),
        })
    return {"matches": out}


@router.post("/portal/profile/enrich")
def portal_profile_enrich(payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Member submits a single missing field. Validates, then PATCHes the
    central rfm-database. Local mirror is updated for the fields it tracks
    (email / address) so the portal sees the change immediately."""
    member = _require_logged_in_member(request, db)
    if not member.external_member_id:
        raise HTTPException(status_code=400, detail="Your record isn't linked to the central database yet.")
    if not _rfm.is_enabled(db) or not _rfm.is_configured(db):
        raise HTTPException(status_code=503, detail="Central database integration isn't available right now.")

    field = (payload.get("field") or "").strip()
    raw_value = payload.get("value")

    if field not in _VALID_ENRICH_FIELDS:
        raise HTTPException(status_code=400, detail=f"Unknown field: {field}")

    # ---- 'spouse' is a special case: create a family centrally ----
    if field == "spouse":
        spouse_id = (raw_value or "").strip()
        if not spouse_id:
            raise HTTPException(status_code=400, detail="Pick your spouse from the list.")

        # Verify spouse exists and isn't already in a family
        sr = _rfm.get_member(spouse_id, db=db)
        if not sr.ok or not isinstance(sr.data, dict):
            raise HTTPException(status_code=400, detail="Couldn't find that member.")
        spouse = sr.data
        if str(spouse.get("id") or "") == str(member.external_member_id):
            raise HTTPException(status_code=400, detail="You can't be your own spouse 🙂")
        if spouse.get("family_id"):
            raise HTTPException(
                status_code=400,
                detail=f"{spouse.get('first_name', 'That member')} is already part of a family. An admin can merge if needed.",
            )

        # Resolve assembly + caller's last name for the family name
        assembly_id = member.external_assembly_id or _resolve_default_assembly_id(db)
        if not assembly_id:
            raise HTTPException(status_code=400, detail="Could not resolve assembly for new family.")

        caller_last = ""
        try:
            caller_r = _rfm.get_member(member.external_member_id, db=db)
            if caller_r.ok and isinstance(caller_r.data, dict):
                caller_last = (caller_r.data.get("last_name") or "").strip()
        except Exception:
            pass
        family_name = f"{caller_last} family" if caller_last else "Family"

        # 1) Create family with caller as head
        cf = _rfm.create_family({
            "assembly_id": str(assembly_id),
            "name": family_name[:120],
            "head_member_id": str(member.external_member_id),
        }, db=db)
        if not cf.ok or not isinstance(cf.data, dict):
            raise HTTPException(status_code=502, detail=f"Central API error: {cf.error or 'create family failed'}")
        family_id = cf.data.get("id") or (cf.data.get("data") or {}).get("id")
        if not family_id:
            raise HTTPException(status_code=502, detail="Central API didn't return a family id.")

        # 2) Add spouse to the family
        am = _rfm.add_family_member(str(family_id), {
            "member_id": str(spouse_id),
            "family_role": "SPOUSE",
        }, db=db)
        if not am.ok:
            raise HTTPException(status_code=502, detail=f"Central API error adding spouse: {am.error}")

        # 3) Make sure spouse's marital_status is MARRIED (no-op if already set)
        if (spouse.get("marital_status") or "").upper() != "MARRIED":
            try:
                _rfm.update_member(str(spouse_id), {"marital_status": "MARRIED"}, db=db)
            except Exception:
                pass

        _log_member_action(
            request, db, member, "create_family", "member", member.id,
            f"Created family with spouse {spouse_id}",
        )
        db.commit()

        return {
            "success": True,
            "field": "spouse",
            "family_id": str(family_id),
            "missing": _profile_missing_for(member, db).get("missing", []),
        }

    # Validate per-field shape
    central_value: Any = None
    if field == "email":
        v = (raw_value or "").strip()
        if not v or "@" not in v or "." not in v.split("@")[-1]:
            raise HTTPException(status_code=400, detail="That doesn't look like a valid email address.")
        central_value = v
    elif field == "gender":
        v = (raw_value or "").strip().upper()
        if v not in {"MALE", "FEMALE"}:
            raise HTTPException(status_code=400, detail="Pick Male or Female.")
        central_value = v
    elif field == "physical_address":
        v = (raw_value or "").strip()
        if len(v) < 4:
            raise HTTPException(status_code=400, detail="Please enter your address.")
        central_value = v[:300]
    elif field == "suburb":
        v = (raw_value or "").strip()
        if not v:
            raise HTTPException(status_code=400, detail="Please enter your suburb.")
        central_value = v[:100]
    elif field == "date_of_birth":
        v = (raw_value or "").strip()
        try:
            date.fromisoformat(v[:10])
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Date should look like YYYY-MM-DD.")
        central_value = v[:10]
    elif field == "marital_status":
        v = (raw_value or "").strip().upper()
        if v not in {"SINGLE", "MARRIED", "WIDOWED", "DIVORCED"}:
            raise HTTPException(status_code=400, detail="Pick one of: Single, Married, Widowed, Divorced.")
        central_value = v
    elif field == "home_church_id":
        v = (raw_value or "").strip()
        if not v:
            raise HTTPException(status_code=400, detail="Pick a home church.")
        # Verify it's a known active home church on this portal (we sent the list)
        hc = db.query(HomeChurch).filter(HomeChurch.external_home_church_id == v).first()
        if not hc:
            raise HTTPException(status_code=400, detail="That home church isn't on our list anymore.")
        central_value = v

    # PATCH central
    r = _rfm.update_member(member.external_member_id, {field: central_value}, db=db)
    if not r.ok:
        raise HTTPException(status_code=502, detail=f"Central API error: {r.error}")

    # Mirror locally for the fields we keep
    local_field = _VALID_ENRICH_FIELDS.get(field)
    if local_field == "email":
        member.email = central_value
        member.external_synced_at = datetime.utcnow()
        db.commit()
    elif local_field == "address":
        member.address = central_value
        member.external_synced_at = datetime.utcnow()
        db.commit()

    _log_member_action(
        request, db, member, "profile_enrich", "member", member.id,
        f"Updated {field}",
    )
    db.commit()

    return {"success": True, "field": field, "missing": _profile_missing_for(member, db).get("missing", [])}


@router.get("/portal/announcements")
def portal_announcements(request: Request, db: Session = Depends(get_db)):
    """Active, in-window announcements for the logged-in member, pinned first."""
    _require_logged_in_member(request, db)
    now = datetime.utcnow()
    rows = (
        db.query(Announcement)
        .order_by(Announcement.pinned.desc(), Announcement.starts_at.desc().nullsfirst(),
                  Announcement.created_at.desc())
        .all()
    )
    visible = [a for a in rows if _is_visible_now(a, now)]
    return [_serialize_announcement(a) for a in visible]


# ---- Admin CRUD ----

def _parse_dt(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    # Accept ISO with or without seconds; allow "YYYY-MM-DD" and "YYYY-MM-DDTHH:MM"
    try:
        if len(s) == 10:
            return datetime.fromisoformat(s + "T00:00:00")
        if len(s) == 16:
            return datetime.fromisoformat(s + ":00")
        # Strip trailing Z
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except ValueError:
        return None


@router.get("/admin/announcements")
def admin_list_announcements(request: Request, db: Session = Depends(get_db)):
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    rows = (
        db.query(Announcement)
        .options(joinedload(Announcement.created_by))
        .order_by(Announcement.pinned.desc(), Announcement.created_at.desc())
        .all()
    )
    return [_serialize_announcement(a) for a in rows]


@router.post("/admin/announcements")
def admin_create_announcement(payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    from routers.pages import is_authenticated, get_admin_identity
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")

    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")
    identity = get_admin_identity(request) or {}

    a = Announcement(
        title=title[:200],
        body=(payload.get("body") or "").strip() or None,
        pinned=bool(payload.get("pinned", False)),
        is_active=bool(payload.get("is_active", True)),
        starts_at=_parse_dt(payload.get("starts_at")),
        ends_at=_parse_dt(payload.get("ends_at")),
        link_url=(payload.get("link_url") or "").strip() or None,
        link_label=(payload.get("link_label") or "").strip()[:80] or None,
        created_by_member_id=identity.get("member_id"),
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    _log_admin_action(request, db, "announcement_create", "announcement", a.id, title[:120])
    db.commit()

    # Best-effort push for pinned + currently-visible announcements
    if a.pinned and _is_visible_now(a, datetime.utcnow()):
        try:
            import push_service
            if push_service.is_configured(db):
                push_service.send_to_all(
                    db,
                    title=a.title,
                    body=(a.body or "")[:200],
                    url=a.link_url or "/portal",
                    tag=f"announce-{a.id}",
                )
        except Exception:
            pass

    return _serialize_announcement(a)


@router.put("/admin/announcements/{announcement_id}")
def admin_update_announcement(
    announcement_id: int,
    payload: dict = Body(...),
    request: Request = None,
    db: Session = Depends(get_db),
):
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    a = db.query(Announcement).filter(Announcement.id == announcement_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="Announcement not found")

    if "title" in payload:
        title = (payload.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")
        a.title = title[:200]
    if "body" in payload:
        a.body = (payload.get("body") or "").strip() or None
    if "pinned" in payload:
        a.pinned = bool(payload["pinned"])
    if "is_active" in payload:
        a.is_active = bool(payload["is_active"])
    if "starts_at" in payload:
        a.starts_at = _parse_dt(payload.get("starts_at"))
    if "ends_at" in payload:
        a.ends_at = _parse_dt(payload.get("ends_at"))
    if "link_url" in payload:
        a.link_url = (payload.get("link_url") or "").strip() or None
    if "link_label" in payload:
        a.link_label = (payload.get("link_label") or "").strip()[:80] or None

    db.commit()
    db.refresh(a)
    _log_admin_action(request, db, "announcement_update", "announcement", a.id, a.title[:120])
    db.commit()
    return _serialize_announcement(a)


@router.delete("/admin/announcements/{announcement_id}")
def admin_delete_announcement(announcement_id: int, request: Request, db: Session = Depends(get_db)):
    from routers.pages import is_authenticated
    if not is_authenticated(request):
        raise HTTPException(status_code=403, detail="Admin only")
    a = db.query(Announcement).filter(Announcement.id == announcement_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="Announcement not found")
    title = a.title
    db.delete(a)
    db.commit()
    _log_admin_action(request, db, "announcement_delete", "announcement", announcement_id, title[:120])
    db.commit()
    return {"success": True}
