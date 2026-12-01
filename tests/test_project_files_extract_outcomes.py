"""extract_json over a mixed folder: outcomes, sources, OCR failures (spec 045).

Offline: the library extractor is a fake whose ``ocr_pdf`` plays the Mistral
429, the local engine is a ``FakeEngine``; no network, no model.
"""

import json
import os
import zipfile

import pytest
from agent_sigpesq.extraction import Projeto
from loguru import logger

import src.adapters.sources.sigpesq.project_files as project_files_module
from src.adapters.sources.sigpesq.project_files import SigPesqProjectFilesAdapter
from src.core.ports.ocr_engine import OcrTimeout, OcrUnavailable
from tests.ocr_fakes import (
    FakeEngine,
    FakeSDKError,
    build_docx,
    long_text,
    write_image_only_pdf,
    write_text_pdf,
)

SECRET = "SEGREDO-OCR-TEXT-CPF-000"
LOCAL_TEXT = (SECRET + " " + long_text(500), 1)


def make_base(paid_behaviour=None, chat_fail=()):
    """A fake library ProjectExtractor (text_for -> chat -> finalize)."""

    class FakeLib:
        instances = []
        ocr_calls = 0
        chat_calls = []

        def __init__(self, chat_model=None):
            FakeLib.instances.append(self)

        def ocr_pdf(self, path):
            FakeLib.ocr_calls += 1
            if isinstance(paid_behaviour, BaseException):
                raise paid_behaviour
            return paid_behaviour

        def text_for(self, path):
            raise AssertionError("library text_for must not run")

        def extract_project(self, path):
            text, pages, source = self.text_for(path)
            stem = os.path.splitext(os.path.basename(path))[0]
            FakeLib.chat_calls.append(stem)
            if stem in chat_fail:
                raise RuntimeError("chat exploded: " + text[:20])
            return self.finalize(
                stem.replace("_", " "), {"titulo": "t"}, stem, pages, source
            )

        def finalize(self, codigo, raw, arquivo, num_pages, source):
            raw["codigo"] = codigo
            raw["_meta"] = {
                "arquivo": arquivo,
                "paginas": num_pages,
                "fonte_texto": source,
            }
            return Projeto.model_validate(raw)

    return FakeLib


@pytest.fixture
def adapter(tmp_path):
    return SigPesqProjectFilesAdapter(
        pdf_root=str(tmp_path / "pdfs"),
        json_dir=str(tmp_path / "exports" / "project_sigpesq_files_json"),
    )


@pytest.fixture
def setup(monkeypatch):
    """Installs a fake library + a FakeEngine as the local engine."""

    def install(paid=None, local_script=None, chat_fail=()):
        lib = make_base(paid, chat_fail)
        monkeypatch.setattr("agent_sigpesq.extraction.ProjectExtractor", lib)
        local = FakeEngine(
            "ocria-nano", "local_ocr", False, local_script or [LOCAL_TEXT]
        )
        monkeypatch.setattr(project_files_module, "LiteParseOcrEngine", lambda t: local)
        return lib, local

    monkeypatch.delenv("SIGPESQ_OCR_ORDER", raising=False)
    monkeypatch.delenv("SIGPESQ_LOCAL_OCR_TIMEOUT", raising=False)
    return install


@pytest.fixture
def logs():
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")
    yield records
    logger.remove(sink)


def put(adapter, name, kind="fake"):
    os.makedirs(adapter.pdf_dir, exist_ok=True)
    path = os.path.join(adapter.pdf_dir, name)
    stem = os.path.splitext(name)[0]
    if kind == "fake":
        open(path, "wb").write(b"%PDF-1.4 fake")
    elif kind == "scan":
        write_image_only_pdf(path)
    elif kind == "text":
        write_text_pdf(path, long_text(600))
    elif kind == "placeholder":
        write_text_pdf(path, "ARQUIVO ANEXADO NO PROJETO")
    elif kind == "corrupt":
        open(path, "wb").write(b"%PDF-1.4 not really a pdf")
    elif kind == "docx":
        build_docx(path, [long_text(300), long_text(300)])
    elif kind == "ole2":
        open(path, "wb").write(bytes.fromhex("D0CF11E0A1B11AE1") + b"x" * 20)
    elif kind == "unknown":
        open(path, "wb").write(b"hello there")
    return stem


