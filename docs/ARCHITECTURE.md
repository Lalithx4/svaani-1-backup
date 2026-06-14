# AI Medical Scribe — Production Architecture

> **Founding principle:** the AI is a **faithful scribe, not a clinical
> decision-maker**. It transcribes, cleans, and *structures only what was actually
> said*. It never invents symptoms, never suggests treatments, and **never authors
> prescriptions**. Its sole intelligence add-on is a *non-authoritative* risk-marker
> layer that flags indications already present in the conversation for the doctor.

---

## 0. The core problem — why `Audio → STT → LLM → Structured Output` is insufficient

The naïve pipeline is unsafe and lossy for hospital use. Each weakness below maps to
a concrete mechanism in this design.

| # | Weakness of the naïve flow | Our mechanism |
|---|---|---|
| 1 | **LLM over-reach** — even structuring (not "creating") can infer beyond what was said | **Grounding + provenance + verification** ([`validation/grounding.py`](../app/validation/grounding.py)): every field cites a transcript span; ungrounded items dropped/flagged |
| 2 | **Silent STT errors** propagate misheard drugs/numbers | Dedicated **clean stage** + **confidence gating** ([`pipeline/clean.py`](../app/pipeline/clean.py), [`validation/confidence.py`](../app/validation/confidence.py)) |
| 3 | **No speaker attribution** | **Sarvam Batch-API diarization** → `TranscriptSegment.speaker` (real-time/stream are unlabeled; batch gives doctor/patient labels) |
| 4 | **No human-in-the-loop** | **Review state machine** ([`schemas/session.py`](../app/schemas/session.py)); only FINALIZED is exportable |
| 5 | **No traceable intermediate** | **Grounded extraction JSON** sits between transcript and note |
| 6 | **No risk surfacing** | **Risk markers / score** ([`pipeline/risk.py`](../app/pipeline/risk.py)) with evidence spans |
| 7 | **Fixed format** | **Dynamic template engine** ([`templates/`](../app/templates/)) |
| 8 | **Multilingual/code-mix loss** | Per-segment language + confidence from Sarvam; clean stage preserves meaning |
| 9 | **No partial/correction mgmt** | WebSocket partial/final + correction merge ([`audio/ws.py`](../app/audio/ws.py)) |
| 10 | **PHI exposure** | Redaction, field encryption, regional Vertex, RBAC, audit ([`security/`](../app/security/)) |
| 11 | **No failure handling** | Escalation state; bounded retries; no silent blanks |
| 12 | **No provenance/confidence** | `Provenance{span_ids, confidence, grounded}` on every item |

**Removed by design:** AI-authored prescriptions. **"Safe validation" = "only what was
mentioned"**, enforced mechanically by grounding — *not* AI dosage/interaction generation.

---

## 1. Executive summary

Karaionyx converts a doctor–patient conversation into a reviewable, auditable clinical
record while guaranteeing the AI adds no clinical content of its own. Audio streams over
a WebSocket to **Sarvam V3** (`saaras:v3`, multilingual ASR → English). Speaker
diarization (doctor/patient) comes from Sarvam's **Batch API** at end-of-consult; the
live real-time/streaming path gives an immediate but unlabeled transcript. A
staged pipeline then produces five artifacts — raw transcript, clean transcript, grounded
clinical-extraction JSON, a **template-driven** consultation note, and a non-authoritative
risk-marker layer. **Gemini on Vertex AI** performs the language understanding under
*controlled generation* so its output validates against our Pydantic schemas; a grounding
gate then proves every field traces to a real utterance. A doctor reviews, edits, approves,
and signs; only then can the record be exported (PDF/JSON) or pushed to an EHR.

The design is greenfield Python/FastAPI, structured as a modular monolith with clean
module seams so any stage can later become its own service.

---

## 2. Recommended architecture diagram

