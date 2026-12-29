# Stage 0 — Mandatory local de-identification boundary + consent removal
## Implementation report (worktree-local, NOT committed/pushed/merged)

Worktree: `/home/khram/agent-work/ai-development-orchestrator/data/worktrees/medical-assistant-stage0-deid-20261221`
Base commit: `4308462` (branch `ado/run_10c3301377544435bb3d580c6bca9ee8`)
Production root `/opt/medical-assistant-bot` was NOT written to (its pre-existing dirty
state `tenancy.py`/`webapp.py` + untracked `backups/` is unchanged by this work).

---

## 1. What changed (per file)

### `deid.py` (NEW — single canonical boundary)
- `prepare_outbound(messages, scope=None) -> (sanitized_messages, redaction_summary)`.
- Detectors (local/offline, regex + HMAC pseudonyms): URL, EMAIL, DOB (label-anchored),
  DATE (general, consistently shifted per scope to preserve order/intervals; unparseable
  → `[DATE_n]`), ID (label-anchored + bare 9+ digits), PHONE, ADDRESS/FACILITY (prefix-
  narrowed to stop clinical-text destruction), FILENAME/PATH, NAME (label-anchored +
  conservative unlabeled single-token with medical/prose deny-lists).
- Stable pseudonyms: `HMAC-SHA256(scope|category|value)` over a local secret
  (`DEID_PSEUDONYM_KEY` / `_FILE` env or per-process random). Key never leaves the
  machine; never included in payload or summary.
- Fail-closed: binary/NUL bytes, multimodal list content, non-string content, oversized
  payloads, non-list payloads → `DeidBlocked`. No "send original anyway" fallback.
- Redaction summary = counts/categories only; raw values never serialized.
- `_selftest()` passes (`python3 deid.py` → `deid selftest: True`).
- Honest documented limitations: unlabeled prose names may survive; bare city names not
  redacted by design; DOB only label-anchored; pattern detectors have false negatives.

### `ai_provider.py` (transport enforcement point)
- Imports `prepare_outbound`, `DeidBlocked`.
- `OutboundBlocked(RuntimeError)` raised by `chat_completion` on `DeidBlocked` — no
  network call is made in that path.
- `chat_completion(messages, ..., deid_scope=None)` sanitizes `messages` via
  `prepare_outbound` **before** `requests.post`, so direct callers cannot bypass.
- `CLINICAL_RESPONSE_POLICY` constant added (Part C) and composed into
  `answer_archive_question` system prompt (differential hypotheses; facts/hypotheses/
  unknowns separated; archive evidence cited; uncertainty stated; recommend discussing
  with treating clinician; red flags; no system-established diagnosis).
- `answer_archive_question` sanitizes once before `emit_full("...model_request",
  model_input=sanitized_messages, deid_summary=...)` (diagnostics record the sanitized
  outbound request, never raw), catches `DeidBlocked` fail-closed with a clear internal
  error, and re-passes sanitized messages to `chat_completion`.

### `AIAnalise.py` (bypass closed)
- `answer_question` (legacy direct `requests.post` to HuggingFace, used by `main.py`
  Telegram flow) rewritten to call `ai_provider.chat_completion` with
  `deid_scope="patient:<patient>"`. Closes the only identified provider-call bypass.
- `classify_with_ai` already used `chat_completion` (now deid-enforced).
- Docstrings updated: no consent flag is read; payload sanitized before network I/O.

### `assistant_routes.py` (consent surfaces removed)
- Removed `GET/POST /api/ai-consent` endpoints.
- Removed consent checkbox + message from `assistant_page`; removed `consent` Form param
  and gate from `assistant_ask`; classification now runs without any consent gate.
- Removed `consent` payload field + `ai_consent.set_consent/get` gate from
  `intelligent_search`; `needs_analysis` alone routes to the model (still behind the
  mandatory de-id boundary + operator kill switch).
