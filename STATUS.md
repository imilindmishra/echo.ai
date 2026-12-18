# echo.ai status

Last updated 2026-12-18. The full plan is in `../PLAN.md`; setup and run
commands are in `README.md`.

## Done

All of this is checked offline only. Nothing has run against Google, the FHIR
store or LiveKit.

- **Agent** (`test_clinic_agent/`): the reference receptionist, renamed to Test
  Clinic, with the same states, rules and gates.
  - Google speech-to-text, text-to-speech and Gemini replace OpenAI and Deepgram.
  - Call forwarding removed: a caller who asks for a person leaves a message and
    a callback number.
  - All of the reference clinic's URLs, phone numbers, agent IDs and real
    names removed.
  - The texted-name fallback removed (Google has no SMS API).
- **EHR layer** (`test_clinic_agent/ehr.py`): patient search, appointment
  search, slot search, booking and cancelling on the FHIR store. Booking can't
  double-book a slot. Office messages are saved at call end.
- **Seed script** (`scripts/seed.py`): clinic, two locations, doctor, 45 days
  of slots, 5 sample patients, 4 appointments, 3 messages. Safe to re-run.
- **Live check script** (`scripts/smoke_fhir.py`): books, double-books and
  cancels against the real store. Written, not run.
- **Dashboard** (`dashboard/`): built to the mockup and checked visually
  against fake data.
- **Tests:** config tests pass; 15 EHR tests pass; 7 dashboard tests pass; 29
  conversation scenarios written but not run (they need Gemini).

## Left to do

In order. Each needs something from you first (next section).

1. **Gemini test run.** Run the 29 conversation scenarios against Gemini. If
   most pass, keep this agent; if Gemini struggles with its tool calls, fall
   back to a smaller agent on the same prompts. Tune the Gemini model and
   settings here.
2. **Set up the FHIR store.** Create the dataset and store, run the seed script,
   then run the live check script.
3. **Check Google speech on short answers.** Make sure "yes", "Katy", "Sugar
   Land", a date of birth and a spelled name come through.
4. **First real call.** Talk to the agent in the terminal and book an
   appointment that shows up on the dashboard.
5. **Deploy to LiveKit** as a new agent and test it from the browser console.
6. **Later, if wanted:** dashboard sign-in and hosting, staff booking from the
   dashboard, a phone number, post-call summaries.

## Needed from you

- [ ] **A Google Cloud project with billing on.** `project-cc7ac0aa-6be9-4f6e-9a1`
  already has billing, Vertex AI and Text-to-Speech, so it is the easiest pick.
- [ ] **Two more APIs enabled on it:** Cloud Healthcare and Speech-to-Text.
- [ ] **One service-account key file** with these roles:
  - Healthcare FHIR Resource Editor
  - access to Speech-to-Text, Text-to-Speech and Vertex AI

  Save it in this folder as `service-account.json`; it is already kept out of
  git and the Docker image.
- [ ] **Permission for me to create the FHIR store** in that project, or create
  it yourself: an R4 store with versioning on and "update create" enabled.
- [ ] **The LiveKit project to deploy to**, with its URL, API key and secret.
- [ ] **Optional:** real placeholder clinic details if you don't want the
  defaults (address, phone, doctor name, hours).

Step 1 needs only the project and the key.
