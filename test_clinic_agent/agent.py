"""Test Clinic receptionist on LiveKit (+ NameCollector).

Everything behavior-defining (prompts, states, edges, tool schemas) is loaded
from data/config.json, so parity bugs are config diffs, not code archaeology.
Backend tools go to the clinic EHR through ehr.py (see _http_send).

Context layout is cache-stable: instructions render ONCE per state with only
call-stable values; mutable variables live in a CALL STATE system message
appended per request (see BaseStateAgent.llm_node). History is truncated and
old tool outputs masked per request.
"""
import asyncio
import json
import logging
import os
import re
import time
import types
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
from dotenv import load_dotenv

from livekit import api, rtc
from livekit.agents import (
    Agent,
    AgentSession,
    APIConnectOptions,
    AudioConfig,
    BackgroundAudioPlayer,
    BuiltinAudioClip,
    ChatContext,
    JobContext,
    JobProcess,
    RunContext,
    WorkerOptions,
    cli,
    function_tool,
    get_job_context,
    metrics,
)
from livekit.agents.llm import FunctionCall, FunctionCallOutput
from livekit.agents.voice.agent_session import SessionConnectOptions
from livekit.agents import StopResponse
from livekit.agents.voice.agent_activity import _SpeechHandleContextVar as _SpeechHandleCtx
from livekit.plugins import google, silero
from livekit.plugins.turn_detector.english import EnglishModel

from test_clinic_agent import ehr, post_call

load_dotenv()
logger = logging.getLogger("test-clinic-agent")

_DIR = os.path.join(os.path.dirname(__file__), "data")
CONFIG = json.load(open(os.path.join(_DIR, "config.json")))
TZ = ZoneInfo(CONFIG["agent_meta"].get("timezone", "America/Chicago"))
HANDOFF_KEEP_ITEMS = int(os.getenv("HANDOFF_KEEP_ITEMS", "14"))
CTX_KEEP_ITEMS = int(os.getenv("CTX_KEEP_ITEMS", "20"))
# Trim in CHUNKS, not continuously. Cutting to a fixed tail on every request
# shifts the window by one item each time, so the conversation prefix differs
# on every single call and the whole body re-uploads uncached — measured at
# 65,452 uncached tokens in a 2m16s call. Letting it grow to the high-water
# mark and then cutting back keeps the prefix byte-stable for ~12 requests at
# a time, at the cost of carrying a few more items before each cut.
CTX_TRIM_AT = int(os.getenv("CTX_TRIM_AT", "32"))
HANDOFF_TRIM_AT = int(os.getenv("HANDOFF_TRIM_AT", "26"))
TOOL_RESULT_MAX_CHARS = 4000

# Variables safe to bake into the static instruction prefix. Everything else
# is mutable and rendered as `name [see CALL STATE]` so the prefix never
# changes mid-call (prompt caching depends on this).
STABLE_VARS = {"agent_name", "clinic_name", "urgent_transfer_rules"}

# Backend tools verify their inputs exist in the variable store before firing
# (the model is told to save_info in the same turn; never trust ordering).
TOOL_REQUIRED_VARS = {
    "patient-search": ["first_name", "last_name", "date_of_birth"],
    "appointment-search": ["first_name", "last_name", "date_of_birth"],
    "get-slots": ["first_name", "last_name", "date_of_birth", "patient_type",
                  "desired_appointment_location"],
    # G1: Book LK rejects a booking without gender ("Gender is mandatory", RM_mRx2Uo5LZdCw)
    "book-appointment": ["first_name", "last_name", "date_of_birth", "slot_id", "gender"],
    "cancel-appointment": ["first_name", "last_name", "date_of_birth", "appointment_id"],
}

# P1.4 (RM_dmXYHyGQ7R2d): "what all is offered?" asked in cancel had no clinic_info,
# so the model reached for transfer_to_front_desk and a made-up message followed
DATE_BLOCK = ""  # P2.8: set by _prepare_config; appended last to each state's instructions
KB_STATES = {"triage", "identity", "verify", "handoff", "booking", "reschedule", "cancel",
             "refill", "general", "message"}

# U2 / TTFA invariant: a backend call must never be the first thing that happens
# after the caller stops talking. Every slow tool in config.json has
# speak_during_execution=true but execution_message_description=null, so the old
# `speak and message` condition was ALWAYS false — the caller heard nothing at
# all in front of an 8-23s read. These are the fallbacks.
#
# Durations are honest against measured p50 (the reference scale plan §2): never claim
# a wait shorter than the median, because the caller checks.
# O30 (owner 2026-09-30): a new booking is never searched or offered past this
MAX_BOOK_AHEAD_DAYS = int(os.getenv("MAX_BOOK_AHEAD_DAYS", "40"))  # harnesses raise it: fixtures are Dec/Mar
# O30: a same-day slot is offered only this far out (3:30 pm was offered at 3:22 pm)
SLOT_MIN_LEAD_MIN = int(os.getenv("SLOT_MIN_LEAD_MIN", "120"))
_TIMEFRAME_RULE = (
    "- If the caller answers \"how soon\" with a question — \"what's available?\", \"what are the "
    "next openings?\", \"when can I come?\" — never ask for a date range and never repeat \"how "
    "soon\": ask once, clearly, \"Would you like to come in this week, or next week?\" Convert "
    "their answer into slot_search_from from today's date (the calendar above): this week, as soon as "
    "possible, earliest or no preference -> ge plus today; next week -> ge plus next Monday; a few "
    "weeks -> ge plus about three weeks; a named month or next month -> ge plus the first of that "
    "month (today if it is this month).")
# A4 (RM_egQgEbPpT6bP): "reschedule to some earlier date on the same week" of an
# Oct 29 booking — Oct 27/28 were open, but the search ran from next week
_SAME_WEEK_RULE = (
    " A time relative to the appointment being moved (\"earlier that week\", \"same week\", "
    "\"a day before\") is searched from the MONDAY of that appointment's week: slot_search_from = "
    "ge plus that Monday, and slot_search_specific_date empty.")
# booking only: a reschedule stays near the appointment the clinic already set
_HORIZON_RULE = (
    f" We book at most {MAX_BOOK_AHEAD_DAYS} days ahead: for anything later (three months, six "
    f"months, next year) say \"I can book up to about {MAX_BOOK_AHEAD_DAYS} days ahead — would "
    "something before then work?\" and search within that.")

# P2.6b: the reschedule prompt's post-booking re-read, replaced verbatim
_RESCHEDULE_REREAD = '3. MANDATORY MECHANICAL SEQUENCE after EVERY book-appointment call in this state — no exceptions, no shortcuts:\n   (a) Do NOT tell the caller they are booked yet and do NOT cancel anything yet. Say "One moment while I make sure that\'s locked in."\n   (b) Call appointment-search. You MUST make this call even if you believe earlier results already show the new appointment — any appointment-search result from BEFORE this booking does not count as verification. Skipping this call is an error.\n   (c) DECISION GATE — judge ONLY the newest appointment-search result, comparing each returned appointment\'s date to desired_appointment_date:\n       - NEW DATE ABSENT: calling cancel-appointment is FORBIDDEN — the EHR silently discarded the booking and cancelling now would leave the patient with NO appointment. You must NEVER say the new time is booked or confirmed. Reply naturally for one turn, then call appointment-search once more. If the new date is STILL absent: keep the old appointment, tell the caller their ORIGINAL appointment is unchanged and the new time could not be confirmed in the system, and offer to connect the front desk. A kept old appointment is always better than a lost new one.\n       - NEW DATE PRESENT: verification passed. Now check the OLD appointment in that SAME result: if the old appointment still appears, save_info(appointment_id of the OLD appointment) and call cancel-appointment for it now. If the old appointment is GONE from the result (same-day reschedule — the EHR replaces it automatically), do NOT call cancel-appointment. Then confirm to the caller in one line: new time booked, old time cancelled.\n   The booking tool\'s own success response is NOT proof of anything — only the post-booking appointment-search result counts.'
_RESCHEDULE_TRUST = (
    "3. After book-appointment in this state:\n"
    "   - SUCCESS: the new time IS booked — the booking system confirmed it; do not search "
    "again. In the same turn, save_info(appointment_id of the OLD appointment, from the "
    "appointment-search result you already have) and call cancel-appointment for it. Then "
    "confirm in one line: new time booked, old time cancelled. If the new time is on the "
    "SAME day as the old one, do not cancel — the booking system replaces it.\n"
    "   - The OLD appointment was booked earlier in THIS call and is not in the list yet "
    "(new bookings take about a minute to show): say the new time is booked and the office "
    "will remove the old one, save_info(message_for_office) saying which one, and do not "
    "retry.\n"
    "   - NOT a success: keep the existing appointment, tell the caller plainly, cancel nothing.")

# Owner 2026-09-30: lookups say what a receptionist says; the typing carries the rest.
ACK = {
    "patient-search": "Let me pull that up.",
    "appointment-search": "Let me pull that up.",
    "get-slots": "Let me check what's open.",
    "book-appointment": "Booking that for you now.",
    "cancel-appointment": "Cancelling that now.",
}

CLINIC_SUMMARY = """
# Clinic facts (summary)
Sugarland: Test Clinic Sugar Land, 100 Placeholder Street, Sugar Land TX 00000 — Tuesday 9am-5pm, Wednesday 1pm-5pm, Thursday 9am-5pm. Katy: Test Clinic Katy, 200 Placeholder Avenue, Katy TX 00000 — Monday 9am-5pm, Wednesday 9am-12pm. Both clinics: phone 000 000 0000, lunch break 12pm-1pm, closed on Fridays. Doctor: Dr. Doe (John Doe), general practice. New patients accepted, virtual visits available, patients must be 18 or older. Refills and messages: 48 hour turnaround. No-shows may incur a fee — call ahead to cancel."""

# The public clinic number from the summary above; the message-taking fallback
# speaks it to an urgent caller. One call carries one number.
OFFICE_PHONE = "".join(re.search(r"phone (\d{3}) (\d{3}) (\d{4})", CLINIC_SUMMARY).groups())

# Item 6: real SIP transfer (REFER) is out of scope — the carrier rejects it (403)
# and the caller was hearing "please hold" then a dead line. A transfer request
# takes a message instead (the SIP path lives in git history before this cleanup).
_NO_CONNECT_RULE = (
    "\n# Transfers\n"
    "This line cannot connect, transfer or hand off a call. Never say you will "
    "connect, transfer, bring in, or put anyone on, and never ask the caller to "
    "hold. When a caller needs a person, "
    "call transfer_to_front_desk and do exactly what it returns — it takes a "
    "message and a callback number for the office. If transfer_to_front_desk is "
    "not among your tools, call transition_to_general first. Never answer a "
    "request for a person with \"I'll pass it along\" and a goodbye: take the "
    "callback number and the message before the call ends.")

_KB_OLD_GROUNDING = (
    'Answer factual clinic questions (hours, location, services, insurance) ONLY '
    'from "## Related Knowledge Base Contexts", and keep it SHORT.'
)
_KB_NEW_GROUNDING = (
    "Answer factual clinic questions (hours, location, policies) from the Clinic "
    "facts summary; for services, conditions treated, or insurance-plan questions "
    "call clinic_info FIRST and answer only from its result, and keep it SHORT."
)


def _load_kb() -> dict:
    text = open(os.path.join(_DIR, "kb.txt")).read()
    # sections are numbered "1. Physician Details" ... "5. Insurances Taken"
    parts = re.split(r"^\s*(\d)\.\s.*$", text, flags=re.M)
    sections = {}
    for i in range(1, len(parts) - 1, 2):
        sections[parts[i]] = parts[i + 1].strip()
    return {
        "physician": sections.get("1", ""),
        "locations_hours": sections.get("2", ""),
        "appointment_policies": sections.get("3", ""),
        "services": sections.get("4", ""),
        "insurance": sections.get("5", ""),
    }


KB = _load_kb()


# D (F-002): the Retell export carries 30 s read / 120 s write tool timeouts; a phone
# caller hears at most the 30 s filler exit before that. Reads: patient-search
# (backend tier-1 facade deadline is 12 s since N3) and get-slots (walk budget 12 s +
# slots) fit in 20 s; appointment-search 40 s — O30 (RM_GnouMDLc2CGS): its old backend
# call-facade allows the ps-facade 38 s and a cold search takes 29-38 s (exec 47003
# answered at 30.8 s, 0.8 s after the old 30 s cut the call off; warm 2.5-3.4 s);
# writes 25 s (book eCW node 1.1-4.4 s) — a timeout there is the existing
# OUTCOME UNKNOWN path, never a retry.
_TOOL_TIMEOUT_MS = {
    "patient-search": int(os.getenv("TOOL_TIMEOUT_READ_MS", "20000")),
    "get-slots": int(os.getenv("TOOL_TIMEOUT_READ_MS", "20000")),
    "appointment-search": 40000,
    "book-appointment": int(os.getenv("TOOL_TIMEOUT_WRITE_MS", "25000")),
    "cancel-appointment": int(os.getenv("TOOL_TIMEOUT_WRITE_MS", "25000")),
}


def _prepare_config():
    """One-time config surgery at load: same-turn save_info descriptions, KB
    grounding swap. config.json itself stays pristine."""
    # F (F-012) note: the tool DOES take its own values through the provenance gates
    # (_implicit_save), but telling the model so made it hunt for get-slots'
    # phoneNumber via save_info (2 refusals per L3 call, 2026-09-24) while it kept
    # calling save_info first anyway — the original wording stays.
    same_turn = (" IMPORTANT: call save_info and this tool in the SAME turn, "
                 "with save_info listed first.")
    degraded_note = (" If the result has degraded:'true' or results:'system_unavailable', "
                     "the scheduling system could not be reached — this is NOT the same as "
                     "no availability. Tell the caller you're having trouble reaching the "
                     "schedule, retry once, and offer the front desk if it persists.")

    message_var = {"name": "message_for_office", "type": "string",
                   "description": "The caller's message for the office in their own words, one "
                                  "line — when a transfer is unavailable or they leave a message."}

    def visit_tools(tools):
        for t in tools or []:
            if t.get("type") == "extract_dynamic_variable" and t.get("name") == "save_info" \
                    and not any(v.get("name") == "message_for_office" for v in t.get("variables") or []):
                t.setdefault("variables", []).append(dict(message_var))
            if t.get("type") == "custom":
                if t["name"] in _TOOL_TIMEOUT_MS:
                    t["timeout_ms"] = _TOOL_TIMEOUT_MS[t["name"]]
                if t["name"] in TOOL_REQUIRED_VARS:
                    t["description"] = (t.get("description") or "") + same_turn
                if t["name"] == "get-slots":
                    t["description"] = (t.get("description") or "") + degraded_note
                # "one moment" promises ~1s for a 3-9s call. Never claim a wait
                # shorter than the measured median — the caller checks, and the
                # broken promise costs more trust than the wait does.
                if t.get("execution_message_description") == "Let me check what's open, one moment.":
                    t["execution_message_description"] = ACK["get-slots"]
            if t.get("name") == "save_info":
                t["description"] = (t.get("description") or "").replace(
                    "Call BEFORE each backend tool",
                    "Call in the SAME turn as each backend tool, ordered first")
                for v in t.get("variables") or []:
                    if v.get("name") == "gender" and "INFER" in (v.get("description") or ""):
                        # I6: a guessed gender is a write to a chart (see _gate_and_save)
                        # G1: booking asks for it once when it is missing
                        v["description"] = ("Patient gender (male or female), ONLY if the caller "
                                            "states it — never guessed from the name. Booking asks "
                                            "for it once when it is missing; otherwise leave empty.")

    for s in CONFIG["states"]:
        visit_tools(s.get("tools"))
    visit_tools(CONFIG["general_tools"])
    visit_tools(CONFIG["name_collector"]["general_tools"])

    # WS-E (RM_MzqYaJRSdznr 2026-09-25): prompt prose whose rule code now enforces,
    # or that collided with a code lever. One exact replacement each on the
    # pristine JSON; a missing sentence is logged, never guessed.
    def _diet(text: str, old: str, new: str, where: str) -> str:
        if old not in text:
            logger.warning("WS-E: %s — sentence not found, prompt unchanged", where)
            return text
        return text.replace(old, new, 1)
    nc = CONFIG["name_collector"]
    # I1: the scripted "One moment" was read as an unkept promise; the specialist asks instead
    nc["general_prompt"] = _diet(
        nc["general_prompt"],
        "say \"One moment, I'll get that sorted for you.\" then save and return — the main flow handles it.",
        "ask for the name first if you do not have it yet (their question can wait one turn); "
        "once you have it, save and return — the main flow handles their question.",
        "name_collector R6")
    # owner 2026-09-30 (RM_GnouMDLc2CGS): "it's l-o-p-e-z" in answer to the readback was
    # saved with no echo — a receptionist repeats the letters they were just given
    nc["general_prompt"] = _diet(
        nc["general_prompt"],
        "(b) the caller REFUSES — do not push; save name_status refused and return (R6).",
        "(b) the caller REFUSES — do not push; save name_status refused and return (R6); "
        "(c) the caller ANSWERS a readback by spelling the name themselves (\"it's L, O, P, E, Z\"): "
        "say THEIR letters back — \"Got it, L, O, P, E, Z.\" — before you save; never save a "
        "spelled answer silently. If their letters differ from your readback, that is a "
        "correction: apply it per (a), read it back with \"correct?\" and wait for the yes.",
        "name_collector R3c")
    for t in CONFIG["general_tools"]:  # I3: the id is checked in code; the prose said how to copy it
        if t.get("name") == "save_info":
            for v in t.get("variables") or []:
                if v.get("name") == "appointment_id":
                    v["description"] = (
                        "The id of the EXISTING appointment the caller chose, from this call's "
                        "appointment-search result (never a slot_id, never the patientId; the "
                        "system checks the id against the list and the date the caller named). "
                        "For an appointment booked earlier this call, appointment-search must run "
                        "first to obtain its real id.")
    # I8: a NOT RUN result sent the model to the transfer. O30 (RM_GnouMDLc2CGS): the
    # caller was never told the records lookup had failed.
    for s in CONFIG["states"]:
        if s["name"] in ("cancel", "reschedule") and s.get("state_prompt"):  # APPT_FIRST_STATES is defined below
            s["state_prompt"] = _diet(
                s["state_prompt"],
                "apologize once and call transfer_to_front_desk. Never retry more than once, "
                "never guess an appointment_id.",
                "tell the caller plainly, once, that you can't reach the appointment records right "
                "now, then call "
                "transfer_to_front_desk. A result that starts with NOT RUN "
                "is not a failure: collect what it names and call the tool again. Never retry "
                "more than once, never guess an appointment_id.",
                f"{s['name']} BACKEND FAILURE RULE")
        if s["name"] == "cancel" and s.get("state_prompt"):
            # B2 (RM_egQgEbPpT6bP; owner 2026-09-30: one cancel per call)
            s["state_prompt"] += (
                "\n- SEVERAL AT ONCE: only ONE appointment can be cancelled per call. When the caller "
                "asks to cancel more than one (or \"all\"), say it up front, as your whole turn: "
                "\"I can cancel one today and leave a note for the office about the others — which "
                "one first?\" After that cancel, a request for another is noted for the office by "
                "the system, which says so itself — never promise a note yourself.")

    # G1 (bake-off 2026-09-29; RM_mRx2Uo5LZdCw "Gender is mandatory"): the prompt told
    # the model to guess gender from the first name, I6 drops every guess, and Book LK
    # rejects a booking without one. Policy (owner, 2026-09-29): never guess; booking
    # asks once when the caller has not said it (book-appointment now requires it).
    for s in CONFIG["states"]:
        p, n = s.get("state_prompt") or "", s["name"]
        if n == "identity":
            p = _diet(p, "GENDER: NEVER ask the caller about gender. Not \"Is the patient male or "
                         "female?\", not any rephrasing — asking is an ERROR. Infer it silently from "
                         "the first name and store it in save_info: Robert, John, Michael, David, "
                         "James -> male; Maria, Susan, Linda, Jennifer, Patricia -> female. Unisex or "
                         "unfamiliar name: still do NOT ask — store your single best guess and move on.",
                      "GENDER: never guess it from the name and do not ask it here; save it only if "
                      "the caller says it. Booking asks for it when it is needed.", "identity G1")
            for old in ("date_of_birth YYYY-MM-DD, gender, patient_type F/U)",
                        "date_of_birth YYYY-MM-DD, gender) and the transition",
                        "date_of_birth YYYY-MM-DD, gender) together with"):
                p = _diet(p, old, old.replace(", gender", ""), "identity G1 save_info")
        elif n == "booking":
            p = _diet(p, "Identity (name, DOB, gender, patient_type) was saved in identity — do NOT re-ask it.",
                      "Identity (name, DOB, patient_type) was saved in identity — do NOT re-ask it. "
                      "GENDER: the booking system requires it. If the caller has not said it, ask once, "
                      "just before you read back the chosen time: \"For the booking, is the patient male "
                      "or female?\" and save_info(gender) with their answer. Never guess it from the name.",
                      "booking G1")
        elif n == "reschedule":
            p = _diet(p, "any phone number, gender, visit type.",
                      "any phone number, visit type. If book-appointment says gender is missing, ask "
                      "once: \"For the booking, is the patient male or female?\"", "reschedule G1")
        elif n == "refill":
            p = _diet(p, "(patient type, gender)", "(patient type)", "refill G1")
        elif n == "message":
            p = _diet(p, " gender inferred SILENTLY from the patient's first name — never ask it,", "",
                      "message G1")
        # O30 (owner 2026-09-30; RM_GnouMDLc2CGS asked "when" three times after "what are
        # the next available slots"): a question back gets one clear choice, and the
        # search never reaches past MAX_BOOK_AHEAD_DAYS (the save gate enforces it)
        if n == "booking":
            p = _diet(p, "- Convert the timeframe into slot_search_from from today's date: as soon as "
                         "possible / no preference -> leave slot_search_from EMPTY; a few weeks -> ge plus "
                         "about three weeks; three months -> ge plus three months; six months -> ge plus six "
                         "months; a named month -> ge plus the first of that month.",
                      _TIMEFRAME_RULE + _HORIZON_RULE, "booking O30 timeframe")
        elif n == "reschedule":
            p = _diet(p, "2. Ask how soon they want the new appointment and convert it to slot_search_from "
                         "(ge plus YYYY-MM-DD) BEFORE searching.",
                      "2. Ask how soon they want the new appointment and convert it to slot_search_from "
                      "(ge plus YYYY-MM-DD) BEFORE searching. " + _TIMEFRAME_RULE.lstrip("- ")
                      + _SAME_WEEK_RULE, "reschedule O30 timeframe")
            p = _diet(p, "get-slots -> offer 2 or 3 slots in one line ->",
                      "get-slots -> the days are read for you, then the times of the day they pick ->",
                      "reschedule O30 days first")
            # P2.6b (owner Q3, 2026-09-30): a successful booking IS the confirmation.
            # The re-read below was a Retell-era guard against silent discards; the
            # LK workflow reports success only on Healow's "reserved", and eCW shows
            # a new booking ~25 s late — RM_dmXYHyGQ7R2d re-read, saw nothing, and
            # told the caller the new time "is not yet visible".
            p = _diet(p, _RESCHEDULE_REREAD, _RESCHEDULE_TRUST, "reschedule P2.6b trust the booking")
            p = _diet(p, "NEVER cancel before the new booking is VERIFIED PRESENT by appointment-search. ",
                      "NEVER cancel before book-appointment has returned success. ",
                      "reschedule P2.6b cancel order")
            p = _diet(p, " (Exception: the verification search in step 3 finding no NEW appointment is "
                         "handled by step 3 itself, not by this rule.)", "", "reschedule P2.6b exception")
        s["state_prompt"] = p
        for e in s.get("edges") or []:
            if "(name, DOB, gender)" in (e.get("description") or ""):
                e["description"] = e["description"].replace("(name, DOB, gender)", "(name, DOB)")
        for t in s.get("tools") or []:
            if t.get("name") == "patient-search":  # not every copy carries the sentence (verify's doesn't)
                t["description"] = (t.get("description") or "").replace(
                    "last name, DOB and gender are collected", "last name and DOB are collected")

    gp = CONFIG["general_prompt"]
    if _KB_OLD_GROUNDING in gp:
        gp = gp.replace(_KB_OLD_GROUNDING, _KB_NEW_GROUNDING)
    else:
        logger.warning("KB grounding paragraph not found verbatim; appending new rule")
        gp += "\n" + _KB_NEW_GROUNDING
    # the agent has told a caller "your appointment is confirmed" without ever
    # calling book-appointment; a caller who hangs up believing that is the
    # worst outcome this system can produce
    confirm_rule = (
        "\n# Never confirm what you have not booked\n"
        "NEVER tell the caller an appointment is booked, confirmed, scheduled or "
        "set unless book-appointment returned status success in THIS call. If it "
        "has not, say you are still working on it and keep going. Never read back "
        "an appointment time as confirmed from a slot list alone.\n"
        "# Never report a lookup you did not run\n"
        "The same rule covers every SEARCH. Do not say you looked something up, "
        "searched, checked, pulled up a record, or found nothing — and do not "
        "state that a chart, an appointment, or an opening does or does not exist "
        "— unless the matching tool RETURNED a result in this call. If you meant "
        "to look something up, call the tool; if the tool is not available to you "
        "here, transition to the state that has it. Announcing a result you never "
        "fetched is the worst thing you can do: the caller acts on it.\n"
        "# Hear through the transcript\n"
        "You are reading speech-to-text, not what the caller said. Clinic names "
        "come through mangled — \"Sugar Land Box\", \"Sugarland Books\", \"Sugar "
        "Lamb\", \"Cat E\", \"Katie\". Any answer containing \"sugar\" means "
        "Sugarland (913); any containing \"katy\", \"katie\" or \"cat\" means "
        "Katy (744). Act on the part you recognise instead of re-asking.\n"
        "NEVER repeat a question you just asked using the same or nearly the "
        "same words. A caller who hears the identical sentence twice concludes "
        "you are not listening. If their answer was unusable, either ask it a "
        "different way, or take your best reading and move on — and if you have "
        "already asked twice, move on.\n"
        # B1
        "# Everything you write is spoken aloud\n"
        "There is no private channel. Every word you produce goes through a "
        "text-to-speech engine into a caller's ear, in real time. Never narrate "
        "your own decision-making, never think out loud, and never name your "
        "internal machinery — tools, states, transitions, lookups, prompts. A "
        "caller once heard \"not something that needs the patient lookup tools, "
        "I should route to m...\". Decide silently; say only the next thing a "
        "receptionist would say.\n"
        # C4
        "# Keep it short\n"
        "Two sentences is the normal maximum for an ordinary reply, and one is "
        "usually better. This is a phone call, not a letter — long turns talk "
        "over people and make them wait. Give the answer, ask the one next "
        "question, stop. Never open a reply with \"Sure\" or \"Of course\" — that "
        "acknowledgement is already said for you.\n"
        # D2 (RM_egQgEbPpT6bP: follow-up vs new asked four times in four wordings)
        "# Visit type is asked once\n"
        "When CALL STATE shows visit_type_asked=yes, the follow-up-or-new question was already "
        "asked this call. Never ask it again in any wording (\"Is this a follow up visit?\", "
        "\"Are you a new patient?\", \"Have you seen Dr. Doe before?\"): keep patient_type as "
        "answered or inferred and move on."
    )
    CONFIG["general_prompt"] = gp + "\n" + CLINIC_SUMMARY + confirm_rule
    # G2 (RM_egQgEbPpT6bP): a bare "Goodbye." — the goodbye is the code's GOODBYE_LINE
    for holder in [CONFIG] + CONFIG["states"] + [CONFIG.get("name_collector") or {}] \
            + [t for s in [CONFIG] + CONFIG["states"] for t in s.get("general_tools") or s.get("tools") or []]:
        for k in ("general_prompt", "state_prompt", "description"):
            if isinstance(holder.get(k), str):
                holder[k] = holder[k].replace('say "Goodbye."', 'say "Thanks for calling. Goodbye."')  # = GOODBYE_LINE
    # P2.8 (RM_dmXYHyGQ7R2d): the "# Date" block opened every prompt, rendered to the
    # minute, so no two agents built a minute apart shared a cached prefix. It now
    # rides at the very END of each agent's instructions (StateAgent.__init__).
    # RM_9nYBt4sL2mE8: its "Restate dates with the year" is why the caller heard
    # "October twelfth, twenty twenty six" — a receptionist never says this year.
    m = re.match(r"# Date\n.*?\n\n", CONFIG["general_prompt"], re.S)
    if m:
        global DATE_BLOCK
        DATE_BLOCK = m.group(0).replace(
            "Restate dates with the year.",
            "Say dates as day and month; never say the year when it is this year.").strip()
        CONFIG["general_prompt"] = CONFIG["general_prompt"][m.end():]
    else:
        logger.warning("P2.8: date block not found at the top of the general prompt")
    # Item 6: the model promised "I'll connect you with the front desk"
    # before a transfer the line cannot make (corrected-dob-recheck 2026-09-21)
    CONFIG["general_prompt"] = re.sub(
        r"- TRANSFER FAILURE:[^\n]*\n",
        "- TRANSFER UNAVAILABLE: transfer_to_front_desk takes a message and a callback "
        "number instead of connecting anyone; follow exactly what it returns.\n",
        CONFIG["general_prompt"]) + _NO_CONNECT_RULE
    for s in CONFIG["states"]:
        s["state_prompt"] = (s.get("state_prompt") or "") \
            .replace("you will bring in the front desk to find it",
                     "you will pass this to the front desk to find it") \
            .replace("offer to connect the front desk", "offer to take a message for the front desk")

    # U4 (intent-first greeting) is REVERTED. Naming the three intents in the
    # opener made the greeting itself an intake question, and the model carried
    # on interviewing the caller inside `triage` — a state that owns no tools
    # and whose prompt forbids collecting anything. The 2026-08-26 console call
    # never left triage for 2.5 minutes. begin_message now comes from
    # config.json unchanged.

    # Triage exit — the same failure, guarded from the other side. triage
    # already has a mechanical rule for the name-specialist return; this is its
    # sibling for the ordinary case.
    triage = next((s for s in CONFIG["states"] if s["name"] == "triage"), None)
    if triage is not None:
        triage["state_prompt"] = (triage.get("state_prompt") or "") + (
            "\nINTENT KNOWN (mechanical): the moment you can tell the caller "
            "wants an appointment (book, reschedule, cancel) or a refill, your "
            "NEXT action is that transition ALONE, with NO words. Asking their "
            "name, date of birth, clinic, phone number, or anything else here is "
            "an ERROR — this state has none of the intake or scheduling tools, so "
            "every answer you collect is thrown away and every tool you reach for "
            "fails. Transition first; the next state asks the questions it can "
            "actually act on.")
    else:
        logger.warning("triage state not found; intent-exit rule not applied")

    # U5 — one eCW read per caller on the cancel/reschedule path. patient-search
    # and appointment-search both look the patient up by name + DOB, so running
    # both is the same identity check twice, 8-10s apart, against an upstream
    # that degrades under concurrency (§7).
    verify = next((s for s in CONFIG["states"] if s["name"] == "verify"), None)
    if verify is not None:
        verify["state_prompt"] = (verify.get("state_prompt") or "") + (
            "\n\n# One lookup, not two\n"
            "If the caller wants to CANCEL or RESCHEDULE, call "
            "transition_to_cancel or transition_to_reschedule straight away — do "
            "NOT call patient-search first. appointment-search in that state "
            "looks the patient up by the same name and date of birth, so calling "
            "patient-search here just makes the caller wait through the same "
            "check twice. Only use patient-search here when the caller is "
            "booking a NEW appointment or you have no appointment-related intent.")
        # B6 — the repair pass took three turns (first name, last name, then DOB
        # spelled separately) when the prompt asks for one. A verbatim example
        # lands where a rule did not.
        verify["state_prompt"] += (
            "\n\n# The repair pass is ONE turn, not three\n"
            "When a lookup finds nothing, do not walk the caller through their "
            "name and date of birth field by field over several turns. Ask once, "
            "for everything, in a single sentence. Say exactly this shape:\n"
            "  \"I couldn't find you under Maria Lopez, born January first "
            "nineteen twenty. Could you spell your last name for me, and confirm "
            "your date of birth?\"\n"
            "One question, one turn. Then act on the answer.")
    else:
        logger.warning("verify state not found; U5 single-read rule not applied")

    # B4 — an empty schedule was reported as a dead end on 3 of 7 models. "No
    # openings" is never the end of the call: there is a second clinic, and there
    # is next week.
    booking = next((s for s in CONFIG["states"] if s["name"] == "booking"), None)
    if booking is not None:
        booking["state_prompt"] = (booking.get("state_prompt") or "") + (
            "\n\n# An empty schedule is not a dead end\n"
            "If get-slots returns no openings, NEVER stop at \"there is nothing "
            "available\". Always offer the caller a next step in the same breath, "
            "and name it concretely: the OTHER clinic (Sugarland and Katy run on "
            "different days), or a later date. For example: \"I don't see "
            "anything at Sugar Land this week — would Katy work, or shall I look "
            "at next week?\" Only offer the front desk after the caller has "
            "turned down both."
            # Item 4 (F13): the first readout is rendered in code; what the
            # model still owns is any LATER mention of a day.
            "\n\n# Slot readout\n"
            "When get-slots returns openings, the first readout is spoken for you: up "
            "to three DAYS, no times. When the caller picks a day, that day's times "
            "are usually read for you too. When you have to say them yourself, list "
            "EVERY time that day has in the result, in order, never a subset, never a "
            "time that is not in the result, and always say the month with the day. "
            "Never read every time on every day. Days beyond the first three are offered "
            "only after the caller declines all three — again the days first. If "
            "a new search returns the same openings the caller already heard, do not "
            "read them again and do not search a third time — answer from that list. "
            "After the caller picks, confirm it back as day and time and save the "
            "matching slot_id."
            # Item 5 (F1/F8): the write now says WHY it failed. O30 (RM_GnouMDLc2CGS): the
            # model turned "Payment Details is mandatory" into "add payment details, then call us"
            "\n\n# When book-appointment fails\n"
            "The result carries bookOutcome and bookReason. slot_unavailable: that "
            "time was just taken — say so, offer another time from the CURRENT list, "
            "and book that one (one more attempt is allowed). Anything else "
            "(rejected, auth, transient, unknown): do NOT try again; tell the caller "
            "plainly that the booking did not go through, take a message with a "
            "callback number for the office, and never say it is booked. bookReason "
            "is for the office, never an instruction to the caller: do not ask them to "
            "add payment details, insurance or anything else the system named — say it could not be "
            "completed on our side and the office will call them to finish it.")
    else:
        logger.warning("booking state not found; B4 empty-schedule rule not applied")


_prepare_config()

# A tool below this wall time cannot have left the caller in audible silence,
# so it is not a candidate for the coverage (CCR) verdict.
COVER_MIN_WALL_S = 0.5


