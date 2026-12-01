"""Pure text-source policy of the project-files extraction (spec 045).

Decides, without touching any adapter or third-party package, how the text of a
project document is obtained: document kind from content signature, usable-text
and placeholder rules, OCR order, per-run paid-OCR circuit breaker, run
statistics and their invariant. OCR engines are reached only through the
``OcrEngine`` port. Nothing here logs or stores document text.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from src.core.ports.ocr_engine import (
    OcrFailed,
    OcrRateLimited,
    OcrTimeout,
    OcrUnavailable,
)

# --- labels ---------------------------------------------------------------
SOURCE_PDF_TEXT = "pdf-text"
SOURCE_OCR = "ocr"
SOURCE_LOCAL_OCR = "ocria-nano"
SOURCE_DOCX = "docx"
SOURCE_UNKNOWN = "unknown"
SOURCES = (SOURCE_PDF_TEXT, SOURCE_OCR, SOURCE_LOCAL_OCR, SOURCE_DOCX, SOURCE_UNKNOWN)

KIND_PDF = "pdf"
KIND_DOCX = "docx"
KIND_OLE2 = "ole2"
KIND_UNKNOWN = "unknown"

OUTCOME_PLACEHOLDER = "placeholder"
OUTCOME_UNSUPPORTED = "unsupported_type"
OUTCOME_UNREADABLE = "unreadable_pdf"
OUTCOME_NO_TEXT = "no_text"
OUTCOME_CHAT_ERROR = "chat_error"
OUTCOMES = (
    OUTCOME_PLACEHOLDER,
    OUTCOME_UNSUPPORTED,
    OUTCOME_UNREADABLE,
    OUTCOME_NO_TEXT,
    OUTCOME_CHAT_ERROR,
)
ERROR_OUTCOMES = (OUTCOME_UNREADABLE, OUTCOME_NO_TEXT, OUTCOME_CHAT_ERROR)

PAID_PREFIX = "paid_ocr"
LOCAL_PREFIX = "local_ocr"
OCR_FAILURE_KINDS = (
    "paid_ocr_rate_limited",
    "paid_ocr_skipped_rate_limited",
    "paid_ocr_error",
    "paid_ocr_empty",
    "paid_ocr_unavailable",
    "local_ocr_unavailable",
    "local_ocr_empty",
    "local_ocr_timeout",
    "local_ocr_error",
)

ORDER_MISTRAL_FIRST = "mistral-first"
ORDER_LOCAL_FIRST = "local-first"
DEFAULT_OCR_ORDER = ORDER_MISTRAL_FIRST
DEFAULT_LOCAL_OCR_TIMEOUT = 60.0

PLACEHOLDER_PHRASE = "arquivo anexado no projeto"

_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"
_OLE2_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")
_DOCX_MEMBER = "word/document.xml"


# --- results --------------------------------------------------------------
@dataclass(frozen=True)
class TextResult:
    text: str
    pages: Optional[int]
    source: str
    failures: Tuple[str, ...] = ()


class NoText(Exception):
    """No usable text exists; ``kind`` is the outcome label."""

    def __init__(self, kind: str, failures: Sequence[str] = ()):
        super().__init__(kind)
        self.kind = kind
        self.failures = tuple(failures)


# --- pure rules -----------------------------------------------------------
def is_usable(text: Optional[str], min_chars: int) -> bool:
    return len((text or "").strip()) >= min_chars


def normalize_text(text: Optional[str]) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", stripped.casefold()).strip()


def is_placeholder(text: Optional[str], min_chars: int) -> bool:
    """True for the portal's "arquivo anexado no projeto" stand-in document."""
    if is_usable(text, min_chars):
        return False
    return PLACEHOLDER_PHRASE in normalize_text(text)


def kind_from_signature(head: bytes, zip_names: Optional[Set[str]] = None) -> str:
    """Document kind from content only (the extension is never an input)."""
    head = head or b""
    if head.startswith(_PDF_MAGIC):
        return KIND_PDF
    if head.startswith(_ZIP_MAGIC):
        if zip_names and _DOCX_MEMBER in zip_names:
            return KIND_DOCX
        return KIND_UNKNOWN
    if head.startswith(_OLE2_MAGIC):
        return KIND_OLE2
    return KIND_UNKNOWN


