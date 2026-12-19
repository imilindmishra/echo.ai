"""Smallest check that breaks if the config-driven port breaks.
Run: .venv/bin/python -m tests.test_agent
"""
import asyncio
import json
import logging
import os
import time
import types

import aiohttp
import tempfile

# L0 runs offline: never pick up this machine's gcloud ADC (a constructed Google
# plugin may prewarm against Vertex). A dummy project lets google.LLM construct.
os.environ["CLOUDSDK_CONFIG"] = tempfile.mkdtemp()
os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
os.environ.pop("FHIR_STORE_URL", None)  # an unstubbed backend call must fail, not reach the store
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project")

# O30: the recorded slot fixtures are December / March 2027, past the 40-day booking
# horizon; _o30_checks tests the horizon with explicit values and the shipped default
os.environ.setdefault("MAX_BOOK_AHEAD_DAYS", "400")

from test_clinic_agent import agent as A


# The recorded slot fixtures (December 1st, ...) carry no year and were current when
# the reference suite last ran (late October 2026); past that date the past-slot
# filter drops them and the suite rots with the calendar. Freeze the agent's clock.
class _FrozenDatetime(A.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 20, 9, 0, tzinfo=tz or A.TZ)


A.datetime = _FrozenDatetime


def _mk_items():
    from livekit.agents.llm import ChatContext
    ctx = ChatContext.empty()
    for i in range(4):
        ctx.add_message(role="user", content=f"u{i}")
        ctx.add_message(role="assistant", content=f"a{i}")
    return ctx


def _stub(state, said, replies, agent_lines=()):
    # agent_lines feeds session.history the way a live session carries it —
    # transcript-evidence gates (C2's clinic check, C3's spelled readback) read
    # the agent's own past words, so a mock without history is not a session.
    session = types.SimpleNamespace(
        userdata=state,
        current_speech=None,
        say=lambda t, **k: said.append(t),
        generate_reply=lambda **k: replies.append(k.get("instructions", "")),
        history=types.SimpleNamespace(items=[
            types.SimpleNamespace(type="message", role="assistant", text_content=l)
            for l in agent_lines]),
    )
    return session, types.SimpleNamespace(session=session)


async def _timing_checks():
    """The ladder and the watchdog are the only timing-dependent logic here, so
    they get a real event loop with the offsets scaled down."""
    said, replies = [], []
    st = A.CallState()
    _, ctx = _stub(st, said, replies)

    async def run_ladder(seconds):
        t = asyncio.create_task(A._fill_wait(ctx))
        await asyncio.sleep(seconds)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    orig_ladder, orig_delay = A.FILLER_LADDER, A.ACK_DELAY_S
    A.FILLER_LADDER, A.ACK_DELAY_S = ((0.05, "one"), (0.15, "two")), 0.02
    try:
        await run_ladder(0.01)          # fast tool never reaches a rung
        assert said == [], said
        await run_ladder(0.35)          # slow tool climbs them in order
        assert said == ["one", "two"], said
        said.clear()
        await run_ladder(0.35)          # I18: a later wait gets its rungs again
        assert said == ["one", "two"], said
        # owner 2026-09-30: the ack is the wait's first line, and only once the tool is slow
        said.clear()
        gs = {"name": "get-slots", "speak_during_execution": True}
        t = asyncio.create_task(A._fill_wait(ctx, gs)); await asyncio.sleep(0.01); t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        assert said == [], "a fast tool says nothing, not even the ack"
        t = asyncio.create_task(A._fill_wait(ctx, gs)); await asyncio.sleep(0.35); t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        assert said == [A.ACK["get-slots"], "one", "two"], said
        # nothing is started over a caller who is talking
        said.clear(); ctx.session.user_state = "speaking"
        t = asyncio.create_task(A._fill_wait(ctx, gs)); await asyncio.sleep(0.35); t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        assert said == [], said
        ctx.session.user_state = "listening"
    finally:
        A.FILLER_LADDER, A.ACK_DELAY_S = orig_ladder, orig_delay

    # watchdog: silent with a tool running -> stay quiet (the ladder owns it);
    # silent with nothing running -> nudge, then give up and offer the exit
    said.clear(); replies.clear()
    st2 = A.CallState()
    st2.metrics.silence_since = time.monotonic() - 60
    st2.tools_in_flight = 1
    sess2, _ = _stub(st2, said, replies)
    orig_idle = A.IDLE_NUDGE_S
    A.IDLE_NUDGE_S = 0.05
    try:
        wd = A.attach_idle_watchdog(sess2, st2)
        await asyncio.sleep(1.2)
        assert replies == [], "watchdog fired while a tool was in flight"
        st2.tools_in_flight = 0
        # W2: a scheduled-but-not-yet-audible speech holds the floor too — the
        # 23:36:32 double confirmation came from nudging into a TTS reconnect
        sess2.current_speech = types.SimpleNamespace(done=lambda: False)
        await asyncio.sleep(1.2)
        assert replies == [], "watchdog fired while a speech was pending"
        sess2.current_speech = None
        await asyncio.sleep(3.4)
        wd.cancel()
        await asyncio.gather(wd, return_exceptions=True)
    finally:
        A.IDLE_NUDGE_S = orig_idle
    assert len(replies) == A.IDLE_MAX_NUDGES, replies
    assert said == [A._STALL_EXIT], f"I7: the floor is handed back once, never the ladder's backend excuse: {said}"

    # ...and it must go quiet the moment the call is ending — it kept nudging
    # after "Goodbye" on 2026-08-27 because end_call never stopped it
    said.clear(); replies.clear()
    st3 = A.CallState()
    st3.metrics.silence_since = time.monotonic() - 60
    sess3, _ = _stub(st3, said, replies)
    A.IDLE_NUDGE_S = 0.05
    try:
        wd = A.attach_idle_watchdog(sess3, st3)
        st3.ending = True
        await asyncio.sleep(2.2)
        wd.cancel()
        await asyncio.gather(wd, return_exceptions=True)
    finally:
        A.IDLE_NUDGE_S = orig_idle
    assert replies == [] and said == [], (replies, said)

    # end_call must RETURN, not await the hangup. Closing the session waits for
    # in-flight function calls to finish, and this handler is one of them — the
    # 2026-08-27 console call hung there and never emitted its metrics. With a
    # hangup that never completes, the handler still has to come back at once.
    async def _never(*a, **k):
        await asyncio.sleep(30)

    end_cfg = next(t for t in A.CONFIG["general_tools"] if t.get("type") == "end_call")
    handler, _ = A._make_handler(A.StateAgent("triage"), end_cfg)
    st4 = A.CallState()
    sess4 = types.SimpleNamespace(userdata=st4, aclose=_never, say=lambda *a, **k: None)
    ctx4 = types.SimpleNamespace(session=sess4, wait_for_playout=_never)
    out = await asyncio.wait_for(handler({}, ctx4), timeout=2.0)   # <- the whole point
    assert out == "Call ended." and st4.ending is True
    assert st4.hangup_task is not None and not st4.hangup_task.done()
    st4.hangup_task.cancel()
    await asyncio.gather(st4.hangup_task, return_exceptions=True)

    # S1: a write runs AT MOST ONCE per call. A failed write has an unknown
    # outcome — the request may have reached eCW even though the response did
    # not come back — so retrying can duplicate an appointment in the chart.
    # Measured 2026-08-31: gpt-4.1-nano called book-appointment EIGHT times in
    # one call and every model repeated at least one tool.
    for tool in ("book-appointment", "cancel-appointment"):
        sent = []

        async def _fake_call(cfg, raw_args, context, prefetch=False):
            sent.append(cfg["name"])
            return '{"status":"failure","message":"slot no longer available"}'

        orig = A._http_call
        A._http_call = _fake_call
        try:
            st5 = A.CallState()
            if tool == "cancel-appointment":  # I3: the pre-write recheck needs a chosen appointment on file
                st5.vars.update({"appointment_id": "appt-a", "appointments": [
                    {"id": "appt-a", "datetime": "September 8th, 2026 at 4:00pm", "clinic": "Katy"}]})
            _, ctx5 = _stub(st5, [], [])
            ctx5.session.history = types.SimpleNamespace(items=[types.SimpleNamespace(
                type="message", role="user", text_content="cancel the September eighth one")])
            cfg5 = {"name": tool, "speak_during_execution": False}
            first = await A._http_tool(cfg5, {}, ctx5)
            second = await A._http_tool(cfg5, {}, ctx5)
            third = await A._http_tool(cfg5, {}, ctx5)
        finally:
            A._http_call = orig
        assert sent == [tool], f"{tool}: {len(sent)} upstream requests, want 1 ({sent})"
        assert "failure" in first, first
        # the refusal must carry the prior outcome, not be a silent no-op — a
        # bare error just makes the model try again
        for repeat in (second, third):
            body = json.loads(repeat)
            assert body["refused"] == "already_attempted", body
            assert "failure" in body["previous_result"], body
        assert st5.writes[tool] == first

    # B1: internal vocabulary must never reach TTS. Measured leak, vendor call
    # 2026-08-27: "not something that needs the patient lookup tools. I should
    # route to m..." went straight into the caller's ear.
    ag = A.StateAgent("triage")
    captured = []

    class _FakeDefault:
        @staticmethod
        async def tts_node(self, text, ms):
            async for t in text:
                captured.append(t)
            return
            yield

    async def _stream(chunks):
        for c in chunks:
            yield c

    orig_default = A.Agent.default
    A.Agent.default = _FakeDefault
    try:
        # the hard case: the identifier is split ACROSS chunks
        async for _ in ag.tts_node(_stream(
                ["Sure. ", "This is a vendor inquiry, not something that needs the patient-",
                 "search tool. ", "Let me take a message."]), None):
            pass
        spoken = "".join(captured)
        assert "patient-" not in spoken, spoken
        assert "Sure." in spoken and "take a message" in spoken, spoken

        # a clean turn passes through byte-identical — no words eaten, no reordering
        captured.clear()
        clean = ["Sure thing. ", "What day works for you?"]
        async for _ in ag.tts_node(_stream(clean), None):
            pass
        assert "".join(captured) == "".join(clean), captured

        # ordinary English that merely resembles internals must survive: "verify"
        # is a state name AND a normal word, so it is deliberately not in LEAK_RE
        captured.clear()
        async for _ in ag.tts_node(_stream(
                ["I'll verify that with the front desk and call you back."]), None):
            pass
        assert "verify" in "".join(captured)
    finally:
        A.Agent.default = orig_default

    # B2: an unkept promise forces a tool call on the next request. Measured:
    # "I need to look up your appointments first." burned a turn without acting,
    # and the 59s stall was the same shape.
    from livekit.agents.llm import ChatContext as _CC, FunctionCall
    def _m(role, t):
        c = _CC.empty(); c.add_message(role=role, content=t); return c.items[0]
    _fc = FunctionCall(call_id="p1", name="patient-search", arguments="{}")
    for label, items, want in (
        ("promise, no call",      [_m("user","hi"), _m("assistant","Let me look that up.")], True),
        ("promise, then acted",   [_m("assistant","Let me look that up."), _fc], False),
        ("no promise",            [_m("assistant","What day works?")], False),
        ("measured wording",      [_m("assistant","I need to look up your appointments first.")], True),
        ("older promise kept",    [_m("assistant","Let me check."), _fc, _m("assistant","Thursday works.")], False),
        ("empty",                 [], False),
    ):
        assert A._unkept_promise(items) is want, label

    # B2 + B3 end to end through llm_node
    _ag = A.StateAgent("verify")
    _st = A.CallState()
    _seen = {}

    class _FakeLLMDefault:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            _seen["ctx"] = ctx
            async def gen():
                return
                yield
            return gen()

    _orig_default = A.Agent.default
    _orig_session = getattr(A.BaseStateAgent, "session", None)
    A.Agent.default = _FakeLLMDefault
    A.BaseStateAgent.session = property(lambda self: types.SimpleNamespace(userdata=_st))
    try:
        ctx = _CC.empty()
        ctx.add_message(role="user", content="I'd like an appointment")
        ctx.add_message(role="assistant", content="Which time works, one PM or three PM?")
        ctx.add_message(role="user", content="uh")
        ctx.add_message(role="assistant", content="Sugar Land or Katy?")
        async for _ in await _ag.llm_node(ctx, [], None):
            pass
        blocks = [i.text_content for i in _seen["ctx"].items
                  if getattr(i, "role", "") == "system" and i.text_content]
        b3 = [b for b in blocks if "YOU ALREADY SAID THIS" in b]
        assert b3, [b[:60] for b in blocks]
        assert "one PM or three PM" in b3[0] and "Sugar Land or Katy" in b3[0], b3[0]

        ms = types.SimpleNamespace(tool_choice=None)
        ctx2 = _CC.empty()
        ctx2.add_message(role="user", content="book me in")
        ctx2.add_message(role="assistant", content="Let me look that up.")
        async for _ in await _ag.llm_node(ctx2, [], ms):
            pass
        assert ms.tool_choice == "required", ms.tool_choice
    finally:
        A.Agent.default = _orig_default
        if _orig_session is not None:
            A.BaseStateAgent.session = _orig_session

    # S2: repeat READS are served from memory, not from eCW. An inline read used
    # to skip writing its result back to state.lookups, so every repeat re-hit an
    # upstream that takes 8-23s and degrades at N~3 concurrent. Measured
    # 2026-08-31: patient-search x16 in a single call.
    sent = []

    async def _fake_read(cfg, raw_args, context, prefetch=False):
        sent.append(cfg["name"])
        return '{"patientSearchResult":"success","chart_first_name":"Maria"}'

    orig = A._http_call
    A._http_call = _fake_read
    try:
        st6 = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez",
                                "date_of_birth": "1920-01-01"})
        _, ctx6 = _stub(st6, [], [])
        cfg6 = {"name": "patient-search", "speak_during_execution": False}
        outs = [await A._http_tool(cfg6, {}, ctx6) for _ in range(5)]
    finally:
        A._http_call = orig
    assert sent == ["patient-search"], f"{len(sent)} upstream reads, want 1 ({sent})"
    # every caller still gets the real record — a cache hit must not be spent
    # against the cap and turned into a refusal
    assert all(o == outs[0] for o in outs), "dedup must return the same result"
    assert "Maria" in outs[-1], outs[-1]

    # ...and get-slots, which stays uncached on purpose (a stale slot loops the
    # caller into re-failing), is held by the hard cap instead
    sent.clear()
    A._http_call = _fake_read
    try:
        st7 = A.CallState()
        _, ctx7 = _stub(st7, [], [])
        cfg7 = {"name": "get-slots", "speak_during_execution": False}
        # RM_9nYBt4sL2mE8: the SAME search is answered from this call's result, uncounted
        outs = [await A._http_tool(cfg7, {}, ctx7) for _ in range(6)]
        assert len(sent) == 1 and all(o == outs[0] for o in outs), (sent, outs[-1])
        # distinct searches are capped (with room to switch clinic)
        sent.clear()
        for d in range(10):
            st7.vars["slot_search_from"] = f"ge2026-10-{10 + d}"
            out = await A._http_tool(cfg7, {}, ctx7)
    finally:
        A._http_call = orig
    assert len(sent) == A.TOOL_CALL_CAP + 1, f"{len(sent)} upstream, want {A.TOOL_CALL_CAP + 1}"  # +1 above
    assert json.loads(out)["refused"] == "call_cap_exceeded", out

    # a write must invalidate the cached appointment list
    st8 = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez",
                            "date_of_birth": "1920-01-01"})
    _, ctx8 = _stub(st8, [], [])
    A._http_call = _fake_read
    try:
        await A._http_tool({"name": "appointment-search"}, {}, ctx8)
        assert any(k.startswith("appointment-search|") for k in st8.lookups), st8.lookups
        # I3: the cancel recheck needs the chosen appointment on file
        st8.vars.update({"appointment_id": "appt-a", "appointments": [
            {"id": "appt-a", "datetime": "September 8th, 2026 at 4:00pm", "clinic": "Katy"}]})
        ctx8.session.history = types.SimpleNamespace(items=[types.SimpleNamespace(
            type="message", role="user", text_content="cancel the September eighth one")])
        await A._http_tool({"name": "cancel-appointment"}, {}, ctx8)
    finally:
        A._http_call = orig
    assert not any(k.startswith("appointment-search|") for k in st8.lookups), (
        "a write must drop the cached appointment list")

    # W6: get-slots prefetch — dispatched once on save, served once to the
    # model's identical call, args-keyed (a different clinic goes upstream),
    # and NOT a cache: gone after one serve.
    sent.clear()
    A._http_call = _fake_read
    try:
        stw = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez",
                                "date_of_birth": "1920-01-01", "patient_type": "NP",
                                "desired_appointment_location": "744",
                                "user_number": "5555550100"})
        _, ctxw = _stub(stw, [], [], agent_lines=["Katy or Sugarland?"])
        A._prefetch_slots(ctxw)
        assert stw.slots_prefetch is not None, "prefetch must dispatch"
        A._prefetch_slots(ctxw)          # same search: no second dispatch
        await asyncio.sleep(0)
        assert sent == ["get-slots"], sent
        cfgw = {"name": "get-slots", "speak_during_execution": False}
        out = await A._http_tool(
            cfgw, {"actorLocation": "744", "preferredDateTime": "", "type": "NP"}, ctxw)
        assert sent == ["get-slots"], f"identical call must be served, not re-sent ({sent})"
        assert "patientSearchResult" in out  # the prefetched payload came through
        assert stw.slots_prefetch is None, "one serve, then gone (stale-slot rule)"
        stw.vars["desired_appointment_location"] = "913"  # the query reads the SAVED clinic
        await A._http_tool(
            cfgw, {"actorLocation": "913", "preferredDateTime": "", "type": "NP"}, ctxw)
        assert len(sent) == 2, f"a different clinic must go upstream ({sent})"
        # one prefetch dispatch per call — a refined save (new date) must NOT
        # dispatch again (measured get-slots x3 over the scenario cap otherwise)
        stw.vars["slot_search_specific_date"] = "2026-09-16"
        A._prefetch_slots(ctxw)
        await asyncio.sleep(0)
        assert len(sent) == 2, f"refined save must not re-dispatch ({sent})"
    finally:
        A._http_call = orig
    print("OK — W6 get-slots prefetch: dispatch on save, serve once, args-keyed")


    # K0: POSTCALL_ENABLED=0 must gate the analysis LLM itself, not just the
    # webhook — every disabled call used to pay one hidden full-transcript
    # request that no usage summary counted.
    from test_clinic_agent import post_call as PC
    ran_llm = []
    async def _fake_llm(prompt):
        ran_llm.append(prompt)
        return {}
    orig_llm, PC._run_llm = PC._run_llm, _fake_llm
    orig_env = os.environ.get("POSTCALL_ENABLED")
    try:
        os.environ["POSTCALL_ENABLED"] = "0"
        sess = types.SimpleNamespace(history=types.SimpleNamespace(items=[
            types.SimpleNamespace(type="message", role="user", text_content="hi"),
            types.SimpleNamespace(type="message", role="assistant", text_content="hello")]))
        await PC.emit(sess, A.CallState(), A.CONFIG)
        assert not ran_llm, "disabled post-call must make ZERO LLM requests"
        empty = types.SimpleNamespace(history=types.SimpleNamespace(items=[]))
        await PC.emit(empty, A.CallState(), A.CONFIG)
        assert not ran_llm
    finally:
        PC._run_llm = orig_llm
        if orig_env is None:
            os.environ.pop("POSTCALL_ENABLED", None)
        else:
            os.environ["POSTCALL_ENABLED"] = orig_env
    print("OK — K0 post-call LLM gated by POSTCALL_ENABLED")

    # K6/B7: PROMISE_RE now sees action verbs — the exact measured sentence and
    # its family must match; consent QUESTIONS and offers must not over-match
    # beyond the promise shapes (the forcing only fires when NO tool call
    # followed, so a kept promise never trips it — _unkept_promise covers that).
    for s in ("I'm cancelling your September eighth appointment at four PM in Sugarland now.",
              "I'm canceling that appointment.",
              "I am booking that for you now.".replace("I am", "I'm"),
              "I'm going to cancel that appointment.",
              "I'll book Wednesday, September sixteenth at nine thirty."):
        assert A.PROMISE_RE.search(s), s
    for s in ("Would you like me to cancel it?",
              "I can cancel it if you like.",
              "Your appointment is cancelled."):
        assert not A.PROMISE_RE.search(s), f"over-match: {s}"
    print("OK — K6/B7 PROMISE_RE action verbs")

    # K6 attempt 2: the two other measured dead-end shapes. Exact gate-run
    # sentences must trigger; ordinary flow must not.
    assert A.REFUSAL_RE.search(
        "I’m sorry, I can’t complete that cancellation here. Our front desk will follow up.")
    assert not A.REFUSAL_RE.search("I can't hear you well, could you repeat that?")
    assert not A.REFUSAL_RE.search("Your appointment is cancelled.")
    from livekit.agents.llm import ChatMessage, FunctionCall, FunctionCallOutput
    def _am(t):
        return ChatMessage(role="assistant", content=[t])
    q1 = _am("Which appointment should I cancel, September eighth or September twenty third?")
    q2 = _am("Which appointment did you mean, September eighth or September twenty third?")
    u = ChatMessage(role="user", content=["the eighth"])
    assert A._question_loop([q1, u, q2]), "measured run-3 pair must trigger"
    # the name specialist's spell-backs are actioned questions whose tool items the
    # handoff dropped: two of them plus the DOB question are NOT a loop
    sp1, sp2 = _am("First name, M, A, R, I, A, correct?"), _am("Last name, L, O, P, E, Z, correct?")
    assert A._SPELLBACK_RE.search(sp1.text_content) and A._SPELLBACK_RE.search("Maria, Lopez, L, O, P, E, Z, correct?")
    assert not A._SPELLBACK_RE.search("Katy or Sugarland, correct?")
    assert not A._question_loop([sp1, u, sp2, u, _am("What is your date of birth?"), u]), "spell-backs are not a loop"
    assert not A._question_loop([_am("What is your date of birth?"), u,
                                 _am("Please confirm: January first, nineteen twenty?")])
    assert not A._question_loop([q1, u, _am("Cancelled. Anything else?")])  # not a question
    done = [q1, u, q2, FunctionCall(call_id="c9", name="save_info", arguments="{}"),
            FunctionCallOutput(call_id="c9", name="save_info", is_error=False, output="ok")]
    assert not A._question_loop(done), "an actioned turn owes nothing"
    # form (b), gate 2: three paraphrased questions, disjoint vocabulary
    # (Jaccard 0.20), two answers consumed, zero tool calls in the span
    g1 = _am("Which appointment would you like to cancel?")
    g2 = _am("I have September eighth at four PM and September twenty third at nine thirty AM. Which one should I cancel?")
    g3 = _am("Which date and time should I remove?")
    ua = ChatMessage(role="user", content=["the september eighth one"])
    ub = ChatMessage(role="user", content=["the four pm one please"])
    assert A._question_loop([g1, ua, g2, ub, g3]), "3 unactioned questions must trigger"
    # the confirm-before-save design: TWO unactioned questions are legitimate
    assert not A._question_loop([_am("What is your date of birth?"), ua,
                                 _am("Please confirm: January first, nineteen twenty?")])
    # a save inside the span breaks the chain
    mid = [g1, ua, FunctionCall(call_id="c8", name="save_info", arguments="{}"),
           FunctionCallOutput(call_id="c8", name="save_info", is_error=False, output="ok"),
           g2, ub, g3]
    assert not A._question_loop(mid), "an action inside the span is legit flow"
    print("OK — K6 refusal + question-loop detectors")

    # L3: TTS first-byte metric emits correct percentiles, and stays None when
    # nothing was measured (the offline suite has no audio)
    m3 = A.CallMetrics()
    assert m3.summary()["tts_fb"] is None
    m3.tts_first_byte.extend([0.4, 0.6, 0.5, 1.3])
    fb = m3.summary()["tts_fb"]
    assert fb["n"] == 4 and fb["p50"] == 0.6 and fb["max"] == 1.3, fb
    print("OK — L3 tts first-byte metric emits")


