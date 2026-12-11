"""DOI-scoped private attachments. Only extracted text leaves this store for Q&A."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import uuid


MAX_FILE_MIB = 64
MAX_FILE_BYTES = MAX_FILE_MIB * 1024 * 1024
FILE_SIZE_ERROR = f"첨부 파일은 파일당 1바이트 이상, {MAX_FILE_MIB} MiB 이하만 저장할 수 있습니다."
MAX_SUPPLEMENTS = 8
MAX_EVIDENCE_CHARS = 140_000
MAX_EXTRACT_CHARS = 2_000_000
PARSE_SECONDS = 60
META_FIELDS = "id, role, filename, size, pages, text_pages, characters, unit, uploaded_at"
ID_RE = re.compile(r"[a-f0-9]{32}\Z")
FOLIO_RE = re.compile(r"[-–—\s]*\(?(?:(?:page|p)\.?\s*)?S?\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?\)?[-–—\s]*", re.I)
PUBLISHING_RE = re.compile(r"\.publishing-([0-9a-f]{32})(\.pdf|\.docx)\Z")
PUBLISHING_TAG = b"paper-chat-original-v1\n"


class DocumentError(ValueError):
    """A fixed message suitable for the attachment UI."""


class DocumentConflict(DocumentError):
    """Another device has already added, replaced or removed the main paper."""


def _folder(root, doi):
    from app import DOI_RE, normalize_doi
    canonical = normalize_doi(doi) if isinstance(doi, str) else ""
    if len(canonical) > 512 or not DOI_RE.fullmatch(canonical):
        raise DocumentError("논문 DOI를 확인해 주세요.")
    folder = Path(root).resolve() / "private_papers" / hashlib.sha256(canonical.encode()).hexdigest()
    db = folder / "documents.sqlite3"
    if db.resolve() != db:
        raise DocumentError("첨부 보관 위치를 확인해 주세요.")
    return folder


def _suffix(role, filename):
    if role not in ("main", "supplement"):
        raise DocumentError("논문 본문 또는 보충자료를 선택하세요.")
    if (not isinstance(filename, str) or not filename.strip() or len(filename) > 160
            or any(c in '<>:"/\\|?*' or unicodedata.category(c).startswith("C") for c in filename)):
        raise DocumentError("경로나 특수 제어문자 없이 파일 이름을 지정해 주세요.")
    suffix = Path(filename).suffix.lower()
    if suffix != ".pdf" and not (role == "supplement" and suffix == ".docx"):
        raise DocumentError("본문은 PDF, 보충자료는 PDF 또는 DOCX로 첨부할 수 있습니다.")
    return suffix


@contextmanager
def _open_store(folder, *, write=False):
    with closing(sqlite3.connect(folder / "documents.sqlite3", timeout=15)) as db:
        db.row_factory = sqlite3.Row
        with db:
            if write:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, role TEXT NOT NULL, filename TEXT NOT NULL, size INTEGER NOT NULL,
                    pages INTEGER NOT NULL, text_pages INTEGER NOT NULL, characters INTEGER NOT NULL,
                    unit TEXT NOT NULL, uploaded_at TEXT NOT NULL, blocks TEXT NOT NULL)""")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS main_paper ON documents(role) WHERE role='main'")
                db.execute("CREATE TABLE IF NOT EXISTS retired (id TEXT PRIMARY KEY, suffix TEXT NOT NULL)")
                _recover_publications(folder, db)
            yield db


def _select(root, doi, extra=""):
    folder = _folder(root, doi)
    if not (folder / "documents.sqlite3").exists():
        return []
    with _open_store(folder) as db:
        # The first writer may have just created the database and still be
        # preparing its first transaction. A snapshot with no table is empty.
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone():
            return []
        return [dict(row) for row in db.execute(
            f"SELECT {META_FIELDS}{extra} FROM documents ORDER BY role, uploaded_at, id")]


def list_documents(root, doi):
    return _select(root, doi)


def _original(folder, doc_id, suffix):
    if not ID_RE.fullmatch(doc_id) or suffix not in (".pdf", ".docx"):
        raise DocumentError("보관된 첨부 기록을 확인해 주세요.")
    path = folder / (doc_id + suffix)
    if path.resolve() != path:
        raise DocumentError("첨부 파일 위치를 확인해 주세요.")
    return path