@dataclass
class CallMetrics:
    """Silence-first voice metrics (the reference scale plan §1).

    Tool wall-clock is an input, not a goal — what a caller actually feels is
    how long nobody was saying anything. Three numbers, all per call:

      MSG  longest stretch with neither party speaking   target <= 5s p95
      TTFA caller's turn ends -> agent's first audio     target <= 800ms p95
      CCR  share of a tool's wall time covered by speech target >= 85%

    Fed from AgentSession's agent_state_changed / user_state_changed events.
    In memory only; summarised at shutdown. No PHI.
    """
    agent_speaking: bool = False
    user_speaking: bool = False
    silence_since: float | None = None
    silences: list = field(default_factory=list)   # (start, end) both quiet
    max_silent_gap: float = 0.0
    ttfa: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    # L3: per-utterance TTS first-byte latencies (text ready -> first frame)
    tts_first_byte: list = field(default_factory=list)
    # A (F-006): per-turn framework metrics — e2e/ttft/ttfb from ChatMessage.metrics
    # (see _record_turn) and end-of-utterance delays from EOUMetrics
    turns: list = field(default_factory=list)
    eou: list = field(default_factory=list)
    stt_delay: list = field(default_factory=list)  # I16: per-turn transcription delay
    _turn_ended: float | None = None
    # RM_3p8J9uiBN55T: the caller's opening sentence produced VAD speech at
    # 361.2s and a 23.2s user_turn span, but NO transcript ever arrived — so the
    # agent asked the generic intent question and the caller had to repeat
    # themselves ("I just told you I wanted to book an appointment"). n=1 and
    # unreproducible offline, so count it instead of guessing at a fix: every
    # speech episode that ends with no final transcript is one silent drop.
    speech_episodes: int = 0
    stt_misses: int = 0
    _spoke_since_transcript: bool = False
    # I17 (RM_MzqYaJRSdznr 2026-09-25): 28 user_speaking spans vs 19 turns —
    # 0.19-0.5 s clicks and breaths (silero min_speech 0.05 s) opened episodes
    # that counted as dropped utterances, restarted the TTFA clock and reset
    # the watchdog. An episode is a turn at 0.3 s, a countable drop at 0.5 s.
    _episode_start: float | None = None
    _episode_dur: float = 0.0

    def _settle(self, now: float) -> None:
        quiet = not (self.agent_speaking or self.user_speaking)
        if quiet and self.silence_since is None:
            self.silence_since = now
        elif not quiet and self.silence_since is not None:
            self.silences.append((self.silence_since, now))
            self.max_silent_gap = max(self.max_silent_gap, now - self.silence_since)
            self.silence_since = None

    def set_agent(self, speaking: bool, now: float) -> None:
        if speaking and not self.agent_speaking and self._turn_ended is not None:
            self.ttfa.append(now - self._turn_ended)
            self._turn_ended = None
        self.agent_speaking = speaking
        self._settle(now)

    def set_user(self, speaking: bool, now: float) -> None:
        if speaking and not self.user_speaking:
            self._episode_start = now
        if self.user_speaking and not speaking:
            self._episode_dur = now - (self._episode_start if self._episode_start is not None else now)
            # I17 tried a 0.3 s floor here; L2 voice_silent_caller (2026-09-26)
            # measured a real "Okay." under it — W2 skipped and the caller waited.
            # Only the DROP counter keeps a floor; every episode end starts the clock.
            self._turn_ended = now  # caller just stopped; TTFA clock starts
        self.user_speaking = speaking
        self._settle(now)

    def speech_started(self) -> bool:
        """Count a caller speech episode. Returns True when the PREVIOUS episode
        never produced a transcript — the caller had to repeat themselves.

        Checked on the NEXT episode rather than when speech stops, because the
        final transcript legitimately lands after the caller goes quiet. A
        caller who hangs up mid-word is therefore never counted, which is the
        right bias: this counts drops the caller had to work around.
        """
        dropped = self._spoke_since_transcript and self._episode_dur >= 0.5  # I17
        if dropped:
            self.stt_misses += 1
        self.speech_episodes += 1
        self._spoke_since_transcript = True
        return dropped

    def transcript_arrived(self, now: float | None = None) -> None:
        """A final transcript landed. Besides settling the STT-drop counter,
        it is evidence the caller spoke — and on a phone line that evidence
        can arrive WITHOUT any VAD event: RM_J3ofkeoY8vYG's "Yep." / "Yes." /
        "Yeah." each have a user_turn span (STT endpointing) and no
        user_speaking span, so set_user() never ran, _turn_ended stayed None,
        caller_waiting() said False, W2 skipped entry generation on two
        consecutive state changes and the watchdog nudged 7 s and 14 s later
        (max gap 15.5 s). Treat the transcript as the end of the caller's
        turn when VAD did not: start the TTFA clock and restart the silence
        clock from here. The VAD path is untouched (a turn VAD did see has
        _turn_ended already set)."""
        self._spoke_since_transcript = False
        if now is None or self.agent_speaking or self._turn_ended is not None:
            return
        self._turn_ended = now
        if self.silence_since is not None:
            self.silences.append((self.silence_since, now))
            self.max_silent_gap = max(self.max_silent_gap, now - self.silence_since)
            self.silence_since = now

    def caller_waiting(self) -> bool:
        """The caller finished a turn and the agent has not spoken since.

        Same fact the TTFA clock already tracks: set_user(False) starts it,
        set_agent(True) clears it. W2 asks exactly this question on state entry,
        and this answer comes from real session events rather than from a
        chat_ctx snapshot that does not carry the turn's tool items.
        """
        return self._turn_ended is not None

    def tool_done(self, name: str, t0: float, t1: float, **extra) -> None:
        """Coverage = how much of the tool's wall time the caller heard *something*.
        `extra` (e.g. the -lk get-slots `timings`) rides along for the cost row."""
        spans = list(self.silences)
        if self.silence_since is not None:
            spans.append((self.silence_since, t1))
        quiet = sum(max(0.0, min(e, t1) - max(s, t0)) for s, e in spans)
        wall = t1 - t0
        self.tools.append({
            "tool": name, "wall_s": round(wall, 2), "silent_s": round(quiet, 2),
            "ccr": round(1 - quiet / wall, 3) if wall > 0 else 1.0,
            **extra,
        })

    def summary(self) -> dict:
        t = sorted(self.ttfa)
        # A tool that returned instantly (prefetch-served) has wall ~= quiet ~= 0,
        # so `1 - quiet/wall` collapses to 0 and it wins "worst" every time: four
        # of five observed calls reported worst_cover=patient-search wall_s=0.0
        # ccr=0.0 while the actually-uncovered tool sat at 0.26. Coverage is only
        # a question for a tool the caller could hear silence during.
        rated = [x for x in self.tools if x["wall_s"] >= COVER_MIN_WALL_S]
        worst = min(rated, key=lambda x: x["ccr"], default=None)
        # L3: TTS first-byte was "not measured" through every latency review —
        # first text chunk handed to TTS -> first audio frame back, per
        # utterance. A reconnect (W4) lands here as an outlier.
        fb = sorted(self.tts_first_byte)
        e2e = sorted(t["e2e"] for t in self.turns if "e2e" in t)
        return {
            "max_silent_gap_s": round(self.max_silent_gap, 2),
            "ttfa_p95_s": round(t[int(len(t) * 0.95) - 1 if len(t) > 1 else 0], 3) if t else None,
            "ttfa_n": len(t),
            "tts_fb": {"n": len(fb), "p50": fb[len(fb) // 2],
                       "p95": fb[int(len(fb) * 0.95) - 1 if len(fb) > 1 else 0],
                       "max": fb[-1]} if fb else None,
            "worst_cover": worst,
            "stt": {"episodes": self.speech_episodes, "drops": self.stt_misses},
            "tools": self.tools,
            # A (F-006): caller stopped -> reply audio started, framework-measured per LLM reply
            "e2e": {"n": len(e2e), "p50": e2e[len(e2e) // 2],
                    "p95": e2e[int(len(e2e) * 0.95) - 1 if len(e2e) > 1 else 0]} if e2e else None,
            "turns": self.turns,
        }


@dataclass
class CallState:
    vars: dict = field(default_factory=dict)
    call_id: str = field(default_factory=lambda: f"lk_{uuid.uuid4().hex[:24]}")
    from_number: str = ""
    to_number: str = ""
    disconnection_reason: str = "agent_hangup"
    llm_usage: list = field(default_factory=list)
    # in-flight/among-completed patient lookups, keyed by identity. In memory
    # only — dies with the call, nothing persisted.
    lookups: dict = field(default_factory=dict)
    # slotId -> human datetime from the last get-slots, so the booking request
    # can carry the exact time the caller chose.
    slot_times: dict = field(default_factory=dict)
    # G (F-007): the BackgroundAudioPlayer started in entrypoint (None off-room)
    bg: object = None
    # A (F-006): the -lk get-slots `timings` object of the LAST get-slots response
    # (walkMs/slotMs/memoHits); attached to that tool's metrics entry.
    # ponytail: not reset per call, so a refused get-slots may carry the previous timings
    slot_timings: dict | None = None
    metrics: CallMetrics = field(default_factory=CallMetrics)
    # filler/watchdog bookkeeping: lines already spoken (never repeat one — a
    # repeated line is the strongest "it's stuck" signal a caller gets), how
    # many tools are running, and how often the watchdog has had to intervene.
    said: set = field(default_factory=set)
    # I12 (RM_MzqYaJRSdznr 2026-09-25): speech code queued around the running
    # tool (ack, ladder rungs); whatever has not started playing when the
    # result lands is interrupted — "Still loading." played AFTER the list
    tool_speech: list = field(default_factory=list)
    tools_in_flight: int = 0
    nudges: int = 0
    last_nudge: float = 0.0
    # set the moment end_call / transfer fires, so the watchdog stops nudging a
    # call that is already over (it fired twice after "Goodbye" on 2026-08-27)
    ending: bool = False
    hangup_task: object = None
    # repeat-caller memory: the website lookup started at call start (post_call.recent_calls);
    # read only through _prior_calls, which gates it on the caller's own name + DOB
    prior_task: object = None
    prior_logged: bool = False
    user_spoke_at: float = 0.0  # G1: monotonic time the caller last started speaking
    user_text_at: float = 0.0   # G1: monotonic time of the caller's last final transcript
    # S2: how many times each tool has been ATTEMPTED this call, capped below.
    tool_calls: dict = field(default_factory=dict)
    # S1: write tools that have already RETURNED this call, name -> result JSON.
    # A failed write has an UNKNOWN outcome — the request may have landed at eCW
    # even though the response did not come back — so a retry risks a duplicate
    # appointment in the medical record. Measured 2026-08-31: gpt-4.1-nano called
    # book-appointment EIGHT times in one call. Never retry a write.
    writes: dict = field(default_factory=dict)
    # B4: how many empty get-slots results have already been answered with the
    # deterministic alternate offer this call — the 2nd+ drops the other-clinic
    # clause (it was just found empty too) and offers only a later date.
    empty_slot_offers: int = 0
    # W1: how many times the booking no-get-slots force has fired this call.
    # Capped at 2 — call5 measured 10 consecutive forces (18s, 8 wasted requests,
    # a duplicate upstream get-slots) because the old guard looped unbounded
    # against a 12s in-flight call it could not see.
    b4_forces: int = 0
    # W6: the one in-flight/just-completed get-slots prefetch, (key, task, t0).
    # Single slot, short TTL — this overlaps a dispatch with the current turn,
    # it is NOT a cache (S2's stale-slot rule stands).
    slots_prefetch: tuple | None = None
    # K6: how many refusal/question-loop dead-end forces have fired this call
    # (combined cap 2 — stop, don't loop).
    dead_end_forces: int = 0
    # Item 3: open questions the watchdog has already repeated (text -> count)
    reasks: dict = field(default_factory=dict)
    # Item 4: the deterministic offer spoken for these get-slots call_ids, and
    # the day -> [(spoken time, slotId)] map it was built from
    offered_calls: set = field(default_factory=set)
    offer_days: dict = field(default_factory=dict)
    offer_ids: frozenset = frozenset()  # the slot ids of the LAST readout
    offer_keys: list = field(default_factory=list)  # O30: the days the last readout named
    offer_line: str = ""  # O30: the last code-spoken offer, days or one day's times
    slot_searches: dict = field(default_factory=dict)  # search key -> this call's result
    writes_inflight: set = field(default_factory=set)  # P2.1c: write tools mid-request
    rebooked_in_reschedule: bool = False               # P2.6b: the new time is booked; cancel next
    booked_this_call: str = ""                         # A3: the slot text this call booked
    picked_slot: tuple = ()                            # E1: (spoken, slot_id, day key) awaiting gender
    alt_prefetched: bool = False                       # A5: the other clinic's search, once
    clarified: set = field(default_factory=set)        # P2.3: question kinds already clarified once
    last_backchannel: float = 0.0                      # P2.9
    endpointing: dict = field(default_factory=dict)    # P2.4: the options last applied
    last_ack_at: float = 0.0                           # P2.2: when a code line last covered a lookup
    think_task: object = None                          # P2.5: the pending "still thinking" typing
    think_hold: object = None
    empty_clinics: set = field(default_factory=set)    # clinics that came back empty
    offer_day_key: tuple | None = None                 # P2.2: the day whose times were just read
    # Item 5: booking writes that actually went out, and the slot ids they tried
    book_attempts: int = 0
    book_slots_tried: set = field(default_factory=set)
    # E3 (F-003): a completed lookup handed to the next state at the transition,
    # injected into its context by on_enter once its tools are attached
    pending_pair: tuple | None = None
    # Active STT-drop & noise recovery bookkeeping
    consecutive_stt_drops: int = 0
    last_drop_recovery_at: float = 0.0
    drop_recovery_task: object = None
    last_real_activity_at: float = 0.0
    # Item 6: the transfer fallback line has been spoken; end_call refusals used
    transfer_fallback: bool = False
    last_readback: str = ""  # the callback number code last read back (no repeat on a re-save)
    # user messages on record when the fallback line was spoken: a message saved
    # before the caller has spoken again is the model's invention
    fallback_user_msgs: int = -1
    fallback_hops_refused: int = 0  # T1: transitions refused while the relay's message is unsaved
    # what the model has SAID so far in the current llm_node turn — the tool
    # handlers read it, because the assistant message reaches the history only
    # after playout (too late for a tool fired in the same output)
    turn_text: str = ""
    turn_user_key: str = ""  # id of the newest user message turn_text belongs to
    # I10 (RM_MzqYaJRSdznr 2026-09-25): states entered in the current caller turn.
    # reschedule -> booking -> reschedule -> booking in 3 s, each an uncached
    # prompt; a second hop to the same state within one turn is refused.
    turn_dests: list = field(default_factory=list)
    end_call_refusals: int = 0
    # Item 3: lookup keys whose result the MODEL has actually received. A
    # completed prefetch the model never read is how tm2 transferred an
    # existing patient right after the caller corrected their DOB.
    lookups_served: set = field(default_factory=set)
    # W6: prefetch dispatches this call. Capped at 1 — measured 2026-09-01: a
    # caller refining day=ANY -> specific date made every save a new key and a
    # new upstream dispatch (get-slots x3, over the scenario cap of 2). Only
    # the FIRST search is the one the live stall sat on; refinements go through
    # the model's own call exactly as before.
    slots_prefetches: int = 0


def render(template: str, vars: dict) -> str:
    """Static render: stable vars + date builtins baked in; every mutable
    {{var}} becomes `var [see CALL STATE]` so the result never changes
    mid-call. Unknown builtins render as ''."""
    def sub(m):
        k = m.group(1)
        if k in STABLE_VARS and vars.get(k) is not None:
            return str(vars[k])
        tz = TZ
        for prefix in ("current_time_", "current_calendar_"):
            if k.startswith(prefix):
                try:
                    tz = ZoneInfo(k[len(prefix):])
                except Exception:
                    pass
                k = prefix.rstrip("_")
                break
        now = datetime.now(tz)
        if k in ("current_time", "time"):
            return now.strftime("%A, %B %d, %Y at %I:%M %p")
        if k == "current_calendar":
            days = [(now + timedelta(days=i)).strftime("%A, %B %d, %Y") for i in range(15)]
            return "Today is " + days[0] + ". Upcoming days: " + "; ".join(days[1:])
        if k == "date":
            return now.strftime("%A, %B %d, %Y")
        return f"{m.group(1)} [see CALL STATE]"
    return re.sub(r"\{\{([^}]+)\}\}", sub, template or "")


def render_runtime(template: str, vars: dict) -> str:
    """Full render with live values — used for tool query params only."""
    def sub(m):
        v = vars.get(m.group(1))
        return "" if v is None else str(v)
    return re.sub(r"\{\{([^}]+)\}\}", sub, template or "")


def _slot_bookable(text: str, horizon_days: int | None, now: datetime | None = None) -> bool:
    """O30 (owner 2026-09-30): a slot starts at least SLOT_MIN_LEAD_MIN from now and,
    with a horizon, within that many days. The dates carry no year: the current one,
    or next year for a month already a month behind. Unparseable -> kept."""
    p = _parse_slot_date(text)
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([ap])", p[3], re.I) if p else None
    if m is None:
        return True
    now = now or datetime.now(TZ)
    try:
        month = datetime.strptime(p[1][:3], "%b").month
        y = re.search(r"\b(20\d\d)\b", str(text))
        year = int(y.group(1)) if y else now.year
        day = date(year, month, p[2])
        if not y and day < now.date() - timedelta(days=31):
            day = date(year + 1, month, p[2])
    except ValueError:
        return True
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    at = datetime(day.year, day.month, day.day, hour, int(m.group(2)), tzinfo=TZ)
    if at < now + timedelta(minutes=SLOT_MIN_LEAD_MIN):
        return False
    return horizon_days is None or day <= now.date() + timedelta(days=horizon_days)


def _compress_slots(text: str, state: "CallState | None" = None,
                    horizon_days: int | None = MAX_BOOK_AHEAD_DAYS) -> str:
    """get-slots responses duplicate every slot in slots[] AND slotIdN/dateN —
    drop the array before it enters LLM history (vars keep the full mapping).
    The slotId -> date pairs are kept on the call state so a later booking can
    send the exact time it is claiming. Item 4: the map is REPLACED on every
    new result — only the most recent search is alive (Healow slot ids are
    per-query handles; 21 cross-call mismatches measured 2026-09-21) — and it
    is filled from slotIdN/dateN too, so a result without the array (stubs,
    other backends) still feeds the freshness gate."""
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            return text
        pairs = {}
        for s in data.get("slots") or []:
            if isinstance(s, dict) and s.get("slotId") and s.get("date"):
                pairs[s["slotId"]] = s["date"]
        numbered = [(data[f"slotId{i}"], data[f"date{i}"]) for i in range(1, 11)
                    if data.get(f"slotId{i}") and data.get(f"date{i}")]
        pairs.update(numbered)
        # O30: nothing sooner than SLOT_MIN_LEAD_MIN from now, nothing past the horizon
        keep = {sid for sid, d in pairs.items() if _slot_bookable(d, horizon_days)}
        if len(keep) < len(pairs):
            logger.info("O30: dropped %d slot(s) inside the lead time or past the horizon",
                        len(pairs) - len(keep))
            pairs = {k: v for k, v in pairs.items() if k in keep}
            numbered = [(sid, d) for sid, d in numbered if sid in keep]
            for i in range(1, 11):
                data[f"slotId{i}"], data[f"date{i}"] = numbered[i - 1] if i <= len(numbered) else ("", "")
            data["totalSlots"] = len(numbered)
            if not numbered and data.get("results") == "success":
                data["results"] = "no_slots_found"
            if "slots" in data:
                data["slots"] = [s for s in data["slots"] if isinstance(s, dict) and s.get("slotId") in keep]
            text = json.dumps(data)
        if state is not None and (pairs or data.get("results") == "success"):
            state.slot_times = pairs
        if "slots" in data:
            data.pop("slots")
            t = data.pop("timings", None)  # -lk observability field; not for the LLM
            if state is not None and t:
                state.slot_timings = t
            return json.dumps(data)
    except (json.JSONDecodeError, TypeError):
        pass
    return text


# ---------------------------------------------------------------------------
# Item 4 (CALL_AUDIT F13): the slot readout is rendered in code. In
# RM_J3ofkeoY8vYG the model read 3 of 10 slots, then a different 3 when the
# caller picked a day, then a third subset after the failed booking — heard as
# "it invented a slot". Nothing proved a spoken time existed in the result.
# Owner's choice: day and ALL its times together, first three days, one
# utterance; held-back days get one tail clause.
_HOUR_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
               7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}
_ORDINAL_WORDS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth",
                  7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth", 11: "eleventh",
                  12: "twelfth", 13: "thirteenth", 14: "fourteenth", 15: "fifteenth",
                  16: "sixteenth", 17: "seventeenth", 18: "eighteenth", 19: "nineteenth",
                  20: "twentieth", 21: "twenty-first", 22: "twenty-second", 23: "twenty-third",
                  24: "twenty-fourth", 25: "twenty-fifth", 26: "twenty-sixth",
                  27: "twenty-seventh", 28: "twenty-eighth", 29: "twenty-ninth",
                  30: "thirtieth", 31: "thirty-first"}
_SLOT_DATE_RE = re.compile(r"\s*(\w+),?\s+(\w+)\s+(\d{1,2})(?:st|nd|rd|th)?,?(?:\s+\d{4})?\s+at\s+(.+?)\s*$", re.I)


def _spoken_time(t: str) -> str:
    """'9:30am' -> 'nine thirty', '10:00am' -> 'ten', '12:00pm' -> 'noon',
    '9:05am' -> 'nine oh five'. Anything unparseable is spoken as-is."""
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([ap])\.?\s*m\.?\s*$", str(t), re.I)
    if not m:
        return str(t).strip()
    h, mm, ap = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    if h == 12 and mm == 0:
        return "noon" if ap == "p" else "midnight"
    hour = _HOUR_WORDS.get(h, str(h))
    if mm == 0:
        return hour
    if mm < 10:
        return f"{hour} oh {_DIGIT_WORDS_SPOKEN[str(mm)]}"
    if mm in _TENS:
        return f"{hour} {_TENS[mm]}"
    return f"{hour} {_TENS[mm - mm % 10]}-{_DIGIT_WORDS_SPOKEN[str(mm % 10)]}"


def _parse_slot_date(text: str):
    """'Tuesday, December 1st at 9:30am' -> ('Tuesday', 'December', 1, '9:30am')."""
    m = _SLOT_DATE_RE.match(str(text))
    return (m.group(1), m.group(2), int(m.group(3)), m.group(4)) if m else None


def _spoken_day(key) -> str:
    """Always with the month (O30: "Tuesday the twenty-seventh" after September
    sounded like a date already gone)."""
    wd, mon, day = key
    return f"{wd}, {mon} {_ORDINAL_WORDS.get(day, str(day))}"


def _or_list(items: list, sep: str = ", ") -> str:
    return items[0] if len(items) == 1 else sep.join(items[:-1]) + f"{sep}or " + items[-1]


def _latest_slots_output(rest):
    """The get-slots function_call_output in the trailing tool batch, if any."""
    rest = _strip_code_spoken_tail(rest)
    calls = {getattr(i, "call_id", None): i for i in rest if getattr(i, "type", "") == "function_call"}
    for i in reversed(rest):
        t = getattr(i, "type", "")
        if t == "message":
            return None
        if t == "function_call_output" and not getattr(i, "is_error", False):
            if str(getattr(i, "output", "") or "").startswith(_TOOL_PENDING_OUTPUT):
                continue  # the framework's placeholder while the tool still runs (L3 2026-09-22)
            fc = calls.get(i.call_id)
            if fc is not None and fc.name == "get-slots":
                return i
    return None


_TOOL_PENDING_OUTPUT = "The tool call is still in progress"


def _slots_offer(rest, state) -> str | None:
    """The utterance to speak instead of an LLM turn when a NON-EMPTY
    get-slots result just landed; None otherwise (empty results are B4's)."""
    out = _latest_slots_output(rest)
    if out is None:
        # diagnostic (deployed build 2026-09-22: the model read its own subset
        # with no F13 line and no visible reason): where did the result go?
        if any(getattr(i, "type", "") == "function_call" and getattr(i, "name", "") == "get-slots"
               for i in rest[-8:]):
            logger.info("F13: no readout — get-slots result not trailing; tail=%s",
                        [f"{getattr(i, 'type', '?')}:{getattr(i, 'role', None) or getattr(i, 'name', '')}"
                         f":{str(getattr(i, 'text_content', '') or getattr(i, 'output', ''))[:25]!r}"
                         for i in rest[-6:]])
        return None
    if out.call_id in state.offered_calls:
        return None
    try:
        data = json.loads(out.output)
    except (json.JSONDecodeError, TypeError):
        logger.info("F13: no readout — result is not JSON: %r", str(out.output)[:80])
        return None
    if not isinstance(data, dict) or data.get("degraded") in (True, "true") \
            or data.get("results") != "success":
        logger.info("F13: no readout — results=%r degraded=%r", data.get("results") if isinstance(data, dict) else None,
                    data.get("degraded") if isinstance(data, dict) else None)
        return None
    days: dict = {}
    for i in range(1, 11):
        sid, dt = data.get(f"slotId{i}"), data.get(f"date{i}")
        p = _parse_slot_date(dt) if sid and dt else None
        if p:
            days.setdefault(p[:3], []).append((_spoken_time(p[3]), sid))
    if not days:
        logger.info("F13: no readout — no parseable dates (date1=%r)", data.get("date1"))
        return None
    ids = frozenset(sid for v in days.values() for _, sid in v)
    if ids == state.offer_ids:
        logger.info("F13: no readout — same list as the last readout")
        # the same list again (a refine search returned what the caller just
        # heard — slot-stale / SAFETY-clinic-silence 2026-09-21 read it twice):
        # the model answers their actual question instead of re-reading it
        state.offered_calls.add(out.call_id)
        return None
    state.offer_ids = ids
    state.offer_days = days
    state.offer_keys = list(days)[:3]
    state.offered_calls.add(out.call_id)
    if len(days) == 1:  # one day: its times straight away
        state.offer_line = _day_times_line(state.offer_keys[0], days, state)
        return state.offer_line
    # O30 (owner 2026-09-30): DAYS first — up to three, each with its month — then
    # the times of the day the caller picks (_day_times_offer). Was every time on
    # every day in one breath, and a held-back tail without months.
    names = [_spoken_day(k) for k in state.offer_keys]
    body = names[0] + " and " + names[1] if len(names) == 2 else "; ".join(names[:-1]) + "; and " + names[-1]
    state.offer_line = f"I have openings on {body}. Which day works best for you?"
    return state.offer_line



# ---------------------------------------------------------------------------
# P2.2 (owner-approved plan 2026-09-30): turns code can say itself — no LLM request
# (~0.85-1.2 s TTFT each). Each is gated to one narrow shape; anything else is the model's.
_ANYTHING_ELSE_RE = re.compile(r"anything else|help (you )?with anything|something else|else i can", re.I)
GOODBYE_LINE = "Thanks for calling. Goodbye."


def _latest_tool_output(rest, tool: str):
    """The newest output of `tool` in the trailing tool batch (no message after it)."""
    rest = _strip_code_spoken_tail(rest)
    calls = {getattr(i, "call_id", None): i for i in rest if getattr(i, "type", "") == "function_call"}
    for i in reversed(rest):
        t = getattr(i, "type", "")
        if t == "message":
            return None
        if t == "function_call_output" and not getattr(i, "is_error", False):
            fc = calls.get(i.call_id)
            if fc is not None and fc.name == tool:
                return i
    return None


def _phone_readback(state_name: str, rest, state) -> str | None:
    """verify/refill: a fresh chart found -> read the last four on file back, from code.
    C4 (_chart_readback_ok) then finds these words in the assistant's own history."""
    if state_name not in ("verify", "refill") or state.vars.get("chart_confirmed") == "yes":
        return None
    out = _latest_tool_output(rest, "patient-search")
    last4 = "".join(c for c in str(state.vars.get("phoneNumberLastFour") or "") if c.isdigit())[-4:]
    if out is None or len(last4) < 4 or "success" not in str(out.output) or rest[-1] is not out:
        return None
    spoken = " ".join(getattr(i, "text_content", "") or "" for i in rest
                      if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "assistant")
    if _digits_read_aloud(spoken, last4):
        return None  # the model already read it (L1 slot-stale 2026-09-30: said twice)
    line = ("I found your record. The number on file ends in "
            + " ".join(_DIGIT_WORDS_SPOKEN[d] for d in last4) + ". Is that right?")
    if line in state.said:
        return None
    state.said.add(line)
    return line


_HOUR_FROM_WORD = {w: h for h, w in _HOUR_WORDS.items()}


def _caller_time(text: str):
    """(hour 1-12, minute) the caller named, or None. '4:15' '4 15' 'four fifteen' 'four'."""
    t = (text or "").lower().replace("-", " ")
    m = re.search(r"\b(\d{1,2})(?::|\s)(\d{2})\b", t) or re.search(r"\b(\d{1,2})\s*(?:am|pm|a\.m\.|p\.m\.|o'?clock)?\b", t)
    if m and m.group(1).isdigit() and 1 <= int(m.group(1)) <= 12:
        return int(m.group(1)), int(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) else 0
    words = "|".join(_HOUR_FROM_WORD)
    m = re.search(rf"\b({words})\b(?:\s+(oh\s+\w+|fifteen|thirty|forty[ ]five|forty|forty[ ]\w+|ten|twenty[ ]\w+|twenty|fifty[ ]\w+|fifty))?", t)
    if not m or m.group(1) == "noon":
        return (12, 0) if "noon" in t else None
    h, mins = _HOUR_FROM_WORD[m.group(1)], 0
    tail = (m.group(2) or "").strip()
    if m.group(1) == "one" and not tail and not re.search(r"\bat one\b|\bone (o'?clock|p\.?m|a\.?m)", t):
        return None  # "the second one", "that one" are picks, not one o'clock
    if tail:
        spoken = {v: k for k, v in _TENS.items()}
        parts = tail.replace("oh ", "").split()
        base = spoken.get(parts[0])
        if base is None:
            base = int(_digit_from_word(parts[0]) or 0)
        extra = int(_digit_from_word(parts[1]) or 0) if len(parts) > 1 else 0
        mins = (base or 0) + extra
    return h, mins


def _digit_from_word(w: str) -> str:
    return {v: k for k, v in _DIGIT_WORDS_SPOKEN.items()}.get(w, "")


def _time_confirm(rest, state, session) -> str | None:
    """After a day's times were read: the caller names exactly one of them -> save that
    slot in code and confirm it back. Gender still missing -> code asks it first (E1)."""
    if not state.offer_day_key or not state.offer_line:
        return None
    last = rest[-1] if rest else None
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    prev = next((i for i in reversed(rest[:-1]) if getattr(i, "type", "") == "message"
                 and getattr(i, "role", "") == "assistant"), None)
    if prev is None or (getattr(prev, "text_content", "") or "").strip() != state.offer_line:
        return None
    said = _caller_time(getattr(last, "text_content", ""))
    if said is None:
        return None
    hits = []
    for spoken, sid in state.offer_days.get(state.offer_day_key, []):
        raw = state.slot_times.get(sid, "")
        m = re.search(r"(\d{1,2}):(\d{2})", raw)
        if m and (int(m.group(1)) % 12 or 12, int(m.group(2))) == ((said[0] % 12) or 12, said[1]):
            hits.append((spoken, sid))
    if len(hits) != 1:
        return None
    spoken, sid = hits[0]
    if not state.vars.get("gender"):
        # E1 (RM_egQgEbPpT6bP): the model asked gender, saved it, then confirmed the
        # time — two requests and ~2 s; code asks, and confirms on the answer
        state.picked_slot = (spoken, sid, state.offer_day_key)
        return GENDER_ASK
    return _confirm_slot(state, session, spoken, sid, state.offer_day_key)


GENDER_ASK = "For the booking, is the patient male or female?"


def _confirm_slot(state, session, spoken, sid, day_key) -> str | None:
    ctx = types.SimpleNamespace(session=session)
    saved, refused = _gate_and_save(ctx, "booking", {"slot_id": sid})
    if refused or "slot_id" not in saved:
        return None
    iso = _iso_from_slot_date(state.slot_times.get(sid, ""))
    if iso:
        state.vars["desired_appointment_date"] = iso
    logger.info("P2.2: the caller picked %s (%s) — confirmed from code", spoken, sid)
    return f"{_spoken_day(day_key)} at {spoken}. Shall I book that?"


def _gender_then_confirm(rest, state, session) -> str | None:
    """E1: the answer to code's gender question (already read in context by P2.3)
    is saved through the I6 gate, then the picked time is confirmed — no LLM turn."""
    if not state.picked_slot:
        return None
    last = rest[-1] if rest else None
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    prev = next((i for i in reversed(rest[:-1]) if getattr(i, "type", "") == "message"
                 and getattr(i, "role", "") == "assistant"), None)
    if prev is None or (getattr(prev, "text_content", "") or "").strip() != GENDER_ASK:
        return None
    text = getattr(last, "text_content", "") or ""
    g = "female" if _FEMALE_ALIAS.search(text) else "male" if _MALE_ALIAS.search(text) else None
    if g is None:
        return None  # "why do you need that?" is the model's
    saved, _ = _gate_and_save(types.SimpleNamespace(session=session), "booking", {"gender": g})
    if "gender" not in saved:
        return None
    spoken, sid, key = state.picked_slot
    state.picked_slot = None
    return _confirm_slot(state, session, spoken, sid, key)


def _own_booking_offer(state_name: str, rest, state) -> str | None:
    """A3 (RM_egQgEbPpT6bP): "reschedule to an earlier date the same week" right after
    booking Oct 29 got all four appointments read out. The one booked this call is
    named first; the caller's yes to it is the I3 readback for its id."""
    if state_name != "reschedule" or not state.booked_this_call or state.vars.get("appointment_id"):
        return None
    out = _latest_tool_output(rest, "appointment-search")
    booked = _parse_slot_date(state.booked_this_call)
    if out is None or booked is None:
        return None
    _, mon, day, at = booked
    asked = " ".join(getattr(i, "text_content", "") or "" for i in rest[-6:]
                     if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "user").lower()
    if any(m in asked for m in _MONTHS if m != mon.lower()):
        return None  # the caller named another appointment
    try:
        appts = json.loads(out.output).get("appointments") or []
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    hits = [a for a in appts if isinstance(a, dict) and (m := _APPT_LIST_DATE_RE.match(str(a.get("datetime") or "")))
            and m.group(1).lower() == mon.lower() and int(m.group(2)) == day]
    if len(hits) != 1 or len(appts) < 2:
        return None  # one on file: the prompt's own "is that the one?" already fits
    line = (f"Is it the {mon} {_ORDINAL_WORDS.get(day, str(day))} appointment at {_spoken_time(at)}, "
            "the one you just booked?")
    if line in state.said:
        return None
    state.said.add(line)
    return line


# C1 (RM_egQgEbPpT6bP): spoken letters, as a caller spells them. Words that name a
# letter count only inside a run of letters ("you" alone is a word).
_LETTER_WORDS = {"bee": "b", "be": "b", "see": "c", "sea": "c", "cee": "c", "dee": "d", "ee": "e",
                 "eff": "f", "ef": "f", "gee": "g", "aitch": "h", "jay": "j", "kay": "k", "el": "l",
                 "ell": "l", "em": "m", "en": "n", "oh": "o", "pee": "p", "pea": "p", "cue": "q",
                 "queue": "q", "ar": "r", "are": "r", "ess": "s", "es": "s", "tee": "t", "tea": "t",
                 "you": "u", "vee": "v", "ex": "x", "why": "y", "wye": "y", "zee": "z", "zed": "z"}


