"""Seed the Test Clinic FHIR store. Safe to re-run (client ids, PUT).

    .venv/bin/python -m scripts.seed            # writes to $FHIR_STORE_URL
    .venv/bin/python -m scripts.seed --dry-run  # counts only, no network

Reference data (Organization, Locations, Practitioner, Schedules) is overwritten on
every run. Slots, Patients, Appointments and Communications that already exist are
left alone, so a booked slot never flips back to free and a read message stays read.
Re-run it every few days: the agent offers slots up to 40 days out.
"""
import argparse
import asyncio
from datetime import datetime, time, timedelta

from test_clinic_agent import ehr

TZ = ehr.TZ
DAYS = 45
# weekday -> opening span; lunch 12-13 has no slots. Must match what the agent says.
HOURS = {"katy": {"mon": ("09:00", "17:00"), "wed": ("09:00", "12:00")},
         "sugar-land": {"tue": ("09:00", "17:00"), "wed": ("13:00", "17:00"), "thu": ("09:00", "17:00")}}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LOC = {"katy": ("Katy", "744"), "sugar-land": ("Sugar Land", "913")}
PATIENTS = [  # obviously fake
    ("pat-ava-testcase", "Ava", "Testcase", "1980-01-15", "female", "+15555550101"),
    ("pat-ben-sample", "Ben", "Sample", "1975-06-30", "male", "+15555550102"),
    ("pat-cleo-demo", "Cleo", "Demo", "1992-11-02", "female", "+15555550103"),
    ("pat-dan-fixture", "Dan", "Fixture", "1968-03-04", "male", "+15555550104"),
    ("pat-eve-placeholder", "Eve", "Placeholder", "2001-09-09", "female", "+15555550105"),
]


def reference() -> list:
    out = [{"resourceType": "Organization", "id": "test-clinic", "name": "Test Clinic",
            "telecom": [{"system": "phone", "value": "000 000 0000"}]},
           {"resourceType": "Practitioner", "id": "dr-doe",
            "name": [{"family": "Doe", "given": ["John"], "prefix": ["Dr."]}]}]
    for lid, (name, code) in LOC.items():
        out.append({"resourceType": "Location", "id": lid, "name": name, "status": "active",
                    "identifier": [{"system": "urn:echo:location", "value": code}],
                    "address": {"line": ["1 Placeholder Street"], "city": name, "state": "TX"},
                    "managingOrganization": {"reference": "Organization/test-clinic"},
                    "hoursOfOperation": [{"daysOfWeek": [d], "openingTime": f"{a}:00", "closingTime": f"{z}:00"}
                                         for d, (a, z) in HOURS[lid].items()]})
        out.append({"resourceType": "Schedule", "id": f"sched-{lid}", "active": True,
                    "actor": [{"reference": f"Location/{lid}"}, {"reference": "Practitioner/dr-doe"}]})
    return out


def slots(now: datetime, days: int = DAYS) -> list:
    out = []
    for n in range(days + 1):
        day = now.date() + timedelta(days=n)
        for lid, hours in HOURS.items():
            span = hours.get(WEEKDAYS[day.weekday()])
            if not span:
                continue
            t = datetime.combine(day, time.fromisoformat(span[0]), TZ)
            close = datetime.combine(day, time.fromisoformat(span[1]), TZ)
            while t < close:
                if t > now and t.hour != 12:
                    out.append({"resourceType": "Slot", "id": f"slot-{lid}-{t:%Y%m%d%H%M}",
                                "schedule": {"reference": f"Schedule/sched-{lid}"}, "status": "free",
                                "start": t.isoformat(), "end": (t + timedelta(minutes=30)).isoformat()})
                t += timedelta(minutes=30)
    return out


def patients() -> list:
    return [{"resourceType": "Patient", "id": pid, "identifier": [{"system": ehr.PHONE_SYS, "value": ph}],
             "name": [{"family": last, "given": [first]}], "birthDate": dob, "gender": sex,
             "telecom": [{"system": "phone", "value": ph}]} for pid, first, last, dob, sex, ph in PATIENTS]