def _recover_publications(folder, db):
    # A crash after moving an original and before committing its record can
    # leave a private file behind. The writer lock separates live publications
    # from interruptions. A tagged journal identifies only app-owned objects.
    for marker in folder.glob(".publishing-*"):
        match = PUBLISHING_RE.fullmatch(marker.name)
        if not match or marker.is_symlink() or not marker.is_file():
            continue
        try:
            if marker.stat().st_size != len(PUBLISHING_TAG) or marker.read_bytes() != PUBLISHING_TAG:
                continue
            doc_id, suffix = match.groups()
            if not db.execute("SELECT 1 FROM documents WHERE id=?", (doc_id,)).fetchone():
                _original(folder, doc_id, suffix).unlink(missing_ok=True)
            marker.unlink()
        except OSError:
            continue  # Keep the journal for a later retry.


def _retire(db, row):
    db.execute("INSERT INTO retired VALUES (?, ?)", (row["id"], Path(row["filename"]).suffix.lower()))
    db.execute("DELETE FROM documents WHERE id=?", (row["id"],))


def _cleanup_retired(folder):
    # On Windows an open original may still be locked. Keep its retirement
    # entry and retry on the next change. Only delete files this store recorded.
    with _open_store(folder, write=True) as db:
        for doc_id, suffix in db.execute("SELECT id, suffix FROM retired").fetchall():
            try:
                _original(folder, doc_id, suffix).unlink(missing_ok=True)
            except OSError:
                continue
            db.execute("DELETE FROM retired WHERE id=?", (doc_id,))


def _parse_runtimes(suffix):
    # Keep the venv's executable path: resolving its symlink on Unix would
    # start the system interpreter and lose packages installed in the venv.
    current = Path(sys.executable)
    yield current
    bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe"
    if suffix == ".pdf" and os.name == "nt" and bundled.is_file() and bundled != current:
        yield bundled


PARSE_ERRORS = {
    10: "PDF 첨부를 읽으려면 pypdf가 설치된 Python 환경이나 pypdf를 포함한 Windows용 Codex 런타임이 필요합니다.",
    11: "암호화된 PDF입니다. 열람 권한이 있는 암호 없는 파일을 사용하세요.",
    12: "읽을 수 있는 텍스트가 없습니다. 이미지 전용 파일은 OCR 처리 후 첨부하세요.",
    13: "문서의 페이지 수 또는 추출 텍스트가 보관 한도를 초과합니다.",
    14: "문서 판독에 필요한 메모리 한도를 초과했습니다.",
    15: "이 PC에서 문서 판독기의 메모리 제한을 설정할 수 없습니다.",
}


