# `apps.api`

`apps.api` owns the HTTP process boundary only. It bootstraps FastAPI, registers runtime SQLAlchemy models, creates the database session factory, wires route modules, and exposes transport-level request/response behavior. Domain rules remain in capability packages.

## Current API surface

`main.py` creates the application and owns process lifespan. The current stable routes are:

```text
GET /health/live
GET /health/ready
GET /health
GET /api/v1/vulnerabilities/{cve_id}
GET /api/v1/a2a/tasks/{task_id}
POST /api/v1/investigations
GET /api/v1/investigations
GET /api/v1/investigations/{case_id}
POST /api/v1/auth/register
POST /api/v1/auth/login
GET /api/v1/auth/me
POST /api/v1/auth/logout
PUT /api/v1/auth/profile
GET /api/v1/world/overview, /formation, /stories, /hot, /hot/search, /incident-candidates
GET /api/v1/intelligence/preferences, /recommendations
PUT /api/v1/intelligence/preferences
PUT /api/v1/intelligence/recommendations/{object_id}/feedback
POST /api/v1/intelligence/objects/{object_id}/enrichment/runs
GET /api/v1/intelligence/objects/{object_id}/enrichment/runs
POST /api/v1/questions
POST /api/v1/questions/stream
GET /api/v1/questions/sessions
GET /api/v1/questions/sessions/{session_id}
GET /api/v1/tasks/{run_id}
GET /api/v1/tasks?limit=24&cursor=... (owner-checked history; next_cursor/has_more)
GET /api/v1/observatory/system
```

The vulnerability route calls `packages.intelligence.knowledge.read.get_vulnerability_by_cve` and returns the evidence-rich `KnowledgeObjectView`. HTTP 404 is a transport representation of a missing object; the route does not implement fallback search or enrichment.

`GET /api/v1/world/incident-candidates` reads the Redis candidate working set and its representative signals. It returns a bounded, conservatively screened security-event watch list with source title, summary, URL and observation time. `total` counts presentable candidates; `unfiltered_total` reports the broader signal pool. This read does not promote candidates or expose raw payloads.

`GET /api/v1/world/hot?limit=24&offset=0` pages through ranked resident Hot entries and reports the separate `resident_total`; the API accepts offsets up to 4096. `GET /api/v1/world/hot/search?q=CVE-YYYY-NNNN` performs an exact CVE lookup across resident Hot payloads, including records outside the current page and source records whose external ID differs from their projected CVE ID. It returns source-specific Hot entries and never presents cache residency as durable Knowledge. General text filtering remains a client-side operation over the loaded page.

`GET /api/v1/a2a/tasks/{task_id}` is the first A2A compatibility transport seam. It maps an existing internal TaskRun/TaskContract/ContextManifest into the A2A 1.0 Task view and returns `application/a2a+json`. `A2A-Version: 1.0` and compatible `1.0.x` requests are accepted. This is intentionally **not** advertised as a complete A2A server yet: SendMessage, SubscribeToTask/SSE, Agent Card discovery, push-registration/authentication and task cancellation remain transport work above the deterministic mapper in `packages.task_runtime.a2a`.

## Product Application boundary

Technical Design 2A separates Product API from A2A transport and domain/runtime owners. Product Investigation routes call `apps.application` use cases/read projections instead of composing domain storage directly. `POST /api/v1/investigations` returns `202 Accepted` plus `Location`, while GET routes return stable `InvestigationView` / cursor-paged `InvestigationPage`. The Application layer reuses the canonical Case/State/Task admission/Budget/Execution owners, while Product DTOs do not expose runtime-internal schema.

`POST /api/v1/questions` also carries Product session identity. Investigation-class follow-up may send only `session_id` after the prior InvestigationRole episode is terminal; the Application layer reuses the same durable Case, opens the next EvidenceNeed and returns `202 Accepted` with the same investigation `Location`. A non-terminal InvestigationRole episode produces a lifecycle conflict instead of creating a concurrent TaskRun or orphan EvidenceNeed. Session-only LOOKUP/RETRIEVE is also a valid Product contract: when the session still owns an active/waiting Investigation and no explicit target is supplied, Application may execute a read-only DecisionRole against that live M4 Case. HTTP only validates/transports the request; Case selection, world-revision guards, citation projection and authority remain below the route.

