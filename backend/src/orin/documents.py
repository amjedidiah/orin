"""Plain text from the files and pages Orin reads: PDF, Word (.docx), text and HTML.

PDF goes through pypdf (BSD) and Word through python-docx (MIT). Every file is capped in size,
pages and characters, and a file Orin won't read says why, so a person can act on it.
"""

import re
import zipfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import PurePath

import docx
from docx.opc.exceptions import PackageNotFoundError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 30
MAX_CHARS = 60_000

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT_TYPES = ("text/plain", "text/markdown")
TEXT_EXTENSIONS = (".txt", ".md", ".markdown")
# What a person picks a file from: shown in refusals and offered by the web app.
READABLE = "PDF, Word (.docx) or text"


class DocumentError(ValueError):
    """A file Orin won't read: the message says why."""


# Mail clients and browsers send these when they don't know a file's type.
_UNTYPED = ("", "application/octet-stream")


def kind_of(name: str, mime_type: str) -> str | None:
    """`pdf`, `docx` or `text` by the file's type, else by its name; None for anything else."""
    mime = mime_type.split(";")[0].strip().lower()
    suffix = PurePath(name).suffix.lower()
    untyped = mime in _UNTYPED
    if mime == PDF or (untyped and suffix == ".pdf"):
        return "pdf"
    if mime == DOCX or (untyped and suffix == ".docx"):
        return "docx"
    if mime in TEXT_TYPES or (untyped and suffix in TEXT_EXTENSIONS):
        return "text"
    return None


def clip(text: str, limit: int = MAX_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tidy(text: str) -> str:
    """Trailing spaces gone and runs of blank lines folded to one."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# What a damaged file can raise from inside the readers.
_BROKEN = (PyPdfError, PackageNotFoundError, zipfile.BadZipFile, KeyError, TypeError, OSError)
_DAMAGED = "this {} couldn't be read; it may be damaged"


def _pdf_text(data: bytes) -> str:
    try:
        reader = PdfReader(BytesIO(data))
        encrypted = reader.is_encrypted
        pages = None if encrypted else len(reader.pages)
    except (*_BROKEN, ValueError) as error:
        raise DocumentError(_DAMAGED.format("PDF")) from error
    if encrypted:
        raise DocumentError("this PDF is password-protected, so Orin can't read it")
    if pages is not None and pages > MAX_PAGES:
        raise DocumentError(f"this PDF has more than {MAX_PAGES} pages")
    try:
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    except (*_BROKEN, ValueError) as error:
        raise DocumentError(_DAMAGED.format("PDF")) from error


def _docx_text(data: bytes) -> str:
    try:
        document = docx.Document(BytesIO(data))
    except (*_BROKEN, ValueError) as error:
        raise DocumentError(_DAMAGED.format("Word file")) from error
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def text_of(name: str, mime_type: str, data: bytes) -> str:
    """The file's text, tidied and capped at MAX_CHARS; DocumentError says why one is refused."""
    if len(data) > MAX_BYTES:
        raise DocumentError(f"files can be {MAX_BYTES // (1024 * 1024)} MB at most")
    kind = kind_of(name, mime_type)
    if kind == "pdf":
        text = _pdf_text(data)
    elif kind == "docx":
        text = _docx_text(data)
    elif kind == "text":
        text = data.decode("utf-8", errors="replace")
    else:
        raise DocumentError(f"Orin reads {READABLE} files, not this one")
    text = _tidy(text)
    if not text:
        raise DocumentError("this file has no text Orin can read (it may be a scanned image)")
    return clip(text)


# Tags that end a line, so paragraphs and list items don't run together.
_BLOCK = frozenset(
    {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table"}
)
_SKIP = frozenset({"script", "style", "head", "title"})


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self.skipping += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self.skipping = max(0, self.skipping - 1)
        elif tag in _BLOCK and tag != "li":  # the next item, or the list's end, breaks the line
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.parts.append(data)


def html_text(html: str) -> str:
    """The words of an HTML page or mail body, one block per line, with no markup."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    text = re.sub(r"[ \t\xa0]+", " ", "".join(parser.parts))
    return _tidy("\n".join(line.strip() for line in text.split("\n")))
