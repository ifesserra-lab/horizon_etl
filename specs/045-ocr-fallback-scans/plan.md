# Implementation Plan: OCR fallback for scanned project documents

**Branch**: `045-ocr-fallback-scans` | **Date**: 2026-12-01 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/045-ocr-fallback-scans/spec.md`

## Summary

Stage 2 of the SigPesq project-files phase (`extract_json`) never extracts a
scan, because the library's only OCR (Mistral `mistral-ocr-latest`) answers
HTTP 429 on every call, and the failure hides in a generic `errors` count. It
also ignores every file that does not end in `.pdf`, and counts placeholder
documents as errors.

The fix keeps the external `agent_sigpesq` library untouched and adapts it in
this repository:

1. A **subclass of `ProjectExtractor`**, built lazily from whatever class the
   import returns (the same pattern as `project_files_strategy.py`). It
   overrides only `text_for(path)`, the one method `extract_project` calls to
   get text, plus `finalize` (which moves today's global monkeypatch of
   `financiamento.moeda` into the subclass). The chat step, prompt, schema and
   `_meta` writing stay in the library.
2. A **pure text-source policy** in `src/core/logic/project_text_source.py`:
   content signature → document kind, placeholder rule, "usable text" rule
   (`MIN_PDF_TEXT_CHARS` read from the library), OCR order
   (`SIGPESQ_OCR_ORDER`), timeout parsing (`SIGPESQ_LOCAL_OCR_TIMEOUT`), the
   per-run **circuit breaker** on paid OCR 429, and the outcome/failure labels.
   It talks to OCR engines only through a new port
   `src/core/ports/ocr_engine.py`.
3. Two **OCR engine adapters**: `MistralOcrEngine` (wraps the library's
   `ocr_pdf`, maps `status_code == 429` to `OcrRateLimited`) and
   `LiteParseOcrEngine` (OCRia-nano-1 through `liteparse`, imported lazily,
   model presence checked with `liteparse.models.list()` without downloading,
   hard per-document timeout through liteparse's own **process pool**
   `pool_size=1, parse_timeout=N`, which kills the worker on expiry).
4. A **stdlib `.docx` reader** (`zipfile` + `xml.etree.ElementTree`), no new
   dependency, no LibreOffice.
5. `extract_json` lists **every file** in the raw folder, classifies it by
   content, counts each one under exactly one outcome, and reports text
   sources and OCR failure kinds separately. The flow logs the summary and
   raises the log level when paid OCR or local OCR failed.
6. The weekly workflow installs `liteparse` (pinned in `requirements.txt` and
   `pyproject.toml`) and restores/saves the model with `actions/cache`
   restore/save steps. Pull failures never fail the run (`continue-on-error`);
   the adapter degrades to "local OCR unavailable".

Measured during planning (research R2, R3): all 9 known scans give 3 511 to
25 538 characters with OCRia-nano in 1.3 to 4.4 s each (12-core laptop,
process pool), so SC-001 (≥8/9) has margin. The four `.docx` files (including
`PJ_2855.pdf`) give 12 556 to 21 152 characters with the stdlib reader.

## Technical Context

**Language/Version**: Python ≥3.12 (local `.venv` on 3.14; CI 3.12 on `ubuntu-latest`)

**Primary Dependencies**: `agent_sigpesq[extract]` (unchanged, not edited: `ProjectExtractor`, `MIN_PDF_TEXT_CHARS`, `pypdf`, `mistralai` 1.12.x), **new** `liteparse==2.21.5` (Apache-2.0 package, no Python dependencies, abi3 wheels for manylinux x86_64/aarch64, macOS, Windows), OCRia-nano-1 model 1.0.0 (pulled once, about 60 MB, separate licence: free for research/internal use and organisations under US$2M), stdlib `zipfile`/`xml.etree.ElementTree`/`unicodedata`, loguru, Prefect.

**Storage**: files only. Reads `data/raw/sigpesq_project_files/project_files/*` (any extension); writes `data/exports/project_sigpesq_files_json/PJ_<code>.json` (unchanged schema; new `fonte_texto` values `ocria-nano` and `docx`); model cache `~/.cache/liteparse/models/ocria-nano` (or `LITEPARSE_MODEL_DIR`).

**Testing**: pytest, offline. OCR engines are test doubles behind the port; the Mistral 429 is simulated with an exception carrying `status_code = 429`; `.docx` fixtures are built in `tmp_path` with `zipfile`; PDFs are synthetic (`%PDF` header, or `pypdf`-written pages). One optional test runs only when `liteparse` is importable and points `LITEPARSE_MODEL_DIR` at an empty folder to prove "model missing → unavailable" with no download.

**Target Platform**: GitHub Actions `ubuntu-latest` (weekly, Python 3.12, 4 vCPU) and local Linux; Docker `python:3.12-slim` (glibc 2.36, wheel installs; no model, so it degrades).

**Project Type**: ETL pipeline (Prefect flows + CLI `app.py`).

**Performance Goals**: local OCR ≤ about 5 s per scan on CPU (SC-007; measured 1.3-4.4 s locally); hard bound `SIGPESQ_LOCAL_OCR_TIMEOUT` (default 60 s) per document; text documents unchanged (no liteparse import, no pool started unless a scan reaches local OCR); after the first 429, 0 s spent on paid OCR for later scans.

**Constraints**: library not edited (FR-003); no OCR text in logs or exports (FR-014, constitution V); tests without network or model (FR-015); phase stays non-critical (`extract_project_files` in the weekly orchestrator, 7200 s budget, `critical=False`); resumability and archive reuse unchanged (FR-013).

**Scale/Scope**: 329 raw files today (323 PDF, 4 docx, 2 OLE2 `.doc`); 32 without JSON (9 scans, 15 placeholders, 6 Office, 2 text PDFs); a few new files per week.

No NEEDS CLARIFICATION remains (research.md R1-R12).

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Check | Status |
|-----------|-------|--------|
| I. Ports & Adapters | New port `src/core/ports/ocr_engine.py` (`OcrEngine` protocol + typed failures). The text-source policy, kind detection from bytes, placeholder rule, env parsing and breaker live in `src/core/logic/project_text_source.py` with no adapter import. Mistral, liteparse, pypdf and zip I/O stay in `src/adapters/sources/sigpesq/`. The flow only logs the stats. | PASS |
| II. Domain-first | No new entity. The JSON is the library's `Projeto` schema; only new `_meta.fonte_texto` values. Outcome labels are ETL-only transient structures (run statistics). | PASS |
| III. Prefect + Telegram | Still `extract_project_files_flow` with `telegram_flow_state_handlers()`; no standalone script ingests. | PASS |
| IV. Audit-driven | Per-outcome, per-source and per-failure-kind counts with an invariant (outcomes add up to the number of files, SC-003); loud log lines for paid OCR failures and local OCR unavailability; every unsupported file logged by name. | PASS |
| V. LGPD | Scans can hold CPF/address (registration forms). OCR text is passed only to the existing chat step (as embedded text already is) and is never logged or written; logs carry the file stem, kind, counts and the exception class/status code only. Local OCR runs on the runner, so `local-first` sends fewer documents to a third party. Exports keep only schema fields + `_meta` (unchanged path through `finalize`). | PASS |
| Data integrity 1-3 | No database change; the JSON corpus is an input of `enrich_projects`, which keeps its own idempotency. No rule version change. | PASS |
| Data integrity 4 (identity history) | Archive reuse (`exports_canonical.zip`) unchanged and still runs before any extractor or OCR is built. | PASS |
| Data integrity 5 (raw inputs) | Raw files are only read; nothing is deleted or rewritten. Placeholders are reported, not removed (download fix is backlog, FR-016). | PASS |
| Data integrity 6 (provenance) | `_meta.extraido_em`, `arquivo` and now an exact `fonte_texto` are kept. | PASS |
| Quality gate | `make ci-check` must pass; new behaviour has offline tests; black 24.10.0 / isort 5.13.2 on changed files. | PASS (to verify at implementation) |

Post-design re-check (after Phase 1): unchanged, all PASS. No Complexity
Tracking entry.

## Project Structure

### Documentation (this feature)

```text
specs/045-ocr-fallback-scans/
├── spec.md
├── plan.md              # this file
├── research.md          # R1-R12: library seam, liteparse API, timeout, model check, 429 shape, docx reader, dependency placement, CI cache, stats shape, PII
├── data-model.md        # document kinds, text sources, outcomes, failure kinds, stats, breaker, settings
├── quickstart.md
├── contracts/
│   ├── ocr-engine-port.md        # OcrEngine protocol, failures, adapter mappings
│   └── extraction-stage.md       # order of checks, env settings, stats dict, log lines, workflow steps
├── checklists/
└── tasks.md             # /speckit-tasks (not created here)
```

### Source Code (repository root)

```text
src/
├── core/
│   ├── ports/
│   │   └── ocr_engine.py                     # NEW  OcrEngine Protocol, OcrText, OcrRateLimited/OcrUnavailable/OcrTimeout/OcrFailed
│   └── logic/
│       └── project_text_source.py            # NEW  labels, kind_from_signature, is_placeholder, is_usable,
│                                             #      parse_ocr_order, parse_local_ocr_timeout, PaidOcrBreaker,
│                                             #      resolve_scan_text(...) -> TextResult | raises NoText,
│                                             #      ExtractionStats (counts + invariant)
├── adapters/sources/sigpesq/
│   ├── project_files.py                      # EDIT extract_json: list all files, sniff, outcome counting, build engines,
│   │                                         #      close local engine in finally; _build_extractor uses the subclass;
│   │                                         #      _count_pdfs -> counts all files; module docstring
│   ├── project_extractor.py                  # NEW  build_resilient_extractor(): ResilientProjectExtractor(ProjectExtractor)
│   │                                         #      text_for override, finalize (moeda default), MistralOcrEngine,
│   │                                         #      sniff_document(path), read_docx_text(path), read_pdf_embedded(path)
│   ├── local_ocr.py                          # NEW  LiteParseOcrEngine (lazy import, models.list() probe, pool + timeout, close)
│   └── project_files_strategy.py             # EDIT EXTRACTION_DEPS / help strings mention liteparse and `lit models pull`
└── flows/sigpesq/
    └── project_files.py                      # EDIT log the extraction summary; error line when OCR failures or unavailability > 0

tests/
├── test_project_text_source.py               # NEW  pure policy: kinds, placeholder, usable, env parsing, order, breaker, invariant
├── test_project_extractor.py                 # NEW  subclass over a fake base + fake engines: US1 scenarios 1-7, docx, unreadable, placeholder
├── test_project_files_extract_outcomes.py    # NEW  extract_json over a mixed tmp folder: stats per outcome/source/failure, SC-003 sum, .doc logged
├── test_local_ocr.py                         # NEW  LiteParseOcrEngine with a fake liteparse module (import error, model missing,
│                                             #      incomplete, timeout, init failure latch, close); optional real-module empty-dir test
├── test_project_files_zip_reuse.py           # EDIT only if the stats key `pdfs` is asserted (it is not today); fixtures keep working
└── test_project_files_strategy.py            # unchanged

requirements.txt, pyproject.toml              # EDIT add liteparse==2.21.5 with a comment (licence, model, optional at runtime)
.github/workflows/weekly-etl.yml              # EDIT cache restore, `lit models pull ocria-nano@1.0.0` (continue-on-error), cache save
.env.example                                  # EDIT SIGPESQ_OCR_ORDER, SIGPESQ_LOCAL_OCR_TIMEOUT (commented defaults), LITEPARSE_MODEL_DIR note
Makefile                                      # EDIT extract-project-files help; NEW ocr-model target (`lit models pull ocria-nano@1.0.0`)
docs/backlog.md                               # EDIT backlog item: placeholder download picks the wrong control (FR-016)
docs/operations/automation.md                 # EDIT one line: local OCR fallback, model cache
```

**Structure Decision**: single project, existing layout. The library seam is
`ProjectExtractor.text_for`, so the chat step, prompt and schema stay in the
library. The existing tests replace `agent_sigpesq.extraction.ProjectExtractor`
with a fake whose `extract_project` never calls `text_for`; because the
subclass is built from whatever class the import returns, those tests keep
passing unchanged, and every classification that needs to read a PDF happens
inside `text_for`, never in `extract_json` (their fixtures are 13-byte fake
PDFs).

## Design notes

### Order of checks per file (extract_json)

1. List every regular file in `pdf_dir` (sorted; `limit` applies here).
2. Existing `PJ_<stem>.json` → `already_extracted` (unless `force`).
3. Archive reuse (unchanged) → `reused`.
4. Sniff the first 8 bytes (+ zip namelist): `ole2` / `unknown` / zip without
   `word/document.xml` → `unsupported_type`, file name logged, no extractor
   needed. These are counted before the extractor is built, so a folder of
   only unsupported files needs no key.
5. Build the extractor once (as today), plus a per-run `PaidOcrBreaker` and the
   engines in the configured order. `LiteParseOcrEngine` is constructed but
   imports nothing until a scan reaches it.
6. `extractor.extract_project(path)`; the subclass's `text_for`:
   - `docx` → `read_docx_text`; below the threshold → `NoText(no_text)`; else source `docx`.
   - `pdf` → own `pypdf` read (encrypted that `decrypt("")` cannot open, or
     any reader error → `NoText(unreadable_pdf)`); usable → `pdf-text`;
     placeholder rule → `NoText(placeholder)`; else
     `resolve_scan_text(path, engines, breaker, min_chars)`.
   - It records `self.last_text` (source + failure kinds met on the way) for
     the stats, before the chat step runs.
7. `NoText(kind)` → that outcome; any other exception → `chat_error`
   (the text stage already finished, `last_text` is set); success → write JSON,
   `extracted` + `by_source[fonte_texto]`, and add `last_text.failures` to
   `ocr_failures` (FR-006: a recovered document still shows the paid failure).
8. `finally`: close the local engine (stops the worker process).

### Breaker

`PaidOcrBreaker.open` turns true on the first `OcrRateLimited` in a run, logs
once (`paid OCR rate limited (HTTP 429): skipping paid OCR for the rest of this
run`), and from then on `resolve_scan_text` counts
`paid_ocr_skipped_rate_limited` instead of calling it. It is one object per
`extract_json` call, so it resets each run. The chat client is a different
call path and is not touched.

### Local engine lifecycle

First `read()` call: import `liteparse` (ImportError → unavailable, latched,
log once with the install hint), `models.list()` must contain `ocria-nano`
with `complete=True` (else unavailable, latched, log once with `make
ocr-model`), then `LiteParse(ocr_backend="ocria-nano",
output_format="markdown", quiet=True, pool_size=1,
parse_timeout=timeout)`. `ocr_backend` is always passed explicitly, because
the library default silently falls back to Tesseract when the model is
missing. `ParseTimeoutError` → `OcrTimeout`; a `ParseError` whose message says
the models are missing, or a worker init failure → unavailable (latched);
other `ParseError` → `OcrFailed` (`local_ocr_error`).

## Complexity Tracking

No constitution violation. One judgement call recorded in research R8:
`liteparse` is a base dependency (not an extra) even though its absence must
be tolerated, because both CI workflows install `requirements.txt` only and an
extra would need its own install step for no gain.
