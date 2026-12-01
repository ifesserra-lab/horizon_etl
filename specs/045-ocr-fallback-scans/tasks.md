---

description: "Task list for spec 045 OCR fallback for scanned project documents"
---

# Tasks: OCR fallback for scanned project documents

**Input**: Design documents from `/specs/045-ocr-fallback-scans/`
**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/ (ocr-engine-port.md, extraction-stage.md), quickstart.md

**Tests**: Requested (FR-015, SC-008). In every story the tests come first and must fail before implementation. All tests run offline and without the OCR model: OCR engines are fakes behind the port (`FakeEngine`), the Mistral 429 is a `FakeSDKError` with `status_code = 429`, `liteparse` is a fake module injected in `sys.modules`, `.docx` files are built in `tmp_path` with `zipfile`, PDFs are synthetic (`%PDF-` header or `pypdf`-written pages). No test calls Mistral.

**Execution**: Strictly sequential, in ID order, one atomic task at a time. Tasks marked [P] touch only separate prose/config files and are the only ones that may run in parallel. Python is `/home/henriq/Projects/gith/horizon_etl/.venv/bin/python` (no `uv run`, it deletes `.venv`). Never stage `data/exports/*.zip`; do not push. Never log or write OCR text (FR-014).

**Plan warning (applies to every test task)**: the existing tests in `tests/test_project_files_strategy.py` and `tests/test_project_enrichment.py` replace `agent_sigpesq.extraction.ProjectExtractor` with a fake whose `extract_project` never calls `text_for`, and their PDFs are 13-byte fakes. Therefore every check that reads a PDF (embedded text, placeholder, encryption, OCR order) lives inside the subclass's `text_for`, never in `extract_json` or before `extract_project`. Only the first-8-bytes / zip-namelist sniff for `ole2` / `unknown` may run in `extract_json`, and it must still let the existing 13-byte fake PDFs through (they start with `%PDF-`).

## Format: `- [ ] [TaskID] [P?] [Story?] Description`


## Phase 1: Setup

- [X] T001 Verify pytest, black 24.10.0, isort 5.13.2 and flake8 in `.venv` (`.venv/bin/python -m pytest --version`, `-m black --version`, `-m isort --version`, `-m flake8 --version`); CI pins black 24.10.0 / isort 5.13.2, so note any local version difference (do not reformat unrelated files).
- [X] T002 Run the baseline `.venv/bin/python -m pytest -q` and record the pass count in the task notes so later regressions are attributable.
- [X] T003 Run `git grep -n "extract_json\|_count_pdfs\|monkeypatch\|financiamento" -- src tests` and list every caller/test of `SigPesqProjectFilesAdapter.extract_json` and the existing `moeda` monkeypatch in `src/adapters/sources/sigpesq/project_files.py` (feeds T031 and T034); confirm `tests/test_project_files_zip_reuse.py` does not assert the stats key `pdfs`.
- [X] T004 Add `liteparse==2.21.5` to `requirements.txt` and to the dependencies in `pyproject.toml` with a comment (Apache-2.0 package; model OCRia-nano-1 has its own licence; must stay optional at runtime, see research R8); install it with `.venv/bin/python -m pip install liteparse==2.21.5` and confirm `.venv/bin/python -c "import liteparse"` works. Do not pull the model.
- [X] T005 Create the empty modules with only a module docstring: `src/core/ports/ocr_engine.py`, `src/core/logic/project_text_source.py`, `src/adapters/sources/sigpesq/project_extractor.py`, `src/adapters/sources/sigpesq/local_ocr.py`; confirm each imports with `.venv/bin/python -c "import src.core.ports.ocr_engine, src.core.logic.project_text_source, src.adapters.sources.sigpesq.project_extractor, src.adapters.sources.sigpesq.local_ocr"`.

**Checkpoint**: baseline suite green, modules importable.

---

## Phase 2: Foundational (port, shared pure types, test doubles)

