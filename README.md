# Echo.ai — Multi-Tenant, Multi-Clinic Multilingual Voice AI Platform

**One shared AI voice receptionist orchestrator, serving many independent clinics.**

Echo.ai is a multilingual AI-powered virtual front desk built on **Google Cloud** and **LiveKit**. It automates patient intake, appointment booking, rescheduling, cancellation, office message-taking, and clinic-grounded Q&A directly against isolated **Google Cloud Healthcare API (FHIR R4)** stores—backed by a centralized management dashboard.

---

## Google Tech Stack

| Category | Google Technology | Role in Echo.ai |
|---|---|---|
| **Conversational LLM** | **Vertex AI — Gemini (`gemini-3.5-flash`)** | Drives the shared 10-state receptionist orchestrator, intent routing, tool calling, and multilingual dialogue |
| **Speech-to-Text** | **Google Cloud Speech-to-Text (`chirp_3`)** | Low-latency multilingual voice transcription tuned for short clinical answers, names, and dates of birth |
| **Text-to-Speech** | **Google Cloud Text-to-Speech (Chirp 3 HD)** | Streaming, natural-sounding multilingual voice synthesis |
| **EHR / Clinical Data** | **Google Cloud Healthcare API (FHIR R4)** | Standards-based EHR backend (`Patient`, `Organization`, `Location`, `Practitioner`, `Schedule`, `Slot`, `Appointment`, `Communication`) with versioned transaction bundles (`ifMatch`) to prevent double-booking |
| **Clinic Knowledge Base** | **Gemini API File Search** | Isolated, per-clinic grounded RAG stores for FAQs, consultation fees, doctor bios, directions, and policies |
| **Tenant Configuration** | **Google Cloud Firestore** | Stores per-clinic tenant profiles, onboarding provisioning status, call briefs, and escalation alerts |
| **Secrets Management** | **Google Cloud Secret Manager** | Securely stores per-clinic EHR and integration credential references |
| **Hosting & Runtime** | **Google Cloud Run** | Keyless serverless deployment for the FastAPI backend and multi-tenant management dashboard |
| **Authentication** | **Google Cloud IAM & ADC** | Keyless Application Default Credentials for local development and Cloud Run IAM in production |
| **Frontend Design** | **Google Stitch** | UI/UX design for the centralized multi-tenant clinic dashboard and onboarding flows |

**Additional Platform Infrastructure:**
- **LiveKit Agents & LiveKit Cloud (WebRTC + SIP):** Real-time audio transport, Silero VAD, turn detection, web calling, and telephony routing.
- **FastAPI:** Dashboard backend, FHIR proxy, tenant APIs, and LiveKit token minting.

---

## Architecture Highlights

- **One Agent, Many Clinics:** Fixed platform-wide safety, consent, PII verification, and booking gates paired with dynamic per-clinic context (identity, greeting, languages, locations, doctors, hours).
- **Strict Tenant Isolation:** Every session is bound to its clinic via pre-call routing metadata (Web Call URL or LiveKit SIP)—never inferred from caller speech—scoping all FHIR reads/writes and knowledge retrieval to that clinic alone.
- **Atomic FHIR Booking:** Slot reservation and appointment creation run inside a single FHIR R4 transaction bundle using `ifMatch` version checks so two callers can never double-book the same slot.
- **Centralized Clinic Dashboard:** Real-time visibility into appointments, upcoming FHIR slot availability, recent patients, office messages, call briefs, escalations, and clinic onboarding.

---

## Project Layout

```text
test_clinic_agent/   Shared 10-state voice orchestrator, FHIR R4 EHR backend (ehr.py), post-call handler, config & KB
dashboard/           FastAPI server (main.py) + clinic EHR dashboard UI (index.html)
scripts/             seed.py (re-runnable FHIR clinic/slots/patients seeder), smoke_fhir.py (live FHIR check)
tests/               Offline unit tests (test_agent, test_ehr, test_dashboard) + Gemini scenario suite (test_scenarios)
```

---

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env    # configure GCP project, FHIR store, Gemini API key, and LiveKit credentials
```

### Google Cloud Prerequisites
1. Enable **Cloud Healthcare**, **Speech-to-Text**, **Text-to-Speech**, **Vertex AI**, **Firestore**, **Secret Manager**, and **Cloud Run** on your GCP project.
2. Authenticate locally with Application Default Credentials (no JSON key required):
   ```bash
   gcloud auth application-default login
   gcloud auth application-default set-quota-project <YOUR_GCP_PROJECT_ID>
   ```
3. Create a Healthcare dataset and an **R4 FHIR store** with versioning, referential integrity, and `enableUpdateCreate` enabled.

---

## Run

Run all commands from the `echo.ai/` directory:

```bash
# Offline checks
.venv/bin/python -m tests.test_agent
.venv/bin/python -m tests.test_ehr
.venv/bin/python -m tests.test_dashboard
.venv/bin/python -m scripts.seed --dry-run

# Live FHIR & Gemini verification
.venv/bin/python -m scripts.seed
.venv/bin/python -m scripts.smoke_fhir
.venv/bin/python -m tests.test_scenarios

# Run voice agent & dashboard locally
.venv/bin/python -m test_clinic_agent.agent download-files
.venv/bin/python -m test_clinic_agent.agent console
.venv/bin/uvicorn dashboard.main:app --host 127.0.0.1 --port 8080
```
