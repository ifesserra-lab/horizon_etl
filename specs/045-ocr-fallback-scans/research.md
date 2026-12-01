# Research: OCR fallback for scanned project documents (spec 045)

Planning run of 2026-12-01, unattended. Every decision records its rationale
and the alternatives that were rejected. Measurements used the real raw folder
`data/raw/sigpesq_project_files/project_files/` (329 files) on a 12-core
laptop. OCR output was only counted (characters, pages, seconds); no document
text is quoted here or committed, because some scans are registration forms
with personal data. No call was made to the Mistral API during planning.

---

## R1. Seam in the external library

**Decision**: subclass `agent_sigpesq.extraction.ProjectExtractor` (built
lazily from the imported class) and override `text_for(path) -> (text,
num_pages, source)`; also override `finalize` to carry today's
`financiamento.moeda` default.

**Rationale**: `extract_project` is `codigo → text_for → extract_fields →
finalize(…, source)`. `text_for` is the only place that chooses the text, and
`finalize` writes `source` straight into `_meta.fonte_texto`. Overriding it
gives the new order, the new sources (`ocria-nano`, `docx`) and the outcome
classification without touching the chat prompt, schema or `_meta`
construction. `MIN_PDF_TEXT_CHARS` (400) is a module constant of
`agent_sigpesq.extraction.mistral_extractor` and is imported from there
(clarification Q1). The current code monkeypatches
`ProjectExtractor.finalize` on the class itself (global, repeated on every
`_build_extractor` call); moving it into the subclass removes that global
mutation with the same behaviour.

Building the subclass from whatever `from agent_sigpesq.extraction import
ProjectExtractor` returns keeps `tests/test_project_files_zip_reuse.py`
working: it swaps in a `FakeExtractor` whose `extract_project` ignores
`text_for`, and whose constructor takes no `chat_model` (the existing
`TypeError` fallback stays).

