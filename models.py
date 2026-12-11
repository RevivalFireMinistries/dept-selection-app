from sqlalchemy import Column, Integer, String, DateTime, Date, Text, ForeignKey, UniqueConstraint, Boolean
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base


class Category(Base):
    __tablename__ = "categories"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    max_selections = Column(Integer, nullable=False, default=1)  # Max departments selectable from this category
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    departments = relationship("Department", back_populates="category")


class Department(Base):
    __tablename__ = "departments"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    category_id = Column(Integer, ForeignKey("categories.id", ondelete="SET NULL"), nullable=True)
    hod_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    # Incoming HOD staged during a selection campaign. Kept separate from
    # hod_member_id so re-defining a leader doesn't disrupt the CURRENT HOD's
    # visibility of their team mid-campaign — it's swapped into hod_member_id
    # at publish, then cleared.
    pending_hod_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    # Vice-leader: same operational rights as the HOD (view team, campaign
    # preview, meetings) but kept a distinct role everywhere. Mirrors the HOD
    # fields: vice_member_id is live, pending_vice_member_id is the incoming vice
    # staged during a campaign and swapped in at publish. rfm-database is the
    # source of truth for both leader and vice (departments.leader_id/vice_id);
    # these are the local read-cache the ~40 HOD consumers already read.
    vice_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    pending_vice_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    # Soft "drop" flag. A dropped department disappears from every picker and
    # from new assignments, but the row (and all year-scoped service history in
    # department_selections) survives — a hard delete would cascade and erase it.
    is_active = Column(Boolean, nullable=False, server_default="true")
    # Whether members may opt into this department themselves during a campaign.
    # False = admin-assigned only: hidden from the public picker, but admins can
    # still assign members to it. Does not affect any other use of the department.
    public_selectable = Column(Boolean, nullable=False, server_default="true")
    # Clarifying prompt shown to members when they select this department (e.g.
    # "Couples Ministry Committee is a leadership role on the committee — not the
    # same as joining Couples Ministry"). note_severity drives the styling:
    # 'info' (neutral) or 'warning' (prominent, for easily-confused choices).
    selection_note = Column(Text, nullable=True)
    note_severity = Column(String, nullable=False, server_default="info")
    # When True and no custom selection_note is set, the shared default note
    # (Settings: selectionNoteDefaultTemplate) is shown, tailored with this
    # department's name. A custom selection_note always overrides it. Lets admins
    # flag a confusing department (e.g. any "… Committee") without retyping the
    # same wording each time.
    use_default_note = Column(Boolean, nullable=False, server_default="false")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Link to the central rfm-database department record. Same pattern we use
    # for members — gated by RFM_API_INTEGRATION_ENABLED, populated on first
    # sync, kept in lockstep on every CRUD edit.
    external_department_id = Column(String(36), nullable=True, index=True)
    external_synced_at = Column(DateTime(timezone=True), nullable=True)

    category = relationship("Category", back_populates="departments")
    hod = relationship("Member", foreign_keys=[hod_member_id])
    pending_hod = relationship("Member", foreign_keys=[pending_hod_member_id])
    vice = relationship("Member", foreign_keys=[vice_member_id])
    pending_vice = relationship("Member", foreign_keys=[pending_vice_member_id])
    member_departments = relationship("MemberDepartment", back_populates="department", cascade="all, delete-orphan")
    meetings = relationship("Meeting", back_populates="department", cascade="all, delete-orphan")


class Member(Base):
    __tablename__ = "members"

    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    email = Column(String, nullable=False, default="")
    address = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Leadership roles: JSON array e.g. ["deacon", "elder"] - "hod" is derived from departments
    leadership_roles = Column(Text, nullable=True)
    # Authentication
    password_hash = Column(String, nullable=True)
    is_active = Column(Boolean, nullable=False, server_default="true")
    reset_token = Column(String, nullable=True)
    reset_token_expires = Column(DateTime(timezone=True), nullable=True)
    # Set when an admin resets someone to a temporary password. Checked
    # AFTER authentication, whichever way they authenticated, so it holds
    # whether single sign-on is on or off.
    must_change_password = Column(Boolean, nullable=False, server_default="false")
    # Email verification (set after the user clicks the link in their welcome
    # email). null email_verified_at = unverified — portal shows a banner
    # nudging them to verify, but doesn't block login.
    email_verified_at = Column(DateTime(timezone=True), nullable=True)
    email_verification_token = Column(String, nullable=True)
    email_verification_expires = Column(DateTime(timezone=True), nullable=True)
    # Clerk identity mirror key. Populated either at invite time (Phase 5b
    # bulk import) or lazily on first sign-in via clerk_auth.get_clerk_member.
    # Nullable while we're dual-mode with the legacy phone+password session.
    # Unique on the DB side so a single Clerk identity can't accidentally
    # link to two portal rows.
    clerk_user_id = Column(String(64), nullable=True, unique=True, index=True)
    # Link to the central rfm-database (the source of truth for member info).
    # external_member_id holds the API's UUID once matched; null means we
    # haven't matched this local member to the API yet (legacy or orphan).
    external_member_id = Column(String(36), nullable=True, index=True)
    # 'matched' / 'ambiguous' / 'unmatched' / 'manual' / null
    external_match_status = Column(String(20), nullable=True)
    # When we last pulled fresh data from the API for this member
    external_synced_at = Column(DateTime(timezone=True), nullable=True)
    # Assembly UUID this member belongs to (drives multi-tenant scoping when
    # the central API has more than one church).
    external_assembly_id = Column(String(36), nullable=True, index=True)
    # Surveys: members granted this flag by an admin can build and share surveys.
    can_create_surveys = Column(Boolean, nullable=False, server_default="false")
    # Kingdom Gateway: members granted this flag by a portal admin can create
    # and manage KG cycles, mark attendance/milestones, and enter onsite
    # exam marks from the portal's admin section. Typically set for members
    # in the "Kingdom Gateway" department but the assignment is per-member
    # (not per-department) so a pastor or visiting facilitator can also be
    # granted without changing their primary department.
    kg_manager = Column(Boolean, nullable=False, server_default="false")
    # KG teacher pool. Marked by the team — the session-edit teacher picker
    # defaults to showing only members with this flag, but allows picking
    # any member if needed (a visiting speaker, for example). Separate from
    # kg_manager because the two roles are independent — most teachers
    # don't need to manage the cycle, and most managers aren't the ones
    # teaching the lessons.
    kg_teacher = Column(Boolean, nullable=False, server_default="false")
    # Self-requested interest in joining Kingdom Gateway. Members who haven't
    # completed the course see a button on their profile that flips this to
    # true; the KG team's dashboard shows them under an "Interested" filter
    # where they can be bulk-invited to the next cycle. Auto-cleared when
    # the team invites them (the INVITED enrollment is the canonical record
    # from that point onward).
    kg_interested = Column(Boolean, nullable=False, server_default="false")
    kg_interested_at = Column(DateTime(timezone=True), nullable=True)

    departments = relationship("MemberDepartment", back_populates="member", cascade="all, delete-orphan")
    appeals = relationship("Appeal", back_populates="member", cascade="all, delete-orphan")


