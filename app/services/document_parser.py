"""Document parsing service supporting PDF invoices and plain-text/structured uploads."""

import io
import logging
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from app.core.exceptions import DocumentParsingError

logger = logging.getLogger(__name__)

ALLOWED_PDF_EXTENSIONS = {".pdf"}
ALLOWED_TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".eml", ".log"}
ALLOWED_EXTENSIONS = ALLOWED_PDF_EXTENSIONS | ALLOWED_TEXT_EXTENSIONS


@dataclass(frozen=True)
class ParsedDocument:
    """Normalized text and metadata extracted from an uploaded document."""

    filename: str
    content_type: str  # "pdf" | "text"
    text: str
    page_count: int
    size_bytes: int


def parse_uploaded_document(
    *,
    filename: str,
    file_bytes: bytes,
    max_size_bytes: int,
    declared_content_type: str | None = None,
) -> ParsedDocument:
    """Validate and extract readable UTF-8 text from an uploaded PDF or text document."""
    safe_name = Path(filename or "uploaded_document.txt").name
    ext = Path(safe_name).suffix.lower()

    if not file_bytes:
        raise DocumentParsingError(f"Uploaded file '{safe_name}' is empty (0 bytes).")

    if len(file_bytes) > max_size_bytes:
        max_mb = round(max_size_bytes / (1024 * 1024), 2)
        raise DocumentParsingError(
            f"Uploaded file '{safe_name}' exceeds maximum allowed size of {max_mb} MB."
        )

    is_pdf = (
        ext in ALLOWED_PDF_EXTENSIONS
        or (declared_content_type and "pdf" in declared_content_type.lower())
        or file_bytes.startswith(b"%PDF-")
    )

    if is_pdf:
        return _parse_pdf(safe_name, file_bytes)

    is_text = ext in ALLOWED_TEXT_EXTENSIONS or (
        declared_content_type and declared_content_type.lower().startswith("text/")
    )
    if not is_text:
        raise DocumentParsingError(
            f"Unsupported file format '{ext or declared_content_type}'. "
            f"Supported extensions: {', '.join(sorted(ALLOWED_EXTENSIONS))}."
        )

    return _parse_text(safe_name, file_bytes)


def _parse_pdf(filename: str, file_bytes: bytes) -> ParsedDocument:
    """Extract text page-by-page from a PDF binary buffer using pypdf."""
    try:
        reader = PdfReader(io.BytesIO(file_bytes))
        pages_text: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            extracted = (page.extract_text() or "").strip()
            if extracted:
                pages_text.append(f"--- Page {idx} ---\n{extracted}")
        full_text = "\n\n".join(pages_text).strip()
    except Exception as exc:
        raise DocumentParsingError(f"Failed to parse PDF '{filename}': {exc}") from exc

    if not full_text:
        raise DocumentParsingError(
            f"PDF '{filename}' contains no extractable text (it may be a scanned image requiring OCR)."
        )

    logger.info(
        "Parsed PDF '%s' (%d pages, %d chars)",
        filename,
        len(reader.pages),
        len(full_text),
    )
    return ParsedDocument(
        filename=filename,
        content_type="pdf",
        text=full_text,
        page_count=len(reader.pages),
        size_bytes=len(file_bytes),
    )


def _parse_text(filename: str, file_bytes: bytes) -> ParsedDocument:
    """Decode plain text documents with UTF-8 primary and Latin-1 fallback decoding."""
    try:
        text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = file_bytes.decode("latin-1")
        except Exception as exc:
            raise DocumentParsingError(f"Could not decode text file '{filename}': {exc}") from exc

    cleaned = text.strip()
    if not cleaned:
        raise DocumentParsingError(f"Text file '{filename}' contains only whitespace.")

    return ParsedDocument(
        filename=filename,
        content_type="text",
        text=cleaned,
        page_count=1,
        size_bytes=len(file_bytes),
    )
