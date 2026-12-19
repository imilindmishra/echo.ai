"""Tenant-scoped Google Cloud Healthcare API (FHIR R4) EHRConnector implementation."""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from ..models import ClinicTenant
from .base import EHRConnector

PHONE_SYS = "urn:echo:phone"
VISIT_SYS = "urn:echo:visit-type"
DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4}
PART_OF_DAY = {
    "EM": (0, 600),
    "LM": (600, 720),
    "M": (0, 720),
    "EA": (720, 900),
    "LA": (900, 1440),
    "A": (720, 1440),
}
MAX_BOOK_AHEAD_DAYS = int(os.getenv("MAX_BOOK_AHEAD_DAYS", "40"))
SLOT_MIN_LEAD_MIN = int(os.getenv("SLOT_MIN_LEAD_MIN", "120"))


class FhirError(Exception):
    def __init__(self, status: int, text: str = ""):
        super().__init__(f"FHIR HTTP {status}: {text[:300]}")
        self.status = status


_adc_creds = None


async def _get_adc_token() -> str:
    global _adc_creds
    if _adc_creds is None:
        import google.auth
        _adc_creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _adc_creds.valid:
        from google.auth.transport.requests import Request
        await asyncio.to_thread(_adc_creds.refresh, Request())
    return _adc_creds.token


def _ord(n: int) -> str:
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _norm_phone(s: str) -> str:
    d = re.sub(r"\D", "", s or "")
    if len(d) == 10:
        return f"+1{d}"
    if len(d) == 11 and d.startswith("1"):
        return f"+{d}"
    return f"+{d}" if len(d) > 6 else ""


def _digits10(s: str) -> str:
    d = re.sub(r"\D", "", s or "")
    return d[-10:] if len(d) >= 10 else d


