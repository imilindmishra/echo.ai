"""Firestore-backed multi-tenant repository (database='echo')."""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

from google.cloud import firestore

from .models import (
    CallBrief,
    ClinicTenant,
    EscalationAlert,
    ONBOARDING_STAGES,
    OnboardingStepState,
    utc_now_iso,
)

logger = logging.getLogger("echo.tenants")

_db_client: firestore.Client | None = None
_CLINIC_CACHE_TTL_S = float(os.getenv("CLINIC_CACHE_TTL_S", "60"))
_clinic_cache: dict[str, tuple[float, ClinicTenant | None]] = {}
_slug_cache: dict[str, tuple[float, ClinicTenant | None]] = {}


def _invalidate_clinic_cache(clinic_id: str = "", slug: str = "") -> None:
    if clinic_id:
        _clinic_cache.pop(clinic_id, None)
    else:
        _clinic_cache.clear()
    if slug:
        _slug_cache.pop(slugify(slug), None)
    else:
        _slug_cache.clear()


def get_db() -> firestore.Client:
    global _db_client
    if _db_client is None:
        project = os.getenv("GOOGLE_CLOUD_PROJECT", "geminisprint26del-4642")
        database = os.getenv("FIRESTORE_DATABASE", "echo")
        _db_client = firestore.Client(project=project, database=database)
    return _db_client


def _norm_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}" if digits else ""


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "clinic"


# ---------------------------------------------------------------------------
# Clinics CRUD
# ---------------------------------------------------------------------------

def list_clinics() -> list[ClinicTenant]:
    docs = get_db().collection("clinics").stream()
    out = []
    for doc in docs:
        data = doc.to_dict() or {}
        data.setdefault("clinic_id", doc.id)
        out.append(ClinicTenant.model_validate(data))
    out.sort(key=lambda c: (c.status != "active", c.name.lower()))
    return out


def get_clinic(clinic_id: str) -> ClinicTenant | None:
    if not clinic_id:
        return None
    now = time.monotonic()
    hit = _clinic_cache.get(clinic_id)
    if hit is not None and (now - hit[0]) < _CLINIC_CACHE_TTL_S:
        return hit[1]
    snap = get_db().collection("clinics").document(clinic_id).get()
    if not snap.exists:
        _clinic_cache[clinic_id] = (now, None)
        return None
    data = snap.to_dict() or {}
    data.setdefault("clinic_id", snap.id)
    clinic = ClinicTenant.model_validate(data)
    _clinic_cache[clinic_id] = (now, clinic)
    _slug_cache[slugify(clinic.slug)] = (now, clinic)
    return clinic


def get_clinic_by_slug(slug: str) -> ClinicTenant | None:
    target = slugify(slug)
    now = time.monotonic()
    hit = _slug_cache.get(target)
    if hit is not None and (now - hit[0]) < _CLINIC_CACHE_TTL_S:
        return hit[1]
    q = get_db().collection("clinics").where("slug", "==", target).limit(1).stream()
    for doc in q:
        data = doc.to_dict() or {}
        data.setdefault("clinic_id", doc.id)
        clinic = ClinicTenant.model_validate(data)
        _slug_cache[target] = (now, clinic)
        _clinic_cache[clinic.clinic_id] = (now, clinic)
        return clinic
    _slug_cache[target] = (now, None)
    return None


def get_clinic_by_sip_number(phone: str) -> ClinicTenant | None:
    norm = _norm_phone(phone)
    if not norm:
        return None
    for clinic in list_clinics():
        if _norm_phone(clinic.routing.sip_number) == norm:
            return clinic
    return None


def save_clinic(clinic: ClinicTenant) -> ClinicTenant:
    clinic.updated_at = utc_now_iso()
    if not clinic.routing.web_slug:
        clinic.routing.web_slug = clinic.slug
    get_db().collection("clinics").document(clinic.clinic_id).set(clinic.model_dump())
    _invalidate_clinic_cache(clinic.clinic_id, clinic.slug)
    return clinic


def update_clinic_fields(clinic_id: str, updates: dict[str, Any]) -> ClinicTenant | None:
    clinic = get_clinic(clinic_id)
    if clinic is None:
        return None
    merged = clinic.model_dump()
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    merged["updated_at"] = utc_now_iso()
    updated = ClinicTenant.model_validate(merged)
    return save_clinic(updated)


def set_onboarding_step(
    clinic_id: str,
    stage: str,
    status: str,
    error: str = "",
) -> ClinicTenant | None:
    if stage not in ONBOARDING_STAGES:
        raise ValueError(f"Unknown onboarding stage: {stage}")
    clinic = get_clinic(clinic_id)
    if clinic is None:
        return None
    clinic.onboarding_steps[stage] = OnboardingStepState(
        status=status,
        updated_at=utc_now_iso(),
        error=error,
    )
    return save_clinic(clinic)


def delete_clinic(clinic_id: str) -> bool:
    ref = get_db().collection("clinics").document(clinic_id)
    if not ref.get().exists:
        return False
    ref.delete()
    _invalidate_clinic_cache(clinic_id)
    return True


# ---------------------------------------------------------------------------
# Call Briefs (strictly scoped by clinic_id)
# ---------------------------------------------------------------------------

def save_call_brief(brief: CallBrief) -> CallBrief:
    get_db().collection("call_briefs").document(brief.call_id).set(brief.model_dump())
    return brief


def list_call_briefs(clinic_id: str | None = None, limit: int = 50) -> list[CallBrief]:
    col = get_db().collection("call_briefs")
    docs = col.where("clinic_id", "==", clinic_id).stream() if clinic_id else col.stream()
    out = [CallBrief.model_validate(d.to_dict()) for d in docs if d.to_dict()]
    out.sort(key=lambda b: b.created_at, reverse=True)
    return out[:limit]


# ---------------------------------------------------------------------------
# Escalation Alerts (strictly scoped by clinic_id)
# ---------------------------------------------------------------------------

def save_escalation(alert: EscalationAlert) -> EscalationAlert:
    get_db().collection("escalations").document(alert.alert_id).set(alert.model_dump())
    return alert


def list_escalations(clinic_id: str | None = None, limit: int = 50) -> list[EscalationAlert]:
    col = get_db().collection("escalations")
    docs = col.where("clinic_id", "==", clinic_id).stream() if clinic_id else col.stream()
    out = [EscalationAlert.model_validate(d.to_dict()) for d in docs if d.to_dict()]
    out.sort(key=lambda a: (a.status != "open", a.created_at), reverse=False)
    out.sort(key=lambda a: a.created_at, reverse=True)
    return out[:limit]


def update_escalation_status(alert_id: str, status: str) -> EscalationAlert | None:
    ref = get_db().collection("escalations").document(alert_id)
    snap = ref.get()
    if not snap.exists:
        return None
    data = snap.to_dict() or {}
    data["status"] = status
    alert = EscalationAlert.model_validate(data)
    ref.set(alert.model_dump())
    return alert