def main():
    cfg = A.CONFIG
    names = {s["name"] for s in cfg["states"]}
    assert cfg["starting_state"] in names
    for s in cfg["states"]:
        for e in s.get("edges") or []:
            assert e["destination_state_name"] in names, e

    # static render: no template braces, mutable vars point at CALL STATE
    a = A.StateAgent(cfg["starting_state"])
    ins = a.instructions
    assert "{{" not in ins and len(ins) > 5000
    # mutable vars render as `name [see CALL STATE]`. The state prompt is fused
    # into per-state instructions (K1) — assert the marker there, and that the
    # fused block actually carries the state task.
    assert "[see CALL STATE]" in ins
    assert "## Current task (" in ins
    # KB surgery applied
    assert "clinic_info FIRST" in ins and "Clinic facts (summary)" in ins
    nc = A.NameCollectorAgent()
    assert "{{" not in nc.instructions and len(nc.instructions) > 3000

    # KB sections all load
    for topic, text in A.KB.items():
        assert text.strip(), f"KB section empty: {topic}"
    assert "Aetna" in A.KB["insurance"] and "Wellpoint" in A.KB["insurance"]

    # production wiring stripped: no backend URL, no auth header, no forwarding number
    tools = {t["name"]: t for s in cfg["states"] for t in (s.get("tools") or [])
             if t["type"] == "custom"}
    every = [t for s in cfg["states"] for t in (s.get("tools") or [])] \
        + cfg["general_tools"] + cfg["name_collector"]["general_tools"]
    for t in every:
        for k in ("url", "headers", "transfer_destination", "transfer_option"):
            assert k not in t, (t["name"], k)
    assert "webhook_url" not in cfg

    # same-turn save_info description (F-012's wording was reverted: it made the model hunt for phoneNumber)
    assert "SAME turn" in tools["book-appointment"]["description"]

    # save_info enum schema
    save_info = next(t for t in cfg["general_tools"] if t["name"] == "save_info")
    schema = A._schema_from_variables(save_info)
    assert schema["properties"]["patient_type"].get("enum") == ["NP", "F/U"]

    # pair repair drops orphans
    from livekit.agents.llm import FunctionCall, FunctionCallOutput
    fc = FunctionCall(call_id="c1", name="x", arguments="{}")
    out1 = FunctionCallOutput(call_id="c1", name="x", output="d1", is_error=False)
    orphan = FunctionCallOutput(call_id="c9", name="x", output="d9", is_error=False)
    # A window that opens on a tool pair is now dropped entirely: Gemini 400s on
    # a function_call turn that does not follow a user turn or a function
    # response, and truncation produces exactly that shape.
    assert A._repair_pairs([orphan, fc, out1]) == []
    # ...but a pair that sits behind real conversation is preserved, orphan gone
    lead = _mk_items().items[0]
    kept = A._repair_pairs([lead, orphan, fc, out1])
    assert [getattr(i, "call_id", None) for i in kept] == [None, "c1", "c1"]

    # masking: old outputs stubbed, newest kept
    ctx = _mk_items()
    items = list(ctx.items)
    old = FunctionCallOutput(call_id="c1", name="x", output="OLD", is_error=False)
    new = FunctionCallOutput(call_id="c2", name="x", output="NEW", is_error=False)
    seq = [old] + items + [new]
    A._mask_stale_tool_outputs(seq)
    assert seq[0].output == "[result recorded]" and new.output == "NEW"
    assert old.output == "OLD", "I5: the stub is a copy in this list; the shared item is untouched"

    # slots compression drops the duplicated array
    compressed = json.loads(A._compress_slots(json.dumps(
        {"slots": [{"slotId": "s1"}], "totalSlots": 1, "slotId1": "s1", "date1": "d"})))
    assert "slots" not in compressed and compressed["slotId1"] == "s1"

    # --- U9: silence metrics. Timeline (seconds):
    #   0-1 caller speaks | 1-3 nobody (TTFA 2s, gap 2s)
    #   3-5 agent speaks  | 5-13 nobody while a tool runs (gap 8s -> MSG)
    #   13-14 agent speaks again
    m = A.CallMetrics()
    m.set_user(True, 0.0)
    m.set_user(False, 1.0)
    m.set_agent(True, 3.0)
    m.set_agent(False, 5.0)
    m.set_agent(True, 13.0)
    m.tool_done("appointment-search", 4.0, 13.0)  # 1s covered by speech, 8s silent
    m.set_agent(False, 14.0)
    s = m.summary()
    assert s["max_silent_gap_s"] == 8.0, s
    assert s["ttfa_p95_s"] == 2.0, s
    tool = s["tools"][0]
    assert tool["silent_s"] == 8.0 and tool["wall_s"] == 9.0, tool
    assert abs(tool["ccr"] - 1 / 9) < 0.01, tool
    # a fully covered tool scores 1.0 and never divides by zero
    m2 = A.CallMetrics()
    m2.set_agent(True, 0.0)
    m2.tool_done("get-slots", 0.0, 3.0)
    assert m2.summary()["tools"][0]["ccr"] == 1.0
    assert A.CallMetrics().summary()["ttfa_p95_s"] is None

    # U2: every slow tool has an ack line now (config ships them all null)
    for t in ("patient-search", "appointment-search", "get-slots"):
        assert A.ACK.get(t), t
    # U4 reverted: the intent-first greeting trapped the call in triage
    assert "book, change, or cancel" not in cfg["begin_message"], cfg["begin_message"]
    # U5: verify carries the one-lookup rule
    verify = next(s for s in cfg["states"] if s["name"] == "verify")
    assert "NOT call patient-search first" in verify["state_prompt"]
    # triage exit rule + the no-fake-lookups rule
    triage = next(s for s in cfg["states"] if s["name"] == "triage")
    assert "INTENT KNOWN (mechanical)" in triage["state_prompt"]
    assert "Never report a lookup you did not run" in cfg["general_prompt"]

    # --- routing: a wrong-state tool call must become forward progress, never a
    # dead end. Before the BFS rewrite, triage mapped nothing (the model got
    # "unknown AI function" and invented an answer) and identity sent a booking
    # caller's patient_search into the REFILL flow.
    want = {
        "triage":   {"get_slots": "transition_to_identity",
                     "patient_search": "transition_to_identity",
                     "book_appointment": "transition_to_identity"},
        "identity": {"patient_search": "transition_to_verify",
                     "appointment_search": "transition_to_verify",
                     "transfer_to_front_desk": "transition_to_handoff"},
        "verify":   {"get_slots": "transition_to_booking",
                     "cancel_appointment": "transition_to_cancel"},
    }
    for state_name, expect in want.items():
        m = A._elsewhere_map(A.StateAgent(state_name))
        for tool, dest in expect.items():
            assert m.get(tool) == dest, f"{state_name}/{tool} -> {m.get(tool)}, want {dest}"
    # every destination must be a transition this state actually offers
    for state_name in (s["name"] for s in cfg["states"]):
        a = A.StateAgent(state_name)
        edges = {f"transition_to_{e['destination_state_name']}"
                 for e in (a.state_cfg.get("edges") or [])}
        for tool, dest in A._elsewhere_map(a).items():
            assert dest in edges, f"{state_name}/{tool} -> {dest} is not an edge"

    # owner 2026-09-30: at most two lines per wait — the ack, then one "still looking"
    assert 1 + len(A.FILLER_LADDER) <= 2 and A.FILLER_LADDER[0][0] > A.ACK_DELAY_S, A.FILLER_LADDER
    assert "stay on the line" in A.FILLER_LADDER[0][1]
    assert A.ACK["patient-search"] == A.ACK["appointment-search"] == A._PULLING_UP == "Let me pull that up."

    # B4 structural: an empty get-slots result short-circuits llm_node with a
    # deterministic alternate offer — the model never gets to dead-end the call.
    from livekit.agents.llm import ChatMessage, FunctionCall, FunctionCallOutput
    def _slots(total, args='{"actorLocation":"Sugar Land"}', degraded=False, res="success"):
        return [FunctionCall(call_id="g1", name="get-slots", arguments=args),
                FunctionCallOutput(call_id="g1", name="get-slots", is_error=False,
                                   output=json.dumps({"results": res, "degraded": degraded,
                                                      "totalSlots": total}))]
    st = A.CallState()
    offer = A._empty_slots_offer(_slots(0), st)
    assert offer and "Katy" in offer and len(offer.split()) <= 16, offer  # P2.7: short (was 25 words)
    assert "next week" not in offer and "later date" not in offer, "RM_9nYB: never a range already searched"
    assert st.empty_slot_offers == 1
    # 2nd empty result, the other clinic: both are empty -> a message, no ping-pong
    offer2 = A._empty_slots_offer(_slots(0, args='{"actorLocation":"Katy"}'), st)
    assert offer2 and "either clinic" in offer2 and "message" in offer2, offer2
    # katy asked first -> offers Sugar Land
    assert "Sugar Land" in A._empty_slots_offer(_slots(0, args='{"actorLocation":"Katy"}'),
                                                A.CallState())
    # must NOT fire on: slots available / degraded backend / non-success /
    # newest item not the get-slots output
    # O30: the shape the -lk backend really sends (RM_GnouMDLc2CGS never got this line)
    real = A._empty_slots_offer(_slots(0, args='{"actorLocation":"744"}', degraded="false",
                                       res="no_slots_found"), A.CallState())
    assert real and real.startswith("Nothing's open at Katy"), real
    assert A._empty_slots_offer(_slots(0, degraded="true", res="no_slots_found"), A.CallState()) is None
    offer3 = A._empty_slots_offer(_slots(0), st)
    assert "either clinic" in offer3, offer3
    # the same clinic twice (a different date): still offers the other one
    st4 = A.CallState()
    A._empty_slots_offer(_slots(0, args='{"actorLocation":"744"}'), st4)
    again = A._empty_slots_offer(_slots(0, args='{"actorLocation":"744"}'), st4)
    assert again.startswith("Still nothing at Katy") and "Sugar Land" in again, again
    assert A._empty_slots_offer(_slots(3), A.CallState()) is None
    assert A._empty_slots_offer(_slots(0, degraded=True), A.CallState()) is None
    assert A._empty_slots_offer(_slots(0, res="system_unavailable"), A.CallState()) is None
    later = _slots(0) + [ChatMessage(role="user", content=["hello?"])]
    assert A._empty_slots_offer(later, A.CallState()) is None
    assert A._empty_slots_offer([], A.CallState()) is None
    print("OK — B4 deterministic empty-schedule offer")

    # W2: entering a state mid-call generates immediately — no watchdog wait.
    # The guard logic is what broke live (4x 7-15s stalls, §14.2), so that is
    # what the unit pins: every skip condition, and the RuntimeError swallow.
    from types import SimpleNamespace as NS
    # RM_3p8J9uiBN55T: the LIVE handoff snapshot carries only messages — no
    # function_call, no function_call_output. The old mock added both, which is
    # why 14/14 units stayed green while all five production handoffs skipped.
    # Build the ctx the way the session really hands it over, and drive the
    # floor state through the same CallMetrics events the session emits.
    def _sess(user_msgs=1, speech_done=None, user_state="listening",
              ending=False, raise_closing=False, agent_spoke_after=False):
        calls = []
        def gen(**kw):
            if raise_closing:
                raise RuntimeError("AgentSession is closing")
            calls.append(1)
        sp = None if speech_done is None else NS(done=lambda: speech_done)
        st = A.CallState()
        if ending:
            st.ending = True
        if user_msgs:
            st.metrics.set_user(True, 1.0)
            st.metrics.set_user(False, 2.0)     # caller finished: now waiting
            if agent_spoke_after:
                st.metrics.set_agent(True, 2.5)  # agent took the floor
                st.metrics.set_agent(False, 3.0)
        sess = NS(userdata=st, current_speech=sp, user_state=user_state,
                  generate_reply=gen)
        items = [ChatMessage(role="user", content=["hi"])] * user_msgs
        fake = NS(session=sess, chat_ctx=NS(items=items), state_name="t")
        return fake, calls
    fake, calls = _sess()
    A.BaseStateAgent._enter_generate(fake)
    assert calls, "tool-only handoff (caller waiting, agent silent) must generate"
    # the failure this replaces: production ctx has NO tool items, so any check
    # that demands them can never fire on a real handoff
    assert not any(getattr(i, "type", "") in ("function_call", "function_call_output")
                   for i in fake.chat_ctx.items), "live handoff ctx carries no tool items"
    # a turn that SPOKE and then transitioned still holds the floor (the pile-on
    # that failed two bake-offs on 2026-09-02)
    fake, calls = _sess(agent_spoke_after=True)
    A.BaseStateAgent._enter_generate(fake)
    assert not calls, "speech-then-transition must NOT generate again"
    for kw in (dict(user_msgs=0),              # fresh call: greeting owns t=0
               dict(speech_done=False),        # speech scheduled/playing
               dict(user_state="speaking"),    # caller mid-utterance
               dict(ending=True)):             # call already over
        fake, calls = _sess(**kw)
        A.BaseStateAgent._enter_generate(fake)
        assert not calls, f"must not generate for {kw}"
    fake, calls = _sess(speech_done=True)      # finished speech is not a floor-holder
    A.BaseStateAgent._enter_generate(fake)
    assert calls, "a done speech handle must not block entry generation"
    # the signal itself: caller_waiting() is set by the caller stopping and
    # cleared by the agent starting to speak
    m = A.CallMetrics()
    assert not m.caller_waiting(), "no caller turn yet = agent owns the floor"
    m.set_user(True, 1.0); m.set_user(False, 2.0)
    assert m.caller_waiting(), "caller stopped, agent silent = caller is waiting"
    m.set_agent(True, 2.4)
    assert not m.caller_waiting(), "agent speaking clears the wait"
    A.BaseStateAgent._enter_generate(_sess(raise_closing=True)[0])  # must not raise
    print("OK — W2 generate-on-enter guards")

    # P3a: the session accepts and resolves the backchannel-proof interruption
    # config (one-word transcripts must not truncate a readout). Same dict shape
    # as entrypoint's, minus the turn-detector model load.
    from livekit.agents import AgentSession
    s = AgentSession(llm=A._llm(), turn_handling={
        "interruption": {"min_words": 2, "min_duration": 0.6}})
    icfg = s.options.interruption
    assert icfg["min_words"] == 2, icfg
    assert icfg["min_duration"] == 0.6, icfg
    assert icfg["resume_false_interruption"] is True  # default kept
    print("OK — P3a interruption config accepted")

    # W1: the booking force must never loop — call5 measured 10 consecutive
    # forces against a 12s in-flight get-slots. Pin every stop condition.
    st = A.CallState()
    assert A._b4_should_force("booking", 2, [], st) is True and st.b4_forces == 1
    assert A._b4_should_force("booking", 3, [], st) is True and st.b4_forces == 2
    assert A._b4_should_force("booking", 4, [], st) is False, "cap of 2 must hold"
    st = A.CallState(); st.tool_calls["get-slots"] = 1   # dispatched, not returned
    assert A._b4_should_force("booking", 2, [], st) is False, "in-flight dispatch must stop it"
    st = A.CallState(); st.tools_in_flight = 1
    assert A._b4_should_force("booking", 2, [], st) is False, "mid-flight tool must stop it"
    st = A.CallState()
    assert A._b4_should_force("booking", 2, ["get-slots"], st) is False, "returned must stop it"
    assert A._b4_should_force("booking", 1, [], st) is False, "first pass is the model's"
    assert A._b4_should_force("verify", 2, [], st) is False, "booking only"
    st = A.CallState(); st.writes["book-appointment"] = "{}"
    assert A._b4_should_force("booking", 2, [], st) is False, "post-write is done"
    assert st.b4_forces == 0
    print("OK — W1 booking-force stop conditions")

    # W5: a write is no longer silent — one neutral ack at t=0, never repeated,
    # and never S4 confirmation wording (the outcome is unknown while it runs)
    import re as _re
    from tests.test_scenarios import CONFIRMED_RE
    said5 = []
    _, ctxw5 = _stub(A.CallState(), said5, [])
    A._ack({"name": "book-appointment"}, ctxw5)
    assert said5, "a write must speak an ack"
    assert not _re.search(CONFIRMED_RE, said5[0], _re.I), said5[0]
    A._ack({"name": "book-appointment"}, ctxw5)
    assert len(said5) == 1, "the ack line must not repeat in one call"
    A._ack({"name": "cancel-appointment"}, ctxw5)
    assert len(said5) == 2 and said5[1] == A.ACK["cancel-appointment"], "I12: each write has its own line"
    A._ack({"name": "get-slots", "speak_during_execution": False}, ctxw5)
    assert len(said5) == 2, "non-write without the speak flag stays silent"
    print("OK — W5 write ack: neutral, once, no confirmation wording")

    asyncio.run(_timing_checks())

    # ---- C1/C3 PII confirmation gates (2026-09-02) ----------------------
    async def _pii_gate_checks():
        book_cfg = {"name": "book-appointment", "url": "http://127.0.0.1:1/x",
                    "timeout_ms": 200}
        base_vars = {"first_name": "Janet", "last_name": "Sample",
                     "date_of_birth": "2000-01-01", "slot_id": "S1",
                     "gender": "male"}  # G1: required for the write, so the PII gate is what's tested
        # C1: neither chart_confirmed nor spelled-confirmed -> write REFUSED
        stg = A.CallState(); stg.vars.update(base_vars)
        sg = types.SimpleNamespace(userdata=stg, say=lambda *a, **k: None)
        cg = types.SimpleNamespace(session=sg)
        r = await A._http_call(book_cfg, {}, cg)
        assert r.startswith("REFUSED") and "did NOT run" in r, r
        assert not stg.writes, "a refused booking must not record a write attempt"
        # best_effort is not enough for the write
        stg.vars["name_status"] = "best_effort"
        r = await A._http_call(book_cfg, {}, cg)
        assert r.startswith("REFUSED"), r
        # spelled-confirmed passes the gate (request then fails on the dead
        # localhost URL -> any non-REFUSED outcome string proves gate passage)
        stg.vars["name_status"] = "confirmed"
        r = await A._http_call(book_cfg, {}, cg)
        assert "REFUSED" not in r, r
        # chart_confirmed=yes passes on its own
        st2 = A.CallState(); st2.vars.update(base_vars)
        st2.vars["chart_confirmed"] = "yes"
        c2 = types.SimpleNamespace(session=types.SimpleNamespace(
            userdata=st2, say=lambda *a, **k: None))
        r = await A._http_call(book_cfg, {}, c2)
        assert "REFUSED" not in r, r
        # reads are untouched by the gate (still hit the required-vars guard only)
        r = await A._http_call({"name": "patient-search", "url": "http://127.0.0.1:1/x",
                                "timeout_ms": 200}, {}, cg)
        assert not r.startswith("REFUSED"), r
    asyncio.run(_pii_gate_checks())

    # C3: spelled-readback transcript evidence
    def _hist_ctx(assistant_lines, tools_ran=()):
        st = A.CallState()
        for t in tools_ran:
            st.metrics.tools.append({"tool": t})
        items = [types.SimpleNamespace(type="message", role="assistant",
                                       text_content=l) for l in assistant_lines]
        sess = types.SimpleNamespace(userdata=st,
                                     history=types.SimpleNamespace(items=items))
        return types.SimpleNamespace(session=sess)
    # C2: the clinic must be OFFERED before any slot search (RM_3p8J9uiBN55T:
    # the model filled desired_appointment_location="913" itself and searched
    # Sugarland without asking; the presence check could not see it).
    _slot_vars = {"first_name": "Janet", "last_name": "Sample",
                  "date_of_birth": "2000-01-01", "patient_type": "NP",
                  "desired_appointment_location": "913"}

    async def _clinic_gate_checks():
        cfg = {"name": "get-slots", "url": "http://127.0.0.1:1/x", "timeout_ms": 200}
        ctx = _hist_ctx(["Let me check what's open."])
        ctx.session.userdata.vars.update(_slot_vars)
        r = await A._http_call(cfg, {}, ctx)
        assert r.startswith("REFUSED") and "Katy" in r and "Sugarland" in r, r
        # offered the choice -> gate passes (dead URL, so any non-REFUSED
        # outcome proves passage — same trick as the C1 unit)
        ctx = _hist_ctx(["Which clinic works better for you, Katy or Sugarland?"])
        ctx.session.userdata.vars.update(_slot_vars)
        r = await A._http_call(cfg, {}, ctx)
        assert "REFUSED" not in r, r
        # the W6 prefetch must not dispatch either — its result is replayed to
        # the model's later call, so a captured refusal would outlive the fix
        # and would burn the one-dispatch-per-call budget
        ctx = _hist_ctx(["Let me check what's open."])
        ctx.session.userdata.vars.update(_slot_vars)
        A._prefetch_slots(ctx)
        assert ctx.session.userdata.slots_prefetches == 0, "no clinic -> no prefetch"
        assert ctx.session.userdata.slots_prefetch is None
        orig, dispatched = A._http_call, []
        async def _stub(*a, **k):
            dispatched.append(1)
            return "{}"
        A._http_call = _stub
        try:
            ctx = _hist_ctx(["Katy or Sugarland?"])
            ctx.session.userdata.vars.update(_slot_vars)
            A._prefetch_slots(ctx)
            assert ctx.session.userdata.slots_prefetches == 1, "offered -> prefetch runs"
            await ctx.session.userdata.slots_prefetch[1]
        finally:
            A._http_call = orig
        assert dispatched, "prefetch should have dispatched once"
    asyncio.run(_clinic_gate_checks())
    assert A._clinic_offered(_hist_ctx(["We're in Sugar Land, off the freeway."])), \
        "spaced 'Sugar Land' counts as offering the clinic"
    assert not A._clinic_offered(_hist_ctx(["What day works for you?"]))
    _caller_only = types.SimpleNamespace(session=types.SimpleNamespace(
        userdata=A.CallState(), history=types.SimpleNamespace(items=[
            types.SimpleNamespace(type="message", role="user",
                                  text_content="I usually go to Katy")])))
    assert A._clinic_offered(_caller_only), \
        "I11: the caller's own clinic words count, as they do for the save gate (no re-ask)"
    _nobody = types.SimpleNamespace(session=types.SimpleNamespace(
        userdata=A.CallState(), history=types.SimpleNamespace(items=[
            types.SimpleNamespace(type="message", role="user", text_content="whatever is earliest"),
            types.SimpleNamespace(type="message", role="assistant", text_content="What day works?")])))
    assert not A._clinic_offered(_nobody), "a clinic nobody said is still a guess"
    print("OK — C2 clinic gate: no slot search before the caller is offered a clinic")

    args = {"first_name": "Janet", "last_name": "Sample", "name_status": "confirmed"}
    ok, _ = A._spelled_readback_ok(_hist_ctx([
        "First name, J, A, N, E, T — correct?",
        "Last name, S, A, M, P, L, E — correct?"]), args)
    assert ok, "both names spelled -> confirmed allowed"
    ok, why = A._spelled_readback_ok(_hist_ctx([
        "First name, J, A, N, E, T — correct?"]), args)
    assert not ok and "Sample" in why and "REFUSED" in why, why
    ok, why = A._spelled_readback_ok(_hist_ctx(["Thanks, got your name."]), args)
    assert not ok, "no spelling anywhere -> confirmed refused"
    ok, _ = A._spelled_readback_ok(
        _hist_ctx(["Thanks."], tools_ran=("check_texted_name",)), args)
    assert not ok, "the texted-name path is gone: only a spoken readback confirms"
    ok, _ = A._spelled_readback_ok(_hist_ctx(["Hi."]),
                                   {"first_name": "Al", "last_name": "Bo",
                                    "name_status": "confirmed"})
    assert ok, "1-2 letter names are not blockable"
    assert A._spelled_in("say s-a-m-p-l-e please", "Sample")
    assert not A._spelled_in("your name is Sample", "Sample"), \
        "speaking the name normally is NOT a spelled readback"
    assert A._spelled_in("Last name, L, O, P, E, Z, correct?", "López"), \
        "diacritics must fold before matching (RM_W3FF5swedjKS refusal loop)"
    print("OK — C1/C3 PII gates: write blocked till confirmed, claims need transcript proof")

    # Cost meter: LLM must be priced PER REQUEST. The >272K surcharge is a
    # per-request cliff on the FULL prompt (cached tokens included — they still
    # occupy the window), so pricing call totals would both fake-trigger it and
    # hide a real one.
    from test_clinic_agent import post_call as PC
    small = [{"prompt": 13_000, "cached": 10_000, "completion": 200}] * 28
    base, wr, peak = PC.llm_cost(small, "gpt-5.6-luna")
    assert peak == 13_000, peak
    # 364k cumulative tokens must NOT trigger the cliff
    assert sum(r["prompt"] for r in small) > PC.LLM_LONG_CTX_TOKENS
    expect = 28 * ((3_000 * 0.20 + 10_000 * 0.020 + 200 * 1.20) / 1e6)
    assert abs(base - expect) < 1e-9, (base, expect)
    # cache-write estimate = uncached x the 0.25x delta, kept OUT of base
    assert abs(wr - 28 * (3_000 * 0.20 * 0.25 / 1e6)) < 1e-9, wr
    # one oversized request: whole request at 2x in / 1.5x out, cliff seen on the
    # full prompt even though the uncached delta alone is way under 272K
    big = [{"prompt": 300_000, "cached": 290_000, "completion": 100}]
    bbase, bwr, bpeak = PC.llm_cost(big, "gpt-5.6-luna")
    assert bpeak == 300_000
    assert abs(bbase - ((10_000 * 0.20 * 2 + 290_000 * 0.020 * 2
                         + 100 * 1.20 * 1.5) / 1e6)) < 1e-9, bbase
    assert bwr > 0
    # unknown model falls back to Luna rates rather than pricing at zero
    assert PC.llm_cost(small, "gpt-4.1")[0] == base
    print("OK — cost meter: per-request LLM pricing, 272K cliff on full prompt")

    # C4: chart_confirmed needs a spoken last-4 readback, like C3 needs a
    # spelled name. Digits are spoken as WORDS ("ends in eight three zero
    # three"), which is the form every observed call used.
    def _chart_ctx(lines, last4="8303", second=""):
        ctx = _hist_ctx(lines)
        ctx.session.userdata.vars["phoneNumberLastFour"] = last4
        if second:
            ctx.session.userdata.vars["phoneNumber2LastFour"] = second
        return ctx
    ok, why = A._chart_readback_ok(_chart_ctx(["I found your record."]))
    assert not ok and "REFUSED" in why and "eight three zero three" in why, why
    ok, _ = A._chart_readback_ok(_chart_ctx(
        ["The phone number on file ends in eight three zero three. Is that right?"]))
    assert ok, "spoken-word readback must satisfy the gate"
    ok, _ = A._chart_readback_ok(_chart_ctx(["Your number ending 8303, correct?"]))
    assert ok, "digit form must satisfy it too"
    ok, _ = A._chart_readback_ok(_chart_ctx(
        ["Ends in eight three zero four. Right?"]))
    assert not ok, "a DIFFERENT four digits is not a readback of this chart"
    ok, _ = A._chart_readback_ok(_chart_ctx(
        ["Ends in one two three four."], last4="8303", second="1234"))
    assert ok, "the second number on file counts (charts carry two)"
    # no last-4 on the chart at all: fail-OPEN once a lookup has actually run (or the
    # caller dead-ends) — but with no lookup at all this call a 'yes' proves nothing (I2)
    c4 = _chart_ctx(["I found your record."], last4="")
    ok, _ = A._chart_readback_ok(c4)
    assert not ok, "I2: no chart looked up this call -> chart_confirmed refused"
    c4.session.userdata.lookups_served.add("patient-search|maria|lopez|1920-01-01")
    ok, _ = A._chart_readback_ok(c4)
    assert ok, "nothing to read back must not block the call"
    assert A._digits_read_aloud("ends in eight three oh three", "8303"), \
        "'oh' for zero is how people say phone numbers"
    assert not A._digits_read_aloud("ends in eight three", "8303")
    print("OK — C4 chart gate: chart_confirmed needs a spoken last-4 readback")

    # B7: a re-ask phrased as an imperative is still a re-ask. This exact
    # three-message shape failed cancel-happy across two days and two harnesses
    # because both detector forms required question marks.
    _M = lambda role, txt: types.SimpleNamespace(type="message", role=role,
                                                 text_content=txt)
    _FC = lambda n: types.SimpleNamespace(type="function_call", name=n)
    loop = [_FC("appointment-search"),
            _M("assistant", "I have two appointments. Which one should I cancel?"),
            _M("user", "The September eighth one at four o'clock please."),
            _M("assistant", "Please specify September eighth at four, or September "
                            "twenty third at nine thirty."),
            _M("user", "Yes, cancel it."),
            _M("assistant", "Which appointment date should I remove?")]
    assert A._question_loop(loop), "imperative middle re-ask must not hide the loop"
    assert A._solicits("Please specify September eighth at four.")
    assert A._solicits("Which one should I cancel?")
    assert not A._solicits("I have cancelled that for you."), \
        "a declarative is not a solicitation — forcing must stay narrow"
    assert not A._solicits("Your appointment is on the eighth at four.")
    # a normal ask -> confirm -> save flow must still not trip it
    fine = [_M("assistant", "What is your date of birth?"),
            _M("user", "January first nineteen twenty."),
            _M("assistant", "Please confirm: January first, nineteen twenty?"),
            _M("user", "Yes."),
            _FC("save_info")]
    assert not A._question_loop(fine), "two asks then an action is the normal design"
    print("OK — B7 question loop: imperative re-asks count, declaratives do not")

    # #6: coverage must ignore a tool that returned instantly — a prefetch-served
    # read has wall ~= quiet ~= 0 and used to win "worst" in 4 of 5 real calls
    cm = A.CallMetrics()
    cm.tools = [{"tool": "patient-search", "wall_s": 0.0, "silent_s": 0.0, "ccr": 0.0},
                {"tool": "get-slots", "wall_s": 9.63, "silent_s": 7.1, "ccr": 0.263}]
    assert cm.summary()["worst_cover"]["tool"] == "get-slots", cm.summary()["worst_cover"]
    cm.tools = [{"tool": "patient-search", "wall_s": 0.0, "silent_s": 0.0, "ccr": 0.0}]
    assert cm.summary()["worst_cover"] is None, "no rateable tool -> no verdict"

    # #4: a caller utterance that never produced a transcript is counted on the
    # NEXT episode (the final transcript legitimately lands after they stop)
    cm = A.CallMetrics()
    assert cm.speech_started() is False, "first episode can't follow a drop"
    cm.set_user(True, 1.0); cm.set_user(False, 2.0)
    cm.transcript_arrived()
    assert cm.speech_started() is False, "transcribed episode is not a drop"
    cm.set_user(True, 3.0); cm.set_user(False, 3.8)               # 0.8 s of speech, no transcript
    assert cm.speech_started() is True, "untranscribed episode -> drop on next start"
    cm.set_user(True, 5.0); cm.set_user(False, 5.2)               # I17: a 0.2 s blip, no transcript
    assert cm.speech_started() is False, "a blip is not a dropped utterance"
    assert cm.stt_misses == 1 and cm.speech_episodes == 4, (cm.stt_misses, cm.speech_episodes)
    assert cm.summary()["stt"] == {"episodes": 4, "drops": 1}
    print("OK — metrics: coverage ignores instant tools, STT drops counted")

    print("OK — diet port sane:", len(cfg["states"]), "states; instructions",
          len(ins), "chars (static)")
    _f6_checks()


