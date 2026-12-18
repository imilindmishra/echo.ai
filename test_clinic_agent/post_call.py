"""After the call: the office message to the EHR, plus optional (off by default)
cost log, Retell-shaped `call_analyzed` webhook and website push.

Nothing here posts anywhere unless its URL is set in the environment. Field
definitions for the (deferred) analysis come from post_call_analysis_data in
data/config.json.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time

import aiohttp

from test_clinic_agent import ehr

logger = logging.getLogger("test-clinic-agent.postcall")

# ---------------------------------------------------------------------------
# Per-call cost (Retell-style breakdown, computed client-side — LiveKit only
# meters usage, it cannot price BYO LLM/TTS/STT keys).
# LLM prices are $ per 1M tokens (input, output, cached-input).
# Other rates verified 2026-09-01 against vendor pricing pages (cost loop).
# ponytail: deferred (PLAN section 9) — still OpenAI/Deepgram-era rates; an unknown
# model (every Gemini id) prices at the fallback row. Re-price when cost tracking returns.
LLM_PRICES = {
    "gpt-5-nano":    (0.05, 0.40, 0.005),
    "gpt-4o-mini":   (0.15, 0.60, 0.075),
    "gpt-5.6-luna":  (0.20, 1.20, 0.020),
    # RM_MzqYaJRSdznr 2026-09-25 (model, issue 0): official OpenAI pricing fetched 2026-09-25
    "gpt-6-luna":    (0.10, 0.50, 0.010),
    "gpt-6-sol":     (2.00, 10.00, 0.200),
    # v2 (2026-09-29): developers.openai.com model page, fetched 2026-09-29
    "gpt-5.6-terra": (2.00, 12.00, 0.200),
    "gpt-5-mini":    (0.25, 2.00, 0.025),
}
# v2 stack (owner, 2026-09-29): terra; STT/TTS are Deepgram again since 2026-09-30.
STACK_VERSION = "v2"           # shown as "(v2)" beside the time on the call-costs page
TTS_PER_CHAR = 30.0 / 1e6      # Deepgram Aura-2 $0.03/1k chars
STT_PER_MIN = 0.0077           # Deepgram nova-3 streaming English (back from AssemblyAI 2026-09-30)
LK_PER_MIN = 0.01              # LiveKit agent session (Ship overage rate)
LK_SIP_PER_MIN = 0.004         # LiveKit SIP — ours regardless of whose DID it is
TWILIO_TRUNK_PER_MIN = 0.0034  # Twilio elastic trunk, inbound US local. Ours on the
                               # 7878 test number; on cutover the client's own trunk
                               # bills them, so flip TWILIO_TRUNK_OURS=0 then.
PARTICIPANT_PER_MIN = 0.0005   # WebRTC connection minutes, Ship overage. Multiplier
                               # is 1, not 2: the agent's own connection is inside the
                               # agent-session minute (LiveKit KB: agent minutes and
                               # participant minutes run 1:1 for one caller + one
                               # agent). SIP callers arrive over the SIP meter instead,
                               # so this line is web-only.
# All of the above are OVERAGE rates. Ship ($50/mo) includes 5,000 agent min,
# 150,000 connection min, 5,000 SIP min — below quota the true marginal cost is
# $0. Overage is what steady state looks like, so that is what we price.
# NOT metered, deliberately: downstream bandwidth. Voice-only Opus is ~0.015
# GB/hr => ~$0.00003/min at $0.12/GB, ~300x under the LiveKit line. Revisit if
# video is ever added.
LLM_LONG_CTX_TOKENS = 272_000  # per-REQUEST cliff, checked on the FULL prompt
LLM_LONG_IN_MULT = 2.0         # >272K prices the WHOLE request at 2x in / 1.5x out
LLM_LONG_OUT_MULT = 1.5
CACHE_WRITE_MULT = 1.25        # GPT-5.6 family bills cache WRITES at 1.25x uncached in


def llm_cost(requests, model: str):
    """Price each LLM request on its own, never on call totals.

    The >272K long-context surcharge is a per-request cliff applied to the whole
    request, and it triggers on the FULL prompt — cached tokens included, since
    they still occupy the context window. Summing a call's ~28 requests first
    would both fake-trigger the cliff and hide a single real one.

    Returns (base_$, cache_write_estimate_$, peak_prompt_tokens). The estimate is
    an upper bound: the API reports input_tokens_details.cache_write_tokens but
    livekit-plugins-openai 1.7.0 never maps it onto CompletionUsage, so we assume
    every uncached token was a cache write and charge the 0.25x delta.
    """
    pin, pout, pcache = LLM_PRICES.get(model, LLM_PRICES["gpt-5.6-luna"])
    base = write_est = 0.0
    peak = 0
    for r in requests:
        prompt = int(r.get("prompt") or 0)
        cached = min(int(r.get("cached") or 0), prompt)
        completion = int(r.get("completion") or 0)
        peak = max(peak, prompt)
        long_ctx = prompt > LLM_LONG_CTX_TOKENS
        i_mult = LLM_LONG_IN_MULT if long_ctx else 1.0
        o_mult = LLM_LONG_OUT_MULT if long_ctx else 1.0
        uncached = prompt - cached
        base += (uncached * pin * i_mult + cached * pcache * i_mult
                 + completion * pout * o_mult) / 1e6
        write_est += uncached * pin * (CACHE_WRITE_MULT - 1.0) * i_mult / 1e6
    return base, write_est, peak


async def emit_cost(state, summary, duration_s: float, model: str,
                    wall_s: float | None = None):
    """No LLM, independent of POSTCALL_ENABLED. Logs one line; POSTs the row only
    when COSTLOG_ENABLED=1 AND COSTLOG_WEBHOOK_URL is set (best-effort, never raises).
    Phone is stored as last-4 only — the cost table is a viewable page."""
    try:
        mins = max(duration_s, 0.0) / 60.0
        prompt = getattr(summary, "llm_prompt_tokens", 0) or 0
        cached = getattr(summary, "llm_prompt_cached_tokens", 0) or 0
        completion = getattr(summary, "llm_completion_tokens", 0) or 0
        tts_chars = getattr(summary, "tts_characters_count", 0) or 0
        stt_s = getattr(summary, "stt_audio_duration", 0.0) or 0.0
        is_sip = bool(state.from_number)
        # per-request when we have the requests; the call-total shape is only a
        # fallback (and cannot see the cliff — recorded in the row as requests=0)
        reqs = list(getattr(state, "llm_usage", None) or ())
        llm_base, cache_write_est, peak_prompt = llm_cost(
            reqs or [{"prompt": prompt, "cached": cached, "completion": completion}], model)
        sip_rate = LK_SIP_PER_MIN + (
            TWILIO_TRUNK_PER_MIN if os.getenv("TWILIO_TRUNK_OURS", "1") == "1" else 0.0)
        cost = {
            "llm": round(llm_base + cache_write_est, 5),
            "tts": round(tts_chars * TTS_PER_CHAR, 5),
            "stt": round((stt_s / 60.0) * STT_PER_MIN, 5),
            "livekit": round(mins * LK_PER_MIN, 5),
            "participants": 0.0 if is_sip else round(mins * PARTICIPANT_PER_MIN, 5),
            "telephony": round(mins * sip_rate, 5) if is_sip else 0.0,
        }
        cost["total"] = round(sum(cost.values()), 5)
        row = {
            "version": STACK_VERSION,
            "call_id": state.call_id,
            "duration_s": round(duration_s, 1),
            # wall_s > duration_s = setup + teardown padding; rows before
            # 2026-09-03 have no wall_s and their duration_s IS wall clock
            "wall_s": round(wall_s, 1) if wall_s is not None else None,
            "from_last4": (state.from_number or "")[-4:],
            "channel": "phone" if is_sip else "web",
            "model": model,
            "llm_prompt_tokens": prompt,
            "llm_cached_tokens": cached,
            "llm_completion_tokens": completion,
            "llm_requests": len(reqs),
            # cliff watch: the biggest SINGLE request. >272K = that request billed
            # at 2x/1.5x. Everything measured so far peaks near 13K.
            "llm_peak_request_tokens": peak_prompt,
            "llm_cache_write_est": round(cache_write_est, 5),
            "tts_chars": tts_chars,
            "stt_seconds": round(stt_s, 1),
            "cost": cost,
        }
        # A (F-006): per-stage latency arrays so p50/p95 per stage can be read off the
        # cost table instead of a log tail (3 dp, ~400 bytes on a 20-turn call)
        m = getattr(state, "metrics", None)
        if m is not None:
            row["latency"] = {
                "e2e": [t["e2e"] for t in m.turns if "e2e" in t],
                "ttft": [t["ttft"] for t in m.turns if "ttft" in t],
                "ttfb": [t["ttfb"] for t in m.turns if "ttfb" in t],
                "eou": list(m.eou),
                "ttfa": [round(x, 3) for x in m.ttfa],
                # I16 RM_MzqYaJRSdznr 2026-09-25: per-turn transcription delay
                # (agent.py CallMetrics.stt_delay; getattr until that lands)
                "stt": list(getattr(m, "stt_delay", [])),
            }
            row["tools"] = m.tools
        logger.info("CALL COST: %s", json.dumps(row))
        url = os.getenv("COSTLOG_WEBHOOK_URL", "")
        if os.getenv("COSTLOG_ENABLED", "0") != "1" or not url:
            return row
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.post(url, json=row) as resp:
                logger.info("cost-log webhook -> %s", resp.status)
        return row
    except Exception:
        logger.exception("emit_cost failed (never blocks shutdown)")


def _transcript(session) -> str:
    lines = []
    for item in session.history.items:
        if getattr(item, "type", "") != "message" or item.role == "system":
            continue
        who = "Agent" if item.role == "assistant" else "User"
        text = item.text_content
        if text:
            lines.append(f"{who}: {text}")
    return "\n".join(lines)


def _office_note_route(cad: dict, cvars: dict) -> dict:
    """B4 (RM_egQgEbPpT6bP): a note the agent told the caller it left must reach the
    office. The -lk receiver emails only refill/general/marketing calls and reads
    custom_analysis_data.reason, never message_for_office — so an appointment call
    ("the office will cancel the Oct 29 one") was silently skipped."""
    note = str((cvars or {}).get("message_for_office") or "").strip()
    if not note:
        return cad
    cad = dict(cad)
    if cad.get("call_type") not in ("refill", "marketing"):
        cad["call_type"] = "general"
    cad["reason"] = f"Office note: {note}" + (f" — {cad['reason']}" if cad.get("reason") else "")
    return cad


async def save_office_message(state) -> None:
    """The office message / refill request the agent took, as one EHR Communication.
    Nothing to save -> no call. Raises on failure (on_shutdown logs it)."""
    v = state.vars
    note = str(v.get("message_for_office") or "").strip()
    meds = str(v.get("medications_for_refill") or "").strip()
    if not (note or meds):
        return
    text = " ".join(filter(None, [f"Refill: {meds}." if meds else "", note]))
    phone = str(v.get("phoneNumber") or v.get("chart_phone") or state.from_number or "")
    await ehr.save_message(first_name=str(v.get("first_name") or ""),
                           last_name=str(v.get("last_name") or ""), phone=phone, text=text,
                           category="refill" if meds else "message")
    logger.info("office message saved (%s)", "refill" if meds else "message")


def _analysis_prompt(config: dict, transcript: str) -> str:
    fields = []
    for f in config["post_call_analysis_data"]:
        line = f'- "{f["name"]}" ({f["type"]}): {f.get("description", "")}'
        if f.get("choices"):
            line += f' Choices: {f["choices"]}'
        fields.append(line)
    return (
        "You are analyzing a completed clinic phone call. Return ONLY a JSON object "
        'with a "call_summary" string (2-3 sentences) and a "custom_analysis_data" '
        "object containing exactly these fields:\n" + "\n".join(fields) +
        "\n\nTranscript:\n" + transcript
    )


async def _run_llm(prompt: str) -> dict:
    # deferred (PLAN section 9): post-call analysis is a no-op until it is moved to
    # Gemini (google.genai on Vertex); the webhook below then posts an empty analysis
    return {}


async def emit(session, state, config: dict) -> dict | None:
    """Returns the analysis (None when skipped) so the website push reuses it."""
    transcript = _transcript(session)
    if not transcript:
        logger.info("empty call, skipping post-call emit")
        return
    # K0: this flag used to gate only the webhook POST below, so every disabled
    # test call still paid one full-transcript LLM request that no usage summary
    # counted (measured 2026-09-01: the analysis ran 5s after call5's summary
    # line). Disabled means NO analysis call at all.
    if os.getenv("POSTCALL_ENABLED") != "1":
        logger.info("POSTCALL_ENABLED!=1 — skipping post-call analysis LLM and "
                    "webhook (transcript %d chars)", len(transcript))
        return
    # I22 RM_MzqYaJRSdznr 2026-09-25: fail open — the webhook still fires with an
    # empty analysis so the receiver's unidentified-patient alert can run.
    try:
        analysis = await asyncio.wait_for(_run_llm(_analysis_prompt(config, transcript)), 20)
    except Exception as e:
        logger.warning("post-call analysis failed (%s); posting without it", e)
        analysis = {}
    await _post_all(_payload(session, state, config, analysis), config)
    return analysis


def _tool_transcript(session) -> list:
    """Retell's transcript_with_tool_calls, from the session history. TelephoneEncounters
    (LK) reads each patient-search result's "mrn" from its tool_call_result, so the
    chart note needs no second lookup after the call."""
    out = []
    for item in session.history.items:
        t = getattr(item, "type", "")
        if t == "message" and item.role in ("user", "assistant") and item.text_content:
            out.append({"role": "agent" if item.role == "assistant" else "user",
                        "content": item.text_content})
        elif t == "function_call":
            out.append({"role": "tool_call_invocation", "tool_call_id": item.call_id,
                        "name": item.name, "arguments": item.arguments})
        elif t == "function_call_output":
            out.append({"role": "tool_call_result", "tool_call_id": item.call_id,
                        "content": str(item.output)})
    return out


def _payload(session, state, config: dict, analysis: dict) -> dict:
    cad = _office_note_route(analysis.get("custom_analysis_data") or {}, state.vars)
    return {
        "event": "call_analyzed",
        "call": {
            "call_id": state.call_id,
            "agent_id": config["agent_meta"]["agent_id"],
            "call_type": "phone_call",
            "direction": "inbound",
            "from_number": state.from_number,
            "to_number": state.to_number,
            "disconnection_reason": state.disconnection_reason,
            "transcript": _transcript(session),
            "transcript_with_tool_calls": _tool_transcript(session),
            "collected_dynamic_variables": state.vars,
            "call_analysis": {
                "call_summary": analysis.get("call_summary", ""),
                "custom_analysis_data": cad,
            },
            # additive, non-Retell: max silent gap / TTFA / per-tool coverage,
            # so call-flow changes can be judged on numbers instead of vibes
            "voice_ux": getattr(state, "metrics", None) and state.metrics.summary(),
        },
    }


async def _post_all(payload: dict, config: dict) -> None:
    """POSTCALL_WEBHOOK_URL and POSTCALL_TE_WEBHOOK_URL, each only when set (no
    defaults). One failing never stops the other."""
    urls = [os.getenv("POSTCALL_WEBHOOK_URL", ""), os.getenv("POSTCALL_TE_WEBHOOK_URL", "")]
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        for url in filter(None, urls):
            try:
                async with http.post(url, json=payload) as resp:
                    logger.info("post-call webhook %s -> %s", url, resp.status)
            except Exception as e:
                logger.warning("post-call webhook %s failed: %s", url, e)


# ---------------------------------------------------------------------------
# Website push (off unless INGEST_URL / INGEST_SECRET / AGENT_NAME are set): the call
# row, the full record and the audio, POSTed to INGEST_URL.
AUDIO_MAX_BYTES = 18 * 1024 * 1024  # base64 of this stays under the backend's 25 MB body cap


def _search_mrn(session, cvars: dict) -> str:
    """The MRN of the last chart patient-search found (the backend otherwise runs a
    second search for it). '' when the caller said the chart is not theirs."""
    if cvars.get("chart_confirmed") == "no":
        return ""
    mrn = ""
    for item in session.history.items:
        if getattr(item, "type", "") != "function_call_output" or item.name != "patient-search":
            continue
        try:
            data = json.loads(str(item.output))
        except ValueError:
            continue
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict) and data.get("mrn"):
            mrn = str(data["mrn"])
    return mrn


def ingest_payload(report, session, state, analysis: dict | None, cost: dict | None,
                   logs: list) -> dict:
    analysis = analysis or {}
    cvars = dict(state.vars)
    if not cvars.get("mrn") and (mrn := _search_mrn(session, cvars)):
        cvars["mrn"] = mrn
    start = report.started_at or report.timestamp
    end = max(report.timestamp, start)
    record = report.to_dict()
    record.update(cost=cost, voice_ux=state.metrics.summary(), logs=logs,
                  transcript_with_tool_calls=_tool_transcript(session))
    payload = {
        "agentName": os.getenv("AGENT_NAME", ""),
        "roomSid": report.room_id,
        "roomName": report.room,
        "call": {
            "start_timestamp": int(start * 1000),
            "end_timestamp": int(end * 1000),
            "duration_ms": int((end - start) * 1000),
            "direction": "inbound",
            "call_status": "ended",
            "disconnection_reason": state.disconnection_reason,
            "from_number": state.from_number or None,
            "to_number": state.to_number or None,
            "collected_dynamic_variables": cvars,
            "call_analysis": {
                "call_summary": analysis.get("call_summary", ""),
                "custom_analysis_data": _office_note_route(
                    analysis.get("custom_analysis_data") or {}, state.vars),
            },
            "transcript_object": [t for t in _tool_transcript(session)
                                  if t["role"] in ("agent", "user")],
        },
        "record": record,
    }
    path = report.audio_recording_path
    if path and os.path.exists(path):
        size = os.path.getsize(path)
        if size <= AUDIO_MAX_BYTES:
            with open(path, "rb") as f:
                payload["audio"] = {"contentType": "audio/ogg",
                                    "base64": base64.b64encode(f.read()).decode()}
        else:
            logger.warning("call audio %d bytes over the push cap — stored without audio", size)
    return payload


def ingest_headers(secret: str, body: bytes, ts: str | None = None) -> dict:
    """hex HMAC-SHA256(secret, f"{ts}." + body), what the backend verifies (±300 s)."""
    ts = ts or str(int(time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "x-ingest-timestamp": ts,
            "x-ingest-signature": sig}


async def ingest(report, session, state, analysis: dict | None, cost: dict | None,
                 logs: list) -> None:
    """Best-effort, never raises. Retries network errors / 5xx / 429 (the backend is
    idempotent on the room SID); a 4xx is final. Off unless INGEST_URL, INGEST_SECRET
    and AGENT_NAME are all set (the backend maps AGENT_NAME to the clinic)."""
    url, secret = os.getenv("INGEST_URL", ""), os.getenv("INGEST_SECRET", "")
    if not (url and secret and os.getenv("AGENT_NAME")):
        logger.info("call ingest off (INGEST_URL / INGEST_SECRET / AGENT_NAME unset)")
        return
    if not str(report.room_id).startswith("RM_"):
        logger.info("call ingest skipped: no room SID (%r)", report.room_id)
        return
    try:
        body = json.dumps(ingest_payload(report, session, state, analysis, cost, logs),
                          default=str).encode()
    except Exception:
        logger.exception("call ingest: payload build failed")
        return
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(2 * attempt)
            try:
                async with http.post(url, data=body, headers=ingest_headers(secret, body)) as resp:
                    if resp.status < 500 and resp.status != 429:
                        log = logger.info if resp.status < 300 else logger.warning
                        log("call ingest %s -> %s (%d KB)", report.room_id, resp.status,
                            len(body) // 1024)
                        return
                    logger.warning("call ingest attempt %d -> %s", attempt + 1, resp.status)
            except Exception as e:
                logger.warning("call ingest attempt %d failed: %s", attempt + 1, e)
    logger.error("call ingest gave up for %s", report.room_id)


async def recent_calls(from_number: str) -> list:
    """Repeat-caller memory: this number's calls to the clinic in the last 3 days, from the
    website (POST INGEST_URL/recent, signed like the push). Never raises; [] on anything but
    a 200, and the call then runs as it would with no memory. One try, 3 s cap."""
    url, secret, agent = os.getenv("INGEST_URL", ""), os.getenv("INGEST_SECRET", ""), os.getenv("AGENT_NAME", "")
    if not (url and secret and agent and from_number):
        return []
    body = json.dumps({"agentName": agent, "fromNumber": from_number}).encode()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as http:
            async with http.post(url + "/recent", data=body, headers=ingest_headers(secret, body)) as resp:
                if resp.status != 200:
                    logger.warning("memory lookup -> %s", resp.status)
                    return []
                calls = ((await resp.json()).get("data") or {}).get("calls")
    except Exception as e:
        logger.warning("memory lookup failed: %s", e)
        return []
    calls = calls if isinstance(calls, list) else []
    logger.info("memory lookup: %d recent call(s) from this number", len(calls))
    return calls


class CallLog(logging.Handler):
    """This call's log lines, kept for the stored call record (one job per process)."""

    def __init__(self, cap: int = 5000):
        super().__init__(logging.INFO)
        self.lines: list = []
        self.cap = cap
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    def emit(self, record):
        if len(self.lines) < self.cap:
            try:
                self.lines.append(self.format(record))
            except Exception:
                self.handleError(record)