class MemberDepartment(Base):
    __tablename__ = "member_departments"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)
    department_id = Column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Approval workflow fields (nullable with server defaults for migration compatibility)
    source = Column(String, nullable=True, server_default="member")  # "member" or "admin"
    status = Column(String, nullable=True, server_default="pending")  # "pending", "approved", "rejected"
    replaced_by_id = Column(Integer, ForeignKey("member_departments.id"), nullable=True)
    admin_note = Column(String, nullable=True)
    status_changed_at = Column(DateTime(timezone=True), nullable=True)

    member = relationship("Member", back_populates="departments")
    department = relationship("Department", back_populates="member_departments")
    replaced_by = relationship("MemberDepartment", remote_side=[id], foreign_keys=[replaced_by_id])

    __table_args__ = (
        UniqueConstraint("member_id", "department_id", name="unique_member_department"),
    )


class DepartmentSelection(Base):
    """Year-stamped department selections — the staging area for a new
    selection cycle AND the per-year service history.

    `member_departments` stays the single LIVE operational set (read by the
    department roster, autopilot pools, central sync, meetings, etc.). This
    table is where a new cycle (e.g. 2027) is built and reviewed WITHOUT
    touching the live set; at publish the approved rows for the campaign year
    are swapped into `member_departments`, and the outgoing year is snapshotted
    here so every year's roster stays viewable as history.

    Mirrors MemberDepartment's workflow columns so the review logic/UI is
    reusable, plus a `year` dimension and a (member, department, year) unique
    key so multiple cycles coexist.
    """
    __tablename__ = "department_selections"

    id = Column(Integer, primary_key=True, index=True)
    year = Column(Integer, nullable=False, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)
    department_id = Column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    source = Column(String, nullable=True, server_default="member")   # "member" | "admin"
    status = Column(String, nullable=True, server_default="pending")  # "pending" | "approved" | "rejected"
    replaced_by_id = Column(Integer, ForeignKey("department_selections.id"), nullable=True)
    admin_note = Column(String, nullable=True)
    status_changed_at = Column(DateTime(timezone=True), nullable=True)

    member = relationship("Member")
    department = relationship("Department")
    replaced_by = relationship("DepartmentSelection", remote_side=[id], foreign_keys=[replaced_by_id])

    __table_args__ = (
        UniqueConstraint("member_id", "department_id", "year", name="unique_member_department_year"),
    )


class DepartmentLeadership(Base):
    """Year-stamped leadership HISTORY: who led (and vice-led) each department in
    a given year. The live leader/vice stay on Department (mirroring central
    rfm-database, the source of truth); this table is the per-year snapshot,
    written at publish — exactly how department_selections is history to the
    live member_departments. Lets 2026's leadership stay viewable after 2027
    publishes. members are SET NULL so a deleted member doesn't erase the record
    of the year."""
    __tablename__ = "department_leadership"

    id = Column(Integer, primary_key=True, index=True)
    year = Column(Integer, nullable=False, index=True)
    department_id = Column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=False)
    leader_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    vice_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    department = relationship("Department")
    leader = relationship("Member", foreign_keys=[leader_member_id])
    vice = relationship("Member", foreign_keys=[vice_member_id])

    __table_args__ = (
        UniqueConstraint("department_id", "year", name="unique_department_leadership_year"),
    )


class Appeal(Base):
    __tablename__ = "appeals"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)

    # What they're appealing against (department they don't want)
    unwanted_department_id = Column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=True)

    # What they want instead
    wanted_department_id = Column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=True)

    # Member's reason for appeal
    reason = Column(String, nullable=True)

    # Status: "pending", "approved", "rejected"
    status = Column(String, nullable=False, default="pending")

    # Admin response
    admin_response = Column(String, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    member = relationship("Member", back_populates="appeals")
    unwanted_department = relationship("Department", foreign_keys=[unwanted_department_id])
    wanted_department = relationship("Department", foreign_keys=[wanted_department_id])


class Settings(Base):
    __tablename__ = "settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String, unique=True, nullable=False)
    value = Column(String, nullable=False)


class Meeting(Base):
    __tablename__ = "meetings"

    id = Column(Integer, primary_key=True, index=True)
    department_id = Column(Integer, ForeignKey("departments.id", ondelete="CASCADE"), nullable=True)  # Nullable for general meetings
    created_by_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    meeting_date = Column(Date, nullable=False)
    start_slot = Column(Integer, nullable=False)  # 0-47 (30-min slots, 0=00:00, 1=00:30, etc.)
    end_slot = Column(Integer, nullable=False)    # Exclusive end slot
    location = Column(String(200), nullable=True)
    meeting_link = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Meeting type fields
    is_general = Column(Integer, nullable=True, server_default="0")  # 1 = all leaders meeting
    target_department_ids = Column(Text, nullable=True)  # JSON array of department IDs for multi-dept meetings
    target_member_ids = Column(Text, nullable=True)  # JSON array of member IDs for individual invites
    target_leadership_roles = Column(Text, nullable=True)  # JSON array of roles e.g. ["hod", "deacon", "elder"]

    # Recurrence fields
    recurrence_group_id = Column(String(36), nullable=True, index=True)  # UUID linking recurring meetings

    department = relationship("Department", back_populates="meetings")
    created_by = relationship("Member", foreign_keys=[created_by_id])
    rsvps = relationship("MeetingRSVP", back_populates="meeting", cascade="all, delete-orphan")


class MeetingRSVP(Base):
    __tablename__ = "meeting_rsvps"

    id = Column(Integer, primary_key=True, index=True)
    meeting_id = Column(Integer, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)
    response = Column(String(20), server_default="pending")  # pending, attending, not_attending
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint('meeting_id', 'member_id', name='uq_meeting_member'),
    )

    meeting = relationship("Meeting", back_populates="rsvps")
    member = relationship("Member")