def _f6_checks():
    """F6 (RM_J3ofkeoY8vYG): a one-word answer transcribed by STT with NO VAD
    event must still count as the caller finishing a turn."""
    from livekit.agents.llm import ChatMessage
    NS = types.SimpleNamespace
    # the live sequence: agent asked, went quiet at 3.0; "Yep." final transcript
    # at 5.0; no user_state_changed ever fired
    m = A.CallMetrics()
    m.set_agent(True, 1.0); m.set_agent(False, 3.0)
    assert not m.caller_waiting()
    m.transcript_arrived(5.0)
    assert m.caller_waiting(), "final transcript with no VAD must start the caller's wait"
    assert m.silence_since == 5.0 and m.max_silent_gap == 2.0, (m.silence_since, m.max_silent_gap)
    # W2 entry generation now fires on that state
    calls = []
    sess = NS(userdata=NS(metrics=m, ending=False), current_speech=None, user_state="listening",
              generate_reply=lambda **k: calls.append(1))
    fake = NS(session=sess, chat_ctx=NS(items=[ChatMessage(role="user", content=["Yep."])]), state_name="identity")
    A.BaseStateAgent._enter_generate(fake)
    assert calls, "VAD-less 'Yep.' must generate on state entry (the J3 stall)"
    # agent speaking when the transcript lands: the caller is not waiting on us
    m2 = A.CallMetrics(); m2.set_agent(True, 1.0); m2.transcript_arrived(1.5)
    assert not m2.caller_waiting()
    # VAD path unchanged: the wait started when VAD saw the caller stop
    m3 = A.CallMetrics(); m3.set_user(True, 1.0); m3.set_user(False, 2.0); m3.transcript_arrived(2.3)
    assert m3._turn_ended == 2.0, m3._turn_ended
    # legacy call (no timestamp) still only settles the STT-drop counter
    m4 = A.CallMetrics(); m4.set_agent(True, 1.0); m4.set_agent(False, 3.0); m4.transcript_arrived()
    assert not m4.caller_waiting() and m4.silence_since == 3.0
    print("OK — F6 transcript marks the caller waiting (no-VAD one-word answers)")
    _item2_checks()


def _conv_ctx(pairs, state=None):
    """A session history of (role, text) pairs — both sides, unlike _hist_ctx."""
    st = state or A.CallState()
    items = [types.SimpleNamespace(type="message", role=r, text_content=t) for r, t in pairs]
    return types.SimpleNamespace(session=types.SimpleNamespace(
        userdata=st, history=types.SimpleNamespace(items=items)))


def _item2_checks():
    """F2/F3/F7 provenance gates: a saved DOB / clinic / visit type must be
    evidenced by the CALLER's words (RM_tm2JAPKsaBJZ, RM_GHQBFre2hsPy, J3)."""
    # ---- DOB
    ok, why = A._dob_evidenced(_conv_ctx([("assistant", "Can I have your name?"),
                                          ("user", "Maria Lopez.")]), "1970-01-01")
    assert not ok and "REFUSED date_of_birth" in why, "tm2: DOB never asked -> refused"
    for said, dob in [("It is one one nineteen twenty.", "1920-01-01"),          # J3, live STT words
                      ("01/01/1920", "1920-01-01"),                               # digits
                      ("born nineteen hundred and twenty", "1920-01-01"),
                      ("march fourth two thousand five", "2005-03-04"),
                      ("march fourth twenty oh five", "2005-03-04"),
                      ("july nineteen seventy eight", "1978-07-19"),
                      ("nineteen eighty-two", "1982-11-30")]:
        assert A._dob_evidenced(_conv_ctx([("user", said)]), dob)[0], (said, dob)
    ok, _ = A._dob_evidenced(_conv_ctx([("user", "one one twenty"),
                                        ("assistant", "Please confirm: January first, nineteen twenty?"),
                                        ("user", "Yes.")]), "1920-01-01")
    assert ok, "readback + yes is evidence even when the caller dropped the century"
    ok, _ = A._dob_evidenced(_conv_ctx([("assistant", "Please confirm: January first, nineteen twenty?"),
                                        ("user", "No, seventy.")]), "1920-01-01")
    assert not ok, "readback + no is not evidence"
    assert not A._dob_evidenced(_conv_ctx([("user", "twenty thirty")]), "2030-01-01")[0], "future year"
    assert not A._dob_evidenced(_conv_ctx([("user", "eighteen fifty")]), "1850-01-01")[0], "implausible"
    # ---- clinic (GHQ: 744 saved with no caller words)
    assert not A._CLINIC_RE.search("whatever you have, soonest")
    for w in ("Sugar Land please", "sugarland", "Katy", "Katie is closer"):
        assert A._CLINIC_RE.search(w), w
    # ---- patient type
    P = A._patient_type_evidenced
    assert P(_conv_ctx([("user", "I am a new patient, I have not seen Dr. Doe before.")]), "NP")[0]
    assert P(_conv_ctx([("user", "I need to book a follow up.")]), "F/U")[0]
    assert P(_conv_ctx([("user", "Hi, I need to cancel my appointment.")]), "F/U")[0], \
        "a caller with an appointment is an existing patient (cancel flow saves F/U by prompt)"
    assert P(_conv_ctx([("user", "I need a refill on my metoprolol.")]), "F/U")[0]
    ok, why = P(_conv_ctx([("user", "I want to book an appointment."), ("assistant", "Which clinic?")]), "NP")
    assert not ok and "seen Dr. Doe before" in why, "J3/GHQ: NP assumed, never asked"
    assert not P(_conv_ctx([("user", "I want to book an appointment.")]), "F/U")[0]
    assert P(_conv_ctx([("assistant", "Have you seen Dr. Doe before?"), ("user", "No, never.")]), "NP")[0]
    assert P(_conv_ctx([("assistant", "Have you seen Dr. Doe before?"), ("user", "Yes, I have.")]), "F/U")[0]
    assert not P(_conv_ctx([("assistant", "Have you seen Dr. Doe before?"), ("user", "Yes, I have.")]), "NP")[0]
    assert P(_conv_ctx([("assistant", "Are you a new patient with us?"), ("user", "Yes.")]), "NP")[0]
    assert P(_conv_ctx([("assistant", "Are you a new patient with us?"), ("user", "No.")]), "F/U")[0]
    assert P(_conv_ctx([("assistant", "Have you ever been to the clinic before, at any location?"),
                        ("user", "Yeah, I've seen doctor Doe.")]), "F/U")[0]
    assert P(_conv_ctx([("assistant", "Have you ever been to the clinic before, at any location?"),
                        ("user", "No.")]), "NP")[0]
    # voice_vad_miss_low (2026-09-21): STT split "No, never." into two messages
    # and the DOB question had already been asked when the save landed —
    # three false refusals, 14.7s on that turn
    assert P(_conv_ctx([("assistant", "Have you seen Dr. Doe before?"), ("user", "No."), ("user", "Never."),
                        ("assistant", "What is your date of birth?"), ("user", "One one nineteen twenty.")]),
             "NP")[0], "the reply to the seen-question counts even after later questions"
    assert not P(_conv_ctx([("assistant", "Have you seen Dr. Doe before?"), ("user", "No."), ("user", "Never."),
                            ("assistant", "What is your date of birth?"), ("user", "One one nineteen twenty.")]),
                 "F/U")[0]
    assert A._dob_evidenced(_conv_ctx([("user", "one one twenty"),
                                       ("assistant", "Please confirm: January first, nineteen twenty?"),
                                       ("user", "Yes."), ("assistant", "Which clinic?"), ("user", "Katy")]),
                            "1920-01-01")[0], "readback+yes survives later turns"
    # ---- handler: partial save — the bad field is dropped, the rest lands
    cfg = next(t for s in A.CONFIG["states"] if s["name"] == "identity"
               for t in (s.get("tools") or []) + A.CONFIG["general_tools"] if t.get("name") == "save_info")
    orig = A._http_call
    async def _stub(*a, **k):
        return "{}"
    A._http_call = _stub
    try:
        async def _drive():
            agent = types.SimpleNamespace(state_name="identity")
            handler, _ = A._make_handler(agent, cfg)
            ctx = _conv_ctx([("assistant", "Can I have your first and last name?"),
                             ("user", "Maria Lopez.")])
            out = await handler({"first_name": "Maria", "last_name": "Lopez", "gender": "female",
                                 "date_of_birth": "1970-01-01", "patient_type": "NP"}, ctx)
            v = ctx.session.userdata.vars
            assert v.get("first_name") == "Maria" and "gender" not in v, \
                f"I6: a gender the caller never said is dropped silently: {v}"
            assert "date_of_birth" not in v and "patient_type" not in v, v
            assert out.startswith("Saved the other fields.") and "REFUSED date_of_birth" in out \
                and "REFUSED patient_type" in out, out
            # evidenced values save normally
            ctx2 = _conv_ctx([("user", "I'm a new patient. My date of birth is January first, nineteen twenty."),
                              ("assistant", "Please confirm: January first, nineteen twenty?"), ("user", "Yes.")])
            out2 = await handler({"date_of_birth": "1920-01-01", "patient_type": "NP",
                                  "first_name": "Maria", "last_name": "Lopez"}, ctx2)
            assert out2 == "Saved." and ctx2.session.userdata.vars["date_of_birth"] == "1920-01-01", out2
            # GHQ shape in booking: agent asked, caller never answered -> location dropped
            handler_b, _ = A._make_handler(types.SimpleNamespace(state_name="booking"), cfg)
            ctx3 = _conv_ctx([("user", "I want to book."), ("assistant", "Which clinic works better for you, Katy or Sugarland?")])
            out3 = await handler_b({"desired_appointment_location": "744", "desired_appointment_day": "ANY"}, ctx3)
            assert "desired_appointment_location" not in ctx3.session.userdata.vars and "REFUSED desired_appointment_location" in out3, out3
            assert ctx3.session.userdata.vars.get("desired_appointment_day") == "ANY"
            ctx4 = _conv_ctx([("assistant", "Katy or Sugarland?"), ("user", "Sugar Land.")])
            await handler_b({"desired_appointment_location": "913"}, ctx4)
            assert ctx4.session.userdata.vars["desired_appointment_location"] == "913"
            # reschedule: the list knows the clinic — no caller words needed
            handler_r, _ = A._make_handler(types.SimpleNamespace(state_name="reschedule"), cfg)
            ctx5 = _conv_ctx([("user", "move my appointment")])
            await handler_r({"desired_appointment_location": "744"}, ctx5)
            assert ctx5.session.userdata.vars["desired_appointment_location"] == "744"
            await asyncio.sleep(0)
        asyncio.run(_drive())
    finally:
        A._http_call = orig
    print("OK — F2/F3/F7 provenance gates: DOB / clinic / visit type need caller evidence")
    _item3_checks()


def _item3_checks():
    """Item 3: no forcing lever fires while the agent's question is unanswered;
    the watchdog repeats the question instead of nudging the model to act; a
    corrected lookup must be consumed before transfer / recheck-done."""
    from livekit.agents.llm import ChatContext as _CC
    NS = types.SimpleNamespace
    # ---- _awaiting_answer
    def items(*pairs):
        ctx = _CC.empty()
        for role, text in pairs:
            ctx.add_message(role=role, content=text)
        return list(ctx.items)
    assert A._awaiting_answer(items(("user", "book"), ("assistant", "Katy or Sugarland?")))
    assert A._awaiting_answer(items(("assistant", "Please tell me which clinic you prefer.")))
    assert not A._awaiting_answer(items(("assistant", "Katy or Sugarland?"), ("user", "Sugar Land.")))
    assert not A._awaiting_answer(items(("user", "book"), ("assistant", "Let me check what's open.")))
    assert not A._awaiting_answer([])
    # tool traffic after the question does not answer it
    tail = items(("user", "book"), ("assistant", "Katy or Sugarland?"))
    tail.append(NS(type="function_call", name="save_info", call_id="c1", arguments="{}"))
    assert A._awaiting_answer(tail)

    # ---- llm_node: B4 disarmed behind an open question, armed after the answer
    _ag = A.StateAgent("booking")
    _st = A.CallState()
    _st.vars.update({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})

    class _FakeLLMDefault:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            async def gen():
                return
                yield
            return gen()
    _orig_default, _orig_session = A.Agent.default, getattr(A.BaseStateAgent, "session", None)
    A.Agent.default = _FakeLLMDefault
    A.BaseStateAgent.session = property(lambda self: NS(userdata=_st))
    try:
        async def _drive():
            _ag._passes = 1  # next pass is 2 -> B4 territory
            ms = NS(tool_choice=None)
            ctx = _CC.empty()
            ctx.add_message(role="user", content="I want to book")
            ctx.add_message(role="assistant", content="Which clinic works better for you, Katy or Sugarland?")
            async for _ in await _ag.llm_node(ctx, [], ms):
                pass
            assert ms.tool_choice is None and _st.b4_forces == 0, "GHQ: B4 must not arm on an open question"
            ms2 = NS(tool_choice=None)
            ctx.add_message(role="user", content="Sugar Land.")
            async for _ in await _ag.llm_node(ctx, [], ms2):
                pass
            assert ms2.tool_choice == "required" and _st.b4_forces == 1, "answered -> B4 arms as before"
            # F10: the name specialist's spell-back is not a question loop
            _nc = A.NameCollectorAgent(); ms4 = NS(tool_choice=None)
            ctx4 = _CC.empty()
            ctx4.add_message(role="user", content="Maria Lopez")
            ctx4.add_message(role="assistant", content="First name, M, A, R, I, A, correct?")
            ctx4.add_message(role="user", content="Yep.")
            ctx4.add_message(role="assistant", content="Last name, L, O, P, E, Z, correct?")
            ctx4.add_message(role="user", content="Yep.")
            _st.dead_end_forces = 0
            async for _ in await _nc.llm_node(ctx4, [], ms4):
                pass
            assert ms4.tool_choice is None and _st.dead_end_forces == 0, "K6 must not fire on the spell-back"
            # B2 promise-then-question: the question wins (no forcing)
            _ag2 = A.StateAgent("verify"); ms3 = NS(tool_choice=None)
            ctx3 = _CC.empty()
            ctx3.add_message(role="user", content="book me")
            ctx3.add_message(role="assistant", content="Let me look that up. Which day works for you?")
            async for _ in await _ag2.llm_node(ctx3, [], ms3):
                pass
            assert ms3.tool_choice is None, "a promise that ends in a question is awaiting an answer"
        asyncio.run(_drive())
    finally:
        A.Agent.default = _orig_default
        if _orig_session is not None:
            A.BaseStateAgent.session = _orig_session

    # ---- watchdog: repeat the question once, then "are you still there", then quiet
    async def _wd():
        said, replies = [], []
        st = A.CallState()
        st.metrics.silence_since = time.monotonic() - 60
        sess, _ = _stub(st, said, replies, agent_lines=["Which clinic works better for you, Katy or Sugarland?"])
        orig = A.IDLE_NUDGE_S
        A.IDLE_NUDGE_S = 0.05
        try:
            wd = A.attach_idle_watchdog(sess, st)
            await asyncio.sleep(3.4)   # the loop ticks once a second
            wd.cancel(); await asyncio.gather(wd, return_exceptions=True)
        finally:
            A.IDLE_NUDGE_S = orig
        assert replies == [A._REASK], replies
        assert said == [A._STILL_THERE], said
        assert st.nudges == 0, "a question is not an unkept promise: no _NUDGE"
        # a stalled promise still gets the old nudge
        said2, replies2 = [], []
        st2 = A.CallState(); st2.metrics.silence_since = time.monotonic() - 60
        sess2, _ = _stub(st2, said2, replies2, agent_lines=["Let me pull that up."])
        A.IDLE_NUDGE_S = 0.05
        try:
            wd = A.attach_idle_watchdog(sess2, st2)
            await asyncio.sleep(1.2)
            wd.cancel(); await asyncio.gather(wd, return_exceptions=True)
        finally:
            A.IDLE_NUDGE_S = orig
        assert replies2 and replies2[0] == A._NUDGE, replies2
    asyncio.run(_wd())

    # ---- corrected lookup must be consumed before transfer / recheck-done
    async def _lk():
        st = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})
        key = "patient-search|maria|lopez|1920-01-01"
        assert A._unconsumed_lookup(st) is None
        fut = asyncio.get_running_loop().create_future()
        st.lookups[key] = fut
        assert A._unconsumed_lookup(st) == key, "in flight counts: the model reads it via patient-search (speech-covered wait)"
        fut.set_result('{"patientSearchResult":"success","phoneNumberLast4":"8303"}')
        assert A._unconsumed_lookup(st) == key
        tcfg = next(t for s in A.CONFIG["states"] for t in (s.get("tools") or [])
                    if t.get("type") == "transfer_call")
        said = []
        ctx = NS(session=NS(userdata=st, say=lambda m, **k: said.append(m),
                            history=NS(items=[NS(type="message", role="user",
                                                 text_content="My date of birth is January first, nineteen twenty.")])))
        handler, _ = A._make_handler(NS(state_name="verify"), tcfg)
        out = await handler({}, ctx)
        assert out == A._LOOKUP_PENDING and said == [] and not st.ending, (out, said)
        # save_info(record_recheck_done=yes) likewise
        scfg = next(t for t in A.CONFIG["general_tools"] if t.get("name") == "save_info")
        h2, _ = A._make_handler(NS(state_name="verify"), scfg)
        orig = A._http_call
        async def _stub_call(*a, **k):
            return "{}"
        A._http_call = _stub_call
        try:
            out2 = await h2({"record_recheck_done": "yes"}, ctx)
            assert "REFUSED record_recheck_done" in out2 and "record_recheck_done" not in st.vars, out2
            # the model reads it -> served -> both allowed
            pcfg = A._tool_cfg("patient-search")
            res = await A._http_tool(pcfg, {"first_name": "Maria", "last_name": "Lopez", "dob": "1920-01-01"}, ctx)
            assert "8303" in res and key in st.lookups_served
            assert A._unconsumed_lookup(st) is None
            # the race on the deployed build: patient-search ran INLINE before the
            # same output's save_info put the DOB in vars; the save's prefetch then
            # looked unread. The inline read is keyed from its own args too.
            st_r = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez"})  # no DOB yet
            dob_said = [NS(type="message", role="user", text_content="January first, nineteen twenty.")]
            ctx_r = NS(session=NS(userdata=st_r, say=lambda m, **k: None, history=NS(items=list(dob_said))))
            await A._http_tool(pcfg, {"first_name": "Maria", "last_name": "Lopez", "dob": "1920-01-01"}, ctx_r)
            st_r.vars["date_of_birth"] = "1920-01-01"
            st_r.lookups.setdefault("patient-search|maria|lopez|1920-01-01", asyncio.get_running_loop().create_future())
            assert A._unconsumed_lookup(st_r) is None, "an inline read for the same identity counts as served"
            # the model's own arguments may spell the DOB differently: one key
            assert A._identity_key({"first_name": "Maria ", "last_name": "Lopez", "date_of_birth": "01/01/1920"}) == "maria|lopez|1920-01-01"
            assert A._identity_key({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "January 1, 1920"}) == "maria|lopez|1920-01-01"
            assert A._identity_key({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"}) == "maria|lopez|1920-01-01"
            st_r2 = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez"})
            ctx_r2 = NS(session=NS(userdata=st_r2, say=lambda m, **k: None, history=NS(items=list(dob_said))))
            await A._http_tool(pcfg, {"first_name": "Maria", "last_name": "Lopez", "dob": "01/01/1920"}, ctx_r2)
            st_r2.vars["date_of_birth"] = "1920-01-01"
            st_r2.lookups.setdefault("patient-search|maria|lopez|1920-01-01", asyncio.get_running_loop().create_future())
            assert A._unconsumed_lookup(st_r2) is None, "a differently spelled DOB in the call args still counts"
            # a prefetched chart whose fields landed in CALL STATE counts as read; not-found does not
            st_v = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})
            st_v.lookups["patient-search|maria|lopez|1920-01-01"] = asyncio.get_running_loop().create_future()
            A._note_visible_lookup("patient-search", {"patientSearchResult": "success", "phoneNumberLast4": "8303"}, st_v)
            assert A._unconsumed_lookup(st_v) is None, "visible in CALL STATE = read"
            st_n = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})
            st_n.lookups["patient-search|maria|lopez|1920-01-01"] = asyncio.get_running_loop().create_future()
            A._note_visible_lookup("patient-search", {"patientSearchResult": "patientNotFound"}, st_n)
            assert A._unconsumed_lookup(st_n) == "patient-search|maria|lopez|1920-01-01", "not-found stays unread"
            A._note_visible_lookup("get-slots", {"totalSlots": 3}, st_n)
            assert A._unconsumed_lookup(st_n) is not None
            # a lookup with a DOB the caller never said does not run (F2 for reads)
            st_b = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez"})
            ctx_b = NS(session=NS(userdata=st_b, say=lambda m, **k: None, history=NS(items=[
                NS(type="message", role="user", text_content="I have seen Dr. Doe before.")])))
            rb = await A._http_tool(pcfg, {"first_name": "Maria", "last_name": "Lopez", "dob": "2026-09-21"}, ctx_b)
            assert rb.startswith("REFUSED patient-search") and "did not run" in rb and not st_b.lookups_served, rb
            ctx_b.session.history.items.append(NS(type="message", role="user", text_content="January first, nineteen twenty."))
            rb2 = await A._http_tool(pcfg, {"first_name": "Maria", "last_name": "Lopez", "dob": "1920-01-01"}, ctx_b)
            assert not rb2.startswith("REFUSED") and "patient-search|maria|lopez|1920-01-01" in st_b.lookups_served, rb2
            out3 = await h2({"record_recheck_done": "yes"}, ctx)
            assert out3 == "Saved." and st.vars["record_recheck_done"] == "yes"
            # a birth-year correction the model has not saved blocks transfer + recheck-done
            st.vars["date_of_birth"] = "1970-01-01"
            hist = [NS(type="message", role="user", text_content="Oh sorry, it's nineteen twenty, not seventy.")]
            ctxc = NS(session=NS(userdata=st, say=lambda m, **k: None, history=NS(items=hist)))
            outc = await handler({}, ctxc)
            assert outc.startswith("REFUSED") and "1920" in outc and not st.ending, outc
            outc2 = await h2({"record_recheck_done": "yes"}, ctxc)
            assert "REFUSED record_recheck_done" in outc2 and "1920" in outc2, outc2
            # corrected DOB + recheck-done in ONE call: the date is saved, the recheck is not
            st.vars.pop("record_recheck_done", None)
            outc3 = await h2({"date_of_birth": "1920-01-01", "record_recheck_done": "yes"}, ctxc)
            assert outc3.startswith("Saved the other fields. REFUSED record_recheck_done") and "just changed" in outc3, outc3
            assert st.vars["date_of_birth"] == "1920-01-01" and st.vars.get("record_recheck_done") != "yes"
            def _u(text): return NS(session=NS(userdata=st, history=NS(items=[NS(type="message", role="user", text_content=text)])))
            assert A._dob_correction_pending(_u("Yes, nineteen seventy, that's right."), "1970-01-01") == ""
            assert A._dob_correction_pending(_u("nineteen twenty five"), "1925-01-01") == "", "restating the year is no correction"
            assert "1920" in A._dob_correction_pending(_u("it's 1920 actually"), "1970-01-01")
            assert A._dob_correction_pending(_u("Sugar Land please"), "1970-01-01") == ""
            assert A._dob_correction_pending(_u("it's 1920"), "") == ""
        finally:
            A._http_call = orig
    asyncio.run(_lk())
    print("OK — Item 3: forcing disarmed behind open questions; watchdog re-asks; corrected lookup consumed")
    _item4_checks()


SLOTS10 = {  # the real RM_J3ofkeoY8vYG get-slots payload (2026-09-21)
    "totalSlots": 10, "results": "success", "searchMode": "range", "degraded": "false",
    "slotId1": "cc87708d", "date1": "Tuesday, December 1st at 9:30am",
    "slotId2": "3aff860c", "date2": "Tuesday, December 1st at 10:00am",
    "slotId3": "9ef1bc8e", "date3": "Tuesday, December 1st at 10:30am",
    "slotId4": "6b313a16", "date4": "Wednesday, December 2nd at 1:00pm",
    "slotId5": "9d1c5d8a", "date5": "Wednesday, December 2nd at 1:30pm",
    "slotId6": "7b9710fc", "date6": "Wednesday, December 2nd at 2:00pm",
    "slotId7": "1c45efd2", "date7": "Thursday, December 3rd at 9:30am",
    "slotId8": "61ed21a2", "date8": "Thursday, December 3rd at 10:00am",
    "slotId9": "c369334b", "date9": "Thursday, December 3rd at 10:30am",
    "slotId10": "c991f2f1", "date10": "Tuesday, December 15th at 9:30am",
}
OFFER10 = ("I have openings on Tuesday, December first; Wednesday, December second; and "
           "Thursday, December third. Which day works best for you?")


