"""Offline tests for test_clinic_agent.ehr against an in-memory fake FHIR store.

    .venv/bin/python -m tests.test_ehr
"""
import asyncio
import copy
import json
import re
from datetime import datetime

from test_clinic_agent import ehr
from scripts import seed

NOW = datetime(2026, 12, 17, 8, 0, tzinfo=ehr.TZ)  # a Thursday
DB: dict = {}

# --- the fake store --------------------------------------------------------


def _put(db, kind, rid, res):
    v = int(((db.get(f"{kind}/{rid}") or {}).get("meta") or {}).get("versionId", "0")) + 1
    db[f"{kind}/{rid}"] = {**copy.deepcopy(res), "resourceType": kind, "id": rid, "meta": {"versionId": str(v)}}
    return db[f"{kind}/{rid}"]


def _match(res, key, want) -> bool:
    if key.startswith("_") and key != "_id":
        return True
    vals = want if isinstance(want, list) else [want]
    if key == "_id":
        return res["id"] in vals[0].split(",")
    for w in vals:
        if key in ("family", "given"):
            n = (res.get("name") or [{}])[0]
            got = [n.get("family", "")] if key == "family" else n.get("given") or []
            if not any(g.casefold().startswith(w.casefold()) for g in got):  # store default: prefix
                return False
        elif key == "birthdate" and res.get("birthDate") != w:
            return False
        elif key == "identifier" and not any(f"{i['system']}|{i['value']}" == w for i in res.get("identifier") or []):
            return False
        elif key == "status" and res.get("status") != w:
            return False
        elif key == "schedule" and res["schedule"]["reference"] not in w.split(","):
            return False
        elif key == "patient" and w not in [p["actor"]["reference"] for p in res.get("participant") or []]:
            return False
        elif key in ("start", "date"):
            op, val = w[:2], w[2:]
            got = res["start"] if len(val) > 10 else res["start"][:10]
            if len(val) > 10:
                got, val = datetime.fromisoformat(got), datetime.fromisoformat(val)
            if (op == "ge" and got < val) or (op == "lt" and got >= val):
                return False
    return True


def _search(db, kind, params):
    return [r for k, r in db.items() if k.startswith(kind + "/")
            and all(_match(r, k2, v) for k2, v in (params or {}).items())]


def _deref(o, urls):
    if isinstance(o, dict):
        return {k: (urls.get(v, v) if k == "reference" else _deref(v, urls)) for k, v in o.items()}
    return [_deref(x, urls) for x in o] if isinstance(o, list) else o


async def fake_fhir(method, path, params=None, body=None):
    await asyncio.sleep(0)  # lets concurrent callers interleave like real I/O
    if method == "GET" and "/" in path:
        if path not in DB:
            raise ehr.FhirError(404, "not found")
        return copy.deepcopy(DB[path])
    if method == "GET":
        return {"resourceType": "Bundle", "entry": [{"resource": copy.deepcopy(r)} for r in _search(DB, path, params)]}
    if method == "POST" and path:
        return _put(DB, path, f"gen-{len(DB)}", body)
    assert method == "POST" and body["type"] == "transaction", (method, path)
    db, urls, out = copy.deepcopy(DB), {}, []
    for e in body["entry"]:
        req, res = e["request"], _deref(e["resource"], urls)
        if req["method"] == "PUT":
            cur = db.get(req["url"])
            if "ifMatch" in req and (cur is None or req["ifMatch"] != f'W/"{cur["meta"]["versionId"]}"'):
                raise ehr.FhirError(412, "version mismatch")
            kind, rid = req["url"].split("/")
        else:
            kind = req["url"]
            q = dict(x.split("=", 1) for x in req.get("ifNoneExist", "").split("&") if x)
            hit = _search(db, kind, q) if q else []
            if hit:
                urls[e["fullUrl"]] = f"{kind}/{hit[0]['id']}"
                continue
            rid = f"gen-{len(db)}"
        r = _put(db, kind, rid, res)
        if e.get("fullUrl"):
            urls[e["fullUrl"]] = f"{kind}/{rid}"
        out.append({"response": {"status": "201", "location": f"{kind}/{rid}/_history/{r['meta']['versionId']}"}})
    DB.clear()
    DB.update(db)
    return {"resourceType": "Bundle", "type": "transaction-response", "entry": out}