```mermaid
flowchart TD
    MIC["🎤 Browser mic"] -->|WSS binary PCM| WS["FastAPI WebSocket ingest<br/>chunk · buffer · backpressure"]
    WS --> STT["Sarvam V3 STT + diarization"]
    STT --> O1["Output 1: RAW transcript<br/>(verbatim, speaker-labeled)"]
    O1 --> CLEAN["Clean stage (Gemini)"]
    CLEAN --> O2["Output 2: CLEAN transcript<br/>(STT fixups, conf flags)"]
    O2 --> EXTRACT["Extraction stage (Gemini + response_schema)"]
    EXTRACT --> O3["Output 3: EXTRACTION JSON<br/>(grounded, provenance)"]
    O3 --> GATE{{"GROUNDING GATE<br/>only-what-was-said"}}
    GATE --> NOTE["Note stage (template renderer)"]
    GATE --> RISK["Risk stage (rules + Gemini)"]
    NOTE --> O4["Output 4: CONSULTATION NOTE"]
    RISK --> O5["Output 5: RISK MARKERS<br/>(non-authoritative)"]
    O4 --> REVIEW["👩‍⚕️ Doctor review & sign-off<br/>draft→in_review→edited→approved→finalized"]
    O5 --> REVIEW
    REVIEW --> EXPORT["Export: raw · clean · note · JSON · PDF"]
    EXPORT -.optional.-> FHIR["FHIR R4 push"]

    subgraph XCUT["cross-cutting"]
        SEC["RBAC · audit · field encryption · PHI redaction · observability"]
    end
```

Pipeline orchestration is in [`pipeline/orchestrator.py`](../app/pipeline/orchestrator.py);
grounding runs **between** extraction and note so the note is built only from grounded items.

### 2.1. Complete Project Module Map

```mermaid
graph TD
    subgraph UI_Layer ["🖥️ Client & API Layer"]
        Main["app/main.py (FastAPI Server)"]
        WS["app/audio/ws.py (WebSocket Ingestion)"]
        Static["app/static/ (Web Dashboard UI)"]
        Main <--> Static
        Main --> WS
    end

    subgraph Security_Layer ["🛡️ Security & Privacy Layer"]
        RBAC["app/security/rbac.py (Access Control)"]
        Audit["app/security/audit.py (Audit Log System)"]
        AuditLogger["app/security/audit_logger.py (SQLite Blockchain Logs)"]
        PHIEngine["app/security/phi_engine.py (Reversible Redactor)"]
        NER["app/security/indian_ner.py (Indian NER Scanner)"]
        
        Audit --> AuditLogger
        PHIEngine --> NER
        PHIEngine --> Audit
    end

    subgraph Pipeline_Layer ["⚙️ Core Processing Pipeline"]
        Orchestrator["app/pipeline/orchestrator.py (Pipeline Orchestrator)"]
        Clean["app/pipeline/clean.py (Transcript Sanitizer)"]
        Extract["app/pipeline/extract.py (Clinical Entity Extractor)"]
        NoteGen["app/pipeline/note.py (Consultation Note Generator)"]
        Risk["app/pipeline/risk.py (Risk Analysis Engine)"]
        
        Orchestrator --> Clean
        Orchestrator --> Extract
        Orchestrator --> NoteGen
        Orchestrator --> Risk
    end

    subgraph Integration_Layer ["🔌 Export & EHR Integration"]
        Exporter["app/export/exporter.py (JSON/Markdown Exporter)"]
        PDF["app/export/pdf.py (ReportLab PDF Renderer)"]
        FHIR["app/export/fhir.py (FHIR Transaction Bundles)"]
        Ontology["app/export/ontology_mapper.py (SNOMED-CT Terminology)"]
        
        FHIR --> Ontology
        Exporter --> PDF
        Exporter --> FHIR
    end

    subgraph Infrastructure_Layer ["💾 Data & Foundations"]
        Store["app/store.py (In-memory Session Store)"]
        Config["app/config.py (Pydantic Settings)"]
        STT["app/stt/sarvam.py (STT Integration)"]
        LLM["app/llm/ (Vertex Gemini Client)"]
        Schemas["app/schemas/ (Data Contracts & Schemas)"]
    end

    %% Wiring it all together
    Main -->|Check permissions| RBAC
    Main -->|Log events| Audit
    Main -->|Start / get sessions| Store
    Main -->|Configure| Config
    
    WS -->|Audio Streaming| STT
    Main -->|Run pipeline| Orchestrator
    
    Orchestrator -->|Redact/Restore| PHIEngine
    Orchestrator -->|Inference| LLM
    Clean & Extract & NoteGen & Risk & Orchestrator -.-> Schemas
    
    Main -->|Download Note / Export| Exporter
```

---

## 2.1 Latency optimization — before vs now

The end-to-end wait the doctor sees is everything that happens **after `stop`**:
batch STT → the LLM pipeline → note. The original design paid that bill serially on a
reasoning model; the current design parallelizes the independent stages and uses a
fast structuring model with "thinking" disabled. The diagrams below contrast the
**critical path** (the chain of work that actually determines wall-clock time).