def written(adapter, stem):
    with open(os.path.join(adapter.json_dir, f"{stem}.json"), encoding="utf-8") as f:
        return json.load(f)


def assert_invariant(stats):
    assert (
        stats["skipped"]
        + stats["reused"]
        + stats["extracted"]
        + sum(stats["outcomes"].values())
        == stats["files"]
    )
    assert sum(stats["by_source"].values()) == stats["extracted"]


# ----------------------------------------------------------------- part 1
def test_scan_recovered_by_local_ocr_after_429(adapter, setup):
    lib, local = setup(paid=FakeSDKError(429))
    first = put(adapter, "PJ_1.pdf", "scan")
    second = put(adapter, "PJ_2.pdf", "scan")
    stats = adapter.extract_json()
    assert stats["extracted"] == 2
    assert written(adapter, first)["_meta"]["fonte_texto"] == "ocria-nano"
    assert written(adapter, second)["_meta"]["fonte_texto"] == "ocria-nano"
    assert lib.ocr_calls == 1  # breaker: second scan never reaches paid OCR
    assert len(local.calls) == 2
    assert stats["ocr_failures"]["paid_ocr_rate_limited"] == 1
    assert stats["ocr_failures"]["paid_ocr_skipped_rate_limited"] == 1
    assert_invariant(stats)


def test_local_engine_closed_even_on_unexpected_error(adapter, setup, monkeypatch):
    lib, local = setup(paid=FakeSDKError(429))
    put(adapter, "PJ_1.pdf", "scan")

    def boom(*a, **k):
        raise KeyboardInterrupt()

    monkeypatch.setattr(SigPesqProjectFilesAdapter, "_extract_one", boom)
    with pytest.raises(KeyboardInterrupt):
        adapter.extract_json()
    assert local.closed == 1


def test_invalid_order_warns_once_and_uses_default(adapter, setup, monkeypatch, logs):
    lib, local = setup(paid=(long_text(500), 1))
    monkeypatch.setenv("SIGPESQ_OCR_ORDER", "sideways")
    put(adapter, "PJ_1.pdf", "scan")
    stats = adapter.extract_json()
    warnings = [r for r in logs if "SIGPESQ_OCR_ORDER" in r["message"]]
    assert len(warnings) == 1
    assert written(adapter, "PJ_1")["_meta"]["fonte_texto"] == "ocr"  # paid first
    assert local.calls == []
    assert stats["extracted"] == 1


def test_local_first_order(adapter, setup, monkeypatch):
    lib, local = setup(paid=(long_text(500), 1))
    monkeypatch.setenv("SIGPESQ_OCR_ORDER", "local-first")
    put(adapter, "PJ_1.pdf", "scan")
    adapter.extract_json()
    assert written(adapter, "PJ_1")["_meta"]["fonte_texto"] == "ocria-nano"
    assert lib.ocr_calls == 0


def test_invalid_timeout_warns(adapter, setup, monkeypatch, logs):
    setup(paid=FakeSDKError(429))
    monkeypatch.setenv("SIGPESQ_LOCAL_OCR_TIMEOUT", "-4")
    put(adapter, "PJ_1.pdf", "scan")
    adapter.extract_json()
    assert len([r for r in logs if "SIGPESQ_LOCAL_OCR_TIMEOUT" in r["message"]]) == 1


# ----------------------------------------------------------------- part 2
def test_stats_shape_sources_and_chat_error(adapter, setup):
    lib, local = setup(paid=FakeSDKError(429), chat_fail={"PJ_9"})
    put(adapter, "PJ_1.pdf", "text")
    put(adapter, "PJ_2.pdf", "scan")
    put(adapter, "PJ_9.pdf", "scan")  # chat step fails after OCR
    stats = adapter.extract_json()
    assert set(stats) == {
        "files",
        "skipped",
        "reused",
        "extracted",
        "errors",
        "by_source",
        "outcomes",
        "ocr_failures",
    }
    assert "pdfs" not in stats
    assert stats["files"] == 3
    assert stats["extracted"] == 2
    assert stats["by_source"]["pdf-text"] == 1
    assert stats["by_source"]["ocria-nano"] == 1
    assert stats["outcomes"]["chat_error"] == 1
    assert stats["errors"] == 1
    assert not os.path.exists(os.path.join(adapter.json_dir, "PJ_9.json"))
    # FR-006: recovered document still shows the paid failure; chat error adds too
    assert stats["ocr_failures"]["paid_ocr_rate_limited"] == 1
    assert stats["ocr_failures"]["paid_ocr_skipped_rate_limited"] == 1
    assert_invariant(stats)


