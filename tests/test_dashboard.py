"""Dashboard API checks against a fake FHIR store. Run from echo.ai:

    .venv/bin/python tests/test_dashboard.py
"""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from test_clinic_agent import ehr  # noqa: F401
except ImportError:  # ehr.py not written yet: stand in a module with the agreed interface
    ehr = types.ModuleType("test_clinic_agent.ehr")
    async def _missing(*a, **k):
        raise NotImplementedError
    ehr.fhir = _missing
    pkg = sys.modules.setdefault("test_clinic_agent", types.ModuleType("test_clinic_agent"))
    pkg.ehr = ehr
    sys.modules["test_clinic_agent.ehr"] = ehr

from fastapi.testclient import TestClient  # noqa: E402

from dashboard import main  # noqa: E402

client = TestClient(main.app)
CALLS: list[tuple[str, dict]] = []


def bundle(*resources, total=None):
    return {"resourceType": "Bundle", "type": "searchset", "total": len(resources) if total is None else total,
            "entry": [{"resource": r} for r in resources]}


def appt(id, status, start, loc, pid, code="FU", display="Follow-up", reason=""):
    return {"resourceType": "Appointment", "id": id, "status": status, "start": start, "description": reason,
            "appointmentType": {"coding": [{"system": "urn:echo:visit-type", "code": code, "display": display}]},
            "participant": [{"actor": {"reference": f"Patient/{pid}"}}, {"actor": {"reference": f"Location/{loc}"}},
                            {"actor": {"reference": "Practitioner/dr-doe"}}]}


def patient(id, family, given, phone):
    return {"resourceType": "Patient", "id": id, "name": [{"family": family, "given": [given]}],
            "birthDate": "1985-04-12", "telecom": [{"system": "phone", "value": phone}]}


def slot(id, sched, start, status="free"):
    return {"resourceType": "Slot", "id": id, "schedule": {"reference": f"Schedule/{sched}"},
            "status": status, "start": start}


LOCATIONS = [
    {"resourceType": "Location", "id": "katy", "name": "Katy",
     "identifier": [{"system": "urn:echo:location", "value": "744"}],
     "hoursOfOperation": [{"daysOfWeek": ["mon", "tue", "wed", "thu"], "openingTime": "08:00:00", "closingTime": "17:00:00"}]},
    {"resourceType": "Location", "id": "sugar-land", "name": "Sugar Land",
     "identifier": [{"system": "urn:echo:location", "value": "913"}],
     "hoursOfOperation": [{"daysOfWeek": ["tue", "thu"], "openingTime": "09:00:00", "closingTime": "16:30:00"}]},
]
SCHEDULES = [{"resourceType": "Schedule", "id": "sched-katy", "actor": [{"reference": "Location/katy"}]},
             {"resourceType": "Schedule", "id": "sched-sugar-land", "actor": [{"reference": "Location/sugar-land"}]}]
APPTS = [
    appt("a1", "booked", "2026-12-17T09:00:00-06:00", "katy", "p1", reason="Knee pain"),
    appt("a2", "pending", "2026-12-17T10:00:00-06:00", "katy", "p2", "NP", "New patient"),
    appt("a3", "cancelled", "2026-12-17T11:00:00-06:00", "sugar-land", "p1"),
    appt("a4", "proposed", "2026-12-17T23:30:00-06:00", "sugar-land", "p2"),  # 05:30Z next UTC day, still Dec 17 Central
]
PATIENTS = [patient("p1", "Smith", "John", "+18325551234"), patient("p2", "Gonzalez", "Maria", "+12815550000")]
SLOTS = [
    slot("s1", "sched-katy", "2026-12-18T09:00:00-06:00"), slot("s2", "sched-katy", "2026-12-18T09:30:00-06:00"),
    slot("s3", "sched-katy", "2026-12-21T09:00:00-06:00"), slot("s4", "sched-katy", "2026-12-22T09:00:00-06:00"),
    slot("s5", "sched-katy", "2026-12-23T09:00:00-06:00"),
    slot("s6", "sched-sugar-land", "2026-12-22T09:00:00-06:00"),
]
MSGS = [{"resourceType": "Communication", "id": "c1", "status": "in-progress", "sent": "2026-12-17T10:24:00-06:00",
         "category": [{"coding": [{"code": "message"}]}],
         "sender": {"display": "John Smith", "identifier": {"value": "+18325551234"}},
         "payload": [{"contentString": "<b>Call me</b>"}]}]


async def fake_fhir(method, path, params=None, body=None):
    assert method == "GET", "dashboard must be read-only"
    params = params or {}
    CALLS.append((path, params))
    if path == "Appointment":
        return bundle(*APPTS, *PATIENTS)
    if path == "Communication":
        return bundle(total=4) if params.get("_summary") == "count" else bundle(*MSGS)
    if path == "Slot":
        return bundle(*SLOTS)
    return bundle(*{"Location": LOCATIONS, "Schedule": SCHEDULES, "Patient": PATIENTS,
                    "Organization": [{"resourceType": "Organization", "id": "test-clinic", "name": "Test Clinic",
                                      "telecom": [{"system": "phone", "value": "+17135550100"}]}],
                    "Practitioner": [{"resourceType": "Practitioner", "id": "dr-doe",
                                      "name": [{"prefix": ["Dr."], "given": ["John"], "family": "Doe"}]}]}[path])