LOOKUP/RETRIEVE model calls use the same recorded provider wrapper as formal QA and Agent runtime. A logical request has one `ModelRequest`; transient network/408/429/selected-5xx and syntactically malformed JSON responses may retry as additional `ModelAttempt` rows, while authentication and schema-validation failures fail immediately. Route-level `interactive_timeout_seconds` (1–120 seconds) bounds the HTTP-facing Product operation; the full dialogue requests 90 seconds for streamed reports. Retry count/backoff are deployment configuration and are recorded with formal benchmark deployment identity.

`POST /api/v1/questions/stream` applies the same account, Origin and CSRF checks before opening SSE. It emits a status, actual model `content` deltas, optionally provider `reasoning_content` deltas, and one durable `QuestionResultView` or a typed error. The streamed structured JSON is a draft; the final Decision still passes the normal evidence/citation validation and persists through the same use case. The caller can opt into reasoning with `include_reasoning`; the server does not persist those raw reasoning deltas. `GET /api/v1/tasks/{run_id}` returns owner-checked audit metadata for model attempts, context references and prompt-fragment provenance without exposing raw prompt bodies or credentials.

Product Question (including SSE), Investigation creation and cancellation accept `Idempotency-Key`. Application scopes the key to the account, operation and normalized request. A replay returns the prior result (SSE emits the final result only); changed input returns `409 idempotency_conflict`. Cancellation requires a quoted or bare integer Case revision in `If-Match`; stale state returns `409 revision_conflict`. Investigation reads and writes return the current quoted revision in `ETag`. The Product Web supplies both headers and retains a pending key across transport retries.

The Question SSE endpoint emits terminal `error` for a failed command, with the TaskRun coordinate where available. A rejected factual proposal is not persisted: the current Question use case can complete with a validated zero-claim boundary Decision carrying `evidence_validation_failed`. That durable result replaces the unvalidated draft. Deadline and other execution failures remain errors. Unexpected failures are logged with the request ID and sent as `question_failed`; incomplete draft bytes never become a durable Decision. A client can retry after any terminal SSE error with a fresh idempotency key.

Account conversation history uses bounded keyset pages: `GET /api/v1/questions/sessions?limit=20&cursor=...` returns `items`, `has_more`, and `next_cursor`; `GET /api/v1/questions/sessions/{session_id}?limit=50&before_turn=...` returns newest-first pages of turns with `has_more` and `next_before_turn`. Both reads enforce session ownership, including cursor access. On the session detail route, `include_decisions=true` adds a `decisions` map keyed by the saved decision references from the returned page. A missing reference can still be retried through the individual decision route. The chat uses this projection for its transcript and loads per-turn task and activity details when the reader opens the audit. A final `DecisionView` may include cited `report_paragraphs` for a readable investigation report; the structured `answer`, conclusions, and citations remain the evaluated decision.

`dependencies.py` owns the shared SQLAlchemy session dependency and `RequestContext`. `main.py` creates a request id at the HTTP edge and returns it as `X-Request-ID`; Product Application links that id into the created ExecutionEnvelope trace context. `errors.py` maps Application failures and Product validation errors to RFC 9457-style `ProblemDetail`. Runtime diagnostics that belong in the product are exposed through Product-safe read models.

`GET /api/v1/observatory/system` is the Product-safe system health aggregate. It reports PostgreSQL and the three separated Redis roles, durable outbox / TaskEvent delivery backlog, Redis Stream pending work and a bounded Celery ping/active-queues control probe. The probe states its measurement time and cannot be interpreted as persistent worker heartbeat or uptime. Model-provider status is configuration state rather than a fabricated live provider probe; ArtifactStore integrity remains owned by the Data Plane operational snapshot.

`PUT /api/v1/auth/profile` updates the current account’s trimmed display name (1–80 characters). Identity comes only from the session; the request uses the normal Origin/CSRF guard and returns an uncached account view. This is an idempotent value replacement.