def _item4_checks():
    """F13: the slot readout is rendered in code — first three days, every
    time, one utterance — and a dead slot_id cannot be saved."""
    from livekit.agents.llm import ChatContext as _CC
    NS = types.SimpleNamespace
    for raw, want in [("9:30am", "nine thirty"), ("10:00am", "ten"), ("1:00pm", "one"),
                      ("12:00pm", "noon"), ("12:00am", "midnight"), ("12:15pm", "twelve fifteen"),
                      ("2:45pm", "two forty-five"), ("9:05am", "nine oh five"), ("10:00 AM", "ten"),
                      ("weird", "weird")]:
        assert A._spoken_time(raw) == want, (raw, A._spoken_time(raw))
    assert A._parse_slot_date("Tuesday, December 1st at 9:30am") == ("Tuesday", "December", 1, "9:30am")
    assert A._parse_slot_date("Tuesday, September 2, 2026 at 10:00 AM") == ("Tuesday", "September", 2, "10:00 AM")

    def rest_with(data, call_id="c1"):
        return [NS(type="message", role="user", text_content="Sugar Land"),
                NS(type="function_call", name="get-slots", call_id=call_id, arguments="{}"),
                NS(type="function_call_output", call_id=call_id, output=json.dumps(data), is_error=False)]
    st = A.CallState()
    assert A._slots_offer(rest_with(SLOTS10), st) == OFFER10
    assert set(st.offer_days) == {("Tuesday", "December", 1), ("Wednesday", "December", 2),
                                  ("Thursday", "December", 3), ("Tuesday", "December", 15)}
    assert A._slots_offer(rest_with(SLOTS10), st) is None, "spoken once per result"
    two = {k: v for k, v in SLOTS10.items() if not k.endswith(("7", "8", "9", "10"))}
    assert A._slots_offer(rest_with(two, "c2"), st) == (
        "I have openings on Tuesday, December first and Wednesday, December second. "
        "Which day works best for you?")
    one = {"results": "success", "totalSlots": 1, "slotId1": "x", "date1": "Thursday, September 3rd at 1:00pm"}
    assert A._slots_offer(rest_with(one, "c3"), st) == \
        "On Thursday, September third, I have an opening at one. Does that time work for you?"
    # not ours: empty (B4's), degraded, a save_info output, or a message after the result
    assert A._slots_offer(rest_with({"results": "success", "totalSlots": 0}, "c4"), st) is None
    assert A._slots_offer(rest_with({**SLOTS10, "degraded": "true"}, "c5"), st) is None
    assert A._slots_offer(rest_with(SLOTS10, "c6") + [NS(type="message", role="assistant", text_content="ok")], st) is None
    # the trailing batch may end on a save_info output and still carry the result
    mixed = rest_with(SLOTS10, "c7") + [NS(type="function_call", name="save_info", call_id="c8", arguments="{}"),
                                        NS(type="function_call_output", call_id="c8", output="Saved.", is_error=False)]
    assert A._slots_offer(mixed, st) == OFFER10
    # a prefetched get-slots stays out of CALL STATE until the model's own call is served
    async def _served():
        gcfg = A._tool_cfg("get-slots")
        st_p = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01",
                                 "patient_type": "F/U", "desired_appointment_location": "913", "user_number": "unknown"})
        fut = asyncio.get_running_loop().create_future(); fut.set_result(json.dumps(SLOTS10))
        st_p.slots_prefetch = (A._slots_key("913", "", "F/U"), fut, __import__("time").monotonic())
        assert "date1" not in st_p.vars
        hist = [NS(type="message", role="assistant", text_content="Which clinic works better for you, Katy or Sugarland?"),
                NS(type="message", role="user", text_content="Sugar Land.")]
        ctx_p = NS(session=NS(userdata=st_p, say=lambda m, **k: None, history=NS(items=hist)))
        res = await A._http_tool(gcfg, {"actorLocation": "913", "preferredDateTime": "", "type": "F/U"}, ctx_p)
        assert "3aff860c" in res and st_p.vars.get("date1") is None, "I3b: slot pairs never land in CALL STATE, served or not"
    asyncio.run(_served())
    # the identical list is never read twice in a row (a refine search that
    # returns what the caller just heard hands the turn back to the model)
    assert A._slots_offer(rest_with(SLOTS10, "c9"), st) is None and "c9" in st.offered_calls
    assert A._slots_offer(rest_with(two, "c10"), st) is not None, "a different list is read"
    assert A._slots_offer(rest_with(SLOTS10, "c11"), st) == OFFER10, "only consecutive repeats are skipped"
    # code-spoken ack/filler lines sorted after the result (their created_at is
    # the commit time) must not hide it — the deployed build read its own
    # subset on 2026-09-22 with "Still loading." in that position
    st_f = A.CallState()
    fillers = [NS(type="message", role="assistant", text_content=A.ACK["get-slots"]),
               NS(type="message", role="assistant", text_content=A.FILLER_LADDER[0][1])]
    assert A._slots_offer(rest_with(SLOTS10, "c12") + fillers, st_f) == OFFER10, "fillers after the result do not hide it"
    assert A._slots_offer(rest_with(SLOTS10, "c13") + [NS(type="message", role="assistant", text_content="I have Tuesday.")], A.CallState()) is None
    # the framework's placeholder output while the tool still runs is not the result —
    # and must not hide the real one behind it
    pending = [NS(type="function_call", name="get-slots", call_id="c16", arguments="{}"),
               NS(type="function_call_output", call_id="c16", output="The tool call is still in progress.", is_error=False)]
    assert A._slots_offer(rest_with(SLOTS10, "c15b") + pending, A.CallState()) == OFFER10
    assert A._slots_offer([NS(type="message", role="user", text_content="two months")] + pending, A.CallState()) is None
    empty = [NS(type="message", role="user", text_content="Sugar Land"),
             NS(type="function_call", name="get-slots", call_id="c14", arguments='{"actorLocation":"913"}'),
             NS(type="function_call_output", call_id="c14", output='{"results":"success","degraded":false,"totalSlots":0}', is_error=False)]
    assert A._empty_slots_offer(empty + fillers[1:], A.CallState()) is not None, "B4 sees through a trailing filler too"
    # the caller answering the fillers ("Okay.") while a slow search runs must not hide it either
    okays = [NS(type="message", role="user", text_content="Okay."), NS(type="message", role="user", text_content="Okay.")]
    assert A._slots_offer(rest_with(SLOTS10, "c15") + okays + fillers, A.CallState()) == OFFER10, "caller words during the wait do not hide it"
    assert A._empty_slots_offer(empty + okays, A.CallState()) is not None
    # llm_node returns the offer string — the model never gets that turn
    _ag = A.StateAgent("booking"); _st = A.CallState()
    _orig_default, _orig_session = A.Agent.default, getattr(A.BaseStateAgent, "session", None)
    class _Boom:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            raise AssertionError("model must not be called for a non-empty slot result")
    A.Agent.default = _Boom
    A.BaseStateAgent.session = property(lambda self: NS(userdata=_st))
    try:
        from livekit.agents.llm import FunctionCall, FunctionCallOutput
        ctx = _CC.empty()
        ctx.add_message(role="user", content="Sugar Land, two months")
        ctx.items.append(FunctionCall(call_id="c9", name="get-slots", arguments="{}"))
        ctx.items.append(FunctionCallOutput(call_id="c9", name="get-slots",
                                            output=json.dumps(SLOTS10), is_error=False))
        out = asyncio.run(_ag.llm_node(ctx, [], None))
        assert out == OFFER10, out
    finally:
        A.Agent.default = _orig_default
        if _orig_session is not None:
            A.BaseStateAgent.session = _orig_session
    # slot freshness: _compress_slots replaces the map per result; dead id refused
    st2 = A.CallState()
    # these fixture dates are recordings (now past / past the horizon): O30's filter is tested in _o30_checks
    A._compress_slots(json.dumps({"results": "success", "slotId1": "old-1", "date1": "Thursday, September 3rd at 1:00pm"}), st2, None)
    assert st2.slot_times in ({"old-1": "Thursday, September 3rd at 1:00pm"}, {}), st2.slot_times
    st2.slot_times = {"old-1": "Thursday, September 3rd at 1:00pm"}
    A._compress_slots(json.dumps(SLOTS10), st2, None)
    assert "old-1" not in st2.slot_times and st2.slot_times["3aff860c"] == "Tuesday, December 1st at 10:00am"
    scfg = next(t for t in A.CONFIG["general_tools"] if t.get("name") == "save_info")
    orig = A._http_call
    async def _stub_call(*a, **k):
        return "{}"
    A._http_call = _stub_call
    try:
        async def _drive():
            h, _ = A._make_handler(NS(state_name="booking"), scfg)
            ctx = _conv_ctx([("user", "ten on tuesday")], st2)
            out = await h({"slot_id": "old-1", "desired_appointment_date": "2026-09-03"}, ctx)
            assert "REFUSED slot_id" in out and "slot_id" not in st2.vars and st2.vars["desired_appointment_date"] == "2026-09-03", out
            out = await h({"slot_id": "3aff860c"}, ctx)
            assert out == "Saved." and st2.vars["slot_id"] == "3aff860c"
            st3 = A.CallState()  # no result yet -> nothing to judge against, save passes
            await h({"slot_id": "whatever"}, _conv_ctx([("user", "x")], st3))
            assert st3.vars["slot_id"] == "whatever"
        asyncio.run(_drive())
    finally:
        A._http_call = orig
    print("OK — Item 4/F13: deterministic slot offer (3 days, every time) + slot freshness")
    _item5_checks()


def _item5_checks():
    """F1/F8: bookOutcome taxonomy drives S1 — one alternate-slot write after
    slot_unavailable, never after anything else, never a third."""
    NS = types.SimpleNamespace
    assert A._book_outcome('{"status":"success"}') == "success"
    assert A._book_outcome('{"booking_success":"false","bookOutcome":"slot_unavailable","bookReason":"400 Slot is not available"}') == "slot_unavailable"
    assert A._book_outcome('{"booking_success":"false"}') == "unknown", "legacy body -> unknown -> no retry"
    assert A._book_outcome("OUTCOME UNKNOWN: the booking request did not return") == "unknown"
    cfg = A._tool_cfg("book-appointment")
    orig = A._http_call
    async def _drive():
        answers = {"first": '{"booking_success":"false","bookOutcome":"slot_unavailable","bookReason":"400 Slot is not available"}',
                   "second": '{"status":"success"}'}
        sent = []
        async def _stub(cfg, raw_args, context, prefetch=False):
            sent.append(raw_args.get("slot_id"))
            return answers["first"] if len(sent) == 1 else answers["second"]
        A._http_call = _stub
        st = A.CallState(vars={"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01",
                               "slot_id": "s1", "chart_confirmed": "yes", "gender": "female"})
        ctx = NS(session=NS(userdata=st, say=lambda *a, **k: None, history=NS(items=[])))
        r1 = await A._http_tool(cfg, {"slot_id": "s1"}, ctx)
        assert "slot_unavailable" in r1 and st.book_attempts == 1
        r_same = await A._http_tool(cfg, {"slot_id": "s1"}, ctx)
        assert "already_attempted" in r_same and "same slot" in r_same and sent == ["s1"]
        st.vars["slot_id"] = "s2"
        r2 = await A._http_tool(cfg, {"slot_id": "s2"}, ctx)
        assert '"status": "success"' in r2 or '"status":"success"' in r2, r2
        assert sent == ["s1", "s2"] and st.book_attempts == 2
        r3 = await A._http_tool(cfg, {"slot_id": "s3"}, ctx)
        assert "already_attempted" in r3 and "already succeeded" in r3 and sent == ["s1", "s2"]
        # after two failures nothing more goes out
        sent.clear(); answers["second"] = answers["first"]
        st2 = A.CallState(vars=dict(st.vars, slot_id="a")); ctx2 = NS(session=NS(userdata=st2, say=lambda *a, **k: None, history=NS(items=[])))
        await A._http_tool(cfg, {"slot_id": "a"}, ctx2); st2.vars["slot_id"] = "b"
        await A._http_tool(cfg, {"slot_id": "b"}, ctx2); st2.vars["slot_id"] = "c"
        r4 = await A._http_tool(cfg, {"slot_id": "c"}, ctx2)
        assert "two booking attempts" in r4 and sent == ["a", "b"], (r4, sent)
        # rejected / transient / unknown: never a second write
        for body in ('{"booking_success":"false","bookOutcome":"rejected","bookReason":"400 x"}',
                     '{"booking_success":"false","bookOutcome":"transient","bookReason":"503"}',
                     '{"booking_success":"false"}', "OUTCOME UNKNOWN: the booking request did not return"):
            sent.clear(); answers["first"] = body
            st3 = A.CallState(vars=dict(st.vars, slot_id="a")); ctx3 = NS(session=NS(userdata=st3, say=lambda *a, **k: None, history=NS(items=[])))
            await A._http_tool(cfg, {"slot_id": "a"}, ctx3); st3.vars["slot_id"] = "b"
            r5 = await A._http_tool(cfg, {"slot_id": "b"}, ctx3)
            assert "already_attempted" in r5 and sent == ["a"], (body, r5)
    try:
        asyncio.run(_drive())
    finally:
        A._http_call = orig
    print("OK — Item 5/F1/F8: booking taxonomy — one alternate slot after slot_unavailable, never otherwise")
    _item6_checks()


def _item6_checks():
    """F4 (scope: conversational fallback). A transfer request takes a message:
    honest line once, office number spoken, no SIP, no ending; end_call refused
    once until number + message are saved and the number was read back."""
    NS = types.SimpleNamespace
    tcfg = next(t for s in A.CONFIG["states"] for t in (s.get("tools") or []) if t.get("type") == "transfer_call")
    assert "execution_message_description" not in tcfg, "no connecting line: call forwarding is removed"
    scfg = next(t for t in A.CONFIG["general_tools"] if t.get("name") == "save_info")
    assert any(v["name"] == "message_for_office" for v in scfg["variables"]), "save_info must accept the message"
    orig_call = A._http_call
    async def _stub_call(*a, **k):
        return "{}"
    A._http_call = _stub_call
    try:
        async def _drive():
            st = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"]))
            said, hist = [], []
            ctx = NS(session=NS(userdata=st, say=lambda m, **k: (said.append(m), hist.append(
                NS(type="message", role="assistant", text_content=m))), history=NS(items=hist)))
            h, _ = A._make_handler(NS(state_name="general"), tcfg)
            out = await h({}, ctx)
            assert out == A._FALLBACK_INSTRUCTION and st.transfer_fallback and not st.ending
            assert said == ["Happy to take a message for the office. "
                            "What's the best number to call you back on?"], said
            assert "transfer" not in said[0].lower()
            assert A.OFFICE_PHONE == "0000000000" and "zero zero zero, zero zero zero" in A._FALLBACK_INSTRUCTION
            assert "# Transfers" in A.CONFIG["general_prompt"] and "cannot connect" in A.CONFIG["general_prompt"]
            out2 = await h({}, ctx)
            assert "already knows" in out2 and len(said) == 1, "second call: no repeat, no SIP"
            # O30: the office number only for an urgent caller; never started over a talking caller
            st_u = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); said_u = []
            ctx_u = NS(session=NS(userdata=st_u, say=lambda m, **k: said_u.append(m), user_state="listening",
                                  history=NS(items=[NS(type="message", role="user", text_content="It's urgent.")])))
            assert (await h({}, ctx_u)) == A._FALLBACK_INSTRUCTION
            assert "directly at zero zero zero, zero zero zero, zero zero zero zero." in said_u[0], said_u
            st_s = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); said_s = []
            ctx_s = NS(session=NS(userdata=st_s, say=lambda m, **k: said_s.append(m), user_state="speaking",
                                  history=NS(items=[])))
            out_s = await h({}, ctx_s)
            assert said_s == [] and out_s.startswith("Say exactly this") and out_s.endswith(A._FALLBACK_INSTRUCTION)
            # end_call: refused once while the message is incomplete
            ecfg = next(t for t in A.CONFIG["general_tools"] if t.get("type") == "end_call")
            e, _ = A._make_handler(NS(state_name="general"), ecfg)
            r = await e({}, ctx)
            assert r.startswith("REFUSED end_call") and "callback number" in r and "message" in r and not st.ending, r
            # number saved but never read back -> still incomplete (one refusal already used -> allowed)
            st2 = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st2.transfer_fallback = True
            hist2 = []
            ctx2 = NS(session=NS(userdata=st2, say=lambda m, **k: hist2.append(NS(type="message", role="assistant", text_content=m)),
                                 history=NS(items=hist2)))
            st2.vars.update({"phoneNumber": "2815558303", "message_for_office": "reschedule my stress test"})
            r2 = await e({}, ctx2)
            assert "read back" in r2 and st2.end_call_refusals == 1 and not st2.ending, r2
            hist2.append(NS(type="message", role="assistant",
                            text_content="I have two eight one, five five five, eight three zero three, and your message about the stress test. Correct?"))
            st2.hangup_task = None
            r3 = await e({}, ctx2)
            assert r3 == "Call ended." and st2.ending
            if st2.hangup_task: st2.hangup_task.cancel()
            # the number is read back by code the moment it is saved in fallback
            sh, _ = A.make_handler_for_test(scfg) if hasattr(A, "make_handler_for_test") else A._make_handler(NS(state_name="general"), scfg)
            st_rb = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st_rb.transfer_fallback = True
            said_rb = []
            caller_said = [NS(type="message", role="user", text_content="It's two eight one, five five five, eight three zero three.")]
            ctx_rb = NS(session=NS(userdata=st_rb, say=lambda m, **k: said_rb.append(m), history=NS(items=caller_said)))
            out_rb = await sh({"phoneNumber": "2815558303"}, ctx_rb)
            assert said_rb == ["I have two eight one, five five five, eight three zero three. Is that right?"], said_rb
            assert "read back" in out_rb and "message" in out_rb, out_rb
            await sh({"phoneNumber": "2815558303"}, ctx_rb)   # re-saved unchanged: no second readback
            assert len(said_rb) == 1, said_rb
            st_nf = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"]))  # not in fallback: plain save
            said_nf = []
            ctx_nf = NS(session=NS(userdata=st_nf, say=lambda m, **k: said_nf.append(m), history=NS(items=caller_said)))
            assert (await sh({"phoneNumber": "2815558303"}, ctx_nf)) == "Saved." and said_nf == []
            # phoneNumber provenance: caller's words (digits or words), caller ID, or a tool result — never the model
            st_pv = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st_pv.transfer_fallback = True
            said_pv = []
            ctx_pv = NS(session=NS(userdata=st_pv, say=lambda m, **k: said_pv.append(m), history=NS(items=[])))
            r_pv = await sh({"phoneNumber": "2815550199", "message_for_office": "call me"}, ctx_pv)
            assert r_pv.startswith("Saved the other fields. REFUSED phoneNumber") and "best number" in r_pv, r_pv
            assert "phoneNumber" not in st_pv.vars and st_pv.vars["message_for_office"] == "call me" and said_pv == []
            st_pv.vars["user_number"] = "5555550100"
            assert "read back" in await sh({"phoneNumber": "5555550100"}, ctx_pv) and st_pv.vars["phoneNumber"] == "5555550100"
            assert said_pv == ["I have five five five, five five five, zero one zero zero. Is that right?"], said_pv
            hist_num = [NS(type="message", role="user", text_content="My number is 713-555-0142.")]
            ctx_num = NS(session=NS(userdata=A.CallState(vars={}), say=lambda m, **k: None, history=NS(items=hist_num)))
            assert (await sh({"phoneNumber": "7135550142"}, ctx_num)) == "Saved."
            hist_out = [NS(type="function_call_output", call_id="x", output='{"phoneNumber":"+1(281)-555-8303"}', is_error=False)]
            ctx_out = NS(session=NS(userdata=A.CallState(vars={}), say=lambda m, **k: None, history=NS(items=hist_out)))
            assert (await sh({"phoneNumber": "2815558303"}, ctx_out)) == "Saved."
            assert A._spoken_phone("+12815550142") == "two eight one, five five five, zero one four two"
            # complete on the first try -> no refusal at all
            st3 = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st3.transfer_fallback = True
            st3.vars.update({"phoneNumber": "2815558303", "message_for_office": "call me back"})
            hist3 = [NS(type="message", role="assistant", text_content="Two eight one five five five eight three zero three. Right?")]
            ctx3 = NS(session=NS(userdata=st3, say=lambda m, **k: None, history=NS(items=hist3)))
            assert (await e({}, ctx3)) == "Call ended." and st3.end_call_refusals == 0
            if st3.hangup_task: st3.hangup_task.cancel()
            # a promised relay with nothing saved: end_call refused once, outside the fallback too
            st_p = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"]))
            hist_p = [NS(type="message", role="assistant", text_content="I’ve passed this to our care team. Goodbye.")]
            ctx_p = NS(session=NS(userdata=st_p, say=lambda m, **k: None, history=NS(items=hist_p)))
            rp = await e({}, ctx_p)
            assert rp.startswith("REFUSED end_call") and "pass this along" in rp and not st_p.ending, rp
            assert (await e({}, ctx_p)) == "Call ended."
            if st_p.hangup_task: st_p.hangup_task.cancel()
            st_p2 = A.CallState(vars={**A.CONFIG["default_dynamic_variables"], "message_for_office": "call me"})
            ctx_p2 = NS(session=NS(userdata=st_p2, say=lambda m, **k: None, history=NS(items=hist_p)))
            rp2 = await e({}, ctx_p2)
            assert rp2.startswith("REFUSED end_call") and "callback number" in rp2, "a message alone, with no caller ID, is not a relay"
            st_p2.from_number = "+12815558303"; st_p2.end_call_refusals = 0
            assert (await e({}, ctx_p2)) == "Call ended.", "on the phone the caller ID stands in for the number"
            if st_p2.hangup_task: st_p2.hangup_task.cancel()
            st_p3 = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"]))
            ctx_p3 = NS(session=NS(userdata=st_p3, say=lambda m, **k: None, history=NS(items=[NS(type="message", role="assistant", text_content="Thanks for calling. Goodbye.")])))
            assert (await e({}, ctx_p3)) == "Call ended.", "a plain goodbye is not a promise"
            if st_p3.hangup_task: st_p3.hangup_task.cancel()
            # a caller who refuses the number: second end_call always goes through
            st4 = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st4.transfer_fallback = True
            ctx4 = NS(session=NS(userdata=st4, say=lambda m, **k: None, history=NS(items=[])))
            assert (await e({}, ctx4)).startswith("REFUSED") and (await e({}, ctx4)) == "Call ended."
            if st4.hangup_task: st4.hangup_task.cancel()
            # a question the model asked in THIS turn blocks the transfer (turn_text, not history)
            st_q = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st_q.turn_text = "Is anything incorrect?"
            said_q = []
            ctx_q = NS(session=NS(userdata=st_q, say=lambda m, **k: said_q.append(m), history=NS(items=[])))
            rq = await h({}, ctx_q)
            assert rq.startswith("REFUSED") and "same turn" in rq and not st_q.transfer_fallback and said_q == [], rq
            st_q.turn_text = "One moment."
            assert (await h({}, ctx_q)) == A._FALLBACK_INSTRUCTION and st_q.transfer_fallback and len(said_q) == 1
            # the model's streamed text lands in turn_text (reset per llm_node turn)
            async def _chunks():
                for c in ("Is that ", "right?"):
                    yield NS(delta=NS(content=c, tool_calls=None))
            st_t = A.CallState()
            ag = NS(state_name="general", tools=[], session=NS(userdata=st_t))
            async for _ in A._repair_tool_calls(_chunks(), [], ag):
                pass
            assert st_t.turn_text == "Is that right?" and A._solicits(st_t.turn_text), st_t.turn_text
            # a second pass in the SAME caller turn keeps the question; a new caller turn resets it
            u = lambda n: [NS(type="message", role="user", text_content=f"t{i}", id=f"u{i}") for i in range(n)]
            st_t.turn_user_key = "u4"
            A._sync_turn_text(st_t, u(5)); assert st_t.turn_text == "Is that right?"
            A._sync_turn_text(st_t, u(5)[2:]); assert st_t.turn_text == "Is that right?", "a trimmed context is the same turn"
            A._sync_turn_text(st_t, []); assert st_t.turn_text == "Is that right?", "no user message: keep the turn"
            A._sync_turn_text(st_t, u(6)); assert st_t.turn_text == "" and st_t.turn_user_key == "u5"
            assert "TRANSFER FAILURE" not in A.CONFIG["general_prompt"] and "front desk will follow up" not in A.CONFIG["general_prompt"]
            # a message saved before the caller has spoken again is refused
            st_m = A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"])); st_m.transfer_fallback = True
            hist_m = [NS(type="message", role="user", text_content="I need a person."),
                      NS(type="message", role="user", text_content="Please transfer me.")]
            st_m.fallback_user_msgs = 2
            ctx_m = NS(session=NS(userdata=st_m, say=lambda m, **k: None, history=NS(items=hist_m)))
            rm = await sh({"message_for_office": "Caller requests to speak with the front desk."}, ctx_m)
            assert rm.startswith("Saved nothing. REFUSED message_for_office") and "message_for_office" not in st_m.vars, rm
            hist_m.append(NS(type="message", role="user", text_content="Tell them to reschedule my stress test."))
            assert (await sh({"message_for_office": "reschedule my stress test"}, ctx_m)) == "Saved."
            vp = next(s for s in A.CONFIG["states"] if s["name"] == "verify")["state_prompt"]
            assert "pass this to the front desk to find it" in vp and "bring in the front desk" not in vp
            assert "never ask the caller to hold" in A.CONFIG["general_prompt"]
            await asyncio.sleep(0)
        asyncio.run(_drive())
    finally:
        A._http_call = orig_call
    print("OK — Item 6/F4: transfer fallback — message + callback, no SIP, no false ending")
    _item8_checks()


def _item8_checks():
    """F11: the clinic vocabulary reaches Google STT as boosted keywords."""
    seen = {}
    orig = A.google.STT
    A.google.STT = lambda **k: seen.update(k) or "stt"
    try:
        assert A._stt() == "stt"
    finally:
        A.google.STT = orig
    assert seen == {
        "model": os.getenv("GOOGLE_STT_MODEL", "latest_short"),
        "location": os.getenv("GOOGLE_STT_LOCATION", "global"),
        "languages": "en-US",
        "detect_language": False,
        "keywords": [(t, 10.0) for t in A.STT_KEYTERMS],
        "min_confidence_threshold": float(os.getenv("GOOGLE_STT_MIN_CONFIDENCE", "0.35")),
    }, seen
    assert "Katy" in A.STT_KEYTERMS and "Sugar Land" in A.STT_KEYTERMS
    print("OK — Item 8/F11: STT keyterms configured (Sugar Land, Katy, Dr. Doe, ...)")
    _a_checks()


def _a_checks():
    """A (F-006): per-turn metrics land in CallMetrics / VOICE UX / the cost row."""
    m = A.CallMetrics()
    m.tool_done("get-slots", 0.0, 2.0, timings={"walkMs": 1})
    assert m.tools[-1]["timings"] == {"walkMs": 1} and m.tools[-1]["wall_s"] == 2.0, m.tools
    m.turns.extend([{"e2e": 1.0}, {"e2e": 3.0}, {"e2e": 2.0}])
    s = m.summary()
    assert s["e2e"]["n"] == 3 and s["e2e"]["p50"] == 2.0 and s["turns"] == m.turns, s["e2e"]
    st = A.CallState()
    out = A._compress_slots(json.dumps({"results": "success", "slots": [], "timings": {"walkMs": 5}}), st)
    assert st.slot_timings == {"walkMs": 5} and "timings" not in out, (st.slot_timings, out)
    from livekit.agents.llm import ChatMessage
    st2 = A.CallState()
    A._record_turn(st2, ChatMessage(role="assistant", content=["x"],
                                    metrics={"e2e_latency": 1.234, "llm_node_ttft": 0.8}))
    assert st2.metrics.turns == [{"e2e": 1.234, "ttft": 0.8}], st2.metrics.turns
    A._record_turn(st2, ChatMessage(role="assistant", content=["ack"], metrics={"tts_node_ttfb": 0.1}))
    assert len(st2.metrics.turns) == 1, st2.metrics.turns
    print("OK — A/F-006: per-turn metrics (tool timings, e2e p50/p95, turn records)")
    _b_checks()


def _b_checks():
    """The EHR seam: _http_send hands the rendered params to ehr.call, and a failure
    there is worded above it as a backend failure (the HTTP pool went with the old backend)."""
    cfg = {"name": "patient-search", "timeout_ms": 200, "query_params": {"dob": "{{date_of_birth}}"}}
    st = A.CallState(); st.vars.update({"first_name": "a", "last_name": "b", "date_of_birth": "1970-01-01"})
    ctx = types.SimpleNamespace(session=types.SimpleNamespace(userdata=st, say=lambda *a, **k: None))
    seen, orig = [], A.ehr.call

    async def boom(tool, params, raw):
        seen.append((tool, dict(params)))
        raise RuntimeError("store down")

    async def slow(tool, params, raw):
        await asyncio.sleep(1)

    try:
        A.ehr.call = boom
        r = asyncio.run(A._http_call(cfg, {}, ctx))
        assert r.startswith("ERROR: backend call failed") and seen == [("patient-search", {"dob": "1970-01-01"})], (r, seen)
        A.ehr.call = slow
        r = asyncio.run(A._http_call(cfg, {}, ctx))
        assert r.startswith("ERROR: backend call failed (TimeoutError)"), r
    finally:
        A.ehr.call = orig
    print("OK — EHR seam: params reach ehr.call; failure and timeout worded above it")
    _cdh_checks()


def _cdh_checks():
    """C (F-008) LLM timeouts, D (F-002) tool timeouts, H (F-010) endpointing knob."""
    co = A._conn_options().llm_conn_options
    assert co.timeout == 6.0 and co.max_retry == 1 and co.retry_interval == 0.5, co
    assert A._tool_cfg("patient-search")["timeout_ms"] == 20000
    assert A._tool_cfg("get-slots")["timeout_ms"] == 20000
    assert A._tool_cfg("appointment-search")["timeout_ms"] == 40000  # O30: outlasts the facade's 38 s
    assert A._tool_cfg("book-appointment")["timeout_ms"] == 25000
    assert A._tool_cfg("cancel-appointment")["timeout_ms"] == 25000
    th = A._turn_handling(detector="stub")  # EnglishModel() needs a job context
    assert th["endpointing"] == {"min_delay": 0.2, "max_delay": 1.2} and th["interruption"]["min_words"] == 2, th  # P1.1/P1.2
    print("OK — C/D/H: LLM 6 s x2, tool timeouts 20/40/25 s, endpointing 0.2 / 1.2 s")
    # A (F-006), the cost row: latency arrays + tools ride along (no POST: COSTLOG_ENABLED=0)
    from test_clinic_agent import post_call
    st = A.CallState(); st.metrics.turns.append({"e2e": 1.5, "ttft": 0.7}); st.metrics.eou.append(0.6)
    st.metrics.tool_done("get-slots", 0.0, 2.0, timings={"walkMs": 1})
    logged = []
    orig = post_call.logger.info
    post_call.logger.info = lambda fmt, *a: logged.append(fmt % a if a else fmt)
    os.environ["COSTLOG_ENABLED"] = "0"
    try:
        asyncio.run(post_call.emit_cost(st, types.SimpleNamespace(), 30.0, "gpt-5.6-luna"))
    finally:
        post_call.logger.info = orig
        os.environ.pop("COSTLOG_ENABLED", None)
    row = json.loads(next(l for l in logged if l.startswith("CALL COST: "))[len("CALL COST: "):])
    assert row["latency"] == {"e2e": [1.5], "ttft": [0.7], "ttfb": [], "eou": [0.6], "ttfa": [], "stt": []}, row["latency"]  # I16: per-turn STT delay
    assert row["tools"][0]["timings"] == {"walkMs": 1}, row["tools"]
    print("OK — A/F-006 cost row: latency arrays + tool timings present")
    _g_checks()


