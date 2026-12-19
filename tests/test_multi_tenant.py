"""Live two-clinic multi-tenant isolation & end-to-end verification suite.

Run from echo.ai/:
    .venv/bin/dotenv -f .env run -- .venv/bin/python -m tests.test_multi_tenant
"""
from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from dashboard.main import app
from echo_platform.ehr.fhir_connector import get_connector_for_clinic
from echo_platform.kb import query_clinic_kb
from echo_platform.routing import RoutingError, mint_livekit_call_token, resolve_clinic_for_web
from echo_platform.tenants import get_clinic


async def test_ehr_isolation() -> None:
    test_c = get_clinic("clinic-test")
    sun_c = get_clinic("clinic-sunrise")
    assert test_c and sun_c, "Run scripts.seed_platform first"

    c_test = get_connector_for_clinic(test_c)
    c_sun = get_connector_for_clinic(sun_c)
    try:
        # Test Clinic finds Ava, must NOT find Aarav
        ava_in_test = json.loads(await c_test.call_tool("patient-search", {"first_name": "Ava", "last_name": "Testcase", "dob": "1980-01-15"}, {}))
        aarav_in_test = json.loads(await c_test.call_tool("patient-search", {"first_name": "Aarav", "last_name": "Patel", "dob": "1986-04-12"}, {}))
        assert ava_in_test["patientSearchResult"] == "success", ava_in_test
        assert aarav_in_test["patientSearchResult"] == "patientNotFound", aarav_in_test

        # Sunrise Clinic finds Aarav, must NOT find Ava
        aarav_in_sun = json.loads(await c_sun.call_tool("patient-search", {"first_name": "Aarav", "last_name": "Patel", "dob": "1986-04-12"}, {}))
        ava_in_sun = json.loads(await c_sun.call_tool("patient-search", {"first_name": "Ava", "last_name": "Testcase", "dob": "1980-01-15"}, {}))
        assert aarav_in_sun["patientSearchResult"] == "success", aarav_in_sun
        assert ava_in_sun["patientSearchResult"] == "patientNotFound", ava_in_sun
        print("OK — EHR strict tenant isolation (clinic-test vs clinic-sunrise FHIR R4 stores)")
    finally:
        await c_test.close()
        await c_sun.close()


def test_routing_and_tokens() -> None:
    c1 = resolve_clinic_for_web("test-clinic")
    c2 = resolve_clinic_for_web("sunrise-family")
    assert c1.clinic_id == "clinic-test" and c2.clinic_id == "clinic-sunrise"

    try:
        resolve_clinic_for_web("nonexistent-clinic-xyz")
        raise AssertionError("Unknown clinic must be rejected")
    except RoutingError as e:
        assert e.status_code == 404

    tok = mint_livekit_call_token(c2, caller_name="Test Admin", channel="test")
    assert tok["token"] and tok["clinic_id"] == "clinic-sunrise" and tok["livekit_url"].startswith("wss://")
    print("OK — Pre-call clinic routing & LiveKit signed JWT token minting")


def test_kb_isolation() -> None:
    test_c = get_clinic("clinic-test")
    sun_c = get_clinic("clinic-sunrise")
    r_test = query_clinic_kb(test_c, "What is the self-pay New Patient Visit consultation fee?")
    r_sun = query_clinic_kb(sun_c, "What is the self-pay New Patient Consultation fee?")
    print(f"  clinic-test KB answer: {r_test['answer']} (citations: {r_test['citations']})")
    print(f"  clinic-sunrise KB answer: {r_sun['answer']} (citations: {r_sun['citations']})")
    assert "160" in r_test["answer"] and "140" not in r_test["answer"], r_test
    assert "140" in r_sun["answer"] and "160" not in r_sun["answer"], r_sun
    print("OK — Gemini File Search KB strict tenant isolation ($160 vs $140)")


def test_dashboard_apis() -> None:
    client = TestClient(app)
    r = client.get("/api/platform/summary")
    assert r.status_code == 200, r.text
    summary = r.json()
    assert summary["kpis"]["active_clinics"] >= 2

    ov_test = client.get("/api/overview?clinic_id=clinic-test")
    ov_sun = client.get("/api/overview?clinic_id=clinic-sunrise")
    assert ov_test.status_code == 200 and ov_sun.status_code == 200
    assert ov_test.json()["info"]["clinic"] == "Test Clinic"
    assert ov_sun.json()["info"]["clinic"] == "Sunrise Family Clinic"

    tok = client.post("/api/clinics/sunrise-family/call-token", json={"test_mode": True})
    assert tok.status_code == 200 and tok.json()["clinic_id"] == "clinic-sunrise"
    print("OK — FastAPI multi-tenant dashboard, scoped FHIR overview, and call-token APIs")


