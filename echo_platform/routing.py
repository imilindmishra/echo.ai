"""Deterministic pre-call clinic routing (Web Call URL + LiveKit SIP) and token minting."""
from __future__ import annotations

import json
import os
import uuid
from typing import Any

from livekit import api as lk_api

from .models import ClinicTenant
from .tenants import get_clinic, get_clinic_by_sip_number, get_clinic_by_slug


class RoutingError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def resolve_clinic_for_web(slug: str, allow_onboarding_test: bool = False) -> ClinicTenant:
    """Resolve clinic deterministically from web URL slug; reject unknown or inactive."""
    clinic = get_clinic_by_slug(slug) or get_clinic(slug)
    if clinic is None:
        raise RoutingError(404, f"Unknown clinic '{slug}'")
    if clinic.status == "inactive":
        raise RoutingError(403, f"Clinic '{clinic.name}' is inactive")
    if clinic.status != "active" and not allow_onboarding_test:
        raise RoutingError(403, f"Clinic '{clinic.name}' is not active yet (status: {clinic.status})")
    return clinic


def resolve_clinic_for_sip(dialed_number: str) -> ClinicTenant:
    """Resolve clinic deterministically from inbound SIP phone number."""
    clinic = get_clinic_by_sip_number(dialed_number)
    if clinic is None:
        raise RoutingError(404, f"No clinic configured for number '{dialed_number}'")
    if clinic.status != "active":
        raise RoutingError(403, f"Clinic '{clinic.name}' is not active")
    return clinic


def mint_livekit_call_token(
    clinic: ClinicTenant,
    caller_name: str = "Web Caller",
    channel: str = "web",
    language_hint: str = "",
) -> dict[str, Any]:
    """Create a signed LiveKit room token carrying immutable tenant routing metadata."""
    url = os.getenv("LIVEKIT_URL", "").strip()
    api_key = os.getenv("LIVEKIT_API_KEY", "").strip()
    api_secret = os.getenv("LIVEKIT_API_SECRET", "").strip()
    if not (url and api_key and api_secret):
        raise RoutingError(503, "LiveKit Cloud credentials are not configured")

    call_id = f"call-{uuid.uuid4().hex[:10]}"
    room_name = f"echo-{clinic.slug}-{call_id}"
    identity = f"caller-{uuid.uuid4().hex[:8]}"
    metadata = {
        "clinic_id": clinic.clinic_id,
        "clinic_slug": clinic.slug,
        "clinic_name": clinic.name,
        "call_id": call_id,
        "channel": channel,
        "language_hint": language_hint or clinic.default_language,
    }
    meta_json = json.dumps(metadata)

    token = (
        lk_api.AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_name(caller_name or "Web Caller")
        .with_metadata(meta_json)
        .with_grants(
            lk_api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
        .to_jwt()
    )

    return {
        "livekit_url": url,
        "token": token,
        "room_name": room_name,
        "call_id": call_id,
        "clinic_id": clinic.clinic_id,
        "clinic_name": clinic.name,
        "metadata": metadata,
    }


def extract_clinic_id_from_room_metadata(room_metadata: str, participant_metadata: str = "") -> tuple[str, dict[str, Any]]:
    """Extract verified clinic_id & routing metadata from LiveKit room or participant metadata."""
    for raw in (room_metadata, participant_metadata):
        if not raw:
            continue
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("clinic_id"):
                return str(data["clinic_id"]), data
        except Exception:
            continue
    return "", {}
