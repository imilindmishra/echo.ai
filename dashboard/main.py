"""Echo.ai Multi-Tenant, Multi-Clinic Voice AI Platform — FastAPI Backend.

Run from the echo.ai directory:
    .venv/bin/dotenv -f .env run -- .venv/bin/uvicorn dashboard.main:app --host 127.0.0.1 --port 8080

Preserves all Phase 1 single-clinic EHR routes (defaulting to ehr.fhir when clinic_id
is omitted) while powering full multi-tenant clinic management, 6-stage onboarding,
Gemini File Search KB management, call briefs, escalations, and LiveKit WebRTC test calls.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import Body, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from test_clinic_agent import ehr

log = logging.getLogger("dashboard")
TZ = ZoneInfo("America/Chicago")
INDEX = Path(__file__).with_name("index.html")
STATIC_DIR = Path(__file__).with_name("static")
STATIC_DIR.mkdir(exist_ok=True)
STATUS = {"booked": "Confirmed", "pending": "Pending", "proposed": "Pending", "cancelled": "Cancelled"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LOC = Query("all", pattern=r"^[A-Za-z0-9\-.]{1,64}$")

app = FastAPI(title="Echo.ai Multi-Tenant Voice AI Platform", docs_url="/api/docs", redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------- Tenant-scoped FHIR access ----------

async def fhir(path: str, params: dict | None = None, clinic_id: str | None = None) -> dict:
    """GET via tenant-scoped FHIRConnector when clinic_id is set, else Phase 1 ehr.fhir."""
    if clinic_id:
        from echo_platform.ehr.fhir_connector import get_connector_for_clinic
        from echo_platform.tenants import get_clinic

        clinic = get_clinic(clinic_id)
        if clinic is None:
            raise HTTPException(404, f"Unknown clinic '{clinic_id}'")
        conn = get_connector_for_clinic(clinic)
        try:
            return await conn.query(path, params=params)
        except Exception:
            log.exception("Tenant FHIR GET %s (%s) failed", path, clinic_id)
            raise HTTPException(502, f"FHIR store request failed for {clinic.name}")
        finally:
            await conn.close()
    try:
        return await ehr.fhir("GET", path, params=params)
    except Exception:
        log.exception("FHIR GET %s failed", path)
        raise HTTPException(502, "FHIR store request failed")


async def search(path: str, params: dict | None = None, clinic_id: str | None = None) -> list[dict]:
    bundle = await fhir(path, {"_count": 1000, **(params or {})}, clinic_id=clinic_id)
    return [e["resource"] for e in bundle.get("entry", []) if "resource" in e]


def day_range(d: date) -> list[str]:
    start = datetime.combine(d, time(), TZ)
    end = datetime.combine(d + timedelta(days=1), time(), TZ)
    return [f"ge{start.isoformat()}", f"lt{end.isoformat()}"]


def today() -> date:
    return datetime.now(TZ).date()


# ---------- formatting ----------

def local(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ) if iso else None


def clock(dt: datetime | None) -> str:
    return dt.strftime("%I:%M %p").lstrip("0") if dt else ""


def phone_fmt(p: str | None) -> str:
    digits = "".join(c for c in p or "" if c.isdigit())
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" if len(digits) == 10 else (p or "")


def phone_of(res: dict) -> str:
    return phone_fmt(next((t.get("value") for t in res.get("telecom", []) if t.get("system") == "phone"), ""))


def name_of(res: dict) -> str:
    names = res.get("name")
    if isinstance(names, str):
        return names
    n = (names or [{}])[0]
    return n.get("text") or " ".join([*n.get("prefix", []), *n.get("given", []), n.get("family", "")]).strip()


def ref_id(ref: str | None) -> str:
    return (ref or "").rsplit("/", 1)[-1]


def actor(appt: dict, rtype: str) -> str:
    for p in appt.get("participant", []):
        ref = p.get("actor", {}).get("reference", "")
        if ref.startswith(rtype + "/"):
            return ref_id(ref)
    return ""


def loc_info(loc: dict) -> dict:
    code = next(
        (
            i.get("value")
            for i in loc.get("identifier", [])
            if i.get("system") in ("urn:echo:location", "urn:echo:location-code")
        ),
        "",
    )
    name = loc.get("name", loc.get("id", ""))
    addr = loc.get("address", {})
    return {
        "id": loc.get("id"),
        "name": name,
        "code": code,
        "label": f"{name} ({code})" if code else name,
        "address": addr.get("text")
        or ", ".join(filter(None, [*addr.get("line", []), addr.get("city"), addr.get("state"), addr.get("postalCode")])),
        "phone": phone_of(loc),
        "hours": hours_fmt(loc.get("hoursOfOperation", [])),
    }


def hours_fmt(hoo: list[dict]) -> str:
    parts = []
    for h in hoo:
        days = sorted(h.get("daysOfWeek", []), key=lambda d: DAYS.index(d) if d in DAYS else 9)
        idx = [DAYS.index(d) for d in days if d in DAYS]
        if len(idx) > 2 and idx == list(range(idx[0], idx[-1] + 1)):
            span = f"{days[0].title()} – {days[-1].title()}"
        else:
            span = ", ".join(d.title() for d in days)
        t = lambda s: clock(datetime.combine(date.today(), time.fromisoformat(s))) if s else "?"
        parts.append(f"{span}, {t(h.get('openingTime'))} – {t(h.get('closingTime'))}")
    return "; ".join(parts)


def appt_row(a: dict, patients: dict, locs: dict) -> dict:
    start = local(a.get("start"))
    coding = (a.get("appointmentType", {}).get("coding") or [{}])[0]
    pid, lid = actor(a, "Patient"), actor(a, "Location")
    loc = locs.get(lid, {})
    return {
        "id": a.get("id"),
        "start": a.get("start"),
        "date": start.strftime("%a, %b %d") if start else "",
        "time": clock(start),
        "patient": name_of(patients[pid]) if pid in patients else (pid or "Unknown"),
        "patientPhone": phone_of(patients.get(pid, {})),
        "type": coding.get("display") or coding.get("code", ""),
        "reason": a.get("description") or coding.get("display", ""),
        "location": lid,
        "locationLabel": loc.get("label", lid),
        "status": a.get("status", ""),
        "statusLabel": STATUS.get(a.get("status", ""), a.get("status", "").title()),
    }


def msg_row(c: dict) -> dict:
    sent = local(c.get("sent"))
    sender = c.get("sender", {})
    return {
        "id": c.get("id"),
        "name": sender.get("display") or "Unknown caller",
        "phone": phone_fmt(sender.get("identifier", {}).get("value")),
        "text": ((c.get("payload") or [{}])[0]).get("contentString", ""),
        "category": (((c.get("category") or [{}])[0].get("coding") or [{}])[0]).get("code", "message"),
        "unread": c.get("status") == "in-progress",
        "sent": c.get("sent"),
        "when": "" if not sent else clock(sent) if sent.date() == today() else sent.strftime("%b %d, ") + clock(sent),
    }


def patient_row(p: dict) -> dict:
    dob = p.get("birthDate", "")
    try:
        dob = date.fromisoformat(dob).strftime("%m/%d/%Y")
    except ValueError:
        pass
    return {
        "id": p.get("id"),
        "name": name_of(p),
        "dob": dob,
        "phone": phone_of(p),
        "gender": p.get("gender", "").title(),
        "updated": p.get("meta", {}).get("lastUpdated"),
    }


# ---------- shared FHIR reads ----------

async def locations(clinic_id: str | None = None) -> dict:
    return {l["id"]: loc_info(l) for l in await search("Location", clinic_id=clinic_id)}


async def appointments(day: date, location: str, locs: dict, clinic_id: str | None = None) -> list[dict]:
    bundle = await fhir(
        "Appointment",
        {"date": day_range(day), "_include": "Appointment:patient", "_count": 1000},
        clinic_id=clinic_id,
    )
    res = [e["resource"] for e in bundle.get("entry", []) if "resource" in e]
    patients = {r["id"]: r for r in res if r.get("resourceType") == "Patient"}
    rows = [appt_row(a, patients, locs) for a in res if a.get("resourceType") == "Appointment"]
    if location != "all":
        rows = [r for r in rows if r["location"] == location]
    return sorted(rows, key=lambda r: r["start"] or "")


async def schedule_locations(clinic_id: str | None = None) -> dict:
    return {
        s["id"]: next(
            (ref_id(a["reference"]) for a in s.get("actor", []) if a.get("reference", "").startswith("Location/")),
            "",
        )
        for s in await search("Schedule", clinic_id=clinic_id)
    }


async def unread_count(clinic_id: str | None = None) -> int:
    params = {"status": "in-progress", "_count": 200} if clinic_id else {"status": "in-progress", "_summary": "count"}
    b = await fhir("Communication", params, clinic_id=clinic_id)
    if "total" in b and isinstance(b["total"], int):
        return b["total"]
    return len(b.get("entry") or [])


def upcoming(slots: list[dict], sched_loc: dict, after: date, days: int = 3) -> dict:
    out: dict[str, dict[date, int]] = {}
    for s in slots:
        if s.get("status") != "free":
            continue
        d = local(s.get("start")).date()
        if d <= after:
            continue
        lid = sched_loc.get(ref_id(s.get("schedule", {}).get("reference")), "")
        out.setdefault(lid, {})
        out[lid][d] = out[lid].get(d, 0) + 1
    return {
        lid: [{"date": d.isoformat(), "label": d.strftime("%a, %b %d"), "free": n} for d, n in sorted(per.items())[:days]]
        for lid, per in out.items()
    }


# ---------- HTML entrypoints ----------

@app.get("/", include_in_schema=False)
@app.get("/overview", include_in_schema=False)
@app.get("/operations", include_in_schema=False)
@app.get("/operations/{clinic_id}", include_in_schema=False)
@app.get("/config", include_in_schema=False)
@app.get("/config/{clinic_id}", include_in_schema=False)
@app.get("/test-call", include_in_schema=False)
@app.get("/test-call/{slug}", include_in_schema=False)
@app.get("/call/{slug}", include_in_schema=False)
@app.get("/onboarding", include_in_schema=False)
@app.get("/onboarding/{clinic_id}", include_in_schema=False)
def index(clinic_id: str = "", slug: str = ""):
    return FileResponse(INDEX, headers={"Cache-Control": "no-store"})


# ---------- Phase 1 & Tenant-Scoped EHR Routes ----------

@app.get("/api/overview")
async def overview(
    day: date | None = Query(None, alias="date"),
    location: str = LOC,
    clinic_id: str | None = Query(None),
):
    day = day or today()
    start = datetime.combine(day + timedelta(days=1), time(), TZ).isoformat()
    locs, sched_loc, msgs, unread, recent, slots, orgs, docs = await asyncio.gather(
        locations(clinic_id),
        schedule_locations(clinic_id),
        search("Communication", {"_sort": "-sent", "_count": 5}, clinic_id=clinic_id),
        unread_count(clinic_id),
        search("Patient", {"_sort": "-_lastUpdated", "_count": 5}, clinic_id=clinic_id),
        search("Slot", {"status": "free", "start": f"ge{start}", "_sort": "start"}, clinic_id=clinic_id),
        search("Organization", clinic_id=clinic_id),
        search("Practitioner", clinic_id=clinic_id),
    )
    appts = await appointments(day, location, locs, clinic_id=clinic_id)
    count = lambda label: sum(r["statusLabel"] == label for r in appts)
    avail = upcoming(slots, sched_loc, day)
    org = orgs[0] if orgs else {}
    return {
        "clinic_id": clinic_id,
        "date": day.isoformat(),
        "location": location,
        "tiles": {
            "total": len(appts),
            "confirmed": count("Confirmed"),
            "pending": count("Pending"),
            "cancelled": count("Cancelled"),
            "messages": unread,
        },
        "appointments": appts,
        "messages": [msg_row(c) for c in msgs][:3],
        "unread": unread,
        "patients": [patient_row(p) for p in recent][:3],
        "availability": [
            {"location": lid, "label": l["label"], "days": avail.get(lid, [])}
            for lid, l in locs.items()
            if location in ("all", lid)
        ],
        "info": {
            "clinic": org.get("name", ""),
            "phone": phone_of(org),
            "locations": list(locs.values()),
            "providers": [name_of(p) for p in docs],
        },
    }


@app.get("/api/appointments")
async def appointments_list(
    day: date | None = Query(None, alias="date"),
    location: str = LOC,
    clinic_id: str | None = Query(None),
):
    day = day or today()
    return {
        "date": day.isoformat(),
        "items": await appointments(day, location, await locations(clinic_id), clinic_id=clinic_id),
    }


@app.get("/api/patients")
async def patients_list(clinic_id: str | None = Query(None)):
    return {"items": [patient_row(p) for p in await search("Patient", {"_sort": "-_lastUpdated", "_count": 200}, clinic_id=clinic_id)]}


@app.get("/api/messages")
async def messages_list(clinic_id: str | None = Query(None)):
    msgs, unread = await asyncio.gather(
        search("Communication", {"_sort": "-sent", "_count": 200}, clinic_id=clinic_id),
        unread_count(clinic_id),
    )
    return {"unread": unread, "items": [msg_row(c) for c in msgs]}


@app.get("/api/locations")
async def locations_list(clinic_id: str | None = Query(None)):
    return {"items": list((await locations(clinic_id)).values())}


@app.get("/api/schedules")
async def schedules_list(
    day: date | None = Query(None, alias="date"),
    location: str = LOC,
    clinic_id: str | None = Query(None),
):
    day = day or today()
    locs, scheds, slots = await asyncio.gather(
        locations(clinic_id),
        search("Schedule", clinic_id=clinic_id),
        search("Slot", {"start": day_range(day), "_sort": "start"}, clinic_id=clinic_id),
    )
    items = []
    for s in scheds:
        lid = next(
            (ref_id(a["reference"]) for a in s.get("actor", []) if a.get("reference", "").startswith("Location/")),
            "",
        )
        if location not in ("all", lid):
            continue
        mine = [x for x in slots if ref_id(x.get("schedule", {}).get("reference")) == s["id"]]
        items.append(
            {
                "id": s["id"],
                "location": lid,
                "label": locs.get(lid, {}).get("label", lid),
                "active": s.get("active", True),
                "free": sum(x.get("status") == "free" for x in mine),
                "slots": [{"time": clock(local(x.get("start"))), "status": x.get("status")} for x in mine],
            }
        )
    return {"date": day.isoformat(), "items": items}


# ---------- Phase 2 Multi-Tenant Platform Routes ----------

@app.get("/api/platform/summary")
async def platform_summary():
    from echo_platform.tenants import list_call_briefs, list_clinics, list_escalations

    clinics = await asyncio.to_thread(list_clinics)
    briefs = await asyncio.to_thread(list_call_briefs, None, 100)
    alerts = await asyncio.to_thread(list_escalations, None, 100)
    langs = sorted({l for c in clinics for l in c.supported_languages})
    return {
        "kpis": {
            "active_clinics": sum(c.status == "active" for c in clinics),
            "onboarding_clinics": sum(c.status == "onboarding" for c in clinics),
            "total_clinics": len(clinics),
            "calls_handled": len(briefs),
            "languages_count": len(langs),
            "booked_calls": sum(b.outcome == "booked" for b in briefs),
            "open_escalations": sum(a.status == "open" for a in alerts),
        },
        "clinics": [c.public_dict() for c in clinics],
        "recent_briefs": [b.model_dump() for b in briefs[:10]],
        "open_alerts": [a.model_dump() for a in alerts if a.status == "open"][:10],
    }


@app.get("/api/clinics")
async def clinics_list():
    from echo_platform.tenants import list_clinics
    return {"items": [c.public_dict() for c in await asyncio.to_thread(list_clinics)]}


@app.get("/api/clinics/{clinic_id}")
async def clinic_detail(clinic_id: str):
    from echo_platform.tenants import get_clinic
    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")
    return clinic.public_dict()


@app.post("/api/clinics")
async def create_clinic(payload: dict[str, Any] = Body(...)):
    """Stage 1 of self-service onboarding: register clinic identity & operations."""
    from echo_platform.models import ClinicDoctor, ClinicLocation, ClinicTenant, OnboardingStepState, RoutingConfig, utc_now_iso
    from echo_platform.tenants import get_clinic_by_slug, save_clinic, slugify

    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Clinic name is required")
    slug = slugify(payload.get("slug") or name)
    if await asyncio.to_thread(get_clinic_by_slug, slug):
        slug = f"{slug}-{uuid.uuid4().hex[:4]}"
    clinic_id = f"clinic-{slug}"

    locs = [ClinicLocation.model_validate(x) for x in payload.get("locations") or []]
    docs = [ClinicDoctor.model_validate(x) for x in payload.get("doctors") or []]
    clinic = ClinicTenant(
        clinic_id=clinic_id,
        slug=slug,
        name=name,
        greeting=(payload.get("greeting") or f"Thank you for calling {name}. How can I help you today?").strip(),
        office_phone=(payload.get("office_phone") or "000 000 0000").strip(),
        supported_languages=payload.get("supported_languages") or ["en"],
        default_language=payload.get("default_language") or "en",
        timezone=payload.get("timezone") or "America/Chicago",
        locations=locs,
        doctors=docs,
        routing=RoutingConfig(web_slug=slug, sip_number=payload.get("sip_number") or ""),
        status="onboarding",
    )
    clinic.onboarding_steps["identity_ops"] = OnboardingStepState(status="completed", updated_at=utc_now_iso())
    await asyncio.to_thread(save_clinic, clinic)
    return clinic.public_dict()


@app.patch("/api/clinics/{clinic_id}")
async def patch_clinic(clinic_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.tenants import update_clinic_fields
    updated = await asyncio.to_thread(update_clinic_fields, clinic_id, payload)
    if updated is None:
        raise HTTPException(404, "Clinic not found")
    return updated.public_dict()


@app.post("/api/clinics/{clinic_id}/status")
async def toggle_clinic_status(clinic_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.tenants import update_clinic_fields
    status = payload.get("status")
    if status not in ("active", "inactive", "onboarding"):
        raise HTTPException(400, "Invalid status")
    updated = await asyncio.to_thread(update_clinic_fields, clinic_id, {"status": status})
    if updated is None:
        raise HTTPException(404, "Clinic not found")
    return updated.public_dict()


# ---------- 6-Stage Onboarding & Provisioning Endpoints (Retryable) ----------

@app.post("/api/clinics/{clinic_id}/onboarding/ehr")
async def onboarding_ehr(clinic_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.ehr.fhir_connector import get_connector_for_clinic
    from echo_platform.models import OnboardingStepState, utc_now_iso
    from echo_platform.tenants import get_clinic, save_clinic

    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")
    clinic.ehr.provider = payload.get("provider") or "google_fhir_r4"
    clinic.ehr.fhir_store_url = (payload.get("fhir_store_url") or clinic.ehr.fhir_store_url).strip()
    clinic.ehr.secret_ref = (payload.get("secret_ref") or clinic.ehr.secret_ref or "adc").strip()
    clinic.ehr.last_checked_at = utc_now_iso()

    conn = get_connector_for_clinic(clinic)
    try:
        ok, msg = await conn.health_check()
    finally:
        await conn.close()

    if ok:
        clinic.ehr.status = "connected"
        clinic.ehr.last_error = ""
        clinic.onboarding_steps["ehr_connection"] = OnboardingStepState(status="completed", updated_at=utc_now_iso())
    else:
        clinic.ehr.status = "error"
        clinic.ehr.last_error = msg[:240]
        clinic.onboarding_steps["ehr_connection"] = OnboardingStepState(status="failed", updated_at=utc_now_iso(), error=msg[:240])
    await asyncio.to_thread(save_clinic, clinic)
    return {"ok": ok, "message": msg, "clinic": clinic.public_dict()}


@app.post("/api/clinics/{clinic_id}/kb/upload")
async def upload_kb_doc(clinic_id: str, file: UploadFile = File(...)):
    from echo_platform.kb import upload_clinic_document
    from echo_platform.models import OnboardingStepState, utc_now_iso
    from echo_platform.tenants import get_clinic, save_clinic

    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")
    content = await file.read()
    if not content:
        raise HTTPException(400, "Empty file")
    doc = await asyncio.to_thread(upload_clinic_document, clinic, file.filename or "clinic_doc.txt", content)
    if doc.status == "indexed":
        clinic.onboarding_steps["knowledge_base"] = OnboardingStepState(status="completed", updated_at=utc_now_iso())
    else:
        clinic.onboarding_steps["knowledge_base"] = OnboardingStepState(status="failed", updated_at=utc_now_iso(), error=doc.error)
    await asyncio.to_thread(save_clinic, clinic)
    return {"document": doc.model_dump(), "clinic": clinic.public_dict()}


@app.post("/api/clinics/{clinic_id}/kb/query")
async def test_kb_query(clinic_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.kb import query_clinic_kb
    from echo_platform.tenants import get_clinic

    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "Question is required")
    return await asyncio.to_thread(query_clinic_kb, clinic, question)


@app.post("/api/clinics/{clinic_id}/onboarding/credentials-escalation")
async def onboarding_escalation(clinic_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.models import OnboardingStepState, utc_now_iso
    from echo_platform.tenants import get_clinic, save_clinic

    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")
    if "secret_ref" in payload:
        clinic.ehr.secret_ref = (payload["secret_ref"] or "adc").strip()
    clinic.escalation.phone = (payload.get("phone") or clinic.escalation.phone).strip()
    clinic.escalation.notification_target = (payload.get("notification_target") or clinic.escalation.notification_target).strip()
    if payload.get("urgent_instructions"):
        clinic.escalation.urgent_instructions = payload["urgent_instructions"].strip()
    clinic.onboarding_steps["credentials_escalation"] = OnboardingStepState(status="completed", updated_at=utc_now_iso())
    await asyncio.to_thread(save_clinic, clinic)
    return clinic.public_dict()


@app.post("/api/clinics/{clinic_id}/onboarding/routing")
async def onboarding_routing(clinic_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.models import OnboardingStepState, utc_now_iso
    from echo_platform.tenants import get_clinic, save_clinic, slugify

    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")
    if payload.get("web_slug"):
        clinic.slug = slugify(payload["web_slug"])
        clinic.routing.web_slug = clinic.slug
    if "sip_number" in payload:
        clinic.routing.sip_number = (payload["sip_number"] or "").strip()
    clinic.onboarding_steps["routing"] = OnboardingStepState(status="completed", updated_at=utc_now_iso())
    await asyncio.to_thread(save_clinic, clinic)
    return clinic.public_dict()


@app.post("/api/clinics/{clinic_id}/onboarding/validate-activate")
async def onboarding_validate_activate(clinic_id: str):
    from echo_platform.ehr.fhir_connector import get_connector_for_clinic
    from echo_platform.models import OnboardingStepState, utc_now_iso
    from echo_platform.tenants import get_clinic, save_clinic

    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")

    checks: list[dict[str, Any]] = []
    # 1. EHR connectivity check
    if clinic.ehr.fhir_store_url:
        conn = get_connector_for_clinic(clinic)
        try:
            ok, msg = await conn.health_check()
        finally:
            await conn.close()
        checks.append({"name": "EHR Connectivity", "ok": ok, "detail": msg})
    else:
        checks.append({"name": "EHR Connectivity", "ok": False, "detail": "No FHIR store URL configured"})

    # 2. Knowledge Base check
    indexed = [d for d in clinic.knowledge_base.documents if d.status == "indexed"]
    checks.append({
        "name": "Knowledge Base",
        "ok": True,
        "detail": f"{len(indexed)} document(s) indexed" if indexed else "No docs yet (optional)",
    })

    # 3. Routing check
    checks.append({
        "name": "Call Routing",
        "ok": bool(clinic.routing.web_slug or clinic.routing.sip_number),
        "detail": f"/call/{clinic.routing.web_slug}" + (f" • SIP {clinic.routing.sip_number}" if clinic.routing.sip_number else ""),
    })

    all_ok = all(c["ok"] for c in checks)
    if all_ok:
        clinic.status = "active"
        clinic.onboarding_steps["validate_activate"] = OnboardingStepState(status="completed", updated_at=utc_now_iso())
    else:
        clinic.onboarding_steps["validate_activate"] = OnboardingStepState(
            status="failed",
            updated_at=utc_now_iso(),
            error="; ".join(c["detail"] for c in checks if not c["ok"]),
        )
    await asyncio.to_thread(save_clinic, clinic)
    return {"ok": all_ok, "checks": checks, "clinic": clinic.public_dict()}


# ---------- Call Briefs, Escalations & LiveKit Test Call ----------

@app.get("/api/call-briefs")
async def get_call_briefs(clinic_id: str | None = Query(None)):
    from echo_platform.tenants import list_call_briefs
    items = await asyncio.to_thread(list_call_briefs, clinic_id, 50)
    return {"items": [b.model_dump() for b in items]}


@app.get("/api/escalations")
async def get_escalations(clinic_id: str | None = Query(None)):
    from echo_platform.tenants import list_escalations
    items = await asyncio.to_thread(list_escalations, clinic_id, 50)
    return {"items": [a.model_dump() for a in items]}


@app.post("/api/escalations")
async def create_escalation(payload: dict[str, Any] = Body(...)):
    from echo_platform.models import EscalationAlert
    from echo_platform.tenants import get_clinic, save_escalation

    clinic_id = (payload.get("clinic_id") or "").strip()
    if not clinic_id:
        raise HTTPException(400, "clinic_id is required")
    clinic = await asyncio.to_thread(get_clinic, clinic_id)
    if clinic is None:
        raise HTTPException(404, "Clinic not found")

    severity = payload.get("severity") or "urgent"
    if severity not in ("urgent", "high", "normal"):
        severity = "urgent"

    alert = EscalationAlert(
        alert_id=f"alert-{uuid.uuid4().hex[:8]}",
        clinic_id=clinic.clinic_id,
        clinic_name=clinic.name,
        call_id=(payload.get("call_id") or "").strip(),
        severity=severity,
        reason=(payload.get("reason") or "Simulated red-flag clinical escalation").strip(),
        caller_name=(payload.get("caller_name") or "Test Caller").strip(),
        caller_phone=(payload.get("caller_phone") or "").strip(),
        destination=(payload.get("destination") or clinic.escalation.phone or clinic.escalation.notification_target or "Clinic Front Desk").strip(),
        status="open",
    )
    saved = await asyncio.to_thread(save_escalation, alert)
    return saved.model_dump()


@app.patch("/api/escalations/{alert_id}")
async def patch_escalation(alert_id: str, payload: dict[str, Any] = Body(...)):
    from echo_platform.tenants import update_escalation_status
    status = payload.get("status")
    if status not in ("open", "acknowledged", "resolved"):
        raise HTTPException(400, "Invalid alert status")
    updated = await asyncio.to_thread(update_escalation_status, alert_id, status)
    if updated is None:
        raise HTTPException(404, "Alert not found")
    return updated.model_dump()


@app.post("/api/clinics/{slug}/call-token")
async def create_call_token(slug: str, payload: dict[str, Any] = Body(default={})):
    from echo_platform.routing import RoutingError, mint_livekit_call_token, resolve_clinic_for_web

    try:
        clinic = await asyncio.to_thread(
            resolve_clinic_for_web,
            slug,
            allow_onboarding_test=bool(payload.get("test_mode", False)),
        )
        return mint_livekit_call_token(
            clinic,
            caller_name=payload.get("caller_name") or "Web Caller",
            channel="test" if payload.get("test_mode") else "web",
            language_hint=payload.get("language") or "",
        )
    except RoutingError as exc:
        raise HTTPException(exc.status_code, exc.message)


# ---------- Dedicated Per-Page API Routes ----------

async def _resolve_page_clinic(clinic_id: str | None = None, slug: str | None = None):
    from echo_platform.tenants import get_clinic, get_clinic_by_slug, list_clinics

    if clinic_id:
        c = await asyncio.to_thread(get_clinic, clinic_id)
        if c:
            return c
    if slug:
        c = await asyncio.to_thread(get_clinic_by_slug, slug)
        if c:
            return c
        c = await asyncio.to_thread(get_clinic, slug)
        if c:
            return c
    clinics = await asyncio.to_thread(list_clinics)
    return clinics[0] if clinics else None


@app.get("/api/pages/platform")
async def page_platform():
    summary = await platform_summary()
    return {"page": "platform", **summary}


@app.get("/api/pages/operations")
async def page_operations(
    clinic_id: str | None = Query(None),
    day: date | None = Query(None, alias="date"),
    location: str = LOC,
):
    from echo_platform.tenants import list_call_briefs, list_escalations

    clinic = await _resolve_page_clinic(clinic_id=clinic_id)
    if clinic is None:
        return {
            "page": "operations",
            "clinic": None,
            "overview": {"tiles": {}, "appointments": [], "messages": [], "availability": [], "info": {}},
            "fhir_error": "",
            "call_briefs": [],
            "escalations": [],
        }

    ov_data: dict[str, Any] = {"tiles": {}, "appointments": [], "messages": [], "availability": [], "info": {}}
    fhir_error = ""
    try:
        ov_data = await overview(day=day, location=location, clinic_id=clinic.clinic_id)
    except HTTPException as exc:
        fhir_error = str(exc.detail)
    except Exception as exc:
        fhir_error = str(exc)

    briefs, alerts = await asyncio.gather(
        asyncio.to_thread(list_call_briefs, clinic.clinic_id, 50),
        asyncio.to_thread(list_escalations, clinic.clinic_id, 50),
    )
    return {
        "page": "operations",
        "clinic": clinic.public_dict(),
        "overview": ov_data,
        "fhir_error": fhir_error,
        "call_briefs": [b.model_dump() for b in briefs],
        "escalations": [a.model_dump() for a in alerts],
    }


@app.get("/api/pages/config")
async def page_config(clinic_id: str | None = Query(None)):
    clinic = await _resolve_page_clinic(clinic_id=clinic_id)
    if clinic is None:
        raise HTTPException(404, "No clinics configured")
    return {
        "page": "config",
        "clinic": clinic.public_dict(),
        "core_rules": [
            "10-state deterministic booking/cancel/reschedule workflow",
            "PII verification & spelled name readback gates",
            "Medical safety boundaries & 911 emergency triage",
            "Strict tenant isolation across FHIR, KB & secrets",
        ],
    }


@app.get("/api/pages/onboarding")
async def page_onboarding(clinic_id: str | None = Query(None)):
    from echo_platform.models import ONBOARDING_STAGES
    from echo_platform.tenants import get_clinic, list_clinics

    clinic = await asyncio.to_thread(get_clinic, clinic_id) if clinic_id else None
    clinics = await asyncio.to_thread(list_clinics)
    return {
        "page": "onboarding",
        "clinic": clinic.public_dict() if clinic else None,
        "stages": list(ONBOARDING_STAGES),
        "total_clinics": len(clinics),
    }


@app.get("/api/pages/test-call")
async def page_test_call(
    clinic_id: str | None = Query(None),
    slug: str | None = Query(None),
):
    from echo_platform.tenants import list_call_briefs

    clinic = await _resolve_page_clinic(clinic_id=clinic_id, slug=slug)
    if clinic is None:
        raise HTTPException(404, "No clinics configured")
    briefs = await asyncio.to_thread(list_call_briefs, clinic.clinic_id, 10)
    return {
        "page": "testcall",
        "clinic": clinic.public_dict(),
        "patient_call_path": f"/call/{clinic.slug}",
        "livekit_ready": bool(
            os.getenv("LIVEKIT_URL", "").strip()
            and os.getenv("LIVEKIT_API_KEY", "").strip()
            and os.getenv("LIVEKIT_API_SECRET", "").strip()
        ),
        "recent_briefs": [b.model_dump() for b in briefs],
    }


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