def setup():
    DB.clear()
    ehr.fhir = fake_fhir
    ehr._now = lambda: NOW
    for r in seed.reference() + seed.slots(NOW) + seed.patients():
        _put(DB, r["resourceType"], r["id"], r)


def run(tool, **params):
    return json.loads(asyncio.run(ehr.call(tool, params, {})))


# the agent's parsers, copied from the reference vj_agent/agent.py
_SLOT_DATE_RE = re.compile(r"\s*(\w+),?\s+(\w+)\s+(\d{1,2})(?:st|nd|rd|th)?,?(?:\s+\d{4})?\s+at\s+(.+?)\s*$", re.I)
_TIME_RE = re.compile(r"\s*(\d{1,2}):(\d{2})\s*([ap])\.?\s*m\.?\s*$", re.I)  # _spoken_time
_APPT_LIST_DATE_RE = re.compile(r"^\s*(\w+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", re.I)


def slots_of(out):
    return [(out[f"slotId{i}"], out[f"date{i}"]) for i in range(1, 11) if out.get(f"slotId{i}")]


def book(slot_id, **kw):
    p = dict(slot_id=slot_id, first_name="Ava", last_name="Testcase", dob="1980-01-15",
             chart_confirmed="yes", chart_first_name="Ava", chart_last_name="Testcase",
             chart_phone="5555550101", appointmentDetails="Follow up visit")
    return run("book-appointment", **{**p, **kw})

# --- tests -----------------------------------------------------------------


def test_phone():
    assert ehr.norm_phone("(555) 555-0101") == "+15555550101"
    assert ehr.norm_phone("1 555 555 0101") == "+15555550101"
    assert ehr.norm_phone("+15555550101") == "+15555550101"
    assert ehr.norm_phone("555-0101") == ""


def test_patient_found():
    setup()
    out = run("patient-search", first_name="ava", last_name="TESTCASE", dob="01/15/1980")
    assert out["patientSearchResult"] == "success"
    assert (out["firstName"], out["lastName"]) == ("Ava", "Testcase")
    assert out["phoneNumber"] == "5555550101" and out["phoneNumberLast4"] == "0101"
    assert out["phoneNumber2Last4"] == ""


def test_patient_not_found():
    setup()
    assert run("patient-search", first_name="Ava", last_name="Testcase", dob="1980-01-16") \
        == {"patientSearchResult": "patientNotFound"}


def test_patient_prefix_not_matched():
    setup()
    _put(DB, "Patient", "smithers", {"name": [{"family": "Smithers", "given": ["Al"]}], "birthDate": "1990-01-01"})
    assert run("patient-search", first_name="Al", last_name="Smith", dob="1990-01-01")["patientSearchResult"] \
        == "patientNotFound"


def test_slot_format_parses():
    setup()
    out = run("get-slots", actorLocation="913", preferredDateTime="", specificDate="",
              desiredAppointmentDay="ANY", desiredAppointmentPartOfDay="NA", type="NP")
    assert out["results"] == "success" and out["totalSlots"] == 10 and out["degraded"] == "false"
    assert out["searchMode"] == "range"
    for sid, d in slots_of(out):
        m = _SLOT_DATE_RE.match(d)
        assert m and _TIME_RE.match(m.group(4)), d
        assert sid.startswith("slot-sugar-land-")
    # today is Thursday 08:00: 10:00 is the first time past the 120-minute lead
    assert out["date1"] == "Thursday, December 17th at 10:00am", out["date1"]
    days = [_SLOT_DATE_RE.match(d).group(3) for _, d in slots_of(out)]
    assert max(days.count(x) for x in days) == 3  # a sample: three per day


