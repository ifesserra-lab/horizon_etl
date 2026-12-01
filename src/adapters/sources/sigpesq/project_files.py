"""Acquisition of the SigPesq project documents (the ``PJ_*.json`` corpus).

Two stages, both talking to external systems:

  1. download  -- Playwright against the SigPesq portal, one PDF per project
  2. extract   -- Mistral chat (embedded text first; scans go to paid OCR with a
                  local OCR fallback; ``.docx`` is read directly) turning each
                  document into the structured JSON that ``enrich_projects``
                  consumes from ``data/exports/project_sigpesq_files_json/``

Both stages are RESUMABLE and skip what already exists. That is the whole point:
extraction costs money per document, so a re-run must only pay for what is new.
Pass ``force=True`` to re-extract everything.

This closes a gap called out in ADR-002: the documents used to be produced by an
undocumented manual process outside the repository, which is why they went
missing and the enrichment phase silently processed nothing.
"""

import glob
import json
import os
import time
import zipfile

from loguru import logger

from src.adapters.sources.sigpesq.adapter import (
    _SIGPESQ_429_WAIT_SECONDS,
    _SIGPESQ_MAX_RETRIES,
    SigPesqAdapter,
)
from src.adapters.sources.sigpesq.local_ocr import LiteParseOcrEngine
from src.adapters.sources.sigpesq.project_extractor import (
    MistralOcrEngine,
    build_resilient_extractor,
    sniff_document,
)
from src.core.logic.project_text_source import (
    KIND_DOCX,
    KIND_PDF,
    ORDER_LOCAL_FIRST,
    OUTCOME_CHAT_ERROR,
    OUTCOME_NO_TEXT,
    OUTCOME_PLACEHOLDER,
    OUTCOME_UNSUPPORTED,
    ExtractionStats,
    NoText,
    PaidOcrBreaker,
    parse_local_ocr_timeout,
    parse_ocr_order,
)

DEFAULT_PDF_ROOT = "data/raw/sigpesq_project_files"
DEFAULT_JSON_DIR = "data/exports/project_sigpesq_files_json"