- Module docstrings updated ("after explicit consent" → "after mandatory local
  de-identification; no consent gate exists").
- `_planner` system prompt appends `CLINICAL_RESPONSE_POLICY`.

### `webapp.py` (login/upload consent UI + fields removed)
- Removed login consent checkbox + `consent_checked` param of `_login_html`.
- Removed `ai_consent_granted` form param and `ai_consent.set_consent` call in
  `create_login_session`.
- Removed upload consent checkbox + JS `form.append("ai_consent",...)`.
- Removed `ai_consent` Form params of `upload_inbox` and `upload`; both upload gates
  changed from `if ai_consent and os.getenv("AI_CLASSIFICATION_ENABLED"...)` to
  unconditional `if os.getenv("AI_CLASSIFICATION_ENABLED"...)` — operator kill switch kept.

### `main.py` (Telegram consent flow removed)
- Removed `ai_consent` session mode ("СОГЛАСЕН" flow) and the "🧠 анализ документов"
  consent prompt; HF_TOKEN kill switch retained; new copy states mandatory local
  de-identification.

### `ai_consent.py` (inert shim)
- Rewritten as deprecated inert shim: `get` always returns `granted=True`,
  `set_consent` is a no-op that never touches the DB; `CONSENT_VERSION` kept for import
  compat. Table NOT dropped (no migration / no data loss). No runtime path reads it.

### `patient_memory.py` / `document_references.py`
- Docstrings updated to reflect the mandatory de-id boundary (no "consented analysis"
  wording).

### Tests
- `tests/test_ai_consent.py` rewritten → verifies the shim is inert (no DB writes,
  always granted, accepts non-bool).
- `tests/test_deid.py` (NEW) → synthetic RU/EN PII fixtures: multiple identifiers,
  filenames/metadata, stable pseudonyms within scope (and different across scopes), date
  shifting preserves order/idempotence, clinical preservation (гемоглобин 120 г/л,
  анемия), summary counts-only/no raw values, fail-closed on bytes/NUL/multimodal/
  non-string/non-list, AST-based egress assertion that `requests.post` exists only in
  `ai_provider.py` (transport) and `webapp.py` Yandex OAuth (auth, no medical payload),
  `ai_provider` contains no consent gating, and `chat_completion` sanitizes before
  network dispatch (mocked `requests.post` asserts no dispatch + sanitized messages only).
- `tests/test_demo_tenant.py` → renamed/updated upload test: consent field removed;
  classification runs on every upload path governed only by `AI_CLASSIFICATION_ENABLED`.
- `tests/test_patient_memory_api.py` → removed `ai_consent.get` patch (no longer
  consulted).

---

## 2. Validation performed

- `python3 deid.py` → `deid selftest: True`.
- `python3 -m py_compile ai_provider.py deid.py AIAnalise.py webapp.py assistant_routes.py main.py ai_consent.py` → COMPILE OK.
- `python3 -m pytest tests/ -q -p no:cacheprovider` → **1 failed, 348 passed, 242 subtests passed**.
  - The single failure `tests/test_patient_memory.py::test_fresh_identical_measurement_does_not_need_an_update_proposal` is **pre-existing**: confirmed by `git stash` of all worktree changes → the test still fails on the clean base commit. Unrelated to Stage 0.
- AST-based static egress search across all root `*.py` (excluding `cloud.py`/`deid.py`):
  `requests.post/get/put/urlopen` call sites exist only in `ai_provider.py:91` (the
  sanctioned transport, after `prepare_outbound`) and `webapp.py:2006` (Yandex OAuth
  token exchange — auth egress, carries no ocr/patient payload). `AIAnalise.py` has zero
  executable network calls. `oauth_server.py` uses `aiohttp` for OAuth discovery only
  and imports no AI provider functions.
- Consent grep: no runtime `ai_consent` import/call remains outside the inert shim and
  tests; no consent UI strings remain in `webapp.py`.

### Deferred / not run (environmental, not code blockers)
- FastAPI-dependent API tests (`tests/test_*_api.py`) could not be collected before
  `fastapi`/`httpx`/`python-multipart` were installed; after installing them the full
  suite ran (348 passed). `yadisk`/`rapidfuzz`/`aiohttp` installed in the local user
  site for collection; not a code change.
- No real provider/network calls were made in any test (all transport is mocked).

---

## 3. Architecture / data flow (Stage 0)

```
Every outbound AI path
  └─ ai_provider.chat_completion(messages, deid_scope=...)
        └─ deid.prepare_outbound(messages, scope)   ← single canonical boundary
              └─ sanitized messages + counts-only summary
        └─ requests.post(url, json={..., "messages": sanitized})   ← ONLY sanctioned egress
        └─ on DeidBlocked → OutboundBlocked, NO network call
```

Enumerated outbound AI paths (all now converge on `chat_completion`):
- `ai_provider.chat_completion` (all routes)
- `ai_provider.classify_medical_intent`
- `ai_provider.answer_archive_question` (also sanitizes trace `model_input`)
- `assistant_routes._planner` + direct call sites (~lines 845/1342)
- `AIAnalise.classify_with_ai` (via chat_completion)
- `AIAnalise.answer_question` (was direct `requests.post` bypass — now fixed)
- `main.py:213 answer_question` (Telegram)

Remaining (documented, non-AI) egress, NOT routed through deid by design:
- `webapp.py:2006` Yandex OAuth `requests.post` — auth token exchange, no medical content.
- `oauth_server.py` `aiohttp` — OAuth discovery, no medical content.

---

## 4. PII blind spots / residual risk (honest, documented — not bugs)

- Unlabeled single-word personal names in free prose may survive redaction (by design:
  aggressive unlabeled-name detection was destroying clinical prose). Label-anchored
  names ("Пациент: …", "Врач: …", "ФИО: …") are always redacted.
- Bare city names ("г. Москва") are not redacted by design (address prefix narrowed to
  stop false positives like "Гемоглобин 120 г").
- DOB detected only when label-anchored ("дата рождения", "DOB", etc.).
- Pattern-based detectors have false negatives on novel formats and rare false
  positives on capitalized structural phrases.
- Rare conditions, exact ages, small populations and combinations of facts can still be
  re-identifying. This is pseudonymization, not mathematically guaranteed anonymity.
- Redaction summary intentionally carries counts/categories only — but category names
  themselves are metadata; acceptable per task spec.

---

## 5. Deferred items (not blocking Stage 0)

- No DB migration: legacy `ai_external_consent` table left in place (inert). A future
  cleanup may drop it, but that is a data-migration decision out of scope here.
- `tests/test_patient_selection_api.py:27` still patches `ai_consent.get` (harmless
  no-op, test passes); cosmetic only.
- Production deployment / commit / push explicitly NOT performed per task constraints.

---

## 6. Sign-off checklist

- [x] Part A: consent gates/UI/API fields/runtime reads-writes removed; operator kill
      switch (`AI_CLASSIFICATION_ENABLED`, provider-token absence) kept; legacy
      `ai_consent` inert & non-destructive; no new consent dialogs.
- [x] Part B: single canonical sanitization boundary (`deid.prepare_outbound`) enforced
      inside `ai_provider.chat_completion`; all enumerated outbound paths covered;
      fail-closed; stable HMAC pseudonyms; dates shifted per scope; clinical values/
      units/chronology preserved; summary counts-only; residual risk documented.
- [x] Part C: `CLINICAL_RESPONSE_POLICY` composed into central system prompt
      (`answer_archive_question` + `_planner`).
- [x] Validation: synthetic-fixture deid tests, mock-transport tests on the enforced
      entry point, consent-free tests, fail-closed tests, AST egress search + report,
      existing suite run (1 pre-existing unrelated failure).
- [x] No commit/push/deploy; changes left in worktree for review.

---

## Stage 0.1 — exactly-once de-identification and encrypted AI traces (continuation)

Continued in the SAME worktree (ws_3424df886a2a43cc94d6182ba790b991). No new worktree, no
commit/push/deploy, production `/opt/medical-assistant-bot` untouched (its pre-existing
dirty state `tenancy.py`/`webapp.py` + untracked `backups/` verified unchanged: mtimes are
Dec 15-17, only the worktree files below were written).

### 1. Exactly-once de-identification (transport boundary)
- `deid.prepare_outbound()` remains the ONLY redaction pass; the single sanctioned call
  site is `ai_provider.chat_completion()` (one increment of the test-visible
  `deid.outbound_counter()` per outbound request, before any network I/O).
- `ai_provider.answer_archive_question()` passes RAW local messages to `chat_completion()`;
  no caller-side `prepare_outbound()` exists anywhere (AST-verified: the only
  `requests.post` in `ai_provider.py` is the transport, `AIAnalise.py` has zero executable
  network calls, `webapp.py` post is Yandex OAuth only).
- Retries reuse the ONE sanitized payload (bounded: <=3 attempts / ~110s); no re-sanitize.
- Blocked payloads (bytes/NUL/multimodal/non-string/non-list) raise `OutboundBlocked`,
  make NO network call, and do NOT complete a deid pass (counter stays 0).
- Trace diagnostics record ONLY the sanitized outbound form via the encrypted
  `ai_trace_log.emit_protected()` path; `answer_archive_question` fallback emits the
  request/raw-response/visible records itself when a mocked/legacy transport bypassed
  `chat_completion` (never raw pre-deid content). No spoofable bypass marker exists
  (verified by scan for skip/bypass/already_sanitized flags).
- `assistant_routes._structured_archive_answer` (planner + document/intelligent-search
  flows) and `AIAnalise.answer_question`/`classify_with_ai` all go through the boundary.

### 2. Stable pseudonym key
- `deid.provision_local_secret()` is fail-closed: `required` is accepted for compat but
  IGNORED (always required). Resolution: env var -> env var naming a key FILE -> default
  key FILE under `DEID_SECRET_DIR` (default `~/.config/medical-assistant`).
- File 0600 / immediate parent 0700 / owner check; symlinks rejected; existing key is
  NEVER silently rotated (read back verbatim, stable across `reload_pseudonym_key()` and
  process restarts); malformed/too-short/whitespace-only/single-byte files fail closed;
  missing/unwritable key path raises (no ephemeral fallback); atomic exclusive 0600 tmp +
  link create.
- `.env.example` documents the provisioning order, the 0600/0700 rule, and the
  backup/rotation semantics (rotation is an explicit operator action; lost key invalidates
  stored pseudonyms and encrypted trace blobs). Stale "consent on upload" wording replaced
  with the mandatory-de-identification wording.

### 3. Name detection (offline RU/EN, conservative)
- Label-anchored names (Пациент:/ФИО:/Врач:/patient_name=/"doctor":, inflected forms,
  initials "Иванов И.И.") are always redacted; filename/metadata redaction runs before
  date shifting so slash dates are handled.
- Free-prose single-token redaction fires only on strong name signals: known given names
  + Russian inflected surname endings (Иванов/Иванова/Иванову/Ивановым,
  Петров/Петрова/Петрову/Петровым, -ко/-чук/-швили/-дзе...) and English endings.
  Verified: "Иванов пришёл на приём." -> [PATIENT_n] with "приём" preserved, and
  "Петрову 500 мг парацетамола." redacts the name but keeps "500 мг парацетамола".
- Clinical destruction avoided by deny-lists (adjective endings -ский only redacted when
  the stem is surname-derived; medical/drug/prose vocab deny-listed incl. inflections).
- Honest documented residual limitation: unknown capitalized prose words without a name
  signal survive (e.g. "Сводный отчёт по архиву." passes through). Tests encode exactly
  this conservative policy (redact strong signals; preserve non-name clinical prose).

### 4. Protected AI traces (encrypted at rest, fail closed)
- `ai_trace_log.emit_full()` has NO plaintext path: the legacy
  `AI_TRACE_FULL_CONTENT_ENABLED` flag is inert (cannot enable plaintext nor disable
  encryption). `emit_protected()` stores already-sanitized outbound payloads WITHOUT
  re-running de-identification (preserves exactly-once in the trace).
- Records: AES-256-GCM AEAD via `cryptography.hazmat.primitives.ciphers.aead.AESGCM`
  (replaces the custom HMAC-SHA256 PRF counter-mode + XOR + encrypt-then-MAC). A fresh
  96-bit nonce (`os.urandom(12)`) per record; authenticated associated data (AAD)
  binds the envelope `v`, `trace_id`, `ts` and `stage` so tampering with any plaintext
  envelope field or the ciphertext fails closed on decrypt. Envelope remains
  `nonce`/`ct`/`tag`/`v=1` (base64) in a separate `ai_trace_protected.jsonl`; outer
  envelope carries only trace_id/ts/stage plaintext for correlation. Required fields:
  sanitized outbound payload, provider raw response, processed/visible answer, stage
  timing, provider/model, token counts, errors/retries — all correlated by trace_id.
- Key length is validated (AES-GCM requires 16/24/32 bytes); invalid-length keys fail
  closed on both write and read. If `cryptography` is unavailable, protected writes
  and reads fail closed with a metadata-only error; never plaintext.
- Ordinary log (`emit()`) is metadata-only: content-like field names are dropped at any
  depth; secret/auth-named fields dropped; bearer/API-key-looking values scrubbed.
- Key provisioning: `AI_TRACE_PROTECTION_KEY` env -> key FILE -> default file under
  `DEID_SECRET_DIR`, strict 0600/0700, fail closed (`TraceProtectionError`) when the key
  cannot be provisioned or the protected store is unwritable; a metadata-only
  `.content_protection_failed` marker is written to the ordinary log on failure.
- Authorized readback (`read_protected_trace_records`, key= or env), AES-GCM AAD
  tamper detection (envelope trace_id/stage/ts/v tampering fails decryption),
  wrong-key refusal, invalid-key-length refusal. `read_protected_trace_records(... key=...)` added.
- Tests: ciphertext-on-disk has no plaintext under every legacy flag value ("true",
  "false", "1", "yes"); authorized decrypt readback + wrong-key failure; AAD tamper
  detection (stage/trace_id/v/ciphertext tamper all fail closed); invalid key length
  fails closed on write and read; missing-key and unwritable-path fail closed with
  metadata-only marker; metadata-only emission drops content fields; correlation
  between protected and ordinary log; exactly-once: direct chat_completion,
  classification, archive Q&A, document flow (AIAnalise), and a retry (429 then ok)
  all show outbound_counter() == 1 with an identical sanitized payload on retry;
  blocked payload = 0 passes and no network call; no bypass marker.

### 4.1 Stage 0.1.2 — bind trace decryption to the requested trace_id
- `ai_trace_log.decrypt_protected_trace(trace_id, envelope, key=None)` no longer
  silently ignores the caller-supplied expected trace_id. It now verifies the
  expected trace_id exactly matches the envelope's trace_id BEFORE decrypting, and
  constructs the AES-GCM AAD from the verified expected ID (AAD composition and the
  envelope format `nonce`/`ct`/`tag`/`v=1` are unchanged). A mismatch fails closed
  with `TraceProtectionError`; no plaintext is returned.
- `read_protected_trace_records(trace_id=...)` now passes the caller-requested
  trace_id to `decrypt_protected_trace` (instead of the envelope's own trace_id), so
  the readback is bound end-to-end to the requested trace_id; the existing filter
  still skips non-matching envelopes (returns []). When no trace_id is requested
  (read-all), the envelope's own trace_id is passed (trivially matches).
- Tests added (tests/test_ai_trace_log.py): `test_decrypt_rejects_trace_id_mismatch`
  (correct trace_id decrypts; a different trace_id and an empty trace_id both fail
  closed) and `test_read_protected_trace_records_binds_requested_trace_id` (the read
  path returns only the requested trace's records; a non-matching requested id
  yields []; an envelope whose stored trace_id is rewritten to the requested id
  still fails closed because the AAD was bound to the original).
- `deid.py` and unrelated behavior were not modified.

### Validation (worktree-local, no external provider calls)
- `python3 deid.py` -> `deid selftest: True`.
- `python3 -m py_compile deid.py ai_provider.py ai_trace_log.py AIAnalise.py assistant_routes.py main.py webapp.py ai_consent.py tests/*.py` -> COMPILE OK.
- `python3 -m pytest tests/test_ai_trace_log.py -q -p no:cacheprovider` -> 12 passed (10 prior + 2 new Stage 0.1.2: trace_id mismatch rejection, read-path trace_id binding).
- `python3 -m pytest tests/ -q -p no:cacheprovider` -> 372 passed, 1 failed, 242 subtests
  passed. The single failure is pre-existing and unrelated (confirmed by git stash of ALL
  worktree changes: `tests/test_patient_memory.py::PatientMemoryTests::test_fresh_identical_measurement_does_not_need_an_update_proposal` also fails on clean base commit 4308462). All Stage 0.1 tests pass (tests/test_deid.py 23, tests/test_ai_trace_log.py 12, tests/test_ai_provider_conversation.py 15, plus regression updates).
- AST egress search: `requests.post/get/put/patch/urlopen` call sites exist only in
  ai_provider.py (transport, after prepare_outbound) and webapp.py Yandex OAuth (auth,
  no medical payload); `oauth_server.py` uses aiohttp discovery only and imports no AI
  provider functions.

### Residual risks (honest, documented — not bugs)
- Unlabeled single-token names that carry no strong name signal (rare/novel names,
  non-inflected capitalized words) may survive redaction by design (clinical-prose
  preservation). Label-anchored and strong-signal names are always redacted.
- Exact-once is enforced structurally (single call site + test-visible counter); the
  counter is test-visible only and never embedded in payloads.
- Trace transport writes are best-effort: if the trace key is unprovisioned the
  protected write fails closed (no plaintext) and a metadata failure marker is emitted,
  but the medical answer itself is not blocked (availability for a medical assistant);
  `emit_full`/`emit_protected` callers that require the trace fail closed.
- Pseudonymization is not mathematically guaranteed anonymity; rare conditions, exact
  ages and fact combinations can still be re-identifying.
- Default key material lives under `~/.config/medical-assistant` (outside the worktree)
  by design — persistent local secrets, never committed; test runs that provision a
  fresh default key leave a 0600 file there (harmless, and tests normally point
  DEID_SECRET_DIR at temp dirs).
- deid.py / tests/test_deid.py remain untracked (worktree-local by task constraints).
- AES-GCM nonce reuse would be catastrophic; the implementation uses `os.urandom(12)` per
  record (fresh 96-bit nonce each time). The random source is the OS CSPRNG; no key or
  nonce is ever reused deterministically. The 96-bit nonce space is large enough that
  accidental collision is negligible for the expected trace volume.
- AAD binds only the envelope's `v`/`trace_id`/`ts`/`stage` fields. Other envelope fields
  (e.g. `nonce` itself) are not AAD-bound; however AES-GCM already authenticates the
  ciphertext+tag, so modifying `nonce` or `ct`/`tag` causes decryption failure. The AAD
  specifically prevents an attacker from re-packaging a valid ciphertext under a different
  envelope metadata (e.g. changing the stage label of a record).
- The `cryptography` package is a required dependency (`cryptography==44.0.0` in
  requirements.txt, installed 41.0.7 in this worktree). If the package is absent at
  runtime, protected writes and reads fail closed with a metadata-only error. No
  fallback crypto is implemented.
