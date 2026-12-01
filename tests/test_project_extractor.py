"""Resilient extractor over a fake base class (spec 045). Offline."""

import pytest

from src.adapters.sources.sigpesq.project_extractor import (
    MistralOcrEngine,
    build_resilient_extractor,
    read_docx_text,
    sniff_document,
)
from src.core.logic.project_text_source import NoText, PaidOcrBreaker
from src.core.ports.ocr_engine import OcrFailed, OcrRateLimited
from tests.ocr_fakes import (
    FakeEngine,
    FakeSDKError,
    build_docx,
    long_text,
    write_image_only_pdf,
    write_text_pdf,
)


class FakeBase:
    """Mimics the library: extract_project -> text_for -> chat -> finalize."""

    def __init__(self, chat_model=None):
        self.chat_calls = []
        self.finalized = []

    def text_for(self, path):  # replaced by the subclass
        raise AssertionError("library text_for must not run")

    def extract_project(self, path):
        text, pages, source = self.text_for(path)
        self.chat_calls.append(len(text))
        return self.finalize("PJ 1", {"financiamento": {}}, "a", pages, source)

    def finalize(self, codigo, raw, arquivo, num_pages, source):
        self.finalized.append((raw, num_pages, source))
        return raw


GOOD = (long_text(500), 2)


def make(engines, breaker=None):
    extractor = build_resilient_extractor(FakeBase)()
    extractor.configure(engines, breaker or PaidOcrBreaker())
    return extractor


def paid(script):
    return FakeEngine("ocr", "paid_ocr", True, script)


def local(script):
    return FakeEngine("ocria-nano", "local_ocr", False, script)


# --------------------------------------------------------- part 1: Mistral
class FakeLibExtractor:
    def __init__(self, behaviour):
        self.behaviour = behaviour

    def ocr_pdf(self, path):
        if isinstance(self.behaviour, BaseException):
            raise self.behaviour
        return self.behaviour


def test_mistral_engine_attributes_and_passthrough():
    engine = MistralOcrEngine(FakeLibExtractor(("# md", 3)))
    assert (engine.source, engine.failure_prefix, engine.is_paid) == (
        "ocr",
        "paid_ocr",
        True,
    )
    assert engine.read("a.pdf") == ("# md", 3)


def test_mistral_429_is_rate_limited():
    engine = MistralOcrEngine(FakeLibExtractor(FakeSDKError(429)))
    with pytest.raises(OcrRateLimited):
        engine.read("a.pdf")


def test_mistral_other_error_never_leaks_body():
    engine = MistralOcrEngine(FakeLibExtractor(FakeSDKError(500, body="CPF 111")))
    with pytest.raises(OcrFailed) as info:
        engine.read("a.pdf")
    assert "FakeSDKError" in str(info.value) and "500" in str(info.value)
    assert "CPF" not in str(info.value)
    plain = MistralOcrEngine(FakeLibExtractor(RuntimeError("boom with text")))
    with pytest.raises(OcrFailed) as info:
        plain.read("a.pdf")
    assert str(info.value) == "RuntimeError"


# ---------------------------------------------------------- part 2: subclass
def test_subclasses_whatever_is_passed():
    cls = build_resilient_extractor(FakeBase)
    assert issubclass(cls, FakeBase)


def test_text_pdf_uses_embedded_text(tmp_path):
    pdf = write_text_pdf(tmp_path / "PJ_1.pdf", long_text(600))
    p, loc = paid([GOOD]), local([GOOD])
    extractor = make([p, loc])
    extractor.extract_project(pdf)
    assert extractor.last_text.source == "pdf-text"
    assert p.calls == [] and loc.calls == []
    assert extractor.finalized[0][2] == "pdf-text"


def test_scan_goes_through_engines(tmp_path):
    pdf = write_image_only_pdf(tmp_path / "PJ_2.pdf")
    p, loc = paid([OcrRateLimited()]), local([GOOD])
    breaker = PaidOcrBreaker()
    extractor = make([p, loc], breaker)
    extractor.extract_project(pdf)
    assert extractor.last_text.source == "ocria-nano"
    assert extractor.last_text.failures == ("paid_ocr_rate_limited",)
    assert extractor.finalized[0][2] == "ocria-nano"
    assert extractor.chat_calls == [500]
    assert breaker.open


def test_finalize_defaults_moeda(tmp_path):
    extractor = make([])
    raw = {"financiamento": {"moeda": None}}
    extractor.finalize("PJ 1", raw, "a", 1, "pdf-text")
    assert raw["financiamento"]["moeda"] == "BRL"
    raw = {"financiamento": {"moeda": "USD"}}
    extractor.finalize("PJ 1", raw, "a", 1, "pdf-text")
    assert raw["financiamento"]["moeda"] == "USD"