class NotificationConfig(Base):
    """Configuration for each notification event type"""
    __tablename__ = "notification_configs"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(50), unique=True, nullable=False)  # e.g., "meeting_created"
    email_enabled = Column(Integer, nullable=True, server_default="1")  # 1=enabled, 0=disabled
    email_template = Column(Text, nullable=True)  # Custom template override
    sms_enabled = Column(Integer, nullable=True, server_default="0")  # Future
    push_enabled = Column(Integer, nullable=True, server_default="0")  # Future
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class NotificationLog(Base):
    """Audit log of sent notifications"""
    __tablename__ = "notification_logs"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(50), nullable=False)
    channel = Column(String(20), nullable=False)  # "email", "sms", "push"
    recipient_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    recipient_email = Column(String(200), nullable=True)
    recipient_phone = Column(String(50), nullable=True)
    subject = Column(String(200), nullable=True)
    body = Column(Text, nullable=True)
    status = Column(String(20), nullable=True, server_default="pending")  # pending, sent, failed
    error_message = Column(Text, nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    recipient = relationship("Member", foreign_keys=[recipient_id])


class PosterRequest(Base):
    """Poster/design request submitted by members"""
    __tablename__ = "poster_requests"

    id = Column(Integer, primary_key=True, index=True)
    requester_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)

    # Form fields
    event_name = Column(String(200), nullable=False)
    ministry_department = Column(String(200), nullable=True)  # Optional
    event_date = Column(Date, nullable=False)
    event_time = Column(String(100), nullable=False)
    venue_platform = Column(String(200), nullable=False)
    # Speakers stored as JSON array: [{"name": "John", "role": "host"}, {"name": "Mary", "role": "guest"}]
    speakers = Column(Text, nullable=True)
    theme_tagline = Column(String(300), nullable=True)
    scripture = Column(String(500), nullable=True)
    target_audience = Column(String(200), nullable=True)
    purpose = Column(String(50), nullable=False)  # invitation, information, reminder, registration
    # Output formats stored as JSON array: ["projector", "social_media", "print"]
    output_formats = Column(Text, nullable=True)
    additional_notes = Column(Text, nullable=True)

    # Workflow
    status = Column(String(20), nullable=False, server_default="pending")  # pending, acknowledged, completed
    acknowledged_by_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    requester = relationship("Member", foreign_keys=[requester_id])
    acknowledged_by = relationship("Member", foreign_keys=[acknowledged_by_id])


class ProgramTemplate(Base):
    """Reusable program template tied to a day of week"""
    __tablename__ = "program_templates"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)  # e.g. "SUNDAY SERVICE"
    day_of_week = Column(Integer, nullable=False)  # 0=Monday, 1=Tuesday, ... 6=Sunday (Python weekday)
    location_type = Column(String(20), nullable=False, server_default="onsite")  # "onsite" or "online"
    # JSON array: [{"time": "09:30", "item": "Prayer"}, ...]
    program_items = Column(Text, nullable=False)
    # JSON array: [{"role": "Prayer", "name": "Dcns Gohodo"}, ...]
    participants = Column(Text, nullable=False)
    # JSON array of announcement strings
    admin_announcements = Column(Text, nullable=False, server_default="[]")
    pastors_announcements = Column(Text, nullable=False, server_default="[]")
    prayer_points = Column(Text, nullable=False, server_default="[]")
    # JSON array of support role names: ["Projector", "Livestreaming"]
    support_roles = Column(Text, nullable=False, server_default="[]")
    # Per-role auto-fill rules, JSON:
    #   [{"role": "Preacher", "mode": "fixed", "member_id": 6, "member_name": "..."},
    #    {"role": "Worship",  "mode": "pool",  "pool_dept_id": 13}]
    # mode: "fixed" = always this person; "pool" = rotate fairly through the
    # members of a department (e.g. the Home Church Preachers group).
    role_defaults = Column(Text, nullable=False, server_default="[]")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ServiceProgram(Base):
    """Church service program/order of service"""
    __tablename__ = "service_programs"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)  # e.g. "SUNDAY SERVICE"
    service_date = Column(Date, nullable=False, index=True)
    location_type = Column(String(20), nullable=False, server_default="onsite")  # "onsite" or "online"
    # JSON array: [{"time": "09:30", "item": "Prayer"}, ...]
    program_items = Column(Text, nullable=False)
    # JSON array: [{"role": "Prayer", "name": "Dcns Gohodo"}, ...]
    participants = Column(Text, nullable=False)
    # JSON array of announcement strings: ["Announcement 1", "Announcement 2"]
    admin_announcements = Column(Text, nullable=False, server_default="[]")
    pastors_announcements = Column(Text, nullable=False, server_default="[]")
    prayer_points = Column(Text, nullable=False, server_default="[]")
    status = Column(String(20), nullable=False, server_default="draft")  # "draft", "published"
    # Source template (if this program was created from one). Lets the editor
    # surface support_roles defined on the template even after the program has
    # been saved & re-opened.
    template_id = Column(Integer, ForeignKey("program_templates.id", ondelete="SET NULL"), nullable=True)
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    created_by = relationship("Member", foreign_keys=[created_by_member_id])
    template = relationship("ProgramTemplate", foreign_keys=[template_id])


