"""LiteParseOcrEngine with a fake ``liteparse`` module (spec 045). Offline."""

import sys
import types

import pytest

from src.adapters.sources.sigpesq.local_ocr import LiteParseOcrEngine
from src.core.ports.ocr_engine import OcrFailed, OcrTimeout, OcrUnavailable


class FakeParseError(Exception):
    pass


class FakeParseTimeoutError(FakeParseError):
    pass


class FakeModel:
    def __init__(self, name="ocria-nano", complete=True):
        self.name = name
        self.complete = complete


def install_fake(monkeypatch, models=None, parse=None):
    """Injects a fake liteparse; returns a record of constructions/calls."""
    record = {"inits": [], "parsed": [], "exited": 0, "list_calls": 0}
    models_list = [FakeModel()] if models is None else models

    class FakeLiteParse:
        def __init__(self, **kwargs):
            record["inits"].append(kwargs)

        def parse(self, path):
            record["parsed"].append(path)
            if parse is not None:
                return parse(path)
            return types.SimpleNamespace(text="hello " * 100, num_pages=3)

        def close(self):
            record["exited"] += 1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    module = types.ModuleType("liteparse")
    module.LiteParse = FakeLiteParse
    module.ParseError = FakeParseError
    module.ParseTimeoutError = FakeParseTimeoutError
    models_mod = types.ModuleType("liteparse.models")

    def fake_list():
        record["list_calls"] += 1
        return models_list

    models_mod.list = fake_list
    module.models = models_mod
    monkeypatch.setitem(sys.modules, "liteparse", module)
    monkeypatch.setitem(sys.modules, "liteparse.models", models_mod)
    return record


def test_constructor_imports_nothing(monkeypatch):
    monkeypatch.delitem(sys.modules, "liteparse", raising=False)
    monkeypatch.setitem(sys.modules, "liteparse", None)  # import would fail
    engine = LiteParseOcrEngine(30)
    assert engine.source == "ocria-nano"
    assert engine.failure_prefix == "local_ocr"
    assert engine.is_paid is False


def test_import_failure_latches_unavailable(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "liteparse", None)
    engine = LiteParseOcrEngine(30)
    messages = []
    from loguru import logger

    sink = logger.add(lambda m: messages.append(str(m)), level="ERROR")
    try:
        for _ in range(3):
            with pytest.raises(OcrUnavailable):
                engine.read("a.pdf")
    finally:
        logger.remove(sink)
    assert len(messages) == 1
    assert "liteparse is not installed" in messages[0]


@pytest.mark.parametrize(
    "models", [[], [FakeModel("other")], [FakeModel(complete=False)]]
)
def test_model_missing_or_incomplete(monkeypatch, models):
    record = install_fake(monkeypatch, models=models)
    engine = LiteParseOcrEngine(30)
    with pytest.raises(OcrUnavailable):
        engine.read("a.pdf")
    with pytest.raises(OcrUnavailable):
        engine.read("b.pdf")
    assert record["inits"] == []  # nothing built, nothing downloaded
    assert record["list_calls"] == 1  # latched


def test_success_builds_parser_once(monkeypatch):
    record = install_fake(monkeypatch)
    engine = LiteParseOcrEngine(12.5)
    text, pages = engine.read("a.pdf")
    engine.read("b.pdf")
    assert text.startswith("hello") and pages == 3
    assert record["inits"] == [
        {
            "ocr_backend": "ocria-nano",
            "output_format": "markdown",
            "quiet": True,
            "pool_size": 1,
            "parse_timeout": 12.5,
        }
    ]
    assert record["parsed"] == ["a.pdf", "b.pdf"]


def test_timeout_keeps_engine_ready(monkeypatch):
    calls = {"n": 0}

    def parse(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise FakeParseTimeoutError("timed out")
        return types.SimpleNamespace(text="ok", num_pages=1)

    install_fake(monkeypatch, parse=parse)
    engine = LiteParseOcrEngine(1)
    with pytest.raises(OcrTimeout):
        engine.read("a.pdf")
    assert engine.read("b.pdf") == ("ok", 1)


@pytest.mark.parametrize("message", ["models not found", "Worker failed to initialize"])
def test_init_errors_latch_unavailable(monkeypatch, message):
    calls = {"n": 0}

    def parse(path):
        calls["n"] += 1
        raise FakeParseError(message)

    install_fake(monkeypatch, parse=parse)
    engine = LiteParseOcrEngine(1)
    with pytest.raises(OcrUnavailable):
        engine.read("a.pdf")
    with pytest.raises(OcrUnavailable):
        engine.read("b.pdf")
    assert calls["n"] == 1


@pytest.mark.parametrize("exc", [FakeParseError("bad page"), OSError("disk")])
def test_other_errors_are_per_document(monkeypatch, exc):
    install_fake(monkeypatch, parse=lambda path: (_ for _ in ()).throw(exc))
    engine = LiteParseOcrEngine(1)
    with pytest.raises(OcrFailed):
        engine.read("a.pdf")


def test_close_idempotent_and_exits_parser(monkeypatch):
    record = install_fake(monkeypatch)
    engine = LiteParseOcrEngine(1)
    engine.close()  # before any read: harmless
    engine.read("a.pdf")
    engine.close()
    engine.close()
    assert record["exited"] == 1


def test_logs_never_carry_text(monkeypatch):
    from loguru import logger

    secret = "CPF 123.456.789-00"
    messages = []

    def parse(path):
        raise FakeParseError(secret)

    install_fake(monkeypatch, parse=parse)
    sink = logger.add(lambda m: messages.append(str(m)), level="DEBUG")
    try:
        with pytest.raises(OcrFailed) as info:
            LiteParseOcrEngine(1).read("/x/PJ_1.pdf")
    finally:
        logger.remove(sink)
    assert all(secret not in m for m in messages)
    assert secret not in str(info.value)
    assert any("PJ_1" in m and "FakeParseError" in m for m in messages)


def test_real_module_with_empty_model_dir_is_unavailable(monkeypatch, tmp_path):
    """SC-008: no model means unavailable, never a download."""
    pytest.importorskip("liteparse")
    monkeypatch.setenv("LITEPARSE_MODEL_DIR", str(tmp_path))
    engine = LiteParseOcrEngine(5)
    with pytest.raises(OcrUnavailable):
        engine.read(str(tmp_path / "x.pdf"))
    assert list(tmp_path.iterdir()) == []