- [X] T006 Define in `src/core/ports/ocr_engine.py` the `OcrEngine` Protocol (`source`, `failure_prefix`, `is_paid`, `read(path) -> tuple[str, Optional[int]]`) and the exceptions `OcrFailure`, `OcrRateLimited`, `OcrUnavailable`, `OcrTimeout`, `OcrFailed` exactly per `contracts/ocr-engine-port.md`; pure Python, no third-party import, exceptions never carry document text.
- [X] T007 Create `tests/ocr_fakes.py` with `FakeEngine(source, failure_prefix, is_paid, script)` (`read` returns or raises the next scripted item and records calls; `close()` records a call), `FakeSDKError(Exception)` with `status_code`, and helpers to write a synthetic text PDF with `pypdf`/raw bytes and a synthetic image-only PDF in `tmp_path`.
- [X] T008 Write failing tests in `tests/test_project_text_source.py` (part 1: foundations) for `data-model.md` sections 3, 4, 6, 7: `is_usable(text, min_chars)` (strip, threshold 400 boundary), `parse_ocr_order` (`mistral-first` default, `local-first`, case-insensitive, invalid value returns default plus one warning flag), `parse_local_ocr_timeout` (default 60, float > 0, invalid/zero/negative returns default plus warning flag), `PaidOcrBreaker` (`open` false at start, `trip()` returns True only the first time), `TextResult` and `NoText(kind, failures)`, and `ExtractionStats` (zeroed dict shape of data-model section 5, `record_failures`, invariant `skipped + reused + extracted + sum(outcomes) == files`, `by_source` sums to `extracted`).
- [X] T009 Implement in `src/core/logic/project_text_source.py` the foundations: `TextResult`, `NoText`, `is_usable`, `parse_ocr_order`, `parse_local_ocr_timeout`, `PaidOcrBreaker`, `ExtractionStats`, label constants; no adapter or third-party import (`MIN_PDF_TEXT_CHARS` is passed in as a parameter, never copied). Until T008 passes.

**Checkpoint**: phase tests green before moving on.

---

## Phase 3: User Story 1 - Scanned project documents are extracted (P1) MVP

**Goal**: an image-only PDF is read by the local OCR when paid OCR fails or is empty, and a JSON is written.

**Independent Test**: fake extractor base + `FakeEngine` paid raising `OcrRateLimited` and `FakeEngine` local returning 500 characters: `text_for` returns local text with source `ocria-nano`; later scans skip paid OCR.