async def test_sunrise_anti_hallucination_and_recovery() -> None:
    import time as _time
    import types as _types
    import unittest as _unittest
    from echo_platform.tenant_context import active_tenant_clinic
    import echo_platform.tenants as T
    from test_clinic_agent import agent as A

    sun_c = get_clinic("clinic-sunrise")
    assert sun_c is not None
    tok = active_tenant_clinic.set(sun_c)
    try:
        # 1. Dynamic locations & clinic gates match Sunrise Family Clinic (Downtown Houston / Midtown Houston), never Katy/Sugar Land
        locs = A._tenant_locations()
        assert locs == [("201", "Downtown Houston"), ("202", "Midtown Houston")], locs
        q_ask = A._tenant_clinic_question()
        assert "Downtown" in q_ask and "Midtown" in q_ask, q_ask
        assert "Katy" not in q_ask and "Sugar" not in q_ask, q_ask

        st = A.CallState()
        NS = _types.SimpleNamespace
        ctx_no_loc = NS(session=NS(userdata=st, history=NS(items=[
            NS(type="message", role="assistant", text_content="Welcome to Sunrise Family Clinic."),
            NS(type="message", role="user", text_content="I want to book an appointment."),
        ])))
        assert not A._clinic_offered(ctx_no_loc)
        _, refused = A._gate_and_save(ctx_no_loc, "booking", {"desired_appointment_location": "201"})
        assert refused and "Downtown" in refused[0] and "Katy" not in refused[0], refused

        ctx_downtown = NS(session=NS(userdata=st, history=NS(items=[
            NS(type="message", role="assistant", text_content=q_ask),
            NS(type="message", role="user", text_content="Downtown please."),
        ])))
        assert A._clinic_offered(ctx_downtown)
        saved, refused2 = A._gate_and_save(ctx_downtown, "booking", {"desired_appointment_location": "201"})
        assert "desired_appointment_location" in saved and not refused2, (saved, refused2)

        # 2. Prompt adaptation removes Test Clinic / Katy / Sugar Land / Dr. Doe leaks
        sa = A.StateAgent("booking")
        inst = str(sa.instructions or "")
        assert "Sunrise Family Clinic" in inst
        assert "Downtown" in inst and "Midtown" in inst
        assert "Sugar Land" not in inst and "Dr. Doe" not in inst and "Katy" not in inst

        # 3. _interpret_answer works dynamically for Sunrise locations (including shorthand "downtown")
        _, fixed_dt, _ = A._interpret_answer("Which location works better for you, Downtown Houston or Midtown Houston?", "downtown", 0.9)
        assert fixed_dt and "Downtown Houston" in fixed_dt, fixed_dt
        _, _, clarify_dt = A._interpret_answer("Which location works better for you, Downtown Houston or Midtown Houston?", "uh huh", 0.4)
        assert clarify_dt and "Downtown" in clarify_dt and "Midtown" in clarify_dt and "Katy" not in clarify_dt, clarify_dt

        # 4. Garbled transcript filter catches STT noise, preserves valid short & multilingual replies
        assert A._is_garbled_transcript("x ^ 6Y") is True
        assert A._is_garbled_transcript("...") is True
        for good in ("Yes.", "No", "201", "May 4", "I", "नमस्ते", "Sí, gracias", "أريد موعد", "我想预约"):
            assert A._is_garbled_transcript(good) is False, f"False positive garbled on {good!r}"

        # 5. Active unheard-speech / STT-drop recovery fires promptly without 14s silence
        said_lines = []
        fake_session = NS(
            agent_state="listening",
            current_speech=None,
            history=NS(items=[NS(type="message", role="assistant", text_content="When would you like to come in?")]),
            say=lambda txt: said_lines.append(txt),
        )
        ok = await A._recover_unheard(fake_session, A.CallState(), reason="drop")
        assert ok and len(said_lines) == 1
        assert "Sorry, I wasn't able to hear you clearly" in said_lines[0]
        assert "When would you like to come in?" in said_lines[0]
        assert A._is_code_spoken(said_lines[0])

        # 6. Tenant cache hit + invalidation
        T._invalidate_clinic_cache()
        c_hit1 = T.get_clinic("clinic-sunrise")
        assert "clinic-sunrise" in T._clinic_cache
        assert T.get_clinic("clinic-sunrise") is c_hit1
        T._invalidate_clinic_cache("clinic-sunrise", "sunrise-family")
        assert "clinic-sunrise" not in T._clinic_cache

        print("OK — Sunrise anti-hallucination gates, prompt isolation, garbled/STT-drop recovery, and cache")
    finally:
        active_tenant_clinic.reset(tok)


async def main() -> None:
    test_routing_and_tokens()
    await test_ehr_isolation()
    test_kb_isolation()
    test_dashboard_apis()
    await test_sunrise_anti_hallucination_and_recovery()
    print("\nALL MULTI-TENANT ISOLATION & E2E TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
