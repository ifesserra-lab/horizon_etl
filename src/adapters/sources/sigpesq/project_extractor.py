"""Resilient ``ProjectExtractor`` and the OCR / docx helpers (spec 045).

The external ``agent_sigpesq`` library cannot be edited (it lives in another
repository). Its ``ProjectExtractor.extract_project`` asks ``text_for(path)``
for the text and then runs the chat step, so this module builds a SUBCLASS that
overrides only ``text_for`` (and ``finalize``, to carry the ``moeda`` default
that used to be a global monkeypatch). The chat step, prompt, schema and
``_meta`` writing stay in the library.

The subclass is built lazily from whatever class is handed in, so tests that
replace ``agent_sigpesq.extraction.ProjectExtractor`` keep working. Every check
that reads a PDF lives inside ``text_for``.

Nothing here logs or stores document text: logs carry the stem, the exception
class and the HTTP status only.
"""

import os
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import List, Optional, Tuple

from loguru import logger

from src.core.logic.project_text_source import (
    KIND_DOCX,
    KIND_PDF,
    OUTCOME_NO_TEXT,
    OUTCOME_UNREADABLE,
    OUTCOME_UNSUPPORTED,
    SOURCE_DOCX,
    SOURCE_PDF_TEXT,
    NoText,
    PaidOcrBreaker,
    TextResult,
    is_placeholder,
    is_usable,
    kind_from_signature,
    resolve_scan_text,
)
from src.core.ports.ocr_engine import OcrFailed, OcrRateLimited, OcrUnavailable

DEFAULT_MIN_PDF_TEXT_CHARS = 400

# Waits (seconds) before each retry of the chat step after an HTTP 429. The
# project key's chat quota is per request rate: once OCR made scans reach the
# chat step, consecutive documents got 429 after two calls (measured on
# 2026-12-01); a 30 s pause was enough. Worst case adds ~3.75 min per document,
# well inside the phase's 7200 s budget. Any other error is not retried.
CHAT_RETRY_WAITS: Tuple[float, ...] = (15.0, 30.0, 60.0, 120.0)
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def min_pdf_text_chars() -> int:
    """``MIN_PDF_TEXT_CHARS`` of the library (never copied), 400 as fallback."""
    try:
        from agent_sigpesq.extraction.mistral_extractor import MIN_PDF_TEXT_CHARS

        return int(MIN_PDF_TEXT_CHARS)
    except Exception:
        return DEFAULT_MIN_PDF_TEXT_CHARS


# ---------------------------------------------------------------- Mistral port
class MistralOcrEngine:
    """Paid OCR: wraps the extractor's own ``ocr_pdf`` (library code)."""

    source = "ocr"
    failure_prefix = "paid_ocr"
    is_paid = True

    def __init__(self, extractor):
        self._extractor = extractor

    def read(self, path: str) -> Tuple[str, Optional[int]]:
        ocr_pdf = getattr(self._extractor, "ocr_pdf", None)
        if ocr_pdf is None:
            raise OcrUnavailable("extractor has no ocr_pdf")
        stem = os.path.splitext(os.path.basename(path))[0]
        try:
            return ocr_pdf(path)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = type(exc).__name__ + (f" {status}" if status is not None else "")
            if status == 429:
                logger.warning("{} paid OCR rate limited ({})", stem, detail)
                raise OcrRateLimited(detail) from None
            logger.warning("{} paid OCR error ({})", stem, detail)
            raise OcrFailed(detail) from None


