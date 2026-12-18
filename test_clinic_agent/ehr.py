"""Test Clinic EHR on a Google Cloud Healthcare API FHIR store (R4).

`call()` answers the agent's five backend tools with the JSON text the
reference n8n backend returned; `save_message()` stores an office message.

get-slots parameters, as this module reads them (keys of the config's query_params):
  actorLocation               "744" Katy, "913" Sugar Land; anything else -> both clinics.
  specificDate                YYYY-MM-DD: that ONE day, its full inventory (searchMode "day").
  preferredDateTime           "geYYYY-MM-DD" (slot_search_from): search from that day on;
                              empty = as soon as possible (searchMode "range").
  desiredAppointmentDay       MON..FRI: prefer that weekday; ANY/empty = no preference.
  desiredAppointmentPartOfDay EM <10:00, LM 10:00-12:00, M <12:00, EA 12:00-15:00,
                              LA >=15:00, A >=12:00; NA/empty = any.
  appointmentDateModifier     never set by any prompt (no such variable): ignored.
  type                        NP / F/U: slots are untyped, any slot serves either: ignored.
  Weekday and part-of-day are preferences, like the reference backend: when nothing
  matches, the unfiltered result is returned with preferredDayAvailable /
  partOfDayAvailable "false" (the prompt then says the day has no such times).
  Every search starts SLOT_MIN_LEAD_MIN from now and ends MAX_BOOK_AHEAD_DAYS out.
  A range search returns at most 3 times per day ("a SAMPLE"); a day search does not.
"""
import asyncio
import json
import os
import re
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import aiohttp

TZ = ZoneInfo("America/Chicago")
MAX_BOOK_AHEAD_DAYS = int(os.getenv("MAX_BOOK_AHEAD_DAYS", "40"))
SLOT_MIN_LEAD_MIN = int(os.getenv("SLOT_MIN_LEAD_MIN", "120"))
PHONE_SYS = "urn:echo:phone"
VISIT_SYS = "urn:echo:visit-type"
LOCATIONS = {"744": "katy", "913": "sugar-land"}
CLINIC = {"katy": ("Katy", "744"), "sugar-land": ("Sugarland", "913")}  # agent's spelling
DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4}
PART_OF_DAY = {"EM": (0, 600), "LM": (600, 720), "M": (0, 720),
               "EA": (720, 900), "LA": (900, 1440), "A": (720, 1440)}  # minutes from midnight


class FhirError(Exception):
    def __init__(self, status: int, text: str = ""):
        super().__init__(f"FHIR HTTP {status}: {text[:300]}")
        self.status = status


_session: aiohttp.ClientSession | None = None
_creds = None


async def _token() -> str:
    global _creds
    if _creds is None:
        import google.auth
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        from google.auth.transport.requests import Request
        await asyncio.to_thread(_creds.refresh, Request())
    return _creds.token