def _g_checks():
    """G (F-007): hold ambience plays for the length of a backend call, never without a player."""
    assert A._hold_start(A.CallState()) is None
    assert [at for at, _ in A.FILLER_LADDER] == [10.0], A.FILLER_LADDER
    assert all(A._is_code_spoken(t) for _, t in A.FILLER_LADDER)
    events = []
    handle = types.SimpleNamespace(stop=lambda: events.append("stop"))
    st = A.CallState(); st.vars.update({"first_name": "a", "last_name": "b", "date_of_birth": "1970-01-01"})
    played = []
    st.bg = types.SimpleNamespace(play=lambda *a, **k: (events.append("play"), played.append((a, k)), handle)[2])
    ctx = types.SimpleNamespace(session=types.SimpleNamespace(
        userdata=st, say=lambda *a, **k: None, history=types.SimpleNamespace(items=[])))
    cfg = {"name": "patient-search", "url": "http://127.0.0.1:1/x", "timeout_ms": 200}
    orig = A._http_call
    async def _stub(cfg, body, context, prefetch=False):
        return "{}"
    A._http_call = _stub
    try:
        asyncio.run(A._http_tool(cfg, {}, ctx))
    finally:
        A._http_call = orig
    assert events == ["play", "stop"], events
    clips = {c.source for c in played[0][0][0]}
    assert clips == {A.BuiltinAudioClip.KEYBOARD_TYPING, A.BuiltinAudioClip.KEYBOARD_TYPING2} \
        and played[0][1] == {"loop": True}, played
    print("OK — G/F-007: keyboard typing around backend calls; one 10 s rung after the ack")
    _e_checks()


def _e_checks():
    """E (F-003): identity routes to the specialist, verify carries the search, fixed entry lines."""
    from livekit.agents.llm import ChatContext
    fake_agent = types.SimpleNamespace(trimmed_ctx=lambda: ChatContext.empty(), state_name="triage")
    # E1 route_identity
    st = A.CallState()
    _, ctx = _stub(st, [], [])
    ctx.session.history = types.SimpleNamespace(items=[types.SimpleNamespace(type="message", role="user", text_content="Hi, I want to book.")])
    r = A._route_identity(fake_agent, ctx)
    assert isinstance(r, A.NameCollectorAgent) and r.return_to == "identity" and st.vars["on_behalf_of"] == "false", r
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez"})
    _, ctx = _stub(st, [], [])
    ctx.session.history = types.SimpleNamespace(items=[types.SimpleNamespace(type="message", role="user", text_content="Booking for my wife, Maria Lopez.")])
    r = A._route_identity(fake_agent, ctx)
    assert isinstance(r, A.NameCollectorAgent) and st.vars["on_behalf_of"] == "true", "a told name still gets the spelled read-back"
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "name_status": "confirmed"})
    _, ctx = _stub(st, [], [])
    ctx.session.history = types.SimpleNamespace(items=[])
    assert isinstance(A._route_identity(fake_agent, ctx), A.StateAgent)
    # E2/E4 entry lines
    def ctx_for(st, user_lines=(), agent_lines=()):
        items = [types.SimpleNamespace(type="message", role="user", text_content=u) for u in user_lines]
        items += [types.SimpleNamespace(type="message", role="assistant", text_content=a) for a in agent_lines]
        return types.SimpleNamespace(session=types.SimpleNamespace(userdata=st, history=types.SimpleNamespace(items=items)))
    st = A.CallState(); st.metrics.tool_done("patient-search", 0, 1)
    assert A._entry_line("booking", st, ctx_for(st, ["I want to book."])) == A.CLINIC_Q
    assert A._entry_line("booking", st, ctx_for(st, ["Katy please."])) is None, "clinic already named"
    st.turn_text = "Sugar Land or Katy?"
    assert A._entry_line("booking", st, ctx_for(st, ["I want to book."])) is None, "the model just asked"
    st = A.CallState(); st.vars["desired_appointment_location"] = "913"; st.metrics.tool_done("patient-search", 0, 1)
    assert A._entry_line("booking", st, ctx_for(st)) is None
    st = A.CallState()
    assert A._entry_line("booking", st, ctx_for(st, ["book"])) is None, "no chart check yet"
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "patient_type": "F/U"})
    assert A._entry_line("identity", st, ctx_for(st, ["I need to cancel my appointment."])) == A.DOB_Q, "name captured (specialist ran), status may be missing"
    assert A._entry_line("identity", st, ctx_for(st, ["born in nineteen eighty"])) is None, "DOB already spoken"
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "name_status": "confirmed"})
    assert A._entry_line("identity", st, ctx_for(st, ["I want to book an appointment."])) is None, "clarifier pending"
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "name_status": "refused", "patient_type": "F/U"})
    assert A._entry_line("identity", st, ctx_for(st, ["cancel my appointment"])) is None
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "name_status": "best_effort", "date_of_birth": "1970-01-01", "patient_type": "F/U"})
    assert A._entry_line("identity", st, ctx_for(st, ["cancel it"])) is None, "DOB known"
    # _deterministic_entry speaks once, never on an ending call
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "name_status": "confirmed", "patient_type": "F/U"})
    said = []
    session, _ = _stub(st, said, [], agent_lines=())
    session.history = types.SimpleNamespace(items=[types.SimpleNamespace(type="message", role="user", text_content="cancel my appointment")])
    fake = types.SimpleNamespace(session=session, state_name="identity")
    assert A.StateAgent._deterministic_entry(fake) is True and said == [A.DOB_Q]
    assert A.StateAgent._deterministic_entry(fake) is False and said == [A.DOB_Q], "no repeat"
    st.ending = True
    assert A.StateAgent._deterministic_entry(fake) is False
    # E3 inject_pair + _enter_verify
    ctx = ChatContext.empty(); ctx.add_message(role="user", content="Yes.")
    assert A._inject_pair(ctx, "patient-search", {"first_name": "a"}, '{"patientSearchResult": "success"}')
    items = list(ctx.items)
    assert items[-2].type == "function_call" and items[-1].type == "function_call_output" and items[-2].call_id == items[-1].call_id
    assert len(A._repair_pairs(items)) == len(items)
    assert not A._inject_pair(ctx, "patient-search", {}, "ERROR: backend call failed"), "text results are not injected"
    ctx2 = ChatContext.empty(); ctx2.add_message(role="assistant", content="One moment.")
    assert not A._inject_pair(ctx2, "patient-search", {}, '{"a": 1}'), "must follow a user message"
    # I12c: a code-spoken ack that landed after the caller's turn is looked past
    ctx4 = ChatContext.empty(); ctx4.add_message(role="user", content="Yes."); ctx4.add_message(role="assistant", content=A._PULLING_UP)
    assert A._inject_pair(ctx4, "patient-search", {"first_name": "a"}, '{"patientSearchResult": "success"}')
    assert list(ctx4.items)[-1].type == "function_call_output"
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})
    fut = asyncio.new_event_loop().create_future(); fut.set_result('{"patientSearchResult": "success", "phoneNumberLast4": "8303"}')
    st.lookups["patient-search|maria|lopez|1920-01-01"] = fut
    base = ChatContext.empty(); base.add_message(role="user", content="one one nineteen twenty, yes")
    agent_ = types.SimpleNamespace(trimmed_ctx=lambda: base.copy(), state_name="identity")
    ctx = types.SimpleNamespace(session=types.SimpleNamespace(
        userdata=st, say=lambda *a, **k: None,
        history=types.SimpleNamespace(items=[types.SimpleNamespace(type="message", role="user", text_content="one one nineteen twenty")])))
    orig = A._http_call
    A._http_call = None  # must be served from the parked future, never hit the network
    try:
        new = asyncio.run(A._enter_verify(agent_, ctx))
    finally:
        A._http_call = orig
    assert isinstance(new, A.StateAgent) and new.state_name == "verify"
    name, body, res = st.pending_pair
    assert name == "patient-search" and body["first_name"] == "Maria" and "8303" in res, st.pending_pair
    ctx3 = new.chat_ctx.copy()
    assert A._inject_pair(ctx3, name, body, res) and list(ctx3.items)[-1].type == "function_call_output"
    assert st.metrics.tools[-1]["tool"] == "patient-search" and "patient-search|maria|lopez|1920-01-01" in st.lookups_served
    print("OK — E/F-003: identity->specialist in code, verify carries the search, DOB/clinic lines from code")
    _f_checks()


def _f_checks():
    """F (F-012): a backend tool's own arguments are saved through the provenance gates."""
    cfg = A._tool_cfg("get-slots")
    def mk(user_lines):
        st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez"})
        items = [types.SimpleNamespace(type="message", role="user", text_content=u) for u in user_lines]
        items.append(types.SimpleNamespace(type="message", role="assistant", text_content="Which clinic works better for you, Katy or Sugarland?"))
        return st, types.SimpleNamespace(session=types.SimpleNamespace(
            userdata=st, say=lambda *a, **k: None, history=types.SimpleNamespace(items=items)))
    calls = []
    orig = A._http_call
    async def _stub(cfg, body, context, prefetch=False):
        calls.append(body); return json.dumps({"results": "success", "totalSlots": 0, "slots": []})
    A._http_call = _stub
    try:
        st, ctx = mk(["I'm a new patient, born January first nineteen twenty.", "Katy, please."])
        asyncio.run(A._http_tool(cfg, {"firstName": "Maria", "lastName": "Lopez", "dateOfBirth": "01/01/1920",
                                       "type": "NP", "actorLocation": "744"}, ctx))
        assert st.vars["date_of_birth"] == "1920-01-01" and st.vars["patient_type"] == "NP" \
            and st.vars["desired_appointment_location"] == "744" and len(calls) == 1, st.vars
        st, ctx = mk(["I'm a new patient, born January first nineteen twenty."])
        asyncio.run(A._http_tool(cfg, {"dateOfBirth": "1920-01-01", "type": "NP", "actorLocation": "744"}, ctx))
        assert "desired_appointment_location" not in st.vars and st.vars["date_of_birth"] == "1920-01-01", st.vars
        st, ctx = mk(["I want to book."])
        asyncio.run(A._http_tool(cfg, {"dateOfBirth": "1970-01-01"}, ctx))
        assert "date_of_birth" not in st.vars, "a DOB the caller never said is not saved"
    finally:
        A._http_call = orig
    print("OK — F/F-012: backend tool args saved through the provenance gates (no save_info round trip)")
    _e2b_checks()


def _e2b_checks():
    """E2b: the DOB readback is spoken from code when the caller's answer parses."""
    P = A._parse_spoken_dob
    assert P("My date of birth is January first, nineteen seventy.") == (1, 1, "nineteen seventy", 1970), P("My date of birth is January first, nineteen seventy.")
    assert P("one one nineteen twenty") == (1, 1, "nineteen twenty", 1920)
    assert P("three five nineteen eighty") == (3, 5, "nineteen eighty", 1980)
    assert P("November sixteenth 1970") == (11, 16, "1970", 1970)
    assert P("11/16/1970") == (11, 16, "1970", 1970)
    assert P("March twenty-first, two thousand and five")[:2] == (3, 21)
    assert P("Yes, that is correct.") is None and P("nineteen seventy") is None
    def items(agent_q, user):
        return [types.SimpleNamespace(type="message", role="assistant", text_content=agent_q),
                types.SimpleNamespace(type="message", role="user", text_content=user)]
    st = A.CallState()
    rb = A._dob_readback(st, items(A.DOB_Q, "January first, nineteen seventy."))
    assert rb == "Please confirm: January first, nineteen seventy?", rb
    assert A._dob_readback(st, items(A.DOB_Q, "January first, nineteen seventy.")) is None, "never twice"
    st = A.CallState()
    assert A._dob_readback(st, items("Which clinic works better for you?", "January first, nineteen seventy.")) is not None, "a volunteered birth date is read back"
    st = A.CallState()
    assert A._dob_readback(st, items("How soon would you like to come in?", "November sixteenth 2026")) is None, "an appointment-year date is not a DOB"
    st = A.CallState(); st.vars["date_of_birth"] = "1970-01-01"
    assert A._dob_readback(st, items(A.DOB_Q, "January first, nineteen seventy.")) is None, "already saved"
    print("OK — E2b: deterministic DOB readback (spoken dates parsed, once, only after the question)")
    # E3 follow-up: a handed-over result generates even while the transition's ack holds the floor
    from livekit.agents.llm import ChatContext
    st = A.CallState(); st.metrics.agent_speaking = True  # the ack is playing: caller_waiting() is False
    replies = []
    session, _ = _stub(st, [], replies)
    session.current_speech = None
    ctx = ChatContext.empty(); ctx.add_message(role="user", content="Yes.")
    fake = types.SimpleNamespace(session=session, chat_ctx=ctx, state_name="verify")
    A.BaseStateAgent._enter_generate(fake)
    assert replies == [], "the floor check skips when the agent is speaking"
    A.BaseStateAgent._enter_generate(fake, force=True)
    assert len(replies) == 1, "force generates behind the ack"
    print("OK — E3: forced first generation behind the transition's ack")
    _h1_checks()


def _h1_checks():
    """H1 (RM_MzqYaJRSdznr 2026-09-25): the harness seam sits BELOW the gates.
    _http_send is the network layer alone; _http_call words a failure for the
    model and still applies response vars / slot compression on success."""
    calls = []

    async def dead(cfg, params, headers, raw_args, timeout):
        calls.append((cfg["name"], dict(params), dict(headers), dict(raw_args or {})))
        raise ConnectionError("dead")

    async def alive(cfg, params, headers, raw_args, timeout):
        calls.append((cfg["name"], dict(params), dict(headers), dict(raw_args or {})))
        return '{"patientSearchResult":"success","phoneNumberLast4":"8303"}'

    async def run():
        st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez",
                                            "date_of_birth": "1920-01-01"})
        ctx = types.SimpleNamespace(session=types.SimpleNamespace(userdata=st, say=lambda *a, **k: None))
        ps = dict(A._tool_cfg("patient-search")); ps["timeout_ms"] = 200
        orig = A._http_send
        try:
            A._http_send = dead
            r = await A._http_call(ps, {"first_name": "Maria"}, ctx)
            assert r.startswith("ERROR: backend call failed"), r
            assert calls and calls[-1][0] == "patient-search" and calls[-1][3] == {"first_name": "Maria"}, calls
            assert calls[-1][2] == {} and "user_number" not in calls[-1][1], "no auth header to the EHR seam"
            bk = dict(A._tool_cfg("book-appointment")); bk["timeout_ms"] = 200
            st.vars.update({"slot_id": "S1", "name_status": "confirmed", "gender": "female"})
            st.vars["user_number"] = "+15550100123"
            r = await A._http_call(bk, {}, ctx)
            assert r.startswith("OUTCOME UNKNOWN"), r
            assert calls[-1][1]["user_number"] == "+15550100123", "ehr books on the calling number"
            A._http_send = alive
            r = await A._http_call(ps, {}, ctx)
            assert "8303" in r and st.vars.get("phoneNumberLastFour") == "8303", \
                "response vars still land in CALL STATE above the seam"
        finally:
            A._http_send = orig
    asyncio.run(run())
    print("OK — H1: _http_send seam below the gates (failure worded above it, response vars kept)")
    _i1_checks()
    _i22_checks()
    _i3_checks()
    _i4_checks()
    _i2_checks()
    _i5_checks()
    _i11_checks()
    _i7_checks()
    _i15_checks()
    _i12_checks()
    _wsc_checks()
    _wsd_checks()
    _wse_checks()
    _i3b_checks()
    _t1_checks()
    _g1_checks()
    _v2_checks()
    _o30_checks()
    _ingest_checks()
    _memory_checks()
    _office_message_checks()


def _office_message_checks():
    """A message or refill the agent took is saved to the EHR at call end; nothing to
    save -> no EHR call."""
    from test_clinic_agent import post_call as P
    got, orig = [], P.ehr.save_message

    async def fake(**k):
        got.append(k)
    P.ehr.save_message = fake
    try:
        st = A.CallState(); st.from_number = "+15550100123"
        asyncio.run(P.save_office_message(st))
        assert got == [], "no message, no save"
        st.vars.update({"first_name": "Jane", "last_name": "Sample", "message_for_office": "Please call me back."})
        asyncio.run(P.save_office_message(st))
        assert got[-1] == {"first_name": "Jane", "last_name": "Sample", "phone": "+15550100123",
                           "text": "Please call me back.", "category": "message"}, got
        st.vars.update({"medications_for_refill": "lisinopril 10 mg", "phoneNumber": "5550100999"})
        asyncio.run(P.save_office_message(st))
        assert got[-1]["category"] == "refill" and got[-1]["phone"] == "5550100999"
        assert got[-1]["text"] == "Refill: lisinopril 10 mg. Please call me back.", got[-1]
    finally:
        P.ehr.save_message = orig
    print("OK — office message / refill saved to the EHR at call end")


def _i1_checks():
    """I1/I12a (RM_MzqYaJRSdznr 2026-09-25): a name refusal needs the caller's
    words; B2 never forces the specialist; a status with no name is not a
    capture; code-spoken lines are never promises."""
    from livekit.agents.llm import ChatContext as _CC, FunctionCall, FunctionCallOutput
    NS = types.SimpleNamespace
    save_cfg = next(t for t in A.CONFIG["name_collector"]["general_tools"] if t["name"] == "save_name")
    handler, _ = A._make_handler(NS(state_name="name_collector"), save_cfg)

    def ctx_with(st, user_lines):
        return NS(session=NS(userdata=st, say=lambda *a, **k: None, current_agent=None,
                             history=NS(items=[NS(type="message", role="user", text_content=u)
                                               for u in user_lines])))

    async def run():
        st = A.CallState()
        r = await handler({"first_name": "", "last_name": "", "name_status": "refused"},
                          ctx_with(st, ["Hey. I wanted to cancel one of my appointments."]))
        assert r.startswith("REFUSED") and "first and last name" in r, r
        assert "name_status" not in st.vars, "a refusal nobody voiced must not be saved"
        r = await handler({"first_name": "", "last_name": "", "name_status": "best_effort"},
                          ctx_with(st, ["I'd rather not say my name."]))
        assert r.startswith("REFUSED"), "best_effort with no name at all is not a name"
        r = await handler({"first_name": "", "last_name": "", "name_status": "refused"},
                          ctx_with(st, ["I'd rather not give my name, why do you need it?"]))
        assert r == "Saved." and st.vars.get("name_status") == "refused", (r, st.vars)
        st2 = A.CallState()
        r = await handler({"first_name": "Maria", "last_name": "Lopez", "name_status": "best_effort"},
                          ctx_with(st2, ["Maria Lopez."]))
        assert r == "Saved." and st2.vars.get("first_name") == "Maria", "a downgrade WITH a name saves as before"
    asyncio.run(run())

    # B2: the specialist is exempt (its only tools save/return); a state agent still gets the lever
    class _FakeLLMDefault:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            async def gen():
                return
                yield
            return gen()
    _st = A.CallState()
    _orig_default, _orig_session = A.Agent.default, getattr(A.BaseStateAgent, "session", None)
    A.Agent.default = _FakeLLMDefault
    A.BaseStateAgent.session = property(lambda self: NS(userdata=_st))
    try:
        async def drive(ag):
            ms = NS(tool_choice=None)
            ctx = _CC.empty()
            ctx.add_message(role="user", content="I wanted to cancel one of my appointments.")
            ctx.add_message(role="assistant", content="One moment, I’ll get that sorted for you.")
            async for _ in await ag.llm_node(ctx, [], ms):
                pass
            return ms.tool_choice
        assert asyncio.run(drive(A.NameCollectorAgent())) is None, "B2 must never force the specialist"
        assert asyncio.run(drive(A.StateAgent("cancel"))) == "required", "the lever itself still exists"
    finally:
        A.Agent.default = _orig_default
        if _orig_session is None:
            delattr(A.BaseStateAgent, "session")
        else:
            A.BaseStateAgent.session = _orig_session

    # E1 (I1c): refused with no name -> specialist, status cleared; evidenced refuser -> identity proper
    fake_agent = NS(trimmed_ctx=lambda: _CC.empty(), state_name="reschedule")
    st = A.CallState(); st.vars["name_status"] = "refused"
    r = A._route_identity(fake_agent, ctx_with(st, ["cancel my appointment"]))
    assert isinstance(r, A.NameCollectorAgent) and "name_status" not in st.vars, (r, st.vars)
    st = A.CallState(); st.vars["name_status"] = "refused"
    r = A._route_identity(fake_agent, ctx_with(st, ["I won't give you my name."]))
    assert isinstance(r, A.StateAgent) and st.vars.get("name_status") == "refused", "an honest refusal stands"

    # I12a: a code-spoken line is never an unkept promise
    fc = FunctionCall(call_id="c1", name="appointment-search", arguments="{}")
    out = FunctionCallOutput(call_id="c1", name="appointment-search", output="{}", is_error=False)
    def msg(role, text):
        c = _CC.empty(); c.add_message(role=role, content=text); return list(c.items)[0]
    ack = A.ACK["appointment-search"]
    assert A._last_unactioned_assistant([msg("user", "hi"), fc, out, msg("assistant", ack)]) == ""
    assert A._last_unactioned_assistant([msg("user", "hi"), msg("assistant", ack)]) == ""
    assert A._last_unactioned_assistant([msg("user", "hi"), msg("assistant", "Let me check.")]) == "Let me check."
    assert A._last_unactioned_assistant([msg("user", "hi"), msg("assistant", "Let me check."),
                                         msg("assistant", A._STALL_EXIT)]) == ""
    assert A._is_code_spoken("Happy to take a message for the office. If it's urgent, you can reach "
                             "the office directly at zero zero zero.")
    assert A._is_code_spoken(A._STILL_THERE) and A._is_code_spoken(A._PULLING_UP)
    assert not A._is_code_spoken("I'll get that sorted for you.")
    print("OK — I1/I12a: refused name needs the caller's words; B2 spares the specialist; "
          "a nameless status is not a capture; code-spoken lines are not promises")


def _i22_checks():
    """I22 (RM_MzqYaJRSdznr 2026-09-25): a failing analysis LLM must not stop the
    call_analyzed webhook — the receiver's unidentified-patient alert depends
    on the POST arriving. Same shape as K0 (stub _run_llm), but raising."""
    from test_clinic_agent import post_call as PC
    posted = []

    class _Resp:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class _FakeSession:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, url, json=None, headers=None):
            posted.append((url, json, headers)); return _Resp()

    async def _boom(prompt):
        raise RuntimeError("llm down")
    orig = (PC._run_llm, aiohttp.ClientSession,
            os.environ.get("POSTCALL_ENABLED"), os.environ.get("POSTCALL_WEBHOOK_URL"))
    PC._run_llm, aiohttp.ClientSession = _boom, _FakeSession
    os.environ["POSTCALL_ENABLED"] = "1"
    os.environ["POSTCALL_WEBHOOK_URL"] = "http://127.0.0.1:1/x"
    try:
        sess = types.SimpleNamespace(history=types.SimpleNamespace(items=[
            types.SimpleNamespace(type="message", role="user", text_content="hi"),
            types.SimpleNamespace(type="message", role="assistant", text_content="hello")]))
        st = A.CallState(); st.from_number = "+15550001111"
        asyncio.run(PC.emit(sess, st, A.CONFIG))
        assert len(posted) == 1, "webhook must POST even when the analysis LLM raises"
        url, payload, headers = posted[0]
        assert url == "http://127.0.0.1:1/x"
        assert payload["call"]["call_analysis"]["call_summary"] == ""
        assert payload["call"]["call_analysis"]["custom_analysis_data"] == {}
        assert headers is None, "no backend auth header any more"
        posted.clear(); os.environ.pop("POSTCALL_WEBHOOK_URL")
        asyncio.run(PC.emit(sess, st, A.CONFIG))
        assert posted == [], "no default webhook URL: nothing posts unless one is set"
    finally:
        PC._run_llm, aiohttp.ClientSession = orig[0], orig[1]
        for k, v in (("POSTCALL_ENABLED", orig[2]), ("POSTCALL_WEBHOOK_URL", orig[3])):
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    print("OK — I22 post-call fails open: LLM raise still POSTs with empty analysis; no URL, no POST")