class ServiceSchedule(Base):
    """Scheduled future service — assigns a date, template, and service manager"""
    __tablename__ = "service_schedules"

    id = Column(Integer, primary_key=True, index=True)
    service_date = Column(Date, nullable=False, index=True)
    template_id = Column(Integer, ForeignKey("program_templates.id", ondelete="SET NULL"), nullable=True)
    service_manager_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    notes = Column(Text, nullable=True)
    # Tracking notification state
    notified_at = Column(DateTime(timezone=True), nullable=True)  # Week-start notification sent
    reminded_at = Column(DateTime(timezone=True), nullable=True)  # Reminder sent (no program yet)
    program_id = Column(Integer, ForeignKey("service_programs.id", ondelete="SET NULL"), nullable=True)  # Linked program once created
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    template = relationship("ProgramTemplate", foreign_keys=[template_id])
    service_manager = relationship("Member", foreign_keys=[service_manager_id])
    program = relationship("ServiceProgram", foreign_keys=[program_id])


class DisplaySubmission(Base):
    """
    Media/content submissions for FirePresenter display.
    Any team leader can submit content to be displayed during services.
    """
    __tablename__ = "display_submissions"

    id = Column(Integer, primary_key=True, index=True)

    # Who submitted
    submitter_name = Column(String, nullable=False)
    submitter_dept = Column(String, nullable=True)
    submitter_phone = Column(String, nullable=True)

    # What to display
    content_type = Column(String, nullable=False)            # sermon_info, scripture, nugget, image, video, powerpoint, announcement
    title = Column(String, nullable=False)
    body = Column(Text, nullable=True)                       # Main text content
    subtitle = Column(String, nullable=True)
    comments = Column(Text, nullable=True)                   # Instructions for the operator

    # File attachment
    file_path = Column(String, nullable=True)
    file_name = Column(String, nullable=True)
    file_size = Column(Integer, nullable=True)

    # When to display
    service_date = Column(Date, nullable=False)
    display_slot = Column(String, nullable=False, server_default="announcements")
    display_duration = Column(Integer, nullable=True)
    display_order = Column(Integer, nullable=True)

    # Workflow
    status = Column(String, nullable=False, server_default="pending")
    reviewed_by = Column(String, nullable=True)
    review_note = Column(String, nullable=True)
    fetched = Column(Boolean, nullable=False, server_default="false")

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SyncedSong(Base):
    """
    Song catalog pushed from FirePresenter.
    The music team picks from these when building a service song list.
    """
    __tablename__ = "synced_songs"

    id = Column(Integer, primary_key=True)  # matches FirePresenter song.id
    title = Column(String, nullable=False)
    author = Column(String, nullable=True)
    category = Column(String, nullable=True)
    synced_at = Column(DateTime(timezone=True), server_default=func.now())


class SongListSubmission(Base):
    """
    Service song list submitted by the music/worship team.
    Each row is one song pick linked to a synced_songs entry.
    """
    __tablename__ = "song_list_submissions"

    id = Column(Integer, primary_key=True, index=True)
    submitter_name = Column(String, nullable=False)
    service_date = Column(Date, nullable=False, index=True)
    song_id = Column(Integer, nullable=False)   # FK to synced_songs.id
    song_title = Column(String, nullable=False)  # denormalized for display
    notes = Column(String, nullable=True)        # "key of G", "acoustic", etc.
    song_order = Column(Integer, nullable=False, server_default="0")
    fetched = Column(Boolean, nullable=False, server_default="false")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AdminAuditLog(Base):
    """Tracks all system activity — admin actions, member actions, and system events"""
    __tablename__ = "admin_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    admin_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    admin_name = Column(String, nullable=False)  # actor name (admin or member), denormalized
    actor_type = Column(String(20), nullable=False, server_default="admin")  # "admin", "member", "system"
    action = Column(String(100), nullable=False)  # e.g. "approve_member", "submit_selection", "create_poster_request"
    entity_type = Column(String(50), nullable=True)  # e.g. "member", "department", "appeal", "poster_request"
    entity_id = Column(Integer, nullable=True)  # ID of the affected entity
    details = Column(Text, nullable=True)  # JSON or human-readable description
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class NewSongSubmission(Base):
    """
    Brand-new songs submitted by the music team with full lyrics.
    FirePresenter imports these into its local database.
    """
    __tablename__ = "new_song_submissions"

    id = Column(Integer, primary_key=True, index=True)
    submitter_name = Column(String, nullable=False)
    title = Column(String, nullable=False)
    author = Column(String, nullable=True)
    category = Column(String, nullable=True, server_default="General")
    sections_json = Column(Text, nullable=False)  # JSON: [{type, label, lyrics, orderIndex}]
    fetched = Column(Boolean, nullable=False, server_default="false")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ============ HOME CHURCH ROSTER ============

class HomeChurch(Base):
    """A home church venue/group that meets weekly (typically Mondays)."""
    __tablename__ = "home_churches"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)  # e.g. "Eersterivier West"
    leader_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    address = Column(String(500), nullable=True)
    suburb = Column(String(100), nullable=True)
    meeting_day = Column(Integer, nullable=False, server_default="0")  # 0=Mon..6=Sun
    meeting_time = Column(String(5), nullable=False, server_default="19:00")  # HH:MM
    whatsapp_link = Column(String(500), nullable=True)
    notes = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    # Central rfm-database link — populated when synced. Behaviour gated by
    # RFM_API_INTEGRATION_ENABLED.
    external_home_church_id = Column(String(36), nullable=True, index=True)
    external_synced_at = Column(DateTime(timezone=True), nullable=True)

    leader = relationship("Member", foreign_keys=[leader_member_id])
    roster_entries = relationship("HomeChurchRoster", back_populates="home_church", cascade="all, delete-orphan")


class HomeChurchProgramType(Base):
    """Types of program a home church can have on a given week.
    requires_preacher controls whether the roster entry needs a preacher assigned."""
    __tablename__ = "home_church_program_types"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)  # e.g. "Preaching Service"
    requires_preacher = Column(Boolean, nullable=False, server_default="false")
    color = Column(String(20), nullable=True)  # Tailwind color name e.g. "blue", "purple"
    icon = Column(String(10), nullable=True)  # Single emoji
    sort_order = Column(Integer, nullable=False, server_default="0")
    is_active = Column(Boolean, nullable=False, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class HomeChurchRoster(Base):
    """One roster entry per (home_church, date). Preacher optional based on program type."""
    __tablename__ = "home_church_roster"

    id = Column(Integer, primary_key=True, index=True)
    home_church_id = Column(Integer, ForeignKey("home_churches.id", ondelete="CASCADE"), nullable=False)
    roster_date = Column(Date, nullable=False)  # The Monday (or meeting_day) date
    program_type_id = Column(Integer, ForeignKey("home_church_program_types.id", ondelete="SET NULL"), nullable=True)
    preacher_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    notes = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, server_default="draft")  # draft | published
    published_at = Column(DateTime(timezone=True), nullable=True)
    # When the publish notification (leader + preacher emails) was actually
    # sent. Publishing only emails within a few days of the meeting; a
    # scheduler sweeps the rest. Null = published but not yet notified.
    notified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("home_church_id", "roster_date", name="uq_home_church_roster_date"),
    )

    home_church = relationship("HomeChurch", back_populates="roster_entries")
    program_type = relationship("HomeChurchProgramType")
    preacher = relationship("Member", foreign_keys=[preacher_member_id])


