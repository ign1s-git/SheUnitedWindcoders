"""Извлечение текста из PDF и DOCX."""
import docx
from pypdf import PdfReader

SUPPORTED = (".pdf", ".docx")


def is_supported(file_name: str) -> bool:
    return file_name.lower().endswith(SUPPORTED)


def extract_text(path: str) -> str:
    if path.lower().endswith(".pdf"):
        return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages).strip()

    document = docx.Document(path)
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:  # текст из таблиц тоже важен
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(parts).strip()