def _i3_checks():
    """I3/I6 (RM_MzqYaJRSdznr 2026-09-25): appointment_id must come from this call's
    list for the date the caller chose; gender only when the caller said it; the
    list is visible in CALL STATE; the booking date comes from the slot."""
    from livekit.agents.llm import ChatContext as _CC
    NS = types.SimpleNamespace
    OCT2 = "m4dLmpl-oGzKZDyk7wxPx1LMdxqhfKlXxEO97Vmmn195eM0Oa5vOMFdivkaNcLFD"
    OCT330 = "m4dLmpl-oGzKZDyk7wxPx1LMdxqhfKlXxEO97Vmmn19laZ0R3YwZS.rDp3Qop5tz"
    MAR24 = "m4dLmpl-oGzKZDyk7wxPx1LMdxqhfKlXxEO97Vmmn1.mL5h-1y0nrrEsNz-NvJcB"
    APPTS = [{"id": OCT2, "datetime": "October 5th, 2026 at 2:00pm", "clinic": "Katy"},
             {"id": OCT330, "datetime": "October 5th, 2026 at 3:30pm", "clinic": "Katy"},
             {"id": "m4dLmpl-oGzKZDyk7wxPx1LMdxqhfKlXxEO97Vmmn19uQ2I.K-ZDgLCXmaCBcb-l",
              "datetime": "March 15th, 2027 at 9:00am", "clinic": "Katy"},
             {"id": MAR24, "datetime": "March 24th, 2027 at 2:00pm", "clinic": "Sugarland"}]

    def ctx_with(st, lines):
        items = [NS(type="message", role=r, text_content=x) for r, x in lines]
        return NS(session=NS(userdata=st, say=lambda *a, **k: None, current_agent=None,
                             history=NS(items=items)))
    st = A.CallState(); st.vars["appointments"] = APPTS
    caller = [("assistant", "You have four appointments. Which one would you like to move: October fifth, "
                            "twenty twenty six at two, October fifth at three thirty, March fifteenth, "
                            "twenty twenty seven at nine, or March twenty fourth at two?"),
              ("user", "March twenty fourth, I would like to know. To the next nearest possible date?")]
    saved, refused = A._gate_and_save(ctx_with(st, caller), "reschedule", {"appointment_id": OCT330})
    assert not saved and refused and refused[0].startswith("REFUSED appointment_id"), (saved, refused)
    assert "appointment_id" not in st.vars, "the wrong id (Oct 5 3:30) must not be saved"
    saved, refused = A._gate_and_save(ctx_with(st, caller), "reschedule", {"appointment_id": MAR24})
    assert saved == ["appointment_id"] and not refused and st.vars["appointment_id"] == MAR24
    saved, refused = A._gate_and_save(ctx_with(st, caller), "reschedule", {"appointment_id": "slot-uuid-1234"})
    assert refused and "not an id from this call" in refused[0], refused
    # a readback the caller answered yes to is evidence (the cancel flow)
    st2 = A.CallState(); st2.vars["appointments"] = APPTS
    rb = [("user", "Can you cancel it?"),
          ("assistant", "I can cancel October fifth, twenty twenty six at two PM. Is that correct?"),
          ("user", "Yes. Correct.")]
    saved, refused = A._gate_and_save(ctx_with(st2, rb), "cancel", {"appointment_id": OCT2})
    assert saved == ["appointment_id"], (saved, refused)
    # the L1 stub shape: "September 8th, 2026 at 4:00pm" chosen as "the September eighth one"
    st3 = A.CallState(); st3.vars["appointments"] = [
        {"id": "appt-a", "datetime": "September 8th, 2026 at 4:00pm", "clinic": "Sugarland"},
        {"id": "appt-b", "datetime": "September 23rd, 2026 at 9:30am", "clinic": "Katy"}]
    saved, _ = A._gate_and_save(ctx_with(st3, [("user", "The September eighth one at four o'clock please.")]),
                                "cancel", {"appointment_id": "appt-a"})
    assert saved == ["appointment_id"]
    _, refused = A._gate_and_save(ctx_with(st3, [("user", "The September eighth one please.")]),
                                  "cancel", {"appointment_id": "appt-b"})
    assert refused, "the other appointment's id is refused"
    # no list on file (search never ran) -> refused, never a blind cancel
    _, refused = A._gate_and_save(ctx_with(A.CallState(), [("user", "cancel October fifth")]),
                                  "cancel", {"appointment_id": OCT2})
    assert refused and "not an id from this call" in refused[0]

    # the recheck right before the write: a foreign saved id never reaches the backend
    async def recheck():
        called = []
        async def fake_call(cfg, raw_args, context, prefetch=False):
            called.append(cfg["name"]); return '{"cancellationResult":"success"}'
        orig = A._http_call; A._http_call = fake_call
        try:
            st4 = A.CallState(); st4.vars.update({"first_name": "Maria", "last_name": "Lopez",
                                                  "date_of_birth": "1920-01-01",
                                                  "appointment_id": OCT330, "appointments": APPTS})
            said = []; session, ctx = _stub(st4, said, [])
            session.history = NS(items=[NS(type="message", role="user", text_content="March twenty fourth please")])
            r = await A._http_tool(A._tool_cfg("cancel-appointment"), {"appointment_id": OCT330}, ctx)
            assert r.startswith("REFUSED appointment_id") and not called, (r, called)
            assert "cancel-appointment" not in st4.writes
            st4.vars["appointment_id"] = MAR24
            r = await A._http_tool(A._tool_cfg("cancel-appointment"), {"appointment_id": MAR24}, ctx)
            assert called == ["cancel-appointment"] and "success" in r, (called, r)
            # the booking date is derived from the slot the caller picked
            st5 = A.CallState(); st5.vars.update({"first_name": "Maria", "last_name": "Lopez", "gender": "female",
                                                  "date_of_birth": "1920-01-01", "slot_id": "S1",
                                                  "desired_appointment_date": "2027-03-24"})
            st5.slot_times = {"S1": "Tuesday, March 30th, 2027 at 9:45am"}
            session5, ctx5 = _stub(st5, [], [])
            session5.history = NS(items=[])
            await A._http_tool(A._tool_cfg("book-appointment"), {"slot_id": "S1"}, ctx5)
            assert st5.vars["desired_appointment_date"] == "2027-03-30", st5.vars.get("desired_appointment_date")
            assert A._iso_from_slot_date("Wednesday, December 2nd at 1:00pm") == "", "no year, no date"
        finally:
            A._http_call = orig
    asyncio.run(recheck())

    # CALL STATE shows every id with its date
    captured = {}
    class _Cap:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            captured["ctx"] = ctx
            async def gen():
                return
                yield
            return gen()
    _st = A.CallState(); _st.vars["appointments"] = APPTS
    _orig_default, _orig_session = A.Agent.default, getattr(A.BaseStateAgent, "session", None)
    A.Agent.default = _Cap
    A.BaseStateAgent.session = property(lambda self: NS(userdata=_st))
    try:
        async def drive():
            ctx = _CC.empty(); ctx.add_message(role="user", content="move March twenty fourth")
            async for _ in await A.StateAgent("reschedule").llm_node(ctx, [], NS(tool_choice=None)):
                pass
        asyncio.run(drive())
        sysmsgs = " ".join(i.text_content or "" for i in captured["ctx"].items
                           if getattr(i, "type", "") == "message" and getattr(i, "role", "") == "system")
        assert MAR24 in sysmsgs and OCT330 in sysmsgs and "March 24th, 2027" in sysmsgs, sysmsgs[:300]
    finally:
        A.Agent.default = _orig_default
        if _orig_session is None:
            delattr(A.BaseStateAgent, "session")
        else:
            A.BaseStateAgent.session = _orig_session

    # I6: gender only from the caller's own words; the prompt no longer asks for a guess
    st6 = A.CallState()
    saved, refused = A._gate_and_save(ctx_with(st6, [("user", "My name is Maria Lopez.")]), "identity",
                                      {"first_name": "Maria", "last_name": "Lopez", "gender": "female"})
    assert "gender" not in st6.vars and "first_name" in saved and not refused, (saved, refused, st6.vars)
    saved, _ = A._gate_and_save(ctx_with(st6, [("user", "It's for my mother, she is a patient.")]), "identity",
                                {"gender": "female"})
    assert st6.vars.get("gender") == "female", "the caller said it"
    gv = next(v for v in next(t for t in A.CONFIG["general_tools"] if t["name"] == "save_info")["variables"]
              if v["name"] == "gender")
    assert "INFER" not in gv["description"] and "ONLY if the caller states it" in gv["description"], gv
    print("OK — I3/I6: appointment_id from this call's list for the chosen date (pre-write recheck, "
          "ids visible in CALL STATE, booking date from the slot); gender only from the caller")


def _i4_checks():
    """I4 (RM_MzqYaJRSdznr 2026-09-25): leaving a reschedule for cancel needs the
    caller's word; a cancel write inside a reschedule needs a successful booking."""
    from livekit.agents.llm import ChatContext as _CC
    NS = types.SimpleNamespace

    def ctx_with(st, lines):
        items = [NS(type="message", role=r, text_content=x) for r, x in lines]
        return NS(session=NS(userdata=st, say=lambda *a, **k: None, current_agent=None,
                             history=NS(items=items)))
    st = A.CallState()
    fake = NS(trimmed_ctx=lambda: _CC.empty(), state_name="reschedule")
    h = A._make_transition(fake, "cancel")
    r = asyncio.run(h({}, ctx_with(st, [("user", "move March twenty fourth"),
                                        ("assistant", "Would you like to keep it?"),
                                        ("user", "Yes, keep it.")])))
    assert isinstance(r, str) and r.startswith("REFUSED"), r
    r = asyncio.run(h({}, ctx_with(st, [("user", "Actually, just cancel it.")])))
    assert isinstance(r, A.StateAgent) and r.state_name == "cancel"
    fake_v = NS(trimmed_ctx=lambda: _CC.empty(), state_name="verify")
    r = asyncio.run(A._make_transition(fake_v, "cancel")({}, ctx_with(A.CallState(), [("user", "Yes, that's my number.")])))
    assert isinstance(r, A.StateAgent), "verify->cancel is the normal path; the intent was the opener"
    # the write: no cancel inside a reschedule before the new booking succeeded
    cancel_cfg = A._tool_cfg("cancel-appointment")
    ID = {"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"}  # a name on file: I2 stays out of the way
    handler, _ = A._make_handler(NS(state_name="reschedule", trimmed_ctx=lambda: _CC.empty()), cancel_cfg)
    called = []

    async def fake_tool(cfg, raw_args, context):
        called.append(cfg["name"]); return "{}"
    orig = A._http_tool; A._http_tool = fake_tool
    try:
        st2 = A.CallState(); st2.vars.update(ID)
        r = asyncio.run(handler({"appointment_id": "x"}, ctx_with(st2, [])))
        assert r.startswith("REFUSED") and "transition_to_cancel" in r and not called, (r, called)
        st2.writes["book-appointment"] = '{"status":"success"}'
        asyncio.run(handler({"appointment_id": "x"}, ctx_with(st2, [])))
        assert called == ["cancel-appointment"], called
        h2, _ = A._make_handler(NS(state_name="cancel", trimmed_ctx=lambda: _CC.empty()), cancel_cfg)
        st3 = A.CallState(); st3.vars.update(ID)
        asyncio.run(h2({}, ctx_with(st3, [])))
        assert called == ["cancel-appointment"] * 2, "the cancel state itself is not gated on a booking"
    finally:
        A._http_tool = orig
    print("OK — I4: cancel leaves a reschedule only on the caller's word; no cancel write before the new booking")


def _i2_checks():
    """I2/I8/I10/I13 (RM_MzqYaJRSdznr 2026-09-25): a backend tool or transfer with no
    usable name hands the caller to the specialist (return_to = here); an evidenced
    refuser gets a spoken line; an unchecked chart gets its lookup; C4 fails closed
    with no lookup; a state is never re-entered within one caller turn."""
    from livekit.agents.llm import ChatContext as _CC
    NS = types.SimpleNamespace

    def ctx_with(st, lines, said=None):
        items = [NS(type="message", role=r, text_content=x) for r, x in lines]
        say = said.append if said is not None else (lambda *a, **k: None)
        return NS(session=NS(userdata=st, say=say, current_agent=None, history=NS(items=items)))
    ID = {"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01",
          "gender": "female"}  # G1: the write requires it
    handler, _ = A._make_handler(NS(state_name="booking", trimmed_ctx=lambda: _CC.empty()),
                                 A._tool_cfg("book-appointment"))
    called = []

    async def fake_tool(cfg, raw_args, context):
        called.append(cfg["name"]); return "{}"
    orig_tool = A._http_tool; A._http_tool = fake_tool
    try:
        st = A.CallState(); st.vars["name_status"] = "refused"          # the forced refusal
        r = asyncio.run(handler({}, ctx_with(st, [("user", "book me for next week")])))
        assert isinstance(r, A.NameCollectorAgent) and r.return_to == "booking", r
        assert "name_status" not in st.vars and not called
        st = A.CallState(); st.vars["name_status"] = "refused"          # an honest refuser
        r = asyncio.run(handler({}, ctx_with(st, [("user", "I won't give you my name, why do you need it?")])))
        assert isinstance(r, str) and "Say exactly" in r and not called, r
        st = A.CallState(); st.vars.update({**ID, "slot_id": "S1"})     # no chart checked yet
        pre = []

        async def fake_call(cfg, raw_args, context, prefetch=False):
            pre.append(cfg["name"]); return '{"patientSearchResult":"success","phoneNumberLast4":"8303"}'
        orig_call = A._http_call; A._http_call = fake_call
        try:
            r = asyncio.run(handler({}, ctx_with(st, [("user", "one one nineteen twenty")])))
        finally:
            A._http_call = orig_call
        assert isinstance(r, str) and "patient-search" in r and "did NOT run" in r and not called, r
        assert any(k.startswith("patient-search|") for k in st.lookups), "the lookup was dispatched behind the refusal"
        st = A.CallState(); st.vars.update({**ID, "slot_id": "S1", "patient_type": "NP", "name_status": "best_effort"})
        st.lookups_served.add("patient-search|maria|lopez|1920-01-01")   # a new patient, name never spelled
        r = asyncio.run(handler({}, ctx_with(st, [("user", "I'm a new patient")])))
        assert isinstance(r, A.NameCollectorAgent) and r.return_to == "booking" \
            and st.vars.get("name_status") == "best_effort", "the specialist spells; the status stays until it does"
        st = A.CallState(); st.vars.update({**ID, "slot_id": "S1", "chart_confirmed": "yes"})
        asyncio.run(handler({}, ctx_with(st, [])))
        assert called == ["book-appointment"], called                      # a confirmed chart passes
        called.clear()
        ah, _ = A._make_handler(NS(state_name="reschedule", trimmed_ctx=lambda: _CC.empty()),
                                A._tool_cfg("appointment-search"))
        st = A.CallState(); st.vars.update(ID)
        asyncio.run(ah({}, ctx_with(st, [])))
        assert called == ["appointment-search"], "a read with a name on file is untouched"
        r = asyncio.run(ah({}, ctx_with(A.CallState(), [("user", "cancel my appointment")])))
        assert isinstance(r, A.NameCollectorAgent) and r.return_to == "reschedule"
    finally:
        A._http_tool = orig_tool

    # I8: the transfer on entering cancel with no name -> the specialist, not the fallback line
    tr_cfg = next(t for s in A.CONFIG["states"] if s["name"] == "cancel"
                  for t in (s.get("tools") or []) if t.get("type") == "transfer_call")
    th, _ = A._make_handler(NS(state_name="cancel", trimmed_ctx=lambda: _CC.empty()), tr_cfg)
    st = A.CallState()
    r = asyncio.run(th({}, ctx_with(st, [("user", "don't you want my first name or last name?")])))
    assert isinstance(r, A.NameCollectorAgent) and r.return_to == "cancel" and not st.transfer_fallback, r
    said = []; st = A.CallState()
    r = asyncio.run(th({}, ctx_with(st, [("user", "Can I talk to a person please?")], said)))
    assert st.transfer_fallback and said and said[0].startswith("Happy to take a message for the office"), (r, said)

    # C4 fails closed with no lookup this call; a found chart with no phone stays allowed
    st = A.CallState()
    ok, why = A._chart_readback_ok(ctx_with(st, []))
    assert not ok and "no chart has been looked up" in why, why
    st.lookups_served.add("patient-search|maria|lopez|1920-01-01")
    assert A._chart_readback_ok(ctx_with(st, []))[0], "no phone on file, lookup done: nothing to read back"

    # the required-vars text no longer reads as a backend failure
    r = asyncio.run(A._http_call(A._tool_cfg("book-appointment"), {}, ctx_with(A.CallState(), [])))
    assert r.startswith("NOT RUN") and "do not transfer" in r, r

    # I10: no state re-entered within one caller turn; a new turn resets
    st = A.CallState(); c = ctx_with(st, [("user", "reschedule please")])
    fr = NS(state_name="reschedule", trimmed_ctx=lambda: _CC.empty())
    fb = NS(state_name="booking", trimmed_ctx=lambda: _CC.empty())
    assert isinstance(asyncio.run(A._make_transition(fr, "booking")({}, c)), A.StateAgent)
    assert isinstance(asyncio.run(A._make_transition(fb, "reschedule")({}, c)), A.StateAgent)
    r = asyncio.run(A._make_transition(fr, "booking")({}, c))
    assert isinstance(r, str) and r.startswith("REFUSED") and st.turn_dests == ["booking", "reschedule"], (r, st.turn_dests)
    st2 = A.CallState(); c2 = ctx_with(st2, [("user", "I want to cancel")])
    fv = NS(state_name="verify", trimmed_ctx=lambda: _CC.empty())
    assert isinstance(asyncio.run(A._make_transition(fv, "cancel")({}, c2)), A.StateAgent)
    assert isinstance(asyncio.run(A._make_transition(fv, "cancel")({}, c2)), str), "a duplicate hop from a split turn"
    A._sync_turn_text(st, [NS(type="message", role="user", text_content="new turn", id="u2")])
    assert st.turn_dests == [], "a new caller turn may move again"
    print("OK — I2/I8/I10/I13: nameless tools and transfers go to the specialist (return_to here); "
          "unchecked charts get their lookup; C4 fails closed; no state re-entered within a turn")


def _i5_checks():
    """I5 (RM_MzqYaJRSdznr 2026-09-25): the trim window opens on a user message so a
    call/output pair split by an ack survives; _repair_pairs never hands the
    provider an orphan; the mask never mutates a shared item and keeps the
    newest appointment list and slot list."""
    from livekit.agents.llm import ChatContext as _CC, FunctionCall, FunctionCallOutput

    def msg(role, text):
        c = _CC.empty(); c.add_message(role=role, content=text); return list(c.items)[0]
    fc = FunctionCall(call_id="c1", name="get-slots", arguments="{}")
    out = FunctionCallOutput(call_id="c1", name="get-slots", output='{"totalSlots":10}', is_error=False)
    ack = msg("assistant", A.ACK["get-slots"])
    seq = [msg("user", "u0"), msg("assistant", "a0"), msg("user", "u1"), msg("assistant", "a1"),
           fc, ack, out, msg("user", "thirtieth at nine forty five")]
    kept = A._trim_keep(seq, 3)
    assert kept[0].text_content == "u1" and fc in kept and out in kept, [getattr(i, "type", "") for i in kept]
    kept = A._repair_pairs(kept)
    assert fc in kept and out in kept, "the pair survives the window"
    stale = FunctionCallOutput(call_id="c0", name="save_info", output="Saved.", is_error=False)
    rep = A._repair_pairs([stale, fc, ack, out, msg("user", "ok")])
    calls = {i.call_id for i in rep if getattr(i, "type", "") == "function_call"}
    assert all(i.call_id in calls for i in rep if getattr(i, "type", "") == "function_call_output"), rep
    assert A._trim_keep(seq, 100) == seq and A._trim_keep([], 3) == []
    appt = FunctionCallOutput(call_id="a1", name="appointment-search", output='{"appointments":[]}', is_error=False)
    old = FunctionCallOutput(call_id="o1", name="patient-search", output="OLD", is_error=False)
    new = FunctionCallOutput(call_id="n1", name="save_info", output="NEW", is_error=False)
    items = [old, appt, msg("assistant", "a"), msg("assistant", "b"), msg("assistant", "c"), new]
    A._mask_stale_tool_outputs(items)
    assert items[0].output == "[result recorded]" and old.output == "OLD"
    assert items[1] is appt and appt.output == '{"appointments":[]}', "the newest appointment list stays readable"
    assert items[-1] is new
    print("OK — I5: trim on a user boundary keeps tool pairs; no orphan ever; mask copies, keeps the lists")


def _i11_checks():
    """I11/I14 (RM_MzqYaJRSdznr 2026-09-25): in cancel/reschedule the appointment list
    is the clinic evidence; booking still needs the caller to be offered one; the
    refusal is one caller-facing instruction."""
    NS = types.SimpleNamespace

    def ctx(state_name, st, agent_lines=()):
        return NS(session=NS(userdata=st, current_agent=NS(state_name=state_name),
                             history=NS(items=[NS(type="message", role="assistant", text_content=a)
                                               for a in agent_lines])))
    st = A.CallState(); st.vars["appointments"] = [
        {"id": "x", "datetime": "March 24th, 2027 at 2:00pm", "clinic": "Sugarland", "clinicCode": "913"}]
    assert A._clinic_offered(ctx("reschedule", st)), "the list knows the clinic"
    assert A._clinic_offered(ctx("cancel", st))
    assert not A._clinic_offered(ctx("booking", st)), "a new booking is still asked"
    assert not A._clinic_offered(ctx("reschedule", A.CallState())), "no list, no clinic"
    assert A._clinic_offered(ctx("booking", A.CallState(), ["Katy or Sugar Land?"]))
    r = asyncio.run(A._http_call(dict(A._tool_cfg("get-slots"), timeout_ms=200), {},
                                 NS(session=NS(userdata=A.CallState(vars={
                                     "first_name": "M", "last_name": "L", "date_of_birth": "1920-01-01",
                                     "patient_type": "F/U", "desired_appointment_location": "913"}),
                                     say=lambda *a, **k: None, current_agent=NS(state_name="booking"),
                                     history=NS(items=[])))))
    assert r.startswith("REFUSED") and "Which clinic works better" in r and "MOVING" not in r, r
    print("OK — I11/I14: the appointment list is the clinic in cancel/reschedule; one plain refusal for booking")


def _i7_checks():
    """I7 (RM_MzqYaJRSdznr 2026-09-25): W2 generates behind a spoken promise, skips
    behind a question or a code-spoken line; the caller's transcript resets the
    watchdog escalation."""
    from livekit.agents.llm import ChatMessage
    NS = types.SimpleNamespace
    calls = []
    st = A.CallState()
    st.metrics.set_user(True, 1.0); st.metrics.set_user(False, 2.0)
    st.metrics.set_agent(True, 2.5); st.metrics.set_agent(False, 3.0)   # the agent spoke: caller_waiting() False
    line = NS(type="message", role="assistant", text_content="One moment, I’ll get that sorted for you.")
    sess = NS(userdata=st, current_speech=None, user_state="listening",
              generate_reply=lambda **k: calls.append(1), history=NS(items=[line]))
    fake = NS(session=sess, chat_ctx=NS(items=[ChatMessage(role="user", content=["hi"])]), state_name="identity")
    A.BaseStateAgent._enter_generate(fake)
    assert calls == [1], "a spoken promise then a handoff owes the caller the next state's turn"
    for text in ("What is your date of birth?", A._STALL_EXIT, "Your appointment is on Monday."):
        calls.clear(); line.text_content = text
        A.BaseStateAgent._enter_generate(fake)
        assert not calls, f"holds the floor: {text!r}"
    for text in (A.ACK["appointment-search"], A._PULLING_UP, A.FILLER_LADDER[0][1]):  # I12c: a tool ack covers a wait
        calls.clear(); line.text_content = text
        A.BaseStateAgent._enter_generate(fake)
        assert calls, f"a tool ack does not hold the floor: {text!r}"
    # the transcript resets the escalation; a VAD blip does not
    handlers = {}
    sess2 = NS(on=lambda name: (lambda f: handlers.__setitem__(name, f) or f))
    st2 = A.CallState(); st2.nudges = 2
    A.attach_silence_tracker(sess2, st2)
    handlers["user_state_changed"](NS(new_state="speaking"))
    assert st2.nudges == 2, "speaking alone (a blip) must not reset"
    handlers["user_input_transcribed"](NS(is_final=True, transcript="hello?"))
    assert st2.nudges == 0
    print("OK — I7: W2 generates behind an unkept promise; the watchdog hands back once; words reset nudges")


def _i15_checks():
    """I15 (RM_MzqYaJRSdznr 2026-09-25): a goodbye the model never followed with
    end_call is hung up by the watchdog through the same handler (relay gates and
    all); a code-spoken 'take care of that' is not a goodbye."""
    NS = types.SimpleNamespace
    hung = []

    async def fake_hangup(context):
        hung.append(1)
    orig_hangup, orig_idle = A._hangup, A.IDLE_NUDGE_S
    A._hangup, A.IDLE_NUDGE_S = fake_hangup, 0.05

    async def run(last_line, transfer_fallback=False, ticks=1.3):  # the loop ticks once a second
        said, replies = [], []
        st = A.CallState(); st.metrics.silence_since = time.monotonic() - 60
        st.transfer_fallback = transfer_fallback
        sess, _ = _stub(st, said, replies, agent_lines=[last_line])
        wd = A.attach_idle_watchdog(sess, st)
        await asyncio.sleep(ticks)
        wd.cancel(); await asyncio.gather(wd, return_exceptions=True)
        if st.hangup_task is not None:
            await asyncio.gather(st.hangup_task, return_exceptions=True)
        return st, said, replies
    try:
        st, said, replies = asyncio.run(run("Goodbye."))
        assert st.ending and hung == [1] and replies == [] and said == [], (st.ending, hung, replies, said)
        hung.clear()
        st, said, replies = asyncio.run(run("One moment while I take care of that."))
        assert not st.ending and not hung and replies, "a code-spoken line is not a goodbye: it nudges as before"
        hung.clear()
        # the relay gate: after the transfer fallback with nothing saved, one nudge with the gate's text, then the hangup
        st, said, replies = asyncio.run(run("Take care!", transfer_fallback=True, ticks=2.4))
        assert replies and replies[0].startswith("REFUSED end_call"), replies[:1]
        assert st.ending and hung == [1], "second pass hangs up (refuse-once)"
        # the tool itself still returns at once and logs the hangup
        cfg = next(t for t in A.CONFIG["general_tools"] if t.get("type") == "end_call")
        h, _ = A._make_handler(A.StateAgent("triage"), cfg)
        st4 = A.CallState(); sess4 = NS(userdata=st4, say=lambda *a, **k: None, history=NS(items=[]))
        out = asyncio.run(h({}, NS(session=sess4, wait_for_playout=A._no_playout)))
        assert out == "Call ended." and st4.ending
    finally:
        A._hangup, A.IDLE_NUDGE_S = orig_hangup, orig_idle
    assert A.GOODBYE_RE.search("Thanks for calling. Goodbye.") and not A.GOODBYE_RE.search("I'll take care of that for you.")
    # the turn hook: the goodbye item lands (after playout) -> hang up at once, no watchdog wait
    A._hangup = fake_hangup
    try:
        hung.clear()
        handlers = {}
        st5 = A.CallState()
        sess5 = NS(on=lambda name: (lambda f: handlers.__setitem__(name, f) or f), userdata=st5,
                   say=lambda *a, **k: None, generate_reply=lambda **k: None,
                   history=NS(items=[NS(type="message", role="assistant", text_content="Understood. Goodbye.")]))
        A.attach_turn_logger(sess5, st5)

        async def fire():
            handlers["conversation_item_added"](NS(item=NS(role="assistant", text_content="Understood. Goodbye.")))
            await asyncio.sleep(0.05)
        asyncio.run(fire())
        assert st5.ending and hung == [1], (st5.ending, hung)
        st6 = A.CallState(); hung.clear(); handlers.clear()
        sess6 = NS(on=sess5.on, userdata=st6, say=lambda *a, **k: None, generate_reply=lambda **k: None,
                   history=NS(items=[NS(type="message", role="assistant", text_content="One moment while I take care of that.")]))
        A.attach_turn_logger(sess6, st6)

        async def fire2():
            handlers["conversation_item_added"](NS(item=NS(role="assistant", text_content="One moment while I take care of that.")))
            await asyncio.sleep(0.05)
        asyncio.run(fire2())
        assert not st6.ending and not hung, "a code-spoken line is not a goodbye"
    finally:
        A._hangup = orig_hangup
    print("OK — I15: goodbye without end_call hangs up through the end_call handler; disconnect ends the call")


def _i12_checks():
    """I12 (RM_MzqYaJRSdznr 2026-09-25): speech queued around a tool is interrupted
    when the result lands; a prefetch-served wait says the duration-free line."""
    NS = types.SimpleNamespace

    class H:
        def __init__(self): self.interrupted = False; self._done = False
        def done(self): return self._done
        def interrupt(self): self.interrupted = True
    said, handles = [], []

    def say(text, **k):
        h = H(); said.append(text); handles.append(h); return h
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})
    ctx = NS(session=NS(userdata=st, say=say, current_speech=None, history=NS(items=[])))
    assert A._ack({"name": "book-appointment"}, ctx) is handles[-1], "the ack returns its handle"
    said.clear(); handles.clear(); st.said.clear()

    async def slow_call(cfg, raw_args, context):
        await asyncio.sleep(0.25)
        return '{"search_status":"success","appointments":[]}'
    orig_call, orig_ladder, orig_delay = A._http_call, A.FILLER_LADDER, A.ACK_DELAY_S
    A._http_call, A.FILLER_LADDER, A.ACK_DELAY_S = slow_call, ((0.05, "one"), (0.15, "two"), (0.5, "late")), 0.02
    try:
        cfg = dict(A._tool_cfg("appointment-search"), speak_during_execution=True)
        asyncio.run(A._http_tool(cfg, {}, ctx))
        assert said[:3] == [A.ACK["appointment-search"], "one", "two"], said
        assert all(h.interrupted for h in handles), "queued speech must not play after the result"
        assert st.tool_speech == []
        # a prefetch already under way: the duration-free line, and nothing promises twenty seconds
        said.clear(); handles.clear()
        st2 = A.CallState(); st2.vars.update(st.vars)
        ctx2 = NS(session=NS(userdata=st2, say=say, current_speech=None, history=NS(items=[])))

        async def run2():
            fut = asyncio.get_running_loop().create_future()
            st2.lookups["appointment-search|maria|lopez|1920-01-01"] = fut
            asyncio.get_running_loop().call_later(0.1, fut.set_result, '{"search_status":"success","appointments":[]}')
            return await A._http_tool(cfg, {}, ctx2)
        asyncio.run(run2())
        assert said and said[0] == A._PULLING_UP and "twenty seconds" not in " ".join(said), said
    finally:
        A._http_call, A.FILLER_LADDER, A.ACK_DELAY_S = orig_call, orig_ladder, orig_delay
    print("OK — I12: acks/fillers still queued at the result are interrupted; prefetch-served waits say the short line")