def test_all_failure_keys_present(adapter, setup):
    setup()
    put(adapter, "PJ_1.pdf", "fake")
    stats = adapter.extract_json()
    for kind in (
        "paid_ocr_rate_limited",
        "paid_ocr_skipped_rate_limited",
        "paid_ocr_error",
        "paid_ocr_empty",
        "paid_ocr_unavailable",
        "local_ocr_unavailable",
        "local_ocr_empty",
        "local_ocr_timeout",
        "local_ocr_error",
    ):
        assert stats["ocr_failures"][kind] == 0


def test_no_text_outcome(adapter, setup):
    setup(paid=FakeSDKError(500), local_script=[OcrUnavailable()])
    put(adapter, "PJ_1.pdf", "scan")
    stats = adapter.extract_json()
    assert stats["outcomes"]["no_text"] == 1
    assert stats["errors"] == 1
    assert stats["ocr_failures"]["paid_ocr_error"] == 1
    assert stats["ocr_failures"]["local_ocr_unavailable"] == 1
    assert_invariant(stats)


# ----------------------------------------------------------------- part 3
def test_placeholder_unreadable_and_normal(adapter, setup, logs):
    lib, local = setup()
    put(adapter, "PJ_1.pdf", "placeholder")
    put(adapter, "PJ_2.pdf", "corrupt")
    put(adapter, "PJ_3.pdf", "text")
    stats = adapter.extract_json()
    assert stats["outcomes"]["placeholder"] == 1
    assert stats["outcomes"]["unreadable_pdf"] == 1
    assert stats["errors"] == 1  # placeholder contributes 0 (SC-002)
    assert stats["extracted"] == 1
    assert not os.path.exists(os.path.join(adapter.json_dir, "PJ_1.json"))
    assert not os.path.exists(os.path.join(adapter.json_dir, "PJ_2.json"))
    assert lib.ocr_calls == 0 and local.calls == []
    assert lib.chat_calls == ["PJ_3"]
    assert any(
        r["level"].name == "INFO"
        and 'PJ_1 placeholder ("arquivo anexado no projeto"); not an error'
        in r["message"]
        for r in logs
    )
    assert_invariant(stats)


# ----------------------------------------------------------------- part 4
def test_any_extension_listed_sorted_with_limit(adapter, setup):
    setup()
    for name in ("b.docx", "a.doc", "c.bin", "d.pdf"):
        put(adapter, name, "unknown")
    assert [os.path.basename(p) for p in adapter._list_files()] == [
        "a.doc",
        "b.docx",
        "c.bin",
        "d.pdf",
    ]
    stats = adapter.extract_json(limit=3)
    assert stats["files"] == 3


def test_unsupported_types_logged_by_name(adapter, setup, logs, monkeypatch):
    calls = []
    monkeypatch.setattr(
        SigPesqProjectFilesAdapter,
        "_build_extractor",
        lambda self: calls.append(1),
    )
    put(adapter, "PJ_1.doc", "ole2")
    put(adapter, "PJ_2.bin", "unknown")
    stats = adapter.extract_json()
    assert calls == []  # no extractor, no key
    assert stats["outcomes"]["unsupported_type"] == 2
    assert stats["errors"] == 0
    messages = [r["message"] for r in logs if r["level"].name == "WARNING"]
    assert "PJ_1.doc unsupported type (ole2); not extracted" in messages
    assert "PJ_2.bin unsupported type (unknown); not extracted" in messages
    assert_invariant(stats)


def test_docx_named_pdf_is_read_as_docx(adapter, setup):
    lib, local = setup()
    put(adapter, "PJ_2855.pdf", "docx")
    stats = adapter.extract_json()
    assert written(adapter, "PJ_2855")["_meta"]["fonte_texto"] == "docx"
    assert stats["by_source"]["docx"] == 1
    assert lib.ocr_calls == 0 and local.calls == []