def appointments(now: datetime, slot_ids: set) -> list:
    """Today's appointments, one pending; each takes its slot when that slot exists."""
    plan = [("katy", "10:00", 0, "booked", "NP"), ("sugar-land", "11:00", 1, "pending", "FU"),
            ("sugar-land", "14:00", 2, "booked", "FU"), ("katy", "15:30", 3, "booked", "FU")]
    out = []
    for i, (lid, hhmm, p, status, code) in enumerate(plan, 1):
        t = datetime.combine(now.date(), time.fromisoformat(hhmm), TZ)
        sid = f"slot-{lid}-{t:%Y%m%d%H%M}"
        a = {"resourceType": "Appointment", "id": f"seed-appt-{now:%Y%m%d}-{i}", "status": status,
             "appointmentType": {"coding": [{"system": ehr.VISIT_SYS, "code": code,
                                             "display": {"NP": "New patient", "FU": "Follow-up"}[code]}]},
             "description": {"NP": "New patient visit", "FU": "Follow up visit"}[code],
             "start": t.isoformat(), "end": (t + timedelta(minutes=30)).isoformat(),
             "created": now.isoformat(timespec="seconds"),
             "participant": [{"actor": {"reference": r}, "status": "accepted"} for r in
                             (f"Patient/{PATIENTS[p][0]}", f"Location/{lid}", "Practitioner/dr-doe")]}
        if sid in slot_ids:  # today's clinic day and still ahead: it takes the slot
            a["slot"] = [{"reference": f"Slot/{sid}"}]
        out.append(a)
    return out


def communications(now: datetime) -> list:
    msgs = [(0, "message", "Please call me back about my lab results."),
            (1, "refill", "Refill request: lisinopril 10 mg, once daily."),
            (4, "message", "Running late tomorrow, may need to move my visit.")]
    return [{"resourceType": "Communication", "id": f"seed-msg-{i}", "status": "in-progress",
             "category": [{"coding": [{"system": "urn:echo:message-kind", "code": kind}]}],
             "subject": {"reference": f"Patient/{PATIENTS[p][0]}"},
             "sender": {"display": f"{PATIENTS[p][1]} {PATIENTS[p][2]}",
                        "identifier": {"system": ehr.PHONE_SYS, "value": PATIENTS[p][5]}},
             "payload": [{"contentString": text}],
             "sent": (now - timedelta(hours=i)).isoformat(timespec="seconds")}
            for i, (p, kind, text) in enumerate(msgs, 1)]


async def _existing(resources: list) -> set:
    """Ids that already exist, by direct GET in a batch: reads are strongly
    consistent, search is not, so a slot booked a moment ago is never missed
    (and never re-written as free)."""
    have = set()
    for i in range(0, len(resources), 100):
        chunk = resources[i:i + 100]
        resp = await ehr.fhir("POST", "", body={"resourceType": "Bundle", "type": "batch", "entry": [
            {"request": {"method": "GET", "url": f"{r['resourceType']}/{r['id']}"}} for r in chunk]})
        have |= {r["id"] for r, e in zip(chunk, resp.get("entry") or [])
                 if (e.get("response") or {}).get("status", "").startswith("200")}
    return have


async def _put_all(resources: list) -> int:
    failed = 0
    for i in range(0, len(resources), 100):
        chunk = resources[i:i + 100]
        resp = await ehr.fhir("POST", "", body={"resourceType": "Bundle", "type": "batch", "entry": [
            {"resource": r, "request": {"method": "PUT", "url": f"{r['resourceType']}/{r['id']}"}}
            for r in chunk]})
        for r, e in zip(chunk, resp.get("entry") or []):
            status = (e.get("response") or {}).get("status", "")
            if not status.startswith("2"):
                failed += 1
                print(f"  FAILED {r['resourceType']}/{r['id']}: {status}")
    return failed


async def main(dry_run: bool) -> None:
    now = datetime.now(TZ)
    ref, sl, pts, comms = reference(), slots(now), patients(), communications(now)
    appts = appointments(now, {s["id"] for s in sl})
    if not dry_run:
        have = await _existing(sl + pts + appts + comms)
        sl, pts, appts, comms = ([r for r in rs if r["id"] not in have] for rs in (sl, pts, appts, comms))
    # a new appointment takes its slot: write it busy (new or existing slot)
    busy = {sid for a in appts for sid in [r["reference"][5:] for r in a.get("slot") or []]}
    sl = [s for s in sl if s["id"] not in busy] + [
        {**s, "status": "busy"} for s in slots(now) if s["id"] in busy]
    plan = [("reference", ref), ("slots", sl), ("patients", pts), ("appointments", appts),
            ("communications", comms)]
    for name, rs in plan:
        print(f"{name}: {len(rs)} to write" + (f" ({len(busy)} slot(s) busy)" if name == "slots" else ""))
    if dry_run:
        print("dry run: nothing sent")
        return
    failed = 0
    for name, rs in plan:  # order matters: referential integrity is on
        if name == "reference":
            for rtype in ("Organization", "Location", "Practitioner", "Schedule"):
                failed += await _put_all([r for r in rs if r["resourceType"] == rtype])
        else:
            failed += await _put_all(rs)
    print("done" if not failed else f"done with {failed} failure(s)")
    if ehr._session:
        await ehr._session.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print counts, touch no network")
    asyncio.run(main(ap.parse_args().dry_run))