- [X] T010 [US1] Write failing tests in `tests/test_project_text_source.py` (part 2: `resolve_scan_text(path, engines, breaker, min_chars)`) covering US1 scenarios 1, 2, 4, 5, 6, 7: paid 429 then local ok; paid error then local ok; paid empty/short (< 400) then local ok; paid ok means local not called; `local-first` order calls local first and paid only after local failure/timeout/empty; after the first `OcrRateLimited` the breaker is open and later calls count `paid_ocr_skipped_rate_limited` without calling paid; `OcrUnavailable`/`OcrTimeout`/`OcrFailed` map to `<prefix>_unavailable`, `local_ocr_timeout`, `<prefix>_error`; all engines failing raises `NoText("no_text", failures)`; a recovered document still returns the paid failure kinds in `TextResult.failures` (FR-006); the breaker is not tripped by other paid errors (FR-002a).
- [X] T011 [US1] Implement `resolve_scan_text` in `src/core/logic/project_text_source.py` per the pseudo-code of `data-model.md` section 4 (engine order argument, breaker, failure kind labels, usable rule). Until T010 passes.
- [X] T012 [US1] Write failing tests in `tests/test_local_ocr.py` for `LiteParseOcrEngine` using a fake `liteparse` module injected with `monkeypatch.setitem(sys.modules, "liteparse", ...)` (and a fake `liteparse.models.list()`): constructor imports nothing; import failure gives `OcrUnavailable` latched with one log line; model missing or `complete=False` gives `OcrUnavailable` latched, no download attempted; success returns `(result.text, result.num_pages)` and builds `LiteParse(ocr_backend="ocria-nano", output_format="markdown", quiet=True, pool_size=1, parse_timeout=timeout_s)`; `ParseTimeoutError` gives `OcrTimeout` (engine stays ready); `ParseError` with `models not found` / `failed to initialize` gives latched `OcrUnavailable`; other `ParseError`/`OSError` gives `OcrFailed`; `close()` idempotent and exits the parser; logs carry stem and class name only, never text.
- [X] T013 [US1] Implement `LiteParseOcrEngine` in `src/adapters/sources/sigpesq/local_ocr.py` per `contracts/ocr-engine-port.md` and the state machine of `data-model.md` section 8 (lazy import inside `read`, `models.list()` probe, latch, `close()`). Until T012 passes.
- [X] T014 [US1] Write failing tests in `tests/test_project_extractor.py` (part 1: Mistral mapping) for `MistralOcrEngine`: wraps a fake extractor's `ocr_pdf`; returns `(markdown, pages)` as is; an exception with `status_code == 429` (use `FakeSDKError`, also raised from the upload/signed-url steps) becomes `OcrRateLimited`; any other exception becomes `OcrFailed` whose message is class name plus status code and never the body; `source == "ocr"`, `failure_prefix == "paid_ocr"`, `is_paid is True`.
- [X] T015 [US1] Implement `MistralOcrEngine` in `src/adapters/sources/sigpesq/project_extractor.py` (no import of `mistralai`; duck-typed on `status_code`). Until T014 passes.
- [X] T016 [US1] Write failing tests in `tests/test_project_extractor.py` (part 2: subclass over a fake base) for `build_resilient_extractor(base_class)`: the result subclasses whatever class is passed in; `text_for(path)` for a synthetic text-PDF with at least 400 stripped characters returns it with source `pdf-text` and calls no engine (US1 scenario 3); for an image-only PDF it runs `resolve_scan_text` with the injected engines/breaker and returns the text; `self.last_text` holds source and failures before the chat step; the fake base's `extract_project` calls `text_for` then a fake chat step, and the JSON path writes `_meta.fonte_texto` through the base's `finalize(…, source)`; `finalize` keeps the `financiamento.moeda` default now done by the global monkeypatch (check the current behaviour found in T003 first).
- [X] T017 [US1] Implement `build_resilient_extractor(base_class)` in `src/adapters/sources/sigpesq/project_extractor.py`: `ResilientProjectExtractor(base_class)` overriding `text_for` (pdf branch only for now: own `pypdf` embedded read, `is_usable` with `MIN_PDF_TEXT_CHARS` read from the library, then `resolve_scan_text`) and `finalize` (moves the `moeda` default out of the global monkeypatch); expose `configure(engines, breaker)` and `last_text`. All PDF reading stays inside `text_for` (plan warning). Until T016 passes.
- [X] T018 [US1] Edit `src/adapters/sources/sigpesq/project_files.py`: `_build_extractor` builds the subclass via `build_resilient_extractor(ProjectExtractor)` (lazy import as today); in `extract_json` read `SIGPESQ_OCR_ORDER` and `SIGPESQ_LOCAL_OCR_TIMEOUT` (one WARNING per invalid value, texts of `contracts/extraction-stage.md`), build `PaidOcrBreaker`, `MistralOcrEngine(extractor)`, `LiteParseOcrEngine(timeout)` ordered per the setting, hand them to the extractor, log the first 429 once (WARNING `paid OCR rate limited (HTTP 429): skipping paid OCR for the rest of this run`), and call `local_engine.close()` in a `finally`; remove the global `moeda` monkeypatch only if T016 proved the subclass `finalize` covers it.
- [X] T019 [US1] Write failing tests in `tests/test_project_files_extract_outcomes.py` (part 1) calling `SigPesqProjectFilesAdapter.extract_json` over a `tmp_path` folder with a patched `_build_extractor` factory: a scan whose paid engine raises 429 and local engine returns text produces `PJ_<stem>.json`; the second scan does not call paid OCR again; the engine `close()` is called even when extraction raises; an invalid `SIGPESQ_OCR_ORDER` logs one warning and uses the default; no network and no model needed.
- [X] T020 [US1] Make `tests/test_project_files_extract_outcomes.py` part 1 pass, fixing only `project_files.py` wiring; then run `.venv/bin/python -m pytest -q tests/test_project_files_strategy.py tests/test_project_enrichment.py tests/test_project_files_zip_reuse.py` and confirm they pass unchanged (plan warning).