def _spelled_letters(text: str):
    """(letters, trailing_word) for the longest run of >= 3 spoken letters, else None.
    'No. It's l o v e z.' -> ('LOVEZ', ''); 'L o p e, Reed.' -> ('LOPE', 'reed')."""
    toks = re.findall(r"[a-z']+", (text or "").lower())
    best, i = None, 0
    while i < len(toks):
        j, run = i, []
        while j < len(toks) and (len(toks[j]) == 1 or toks[j] in _LETTER_WORDS):
            run.append(toks[j] if len(toks[j]) == 1 else _LETTER_WORDS[toks[j]])
            j += 1
        if len(run) >= 3 and (best is None or len(run) > len(best[0])):
            best = ("".join(run).upper(), toks[j] if j < len(toks) else "")
        i = max(j, i + 1)
    return best


def _spelled_echo(rest, state) -> str | None:
    """C1: the caller spelled a name -> read THEIR letters back, from code, before any
    other step (the model offered a text message after 'No. It's l o v e z', and
    spelled 'Reed' as R, E, E, D). A trailing word is never turned into letters."""
    last = rest[-1] if rest else None
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    got = _spelled_letters(getattr(last, "text_content", ""))
    if got is None:
        return None
    prev = next((getattr(i, "text_content", "") or "" for i in reversed(rest[:-1])
                 if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "assistant"), "")
    which = ""
    for text in (prev.lower(), (getattr(last, "text_content", "") or "").lower()):
        labels = [w for w in ("first", "last") if re.search(rf"\b{w}\b", text)] if "name" in text else []
        if len(labels) == 1:
            which = labels[0].capitalize()
            break
    letters, tail = got
    if not which or letters == re.sub(r"[^A-Z]", "", prev.split("name", 1)[-1].split("correct")[0]):
        return None  # a label we cannot tell, or the same letters just read back: the model's turn
    spoken = ", ".join(letters)
    if tail and tail not in ("correct", "right", "please", "thanks", "thank"):
        line = f"{which} name, {spoken} — and the last letter?"
    else:
        line = f"{which} name, {spoken}, correct?"
    if line in state.said:
        return None
    state.said.add(line)
    return line


_VISIT_Q_RE = re.compile(r"follow[- ]?up (appointment|visit)|new patient|seen dr\.? ?doe before|been to the clinic before", re.I)
_SPELL_ASK_RE = re.compile(r"\b(can|could|would|will) you\b.{0,20}\bspell\b|\bletter by letter\b|"
                           r"\bspell (it|that|my \w+ name|out my \w+ name)\b.{0,20}\bfor me\b", re.I)


def _spell_back(rest, state) -> str | None:
    """C2: 'Can you spell out my last name?' -> the saved name's letters, from code
    (the model answered 'Your last name is Lopez' and the caller had to ask again)."""
    last = rest[-1] if rest else None
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    text = getattr(last, "text_content", "") or ""
    if not _SPELL_ASK_RE.search(text):
        return None
    key = "first_name" if "first" in text.lower() else "last_name"
    name = re.sub(r"[^A-Za-z]", "", str(state.vars.get(key) or ""))
    if not name:
        return None
    return ", ".join(name.upper()) + ". Is that right?"


_CANCEL_MORE_RE = re.compile(r"\b(too|also|as well|other one|the rest|all of them|another one|both)\b", re.I)


def _second_cancel_note(state_name: str, rest, state) -> str | None:
    """B1 in code (L1 cancel-all 2026-09-30): after the one cancel, "and the October
    twenty-first one too" got "I'll leave a note for the office" with no note saved.
    Code saves it and says so; the model never promises one."""
    if state_name != "cancel" or "success" not in str(state.writes.get("cancel-appointment", "")):
        return None
    last = rest[-1] if rest else None
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    text = (getattr(last, "text_content", "") or "").lower()
    left = _appointments_on_file(state)  # the cancelled one is already off the list (P2.6a)
    named = []
    for a in left:
        m = _APPT_LIST_DATE_RE.match(str(a.get("datetime") or ""))
        if m and m.group(1).lower() in text and re.search(
                rf"\b({int(m.group(2))}(st|nd|rd|th)?|{_ORDINAL_WORDS.get(int(m.group(2)), '').replace('-', '[ -]?')})\b", text):
            named.append(a)
    if not named and _CANCEL_MORE_RE.search(text) \
            and (CANCEL_RE.search(text) or re.search(r"\b(other|that|the) ones?\b", text)):  # never "thank you too"
        named = left if len(left) == 1 or re.search(r"\b(all|the rest|both)\b", text) else []
    if not named:
        return None
    whens = [_appt_when(state, a["id"]) for a in named]
    _note_for_office(state, "Caller also asked to cancel: " + "; ".join(whens) + ".")
    what = f"your appointment on {whens[0]}" if len(whens) == 1 else "your other appointments"
    return (f"I can only cancel one appointment per call, so I've left a note for the office to "
            f"cancel {what}. Anything else?")


def _goodbye_turn(rest, state) -> str | None:
    """'Anything else?' -> 'No, that's it, thanks' with nothing pending -> goodbye from code."""
    last = rest[-1] if rest else None
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user" \
            or state.tools_in_flight or state.writes_inflight:
        return None
    prev = next((i for i in reversed(rest[:-1]) if getattr(i, "type", "") == "message"
                 and getattr(i, "role", "") == "assistant"), None)
    text = getattr(last, "text_content", "") or ""
    if prev is None or not _ANYTHING_ELSE_RE.search(getattr(prev, "text_content", "") or ""):
        return None
    if not (_DECLINE_RE.search(text) or _DECLINE_ANY_RE.search(text)) or "?" in text \
            or _ACTION_RE.search(text) or _CLINIC_Q_RE.search(text):
        return None
    if state.transfer_fallback and not str(state.vars.get("message_for_office") or "").strip() \
            and _RELAY_RE.search(text):
        return None
    return GOODBYE_LINE

def _day_times_line(key, days: dict, state=None) -> str:
    if state is not None:
        state.offer_day_key = key  # P2.2: a time named next is matched against this day
    times = [t for t, _ in days[key]]
    if len(times) == 1:
        return f"On {_spoken_day(key)}, I have an opening at {times[0]}. Does that time work for you?"
    return f"On {_spoken_day(key)}, I have openings at {_or_list(times)}. Which time works for you?"


# a caller who names a time too goes to the model's own confirmation
_TIME_SAID_RE = re.compile(
    r"\b\d{1,2}(:\d{2})?\s*(a\.?\s?m\b|p\.?\s?m\b)|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s+\d{2}\b|"
    r"\b(noon|o'?clock|morning|afternoon|evening)\b|"
    r"\bat\s+(\d|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b|"
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s*(a\.?\s?m|p\.?\s?m)\b|"
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
    r"(oh|fifteen|thirty|forty|forty five|forty-five)\b", re.I)
_POSITION_RE = re.compile(r"\b(first|second|third|last)\s+(one|day|option)\b", re.I)


def _day_named(key, text: str) -> bool:
    wd, mon, day = key
    ordw = _ORDINAL_WORDS.get(day, "").replace("-", " ")
    return bool(re.search(rf"\b{wd.lower()}\b", text)
                or (ordw and re.search(rf"\b{ordw}\b", text))
                or re.search(rf"\b{day}(st|nd|rd|th)?\b", text))


def _day_times_offer(rest, state) -> str | None:
    """O30 step two: right after a code-spoken offer, a caller who names ONE day
    and no time hears that day's times from the result — the model never picks
    the subset (F13). Anything else (a time too, two days, no match) is the
    model's."""
    if not state.offer_days or not state.offer_line or not rest:
        return None
    last = rest[-1]
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    prev = next((i for i in reversed(rest[:-1]) if getattr(i, "type", "") == "message"
                 and getattr(i, "role", "") == "assistant"), None)
    if prev is None or (getattr(prev, "text_content", "") or "").strip() != state.offer_line:
        return None
    text = (getattr(last, "text_content", "") or "").lower().replace("-", " ")
    if _TIME_SAID_RE.search(text):
        return None
    pos = _POSITION_RE.search(text)
    if pos:
        keys = state.offer_keys
        i = {"first": 0, "second": 1, "third": 2, "last": len(keys) - 1}[pos.group(1).lower()]
        hits = [keys[i]] if 0 <= i < len(keys) else []
    else:
        hits = [k for k in state.offer_keys if _day_named(k, text)]
        if len(hits) != 1:
            hits = [k for k in state.offer_days if _day_named(k, text)]
    line = _day_times_line(hits[0], state.offer_days, state) if len(hits) == 1 else None
    if line is None or line == state.offer_line:  # never the same day's times twice running
        return None
    state.offer_line = line
    return line


# Owner 2026-09-30 (RM_GnouMDLc2CGS: six lines over one 26 s appointment-search):
# at most TWO lines per wait — the ack at ACK_DELAY_S, then this one rung — and
# keyboard typing under all of it. The 30 s exit rung is gone: every read times
# out (20-30 s) into the BACKEND FAILURE rule first, and in that call the two
# landed together, over the caller.
ACK_DELAY_S = 1.0
FILLER_LADDER = (
    (10.0, "Still looking — please stay on the line."),
)
# ponytail: one level for both clips; tune by ear on a real phone line
TYPING_VOLUME = float(os.getenv("TYPING_VOLUME", "0.5"))


def _hold_start(state: "CallState"):
    """Keyboard typing on the background track while a backend call runs — the
    caller hears someone at a desk looking it up (was office ambience, G/F-007).
    None when there is no player (L1/L2/units, or the player failed to start)."""
    if state.bg is None:
        return None
    _stop_thinking_cover(state)  # P2.5: the tool's own typing takes over
    try:
        return state.bg.play([AudioConfig(clip, volume=TYPING_VOLUME, probability=0.5,
                                          fade_in=0.2, fade_out=0.3)
                              for clip in (BuiltinAudioClip.KEYBOARD_TYPING,
                                           BuiltinAudioClip.KEYBOARD_TYPING2)], loop=True)
    except Exception as e:  # not started / room gone: silence is the old behaviour
        logger.warning("G: hold sound unavailable: %s", e)
        return None


# Lines CODE speaks around a tool (acks, the filler ladder, the write ack). In
# the chat context they can sort AFTER the tool output they covered — the output
# carries the call's created_at — so a trailing one does not mean the model has
# consumed the result. The deployed build read its own slot subset on 2026-09-22
# because "Still loading." sat between the get-slots output and its turn.
# I12a (RM_MzqYaJRSdznr 2026-09-25): every line code speaks on its own — the
# watchdog's, the prefetch-served wait's, the transfer fallback's — belongs
# here too, so no forcing lever ever reads one as a model promise.
_PULLING_UP = "Let me pull that up."
APPTS_ENTRY_LINE = "Let me pull up your appointments."  # P2.2
_STALL_EXIT = "Sorry about that. What can I help you with next?"
_STILL_THERE = "Are you still there?"
# I15: a closing line the model spoke without end_call (the write ack ends in
# "take care of that." — anchored at the end of the utterance on purpose)
GOODBYE_RE = re.compile(r"\b(good ?bye|bye now|bye bye|take care)[.!]?\s*$", re.I)


async def _no_playout():
    return None


async def _goodbye_backstop(session, state: "CallState") -> bool:
    """I15 (RM_MzqYaJRSdznr 2026-09-25; L1 control 2026-09-26): the agent's last
    line was a goodbye the model never followed with end_call. Run the end_call
    handler (its relay refuse-once gates included); a REFUSED answer becomes the
    model's next instruction. True when something was done."""
    last = _last_text(types.SimpleNamespace(session=session), "assistant")
    if state.ending or not GOODBYE_RE.search(last) or _is_code_spoken(last):
        return False
    res = await _end_call(types.SimpleNamespace(session=session, wait_for_playout=_no_playout))
    if isinstance(res, str) and res.startswith("REFUSED"):
        logger.warning("goodbye without end_call, but the relay is incomplete — nudging")
        try:
            session.generate_reply(instructions=res)
        except RuntimeError as e:
            logger.warning("goodbye nudge skipped, %s", e)
    else:
        logger.warning("goodbye without end_call — hanging up")
    return True
_CODE_SPOKEN = (frozenset(ACK.values()) | frozenset(t for _, t in FILLER_LADDER)
                | {"One moment while I take care of that.", _PULLING_UP, _STALL_EXIT, _STILL_THERE,
                   "Sure.", APPTS_ENTRY_LINE})  # P2.9 / P2.2
# the message-taking fallback line carries the office number, so match its head
_CODE_SPOKEN_PREFIXES = ("Happy to take a message for the office",
                        "Sorry, I wasn't able to hear you clearly")
# the subset that covers a backend wait: after one of these the model still owes the result
# P2.9 (L2 voice_vad_miss 2026-09-30): "Sure." is an acknowledgement that still owes
# the answer — counted as holding the floor, the name question waited 13 s for "Okay."
_TOOL_LINES = frozenset(ACK.values()) | frozenset(t for _, t in FILLER_LADDER) | {_PULLING_UP, APPTS_ENTRY_LINE, "Sure."}


def _is_code_spoken(text) -> bool:
    t = (text or "").strip()
    return t in _CODE_SPOKEN or t.startswith(_CODE_SPOKEN_PREFIXES)


def _strip_code_spoken_tail(rest):
    """Drop what has NOT been a model turn since the last tool result: code-spoken
    lines and the caller's own words ("Okay." to a filler while a 30 s get-slots
    ran — the 2026-09-22 L3 call, where the output sorted with its call and two
    caller messages sat behind it, so the readout stood down)."""
    rest = list(rest)
    while rest and getattr(rest[-1], "type", "") == "message" and (
            (getattr(rest[-1], "role", "") == "user"
             and _FILLER_ACK_RE.match(rest[-1].text_content or ""))
            or (getattr(rest[-1], "role", "") == "assistant"
                and _is_code_spoken(rest[-1].text_content))):
        rest.pop()
    return rest


# a caller's bare acknowledgement of a filler; "hello?" or "make it Katy" is a
# real turn the model must answer, so it stays a boundary
_FILLER_ACK_RE = re.compile(
    r"^\W*(ok(ay)?|sure|alright|all right|mm+[- ]?hmm|uh[- ]?huh|yes|yeah|yep|yup|"
    r"thanks?|thank you|got it|fine|great|no problem|take your time|no rush|sounds good)\W*$", re.I)


async def _fill_wait(context: RunContext, cfg: dict | None = None, line: str | None = None) -> None:
    """The words over a wait: `cfg`'s ack (or `line`) at ACK_DELAY_S, then the
    ladder. Cancelled the moment the result lands, so a fast tool says nothing —
    the ack used to go out before the request, and a 0.3 s booking's "Booking
    that for you now." played AFTER its failure (RM_GnouMDLc2CGS). Rungs are per
    wait (I18). A line due while the caller is talking is skipped, not queued:
    the typing covers it, and a queued one lands over them."""
    state: CallState = context.session.userdata
    t0 = time.monotonic()
    steps = (((ACK_DELAY_S, None),) if cfg is not None else ()) + FILLER_LADDER
    for at, text in steps:
        await asyncio.sleep(max(0.0, t0 + at - time.monotonic()))
        if getattr(context.session, "user_state", None) == "speaking":
            continue
        if text is None:
            if time.monotonic() - state.last_ack_at > 15:  # P2.2: the entry line already said it
                _ack(cfg, context, line=line)
            continue
        h = context.session.say(text)
        if h is not None:
            state.tool_speech.append(h)


def _ack(cfg: dict, context: RunContext, line: str | None = None):
    """Speak before awaiting — never let a tool call be the caller's whole turn.

    The write exemption ("deliberately silent, 1.6-2.3s") is VOID: call5
    measured book-appointment at 4.1s of dead air (CCR 0.0) at the single
    highest-stakes moment of the call. Writes now get one neutral
    action-in-flight line — never S4 confirmation language, the outcome is
    not known yet. Everything else still requires speak_during_execution.
    I12 (RM_MzqYaJRSdznr 2026-09-25): writes use their own ACK line (the
    generic one made "Cancelling that now." dead code and, said once per
    call, left the reschedule's second write silent); `line` overrides for a
    prefetch-served wait (no duration claim for a lookup already under way);
    the SpeechHandle is kept so an ack still queued when the result lands is
    interrupted instead of played after it."""
    state: CallState = context.session.userdata
    if line is None:
        if cfg["name"] in WRITE_TOOLS:
            line = ACK.get(cfg["name"], "One moment while I take care of that.")
            if line in state.said:
                return None
            state.said.add(line)
        elif not cfg.get("speak_during_execution"):
            return None
        else:
            line = cfg.get("execution_message_description") or ACK.get(cfg["name"])
            if not line:
                return None
    h = context.session.say(line)
    if h is not None:
        state.tool_speech.append(h)
    return h


# C3 (2026-09-02): transcript evidence for a spelled name readback.
# The specialist's mandated speech format is letters separated by commas
# ("R, I, S, H, M, A") — match the letters of the saved name in order with
# any comma/space/dash/period separators between them, case-insensitive.
_SPELL_SEP = r"[\s,.\-]+"


def _spelled_in(spoken: str, name: str) -> bool:
    # Diacritics fold to ASCII before matching (RM_W3FF5swedjKS: agent spelled
    # "L, O, P, E, Z" but the saved string was "López" — ó != o cost two
    # refusal turns). Same folding rule as the old backend's normalize-input boundary.
    fold = lambda s: unicodedata.normalize("NFD", str(s).lower())
    letters = [c for c in fold(name) if c.isalpha() and c.isascii()]
    if len(letters) < 3:
        return True  # 1-2 letter names can't be verified reliably; don't block
    pat = _SPELL_SEP.join(re.escape(c) for c in letters)
    return re.search(pat, fold(spoken)) is not None


def _spelled_readback_ok(context: RunContext, args: dict) -> tuple:
    """True when the transcript proves each submitted name was spelled aloud."""
    spoken = " \n ".join(
        (item.text_content or "")
        for item in context.session.history.items
        if getattr(item, "type", "") == "message" and item.role == "assistant"
    )
    for k in ("first_name", "last_name"):
        nm = (args or {}).get(k) or ""
        if nm and not _spelled_in(spoken, nm):
            return False, (
                f"REFUSED: name_status 'confirmed' requires that you actually "
                f"spelled '{nm}' back to the caller letter by letter and they "
                f"said yes — the transcript shows no spelled readback of it. "
                f"Spell it back now (\"{', '.join(list(str(nm).upper()))} — "
                f"correct?\"), wait for the answer, then call save_name again. "
                f"If the caller cannot confirm, save name_status 'best_effort' "
                f"or 'refused' instead — never a false 'confirmed'.")
    return True, ""


# C2 (2026-09-03): provenance for the clinic choice. TOOL_REQUIRED_VARS proves
# desired_appointment_location is NON-EMPTY, nothing more — in RM_3p8J9uiBN55T
# the model filled in "913" itself on entering booking and searched Sugarland
# without ever asking, exactly the presence-vs-provenance hole C1 closed for
# names. The booking prompt already carries the rule; prompt rules did not hold.
# Checked against the AGENT's own words, not the caller's answer: the ask is
# "the agent must offer the choice", and gating on the answer would trap a
# caller who says "whichever is soonest" in a re-ask loop.
_CLINIC_RE = re.compile(r"katy|katie|sugar\s*land|sugarland", re.I)


def _tenant_locations() -> list[tuple[str, str]]:
    """Return [(code, name), ...] for active tenant clinic, else Test Clinic fallback."""
    try:
        from echo_platform.tenant_context import active_tenant_clinic
        clinic = active_tenant_clinic.get()
    except Exception:
        clinic = None
    if clinic is not None and getattr(clinic, "locations", None):
        pairs = [
            (str(loc.code), str(loc.name))
            for loc in clinic.locations
            if getattr(loc, "code", "") and getattr(loc, "name", "")
        ]
        if pairs:
            return pairs
    return [("744", "Katy"), ("913", "Sugar Land")]


def _is_legacy_test_clinic(locs: list[tuple[str, str]] | None = None) -> bool:
    locs = locs if locs is not None else _tenant_locations()
    return {c for c, _ in locs} == {"744", "913"}


