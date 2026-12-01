# Feature Specification: OCR fallback for scanned project documents

**Feature Branch**: `045-ocr-fallback-scans`

**Created**: 2026-12-01

**Status**: Draft

**Input**: User description: "Scanned SigPesq project documents are never extracted because the paid OCR service always fails. Add a local OCR engine used when the paid one fails, record the real text source and the failure kinds, detect the real file type, report placeholder documents as their own outcome, and keep the weekly workflow resilient."

## Context and measured findings (2026-12-01)

Stage 2 of the SigPesq project-files flow turns each downloaded project document in `data/raw/sigpesq_project_files/project_files/` into one structured JSON in `data/exports/project_sigpesq_files_json/PJ_<code>.json`. The extraction logic comes from an external library (`agent_sigpesq.extraction.ProjectExtractor`) that must not be edited; any change is made in this repository by adapting it (subclass or wrapper), as the existing project-files strategy already does.

The library reads the embedded text of a PDF. Below 400 characters it falls back to the Mistral OCR service (`mistral-ocr-latest`), and then a Mistral chat model fills the JSON fields.

Measured today:

- 329 files were downloaded and 297 JSONs exist. All 297 have `_meta.fonte_texto = "pdf-text"`: Mistral OCR has never produced a single document.
- Calling Mistral OCR with the project key returns HTTP 429 "Rate limit exceeded" every time, even after waiting and retrying, while chat and file listing with the same key work. The per-document failure is only logged as "FAILED" and counted in a generic `errors` total, so the outage went unnoticed.
- The 32 files without a JSON fall into four groups:
  - **9 real scans** (image-only PDFs): PJ_2369, PJ_2389, PJ_2804, PJ_3636, PJ_5434, PJ_5583, PJ_5624, PJ_5684, PJ_9194. OCR can fix these.
  - **15 placeholders** (about 3 KB, only text "ARQUIVO ANEXADO NO PROJETO"): PJ_2101 to PJ_2284. The download picked the wrong control. OCR cannot fix them.
  - **6 Office files**: PJ_4712.doc, PJ_5340.doc, PJ_6422.docx, PJ_9209.docx, PJ_9210.docx, and PJ_2855.pdf, which is really a .docx (it starts with the ZIP signature `PK\x03\x04`). The extraction stage only picks up files ending in `.pdf`, so these are silently ignored.
  - **2 text PDFs** simply not extracted yet: PJ_9861, PJ_9863.
- Time reference for the existing text path (Mistral chat per document): median about 15 s, p10 9 s, p90 35 s. No Mistral OCR timing exists because it never succeeded.

Candidate local engine: OCRia-nano-1 (LlamaIndex, released 2026-11-23, 8.1M parameters, open weights), run on CPU through the `liteparse` package. The model is a one-time download of about 58 to 75 MB cached under the user cache directory. Measured locally: the package installs on Python 3.14 and its wheel also supports Python 3.12 on the CI runner; the 5 real scans tested parsed in 2.2 to 4.4 s each on CPU, with Portuguese accents correct and tables preserved; some character noise on degraded pages (acceptable, because the next step only extracts fields); not suitable for handwriting. Licence: free for research and internal use and for organisations under US$2M revenue and funding. The same package can convert Office documents but needs LibreOffice, which is heavy in CI; a lighter option exists for .docx only.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Scanned project documents are extracted (Priority: P1)

When a project document has no usable embedded text and the paid OCR service fails (rate limit or any other error, or an empty result), the extraction stage reads the document with the local OCR engine and produces the same structured project JSON that text documents already produce.

**Why this priority**: It is the point of the feature. Today 9 real scans yield nothing, and the paid OCR path cannot work at all.

**Independent Test**: Run the extraction stage on a sample image-only PDF with the paid OCR mocked to fail with a rate-limit error and the local OCR mocked to return text; confirm a JSON is written with the fields filled from that text.

**Acceptance Scenarios**:

1. **Given** an image-only PDF and a paid OCR service that answers "Rate limit exceeded", **When** the extraction stage runs, **Then** the local OCR engine reads the document and a project JSON is written.
2. **Given** an image-only PDF and a paid OCR service that returns an empty result, **When** the stage runs, **Then** the local OCR engine is used as well.
3. **Given** a document with enough embedded text, **When** the stage runs, **Then** neither OCR engine is called (order stays: embedded text, then paid OCR, then local OCR).
4. **Given** the paid OCR succeeds, **When** the stage runs, **Then** the local engine is not used.
5. **Given** the operator sets the "prefer local OCR first" setting, **When** a scan is processed, **Then** the local engine runs first and the paid service is called only if the local engine fails or returns nothing.

---

### User Story 2 - The real text source and failure kinds are visible (Priority: P1)

Each JSON records where its text really came from, and the run statistics count documents per source and per failure kind, so an outage of one OCR engine shows up as its own number instead of being hidden in a generic error count.

**Why this priority**: The paid OCR failed on 100% of attempts for an unknown period without anyone noticing. Visibility prevents a repeat.

**Independent Test**: Process a mixed batch (text PDF, scan read by local OCR, placeholder, paid OCR failure) and check the per-document source field and the final statistics.

