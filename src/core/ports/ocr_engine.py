"""Port for OCR engines used by the project-files extraction (spec 045).

Pure Python: no third-party import. Adapters (Mistral, liteparse) live in
``src/adapters/sources/sigpesq/``. Exceptions never carry document text.
"""

from typing import Optional, Protocol, Tuple


class OcrFailure(Exception):
    """Base of every OCR engine failure. Never carries document text."""


class OcrRateLimited(OcrFailure):
    """The provider answered HTTP 429."""


class OcrUnavailable(OcrFailure):
    """The engine cannot run at all (package, model or initialisation)."""


class OcrTimeout(OcrFailure):
    """The per-document time bound was reached."""


class OcrFailed(OcrFailure):
    """Any other per-document error."""


class OcrEngine(Protocol):
    source: str  # value written to _meta.fonte_texto: "ocr" | "ocria-nano"
    failure_prefix: str  # "paid_ocr" | "local_ocr" (stats keys)
    is_paid: bool  # True only for the engine the circuit breaker guards

    def read(self, path: str) -> Tuple[str, Optional[int]]:
        """Returns (text, num_pages). Raises one of the failures above."""
        ...