def test_location_and_part_of_day():
    setup()
    out = run("get-slots", actorLocation="744", desiredAppointmentPartOfDay="A")
    ds = [d for _, d in slots_of(out)]
    assert ds and all(_SLOT_DATE_RE.match(d).group(4).endswith("pm") for d in ds), ds
    assert all(s.startswith("slot-katy-") for s, _ in slots_of(out))
    assert out["partOfDayAvailable"] == "true"
    # Katy on a Wednesday is morning only: an afternoon ask on that day falls back, flagged
    out = run("get-slots", actorLocation="744", specificDate="2026-12-23", desiredAppointmentPartOfDay="A")
    assert out["searchMode"] == "day" and out["partOfDayAvailable"] == "false"
    assert out["totalSlots"] == 6 and out["date1"] == "Wednesday, December 23rd at 9:00am"


def test_weekday_and_from():
    setup()
    out = run("get-slots", actorLocation="913", desiredAppointmentDay="WED", preferredDateTime="ge2027-01-01")
    ds = [d for _, d in slots_of(out)]
    assert ds[0] == "Wednesday, January 6th at 1:00pm", ds
    assert all(d.startswith("Wednesday") for d in ds) and out["preferredDayAvailable"] == "true"
    out = run("get-slots", actorLocation="744", desiredAppointmentDay="FRI")
    assert out["preferredDayAvailable"] == "false" and out["totalSlots"] == 10


def test_horizon_and_lead():
    setup()
    out = run("get-slots", actorLocation="913", specificDate="2026-12-17")
    assert out["date1"] == "Thursday, December 17th at 10:00am"  # 9:00/9:30 inside the lead
    out = run("get-slots", actorLocation="913", preferredDateTime="ge2027-01-26")  # day 40
    assert out["totalSlots"] == 3 and out["date1"].startswith("Tuesday, January 26th")
    out = run("get-slots", actorLocation="913", preferredDateTime="ge2027-01-27")  # past 40 days
    assert out == {**out, "results": "no_slots_found", "totalSlots": 0, "degraded": "false"}


def test_book_success_and_double_booking():
    setup()
    sid = "slot-katy-202612211000"
    out = book(sid)
    assert out["status"] == "success" and out["appointmentId"], out
    a = DB[f"Appointment/{out['appointmentId']}"]
    assert a["status"] == "booked" and a["slot"] == [{"reference": f"Slot/{sid}"}]
    assert a["appointmentType"]["coding"][0]["code"] == "FU"
    assert {p["actor"]["reference"] for p in a["participant"]} == \
        {"Patient/pat-ava-testcase", "Location/katy", "Practitioner/dr-doe"}
    assert DB[f"Slot/{sid}"]["status"] == "busy"
    assert book(sid)["bookOutcome"] == "slot_unavailable"
    assert book("slot-katy-209901011000")["bookOutcome"] == "slot_unavailable"
    n = len([k for k in DB if k.startswith("Appointment/")])
    assert n == 1


def test_concurrent_booking_one_wins():
    setup()
    sid = "slot-sugar-land-202612221300"

    async def both():
        return await asyncio.gather(*(ehr.call("book-appointment", {
            "slot_id": sid, "chart_confirmed": "yes", "chart_first_name": "Ben", "chart_last_name": "Sample",
            "dob": "1975-06-30", "chart_phone": "5555550102"}, {}) for _ in range(2)))
    outs = [json.loads(x) for x in asyncio.run(both())]
    assert sorted(o.get("status") or o["bookOutcome"] for o in outs) == ["slot_unavailable", "success"], outs