def test_fake_13_byte_pdfs_still_pass_the_sniff(adapter, monkeypatch):
    seen = []

    class OldStyle:
        def __init__(self, chat_model=None):
            pass

        def extract_project(self, path):
            seen.append(path)
            return Projeto.model_validate(
                {"codigo": "PJ 1", "titulo": "t", "_meta": {"arquivo": "a"}}
            )

    monkeypatch.setattr("agent_sigpesq.extraction.ProjectExtractor", OldStyle)
    put(adapter, "PJ_1.pdf", "fake")
    stats = adapter.extract_json()
    assert stats["extracted"] == 1 and len(seen) == 1
    assert stats["by_source"]["unknown"] == 1


# ----------------------------------------------------------------- part 5
def test_local_unavailable_degrades(adapter, setup):
    lib, local = setup(paid=FakeSDKError(429), local_script=[OcrUnavailable()])
    put(adapter, "PJ_1.pdf", "scan")
    put(adapter, "PJ_2.pdf", "scan")
    put(adapter, "PJ_3.pdf", "text")
    put(adapter, "PJ_4.pdf", "docx")
    put(adapter, "PJ_5.pdf", "placeholder")
    stats = adapter.extract_json()
    assert stats["ocr_failures"]["local_ocr_unavailable"] == 2
    assert stats["outcomes"]["no_text"] == 2
    assert stats["extracted"] == 2
    assert stats["outcomes"]["placeholder"] == 1
    assert_invariant(stats)


def test_local_timeout_then_next_document(adapter, setup):
    lib, local = setup(paid=FakeSDKError(429), local_script=[OcrTimeout(), LOCAL_TEXT])
    put(adapter, "PJ_1.pdf", "scan")
    put(adapter, "PJ_2.pdf", "scan")
    stats = adapter.extract_json()
    assert stats["ocr_failures"]["local_ocr_timeout"] == 1
    assert stats["outcomes"]["no_text"] == 1
    assert stats["extracted"] == 1
    assert_invariant(stats)


# ----------------------------------------------------------------- part 6
def test_existing_json_is_skipped_without_any_call(adapter, setup):
    lib, local = setup(paid=FakeSDKError(429))
    put(adapter, "PJ_1.pdf", "scan")
    first = adapter.extract_json()
    assert first["extracted"] == 1
    lib.ocr_calls = 0
    local.calls.clear()
    lib.chat_calls.clear()
    second = adapter.extract_json()
    assert second["skipped"] == 1 and second["extracted"] == 0
    assert lib.ocr_calls == 0 and local.calls == [] and lib.chat_calls == []
    assert_invariant(second)


def test_force_reprocesses(adapter, setup):
    lib, local = setup(paid=FakeSDKError(429))
    put(adapter, "PJ_1.pdf", "scan")
    adapter.extract_json()
    again = adapter.extract_json(force=True)
    assert again["extracted"] == 1 and again["skipped"] == 0


def test_archive_reuse_runs_before_any_extractor(adapter, monkeypatch):
    calls = []
    monkeypatch.setattr(
        SigPesqProjectFilesAdapter, "_build_extractor", lambda s: calls.append(1)
    )
    put(adapter, "PJ_1.pdf", "scan")
    archive = os.path.join(os.path.dirname(adapter.json_dir), "exports_canonical.zip")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(
            "project_sigpesq_files_json/PJ_1.json", json.dumps({"codigo": "PJ 1"})
        )
    stats = adapter.extract_json()
    assert stats["reused"] == 1 and calls == []
    assert_invariant(stats)


def test_no_ocr_text_in_logs_or_json(adapter, setup, logs):
    lib, local = setup(paid=FakeSDKError(429), chat_fail={"PJ_2"})
    put(adapter, "PJ_1.pdf", "scan")
    put(adapter, "PJ_2.pdf", "scan")
    adapter.extract_json()
    assert all(SECRET not in r["message"] for r in logs)
    document = written(adapter, "PJ_1")
    schema_keys = {f.alias or n for n, f in Projeto.model_fields.items()}
    assert set(document) == schema_keys
    assert SECRET not in json.dumps(document)
    assert set(document["_meta"]) >= {"arquivo", "fonte_texto"}