### Before — serial, reasoning model, blocking

```mermaid
flowchart TD
    STOP["🛑 Doctor presses STOP"] --> STT["Sarvam Batch diarization<br/>poll every 5s · blocks event loop"]
    STT --> CLEAN["Clean — Gemini 2.5 <b>PRO</b><br/>(reasoning · thinking ON)"]
    CLEAN --> EXTRACT["Extract — Gemini 2.5 <b>PRO</b>"]
    EXTRACT --> RISK["Risk (LLM) — Gemini 2.5 <b>PRO</b>"]
    RISK --> NOTE["Note render (deterministic)"]
    NOTE --> DONE["📄 draft_ready"]

    classDef slow fill:#fde2e2,stroke:#c0392b,color:#7b1010;
    class STT,CLEAN,EXTRACT,RISK slow;
```

**Critical path:** `STT(poll≤5s) + Pro(clean) + Pro(extract) + Pro(risk) + render`
— **three sequential Pro round-trips**, each carrying thinking-token latency, run
inline on the async event loop (the socket can't even answer `ping` meanwhile).

### Now — parallel, fast model, thinking off, off-loop

```mermaid
flowchart TD
    STOP["🛑 Doctor presses STOP"] --> STT["Sarvam Batch diarization<br/>poll every 1s · runs in thread (off event loop)"]
    STT --> CLEAN["Clean — Gemini 2.5 <b>FLASH</b><br/>(thinking OFF, budget=0)"]
    CLEAN --> FORK{{"run concurrently<br/>(both depend only on clean)"}}
    FORK --> EXTRACT["Extract — Flash"]
    FORK --> RISKLLM["Risk (LLM) — Flash"]
    EXTRACT --> GATE{{"Grounding gate"}}
    GATE --> NOTE["Note render (deterministic)"]
    GATE --> MERGE["Risk merge<br/>(rules + LLM markers)"]
    RISKLLM --> MERGE
    NOTE --> DONE["📄 draft_ready"]
    MERGE --> DONE

    classDef fast fill:#e2f7e6,stroke:#27ae60,color:#0d5a2a;
    class CLEAN,EXTRACT,RISKLLM fast;
```

**Critical path:** `STT(poll≤1s) + Flash(clean) + max(Flash extract, Flash risk) + render`
— **one Flash call, then two in parallel**, no thinking tokens, run in a worker
thread so the WebSocket stays live and concurrent consults no longer serialize.

### What changed (and where)

| Lever | Before | Now | Where |
|---|---|---|---|
| Model | `gemini-2.5-pro` (reasoning) | `gemini-2.5-flash` | [`config.py`](../app/config.py), `SCRIBE_GEMINI_MODEL` |
| Thinking | on | `thinking_budget=0` (off) | [`config.py`](../app/config.py), [`llm/vertex_gemini.py`](../app/llm/vertex_gemini.py) |
| Extract + LLM-risk | sequential | **parallel** (both need only `clean`) | [`pipeline/orchestrator.py`](../app/pipeline/orchestrator.py), [`pipeline/risk.py`](../app/pipeline/risk.py) |
| STT poll cadence | every 5 s | every 1 s (configurable) | [`config.py`](../app/config.py), [`stt/sarvam.py`](../app/stt/sarvam.py) |
| Execution | inline (blocks event loop) | `asyncio.to_thread` | [`audio/ws.py`](../app/audio/ws.py), [`main.py`](../app/main.py) |

All five are tuning/structure changes — the **safety contract is unchanged**: grounding
still runs between extraction and note, risk markers stay non-authoritative, and the
keyless mock / `DisabledLLM` fallbacks behave exactly as before. The remaining dominant
cost is the **batch diarization job itself**; removing it needs the streaming redesign
(§4 *Streaming vs batch*), not a tuning change.

---

## 2.2. Audio, STT, and LLM Integration Pipeline

This section details how audio, transcription (Sarvam STT), and medical intelligence (Gemini on Vertex AI) are structured and processed.

### 2.2.1. Sarvam V3 STT Processing Flow

Sarvam V3 (`saaras:v3`) is selected for its superior ability to handle Indian-English accent variations, multilingual transcription, and Hindi/English code-mixing. (See [sarvam_privacy_explainer.html](file:///c:/Users/Lalith/svaani--1/docs/sarvam_privacy_explainer.html) for a detailed sequence diagram showing how audio and transcript privacy boundaries are managed between Sarvam and Gemini.)

```mermaid
flowchart TD
    Audio[Audio Input] --> Length{Audio Duration?}
    Length -->|<= 28s| RT[Real-time API]
    Length -->|> 28s| Batch[Batch Job API]
    
    RT -->|Single API Call| RT_Resp[Raw Transcript]
    RT_Seg[1 Segment: Speaker UNKNOWN]
    RT_Resp --> RT_Seg
    
    Batch -->|Create & Start Job| Upload[Upload WAV to Sarvam]
    Upload --> Poll[Poll Status every 5s]
    Poll --> Complete{Job Successful?}
    Complete -->|Yes| Download[Download JSON Output]
    Complete -->|No / Error| RT_Fallback[Fallback to Real-time API]
    RT_Fallback --> RT_Resp
    
    Download --> Parse[Parse JSON Entries]
    Parse --> Diarize[diarized_transcript.entries]
    Diarize --> RoleMap[Heuristic Speaker Role Mapping]
    RoleMap -->|Speaker 0| Doctor[SpeakerRole.DOCTOR]
    RoleMap -->|Speaker 1| Patient[SpeakerRole.PATIENT]
    RoleMap -->|Others| Other[SpeakerRole.OTHER]
    
    RT_Seg --> Output[RawTranscript Output]
    Doctor --> Output
    Patient --> Output
    Other --> Output
```

**Transcription Mechanics:**
1. **Real-time Pipeline (`speech_to_text.transcribe`)**: For quick audio files (under 28 seconds), audio is sent as a single synchronous payload. It returns a quick text transcript but lacks speaker diarization.
2. **Batch Pipeline (`speech_to_text_job` with `with_diarization=True`)**: For full doctor-patient consultations, the audio file is uploaded to Sarvam as a batch job. Sarvam clusters audio segments by speaker ID (e.g. `speaker_0`, `speaker_1`).
3. **Speaker Heuristics**: Since Sarvam only groups speaker turns, the application maps the first speaker seen to the `DOCTOR` role, the second to the `PATIENT` role, and others to `OTHER`. The doctor has the ability to re-assign roles during final review.
4. **Fallback Mechanism**: To guarantee that a session is never blocked, any failure in the batch pipeline automatically triggers a fallback to the real-time endpoint.

---

### 2.2.2. Gemini LLM on Vertex AI Processing Flow

Gemini is deployed as the central Medical Understanding engine. The application utilizes a hybrid local-cloud trust boundary where all patient-identifiable details (PHI) are kept strictly on-premise.

```mermaid
flowchart TD
    Raw[Raw Diarized Transcript] --> Redact[Local PHI Engine Redaction]
    
    subgraph Local_Boundary_1 ["Local Hospital Network Boundary"]
        Redact -->|1. Regex Pattern Scan| Email[Email/Aadhaar/Phone/ABHA/Date]
        Redact -->|2. Indian NER Scan| Indian[Indian Names/Terms]
        Redact -->|3. SpaCy English NER| General[GPE/LOC/ORG/PERSON]
        
        Email & Indian & General --> Replace[Replace with Tokens: PERSON_1, DATE_1, etc.]
        Replace --> Store[Store Mapping in Local phi_mappings.db]
    end
    
    Store --> Anonymized[Anonymized Transcript]
    Anonymized --> API[Vertex AI Gemini API Call]
    
    subgraph Cloud_Boundary ["Vertex AI - Cloud Boundary (Mumbai: asia-south1)"]
        API --> Model[gemini-2.5-pro]
        Model --> Config[GenerateContentConfig]
        Config -->|Deterministic| Temp[Temperature = 0]
        Config -->|Pydantic Enforced| Schema[Response Schema: ClinicalExtraction JSON]
    end
    
    API --> AnonymizedOutput[Anonymized ClinicalExtraction JSON]
    
    subgraph Local_Boundary_2 ["Local Hospital Network Boundary"]
        AnonymizedOutput --> Local[Local Sandbox]
        Local --> Restore[Local PHI Engine Restoration]
        Restore -->|Lookup Tokens| ReadDB[(phi_mappings.db)]
        ReadDB --> ReplaceOriginal[Replace PERSON_1 -> John Doe]
        
        ReplaceOriginal --> Ground[Grounding Gate validation/grounding.py]
        Ground -->|Match citations to Transcript| Gate{Valid Grounding?}
        Gate -->|Yes| Notes[Template Note Generation & Risk Markers]
        Gate -->|No / Ungrounded| Drop[Drop / Flag Ungrounded Fields]
    end
```

**Medical LLM Architecture & Config:**
1. **Local PHI Shielding**: Before any transcript payload is sent to Gemini on Vertex AI, the `PHIEngine` tokenizes all sensitive info (names, locations, phone numbers, identifiers) and persists mappings locally in a multi-tenant `phi_mappings.db`. Only anonymized text leaves the hospital boundary.
2. **Vertex AI regional endpoint**: Configured to run in the `asia-south1` (Mumbai) region to comply with Indian data residency requirements (DPDPA).
3. **Controlled Generation (Response Schema)**: Rather than prompting the LLM to output free-text markdown, the app uses Vertex AI's `response_schema` feature, binding the output structure directly to our Pydantic data contracts (e.g. `ClinicalExtraction` model). This guarantees 100% parseable JSON output.
4. **Zero-Temperature**: The LLM is set to `temperature = 0` to act strictly as an extractor and organizer of the conversation. This enforces clinical safety by preventing hallucinations.
5. **Local PHI Restoration**: Once the structured JSON is received locally, the tokens (e.g., `[PERSON_1]`) are swapped back to their original values prior to note formatting.
6. **Grounding Gate Check**: Every clinical fact in the JSON must cite a list of transcript segment IDs. The grounding gate scans these citations and drops or flags any ungrounded items.
7. **Swappable LLM Protocol**: The entire pipeline communicates through the `MedicalLLM` protocol interface. If no cloud configuration is provided, the system degrades to a local rule-based `DisabledLLM` mock, allowing test suites and offline demos to run without cloud resources.

---

## 3. Service / module breakdown

| Module | Responsibility | Key files |
|---|---|---|
| **audio** | WebSocket ingest, chunk/buffer/backpressure, event protocol | `audio/ws.py` |
| **stt** | Sarvam V3 (`saaras:v3`): real-time transcribe + Batch-API diarization + fallback; mock | `stt/sarvam.py` |
| **llm** | `MedicalLLM` protocol; Gemini-on-Vertex; disabled fallback | `llm/base.py`, `llm/vertex_gemini.py` |
| **pipeline** | clean → extract → note → risk; orchestrator | `pipeline/*.py` |
| **templates** | component catalog, versioned registry, deterministic renderer | `templates/registry.py`, `templates/renderer.py` |
| **validation** | grounding ("only what was said"), STT-confidence gating | `validation/grounding.py`, `validation/confidence.py` |
| **schemas** | Pydantic contract for all 5 outputs + template + session | `schemas/*.py` |
| **security** | RBAC, append-only audit, AES-GCM field encryption, PHI redaction | `security/*.py` |
| **export** | raw/clean/note/JSON/PDF; FHIR hook | `export/exporter.py`, `export/pdf.py` |
| **store** | session + result persistence (in-memory scaffold) | `store.py` |
| **main** | FastAPI app, REST routes, WS route, auth dependency | `main.py` |

Boundaries are deliberately service-shaped: each maps cleanly to a future microservice
(audio-gateway, stt-engine, clinical-nlp, template-service, export-service) communicating
over an event bus, mirroring the proven Svaani topology.

---

## 4. FastAPI + WebSocket design

**Session lifecycle** (`schemas/session.py`): `LISTENING → PROCESSING → DRAFT → IN_REVIEW
→ EDITED → APPROVED → FINALIZED` (+ `ESCALATION_REQUIRED`). Illegal transitions raise; the
only path to FINALIZED is through APPROVED (human sign-off).

**WebSocket** `/ws/consultation` (`audio/ws.py`):
- **Inbound:** binary frames = audio bytes (appended to a per-session buffer); text frames
  = JSON control (`start` / `stop` / `ping`).
- **Outbound JSON events:** `stage_update`, `final_segment` (with `speaker`, `span_id`,
  `confidence`), `risk_warning`, `draft_ready` (note markdown + grounding report), `error`.
- **Streaming vs batch:** the scaffold transcribes at `stop` (batch); production pushes
  chunks to Sarvam's streaming endpoint and emits `partial_transcript` live. Backpressure
  hook is marked where the buffer is filled.
- **Resumability:** `session_id` keys the buffer/state so a dropped socket can reconnect.

**REST** (`main.py`): `/health`; `/templates`, `/templates/components`,
`/templates/{id}`; `/sessions` (create), `/sessions/{id}/transcript` (process a supplied
transcript), `/sessions/{id}/simulate` (canned/live STT smoke), `/sessions/{id}` (status),
`/sessions/{id}/outputs/{kind}`, `/sessions/{id}/state` (review transitions),
`/sessions/{id}/export/{fmt}`. Auth is a header-driven `Principal` in the scaffold; replace
with verified OIDC/JWT (Keycloak) in production.

---

## 5. Dynamic template engine design

**Component catalog** (`schemas/template.ComponentType`): Patient Information, Chief
Complaints, HPI, Past Medical History, Family History, Allergies, Vitals, Examination,
Investigations, Assessment, Diagnosis, Treatment Plan, Follow-up, Doctor Notes, Custom.
*(No `PRESCRIPTION` component — the AI does not author prescriptions.)*

**Template JSON** (the drag-and-drop builder's contract):
```json
{ "template_id": "ent", "name": "ENT Template", "version": 1, "hospital_id": "hosp_c",
  "sections": [
    {"id":"chief_complaints","component":"CHIEF_COMPLAINTS","label":"Chief Complaints","enabled":true,"order":2},
    {"id":"nose","component":"CUSTOM","label":"Nose Findings","enabled":true,"order":5,"schema_hint":"examination.nose"}
  ]}
```
Each section is **enabled / reordered / renamed**; `CUSTOM` sections bind to a dotted
`schema_hint` into the extraction (e.g. `examination.nose`).

- **Registry** (`templates/registry.py`): loads versioned templates from
  `docs/templates/*.json` (a DB in production), keyed by `(template_id, version)`;
  `register` adds a *new* version rather than mutating.
- **Renderer** (`templates/renderer.py`): **pure, deterministic, LLM-free** — it only
  formats grounded extraction items, so the note asserts nothing extra. Provenance is
  aggregated per section.
- **Versioning:** immutable per version; finalized notes pin `template_id@version`.
- Four examples ship: `soap`, `ent`, `ortho`, `freeform`. The ENT template reproduces the
  brief's example (regional throat/nose/ear findings) — see `tests/test_templates.py`.

---

## 6. Pydantic schema design

All schemas are Pydantic v2 (`schemas/`). Highlights:

- **Provenance** `{span_ids, confidence, grounded, note}` — the traceability unit; attached
  to every extracted item.
- **ClinicalExtraction** — `chief_complaints[]`, `examination[]` (as `ExaminationFinding`
  with a `examination_nested()` view matching the brief), `medications_discussed[]`
  (`MedicationMention`, **`authoritative` hard-coerced to `False`** via a field validator
  *and* `frozen`), grounded free-text fields, etc. `to_data_map()` powers `schema_hint`
  resolution.
- **RiskAssessment / RiskMarker** — `evidence_span_ids`, severity, `authoritative=False`
  (validator-enforced).
- **TemplateDefinition / TemplateSection** — `CUSTOM` requires `schema_hint`; unique
  section ids; `active_sections()` ordering.
- **ConsultationNote / NoteSection** — sectioned, provenance-bearing, `to_markdown()`.
- **ConsultationSession** — holds all five outputs + the review state machine.

Gemini's **controlled generation** uses these models directly as `response_schema`
(`llm/vertex_gemini.py`), so the LLM output is schema-valid before it ever reaches the
grounding gate.

---

## 7. Security architecture

PHI is handled end to end. (Greenfield mirrors Svaani's proven controls. See the interactive security diagram and checklist dashboard in [security_map.html](file:///c:/Users/Lalith/svaani--1/docs/security_map.html).)

- **Encryption in transit:** TLS 1.3 / WSS everywhere; mTLS between internal services.
- **Encryption at rest:** AES-256-GCM **field-level** encryption for PHI
  (`security/crypto.py`); key from Vault/KMS via `SCRIBE_PHI_ENCRYPTION_KEY_B64`.
- **RBAC** (`security/rbac.py`): roles `doctor / scribe / admin / auditor` → permission
  sets; every PHI route is permission-checked. Production: Keycloak OIDC/JWT.
- **Audit** (`security/audit.py` + `security/audit_logger.py`): secure SQLite-backed audit logs. Uses a blockchain-style cryptographic chaining of entry hashes to ensure all logs are completely tamper-evident. Stored locally in `app/data/audit_logs.db`.
- **PHI Redaction** (`security/phi_engine.py` + `security/indian_ner.py`): reversible tokenization redaction that replaces personal identifiers with tokens (e.g. `[PERSON_1]`, `[DATE_1]`) prior to sending data to external cloud LLM endpoints. Features custom Indian NER scanning for transliterated and Hinglish concepts, and stores maps securely in `app/data/phi_mappings.db`.
- **Multi-Tenancy Isolation**: all DB operations (PHI token mapping and audit logging) are strictly gated by `tenant_id` provided via the `X-Tenant-Id` request header (default `default_hospital`) to prevent cross-tenant data leakage.

- **Data residency:** Vertex pinned to `asia-south1` (Mumbai) keeps inference in-country;
  configure Vertex **no-training** + a Google BAA.
- **Compliance posture:** HIPAA (US) — BAA, audit, encryption, minimum-necessary, access
  controls; **India DPDPA / ABDM** — in-country processing, consent, purpose limitation,
  data-principal rights; clinical-software lifecycle per **IEC 62304** (risk file, SRS,
  validation) as in Svaani's `docs/iec62304/`.

### Privacy & Security Data Flow

```mermaid
graph TD
    %% Boundaries
    subgraph Hospital Boundary ["🏥 Hospital Local Network / Secure Sandbox"]
        STT_RAW["🔊 Raw Audio / Verbatim STT"]
        
        subgraph PHI_Engine ["🛡️ PHI Redaction Engine"]
            REDACT["PHIEngine.redact_text()"]
            NER["IndianNERScanner + SpaCy + Regex"]
            MAPPINGS_DB[("sqlite: phi_mappings.db")]
        end
        
        subgraph Audit_Logger ["🔐 Audit Log System"]
            AUDIT["SQLiteAuditLogger.log_event()"]
            AUDIT_DB[("sqlite: audit_logs.db<br/>(Linked Blockchain Hashes)")]
        end

        subgraph Local_Restoration ["🔓 Re-identification Engine"]
            RESTORE["PHIEngine.restore_text()"]
        end

        subgraph EHR_Integration ["🗂️ EHR Sync & Export"]
            ONTOLOGY["OntologyMapper (SNOMED-CT)"]
            FHIR["FHIRMapper (Transaction Bundle)"]
            EXPORT_API["POST /sessions/{sid}/export/fhir"]
        end

        RESTORE --> ONTOLOGY
        ONTOLOGY --> FHIR
        FHIR --> EXPORT_API
    end

    subgraph Cloud Boundary ["☁️ External Cloud Environment"]
        LLM["🧠 Vertex AI Gemini API"]
    end

    %% Flow lines
    STT_RAW -->|Raw Text| REDACT
    REDACT -->|Scan & Tokenize| NER
    REDACT -->|Store Token Mapping| MAPPINGS_DB
    REDACT -->|Log Redact Event| AUDIT
    
    REDACT -->|Anonymized Transcript| LLM
    LLM -->|Anonymized Clinical Outputs| RESTORE
    
    RESTORE -->|Query Token Mappings| MAPPINGS_DB
    RESTORE -->|Log Restore Event| AUDIT
    
    AUDIT -->|Append-Only Block| AUDIT_DB
```

---


## 8. Validation framework

Three layers, all subordinate to "only what was said":

1. **Grounding** (`validation/grounding.py`) — the core safety gate. Every extracted item
   must cite transcript span(s) that exist; ungrounded items are **dropped** (default) or
   **flagged** (`SCRIBE_DROP_UNGROUNDED_FIELDS=false`). Returns a `GroundingReport`
   (`kept / dropped / flagged`). A Verifier-style LLM cross-check (à la Svaani's
   `VerifierAgent`) is the production extension that confirms the note asserts nothing
   beyond the clean transcript.
2. **STT-confidence gating** (`validation/confidence.py`) — flags low-confidence spans
   (drug names, numbers) for reviewer attention; seeds `LOW_STT_CONFIDENCE` risk markers.
3. **Risk markers** (`pipeline/risk.py`) — rule-based baseline (red-flag phrases, allergy
   mentions, dosage patterns, mentioned medications, low-confidence spans) merged with
   optional Gemini findings; **never authoritative**, always carries evidence spans.

What we deliberately **do not** do: generate prescriptions, compute dosages, or assert
drug–drug interactions as clinical truth. Mentioned drugs/allergies surface as *flags for
the human*, not as decisions.

---

## 9. Download & export framework

`export/exporter.py` + `export/pdf.py` + `export/fhir.py`, exposed via `GET /sessions/{id}/export/{fmt}` and `POST /sessions/{id}/export/fhir`, gated on `is_exportable` (FINALIZED only) and `EXPORT` permission, and audited.

| Format | Source | Notes |
|---|---|---|
| Raw transcript | `export_raw` | verbatim text |
| Clean transcript | `export_clean` | corrected text |
| Consultation note | `export_note_markdown` | template-rendered Markdown |
| Extraction JSON | `export_extraction_json` | grounded structured data |
| Full record | `export_record` | all outputs + provenance + risk + state |
| PDF | `note_to_pdf` | reportlab (pure-Python; no system deps) |
| FHIR Bundle | `create_session_fhir_bundle` | Transaction bundle containing Patient, Observation (Vitals), and MedicationRequest resources synced via OAuth 2.0 to EHR gateway |


---

## 10. Final technology recommendations

| Layer | Choice | Rationale |
|---|---|---|
| API / WS | **FastAPI + Uvicorn** | async WS, Pydantic-native, typed |
| STT | **Sarvam V3 (`saaras:v3`)** | multilingual Indian + code-mix → English; real-time/stream (immediate, unlabeled) + **Batch API** (diarized doctor/patient labels + timestamps) |
| Medical LLM | **Gemini `gemini-2.5-pro` on Vertex** | express API-key auth; `response_schema` controlled generation; `asia-south1` for project-auth residency; BAA. Swappable via `MedicalLLM`. See `docs/llm-comparison.md` |
| Schemas | **Pydantic v2** | one contract for validation + LLM controlled generation |
| PDF | **reportlab** | pure-Python, Windows-friendly |
| Encryption | **AES-256-GCM** (`cryptography`) | field-level PHI at rest |
| PHI detection | **Presidio** (optional) | regex fallback bundled |
| IAM (prod) | **Keycloak** OIDC/JWT | replaces the scaffold header auth |
| Secrets (prod) | **Vault / KMS** | encryption keys, Sarvam/Vertex creds |
| Bus (prod) | **Kafka** | stage decoupling, DLQ, audit topic |

---

## 11. Risks and mitigations

| Risk | Mitigation |
|---|---|
| LLM infers content not said | Grounding gate drops/flags ungrounded items; provenance on every field |
| STT mis-hears drug/number | Clean stage + confidence gating + reviewer flags; never auto-finalized |
| Misattributed speaker | Sarvam diarization; speaker shown per segment in review |
| PHI leak to third party | Redaction, regional Vertex + no-training + BAA, field encryption, audit |
| Doctor over-trusts AI | No prescriptions; risk markers explicitly non-authoritative; mandatory sign-off |
| Silent failure → blank record | Escalation state, bounded retries, no silent blanks (Svaani ADR-013) |
| Template drift breaks old notes | Immutable versioning; finalized notes pin `template_id@version` |
| Prompt injection via transcript | Transcript passed as *data only*; system instruction is authoritative; control chars sanitized |
| Vendor lock-in | `MedicalLLM` protocol + STT interface keep providers swappable |

---

## 12. Production deployment strategy

1. **Packaging:** container per module (audio-gateway, stt, clinical-nlp/pipeline,
   template-service, export). Distroless images; non-root.
2. **Orchestration:** Kubernetes + Helm; HPA on the pipeline/LLM workers; Istio mTLS;
   Vault sidecar for secrets (mirrors Svaani's `deploy/helm`).
3. **Event backbone:** Kafka topics per stage with DLQs; `audit.events` to WORM storage.
4. **Data:** encrypted Postgres for sessions/templates/audit; object store for audio
   (zero-retention/TTL by policy); Redis for live session/audio buffering.
5. **Observability:** OpenTelemetry traces across stages; Prometheus/Grafana; structured
   JSON logs with `session_id` correlation (never log raw PHI).
6. **CI/CD:** lint + type-check + `pytest` (incl. grounding/no-Rx gates) as a merge gate;
   image scanning (Trivy); staged rollout (staging → canary → prod).
7. **Regional residency:** deploy in an India region; Vertex `asia-south1`; data-locality
   network policies; DPDPA/ABDM controls.
8. **Clinical governance:** IEC 62304 lifecycle, a documented clinical validation study
   (WER, entity F1, grounding precision, reviewer-edit rate) before go-live, and a
   human-in-the-loop SLA — no note is finalized without a clinician.
