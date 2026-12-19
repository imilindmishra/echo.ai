"""Dynamic per-session TenantContext for the shared Echo.ai LiveKit orchestrator."""
from __future__ import annotations

import asyncio
import contextvars
from datetime import datetime
import json
import logging
import time
import uuid
from typing import Any

from .ehr.base import EHRConnector
from .ehr.fhir_connector import get_connector_for_clinic
from .models import CallBrief, ClinicTenant, EscalationAlert, utc_now_iso
from .tenants import save_call_brief, save_escalation

logger = logging.getLogger("echo.tenant_context")

# Session-scoped contextvars (strictly isolated per async LiveKit job/task)
active_tenant_clinic: contextvars.ContextVar[ClinicTenant | None] = contextvars.ContextVar(
    "active_tenant_clinic", default=None
)
active_tenant_connector: contextvars.ContextVar[EHRConnector | None] = contextvars.ContextVar(
    "active_tenant_connector", default=None
)
active_call_trace: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "active_call_trace", default=None
)
active_room_ref: contextvars.ContextVar[Any] = contextvars.ContextVar("active_room_ref", default=None)
active_language: contextvars.ContextVar[str] = contextvars.ContextVar("active_language", default="en")

LANGUAGE_LOCALE = {
    "en": ("en-US", "en-US-Chirp3-HD-Kore", "English"),
    "es": ("es-US", "es-US-Chirp3-HD-Kore", "Spanish"),
    "hi": ("hi-IN", "hi-IN-Chirp3-HD-Kore", "Hindi"),
    "fr": ("fr-FR", "fr-FR-Chirp3-HD-Kore", "French"),
    "zh": ("cmn-Hans-CN", "cmn-CN-Chirp3-HD-Kore", "Mandarin"),
    "ar": ("ar-EG", "ar-XA-Chirp3-HD-Kore", "Arabic"),
}


def stt_locale_for_language(lang_code: str = "en") -> str:
    code = (lang_code or "en").lower()
    return LANGUAGE_LOCALE.get(code, LANGUAGE_LOCALE["en"])[0]


def stt_languages_for_clinic(clinic: ClinicTenant) -> list[str]:
    langs = []
    for code in clinic.supported_languages or ["en"]:
        loc = LANGUAGE_LOCALE.get(code.lower(), ("en-US", "", ""))[0]
        if loc not in langs:
            langs.append(loc)
    return langs or ["en-US"]


def tts_voice_for_clinic(clinic: ClinicTenant, lang_code: str = "") -> tuple[str, str]:
    code = (lang_code or "en").lower()
    loc, voice, _ = LANGUAGE_LOCALE.get(code, LANGUAGE_LOCALE["en"])
    return loc, voice


def stt_keyterms_for_clinic(clinic: ClinicTenant) -> list[str]:
    terms = [clinic.name, "follow-up", "new patient", "appointment", "reschedule", "cancel"]
    for loc in clinic.locations:
        terms.append(loc.name)
    for doc in clinic.doctors:
        terms.append(doc.name)
    # Deduplicate preserving order
    seen: set[str] = set()
    return [t for t in terms if t and not (t in seen or seen.add(t))]


def build_dynamic_clinic_prompt(clinic: ClinicTenant, lang_code: str = "en") -> str:
    """Layer 2: Clinic-Specific Context injected into the shared orchestrator."""
    active_loc, _, active_name = LANGUAGE_LOCALE.get((lang_code or "en").lower(), LANGUAGE_LOCALE["en"])
    lang_names = [
        LANGUAGE_LOCALE.get(c.lower(), ("", "", c.upper()))[2]
        for c in (clinic.supported_languages or ["en"])
    ]
    loc_lines = [
        f"- {loc.name} (location code {loc.code}): {loc.hours_text or 'See schedule'}"
        + (f" — {loc.address}" if loc.address else "")
        for loc in clinic.locations
    ] or ["- Main Clinic"]
    doc_lines = [f"- {d.name} ({d.specialty})" for d in clinic.doctors] or ["- On-duty physician"]

    return (
        "\n\n=== ACTIVE CLINIC TENANT CONTEXT (DYNAMIC LAYER) ===\n"
        f"You are currently acting strictly as the virtual front-desk receptionist for: {clinic.name}.\n"
        f"Clinic ID: {clinic.clinic_id} | Timezone: {clinic.timezone} | Office Phone: {clinic.office_phone}\n"
        f"Active Conversation Language: {active_name} ({active_loc}). Always respond clearly and naturally in {active_name} unless the caller switches.\n"
        f"Supported Languages: {', '.join(lang_names)}.\n"
        "Locations & Operating Hours:\n"
        + "\n".join(loc_lines)
        + "\nProviders:\n"
        + "\n".join(doc_lines)
        + "\nKnowledge Base Grounding: Whenever the caller asks about consultation fees, insurance, "
        "policies, directions, parking, doctor biographies, or general clinic FAQs, call the "
        "`search_clinic_kb` tool first and ground your answer strictly in its returned text. "
        "If `search_clinic_kb` says the information is unavailable, acknowledge that honestly and offer to take a message—never invent facts.\n"
        f"Emergency & Escalation Policy: {clinic.escalation.urgent_instructions} "
        f"(Escalation destination: {clinic.escalation.phone or clinic.escalation.notification_target or 'clinic front desk'}).\n"
        "Strictly never reference or leak any other clinic's name, locations, doctors, or records.\n"
        "Never invent or guess location codes, dates, phone numbers, or on_behalf_of flags. "
        "If the caller's audio is unclear or garbled, briefly apologize and ask them to repeat.\n"
        "=== END ACTIVE CLINIC TENANT CONTEXT ===\n"
    )