**Checkpoint**: US1 independently testable; MVP.

---

## Phase 4: User Story 2 - Real text source and failure kinds are visible (P1)

**Goal**: per-source and per-failure-kind statistics, one outcome per file, loud flow log.

**Independent Test**: mixed batch (text PDF, scan read locally, paid failure) shows `by_source`, `ocr_failures` and the invariant; the flow logs an ERROR line when an engine is down.

- [X] T021 [US2] Write failing tests in `tests/test_project_files_extract_outcomes.py` (part 2) for the stats dict of `data-model.md` section 5: keys `files`, `skipped`, `reused`, `extracted`, `errors`, `by_source`, `outcomes`, `ocr_failures` (all FR-005 kinds present as zeros); `by_source` counts the `_meta.fonte_texto` of each written JSON (`pdf-text`, `ocria-nano`, `ocr`); a document recovered by local OCR after a paid 429 still shows `paid_ocr_rate_limited` (FR-006, US2 scenario 3); a chat-step exception (fake `extract_project` raising after `last_text` is set) counts `outcomes.chat_error`, adds the failures, and writes no JSON; `NoText` counts its outcome; the invariant holds on every scenario; the stats `pdfs` key is gone and `files` replaces it.
- [X] T022 [US2] Edit `src/adapters/sources/sigpesq/project_files.py` `extract_json` to build and return the `ExtractionStats` dict, count each file under exactly one of skipped / reused / extracted / an outcome, add `last_text.failures` to `ocr_failures` for extracted and failed documents, read `_meta.fonte_texto` from the written JSON for `by_source`, rename `_count_pdfs` to a file counter and update the "PDFs" wording of the start log line and module docstring (`<files> files | <skipped> already extracted | <n> to extract`), and emit the per-file log lines of `contracts/extraction-stage.md` (no document text). Until T021 passes.
- [X] T023 [US2] Write failing tests in a new `tests/test_project_files_flow_log.py` for `src/flows/sigpesq/project_files.py` with the adapter faked (inspect how the flow is invoked in existing tests first, call `.fn` if it is a Prefect flow): logs `Extraction outcomes: …`, `Text sources: …`, `OCR failures: …` at INFO; logs an ERROR line when `paid_ocr_rate_limited + paid_ocr_error > 0` or `local_ocr_unavailable > 0`, worded so an engine outage is visible even when no document was lost (SC-004); no ERROR line when all counts are zero; the flow state/result is unchanged.
- [X] T024 [US2] Edit `src/flows/sigpesq/project_files.py` to log the summary and the conditional ERROR line (counts and class names only), keeping `telegram_flow_state_handlers()` and the flow result untouched. Until T023 passes.

**Checkpoint**: statistics and flow log tests green.

---

## Phase 5: User Story 3 - Placeholders are their own outcome (P2)

**Goal**: "arquivo anexado no projeto" documents reported as `placeholder`, zero errors, no OCR or chat call.

**Independent Test**: a small PDF with the placeholder text: no engine called, no JSON, `outcomes.placeholder == 1`, `errors == 0`.