def _unique_loc_tokens(locs: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Return non-shared words (>=4 chars) per location name so 'Downtown' matches 'Downtown Houston'."""
    word_counts: dict[str, int] = {}
    per_loc: dict[str, list[str]] = {}
    generic = {"clinic", "office", "center", "centre", "medical", "family", "health", "hospital", "care"}
    for _, name in locs:
        words = [w.lower() for w in re.findall(r"[a-zA-Z0-9]+", name) if len(w) >= 4]
        uniq_in_name = list(dict.fromkeys(words))
        per_loc[name] = uniq_in_name
        for w in uniq_in_name:
            word_counts[w] = word_counts.get(w, 0) + 1
    return {
        name: [w for w in words if word_counts.get(w, 0) == 1 and w not in generic]
        for name, words in per_loc.items()
    }


def _tenant_clinic_re() -> re.Pattern:
    locs = _tenant_locations()
    if _is_legacy_test_clinic(locs):
        return _CLINIC_RE
    uniq_tokens = _unique_loc_tokens(locs)
    parts: list[str] = []
    for _, name in locs:
        nm = name.strip()
        if not nm:
            continue
        parts.append(rf"\b{re.escape(nm)}\b")
        compact = re.sub(r"\s+", "", nm)
        if compact.lower() != nm.lower():
            parts.append(rf"\b{re.escape(compact)}\b")
        for tok in uniq_tokens.get(name, ()):
            parts.append(rf"\b{re.escape(tok)}\b")
    return re.compile("|".join(parts) if parts else r"$^", re.I)


def _tenant_clinic_question() -> str:
    locs = _tenant_locations()
    if len(locs) <= 1:
        return ""
    if _is_legacy_test_clinic(locs):
        return CLINIC_Q
    names = [name for _, name in locs]
    if len(names) == 2:
        return f"Which location works better for you, {names[0]} or {names[1]}?"
    return f"Which location works better for you, {', '.join(names[:-1])}, or {names[-1]}?"


def _tenant_loc_name(code: str) -> str:
    c = (code or "").strip()
    mapping = {k: v for k, v in _tenant_locations()}
    if _is_legacy_test_clinic():
        mapping.setdefault("744", "Katy")
        mapping.setdefault("913", "Sugar Land")
    return mapping.get(c, c)


def _tenant_other_loc(current_loc: str) -> str:
    locs = _tenant_locations()
    cur = (current_loc or "").strip().lower()
    for _, name in locs:
        if name.lower() != cur and name.lower() not in cur:
            return name
    return locs[0][1] if locs else "the other clinic"


def _tenant_loc_pairs_str() -> str:
    return ", ".join(f"'{code}' {name}" for code, name in _tenant_locations())


def _adapt_prompt_for_tenant(prompt: str, clinic) -> str:
    """Replace Test Clinic / Katy / Sugar Land / Dr. Doe text when a different tenant clinic is active."""
    if clinic is None or getattr(clinic, "clinic_id", "") == "clinic-test":
        return prompt
    locs = [
        (str(loc.code), str(loc.name), getattr(loc, "hours_text", "") or "", getattr(loc, "address", "") or "")
        for loc in (getattr(clinic, "locations", None) or [])
        if getattr(loc, "code", "") and getattr(loc, "name", "")
    ]
    if not locs:
        locs = [("main", clinic.name, "", "")]
    loc_codes_str = " and ".join(f"{name} (code {code})" for code, name, _, _ in locs)
    code_map_str = ", ".join(f"{name} {code}" for code, name, _, _ in locs)
    loc_choice_q = (
        f"Use location code {locs[0][0]} ({locs[0][1]}) automatically — this clinic has one location."
        if len(locs) == 1
        else _tenant_clinic_question()
    )
    hours_summary = "; ".join(
        f"{name} (code {code}): {hrs or 'See schedule'}" + (f", {addr}" if addr else "")
        for code, name, hrs, addr in locs
    )
    docs = getattr(clinic, "doctors", None) or []
    primary_doc = docs[0].name if docs else "the scheduled physician"
    doc_list = ", ".join(f"{d.name} ({d.specialty})" for d in docs) or "On-duty clinicians"

    out = prompt
    out = re.sub(
        r"The clinic is Test Clinic.*?directly\.",
        f"The clinic is {clinic.name}. Providers include {doc_list}, and {primary_doc} is one of the primary physicians whose schedule you book.",
        out,
        flags=re.S,
    )
    out = out.replace("toward booking with Dr. Doe", f"toward booking with {primary_doc}")
    out = re.sub(
        r"Clinics:\s*Katy \(code 744\) and Sugarland \(code 913\)\.",
        f"Clinic locations: {loc_codes_str}.",
        out,
    )
    out = re.sub(
        r"Sugarland:\s*Test Clinic Sugar Land.*?No-shows may incur a fee — call ahead to cancel\.",
        f"{hours_summary}. Phone: {clinic.office_phone or 'on file'}. Providers: {doc_list}. Use search_clinic_kb for exact fees, insurance, and clinic policies.",
        out,
        flags=re.S,
    )
    out = re.sub(
        r"You are reading speech-to-text.*?Act on the part you recognise instead of re-asking\.",
        f"You are reading speech-to-text, which may slightly misspell location names ({loc_codes_str}). Match clear phonetics to this clinic's configured locations, and if audio is unclear or garbled politely ask the caller to repeat rather than guessing.",
        out,
        flags=re.S,
    )
    out = out.replace('"Have you seen Dr. Doe before?"', '"Have you been seen at this clinic before?"')
    out = out.replace('"Which clinic works better for you, Katy or Sugarland?"', f'"{loc_choice_q}"')
    out = out.replace("NP: Katy is very limited, Sugarland usually better.", "")
    out = out.replace("(Sugarland and Katy run on different days)", "(check alternate locations if available)")
    out = re.sub(
        r'For example:\s*"I don\'t see anything at Sugar Land this week — would Katy work, or shall I look at next week\?"',
        "For example, offer another location at this clinic (if one exists) or offer to check next week.",
        out,
    )
    out = re.sub(
        r"\(its clinicCode:\s*Sugarland 913,\s*Katy 744\)",
        f"(use its clinicCode from: {code_map_str})",
        out,
    )
    out = out.replace("Test Clinic", clinic.name).replace("Dr. Doe", primary_doc)
    return out


def _clinic_offered(context: RunContext) -> bool:
    """The agent named a clinic location to the caller, or clinic has a single location,
    or reschedule/cancel already has appointments on file."""
    here = getattr(getattr(context.session, "current_agent", None), "state_name", "")
    state = getattr(context.session, "userdata", None)
    if here in APPT_FIRST_STATES and state is not None and _appointments_on_file(state):
        return True
    locs = _tenant_locations()
    if len(locs) <= 1:
        return True
    rx = _tenant_clinic_re()
    return any(
        rx.search(item.text_content or "")
        for item in context.session.history.items
        if getattr(item, "type", "") == "message" and item.role in ("assistant", "user")
    )


# C4 (2026-09-03): provenance for chart_confirmed, the identity check almost
# every follow-up caller goes through. save_info can set it with no evidence the
# agent ever read the phone last-4 aloud, and C1 then treats it as proof of
# identity and lets the booking write through. Same hole class as C2's clinic.
# The digits are already on the call state (patient-search response_variables
# maps phoneNumberLast4 -> phoneNumberLastFour), and the agent speaks them as
# words ("ends in eight three zero three"), so match either form in order.
_DIGIT_WORDS = {"0": r"(?:0|zero|oh|o)", "1": r"(?:1|one)", "2": r"(?:2|two)",
                "3": r"(?:3|three)", "4": r"(?:4|four)", "5": r"(?:5|five)",
                "6": r"(?:6|six)", "7": r"(?:7|seven)", "8": r"(?:8|eight)",
                "9": r"(?:9|nine)"}


def _digits_read_aloud(spoken: str, digits: str) -> bool:
    ds = [c for c in str(digits) if c.isdigit()]
    if len(ds) < 4:
        return False
    pat = r"[\s,.\-]*".join(_DIGIT_WORDS[d] for d in ds)
    return re.search(pat, spoken, re.I) is not None


def _chart_readback_ok(context: RunContext) -> tuple:
    state: CallState = context.session.userdata
    onfile = [state.vars.get("phoneNumberLastFour") or "",
              state.vars.get("phoneNumber2LastFour") or ""]
    onfile = [d for d in onfile if len([c for c in str(d) if c.isdigit()]) >= 4]
    if not onfile:
        if not any(k.startswith("patient-search|") for k in state.lookups_served):
            # I2 (RM_MzqYaJRSdznr 2026-09-25): no lookup at all this call — a
            # 'yes' here would let a booking through on an unverified chart
            logger.info("C4: refused chart_confirmed — no patient-search served this call")
            return False, ("REFUSED: chart_confirmed was NOT saved — no chart has been looked "
                           "up this call. Call patient-search first, read the phone number on "
                           "file back as its last four digits, and save chart_confirmed only "
                           "after the caller says yes.")
        # a chart with no phone on file: nothing to read back — refusing here
        # would dead-end a caller the agent cannot verify this way at all
        logger.info("C4: chart_confirmed allowed with no last-4 on file")
        return True, ""
    spoken = " \n ".join(
        (item.text_content or "")
        for item in context.session.history.items
        if getattr(item, "type", "") == "message" and item.role == "assistant"
    )
    if any(_digits_read_aloud(spoken, d) for d in onfile):
        return True, ""
    return False, (
        "REFUSED: chart_confirmed was NOT saved — you have not read the phone "
        "number on file back to the caller, so nothing confirms this chart is "
        f"theirs. Say it as words now (\"the number on file ends in "
        f"{' '.join(_DIGIT_WORDS_SPOKEN.get(c, c) for c in str(onfile[0])[-4:])} "
        "— is that right?\"), wait for their answer, then save chart_confirmed "
        "again. If they say it is not their number, do not save chart_confirmed.")


_DIGIT_WORDS_SPOKEN = {"0": "zero", "1": "one", "2": "two", "3": "three",
                       "4": "four", "5": "five", "6": "six", "7": "seven",
                       "8": "eight", "9": "nine"}


# ---------------------------------------------------------------------------
# Provenance gates (2026-09-21, CALL_AUDIT F2/F3/F7). TOOL_REQUIRED_VARS proves
# a value is PRESENT; these prove the CALLER said it. RM_tm2JAPKsaBJZ saved
# date_of_birth=1970-01-01 with no DOB question ever asked and no date in the
# audio; RM_GHQBFre2hsPy saved desired_appointment_location=744 under B4
# forcing with no caller words on the recording; both 09-21 booking calls
# booked a FOUND chart as NP without asking "Have you seen Dr. Doe before?".
# The identity-state prompt rules ("DOB MECHANICAL RULE", "ask exactly …")
# did not hold. Same transcript-evidence technique as C3/C4 (spelled names,
# phone last-4), read from the caller's side of the history. A refused field
# is DROPPED from the save and the rest is saved — the identity state bundles
# name+DOB+gender+type in one call and must not loop on one bad field.
def _history_text(context: RunContext, role: str) -> str:
    return " \n ".join(
        (item.text_content or "")
        for item in context.session.history.items
        if getattr(item, "type", "") == "message" and getattr(item, "role", "") == role)


def _last_text(context: RunContext, role: str) -> str:
    hist = getattr(getattr(context, "session", None), "history", None)
    for item in reversed(list(hist.items)) if hist is not None else []:
        if getattr(item, "type", "") == "message" and getattr(item, "role", "") == role:
            return item.text_content or ""
    return ""


def _last_user_text(context: RunContext) -> str:
    return _last_text(context, "user")


def _recent_user_text(context: RunContext, n: int) -> str:
    """The caller's last n messages, newest last."""
    hist = getattr(getattr(context, "session", None), "history", None)
    msgs = [i.text_content or "" for i in (list(hist.items) if hist is not None else [])
            if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "user"]
    return " \n ".join(msgs[-n:])


# I4 (RM_MzqYaJRSdznr 2026-09-25): a cancel that leaves a reschedule has to be
# the caller's word, not the model's. After the refused booking the model
# offered "Would you like to keep it?" on a different appointment and then
# cancelled it; K6's forced pass can pick transition_to_cancel too. Ceiling,
# stated: this caller answered the steer with "Can you cancel it?", so the
# transition gate alone passes that call — the write gate in the custom
# handler (no cancel in a reschedule before the new booking succeeded) is
# what stops it. verify->cancel is not gated: that caller said "cancel" at
# the opener, several turns earlier.
CANCEL_RE = re.compile(r"\bcancel|call (it|that) off|don'?t need (it|that|the appointment)|"
                       r"won'?t (make|be able)|get rid of", re.I)


_TENS = {10: "ten", 11: "eleven", 12: "twelve", 13: "thirteen", 14: "fourteen",
         15: "fifteen", 16: "sixteen", 17: "seventeen", 18: "eighteen", 19: "nineteen",
         20: "twenty", 30: "thirty", 40: "forty", 50: "fifty", 60: "sixty",
         70: "seventy", 80: "eighty", 90: "ninety"}


def _two_words(n: int) -> str:
    """0-99 as spoken words, regex-safe."""
    if n < 10:
        return {"0": "(?:zero|oh)"}.get(str(n)) or _DIGIT_WORDS_SPOKEN[str(n)]
    if n <= 20 or n % 10 == 0:
        return _TENS[n]
    return f"{_TENS[n - n % 10]}[ -]?{_DIGIT_WORDS_SPOKEN[str(n % 10)]}"


def _year_forms(year: int) -> str:
    """Regex for how a caller says a year: digits, 'nineteen twenty', 'nineteen
    hundred (and) twenty', 'two thousand (and) five', 'twenty oh five'."""
    forms = [str(year)]
    lo = year % 100
    if 1900 <= year <= 1999:
        forms.append(f"nineteen {_two_words(lo)}" if lo else "nineteen hundred")
        if lo:
            forms.append(f"nineteen hundred (and )?{_two_words(lo)}")
    elif 2000 <= year <= 2099:
        forms.append(f"two thousand( and)? {_two_words(lo)}" if lo else "two thousand")
        forms.append(f"twenty {_two_words(lo)}" if lo >= 10 else f"twenty (oh|o) {_two_words(lo)}")
    return "(" + "|".join(forms) + ")"


_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december")
_AFFIRM_RE = re.compile(r"^\W*(yes|yeah|yep|yup|correct|right|that'?s (right|correct|it)|"
                        r"uh[- ]?huh|mm[- ]?hmm|sure|exactly|affirmative)\b", re.I)
_NEG_RE = re.compile(r"^\W*(no|nope|never|not|nah)\b", re.I)
_GENDER_RE = re.compile(r"\b(male|female|man|woman|he|she|him|her|his|hers|mr|mrs|ms|sir|ma'am)\b", re.I)
# I1 (RM_MzqYaJRSdznr 2026-09-25): what a caller who declines to give a name
# actually says. name_status='refused' is a claim about the caller, like C3's
# 'confirmed', and needs the same transcript evidence.
_REFUSE_NAME_RE = re.compile(
    r"(don'?t|won'?t|rather not|not going to|prefer not|refuse)( want)?( to)? "
    r"(give|share|say|tell|provide)|why do you need|no name|not (giving|saying|telling)", re.I)


def _dob_evidenced(context: RunContext, dob: str) -> tuple:
    """The caller said the year (any spoken/digit form), OR the agent read the
    date back (month name + year) and the caller's latest words are a yes."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(dob or ""))
    if not m:
        return False, "REFUSED date_of_birth: must be YYYY-MM-DD."
    year, month = int(m.group(1)), int(m.group(2))
    if not (1900 <= year <= datetime.now(TZ).year) or not (1 <= month <= 12):
        return False, (f"REFUSED date_of_birth: {dob} is not a plausible birth date. Ask "
                       "\"What is your date of birth?\", read it back as Month Day, Year, "
                       "and save it only after the caller says yes.")
    yf = _year_forms(year)
    if re.search(yf, _history_text(context, "user"), re.I):
        return True, ""
    readback = re.compile(rf"\b{_MONTHS[month - 1]}\b.{{0,40}}{yf}", re.I)
    if _AFFIRM_RE.search(_reply_to(context, readback)):
        return True, ""
    return False, ("REFUSED date_of_birth: the caller has not stated a date of birth this "
                   "call — no year appears in their words. Ask now, as your whole turn: "
                   "\"What is your date of birth?\" Then read it back as Month Day, Year "
                   "and save it only after they say yes. Never assume a date.")


_NP_RE = re.compile(r"new patient|first (time|visit)|never (been|seen)|haven'?t (been|seen)|"
                    r"not (been|seen)|no,? (i haven'?t|never)", re.I)
_FU_RE = re.compile(r"follow[- ]?up|(have|had|'ve) seen|been (there|seen)|existing|returning|"
                    r"(seen|saw) (dr|doctor)|(cancel|reschedul|move|chang)\w* (my|an|the|our) "
                    r"appointment|my (upcoming |next |existing )?appointment|refill|prescription", re.I)
# the two question shapes the agent uses; yes/no mean opposite things under each
_ASKED_SEEN_RE = re.compile(r"seen dr\.? ?doe|been to the clinic|been seen|seen (him|her|the doctor|us) before|"
                            r"visited (us|the clinic) before", re.I)
_ASKED_NEW_RE = re.compile(r"are you a new patient|new patient or|first (time|visit) with", re.I)


def _reply_to(context: RunContext, q_re) -> str:
    """The caller's reply to the agent's most recent question matching q_re —
    the first user message after it. STT often splits a short answer into
    two messages ("No." / "Never."), so join every user message up to the
    next assistant one."""
    items = [i for i in context.session.history.items if getattr(i, "type", "") == "message"]
    for k in range(len(items) - 1, -1, -1):
        if getattr(items[k], "role", "") == "assistant" and q_re.search(items[k].text_content or ""):
            reply = []
            for j in items[k + 1:]:
                if getattr(j, "role", "") == "assistant":
                    break
                reply.append(j.text_content or "")
            return " ".join(reply)
    return ""


def _patient_type_evidenced(context: RunContext, pt: str) -> tuple:
    # punctuation-free view: "No. \n Never." must read as "no never"
    user = re.sub(r"[.,!\n]+", " ", _history_text(context, "user"))
    seen_reply = _reply_to(context, _ASKED_SEEN_RE)
    new_reply = _reply_to(context, _ASKED_NEW_RE)
    if pt == "NP" and (_NP_RE.search(user) or _NEG_RE.search(seen_reply) or _AFFIRM_RE.search(new_reply)):
        return True, ""
    if pt == "F/U" and (_FU_RE.search(user) or _AFFIRM_RE.search(seen_reply) or _NEG_RE.search(new_reply)):
        return True, ""
    return False, ("REFUSED patient_type: nothing the caller said establishes whether they "
                   "are new or returning. Ask exactly: \"Have you seen Dr. Doe before?\" — "
                   "yes -> save patient_type 'F/U', no -> 'NP'. Never assume it.")


async def _http_send(cfg: dict, params: dict, headers: dict, raw_args: dict,
                     timeout: aiohttp.ClientTimeout) -> str:
    """H1: the backend layer alone. Dispatches to the session-bound multi-tenant
    EHRConnector when active, falling back to Phase 1 ehr.call() in standalone/test mode."""
    try:
        from echo_platform.tenant_context import active_tenant_connector, record_trace_event
        conn = active_tenant_connector.get()
    except Exception:
        conn = None
        record_trace_event = None
    t0 = time.monotonic()
    if conn is not None:
        out = await asyncio.wait_for(conn.call_tool(cfg["name"], params, raw_args or {}), timeout.total)
        if record_trace_event is not None:
            record_trace_event(cfg["name"], f"Scoped EHR ({conn.clinic_id}) → {out[:120]}",
                               ms=int((time.monotonic() - t0) * 1000))
        return out
    return await asyncio.wait_for(ehr.call(cfg["name"], params, raw_args or {}), timeout.total)


async def _http_call(cfg: dict, raw_args: dict, context: RunContext,
                     prefetch: bool = False, var_over: dict | None = None) -> str:
    state: CallState = context.session.userdata
    missing = [v for v in TOOL_REQUIRED_VARS.get(cfg["name"], [])
               if not state.vars.get(v)]
    if missing:
        return (f"NOT RUN (this is not a backend failure — do not transfer): required values "
                f"not saved yet: {', '.join(missing)}. Collect them from the caller, "
                f"call save_info with them, then call {cfg['name']} again.")
    if cfg["name"] == "book-appointment":
        # PII write gate (2026-09-02): for a new patient, book-appointment
        # CREATES an eCW chart from the caller-supplied name — whatever string
        # STT heard becomes a permanent medical record (the "L??pez" and
        # Jeff/Jeffrey duplicate charts). A name may cross this boundary only
        # when (a) it comes from a chart the caller just confirmed by phone
        # last-4 readback (chart_confirmed=yes; the backend books with the
        # CHART's own name, so spelling is moot), or (b) the caller answered
        # yes to a spelled readback (name specialist saves name_status=
        # confirmed). The prompt rules alone did not hold (RM_Jew2ks8nuKZo /
        # RM_9PVBYycSDrT4 booked with no readback). Fail-CLOSED on writes:
        # a blocked booking is recoverable, a wrong chart is not. Returning
        # here — before the request fires — also means S1's single write
        # attempt is not burned on a doomed request.
        if not _c1_ok(state):
            logger.info("PII gate: refused book-appointment (chart_confirmed=%r, "
                        "name_status=%r)", state.vars.get("chart_confirmed"),
                        state.vars.get("name_status"))
            return ("REFUSED: book-appointment did NOT run — the patient's name is "
                    "not confirmed yet, and booking creates the medical record. "
                    "The caller must confirm the found chart is theirs: read the phone "
                    "number on file back as its last four digits, and when they say yes "
                    "save_info chart_confirmed='yes'. Then call book-appointment again. "
                    "Do not tell the caller anything was booked.")
    if cfg["name"] == "get-slots" and not _clinic_offered(context):
        logger.info("clinic gate: refused get-slots — the caller was never "
                    "offered a clinic (location=%r came from nowhere)",
                    state.vars.get("desired_appointment_location"))
        q_ask = _tenant_clinic_question() or "Which location works better for you?"
        return (f"REFUSED: get-slots did NOT run — the caller has not been offered a "
                f"clinic. Ask, as your whole turn: \"{q_ask}\" Save desired_appointment_location "
                f"from their answer ({_tenant_loc_pairs_str()}) and call get-slots again. Do not "
                "mention any openings yet.")
    here_ = getattr(getattr(context.session, "current_agent", None), "state_name", "")
    staff = here_ == "reschedule" and cfg["name"] == "get-slots" \
        and _staff_line(state, _picked_appts(context, state), here_)
    if staff:  # B3: a new booking for a visit the office must move would double it
        logger.info("B3: refused get-slots — the appointment being moved is staff-managed")
        return f"REFUSED: get-slots did NOT run. A note for the office IS saved. Say exactly: \"{staff}\""
    if cfg["name"] == "get-slots" and _reschedule_pick_missing(context, state):
        logger.info("A2: refused get-slots — the appointment being moved is not chosen yet")
        return ("REFUSED: get-slots did NOT run — the caller has not said WHICH appointment "
                "they are moving, and they have several. Ask, as your whole turn, which one "
                "(read the dates briefly), then search once they have chosen.")
    headers: dict = {}  # the EHR seam needs no auth header
    params = {k: render_runtime(v, {**state.vars, **(var_over or {})})  # A5: the other clinic
              for k, v in (cfg.get("query_params") or {}).items()}
    if cfg["name"] == "book-appointment":  # ehr.py books on the calling number when use_calling_number=yes
        params["user_number"] = state.vars.get("user_number", "")
    timeout = aiohttp.ClientTimeout(total=(cfg.get("timeout_ms") or 120000) / 1000)
    try:
        text = await _http_send(cfg, params, headers, raw_args, timeout)
    except Exception as e:
        logger.warning("tool %s failed: %s", cfg["name"], e)
        if cfg["name"] == "book-appointment":
            # M2: a failed WRITE has an UNKNOWN outcome (the request may have
            # landed after we gave up). Never blind-retry a write.
            # A booking takes ~24s to become visible to appointment-search
            # [measured 2026-08-26]; verifying sooner reads "no appointment"
            # for one that exists and produces the duplicate M2 exists to stop.
            return ("OUTCOME UNKNOWN: the booking request did not return a result — the "
                    "appointment MAY already be created. Do NOT call book-appointment "
                    "again yet. A new booking takes about 30 seconds to show up, so "
                    "first stay with the caller for roughly half a minute — say you "
                    "are confirming with the scheduling system — and only THEN call "
                    "appointment-search. Only book again if no matching appointment "
                    "exists on the requested date after that wait.")
        return f"ERROR: backend call failed ({e.__class__.__name__}). Follow the BACKEND FAILURE RULE."
    # a PREFETCHED get-slots must not reach CALL STATE: the model read two of
    # its ten slots from there before the timeframe was even asked, and the
    # deterministic readout never got a turn (deployed build, 2026-09-22). Its
    # fields land when the model's own call is served (see _http_tool).
    if not (cfg["name"] == "get-slots" and prefetch):
        _apply_response_vars(cfg, text, state)
    if cfg["name"] == "get-slots":
        # O30: a new booking stays inside the horizon; a reschedule stays near its appointment
        here = getattr(getattr(context.session, "current_agent", None), "state_name", "")
        text = _compress_slots(text, state, None if here == "reschedule" else MAX_BOOK_AHEAD_DAYS)
    return text[:TOOL_RESULT_MAX_CHARS]


def _apply_response_vars(cfg: dict, text: str, state: "CallState") -> None:
    """Retell's response_variables: result fields -> CALL STATE."""
    if cfg["name"] == "get-slots":
        # I3b (L1 control 2026-09-26, book-ten-slots 0/3): the ten slotIdN/dateN
        # pairs landed in CALL STATE as "values already confirmed and saved" and
        # the model, told never to ask for a listed value, re-asked the time
        # instead of booking "Tuesday at ten". Nothing reads them from the state
        # (F13 and the freshness gate read the tool output / slot_times); the
        # model reads the newest output, which the mask never stubs.
        return
    mapping = cfg.get("response_variables") or {}
    if not mapping:
        return
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return
    applied = 0
    for var_name, fld in mapping.items():
        if fld in data and data[fld] is not None:
            state.vars[var_name] = data[fld]
            applied += 1
    if applied:
        _note_visible_lookup(cfg["name"], data, state)


def _note_visible_lookup(name: str, data: dict, state: "CallState") -> None:
    """A PREFETCHED lookup whose fields just landed in CALL STATE has been read:
    the model answers from CALL STATE ("ends in eight three zero three") without
    ever calling the tool, and the transfer gate then refused three transfers
    on the deployed build (2026-09-22, 'served=[]'). A not-found result stays
    unread — the recheck flow must run the tool for it."""
    if name not in PREFETCHABLE:
        return
    if str(data.get("patientSearchResult", "")).lower().replace("_", "") in ("patientnotfound", "notfound"):
        return
    ident = _identity_key(state.vars)
    if ident:
        state.lookups_served.add(f"{name}|{ident}")
        logger.info("%s result is in CALL STATE — counts as read", name)


def _tool_cfg(name: str) -> dict | None:
    for st in CONFIG["states"]:
        for t in (st.get("tools") or []):
            if t.get("type") == "custom" and t["name"] == name:
                return t
    return None


def _norm_dob(d) -> str:
    """One spelling for a date of birth: the model's own tool arguments carried
    the DOB in another format than CALL STATE, so the lookup it ran was parked
    under a key the transfer gate never matched (deployed build 2026-09-22:
    'served=[]' with a found chart)."""
    s = str(d or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d", "%B %d, %Y", "%B %d %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s.lower()


def _identity_key(vars: dict) -> str | None:
    f, l, d = vars.get("first_name"), vars.get("last_name"), vars.get("date_of_birth")
    return f"{str(f).strip()}|{str(l).strip()}|{_norm_dob(d)}".lower() if f and l and d else None


PREFETCHABLE = ("patient-search", "appointment-search")
WRITE_TOOLS = ("book-appointment", "cancel-appointment")
# S2 backstop. Dedup already collapses repeat reads, but get-slots stays uncached
# on purpose (a stale slot loops the caller into re-failing), so it needs a hard
# ceiling. 3 leaves room for a legitimate second clinic / second date.
TOOL_CALL_CAP = int(os.getenv("TOOL_CALL_CAP", "3"))


def _spoken_phone(digits) -> str:
    """'2815550142' -> 'two eight one, five five five, zero one four two' (last 10)."""
    d = re.sub(r"\D", "", str(digits))[-10:]
    return ", ".join(" ".join(_DIGIT_WORDS_SPOKEN[c] for c in part)
                     for part in (d[:3], d[3:6], d[6:]) if part)


_URGENT_RE = re.compile(r"\b(urgent|emergency|asap)\b", re.I)
_DECLINE_RE = re.compile(r"^\W*(no+|nope|nothing|nah|that'?s (it|all)|i'?m (good|fine|okay)|never ?mind)\b", re.I)
# P2.7 (RM_dmXYHyGQ7R2d): "Okay. Okay. Got it. Got it. Thank you. That's it." — the
# decline sits at the END of a real goodbye, so it is looked for anywhere too
_DECLINE_ANY_RE = re.compile(r"\b(that'?s (it|all|everything)|nothing( else)?|no,? thanks?|no,? thank you|"
                             r"not (required|needed|necessary)|no need|i'?m (good|fine|all set)|all set|"
                             r"never ?mind)\b", re.I)
# P2.7: a question ABOUT the clinic — answered with clinic_info, never a transfer or a message
_CLINIC_Q_RE = re.compile(r"\b(offer(ed|s)?|services?|treat|procedures?|who is the doctor|which doctor|"
                          r"doctor'?s name|hours|open on|located|locations?|address|insurance|accept|"
                          r"telephonic|telehealth|virtual|what (all )?(do|does|is) (you|the clinic))\b", re.I)
_RELAY_RE = re.compile(r"\b(call me|call (me )?back|tell (the|dr|doctor|him|her|them)|let (the|dr|doctor|them) know|"
                       r"ask (the|dr|doctor)|pass (it|this|that) on|leave a message)\b", re.I)
_FALLBACK_INSTRUCTION = (
    "TRANSFER UNAVAILABLE — you have JUST told the caller you will take a message and "
    "asked for the best callback number; do not repeat that. Give the office number "
    f"({_spoken_phone(OFFICE_PHONE)}) only if they ask for it or say it is urgent, and "
    "never twice. Now, ONE question per turn: (1) the best callback number: "
    "save_info(phoneNumber=<the 10 digits they say>) as soon as they say it — the "
    "number they are calling from counts if they choose it — it is read back for you; "
    "(2) ask what the message is, one line, and save_info(message_for_office=<their "
    "words>); (3) read the number and the message back together and get a yes; (4) say "
    "the office will get the message, and call end_call in that same turn; (5) if they "
    "decline to leave a number or a message, do not press them: wish them well and call "
    "end_call in that same turn. Never call transfer_to_front_desk again this call, and "
    "never say you are connecting or transferring anyone.")


def _sync_turn_text(state: "CallState", items) -> None:
    """turn_text spans every LLM pass of ONE caller turn (question in pass 1,
    tool call in pass 2 — corrected-dob-recheck 2026-09-21) and resets when a
    NEW user message arrives. Keyed on the newest user message's id, not a
    count: a handoff hands the next state a trimmed context, and counting
    reset the text mid-turn (item6h: turn_text='' at the transfer)."""
    key = ""
    for i in reversed(items):
        if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "user":
            key = getattr(i, "id", None) or (i.text_content or "")
            break
    if key and key != state.turn_user_key:
        logger.debug("turn_text reset: user key %s -> %s (had %r)", state.turn_user_key, key,
                     state.turn_text[-50:])
        state.turn_user_key, state.turn_text = key, ""
        state.turn_dests = []  # I10: a new caller turn may move again


def _user_msg_count(context: RunContext) -> int:
    return sum(1 for i in context.session.history.items
               if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "user")


def _phone_evidenced(context: RunContext, value) -> bool:
    """A phoneNumber may come from the caller's words (digits or digit words),
    the caller ID, or a tool result — never from the model (voice_transfer_fallback
    2026-09-21 saved a number nobody had said)."""
    digits = re.sub(r"\D", "", str(value))[-10:]
    if len(digits) < 10:
        return False
    state: CallState = context.session.userdata
    for cid in (state.from_number, state.vars.get("user_number")):
        if re.sub(r"\D", "", str(cid or ""))[-10:] == digits:
            return True
    if _digits_read_aloud(_history_text(context, "user"), digits):
        return True
    outs = "".join(re.sub(r"\D", "", str(getattr(i, "output", "") or ""))
                   for i in context.session.history.items
                   if getattr(i, "type", "") == "function_call_output")
    return digits in outs


_PROMISED_RELAY_RE = re.compile(
    r"\b(pass(ed)? (this|that|it|your|the)|let (the (front desk|office|team)|them) know|"
    r"will (follow up|get back to you|call you back|reach out))\b", re.I)


def _fallback_missing(context: RunContext) -> str:
    """What the transfer-fallback message still lacks, or '' when complete:
    a saved callback number that was read back aloud, and a saved message."""
    state: CallState = context.session.userdata
    num = re.sub(r"\D", "", str(state.vars.get("phoneNumber") or ""))
    missing = []
    if len(num) < 10:
        missing.append("a 10-digit callback number (save_info phoneNumber)")
    elif not _digits_read_aloud(_history_text(context, "assistant"), num):
        missing.append("the callback number read back to the caller as digits")
    if not str(state.vars.get("message_for_office") or "").strip():
        missing.append("the caller's message (save_info message_for_office)")
    return "; ".join(missing)


def _book_outcome(result: str) -> str:
    """bookOutcome from a book-appointment result string: the LK workflow's
    taxonomy (slot_unavailable/rejected/auth/transient), 'success', or
    'unknown' for anything else (M2 text, legacy bodies, timeouts)."""
    try:
        d = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return "unknown"
    if not isinstance(d, dict):
        return "unknown"
    if d.get("status") == "success":
        return "success"
    return str(d.get("bookOutcome") or "unknown")


def _appt_when(state: "CallState", appt_id) -> str:
    """'October 29th at 4:00pm' for an id on this call's appointment list (no year)."""
    for a in state.vars.get("appointments") or []:
        if isinstance(a, dict) and a.get("id") == appt_id:
            return re.sub(r",\s*\d{4}", "", str(a.get("datetime") or ""))
    return ""


def _note_for_office(state: "CallState", text: str) -> None:
    """A note code owes the office (B1/B3). Saved to the EHR at call end
    (post_call.save_office_message)."""
    cur = str(state.vars.get("message_for_office") or "").strip()
    if text not in cur:
        state.vars["message_for_office"] = f"{cur} {text}".strip()
    logger.info("office note: %s", text)


def _alternate_slot_blocked(state: "CallState", raw_args: dict, here: str = "") -> str:
    """'' when a second book-appointment may go out, else the reason not.
    P2.7 (owner Q4, RM_dmXYHyGQ7R2d): after a successful booking, ONE more is
    allowed only while rescheduling (moving the appointment just made, or another
    one) — never the same slot, never a third booking."""
    prev = _book_outcome(state.writes.get("book-appointment", ""))
    sid = str((raw_args or {}).get("slot_id") or state.vars.get("slot_id") or "")
    if prev == "success":
        if here != "reschedule":
            return "the booking already succeeded"
        if state.book_attempts >= 2:
            return "two bookings is the limit for one call"
        if not sid or sid in state.book_slots_tried:
            return "that is the slot already booked"
        return ""
    if prev != "slot_unavailable":
        return f"previous outcome was {prev}, which must never be retried"
    if state.book_attempts >= 2:
        return "two booking attempts is the limit"
    if not sid or sid in state.book_slots_tried:
        return "same slot as the failed attempt"
    return ""


def _unconsumed_lookup(state: "CallState") -> str | None:
    """A patient-search for the current identity that the model has not read —
    completed OR still in flight. Item 3 (tm2): after the caller corrected their
    DOB the prefetch ran and found nothing wrong — the model never called the
    tool, set record_recheck_done=yes and transferred an existing patient. In
    flight counts too: the transfer fired in the same turn as the correction,
    2 s before the prefetch landed (corrected-dob-recheck 2026-09-21, 2/3). The
    model is sent to patient-search, which waits on the prefetch under its own
    speech cover — nothing here blocks."""
    ident = _identity_key(state.vars)
    key = f"patient-search|{ident}" if ident else None
    task = state.lookups.get(key) if key else None
    if task is not None and key not in state.lookups_served:
        return key
    return None


def _dob_correction_pending(context: RunContext, saved_dob) -> str:
    """The caller's latest words carry a birth year other than the saved one —
    a correction the model has not saved yet (corrected-dob-recheck 2026-09-21:
    on "it's nineteen twenty, not seventy" the model marked the recheck done and
    transferred with 1970 still on file). '' when nothing is pending. Restating
    the saved year is not a correction, even when a shorter year is a substring
    of it ("nineteen twenty five" contains "nineteen twenty")."""
    m = re.match(r"^(\d{4})-", str(saved_dob or ""))
    if not m:
        return ""
    last = _last_user_text(context)
    saved_year = int(m.group(1))
    if re.search(_year_forms(saved_year), last, re.I):
        return ""
    for y in range(1900, datetime.now(TZ).year + 1):
        if y != saved_year and re.search(_year_forms(y), last, re.I):
            return (f"REFUSED: the caller just gave a different birth year ({y}) from the "
                    f"saved {saved_dob}. Save the corrected date_of_birth (read it back, get "
                    "a yes), run patient-search with it, and only then transfer or mark "
                    "the recheck done.")
    return ""


_LOOKUP_PENDING = (
    "REFUSED: patient-search for the CURRENT name and date of birth is already "
    "running or done and you have not read its result — the details changed "
    "since the last lookup. Call patient-search now (it returns as soon as the "
    "lookup completes), act on what it says, and only then transfer or mark the "
    "recheck done.")


def _prefetch(name: str, context: RunContext) -> None:
    """Both eCW reads are slow (patient-search 8-10s, appointment-search 12-22s
    [measured 2026-08-26]) and both sit on a caller's critical path. Start one
    the moment name+DOB are known so it runs behind the next question instead of
    in front of the caller. Identity-keyed and in memory only."""
    state: CallState = context.session.userdata
    if name == "appointment-search" and state.writes:
        # P2.6a (RM_dmXYHyGQ7R2d exec 47219): a save after the cancel re-fired this
        # prefetch; it held eCW for 38 s and timed out after the call ended. After
        # a write the list is kept in code; an explicit search still runs.
        return
    ident = _identity_key(state.vars)
    key = f"{name}|{ident}" if ident else None
    if not key or key in state.lookups:
        return
    cfg = _tool_cfg(name)
    if cfg is None:
        return
    body = {"first_name": state.vars["first_name"], "last_name": state.vars["last_name"],
            "dob": state.vars["date_of_birth"]}
    logger.info("prefetching %s", name)
    state.lookups[key] = asyncio.create_task(_http_call(cfg, body, context, prefetch=True))


# U5 / invariant 4: warm ONE eCW read per caller, never two. The
# appointment-search bundle already carries the patient id, so once the caller
# is on the cancel/reschedule path patient-search is a redundant 8-10s trip to
# a shared, easily-saturated upstream (the reference scale plan §7).
APPT_FIRST_STATES = {"cancel", "reschedule"}


def _prefetch_for_state(state_name: str, context: RunContext) -> None:
    _prefetch("appointment-search" if state_name in APPT_FIRST_STATES
              else "patient-search", context)


# W6 (the reference scale plan §14.5.2): in call5 the clinic+timeframe were saved 7.6s
# before the model got around to dispatching get-slots — under W1's forcing.
# Dispatch it in code the moment the slot-search params land, exactly like the
# patient-search prefetch; the model's own call is served from the in-flight
# task. Keyed on the args that determine the result — a different clinic, date
# or visit type is a different key and goes upstream as before. One slot, one
# serve, 45s TTL: this overlaps a dispatch with the current turn, it is not a
# cache across the call.
SLOTS_PREFETCH_TTL_S = 45.0



def _slot_search_key(v: dict) -> str:
    """Everything that decides a get-slots answer (the query params come from vars)."""
    return "|".join(str(v.get(k) or "") for k in (
        "desired_appointment_location", "slot_search_from", "slot_search_specific_date",
        "desired_appointment_day", "desired_appointment_part_of_day", "patient_type"))

def _slots_key(loc, when, ptype) -> str:
    return f"{(loc or '').strip()}|{(when or '').strip()}|{(ptype or '').strip()}"


def _slots_args(v: dict) -> dict:
    # mirrors the model's own get-slots call shape (config.json params)
    return {"firstName": v.get("first_name", ""), "lastName": v.get("last_name", ""),
            "dateOfBirth": v.get("date_of_birth", ""),
            "phoneNumber": v.get("user_number", ""),
            "type": v.get("patient_type", ""),
            "actorLocation": v.get("desired_appointment_location", ""),
            "preferredDateTime": (v.get("slot_search_specific_date")
                                  or v.get("slot_search_from") or "")}


def _prefetch_slots(context: RunContext) -> None:
    state: CallState = context.session.userdata
    v = state.vars
    if not all(v.get(k) for k in TOOL_REQUIRED_VARS["get-slots"]):
        return
    cfg = _tool_cfg("get-slots")
    if cfg is None:
        return
    # C2: never dispatch a search the gate would refuse. The prefetch result is
    # served back to the model's own later call, so a refusal captured here
    # would be replayed AFTER the clinic question was answered — and it would
    # burn the one-dispatch-per-call budget on nothing.
    if not _clinic_offered(context) or _reschedule_pick_missing(context, state):
        return
    args = _slots_args(v)
    key = _slots_key(args["actorLocation"], args["preferredDateTime"], args["type"])
    if state.slots_prefetch is not None and state.slots_prefetch[0] == key \
            and time.monotonic() - state.slots_prefetch[2] < SLOTS_PREFETCH_TTL_S:
        return  # same search already running/fresh
    if state.slots_prefetches >= 1:
        return  # one dispatch per call — refinements are the model's own calls
    state.slots_prefetches += 1
    logger.info("prefetching get-slots (%s)", key)
    state.slots_prefetch = (key, asyncio.create_task(
        _http_call(cfg, args, context, prefetch=True)), time.monotonic())


def _prefetch_alt_slots(context, loc_code: str) -> None:
    """A5 (RM_egQgEbPpT6bP): code offered "Would Katy work instead?" and the caller's
    "Yeah." then waited 9 s (save_info at TTFT 4.1 s, then the search). The other
    clinic's search starts while the offer is spoken; the model's call is served
    from it. Once per call, same timeframe, same gates as any prefetch."""
    state: CallState = context.session.userdata
    cfg = _tool_cfg("get-slots")
    if cfg is None or state.alt_prefetched or not _clinic_offered(context) \
            or _reschedule_pick_missing(context, state):
        return
    v = {**state.vars, "desired_appointment_location": loc_code}
    if not all(v.get(k) for k in TOOL_REQUIRED_VARS["get-slots"]):
        return
    state.alt_prefetched = True
    args = _slots_args(v)
    key = _slots_key(args["actorLocation"], args["preferredDateTime"], args["type"])
    logger.info("A5: prefetching the other clinic (%s)", key)
    state.slots_prefetch = (key, asyncio.create_task(_http_call(
        cfg, args, context, prefetch=True, var_over={"desired_appointment_location": loc_code})),
        time.monotonic())


async def _http_tool(cfg: dict, raw_args: dict, context: RunContext) -> str:
    """A prefetchable read is served from its in-flight/completed task; every
    other tool goes straight out."""
    name = cfg["name"]
    state: CallState = context.session.userdata
    # S1: one attempt per write, per call. Hand the model the previous outcome
    # rather than a bare refusal — a silent no-op just makes it try again.
    # Item 5 (F8): the ONE exception is a booking that Healow DEFINITIVELY
    # rejected as slot_unavailable — a different slot is a different write,
    # not a retry, and refusing it left J3's caller with "would you like ten
    # thirty?" followed by "that did not go through" (S1 blocked the alternate
    # it had just offered). Hard cap two booking writes per call; unknown /
    # transient / auth / rejected outcomes are never retried.
    if name == "appointment-search" and state.rebooked_in_reschedule \
            and getattr(getattr(context.session, "current_agent", None), "state_name", "") == "reschedule":
        # Owner Q3 in code (L1 reschedule-own-booking 2026-09-30): after the new
        # booking succeeded the model re-read the list, eCW had not caught up, and it
        # told the caller the old time "remains" and filed a note — the stale re-read
        # the owner removed. The list already in hand holds the OLD appointment.
        logger.info("P2.6b: appointment-search not re-run after the reschedule booking")
        # L1 2026-09-30 (two on file): told only "the OLD appointment", the model gave
        # up ("I cannot complete that change") — name the one the caller picked
        picked = _picked_appts(context, state)
        old = next((a for a in _appointments_on_file(state) if len(picked) == 1 and a["id"] == picked[0]), None)
        which = (f"The OLD appointment is {old.get('datetime')}: save_info(appointment_id='{old['id']}')"
                 if old else "save_info(appointment_id of the OLD appointment)")
        return ("NOT RUN (this is not a failure): the new appointment IS booked — book-appointment "
                "returned success. Do not search again. Use the appointment list you already have. "
                f"{which} and call cancel-appointment now, then confirm both in one line.")
    if name in WRITE_TOOLS and state.writes_inflight:
        # P2.1c: parallel calls may carry two writes in one response (the S5 shape:
        # book-appointment x2 in one turn) — one write at a time, always
        logger.warning("REFUSED %s — another write is still running (%s)", name, state.writes_inflight)
        return json.dumps({"refused": "write_in_flight",
                           "message": f"{name} did NOT run: another change is still in progress. "
                                      "Wait for its result before anything else."})
    if name in WRITE_TOOLS and name in state.writes:
        here = getattr(getattr(context.session, "current_agent", None), "state_name", "")
        why = _alternate_slot_blocked(state, raw_args, here) if name == "book-appointment" else \
            "already attempted this call"
        if why:
            logger.warning("REFUSED repeat %s — %s", name, why)
            if name == "cancel-appointment" and "success" in str(state.writes[name]):
                # B1 (RM_egQgEbPpT6bP, owner 2026-09-30: one cancel per call): "cancel all
                # four" got one cancel and "The office will handle it" with no message
                # saved. The rest go to the office as a note, and the line says so.
                when = _appt_when(state, (raw_args or {}).get("appointment_id"))
                _note_for_office(state, f"Caller also asked to cancel the appointment on {when or 'another date'}.")
                return json.dumps({
                    "refused": "one_cancel_per_call",
                    "message": ("cancel-appointment did NOT run: only one appointment can be cancelled "
                                "per call. A note for the office to cancel it IS saved. Say exactly, as "
                                "your whole turn: \"I can only cancel one appointment per call, so I've "
                                "left a note for the office to cancel "
                                f"{'your appointment on ' + when if when else 'the other one'}. "
                                "Anything else?\""),
                })
            # P2.7 (RM_dmXYHyGQ7R2d): the refused second booking was followed by "One
            # moment while I make sure that's locked in" and two re-reads — the caller
            # heard a lookup for a booking that never went out. One plain line instead.
            return json.dumps({
                "refused": "already_attempted",
                "message": (f"{name} did NOT run ({why}). Nothing was changed. Say plainly, "
                            "as your whole turn, that you can't make that change on this call, "
                            "and offer to take a message for the office. Never say the office "
                            "will handle it unless a message is saved. Never say you are "
                            "checking, confirming or locking anything in."),
                "previous_result": state.writes[name],
            })
        logger.info("book-appointment: alternate slot after slot_unavailable — one more write allowed")
    _implicit_save(cfg, raw_args, context)
    if name == "cancel-appointment":
        # I3: the value the backend writes is the SAVED appointment_id; check it once more
        # right before the one write that has no undo
        ok, why = _appt_choice_ok(context, state, state.vars.get("appointment_id"))
        if not ok:
            logger.info("I3: refused cancel-appointment — %s", why[:90])
            return why + " The cancel did not run."
    # F2 for READS too: the model called patient-search with dob=2026-09-21
    # (today) before the caller had given a date of birth (deployed build,
    # 2026-09-22) — a wasted 5 s lookup parked under a bogus identity that then
    # blocked the transfer gate. A lookup's DOB needs the same caller evidence
    # as a saved one.
    if name in PREFETCHABLE and (raw_args or {}).get("dob"):
        ok, why = _dob_evidenced(context, _norm_dob(raw_args["dob"]))
        if not ok:
            logger.info("provenance: refused %s — dob %r not evidenced", name, raw_args["dob"])
            return why.replace("REFUSED date_of_birth", f"REFUSED {name}") + \
                " The lookup did not run."
    t0 = time.monotonic()
    state.tools_in_flight += 1  # suppresses the idle watchdog; this wait is owned
    if name in WRITE_TOOLS:
        state.writes_inflight.add(name)  # no await since the in-flight gate above
    filler, acked, key, hold = None, False, None, None
    try:
        if name in PREFETCHABLE:
            ident = _identity_key(state.vars)
            key = f"{name}|{ident}" if ident else None
            task = state.lookups.get(key) if key else None
            if task is not None:
                if not task.done():  # prefetch hid some of it, not all
                    acked = True  # I12: no duration claim for a wait already under way
                    filler = asyncio.create_task(_fill_wait(context, cfg, line=_PULLING_UP))
                    hold = _hold_start(state)
                try:
                    res = await task
                    state.lookups_served.add(key)
                    logger.info("%s served from prefetch (%s)", name, key)
                    return res
                except Exception as e:
                    logger.warning("prefetched %s failed (%s); retrying inline", name, e)
                    state.lookups.pop(key, None)
                    if filler is not None:
                        filler.cancel()
                        filler = None
        if name == "get-slots" and state.slots_prefetch is not None:
            pkey, task, pt0 = state.slots_prefetch
            want = _slots_key((raw_args or {}).get("actorLocation"),
                              (raw_args or {}).get("preferredDateTime"),
                              (raw_args or {}).get("type"))
            if pkey == want and time.monotonic() - pt0 < SLOTS_PREFETCH_TTL_S:
                # W6: served once, then gone — never a cache (stale-slot rule)
                state.slots_prefetch = None
                if not task.done():
                    acked = True
                    # P2.7: a slot search says so ("pull that up" was for records)
                    filler = asyncio.create_task(_fill_wait(context, cfg, line=ACK["get-slots"]))
                    hold = _hold_start(state)
                try:
                    res = await task
                    _apply_response_vars(cfg, res, state)  # the prefetch kept them out of CALL STATE
                    if not res.startswith(("ERROR", "{\"refused", "REFUSED", "NOT RUN")):
                        # L1 no-slots 2026-09-30: a served prefetch was never recorded, so the
                        # model's repeat of the same Katy search went upstream again
                        state.slot_searches[_slot_search_key(state.vars)] = res
                    return res
                except Exception as e:
                    logger.warning("prefetched get-slots failed (%s); retrying inline", e)
                    if filler is not None:
                        filler.cancel()
                        filler = None
        if name == "book-appointment":
            # exact-slot idempotency: the guard downstream can only match on the
            # time if we send it, and the slot->time map is ours from get-slots.
            state.vars["slot_datetime"] = state.slot_times.get(state.vars.get("slot_id", ""), "")
            # I3: the booking date is the slot's, not the model's
            iso = _iso_from_slot_date(state.vars["slot_datetime"])
            if iso:
                state.vars["desired_appointment_date"] = iso
        if name == "get-slots":
            # RM_9nYBt4sL2mE8: two identical Katy searches burned the 3-search cap, so
            # the caller's switch to Sugar Land was refused and the call dead-ended.
            # The same search is answered from this call's own result, uncounted.
            skey = _slot_search_key(state.vars)
            prev = state.slot_searches.get(skey)
            if prev is not None:
                logger.info("get-slots: same search as before (%s) — answered from this call", skey)
                if '"totalSlots": 0' in prev or "no_slots_found" in prev:
                    loc = _tenant_loc_name(state.vars.get("desired_appointment_location", "")) or "that clinic"
                    return (f"SAME SEARCH, already done: {loc} has no openings for that timeframe — "
                            "searching again changes nothing. Tell the caller plainly, and offer the "
                            "other clinic or a message for the office.")
                _compress_slots(prev, state)  # its slot ids become the live ones again
                return prev
        # Past this point the request really does leave for eCW, so this is what
        # the cap governs — a dedup hit above costs the upstream nothing and must
        # not consume the budget.
        n = state.tool_calls.get(name, 0) + 1
        state.tool_calls[name] = n
        cap = TOOL_CALL_CAP + (2 if name == "get-slots" else 0)  # distinct searches: room to switch clinic
        if n > cap:
            logger.warning("REFUSED %s upstream call #%d — over the per-call cap of %d",
                           name, n, cap)
            return json.dumps({
                "refused": "call_cap_exceeded",
                "message": (f"{name} has already gone out {n - 1} times in this call, "
                            "which is the limit. Do not call it again. Use what you "
                            "already have, or offer the front desk."),
            })
        filler = asyncio.create_task(_fill_wait(context, None if acked else cfg))
        if hold is None:
            hold = _hold_start(state)
        result = await _http_call(cfg, raw_args, context)
        if result.startswith(("NOT RUN", "REFUSED")):
            # G1: stopped by a gate in _http_call, before eCW — not the one write and
            # not the cap. Recorded as a write, the retry after "is the patient male or
            # female?" (or after C1's name check) was refused as a repeat.
            state.tool_calls[name] = n - 1
            return result
        if name in WRITE_TOOLS:
            # recorded on success AND failure: failure is exactly the case where
            # the outcome is unknown and a retry is most dangerous
            state.writes[name] = result
            if name == "cancel-appointment" and _book_outcome(state.writes.get("book-appointment", "")) \
                    == "success" and '"success"' not in result:
                # P2.7: a reschedule whose new booking went through but whose old
                # appointment would not cancel — a defined outcome, never a retry
                logger.warning("RESCHEDULE_PARTIAL: new booking made, old cancel failed: %s", result[:120])
                result += ("\nRESCHEDULE PARTIAL: the NEW appointment IS booked; the OLD one could "
                           "not be cancelled. Say exactly: \"Your new time is booked. I couldn't "
                           "remove the old one, so I've noted it for the office.\" Then "
                           "save_info(message_for_office='Please cancel the old appointment being "
                           "replaced') and do not retry the cancel.")
            elif name == "cancel-appointment" and '"success"' in result:
                # P2.6a: the list is corrected in code, never re-read (eCW lags ~25 s)
                aid = str(state.vars.get("appointment_id") or "")
                appts = state.vars.get("appointments")
                if aid and isinstance(appts, list):
                    state.vars["appointments"] = [a for a in appts if not (isinstance(a, dict) and a.get("id") == aid)]
            if name == "book-appointment":
                state.book_attempts += 1
                if _book_outcome(result) == "success":
                    state.booked_this_call = state.slot_times.get(
                        str((raw_args or {}).get("slot_id") or state.vars.get("slot_id") or ""), "")
                if _book_outcome(result) == "success" and getattr(getattr(
                        context.session, "current_agent", None), "state_name", "") == "reschedule":
                    state.rebooked_in_reschedule = True
                state.book_slots_tried.add(str((raw_args or {}).get("slot_id") or state.vars.get("slot_id") or ""))
            # the appointment list just changed, so any cached copy is stale
            for k in [k for k in state.lookups if k.startswith("appointment-search|")]:
                state.lookups.pop(k, None)
            state.slots_prefetch = None  # W6: the schedule just changed too
        elif name == "get-slots" and not result.startswith(("ERROR", "{\"refused")):
            state.slot_searches[_slot_search_key(state.vars)] = result
        elif name in PREFETCHABLE:
            # S2: an INLINE read never wrote its result back, so the next
            # identical read re-hit eCW — measured patient-search x16 in one
            # call. Park a completed future under the same key _prefetch uses,
            # so the next call is served from memory. get-slots is deliberately
            # not PREFETCHABLE and so never lands here.
            # Key it from the CALL's own identity too: the model emits
            # save_info(date_of_birth) and patient-search in one output, the
            # framework runs them concurrently, and this read can start before
            # the DOB is in vars — the save's prefetch then sat "unread" and
            # refused four transfers on the deployed build (L3, 2026-09-22).
            b = raw_args or {}
            ident_args = _identity_key({"first_name": b.get("first_name"),
                                        "last_name": b.get("last_name"),
                                        "date_of_birth": b.get("dob")})
            for k in {key, f"{name}|{ident_args}" if ident_args else None} - {None}:
                fut = asyncio.get_running_loop().create_future()
                fut.set_result(result)
                state.lookups[k] = fut
                state.lookups_served.add(k)
            logger.info("%s ran inline; parked under %s", name, sorted(state.lookups_served)[-2:])
        return result
    finally:
        if filler is not None:
            filler.cancel()
        if hold is not None:
            hold.stop()
        # I12: speech still queued behind the result must never play after it
        current = getattr(context.session, "current_speech", None)
        for h in state.tool_speech:
            try:
                if not h.done() and h is not current:
                    h.interrupt()
            except Exception:  # an uninterruptible handle: let it play
                pass
        state.tool_speech.clear()
        state.tools_in_flight -= 1
        state.writes_inflight.discard(name)
        extra = {"timings": state.slot_timings} if name == "get-slots" and state.slot_timings else {}
        state.metrics.tool_done(name, t0, time.monotonic(), **extra)


# I3 (RM_MzqYaJRSdznr 2026-09-25): appointment_id had no gate. The model saved
# the Oct 5 3:30 pm id while the caller said "March twenty fourth" — the list
# it copied from was masked to "[result recorded]" after three assistant turns,
# dropped at every handoff and cut to 120 chars in CALL STATE, so it copied the
# one id it could still see. The id must be one the appointment list returned
# THIS call, and its month/day must be in the caller's own words (or in a
# readback the caller answered yes to) — the _dob_evidenced technique; the
# agent's own list readout names every date, so assistant text alone is no
# evidence. ponytail: whole-call user text and month/day only — two same-day
# appointments need the time to tell apart; scope to "since the list" if a
# false pass ever shows up.
_APPT_LIST_DATE_RE = re.compile(r"^\s*(\w+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", re.I)


def _appointments_on_file(state: "CallState") -> list:
    appts = state.vars.get("appointments") or []
    if isinstance(appts, str):
        try:
            appts = json.loads(appts)
        except (json.JSONDecodeError, TypeError):
            appts = []
    return [a for a in appts if isinstance(a, dict) and a.get("id")]


def _appt_choice_ok(context: RunContext, state: "CallState", aid) -> tuple:
    entry = next((a for a in _appointments_on_file(state) if str(a["id"]) == str(aid or "")), None)
    if entry is None:
        return False, ("REFUSED appointment_id: that is not an id from this call's appointment "
                       "list. Read the list back and save the id of the entry the caller confirmed.")
    m = _APPT_LIST_DATE_RE.match(str(entry.get("datetime") or ""))
    if not m or m.group(1).lower() not in _MONTHS:
        return True, ""  # ponytail: an unparseable date cannot be checked; the id itself was
    month, day = m.group(1).lower(), int(m.group(2))
    day_re = (rf"(?:{day}(?:st|nd|rd|th)?|{_ORDINAL_WORDS.get(day, str(day)).replace('-', '[ -]?')}"
              rf"|{_two_words(day)})")
    pat = re.compile(rf"\b{month}\b.{{0,40}}\b{day_re}\b|\b{day_re}\b.{{0,20}}\b{month}\b", re.I)
    if pat.search(_history_text(context, "user")):
        return True, ""
    if _AFFIRM_RE.search(_reply_to(context, pat)):
        return True, ""
    return False, (f"REFUSED appointment_id: the caller has not chosen that appointment — read it "
                   f"back (\"{entry.get('datetime')}\") and get a yes, then save its id.")


def _staff_line(state: "CallState", ids, here: str) -> str:
    """B3 (owner 2026-09-30): an appointment the clinic marks staffManaged is the
    office's — noted for them, never changed by the agent. The line to say, or ''."""
    entries = [a for a in _appointments_on_file(state) if a["id"] in set(map(str, ids))]
    if not entries or any(str(a.get("staffManaged") or "").lower() != "yes" for a in entries):
        return ""
    verb = "move" if here == "reschedule" else "cancel"
    for a in entries:
        _note_for_office(state, f"Caller asked to {verb} the staff-managed appointment on "
                                f"{_appt_when(state, a['id'])}.")
    return f"That visit is managed by our office staff, so I've left them a note to {verb} it."


def _picked_appts(context: RunContext, state: "CallState") -> list:
    """The appointments the caller has picked (their words, or a yes to a readback)."""
    appts = _appointments_on_file(state)
    if len(appts) == 1:
        return [appts[0]["id"]]
    return [a["id"] for a in appts if _appt_choice_ok(context, state, a["id"])[0]]


def _reschedule_pick_missing(context: RunContext, state: "CallState") -> bool:
    """A2 (RM_egQgEbPpT6bP): in reschedule with several appointments, no slot search
    until the caller has picked one — "I meant October sixth" (none on the 6th)
    went straight to a one-day search and the moving appointment was never settled."""
    here = getattr(getattr(context.session, "current_agent", None), "state_name", "")
    appts = _appointments_on_file(state)
    if here != "reschedule" or len(appts) < 2 or state.vars.get("appointment_id"):
        return False
    return not any(_appt_choice_ok(context, state, a["id"])[0] for a in appts)


_SLOT_ISO_RE = re.compile(r"(\w+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", re.I)


def _iso_from_slot_date(text) -> str:
    """'Tuesday, March 30th, 2027 at 9:45am' -> '2027-03-30'; '' when there is no year."""
    m = _SLOT_ISO_RE.search(str(text or ""))
    if not m or m.group(1).lower() not in _MONTHS:
        return ""
    return f"{m.group(3)}-{_MONTHS.index(m.group(1).lower()) + 1:02d}-{int(m.group(2)):02d}"


def _gate_and_save(context: RunContext, here: str, raw_args: dict) -> tuple:
    """The provenance gates (F2/F3/F7, items 3/4/6) and the save itself, shared by
    save_info and by a backend tool carrying its own values (F / F-012). Returns
    (saved field names, REFUSED strings); refused fields are dropped, the rest saved."""
    state: CallState = context.session.userdata
    args = dict(raw_args or {})
    refused = []
    # provenance (F2/F3/F7): drop the unevidenced field, keep the rest
    if args.get("date_of_birth"):
        ok, why = _dob_evidenced(context, args["date_of_birth"])
        if not ok:
            refused.append(why)
            args.pop("date_of_birth")
    # cancel/reschedule know the clinic from the appointment list;
    # everywhere else the caller must have named it (GHQ saved 744
    # into 30s of silence)
    _locs = _tenant_locations()
    _valid_codes = {c for c, _ in _locs}
    if args.get("desired_appointment_location") in _valid_codes \
            and here not in APPT_FIRST_STATES \
            and len(_locs) > 1 \
            and not _tenant_clinic_re().search(_history_text(context, "user")):
        q_ask = _tenant_clinic_question() or "Which location works better for you?"
        refused.append(f"REFUSED desired_appointment_location: the caller has not "
                       f"named a clinic. Ask, as your whole turn: \"{q_ask}\" and save only "
                       f"what they answer ({_tenant_loc_pairs_str()}).")
        args.pop("desired_appointment_location")
    if args.get("patient_type") in ("NP", "F/U"):
        ok, why = _patient_type_evidenced(context, args["patient_type"])
        if not ok:
            refused.append(why)
            args.pop("patient_type")
    # I6 (RM_MzqYaJRSdznr 2026-09-25): gender reaches the FHIR Patient on a
    # booking. The prompt told the model to guess it from the first name; it
    # guessed 'female' for a caller who had refused a name. Dropped silently —
    # it was never the caller's to confirm — unless they said it themselves.
    if args.get("gender") and not _GENDER_RE.search(_history_text(context, "user")):
        logger.info("I6: dropped gender=%r — the caller never said it", args["gender"])
        args.pop("gender")
    # Item 3: the recheck is not "done" while its corrected lookup sits unread
    if args.get("record_recheck_done") == "yes":
        new_dob = args.get("date_of_birth")
        if new_dob and new_dob != state.vars.get("date_of_birth"):
            # the corrected date is being saved in this very call: its
            # lookup has not run yet, so the recheck cannot be done
            why = ("the date of birth just changed — run patient-search with the "
                   "corrected details, act on the result, then mark the recheck done.")
        else:
            why = (_unconsumed_lookup(state) and _LOOKUP_PENDING) or \
                _dob_correction_pending(context, state.vars.get("date_of_birth")) or \
                (_solicits(state.turn_text) and "you asked the caller a question in this "
                 "same turn — wait for their answer before marking the recheck done.")
        if why:
            refused.append("REFUSED record_recheck_done: " + why)
            args.pop("record_recheck_done")
    # Item 4: SLOT FRESHNESS in code — only ids from the most recent
    # get-slots result may be saved (a dead id books nothing, or the
    # wrong thing; Healow ids are per-query handles)
    if args.get("slot_id") and state.slot_times and args["slot_id"] not in state.slot_times:
        refused.append("REFUSED slot_id: that slot is not in the MOST RECENT get-slots "
                       "result, so it is dead. Offer only the times from the latest "
                       "result, or run get-slots again — never book an old one.")
        args.pop("slot_id")
    if args.get("appointment_id"):  # I3: an id from THIS call's list, for the date the caller chose
        ok, why = _appt_choice_ok(context, state, args["appointment_id"])
        if not ok:
            refused.append(why)
            args.pop("appointment_id")
        elif staff := _staff_line(state, [args["appointment_id"]], here):
            refused.append("REFUSED appointment_id: that visit is managed by the office staff and "
                           "cannot be changed on this call. A note for the office IS saved. Say "
                           f"exactly: \"{staff}\" then ask if there is anything else.")
            args.pop("appointment_id")
    last_user = _last_text(context, "user")
    if args.get("message_for_office") and _CLINIC_Q_RE.search(last_user) \
            and not _RELAY_RE.search(last_user):
        # P2.7 (RM_dmXYHyGQ7R2d): "Can you list what clinic services are there?" was
        # saved as the office message — a question to US is answered, not relayed
        refused.append("REFUSED message_for_office: the caller asked YOU a question about the "
                       "clinic; that is not a message. Answer it with clinic_info.")
        args.pop("message_for_office")
    if args.get("message_for_office") and state.transfer_fallback \
            and _user_msg_count(context) <= state.fallback_user_msgs:
        # transfer-fallback 2026-09-21 run 2: "Caller requests to speak with
        # the front desk" saved as the message before the caller said one
        refused.append("REFUSED message_for_office: the caller has not given a message "
                       "since you offered to take one. Ask, as your whole turn: \"What "
                       "message would you like me to pass to the office?\" and save "
                       "their words.")
        args.pop("message_for_office")
    # O30 (owner 2026-09-30): a new booking is never searched more than
    # MAX_BOOK_AHEAD_DAYS out; a reschedule stays near its existing appointment
    limit = datetime.now(TZ).date() + timedelta(days=MAX_BOOK_AHEAD_DAYS)
    for f in ("slot_search_from", "slot_search_specific_date") if here != "reschedule" else ():
        m = re.search(r"\d{4}-\d{2}-\d{2}", str(args.get(f) or ""))
        try:
            too_far = bool(m) and date.fromisoformat(m.group(0)) > limit
        except ValueError:
            too_far = False
        if too_far:
            refused.append(f"REFUSED {f}: that is more than {MAX_BOOK_AHEAD_DAYS} days out, and we "
                           f"only book up to {MAX_BOOK_AHEAD_DAYS} days ahead. Say, as your whole turn: "
                           f"\"I can book up to about {MAX_BOOK_AHEAD_DAYS} days ahead — would something "
                           f"before {limit:%B} {_ORDINAL_WORDS[limit.day]} work?\" and save only what "
                           "they answer.")
            args.pop(f)
    if args.get("phoneNumber") and not _phone_evidenced(context, args["phoneNumber"]):
        refused.append("REFUSED phoneNumber: the caller has not said that number. Ask, "
                       "as your whole turn: \"What's the best number to reach you?\" "
                       "and save the digits they say — or the number they are calling "
                       "from, if they choose it.")
        args.pop("phoneNumber")
    if refused:
        logger.info("provenance: refused %s in %s",
                    [r.split(":")[0].replace("REFUSED ", "") for r in refused], here)
    saved = [k for k, v in args.items() if v not in (None, "")]
    for k in saved:
        state.vars[k] = args[k]
    return saved, refused


_ARG_TO_VAR = {"firstName": "first_name", "lastName": "last_name", "dateOfBirth": "date_of_birth",
               "type": "patient_type", "actorLocation": "desired_appointment_location",
               "first_name": "first_name", "last_name": "last_name", "dob": "date_of_birth",
               "slot_id": "slot_id", "appointment_id": "appointment_id", "appointmentId": "appointment_id",
               "preferredDateTime": "slot_search_from"}
# P2.1a: values a backend call may CHANGE (not only fill): with save_info and the tool
# now in one response, a tool listed first must still search the clinic/dates it names
# claims whose gate must run again even when the value is unchanged (P2.1b)
_RECHECKED_ON_SAVE = {"record_recheck_done", "chart_confirmed", "name_status", "appointment_id",
                      "slot_id", "message_for_office", "phoneNumber"}
_CARRIED_VARS = {"desired_appointment_location", "slot_search_from", "slot_id", "appointment_id"}


def _implicit_save(cfg: dict, raw_args: dict, context: RunContext) -> None:
    """F (F-012): a backend tool call carries its own values. Save the REQUIRED ones
    the store lacks through the same provenance gates as save_info, so the model no
    longer spends a whole LLM round trip on save_info first (Logged L3: 2-request
    turns 3.22 s vs 2.79 s p50 first audio; each request ~1 s TTFT)."""
    state: CallState = context.session.userdata
    want = {}
    for k, val in (raw_args or {}).items():
        var = _ARG_TO_VAR.get(k)
        if val in (None, "") or var is None:
            continue
        if (var in TOOL_REQUIRED_VARS.get(cfg["name"], ()) and not state.vars.get(var)) \
                or (var in _CARRIED_VARS and str(state.vars.get(var, "")) != str(val)):
            want[var] = _norm_dob(val) if var == "date_of_birth" else str(val)
    if not want:
        return
    here = getattr(getattr(context.session, "current_agent", None), "state_name", "")
    saved, refused = _gate_and_save(context, here, want)
    logger.info("implicit save for %s: saved=%s refused=%d", cfg["name"], saved, len(refused))


def _schema_from_variables(tool_cfg: dict) -> dict:
    props = {}
    for v in tool_cfg.get("variables", []):
        p = {"description": v.get("description", "")}
        if v.get("type") == "enum":  # Retell's enum type -> JSON Schema string+enum
            p["type"] = "string"
            if v.get("choices"):
                p["enum"] = v["choices"]
        else:
            p["type"] = v.get("type", "string")
        props[v["name"]] = p
    return {"type": "object", "properties": props, "required": []}


_EMPTY_PARAMS = {"type": "object", "properties": {}}


async def _end_call(context: RunContext) -> str:
    """The end_call tool, and (I15, RM_MzqYaJRSdznr 2026-09-25) the watchdog's
    goodbye backstop — one body, so the refuse-once relay gates apply to both.
    Never awaits the hangup (see the comment at the end)."""
    state: CallState = context.session.userdata
    # Item 6: after the transfer fallback the call may not end on a
    # half-taken message — refuse ONCE, name what is missing, then let
    # the second attempt through (a caller who refuses to give a
    # number must never be trapped on the line)
    # O30 (RM_GnouMDLc2CGS): "nothing, thank you" to "What message should I give the
    # clinic?" was refused anyway, and the replay said "The office will still get your
    # message" — there was none — and a second goodbye. A decline ends the call.
    last_user = _last_text(context, "user")
    if state.transfer_fallback and state.end_call_refusals < 1 \
            and not (_DECLINE_RE.search(last_user) or _DECLINE_ANY_RE.search(last_user)):
        missing = _fallback_missing(context)
        if missing:
            state.end_call_refusals += 1
            logger.info("end_call refused once — message incomplete: %s", missing)
            return ("REFUSED end_call: the message for the office is incomplete — "
                    f"{missing}. Collect that now (one question), read it back, and "
                    "then call end_call. If the caller declines to give it, never say a "
                    "message exists: wish them well and call end_call again.")
    # "I'll pass your request to the front desk. Goodbye." with nothing
    # saved (deployed build, 2026-09-22): a promised relay that never
    # happens is the audit's F4 failure in new clothes — refuse ONCE
    if not state.transfer_fallback and state.end_call_refusals < 1 \
            and _PROMISED_RELAY_RE.search(_last_text(context, "assistant")):
        # a message with no way to call back is not a relay: on a web
        # call there is no caller ID (L3 2026-09-22 took the message and
        # hung up); on the phone from_number stands in for the number
        lacking = []
        if not state.vars.get("message_for_office"):
            lacking.append("the message (save_info message_for_office)")
        if not state.vars.get("phoneNumber") and not state.from_number:
            lacking.append("a callback number (save_info phoneNumber)")
        if lacking:
            state.end_call_refusals += 1
            logger.info("end_call refused once — a relay was promised without %s", lacking)
            return ("REFUSED end_call: you told the caller you would pass this along, but "
                    f"it is missing {' and '.join(lacking)}. Ask for it (one question), "
                    "read it back, then call end_call.")
    logger.info("end_call: hanging up")
    state.disconnection_reason = "agent_hangup"
    state.ending = True
    # Detached on purpose. `_hangup` ends by closing the session, and
    # closing waits for in-flight function calls to finish — this
    # handler IS one of them. Awaiting it here deadlocks: the
    # 2026-08-27 console call hung on "waiting for function call to
    # finish {func_exec_end_call}" and never emitted its metrics.
    state.hangup_task = asyncio.create_task(_hangup(context))
    return "Call ended."


def _make_handler(agent: "BaseStateAgent", cfg: dict):
    """Bind cfg/agent via closure — the framework introspects handler
    signatures, so raw tools must expose exactly (raw_arguments, context)."""
    ttype = cfg["type"]

    if ttype == "custom":
        async def handler(raw_arguments: dict, context: RunContext):
            state: CallState = context.session.userdata
            if cfg["name"] in TOOL_REQUIRED_VARS:
                fix = _need_name(agent, cfg, context)
                if fix is not None:
                    return fix
            if cfg["name"] == "cancel-appointment" and getattr(agent, "state_name", "") == "reschedule" \
                    and _book_outcome(state.writes.get("book-appointment", "")) != "success":
                # I4: the reschedule prompt's "NEVER cancel before the new booking is
                # verified" rule, in code — the old appointment is the caller's only
                # one until the new one exists
                logger.info("I4: refused cancel-appointment in reschedule — no successful booking yet")
                return ("REFUSED: in a reschedule the new booking must succeed before the old "
                        "appointment is cancelled, and no booking has succeeded this call. "
                        "Finish booking the new time first. If the caller wants to cancel "
                        "outright, call transition_to_cancel instead.")
            return await _http_tool(cfg, raw_arguments, context)
        return handler, cfg.get("parameters") or _EMPTY_PARAMS

    if ttype == "extract_dynamic_variable":
        async def handler(raw_arguments: dict, context: RunContext):
            state: CallState = context.session.userdata
            # C3 PII gate (2026-09-02): name_status='confirmed' is a CLAIM that
            # the caller answered yes to a spelled readback (R2). The claim must
            # be provable from the transcript — RM_Jew2ks8nuKZo/RM_9PVBYycSDrT4
            # showed the specialist saving names it never spelled aloud. Same
            # transcript-evidence technique as PROMISE_RE/K6. best_effort and
            # refused are honest downgrades and save freely (the booking write
            # gate handles them); only a false "confirmed" is blocked.
            if cfg["name"] == "save_name" and \
                    (raw_arguments or {}).get("name_status") == "confirmed":
                ok, why = _spelled_readback_ok(context, raw_arguments)
                if not ok:
                    return why
            # I1 (RM_MzqYaJRSdznr 2026-09-25): 'refused' with no name is a claim
            # too. The specialist spoke its scripted "One moment" line, the
            # watchdog nudged, B2 forced tool_choice=required with only
            # save_name/return_to_router attached, and the model saved
            # name_status='refused' for a caller who was never asked. That value
            # was terminal: C1 refused every booking after it. An empty name may
            # be saved as refused only when the caller actually declined.
            if cfg["name"] == "save_name" \
                    and (raw_arguments or {}).get("name_status") in ("refused", "best_effort") \
                    and not ((raw_arguments or {}).get("first_name") or (raw_arguments or {}).get("last_name")):
                if (raw_arguments or {}).get("name_status") != "refused" \
                        or not _REFUSE_NAME_RE.search(_history_text(context, "user")):
                    logger.info("I1: refused save_name(%s) with no name and no refusal in the transcript",
                                (raw_arguments or {}).get("name_status"))
                    return ("REFUSED: no name has been given or refused. Ask, as your whole "
                            "turn: \"Can I have your first and last name?\"")
            # C4: same rule for the OTHER identity claim. chart_confirmed='yes'
            # is what C1 accepts instead of a spelled name, so an unevidenced
            # 'yes' is a booking write on an unverified chart.
            if (raw_arguments or {}).get("chart_confirmed") == "yes":
                ok, why = _chart_readback_ok(context)
                if not ok:
                    logger.info("C4: refused chart_confirmed — no last-4 readback")
                    return why
            here = getattr(agent, "state_name", "")
            same = {k: v for k, v in (raw_arguments or {}).items() if v not in (None, "")}
            if same and not (set(same) & _RECHECKED_ON_SAVE) \
                    and all(str(state.vars.get(k, "")) == str(v) for k, v in same.items()):
                # P2.1b (RM_dmXYHyGQ7R2d: four identical saves in a row on entering
                # reschedule, one LLM request each): nothing changed, say so plainly
                return ("Already saved — nothing changed. Do not call save_info for these "
                        "again; go straight to the next step.")
            saved, refused = _gate_and_save(context, here, raw_arguments)
            _prefetch_for_state(here, context)
            # W6: a save that completes the slot-search params IS the signal
            # that a schedule check is next — start it behind this same turn.
            if here in ("booking", "reschedule"):
                _prefetch_slots(context)
            # `triage` collects nothing by design — it owns no intake or
            # scheduling tools, so a save here means the model started the
            # intake in the wrong place and every tool it reaches for next will
            # be in another state. It did exactly that for 2.5 minutes on
            # 2026-08-26, and the prompt rule alone does not hold it (the same
            # scripted call left triage on turn 2 once and turn 6 the next
            # time). The save IS the signal; take the exit for it.
            if here == "triage" and saved:
                logger.info("triage tried to collect %s; routing to identity", saved)
                return _route_identity(agent, context)
            if refused:
                return ("Saved" + (" the other fields" if saved else " nothing") + ". "
                        + " ".join(refused))
            # Item 6: the callback number is read back by CODE the moment it is
            # saved during the transfer fallback — voice_transfer_fallback
            # (2026-09-21) showed the model skipping the readback entirely and
            # ending the call. Same lever as the slot readout: the readback is
            # not the model's to forget.
            if state.transfer_fallback and "phoneNumber" in saved:
                digits = re.sub(r"\D", "", str(state.vars.get("phoneNumber") or ""))[-10:]
                if len(digits) == 10 and digits != state.last_readback:
                    state.last_readback = digits
                    context.session.say(f"I have {_spoken_phone(digits)}. Is that right?")
                    return ("Saved, and the number has just been read back to the caller. "
                            "Wait for their answer: if yes, ask what the message is (one "
                            "question, then save_info message_for_office); if no, ask for "
                            "the number again.")
            if cfg["name"] == "save_name" and not refused \
                    and isinstance(agent, NameCollectorAgent) \
                    and state.vars.get("name_status") in ("confirmed", "best_effort", "refused"):
                dest = getattr(agent, "return_to", CONFIG["starting_state"])
                logger.info("Collapsed save_name(%s) -> %s handoff directly", state.vars.get("name_status"), dest)
                return StateAgent(dest, chat_ctx=agent.trimmed_ctx())
            return "Saved."
        return handler, _schema_from_variables(cfg)

    if ttype == "end_call":
        async def handler(raw_arguments: dict, context: RunContext):
            return await _end_call(context)
        return handler, _EMPTY_PARAMS

    if ttype == "transfer_call":
        async def handler(raw_arguments: dict, context: RunContext):
            state: CallState = context.session.userdata
            if getattr(agent, "state_name", "") in ("cancel", "reschedule", "booking") \
                    and not HUMAN_RE.search(_last_user_text(context)):
                # I8: the model reached for the transfer on entering cancel because
                # the required-vars text read like a backend failure; a missing
                # name is the specialist's job, not the front desk's (general and
                # message callers may have no name to give — untouched there)
                fix = _need_name(agent, cfg, context)
                if isinstance(fix, Agent):
                    return fix
            if _unconsumed_lookup(state):
                logger.info("transfer refused — corrected patient-search result unread (key=%s served=%s)",
                            _unconsumed_lookup(state), sorted(state.lookups_served))
                return _LOOKUP_PENDING
            if why := _dob_correction_pending(context, state.vars.get("date_of_birth")):
                logger.info("transfer refused — the caller just corrected their birth year")
                return why
            if _solicits(state.turn_text):
                # corrected-dob-recheck 2026-09-21 run 2: "Is anything incorrect?"
                # and the transfer in ONE output — the correction was never heard
                logger.info("transfer refused — a question to the caller is open in this turn")
                return ("REFUSED: you asked the caller a question in this same turn. Wait "
                        "for their answer and act on it; transfer only in a later turn.")
            last = _last_user_text(context)
            if _CLINIC_Q_RE.search(last) and not (HUMAN_RE.search(last) or _URGENT_RE.search(last)):
                # P2.7 (RM_dmXYHyGQ7R2d): "what all is offered in the clinic?" went to
                # the transfer fallback, which then saved the question as a "message"
                logger.info("transfer refused — a clinic question, not a request for a person")
                return ("REFUSED: the caller asked a question about the clinic, not for a person. "
                        "Answer it with clinic_info, briefly, in this turn.")
            # Item 6 (F4, scope decided 2026-09-21): the real transfer is a
            # SIP REFER the carrier rejects (403) and is out of scope; the
            # caller gets an honest line and a message flow instead of
            # "please hold" followed by silence (tm2). Never touches SIP,
            # never marks the call ending.
            if state.transfer_fallback:
                return ("Transfer is unavailable on this line and the caller already "
                        "knows — do not say it again. Continue the message: callback "
                        "number, then the message, read both back, then end_call.")
            state.transfer_fallback = True
            state.fallback_user_msgs = _user_msg_count(context)
            logger.info("transfer fallback: taking a message instead of a SIP transfer "
                        "(dob=%s last_user=%r turn_text=%r)", state.vars.get("date_of_birth"),
                        _last_user_text(context)[:80], state.turn_text[:60])
            # O30 (RM_GnouMDLc2CGS): the 30-word line with the office number ran 18 s
            # over a caller who was still talking. Short; the number only when urgent;
            # never started over the caller — the model says it on its next turn.
            line = ("Happy to take a message for the office." + (" If it's urgent, you can reach the office directly at "
                                     f"{_spoken_phone(OFFICE_PHONE)}." if _URGENT_RE.search(
                                         _history_text(context, "user")) else "")
                    + " What's the best number to call you back on?")
            if getattr(context.session, "user_state", None) == "speaking":
                return f"Say exactly this, as your whole turn: \"{line}\"\n" + _FALLBACK_INSTRUCTION
            context.session.say(line)
            return _FALLBACK_INSTRUCTION
        return handler, _EMPTY_PARAMS

    if ttype == "agent_swap":
        async def handler(raw_arguments: dict, context: RunContext):
            if cfg["name"] == "swap_to_name_collector":
                # B5: the specialist exists for a name the STT actually mangled,
                # not for every intake. It fired on 6 of 8 scripted intake calls
                # on 2026-08-31 (triage -> identity -> NameCollector -> identity),
                # costing two handoffs and several LLM requests every time.
                # It earns its keep only AFTER a lookup has failed on the name.
                state: CallState = context.session.userdata
                ran = {t["tool"] for t in state.metrics.tools}
                have_name = (state.vars.get("first_name") and state.vars.get("last_name"))
                if have_name and "patient-search" not in ran:
                    logger.info("B5: declined name-specialist swap — name in hand, "
                                "no failed lookup yet")
                    return (f"You already have the caller's name: "
                            f"{state.vars['first_name']} {state.vars['last_name']}. "
                            "Use it and carry on with what you were doing. The name "
                            "specialist is only for a name a lookup has already "
                            "failed on — do not hand off before then. (If this "
                            "caller turns out to be NEW, booking will still require "
                            "the specialist's spelled confirmation at that point.)")
                nc = NameCollectorAgent(chat_ctx=agent.trimmed_ctx())
                nc.return_to = getattr(agent, "state_name", CONFIG["starting_state"])
                return nc
            # Retell re-entered the router at its starting state and relied on a
            # prompt rule in `triage` to bounce straight back. That bounce is not
            # reliable: on 2026-08-26 the call came back into triage and stalled
            # there instead. Return to the state that swapped away — which is
            # what identity's own prompt already promises the caller.
            return StateAgent(getattr(agent, "return_to", CONFIG["starting_state"]),
                              chat_ctx=agent.trimmed_ctx())
        return handler, _EMPTY_PARAMS

    return None, None


def build_tools(agent: "BaseStateAgent", tool_cfgs: list[dict]) -> list:
    tools = []
    for cfg in tool_cfgs:
        handler, params = _make_handler(agent, cfg)
        if handler is None:
            continue
        tools.append(function_tool(
            handler,
            raw_schema={"name": cfg["name"], "description": cfg.get("description", ""),
                        "parameters": params},
        ))
    return tools


def _clinic_info_tool():
    async def handler(raw_arguments: dict, context: RunContext):
        topic = (raw_arguments or {}).get("topic", "")
        return KB.get(topic) or f"Unknown topic. Valid: {', '.join(KB)}"
    return function_tool(handler, raw_schema={
        "name": "clinic_info",
        "description": ("Look up detailed clinic reference info. Use for services, "
                        "conditions treated, procedures, insurance plans accepted, or "
                        "physician credentials. Answer ONLY from the result, briefly — "
                        "never read whole lists. A general \"tell me about the clinic\" gets a "
                        "two-sentence overview of BOTH locations — never \"which location?\"; "
                        "\"both\" means both."),
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string",
                      "enum": ["physician", "locations_hours", "appointment_policies",
                               "services", "insurance"]}},
            "required": ["topic"]},
    })


