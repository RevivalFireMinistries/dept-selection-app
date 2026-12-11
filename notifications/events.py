"""
Event type definitions for the notification system.
"""

from enum import Enum
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from datetime import datetime


class EventType(str, Enum):
    """All triggerable notification events"""
    MEMBER_APPROVED = "member_approved"
    MEMBER_REJECTED = "member_rejected"
    DEPARTMENT_ASSIGNED = "department_assigned"
    HOD_ASSIGNED = "hod_assigned"
    LEADER_APPOINTED = "leader_appointed"
    MEMBERSHIP_CHANGED = "membership_changed"
    RESULTS_PUBLISHED = "results_published"
    SELECTION_FINALIZED = "selection_finalized"
    APPEAL_SUBMITTED = "appeal_submitted"
    APPEAL_RESOLVED = "appeal_resolved"
    MEETING_CREATED = "meeting_created"
    MEETING_REMINDER = "meeting_reminder"
    MEETING_UPDATED = "meeting_updated"
    MEETING_CANCELLED = "meeting_cancelled"
    POSTER_REQUEST_SUBMITTED = "poster_request_submitted"
    POSTER_REQUEST_ACKNOWLEDGED = "poster_request_acknowledged"
    POSTER_REQUEST_COMPLETED = "poster_request_completed"
    PROGRAM_PARTICIPANT_ADDED = "program_participant_added"
    HOME_CHURCH_ROSTER_PUBLISHED = "home_church_roster_published"
    HOME_CHURCH_PREACHER_ASSIGNED = "home_church_preacher_assigned"
    HOME_CHURCH_REMINDER_LEADER = "home_church_reminder_leader"
    HOME_CHURCH_REMINDER_PREACHER = "home_church_reminder_preacher"
    HOME_CHURCH_ATTENDANCE_REMINDER = "home_church_attendance_reminder"
    PRAYER_CHAIN_SCHEDULE = "prayer_chain_schedule"
    PRAYER_REQUEST_SUBMITTED = "prayer_request_submitted"
    PRAYER_REQUEST_REMINDER = "prayer_request_reminder"


# Event display names for admin UI
EVENT_LABELS = {
    EventType.MEMBER_APPROVED: "Member Selection Approved",
    EventType.MEMBER_REJECTED: "Member Selection Rejected",
    EventType.DEPARTMENT_ASSIGNED: "Department Assigned by Admin",
    EventType.HOD_ASSIGNED: "Head of Department Appointed",
    EventType.LEADER_APPOINTED: "Leadership Appointment Confirmed (on publish)",
    EventType.MEMBERSHIP_CHANGED: "Department Membership Changed",
    EventType.RESULTS_PUBLISHED: "Results Published",
    EventType.SELECTION_FINALIZED: "Selection Outcome (Approved + Not Approved)",
    EventType.APPEAL_SUBMITTED: "Appeal Submitted",
    EventType.APPEAL_RESOLVED: "Appeal Resolved",
    EventType.MEETING_CREATED: "Meeting Created",
    EventType.MEETING_REMINDER: "Meeting Reminder",
    EventType.MEETING_UPDATED: "Meeting Updated",
    EventType.MEETING_CANCELLED: "Meeting Cancelled",
    EventType.POSTER_REQUEST_SUBMITTED: "Poster Request Submitted",
    EventType.POSTER_REQUEST_ACKNOWLEDGED: "Poster Request Acknowledged",
    EventType.POSTER_REQUEST_COMPLETED: "Poster Request Completed",
    EventType.PROGRAM_PARTICIPANT_ADDED: "Program Participant Added",
    EventType.HOME_CHURCH_ROSTER_PUBLISHED: "Home Church Roster Published (Leader)",
    EventType.HOME_CHURCH_PREACHER_ASSIGNED: "Home Church Preacher Assignment",
    EventType.HOME_CHURCH_REMINDER_LEADER: "Home Church Reminder (Leader)",
    EventType.HOME_CHURCH_REMINDER_PREACHER: "Home Church Reminder (Preacher)",
    EventType.HOME_CHURCH_ATTENDANCE_REMINDER: "Home Church Attendance Capture Reminder (to committee)",
    EventType.PRAYER_CHAIN_SCHEDULE: "Prayer Chain Schedule (to group)",
    EventType.PRAYER_REQUEST_SUBMITTED: "Prayer Request Submitted (to recipients)",
    EventType.PRAYER_REQUEST_REMINDER: "Prayer Request Reminder (unacknowledged)",
}