- [X] T025 [US3] Write failing tests in `tests/test_project_text_source.py` (part 3) for `normalize_text` (NFKD, drop combining marks, `casefold`, collapse whitespace) and `is_placeholder(text, min_chars)`: `"ARQUIVO \nANEXADO \nNO PROJETO"` is true; accents/case/spacing variants true; same phrase inside a text of 400 or more characters is false (usable text wins); other short text is false; file size is never an input.
- [X] T026 [US3] Implement `normalize_text` and `is_placeholder` in `src/core/logic/project_text_source.py`. Until T025 passes.
- [X] T027 [US3] Write failing tests in `tests/test_project_extractor.py` (part 3): `text_for` on a synthetic PDF whose embedded text is the placeholder raises `NoText("placeholder")` before any engine is called (assert `FakeEngine.calls == []`); a short non-placeholder scan still goes through the OCR order (US3 scenario 2); an encrypted PDF that `decrypt("")` cannot open and a corrupt PDF raise `NoText("unreadable_pdf")` with no engine call.
- [X] T028 [US3] Edit `build_resilient_extractor` in `src/adapters/sources/sigpesq/project_extractor.py`: in the `pdf` branch of `text_for`, after the usable-text check and before OCR, apply `is_placeholder`; add the `unreadable_pdf` handling (`pypdf` error or `decrypt("")` failure). Keep every PDF read inside `text_for`. Until T027 passes.
- [X] T029 [US3] Write failing tests in `tests/test_project_files_extract_outcomes.py` (part 3): a folder with a placeholder PDF, an unreadable PDF and a normal one: `outcomes.placeholder == 1`, `outcomes.unreadable_pdf == 1`, `errors` counts only unreadable/no_text/chat_error (placeholder contributes 0, SC-002), no JSON for placeholder/unreadable, INFO line `<stem> placeholder ("arquivo anexado no projeto"); not an error`, invariant holds.
- [X] T030 [US3] Make `tests/test_project_files_extract_outcomes.py` part 3 pass by routing `NoText(kind)` in `extract_json` to `outcomes[kind]` (plus its failures) in `src/adapters/sources/sigpesq/project_files.py`, then rerun the T020 regression command.

**Checkpoint**: placeholder outcome tests green.

---

## Phase 6: User Story 4 - Real file type by content, .docx read (P2)

**Goal**: classify by signature, read `.docx` with the stdlib, report `.doc`/unknown by name.

**Independent Test**: a ZIP-signature file named `.pdf` is read as `docx`; an OLE2 file counts `unsupported_type` with its name logged.

- [X] T031 [US4] Write failing tests in `tests/test_project_text_source.py` (part 4) for `kind_from_signature(head, zip_names)`: `%PDF-` is `pdf`; `PK\x03\x04` with `word/document.xml` is `docx`; zip without it is `unknown`; `D0 CF 11 E0 A1 B1 1A E1` is `ole2`; empty/garbage head is `unknown`; extension is never an input.
- [X] T032 [US4] Implement `kind_from_signature` in `src/core/logic/project_text_source.py`. Until T031 passes.
- [X] T033 [US4] Write failing tests in `tests/test_project_extractor.py` (part 4) for `sniff_document(path)` (reads 8 bytes and, for a zip, the namelist; bad zip or unreadable file gives `unknown`) and `read_docx_text(path)` (stdlib `zipfile` + `xml.etree.ElementTree` over `word/document.xml`; paragraphs separated by newlines, runs concatenated, tabs and breaks handled; builds fixtures in `tmp_path`, no LibreOffice), and for `text_for` on a docx: a text of at least 400 characters returns source `docx` with no engine call; a docx below the threshold raises `NoText("no_text")`; a `.pdf`-named docx is read as docx (US4 scenario 1).
- [X] T034 [US4] Implement `sniff_document` and `read_docx_text` in `src/adapters/sources/sigpesq/project_extractor.py` and add the `docx` branch to `text_for` (source `docx`). Until T033 passes.
- [X] T035 [US4] Write failing tests in `tests/test_project_files_extract_outcomes.py` (part 4): the folder listing includes files of any extension (`.docx`, `.doc`, `.bin`), sorted, with `limit` applied to the full list; an OLE2 file and an unknown file count `outcomes.unsupported_type` with a WARNING `<file> unsupported type (<kind>); not extracted`, no JSON; a folder with only unsupported files builds no extractor and needs no API key (assert the factory is never called); a docx with a `.pdf` name produces a JSON with `fonte_texto == "docx"` (SC-005); the 13-byte fake PDFs used by existing tests still pass the sniff.
- [X] T036 [US4] Edit `extract_json` in `src/adapters/sources/sigpesq/project_files.py`: list every regular file (not only `*.pdf`), sniff with `sniff_document` + `kind_from_signature` only for the first-bytes decision (no PDF read here), count `unsupported_type` before building the extractor, and skip building the extractor when nothing is left (`contracts/extraction-stage.md` steps 1, 4, 5). Until T035 passes, then rerun the T020 regression command.