class SigPesqProjectFilesAdapter(SigPesqAdapter):
    """Downloads the per-project PDFs and extracts them into structured JSON.

    Inherits credential validation and the macOS browser workaround from
    ``SigPesqAdapter``; everything else is specific to the document corpus.
    """

    def __init__(
        self, pdf_root: str = DEFAULT_PDF_ROOT, json_dir: str = DEFAULT_JSON_DIR
    ):
        super().__init__(download_dir=pdf_root)
        self.json_dir = json_dir
        os.makedirs(self.json_dir, exist_ok=True)

    @property
    def pdf_dir(self) -> str:
        """Where the strategy actually drops the files (it appends the subdir)."""
        return os.path.join(self.download_dir, "project_files")

    # ------------------------------------------------------------------ stage 1
    def download_pdfs(self, limit=None) -> dict:
        """Downloads every project PDF, skipping those already on disk.

        Unlike ``SigPesqAdapter.extract``, the download directory is NOT cleaned
        between runs. Clearing it would throw away work the portal rate-limits us
        for re-fetching, and the strategy is resumable by design.
        """
        import asyncio

        from agent_sigpesq.services.reports_service import SigpesqReportService

        from src.adapters.sources.sigpesq.project_files_strategy import (
            build_resilient_strategy,
        )

        self._validate_environment()
        before = self._count_files()
        logger.info(
            "Downloading project PDFs into {} ({} already present)",
            self.pdf_dir,
            before,
        )

        # Resilient discovery instead of the library's fixed id fragment, which
        # stopped matching the portal. See project_files_strategy.py for why.
        strategy = build_resilient_strategy(limit=limit)

        for attempt in range(1, _SIGPESQ_MAX_RETRIES + 1):
            rate_limited = {"seen": False}

            async def run_agent():
                self._patch_browser_factory()
                service = SigpesqReportService(
                    headless=True,
                    download_dir=self.download_dir,
                    strategies=[strategy],
                )
                self._attach_http_429_logging(service, rate_limited)
                return await service.run()

            if asyncio.run(run_agent()):
                break

            if rate_limited["seen"] and attempt < _SIGPESQ_MAX_RETRIES:
                wait = _SIGPESQ_429_WAIT_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "HTTP 429 on attempt {}/{}. Waiting {}s (keeping downloaded "
                    "PDFs — the strategy resumes from them)",
                    attempt,
                    _SIGPESQ_MAX_RETRIES,
                    wait,
                )
                time.sleep(wait)
                continue

            # A partial download is still progress: the next run resumes from it.
            logger.warning(
                "Project PDF download reported failure on attempt {}; keeping "
                "whatever landed on disk",
                attempt,
            )
            break

        after = self._count_files()
        stats = {"pdfs_before": before, "pdfs_after": after, "new": after - before}
        # Per-outcome counts: they are what tells "this project has no attachment"
        # apart from "the portal changed and we could not read the page".
        stats["outcomes"] = strategy.summary()
        logger.info("PDF download finished: {}", stats)
        return stats

    # ------------------------------------------------------------------ stage 2
    def extract_json(self, force: bool = False, limit=None) -> dict:
        """Extracts each document into ``PJ_<code>.json``, skipping existing ones.

        Skipping is what keeps this affordable: only documents without a JSON
        cost an API call. Before paying, each pending document is looked up in
        the previous run's ``exports_canonical.zip`` (living next to the
        corpus): an archived copy is restored locally instead of re-extracting.
        ``force=True`` re-extracts everything, bypassing both the local skip
        and the archive reuse.

        Every regular file in the folder is considered, classified by CONTENT
        (never by extension) and counted under exactly one outcome (spec 045).
        Scans fall back to a local OCR when the paid one fails. Returns the
        statistics dict of ``ExtractionStats``; nothing here logs document text.
        """
        files = self._list_files()
        if limit is not None:
            files = files[:limit]

        stats = ExtractionStats(files=len(files))
        if not files:
            logger.warning(
                "No files in {} — run the download stage first", self.pdf_dir
            )
            return stats.as_dict()

        pending = [
            p
            for p in files
            if force
            or not os.path.exists(
                os.path.join(
                    self.json_dir, os.path.splitext(os.path.basename(p))[0] + ".json"
                )
            )
        ]
        stats.skipped = len(files) - len(pending)
        logger.info(
            "{} files | {} already extracted (skipped) | {} to extract",
            len(files),
            stats.skipped,
            len(pending),
        )
        if not pending:
            return self._finish(stats)

        # Reuse pass (feature 013): the previous run's archive may already
        # hold the extracted document. Restoring it costs nothing, so it runs
        # BEFORE the extractor is imported or built — a fully-reused run makes
        # zero extraction calls and never needs the API key.
        still_pending = pending
        if not force:
            archive = self._open_previous_archive()
            if archive is not None:
                try:
                    still_pending = self._reuse_from_archive(archive, pending, stats)
                finally:
                    archive.close()

        # Content sniff (first bytes only): legacy .doc and unknown files are
        # reported by name and need neither extractor nor API key.
        extractable = []
        for path in still_pending:
            kind = sniff_document(path)
            if kind in (KIND_PDF, KIND_DOCX):
                extractable.append(path)
                continue
            stats.record_outcome(OUTCOME_UNSUPPORTED)
            logger.warning(
                "{} unsupported type ({}); not extracted", os.path.basename(path), kind
            )

        if not extractable:
            return self._finish(stats)

        # Imported only when there is work to do, for two reasons: it pulls the
        # optional [extract] dependencies, and it raises without MISTRAL_KEY. A
        # machine with neither can still run this phase as a no-op.
        extractor = self._build_extractor()

        order, bad_order = parse_ocr_order(os.getenv("SIGPESQ_OCR_ORDER"))
        if bad_order:
            logger.warning(
                "SIGPESQ_OCR_ORDER='{}' is not mistral-first or local-first; "
                "using mistral-first",
                os.getenv("SIGPESQ_OCR_ORDER"),
            )
        timeout, bad_timeout = parse_local_ocr_timeout(
            os.getenv("SIGPESQ_LOCAL_OCR_TIMEOUT")
        )
        if bad_timeout:
            logger.warning(
                "SIGPESQ_LOCAL_OCR_TIMEOUT='{}' is not a number of seconds above "
                "zero; using {:g}",
                os.getenv("SIGPESQ_LOCAL_OCR_TIMEOUT"),
                timeout,
            )
        breaker = PaidOcrBreaker()
        paid_engine = MistralOcrEngine(extractor)
        local_engine = LiteParseOcrEngine(timeout)
        engines = (
            [local_engine, paid_engine]
            if order == ORDER_LOCAL_FIRST
            else [paid_engine, local_engine]
        )
        if hasattr(extractor, "configure"):
            extractor.configure(engines, breaker)

        total = len(extractable)
        breaker_logged = False
        try:
            for index, path in enumerate(extractable, 1):
                stem = os.path.splitext(os.path.basename(path))[0]
                self._extract_one(extractor, path, index, total, stem, stats)
                if breaker.open and not breaker_logged:
                    breaker_logged = True
                    logger.warning(
                        "paid OCR rate limited (HTTP 429): skipping paid OCR for "
                        "the rest of this run"
                    )
        finally:
            local_engine.close()

        return self._finish(stats)

    def _extract_one(self, extractor, path, index, total, stem, stats) -> None:
        """Extracts one document and counts it under exactly one outcome."""
        extractor.last_text = None
        out_path = os.path.join(self.json_dir, f"{stem}.json")
        try:
            projeto = extractor.extract_project(path)
        except NoText as exc:
            stats.record_failures(exc.failures)
            stats.record_outcome(exc.kind)
            if exc.kind == OUTCOME_PLACEHOLDER:
                logger.info(
                    '[{}/{}] {} placeholder ("arquivo anexado no projeto"); '
                    "not an error",
                    index,
                    total,
                    stem,
                )
            elif exc.kind == OUTCOME_NO_TEXT:
                logger.warning(
                    "[{}/{}] {} no usable text ({})",
                    index,
                    total,
                    stem,
                    ", ".join(exc.failures) or "no engine produced text",
                )
            else:
                logger.warning("[{}/{}] {} {}", index, total, stem, exc.kind)
            return
        except Exception as exc:  # one bad document must not sink the batch
            last = getattr(extractor, "last_text", None)
            if last is not None:
                stats.record_failures(last.failures)
            stats.record_outcome(OUTCOME_CHAT_ERROR)
            status = getattr(exc, "status_code", None)
            logger.warning(
                "[{}/{}] {} chat step FAILED: {}{}",
                index,
                total,
                stem,
                type(exc).__name__,
                f" {status}" if status is not None else "",
            )
            return

        data = projeto.model_dump(by_alias=True)
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        meta = data.get("_meta") or {}
        stats.record_extracted(meta.get("fonte_texto"))
        last = getattr(extractor, "last_text", None)
        if last is not None:
            stats.record_failures(last.failures)
        missing = meta.get("campos_ausentes") or []
        logger.info(
            "[{}/{}] {} -> {} [{}]{}",
            index,
            total,
            stem,
            os.path.basename(out_path),
            meta.get("fonte_texto") or "unknown",
            f" (campos ausentes: {', '.join(missing)})" if missing else "",
        )

    def _finish(self, stats: ExtractionStats) -> dict:
        result = stats.as_dict()
        logger.info("Extraction finished: {}", result)
        return result

    # --------------------------------------------------- archive reuse helpers
    def _open_previous_archive(self):
        """Opens ``exports_canonical.zip`` from the export folder, if readable.

        The archive lives next to the corpus (it is written by
        ``zip_exports_task`` into the same ``OUTPUT_DIR``). Any doubt — absent,
        stale-corrupt, unreadable — degrades to normal extraction.
        """
        archive_path = os.path.join(
            os.path.dirname(self.json_dir), "exports_canonical.zip"
        )
        if not os.path.exists(archive_path):
            return None
        try:
            return zipfile.ZipFile(archive_path)
        except (zipfile.BadZipFile, OSError) as exc:
            logger.warning(
                "Export archive unreadable ({}); extracting all pending documents",
                exc,
            )
            return None

    def _reuse_from_archive(self, archive, pending, stats: ExtractionStats):
        """Restores archived documents for pending stems; returns the rest.

        Matching is exactly ``project_sigpesq_files_json/<stem>.json`` — the
        same folder the zip ships and the same stem the pipeline uses. A
        malformed archived copy is not trusted: that PDF falls back to a real
        extraction.
        """
        by_name = {
            os.path.basename(name): name
            for name in archive.namelist()
            if os.path.dirname(name) == "project_sigpesq_files_json"
        }
        still_pending = []
        for pdf in pending:
            stem = os.path.splitext(os.path.basename(pdf))[0]
            entry = by_name.get(f"{stem}.json")
            if entry is None:
                still_pending.append(pdf)
                continue
            try:
                document = json.loads(archive.read(entry))
            except (ValueError, zipfile.BadZipFile) as exc:
                logger.warning(
                    "Archived document {} unusable ({}); extracting instead",
                    entry,
                    exc,
                )
                still_pending.append(pdf)
                continue
            out_path = os.path.join(self.json_dir, f"{stem}.json")
            with open(out_path, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False, indent=2)
            stats.reused += 1
            logger.info("Reused archived document for {} (no extraction call)", stem)
        if stats.reused:
            logger.info(
                "{} documents restored from the export archive",
                stats.reused,
            )
        return still_pending

    def _build_extractor(self):
        """Builds the Mistral-backed extractor, with actionable import errors."""
        try:
            from agent_sigpesq.extraction import ProjectExtractor
        except ImportError as exc:
            from src.adapters.sources.sigpesq.project_files_strategy import (
                MISSING_EXTRACTION_DEPS_HELP,
            )

            logger.error(MISSING_EXTRACTION_DEPS_HELP)
            raise ImportError(MISSING_EXTRACTION_DEPS_HELP) from exc

        # The subclass overrides only ``text_for`` and ``finalize`` (the moeda
        # default that used to be a global monkeypatch); see project_extractor.
        extractor_class = build_resilient_extractor(ProjectExtractor)
        chat_model = os.getenv("MISTRAL_CHAT_MODEL", "ministral-8b-latest")
        try:
            return extractor_class(chat_model=chat_model)
        except TypeError:
            return extractor_class()

    # ------------------------------------------------------------------ helpers
    def _list_files(self) -> list:
        """Every regular file of the raw folder (any extension), sorted."""
        if not os.path.isdir(self.pdf_dir):
            return []
        paths = (os.path.join(self.pdf_dir, n) for n in os.listdir(self.pdf_dir))
        return sorted(p for p in paths if os.path.isfile(p))

    def _count_files(self) -> int:
        return len(self._list_files())

    def count_documents(self) -> int:
        """How many ``PJ_*.json`` the enrichment phase will find."""
        return len(glob.glob(os.path.join(self.json_dir, "PJ_*.json")))

    # ------------------------------------------------------------------ ISource
    def extract(self, download_strategies: list = None) -> dict:
        """Runs both stages. Signature kept compatible with the parent adapter."""
        stats = {"download": self.download_pdfs(), "extraction": self.extract_json()}
        return stats