# Event descriptions for admin UI
EVENT_DESCRIPTIONS = {
    EventType.MEMBER_APPROVED: "Sent to member when their department selection is approved",
    EventType.MEMBER_REJECTED: "Sent to member when their department selection is rejected",
    EventType.DEPARTMENT_ASSIGNED: "Sent to member when admin assigns them to a department",
    EventType.HOD_ASSIGNED: "Sent to a member when they are appointed Head of a department (including an incoming HOD staged during a selection campaign)",
    EventType.LEADER_APPOINTED: "Congratulations email sent to each department leader and vice-leader when a selection campaign is published",
    EventType.MEMBERSHIP_CHANGED: "Sent when an admin adds or removes a department member — to the member, the department's leader and vice-leader, and all admins",
    EventType.RESULTS_PUBLISHED: "Sent to all members when results are published",
    EventType.SELECTION_FINALIZED: "Sent to each member when the selection campaign is published, summarizing which departments were approved and which were not approved",
    EventType.APPEAL_SUBMITTED: "Sent to admin when a member submits an appeal",
    EventType.APPEAL_RESOLVED: "Sent to member when their appeal is resolved",
    EventType.MEETING_CREATED: "Sent to department members when a new meeting is scheduled",
    EventType.MEETING_REMINDER: "Sent to attendees on the day of a meeting",
    EventType.MEETING_UPDATED: "Sent to department members when meeting details change",
    EventType.MEETING_CANCELLED: "Sent to department members when a meeting is cancelled",
    EventType.POSTER_REQUEST_SUBMITTED: "Sent to design team when a poster request is submitted",
    EventType.POSTER_REQUEST_ACKNOWLEDGED: "Sent to requester when their poster request is acknowledged",
    EventType.POSTER_REQUEST_COMPLETED: "Sent to requester when their poster is ready",
    EventType.PROGRAM_PARTICIPANT_ADDED: "Sent to members when they are added as participants in a service program",
    EventType.HOME_CHURCH_ROSTER_PUBLISHED: "Sent to each home church leader when the roster for their date is published",
    EventType.HOME_CHURCH_PREACHER_ASSIGNED: "Sent to a preacher when they are assigned to preach at a home church",
    EventType.HOME_CHURCH_REMINDER_LEADER: "Sunday evening reminder to home church leaders about Monday's program",
    EventType.HOME_CHURCH_REMINDER_PREACHER: "Sunday evening reminder to assigned preachers about Monday's home church",
    EventType.HOME_CHURCH_ATTENDANCE_REMINDER: "Tuesday-noon digest to home church committee members listing home churches whose attendance/offering for Monday hasn't been captured yet",
    EventType.PRAYER_CHAIN_SCHEDULE: "Sent by a group leader to their prayer group with the group's chain-prayer time slots",
    EventType.PRAYER_REQUEST_SUBMITTED: "Sent to assigned recipients when a member or guest submits a prayer request",
    EventType.PRAYER_REQUEST_REMINDER: "Nudges coordinators when a prayer request has gone unacknowledged for 3 days",
}