**Checkpoint**: signature and docx tests green.

---

## Phase 7: User Story 5 - Weekly workflow stays resilient (P1)

**Goal**: dependency installed, model cached, every failure of the local engine degrades.

**Independent Test**: package absent or model hidden: stage finishes, scans counted under `local_ocr_unavailable`/`no_text`, flow state unchanged.

- [X] T037 [US5] Write failing tests in `tests/test_project_files_extract_outcomes.py` (part 5) for degradation: a local engine that raises `OcrUnavailable` on every scan logs once (ERROR, texts of `contracts/ocr-engine-port.md`), scans count `local_ocr_unavailable` and `outcomes.no_text`, other documents (text PDF, docx, placeholder) are still processed, `extract_json` returns normally; a per-document `OcrTimeout` counts `local_ocr_timeout` and the next document is processed (FR-012).
- [X] T038 [US5] Make part 5 pass (fix only logging/wiring in `src/adapters/sources/sigpesq/project_files.py` or `local_ocr.py`; log the unavailable message once per run, not per file).
- [X] T039 [US5] Add to `tests/test_local_ocr.py` one optional test that runs only when `liteparse` is importable (`pytest.importorskip`): `LITEPARSE_MODEL_DIR` pointing at an empty `tmp_path` folder makes the real `LiteParseOcrEngine` raise `OcrUnavailable` without downloading anything (SC-008); run it with and without the model.
- [X] T040 [US5] Edit `.github/workflows/weekly-etl.yml`: after "Create virtual environment and install dependencies" add the three steps of `contracts/extraction-stage.md` (restore with `actions/cache/restore@v4`, key `liteparse-ocria-nano-1.0.0`, path `~/.cache/liteparse/models`; pull with `.venv/bin/lit models pull ocria-nano@1.0.0 --quiet` guarded by `cache-hit != 'true'` and `continue-on-error: true`; save with `actions/cache/save@v4` when the pull succeeded, `continue-on-error: true`). No new secret, no new env variable. Validate the YAML with `.venv/bin/python -c "import yaml,sys; yaml.safe_load(open('.github/workflows/weekly-etl.yml'))"`.
- [X] T041 [US5] Edit `Makefile`: add the `ocr-model` target (`@.venv/bin/lit models pull ocria-nano@1.0.0`, help text from the contract) and mention the fallback in the `extract-project-files` help; update the help/dependency strings of `src/adapters/sources/sigpesq/project_files_strategy.py` (`EXTRACTION_DEPS`) to mention `liteparse` and `make ocr-model`; run `.venv/bin/python -m pytest -q tests/test_project_files_strategy.py`.

**Checkpoint**: degradation tests and workflow YAML valid.

---

## Phase 8: User Story 6 - Existing safeguards and privacy hold (P2)

**Goal**: resumability, archive reuse and no OCR text anywhere in logs or exports.

**Independent Test**: re-run after a completed run: zero OCR/chat calls; a JSON from a scan holds only schema fields and `_meta`.

- [X] T042 [US6] Write failing/guard tests in `tests/test_project_files_extract_outcomes.py` (part 6): a stem with an existing `PJ_<stem>.json` counts `skipped` and no engine or chat call is made (also when `force=False` after a first run); a stem restored from the archive counts `reused` and runs before any extractor/OCR is built; `force=True` reprocesses; with `caplog`, assert no log record contains the fake OCR text; assert the written JSON keys are only the schema fields plus `_meta` and the OCR text appears in no value except through the fake chat step's mapped fields.
- [X] T043 [US6] Make part 6 pass if anything fails (fix wiring only; do not change the archive rules R11-R15 of spec 013); rerun `tests/test_project_files_zip_reuse.py` unchanged.

**Checkpoint**: all six stories green.

---

## Phase 9: Polish & Cross-Cutting Concerns