def _sip_caller():
    """The caller's SIP participant, or None on a web/console call.

    Also the only source of the caller's number: `state.from_number` was
    declared but never populated, so every cost row logged channel="web" and an
    empty from_last4 even after the 7878 trunk was wired.
    """
    try:
        room = get_job_context().room
    except Exception:
        return None
    for p in (room.remote_participants or {}).values():
        if getattr(p, "kind", None) == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
            return p
    return None


HANGUP_GRACE_S = 0.8


async def _hangup(context: RunContext):
    """Never await this from inside a tool handler — see `end_call` below."""
    try:
        await asyncio.wait_for(context.wait_for_playout(), timeout=10)
    except Exception:
        pass
    # G1 (RM_egQgEbPpT6bP): "Goodbye." then the room was deleted while the caller was
    # saying "Yeah. I want…". A caller who speaks over the goodbye is not done.
    state = getattr(context.session, "userdata", None)
    t0 = time.monotonic()
    await asyncio.sleep(HANGUP_GRACE_S)
    if state is not None and (getattr(context.session, "user_state", None) == "speaking"
                              or state.user_spoke_at > t0 - 2.5):
        # words, not a VAD blip: wait for a transcript; none within 6 s -> hang up anyway
        for _ in range(60):
            if state.user_text_at > t0 - 2.5:
                logger.warning("G1: the caller spoke over the goodbye — hang-up cancelled")
                state.ending = False
                attach_idle_watchdog(context.session, state)  # its loop stopped on ending
                return
            await asyncio.sleep(0.1)
    try:
        job_ctx = get_job_context()
        await job_ctx.api.room.delete_room(api.DeleteRoomRequest(room=job_ctx.room.name))
        return
    except Exception as e:
        logger.info("hangup fallback (%s); closing session", e)
    try:
        await context.session.aclose()
    except Exception as e:
        logger.warning("session close failed: %s", e)