class HomeChurchAttendance(Base):
    """One report per home church per meeting date (Monday). Captures attendance
    counts and offering. Leaders submit from the portal after the meeting; the
    committee can view, override, and receive reminders for missing reports."""
    __tablename__ = "home_church_attendance"

    id = Column(Integer, primary_key=True, index=True)
    home_church_id = Column(Integer, ForeignKey("home_churches.id", ondelete="CASCADE"), nullable=False)
    roster_date = Column(Date, nullable=False)
    # Main fields
    did_not_meet = Column(Boolean, nullable=False, server_default="false")  # true = home church was cancelled that week
    attendance_count = Column(Integer, nullable=False, server_default="0")
    adults_count = Column(Integer, nullable=True)
    children_count = Column(Integer, nullable=True)
    new_visitors_count = Column(Integer, nullable=False, server_default="0")
    offering_amount = Column(String(20), nullable=False, server_default="0")  # store as string to avoid float issues; convert client-side
    notes = Column(Text, nullable=True)
    # Audit
    submitted_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    submitted_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    # Reminder tracking so we don't spam
    reminder_sent_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("home_church_id", "roster_date", name="uq_attendance_per_meeting"),
    )

    home_church = relationship("HomeChurch")
    submitted_by = relationship("Member", foreign_keys=[submitted_by_member_id])


# ============ SURVEYS ============

class Survey(Base):
    """A survey built by an authorised creator. Shared via a public slug URL.
    When is_anonymous is true, responses MUST never carry respondent identity —
    the API enforces this server-side regardless of any client cookie state."""
    __tablename__ = "surveys"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(300), nullable=False)
    description = Column(Text, nullable=True)
    slug = Column(String(40), unique=True, nullable=False, index=True)  # public token
    is_anonymous = Column(Boolean, nullable=False, server_default="true")
    is_active = Column(Boolean, nullable=False, server_default="true")
    # When true, the public response page offers a "Submit another response"
    # button on the thank-you screen so the same device can submit repeatedly.
    allow_multiple_responses = Column(Boolean, nullable=False, server_default="false")
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    closed_at = Column(DateTime(timezone=True), nullable=True)

    questions = relationship(
        "SurveyQuestion",
        back_populates="survey",
        cascade="all, delete-orphan",
        order_by="SurveyQuestion.position",
    )
    responses = relationship(
        "SurveyResponse",
        back_populates="survey",
        cascade="all, delete-orphan",
    )
    created_by = relationship("Member", foreign_keys=[created_by_member_id])


class SurveyQuestion(Base):
    __tablename__ = "survey_questions"

    id = Column(Integer, primary_key=True, index=True)
    survey_id = Column(Integer, ForeignKey("surveys.id", ondelete="CASCADE"), nullable=False)
    position = Column(Integer, nullable=False, server_default="0")
    question_text = Column(Text, nullable=False)
    # text | long_text | single_choice | multi_choice | rating | yes_no
    question_type = Column(String(20), nullable=False)
    options = Column(Text, nullable=True)  # JSON list of strings (for choice types)
    required = Column(Boolean, nullable=False, server_default="false")

    survey = relationship("Survey", back_populates="questions")


class SurveyResponse(Base):
    __tablename__ = "survey_responses"

    id = Column(Integer, primary_key=True, index=True)
    survey_id = Column(Integer, ForeignKey("surveys.id", ondelete="CASCADE"), nullable=False)
    # ALWAYS null for anonymous surveys. The API never sets these for an
    # is_anonymous survey, even if a logged-in cookie is present.
    respondent_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    respondent_name = Column(String(200), nullable=True)
    submitted_at = Column(DateTime(timezone=True), server_default=func.now())

    survey = relationship("Survey", back_populates="responses")
    answers = relationship(
        "SurveyAnswer",
        back_populates="response",
        cascade="all, delete-orphan",
    )


class SurveyAnswer(Base):
    __tablename__ = "survey_answers"

    id = Column(Integer, primary_key=True, index=True)
    response_id = Column(Integer, ForeignKey("survey_responses.id", ondelete="CASCADE"), nullable=False)
    question_id = Column(Integer, ForeignKey("survey_questions.id", ondelete="CASCADE"), nullable=False)
    answer_text = Column(Text, nullable=True)       # text/long_text/single_choice/rating/yes_no
    answer_options = Column(Text, nullable=True)    # JSON array for multi_choice

    response = relationship("SurveyResponse", back_populates="answers")
    question = relationship("SurveyQuestion")


# ============ MEMBER CHANGE REQUESTS ============

class MemberChangeRequest(Base):
    """A member-initiated request to update their own profile, department,
    ministry, or home-church assignment. Goes to admin/pastor for approval —
    nothing is updated until an admin acts on it."""
    __tablename__ = "member_change_requests"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)
    # Category: profile | department | ministry | home_church | other
    change_type = Column(String(30), nullable=False)
    # Free-form description from the member
    summary = Column(String(300), nullable=False)
    details = Column(Text, nullable=True)
    # Optional structured payload for later automation (e.g. {"new_phone": "..."})
    payload = Column(Text, nullable=True)  # JSON
    # Workflow
    status = Column(String(20), nullable=False, server_default="pending")  # pending | approved | rejected | applied
    admin_response = Column(Text, nullable=True)
    reviewed_by_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    member = relationship("Member", foreign_keys=[member_id])
    reviewed_by = relationship("Member", foreign_keys=[reviewed_by_id])


