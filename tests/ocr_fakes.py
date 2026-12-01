"""Test doubles for the OCR fallback (spec 045). Offline, no model, no network."""

import io
from typing import Optional

from pypdf import PdfWriter


class FakeSDKError(Exception):
    """Stands for ``mistralai.models.SDKError``: carries an HTTP status code."""

    def __init__(self, status_code: int = 429, body: str = "SECRET BODY"):
        super().__init__(f"API error occurred: Status {status_code}")
        self.status_code = status_code
        self.body = body


class FakeEngine:
    """OCR engine whose ``read`` returns/raises the next scripted item."""

    def __init__(self, source, failure_prefix, is_paid, script):
        self.source = source
        self.failure_prefix = failure_prefix
        self.is_paid = is_paid
        self.script = list(script)
        self.calls = []
        self.closed = 0

    def read(self, path):
        self.calls.append(path)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed += 1


def write_image_only_pdf(path, pages: int = 1) -> str:
    """A valid PDF with blank pages and no embedded text (a "scan")."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    with open(path, "wb") as handle:
        writer.write(handle)
    return str(path)


def write_text_pdf(path, text: str) -> str:
    """A valid one-page PDF whose embedded text is ``text`` (ASCII, one line)."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 8 Tf 5 100 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 2000 200] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objs, 1):
        offsets.append(buf.tell())
        buf.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = buf.tell()
    buf.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        buf.write(b"%010d 00000 n \n" % off)
    buf.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objs) + 1, xref)
    )
    with open(path, "wb") as handle:
        handle.write(buf.getvalue())
    return str(path)


def long_text(chars: int = 500, word: str = "pesquisa ") -> str:
    return (word * (chars // len(word) + 1))[:chars]


def build_docx(path, paragraphs, extra_members: Optional[dict] = None) -> str:
    """A minimal .docx (zip with word/document.xml) built with the stdlib."""
    import zipfile

    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{p}</w:t></w:r></w:p>' for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", xml)
        for name, data in (extra_members or {}).items():
            zf.writestr(name, data)
    return str(path)
