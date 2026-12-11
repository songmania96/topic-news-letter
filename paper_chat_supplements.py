"""Read a reviewed, DOI-matched public DOCX supplement.

public_supplements.json maps a lowercase DOI to title, url and sha256.
The title must be a paragraph near the beginning of word/document.xml.
Optional figure_notes are a reviewer's transcription for that exact file hash.
An optional scope_label describes which parts the reviewer checked.
The supported URL form is the Elsevier supplementary DOCX endpoint below.
"""

from functools import lru_cache
import hashlib
from http.client import HTTPException
from io import BytesIO
import json
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile


REGISTRY = Path(__file__).with_name("public_supplements.json")
SUPPLEMENT_URL = re.compile(r"https://ars\.els-cdn\.com/content/image/1-s2\.0-[A-Za-z0-9]+-mmc[1-9][0-9]*\.docx")
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _record(doi):
    # Read bounded local data, never paths/URLs supplied in an HTTP request.
    with REGISTRY.open("rb") as registry:
        raw = registry.read(1_000_001)
    if len(raw) > 1_000_000:
        return None
    records = json.loads(raw)
    row = records.get(doi) if isinstance(records, dict) else None
    if not isinstance(row, dict):
        return None
    title, url, digest = (row.get(key) for key in ("title", "url", "sha256"))
    notes = row.get("figure_notes", "")
    label = row.get("scope_label", "공개 보충자료 · 표·캡션과 검토자의 그림 판독 기록" if notes else "공개 보충자료 · 표·캡션")
    if (not isinstance(url, str) or len(url) > 600 or not SUPPLEMENT_URL.fullmatch(url)
            or not isinstance(title, str) or not 0 < len(title.strip()) <= 1000
            or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
            or not isinstance(notes, str) or len(notes) > 32_000
            or not isinstance(label, str) or not 0 < len(label.strip()) <= 200):
        return None
    return url, title.strip(), digest, notes.strip(), label.strip()


def _words(node):
    return " ".join("".join(run.text or "" for run in node.iter(WORD + "t")).split())


def _supplement_text(data, title, digest, notes):
    # Check before parsing any remote ZIP. Never extract or follow relationships.
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Unreviewed supplement version")
    with ZipFile(BytesIO(data)) as archive:
        document = archive.getinfo("word/document.xml")
        if document.file_size > 1_000_000:
            raise ValueError("Document XML too large")
        xml = archive.read(document).decode("utf-8-sig")
    if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
        raise ValueError("Unsupported XML declaration")
    body = ET.fromstring(xml).find(WORD + "body")
    if body is None or not any(_words(p).casefold() == title.casefold()
                               for p in body.findall(WORD + "p")[:8]):
        raise ValueError("Unmatched supplement title")
    lines = [notes] if notes else []
    for block in body:
        if block.tag == WORD + "p":
            caption = _words(block)
            if caption.startswith(("Fig. S", "Table S")):
                lines.append(caption)
        elif block.tag == WORD + "tbl":
            for row in block.findall(WORD + "tr"):
                lines.append(" | ".join(_words(cell) for cell in row.findall(WORD + "tc")))
    return "\n".join(lines)


@lru_cache(maxsize=8)
def _verified_text(url, title, digest, notes, time_bucket):
    # Reuse the evidence transport, which rejects redirects and limits bytes.
    from paper_chat_sources import fetch

    return _supplement_text(fetch(url, 8_000_000, timeout=12), title, digest, notes)


def get_supplement_evidence(doi):
    """Unsupported DOIs and unavailable/unverified attachments have no evidence."""
    if not isinstance(doi, str) or not re.fullmatch(r'10\.\d{4,9}/[^\s"<>]{1,240}', doi.strip()):
        return {}
    try:
        record = _record(doi.strip().lower())
        if not record:
            return {}
        url, title, digest, notes, label = record
        text = _verified_text(url, title, digest, notes, int(time.monotonic() // 1800))
    except (OSError, HTTPException, ValueError, KeyError, BadZipFile, ET.ParseError, RuntimeError):
        return {}
    return {"scope": "supplement", "scope_label": label, "url": url, "text": text} if text else {}