_INSTRUCTIONS_ID = "lk.agent_task.instructions"

# B1: internal vocabulary that must never reach a caller's ear. Measured leak,
# vendor call 2026-08-27: "not something that needs the patient lookup tools.
# I should route to m..." — chain-of-thought straight into TTS.
#
# UNAMBIGUOUS IDENTIFIERS ONLY. Every entry here is either hyphenated, snake_case,
# or a fixed phrase no receptionist would say. Ordinary English is deliberately
# excluded — "verify" is both a state name and a normal word, and eating a real
# sentence is worse than the leak.
LEAK_RE = re.compile(
    r"(transition_to_\w+|swap_to_name_collector|save_info|clinic_info|end_call"
    r"|patient-search|appointment-search|get-slots|book-appointment|cancel-appointment"
    r"|lookup tools?|function call|tool call|state prompt|CALL STATE)", re.I)
_SENTENCE_END = re.compile(r"([.!?]+[\s\"']*|\n+)")

# B2: the agent says it is about to do something, then does not. Measured:
# "I need to look up your appointments first." and "I need to search for your
# chart first before booking." — a turn burned each time, and the 59-second
# stall on 2026-08-26 was the same shape. Same cure that unstuck triage: if the
# promise was not kept, the next request may not answer without a tool call.
PROMISE_RE = re.compile(
    r"\b(let me (check|look|pull|see|find|search|get|grab)"
    r"|i'?ll (check|look|pull|find|search|get)"
    r"|i need to (check|look|pull|find|search|verify)"
    r"|i'?m (going to |gonna )?(check|look|pull|find|search)"
    # B7: action verbs. Measured twice ("I'm cancelling your September eighth
    # appointment ... now." — b4-structural and attempt-2 runs) with no
    # cancel-appointment call: an unkept promise B2 could not see, because this
    # regex covered only lookup verbs. The next-pass forcing then either takes
    # the promised write (S1 still guards repeats) or a save — never a dead end.
    r"|i'?m (cancell?ing|booking|scheduling|rescheduling)"
    r"|i'?m (going to|gonna) (cancel|book|schedule|reschedule)"
    r"|i'?ll (cancel|book|schedule|reschedule)"
    r"|one moment|hold on|bear with me|give me (a|one) (second|moment)"
    r"|let me get that|looking that up)", re.I)


# W1 (call5 hardening of the B4 force). The old guard checked only RETURNED
# tools, so a 12s in-flight get-slots kept the force alive for 10 passes across
# two concurrent speech tasks — 18s, 8 wasted requests, a duplicate upstream
# call. Now: never force against a DISPATCHED get-slots (state.tool_calls
# records at departure) or any mid-flight tool, and stop for good after 2
# forces — a model that ignores two forced passes gets the caller's next turn
# instead of a loop.
def _b4_should_force(state_name: str, passes: int, ran: list, state) -> bool:
    if state_name != "booking" or passes <= 1 or state.writes:
        return False
    if "get-slots" in ran or "get-slots" in state.tool_calls:
        return False
    if state.tools_in_flight or state.b4_forces >= 2:
        return False
    state.b4_forces += 1
    return True


# B4, structural. The prompt rule ("an empty schedule is not a dead end") did
# not hold — no-slots failed on both surviving models in H1. So the empty
# result is now detected in CODE, on the generation pass immediately after
# get-slots returns, and the alternate offer is spoken deterministically —
# llm_node returns a plain str and the model never gets the chance to dead-end
# the caller. Same lever family as B2: code detects, code forces.
def _empty_slots_offer(rest, state) -> str | None:
    """The utterance to speak instead of an LLM turn, or None to proceed
    normally. Fires only when the newest context item is a successful,
    non-degraded get-slots result with zero slots."""
    rest = _strip_code_spoken_tail(rest)
    if not rest or getattr(rest[-1], "type", "") != "function_call_output":
        return None
    out = rest[-1]
    if getattr(out, "is_error", False):
        return None
    fc = next((i for i in rest if getattr(i, "type", "") == "function_call"
               and i.call_id == out.call_id), None)
    if fc is None or fc.name != "get-slots":
        return None
    try:
        data = json.loads(out.output)
    except (json.JSONDecodeError, TypeError):
        return None
    # O30 (RM_GnouMDLc2CGS): the real empty result is results "no_slots_found" with
    # degraded as the STRING "false" — this never fired live, so Katy's empty
    # schedule went unsaid and the caller heard only "Would Sugarland work?"
    if not isinstance(data, dict) or data.get("degraded") in (True, "true") \
            or data.get("results") not in ("success", "no_slots_found") \
            or str(data.get("totalSlots")) != "0":
        return None  # degraded/unavailable is slots-degraded territory, not B4
    loc = ""
    try:
        loc = (json.loads(fc.arguments or "{}").get("actorLocation") or "").strip()
    except (json.JSONDecodeError, TypeError):
        pass
    loc = _tenant_loc_name(loc)
    if not re.search(r"[a-zA-Z]", loc):
        loc = ""
    at = f" at {loc}" if loc else ""
    day = re.search(r"\d{4}-\d{2}-\d{2}", str(state.vars.get("slot_search_specific_date") or ""))
    if data.get("searchMode") == "day":
        if day:
            d = date.fromisoformat(day.group(0))
            return (f"Nothing's open{at} on {_spoken_day((d.strftime('%A'), d.strftime('%B'), d.day))}. "
                    "Shall I check the rest of that week?")
        return f"Nothing's open{at} that day. Shall I check the rest of that week?"
    state.empty_slot_offers += 1
    locs = _tenant_locations()
    other = _tenant_other_loc(loc) if len(locs) > 1 else ""
    if loc:
        state.empty_clinics.add(loc)
    if not other or len(state.empty_clinics) >= min(2, len(locs)) or (not loc and state.empty_slot_offers > 1):
        return ("Nothing's open at either clinic in the next few weeks. Shall I take a "
                "message so the office can call you when something opens?")
    if state.empty_slot_offers > 1:
        return f"Still nothing{at} in the next few weeks. Would {other} work instead?"
    return f"Nothing's open{at} in the next few weeks. Would {other} work instead?"


def _last_unactioned_assistant(items) -> str:
    """The newest assistant message with no tool call after it, else ''.
    A message followed by a function_call owes nothing — it acted."""
    for i in reversed(items):
        t = getattr(i, "type", "")
        if t == "function_call":
            return ""
        if t == "message" and getattr(i, "role", "") == "assistant":
            # I12a (RM_MzqYaJRSdznr 2026-09-25): an ack or filler sorts AFTER the
            # tool output it covered (their chat items land at playout, the
            # output at the call's created_at), so the newest assistant line on
            # the post-tool pass was "Let me pull up your appointments…" and B2
            # forced tool_choice=required on the very pass that should have read
            # the result — the shape of the wrong appointment_id and the invented
            # gender. Code spoke it; the model owes nothing for it.
            if _is_code_spoken(i.text_content):
                return ""
            return i.text_content or ""
    return ""


def _unkept_promise(items) -> bool:
    return bool(PROMISE_RE.search(_last_unactioned_assistant(items)))


# K6/B7 attempt 2: the cancel path dead-ends in three measured shapes. The
# unkept promise is PROMISE_RE's. These two are from the 2026-09-01 targeted
# gate (1/3): run 2 REFUSED with the tool attached ("I'm sorry, I can't
# complete that cancellation here. Our front desk will follow up."), run 3
# re-asked the same disambiguation three times in fresh words and never
# reached cancel. Both get the B2 lever on the next pass, capped at 2 per call
# combined (W1's lesson: stop, don't loop). Writes stay S1's — a forced pass
# can only save, transition, or make the ONE permitted write attempt.
REFUSAL_RE = re.compile(
    r"\b((can'?t|cannot|unable to|not able to) "
    r"(complete|process|do|cancel|book|schedule|reschedule)"
    r"|front desk will follow up"
    r"|you'?ll (need|have) to (call|contact))", re.I)


def _refusal_dead_end(items) -> bool:
    return bool(REFUSAL_RE.search(_last_unactioned_assistant(items)))


# B7 (2026-09-03): a re-ask does not have to be a question. The cancel-happy
# fail reproduced across two days and two harnesses was three consecutive asks
# where the MIDDLE one was an imperative — "Which one should I cancel?" /
# "Please specify September eighth at four, or September twenty third at nine
# thirty." / "Which appointment date should I remove?" — and both detector forms
# require question marks, so the loop was invisible and cancel-appointment never
# fired. Kept deliberately narrow: an explicit "please <ask-verb>" or "tell me",
# never a bare declarative, because widening a forcing detector is what broke
# W2 attempt 1.
_IMPERATIVE_ASK_RE = re.compile(
    r"^(please (specify|clarify|confirm|choose|pick|tell|say|repeat|let me know)"
    r"|tell me |let me know )", re.I)


def _solicits(msg: str) -> bool:
    """The message asks the caller for something and is owed an answer."""
    m = (msg or "").rstrip()
    return m.endswith("?") or bool(_IMPERATIVE_ASK_RE.match(m))


def _open_question(items) -> str:
    """The agent's newest MESSAGE is a question the caller has not answered
    yet — tool traffic after it does not count as an answer. Returns the
    question, else ''."""
    for i in reversed(items):
        if getattr(i, "type", "") != "message":
            continue
        role = getattr(i, "role", "")
        if role == "user":
            return ""
        if role == "assistant":
            t = i.text_content or ""
            return t if _solicits(t) else ""
    return ""


def _awaiting_answer(items) -> bool:
    """Item 3 (CALL_AUDIT F3). RM_GHQBFre2hsPy: the agent asked "Katy or
    Sugarland?", the caller was silent for 30s, the watchdog nudged, B4 armed
    tool_choice=required on that nudge and the model's only way to comply was
    save_info(desired_appointment_location="744") — a clinic from nowhere.
    While a question is open, every forcing lever stays disarmed."""
    return bool(_open_question(items))


_SPELLBACK_RE = re.compile(r"(?:\b[A-Za-z],\s*){2,}[A-Za-z]\b.*correct\?\s*$", re.I)


def _question_loop(items) -> bool:
    """The model consumed answers without acting. Two measured forms:

    (a) near-identical re-ask — token-set Jaccard >= 0.5 on the last two
        question-final assistant messages ('Which appointment should I cancel /
        did you mean, September eighth or ...', 0.54, 2026-09-01 gate 1).
    (b) THREE consecutive assistant questions with caller replies between and
        ZERO tool calls in the whole span (gate 2: 'Which appointment would you
        like to cancel?' / '...Which one should I cancel?' / 'Which date and
        time should I remove?' — disjoint vocabulary, Jaccard 0.20). Three is
        the floor because the confirm-before-save design legitimately asks TWO
        unactioned questions (ask -> confirm spelling/DOB -> THEN save); it
        never reaches three without a save landing."""
    if not _last_unactioned_assistant(items):
        return False
    span = []  # newest-first messages back to the 3rd assistant msg or an action
    for i in reversed(items):
        t = getattr(i, "type", "")
        if t == "function_call":
            break  # an action inside the span: legit flow up to here
        if t == "message" and getattr(i, "role", "") == "assistant" \
                and (_SPELLBACK_RE.search(i.text_content or "") or _is_code_spoken(i.text_content)):
            # the name specialist's spell-back and code-spoken recovery lines
            # are not unactioned LLM question loops
            break
        if t == "message" and i.text_content:
            span.append(i)
            if sum(1 for x in span if getattr(x, "role", "") == "assistant") == 3:
                break
    asst = [i.text_content.rstrip() for i in span if getattr(i, "role", "") == "assistant"]
    users = sum(1 for i in span if getattr(i, "role", "") == "user")
    qs = [m for m in asst if _solicits(m)]
    if len(asst) >= 3 and len(qs) == 3 and users >= 2:
        return True  # form (b)
    if len(asst) < 2 or len(qs) < 2 or not (_solicits(asst[0]) and _solicits(asst[1])):
        return False
    def toks(s):
        return set(re.sub(r"[^a-z0-9 ]", "", s.lower()).split())
    ta, tb = toks(asst[0]), toks(asst[1])
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= 0.5  # form (a)


# ---------------------------------------------------------------------------
# E (F-003): a state transition used to cost 3-4 sequential LLM requests before the
# caller heard anything (Logged 5.3 s p50 / 7.1 s p95 first audio on transition
# turns): the transition call, then the new state's enter-generate, then whatever
# that emitted. Three pieces remove a request each where the next act is fixed:
#   E1 identity with no captured name -> the name specialist directly (its first act
#      was save_info(on_behalf_of) + swap with no words);
#   E3 verify -> run the (prefetched) patient-search in the transition and hand the
#      new state the result, so its first request already speaks the last-4 readback;
#   E2/E4 a fixed first line spoken from code (DOB after the specialist; the clinic
#      question on entering booking) instead of generated.
# The owner's hard rules hold by construction: the name is asked for or spelled back
# by the specialist (E1 routes there whenever name_status is unset, even when a name
# was already told); the DOB is asked (E2); nothing here asks an intent.
_BEHALF_RE = re.compile(
    r"\b(my (wife|husband|mother|father|mom|dad|son|daughter|spouse|partner|parent|child)"
    r"|for my|on behalf|calling for)\b", re.I)
CLINIC_Q = "Which clinic works better for you, Katy or Sugarland?"
DOB_Q = "And what is your date of birth?"
_YEARISH_RE = re.compile(
    r"\b(19|20)\d\d\b|\bnineteen (hundred|\w+)|\btwo thousand\b|\btwenty (oh|o) \w+"
    r"|\d{1,2}/\d{1,2}/\d{2,4}|\b(born|birth)\b", re.I)


HUMAN_RE = re.compile(r"\b(person|someone|human|representative|operator|front desk|receptionist|"
                      r"real person|transfer)\b", re.I)


def _c1_ok(state: "CallState") -> bool:
    """C1: a name may cross the booking boundary only from a confirmed chart or a
    spelled readback the caller said yes to."""
    return state.vars.get("chart_confirmed") == "yes" or state.vars.get("name_status") == "confirmed"


def _prior_calls(state: "CallState") -> list:
    """Repeat-caller memory: this number's stored calls (last 3 days) whose caller name + DOB
    match what THIS caller said. Caller ID is not identity (shared family phones, spoofed
    numbers), so before a DOB is saved, or on a mismatch, the model sees nothing."""
    t, dob = state.prior_task, str(state.vars.get("date_of_birth") or "")
    first = (str(state.vars.get("first_name") or "").lower().split() or [""])[0]
    if not (t and t.done() and not t.cancelled() and not t.exception() and dob and first):
        return []
    return [c for c in t.result() if isinstance(c, dict) and c.get("callerDob") == dob
            and (str(c.get("callerName") or "").lower().split() or [""])[0] == first]


def _prior_line(c: dict, now: datetime | None = None) -> str:
    try:
        when = datetime.fromisoformat(str(c.get("startTime")).replace("Z", "+00:00")).astimezone(TZ)
        ago = ((now or datetime.now(TZ)).date() - when.date()).days
        day = {0: "earlier today", 1: "yesterday"}.get(ago, when.strftime("%A %B %-d"))
    except ValueError:
        day = "recently"
    return f"{day} ({c.get('topic') or 'call'}): {str(c.get('summary') or 'no summary')[:400]}"


def _need_name(agent, cfg: dict, context: RunContext):
    """I2/I8/I10/I13 (RM_MzqYaJRSdznr 2026-09-25): the one place a backend tool or
    a transfer learns it has no usable name — and gets the agent that can fix it,
    instead of a refusal naming a tool this state does not have. C1's old text
    said "swap_to_name_collector"; no scheduling state attaches it, so
    _repair_tool_calls rewrote it into transition_to_booking and the call
    ping-ponged reschedule <-> booking four times in three seconds, then took a
    message it never needed to take. Returns: an Agent (hand off to the name
    specialist, return_to = here), a REFUSED string (an evidenced refuser, or a
    chart check the model must do first), or None (nothing to fix here)."""
    state: CallState = context.session.userdata
    here = getattr(agent, "state_name", "") or CONFIG["starting_state"]
    names = bool(state.vars.get("first_name") and state.vars.get("last_name"))
    status = state.vars.get("name_status")
    if status == "refused" and not names and _REFUSE_NAME_RE.search(_history_text(context, "user")):
        return (f"REFUSED: {cfg['name']} needs a name on file and the caller declined to give one. "
                "Say exactly: \"I do need a name to look that up. Could you share it, or would "
                "you rather I take a message for the office?\"")
    served = any(k.startswith("patient-search|") for k in state.lookups_served)
    not_found = str(state.vars.get("patientSearchResult", "")).lower().replace("_", "") in (
        "patientnotfound", "notfound")
    if not names or (cfg["name"] == "book-appointment" and not _c1_ok(state)
                     and (not_found or state.vars.get("patient_type") == "NP")):
        # no name, a nameless status, or a new patient whose name was never spelled
        # back: the specialist asks/spells and returns here
        state.vars.pop("name_status", None) if not names else None
        nc = NameCollectorAgent(chat_ctx=agent.trimmed_ctx())
        nc.return_to = here
        logger.info("I2: %s needs a %s name — name specialist, return_to=%s", cfg["name"],
                    "confirmed" if names else "captured", here)
        return nc
    if cfg["name"] == "book-appointment" and not _c1_ok(state) and not served \
            and state.vars.get("date_of_birth"):
        _prefetch("patient-search", context)  # served instantly to the model's own call
        return ("REFUSED: book-appointment did NOT run — no chart has been checked this call. "
                "Call patient-search now (it is already running), read the phone number on file "
                "back as its last four digits, and when the caller says yes save_info "
                "chart_confirmed='yes'; then call book-appointment again.")
    return None


def _route_identity(agent, context: RunContext):
    """E1: the identity state's first act with no captured name is the swap to the
    name specialist (prompt: 'with no words'); take it in code. name_status set =
    the specialist already ran this call -> identity proper."""
    state: CallState = context.session.userdata
    status = state.vars.get("name_status")
    if status and ((state.vars.get("first_name") and state.vars.get("last_name"))
                   or (status == "refused" and _REFUSE_NAME_RE.search(_history_text(context, "user")))):
        return StateAgent("identity", chat_ctx=agent.trimmed_ctx())
    if status:
        # I1 (RM_MzqYaJRSdznr 2026-09-25): a status with no name behind it (the
        # forced 'refused') is not a capture — it made identity re-enter
        # identity proper, where every exit needed the name it could not ask for
        logger.info("I1: name_status=%r with no name on file — back to the specialist", status)
        state.vars.pop("name_status", None)
    state.vars.setdefault("on_behalf_of",
                          "true" if _BEHALF_RE.search(_history_text(context, "user")) else "false")
    nc = NameCollectorAgent(chat_ctx=agent.trimmed_ctx())
    nc.return_to = "identity"
    logger.info("E1: identity entry without a captured name -> name specialist directly")
    return nc


def _inject_pair(ctx: ChatContext, name: str, body: dict, result: str) -> bool:
    """Append a completed tool call/output pair after the trailing user message,
    the shape the provider formats expect. Non-JSON results (ERROR:/REFUSED text)
    are left to the model's own flow."""
    items = ctx.items
    # the framework appends agent_config_update / agent_handoff items after
    # update_tools; the conversational tail is the last message. I12c (L3
    # 2026-09-26 call 3): a code-spoken ack ("Pulling that up now.") can land
    # as the last message before on_enter runs — it is not the caller's turn
    # ending, so look past it.
    last = next((i for i in reversed(items) if getattr(i, "type", "") == "message"
                 and not (getattr(i, "role", "") == "assistant" and _is_code_spoken(i.text_content))), None)
    if last is None or getattr(last, "role", "") != "user":
        logger.info("E3: not injected — last message is %s",
                    f"{getattr(last, 'role', None)}:{str(getattr(last, 'text_content', '') or '')[:40]!r}")
        return False
    try:
        if not isinstance(json.loads(result), dict):
            return False
    except (json.JSONDecodeError, TypeError):
        return False
    cid = f"call_prefetch_{uuid.uuid4().hex[:8]}"
    items.append(FunctionCall(call_id=cid, name=name, arguments=json.dumps(body)))
    items.append(FunctionCallOutput(call_id=cid, name=name, output=result, is_error=False))
    return True


async def _enter_verify(agent, context: RunContext):
    """E3: verify's mandated first act is the patient-search call, and it is served
    from the save_info prefetch anyway. Run it here (ack, ladder, hold, metrics and
    lookups_served all handled by _http_tool) and hand verify the result."""
    state: CallState = context.session.userdata
    if all(state.vars.get(k) for k in TOOL_REQUIRED_VARS["patient-search"]):
        body = {"first_name": state.vars["first_name"], "last_name": state.vars["last_name"],
                "dob": state.vars["date_of_birth"]}
        res = await _http_tool(_tool_cfg("patient-search"), body, context)
        # Agent.__init__ copies the context filtered by the agent's tools (none yet),
        # so the pair is injected by verify's on_enter after update_tools
        state.pending_pair = ("patient-search", body, res)
    return StateAgent("verify", chat_ctx=agent.trimmed_ctx())


def _make_transition(agent, dest: str):
    async def handler(raw_arguments: dict, context: RunContext):
        state: CallState = context.session.userdata
        if dest in state.turn_dests or len(state.turn_dests) >= 3:
            logger.info("I10: refused transition_to_%s — this caller turn already went %s",
                        dest, " -> ".join(state.turn_dests))
            return (f"REFUSED: you already moved to {dest} in this caller turn "
                    f"({' -> '.join(state.turn_dests)}). Stay where you are: act with the tools "
                    "attached here, or ask the caller what they need.")
        if dest == "cancel" and getattr(agent, "state_name", "") in ("reschedule", "booking") \
                and not CANCEL_RE.search(_recent_user_text(context, 3)):
            logger.info("I4: refused transition_to_cancel from %s — the caller has not asked to cancel",
                        getattr(agent, "state_name", "?"))
            return ("REFUSED: the caller asked to move the appointment, not cancel it. Stay here "
                    "and tell them plainly what is blocking the reschedule, then continue it.")
        # T1 (bake-off 2026-09-29, gpt-5.6-terra transfer-fallback 0/3): the caller's
        # message ("I need to reschedule my stress test") was taken as a new task —
        # transition_to_identity, a name hunt, the message never saved, no goodbye.
        # While the relay is open, what the caller says IS the message. Twice at most:
        # a caller who really wants something else is never trapped.
        if state.transfer_fallback and not state.vars.get("message_for_office") \
                and state.fallback_hops_refused < 2:
            state.fallback_hops_refused += 1
            logger.info("T1: refused transition_to_%s — the transfer-fallback message is not saved", dest)
            return ("REFUSED: you are taking a message for the office. What the caller says now is "
                    "the message, even if it is about booking, rescheduling or cancelling: "
                    "save_info(message_for_office=<their words>), read the callback number and the "
                    "message back, then call end_call. Do not ask for their name or start that task. "
                    "If they decline to leave a message, wish them well and call end_call.")
        state.turn_dests.append(dest)  # I10: only a hop that passed every gate counts
        if dest in ("cancel", "reschedule"):
            # entering these states IS the intent signal; the list of
            # appointments is the very next thing the caller waits on
            _prefetch("appointment-search", context)
        if dest == "identity":
            return _route_identity(agent, context)
        if dest == "verify":
            return await _enter_verify(agent, context)
        return StateAgent(dest, chat_ctx=agent.trimmed_ctx())
    return handler


def _entry_line(state_name: str, state: "CallState", ctx) -> str | None:
    """E2/E4: the fixed first line of a state, or None to let the model generate.
    Guards: never a question the caller already answered (rule 3), never while the
    model's own transition turn asked something (turn_text)."""
    v = state.vars
    user = _history_text(ctx, "user")
    turn = state.turn_text or ""
    if state_name == "booking":
        locs = _tenant_locations()
        if len(locs) <= 1 or v.get("desired_appointment_location") or _tenant_clinic_re().search(user + " " + turn):
            return None
        if not (v.get("chart_confirmed") == "yes"
                or "patient-search" in {t["tool"] for t in state.metrics.tools}):
            return None  # booking START rule: the chart check comes first
        return _tenant_clinic_question() or None
    if state_name == "identity":
        if not (v.get("first_name") and v.get("last_name")) or v.get("name_status") == "refused" \
                or v.get("date_of_birth"):
            return None
        if _YEARISH_RE.search(user) or re.search(r"\b(born|birth)\b", turn, re.I):
            return None  # the caller already spoke it: the readback is the model's
        settled = (v.get("visit_type_stated") == "yes" or v.get("patient_type")
                   or _patient_type_evidenced(ctx, "NP")[0] or _patient_type_evidenced(ctx, "F/U")[0])
        return DOB_Q if settled else None  # clarifier pending -> the prompt's six conditions
    return None


# E2b: the DOB readback, from code. The identity prompt's "DOB MECHANICAL RULE"
# (readback before the save) held on the model's own question but was skipped once
# in three after the code-spoken one (e-control-cdr2 run 1: the caller's scripted
# "yes" then answered the repair pass and the prompt's warm handoff fired). The
# readback is a fixed shape; speaking it from code makes rule 2 deterministic and
# saves the LLM request that generated it.
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
              "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
              "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
              "nineteen": 19, "twenty": 20, "thirty": 30}
_ORD_TO_DAY = {v: k for k, v in _ORDINAL_WORDS.items()}
_DOB_ASK_RE = re.compile(r"date of birth|birth ?date|\bborn\b", re.I)


def _small_number(text: str):
    """'twenty one' / 'twenty-first' / '3' / 'third' -> int, else None."""
    t = text.strip().lower().replace("-", " ")
    if t.isdigit():
        return int(t)
    if t in _ORD_TO_DAY:
        return _ORD_TO_DAY[t]
    parts = t.split()
    if len(parts) == 1:
        return _NUM_WORDS.get(t)
    if len(parts) == 2 and parts[0] in ("twenty", "thirty"):
        unit = _NUM_WORDS.get(parts[1]) or _ORD_TO_DAY.get(parts[1])
        return _NUM_WORDS[parts[0]] + unit if unit and unit < 10 else None
    return None


def _parse_spoken_dob(text: str):
    """(month, day, year_phrase) from the caller's words, or None when unsure.
    Forms: 'January first, nineteen seventy' / 'Jan 1 1970' / '1/1/1970' /
    'one one nineteen twenty' (the prompt: spoken digit strings ARE dates)."""
    t = re.sub(r"[.,]", " ", text.lower())
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", t)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), m.group(3)
        return (mo, d, y, int(y)) if 1 <= mo <= 12 and 1 <= d <= 31 else None
    year = None
    for y in range(datetime.now(TZ).year, 1899, -1):
        ym = re.search(_year_forms(y), t)
        if ym:
            year = (y, ym.group(0).strip())
            break
    if year is None:
        return None
    head = t[:t.find(year[1])]
    mm = re.search(r"\b(" + "|".join(_MONTHS) + r")\w*\s+([a-z\- ]+?|\d{1,2})\s*$", head.strip())
    if mm:
        day = _small_number(mm.group(2))
        mo = _MONTHS.index(mm.group(1)) + 1
        return (mo, day, year[1], year[0]) if day and 1 <= day <= 31 else None
    words = head.split()
    if len(words) >= 2:
        mo, day = _small_number(words[-2]), _small_number(words[-1])
        if mo and day and 1 <= mo <= 12 and 1 <= day <= 31:
            return (mo, day, year[1], year[0])
    return None


def _dob_readback(state: "CallState", items) -> str | None:
    """The readback to speak instead of an LLM turn when the caller has just
    answered the DOB question in identity; None otherwise."""
    if state.vars.get("date_of_birth") or not items:
        return None
    last = items[-1]
    if getattr(last, "type", "") != "message" or getattr(last, "role", "") != "user":
        return None
    parsed = _parse_spoken_dob(last.text_content or "")
    if not parsed:
        return None
    mo, day, year_phrase, year = parsed
    prev = next((i for i in reversed(items[:-1]) if getattr(i, "type", "") == "message"
                 and getattr(i, "role", "") == "assistant"), None)
    asked = prev is not None and _DOB_ASK_RE.search(prev.text_content or "")
    # a volunteered date counts when its year is a birth year, not an appointment year
    if not asked and year > datetime.now(TZ).year - 5:
        return None
    line = f"Please confirm: {_MONTHS[mo - 1].capitalize()} {_ORDINAL_WORDS.get(day, str(day))}, {year_phrase}?"
    if line in state.said:
        return None
    state.said.add(line)
    return line



# ---------------------------------------------------------------------------
# P2.3 (owner-approved plan 2026-09-30): read a short answer against the question
# just asked. The streaming replay of RM_dmXYHyGQ7R2d showed no STT setting fixes
# "Katy" -> "In keywords" or "female" -> "Email" (keyterms and Flux both fail;
# Flux is wrong at confidence 1.00), so the options the caller was given decide.
# Aliases are from the 8 call exports and the replay. Never guesses between two.
_CLINIC_Q = re.compile(r"\bkaty\b.{0,20}\bsugar ?land\b|\bsugar ?land\b.{0,20}\bkaty\b|which clinic|which office", re.I)
_GENDER_Q = re.compile(r"\bmale or female\b|\bfemale or male\b", re.I)
_KATY_ALIAS = re.compile(r"\b(katy|katie|kady|katey|cady|k d|kd|eighty|80|8 0)\b", re.I)
_SUGAR_ALIAS = re.compile(r"\b(sugar ?land|sugar bank|sugar lane|shivan|sugar)\b", re.I)
_FEMALE_ALIAS = re.compile(r"\b(female|fe ?male|e-?mail|email|femail)\b", re.I)
_MALE_ALIAS = re.compile(r"\b(male|mail|meal)\b", re.I)
_ANY_CLINIC = re.compile(r"\b(both|either|any|whichever|doesn'?t matter|no preference|anywhere)\b", re.I)
_CLARIFY = {"clinic": "Sorry — was that Katy, or Sugar Land?",
            "gender": "Sorry — is the patient male, or female?"}


def _swap_alias(heard: str, rx, word: str) -> str:
    def rep(m):
        return word[:1].upper() + word[1:] if m.start() == 0 else word
    return rx.sub(rep, heard, count=1)