**Acceptance Scenarios**:

1. **Given** a document read from embedded text, from the paid OCR, from the local OCR, or from an Office file, **When** its JSON is written, **Then** `_meta.fonte_texto` holds `pdf-text`, `ocr`, `ocria-nano`, or the Office type respectively.
2. **Given** a batch finished, **When** the statistics are printed, **Then** they show the number of documents per text source and per failure kind (paid OCR rate limit, paid OCR other error, local OCR unavailable, local OCR empty, chat step error, placeholder, unsupported type).
3. **Given** the paid OCR failed on every scan of a run but the local engine recovered them, **When** the statistics are read, **Then** the paid OCR failure count is visible and non-zero even though no document was lost.

---

### User Story 3 - Placeholder documents are reported as their own outcome (Priority: P2)

Documents that only hold the "ARQUIVO ANEXADO NO PROJETO" placeholder text are recognised, skipped without calling any OCR or chat service, and reported as "placeholder", not as extraction errors.

**Why this priority**: 15 of the 32 missing documents are placeholders. Counting them as errors hides real problems; fixing the download is a separate backlog item.

**Independent Test**: Run the stage on a 3 KB placeholder PDF and verify no engine is called, no JSON is written, and the statistics count one placeholder and zero errors.

**Acceptance Scenarios**:

1. **Given** a PDF whose only text is the placeholder phrase, **When** the stage runs, **Then** it is counted as a placeholder and not as an error.
2. **Given** a real scan with little text that is not the placeholder phrase, **When** the stage runs, **Then** it goes through the OCR order, not the placeholder path.

---

### User Story 4 - The real file type is detected by content (Priority: P2)

The stage decides how to read each downloaded file from its content signature, not its extension, and every file it cannot read is reported by type instead of being silently ignored.

**Why this priority**: PJ_2855.pdf is really a .docx, and five other Office files are skipped without any trace.

**Independent Test**: Place a ZIP-signature file named `.pdf` and a legacy .doc file in the raw folder and verify each is classified by its real type and appears in the statistics.

**Acceptance Scenarios**:

1. **Given** a file named `.pdf` whose first bytes are the ZIP signature, **When** the stage runs, **Then** it is classified as an Office (.docx) document, not as a PDF.
2. **Given** any `.doc` or `.docx` file in the raw folder, **When** the stage runs, **Then** it is no longer ignored: it is either extracted or counted as "unsupported type" with its file name logged.
3. **Given** the Office conversion is enabled, **When** a .docx is processed, **Then** its text feeds the same chat extraction step and `_meta.fonte_texto` records the Office type.

---

### User Story 5 - The weekly workflow stays resilient (Priority: P1)

The weekly GitHub Actions workflow installs the local OCR dependency and caches the model between runs. If the dependency or the model is missing or fails to load, the fallback is skipped with a clear log line and the run continues.

**Why this priority**: The phase is non-critical; a new optional dependency must never sink the weekly run.

**Independent Test**: Run the stage with the local OCR package absent (or the model missing) and confirm the stage finishes, scans are counted as "local OCR unavailable", and the exit status is unchanged.

**Acceptance Scenarios**:

1. **Given** the local OCR package is not installed, **When** the stage meets a scan the paid OCR could not read, **Then** a single log line explains the skip, the document is counted under "local OCR unavailable", and other documents are processed normally.
2. **Given** a second weekly run, **When** the workflow starts, **Then** the model is restored from the cache instead of downloaded again.
3. **Given** the model download itself fails in the workflow, **When** the phase runs, **Then** the weekly run still completes.

---

### User Story 6 - Existing safeguards and privacy still hold (Priority: P2)

Resumability, reuse of the stored archive of exports, and the existing cost rules keep working. OCR text is not written to any export.

**Why this priority**: These protect run time, paid-service cost, and personal data (some scans are student registration forms with CPF and address).

**Independent Test**: Re-run the stage after a completed run and verify no document is reprocessed; inspect a JSON produced from a scan and confirm it holds only schema fields.

**Acceptance Scenarios**:

1. **Given** a PJ whose JSON already exists (including one restored from the archive), **When** the stage runs again, **Then** no OCR or chat call is made for it.
2. **Given** a document read by local OCR, **When** its JSON is written, **Then** only the schema fields and the `_meta` block are stored, with no raw OCR text.

### Edge Cases