# ============ ONLINE PAYMENTS (Yoco) ============

class PaymentTransaction(Base):
    """A payment attempt initiated from the member portal. Created with status
    'pending' when the checkout is created, then flipped to 'captured' or
    'failed' by the Yoco webhook. Once captured, the equivalent contribution
    is pushed to the central rfm-database (gateway_* fields stamped on it)."""
    __tablename__ = "payment_transactions"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    # The Yoco checkout id (returned by POST /checkouts) — primary correlation handle
    external_reference = Column(String(120), unique=True, nullable=False, index=True)
    provider = Column(String(20), nullable=False, server_default="yoco")
    status = Column(String(20), nullable=False, server_default="pending")  # pending | captured | failed | cancelled
    amount_cents = Column(Integer, nullable=False)
    currency = Column(String(8), nullable=False, server_default="ZAR")
    # What the member chose to give towards
    category = Column(String(50), nullable=False)  # TITHE | OFFERING | BUILDING_FUND | OTHER
    custom_label = Column(String(100), nullable=True)
    notes = Column(Text, nullable=True)
    # Finance-project linkage. project_id is the central rfm-database
    # FinanceProject UUID — when set, the contribution pushed up after
    # capture inherits it. pledge_id is the optional pledge this
    # payment is fulfilling (member's own OR their spouse's).
    project_id = Column(String(36), nullable=True)
    pledge_id = Column(String(36), nullable=True)
    # Where this contribution lands in the central DB once captured
    central_contribution_id = Column(String(36), nullable=True)
    central_pushed_at = Column(DateTime(timezone=True), nullable=True)
    central_push_error = Column(Text, nullable=True)
    # For diagnostics — last webhook payload type/details
    last_event_type = Column(String(60), nullable=True)
    last_event_at = Column(DateTime(timezone=True), nullable=True)
    # Event fees. When these are set the money belongs to an event registry in
    # church-manager rather than to a contribution, so the webhook routes it
    # there instead of to rfm-database. Both are church-manager UUIDs.
    event_id = Column(String(36), nullable=True, index=True)
    event_registration_id = Column(String(36), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    member = relationship("Member", foreign_keys=[member_id])


# ============ READING PLANS ============

class ReadingPlan(Base):
    """A reading plan built by the Bible Reading Plan team. Members can
    follow published plans and progress at their own pace."""
    __tablename__ = "reading_plans"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    slug = Column(String(80), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    cover_emoji = Column(String(10), nullable=True)
    # BOOK | PERSON | THEME | CHRONOLOGICAL | DEVOTIONAL | CUSTOM
    plan_type = Column(String(30), nullable=False, server_default="CUSTOM")
    # DAILY | WEEKDAYS_ONLY | WEEKLY | MEMBER_PACED
    cadence = Column(String(20), nullable=False, server_default="MEMBER_PACED")
    duration_days = Column(Integer, nullable=False)
    audience = Column(String(30), nullable=True)  # ADULTS | NEW_BELIEVERS | FAMILY | YOUTH
    tags = Column(Text, nullable=True)  # JSON list of strings
    status = Column(String(20), nullable=False, server_default="draft")  # draft | published | archived
    visibility = Column(String(20), nullable=False, server_default="INTERNAL")  # PUBLIC | INTERNAL
    featured = Column(Boolean, nullable=False, server_default="false")
    is_default = Column(Boolean, nullable=False, server_default="false")
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    published_at = Column(DateTime(timezone=True), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True)

    days = relationship(
        "ReadingPlanDay",
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="ReadingPlanDay.day_number",
    )
    followers = relationship(
        "PlanFollower",
        back_populates="plan",
        cascade="all, delete-orphan",
    )
    created_by = relationship("Member", foreign_keys=[created_by_member_id])


class ReadingPlanDay(Base):
    __tablename__ = "reading_plan_days"

    id = Column(Integer, primary_key=True, index=True)
    plan_id = Column(Integer, ForeignKey("reading_plans.id", ondelete="CASCADE"), nullable=False)
    day_number = Column(Integer, nullable=False)
    passages = Column(Text, nullable=False)  # free text, e.g. "John 1; Psalm 23"
    theme = Column(String(200), nullable=True)

    plan = relationship("ReadingPlan", back_populates="days")

    __table_args__ = (
        UniqueConstraint("plan_id", "day_number", name="uq_plan_day"),
    )


class PlanFollower(Base):
    __tablename__ = "plan_followers"

    id = Column(Integer, primary_key=True, index=True)
    plan_id = Column(Integer, ForeignKey("reading_plans.id", ondelete="CASCADE"), nullable=False)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)
    started_on = Column(Date, nullable=False, server_default=func.current_date())
    last_active_at = Column(DateTime(timezone=True), nullable=True)
    current_day = Column(Integer, nullable=False, server_default="1")
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    plan = relationship("ReadingPlan", back_populates="followers")
    member = relationship("Member")
    completions = relationship(
        "DayCompletion",
        back_populates="follower",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint("plan_id", "member_id", name="uq_plan_member_follower"),
    )


class DayCompletion(Base):
    __tablename__ = "day_completions"

    id = Column(Integer, primary_key=True, index=True)
    follower_id = Column(Integer, ForeignKey("plan_followers.id", ondelete="CASCADE"), nullable=False)
    day_number = Column(Integer, nullable=False)
    completed_at = Column(DateTime(timezone=True), server_default=func.now())

    follower = relationship("PlanFollower", back_populates="completions")

    __table_args__ = (
        UniqueConstraint("follower_id", "day_number", name="uq_follower_day"),
    )


# ============ ANNOUNCEMENTS ============

class Announcement(Base):
    """A short message shown on the member portal Home tab. Admins create
    these from /admin/announcements; they're visible while is_active and
    within the optional starts_at/ends_at window."""
    __tablename__ = "announcements"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=True)
    pinned = Column(Boolean, nullable=False, server_default="false")
    is_active = Column(Boolean, nullable=False, server_default="true")
    starts_at = Column(DateTime(timezone=True), nullable=True)  # null = visible immediately
    ends_at = Column(DateTime(timezone=True), nullable=True)    # null = no expiry
    link_url = Column(String(500), nullable=True)
    link_label = Column(String(80), nullable=True)
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    created_by = relationship("Member", foreign_keys=[created_by_member_id])


