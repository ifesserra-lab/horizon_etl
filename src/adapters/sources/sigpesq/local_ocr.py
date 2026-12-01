"""Local OCR engine (OCRia-nano-1 through liteparse), spec 045.

``liteparse`` is imported lazily, on the first ``read``: a run with no scan
never imports it and never starts its worker process. Every way the engine can
be unable to run (package missing, model missing or incomplete, worker failing
to initialise) becomes ``OcrUnavailable``, latched for the run and logged once,
so the weekly extraction degrades instead of failing. The model is never
downloaded here (``make ocr-model`` / the workflow pull it).

Logs carry the file stem, the exception class and counts only, never text.
"""

import os
from typing import Optional, Tuple

from loguru import logger

from src.core.ports.ocr_engine import OcrFailed, OcrTimeout, OcrUnavailable

_INIT_FAILURE_MARKERS = ("models not found", "failed to initialize")


class LiteParseOcrEngine:
    source = "ocria-nano"
    failure_prefix = "local_ocr"
    is_paid = False

    def __init__(self, timeout_s: float, model: str = "ocria-nano"):
        self.timeout_s = timeout_s
        self.model = model
        self._parser = None
        self._lp = None  # the imported liteparse module
        self._unavailable: Optional[str] = None  # latched reason

    # ------------------------------------------------------------- internals
    def _latch(self, reason: str, log: str) -> None:
        self._unavailable = reason
        logger.error(log)

    def _ensure_ready(self) -> None:
        if self._unavailable is not None:
            raise OcrUnavailable(self._unavailable)
        if self._parser is not None:
            return
        try:
            import liteparse
            from liteparse import models as lp_models
        except ImportError:
            self._latch(
                "liteparse not installed",
                "local OCR unavailable: liteparse is not installed "
                "(pip install -r requirements.txt)",
            )
            raise OcrUnavailable(self._unavailable)
        installed = [
            m
            for m in lp_models.list()
            if getattr(m, "name", None) == self.model and getattr(m, "complete", False)
        ]
        if not installed:
            self._latch(
                "model missing or incomplete",
                f"local OCR unavailable: model {self.model} missing or "
                "incomplete (make ocr-model)",
            )
            raise OcrUnavailable(self._unavailable)
        self._lp = liteparse
        self._parser = liteparse.LiteParse(
            ocr_backend=self.model,
            output_format="markdown",
            quiet=True,
            pool_size=1,
            parse_timeout=self.timeout_s,
        )

    # ------------------------------------------------------------------ port
    def read(self, path: str) -> Tuple[str, Optional[int]]:
        self._ensure_ready()
        stem = os.path.splitext(os.path.basename(path))[0]
        lp = self._lp
        try:
            result = self._parser.parse(path)
        except lp.ParseTimeoutError as exc:
            logger.warning(
                "{} local OCR timeout after {}s ({})",
                stem,
                self.timeout_s,
                type(exc).__name__,
            )
            raise OcrTimeout(f"timeout after {self.timeout_s}s") from None
        except lp.ParseError as exc:
            message = str(exc).lower()
            if any(marker in message for marker in _INIT_FAILURE_MARKERS):
                self._latch(
                    type(exc).__name__,
                    f"local OCR unavailable: {type(exc).__name__}",
                )
                raise OcrUnavailable(type(exc).__name__) from None
            logger.warning("{} local OCR error: {}", stem, type(exc).__name__)
            raise OcrFailed(type(exc).__name__) from None
        except OSError as exc:
            logger.warning("{} local OCR error: {}", stem, type(exc).__name__)
            raise OcrFailed(type(exc).__name__) from None
        return result.text, result.num_pages

    def close(self) -> None:
        parser, self._parser = self._parser, None
        if parser is None:
            return
        try:
            parser.close()
        except Exception as exc:  # shutting down; never mask the run
            logger.warning("local OCR close failed: {}", type(exc).__name__)