- Local OCR returns text but the chat step fails: counted as a chat step error, not as an OCR failure, and retried on the next run (no JSON written).
- Local OCR returns only a few characters of noise: treated as "empty" and counted as local OCR empty.
- A scan is handwritten: the engine returns poor text; the document may produce a JSON with empty fields or none, and is counted by outcome; handwriting is not a goal.
- A PDF is encrypted or corrupt: counted as its own failure kind, not as OCR failure.
- A very long scan (many pages): processing is bounded by a per-document time or page limit so one file cannot stall the weekly run.
- The model cache is corrupt or only partly downloaded: treated as "local OCR unavailable" with a log line, not a crash.
- A file is named `.docx` but is a PDF: classified by content as PDF.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The extraction stage MUST read a project document using this order: embedded text, then the paid OCR service, then the local OCR engine. The local engine MUST be used when the paid OCR fails for any reason (rate limit, any other error) or returns an empty result.
- **FR-002**: A setting MUST let the operator prefer the local OCR engine first (paid service only on local failure). The default MUST keep the order of FR-001.
- **FR-003**: The external extraction library MUST NOT be edited; the change MUST be made by adapting it inside this repository.
- **FR-004**: Each JSON MUST record the real text source in `_meta.fonte_texto`, with distinct values for embedded text (`pdf-text`), paid OCR (`ocr`), local OCR (`ocria-nano`), and each supported Office type.
- **FR-005**: The run statistics MUST count documents per text source and per failure kind, with at least: paid OCR rate limit, paid OCR other error, local OCR unavailable, local OCR empty, chat step error, placeholder, unsupported type, and already extracted.
- **FR-006**: A paid OCR failure MUST be visible in the statistics and the log even when the local engine recovers the document.
- **FR-007**: The stage MUST recognise placeholder documents (only the text "ARQUIVO ANEXADO NO PROJETO") and report them as a distinct outcome, without calling any OCR or chat service and without counting them as errors.
- **FR-008**: The stage MUST classify each downloaded file by its content signature, not its extension, and MUST NOT silently ignore any file in the raw folder: each is extracted or counted by outcome with its file name logged.
- **FR-009**: Office documents (.doc, .docx) MUST be brought into scope when a light, CI-friendly conversion exists. Which formats are supported is decided in planning; unsupported ones MUST be reported as "unsupported type".
- **FR-010**: The weekly workflow MUST install the local OCR dependency and cache the model between runs.
- **FR-011**: A missing dependency, missing model, or load failure of the local engine MUST degrade gracefully: log once, skip the fallback, continue the phase, and never change the weekly run's overall result.
- **FR-012**: Local OCR work for one document MUST be bounded in time so that one file cannot stall the run.
- **FR-013**: Existing behaviour MUST remain: documents with an existing JSON (including those restored from the exports archive) are skipped, and no extra paid calls are made for documents already handled.
- **FR-014**: OCR text MUST be used only as input to the existing chat extraction step; only schema fields and `_meta` are written to exports. The spec and plan MUST note that scans may contain personal data (for example registration forms with CPF and address).
- **FR-015**: Automated tests MUST NOT call the network or require the OCR model; the OCR engines MUST be replaceable by test doubles.
- **FR-016**: The placeholder download problem (wrong control picked during download) MUST be recorded as a backlog item and is out of scope for this feature.

### Key Entities

- **Project document**: a downloaded file for one project (`PJ_<code>`), with a real type (PDF with text, PDF scan, placeholder, Office, other) that is detected from content.
- **Text source**: where the text fed to the extraction came from: embedded text, paid OCR, local OCR, or Office conversion; stored in `_meta.fonte_texto`.
- **Extraction outcome**: the result per document: extracted (with its text source), already extracted, placeholder, unsupported type, or failed (with a failure kind).
- **Run statistics**: counts of documents per text source and per outcome or failure kind, printed at the end of the stage.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: At least 8 of the 9 known real scans (PJ_2369, 2389, 2804, 3636, 5434, 5583, 5624, 5684, 9194) produce a project JSON on the next weekly run while the paid OCR keeps failing.
- **SC-002**: The 15 placeholder documents are reported as placeholders and contribute 0 to the error count.
- **SC-003**: After a run, 100% of JSONs carry a text source value, and the statistics add up to the total number of files in the raw folder (no file is unaccounted for).
- **SC-004**: A total paid OCR outage is visible in a single glance at the run summary (a non-zero paid OCR failure count), not hidden in a generic error count.
- **SC-005**: PJ_2855 is classified as an Office document, and no `.doc` or `.docx` file is silently ignored.
- **SC-006**: A weekly run with the local OCR dependency removed still finishes with the same overall result as today; with it installed, a second run restores the model from cache instead of downloading it.
- **SC-007**: The local OCR adds at most about 5 s per scanned document on a CPU-only runner and does not change processing time for text documents.
- **SC-008**: The automated test suite for this feature passes with no network access and without the OCR model installed.

## Assumptions

- The local OCR engine is OCRia-nano-1 through the `liteparse` package; its licence (free for research and internal use, and for organisations under US$2M revenue and funding) is accepted for this project.
- The paid OCR outage is on the provider side or the key's plan; fixing it is not part of this feature, but the fallback must work whether it is fixed or not.
- Handwritten documents are out of scope; some character noise on degraded scans is acceptable because the next step only extracts fields.
- Office support is decided in planning: a lightweight .docx path is preferred; .doc conversion needing heavy tools (such as LibreOffice) is likely out of scope for CI and would be reported as "unsupported type".
- The placeholder download defect is a separate backlog item; only its reporting is in scope.
- The extraction stage stays non-critical in the weekly workflow (as defined by earlier specs), so an OCR problem never fails the run.
- The 400-character threshold for "no usable embedded text" stays as defined by the external library.