# ------------------------------------------------------------ content helpers
def sniff_document(path: str) -> str:
    """Document kind from content: first 8 bytes and, for a zip, its members."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(8)
    except OSError:
        return kind_from_signature(b"")
    names = None
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
        except (zipfile.BadZipFile, OSError):
            names = None
    return kind_from_signature(head, names)


def read_docx_text(path: str) -> str:
    """Text of a .docx with the stdlib (paragraphs on lines, runs joined)."""
    with zipfile.ZipFile(path) as archive:
        xml_bytes = archive.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    lines: List[str] = []
    for paragraph in root.iter(f"{_W}p"):
        parts: List[str] = []
        for node in paragraph.iter():
            if node.tag == f"{_W}t":
                parts.append(node.text or "")
            elif node.tag == f"{_W}tab":
                parts.append("\t")
            elif node.tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        lines.append("".join(parts))
    return "\n".join(lines)


def read_pdf_embedded(path: str) -> Tuple[str, int]:
    """Embedded PDF text and page count; raises ``NoText(unreadable_pdf)``."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("encrypted")
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
        return text, len(reader.pages)
    except Exception as exc:
        logger.warning(
            "{} unreadable PDF ({})",
            os.path.splitext(os.path.basename(path))[0],
            type(exc).__name__,
        )
        raise NoText(OUTCOME_UNREADABLE) from None


# ------------------------------------------------------------------- subclass
def build_resilient_extractor(base_class):
    """Returns ``ResilientProjectExtractor(base_class)`` (built lazily)."""

    class ResilientProjectExtractor(base_class):
        last_text: Optional[TextResult] = None
        _engines: Optional[list] = None
        _breaker: Optional[PaidOcrBreaker] = None
        chat_retry_waits: Tuple[float, ...] = CHAT_RETRY_WAITS
        _sleep = staticmethod(time.sleep)

        def configure(self, engines, breaker) -> None:
            self._engines = list(engines)
            self._breaker = breaker

        def text_for(self, pdf_path: str):
            self.last_text = None
            kind = sniff_document(pdf_path)
            min_chars = min_pdf_text_chars()
            if kind == KIND_DOCX:
                result = self._docx_text(pdf_path, min_chars)
            elif kind == KIND_PDF:
                result = self._pdf_text(pdf_path, min_chars)
            else:
                raise NoText(OUTCOME_UNSUPPORTED)
            self.last_text = result
            return result.text, result.pages, result.source

        def _docx_text(self, path: str, min_chars: int) -> TextResult:
            try:
                text = read_docx_text(path)
            except Exception as exc:
                logger.warning(
                    "{} unreadable docx ({})",
                    os.path.splitext(os.path.basename(path))[0],
                    type(exc).__name__,
                )
                raise NoText(OUTCOME_NO_TEXT) from None
            if not is_usable(text, min_chars):
                raise NoText(OUTCOME_NO_TEXT)
            return TextResult(text, None, SOURCE_DOCX)

        def _pdf_text(self, path: str, min_chars: int) -> TextResult:
            text, pages = read_pdf_embedded(path)
            if is_usable(text, min_chars):
                return TextResult(text, pages, SOURCE_PDF_TEXT)
            if is_placeholder(text, min_chars):
                raise NoText("placeholder")
            engines = self._engines
            if engines is None:
                engines = [MistralOcrEngine(self)]
            if self._breaker is None:
                self._breaker = PaidOcrBreaker()
            return resolve_scan_text(path, engines, self._breaker, min_chars)

        def extract_fields(self, codigo, text):
            """Library chat step, retried with backoff on HTTP 429 only."""
            waits = tuple(self.chat_retry_waits)
            for attempt in range(len(waits) + 1):
                try:
                    return super().extract_fields(codigo, text)
                except Exception as exc:
                    if attempt >= len(waits):
                        raise
                    if getattr(exc, "status_code", None) != 429:
                        raise
                    wait = waits[attempt]
                    logger.warning(
                        "{} chat rate limited (HTTP 429); retry {}/{} in {:.0f}s",
                        codigo,
                        attempt + 1,
                        len(waits),
                        wait,
                    )
                    self._sleep(wait)

        def finalize(self, codigo, raw, arquivo, num_pages, source):
            financiamento = raw.get("financiamento")
            if isinstance(financiamento, dict) and not financiamento.get("moeda"):
                financiamento["moeda"] = "BRL"
            return super().finalize(codigo, raw, arquivo, num_pages, source)

    return ResilientProjectExtractor