# ------------------------------------------------------- part 3: placeholder
def test_placeholder_never_reaches_engines(tmp_path):
    pdf = write_text_pdf(tmp_path / "PJ_3.pdf", "ARQUIVO ANEXADO NO PROJETO")
    p, loc = paid([GOOD]), local([GOOD])
    extractor = make([p, loc])
    with pytest.raises(NoText) as info:
        extractor.extract_project(pdf)
    assert info.value.kind == "placeholder"
    assert p.calls == [] and loc.calls == [] and extractor.chat_calls == []


def test_short_non_placeholder_goes_to_ocr(tmp_path):
    pdf = write_text_pdf(tmp_path / "PJ_4.pdf", "short note")
    loc = local([GOOD])
    extractor = make([loc])
    extractor.extract_project(pdf)
    assert len(loc.calls) == 1


def test_corrupt_pdf_is_unreadable(tmp_path):
    bad = tmp_path / "PJ_5.pdf"
    bad.write_bytes(b"%PDF-1.4 this is not a pdf at all")
    p = paid([GOOD])
    with pytest.raises(NoText) as info:
        make([p]).extract_project(str(bad))
    assert info.value.kind == "unreadable_pdf"
    assert p.calls == []


def test_encrypted_pdf_is_unreadable(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("secret")
    path = tmp_path / "PJ_6.pdf"
    with open(path, "wb") as handle:
        writer.write(handle)
    p = paid([GOOD])
    with pytest.raises(NoText) as info:
        make([p]).extract_project(str(path))
    assert info.value.kind == "unreadable_pdf"
    assert p.calls == []


# ----------------------------------------------------------- part 4: docx
def test_sniff_document(tmp_path):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    docx = build_docx(tmp_path / "b.pdf", ["x"])  # docx named .pdf
    ole = tmp_path / "c.doc"
    ole.write_bytes(bytes.fromhex("D0CF11E0A1B11AE1") + b"rest")
    bad_zip = tmp_path / "d.bin"
    bad_zip.write_bytes(b"PK\x03\x04 not really a zip")
    other = tmp_path / "e.bin"
    other.write_bytes(b"hello")
    assert sniff_document(str(pdf)) == "pdf"
    assert sniff_document(docx) == "docx"
    assert sniff_document(str(ole)) == "ole2"
    assert sniff_document(str(bad_zip)) == "unknown"
    assert sniff_document(str(other)) == "unknown"
    assert sniff_document(str(tmp_path / "missing")) == "unknown"


def test_read_docx_text(tmp_path):
    import zipfile

    path = tmp_path / "t.docx"
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml = (
        f'<w:document xmlns:w="{ns}"><w:body>'
        "<w:p><w:r><w:t>Hel</w:t></w:r><w:r><w:t>lo</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t><w:br/><w:t>C</w:t></w:r></w:p>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    assert read_docx_text(str(path)) == "Hello\nA\tB\nC"


def test_docx_text_for(tmp_path):
    path = build_docx(tmp_path / "PJ_7.pdf", [long_text(300), long_text(300)])
    p, loc = paid([GOOD]), local([GOOD])
    extractor = make([p, loc])
    extractor.extract_project(path)
    assert extractor.last_text.source == "docx"
    assert p.calls == [] and loc.calls == []


def test_short_docx_is_no_text(tmp_path):
    path = build_docx(tmp_path / "PJ_8.docx", ["tiny"])
    with pytest.raises(NoText) as info:
        make([paid([GOOD])]).extract_project(path)
    assert info.value.kind == "no_text"


# ------------------------------------------------- chat step retry on 429
class ChatBase:
    """Mimics the library chat step: extract_project -> extract_fields."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def extract_fields(self, codigo, text):
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make_chat(script, waits=(1.0, 2.0, 4.0)):
    extractor = build_resilient_extractor(ChatBase)(script)
    extractor.chat_retry_waits = waits
    extractor.slept = []
    extractor._sleep = extractor.slept.append
    return extractor


def test_chat_429_is_retried_with_backoff():
    extractor = make_chat([FakeSDKError(429), FakeSDKError(429), {"ok": 1}])
    assert extractor.extract_fields("PJ 1", "texto") == {"ok": 1}
    assert extractor.calls == 3
    assert extractor.slept == [1.0, 2.0]


def test_chat_429_gives_up_after_last_wait():
    extractor = make_chat([FakeSDKError(429)] * 4)
    with pytest.raises(FakeSDKError):
        extractor.extract_fields("PJ 1", "texto")
    assert extractor.calls == 4
    assert extractor.slept == [1.0, 2.0, 4.0]


def test_chat_other_errors_are_not_retried():
    extractor = make_chat([FakeSDKError(500), {"ok": 1}])
    with pytest.raises(FakeSDKError):
        extractor.extract_fields("PJ 1", "texto")
    assert extractor.calls == 1
    assert extractor.slept == []


def test_chat_retry_defaults():
    from src.adapters.sources.sigpesq.project_extractor import CHAT_RETRY_WAITS

    extractor = build_resilient_extractor(ChatBase)([])
    assert extractor.chat_retry_waits == CHAT_RETRY_WAITS
    assert all(w > 0 for w in CHAT_RETRY_WAITS)