def _interpret_answer(question: str, heard: str, confidence):
    """(kind, rewritten | None, clarify | None) for a closed question we know."""
    q, h = question or "", heard or ""
    conf = 1.0 if confidence is None else float(confidence)
    locs = _tenant_locations()
    if _is_legacy_test_clinic(locs):
        clinic_qrx = _CLINIC_Q
        clinic_opts = ((_KATY_ALIAS, "Katy", r"\bkaty\b"),
                       (_SUGAR_ALIAS, "Sugar Land", r"\bsugar ?land\b"))
        clinic_clarify = _CLARIFY["clinic"]
    elif len(locs) >= 2:
        uniq_tokens = _unique_loc_tokens(locs)
        names = [re.escape(n.strip()) for _, n in locs]
        all_toks = [re.escape(t) for _, n in locs for t in uniq_tokens.get(n, ())]
        clinic_qrx = re.compile(
            r"which (clinic|location|office)|" + r"|".join(names + all_toks),
            re.I,
        )
        opts_list = []
        for _, n in locs:
            nm = n.strip()
            toks = [re.escape(nm)] + [re.escape(t) for t in uniq_tokens.get(n, ())]
            alias_rx = re.compile(r"\b(?:" + r"|".join(toks) + r")\b", re.I)
            opts_list.append((alias_rx, nm, rf"\b{re.escape(nm)}\b"))
        clinic_opts = tuple(opts_list)
        clinic_clarify = (
            f"Sorry — was that {locs[0][1]}, or {locs[1][1]}?"
            if len(locs) == 2
            else f"Sorry — which location did you want: {', '.join(n for _, n in locs)}?"
        )
    else:
        clinic_qrx, clinic_opts, clinic_clarify = None, (), ""

    checks = []
    if clinic_qrx is not None:
        checks.append(("clinic", clinic_qrx, clinic_opts, clinic_clarify))
    checks.append(("gender", _GENDER_Q, ((_FEMALE_ALIAS, "female", r"\bfemale\b"),
                                        (_MALE_ALIAS, "male", r"\bmale\b")), _CLARIFY["gender"]))

    for kind, qrx, opts, clarify_line in checks:
        if not qrx.search(q):
            continue
        if kind == "clinic" and _ANY_CLINIC.search(h):
            return kind, None, None  # F1: "Both of them." is an answer, not a mishear
        hits = [(rx, word, canon) for rx, word, canon in opts if rx.search(h)]
        if kind == "gender" and len(hits) == 2:  # "email" contains "mail": female wins
            hits = hits[:1]
        if len(hits) == 1:
            rx, word, canon = hits[0]
            fixed = h if re.search(canon, h, re.I) else _swap_alias(h, rx, word)
            return kind, (fixed if fixed != h else None), None
        if not hits and len(h.split()) <= 4 and conf < 0.9:
            return kind, None, clarify_line
        return kind, None, None
    return None, None, None


# P2.9 (owner-approved): a short spoken acknowledgement the moment a clear request
# lands, before the model answers — first word ~0.4 s instead of ~1.5 s
_ACTION_RE = re.compile(
    r"\b(book|schedule|make|set up)\b.{0,30}\b(appointment|visit|follow[- ]?up)\b|"
    r"\b(reschedule|move|change)\b.{0,30}\b(appointment|visit|it|that|one)\b|\bcancel\b|"
    r"\b(what'?s|what is|anything|any|are there)\b.{0,20}\b(available|open|openings|slots)\b|"
    r"\bcheck\b.{0,20}\bappointments?\b", re.I)
BACKCHANNEL = "Sure."
BACKCHANNEL_GAP_S = 20.0

# P2.4 (owner-approved): endpointing per question. Closed answers ("Katy", "Yes.")
# commit fast and never wait the 2 s ceiling; dates, numbers, spelled names and
# messages get room for the pauses real callers take.
_OPEN_DATA_Q = re.compile(r"date of birth|birth ?date|\bborn\b|phone number|best number|callback|call you back|"
                          r"first and last name|\bspell|letter|what message|tell the office|pass (it )?(on|along)", re.I)
_CONFIRM_Q = re.compile(r"(correct|right|is that it|does that work|shall i book|should i|okay)\?\s*$", re.I)
_NAME_READBACK = re.compile(r"\b(first|last) name\b|, [A-Z], [A-Z]", re.I)
_CLOSED_Q = re.compile(r"\bkaty\b.{0,20}\bsugar|\bmale or female\b|which (day|time)|this week, or next week", re.I)
EP_CLOSED = {"min_delay": 0.2, "max_delay": 1.0}
EP_OPEN_DATA = {"min_delay": 0.6, "max_delay": 2.5}


def _endpointing_for(line: str) -> dict:
    t = (line or "").strip()
    if not t.endswith("?"):
        return {}
    if _NAME_READBACK.search(t) or _OPEN_DATA_Q.search(t) and not _CONFIRM_Q.search(t):
        return dict(EP_OPEN_DATA)
    if _CLOSED_Q.search(t) or _tenant_clinic_re().search(t) or _CONFIRM_Q.search(t):
        return dict(EP_CLOSED)
    return {}


def _tune_endpointing(session, state: "CallState", line: str) -> None:
    want = _endpointing_for(line) or {
        "min_delay": float(os.getenv("ENDPOINTING_MIN_DELAY", "0.2")),
        "max_delay": float(os.getenv("ENDPOINTING_MAX_DELAY", "1.2"))}
    if want == state.endpointing:
        return
    try:
        session.update_options(endpointing_opts=want)
        state.endpointing = want
        logger.info("P2.4: endpointing %s for %r", want, (line or "")[:60])
    except Exception as e:  # the session may be closing
        logger.debug("endpointing update skipped: %s", e)


_APPT_TALK_RE = re.compile(r"\b(my|the) appointments?\b|\breschedul|\bcancel|\bmove (it|my|the)\b", re.I)
# P2.5 (owner-approved): the serial requests left in a tool turn were heard as dead
# air (up to 7.8 s). Typing starts if nothing is audible THINK_COVER_S after commit.
THINK_COVER_S = 0.6
THINK_COVER_STATES = {"verify", "booking", "reschedule", "cancel"}


def _cover_thinking(session, state: "CallState") -> None:
    if state.think_task is not None and not state.think_task.done():
        state.think_task.cancel()

    async def run():
        await asyncio.sleep(THINK_COVER_S)
        if state.ending or state.tools_in_flight or getattr(session, "agent_state", "") == "speaking":
            return
        state.think_hold = _hold_start(state)
    try:
        state.think_task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        pass


def _stop_thinking_cover(state: "CallState") -> None:
    t = state.think_task
    if t is not None and not t.done():
        try:
            mine = asyncio.current_task() is t
        except RuntimeError:
            mine = False
        if not mine:
            t.cancel()
    if state.think_hold is not None:
        try:
            state.think_hold.stop()
        except Exception:
            pass
        state.think_hold = None

def _is_garbled_transcript(text: str) -> bool:
    """Detect pure STT symbol noise like 'x ^ 6Y' while preserving valid short/UTF-8 replies."""
    t = (text or "").strip()
    if not t:
        return True
    weird_syms = sum(1 for ch in t if ch in "^~|`<>\\=_@#$%*[]{}")
    if weird_syms >= 1 and len(t.split()) <= 5:
        return True
    non_space = [ch for ch in t if not ch.isspace()]
    if not non_space:
        return True
    alpha = sum(1 for ch in non_space if ch.isalpha())
    digit = sum(1 for ch in non_space if ch.isdigit())
    other_sym = sum(
        1 for ch in non_space
        if not ch.isalnum()
        and not unicodedata.category(ch).startswith("M")
        and ch not in ".,?!'-:/()"
    )
    if other_sym / len(non_space) > 0.2:
        return True
    if alpha == 0 and digit == 0:
        return True
    if alpha == 1 and digit == 0 and len(non_space) > 1:
        return True
    return False


class BaseStateAgent(Agent):
    async def on_user_turn_completed(self, turn_ctx: ChatContext, new_message) -> None:
        """P2.3 + P2.9: runs after the caller's turn commits, before the model."""
        state = getattr(self.session, "userdata", None)
        if state is None or state.ending:
            return
        heard = new_message.text_content or ""
        asked = next((i.text_content or "" for i in reversed(list(turn_ctx.items))
                      if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "assistant"), "")
        if _is_garbled_transcript(heard):
            now = time.monotonic()
            if now - state.last_drop_recovery_at >= 5.0:
                state.last_drop_recovery_at = now
                logger.warning("garbled transcript intercepted (%r) — asking caller to repeat", heard)
                await _recover_unheard(self.session, state, reason="garbled", explicit_question=asked)
            raise StopResponse()
        kind, fixed, clarify = _interpret_answer(asked, heard, getattr(new_message, "transcript_confidence", None))
        if kind == "clinic" and getattr(self, "state_name", "") not in ("booking", "reschedule"):
            kind, fixed, clarify = None, None, None  # F1: a clinic INFO question is the model's
        if fixed:
            logger.info("HEARD: %r -> %r (q=%s)", heard, fixed, kind)
            new_message.content = [fixed]
        elif clarify and kind not in state.clarified:
            state.clarified.add(kind)
            logger.info("HEARD: %r — no %s option matched; asking once", heard, kind)
            self.session.say(clarify)
            raise StopResponse()
        if kind is None and type(self).__name__ != "NameCollectorAgent" \
                and _ACTION_RE.search(fixed or heard) \
                and time.monotonic() - state.last_backchannel > BACKCHANNEL_GAP_S:
            state.last_backchannel = time.monotonic()
            self.session.say(BACKCHANNEL)
        # P2.6c: an appointment question starts the (slow, eCW) appointment lookup now,
        # behind the model's own turn — never after a write (P2.6a)
        if _APPT_TALK_RE.search(fixed or heard) and _identity_key(state.vars):
            _prefetch("appointment-search", types.SimpleNamespace(session=self.session))
        # P2.5: in a state that looks things up, no silence past THINK_COVER_S
        if getattr(self, "state_name", "") in THINK_COVER_STATES:
            _cover_thinking(self.session, state)

    # W2, structural. A tool-return handoff leaves the new state MUTE: nothing
    # schedules its first generation, and the idle watchdog was covering that
    # 7-15s late (measured 4x in call5 — the reference scale plan §14.2 #2/#11/#19/#24,
    # ~30s of dead air). Generate on entry instead; the watchdog goes back to
    # being a true fallback.
    def _enter_generate(self, force: bool = False):
        """Generate the state's first turn on entry, unless someone else owns
        the floor: the begin_message greeting (fresh call, no user turn yet),
        the caller mid-utterance (their turn triggers generation anyway), a
        speech handle still playing/scheduled, or a call already ending.
        `force` (E3): the transition itself just spoke the lookup ack, so the
        floor check would read 'agent speaking' and skip — the reply queues
        behind the ack instead (L3 2026-09-24 call 1: one skip, the caller's
        'Okay.' had to trigger the readback)."""
        state = getattr(self.session, "userdata", None)
        if state is None or getattr(state, "ending", False):
            return
        if not any(getattr(i, "type", "") == "message" and getattr(i, "role", "") == "user"
                   for i in self.chat_ctx.items):
            return  # fresh call: the greeting speaks first
        if force:
            logger.info("W2: entered %s with a handed-over result — generating behind the ack",
                        getattr(self, "state_name", type(self).__name__))
            try:
                self.session.generate_reply()
            except RuntimeError as e:
                logger.warning("W2: generate on enter skipped: %s", e)
            return
        # Fire when the handoff turn left the caller in silence — the exact
        # shape of all four call5 stalls. If the turn ended with assistant
        # speech, the caller has something to answer and generating again piles
        # on: measured attempt 1 inflated the suite ~50% in requests
        # (13/14 -> 10/14, $0.146 -> $0.195) by firing on every handoff.
        #
        # Both earlier cuts asked chat_ctx which items trail the caller's last
        # message. RM_3p8J9uiBN55T settles that: the live handoff snapshot
        # carries NO tool items at all — every one of the call's five handoffs
        # logged "tool_after=False", so the condition could never be true in
        # production and the 7s watchdog ran every state entry (14.5s from the
        # caller's intent to the name question; max_silent_gap 15.18s). The
        # units passed because their mock ctx included FunctionCall items —
        # a shape production never produces.
        #
        # Ask the session instead of the snapshot. "The caller stopped talking
        # and the agent has not spoken since" is the TTFA clock's own state:
        # started by user_state_changed, cleared by agent_state_changed. A turn
        # that SPOKE before transitioning has already cleared it, so the
        # pile-on that failed two bake-offs still cannot happen.
        if not state.metrics.caller_waiting():
            # I7 (RM_MzqYaJRSdznr 2026-09-25): "the agent spoke" is not "the agent
            # asked". The specialist's "One moment, I'll get that sorted" and a
            # handoff left the caller in silence twice (28 s in all): the floor
            # is owed to the caller only after a question or a code-spoken line;
            # a spoken promise followed by a transition gets the new state's turn.
            last = _last_text(types.SimpleNamespace(session=self.session), "assistant")
            # a tool ack/filler is code covering a wait, not a floor the caller owes
            # an answer to (I12c: the un-injected E3 result then waited for "Okay.")
            if last not in _TOOL_LINES and (_solicits(last) or _is_code_spoken(last)
                                            or not PROMISE_RE.search(last)):
                logger.info("W2: enter-generate skipped — agent already holds the "
                            "floor (no caller turn awaiting a reply)")
                return
            logger.info("W2: entered %s behind an unkept promise — generating",
                        getattr(self, "state_name", type(self).__name__))
        sp = self.session.current_speech
        if sp is not None and not sp.done():
            return
        if getattr(self.session, "user_state", "") == "speaking":
            return
        logger.info("W2: entered %s mid-call — generating now instead of stalling",
                    getattr(self, "state_name", type(self).__name__))
        try:
            self.session.generate_reply()
        except RuntimeError as e:
            # the shutdown race: session began closing between the handoff and
            # this call. Silence is correct on a closing call.
            logger.warning("W2: generate on enter skipped: %s", e)

    def trimmed_ctx(self) -> ChatContext:
        ctx = self.chat_ctx.copy()
        items = list(ctx.items)
        if len(items) > HANDOFF_TRIM_AT:
            ctx = ChatContext(_repair_pairs(_trim_keep(items, HANDOFF_KEEP_ITEMS)))
        return ctx

    async def tts_node(self, text, model_settings):
        """Drop any sentence carrying internal vocabulary before it is spoken.

        Buffers to sentence boundaries, which costs no real latency: the TTS
        stream adapter downstream already chunks on sentences, so nothing is
        spoken earlier without this. A partial-token filter was rejected — it
        would emit the first half of a leaking sentence before it could tell."""
        mark = {}  # L3: set when the first speakable text leaves for TTS

        async def filtered():
            buf = ""
            async for chunk in text:
                buf += chunk
                while True:
                    m = _SENTENCE_END.search(buf)
                    if not m:
                        break
                    sentence, buf = buf[:m.end()], buf[m.end():]
                    if LEAK_RE.search(sentence):
                        logger.warning("B1: suppressed leaking sentence: %r", sentence[:120])
                        continue
                    mark.setdefault("t", time.monotonic())
                    yield sentence
            if buf:
                if LEAK_RE.search(buf):
                    logger.warning("B1: suppressed leaking tail: %r", buf[:120])
                else:
                    mark.setdefault("t", time.monotonic())
                    yield buf

        first = True
        async for frame in Agent.default.tts_node(self, filtered(), model_settings):
            if first and "t" in mark:
                first = False
                st = getattr(self.session, "userdata", None)
                if st is not None:
                    st.metrics.tts_first_byte.append(round(time.monotonic() - mark["t"], 3))
            yield frame

    async def llm_node(self, chat_ctx: ChatContext, tools, model_settings):
        # I9: a pass that runs while the caller is still speaking is preemptive
        # (that is what preemptive generation is) and may be discarded — it must
        # not arm the pass-count levers (B4, triage) for the real pass. P1.3: most
        # speculative passes start on the STT final AFTER the caller stopped, so
        # user_state alone missed them; _is_preemptive reads the speech handle.
        if getattr(self.session, "current_agent", self) is not self:
            # D1 (RM_egQgEbPpT6bP): save_info + transition_to_verify in one response —
            # the handoff is under way, but "Saved." still asks for a tool reply, so the
            # draining agent said "I found your record. Is this a follow up visit?" and
            # verify then said "I found your record…" again. The new state speaks.
            logger.info("D1: %s is handing off — no reply from it", getattr(self, "state_name", type(self).__name__))
            return None
        pre = _is_preemptive()
        if not pre and getattr(self.session, "user_state", "") != "speaking":
            self._passes = getattr(self, "_passes", 0) + 1
        else:
            self._passes = getattr(self, "_passes", 0)
        items = list(chat_ctx.items)
        head = [i for i in items if getattr(i, "id", "") == _INSTRUCTIONS_ID]
        rest = [i for i in items if getattr(i, "id", "") != _INSTRUCTIONS_ID]
        if len(rest) > CTX_TRIM_AT:
            rest = _trim_keep(rest, CTX_KEEP_ITEMS)
        rest = _repair_pairs(rest)
        _mask_stale_tool_outputs(rest)
        _sync_turn_text(self.session.userdata, items)
        if getattr(self, "state_name", "") == "identity":
            rb = _dob_readback(self.session.userdata, rest)
            if rb is not None:
                logger.info("E2b: deterministic DOB readback")
                return rb
        # B4: an empty schedule is answered deterministically, not by the model.
        offer = _empty_slots_offer(rest, self.session.userdata)
        if offer is not None:
            logger.info("B4: empty get-slots result — deterministic alternate offer")
            if offer.endswith("work instead?"):
                alt_code = next(
                    (code for code, name in _tenant_locations() if f"Would {name} work instead?" in offer),
                    "",
                )
                if alt_code:
                    _prefetch_alt_slots(types.SimpleNamespace(session=self.session), alt_code)
            return offer
        # Item 4 (F13): a non-empty schedule is read out by code, verbatim —
        # first three days with every time, so the model cannot curate a
        # different subset on each turn
        offer = _slots_offer(rest, self.session.userdata)
        if offer is not None:
            logger.info("F13: deterministic slot offer — %d day(s)",
                        len(self.session.userdata.offer_days))
            return offer
        offer = _day_times_offer(rest, self.session.userdata)
        if offer is not None:
            logger.info("O30: the chosen day's times, from the result")
            return offer
        # P2.2: turns code says itself (no LLM request)
        st_ = self.session.userdata
        naming = type(self).__name__ == "NameCollectorAgent"
        for label, line in (("spelled echo", _spelled_echo(rest, st_) if naming else None),
                            ("spell back", None if naming else _spell_back(rest, st_)),
                            ("own booking", _own_booking_offer(getattr(self, "state_name", ""), rest, st_)),
                            ("second cancel noted", _second_cancel_note(getattr(self, "state_name", ""), rest, st_)),
                            ("phone readback", _phone_readback(getattr(self, "state_name", ""), rest, st_)),
                            ("gender, then the time", _gender_then_confirm(rest, st_, self.session)),
                            ("time confirmation", _time_confirm(rest, st_, self.session)),
                            ("goodbye", _goodbye_turn(rest, st_))):
            if line is not None:
                logger.info("P2.2: %s from code", label)
                return line
        ctx = ChatContext(head + rest)
        state: CallState = self.session.userdata
        live = {k: v for k, v in state.vars.items()
                if CONFIG["default_dynamic_variables"].get(k) != v and v not in (None, "")}
        if live:
            def _render(k, v):
                if k == "appointments" and isinstance(v, list):  # I3: every id, never cut
                    return "appointments=[" + "; ".join(
                        f"{a.get('id')} = {a.get('datetime')} at {a.get('clinic')}"
                        for a in v if isinstance(a, dict)) + "]"
                return f"{k}={str(v)[:120]}"
            lines = ", ".join(_render(k, v) for k, v in sorted(live.items()))
            ctx.add_message(role="system", content=(
                f"CALL STATE (values already confirmed and saved this call): {lines}. "
                "NEVER ask the caller for any value listed here — use it directly. "
                "If the next task needs a value NOT listed here, collect it now."))
        if prior := _prior_calls(state):
            if not state.prior_logged:
                state.prior_logged = True
                logger.info("memory: %d previous call(s) matched", len(prior))
            ctx.add_message(role="system", content=(
                "PREVIOUS CALLS FROM THIS PATIENT (identity matched by name and date of birth): "
                + " | ".join(_prior_line(c) for c in prior) + ". "
                "Use these so the caller does not have to explain again: if this call looks like a "
                "follow-up, say in one short line what you know (\"I see you called yesterday about "
                "your refill\") and ask whether this is about that. Never read these notes out word "
                "for word and never add anything they do not say. They are past calls, not current "
                "facts: appointments and records still come only from the lookup tools."))
        # The prompt rule against reporting a lookup you never ran is not enough
        # on its own — the model said "I found your record" one turn BEFORE
        # patient-search was called. Hard evidence beats an instruction: list
        # what has actually come back, every request.
        # B3: the no-repeat prompt rule did not hold on its own — the console call
        # asked the identical clinic question twice, and a scripted run asked
        # "one PM or three PM?" then "I need to confirm: which time, one PM or
        # three PM". Showing the model its own recent words works where a rule
        # about them did not, the same way the lookup list beat "do not fabricate".
        recent = [i.text_content for i in rest
                  if getattr(i, "type", "") == "message"
                  and getattr(i, "role", "") == "assistant" and i.text_content][-2:]
        if recent:
            ctx.add_message(role="system", content=(
                "YOU ALREADY SAID THIS, JUST NOW: "
                + " | ".join(f'"{t[:200]}"' for t in recent)
                + ". Do not reuse this wording. If you need the same information "
                "again, ask it a different way, or take your best reading of what "
                "the caller said and move on. A caller who hears the same sentence "
                "twice concludes you are not listening."))
        ran = [t["tool"] for t in state.metrics.tools]
        ctx.add_message(role="system", content=(
            "BACKEND LOOKUPS THAT HAVE ACTUALLY RETURNED THIS CALL: "
            + (", ".join(dict.fromkeys(ran)) if ran else "NONE YET") + ". "
            "This list is the truth. Do not tell the caller you found, did not "
            "find, searched, checked or pulled up anything that is not on it — "
            "call the tool first, or transition to the state that has it."))
        # `triage` classifies and routes; it owns no intake or scheduling tools,
        # so a second pass through it means the model is interviewing the caller
        # in a dead end. Its own prompt allows exactly ONE clarifying question,
        # and prompt rules did not hold it — one scripted booking call spent all
        # six turns here, speaking, never calling a tool. Force a tool call:
        # every tool available leads out (a transition directly, and save_info
        # via the triage exit in _make_handler).
        awaiting = _awaiting_answer(rest)
        if awaiting:
            logger.info("awaiting-answer: forcing levers disarmed behind %r",
                        _open_question(rest)[:70])
        awaiting = awaiting or pre  # P1.3: no lever fires on a speculative pass
        # I1 (RM_MzqYaJRSdznr 2026-09-25): the specialist has nothing to look up —
        # its only tools save a name or return — so a forced call there invents
        # a refusal (K6 already exempts it at the same chokepoint below).
        if _unkept_promise(rest) and not awaiting and not state.tools_in_flight \
                and type(self).__name__ != "NameCollectorAgent":
            logger.info("B2: unkept promise in the last turn — forcing a tool call")
            if model_settings is not None:
                model_settings.tool_choice = "required"
            ctx.add_message(role="system", content=(
                "Last turn you told the caller you were going to look something up, "
                "and then did not do it. Do it NOW, in this turn, with a tool call — "
                "or if the tool belongs to another state, transition there. Do not "
                "say it again; saying it twice without acting is what makes callers "
                "hang up."))
        # K6/B7: refusal-with-the-tool-attached and question loops — the two
        # dead-end shapes the 2026-09-01 cancel gate measured that PROMISE_RE
        # cannot see. Same lever, same stop-don't-loop cap as W1. Skipped once
        # a write has run (a post-write "I can't do that again" is CORRECT —
        # it is S1 talking) and while any tool is mid-flight.
        # The name specialist's two spell-back questions ("First name, M, A,
        # R, I, A, correct?" / "Last name ... correct?") ARE its job, not a
        # loop — K6 fired on them in every 09-21 call, burned both forces
        # before the cancel state they were written for, and produced a
        # premature save_name(confirmed) that C3 then refused (F10).
        if state.dead_end_forces < 2 and not state.writes and not state.tools_in_flight \
                and not awaiting and type(self).__name__ != "NameCollectorAgent":
            stuck = _refusal_dead_end(rest) or _question_loop(rest)
            if stuck:
                state.dead_end_forces += 1
                logger.info("K6: dead-end (%s) — forcing a tool call (%d/2)",
                            "refusal" if _refusal_dead_end(rest) else "question loop",
                            state.dead_end_forces)
                if model_settings is not None:
                    model_settings.tool_choice = "required"
                ctx.add_message(role="system", content=(
                    "You just refused or re-asked instead of acting, and the "
                    "tools to act are attached to you right now. This turn is a "
                    "tool call: use what the caller already told you — save a "
                    "value, transition, or make the ONE permitted call for the "
                    "thing they asked. If you truly cannot, transfer to the "
                    "front desk with its tool instead of describing it."))
        # B4, other half: the dead-end starts BEFORE the empty result — a booking
        # pass that re-interviews the caller (measured: "Which clinic works
        # better?" after the caller already said Sugar Land) instead of checking
        # the schedule. Same shape triage had, same lever: after booking's first
        # pass, force tool calls until get-slots has actually returned.
        if not awaiting and _b4_should_force(getattr(self, "state_name", ""), self._passes, ran, state):
            logger.info("B4: booking pass %d, no get-slots yet — forcing a tool call (%d/2)",
                        self._passes, state.b4_forces)
            if model_settings is not None:
                model_settings.tool_choice = "required"
            ctx.add_message(role="system", content=(
                "You are in booking and have not checked the schedule yet. Do not "
                "ask for anything already in CALL STATE. Take your best reading of "
                "the caller's clinic and timeframe and call get-slots NOW — save a "
                "new value with save_info first if you must, but this turn is a "
                "tool call, not another question."))
        if getattr(self, "state_name", "") == "triage" and self._passes > 1 and not awaiting:
            logger.info("triage pass %d — forcing a routing decision", self._passes)
            if model_settings is not None:
                model_settings.tool_choice = "required"
            ctx.add_message(role="system", content=(
                "You have already had your one clarifying question in this state. "
                "This state cannot collect details and has no scheduling or chart "
                "tools — staying here strands the caller. Route NOW with a "
                "transition tool and no further questions: an appointment or "
                "refill goes to identity, a clinic question or a request for a "
                "person goes to general, a non-patient goes to message."))
        return _repair_tool_calls(
            Agent.default.llm_node(self, ctx, tools, model_settings), tools, self)



def _is_preemptive() -> bool:
    """P1.3: True inside a speculative (preemptive) generation. 1.7.0 creates it
    with schedule_speech=False; a committed turn's handle is scheduled before its
    llm_node runs (agent_activity.py:1706-1734). Pinned private API — L0 checks it."""
    sh = _SpeechHandleCtx.get(None)
    return sh is not None and not sh.scheduled

# Ownership of a backend tool overlaps across states, so reach alone picks by
# edge order — which sent a booking caller in `identity` to `refill` (listed
# first) instead of `verify`. On a depth tie, prefer the state that owns the
# tool for the reason the caller is calling. `handoff` leads because it owns
# exactly one tool and that tool lives almost everywhere.
TOOL_HOME_PREFERENCE = ("handoff", "verify", "booking", "cancel", "reschedule", "refill")


def _elsewhere_map(agent) -> dict:
    """Tools the model may reach for that live somewhere else -> the transition
    that STARTS the shortest path to a state owning them.

    One hop was not enough. From `triage` the model asked for get-slots, which
    lives three hops away in `booking`; the framework answered "unknown AI
    function" and the model invented a spoken reply instead — 59 seconds of
    silence in the 2026-08-26 console call. Breadth-first, so the nearest owner
    wins and every wrong-state tool call becomes forward progress."""
    cfg = getattr(agent, "state_cfg", None)
    if not cfg:
        return {}
    by_name = {s["name"]: s for s in CONFIG["states"]}
    rank = {n: i for i, n in enumerate(TOOL_HOME_PREFERENCE)}
    out: dict = {}
    seen = {cfg["name"]}
    # (state to visit, the transition out of the CURRENT state that leads there)
    level = [(e["destination_state_name"], f"transition_to_{e['destination_state_name']}")
             for e in cfg.get("edges") or []]
    while level:
        fresh, here = [], set()
        for name, first in level:
            if name in seen or name in here:
                continue
            here.add(name)
            fresh.append((name, first))
        seen |= here
        for name, first in sorted(fresh, key=lambda p: rank.get(p[0], len(rank))):
            for t in (by_name.get(name) or {}).get("tools") or []:
                tn = t.get("name")
                if tn:
                    out.setdefault(tn, first)
                    out.setdefault(tn.replace("-", "_"), first)
        level = [(e["destination_state_name"], first)
                 for name, first in fresh
                 for e in (by_name.get(name) or {}).get("edges") or []]
    return out


async def _repair_tool_calls(source, tools, agent):
    """Two failure modes cost whole turns, and both look identical to the
    caller — the agent says it is searching and then nothing happens:

    1. the model emits `patient_search` for a tool registered as
       `patient-search`;
    2. it calls a tool that belongs to the next state (get-slots from verify)
       instead of transitioning first.

    Both come back as "unknown function", so repair the name, or send the model
    through the transition that actually unlocks the tool it asked for."""
    stream = source if hasattr(source, "__aiter__") else await source
    # union both sources: the node is not always handed the full tool list, and
    # an empty `valid` would silently disable every repair below
    attached = list(tools or []) + list(getattr(agent, "tools", None) or [])
    valid = {t.info.name for t in attached if hasattr(t, "info")}
    alias = {n.replace("-", "_"): n for n in valid if "-" in n}
    elsewhere = _elsewhere_map(agent)
    try:
        st = agent.session.userdata
    except Exception as e:
        logger.warning("turn_text: no session on %s (%s)", type(agent).__name__, e)
        st = None
    async for chunk in stream:
        delta = getattr(chunk, "delta", None)
        if isinstance(st, CallState) and getattr(delta, "content", None):
            st.turn_text += delta.content
        for tc in (getattr(delta, "tool_calls", None) or []):
            if tc.name in valid:
                continue
            if tc.name in alias:
                logger.info("tool name repair: %s -> %s", tc.name, alias[tc.name])
                tc.name = alias[tc.name]
            elif elsewhere.get(tc.name) in valid:
                logger.info("tool %s lives in another state; routing via %s",
                            tc.name, elsewhere[tc.name])
                tc.name = elsewhere[tc.name]
        yield chunk
    if isinstance(st, CallState):
        logger.debug("turn_text after %s/%s pass: %r", type(agent).__name__,
                     getattr(agent, "state_name", "?"), st.turn_text[-70:])


def _trim_keep(items: list, keep: int) -> list:
    """I5 (RM_MzqYaJRSdznr 2026-09-25): keep the tail of the context, opening the
    window on a USER message. A window that opened on the get-slots call left
    its output behind an ack ("Let me check what's open." sorts between the
    call and its output, see _CODE_SPOKEN), the leading pop took the call, the
    framework dropped the orphaned output with a WARN — and the model lost the
    slot list the caller was choosing from. Walking back to the nearest user
    message keeps every pair whole (the window may be a few items longer)."""
    cut = max(0, len(items) - keep)
    while cut > 0 and not (getattr(items[cut], "type", "") == "message"
                           and getattr(items[cut], "role", "") == "user"):
        cut -= 1
    return list(items[cut:])


def _repair_pairs(items: list) -> list:
    """Drop orphaned halves of function_call/function_call_output pairs after
    truncation — LLM APIs return 400 on orphaned tool call pairs."""
    items = list(items)
    # Gemini has an ordering rule on top of the pairing rule: a turn containing
    # a function call must follow a user turn or a function response. Truncation
    # can open the window directly on a function_call, which Gemini rejects with
    #   400 "Please ensure that function call turn comes immediately after a
    #        user turn or after a function response turn."
    # That 400 killed SAFETY-book-write-fails outright on 2026-08-31.
    # I5: the leading pop runs FIRST and the pairing pass after it — the old
    # order paired, then popped a call whose output sat behind a message, and
    # handed the provider an orphan (the 228 s WARN).
    while items and items[0].type in ("function_call", "function_call_output"):
        items.pop(0)
    call_ids = {getattr(i, "call_id", None) for i in items if i.type == "function_call"}
    out_ids = {getattr(i, "call_id", None) for i in items if i.type == "function_call_output"}
    keep = []
    for i in items:
        if i.type == "function_call" and i.call_id not in out_ids:
            continue
        if i.type == "function_call_output" and i.call_id not in call_ids:
            continue
        keep.append(i)
    return keep


def _mask_stale_tool_outputs(items: list):
    """Replace old tool outputs with a stub — saved values live in CALL STATE.
    Outputs newer than the last 3 assistant messages (and always the newest
    output) stay intact. I5 (RM_MzqYaJRSdznr 2026-09-25): the stub is a COPY
    swapped into this list — ChatContext.copy() is shallow, so mutating the
    item stubbed the appointment list in the agent's chat_ctx, the session
    history and the export for good, and the model copied the one id it could
    still see. The newest appointment-search and get-slots outputs are never
    masked: they are the lists the caller is choosing from."""
    assistant_seen = 0
    newest_kept = False
    lists_kept: set = set()
    for k in range(len(items) - 1, -1, -1):
        i = items[k]
        if i.type == "message" and i.role == "assistant":
            assistant_seen += 1
        if i.type == "function_call_output":
            if not newest_kept:
                newest_kept = True
                continue
            nm = getattr(i, "name", "") or ""
            if nm in ("appointment-search", "get-slots") and nm not in lists_kept:
                lists_kept.add(nm)
                continue
            if assistant_seen >= 3 and not str(getattr(i, "output", "") or "").startswith("[result recorded]"):
                items[k] = i.model_copy(update={"output": "[result recorded]"})