def _wsc_checks():
    """I9/I16/I17/I19 (RM_MzqYaJRSdznr 2026-09-25): preemptive passes are capped and
    never counted; the STT delay is kept per turn; a VAD blip is neither a turn nor
    a drop; the VAD knobs are env; keyterm is the current argument."""
    NS = types.SimpleNamespace
    th = A._turn_handling(detector=object())
    assert th["preemptive_generation"] == {"enabled": True, "max_retries": 3, "max_speech_duration": 3.0,
                                           "preemptive_tts": True}, th  # P1.3
    from livekit.agents import AgentSession

    async def _opts():  # the session wants a running loop
        return AgentSession(llm=A._llm(), turn_handling={"preemptive_generation": th["preemptive_generation"]}).options
    assert asyncio.run(_opts()).preemptive_generation["max_retries"] == 3
    # a pass while the caller still speaks is preemptive: it does not count
    from livekit.agents.llm import ChatContext as _CC

    class _Fake:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            async def gen():
                return
                yield
            return gen()
    _st = A.CallState()
    _orig_default, _orig_session = A.Agent.default, getattr(A.BaseStateAgent, "session", None)
    A.Agent.default = _Fake
    try:
        # P1.3: a speculative pass (its speech handle not yet scheduled) never counts either
        for user_state, want, sched in (("speaking", 0, True), ("listening", 1, True), ("listening", 2, True),
                                        ("listening", 2, False)):
            A.BaseStateAgent.session = property(lambda self, u=user_state: NS(userdata=_st, user_state=u))
            ag = getattr(_wsc_checks, "_ag", None) or A.StateAgent("general")
            _wsc_checks._ag = ag

            async def drive(sched=sched):
                tok = A._SpeechHandleCtx.set(NS(scheduled=sched))
                try:
                    ctx = _CC.empty(); ctx.add_message(role="user", content="hello")
                    async for _ in await ag.llm_node(ctx, [], NS(tool_choice=None)):
                        pass
                finally:
                    A._SpeechHandleCtx.reset(tok)
            asyncio.run(drive())
            assert ag._passes == want, (user_state, ag._passes, want)
    finally:
        A.Agent.default = _orig_default
        if _orig_session is None:
            delattr(A.BaseStateAgent, "session")
        else:
            A.BaseStateAgent.session = _orig_session
    # I16: the per-turn STT delay reaches the metrics (and so the cost row)
    handlers = {}
    sess = NS(on=lambda name: (lambda f: handlers.__setitem__(name, f) or f))
    st = A.CallState()
    A.attach_usage_logger(sess, st)
    Eou = type("EOUMetrics", (), {})
    ev = Eou(); ev.end_of_utterance_delay = 0.6; ev.transcription_delay = 2.66; ev.on_user_turn_completed_delay = 0.0; ev.speech_id = "s"
    handlers["metrics_collected"](NS(metrics=ev))
    assert st.metrics.stt_delay == [2.66] and st.metrics.eou == [0.6], (st.metrics.stt_delay, st.metrics.eou)
    # I17: every episode end starts the caller-waiting clock (a 0.3 s floor lost a real
    # "Okay." at L2); only the drop counter has a floor
    m = A.CallMetrics()
    m.set_user(True, 1.0); m.set_user(False, 1.2)
    assert m.caller_waiting(), "a short 'Okay.' is a caller turn"
    assert th["endpointing"]["min_delay"] == 0.2 and th["endpointing"]["max_delay"] == 1.2
    os.environ["VAD_MIN_SPEECH"] = "0.2"; os.environ["VAD_THRESHOLD"] = "0.6"
    try:
        loaded = {}
        orig_load = A.silero.VAD.load
        A.silero.VAD.load = staticmethod(lambda **k: loaded.update(k) or "vad")
        assert A._vad() == "vad" and loaded == {"min_speech_duration": 0.2, "activation_threshold": 0.6,
                                                "min_silence_duration": 0.3}, loaded  # P1.1
    finally:
        A.silero.VAD.load = orig_load
        os.environ.pop("VAD_MIN_SPEECH"); os.environ.pop("VAD_THRESHOLD")
    print("OK — I9/I16/I17: preemptive capped and uncounted; STT delay kept; VAD blips ignored, knobs by env")


def _wsd_checks():
    """I20/I21 + the model guard (RM_MzqYaJRSdznr 2026-09-25)."""
    for name in A.TOOL_REQUIRED_VARS:
        assert A._tool_cfg(name).get("headers") is None, f"{name}: no backend auth header (EHR seam)"
    print("OK — I21: no backend tool carries an auth header")


def _wse_checks():
    """WS-E (RM_MzqYaJRSdznr 2026-09-25): the replaced prose is gone and its replacement is in."""
    nc = A.CONFIG["name_collector"]["general_prompt"]
    assert "One moment, I'll get that sorted" not in nc and "ask for the name first" in nc
    ai = next(v for t in A.CONFIG["general_tools"] if t["name"] == "save_info"
              for v in t["variables"] if v["name"] == "appointment_id")
    assert "BYTE-EXACT" not in ai["description"] and "checks the id against the list" in ai["description"]
    for name in ("cancel", "reschedule"):
        p = next(s for s in A.CONFIG["states"] if s["name"] == name)["state_prompt"]
        assert "NOT RUN is not a failure" in p, name
    print("OK — WS-E: R6 asks instead of promising; appointment_id prose shortened; NOT RUN is not a failure")


def _i3b_checks():
    """I3b (2026-09-26): get-slots never writes its ten slot pairs into CALL STATE;
    the freshness map still fills from the output."""
    from tests.test_scenarios import SLOTS10_JSON
    NS = types.SimpleNamespace

    async def send(cfg, params, headers, raw_args, timeout):
        return SLOTS10_JSON
    st = A.CallState(); st.vars.update({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01",
                                        "patient_type": "F/U", "desired_appointment_location": "913"})
    ctx = NS(session=NS(userdata=st, say=lambda *a, **k: None, current_agent=NS(state_name="booking"),
                        history=NS(items=[NS(type="message", role="user", text_content="Sugar Land please")])))
    orig = A._http_send; A._http_send = send
    try:
        r = asyncio.run(A._http_call(A._tool_cfg("get-slots"), {}, ctx))
    finally:
        A._http_send = orig
    assert "slotId1" in r and "slotId1" not in st.vars and "date1" not in st.vars, sorted(st.vars)
    assert len(st.slot_times) == 10, "the freshness map still comes from the output"
    print("OK — I3b: slot pairs stay out of CALL STATE; slot_times filled from the output")


def _t1_checks():
    """T1 (bake-off 2026-09-29): while the transfer-fallback relay is open and no
    message is saved, a transition is refused — twice at most, never a trap."""
    from livekit.agents.llm import ChatContext as _CC
    NS = types.SimpleNamespace

    def ctx(st):
        return NS(session=NS(userdata=st, say=lambda *a, **k: None, current_agent=None,
                             history=NS(items=[NS(type="message", role="user", text_content=(
                                 "Yes, that's right. The message is that I need to reschedule "
                                 "my stress test to next week."))])))
    fg = NS(state_name="general", trimmed_ctx=lambda: _CC.empty())
    st = A.CallState(); st.transfer_fallback = True
    for _ in range(2):
        r = asyncio.run(A._make_transition(fg, "identity")({}, ctx(st)))
        assert isinstance(r, str) and r.startswith("REFUSED") and "message_for_office" in r, r
    assert st.turn_dests == [], "a refused hop is not a move"
    assert isinstance(asyncio.run(A._make_transition(fg, "booking")({}, ctx(st))), A.StateAgent), \
        "the third hop goes through: a caller who wants something else is not trapped"
    st2 = A.CallState(); st2.transfer_fallback = True
    st2.vars["message_for_office"] = "Needs to reschedule her stress test to next week."
    assert isinstance(asyncio.run(A._make_transition(fg, "booking")({}, ctx(st2))), A.StateAgent), \
        "a saved message frees the hop"
    assert isinstance(asyncio.run(A._make_transition(fg, "booking")({}, ctx(A.CallState()))), A.StateAgent), \
        "no fallback, no gate"
    print("OK — T1: the transfer-fallback message is saved before any new task (refused twice at most)")


def _g1_checks():
    """G1 (bake-off 2026-09-29; RM_mRx2Uo5LZdCw "Gender is mandatory"): no prompt tells
    the model to guess gender, booking asks once, and a booking stopped by a gate
    never burns the one write or the cap."""
    NS = types.SimpleNamespace
    states = {s["name"]: s for s in A.CONFIG["states"]}
    prompts = " ".join(s.get("state_prompt") or "" for s in A.CONFIG["states"])
    assert "Infer it silently" not in prompts and "inferred SILENTLY" not in prompts \
        and "single best guess" not in prompts, "no gender guessing left in any state"
    assert "is the patient male or female" in states["booking"]["state_prompt"], "booking asks"
    assert "gender, visit type" not in states["reschedule"]["state_prompt"] \
        and "male or female" in states["reschedule"]["state_prompt"], "reschedule may ask once"
    for s in A.CONFIG["states"]:
        assert all("and gender are collected" not in (t.get("description") or "")
                   for t in s.get("tools") or [] if t.get("name") == "patient-search"), s["name"]
        assert all("(name, DOB, gender)" not in (e.get("description") or "")
                   for e in s.get("edges") or []), s["name"]
    assert "gender" in A.TOOL_REQUIRED_VARS["book-appointment"]

    sent = []

    async def send(cfg, params, headers, raw_args, timeout):
        sent.append(cfg["name"])
        return '{"status":"success"}'
    st = A.CallState()
    st.vars.update({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01",
                    "slot_id": "S1", "chart_confirmed": "yes"})
    _, ctx = _stub(st, [], [])
    ctx.session.current_agent = NS(state_name="booking")
    ctx.session.history = NS(items=[NS(type="message", role="user", text_content="Yes, book it.")])
    cfg = A._tool_cfg("book-appointment")
    orig = A._http_send
    A._http_send = send
    try:
        r1 = asyncio.run(A._http_tool(cfg, {}, ctx))
        assert r1.startswith("NOT RUN") and "gender" in r1, r1
        assert not st.writes and not st.tool_calls.get("book-appointment") and not sent, \
            ("a gated booking is not the one write", st.writes, st.tool_calls, sent)
        st.vars["gender"] = "female"
        r2 = asyncio.run(A._http_tool(cfg, {}, ctx))
    finally:
        A._http_send = orig
    assert sent == ["book-appointment"] and "success" in r2 and "book-appointment" in st.writes, (sent, r2)
    print("OK — G1: gender never guessed; booking asks once and requires it; a gated booking "
          "does not burn the one write or the cap")


def _v2_checks():
    """Google stack (PLAN section 8): Chirp 3 HD TTS, Gemini on Vertex with thinking
    minimised per model family, no OpenAI-only kwargs; the deferred cost table still
    prices an unknown (Gemini) model without crashing."""
    from test_clinic_agent import post_call
    seen = {}
    orig = (A.google.TTS, A.google.LLM)
    A.google.TTS = lambda **k: seen.update(tts=k) or "tts"
    A.google.LLM = lambda **k: seen.update(llm=k) or "llm"
    saved = os.environ.pop("GEMINI_MODEL", None)
    try:
        assert A._tts() == "tts" and seen["tts"]["voice_name"] == "en-US-Chirp3-HD-Kore"
        assert seen["tts"]["use_streaming"] is True
        assert A._llm() == "llm"
        k = seen["llm"]
        assert k["vertexai"] is True and k["model"] == "gemini-3.5-flash", k
        assert k["thinking_config"] == {"thinking_level": "minimal"}, k
        assert k["temperature"] <= 0.3, k
        assert not {"reasoning_effort", "prompt_cache_key", "parallel_tool_calls", "api_key"} & set(k), k
        os.environ["GEMINI_MODEL"] = "gemini-2.5-flash"
        A._llm()
        assert seen["llm"]["thinking_config"] == {"thinking_budget": 0}, seen["llm"]
    finally:
        A.google.TTS, A.google.LLM = orig
        os.environ.pop("GEMINI_MODEL", None)
        if saved is not None:
            os.environ["GEMINI_MODEL"] = saved
    base, _, _ = post_call.llm_cost([{"prompt": 1000, "cached": 0, "completion": 10}], "gemini-3.5-flash")
    assert base > 0, "unknown model prices at the fallback row"
    print("OK — Google stack: chirp_3 STT, Chirp 3 HD TTS, Gemini on Vertex with minimal thinking")


def _o30_checks():
    """Owner fixes 2026-09-30 after RM_GnouMDLc2CGS (the first v2 test call)."""
    nc = A.CONFIG["name_collector"]["general_prompt"]
    assert "say THEIR letters back" in nc and "never save a spelled answer silently" in nc, "R3c: echo a spelled answer"
    print("OK — O30: a spelled answer is read back before it is saved")
    # timeframe: a question back gets "this week, or next week?"; nothing past 40 days
    from datetime import datetime as _dt, timedelta as _td
    for n in ("booking", "reschedule"):
        p = next(s for s in A.CONFIG["states"] if s["name"] == n)["state_prompt"]
        assert "this week, or next week?" in p and "leave slot_search_from EMPTY" not in p, n
        assert (f"{A.MAX_BOOK_AHEAD_DAYS} days ahead" in p) == (n == "booking"), "the horizon is for new bookings only"
    assert 'os.getenv("MAX_BOOK_AHEAD_DAYS", "40")' in open(A.__file__).read(), "shipped default is 40 days"
    NS = types.SimpleNamespace
    ctx = NS(session=NS(userdata=A.CallState(), history=NS(items=[])))
    today = A.datetime.now(A.TZ).date()
    ok = "ge" + (today + _td(days=A.MAX_BOOK_AHEAD_DAYS)).isoformat()
    far = "ge" + (today + _td(days=A.MAX_BOOK_AHEAD_DAYS + 1)).isoformat()
    saved, refused = A._gate_and_save(ctx, "booking", {"slot_search_from": ok})
    assert saved == ["slot_search_from"] and not refused, (saved, refused)
    saved, refused = A._gate_and_save(ctx, "booking", {"slot_search_from": far,
                                                       "slot_search_specific_date": far[2:]})
    assert saved == [] and len(refused) == 2 and f"{A.MAX_BOOK_AHEAD_DAYS} days ahead" in refused[0], refused
    assert ctx.session.userdata.vars["slot_search_from"] == ok, "the refused date is not saved"
    saved, refused = A._gate_and_save(ctx, "reschedule", {"slot_search_from": far})
    assert saved == ["slot_search_from"] and not refused, "a reschedule stays near its appointment"
    print("OK — O30: 'what's available?' gets this-week-or-next; searches stop at 40 days")
    # days first, then the picked day's times, from the result
    st = A.CallState()
    def turn(offer_line, said):
        return [NS(type="message", role="assistant", text_content=offer_line),
                NS(type="message", role="user", text_content=said)]
    rest = [NS(type="message", role="user", text_content="Sugar Land"),
            NS(type="function_call", name="get-slots", call_id="o1", arguments="{}"),
            NS(type="function_call_output", call_id="o1", output=json.dumps(SLOTS10), is_error=False)]
    days = A._slots_offer(rest, st)
    assert days == OFFER10, days
    wed = "On Wednesday, December second, I have openings at one, one thirty, or two. Which time works for you?"
    assert A._day_times_offer(turn(days, "Wednesday works"), st) == wed
    assert A._day_times_offer(turn(wed, "hmm, what about the third?"), st).startswith("On Thursday, December third,")
    st.offer_line = days
    assert A._day_times_offer(turn(days, "the first one please"), st).startswith("On Tuesday, December first,")
    st.offer_line = days
    assert A._day_times_offer(turn(days, "the 15th"), st).startswith("On Tuesday, December fifteenth,"), \
        "a day in the result beyond the three named is still read from the result"
    st.offer_line = days
    st.offer_line = wed
    assert A._day_times_offer(turn(wed, "Wednesday"), st) is None, "the same day's times are not read twice"
    st.offer_line = days
    for said in ("Tuesday at ten, please.", "Wednesday 1 30", "Thursday in the morning", "any of them",
                 "One PM on Thursday December third. Book that one."):
        assert A._day_times_offer(turn(days, said), st) is None, said
    assert A._day_times_offer(turn("Something else.", "Wednesday"), st) is None, "only right after our offer"
    # lead time and horizon: nothing within two hours, nothing past 40 days (booking)
    now = _dt(2026, 9, 29, 15, 22, tzinfo=A.TZ)
    ok = lambda d, h=40: A._slot_bookable(d, h, now)
    assert not ok("Tuesday, September 29th at 3:30pm") and not ok("Tuesday, September 29th at 5:00pm")
    assert ok("Tuesday, September 29th at 5:30pm") and ok("Wednesday, September 30th at 9:00am")
    assert ok("Sunday, November 8th at 9:00am") and not ok("Monday, November 9th at 9:00am")
    assert ok("Monday, November 9th at 9:00am", None), "no horizon in reschedule"
    assert not ok("Tuesday, April 13th, 2027 at 9:30am") and ok("Tuesday, January 5th at 9:30am", None)
    assert ok("whenever"), "unparseable dates are kept"
    live = {"totalSlots": 3, "results": "success", "degraded": "false",
            "slots": [{"slotId": "a", "date": "x"}],
            "slotId1": "past", "date1": "Monday, January 5th, 2026 at 3:30pm",
            "slotId2": "far", "date2": "Monday, January 4th, 2027 at 9:00am",
            "slotId3": "good", "date3": "Friday, October 9th, 2026 at 9:00am"}
    out = json.loads(A._compress_slots(json.dumps(live), None, 40))
    if A.datetime.now(A.TZ).date() < _dt(2026, 10, 9).date() - _td(days=1):  # the fixture ages out on Oct 8
        assert (out["slotId1"], out["totalSlots"], out["slotId2"]) == ("good", 1, ""), out
    gone = json.loads(A._compress_slots(json.dumps({**live, "slotId3": "", "date3": ""}), None, 40))
    assert gone["results"] == "no_slots_found" and gone["totalSlots"] == 0, gone
    print("OK — O30: days first, then the picked day's times; no slot within 2 h or past 40 days")
    # a failure is said plainly; bookReason is never the caller's to-do
    b = next(s for s in A.CONFIG["states"] if s["name"] == "booking")["state_prompt"]
    assert "never an instruction to the caller" in b and "payment details" in b
    for n in ("cancel", "reschedule"):
        p = next(s for s in A.CONFIG["states"] if s["name"] == n)["state_prompt"]
        assert "can't reach the appointment records right now" in p, n
    # a caller who declines the message ends the call — no invented "message", no second goodbye
    st = A.CallState(); st.transfer_fallback = True
    def hist(*lines):
        return NS(session=NS(userdata=st, say=lambda *a, **k: None, history=NS(items=[
            NS(type="message", role=r, text_content=t) for r, t in lines])))
    e = next(t for t in A.CONFIG["general_tools"] if t.get("name") == "end_call")
    h, _ = A._make_handler(NS(state_name="general"), e)
    r = asyncio.run(h({}, hist(("assistant", "What message should I give the clinic?"),
                               ("user", "nothing thank you thank you"))))
    assert not r.startswith("REFUSED") and st.end_call_refusals == 0, r
    if st.hangup_task: st.hangup_task.cancel()
    st = A.CallState(); st.transfer_fallback = True
    r = asyncio.run(h({}, hist(("assistant", "What message should I give the clinic?"), ("user", "Hold on."))))
    assert r.startswith("REFUSED") and "never say a message exists" in r and "still get" not in r, r
    print("OK — O30: failures said plainly; a declined message ends the call cleanly")
    # P1.4: every state can answer a clinic question; P1.3: the private API _is_preemptive reads
    assert A.KB_STATES == {s["name"] for s in A.CONFIG["states"]}, A.KB_STATES ^ {s["name"] for s in A.CONFIG["states"]}
    from livekit.agents.voice.speech_handle import SpeechHandle
    assert isinstance(SpeechHandle.scheduled, property) and A._is_preemptive() is False
    print("OK — P1: clinic_info in every state; the preemptive-pass probe is on the pinned API")
    _p27_checks()


def _p27_checks():
    """P2.7 / P2.6 (RM_dmXYHyGQ7R2d): same-call reschedule, honest refusals, clinic
    questions answered, no invented messages, goodbye at the end of a sentence."""
    NS = types.SimpleNamespace
    st = A.CallState(); st.writes["book-appointment"] = '{"status":"success"}'
    st.book_attempts = 1; st.book_slots_tried.add("slot-a")
    assert A._alternate_slot_blocked(st, {"slot_id": "slot-b"}, "booking") == "the booking already succeeded"
    assert A._alternate_slot_blocked(st, {"slot_id": "slot-b"}, "reschedule") == "", "Q4: one more, to reschedule"
    assert A._alternate_slot_blocked(st, {"slot_id": "slot-a"}, "reschedule"), "never the slot already booked"
    st.book_attempts = 2
    assert "limit" in A._alternate_slot_blocked(st, {"slot_id": "slot-c"}, "reschedule"), "never a third"
    # the reschedule trusts a successful booking (Q3): no post-booking re-read
    r = next(s for s in A.CONFIG["states"] if s["name"] == "reschedule")["state_prompt"]
    assert "the booking system confirmed it" in r and "MANDATORY MECHANICAL SEQUENCE" not in r
    assert "locked in" not in r
    # no appointment-search prefetch once anything was written (exec 47219: 38 s after a cancel)
    st2 = A.CallState(); st2.vars.update({"first_name": "Maria", "last_name": "Lopez", "date_of_birth": "1920-01-01"})
    st2.writes["cancel-appointment"] = '{"cancellationResult":"success"}'
    A._prefetch("appointment-search", NS(session=NS(userdata=st2)))
    assert not st2.lookups, st2.lookups
    # clinic questions: a transfer is refused and pointed at clinic_info
    tcfg = next(t for s in A.CONFIG["states"] for t in (s.get("tools") or []) if t.get("type") == "transfer_call")
    h, _ = A._make_handler(NS(state_name="cancel"), tcfg)
    def ctx(*user, st=None):
        s = st or A.CallState(vars=dict(A.CONFIG["default_dynamic_variables"]))
        s.vars.update({"first_name": "Maria", "last_name": "Lopez", "name_status": "confirmed"})
        return NS(session=NS(userdata=s, say=lambda *a, **k: None, user_state="listening",
                             history=NS(items=[NS(type="message", role="user", text_content=u) for u in user])))
    r = asyncio.run(h({}, ctx("Okay. And what all is offered in the clinic?")))
    assert r.startswith("REFUSED") and "clinic_info" in r, r
    r = asyncio.run(h({}, ctx("What services do you offer? Actually just let me talk to a person.")))
    assert not r.startswith("REFUSED"), "asking for a person still reaches the fallback"
    # a question to us is not an office message; a real relay is
    s3 = A.CallState()
    saved, refused = A._gate_and_save(ctx("Can you list what clinic services are there?", st=s3), "general",
                                      {"message_for_office": "Caller wants a list of clinic services."})
    assert not saved and refused and "not a message" in refused[0], (saved, refused)
    saved, refused = A._gate_and_save(ctx("Can you ask the doctor to call me back about my stress test?", st=s3),
                                      "general", {"message_for_office": "Call back about stress test."})
    assert saved == ["message_for_office"] and not refused, (saved, refused)
    # the 09-30 goodbye: the decline is at the end of the sentence
    for said in ("Okay. Okay. Got it. Got it. Got it. Thank you. Thank you. That's it.",
                 "Nothing. Nothing. So no no not required to call me back."):
        assert A._DECLINE_RE.search(said) or A._DECLINE_ANY_RE.search(said), said
    assert not A._DECLINE_ANY_RE.search("Yes, my number is two eight one."), "a real answer is not a decline"
    _p2_checks()
    _egq_checks()
    print("OK — P2.7: reschedule may book once more (never a third, never the same slot); clinic "
          "questions answered; no invented messages; goodbyes caught at the sentence end; no re-read after a write")



