# Data model: OCR fallback for scanned project documents (spec 045)

No database table or domain entity changes. The models below are in-memory
values of the extraction stage and the one JSON field whose set of values
grows. Labels are plain strings, so they travel through logs and stats
without imports (same convention as `project_files_strategy.py`).

## 1. Document kind (from content, never from the extension)

`kind_from_signature(head: bytes, zip_names: Optional[set]) -> str`, pure.
The adapter reads the first 8 bytes and, for a zip, the member names.

| Kind | Rule | Next step |
|------|------|-----------|
| `pdf` | starts with `%PDF-` | text_for: embedded text → placeholder rule → OCR order |
| `docx` | starts with `PK\x03\x04` and `word/document.xml` is a member | text_for: stdlib docx reader |
| `ole2` | starts with `D0 CF 11 E0 A1 B1 1A E1` (legacy .doc/.xls) | outcome `unsupported_type` |
| `unknown` | anything else, a zip without `word/document.xml`, a bad zip, an unreadable file | outcome `unsupported_type` |

Today's folder: 323 `pdf`, 4 `docx` (one is `PJ_2855.pdf`), 2 `ole2`.

## 2. Text source (`_meta.fonte_texto`)

| Value | Meaning | New? |
|-------|---------|------|
| `pdf-text` | embedded PDF text, stripped length ≥ `MIN_PDF_TEXT_CHARS` | no |
| `ocr` | Mistral OCR (`mistral-ocr-latest`) | no (never produced so far) |
| `ocria-nano` | local OCR, OCRia-nano-1 through liteparse | yes |
| `docx` | stdlib read of `word/document.xml` | yes |

Written by the library's `finalize(…, source)`; the schema field is
`Optional[str]`, so no schema change. No reader in `src/` uses the value.

## 3. Text result (per document, in memory)

`TextResult(text: str, pages: Optional[int], source: str, failures:
tuple[str, ...])`. `failures` lists the OCR failure kinds (§5) met before the
winning engine, in order. The subclass stores it as `self.last_text` before
the chat step. The text is never logged and never written.

`NoText(kind: str, failures: tuple[str, ...])` is the exception `text_for`
raises when no usable text exists: `kind` ∈ {`placeholder`,
`unreadable_pdf`, `no_text`}.

## 4. Rules

- **Usable text**: `len(text.strip()) >= MIN_PDF_TEXT_CHARS` (400, imported
  from `agent_sigpesq.extraction.mistral_extractor`). Applies to embedded
  text, both OCR results and docx text.
- **Placeholder**: kind `pdf`, embedded text not usable, and
  `normalize(text)` contains `"arquivo anexado no projeto"`, where
  `normalize` = NFKD, drop combining marks, `casefold()`, collapse every run
  of whitespace to one space. Checked before any OCR or chat call. File size
  is never used. (Real placeholders: 28 characters, `"ARQUIVO \nANEXADO \nNO
  PROJETO"`.)
- **Unreadable PDF**: `pypdf.PdfReader` raises, or the file is encrypted and
  `decrypt("")` does not open it.
- **OCR order** (`resolve_scan_text`):

```
order = [paid, local]  (mistral-first)   or   [local, paid]  (local-first)
for engine in order:
    if engine is paid and breaker.open:  failures += paid_ocr_skipped_rate_limited; continue
    try: text, pages = engine.read(path)
    except OcrRateLimited:  failures += paid_ocr_rate_limited; breaker.trip(); continue
    except OcrUnavailable:  failures += <engine>_unavailable; continue
    except OcrTimeout:      failures += local_ocr_timeout; continue
    except OcrFailed:       failures += <engine>_error; continue
    if not usable(text):    failures += <engine>_empty; continue
    return TextResult(text, pages, engine.source, failures)
raise NoText("no_text", failures)
```

## 5. Run statistics (returned by `extract_json`, logged by the flow)