def _extract(path):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG") if k in os.environ}
    for runtime in _parse_runtimes(path.suffix):
        command = [str(runtime), "-I", "-B", str(Path(__file__).resolve()), "--extract", str(path)]
        try:
            proc = subprocess.run(command, cwd=path.parent, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=PARSE_SECONDS,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise DocumentError("문서 판독 시간이 초과됐습니다. 파일을 나누어 첨부하세요.") from exc
        if proc.returncode == 10:  # Only a missing PDF reader warrants another interpreter.
            continue
        if proc.returncode:
            raise DocumentError(PARSE_ERRORS.get(proc.returncode, "파일을 읽지 못했습니다. PDF 또는 DOCX 원본을 확인하세요."))
        return json.loads(proc.stdout)
    raise DocumentError(PARSE_ERRORS[10])


def _limit_worker():
    # Apply inside the isolated child before opening the untrusted document.
    memory = 640 * 1024 * 1024
    if os.name != "nt":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_CPU, (PARSE_SECONDS, PARSE_SECONDS))
        return
    import ctypes as c
    from ctypes import wintypes as w
    class Basic(c.Structure):
        _fields_ = [("times", c.c_int64 * 2), ("flags", w.DWORD), ("min", c.c_size_t), ("max", c.c_size_t),
                    ("processes", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
    class Extended(c.Structure):
        _fields_ = [("basic", Basic), ("io", c.c_uint64 * 6), ("process_memory", c.c_size_t),
                    ("job_memory", c.c_size_t), ("peaks", c.c_size_t * 2)]
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    limits = Extended()
    limits.basic.flags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    limits.process_memory = memory
    job = kernel.CreateJobObjectW(None, None)
    if not (job and kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, w.HANDLE(-1))):
        raise OSError("job limit")
    # The worker retains its job handle until exit.


def _pdf_blocks(path):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise SystemExit(10)
    reader = PdfReader(path)
    if reader.is_encrypted:
        raise SystemExit(11)
    if len(reader.pages) > 900:
        raise SystemExit(13)
    for page in reader.pages:
        try:
            yield page.extract_text() or ""
        except MemoryError:
            raise
        except Exception:
            # A damaged content stream on one page must not shift page numbers.
            yield ""


def _docx_blocks(path):
    import xml.etree.ElementTree as ET
    from zipfile import ZipFile
    word = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with ZipFile(path) as archive:
        if len(archive.infolist()) > 5000:
            raise SystemExit(13)
        info = archive.getinfo("word/document.xml")
        if info.file_size > 10 * 1024 * 1024:
            raise SystemExit(13)
        xml = archive.read(info).decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
        raise ValueError("unsafe XML")
    body = ET.fromstring(xml).find(word + "body")
    if body is None:
        raise ValueError("missing document body")
    def words(node):
        return " ".join("".join(t.text or "" for t in p.iter(word + "t")) for p in node.iter(word + "p")).strip()
    for block in body:
        if block.tag == word + "p":
            if text := words(block):
                yield text
        elif block.tag == word + "tbl":
            for row in block.findall(word + "tr"):
                if cells := [words(cell) for cell in row.findall(word + "tc")]:
                    yield " | ".join(cells) if any(cells) else ""


def _extract_worker(path):
    try:
        _limit_worker()
    except (OSError, ValueError, ImportError):
        return 15
    try:
        iterator = _pdf_blocks(path) if path.suffix == ".pdf" else _docx_blocks(path)
        blocks, total = [], 0
        for raw in iterator:
            text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", raw.replace("\r\n", "\n")).strip()
            text = text.encode("utf-8", errors="replace").decode("utf-8")
            if path.suffix == ".pdf" and FOLIO_RE.fullmatch(text):
                text = ""
            total += len(text)
            if total > MAX_EXTRACT_CHARS or len(blocks) >= 8000:
                return 13
            blocks.append(text)
        if not any(any(c.isalnum() for c in block) for block in blocks):
            return 12
        sys.stdout.buffer.write(json.dumps(blocks, ensure_ascii=False).encode("utf-8"))
        return 0
    except MemoryError:
        return 14
    except Exception:
        return 1


def save_document(root, doi, role, filename, data, *, expected_main_id=""):
    suffix = _suffix(role, filename)
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_FILE_BYTES:
        raise DocumentError(FILE_SIZE_ERROR)
    if not data.startswith(b"%PDF-" if suffix == ".pdf" else b"PK\x03\x04"):
        raise DocumentError("확장자와 실제 문서 형식이 다릅니다.")
    folder = _folder(root, doi)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".upload-", dir=folder) as stage:
        upload = Path(stage) / ("source" + suffix)
        with upload.open("xb") as original:
            original.write(data)
            original.flush()
            os.fsync(original.fileno())
        blocks = _extract(upload)
        meta = dict(id=uuid.uuid4().hex, role=role, filename=filename, size=len(data), pages=len(blocks),
                    text_pages=sum(bool(block) for block in blocks), characters=sum(map(len, blocks)),
                    unit="page" if suffix == ".pdf" else "section", uploaded_at=datetime.now(timezone.utc).isoformat())
        target = _original(folder, meta["id"], suffix)
        with _open_store(folder, write=True) as db:
            if role == "main":
                old = db.execute("SELECT id, filename FROM documents WHERE role='main'").fetchone()
                if expected_main_id != (old["id"] if old else ""):
                    raise DocumentConflict("본문 첨부가 변경됐습니다. 최신 목록에서 교체할 파일을 다시 선택하세요.")
                if old:
                    _retire(db, old)
            elif db.execute("SELECT COUNT(*) FROM documents WHERE role='supplement'").fetchone()[0] >= MAX_SUPPLEMENTS:
                raise DocumentError("한 논문에 보충자료는 8개까지 보관할 수 있습니다.")
            db.execute("""INSERT INTO documents VALUES (
                :id, :role, :filename, :size, :pages, :text_pages, :characters, :unit, :uploaded_at, :blocks)""",
                       {**meta, "blocks": json.dumps(blocks, ensure_ascii=False)})
            with (folder / (".publishing-" + target.name)).open("xb") as marker:
                marker.write(PUBLISHING_TAG)
                marker.flush()
                os.fsync(marker.fileno())
            os.replace(upload, target)
    _cleanup_retired(folder)
    return meta