async def broken_fhir(*a, **k):
    raise RuntimeError("secret internals: token=abc")


def use(fn):
    ehr.fhir = fn
    CALLS.clear()


def test_index_served():
    r = client.get("/")
    assert r.status_code == 200 and "EHR Dashboard" in r.text


def test_overview_counts_and_status_mapping():
    use(fake_fhir)
    d = client.get("/api/overview", params={"date": "2026-12-17"}).json()
    assert d["tiles"] == {"total": 4, "confirmed": 1, "pending": 2, "cancelled": 1, "messages": 4}, d["tiles"]
    assert [a["statusLabel"] for a in d["appointments"]] == ["Confirmed", "Pending", "Cancelled", "Pending"]
    a1 = d["appointments"][0]
    assert (a1["time"], a1["patient"], a1["reason"], a1["locationLabel"]) == ("9:00 AM", "John Smith", "Knee pain", "Katy (744)")
    assert d["appointments"][1]["reason"] == "New patient"
    assert d["messages"][0]["text"] == "<b>Call me</b>" and d["messages"][0]["unread"]
    assert d["patients"][0]["phone"] == "(832) 555-1234" and d["patients"][0]["dob"] == "04/12/1985"
    info = d["info"]
    assert info["phone"] == "(713) 555-0100" and info["providers"] == ["Dr. John Doe"]
    assert [l["label"] for l in info["locations"]] == ["Katy (744)", "Sugar Land (913)"]
    assert info["locations"][0]["hours"] == "Mon – Thu, 8:00 AM – 5:00 PM"
    assert info["locations"][1]["hours"] == "Tue, Thu, 9:00 AM – 4:30 PM"


def test_location_filter():
    use(fake_fhir)
    d = client.get("/api/overview", params={"date": "2026-12-17", "location": "sugar-land"}).json()
    assert {a["location"] for a in d["appointments"]} == {"sugar-land"}
    assert d["tiles"]["total"] == 2 and d["tiles"]["cancelled"] == 1
    assert [a["location"] for a in d["availability"]] == ["sugar-land"]
    assert client.get("/api/overview", params={"location": "x y"}).status_code == 422


def test_central_day_boundaries():
    use(fake_fhir)
    client.get("/api/appointments", params={"date": "2026-12-17"})
    assert CALLS[-1][1]["date"] == ["ge2026-12-17T00:00:00-06:00", "lt2026-12-18T00:00:00-06:00"], CALLS[-1]
    client.get("/api/appointments", params={"date": "2026-03-08"})  # DST starts: day is 23h long
    assert CALLS[-1][1]["date"] == ["ge2026-03-08T00:00:00-06:00", "lt2026-03-09T00:00:00-05:00"], CALLS[-1]
    assert main.local("2026-12-18T05:30:00Z").date().isoformat() == "2026-12-17"


def test_upcoming_skips_days_without_free_slots():
    use(fake_fhir)
    d = client.get("/api/overview", params={"date": "2026-12-17"}).json()
    av = {a["location"]: a["days"] for a in d["availability"]}
    assert [(x["date"], x["free"]) for x in av["katy"]] == [("2026-12-18", 2), ("2026-12-21", 1), ("2026-12-22", 1)]
    assert [x["date"] for x in av["sugar-land"]] == ["2026-12-22"]
    slot_call = next(p for path, p in CALLS if path == "Slot")
    assert slot_call["status"] == "free" and slot_call["start"] == "ge2026-12-18T00:00:00-06:00"
    # busy slots and slots on/before the chosen day never count
    got = main.upcoming([slot("x", "sched-katy", "2026-12-18T09:00:00-06:00", "busy"),
                         slot("y", "sched-katy", "2026-12-17T16:00:00-06:00")], {"sched-katy": "katy"}, main.date(2026, 12, 17))
    assert got == {}


def test_list_endpoints():
    use(fake_fhir)
    assert len(client.get("/api/patients").json()["items"]) == 2
    m = client.get("/api/messages").json()
    assert m["unread"] == 4 and m["items"][0]["name"] == "John Smith"
    assert [l["code"] for l in client.get("/api/locations").json()["items"]] == ["744", "913"]
    s = client.get("/api/schedules", params={"date": "2026-12-18", "location": "katy"}).json()["items"]
    assert [x["id"] for x in s] == ["sched-katy"]


def test_fhir_failure_is_502_without_details():
    use(broken_fhir)
    for url in ["/api/overview", "/api/appointments", "/api/patients", "/api/messages", "/api/locations", "/api/schedules"]:
        r = client.get(url)
        assert r.status_code == 502, (url, r.status_code)
        assert "secret" not in r.text and "Traceback" not in r.text, r.text


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)  # the 502 test logs expected tracebacks
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print("ok", name)
    print(f"{len(tests)} passed")
