# Contract: the project-files extraction stage (spec 045)

Entry points (unchanged): `make extract-project-files`, `python app.py
extract_project_files [limit]`, and the weekly orchestrator phase
`("extract_project_files", ["extract_project_files"], 7200, False, "app")`
(non-critical). Method: `SigPesqProjectFilesAdapter.extract_json(force=False,
limit=None) -> dict`.

## Steps

1. List every regular file in `<pdf_root>/project_files/` (any extension),
   sorted; apply `limit`. None → warning, return stats with `files=0`.
2. Stem has `PJ_<stem>.json` and not `force` → `skipped`.
3. Archive reuse from `exports_canonical.zip` (unchanged rules R11-R15 of
   spec 013) → `reused`.
4. Sniff kind (data-model §1). `ole2`/`unknown` → `outcomes.unsupported_type`,
   log `"<file> unsupported type (<kind>); not extracted"` at WARNING.
5. If nothing is left: log and return (no extractor, no key, no liteparse).
6. Read settings (`SIGPESQ_OCR_ORDER`, `SIGPESQ_LOCAL_OCR_TIMEOUT`); one
   WARNING per invalid value. Build the resilient extractor (Mistral key
   required, as today), a `PaidOcrBreaker`, `MistralOcrEngine(extractor)`,
   `LiteParseOcrEngine(timeout)`, ordered per the setting.
7. For each remaining file: `extractor.extract_project(path)` → JSON written
   (`extracted`, `by_source`, `ocr_failures += last_text.failures`), or
   `NoText(kind)` → `outcomes[kind]` (+ its failures), or any other exception
   → `outcomes.chat_error`.
8. `finally`: `local_engine.close()`.
9. Log the stats dict (`Extraction finished: {...}`) and return it.

No JSON is written for placeholder, unsupported, unreadable, no-text or
chat-error files, so they are tried again next run (cheap: placeholders and
unsupported files cost no API call).

## Log lines (never document text)

| When | Level | Text |
|------|-------|------|
| start | INFO | `<files> files \| <skipped> already extracted \| <n> to extract` (existing line, "PDFs" → "files") |
| invalid setting | WARNING | `SIGPESQ_OCR_ORDER='<v>' is not mistral-first or local-first; using mistral-first` / same for timeout |
| first 429 | WARNING | `paid OCR rate limited (HTTP 429): skipping paid OCR for the rest of this run` |
| paid OCR failure | WARNING | `[i/n] <stem> paid OCR <kind> (<class>[ <status>])` |
| local unavailable | ERROR (once) | see contracts/ocr-engine-port.md |
| placeholder | INFO | `[i/n] <stem> placeholder ("arquivo anexado no projeto"); not an error` |
| extracted | INFO | `[i/n] <stem> -> <stem>.json [<source>]` (+ existing missing-fields suffix) |
| no text | WARNING | `[i/n] <stem> no usable text (<failures>)` |
| chat error | WARNING | `[i/n] <stem> chat step FAILED: <class>` |

The flow (`src/flows/sigpesq/project_files.py`) adds, after the stage:
`Extraction outcomes: …`, `Text sources: …`, `OCR failures: …` at INFO, and an
ERROR line when `paid_ocr_rate_limited + paid_ocr_error > 0` or
`local_ocr_unavailable > 0` (SC-004), worded so a human sees that an engine is
down even when no document was lost. It does not change the flow state.

## Weekly workflow (`.github/workflows/weekly-etl.yml`)

After "Create virtual environment and install dependencies":

```yaml
      # Spec 045: model of the local OCR fallback (OCRia-nano, about 60 MB).
      # Restored from the cache; pulled only on a miss. Never fails the run:
      # without the model the extraction counts scans as "local OCR unavailable".
      - name: Restore the local OCR model
        id: ocr-model
        uses: actions/cache/restore@v4
        with:
          path: ~/.cache/liteparse/models
          key: liteparse-ocria-nano-1.0.0

      - name: Pull the local OCR model
        id: ocr-pull
        if: steps.ocr-model.outputs.cache-hit != 'true'
        continue-on-error: true
        run: .venv/bin/lit models pull ocria-nano@1.0.0 --quiet

      - name: Save the local OCR model
        if: steps.ocr-pull.outcome == 'success'
        continue-on-error: true
        uses: actions/cache/save@v4
        with:
          path: ~/.cache/liteparse/models
          key: liteparse-ocria-nano-1.0.0
```

No new secret. `SIGPESQ_OCR_ORDER` / `SIGPESQ_LOCAL_OCR_TIMEOUT` are not set
(defaults).

## Makefile

`ocr-model: ## Pull the local OCR model used by the project-files extraction
(OCRia-nano 1.0.0, about 60 MB, once)` → `@.venv/bin/lit models pull
ocria-nano@1.0.0`. `extract-project-files` help mentions the fallback.
