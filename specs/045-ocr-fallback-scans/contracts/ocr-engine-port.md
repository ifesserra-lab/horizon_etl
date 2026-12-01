# Contract: OCR engine port (spec 045)

File: `src/core/ports/ocr_engine.py`. Pure Python, no third-party import.

```python
class OcrEngine(Protocol):
    source: str          # value written to _meta.fonte_texto: "ocr" | "ocria-nano"
    failure_prefix: str  # "paid_ocr" | "local_ocr" (stats keys, data-model §5)
    is_paid: bool        # True only for the engine the breaker guards

    def read(self, path: str) -> tuple[str, Optional[int]]:
        """Returns (text, num_pages). Raises one of the failures below."""

class OcrFailure(Exception): ...          # base; never carries document text
class OcrRateLimited(OcrFailure): ...     # provider answered HTTP 429
class OcrUnavailable(OcrFailure): ...     # engine cannot run at all (package, model, init)
class OcrTimeout(OcrFailure): ...         # per-document time bound reached
class OcrFailed(OcrFailure): ...          # any other per-document error
```

An empty or short result is **not** an exception: the engine returns the
text and the core policy applies the usable-text rule (`<engine>_empty`).

## Adapters

### `MistralOcrEngine` (`src/adapters/sources/sigpesq/project_extractor.py`)

`source="ocr"`, `failure_prefix="paid_ocr"`, `is_paid=True`. Wraps the
extractor's own `ocr_pdf(path)` (library code, unchanged).

| Library behaviour | Port result |
|-------------------|-------------|
| returns `(markdown, pages)` | returned as is |
| exception with `status_code == 429` (`mistralai.models.SDKError`, from `files.upload`, `files.get_signed_url` or `ocr.process`) | `OcrRateLimited` |
| any other exception | `OcrFailed` (message = class name + status code if present; never `body`) |

### `LiteParseOcrEngine` (`src/adapters/sources/sigpesq/local_ocr.py`)

`source="ocria-nano"`, `failure_prefix="local_ocr"`, `is_paid=False`.
Constructor: `LiteParseOcrEngine(timeout_s: float, model: str =
"ocria-nano")`; imports nothing. `close()` is idempotent.

| Situation | Port result | Latched for the run | Log (once per run) |
|-----------|-------------|---------------------|--------------------|
| `import liteparse` fails | `OcrUnavailable` | yes | `local OCR unavailable: liteparse is not installed (pip install -r requirements.txt)` |
| `models.list()` has no `ocria-nano` with `complete=True` | `OcrUnavailable` | yes | `local OCR unavailable: model ocria-nano missing or incomplete (make ocr-model)` |
| `ParseError` message contains `models not found` or `failed to initialize` | `OcrUnavailable` | yes | `local OCR unavailable: <class name>` |
| `ParseTimeoutError` | `OcrTimeout` | no | per document: `<stem> local OCR timeout after <s>s` |
| other `ParseError` / `OSError` | `OcrFailed` | no | per document: `<stem> local OCR error: <class name>` |
| success | `(result.text, result.num_pages)` | — | — |

Parser construction (first successful `read`):
`LiteParse(ocr_backend="ocria-nano", output_format="markdown", quiet=True,
pool_size=1, parse_timeout=timeout_s)`. `ocr_backend` is mandatory (the
library default falls back to Tesseract when the model is missing).

## Test doubles

`tests/` define a `FakeEngine(source, failure_prefix, is_paid, script)` whose
`read` returns or raises the next scripted item and records calls, and a
`FakeSDKError(Exception)` with `status_code = 429` for the Mistral mapping.
`test_local_ocr.py` injects a fake `liteparse` module via
`monkeypatch.setitem(sys.modules, "liteparse", …)`.