def _norm_dob(s: str) -> str:
    s = (s or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
    return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else s


def _val(params: dict, raw: dict, *keys: str) -> str:
    for k in keys:
        v = params.get(k) if k in params else raw.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _entries(bundle: dict, rtype: str) -> list[dict]:
    return [
        e["resource"]
        for e in bundle.get("entry") or []
        if (e.get("resource") or {}).get("resourceType") == rtype
    ]


class FHIRConnector(EHRConnector):
    """Strictly isolated FHIR R4 connector bound to a single ClinicTenant."""

    def __init__(self, clinic: ClinicTenant):
        self.clinic = clinic
        self.clinic_id = clinic.clinic_id
        self.base_url = (clinic.ehr.fhir_store_url or "").rstrip("/")
        self.tz = ZoneInfo(clinic.timezone or "America/Chicago")
        self._session: aiohttp.ClientSession | None = None

        # Build clinic-specific location lookup tables
        self.code_to_loc_id: dict[str, str] = {}
        self.loc_id_to_meta: dict[str, tuple[str, str]] = {}
        for loc in clinic.locations:
            self.code_to_loc_id[str(loc.code)] = loc.id
            self.loc_id_to_meta[loc.id] = (loc.name, str(loc.code))
        if not self.code_to_loc_id:
            self.code_to_loc_id = {"744": "katy", "913": "sugar-land"}
            self.loc_id_to_meta = {"katy": ("Katy", "744"), "sugar-land": ("Sugarland", "913")}

        self.default_practitioner_id = clinic.doctors[0].id if clinic.doctors else "dr-doe"

    def _now(self) -> datetime:
        return datetime.now(self.tz)

    def _at(self, iso: str) -> datetime:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(self.tz)

    def _spoken_slot(self, dt: datetime) -> str:
        t = dt.astimezone(self.tz)
        h = t.hour % 12 or 12
        return f"{t.strftime('%A, %B')} {_ord(t.day)} at {h}:{t.minute:02d}{'am' if t.hour < 12 else 'pm'}"

    def _spoken_appt(self, dt: datetime) -> str:
        t = dt.astimezone(self.tz)
        h = t.hour % 12 or 12
        return f"{t.strftime('%B')} {_ord(t.day)}, {t.year} at {h}:{t.minute:02d}{'am' if t.hour < 12 else 'pm'}"

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise FhirError(500, f"Clinic {self.clinic_id} has no FHIR store URL configured")
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        q = [
            (k, str(x))
            for k, v in (params or {}).items()
            for x in (v if isinstance(v, list) else [v])
        ]
        headers = {
            "Authorization": f"Bearer {await _get_adc_token()}",
            "Content-Type": "application/fhir+json;charset=utf-8",
        }
        url = f"{self.base_url}/{path}" if path else self.base_url
        async with self._session.request(method, url, params=q, headers=headers, json=body) as r:
            text = await r.text()
            if r.status >= 400:
                raise FhirError(r.status, text)
            return json.loads(text) if text.strip() else {}

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def health_check(self) -> tuple[bool, str]:
        if not self.base_url:
            return False, "No FHIR store URL configured"
        try:
            await self._request("GET", "Organization", {"_count": "1"})
            return True, "Connected to Google Cloud Healthcare FHIR R4"
        except Exception as exc:
            return False, str(exc)

    async def query(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._request("GET", path, params)

    async def _find_patient(self, first: str, last: str, dob: str) -> dict | None:
        if not (last and dob):
            return None
        b = await self._request("GET", "Patient", {"family": last, "birthdate": dob})
        for p in _entries(b, "Patient"):
            given = [g.lower() for n in p.get("name") or [] for g in n.get("given") or []]
            if not first or any(g == first.lower() or g.startswith(first.lower()) for g in given):
                return p
        return None

    async def _patient_search(self, params: dict, raw: dict) -> dict:
        first = _val(params, raw, "first_name", "firstName")
        last = _val(params, raw, "last_name", "lastName")
        dob = _norm_dob(_val(params, raw, "dob", "date_of_birth"))
        p = await self._find_patient(first, last, dob)
        if not p:
            return {"patientSearchResult": "patientNotFound"}
        n = (p.get("name") or [{}])[0]
        phones = [
            _digits10(t.get("value", ""))
            for t in p.get("telecom") or []
            if t.get("system") == "phone" and _digits10(t.get("value", ""))
        ]
        ph = phones[0] if phones else ""
        return {
            "patientSearchResult": "success",
            "patientId": p["id"],
            "firstName": (n.get("given") or [first])[0],
            "lastName": n.get("family", last),
            "phoneNumber": ph,
            "phoneNumberLast4": ph[-4:] if len(ph) >= 4 else "",
            "phoneNumber2Last4": phones[1][-4:] if len(phones) > 1 and len(phones[1]) >= 4 else "",
        }

    async def _appointment_search(self, params: dict, raw: dict) -> dict:
        first = _val(params, raw, "first_name", "firstName")
        last = _val(params, raw, "last_name", "lastName")
        dob = _norm_dob(_val(params, raw, "dob", "date_of_birth"))
        p = await self._find_patient(first, last, dob)
        if not p:
            return {
                "search_status": "not_found",
                "appointments": [],
                "total_count": 0,
                "message": "No patient record found.",
            }
        today = self._now().date().isoformat()
        b = await self._request(
            "GET",
            "Appointment",
            {"patient": f"Patient/{p['id']}", "status": "booked", "date": f"ge{today}"},
        )
        now = self._now()
        appts = []
        for a in _entries(b, "Appointment"):
            if not a.get("start") or self._at(a["start"]) < now:
                continue
            loc_id = next(
                (
                    r["actor"]["reference"].split("/", 1)[1]
                    for r in a.get("participant") or []
                    if (r.get("actor") or {}).get("reference", "").startswith("Location/")
                ),
                next(iter(self.loc_id_to_meta.keys()), ""),
            )
            cname, ccode = self.loc_id_to_meta.get(loc_id, (loc_id.title(), ""))
            coding = ((a.get("appointmentType") or {}).get("coding") or [{}])[0]
            appts.append(
                {
                    "id": a["id"],
                    "datetime": self._spoken_appt(self._at(a["start"])),
                    "clinic": cname,
                    "clinicCode": ccode,
                    "type": coding.get("display", ""),
                    "staffManaged": False,
                    "_sort": a["start"],
                }
            )
        appts.sort(key=lambda x: x["_sort"])
        for a in appts:
            a.pop("_sort", None)
        n = len(appts)
        return {
            "search_status": "success",
            "appointments": appts,
            "total_count": n,
            "message": f"{n} future appointment{'s' if n != 1 else ''} found",
        }

    async def _get_slots(self, params: dict, raw: dict) -> dict:
        now = self._now()
        earliest = now + timedelta(minutes=SLOT_MIN_LEAD_MIN)
        horizon = datetime.combine(
            now.date() + timedelta(days=MAX_BOOK_AHEAD_DAYS),
            time(23, 59),
            self.tz,
        )
        loc_code = _val(params, raw, "actorLocation", "clinicCode")
        spec = _val(params, raw, "specificDate")
        pref = _val(params, raw, "preferredDateTime").removeprefix("ge")
        day = _val(params, raw, "desiredAppointmentDay").upper()
        part = _val(params, raw, "desiredAppointmentPartOfDay").upper()

        mode = "day" if spec else "range"
        if spec:
            d = date.fromisoformat(spec)
            start = max(earliest, datetime.combine(d, time(0, 0), self.tz))
            end = min(horizon, datetime.combine(d, time(23, 59), self.tz))
        else:
            d = date.fromisoformat(pref) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pref) else earliest.date()
            start = max(earliest, datetime.combine(d, time(0, 0), self.tz))
            end = horizon

        if start > end:
            return {
                "results": "no_slots_found",
                "totalSlots": 0,
                "degraded": "false",
                "searchMode": mode,
                "preferredDayAvailable": "false",
                "partOfDayAvailable": "false",
            }

        locs = [self.code_to_loc_id[loc_code]] if loc_code in self.code_to_loc_id else list(self.loc_id_to_meta.keys())
        bundles = await asyncio.gather(
            *[
                self._request(
                    "GET",
                    "Slot",
                    {
                        "schedule": f"Schedule/sched-{loc}",
                        "status": "free",
                        "start": [f"ge{start.isoformat()}", f"le{end.isoformat()}"],
                        "_sort": "start",
                        "_count": "120",
                    },
                )
                for loc in locs
            ]
        )
        slots = sorted(
            (
                (self._at(s["start"]), s["id"])
                for b in bundles
                for s in _entries(b, "Slot")
                if s.get("status") == "free" and start <= self._at(s["start"]) <= end
            ),
            key=lambda x: x[0],
        )

        day_ok, pod_ok = "true", "true"
        if day in DAYS and mode == "range":
            kept = [s for s in slots if s[0].weekday() == DAYS[day]]
            if kept:
                slots = kept
            else:
                day_ok = "false"
        if part in PART_OF_DAY:
            a, z = PART_OF_DAY[part]
            kept = [s for s in slots if a <= s[0].hour * 60 + s[0].minute < z]
            if kept:
                slots = kept
            else:
                pod_ok = "false"

        picked, per_day = [], {}
        for t, sid in slots:
            if mode == "range" and per_day.get(t.date(), 0) >= 3:
                continue
            per_day[t.date()] = per_day.get(t.date(), 0) + 1
            picked.append((t, sid))
            if len(picked) == 10:
                break

        out: dict[str, Any] = {
            "results": "success" if picked else "no_slots_found",
            "totalSlots": len(picked),
            "degraded": "false",
            "searchMode": mode,
            "preferredDayAvailable": day_ok,
            "partOfDayAvailable": pod_ok,
            "desiredDay": day or "ANY",
            "desiredPartOfDay": part or "NA",
        }
        for i, (t, sid) in enumerate(picked, 1):
            out[f"slotId{i}"], out[f"date{i}"] = sid, self._spoken_slot(t)
        return out

    async def _book(self, params: dict, raw: dict) -> dict:
        slot_id = _val(params, raw, "slot_id")
        if not slot_id:
            return {"bookOutcome": "rejected", "bookReason": "no slot_id"}
        try:
            slot = await self._request("GET", f"Slot/{slot_id}")
        except FhirError as e:
            if e.status in (404, 410):
                return {"bookOutcome": "slot_unavailable", "bookReason": "that slot does not exist"}
            raise
        if slot.get("status") != "free":
            return {"bookOutcome": "slot_unavailable", "bookReason": "that time was just taken"}
        if self._at(slot["start"]) < self._now():
            return {"bookOutcome": "slot_unavailable", "bookReason": "that time has passed"}

        confirmed = _val(params, raw, "chart_confirmed").lower() == "yes"
        first = _val(params, raw, *(["chart_first_name"] if confirmed else []), "first_name")
        last = _val(params, raw, *(["chart_last_name"] if confirmed else []), "last_name")
        dob = _norm_dob(_val(params, raw, "dob"))
        if confirmed and _norm_phone(_val(params, raw, "chart_phone")):
            phone = _norm_phone(_val(params, raw, "chart_phone"))
        elif _val(params, raw, "use_calling_number").lower() == "yes":
            phone = _norm_phone(_val(params, raw, "user_number", "phone", "phoneNumber"))
        else:
            phone = _norm_phone(_val(params, raw, "phone", "phoneNumber"))

        patient = await self._find_patient(first, last, dob)
        if patient is None and not (first and last and dob and phone):
            return {
                "bookOutcome": "rejected",
                "bookReason": "new patient needs first name, last name, date of birth and a phone number",
            }

        t_raw = _val(params, raw, "type", "patient_type").upper().replace("/", "")
        reason = _val(params, raw, "appointmentDetails").lower()
        if t_raw not in ("NP", "FU"):
            t_raw = "NP" if "new patient" in reason else "FU" if "follow" in reason or patient is not None else "NP"
        display = {"NP": "New patient", "FU": "Follow-up"}[t_raw]

        loc = (slot.get("schedule") or {}).get("reference", "").replace("Schedule/sched-", "")
        entries = []
        if patient is None:
            pref = f"urn:uuid:{uuid.uuid4()}"
            entries.append(
                {
                    "fullUrl": pref,
                    "request": {
                        "method": "POST",
                        "url": "Patient",
                        "ifNoneExist": f"identifier={PHONE_SYS}|{phone}&birthdate={dob}&family={last}",
                    },
                    "resource": {
                        "resourceType": "Patient",
                        "identifier": [{"system": PHONE_SYS, "value": phone}],
                        "name": [{"family": last, "given": [first]}],
                        "birthDate": dob,
                        "gender": _val(params, raw, "gender").lower() or "unknown",
                        "telecom": [{"system": "phone", "value": phone}],
                    },
                }
            )
        else:
            pref = f"Patient/{patient['id']}"

        slot_busy = {**slot, "status": "busy"}
        slot_busy.pop("meta", None)
        entries.append(
            {
                "resource": slot_busy,
                "request": {
                    "method": "PUT",
                    "url": f"Slot/{slot_id}",
                    "ifMatch": f'W/"{(slot.get("meta") or {}).get("versionId", "")}"',
                },
            }
        )
        entries.append(
            {
                "fullUrl": f"urn:uuid:{uuid.uuid4()}",
                "request": {"method": "POST", "url": "Appointment"},
                "resource": {
                    "resourceType": "Appointment",
                    "status": "booked",
                    "appointmentType": {"coding": [{"system": VISIT_SYS, "code": t_raw, "display": display}]},
                    "description": _val(params, raw, "appointmentDetails") or f"{display} visit",
                    "start": slot["start"],
                    "end": slot["end"],
                    "slot": [{"reference": f"Slot/{slot_id}"}],
                    "created": self._now().isoformat(timespec="seconds"),
                    "participant": [
                        {"actor": {"reference": r}, "status": "accepted"}
                        for r in (pref, f"Location/{loc}", f"Practitioner/{self.default_practitioner_id}")
                    ],
                },
            }
        )
        try:
            resp = await self._request(
                "POST", "", body={"resourceType": "Bundle", "type": "transaction", "entry": entries}
            )
        except FhirError as e:
            if e.status in (409, 412, 429):
                return {"bookOutcome": "slot_unavailable", "bookReason": f"that time was just taken (HTTP {e.status})"}
            if e.status < 500:
                return {"bookOutcome": "rejected", "bookReason": f"the record system refused the booking (HTTP {e.status})"}
            return {"bookOutcome": "transient", "bookReason": f"the record system failed (HTTP {e.status})"}
        except aiohttp.ClientConnectorError as e:
            return {"bookOutcome": "transient", "bookReason": f"could not reach the record system ({e.__class__.__name__})"}

        appt_id = ""
        for e in resp.get("entry") or []:
            m = re.search(r"(?:^|/)Appointment/([^/]+)", (e.get("response") or {}).get("location", ""))
            if m:
                appt_id = m.group(1)
        if appt_id:
            try:
                appt = await self._request("GET", f"Appointment/{appt_id}")
                if appt.get("status") != "booked":
                    return {"bookOutcome": "rejected", "bookReason": "the appointment did not save as booked"}
            except FhirError:
                pass
        return {
            "status": "success",
            "appointmentId": appt_id,
            "message": f"Booked {self._spoken_slot(self._at(slot['start']))}",
        }

    async def _cancel(self, params: dict, raw: dict) -> dict:
        aid = _val(params, raw, "appointmentId", "appointment_id")
        try:
            appt = await self._request("GET", f"Appointment/{aid}") if aid else None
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
                slot = await self._request("GET", s["reference"])
                sb = {**slot, "status": "free"}
                sb.pop("meta", None)
                entries.append({"resource": sb, "request": {"method": "PUT", "url": s["reference"]}})
            except FhirError:
                pass
        ac = {**appt, "status": "cancelled"}
        ac.pop("meta", None)
        entries.append({"resource": ac, "request": {"method": "PUT", "url": f"Appointment/{aid}"}})
        await self._request("POST", "", body={"resourceType": "Bundle", "type": "transaction", "entry": entries})
        return {"cancellationResult": "success", "cancellationMessage": "Appointment cancelled"}

    async def call_tool(self, tool: str, params: dict[str, Any], raw: dict[str, Any]) -> str:
        handlers = {
            "patient-search": self._patient_search,
            "appointment-search": self._appointment_search,
            "get-slots": self._get_slots,
            "book-appointment": self._book,
            "cancel-appointment": self._cancel,
        }
        fn = handlers.get(tool)
        if fn is None:
            return json.dumps({"error": f"unknown tool {tool}"})
        return json.dumps(await fn(params or {}, raw or {}))

    async def save_message(
        self,
        name: str,
        phone: str,
        text: str,
        loc_code: str = "",
    ) -> dict[str, Any]:
        loc = self.code_to_loc_id.get(loc_code, "")
        body = {
            "resourceType": "Communication",
            "status": "completed",
            "sent": self._now().isoformat(timespec="seconds"),
            "sender": {"display": f"{name or 'Caller'}" + (f" ({phone})" if phone else "")},
            "payload": [{"contentString": text}],
        }
        if loc:
            loc_name = self.loc_id_to_meta.get(loc, (loc, ""))[0]
            body["note"] = [{"text": f"Location: {loc_name}"}]
        return await self._request("POST", "Communication", body=body)


def get_connector_for_clinic(clinic: ClinicTenant) -> EHRConnector:
    if clinic.ehr.provider == "google_fhir_r4":
        return FHIRConnector(clinic)
    raise NotImplementedError(f"EHR provider '{clinic.ehr.provider}' connector is not implemented yet")