**Alternatives considered**: a wrapper that re-implements `extract_project`
(duplicates the library's pipeline and drifts when it changes); editing the
library (forbidden, FR-003); calling `extract_fields`/`finalize` from the
adapter (same drift, and breaks the existing fake).

## R2. liteparse Python API (verified on 2.21.5)

**Decision**: `from liteparse import LiteParse, models`;
`LiteParse(ocr_backend="ocria-nano", output_format="markdown", quiet=True,
pool_size=1, parse_timeout=<s>)`; `result = parser.parse(path)`; text =
`result.text`, pages = `result.num_pages`; `parser.close()` at the end of the
run (also a context manager).

**Findings** (source of `liteparse/parser.py`, `models.py`, `_pool.py`, and
real calls):

- The package is a Rust extension (`_liteparse.abi3.so` + `libpdfium.so`),
  Apache-2.0, **no Python dependencies**, 35 MB installed. Wheels:
  manylinux_2_28 x86_64/aarch64, musllinux x86_64, macOS x86_64/arm64,
  Windows; `requires_python >=3.10`. Version 2.21.5 was uploaded on
  2026-12-01 (planning day).
- `ocr_backend` default is "ocria-nano once pulled, else Tesseract". It must be
  passed explicitly, or a missing model silently turns into Tesseract.
- With `ocr_backend="ocria-nano"` and no model, `parse` raises
  `ParseError("OCR failed: ocria-nano models not found in <dir>; download them
  with `lit models pull ocria-nano`")`. It does **not** download anything
  (verified with `LITEPARSE_MODEL_DIR` pointing at an empty folder).
- `ParseResult` attributes: `text`, `pages`, `num_pages`, `total_pages`,
  `page_errors`, … (`dir()` on a real result).
- Real call on `PJ_5583.pdf` (5 pages, 0 embedded characters): 4 258
  characters in 2.4 s including the worker start.

## R3. Measurement on the 9 known scans

Process pool, one worker, `parse_timeout=60`, model 1.0.0:

| PJ | pages | characters | seconds |
|----|-------|------------|---------|
| 2369 | 3 | 5 424 | 2.29 |
| 2389 | 6 | 13 864 | 1.93 |
| 2804 | 5 | 7 925 | 1.75 |
| 3636 | 6 | 12 180 | 1.86 |
| 5434 | 8 | 20 290 | 4.36 |
| 5583 | 5 | 4 258 | 2.00 |
| 5624 | 4 | 3 511 | 1.25 |
| 5684 | 6 | 25 538 | 3.01 |
| 9194 | 7 | 16 046 | 1.96 |

All 9 are above the 400-character threshold, so SC-001 (≥8/9) depends only on
the chat step. The 4-vCPU CI runner may be 2-3× slower; still far below the
60 s bound. Worker warm-up was 0.07 s once the model files were in the page
cache.

## R4. Timeout enforcement

**Decision**: liteparse's own process pool: `pool_size=1,
parse_timeout=SIGPESQ_LOCAL_OCR_TIMEOUT`. On expiry it raises
`ParseTimeoutError` (subclass of `ParseError`) and kills and replaces the
worker, so the timed-out parse is guaranteed dead. Verified with
`parse_timeout=0.5` on `PJ_5583.pdf`: `ParseTimeoutError` after 0.63 s.

**Rationale**: without the pool, the parse runs native Rust code in-process,
and a Python thread running it cannot be stopped, so a thread timeout would leave the CPU busy and
the next document competing with a zombie parse. A hand-made `subprocess`
would duplicate what the pool already does (pickle framing, kill, respawn).
Worker start-up is excluded from `parse_timeout` by liteparse (its own 120 s
init limit), which is right: the bound is per document. One `LiteParse`
instance is kept for the whole run and closed in `finally`.

**Alternatives considered**: `concurrent.futures` thread with
`result(timeout)` (cannot kill native work); `multiprocessing` /
`subprocess` running `lit parse` (more code, same effect, CLI output parsing);
`signal.alarm` (main thread only, Prefect tasks may run in worker threads).

## R5. Checking the model without downloading

**Decision**: `liteparse.models.list()` returns `InstalledModel(name,
version, path, size_bytes, complete)`. The engine is available when an entry
named `ocria-nano` has `complete=True`. Local: `ocria-nano 1.0.0, 59 892 544
bytes, complete=True`, under `~/.cache/liteparse/models/ocria-nano` (contains
the ONNX models and its own `runtime`). `LITEPARSE_MODEL_DIR` overrides the
folder (found in the native module; verified). `models.pull` and `lit models
pull ocria-nano@1.0.0` download and verify; a version can be pinned.

A partly downloaded or corrupt cache shows `complete=False` (→ unavailable),
or fails at worker init with `ParseError("liteparse worker failed to
initialize: …")`, which the adapter also maps to unavailable (latched for the
run, logged once). Spec edge case "corrupt cache → unavailable" holds.

## R6. How a Mistral 429 surfaces

**Decision**: classify by duck typing: an exception with
`getattr(exc, "status_code", None) == 429` is `OcrRateLimited`. Everything
else from `ocr_pdf` is `OcrFailed` (`paid_ocr_error`).

**Findings** (`mistralai` 1.12.4 source in `.venv`): `ocr.process`,
`files.upload` and `files.get_signed_url` raise
`mistralai.models.SDKError("API error occurred", http_res, body)` for any 4XX
other than 422 (`HTTPValidationError`), and for 5XX. Both derive from
`mistralai.models.MistralError`, a dataclass exception with `status_code`
(from `raw_response.status_code`), `body`, `headers`. Retries are off unless
a `retry_config` is set (the library sets none), so a 429 raises on the first
response. `ocr_pdf` makes three calls (upload, signed URL, OCR); a 429 on any
of them trips the breaker, which matches "paid OCR is rate limited".

Duck typing keeps the core free of `mistralai` imports and lets tests raise a
tiny fake exception. Logs carry the class name and status only, never `body`.

## R7. .docx reader

**Decision**: stdlib `zipfile` + `xml.etree.ElementTree` over
`word/document.xml`: one line per `w:p`, `w:t` text joined, `w:tab` → tab,
`w:br`/`w:cr` → newline. Kind = docx when the file starts with
`PK\x03\x04` and the archive lists `word/document.xml`. A zip without it, or a
`BadZipFile`, is `unsupported_type`.

**Rationale**: no new dependency, about 30 lines, enough for the chat step
(which only needs the words; tables come out as one paragraph per cell).
Measured: `PJ_2855.pdf` 12 556 chars, `PJ_6422.docx` 15 951, `PJ_9209.docx`
18 240, `PJ_9210.docx` 21 152. Uses `ElementTree.fromstring` on a member of a
file downloaded from the institution's own portal; size is bounded by the
download and the parser does not resolve external entities.

**Alternatives considered**: `python-docx` (adds `lxml`, a heavy native
dependency, for a feature we use 1 % of); liteparse DOCX path (needs
LibreOffice per the vendor notes); `docx2txt` (unmaintained).

Legacy `.doc` (OLE2 `D0 CF 11 E0 A1 B1 1A E1`) stays `unsupported_type`
(clarification Q3).

## R8. Where liteparse goes (requirements vs extra)

**Decision**: `liteparse==2.21.5` in `requirements.txt` and in
`pyproject.toml` `dependencies`, with a comment (purpose, model licence,
`make ocr-model`). Exact pin.

**Rationale**: both workflows (`ci.yml`, `weekly-etl.yml`) and the Dockerfile
install `requirements.txt` only; an extra would need extra install lines in
three places. The wheel has no dependencies and exists for every platform the
team uses (Linux, macOS), so it cannot break an install. Runtime absence is
still handled (lazy import, FR-011), which covers a stale `.venv`. The exact
pin is because the release is one day old and ships a native binary: an
upgrade should be a deliberate change, and the model version pulled in CI
(`ocria-nano@1.0.0`) is pinned to match.

**Alternatives considered**: optional extra `[ocr]` (more install wiring, no
benefit); `>=2.21.5,<3` (house style for pure-Python libs, but lets a
just-published native build change OCR output silently).

## R9. CI model cache

**Decision**: in `weekly-etl.yml`, after "Create virtual environment and
install dependencies":

1. `actions/cache/restore@v4`, id `ocr-model`, path
   `~/.cache/liteparse/models`, key `liteparse-ocria-nano-1.0.0`.
2. "Pull the local OCR model", `if: steps.ocr-model.outputs.cache-hit !=
   'true'`, `continue-on-error: true`, `id: ocr-pull`, run
   `.venv/bin/lit models pull ocria-nano@1.0.0 --quiet`.
3. `actions/cache/save@v4`, `if: steps.ocr-pull.outcome == 'success'`, same
   path and key.

**Rationale**: the combined `actions/cache` saves only in its post step and
only when the job succeeds; a failed weekly would then re-download every
week. Split restore/save stores the model right after a good pull. A failed
pull leaves no cache entry and the run continues; the adapter reports "local
OCR unavailable" (US5 scenario 3). The key carries the model version, so
changing the pin invalidates the cache.

`ci.yml` gets no model: tests never need it (SC-008).

## R10. Settings

`SIGPESQ_OCR_ORDER` ∈ {`mistral-first` (default), `local-first`},
case-insensitive and stripped; empty/unset → default silently; anything else →
one warning, default. `SIGPESQ_LOCAL_OCR_TIMEOUT`: float seconds > 0; empty →
60; non-number or ≤ 0 → one warning, 60. Parsed once per `extract_json` call
by pure functions returning `(value, warning_or_None)`, so tests need no
`monkeypatch` of logging. Documented in `.env.example` (commented defaults).

## R11. Statistics shape and invariant

**Decision**: the stats dict keeps `extracted`, `skipped`, `reused`, `errors`
(the reuse tests assert them) and adds `files`, `by_source`, `outcomes`,
`ocr_failures`. `pdfs` is renamed `files` (no reader of the key exists in
`src/` or `tests/`). Every file lands in exactly one of: `skipped`
(already extracted), `reused`, `extracted`, or one `outcomes` key
(`placeholder`, `unsupported_type`, `unreadable_pdf`, `no_text`,
`chat_error`), so their sum equals `files` (SC-003); a test asserts it.
`errors` = `unreadable_pdf + no_text + chat_error` (placeholder and unsupported
are not errors, FR-007/US3). `ocr_failures` counts attempts per document and
kind and is independent of the outcome, so a recovered scan still shows its
paid failure (FR-006). Full table in data-model.md §5.

## R12. Personal data

Scans include student registration forms (names, CPF, SIAPE, addresses were
visible in OCR output during planning). Rules: never log OCR or docx text, or
the first characters of it; log the stem, kind, counts, seconds, exception
class and status code. The text goes only to `extract_fields` (the same
Mistral chat endpoint embedded text already goes to, so no new recipient).
`mistral-first` uploads the file to Mistral OCR (as today); `local-first`
avoids that upload for scans. Exports keep only schema fields + `_meta`
(unchanged `finalize` path); the raw text is never stored. Test fixtures are
synthetic.