# ============ WEB PUSH ============

class PushSubscription(Base):
    """Browser-issued push subscription for a member. One row per device/browser
    — the same member with the portal installed on iPhone Safari + desktop
    Chrome will have two rows. Cleaned up automatically when a push endpoint
    returns 410 Gone."""
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint = Column(Text, unique=True, nullable=False)
    p256dh_key = Column(Text, nullable=False)
    auth_key = Column(Text, nullable=False)
    user_agent = Column(String(400), nullable=True)
    is_enabled = Column(Boolean, nullable=False, server_default="true")
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    last_failed_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(400), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    member = relationship("Member", foreign_keys=[member_id])


# ============ EXTERNAL API KEYS ============

class ExternalApiKey(Base):
    """API key issued to an external system (info desk, finance, etc.) so it
    can call /api/external/* endpoints — currently push notifications only.
    Each integration gets its own key so we can revoke / audit independently."""
    __tablename__ = "external_api_keys"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False)  # e.g. "Info Desk", "Finance team"
    key = Column(String(120), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    # JSON list of action names the key can perform, e.g. ["push.notify"]
    allowed_actions = Column(Text, nullable=False, server_default='["push.notify"]')
    is_active = Column(Boolean, nullable=False, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    last_used_action = Column(String(60), nullable=True)
    last_used_ip = Column(String(60), nullable=True)
    use_count = Column(Integer, nullable=False, server_default="0")

    created_by = relationship("Member", foreign_keys=[created_by_member_id])


# ============ CONNECT FORM (public visitor connect form) ============

class ConnectFormSubmission(Base):
    """A 'Connect' card submitted by a visitor (or returning member) via the
    public /connect wizard. No login required — anyone with the link can
    submit. All admins get a push notification on every submission."""
    __tablename__ = "connect_form_submissions"

    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String(200), nullable=False)
    phone = Column(String(50), nullable=False)
    email = Column(String(200), nullable=True)
    date_of_visit = Column(Date, nullable=True)
    gender = Column(String(20), nullable=True)  # Male / Female
    first_time_visiting = Column(String(10), nullable=True)  # Yes / No
    heard_about_us = Column(String(60), nullable=True)  # Friend/Family / Social Media / Walk-in / Other
    ministry_group = Column(String(60), nullable=True)
    # JSON array of selected next-step strings
    next_steps = Column(Text, nullable=True)
    prayer_requests = Column(Text, nullable=True)
    experience_rating = Column(Integer, nullable=True)  # 1..10
    preferred_contact_time = Column(String(20), nullable=True)  # HH:MM
    wants_updates = Column(String(10), nullable=True)  # Yes / No
    contact_consent = Column(String(20), nullable=True)  # I agree / I do not agree
    testimony = Column(Text, nullable=True)
    # Workflow
    status = Column(String(20), nullable=False, server_default="new")  # new | followed_up | archived
    follow_up_note = Column(Text, nullable=True)
    followed_up_by_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    followed_up_at = Column(DateTime(timezone=True), nullable=True)
    # Metadata
    ip_address = Column(String(60), nullable=True)
    user_agent = Column(String(400), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    followed_up_by = relationship("Member", foreign_keys=[followed_up_by_id])


# ============ DEVOTIONALS ============

class Devotional(Base):
    """A daily devotional written by the devotionals team. One per
    scheduled_date — the portal Home tab shows today's published one
    (or falls back to a curated verse if nothing is scheduled)."""
    __tablename__ = "devotionals"

    id = Column(Integer, primary_key=True, index=True)
    scheduled_date = Column(Date, unique=True, nullable=False, index=True)
    title = Column(String(200), nullable=False)
    scripture_reference = Column(String(120), nullable=True)  # e.g. "Galatians 5:16-18"
    scripture_text = Column(Text, nullable=True)              # optional passage body
    body = Column(Text, nullable=False)                       # reflection
    author_name = Column(String(120), nullable=True)          # display override
    status = Column(String(20), nullable=False, server_default="draft")  # draft | published
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    created_by = relationship("Member", foreign_keys=[created_by_member_id])


# ============ PRAYER GROUPS ============

class PrayerGroupSet(Base):
    """A generated batch of prayer groups. Admin generates a draft, tweaks it,
    then publishes. Only one published set is 'active' (shown to members on
    their dashboard) at a time. Members come from rfm-database, so groups
    store external_member_id + a name/phone snapshot rather than a local FK."""
    __tablename__ = "prayer_group_sets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False)
    num_groups = Column(Integer, nullable=False, server_default="2")
    # How many leaders to auto-assign per group (when leader_mode == 'auto')
    leaders_per_group = Column(Integer, nullable=False, server_default="1")
    # JSON list of balancing criteria used: ["attendance","titles","departments"]
    criteria = Column(Text, nullable=True)
    leader_mode = Column(String(20), nullable=False, server_default="none")  # none | auto | manual
    # Keep family / same-surname members in separate groups (default on)
    separate_surnames = Column(Boolean, nullable=False, server_default="true")
    separate_family = Column(Boolean, nullable=False, server_default="true")
    status = Column(String(20), nullable=False, server_default="draft")       # draft | published
    # Chain-prayer schedule: a window (e.g. 19:00–21:00) is sliced into equal
    # slots and groups are assigned to slots — randomised by default, but the
    # admin can reshuffle or hand-edit individual slots.
    chain_enabled = Column(Boolean, nullable=False, server_default="false")
    chain_label = Column(String(120), nullable=True)   # optional note, e.g. "Friday night"
    chain_date = Column(String(10), nullable=True)     # ISO date "2026-07-04"
    chain_start = Column(String(5), nullable=True)     # "19:00"
    chain_end = Column(String(5), nullable=True)       # "21:00" (may cross midnight)
    chain_slot_minutes = Column(Integer, nullable=True)
    # JSON list of group ids, one per slot in order (explicit assignment).
    chain_slots = Column(Text, nullable=True)
    # JSON list of prayer points, ONE PER ROUND (a round = one full pass through
    # all groups). All groups praying in a round share that round's prayer point,
    # mimicking everyone praying the same thing together; the points repeat as the
    # rounds repeat across the window.
    chain_prayer_points = Column(Text, nullable=True)
    created_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    published_at = Column(DateTime(timezone=True), nullable=True)
    # Last couple-reunite run: JSON list of moves + when it ran. Lets the admin
    # re-download the changes and drives the "already done" idempotent state.
    last_couple_moves = Column(Text, nullable=True)
    last_couple_run_at = Column(DateTime(timezone=True), nullable=True)

    groups = relationship(
        "PrayerGroup", back_populates="set",
        cascade="all, delete-orphan", order_by="PrayerGroup.sort_order",
    )


class PrayerGroup(Base):
    __tablename__ = "prayer_groups"

    id = Column(Integer, primary_key=True, index=True)
    set_id = Column(Integer, ForeignKey("prayer_group_sets.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    leader_external_member_id = Column(String(64), nullable=True)
    sort_order = Column(Integer, nullable=False, server_default="0")

    set = relationship("PrayerGroupSet", back_populates="groups")
    members = relationship(
        "PrayerGroupMember", back_populates="group", cascade="all, delete-orphan",
    )


class PrayerGroupMember(Base):
    __tablename__ = "prayer_group_members"

    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("prayer_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    external_member_id = Column(String(64), nullable=False, index=True)
    full_name = Column(String(200), nullable=True)
    phone = Column(String(40), nullable=True)
    is_leader = Column(Boolean, nullable=False, server_default="false")
    # Commitment score ×100 (integer) for transparent display in the UI
    score = Column(Integer, nullable=True)
    # Stored so allocation/constraints can keep family + same-surname apart
    surname = Column(String(100), nullable=True)
    family_id = Column(String(64), nullable=True)

    group = relationship("PrayerGroup", back_populates="members")


class PrayerRequest(Base):
    """A prayer request submitted by a member or a guest. Assigned recipients
    (set by the admin per assembly) are notified and acknowledge receipt."""
    __tablename__ = "prayer_requests"

    id = Column(Integer, primary_key=True, index=True)
    assembly_id = Column(String(64), nullable=True, index=True)
    # Submitter (member_id when logged in and not anonymous)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    is_anonymous = Column(Boolean, nullable=False, server_default="false")
    name = Column(String(200), nullable=True)
    phone = Column(String(40), nullable=True)
    email = Column(String(200), nullable=True)
    request_text = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, server_default="new")  # new | received | closed
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    acknowledged_by_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    # When the coordinators were nudged about this still-unacknowledged request
    reminder_sent_at = Column(DateTime(timezone=True), nullable=True)


class MemberUnavailability(Base):
    """A date range a member can't serve — leave, travel, etc.

    Autopilot's rotation skips anyone whose block overlaps the service date,
    for every pool (service managers and programme roles alike)."""
    __tablename__ = "member_unavailability"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False, index=True)
    start_date = Column(Date, nullable=False, index=True)
    end_date = Column(Date, nullable=False, index=True)
    reason = Column(String(200), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    member = relationship("Member", foreign_keys=[member_id])


class AssignmentResponse(Base):
    """One "are you able to take this?" ask for an auto-filled slot.

    Covers both the service-manager slot and any programme role. The token
    backs a no-login one-click accept/decline link in the email; a decline can
    carry a suggested replacement, which the engine then asks in turn."""
    __tablename__ = "assignment_responses"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String(64), unique=True, nullable=False, index=True)

    # What the ask is for. kind: "service_manager" | "role"
    kind = Column(String(20), nullable=False, server_default="role")
    schedule_id = Column(Integer, ForeignKey("service_schedules.id", ondelete="CASCADE"), nullable=True, index=True)
    program_id = Column(Integer, ForeignKey("service_programs.id", ondelete="CASCADE"), nullable=True, index=True)
    role = Column(String(120), nullable=True)          # null for service_manager
    service_date = Column(Date, nullable=False, index=True)

    member_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=True, index=True)
    member_name = Column(String(200), nullable=True)

    # pending | accepted | declined | superseded
    status = Column(String(20), nullable=False, server_default="pending", index=True)
    suggested_member_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    suggested_name = Column(String(200), nullable=True)
    note = Column(Text, nullable=True)
    # How many times this slot has been re-asked, so we can stop ping-ponging.
    attempt = Column(Integer, nullable=False, server_default="1")

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    responded_at = Column(DateTime(timezone=True), nullable=True)

    member = relationship("Member", foreign_keys=[member_id])
    suggested_member = relationship("Member", foreign_keys=[suggested_member_id])


class ServiceRule(Base):
    """A recurring service pattern autopilot keeps rostered.

    Instead of creating each service by hand, define the pattern once — the
    template (which carries the day of week), how often it repeats, and how far
    ahead to keep filled. A nightly job tops up the horizon, optionally rotating
    in a service manager and preparing the draft programme."""
    __tablename__ = "service_rules"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False)
    template_id = Column(Integer, ForeignKey("program_templates.id", ondelete="CASCADE"), nullable=False)
    # 1 = weekly, 2 = fortnightly, 4 = every four weeks
    cadence_weeks = Column(Integer, nullable=False, server_default="1")
    # Keeps fortnightly/4-weekly patterns aligned to a known service date.
    anchor_date = Column(Date, nullable=True)
    horizon_weeks = Column(Integer, nullable=False, server_default="8")
    auto_assign_manager = Column(Boolean, nullable=False, server_default="true")
    auto_create_draft = Column(Boolean, nullable=False, server_default="true")
    is_active = Column(Boolean, nullable=False, server_default="true")
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    template = relationship("ProgramTemplate", foreign_keys=[template_id])


class PrayerGroupSnapshot(Base):
    """A saved arrangement of a prayer-group set — who's in which group, plus
    the group leaders — so the admin can restore it if a reshuffle isn't right.

    One is taken automatically before each couple-reunite (an undo point); the
    admin can also save named checkpoints on demand. `data` is JSON keyed by
    external_member_id → {group sort_order, is_leader}, with the per-group
    leader ids alongside."""
    __tablename__ = "prayer_group_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    set_id = Column(Integer, ForeignKey("prayer_group_sets.id", ondelete="CASCADE"), nullable=False, index=True)
    label = Column(String(150), nullable=False)
    kind = Column(String(20), nullable=False, server_default="manual")  # manual | auto
    data = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