# --- settings -------------------------------------------------------------
def parse_ocr_order(value: Optional[str]) -> Tuple[str, bool]:
    """Returns (order, invalid). Empty/None is the default and not invalid."""
    if value is None or not value.strip():
        return DEFAULT_OCR_ORDER, False
    cleaned = value.strip().lower()
    if cleaned in (ORDER_MISTRAL_FIRST, ORDER_LOCAL_FIRST):
        return cleaned, False
    return DEFAULT_OCR_ORDER, True


def parse_local_ocr_timeout(value: Optional[str]) -> Tuple[float, bool]:
    """Returns (seconds, invalid). Empty/None is the default and not invalid."""
    if value is None or not str(value).strip():
        return DEFAULT_LOCAL_OCR_TIMEOUT, False
    try:
        seconds = float(str(value).strip())
    except ValueError:
        return DEFAULT_LOCAL_OCR_TIMEOUT, True
    if not seconds > 0 or seconds != seconds or seconds == float("inf"):
        return DEFAULT_LOCAL_OCR_TIMEOUT, True
    return seconds, False


# --- breaker --------------------------------------------------------------
class PaidOcrBreaker:
    """Opens on the first paid-OCR HTTP 429 of a run; one instance per run."""

    def __init__(self) -> None:
        self.open = False

    def trip(self) -> bool:
        """Opens the breaker; True only the first time (caller logs once)."""
        first = not self.open
        self.open = True
        return first


# --- OCR order ------------------------------------------------------------
def resolve_scan_text(
    path: str, engines: Sequence, breaker: PaidOcrBreaker, min_chars: int
) -> TextResult:
    """Tries ``engines`` in order; returns the first usable text.

    Raises ``NoText("no_text", failures)`` when every engine fails. Failure
    kinds met on the way travel in ``TextResult.failures`` (FR-006).
    """
    failures: List[str] = []
    for engine in engines:
        prefix = engine.failure_prefix
        if engine.is_paid and breaker.open:
            failures.append(f"{prefix}_skipped_rate_limited")
            continue
        try:
            text, pages = engine.read(path)
        except OcrRateLimited:
            failures.append(f"{prefix}_rate_limited")
            breaker.trip()
            continue
        except OcrUnavailable:
            failures.append(f"{prefix}_unavailable")
            continue
        except OcrTimeout:
            failures.append(f"{prefix}_timeout")
            continue
        except OcrFailed:
            failures.append(f"{prefix}_error")
            continue
        if not is_usable(text, min_chars):
            failures.append(f"{prefix}_empty")
            continue
        return TextResult(text, pages, engine.source, tuple(failures))
    raise NoText(OUTCOME_NO_TEXT, failures)


# --- statistics -----------------------------------------------------------
@dataclass
class ExtractionStats:
    files: int = 0
    skipped: int = 0
    reused: int = 0
    extracted: int = 0
    by_source: Dict[str, int] = field(default_factory=lambda: {s: 0 for s in SOURCES})
    outcomes: Dict[str, int] = field(default_factory=lambda: {o: 0 for o in OUTCOMES})
    ocr_failures: Dict[str, int] = field(
        default_factory=lambda: {k: 0 for k in OCR_FAILURE_KINDS}
    )

    @property
    def errors(self) -> int:
        return sum(self.outcomes[o] for o in ERROR_OUTCOMES)

    def record_failures(self, kinds: Iterable[str]) -> None:
        for kind in kinds:
            self.ocr_failures[kind] = self.ocr_failures.get(kind, 0) + 1

    def record_outcome(self, kind: str) -> None:
        self.outcomes[kind] = self.outcomes.get(kind, 0) + 1

    def record_extracted(self, source: Optional[str]) -> None:
        self.extracted += 1
        key = source if source in self.by_source else SOURCE_UNKNOWN
        self.by_source[key] += 1

    def invariant_holds(self) -> bool:
        return (
            self.skipped + self.reused + self.extracted + sum(self.outcomes.values())
            == self.files
        )

    def as_dict(self) -> dict:
        return {
            "files": self.files,
            "skipped": self.skipped,
            "reused": self.reused,
            "extracted": self.extracted,
            "errors": self.errors,
            "by_source": dict(self.by_source),
            "outcomes": dict(self.outcomes),
            "ocr_failures": dict(self.ocr_failures),
        }
