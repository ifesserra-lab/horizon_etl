"""Pure text-source policy of the project-files extraction (spec 045)."""

import pytest

from src.core.logic.project_text_source import (
    ExtractionStats,
    NoText,
    PaidOcrBreaker,
    TextResult,
    is_placeholder,
    is_usable,
    kind_from_signature,
    normalize_text,
    parse_local_ocr_timeout,
    parse_ocr_order,
    resolve_scan_text,
)
from src.core.ports.ocr_engine import (
    OcrFailed,
    OcrRateLimited,
    OcrTimeout,
    OcrUnavailable,
)
from tests.ocr_fakes import FakeEngine, long_text

MIN = 400


# ------------------------------------------------------------ part 1: basics
def test_is_usable_boundary_and_strip():
    assert not is_usable("x" * 399, MIN)
    assert is_usable("x" * 400, MIN)
    assert not is_usable("  " + "x" * 399 + "  \n", MIN)
    assert not is_usable(None, MIN)


def test_parse_ocr_order():
    assert parse_ocr_order(None) == ("mistral-first", False)
    assert parse_ocr_order("") == ("mistral-first", False)
    assert parse_ocr_order("local-first") == ("local-first", False)
    assert parse_ocr_order("LOCAL-First") == ("local-first", False)
    assert parse_ocr_order("Mistral-First") == ("mistral-first", False)
    assert parse_ocr_order("sideways") == ("mistral-first", True)


@pytest.mark.parametrize("raw", ["abc", "0", "-3", "nan", "inf"])
def test_parse_timeout_invalid(raw):
    assert parse_local_ocr_timeout(raw) == (60.0, True)


def test_parse_timeout_valid_and_default():
    assert parse_local_ocr_timeout(None) == (60.0, False)
    assert parse_local_ocr_timeout("12.5") == (12.5, False)


def test_breaker_trips_once():
    breaker = PaidOcrBreaker()
    assert breaker.open is False
    assert breaker.trip() is True
    assert breaker.open is True
    assert breaker.trip() is False


def test_text_result_and_no_text():
    result = TextResult("t", 2, "ocria-nano", ("paid_ocr_rate_limited",))
    assert result.failures == ("paid_ocr_rate_limited",)
    exc = NoText("no_text", ["a", "b"])
    assert exc.kind == "no_text" and exc.failures == ("a", "b")


def test_stats_shape_and_invariant():
    stats = ExtractionStats(files=6)
    shape = stats.as_dict()
    assert set(shape) == {
        "files",
        "skipped",
        "reused",
        "extracted",
        "errors",
        "by_source",
        "outcomes",
        "ocr_failures",
    }
    assert set(shape["outcomes"]) == {
        "placeholder",
        "unsupported_type",
        "unreadable_pdf",
        "no_text",
        "chat_error",
    }
    assert all(v == 0 for v in shape["ocr_failures"].values())
    assert "paid_ocr_skipped_rate_limited" in shape["ocr_failures"]
    stats.skipped = 1
    stats.reused = 1
    stats.record_extracted("ocria-nano")
    stats.record_outcome("placeholder")
    stats.record_outcome("no_text")
    stats.record_outcome("chat_error")
    assert stats.invariant_holds()
    assert stats.errors == 2
    assert sum(stats.by_source.values()) == stats.extracted
    stats.record_failures(["paid_ocr_rate_limited", "paid_ocr_rate_limited"])
    assert stats.as_dict()["ocr_failures"]["paid_ocr_rate_limited"] == 2
    stats.files = 7
    assert not stats.invariant_holds()


def test_stats_unknown_source_counts_as_unknown():
    stats = ExtractionStats(files=1)
    stats.record_extracted(None)
    assert stats.by_source["unknown"] == 1


# ------------------------------------------------- part 2: resolve_scan_text
def paid(script):
    return FakeEngine("ocr", "paid_ocr", True, script)


def local(script):
    return FakeEngine("ocria-nano", "local_ocr", False, script)


GOOD = (long_text(500), 1)


def test_paid_rate_limited_then_local_ok():
    p, loc, b = paid([OcrRateLimited()]), local([GOOD]), PaidOcrBreaker()
    result = resolve_scan_text("a.pdf", [p, loc], b, MIN)
    assert result.source == "ocria-nano"
    assert result.failures == ("paid_ocr_rate_limited",)
    assert b.open