async def fhir(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    """One FHIR REST call. A list value in params repeats the key (start=ge…&start=lt…)."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    base = os.environ["FHIR_STORE_URL"].rstrip("/")
    q = [(k, str(x)) for k, v in (params or {}).items() for x in (v if isinstance(v, list) else [v])]
    headers = {"Authorization": f"Bearer {await _token()}",
               "Content-Type": "application/fhir+json;charset=utf-8"}
    async with _session.request(method, f"{base}/{path}" if path else base, params=q,
                                headers=headers, json=body) as r:
        text = await r.text()
        if r.status >= 400:
            raise FhirError(r.status, text)
        return json.loads(text) if text.strip() else {}


# --- helpers ---------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(TZ)


def norm_phone(p) -> str:
    """Any US number -> +1XXXXXXXXXX; '' when it is not ten digits."""
    d = re.sub(r"\D", "", str(p or ""))
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    return f"+1{d}" if len(d) == 10 else ""


def norm_dob(d) -> str:
    """The reference's _norm_dob: several spellings -> YYYY-MM-DD ('' if unparseable)."""
    s = str(d or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d", "%B %d, %Y", "%B %d %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _val(params: dict, raw_args: dict, *keys) -> str:
    """First non-empty, rendered value among keys (params first, then the model's args)."""
    for src in (params, raw_args or {}):
        for k in keys:
            v = str(src.get(k) or "").strip()
            if v and "{{" not in v:
                return v
    return ""


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _clock(t: datetime) -> str:
    return f"{t.hour % 12 or 12}:{t.minute:02d}{'am' if t.hour < 12 else 'pm'}"


def spoken_slot(t: datetime) -> str:
    """'Tuesday, December 1st at 9:30am' — what the agent's _SLOT_DATE_RE parses."""
    t = t.astimezone(TZ)
    return f"{t:%A}, {t:%B} {_ordinal(t.day)} at {_clock(t)}"


def spoken_appt(t: datetime) -> str:
    """'October 20th, 2026 at 4:00pm' — what the agent's _APPT_LIST_DATE_RE parses."""
    t = t.astimezone(TZ)
    return f"{t:%B} {_ordinal(t.day)}, {t.year} at {_clock(t)}"


def _at(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _entries(bundle: dict) -> list:
    return [e["resource"] for e in bundle.get("entry") or [] if "resource" in e]


def _ref_id(resource: dict, kind: str) -> str:
    for p in resource.get("participant") or []:
        ref = (p.get("actor") or {}).get("reference", "")
        if ref.startswith(kind + "/"):
            return ref.split("/", 1)[1]
    return ""


async def _find_patient(first: str, last: str, dob: str) -> dict | None:
    """Exact (case-insensitive) family + given + birthDate. The store's string search
    is a prefix match, so 'Smith' also returns 'Smithers': filter again here.
    Several matches -> the first one (ponytail: twins with one name do not exist here)."""
    dob = norm_dob(dob)
    if not (first and last and dob):
        return None
    b = await fhir("GET", "Patient", {"family": last, "given": first, "birthdate": dob})
    for p in _entries(b):
        n = (p.get("name") or [{}])[0]
        if str(n.get("family", "")).casefold() == last.casefold() and p.get("birthDate") == dob \
                and any(str(g).casefold() == first.casefold() for g in n.get("given") or []):
            return p
    return None


def _phone_of(p: dict) -> str:
    for t in p.get("telecom") or []:
        if t.get("system") == "phone" and t.get("value"):
            return t["value"]
    for i in p.get("identifier") or []:
        if i.get("system") == PHONE_SYS:
            return i.get("value", "")
    return ""


# --- tools -----------------------------------------------------------------

async def _patient_search(params, raw):
    p = await _find_patient(_val(params, raw, "first_name"), _val(params, raw, "last_name"),
                            _val(params, raw, "dob"))
    if p is None:
        return {"patientSearchResult": "patientNotFound"}
    n = (p.get("name") or [{}])[0]
    digits = re.sub(r"\D", "", _phone_of(p))[-10:]
    return {"patientSearchResult": "success", "patientId": p["id"],
            "firstName": (n.get("given") or [""])[0], "lastName": n.get("family", ""),
            "phoneNumber": digits, "phoneNumberLast4": digits[-4:], "phoneNumber2Last4": ""}


async def _appointment_search(params, raw):
    p = await _find_patient(_val(params, raw, "first_name"), _val(params, raw, "last_name"),
                            _val(params, raw, "dob"))
    if p is None:
        return {"search_status": "patientNotFound", "appointments": [], "total_count": 0,
                "message": "No patient found with that name and date of birth"}
    now = _now()
    b = await fhir("GET", "Appointment", {"patient": f"Patient/{p['id']}", "status": "booked",
                                          "date": f"ge{now.date().isoformat()}", "_count": "100"})
    rows = []
    for a in _entries(b):
        if a.get("status") != "booked" or not a.get("start") or _at(a["start"]) < now:
            continue
        clinic, code = CLINIC.get(_ref_id(a, "Location"), ("", ""))
        visit = ((a.get("appointmentType") or {}).get("coding") or [{}])[0].get("display", "")
        rows.append((_at(a["start"]), {"id": a["id"], "datetime": spoken_appt(_at(a["start"])),
                                       "clinic": clinic, "clinicCode": code, "type": visit,
                                       "staffManaged": "no"}))
    appts = [r for _, r in sorted(rows, key=lambda x: x[0])]
    n = len(appts)
    return {"search_status": "success", "appointments": appts, "total_count": n,
            "message": f"{n} future appointment{'' if n == 1 else 's'} found"}


def _prefer(slots: list, keep) -> tuple[list, str]:
    """Filter by a preference; fall back to everything when nothing matches."""
    hit = [s for s in slots if keep(s)]
    return (hit, "true") if hit else (slots, "false")


async def _get_slots(params, raw):
    now = _now()
    loc = LOCATIONS.get(_val(params, raw, "actorLocation"))
    schedules = [f"Schedule/sched-{loc}"] if loc else [f"Schedule/sched-{l}" for l in CLINIC]
    earliest = now + timedelta(minutes=SLOT_MIN_LEAD_MIN)
    last_day = now.date() + timedelta(days=MAX_BOOK_AHEAD_DAYS)
    specific = norm_dob(_val(params, raw, "specificDate"))  # same YYYY-MM-DD parser
    m = re.search(r"\d{4}-\d{2}-\d{2}", _val(params, raw, "preferredDateTime"))
    if specific:
        mode, first_day, last_day = "day", date.fromisoformat(specific), min(last_day, date.fromisoformat(specific))
    else:
        mode, first_day = "range", date.fromisoformat(m.group(0)) if m else now.date()
    lo = max(earliest, datetime.combine(first_day, time(0), TZ))
    hi = datetime.combine(last_day + timedelta(days=1), time(0), TZ)
    slots = []
    if lo < hi:
        # ponytail: one page of 500 (~6 weeks of one clinic); page via link[next] if seeds grow
        b = await fhir("GET", "Slot", {"schedule": ",".join(schedules), "status": "free",
                                       "start": [f"ge{lo.isoformat(timespec='seconds')}",
                                                 f"lt{hi.isoformat(timespec='seconds')}"],
                                       "_sort": "start", "_count": "500"})
        slots = sorted(((_at(s["start"]).astimezone(TZ), s["id"]) for s in _entries(b)
                        if s.get("status") == "free" and lo <= _at(s["start"]) < hi),
                       key=lambda x: x[0])
    day = _val(params, raw, "desiredAppointmentDay").upper()[:3]
    part = _val(params, raw, "desiredAppointmentPartOfDay").upper()
    day_ok = pod_ok = "true"
    if day in DAYS and mode == "range":
        slots, day_ok = _prefer(slots, lambda s: s[0].weekday() == DAYS[day])
    if part in PART_OF_DAY:
        a, z = PART_OF_DAY[part]
        slots, pod_ok = _prefer(slots, lambda s: a <= s[0].hour * 60 + s[0].minute < z)
    picked, per_day = [], {}
    for t, sid in slots:
        if mode == "range" and per_day.get(t.date(), 0) >= 3:
            continue
        per_day[t.date()] = per_day.get(t.date(), 0) + 1
        picked.append((t, sid))
        if len(picked) == 10:
            break
    out = {"results": "success" if picked else "no_slots_found", "totalSlots": len(picked),
           "degraded": "false", "searchMode": mode, "preferredDayAvailable": day_ok,
           "partOfDayAvailable": pod_ok, "desiredDay": day or "ANY", "desiredPartOfDay": part or "NA"}
    for i, (t, sid) in enumerate(picked, 1):
        out[f"slotId{i}"], out[f"date{i}"] = sid, spoken_slot(t)
    return out


def _visit_type(params, raw, existing: bool) -> tuple[str, str]:
    """book-appointment carries no patient_type; the reason the agent writes does
    ('New patient visit' / 'Follow up visit'). Else: a known patient is F/U."""
    t = _val(params, raw, "type", "patient_type").upper().replace("/", "")
    reason = _val(params, raw, "appointmentDetails").lower()
    if t not in ("NP", "FU"):
        t = "NP" if "new patient" in reason else "FU" if "follow" in reason or existing else "NP"
    return t, {"NP": "New patient", "FU": "Follow-up"}[t]


def _booking_phone(params, raw) -> str:
    """The chart's number when the caller confirmed the chart; else the calling number
    (`user_number`, which the agent seam must add: the config sends phone={{phoneNumber}},
    empty when use_calling_number is yes); else the dictated number."""
    if _val(params, raw, "chart_confirmed").lower() == "yes" and norm_phone(_val(params, raw, "chart_phone")):
        return norm_phone(_val(params, raw, "chart_phone"))
    if _val(params, raw, "use_calling_number").lower() == "yes":
        return norm_phone(_val(params, raw, "user_number", "phone", "phoneNumber"))
    return norm_phone(_val(params, raw, "phone", "phoneNumber"))


def _unavailable(why: str) -> dict:
    return {"bookOutcome": "slot_unavailable", "bookReason": why}


async def _book(params, raw):
    slot_id = _val(params, raw, "slot_id")
    if not slot_id:
        return {"bookOutcome": "rejected", "bookReason": "no slot_id"}
    try:
        slot = await fhir("GET", f"Slot/{slot_id}")
    except FhirError as e:
        if e.status in (404, 410):
            return _unavailable("that slot does not exist")
        raise
    if slot.get("status") != "free":
        return _unavailable("that time was just taken")
    if _at(slot["start"]) < _now():
        return _unavailable("that time has passed")
    confirmed = _val(params, raw, "chart_confirmed").lower() == "yes"
    first = _val(params, raw, *(["chart_first_name"] if confirmed else []), "first_name")
    last = _val(params, raw, *(["chart_last_name"] if confirmed else []), "last_name")
    dob = norm_dob(_val(params, raw, "dob"))
    phone = _booking_phone(params, raw)
    patient = await _find_patient(first, last, dob)
    if patient is None and not (first and last and dob and phone):
        return {"bookOutcome": "rejected",
                "bookReason": "new patient needs first name, last name, date of birth and a phone number"}
    code, display = _visit_type(params, raw, patient is not None)
    loc = (slot.get("schedule") or {}).get("reference", "").replace("Schedule/sched-", "")
    entries = []
    if patient is None:
        pref = f"urn:uuid:{uuid.uuid4()}"
        entries.append({"fullUrl": pref, "request": {
            "method": "POST", "url": "Patient",
            # matches only the same person on that number, never a family member sharing it
            "ifNoneExist": f"identifier={PHONE_SYS}|{phone}&birthdate={dob}&family={last}"},
            "resource": {"resourceType": "Patient",
                         "identifier": [{"system": PHONE_SYS, "value": phone}],
                         "name": [{"family": last, "given": [first]}], "birthDate": dob,
                         "gender": _val(params, raw, "gender").lower() or "unknown",
                         "telecom": [{"system": "phone", "value": phone}]}})
    else:
        pref = f"Patient/{patient['id']}"
    slot_busy = {**slot, "status": "busy"}
    slot_busy.pop("meta", None)
    entries.append({"resource": slot_busy, "request": {
        "method": "PUT", "url": f"Slot/{slot_id}",
        "ifMatch": f'W/"{(slot.get("meta") or {}).get("versionId", "")}"'}})
    entries.append({"fullUrl": f"urn:uuid:{uuid.uuid4()}", "request": {"method": "POST", "url": "Appointment"},
                    "resource": {
                        "resourceType": "Appointment", "status": "booked",
                        "appointmentType": {"coding": [{"system": VISIT_SYS, "code": code, "display": display}]},
                        "description": _val(params, raw, "appointmentDetails") or display + " visit",
                        "start": slot["start"], "end": slot["end"],
                        "slot": [{"reference": f"Slot/{slot_id}"}],
                        "created": _now().isoformat(timespec="seconds"),
                        "participant": [{"actor": {"reference": r}, "status": "accepted"}
                                        for r in (pref, f"Location/{loc}", "Practitioner/dr-doe")]}})
    try:
        resp = await fhir("POST", "", body={"resourceType": "Bundle", "type": "transaction", "entry": entries})
    except FhirError as e:
        if e.status in (409, 412, 429):  # 429: Google's answer to concurrent writes on one resource
            return _unavailable(f"that time was just taken (HTTP {e.status})")
        if e.status < 500:
            return {"bookOutcome": "rejected", "bookReason": f"the record system refused the booking (HTTP {e.status})"}
        return {"bookOutcome": "transient", "bookReason": f"the record system failed (HTTP {e.status})"}
    except aiohttp.ClientConnectorError as e:  # connect failed, nothing sent. Timeouts and
        # dropped connections propagate: the write may have landed (agent's OUTCOME UNKNOWN path)
        return {"bookOutcome": "transient", "bookReason": f"could not reach the record system ({e.__class__.__name__})"}
    appt_id = ""
    for e in resp.get("entry") or []:
        m = re.search(r"(?:^|/)Appointment/([^/]+)", (e.get("response") or {}).get("location", ""))
        if m:
            appt_id = m.group(1)
    if appt_id:
        try:  # read back by id: search is eventually consistent
            appt = await fhir("GET", f"Appointment/{appt_id}")
            if appt.get("status") != "booked":
                return {"bookOutcome": "rejected", "bookReason": "the appointment did not save as booked"}
        except FhirError:
            pass  # the transaction committed; a failed read-back proves nothing
    return {"status": "success", "appointmentId": appt_id,
            "message": f"Booked {spoken_slot(_at(slot['start']))}"}


async def _cancel(params, raw):
    aid = _val(params, raw, "appointmentId", "appointment_id")
    try:
        appt = await fhir("GET", f"Appointment/{aid}") if aid else None
    except FhirError as e:
        if e.status not in (404, 410):
            raise
        appt = None
    if appt is None:
        return {"cancellationResult": "failed", "cancellationMessage": "Invalid Appointment"}
    if appt.get("status") == "cancelled":
        return {"cancellationResult": "success", "cancellationMessage": "Appointment was already cancelled"}
    entries = []
    for s in appt.get("slot") or []:
        try:
            slot = await fhir("GET", s["reference"])
        except FhirError:
            continue
        free = {**slot, "status": "free"}
        free.pop("meta", None)
        entries.append({"resource": free, "request": {
            "method": "PUT", "url": s["reference"],
            "ifMatch": f'W/"{(slot.get("meta") or {}).get("versionId", "")}"'}})
    upd = {**appt, "status": "cancelled"}
    upd.pop("meta", None)
    entries.insert(0, {"resource": upd, "request": {
        "method": "PUT", "url": f"Appointment/{aid}",
        "ifMatch": f'W/"{(appt.get("meta") or {}).get("versionId", "")}"'}})
    try:
        await fhir("POST", "", body={"resourceType": "Bundle", "type": "transaction", "entry": entries})
    except FhirError as e:
        if e.status >= 500:
            raise
        return {"cancellationResult": "failed",
                "cancellationMessage": f"The record system refused the cancellation (HTTP {e.status})"}
    return {"cancellationResult": "success", "cancellationMessage": "Appointment cancelled"}


TOOLS = {"patient-search": _patient_search, "appointment-search": _appointment_search,
         "get-slots": _get_slots, "book-appointment": _book, "cancel-appointment": _cancel}


async def call(tool: str, params: dict, raw_args: dict) -> str:
    if tool not in TOOLS:
        raise ValueError(f"unknown EHR tool {tool!r}")
    return json.dumps(await TOOLS[tool](params or {}, raw_args or {}))


async def save_message(*, first_name: str = "", last_name: str = "", phone: str = "",
                       text: str, category: str = "message") -> None:
    phone = norm_phone(phone)
    sender = {"display": f"{first_name} {last_name}".strip() or "Unknown caller"}
    comm = {"resourceType": "Communication", "status": "in-progress",
            "category": [{"coding": [{"system": "urn:echo:message-kind",
                                      "code": "refill" if category == "refill" else "message"}]}],
            "sender": sender, "payload": [{"contentString": text}],
            "sent": _now().isoformat(timespec="seconds")}
    if phone:
        sender["identifier"] = {"system": PHONE_SYS, "value": phone}
        hits = _entries(await fhir("GET", "Patient", {"identifier": f"{PHONE_SYS}|{phone}"}))
        if hits:
            comm["subject"] = {"reference": f"Patient/{hits[0]['id']}"}
    await fhir("POST", "Communication", body=comm)
