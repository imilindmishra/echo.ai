"""Live check of ehr.py against the real FHIR store (run scripts.seed first).

    FHIR_STORE_URL=... GOOGLE_APPLICATION_CREDENTIALS=... .venv/bin/python -m scripts.smoke_fhir

Books a seeded Sugar Land slot, checks a second booking of it is slot_unavailable,
races two bookings on another slot (exactly one may win), cancels everything it
booked and reads the Appointments and Slots back by id. Leaves the store as it found it.
"""
import argparse
import asyncio
import json

from test_clinic_agent import ehr

AVA = {"first_name": "Ava", "last_name": "Testcase", "dob": "1980-01-15", "chart_confirmed": "yes",
       "chart_first_name": "Ava", "chart_last_name": "Testcase", "chart_phone": "5555550101",
       "appointmentDetails": "Follow up visit (smoke test)"}


async def call(tool, **params):
    out = json.loads(await ehr.call(tool, params, {}))
    print(f"{tool}: {json.dumps(out)[:200]}")
    return out


async def main() -> None:
    p = await call("patient-search", first_name="Ava", last_name="Testcase", dob="1980-01-15")
    assert p["patientSearchResult"] == "success", "seed first: python -m scripts.seed"
    s = await call("get-slots", actorLocation="913", preferredDateTime="", specificDate="",
                   desiredAppointmentDay="ANY", desiredAppointmentPartOfDay="NA", type="F/U")
    assert s["results"] == "success" and s["totalSlots"] >= 2, "no free slots: re-run the seed"
    one, two = s["slotId1"], s["slotId2"]
    booked = []
    try:
        b = await call("book-appointment", slot_id=one, **AVA)
        assert b.get("status") == "success", b
        booked.append((b["appointmentId"], one))
        again = await call("book-appointment", slot_id=one, **AVA)
        assert again.get("bookOutcome") == "slot_unavailable", again

        race = await asyncio.gather(*(ehr.call("book-appointment", {"slot_id": two, **AVA}, {}) for _ in range(2)))
        race = [json.loads(r) for r in race]
        print("race:", race)
        wins = [r for r in race if r.get("status") == "success"]
        booked += [(r["appointmentId"], two) for r in wins]
        assert len(wins) == 1, f"expected exactly one winner, got {len(wins)}"
        assert any(r.get("bookOutcome") == "slot_unavailable" for r in race), race

        a = await call("appointment-search", first_name="Ava", last_name="Testcase", dob="1980-01-15")
        print("  (search is eventually consistent: a fresh booking may be missing here)",
              [x["id"] for x in a["appointments"]])
    finally:
        for aid, sid in booked:
            c = await call("cancel-appointment", appointmentId=aid)
            assert c["cancellationResult"] == "success", c
            appt, slot = await ehr.fhir("GET", f"Appointment/{aid}"), await ehr.fhir("GET", f"Slot/{sid}")
            assert appt["status"] == "cancelled" and slot["status"] == "free", (appt["status"], slot["status"])
            print(f"  read back: Appointment/{aid} cancelled, Slot/{sid} free")
        if ehr._session:
            await ehr._session.close()
    print("SMOKE OK")


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    asyncio.run(main())
