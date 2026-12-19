"""Pydantic data models for Echo.ai multi-tenant clinics, onboarding, call briefs, and alerts."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


ONBOARDING_STAGES = (
    "identity_ops",
    "ehr_connection",
    "knowledge_base",
    "credentials_escalation",
    "routing",
    "validate_activate",
)


class ClinicLocation(BaseModel):
    id: str
    name: str
    code: str
    address: str = ""
    hours: dict[str, list[str]] = Field(default_factory=dict)  # e.g. {"mon": ["09:00", "17:00"]}
    hours_text: str = ""


class ClinicDoctor(BaseModel):
    id: str
    name: str
    specialty: str = "Primary Care"


class EHRConfig(BaseModel):
    provider: Literal["google_fhir_r4", "epic", "athenahealth"] = "google_fhir_r4"
    fhir_store_url: str = ""
    secret_ref: str = "adc"  # Secret Manager resource name or "adc" for keyless IAM
    status: Literal["unconfigured", "connected", "error"] = "unconfigured"
    last_checked_at: str = ""
    last_error: str = ""


class KBDocument(BaseModel):
    id: str
    filename: str
    size_bytes: int = 0
    status: Literal["uploading", "indexing", "indexed", "failed"] = "indexed"
    uploaded_at: str = Field(default_factory=utc_now_iso)
    gemini_file_name: str = ""
    local_path: str = ""
    error: str = ""


class KnowledgeBaseConfig(BaseModel):
    store_id: str = ""  # Gemini File Search store resource name
    store_display_name: str = ""
    documents: list[KBDocument] = Field(default_factory=list)


class EscalationConfig(BaseModel):
    phone: str = ""
    notification_target: str = ""
    urgent_instructions: str = "Advise caller to call 911 for life-threatening emergencies; log urgent alert for clinic staff."


class CapabilitiesConfig(BaseModel):
    booking: bool = True
    rescheduling: bool = True
    cancellation: bool = True
    refills: bool = True
    kb_qa: bool = True
    office_messages: bool = True


class RoutingConfig(BaseModel):
    web_slug: str = ""
    sip_number: str = ""


class OnboardingStepState(BaseModel):
    status: Literal["pending", "in_progress", "completed", "failed"] = "pending"
    updated_at: str = Field(default_factory=utc_now_iso)
    error: str = ""


def default_onboarding_steps() -> dict[str, OnboardingStepState]:
    return {stage: OnboardingStepState() for stage in ONBOARDING_STAGES}


class ClinicTenant(BaseModel):
    clinic_id: str
    slug: str
    name: str
    greeting: str = ""
    office_phone: str = "000 000 0000"
    supported_languages: list[str] = Field(default_factory=lambda: ["en"])
    default_language: str = "en"
    timezone: str = "America/Chicago"
    locations: list[ClinicLocation] = Field(default_factory=list)
    doctors: list[ClinicDoctor] = Field(default_factory=list)
    ehr: EHRConfig = Field(default_factory=EHRConfig)
    knowledge_base: KnowledgeBaseConfig = Field(default_factory=KnowledgeBaseConfig)
    escalation: EscalationConfig = Field(default_factory=EscalationConfig)
    capabilities: CapabilitiesConfig = Field(default_factory=CapabilitiesConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    status: Literal["onboarding", "active", "inactive"] = "onboarding"
    onboarding_steps: dict[str, OnboardingStepState] = Field(default_factory=default_onboarding_steps)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    def public_dict(self) -> dict[str, Any]:
        """Return API-safe dict (never exposes raw secrets, only masked secret reference)."""
        data = self.model_dump()
        ref = data.get("ehr", {}).get("secret_ref") or "adc"
        if ref == "adc":
            data["ehr"]["secret_ref_display"] = "Keyless GCP IAM (ADC)"
        else:
            data["ehr"]["secret_ref_display"] = f"secretmanager://{ref.split('/')[-1]}"
        return data


class CallBrief(BaseModel):
    call_id: str
    clinic_id: str
    clinic_name: str = ""
    caller_name: str = "Unknown Caller"
    caller_phone: str = ""
    channel: Literal["web", "sip", "test"] = "web"
    detected_language: str = "en"
    summary: str = ""
    outcome: Literal[
        "booked", "rescheduled", "cancelled", "message", "kb_answered", "escalated", "incomplete"
    ] = "incomplete"
    escalated: bool = False
    escalation_reason: str = ""
    tool_trace: list[dict[str, Any]] = Field(default_factory=list)
    transcript: list[dict[str, str]] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


class EscalationAlert(BaseModel):
    alert_id: str
    clinic_id: str
    clinic_name: str = ""
    call_id: str = ""
    severity: Literal["urgent", "high", "normal"] = "high"
    reason: str
    caller_name: str = "Unknown Caller"
    caller_phone: str = ""
    destination: str = ""
    status: Literal["open", "acknowledged", "resolved"] = "open"
    created_at: str = Field(default_factory=utc_now_iso)
