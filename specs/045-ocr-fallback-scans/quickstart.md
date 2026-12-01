# Quickstart: OCR fallback for scanned project documents (spec 045)

Use `.venv/bin/python` (never `uv run`, which deletes `.venv`). Never commit
`data/exports/*.zip`, raw project files or OCR output.

## 1. Install

```bash
.venv/bin/pip install -r requirements.txt     # adds liteparse==2.21.5
make ocr-model                                # once: OCRia-nano 1.0.0, about 60 MB
.venv/bin/lit models list                     # ocria-nano@1.0.0  59.9 MB  ~/.cache/liteparse/models/ocria-nano
```

## 2. Offline checks (no network, no model needed)

```bash
.venv/bin/python -m pytest -q \
  tests/test_project_text_source.py tests/test_project_extractor.py \
  tests/test_project_files_extract_outcomes.py tests/test_local_ocr.py \
  tests/test_project_files_zip_reuse.py tests/test_project_enrichment.py
```

To prove SC-008, run the same command with the model hidden:
`LITEPARSE_MODEL_DIR=/tmp/empty-models .venv/bin/python -m pytest -q …`.

## 3. Local engine smoke test (one real scan, no Mistral call)

```bash
.venv/bin/python -I -c "
from liteparse import LiteParse
with LiteParse(ocr_backend='ocria-nano', output_format='markdown', quiet=True,
               pool_size=1, parse_timeout=60) as lp:
    r = lp.parse('data/raw/sigpesq_project_files/project_files/PJ_5583.pdf')
print(r.num_pages, len(r.text.strip()))   # 5 pages, about 4 200 characters
"
```

Print counts only; the scans hold personal data.

## 4. Real run on the missing documents (costs chat calls only)

```bash
SIGPESQ_OCR_ORDER=local-first make extract-project-files
```

The target runs the (resumable) download stage first, so new files may be
added before extraction. Expected on today's folder (paid OCR still at HTTP 429): `files=329`,
`skipped=297`, `by_source.ocria-nano` 8-9, `by_source.docx=4`,
`by_source.pdf-text=2`, `outcomes.placeholder=15`,
`outcomes.unsupported_type=2`, and the sum invariant holds. With the default
`mistral-first`, `ocr_failures.paid_ocr_rate_limited=1` and
`paid_ocr_skipped_rate_limited=8`, and the flow logs the paid-OCR ERROR line.

Then check the new JSONs:

```bash
.venv/bin/python -I -c "
import json, glob, collections
c = collections.Counter(json.load(open(p))['_meta'].get('fonte_texto')
                        for p in glob.glob('data/exports/project_sigpesq_files_json/PJ_*.json'))
print(c)
"
```

## 5. Degradation checks

- Model hidden: `LITEPARSE_MODEL_DIR=/tmp/empty-models make
  extract-project-files` → one ERROR line, scans counted under
  `local_ocr_unavailable` / `no_text`, flow Completed.
- Package missing: `.venv/bin/pip uninstall -y liteparse`, same result;
  reinstall afterwards.
- Bad settings: `SIGPESQ_OCR_ORDER=foo SIGPESQ_LOCAL_OCR_TIMEOUT=abc` → two
  warnings, defaults used.

## 6. Weekly workflow

Run `workflow_dispatch` twice: the first run logs "Pull the local OCR model"
and "Save the local OCR model"; the second shows a cache hit on "Restore the
local OCR model" and skips the pull (SC-006).