# Email subjects for each event type
EMAIL_SUBJECTS = {
    EventType.MEMBER_APPROVED: "Your Department Selection Has Been Approved",
    EventType.MEMBER_REJECTED: "Update on Your Department Selection",
    EventType.DEPARTMENT_ASSIGNED: "You Have Been Assigned to a Department",
    EventType.HOD_ASSIGNED: "You've Been Appointed Head of {department_name}",
    EventType.LEADER_APPOINTED: "Congratulations — your {year} appointment at {department_name}",
    EventType.MEMBERSHIP_CHANGED: "Department membership update: {department_name}",
    EventType.RESULTS_PUBLISHED: "Department Selection Results Are Now Available",
    EventType.SELECTION_FINALIZED: "Your {year} Department Serving — Approved & Not Approved",
    EventType.APPEAL_SUBMITTED: "New Appeal Submitted",
    EventType.APPEAL_RESOLVED: "Your Appeal Has Been Resolved",
    EventType.MEETING_CREATED: "Meeting Invite: {title} - Please RSVP",
    EventType.MEETING_REMINDER: "Reminder: {title} Today",
    EventType.MEETING_UPDATED: "Meeting Updated: {title}",
    EventType.MEETING_CANCELLED: "Meeting Cancelled: {title}",
    EventType.POSTER_REQUEST_SUBMITTED: "New Poster Request: {event_name}",
    EventType.POSTER_REQUEST_ACKNOWLEDGED: "Your Poster Request is Being Processed",
    EventType.POSTER_REQUEST_COMPLETED: "Your Poster is Ready: {event_name}",
    EventType.PROGRAM_PARTICIPANT_ADDED: "You're on the Program: {title} - {service_date}",
    EventType.HOME_CHURCH_ROSTER_PUBLISHED: "Home Church Roster: {home_church_name} on {roster_date}",
    EventType.HOME_CHURCH_PREACHER_ASSIGNED: "You're preaching at {home_church_name} on {roster_date}",
    EventType.HOME_CHURCH_REMINDER_LEADER: "Reminder: Your home church meets tomorrow",
    EventType.HOME_CHURCH_REMINDER_PREACHER: "Reminder: You're preaching tomorrow at {home_church_name}",
    EventType.HOME_CHURCH_ATTENDANCE_REMINDER: "Home Church reports pending — {pending_count} still to capture",
    EventType.PRAYER_CHAIN_SCHEDULE: "Prayer chain: {group_name}{date_suffix}",
    EventType.PRAYER_REQUEST_SUBMITTED: "New prayer request from {submitter}",
    EventType.PRAYER_REQUEST_REMINDER: "Reminder: {count} prayer request(s) awaiting acknowledgment",
}


@dataclass
class EventData:
    """Base event data container"""
    event_type: EventType
    timestamp: datetime = None

    def __post_init__(self):
        if self.timestamp is None:
            self.timestamp = datetime.now()


@dataclass
class MemberApprovedEvent(EventData):
    """Data for member approval events"""
    member_id: int = None
    member_name: str = None
    member_email: str = None
    department_name: str = None
    category_name: Optional[str] = None


@dataclass
class MemberRejectedEvent(EventData):
    """Data for member rejection events"""
    member_id: int = None
    member_name: str = None
    member_email: str = None
    department_name: str = None
    category_name: Optional[str] = None
    admin_note: Optional[str] = None


@dataclass
class DepartmentAssignedEvent(EventData):
    """Data for admin assignment events"""
    member_id: int = None
    member_name: str = None
    member_email: str = None
    department_name: str = None
    category_name: Optional[str] = None
    admin_note: Optional[str] = None


@dataclass
class ResultsPublishedEvent(EventData):
    """Data for results published events"""
    year: str = None
    members: List[Dict[str, Any]] = None  # List of members with approved departments


@dataclass
class AppealSubmittedEvent(EventData):
    """Data for appeal submission events (sent to admin)"""
    appeal_id: int = None
    member_name: str = None
    member_phone: str = None
    unwanted_department: Optional[str] = None
    wanted_department: Optional[str] = None
    reason: Optional[str] = None


@dataclass
class AppealResolvedEvent(EventData):
    """Data for appeal resolution events"""
    member_id: int = None
    member_name: str = None
    member_email: str = None
    status: str = None  # approved or rejected
    unwanted_department: Optional[str] = None
    wanted_department: Optional[str] = None
    admin_response: Optional[str] = None


@dataclass
class MeetingEvent(EventData):
    """Data for meeting events"""
    meeting_id: int = None
    title: str = None
    description: Optional[str] = None
    meeting_date: str = None
    start_time: str = None
    end_time: str = None
    location: Optional[str] = None
    meeting_link: Optional[str] = None
    department_name: Optional[str] = None
    is_general: bool = False
    recipients: List[Dict[str, Any]] = None  # List of members to notify