def _p2_checks():
    """P2.1-P2.9 (owner-approved plan 2026-09-30)."""
    NS = types.SimpleNamespace
    from livekit.agents.llm import ChatContext as _CC, ChatMessage
    from livekit.agents import StopResponse
    # P2.3: the 17 real transcripts (8 exports + the streaming replay)
    KQ, GQ = "Which clinic works better for you, Katy or Sugarland?", "For the booking, is the patient male or female?"
    for q, h, c, k, r, cl in [
        (KQ, "In keywords,", 0.71, "clinic", None, True), (KQ, "Yeah. Katy.", 0.92, "clinic", None, False),
        (KQ, "80 works", 0.69, "clinic", "Katy works", False), (KQ, "8 0", 0.72, "clinic", "Katy", False),
        (KQ, "Yeah. Eighty.", 0.74, "clinic", "Yeah. Katy.", False), (KQ, "Sugar Land works.", 0.61, "clinic", None, False),
        (KQ, "Katy works.", 0.79, "clinic", None, False), (KQ, "hello", 0.70, "clinic", None, True),
        (KQ, "Which one is closer to Richmond?", 0.95, "clinic", None, False),
        (GQ, "Email.", 0.66, "gender", "Female.", False), (GQ, "Yeah. It's email.", 0.96, "gender", "Yeah. It's female.", False),
        (GQ, "Yeah. I told you it's female.", 0.99, "gender", None, False), (GQ, "I'm female", 0.9, "gender", None, False),
        (GQ, "Male.", 0.95, "gender", None, False), (GQ, "Mail.", 0.7, "gender", "Male.", False),
        (GQ, "Why do you need that?", 0.95, "gender", None, False),
        ("What's your date of birth?", "Eighty.", 0.7, None, None, False)]:
        got = A._interpret_answer(q, h, c)
        assert got[0] == k and got[1] == r and bool(got[2]) == cl, (h, got)
    # the hook: a rewrite reaches the committed message; no match -> one clarify, no model turn
    said = []
    st = A.CallState()
    ag = A.StateAgent("booking")
    sess = NS(userdata=st, say=lambda t, **k: said.append(t), agent_state="listening")
    orig = getattr(A.BaseStateAgent, "session", None)
    A.BaseStateAgent.session = property(lambda self: sess)
    try:
        def turn(asked, heard, conf=0.7):
            ctx = _CC.empty(); ctx.add_message(role="assistant", content=asked)
            msg = ChatMessage(role="user", content=[heard], transcript_confidence=conf)
            try:
                asyncio.run(ag.on_user_turn_completed(ctx, msg)); return msg.text_content, False
            except StopResponse:
                return msg.text_content, True
        assert turn(GQ, "Email.") == ("Female.", False)
        assert turn(KQ, "In keywords,") == ("In keywords,", True) and said[-1].startswith("Sorry — was that Katy")
        assert turn(KQ, "Words.") == ("Words.", False), "clarified once per question kind; then the model reads it"
        said.clear()
        turn("How may I help you today?", "Hey. I just wanted to book an appointment.")
        assert said == ["Sure."], said  # P2.9
        turn("Anything else?", "Can you reschedule that?")
        assert said == ["Sure."], "not again within 20 s"
        assert "Sure." in A._TOOL_LINES, "an acknowledgement does not hold the floor (W2)"
    finally:
        if orig is None:
            delattr(A.BaseStateAgent, "session")
        else:
            A.BaseStateAgent.session = orig
    # P2.4: closed answers commit fast; dates, numbers and spelled names get room
    assert A._endpointing_for(KQ) == A.EP_CLOSED and A._endpointing_for(GQ) == A.EP_CLOSED
    assert A._endpointing_for("It ends in eight three zero three, right?") == A.EP_CLOSED
    assert A._endpointing_for("What's your date of birth?") == A.EP_OPEN_DATA
    assert A._endpointing_for("Last name, L, O, P, E, Z, correct?") == A.EP_OPEN_DATA
    assert A._endpointing_for("What's the best number to call you back on?") == A.EP_OPEN_DATA
    assert A._endpointing_for("Okay.") == {}
    # P2.2: times, the phone readback, the time confirmation, the goodbye
    for said_t, want in (("four fifteen", (4, 15)), ("4:15", (4, 15)), ("4 15 works", (4, 15)), ("ten", (10, 0)),
                         ("nine thirty please", (9, 30)), ("two forty five", (2, 45)), ("four oh five", (4, 5)),
                         ("the second one", None)):
        assert A._caller_time(said_t) == want, (said_t, A._caller_time(said_t))
    st = A.CallState(); st.vars["phoneNumberLastFour"] = "8303"
    rest = [NS(type="function_call", name="patient-search", call_id="p1", arguments="{}"),
            NS(type="function_call_output", call_id="p1", output='{"patientSearchResult":"success"}', is_error=False)]
    line = A._phone_readback("verify", rest, st)
    assert line == "I found your record. The number on file ends in eight three zero three. Is that right?", line
    assert A._digits_read_aloud(line, "8303") and A._phone_readback("verify", rest, st) is None, "once"
    st = A.CallState(); st.vars.update({"gender": "female", "first_name": "Maria", "last_name": "Lopez",
                                         "date_of_birth": "1920-01-01"})
    srest = [NS(type="function_call", name="get-slots", call_id="s1", arguments="{}"),
             NS(type="function_call_output", call_id="s1", output=json.dumps(SLOTS10), is_error=False)]
    st.slot_times = {SLOTS10[f"slotId{i}"]: SLOTS10[f"date{i}"] for i in range(1, 11)}
    days = A._slots_offer(srest, st)
    tue = A._day_times_offer([NS(type="message", role="assistant", text_content=days),
                              NS(type="message", role="user", text_content="Tuesday")], st)
    conv = [NS(type="message", role="assistant", text_content=tue), NS(type="message", role="user", text_content="Ten, please.")]
    sess2 = NS(userdata=st, history=NS(items=[]))
    c = A._time_confirm(conv, st, sess2)
    assert c == "Tuesday, December first at ten. Shall I book that?" and st.vars["slot_id"] == "3aff860c", (c, st.vars.get("slot_id"))
    st.vars.pop("gender")
    assert A._time_confirm(conv, st, sess2) == A.GENDER_ASK and st.picked_slot[1] == "3aff860c", "gender first"
    # E1: the gender answer is saved (I6: the caller said it) and the time confirmed, no model turn
    st.vars.pop("slot_id")
    gconv = [NS(type="message", role="assistant", text_content=A.GENDER_ASK),
             NS(type="message", role="user", text_content="Female.")]
    sess2.history.items = gconv
    c = A._gender_then_confirm(gconv, st, sess2)
    assert c == "Tuesday, December first at ten. Shall I book that?" and st.vars["gender"] == "female" \
        and st.vars["slot_id"] == "3aff860c" and not st.picked_slot, (c, st.vars)
    st.picked_slot = ("ten", "3aff860c", st.offer_day_key)
    gconv[1] = NS(type="message", role="user", text_content="Why do you need that?")
    assert A._gender_then_confirm(gconv, st, sess2) is None, "not an answer: the model's"
    bye = [NS(type="message", role="assistant", text_content="Your visit is booked. Anything else?"),
           NS(type="message", role="user", text_content="Okay. Got it. Thank you. That's it.")]
    assert A._goodbye_turn(bye, A.CallState()) == A.GOODBYE_LINE
    bye[1].text_content = "Yes, can you tell me the address?"
    assert A._goodbye_turn(bye, A.CallState()) is None
    # P2.1: one request for save + tool; one write at a time; unchanged saves are no-ops
    st = A.CallState(); st.writes_inflight.add("book-appointment")
    ctxw = NS(session=NS(userdata=st, say=lambda *a, **k: None, history=NS(items=[]), current_agent=None))
    r = asyncio.run(A._http_tool(A._tool_cfg("cancel-appointment"), {}, ctxw))
    assert json.loads(r)["refused"] == "write_in_flight", r
    # P2.6b in code: after the reschedule's new booking, no re-read of the list
    st = A.CallState(); st.rebooked_in_reschedule = True
    ctxr = NS(session=NS(userdata=st, say=lambda *a, **k: None, history=NS(items=[]),
                         current_agent=NS(state_name="reschedule")))
    r = asyncio.run(A._http_tool(A._tool_cfg("appointment-search"), {}, ctxr))
    assert r.startswith("NOT RUN") and "cancel-appointment" in r, r
    # P2.8: the date rides last, and no year for this year
    assert not A.CONFIG["general_prompt"].startswith("# Date") and A.DATE_BLOCK.startswith("# Date")
    inst = A.StateAgent("booking").instructions
    assert inst.rstrip().endswith("never say the year when it is this year.") and "Restate dates with the year" not in inst
    print("OK — P2: answers read in context (17 real mishears), 'Sure.' once, endpointing per question, "
          "code-spoken readback/time/goodbye, one write at a time, date last")


def _egq_checks():
    """RM_egQgEbPpT6bP fixes (2026-09-30)."""
    NS = types.SimpleNamespace
    from livekit.agents.llm import FunctionCall, FunctionCallOutput
    # A1: an empty ONE-DAY search names the day and proves nothing about the clinic
    def _day(loc="913"):
        return [FunctionCall(call_id="d1", name="get-slots", arguments=json.dumps({"actorLocation": loc})),
                FunctionCallOutput(call_id="d1", name="get-slots", is_error=False, output=json.dumps(
                    {"totalSlots": 0, "results": "no_slots_found", "degraded": "false", "searchMode": "day"}))]
    st = A.CallState(); st.vars["slot_search_specific_date"] = "2026-10-06"
    line = A._empty_slots_offer(_day(), st)
    assert line == ("Nothing's open at Sugar Land on Tuesday, October sixth. "
                    "Shall I check the rest of that week?"), line
    line = A._empty_slots_offer(_day("744"), st)
    assert "either clinic" not in line and "next few weeks" not in line and not st.empty_clinics, line
    # B1: a second cancel is refused with a SAVED office note and a line that says so
    st = A.CallState()
    st.vars["appointments"] = [{"id": "a2", "datetime": "October 29th, 2026 at 4:00pm"}]
    st.writes["cancel-appointment"] = '{"cancellationResult":"success"}'
    ctx = NS(session=NS(userdata=st, say=lambda *a, **k: None, history=NS(items=[]),
                        current_agent=NS(state_name="cancel")))
    r = json.loads(asyncio.run(A._http_tool(A._tool_cfg("cancel-appointment"), {"appointment_id": "a2"}, ctx)))
    assert r["refused"] == "one_cancel_per_call" and "cancel your appointment on October 29th at 4:00pm." in r["message"], r
    assert "October 29th at 4:00pm" in st.vars["message_for_office"], st.vars
    # D1: an agent that is handing off says nothing
    ag = A.StateAgent("identity")
    orig = getattr(A.BaseStateAgent, "session", None)
    A.BaseStateAgent.session = property(lambda self: NS(current_agent=object(), userdata=A.CallState()))
    try:
        assert asyncio.run(ag.llm_node(None, [], None)) is None
    finally:
        if orig is None:
            delattr(A.BaseStateAgent, "session")
        else:
            A.BaseStateAgent.session = orig
    # G1: a caller who speaks over the goodbye keeps the call; a VAD blip does not
    async def hang(user_state, text_at_offset):
        st = A.CallState(); st.ending = True
        sess = NS(userdata=st, user_state=user_state)
        async def playout():
            if text_at_offset is not None:
                st.user_text_at = time.monotonic() + text_at_offset
        st.user_spoke_at = time.monotonic()
        A.HANGUP_GRACE_S, A_grace = 0.01, A.HANGUP_GRACE_S
        watch, A.attach_idle_watchdog = A.attach_idle_watchdog, lambda *a: None
        try:
            await A._hangup(NS(session=sess, wait_for_playout=playout))
        finally:
            A.HANGUP_GRACE_S, A.attach_idle_watchdog = A_grace, watch
        return st.ending
    assert asyncio.run(hang("speaking", 0.0)) is False, "words over the goodbye: stay"
    # A3: the reschedule names the appointment booked this call; A2: no search before a pick
    M = lambda role, t: NS(type="message", role=role, text_content=t)
    appts = [{"id": "a1", "datetime": "October 5th, 2026 at 3:30pm"},
             {"id": "a2", "datetime": "October 29th, 2026 at 4:00pm", "clinic": "Sugarland", "clinicCode": "913"},
             {"id": "a3", "datetime": "March 15th, 2027 at 9:00am"}]
    st = A.CallState(); st.booked_this_call = "Thursday, October 29th at 4:00pm"
    rest = [M("user", "Can you reschedule to some earlier date on the same week?"),
            FunctionCall(call_id="s1", name="appointment-search", arguments="{}"),
            FunctionCallOutput(call_id="s1", name="appointment-search", is_error=False,
                               output=json.dumps({"search_status": "success", "appointments": appts}))]
    line = A._own_booking_offer("reschedule", rest, st)
    assert line == "Is it the October twenty-ninth appointment at four, the one you just booked?", line
    assert A._own_booking_offer("reschedule", rest, st) is None, "said once"
    st2 = A.CallState(); st2.booked_this_call = st.booked_this_call
    rest[0] = M("user", "I want to move my March appointment")
    assert A._own_booking_offer("reschedule", rest, st2) is None, "the caller named another one"
    st = A.CallState(); st.vars["appointments"] = appts
    hist = [M("assistant", "You have October fifth, October twenty ninth, and March fifteenth. Which appointment?"),
            M("user", "No. No. I meant October sixth.")]
    ctx = NS(session=NS(userdata=st, history=NS(items=hist), current_agent=NS(state_name="reschedule")))
    assert A._reschedule_pick_missing(ctx, st), "no appointment on the 6th: pick first"
    hist += [M("assistant", "Is it the October twenty-ninth appointment at four, the one you just booked?"),
             M("user", "Yeah.")]
    assert not A._reschedule_pick_missing(ctx, st), "a yes to the readback is a pick"
    ctx.session.current_agent = NS(state_name="booking")
    hist[1:] = [M("user", "October sixth")]
    assert not A._reschedule_pick_missing(ctx, st), "booking is not gated"
    # A4: the same-week rule rides in the reschedule prompt only
    assert "MONDAY of that appointment's week" in A.StateAgent("reschedule").instructions
    assert "MONDAY of that appointment's week" not in A.StateAgent("booking").instructions
    # A5: the other clinic's search goes out with ITS location, once
    sent = []
    async def fake_call(cfg, args, context, prefetch=False, var_over=None):
        sent.append((args["actorLocation"], var_over)); return "{}"
    orig_call, A._http_call = A._http_call, fake_call
    try:
        st = A.CallState(); st.vars.update({"desired_appointment_location": "913", "patient_type": "F/U",
                                            "first_name": "M", "last_name": "L", "date_of_birth": "1920-01-01",
                                            "slot_search_from": "ge2026-10-05", "appointments": appts})
        ctx = NS(session=NS(userdata=st, history=NS(items=[]), current_agent=NS(state_name="booking")))
        async def go():
            A._prefetch_alt_slots(ctx, "744"); A._prefetch_alt_slots(ctx, "744")
            await st.slots_prefetch[1]
        ctx.session.current_agent = NS(state_name="cancel")  # clinic known from the list
        asyncio.run(go())
    finally:
        A._http_call = orig_call
    assert sent == [("744", {"desired_appointment_location": "744"})], sent
    assert st.slots_prefetch[0].startswith("744|ge2026-10-05|F/U") and st.vars["desired_appointment_location"] == "913"
    # B3: a staff-managed appointment is the office's — refused, noted, one line
    st = A.CallState()
    st.vars["appointments"] = [{"id": "s1", "datetime": "October 5th, 2026 at 3:30pm", "staffManaged": "yes"},
                               {"id": "s2", "datetime": "March 15th, 2027 at 9:00am", "staffManaged": "no"}]
    hist = [M("assistant", "October fifth at three thirty. Should I cancel it?"), M("user", "Yeah.")]
    ctx = NS(session=NS(userdata=st, history=NS(items=hist), current_agent=NS(state_name="cancel")))
    saved, refused = A._gate_and_save(ctx, "cancel", {"appointment_id": "s1"})
    assert not saved and "managed by our office staff" in refused[0] and "left them a note to cancel it" in refused[0]
    assert "staff-managed appointment on October 5th at 3:30pm" in st.vars["message_for_office"]
    ctx.session.current_agent = NS(state_name="reschedule")
    assert A._staff_line(st, A._picked_appts(ctx, st), "reschedule").endswith("note to move it.")
    assert A._staff_line(st, ["s2"], "cancel") == ""
    # B2: the one-per-call rule is said up front
    assert "I can cancel one today and leave a note for the office" in A.StateAgent("cancel").instructions
    # B4: a saved note reaches the office email, whatever the call was about
    from test_clinic_agent import post_call as P
    r = P._office_note_route({"call_type": "appointment"}, {"message_for_office": "Also cancel Oct 29"})
    assert r == {"call_type": "general", "reason": "Office note: Also cancel Oct 29"}, r
    # B1 in code: after the one cancel, another asked for is noted by code, never promised by the model
    st = A.CallState(); st.writes["cancel-appointment"] = '{"cancellationResult":"success"}'
    st.vars["appointments"] = [{"id": "b", "datetime": "October 21st, 2026 at 9:30am"}]
    line = A._second_cancel_note("cancel", [M("user", "And the October twenty-first one too.")], st)
    assert line.endswith("cancel your appointment on October 21st at 9:30am. Anything else?"), line
    assert "October 21st at 9:30am" in st.vars["message_for_office"]
    for said in ("Okay, thank you too.", "No, that's all."):
        assert A._second_cancel_note("cancel", [M("user", said)], A.CallState(
            writes={"cancel-appointment": "success"}, vars={"appointments": st.vars["appointments"]})) is None, said
    assert A._second_cancel_note("cancel", [M("user", "Yes, the other one too.")], A.CallState(
        writes={"cancel-appointment": "success"}, vars={"appointments": st.vars["appointments"]}))
    # C1: the caller's spelled letters are read back from code; a trailing word is never letters
    for heard, want in (("No. It's l o v e z.", ("LOVEZ", "")), ("L o p e, Reed.", ("LOPE", "reed")),
                        ("L o p e zed.", ("LOPEZ", "")), ("Lopez, L-O-P-E-Z", ("LOPEZ", "")),
                        ("It's Maria Lopez.", None), ("Yeah.", None)):
        assert A._spelled_letters(heard) == want, (heard, A._spelled_letters(heard))
    st = A.CallState()
    conv = [M("assistant", "Last name, L, O, P, E, Z, correct?"), M("user", "No. It's l o v e z.")]
    assert A._spelled_echo(conv, st) == "Last name, L, O, V, E, Z, correct?"
    assert A._spelled_echo(conv, st) is None, "once"
    conv = [M("assistant", "Please say the last name one letter at a time, slowly."), M("user", "L o p e, Reed.")]
    assert A._spelled_echo(conv, st) == "Last name, L, O, P, E — and the last letter?"
    conv = [M("assistant", "Last name, L, O, P, E, Z, correct?"), M("user", "Yes, L O P E Z.")]
    assert A._spelled_echo(conv, A.CallState()) is None, "the same letters: the model confirms"
    conv = [M("assistant", "Can I have your first and last name?"), M("user", "M A R I A")]
    assert A._spelled_echo(conv, A.CallState()) is None, "which name is unclear"
    # C2: 'spell my last name' is answered with the saved letters
    st = A.CallState(); st.vars["last_name"] = "Lopez"
    for ask in ("Can you spell out my last name?", "No. No. Uh, I want you to spell it out by letter by letter."):
        assert A._spell_back([M("user", ask)], st) == "L, O, P, E, Z. Is that right?", ask
    assert A._spell_back([M("user", "No. You can spell it out.")], st) is None
    # D2: the visit-type question is marked once asked, and the rule rides in every state
    for q in ("You want to make a follow up appointment, or are you a new patient?",
              "Is this a follow up visit?", "Have you seen Dr. Doe before?", "Are you a new patient?"):
        assert A._VISIT_Q_RE.search(q), q
    assert "Visit type is asked once" in A.StateAgent("verify").instructions
    # F1: "both" is an answer; F2: an overview, never "which location?"
    assert A._interpret_answer("Katy and Sugar Land clinics offer primary care. Which location?",
                               "Both.", 0.7) == ("clinic", None, None)
    assert "never \"which location?\"" in A._clinic_info_tool().info.raw_schema["description"]
    # G2: every goodbye the prompts ask for is the code's line
    assert 'say "Goodbye."' not in json.dumps(A.CONFIG).replace('\\"', '"')
    # TE (LK): the MRN rides in transcript_with_tool_calls; both receivers are posted, one failing
    from livekit.agents.llm import ChatMessage as _CM
    hist = NS(history=NS(items=[
        _CM(role="user", content=["Hi, it's Maria Lopez."]),
        FunctionCall(call_id="p1", name="patient-search", arguments='{"first_name":"Maria"}'),
        FunctionCallOutput(call_id="p1", name="patient-search", is_error=False,
                           output=json.dumps({"patientSearchResult": "success", "mrn": "12345"}))]))
    tw = P._tool_transcript(hist)
    res = [x for x in tw if x["role"] == "tool_call_result"]
    assert len(res) == 1 and json.loads(res[0]["content"])["mrn"] == "12345" and tw[0]["role"] == "user", tw
    posted = []
    class _Resp:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
    class _Sess:
        def __init__(self, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, url, **k):
            posted.append(url)
            if "email" in url:
                raise OSError("receiver down")
            return _Resp()
    orig_sess, P.aiohttp.ClientSession = P.aiohttp.ClientSession, _Sess
    os.environ["POSTCALL_WEBHOOK_URL"], os.environ["POSTCALL_TE_WEBHOOK_URL"] = "http://x/email", "http://x/te-lk"
    try:
        asyncio.run(P._post_all({"call": {}}, {"webhook_url": ""}))
    finally:
        P.aiohttp.ClientSession = orig_sess
        os.environ.pop("POSTCALL_WEBHOOK_URL"); os.environ.pop("POSTCALL_TE_WEBHOOK_URL")
    assert posted == ["http://x/email", "http://x/te-lk"], posted
    print("OK — RM_egQg: day search names the day; one cancel + a saved note; no reply while handing off; "
          "no hang-up over the caller")



def _memory_checks():
    """Repeat-caller memory: the lookup is signed and posts to .../calls/recent, [] on any
    failure; the model sees a past call only after the caller's own name + DOB match it."""
    from livekit.agents.llm import ChatContext as _CC
    from test_clinic_agent import post_call as P
    posted, replies = [], []

    class _Resp:
        def __init__(self, s, b): self.status, self._b = s, b
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self): return self._b

    class _Sess:
        def __init__(self, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, url, data=None, headers=None):
            posted.append((url, data, headers))
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return _Resp(*r)
    call = {"startTime": "2026-10-26T15:00:00.000Z", "callerName": "Maria Lopez",
            "callerDob": "1950-02-03", "topic": "refill", "summary": "Asked for a lisinopril refill."}
    orig = P.aiohttp.ClientSession
    P.aiohttp.ClientSession = _Sess
    try:
        assert asyncio.run(P.recent_calls("+12135550100")) == [], "off without its env"
        os.environ.update(AGENT_NAME="omni-ai", INGEST_URL="http://x/ingest/livekit/calls",
                          INGEST_SECRET="s3cret")
        replies.append((200, {"data": {"calls": [call]}}))
        assert asyncio.run(P.recent_calls("+12135550100")) == [call]
        url, body, h = posted[0]
        assert url == "http://x/ingest/livekit/calls/recent", url
        assert json.loads(body) == {"agentName": "omni-ai", "fromNumber": "+12135550100"}
        assert h == P.ingest_headers("s3cret", body, ts=h["x-ingest-timestamp"]), "signed like the push"
        replies[:] = [(403, {}), OSError("down")]
        assert asyncio.run(P.recent_calls("+1")) == [] and asyncio.run(P.recent_calls("+1")) == []
        assert asyncio.run(P.recent_calls("")) == [] and len(posted) == 3, "web call: no lookup"
    finally:
        P.aiohttp.ClientSession = orig
        for k in ("AGENT_NAME", "INGEST_URL", "INGEST_SECRET"):
            os.environ.pop(k, None)

    jose = {**call, "callerName": "Jose Lopez", "callerDob": "1948-05-05"}
    st = A.CallState()
    seen = {}

    class _FakeLLMDefault:
        @staticmethod
        def llm_node(self, ctx, tools, ms):
            seen["ctx"] = ctx
            async def gen():
                return
                yield
            return gen()

    async def _blocks():
        ctx = _CC.empty()
        ctx.add_message(role="user", content="I called yesterday")
        async for _ in await A.StateAgent("verify").llm_node(ctx, [], None):
            pass
        return [i.text_content for i in seen["ctx"].items
                if getattr(i, "role", "") == "system" and "PREVIOUS CALLS" in (i.text_content or "")]

    async def _gate():
        st.prior_task = asyncio.ensure_future(asyncio.sleep(0, result=[call, jose]))
        st.vars.update(first_name="Maria", last_name="Lopez", date_of_birth="1950-02-03")
        assert A._prior_calls(st) == [], "lookup still running: nothing, no wait"
        await st.prior_task
        assert A._prior_calls(st) == [call], "Maria's own call, not Jose's"
        assert len(await _blocks()) == 1 and st.prior_logged
        for k, v in (("date_of_birth", "1950-02-04"), ("first_name", "Ana"), ("date_of_birth", "")):
            st.vars.update(first_name="Maria", date_of_birth="1950-02-03")
            st.vars[k] = v
            assert A._prior_calls(st) == [] and await _blocks() == [], f"{k}={v!r} opens nothing"
        bad = A.CallState(vars={"first_name": "Maria", "date_of_birth": "1950-02-03"})
        bad.prior_task = asyncio.ensure_future(asyncio.sleep(1))
        bad.prior_task.cancel()
        try:
            await bad.prior_task
        except asyncio.CancelledError:
            pass
        assert A._prior_calls(bad) == []
    _orig_default, _orig_session = A.Agent.default, getattr(A.BaseStateAgent, "session", None)
    A.Agent.default = _FakeLLMDefault
    A.BaseStateAgent.session = property(lambda self: types.SimpleNamespace(userdata=st))
    try:
        asyncio.run(_gate())
    finally:
        A.Agent.default = _orig_default
        if _orig_session is not None:
            A.BaseStateAgent.session = _orig_session
    now = A.datetime(2026, 10, 27, 9, 0, tzinfo=A.TZ)
    assert A._prior_line(call, now) == "yesterday (refill): Asked for a lisinopril refill.", \
        A._prior_line(call, now)
    assert A._prior_line({"startTime": "x"}, now) == "recently (call): no summary"
    print("OK — memory: recent calls looked up signed, [] on failure; shown only after the caller's own name + DOB match")


def _ingest_checks():
    """Website push: Retell-shaped call + record + audio, signed the way the backend
    verifies (hex HMAC of f"{ts}." + body), retried on 5xx, off without its env."""
    import hashlib, hmac, tempfile
    from livekit.agents.llm import ChatMessage as _CM, FunctionCall as _FC, FunctionCallOutput as _FCO
    from test_clinic_agent import post_call as P
    hist = types.SimpleNamespace(items=[
        _CM(role="assistant", content=["Thanks for calling."]),
        _CM(role="user", content=["It's Maria Lopez."]),
        _FC(call_id="p1", name="patient-search", arguments="{}"),
        _FCO(call_id="p1", name="patient-search", is_error=False,
             output=json.dumps([{"patientSearchResult": "success", "mrn": "12345"}]))])
    sess = types.SimpleNamespace(history=hist)
    st = A.CallState(); st.from_number, st.to_number = "+12135550100", "+15550107878"
    st.disconnection_reason = "user_hangup"
    with tempfile.NamedTemporaryFile(suffix=".ogg") as f:
        f.write(b"OggS-fake"); f.flush()
        report = types.SimpleNamespace(room_id="RM_abc123", room="call-x", started_at=1000.0,
                                       timestamp=1121.5, audio_recording_path=f.name,
                                       to_dict=lambda: {"chat_history": {}})
        os.environ["AGENT_NAME"] = "omni-ai"
        p = P.ingest_payload(report, sess, st, {"call_summary": "Booked."}, {"cost": 1}, ["line"])
        c = p["call"]
        assert (p["agentName"], p["roomSid"]) == ("omni-ai", "RM_abc123"), p
        assert (c["start_timestamp"], c["end_timestamp"], c["duration_ms"]) == (1000000, 1121500, 121500), c
        assert [t["role"] for t in c["transcript_object"]] == ["agent", "user"], c["transcript_object"]
        assert c["collected_dynamic_variables"]["mrn"] == "12345", "MRN from the found chart"
        assert c["disconnection_reason"] == "user_hangup" and c["call_analysis"]["call_summary"] == "Booked."
        assert p["audio"] == {"contentType": "audio/ogg", "base64": "T2dnUy1mYWtl"}, p.get("audio")
        assert p["record"]["logs"] == ["line"] and p["record"]["cost"] == {"cost": 1}
        assert p["record"]["transcript_with_tool_calls"][2]["role"] == "tool_call_invocation"
        st.vars["chart_confirmed"] = "no"
        assert "mrn" not in P.ingest_payload(report, sess, st, None, None, [])["call"]["collected_dynamic_variables"], \
            "a chart the caller rejected is not theirs"
        st.vars.pop("chart_confirmed")
        h = P.ingest_headers("s3cret", b'{"a":1}', ts="1761000000")
        assert h["x-ingest-signature"] == hmac.new(b"s3cret", b'1761000000.{"a":1}', hashlib.sha256).hexdigest()
        statuses, posted = [503, 201], []

        class _Resp:
            def __init__(self, s): self.status = s
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class _Sess:
            def __init__(self, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def post(self, url, data=None, headers=None):
                posted.append((url, headers)); return _Resp(statuses.pop(0))
        orig = (P.aiohttp.ClientSession, P.asyncio.sleep)
        async def _nosleep(s): pass
        P.aiohttp.ClientSession, P.asyncio.sleep = _Sess, _nosleep
        try:
            asyncio.run(P.ingest(report, sess, st, None, None, []))
            assert posted == [], "off without INGEST_URL / INGEST_SECRET"
            os.environ["INGEST_URL"], os.environ["INGEST_SECRET"] = "http://x/ingest/livekit/calls", "s3cret"
            asyncio.run(P.ingest(report, sess, st, None, None, []))
            assert len(posted) == 2 and statuses == [], "503 retried, 201 final"
            assert posted[0][1]["x-ingest-signature"] != "" and posted[0][0].endswith("/calls")
            statuses[:] = [400, 201]; posted.clear()
            asyncio.run(P.ingest(report, sess, st, None, None, []))
            assert len(posted) == 1, "a 4xx is final, never retried"
        finally:
            P.aiohttp.ClientSession, P.asyncio.sleep = orig
            for k in ("AGENT_NAME", "INGEST_URL", "INGEST_SECRET"):
                os.environ.pop(k, None)
    log = P.CallLog(cap=2)
    for i in range(3):
        log.emit(logging.LogRecord("test-clinic-agent", logging.INFO, "", 0, "m%d", (i,), None))
    assert len(log.lines) == 2 and log.lines[0].endswith("test-clinic-agent: m0"), log.lines
    print("OK — website push: Retell-shaped call + record + audio, signed, 5xx retried, off without env")


if __name__ == "__main__":
    main()