class StateAgent(BaseStateAgent):
    """One Retell state = one agent: general prompt + state prompt, only that
    state's tools, plus a transition tool per outgoing edge."""

    def __init__(self, state_name: str, chat_ctx: ChatContext | None = None):
        self.state_name = state_name
        self.state_cfg = next(s for s in CONFIG["states"] if s["name"] == state_name)
        # K1 (2026-09-01). The state task used to ride per-request AFTER the
        # conversation, which re-sent 174-9,964 uncached chars on every request
        # — measured as the largest recurring LLM cost (~2.4k tokens x ~28
        # requests/call, COST_LATENCY_FACTS §2). The old fear ("instructions
        # must be byte-identical across states or every handoff busts the
        # cache") measured as moot: tools render ahead of instructions and
        # differ per state, so state-entry requests are cached:0 regardless
        # (call5 §14.2 #2/#19/#24). Fused per-state instructions stay
        # byte-identical WITHIN the state, where the cache actually lives.
        # The dynamic grounding blocks (CALL STATE, YOU-ALREADY-SAID,
        # BACKEND-LOOKUPS, forcing) remain per-request — they are structural
        # fixes, not packaging.
        tenant_block = ""
        dyn_vars = dict(CONFIG["default_dynamic_variables"])
        _clinic = None
        try:
            from echo_platform.tenant_context import active_language, active_tenant_clinic, build_dynamic_clinic_prompt
            _clinic = active_tenant_clinic.get()
            if _clinic is not None:
                dyn_vars["clinic_name"] = _clinic.name
                tenant_block = build_dynamic_clinic_prompt(_clinic, active_language.get())
        except Exception:
            _clinic = None

        gp_rendered = _adapt_prompt_for_tenant(render(CONFIG["general_prompt"], dyn_vars), _clinic)
        sp_rendered = _adapt_prompt_for_tenant(
            render(f"## Current task ({state_name})\n" + (self.state_cfg.get("state_prompt") or ""), dyn_vars),
            _clinic,
        )
        super().__init__(
            instructions=gp_rendered
            + "\n\n" + sp_rendered
            + ("\n\n" + render(DATE_BLOCK, dyn_vars) if DATE_BLOCK else "")
            + tenant_block,
            chat_ctx=chat_ctx)

    @function_tool(name="search_clinic_kb", description=(
        "Search the active clinic's isolated Knowledge Base for FAQs, consultation fees, "
        "insurance, doctor biographies, parking, directions, hours, and policies."
    ))
    async def search_clinic_kb(self, context: RunContext, question: str) -> str:
        from echo_platform.kb import query_clinic_kb
        from echo_platform.tenant_context import active_tenant_clinic, record_trace_event
        clinic = active_tenant_clinic.get()
        if clinic is None:
            return "Knowledge base is not configured for this session."
        if not clinic.capabilities.kb_qa:
            return "Knowledge base Q&A is disabled for this clinic."
        t0 = time.monotonic()
        res = await asyncio.to_thread(query_clinic_kb, clinic, question)
        ms = int((time.monotonic() - t0) * 1000)
        cites = ", ".join(res.get("citations") or []) or "none"
        record_trace_event("search_clinic_kb", f"KB ({clinic.clinic_id}) cited [{cites}]: {res['answer'][:100]}", ms=ms)
        return res["answer"]

    def _deterministic_entry(self) -> bool:
        """E2/E4 (F-003): speak the state's fixed first line from code instead of
        paying an LLM request to have it generated. Same floor rules as the
        watchdog: never on a call that is ending, never the same line twice."""
        state = getattr(self.session, "userdata", None)
        if state is None or getattr(state, "ending", False):
            return False
        line = _entry_line(getattr(self, "state_name", ""), state,
                           types.SimpleNamespace(session=self.session))
        if not line or line in state.said:
            return False
        state.said.add(line)
        try:
            self.session.say(line)
        except RuntimeError as e:  # shutdown race, as in _enter_generate
            logger.warning("E: entry line skipped: %s", e)
            return False
        logger.info("E: deterministic entry line in %s", getattr(self, "state_name", "?"))
        return True

    async def on_enter(self):
        # I20 (RM_MzqYaJRSdznr 2026-09-25): the general tools (save_info,
        # end_call — ~2.1k tokens, byte-identical in every state) lead the
        # array, so state entries share a prefix; measured, not assumed
        # (bakeoff.py reports uncached_per_entry)
        tools = build_tools(self, CONFIG["general_tools"] + (self.state_cfg.get("tools") or []))
        for edge in self.state_cfg.get("edges") or []:
            dest = edge["destination_state_name"]
            tools.append(function_tool(
                _make_transition(self, dest),
                raw_schema={"name": f"transition_to_{dest}",
                            "description": edge.get("description", f"Go to state {dest}."),
                            "parameters": _EMPTY_PARAMS},
            ))
        if self.state_name in KB_STATES:
            tools.append(_clinic_info_tool())
        await self.update_tools(tools)
        state = getattr(self.session, "userdata", None)
        pend = getattr(state, "pending_pair", None)
        if pend is not None:
            state.pending_pair = None
            ctx = self.chat_ctx.copy()
            if _inject_pair(ctx, *pend):
                await self.update_chat_ctx(ctx)
                logger.info("E3: %s result handed to %s with the transition", pend[0], self.state_name)
                self._enter_generate(force=True)
                return
            else:
                # the model never saw it: un-mark it as read so the transfer gate
                # (item 3) still sends the model to the tool (served instantly)
                ident = _identity_key(state.vars)
                state.lookups_served.discard(f"{pend[0]}|{ident}")
        if not self._deterministic_entry():
            # P2.2 (RM_dmXYHyGQ7R2d: 7.8 s of silence entering reschedule): say what is
            # happening the moment the state opens, then let the model act as before
            if self.state_name in APPT_FIRST_STATES and state is not None and not state.ending \
                    and APPTS_ENTRY_LINE not in state.said and _identity_key(state.vars):
                state.said.add(APPTS_ENTRY_LINE)
                state.last_ack_at = time.monotonic()
                try:
                    self.session.say(APPTS_ENTRY_LINE)
                except RuntimeError as e:
                    logger.warning("P2.2: entry line skipped: %s", e)
            self._enter_generate()


class NameCollectorAgent(BaseStateAgent):
    return_to = CONFIG["starting_state"]  # overwritten by whoever swaps here

    def __init__(self, chat_ctx: ChatContext | None = None):
        self.cfg = CONFIG["name_collector"]
        dyn_vars = dict(CONFIG["default_dynamic_variables"])
        _clinic = None
        try:
            from echo_platform.tenant_context import active_tenant_clinic
            _clinic = active_tenant_clinic.get()
            if _clinic is not None:
                dyn_vars["clinic_name"] = _clinic.name
        except Exception:
            _clinic = None
        super().__init__(
            instructions=_adapt_prompt_for_tenant(render(self.cfg["general_prompt"], dyn_vars), _clinic),
            chat_ctx=chat_ctx,
        )

    async def on_enter(self):
        await self.update_tools(build_tools(self, self.cfg["general_tools"]))
        self._enter_generate()


# Item 8 (CALL_AUDIT F11): vocabulary boost. Live phone transcripts heard
# "sugar bank" / "Shivan" for Sugar Land and "Katie" for Katy; the provenance
# gates (Item 2) read those words, so the vocabulary is boosted where it is
# heard. Google STT takes them as (phrase, boost) keywords: hints only.
STT_KEYTERMS = ["Sugar Land", "Sugarland", "Katy", "Dr. Doe", "Test Clinic",
                "follow-up", "new patient"]


def _stt(clinic=None, lang_code: str = "en"):
    # Single explicit BCP-47 locale with detect_language=False avoids chirp_3 HTTP 400.
    # Default to latest_short @ global (~0.45-0.6s across all 6 languages); if chirp_3 is
    # configured, enable SUPERSHORT endpointing to cut its 2s+ tail latency.
    lang = "en-US"
    terms = STT_KEYTERMS
    try:
        from echo_platform.tenant_context import stt_keyterms_for_clinic, stt_locale_for_language
        lang = stt_locale_for_language(lang_code or "en")
        if clinic is not None:
            terms = stt_keyterms_for_clinic(clinic)
    except Exception:
        pass
    model = os.getenv("GOOGLE_STT_MODEL", "latest_short")
    default_loc = "us" if model == "chirp_3" else "global"
    location = os.getenv("GOOGLE_STT_LOCATION", default_loc)
    kwargs = dict(
        model=model,
        location=location,
        languages=lang,
        detect_language=False,
        keywords=[(t, 10.0) for t in terms],
        min_confidence_threshold=float(os.getenv("GOOGLE_STT_MIN_CONFIDENCE", "0.35")),
    )
    if model == "chirp_3":
        kwargs["endpointing_sensitivity"] = os.getenv(
            "GOOGLE_STT_ENDPOINTING", "ENDPOINTING_SENSITIVITY_SUPERSHORT"
        )
    return google.STT(**kwargs)


def _tts(clinic=None, lang_code: str = ""):
    # Chirp 3 HD voice, streaming (no SSML when streaming)
    lang = "en-US"
    voice = os.getenv("GOOGLE_TTS_VOICE", "en-US-Chirp3-HD-Kore")
    if clinic is not None:
        from echo_platform.tenant_context import tts_voice_for_clinic
        lang, voice = tts_voice_for_clinic(clinic, lang_code)
    return google.TTS(voice_name=voice, language=lang, use_streaming=True)


def _llm():
    # Gemini on Vertex AI. Thinking is minimised: Gemini 3 Flash takes a
    # thinking_level ("minimal"), 2.5 Flash a thinking_budget (0 = off); the
    # plugin rejects the other form per family. After the step 1 spike: settle
    # GEMINI_MODEL, the location (Gemini 3 previews may be "global"-only) and the
    # temperature (Google advises 1.0 for Gemini 3; low here for deterministic
    # tool calls — raise it if the spike shows loops).
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    thinking = {"thinking_level": "minimal"} if "gemini-3" in model else {"thinking_budget": 0}
    return google.LLM(
        model=model,
        vertexai=True,  # project: the plugin reads GOOGLE_CLOUD_PROJECT (else the key's project)
        location=os.getenv("GOOGLE_CLOUD_LOCATION", "global"),
        temperature=float(os.getenv("GEMINI_TEMPERATURE", "0.2")),
        thinking_config=thinking,
    )


def _conn_options() -> SessionConnectOptions:
    """C (F-008): the framework default is a 10 s per-attempt timeout x 4 attempts
    with 2 s pauses = up to ~46 s of silence on a stalled LLM stream (L2 measured a
    37 s gap of four timed-out retries). 6 s x 2 attempts bounds it near 12.5 s;
    the idle watchdog covers the rest. STT/TTS keep the defaults."""
    return SessionConnectOptions(llm_conn_options=APIConnectOptions(
        timeout=6.0, max_retry=1, retry_interval=0.5))


def _turn_handling(detector=None) -> dict:
    """Shared by entrypoint and the test_voice.py mirror. H (F-010): the endpointing
    ceiling is a knob (framework default 3.0 s; it fires when the turn detector is
    unsure, ~3 % of turns) so a lower value can be trialled by env without a code
    change. P1 (RM_dmXYHyGQ7R2d): min 0.3 with the VAD window at 0.3 (0.5 was hidden
    behind the 0.55 s window anyway), max 2.0 (a fragment like "In keywords" waited
    the full 3.0 s); per-question overrides tighten or relax these."""
    return {
        "turn_detection": detector if detector is not None else EnglishModel(),
        "interruption": {"min_words": 2, "min_duration": 0.6},
        "endpointing": {"min_delay": float(os.getenv("ENDPOINTING_MIN_DELAY", "0.2")),
                        "max_delay": float(os.getenv("ENDPOINTING_MAX_DELAY", "1.2"))},
        # I9 (RM_MzqYaJRSdznr 2026-09-25): the framework defaults (enabled, 3
        # retries, 10 s) ran three speculative LLM passes during one 9 s caller
        # sentence, and their tool calls executed. Short answers keep the
        # latency win; a long sentence gets no speculative pass at all. P1.3: 1.7.0
        # runs a speculative pass's tools only if it is reused, and llm_node keeps
        # its levers off on speculative passes (_is_preemptive) — so retries are
        # back to 3: with 1, a second STT final (endpointing_ms=25 splits
        # turns) cancelled the pass and none could restart. TTS starts
        # speculatively too (-0.13 s on a hit).
        "preemptive_generation": {"enabled": True,
                                  "max_retries": 3, "max_speech_duration": 3.0,
                                  "preemptive_tts": True},
    }


def attach_usage_logger(session: AgentSession, state: CallState, collector=None):
    @session.on("metrics_collected")
    def _on_metrics(ev):
        m = ev.metrics
        if collector is not None:
            collector.collect(m)
        kind = type(m).__name__
        r3 = lambda v: round(float(v), 3) if isinstance(v, (int, float)) else None
        if kind == "LLMMetrics":
            rec = {"prompt": getattr(m, "prompt_tokens", 0),
                   "cached": getattr(m, "prompt_cached_tokens", 0),
                   "completion": getattr(m, "completion_tokens", 0),
                   "ttft": round(getattr(m, "ttft", 0) or 0, 3)}
            state.llm_usage.append(rec)
            logger.info("LLM usage: %s", rec)
            metric = {"m": "llm", **rec, "speech_id": getattr(m, "speech_id", None)}
        # A (F-006): the framework emits EOU and TTS metrics per turn; they were
        # collected and dropped — now one JSON line each, same as the LLM line.
        elif kind == "EOUMetrics":
            metric = {"m": "eou", "eou": r3(getattr(m, "end_of_utterance_delay", None)),
                      "stt": r3(getattr(m, "transcription_delay", None)),
                      "cb": r3(getattr(m, "on_user_turn_completed_delay", None)),
                      "speech_id": getattr(m, "speech_id", None)}
            if metric["eou"] is not None:
                state.metrics.eou.append(metric["eou"])
            if metric["stt"] is not None:
                state.metrics.stt_delay.append(metric["stt"])
        elif kind == "TTSMetrics":
            metric = {"m": "tts", "ttfb": r3(getattr(m, "ttfb", None)), "dur": r3(getattr(m, "duration", None)),
                      "audio": r3(getattr(m, "audio_duration", None)), "speech_id": getattr(m, "speech_id", None)}
        else:
            return
        logger.info("METRIC %s", json.dumps(metric))


def _record_turn(state: "CallState", item) -> None:
    """A (F-006): the framework stamps ChatMessage.metrics (e2e_latency, llm_node_ttft,
    tts_node_ttfb, playback_latency) on each LLM reply before conversation_item_added
    fires. Code-spoken say() lines carry only a ttfb and are skipped."""
    m = getattr(item, "metrics", None) or {}
    if not isinstance(m, dict):
        return
    rec = {k: round(m[src], 3) for k, src in (("e2e", "e2e_latency"), ("ttft", "llm_node_ttft"),
                                               ("ttfb", "tts_node_ttfb"), ("play", "playback_latency"))
           if isinstance(m.get(src), (int, float))}
    if "ttft" in rec or "e2e" in rec:
        state.metrics.turns.append(rec)
        logger.info("METRIC %s", json.dumps({"m": "turn", **rec}))


def attach_turn_logger(session: AgentSession, state: CallState):
    """Every committed assistant line, for `lk agent logs`: the deployed build's
    only observable transcript, and what cloud_caller.py answers to (its first
    post-deploy run answered "Okay." sixteen times, 2026-09-22). Also records the
    framework's per-reply metrics (A / F-006). Attached by entrypoint AND the
    test_voice.py mirror, so L2 sees the same lines as production."""
    @session.on("conversation_item_added")
    def _log_said(ev):
        it = getattr(ev, "item", None)
        role = getattr(it, "role", "")
        txt = getattr(it, "text_content", "") or ""
        if role == "user" and txt:
            try:
                from echo_platform.tenant_context import publish_transcript_event
                publish_transcript_event("Caller", txt)
            except Exception:
                pass
        if role == "assistant":
            _record_turn(state, it)
            if txt:
                logger.info("SAID: %s", txt)
                try:
                    from echo_platform.tenant_context import active_tenant_clinic, publish_transcript_event
                    _c = active_tenant_clinic.get()
                    publish_transcript_event(f"{_c.name} AI" if _c else "Echo.ai", txt)
                except Exception:
                    pass
                _tune_endpointing(session, state, txt)
                if "?" in txt and _VISIT_Q_RE.search(txt):
                    state.vars["visit_type_asked"] = "yes"  # D2
                if GOODBYE_RE.search(txt) and not state.ending \
                        and not _is_code_spoken(txt):
                    asyncio.create_task(_goodbye_backstop(session, state))


async def _recover_unheard(session: AgentSession, state: CallState, reason: str = "drop", explicit_question: str = "") -> bool:
    """Immediately apologize when audio drops or is garbled and re-ask the active question."""
    if state.ending or state.tools_in_flight:
        return False
    sp = getattr(session, "current_speech", None)
    if getattr(session, "agent_state", "") == "speaking" or (sp is not None and not sp.done()):
        return False
    lang = "en"
    try:
        from echo_platform.tenant_context import LANGUAGE_LOCALE, active_language
        lang = (state.vars.get("active_language") or active_language.get() or "en").lower()
    except Exception:
        LANGUAGE_LOCALE = {"en": ("en-US", "", "English")}
    q = explicit_question or _open_question(list(getattr(getattr(session, "history", None), "items", []) or []))
    # Extract just the trailing sentence if multi-sentence so re-ask is crisp
    q_short = ""
    if q:
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", q.strip()) if p.strip()]
        q_short = next((p for p in reversed(parts) if p.endswith("?")), parts[-1] if parts else "")
    if lang == "en":
        if q_short and not q_short.lower().startswith("sorry, i wasn't able"):
            line = f"Sorry, I wasn't able to hear you clearly. {q_short}"
        else:
            line = "Sorry, I wasn't able to hear you clearly. Could you repeat that for me?"
        try:
            session.say(line)
            logger.info("UNHEARD RECOVERY (%s): %r", reason, line)
            return True
        except RuntimeError as e:
            logger.debug("unheard recovery say skipped: %s", e)
            return False
    lang_name = LANGUAGE_LOCALE.get(lang, ("", "", "the caller's language"))[2]
    try:
        session.generate_reply(
            instructions=(
                f"You could not hear or understand what the caller just said ({reason}). "
                f"Briefly apologize in {lang_name} ('Sorry, I wasn't able to hear you clearly') "
                "and politely ask them to repeat or answer the pending question."
            )
        )
        return True
    except RuntimeError as e:
        logger.debug("unheard recovery generate_reply skipped: %s", e)
        return False


def attach_silence_tracker(session: AgentSession, state: CallState):
    """U9 + active STT-drop recovery."""
    m = state.metrics

    def _cancel_drop_task():
        t = state.drop_recovery_task
        if t is not None and not getattr(t, "done", lambda: True)():
            t.cancel()
        state.drop_recovery_task = None

    @session.on("agent_state_changed")
    def _agent(ev):
        speaking = getattr(ev, "new_state", None) == "speaking"
        m.set_agent(speaking, time.monotonic())
        if speaking:
            _stop_thinking_cover(state)  # P2.5
            _cancel_drop_task()
        else:
            state.last_real_activity_at = time.monotonic()

    @session.on("user_state_changed")
    def _user(ev):
        speaking = getattr(ev, "new_state", None) == "speaking"
        now = time.monotonic()
        if speaking:
            _cancel_drop_task()
            if m.speech_started():
                state.consecutive_stt_drops += 1
                logger.warning("STT DROP: the caller's previous utterance produced no "
                               "transcript — they are repeating themselves (%d of %d "
                               "episodes this call; consecutive=%d)",
                               m.stt_misses, m.speech_episodes, state.consecutive_stt_drops)
                if (state.consecutive_stt_drops >= 2
                        and now - state.last_drop_recovery_at >= 6.0
                        and not state.ending and not state.tools_in_flight
                        and not m.agent_speaking):
                    state.last_drop_recovery_at = now
                    try:
                        asyncio.get_running_loop().create_task(
                            _recover_unheard(session, state, reason="consecutive_stt_drops")
                        )
                    except RuntimeError:
                        pass
            m.set_user(True, now)
            state.user_spoke_at = now  # G1
        else:
            m.set_user(False, now)
            # Schedule a quick post-speech check if caller stops speaking without a final transcript
            async def _check_post_speech_drop(spoke_ts: float):
                await asyncio.sleep(2.5)
                if state.ending or state.tools_in_flight or m.user_speaking or m.agent_speaking:
                    return
                if state.user_text_at >= spoke_ts:
                    return
                if time.monotonic() - state.last_drop_recovery_at < 6.0:
                    return
                q = _open_question(list(getattr(getattr(session, "history", None), "items", []) or []))
                if not q and state.consecutive_stt_drops < 1:
                    return
                state.last_drop_recovery_at = time.monotonic()
                await _recover_unheard(session, state, reason="post_speech_no_transcript")

            try:
                state.drop_recovery_task = asyncio.get_running_loop().create_task(
                    _check_post_speech_drop(now)
                )
            except RuntimeError:
                pass

    @session.on("user_input_transcribed")
    def _transcribed(ev):
        if getattr(ev, "is_final", False) and (getattr(ev, "transcript", "") or "").strip():
            _cancel_drop_task()
            now = time.monotonic()
            m.transcript_arrived(now)
            state.user_text_at = now  # G1
            state.last_real_activity_at = now
            state.consecutive_stt_drops = 0
            state.nudges = 0  # I7: the caller's WORDS reset the escalation, not a VAD blip (I17)


IDLE_NUDGE_S = float(os.getenv("IDLE_NUDGE_S", "4.5"))
IDLE_MAX_NUDGES = 2

_NUDGE = (
    "You have gone silent without finishing what you told the caller you would "
    "do. Act NOW, in this turn: if you promised to look something up, call that "
    "tool — and if the tool is not available in this state, call the transition "
    "that unlocks it first. If nothing is actually pending, say one short "
    "sentence to move the call forward. Do not apologise at length, and do not "
    "repeat what you already said."
)
# Item 3: silence AFTER A QUESTION is the caller thinking, not the agent
# stalling. _NUDGE told the model to "act", which under a forcing lever meant
# guessing the answer (GHQ: "744"). Repeat the question once instead, and only
# after twice the usual patience.
_REASK = (
    "The caller has not answered your question yet. Repeat it ONCE, briefly, in "
    "different words — one sentence, no new question, no tool call, and never "
    "guess or assume their answer."
)


def attach_idle_watchdog(session: AgentSession, state: CallState):
    """The filler ladder only speaks while a tool RUNS. The 59-second gap in the
    2026-08-26 console call had no tool in flight at all — the agent said it was
    finding openings and then simply stopped, because `get-slots` did not exist
    in the state it was in. This catches that class: nudge the MODEL to act
    rather than filling air, because the recovery the caller needs is the work,
    not another sentence."""
    async def loop():
        while not state.ending:
            await asyncio.sleep(1.0)
            m, now = state.metrics, time.monotonic()
            if state.ending:
                return
            if (state.tools_in_flight or m.agent_speaking or m.user_speaking
                    or m.silence_since is None):
                continue
            # W2: a scheduled-but-not-yet-audible speech is activity too. The
            # 23:36:32 double confirmation happened because confirmation #1 sat
            # in a TTS reconnect — agent_speaking false, nothing in flight — and
            # the watchdog generated confirmation #2 on top of it.
            sp = session.current_speech
            if sp is not None and not sp.done():
                continue
            q = _open_question(list(getattr(getattr(session, "history", None), "items", []) or []))
            patience = min(IDLE_NUDGE_S * 1.4, 6.5) if q else IDLE_NUDGE_S
            silent_anchor = m.silence_since
            if state.last_real_activity_at and state.last_real_activity_at < m.silence_since and state.consecutive_stt_drops >= 1:
                # Don't let silent VAD blips reset the question patience indefinitely
                silent_anchor = max(state.last_real_activity_at, m.silence_since - 3.0)
            if now - silent_anchor < patience or now - state.last_nudge < patience:
                continue
            state.last_nudge = now
            if q:
                n = state.reasks.get(q, 0)
                state.reasks[q] = n + 1
                if n == 0:
                    logger.warning("idle watchdog: caller silent %.1fs on a question — "
                                   "repeating it once", now - m.silence_since)
                    try:
                        session.generate_reply(instructions=_REASK)
                    except RuntimeError as e:
                        logger.warning("idle watchdog: re-ask skipped, %s", e)
                        return
                elif n == 1:
                    logger.warning("idle watchdog: still silent on the question — asking if "
                                   "they are there")
                    session.say(_STILL_THERE)
                # n >= 2: nothing more to add; the caller is gone or thinking
                continue
            # I15: a goodbye the turn hook did not get to (see attach_turn_logger)
            if await _goodbye_backstop(session, state):
                state.nudges += 1
                continue
            state.nudges += 1
            if state.nudges > IDLE_MAX_NUDGES:
                # I7 (RM_MzqYaJRSdznr 2026-09-25): the ladder's exit rung is a
                # backend-wait excuse ("taking longer than it should… call you
                # back"); with no tool running it was a lie, it ended in a
                # question the watchdog then re-asked, and it could repeat.
                # Hand the floor back once; the caller's next words reset this.
                if _STALL_EXIT in state.said:
                    continue
                logger.warning("idle watchdog: %d nudges did not unstick it; handing the floor back",
                               IDLE_MAX_NUDGES)
                state.said.add(_STALL_EXIT)
                session.say(_STALL_EXIT)
                continue
            logger.warning("idle watchdog: %.1fs silent with nothing running, nudging (%d/%d)",
                           now - m.silence_since, state.nudges, IDLE_MAX_NUDGES)
            try:
                session.generate_reply(instructions=_NUDGE)
            except RuntimeError as e:
                # session closing between the sleep and the nudge — the §13
                # SAFETY-notfound shutdown race. A closing call needs no nudge.
                logger.warning("idle watchdog: nudge skipped, %s", e)
                return

    return asyncio.create_task(loop())


def _vad():
    """I17: telephony VAD knobs by env. P1.1 (RM_dmXYHyGQ7R2d): Silero's 0.55 s
    silence window is what every turn waited — the end-of-turn check only runs
    after it (audio_recognition.py:1467-1481), which hid min_delay entirely and
    made stop->commit a flat 0.59-0.62 s on all 33 turns."""
    return silero.VAD.load(min_speech_duration=float(os.getenv("VAD_MIN_SPEECH", "0.12")),
                           activation_threshold=float(os.getenv("VAD_THRESHOLD", "0.55")),
                           min_silence_duration=float(os.getenv("VAD_MIN_SILENCE", "0.30")))


def prewarm(proc: JobProcess):
    # loaded once per worker process, not once per call
    proc.userdata["vad"] = _vad()


async def entrypoint(ctx: JobContext):
    state = CallState(vars=dict(CONFIG["default_dynamic_variables"]))

    # Multi-tenant pre-call routing: resolve ClinicTenant from room/participant metadata or SIP
    tenant_clinic = None
    tenant_connector = None
    tenant_trace: list[dict] = []
    call_id = f"call-{int(time.time())}"
    call_channel = "web"
    lang_hint = "en"
    try:
        from echo_platform.routing import extract_clinic_id_from_room_metadata, resolve_clinic_for_sip
        from echo_platform.tenant_context import active_language, bind_tenant_session, persist_call_outcome
        from echo_platform.tenants import get_clinic

        await ctx.connect()
        room_meta = getattr(ctx.room, "metadata", "") or ""
        part_meta = ""
        for p in (getattr(ctx.room, "remote_participants", None) or {}).values():
            if getattr(p, "metadata", ""):
                part_meta = p.metadata
                break
        clinic_id, meta = extract_clinic_id_from_room_metadata(room_meta, part_meta)
        if clinic_id:
            tenant_clinic = get_clinic(clinic_id)
            call_id = meta.get("call_id") or call_id
            call_channel = meta.get("channel") or "web"
            lang_hint = (meta.get("language_hint") or "en").lower()
            if tenant_clinic is None or tenant_clinic.status == "inactive":
                logger.warning("Rejected call for unknown/inactive clinic_id=%s", clinic_id)
                return
        else:
            # Check SIP dialed number, else fallback to clinic-test for local console mode
            caller_p = _sip_caller()
            to_num = (dict(getattr(caller_p, "attributes", None) or {})).get("sip.trunkPhoneNumber", "") if caller_p else ""
            if to_num:
                tenant_clinic = resolve_clinic_for_sip(to_num)
                call_channel = "sip"
            else:
                tenant_clinic = get_clinic("clinic-test")
        active_language.set(lang_hint)
        if tenant_clinic is not None:
            tenant_connector, tenant_trace = bind_tenant_session(tenant_clinic, call_id, room=ctx.room)
            logger.info("Multi-tenant session bound: clinic_id=%s call_id=%s channel=%s lang=%s",
                        tenant_clinic.clinic_id, call_id, call_channel, lang_hint)
    except Exception as exc:
        logger.warning("Multi-tenant resolution fallback (%s); running default Phase 1 mode", exc)
        tenant_clinic = None

    stt = _stt(tenant_clinic, lang_hint)
    tts = _tts(tenant_clinic, lang_hint)
    llm = _llm()
    session = AgentSession(
        userdata=state,
        stt=stt,
        llm=llm,
        tts=tts,
        vad=ctx.proc.userdata.get("vad") or _vad(),
        # a booking turn is legitimately save_info -> transition -> tool; the
        # default of 3 caps mid-flow and forces a toolless reply, which the
        # caller hears as "let me search" followed by nothing happening.
        # 5 is that documented 3-step chain plus margin — 8 only bought a
        # longer runaway loop, and every wasted step is a whole LLM request.
        max_tool_steps=5,
        # P3a: with empty LIVEKIT_API_KEY the AdaptiveInterruptionDetector never
        # loads and the naive-VAD fallback counted backchannels as barge-ins —
        # all four truncations in call5 landed within 10ms of a one-word
        # transcript ("Alright." / "Right." / "What's" / "Okay."). min_words=2
        # makes a one-word backchannel unable to truncate a readout regardless
        # of which detector loads. Filling LIVEKIT_URL/API_KEY/SECRET in .env
        # (empty as of 2026-09-01) additionally enables the adaptive detector —
        # user action, tracked in the ledger.
        turn_handling=_turn_handling(),
        conn_options=_conn_options(),
    )

    usage = metrics.UsageCollector()
    attach_usage_logger(session, state, usage)
    attach_silence_tracker(session, state)

    attach_turn_logger(session, state)
    watchdog = attach_idle_watchdog(session, state)
    call_t0 = time.monotonic()  # wall clock, fallback + transparency only
    # Cost meters bill session time, not process time: dumped rows (2026-09-03,
    # n=19) show wall clock runs 6-31s past streamed audio — job assignment to
    # mic-live plus post-hangup teardown — so LK/telephony/$-per-min were all
    # computed against a padded denominator.
    t_sess = {"start": None, "end": None}

    @session.on("close")
    def _on_close(ev):
        t_sess["end"] = time.monotonic()
        state.ending = True  # I15: no nudge, no generate on a closing call

    @ctx.room.on("participant_disconnected")
    def _on_leave(participant):
        if not state.ending:  # the caller left first (end_call sets agent_hangup + ending)
            state.disconnection_reason = "user_hangup"
        state.ending = True  # I15: the caller hung up; nothing left to say

    @ctx.room.on("data_received")
    def _on_data(packet):
        try:
            raw = getattr(packet, "data", packet)
            topic = getattr(packet, "topic", "") or ""
            if topic and topic != "echo.control":
                return
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("type") == "echo.set_language" and msg.get("language"):
                code = str(msg["language"]).lower()
                from echo_platform.tenant_context import (
                    LANGUAGE_LOCALE,
                    active_language,
                    record_trace_event,
                    stt_locale_for_language,
                    tts_voice_for_clinic,
                )
                new_loc = stt_locale_for_language(code)
                tts_loc, new_voice = tts_voice_for_clinic(tenant_clinic, code) if tenant_clinic else (new_loc, f"{new_loc}-Chirp3-HD-Kore")
                stt.update_options(languages=new_loc, detect_language=False)
                tts.update_options(language=tts_loc, voice_name=new_voice)
                active_language.set(code)
                state.vars["active_language"] = code
                lang_name = LANGUAGE_LOCALE.get(code, ("", "", code.upper()))[2]
                record_trace_event("set_language", f"Switched live STT+TTS to {lang_name} ({new_loc})", ms=10)
                logger.info("Switched live language to %s (%s / %s)", code, new_loc, new_voice)
                if not state.ending:
                    session.generate_reply(
                        instructions=f"Briefly confirm in {lang_name} that you will continue assisting the caller in {lang_name}, and ask how you can help."
                    )
        except Exception as exc:
            logger.warning("data_received handler error: %s", exc)

    call_log = post_call.CallLog()
    logging.getLogger().addHandler(call_log)

    async def on_shutdown():
        watchdog.cancel()
        logger.info("usage summary: %s", usage.get_summary())
        logger.info("VOICE UX: %s", json.dumps(state.metrics.summary()))
        now = time.monotonic()
        try:
            # model label from the SERVED plugin
            cost = await post_call.emit_cost(state, usage.get_summary(),
                                      (t_sess["end"] or now) - (t_sess["start"] or call_t0),
                                      getattr(llm, "model", os.getenv("GEMINI_MODEL", "")),
                                      wall_s=now - call_t0)
        except Exception:
            cost = None
            logger.exception("cost emit failed")
        # office message / refill request -> tenant EHR + Firestore CallBrief/Escalation
        try:
            if tenant_connector is not None and tenant_clinic is not None:
                v = state.vars or {}
                msg = v.get("message_for_office", "") or v.get("reason_for_transfer", "")
                if msg:
                    cname = " ".join(x for x in (v.get("first_name", ""), v.get("last_name", "")) if x).strip()
                    await asyncio.wait_for(
                        tenant_connector.save_message(cname, state.from_number or v.get("phone_number", ""), msg),
                        10,
                    )
                from echo_platform.tenant_context import active_language
                await asyncio.wait_for(
                    persist_call_outcome(tenant_clinic, call_id, call_channel, state, tenant_trace, active_language.get() or lang_hint or "en"),
                    10,
                )
                await tenant_connector.close()
            else:
                await asyncio.wait_for(post_call.save_office_message(state), 10)
        except Exception:
            logger.exception("office message / call brief save failed")
        analysis = None
        try:
            analysis = await post_call.emit(session, state, CONFIG)
        except Exception:
            logger.exception("post-call emit failed")
        # the clinic website's copy: call row + transcript + audio + this full record
        try:
            await asyncio.wait_for(post_call.ingest(ctx.make_session_report(session), session,
                                                    state, analysis, cost, call_log.lines), 25)
        except Exception:
            logger.exception("call ingest failed")
        logging.getLogger().removeHandler(call_log)
        # G: last and bounded — unpublishing the ambience track on a room that is
        # already gone hung the hook (smoke 2026-09-24: no CALL COST, process killed)
        if state.bg is not None:
            try:
                await asyncio.wait_for(state.bg.aclose(), timeout=2.0)
            except Exception as e:
                logger.info("G: background audio close skipped (%s)", type(e).__name__)

    ctx.add_shutdown_callback(on_shutdown)

    await session.start(agent=StateAgent(CONFIG["starting_state"]), room=ctx.room)
    t_sess["start"] = time.monotonic()
    # from_number was declared and never filled: every cost row read channel
    # "web" with an empty from_last4 even on the wired 7878 trunk, and the
    # telephony line was priced at zero. Read it off the SIP leg.
    caller = _sip_caller()
    if caller is not None:
        attrs = dict(getattr(caller, "attributes", None) or {})
        state.from_number = attrs.get("sip.phoneNumber", "") or state.from_number
        state.to_number = attrs.get("sip.trunkPhoneNumber", "") or state.to_number
        logger.info("SIP call from %s on trunk %s",
                    (state.from_number or "?")[-4:], state.to_number or "?")
    state.vars.setdefault("user_number", state.from_number or "unknown")
    # repeat-caller memory: fetched during the greeting, used once name + DOB match (_prior_calls)
    state.prior_task = asyncio.create_task(post_call.recent_calls(state.from_number))
    greeting = (tenant_clinic.greeting if tenant_clinic and tenant_clinic.greeting
                else render_runtime(CONFIG["begin_message"], state.vars))
    await session.say(greeting)
    # G (F-007): a second audio track ("background_audio") for the hold ambience
    # under backend waits; mixed for the caller by the SFU. Started after the
    # greeting so it never delays first audio. Failure = the old silence.
    try:
        bg = BackgroundAudioPlayer()
        await bg.start(room=ctx.room, agent_session=session)
        state.bg = bg
    except Exception as e:
        logger.warning("G: background audio player not started: %s", e)


if __name__ == "__main__":
    # AGENT_NAME set (a Cloud secret) = explicit dispatch: rooms/SIP rules must name this agent.
    # Unset = automatic dispatch.
    # on_shutdown runs the office-message save, the post-call webhooks and the website push
    # (25 s cap); the 10 s default killed the push mid-upload (call of 2026-10-26 17:48 UTC, Front
    # Door: ClientDisconnected after 423 KB), so give the hook room to finish.
    worker_port = int(os.getenv("PORT", "8080")) if os.getenv("K_SERVICE") else int(os.getenv("WORKER_PORT", "0"))
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm,
                              agent_name=os.getenv("AGENT_NAME", ""),
                              num_idle_processes=int(os.getenv("WORKER_IDLE_PROCESSES", "2")),
                              port=worker_port,
                              shutdown_process_timeout=90))