- [X] T044 [P] Edit `.env.example`: document `SIGPESQ_OCR_ORDER=mistral-first` and `SIGPESQ_LOCAL_OCR_TIMEOUT=60` as commented defaults and add a note on `LITEPARSE_MODEL_DIR` (default `~/.cache/liteparse/models`).
- [X] T045 [P] Edit `docs/operations/automation.md`: one line on the local OCR fallback (order, `SIGPESQ_OCR_ORDER`, model cache key `liteparse-ocria-nano-1.0.0`, `make ocr-model`, degradation when the model is missing).
- [X] T046 [P] Edit `docs/backlog.md`: add an item for the placeholder download defect (the SigPesq download picks the wrong control, so 15 documents arrive as "ARQUIVO ANEXADO NO PROJETO"; out of scope of spec 045, FR-016), following the format of the existing items.
- [X] T047 Review `git diff` for stray logging of document text, `print` calls, hard-coded paths, and edits to the external `agent_sigpesq` library (must be none, FR-003); confirm `data/exports/*.zip` are not staged.
- [X] T048 Run `.venv/bin/python -m black --check` and `.venv/bin/python -m isort --check-only` (black 24.10.0 / isort 5.13.2 as CI; if the local versions differ, only format the files changed by this feature) on every changed `.py` file, plus `.venv/bin/python -m flake8` on them; fix and rerun until clean.
- [X] T049 Run the offline feature tests from `quickstart.md` section 2: `.venv/bin/python -m pytest -q tests/test_project_text_source.py tests/test_project_extractor.py tests/test_project_files_extract_outcomes.py tests/test_local_ocr.py tests/test_project_files_flow_log.py tests/test_project_files_zip_reuse.py tests/test_project_enrichment.py tests/test_project_files_strategy.py`, then the same with `LITEPARSE_MODEL_DIR` pointing at an empty folder created under the scratchpad (SC-008).
- [X] T050 Run the full suite `.venv/bin/python -m pytest -q` and compare with the T002 baseline (only new tests added, no regression); then `make ci-check` if the target exists.
- [X] T051 Walk `quickstart.md` sections 3-5 only if the model is installed locally (print counts only, never text; stop if the Mistral key would be used for anything but the chat step); otherwise record that they were skipped. Then stage only the changed source, test and docs files by name (never `data/exports/*.zip`), and do not push.

---

## Dependencies & Execution Order

- Phases run in order 1 to 9; within a phase tasks run strictly in ID order.
- Phase 2 blocks all stories. US1 (MVP) comes first; US2 depends on US1 wiring (T018); US3 and US4 extend `text_for` and `extract_json` built in US1/US2; US5 is mostly verification plus CI files; US6 is a guard pass.
- Tests precede implementation in every story (T008/T009, T010/T011, ...).
- Only T044 to T046 are [P] (separate prose files).
- Files edited in several stories (`project_files.py`, `project_extractor.py`, `test_project_files_extract_outcomes.py`, `test_project_text_source.py`) is why execution is sequential.

## Parallel Example

```bash
# Phase 9 prose tasks, the only parallel ones:
Task: "Edit .env.example (T044)"
Task: "Edit docs/operations/automation.md (T045)"
Task: "Edit docs/backlog.md (T046)"
```

## Implementation Strategy

### MVP first (User Story 1)

1. Phases 1 and 2.
2. Phase 3 (T010-T020): scans are extracted through local OCR with the breaker, order setting and engine cleanup.
3. Stop and validate: US1 tests plus the unchanged existing tests pass.

### Incremental delivery

US2 (visibility, also P1) next, then US5 (workflow, P1), then US3, US4, US6, then Polish. Each story ends with its checkpoint green and no regression in the T020 command.

## Follow-up after the first real run

- [X] T052 [US1] Retry the chat step on HTTP 429 with backoff (FR-017): override `extract_fields` in `src/adapters/sources/sigpesq/project_extractor.py` (`CHAT_RETRY_WAITS`, injectable `_sleep`), add the HTTP status to the "chat step FAILED" line in `src/adapters/sources/sigpesq/project_files.py`, and cover retry, give-up and no-retry-on-other-errors in `tests/test_project_extractor.py`

## Notes

- Never log or write OCR text; logs carry stem, kind, counts and exception class/status only.
- Never stage `data/exports/*.zip`; do not push.
- Every PDF-reading check is inside `text_for` (plan warning).