def test_paid_error_then_local_ok():
    p, loc = paid([OcrFailed("x")]), local([GOOD])
    b = PaidOcrBreaker()
    result = resolve_scan_text("a.pdf", [p, loc], b, MIN)
    assert result.failures == ("paid_ocr_error",)
    assert not b.open  # FR-002a: only 429 trips


def test_paid_empty_then_local_ok():
    p, loc = paid([("short", 1)]), local([GOOD])
    result = resolve_scan_text("a.pdf", [p, loc], PaidOcrBreaker(), MIN)
    assert result.source == "ocria-nano"
    assert result.failures == ("paid_ocr_empty",)


def test_paid_ok_local_not_called():
    p, loc = paid([GOOD]), local([GOOD])
    result = resolve_scan_text("a.pdf", [p, loc], PaidOcrBreaker(), MIN)
    assert result.source == "ocr" and result.failures == ()
    assert loc.calls == []


def test_local_first_order():
    p, loc = paid([GOOD]), local([GOOD])
    result = resolve_scan_text("a.pdf", [loc, p], PaidOcrBreaker(), MIN)
    assert result.source == "ocria-nano" and p.calls == []


@pytest.mark.parametrize(
    "exc,kind",
    [
        (OcrUnavailable(), "local_ocr_unavailable"),
        (OcrTimeout(), "local_ocr_timeout"),
        (OcrFailed(), "local_ocr_error"),
        (None, "local_ocr_empty"),
    ],
)
def test_local_first_falls_to_paid(exc, kind):
    loc = local([exc if exc else ("", 0)])
    p = paid([GOOD])
    result = resolve_scan_text("a.pdf", [loc, p], PaidOcrBreaker(), MIN)
    assert result.source == "ocr"
    assert result.failures == (kind,)


def test_breaker_skips_paid_after_first_429():
    p, loc, b = paid([OcrRateLimited()]), local([GOOD]), PaidOcrBreaker()
    first = resolve_scan_text("a.pdf", [p, loc], b, MIN)
    second = resolve_scan_text("b.pdf", [p, loc], b, MIN)
    assert len(p.calls) == 1
    assert first.failures == ("paid_ocr_rate_limited",)
    assert second.failures == ("paid_ocr_skipped_rate_limited",)
    assert second.source == "ocria-nano"


def test_all_engines_fail_raises_no_text():
    p, loc = paid([OcrFailed()]), local([OcrUnavailable()])
    with pytest.raises(NoText) as info:
        resolve_scan_text("a.pdf", [p, loc], PaidOcrBreaker(), MIN)
    assert info.value.kind == "no_text"
    assert info.value.failures == ("paid_ocr_error", "local_ocr_unavailable")


# ---------------------------------------------------- part 3: placeholder
def test_normalize_text():
    assert normalize_text("  ARQUIVO \nANEXADÓ \tNO\n\nPROJETO ") == (
        "arquivo anexado no projeto"
    )


@pytest.mark.parametrize(
    "text",
    [
        "ARQUIVO \nANEXADO \nNO PROJETO",
        "arquivo anexado no projeto",
        "Arquivo   Anexádo  no  Projeto",
    ],
)
def test_placeholder_true(text):
    assert is_placeholder(text, MIN)


def test_placeholder_false_cases():
    assert not is_placeholder("arquivo anexado no projeto " + "x" * 400, MIN)
    assert not is_placeholder("some other short text", MIN)
    assert not is_placeholder("", MIN)
    assert not is_placeholder(None, MIN)


# ------------------------------------------------------- part 4: signature
def test_kind_from_signature():
    assert kind_from_signature(b"%PDF-1.4 x") == "pdf"
    assert kind_from_signature(b"PK\x03\x04", {"word/document.xml"}) == "docx"
    assert kind_from_signature(b"PK\x03\x04", {"a.txt"}) == "unknown"
    assert kind_from_signature(b"PK\x03\x04", None) == "unknown"
    assert kind_from_signature(bytes.fromhex("D0CF11E0A1B11AE1")) == "ole2"
    assert kind_from_signature(b"") == "unknown"
    assert kind_from_signature(b"garbage!") == "unknown"