def remove_document(root, doi, document_id):
    folder = _folder(root, doi)
    if (not isinstance(document_id, str) or not ID_RE.fullmatch(document_id)
            or not (folder / "documents.sqlite3").is_file()):
        raise FileNotFoundError
    with _open_store(folder, write=True) as db:
        row = db.execute("SELECT id, filename FROM documents WHERE id=?", (document_id,)).fetchone()
        if row is None:
            raise FileNotFoundError
        _retire(db, row)
    _cleanup_retired(folder)


def _query_terms(question):
    tokens = re.findall(r"[a-z0-9가-힣][a-z0-9가-힣-]{1,63}", question.casefold())
    terms = set(list(dict.fromkeys(tokens))[:64])
    for trigger, keywords in (
            ("소성|온도|열처리", "calcin temperature thermal heated"),
            ("인산|인의|인 함량|인 잔류", "phosph eds edx xrf icp wt%"),
            ("방법|실험|합성|조건", "method experiment synthes condition"),
            ("장치|고정층|유량", "reactor packed flow"),
            ("반복|안정|재현|열화", "cycl stability deactiv reproducib"),
            ("포집|흡착|전환|수율", "capture adsorp conversion yield"),
            ("그림|도표|표 ", "fig table")):
        if re.search(trigger, question):
            terms.update(keywords.split())
    return terms


def _mark(unit, index):
    return f"[PDF p. {index}]" if unit == "page" else f"[DOCX 블록 {index}]"


def _select_text(blocks, unit, limit, question):
    terms = _query_terms(question)
    pages = {int(a or b) for a, b in re.findall(
        r"\b(?:p\.?|page)\s*(\d{1,3})\b|(\d{1,3})\s*(?:쪽|페이지)", question, re.I)}
    chunks = []
    step = max(1, min(1800, limit - 30))
    for i, body in enumerate(blocks, 1):
        for start in range(0, len(body), step):
            passage = body[start:start+step]
            folded = passage.casefold()
            score = sum(term in folded for term in terms)
            if i in pages and unit == "page":
                score += len(terms) + 1
            chunks.append((score, _mark(unit, i) + "\n" + passage))
    chosen = []
    for i in sorted(range(len(chunks)), key=lambda n: -chunks[n][0]):
        size = len(chunks[i][1]) + (2 if chosen else 0)
        if size <= limit:
            chosen.append(i)
            limit -= size
    return "\n\n".join(chunks[i][1] for i in sorted(chosen))


def document_evidence(root, doi, question, *, max_chars=MAX_EVIDENCE_CHARS):
    rows = _select(root, doi, extra=", blocks")
    if not rows:
        return []
    max_chars = min(max_chars, MAX_EVIDENCE_CHARS)
    records = []
    for row in rows:
        row["blocks"] = json.loads(row["blocks"])
        row["full"] = "\n\n".join(_mark(row["unit"], i) + "\n" + body
                                  for i, body in enumerate(row["blocks"], 1) if body)
    # Fill short attachments first so their unused shares return to the long
    # documents. Reserve three shares for the main paper when several are long.
    def weight(row):
        return 3 if row["role"] == "main" else 1
    shares = sum(map(weight, rows))
    for row in sorted(rows, key=lambda r: len(r["full"]) / weight(r)):
        share = min(len(row["full"]), max(0, max_chars) * weight(row) // shares)
        shares -= weight(row)
        row["limit"] = share
        max_chars -= share
    for row in rows:
        text = row["full"]
        clipped = len(text) > row["limit"]
        if clipped:
            if row["limit"] < 40:
                continue
            text = _select_text(row["blocks"], row["unit"], row["limit"], question)
        if not text:
            continue
        main = row["role"] == "main"
        label = "첨부 본문" if main else "첨부 보충자료"
        partial = row["text_pages"] < row["pages"]
        scope = "attached_supplement"
        if main:
            scope = "attached_excerpt" if clipped else ("attached_partial" if partial else "attached_full")
        if row["unit"] == "page":
            label += f' · 텍스트 추출 {row["text_pages"]}/{row["pages"]}쪽'
        else:
            label += f' · DOCX 문단·표 {row["text_pages"]}블록'
        label += " · 그림 내부 미판독"
        if clipped:
            label += " · 질문에 맞춘 일부 발췌"
        records.append(dict(origin="local", document_id=row["id"], role=row["role"], filename=row["filename"],
                            scope=scope, scope_label=label, text=text))
    return records


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--extract":
    raise SystemExit(_extract_worker(Path(sys.argv[2])))
