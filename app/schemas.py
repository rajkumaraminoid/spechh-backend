from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """camelCase on the wire so responses match the React app's object shapes."""
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


# ---------- auth / users ----------
class LoginIn(CamelModel):
    email: str
    password: str


class UserOut(CamelModel):
    id: int
    email: str
    name: str
    role: str
    title: str
    is_active: bool


class TokenOut(CamelModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class UserCreate(CamelModel):
    email: EmailStr
    name: str = Field(min_length=3, max_length=200)
    role: Literal["admin", "advocate", "clerk"] = "advocate"
    title: str = "Advocate"
    password: str = Field(min_length=10, max_length=72)


class PasswordChange(CamelModel):
    current_password: str
    new_password: str = Field(min_length=10, max_length=72)


# ---------- clients ----------
class ClientIn(CamelModel):
    name: str = Field(min_length=3, max_length=200)
    email: EmailStr
    phone: str = Field(min_length=10, max_length=40)
    dob: str = Field(default="", max_length=10)
    gender: str = Field(default="", max_length=20)
    occupation: str = Field(default="", max_length=120)
    address: str = Field(min_length=1)
    id_proof: str = Field(default="", max_length=120)
    status: Literal["Active", "Inactive"] = "Active"

    @field_validator("name", "address")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class ClientOut(CamelModel):
    id: str
    name: str
    email: str = ""
    phone: str = ""
    dob: str = ""
    gender: str = ""
    occupation: str = ""
    address: str = ""
    id_proof: str = ""
    status: str = "Active"
    created_at: datetime


# ---------- cases ----------
class CaseIn(CamelModel):
    title: str = Field(min_length=5, max_length=300)
    client_id: str
    advocate: str = ""
    type: str = ""
    court: str = ""
    status: Literal["Open", "In Progress", "On Hold", "Closed"] = "Open"
    description: str = ""
    important_dates: list[dict] = []
    documents: list[dict] = []


class CaseOut(CaseIn):
    id: str
    number: str
    created_at: datetime


# ---------- meetings ----------
class Participant(CamelModel):
    name: str = Field(min_length=1, max_length=200)
    role: Literal["Advocate", "Client", "Other participant"]


class MeetingMeta(CamelModel):
    title: str = "Quick Recording"
    client_id: str = ""
    case_id: str = ""
    type: str = "Initial Consultation"
    participants: list[Participant] = []
    consent: bool
    duration_sec: int = Field(ge=0, le=60 * 60 * 24)
    date: datetime | None = None


class MeetingPatch(CamelModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    type: str | None = None
    duration_sec: int | None = Field(default=None, ge=0)
    # Transitional: transcript/analysis are still simulated by the frontend in Phase 1.
    # In Phase 2 these become server-controlled and this field is removed.
    transcript_status: Literal["Not started", "Processing", "Completed"] | None = None
    analysis_status: Literal["Not started", "Processing", "Completed", "Failed"] | None = None
    analysis_error: str | None = None


class MeetingOut(CamelModel):
    id: str
    title: str
    client_id: str = ""
    case_id: str = ""
    type: str
    date: datetime
    duration_sec: int
    participants: list[dict]
    recording_id: str | None = None
    transcript_status: str
    transcript_reviewed_at: datetime | None = None
    transcript_reviewed_by: int | None = None
    analysis_status: str
    analysis_error: str = ""
    consent: bool
    created_at: datetime


class RecordingOut(CamelModel):
    id: str
    meeting_id: str
    title: str
    duration_sec: int
    created_at: datetime
    has_audio: bool
    mime_type: str
    size: int
    source: str = "browser"
    status: str


class RecordingCreated(CamelModel):
    meeting: MeetingOut
    recording: RecordingOut


class AuditOut(CamelModel):
    id: int
    at: datetime
    user_email: str
    action: str
    entity: str
    entity_id: str
    detail: str
    ip: str


class TranscriptIn(CamelModel):
    language: str = "Tamil + English"
    segments: list = []


class TranscriptOut(TranscriptIn):
    meeting_id: str
    updated_at: datetime


class AIAnalysisIn(CamelModel):
    data: dict = {}
    edited: bool = False
    provider: str = ""
    model: str = ""
    prompt_version: str = ""
    generated_at: datetime | None = None
    source_transcript_updated_at: datetime | None = None


class AIAnalysisOut(AIAnalysisIn):
    meeting_id: str
    updated_at: datetime


class SmartNoteIn(CamelModel):
    sections: dict = {}
    status: str = "Pending Review"
    is_ai_draft: bool = True
    version: int | None = None
    provider: str = ""
    model: str = ""
    prompt_version: str = ""
    generated_at: datetime | None = None
    source_transcript_updated_at: datetime | None = None


class SmartNoteOut(SmartNoteIn):
    meeting_id: str
    version: int | None = 1
    approved_by: int | None = None
    approved_at: datetime | None = None
    updated_at: datetime


class ApprovalActionIn(CamelModel):
    action: str  # Approved | Rejected | Regenerated
    comment: str = ""


class ApprovalHistoryOut(CamelModel):
    id: int
    meeting_id: str
    action: str
    reviewer_name: str
    comment: str
    at: datetime


class ActionItemIn(CamelModel):
    meeting_id: str | None = None
    client_id: str | None = None
    case_id: str | None = None
    title: str
    assignee: str = ""
    due_date: str = ""
    priority: str = "Medium"
    status: str = "Pending"


class ActionItemPatch(CamelModel):
    title: str | None = None
    assignee: str | None = None
    due_date: str | None = None
    priority: str | None = None
    status: str | None = None


class ActionItemOut(ActionItemIn):
    id: str
    created_at: datetime


class UserSettingsIn(CamelModel):
    data: dict = {}


class UserSettingsOut(UserSettingsIn):
    updated_at: datetime


class SpeakerMappingIn(CamelModel):
    mappings: dict = {}


class SpeakerMappingOut(SpeakerMappingIn):
    meeting_id: str
    updated_at: datetime


class VoiceSampleOut(CamelModel):
    id: str
    profile_id: str
    duration_sec: float
    source_meeting_id: str | None = None
    created_at: datetime


class VoiceProfileOut(CamelModel):
    id: str
    name: str
    role: str
    consent: bool
    status: str
    sample_count: int = 0
    samples: list[VoiceSampleOut] = []
    created_at: datetime
    updated_at: datetime