```python
{
  "files": 329,            # every regular file considered (after `limit`)
  "skipped": 297,          # JSON already present (already extracted)
  "reused": 0,             # restored from exports_canonical.zip
  "extracted": 15,         # JSON written this run
  "errors": 0,             # unreadable_pdf + no_text + chat_error
  "by_source": {"pdf-text": 2, "ocr": 0, "ocria-nano": 9, "docx": 4, "unknown": 0},
  "outcomes": {
    "placeholder": 15, "unsupported_type": 2, "unreadable_pdf": 0,
    "no_text": 0, "chat_error": 0,
  },
  "ocr_failures": {
    "paid_ocr_rate_limited": 1, "paid_ocr_skipped_rate_limited": 8,
    "paid_ocr_error": 0, "paid_ocr_empty": 0, "paid_ocr_unavailable": 0,
    "local_ocr_unavailable": 0, "local_ocr_empty": 0,
    "local_ocr_timeout": 0, "local_ocr_error": 0,
  },
}
```

(Example numbers: the expected first run after the merge, paid OCR still
failing, order `mistral-first`, every chat call succeeding: 9 scans + 4 docx +
2 text PDFs extracted, 15 placeholders, 2 `.doc`; 297 + 15 + 15 + 2 = 329.)

Invariant (SC-003, tested): `skipped + reused + extracted +
sum(outcomes.values()) == files`. `by_source` sums to `extracted`;
`"unknown"` counts JSONs whose `_meta.fonte_texto` is missing (only possible
with a test double). `ocr_failures` counts attempts, not documents.

Mapping to the spec's failure kinds (FR-005): paid OCR rate limit →
`paid_ocr_rate_limited`; paid OCR skipped (rate limited) →
`paid_ocr_skipped_rate_limited`; paid OCR other error → `paid_ocr_error`;
paid OCR empty → `paid_ocr_empty`; local OCR unavailable →
`local_ocr_unavailable`; local OCR empty → `local_ocr_empty`; local OCR
timeout → `local_ocr_timeout`; chat step error → `chat_error`; unreadable PDF
→ `unreadable_pdf`; placeholder → `placeholder`; unsupported type →
`unsupported_type`; already extracted → `skipped`. Added beyond the minimum:
`local_ocr_error` (per-document liteparse error that is not a timeout or a
missing model), `paid_ocr_unavailable` (extractor without a client, only in
tests), `no_text` (every engine failed), `reused`.

## 6. Paid OCR breaker

`PaidOcrBreaker`: `open: bool = False`; `trip()` sets it and returns `True`
only the first time (the caller logs once). One instance per `extract_json`
call; never persisted, so the next run starts closed (spec edge case).

## 7. Settings

| Variable | Values | Default | Invalid value |
|----------|--------|---------|---------------|
| `SIGPESQ_OCR_ORDER` | `mistral-first`, `local-first` (case-insensitive) | `mistral-first` | one warning, default |
| `SIGPESQ_LOCAL_OCR_TIMEOUT` | seconds, float > 0 | `60` | one warning, default |
| `LITEPARSE_MODEL_DIR` | folder (read by liteparse itself) | `~/.cache/liteparse/models` | n/a |
| `MISTRAL_CHAT_MODEL` | unchanged | `ministral-8b-latest` | unchanged |

## 8. Local engine state (per run)

```
not_loaded ──first read()──▶ import ok? ──no──▶ unavailable (latched, logged once)
                                 │yes
                                 ▼
                     models.list() has ocria-nano complete? ──no──▶ unavailable (latched)
                                 │yes
                                 ▼
                     ready (LiteParse pool, 1 worker) ──ParseError "models not found" /
                                 │                      "failed to initialize"──▶ unavailable (latched)
                                 │── ParseTimeoutError ──▶ OcrTimeout (worker replaced, stays ready)
                                 │── other ParseError ──▶ OcrFailed (stays ready)
                                 ▼
                     close() in extract_json's finally
```
