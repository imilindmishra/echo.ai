"""Seed both demo clinics into Firestore (database='echo'), seed clinic-sunrise-fhir,
and index isolated Gemini File Search knowledge bases for both clinics.

Run from echo.ai/:
    .venv/bin/dotenv -f .env run -- .venv/bin/python -m scripts.seed_platform
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from echo_platform.ehr.fhir_connector import FHIRConnector, PHONE_SYS, VISIT_SYS
from echo_platform.kb import upload_clinic_document
from echo_platform.models import (
    CallBrief,
    ClinicDoctor,
    ClinicLocation,
    ClinicTenant,
    EHRConfig,
    EscalationAlert,
    EscalationConfig,
    ONBOARDING_STAGES,
    OnboardingStepState,
    RoutingConfig,
    utc_now_iso,
)
from echo_platform.tenants import get_clinic, save_call_brief, save_clinic, save_escalation

TZ = ZoneInfo("America/Chicago")
KB_SAMPLES = Path(__file__).resolve().parent.parent / "data" / "kb_samples"


def _completed_steps() -> dict[str, OnboardingStepState]:
    now = utc_now_iso()
    return {s: OnboardingStepState(status="completed", updated_at=now) for s in ONBOARDING_STAGES}


def build_test_clinic() -> ClinicTenant:
    fhir_url = os.environ["FHIR_STORE_URL"].rstrip("/")
    return ClinicTenant(
        clinic_id="clinic-test",
        slug="test-clinic",
        name="Test Clinic",
        greeting="Thank you for calling Test Clinic. How can I help you today?",
        office_phone="000 000 0000",
        supported_languages=["en", "es"],
        default_language="en",
        timezone="America/Chicago",
        locations=[
            ClinicLocation(
                id="katy",
                name="Katy",
                code="744",
                address="100 Example Ave, Katy, TX 77494",
                hours={"mon": ["09:00", "17:00"], "wed": ["09:00", "12:00"]},
                hours_text="Mon 9:00 AM–5:00 PM, Wed 9:00 AM–12:00 PM",
            ),
            ClinicLocation(
                id="sugar-land",
                name="Sugar Land",
                code="913",
                address="200 Sample Blvd, Sugar Land, TX 77478",
                hours={"tue": ["09:00", "17:00"], "wed": ["13:00", "17:00"], "thu": ["09:00", "17:00"]},
                hours_text="Tue & Thu 9:00 AM–5:00 PM, Wed 1:00 PM–5:00 PM",
            ),
        ],
        doctors=[ClinicDoctor(id="dr-doe", name="Dr. John Doe", specialty="Internal Medicine")],
        ehr=EHRConfig(
            provider="google_fhir_r4",
            fhir_store_url=fhir_url,
            secret_ref="adc",
            status="connected",
            last_checked_at=utc_now_iso(),
        ),
        escalation=EscalationConfig(
            phone="+17135550100",
            notification_target="frontdesk@testclinic.example",
        ),
        routing=RoutingConfig(web_slug="test-clinic", sip_number="+17135550100"),
        status="active",
        onboarding_steps=_completed_steps(),
    )


def build_sunrise_clinic() -> ClinicTenant:
    fhir_url = os.environ["SUNRISE_FHIR_STORE_URL"].rstrip("/")
    return ClinicTenant(
        clinic_id="clinic-sunrise",
        slug="sunrise-family",
        name="Sunrise Family Clinic",
        greeting="Welcome to Sunrise Family Clinic! How may I assist you today?",
        office_phone="713 555 0190",
        supported_languages=["en", "es", "hi"],
        default_language="en",
        timezone="America/Chicago",
        locations=[
            ClinicLocation(
                id="downtown",
                name="Downtown Houston",
                code="201",
                address="450 Main St, Suite 300, Houston, TX 77002",
                hours={
                    "mon": ["08:30", "16:30"],
                    "tue": ["08:30", "16:30"],
                    "wed": ["08:30", "16:30"],
                    "thu": ["08:30", "16:30"],
                    "fri": ["08:30", "16:30"],
                },
                hours_text="Mon–Fri 8:30 AM–4:30 PM",
            ),
            ClinicLocation(
                id="midtown",
                name="Midtown Houston",
                code="202",
                address="880 Elgin St, Houston, TX 77004",
                hours={"tue": ["09:00", "17:00"], "thu": ["09:00", "17:00"], "fri": ["09:00", "17:00"]},
                hours_text="Tue, Thu, Fri 9:00 AM–5:00 PM",
            ),
        ],
        doctors=[
            ClinicDoctor(id="dr-sharma", name="Dr. Priya Sharma", specialty="Family Medicine & Pediatrics"),
            ClinicDoctor(id="dr-mendez", name="Dr. Carlos Mendez", specialty="Adult Primary Care"),
        ],
        ehr=EHRConfig(
            provider="google_fhir_r4",
            fhir_store_url=fhir_url,
            secret_ref="adc",
            status="connected",
            last_checked_at=utc_now_iso(),
        ),
        escalation=EscalationConfig(
            phone="+17135550199",
            notification_target="nurse-triage@sunrisefamily.example",
        ),
        routing=RoutingConfig(web_slug="sunrise-family", sip_number="+17135550190"),
        status="active",
        onboarding_steps=_completed_steps(),
    )


async def seed_sunrise_fhir(clinic: ClinicTenant) -> None:
    """Seed clinic-sunrise-fhir with completely separate Organization, Locations, Slots, Patients, Appts."""
    conn = FHIRConnector(clinic)
    now = datetime.now(TZ)
    weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

    org = [
        {
            "resourceType": "Organization",
            "id": "sunrise-clinic",
            "name": clinic.name,
            "telecom": [{"system": "phone", "value": clinic.office_phone}],
        }
    ]
    locs = [
        {
            "resourceType": "Location",
            "id": loc.id,
            "status": "active",
            "name": loc.name,
            "identifier": [{"system": "urn:echo:location-code", "value": loc.code}],
            "address": {"text": loc.address},
            "managingOrganization": {"reference": "Organization/sunrise-clinic"},
        }
        for loc in clinic.locations
    ]
    pracs = [
        {
            "resourceType": "Practitioner",
            "id": doc.id,
            "name": [{"text": doc.name, "family": doc.name.split()[-1], "given": [doc.name.split()[1]]}],
        }
        for doc in clinic.doctors
    ]
    scheds = [
        {
            "resourceType": "Schedule",
            "id": f"sched-{loc.id}",
            "active": True,
            "actor": [{"reference": f"Location/{loc.id}"}, {"reference": f"Practitioner/{clinic.doctors[0].id}"}],
            "comment": loc.hours_text,
        }
        for loc in clinic.locations
    ]

    slots = []
    for d_off in range(30):
        day = now.date() + timedelta(days=d_off)
        wd = weekdays[day.weekday()]
        for loc in clinic.locations:
            span = loc.hours.get(wd)
            if not span:
                continue
            sh, sm = map(int, span[0].split(":"))
            eh, em = map(int, span[1].split(":"))
            t = datetime.combine(day, time(sh, sm), TZ)
            end = datetime.combine(day, time(eh, em), TZ)
            while t < end:
                if t.hour != 12:
                    slots.append(
                        {
                            "resourceType": "Slot",
                            "id": f"slot-{loc.id}-{t.strftime('%Y%m%d%H%M')}",
                            "schedule": {"reference": f"Schedule/sched-{loc.id}"},
                            "status": "free",
                            "start": t.isoformat(timespec="seconds"),
                            "end": (t + timedelta(minutes=30)).isoformat(timespec="seconds"),
                        }
                    )
                t += timedelta(minutes=30)

    patients = [
        ("pat-aarav-patel", "Aarav", "Patel", "1986-04-12", "male", "+17135550201"),
        ("pat-sofia-garcia", "Sofia", "Garcia", "1991-08-24", "female", "+17135550202"),
        ("pat-maya-chen", "Maya", "Chen", "2018-02-10", "female", "+17135550203"),
        ("pat-omar-hassan", "Omar", "Hassan", "1974-11-19", "male", "+17135550204"),
    ]
    pat_res = [
        {
            "resourceType": "Patient",
            "id": pid,
            "identifier": [{"system": PHONE_SYS, "value": ph}],
            "name": [{"family": last, "given": [first]}],
            "birthDate": dob,
            "gender": gender,
            "telecom": [{"system": "phone", "value": ph}],
        }
        for pid, first, last, dob, gender, ph in patients
    ]

    d0 = now.date()
    appts = [
        {
            "resourceType": "Appointment",
            "id": f"sunrise-appt-{d0.strftime('%Y%m%d')}-1",
            "status": "booked",
            "appointmentType": {"coding": [{"system": VISIT_SYS, "code": "NP", "display": "New patient"}]},
            "description": "Pediatric well-child checkup",
            "start": datetime.combine(d0, time(9, 30), TZ).isoformat(timespec="seconds"),
            "end": datetime.combine(d0, time(10, 0), TZ).isoformat(timespec="seconds"),
            "participant": [
                {"actor": {"reference": "Patient/pat-maya-chen"}, "status": "accepted"},
                {"actor": {"reference": "Location/downtown"}, "status": "accepted"},
                {"actor": {"reference": "Practitioner/dr-sharma"}, "status": "accepted"},
            ],
        },
        {
            "resourceType": "Appointment",
            "id": f"sunrise-appt-{d0.strftime('%Y%m%d')}-2",
            "status": "booked",
            "appointmentType": {"coding": [{"system": VISIT_SYS, "code": "FU", "display": "Follow-up"}]},
            "description": "Blood pressure follow-up (booked in Spanish)",
            "start": datetime.combine(d0, time(11, 0), TZ).isoformat(timespec="seconds"),
            "end": datetime.combine(d0, time(11, 30), TZ).isoformat(timespec="seconds"),
            "participant": [
                {"actor": {"reference": "Patient/pat-sofia-garcia"}, "status": "accepted"},
                {"actor": {"reference": "Location/midtown"}, "status": "accepted"},
                {"actor": {"reference": "Practitioner/dr-mendez"}, "status": "accepted"},
            ],
        },
    ]

    comms = [
        {
            "resourceType": "Communication",
            "id": "sunrise-comm-1",
            "status": "completed",
            "sent": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
            "sender": {"display": "Aarav Patel (+17135550201)"},
            "recipient": [{"reference": "Organization/sunrise-clinic"}],
            "payload": [{"contentString": "Requested Hindi-speaking appointment confirmation for next Tuesday."}],
        },
        {
            "resourceType": "Communication",
            "id": "sunrise-comm-2",
            "status": "completed",
            "sent": (now - timedelta(hours=3)).isoformat(timespec="seconds"),
            "sender": {"display": "Omar Hassan (+17135550204)"},
            "recipient": [{"reference": "Organization/sunrise-clinic"}],
            "payload": [{"contentString": "Prescription refill request for metformin 500mg."}],
        },
    ]

    async def put_batch(items: list[dict]) -> None:
        for i in range(0, len(items), 100):
            chunk = items[i : i + 100]
            await conn._request(
                "POST",
                "",
                body={
                    "resourceType": "Bundle",
                    "type": "batch",
                    "entry": [
                        {"resource": r, "request": {"method": "PUT", "url": f"{r['resourceType']}/{r['id']}"}}
                        for r in chunk
                    ],
                },
            )

    for group_name, group in [
        ("Organization", org),
        ("Locations", locs),
        ("Practitioners", pracs),
        ("Schedules", scheds),
        ("Slots", slots),
        ("Patients", pat_res),
        ("Appointments", appts),
        ("Communications", comms),
    ]:
        await put_batch(group)
        print(f"  sunrise-fhir {group_name}: {len(group)} written")
    await conn.close()


def seed_sample_briefs_and_alerts() -> None:
    save_call_brief(
        CallBrief(
            call_id="call-seed-test-01",
            clinic_id="clinic-test",
            clinic_name="Test Clinic",
            caller_name="Ava Testcase",
            caller_phone="+15555550101",
            channel="web",
            detected_language="en",
            summary="Booked a follow-up visit at Sugar Land (913) and answered self-pay fee question ($95).",
            outcome="booked",
            tool_trace=[
                {"tool": "route_clinic", "detail": "Resolved /call/test-clinic → clinic-test", "ms": 11},
                {"tool": "search_clinic_kb", "detail": "Cited test_clinic_kb.txt ($95 follow-up)", "ms": 210},
                {"tool": "patient-search", "detail": "Found Ava Testcase", "ms": 185},
                {"tool": "book-appointment", "detail": "FHIR transaction committed", "ms": 290},
            ],
        )
    )
    save_call_brief(
        CallBrief(
            call_id="call-seed-sunrise-01",
            clinic_id="clinic-sunrise",
            clinic_name="Sunrise Family Clinic",
            caller_name="Sofia Garcia",
            caller_phone="+17135550202",
            channel="sip",
            detected_language="es",
            summary="Handled call in Spanish; booked blood pressure follow-up with Dr. Carlos Mendez at Midtown.",
            outcome="booked",
            tool_trace=[
                {"tool": "route_clinic", "detail": "Resolved SIP +17135550190 → clinic-sunrise", "ms": 9},
                {"tool": "patient-search", "detail": "Found Sofia Garcia", "ms": 170},
                {"tool": "book-appointment", "detail": "FHIR transaction committed (Midtown 202)", "ms": 265},
            ],
        )
    )
    save_call_brief(
        CallBrief(
            call_id="call-seed-sunrise-02",
            clinic_id="clinic-sunrise",
            clinic_name="Sunrise Family Clinic",
            caller_name="Aarav Patel",
            caller_phone="+17135550201",
            channel="web",
            detected_language="hi",
            summary="Caller reported persistent high fever in child; advised urgent medical evaluation and escalated to nurse triage.",
            outcome="escalated",
            escalated=True,
            escalation_reason="Pediatric persistent high fever red-flag escalation",
        )
    )
    save_escalation(
        EscalationAlert(
            alert_id="alert-seed-sunrise-01",
            clinic_id="clinic-sunrise",
            clinic_name="Sunrise Family Clinic",
            call_id="call-seed-sunrise-02",
            severity="urgent",
            reason="Pediatric persistent high fever reported during Hindi call — requires nurse triage callback",
            caller_name="Aarav Patel",
            caller_phone="+17135550201",
            destination="nurse-triage@sunrisefamily.example",
            status="open",
        )
    )


async def main() -> None:
    print("1. Saving clinics to Firestore (database='echo')...")
    existing_test = get_clinic("clinic-test")
    test_clinic = build_test_clinic()
    if existing_test and existing_test.knowledge_base.store_id:
        test_clinic.knowledge_base = existing_test.knowledge_base
    save_clinic(test_clinic)

    existing_sunrise = get_clinic("clinic-sunrise")
    sunrise_clinic = build_sunrise_clinic()
    if existing_sunrise and existing_sunrise.knowledge_base.store_id:
        sunrise_clinic.knowledge_base = existing_sunrise.knowledge_base
    save_clinic(sunrise_clinic)
    print("   Saved clinic-test and clinic-sunrise.")

    print("2. Seeding clinic-sunrise-fhir...")
    await seed_sunrise_fhir(sunrise_clinic)

    print("3. Indexing isolated Gemini File Search Knowledge Bases...")
    if not test_clinic.knowledge_base.documents:
        doc = upload_clinic_document(
            test_clinic,
            "test_clinic_kb.txt",
            (KB_SAMPLES / "test_clinic_kb.txt").read_bytes(),
        )
        print(f"   clinic-test KB: {doc.filename} -> {doc.status} (store: {test_clinic.knowledge_base.store_id})")
    else:
        print(f"   clinic-test KB already indexed ({len(test_clinic.knowledge_base.documents)} doc(s))")

    if not sunrise_clinic.knowledge_base.documents:
        doc = upload_clinic_document(
            sunrise_clinic,
            "sunrise_clinic_kb.txt",
            (KB_SAMPLES / "sunrise_clinic_kb.txt").read_bytes(),
        )
        print(f"   clinic-sunrise KB: {doc.filename} -> {doc.status} (store: {sunrise_clinic.knowledge_base.store_id})")
    else:
        print(f"   clinic-sunrise KB already indexed ({len(sunrise_clinic.knowledge_base.documents)} doc(s))")

    print("4. Seeding sample Call Briefs & Escalation Alert...")
    seed_sample_briefs_and_alerts()
    print("DONE!")


if __name__ == "__main__":
    asyncio.run(main())