def test_book_new_patient():
    setup()
    out = book("slot-katy-202612211030", chart_confirmed="", chart_first_name="", chart_last_name="",
               chart_phone="", first_name="Zed", last_name="Newperson", dob="2000-02-02", gender="male",
               use_calling_number="yes", user_number="+1 (555) 555-0199", appointmentDetails="New patient visit")
    assert out["status"] == "success", out
    pats = [r for k, r in DB.items() if k.startswith("Patient/") and r["name"][0]["family"] == "Newperson"]
    assert len(pats) == 1 and pats[0]["identifier"] == [{"system": "urn:echo:phone", "value": "+15555550199"}]
    a = DB[f"Appointment/{out['appointmentId']}"]
    assert f"Patient/{pats[0]['id']}" in [p["actor"]["reference"] for p in a["participant"]]
    assert a["appointmentType"]["coding"][0] == {"system": "urn:echo:visit-type", "code": "NP", "display": "New patient"}
    # no phone source -> rejected before anything is written
    out = book("slot-katy-202612211100", chart_confirmed="", first_name="No", last_name="Phone", dob="2000-02-02")
    assert out["bookOutcome"] == "rejected"


def test_appointment_search_and_cancel():
    setup()
    booked = book("slot-sugar-land-202612291400")["appointmentId"]
    book("slot-katy-202612211000")
    out = run("appointment-search", first_name="Ava", last_name="Testcase", dob="1980-01-15")
    assert out["search_status"] == "success" and out["total_count"] == 2
    assert out["message"] == "2 future appointments found"
    first, second = out["appointments"]
    assert first["datetime"] == "December 21st, 2026 at 10:00am" and first["clinic"] == "Katy"
    assert first["clinicCode"] == "744" and second["clinicCode"] == "913" and second["clinic"] == "Sugarland"
    assert all(_APPT_LIST_DATE_RE.match(a["datetime"]) and a["staffManaged"] == "no" for a in out["appointments"])
    out = run("cancel-appointment", appointmentId=booked, first_name="Ava", last_name="Testcase", dob="1980-01-15")
    assert out["cancellationResult"] == "success", out
    assert DB[f"Appointment/{booked}"]["status"] == "cancelled"
    assert DB["Slot/slot-sugar-land-202612291400"]["status"] == "free"
    assert run("appointment-search", first_name="Ava", last_name="Testcase", dob="1980-01-15")["total_count"] == 1
    assert run("cancel-appointment", appointmentId="nope")["cancellationResult"] == "failed"


def test_save_message():
    setup()
    asyncio.run(ehr.save_message(first_name="Ava", last_name="Testcase", phone="555-555-0101",
                                 text="Need a refill", category="refill"))
    c = next(r for k, r in DB.items() if k.startswith("Communication/"))
    assert c["status"] == "in-progress" and c["payload"] == [{"contentString": "Need a refill"}]
    assert c["category"][0]["coding"][0] == {"system": "urn:echo:message-kind", "code": "refill"}
    assert c["subject"] == {"reference": "Patient/pat-ava-testcase"}
    assert c["sender"] == {"display": "Ava Testcase", "identifier": {"system": "urn:echo:phone", "value": "+15555550101"}}
    assert c["sent"].startswith("2026-12-17T08:00")


def test_unknown_tool():
    try:
        asyncio.run(ehr.call("nope", {}, {}))
    except ValueError:
        return
    raise AssertionError("no ValueError")


def test_seed_shapes():
    sl = seed.slots(NOW)
    assert all(re.fullmatch(r"slot-(katy|sugar-land)-\d{12}", s["id"]) for s in sl)
    assert not any(datetime.fromisoformat(s["start"]).hour == 12 for s in sl)
    wd = {(s["id"].split("-2")[0], datetime.fromisoformat(s["start"]).strftime("%a")) for s in sl}
    assert wd == {("slot-katy", "Mon"), ("slot-katy", "Wed"), ("slot-sugar-land", "Tue"),
                  ("slot-sugar-land", "Wed"), ("slot-sugar-land", "Thu")}, wd
    appts = seed.appointments(NOW, {s["id"] for s in sl})
    assert [a["status"] for a in appts].count("pending") == 1
    assert {a["participant"][1]["actor"]["reference"] for a in appts} == {"Location/katy", "Location/sugar-land"}


if __name__ == "__main__":
    tests = [f for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