`routes/authentication.py` issues/revokes a server-owned session in a same-origin HttpOnly cookie. The request context resolves business identity from that cookie, not `X-Principal`; writes check Origin/CSRF. Product Questions, sessions, Cases, Decisions, Tasks, enrichment commands, recommendations, model activity and A2A task reads enforce account ownership. WORLD and shared Evidence/Knowledge remain public. See the Wiki [account contract](https://github.com/jiale-li-orion/SecFusionAgent/wiki/Product-Accounts-and-Personalization) for public system-Case read constraints and the legacy `user:local` boundary.

`routes/health.py` separates liveness from readiness: liveness only means process alive; readiness verifies the database/schema and required runtime-policy configuration. Aggregate `/health` reports optional model-provider absence as disabled/degraded rather than making the whole API unready.

## Public material and report reads

The current read surface additionally includes:

| Route | Access and behavior |
| --- | --- |
| `GET /api/v1/intelligence/library` | Eligible public retained material; category/source/subject/query filters, `as_of` snapshot and bounded offset pagination |
| `GET /api/v1/intelligence/briefs` | Published, currently visible briefings with independent summary and HTML URL |
| `GET /api/v1/intelligence/briefs/{brief_id}/report.html` | Explicitly published report; source rights and revisions checked again |
| `GET /api/v1/decisions/{decision_id}/report.html` | Account-owned private report; ordinary Decision authorization applies |
| `GET /api/v1/reports/fonts/{regular|bold}.woff2` | Bundled local Chinese report fonts |

HTML reads use the deterministic renderer, escaped text, restricted links and a script-denying CSP. They do not call an LLM. Shared event reads also pass public evidence/access checks; a curated event is not permission to reveal private material. Background model suspension does not remove API provider configuration or disable user QA.

Focused regression commands:

```bash
uv run pytest apps/api/tests/test_library_routes.py apps/api/tests/test_public_brief_routes.py apps/api/tests/test_product_html_report.py -q
```

## Personalized feeds and task reads

Personalized activity APIs (account required): `GET /api/v1/intelligence/follow-resolution?q=...` returns a unique exact identity and/or selectable candidates. Ambiguity is explicit and topic fallback requires the user to choose it. `GET /api/v1/intelligence/feed?mode=following|recommended&window=30d|all&limit=12&cursor=...` returns evidence-backed dynamic items with `activity_id`, source previews, `next_cursor` and `has_more`. `PUT /api/v1/intelligence/feed/{activity_id}/feedback` accepts interested/ignored/neutral independently of object follow state and legacy recommendation feedback.

Task summaries include owner-checked user goals, readable target labels and originating sessions. The same projection backs task archives and details; foreign Case/session context is never joined into another account's task. The web presents result/blocker semantics before technical runtime fields and links back to `/start?session=…`.

## Retired Runtime Workbench

The former diagnostic route set and static operator console were retired after the Product App gained Product-safe Data Plane, Evidence, Investigation, Agent runtime and Observatory reads. No domain capability was owned by that transport layer; execution remains in the existing Application/domain services and workers.

## Adding routes

A route may validate HTTP input, translate domain errors into HTTP responses, inject request-scoped dependencies, and select a package service. Reusable query, enrichment, evidence, evaluation, or Agent behavior belongs to its capability owner rather than the route module.

Database transactions that change domain state should be owned by the called application/domain service. The API process should not bypass those services with direct ORM writes.

## Configuration

The application uses `packages.shared.config.Settings`. Database engine/session lifecycle is process-owned here; credentials and provider configuration remain environment-backed settings. For model-backed Product QA, `SECFUSION_MODEL_BASE_URL` and `SECFUSION_MODEL_API_KEY` are the common minimum. `make model-provider-probe` may resolve a unique chat model through OpenAI-compatible `/models`; if several plausible chat models are exposed, set `SECFUSION_MODEL_NAME` explicitly so formal runs do not choose a model nondeterministically.

## Verification

API transport tests live under `apps/api/tests`. `test_product_questions.py` covers Investigation session continuation and verifies that session-only LOOKUP without `cve_id/object_id` is accepted by the transport and reaches the model dependency rather than failing schema validation. Domain behavior remains covered by its owning package tests.