def record_trace_event(tool: str, detail: str, ms: int = 0, status: str = "ok") -> None:
    """Append to session trace list and broadcast live over LiveKit data channel if connected."""
    evt = {
        "tool": tool,
        "detail": detail,
        "ms": ms,
        "status": status,
        "ts": utc_now_iso(),
    }
    trace = active_call_trace.get()
    if trace is not None:
        trace.append(evt)
    room = active_room_ref.get()
    if room is not None and getattr(room, "local_participant", None) is not None:
        try:
            payload = json.dumps({"type": "echo.trace", "event": evt}).encode("utf-8")
            asyncio.create_task(room.local_participant.publish_data(payload, topic="echo.trace"))
        except Exception:
            pass


def publish_transcript_event(speaker: str, text: str) -> None:
    """Broadcast committed user/assistant transcript lines live to the browser UI."""
    if not text or not text.strip():
        return
    room = active_room_ref.get()
    if room is not None and getattr(room, "local_participant", None) is not None:
        try:
            payload = json.dumps({
                "type": "echo.transcript",
                "speaker": speaker,
                "text": text.strip(),
                "time": datetime.now().strftime("%H:%M:%S"),
            }).encode("utf-8")
            asyncio.create_task(room.local_participant.publish_data(payload, topic="echo.transcript"))
        except Exception:
            pass


def bind_tenant_session(clinic: ClinicTenant, call_id: str, room: Any = None) -> tuple[EHRConnector, list[dict[str, Any]]]:
    """Bind immutable per-session tenant context & EHR connector."""
    connector = get_connector_for_clinic(clinic)
    trace: list[dict[str, Any]] = []
    active_tenant_clinic.set(clinic)
    active_tenant_connector.set(connector)
    active_call_trace.set(trace)
    active_room_ref.set(room)
    record_trace_event(
        "route_clinic",
        f"Bound session {call_id} → {clinic.name} ({clinic.clinic_id})",
        ms=8,
    )
    return connector, trace


async def persist_call_outcome(
    clinic: ClinicTenant,
    call_id: str,
    channel: str,
    state: Any,
    trace: list[dict[str, Any]],
    detected_language: str = "en",
) -> CallBrief:
    """Save CallBrief (and EscalationAlert if flagged) to Firestore without logging raw PII."""
    v = getattr(state, "vars", {}) or {}
    caller_name = " ".join(x for x in (v.get("first_name", ""), v.get("last_name", "")) if x).strip() or "Caller"
    caller_phone = getattr(state, "from_number", "") or v.get("phone_number", "") or ""
    msg_for_office = v.get("message_for_office", "") or v.get("reason_for_transfer", "") or ""

    tools_used = [e.get("tool", "") for e in trace]
    escalated = bool(v.get("urgent_escalation") or "urgent" in msg_for_office.lower() or "emergency" in msg_for_office.lower())
    if escalated:
        outcome = "escalated"
    elif "book-appointment" in tools_used or getattr(state, "booked_this_call", ""):
        outcome = "booked"
    elif "cancel-appointment" in tools_used:
        outcome = "cancelled"
    elif msg_for_office:
        outcome = "message"
    elif "search_clinic_kb" in tools_used:
        outcome = "kb_answered"
    else:
        outcome = "incomplete"

    summary_parts = []
    if getattr(state, "booked_this_call", ""):
        summary_parts.append(f"Booked appointment ({state.booked_this_call}).")
    if "cancel-appointment" in tools_used:
        summary_parts.append("Cancelled appointment.")
    if "search_clinic_kb" in tools_used:
        summary_parts.append("Answered clinic question from grounded Knowledge Base.")
    if msg_for_office:
        summary_parts.append(f"Office note: {msg_for_office[:180]}")
    if not summary_parts:
        summary_parts.append(f"Handled {channel} call for {clinic.name}.")

    brief = CallBrief(
        call_id=call_id,
        clinic_id=clinic.clinic_id,
        clinic_name=clinic.name,
        caller_name=caller_name,
        caller_phone=caller_phone[-4:] and f"***-{caller_phone[-4:]}" or "",
        channel=channel if channel in ("web", "sip", "test") else "web",
        detected_language=detected_language or clinic.default_language or "en",
        summary=" ".join(summary_parts),
        outcome=outcome,
        escalated=escalated,
        escalation_reason=msg_for_office[:200] if escalated else "",
        tool_trace=trace[-25:],
    )
    save_call_brief(brief)

    if escalated:
        save_escalation(
            EscalationAlert(
                alert_id=f"alert-{uuid.uuid4().hex[:8]}",
                clinic_id=clinic.clinic_id,
                clinic_name=clinic.name,
                call_id=call_id,
                severity="urgent",
                reason=msg_for_office[:220] or "Urgent clinical escalation flagged during call",
                caller_name=caller_name,
                caller_phone=brief.caller_phone,
                destination=clinic.escalation.phone or clinic.escalation.notification_target or "Clinic Front Desk",
                status="open",
            )
        )
    logger.info("Persisted CallBrief call_id=%s clinic_id=%s outcome=%s", call_id, clinic.clinic_id, outcome)
    return brief
