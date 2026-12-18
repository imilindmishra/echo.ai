"""Test Clinic EHR dashboard: a read-only view of the clinic's FHIR store.

Run from the echo.ai directory:

    uvicorn dashboard.main:app --host 127.0.0.1 --port 8080

Environment (read by test_clinic_agent.ehr, not here):
    FHIR_STORE_URL                  base URL of the Healthcare API FHIR store (R4)
    GOOGLE_APPLICATION_CREDENTIALS  service-account JSON with FHIR read access

No authentication: bind to 127.0.0.1 only. Anyone who can reach the port sees
patient names, birth dates and phone numbers. Add auth before exposing it.

Every /api endpoint is a handful of FHIR reads. A failed FHIR call returns 502
with a short message; the page turns its footer dot red.
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

from test_clinic_agent import ehr

log = logging.getLogger("dashboard")
TZ = ZoneInfo("America/Chicago")
INDEX = Path(__file__).with_name("index.html")
STATUS = {"booked": "Confirmed", "pending": "Pending", "proposed": "Pending", "cancelled": "Cancelled"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LOC = Query("all", pattern=r"^[A-Za-z0-9\-.]{1,64}$")

app = FastAPI(title="Test Clinic EHR Dashboard", docs_url=None, redoc_url=None)


# ---------- FHIR access ----------

async def fhir(path: str, params: dict | None = None) -> dict:
    """GET via ehr.fhir; any failure becomes a 502 without details."""
    try:
        return await ehr.fhir("GET", path, params=params)
    except Exception:
        log.exception("FHIR GET %s failed", path)
        raise HTTPException(502, "FHIR store request failed")


async def search(path: str, params: dict | None = None) -> list[dict]:
    # ponytail: one page of up to 1000; follow link[next] if a clinic ever outgrows that
    bundle = await fhir(path, {"_count": 1000, **(params or {})})
    return [e["resource"] for e in bundle.get("entry", []) if "resource" in e]


def day_range(d: date) -> list[str]:
    """ge/lt bounds of a Central-time day, with offsets (DST-correct)."""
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
    code = next((i.get("value") for i in loc.get("identifier", []) if i.get("system") == "urn:echo:location"), "")
    name = loc.get("name", loc.get("id", ""))
    addr = loc.get("address", {})
    return {
        "id": loc.get("id"), "name": name, "code": code,
        "label": f"{name} ({code})" if code else name,
        "address": addr.get("text") or ", ".join(filter(None, [*addr.get("line", []), addr.get("city"), addr.get("state"), addr.get("postalCode")])),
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
        "start": a.get("start"), "date": start.strftime("%a, %b %d") if start else "",
        "time": clock(start),
        "patient": name_of(patients[pid]) if pid in patients else (pid or "Unknown"),
        "patientPhone": phone_of(patients.get(pid, {})),
        "type": coding.get("display") or coding.get("code", ""),
        "reason": a.get("description") or coding.get("display", ""),
        "location": lid, "locationLabel": loc.get("label", lid),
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
    return {"id": p.get("id"), "name": name_of(p), "dob": dob, "phone": phone_of(p),
            "gender": p.get("gender", "").title(), "updated": p.get("meta", {}).get("lastUpdated")}


# ---------- shared reads ----------

async def locations() -> dict:
    return {l["id"]: loc_info(l) for l in await search("Location")}


async def appointments(day: date, location: str, locs: dict) -> list[dict]:
    bundle = await fhir("Appointment", {"date": day_range(day), "_include": "Appointment:patient",
                                        "_count": 1000})
    res = [e["resource"] for e in bundle.get("entry", []) if "resource" in e]
    patients = {r["id"]: r for r in res if r.get("resourceType") == "Patient"}
    rows = [appt_row(a, patients, locs) for a in res if a.get("resourceType") == "Appointment"]
    if location != "all":
        rows = [r for r in rows if r["location"] == location]
    return sorted(rows, key=lambda r: r["start"] or "")


async def schedule_locations() -> dict:
    """Schedule id -> Location id, from Schedule.actor."""
    return {s["id"]: next((ref_id(a["reference"]) for a in s.get("actor", [])
                           if a.get("reference", "").startswith("Location/")), "")
            for s in await search("Schedule")}


async def unread_count() -> int:
    b = await fhir("Communication", {"status": "in-progress", "_summary": "count"})
    return b.get("total", 0)


def upcoming(slots: list[dict], sched_loc: dict, after: date, days: int = 3) -> dict:
    """Location id -> first `days` dates after `after` that have free slots, with counts."""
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
    return {lid: [{"date": d.isoformat(), "label": d.strftime("%a, %b %d"), "free": n}
                  for d, n in sorted(per.items())[:days]] for lid, per in out.items()}


# ---------- routes ----------

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(INDEX, headers={"Cache-Control": "no-store"})


@app.get("/api/overview")
async def overview(day: date | None = Query(None, alias="date"), location: str = LOC):
    day = day or today()
    start = datetime.combine(day + timedelta(days=1), time(), TZ).isoformat()
    locs, sched_loc, msgs, unread, recent, slots, orgs, docs = await asyncio.gather(
        locations(), schedule_locations(),
        search("Communication", {"_sort": "-sent", "_count": 3}), unread_count(),
        search("Patient", {"_sort": "-_lastUpdated", "_count": 3}),
        # ponytail: first 1000 free slots after the day; three clinic days fit easily
        search("Slot", {"status": "free", "start": f"ge{start}", "_sort": "start"}),
        search("Organization"), search("Practitioner"),
    )
    appts = await appointments(day, location, locs)
    count = lambda label: sum(r["statusLabel"] == label for r in appts)
    avail = upcoming(slots, sched_loc, day)
    org = orgs[0] if orgs else {}
    return {
        "date": day.isoformat(), "location": location,
        "tiles": {"total": len(appts), "confirmed": count("Confirmed"), "pending": count("Pending"),
                  "cancelled": count("Cancelled"), "messages": unread},
        "appointments": appts,
        "messages": [msg_row(c) for c in msgs][:3],
        "unread": unread,
        "patients": [patient_row(p) for p in recent][:3],
        "availability": [{"location": lid, "label": l["label"], "days": avail.get(lid, [])}
                         for lid, l in locs.items() if location in ("all", lid)],
        "info": {"clinic": org.get("name", ""), "phone": phone_of(org),
                 "locations": list(locs.values()),
                 "providers": [name_of(p) for p in docs]},
    }


@app.get("/api/appointments")
async def appointments_list(day: date | None = Query(None, alias="date"), location: str = LOC):
    day = day or today()
    return {"date": day.isoformat(), "items": await appointments(day, location, await locations())}


@app.get("/api/patients")
async def patients_list():
    return {"items": [patient_row(p) for p in await search("Patient", {"_sort": "-_lastUpdated", "_count": 200})]}


@app.get("/api/messages")
async def messages_list():
    msgs, unread = await asyncio.gather(search("Communication", {"_sort": "-sent", "_count": 200}), unread_count())
    return {"unread": unread, "items": [msg_row(c) for c in msgs]}


@app.get("/api/locations")
async def locations_list():
    return {"items": list((await locations()).values())}


@app.get("/api/schedules")
async def schedules_list(day: date | None = Query(None, alias="date"), location: str = LOC):
    """Schedules with that day's slots (time + free/busy)."""
    day = day or today()
    locs, scheds, slots = await asyncio.gather(
        locations(), search("Schedule"), search("Slot", {"start": day_range(day), "_sort": "start"}))
    items = []
    for s in scheds:
        lid = next((ref_id(a["reference"]) for a in s.get("actor", [])
                    if a.get("reference", "").startswith("Location/")), "")
        if location not in ("all", lid):
            continue
        mine = [x for x in slots if ref_id(x.get("schedule", {}).get("reference")) == s["id"]]
        items.append({"id": s["id"], "location": lid, "label": locs.get(lid, {}).get("label", lid),
                      "active": s.get("active", True),
                      "free": sum(x.get("status") == "free" for x in mine),
                      "slots": [{"time": clock(local(x.get("start"))), "status": x.get("status")} for x in mine]})
    return {"date": day.isoformat(), "items": items}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)
