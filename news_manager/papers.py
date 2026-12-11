"""Host-owned paper collection for news verification: full text, every figure, and supplements.

The AI model never drives a browser or the network here. For each selected DOI:
- Elsevier papers come from the official Elsevier API with the user's own key
  (manager_data/secrets/elsevier-api-key.txt); the key is sent only as a request header and is
  never written to manifests or logs. Access follows the user's institutional entitlement.
- Other publishers are read in the user's ego lite browser by the fixed script
  news_manager/ego_collector.mjs. Check pages and CAPTCHAs are never touched; such papers are
  recorded as "blocked".
Supplementary PDFs are rendered page by page to PNG in the browser; DOCX supplements yield text and
their embedded figures (TIFF/EMF/WMF/BMP converted to PNG with Windows' System.Drawing).
"""
from __future__ import annotations

import sys

if __name__ == "__main__" and not __package__:
    # Run as a file, news_manager/ (which has its own http.py) would shadow the standard library.
    raise SystemExit("엔진 폴더에서 python -m news_manager.papers 로 실행하세요.")

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from xml.etree import ElementTree

KEY_FILE = Path("manager_data") / "secrets" / "elsevier-api-key.txt"
COLLECTOR = Path(__file__).with_name("ego_collector.mjs")
EGO_DEFAULT = Path.home() / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe"
ELSEVIER_ARTICLE = "https://api.elsevier.com/content/article/doi/"
USER_AGENT = "co2-research-news/1.0 (local news reader)"
FULL_TEXT_WORDS = 1200
LIMITS = {"figures": 20, "tables": 15, "si_files": 6, "si_bytes": 80 * 1024 * 1024, "pdf_pages": 100, "article_pages": 60,
          "docx_images": 120, "paper_seconds": 600, "interstitial_ms": 30000, "image_side": 2000,
          "full_text_words": FULL_TEXT_WORDS}
BROWSER_TIMEOUT = 45 * 60
SI_TEXT_LIMIT = 400_000  # characters kept from one spreadsheet, data file or ZIP archive
TEXT_SUFFIXES = {".txt", ".csv", ".tsv", ".dat", ".cif", ".xyz", ".json", ".md", ".mol", ".mol2", ".pdb", ".sdf", ".inp",
                 ".out", ".log"}
TABLE_MENTION = re.compile(r"(?<!supplementary )(?<!supporting )\b(extended data )?tables?\s+(\d{1,2})\b", re.I)
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+\Z")
IMAGE_EXT = {"jpeg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp"}
CONVERTIBLE = {".tif", ".tiff", ".emf", ".wmf", ".bmp"}
CAPTION_RE = re.compile(r"\s*(?:supplementary\s+)?(?:fig(?:ure)?\.?|table|scheme|chart)\s*S?\d+", re.I)
CE = "{http://www.elsevier.com/xml/common/dtd}"
JA = "{http://www.elsevier.com/xml/ja/dtd}"
SV = "{http://www.elsevier.com/xml/svapi/article/dtd}"
DC = "{http://purl.org/dc/elements/1.1/}"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
V = "{urn:schemas-microsoft-com:vml}"


class ElsevierError(RuntimeError):
    def __init__(self, status, code):
        super().__init__(f"Elsevier API HTTP {status}: {code}")
        self.status, self.code = status, code


class CollectionStopped(RuntimeError):
    """The news job was cancelled or timed out while papers were being collected."""


def _check_stop(stop_event):
    if stop_event is not None and stop_event.is_set():
        raise CollectionStopped("논문 수집을 중단했습니다.")


def _stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _slug(doi):
    return re.sub(r"[^a-z0-9]+", "-", doi.lower()).strip("-")[:60]


def elsevier_key(manager_root):
    """The user's own Elsevier API key, or None. The value is never logged."""
    path = Path(manager_root) / KEY_FILE
    try:
        raw = path.read_bytes()[:4096]
        value = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    value = value.strip()
    return value if re.fullmatch(r"[A-Za-z0-9]{16,64}", value) else None


def ego_executable():
    found = shutil.which("ego-browser")
    if found:
        return Path(found)
    return EGO_DEFAULT if EGO_DEFAULT.is_file() else None


def _ego_app(executable):
    """The ego lite browser app (ego.exe) that the ego-browser command connects to."""
    candidates = []
    try:
        candidates.append(Path(executable).resolve().parent.parent / "ego.exe")
    except OSError:
        pass
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        candidates.append(Path(program_files) / "Citro Labs" / "ego lite" / "Application" / "ego.exe")
    return next((path for path in candidates if path.is_file()), None)


def _ego_probe(executable, timeout=60):
    try:
        result = subprocess.run([str(executable), "nodejs", "-e", "await listTaskSpaces(); console.log('EGO_READY')"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and "EGO_READY" in result.stdout


def browser_ready(executable, progress=None, stop_event=None, launch_wait=90):
    """True when ego-browser can reach the ego lite app; starts the app once if it is not running.

    At a scheduled time nobody may have opened ego lite. Opening the app the user installed for this
    purpose is the only action taken; nothing in an existing browser window is touched."""
    if _ego_probe(executable):
        return True
    app = _ego_app(executable)
    if app is None or os.name != "nt":
        return False
    if progress:
        progress("ego lite 브라우저를 켜고 연결을 기다리고 있습니다.")
    try:
        subprocess.Popen([str(app)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                         | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0), close_fds=True)
    except OSError:
        return False
    deadline = time.monotonic() + launch_wait
    while time.monotonic() < deadline:
        _check_stop(stop_event)
        time.sleep(5)
        if _ego_probe(executable, timeout=30):
            return True
    return False


def sniff(data: bytes) -> str:
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"PK"):
        return "zip"
    if data.startswith(b"\xff\xd8"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"GIF8"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole"
    if re.match(rb"\s*<(!doctype|html|\?xml|head|body)", data[:64], re.I):
        return "html"
    return "unknown"


def image_size(path):
    """(width, height) for PNG/JPEG/GIF/WebP without third-party libraries; (0, 0) if unknown."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(512 * 1024)
    except OSError:
        return 0, 0
    kind = sniff(data)
    try:
        if kind == "png":
            return struct.unpack(">II", data[16:24])
        if kind == "gif":
            return struct.unpack("<HH", data[6:10])
        if kind == "webp":
            chunk = data[12:16]
            if chunk == b"VP8X":
                return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if chunk == b"VP8 ":
                width, height = struct.unpack("<HH", data[26:30])
                return width & 0x3FFF, height & 0x3FFF
        if kind == "jpeg":
            index = 2
            while index + 9 < len(data):
                if data[index] != 0xFF:
                    index += 1
                    continue
                marker = data[index + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    height, width = struct.unpack(">HH", data[index + 5:index + 9])
                    return width, height
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    index += 2
                    continue
                index += 2 + struct.unpack(">H", data[index + 2:index + 4])[0]
    except (struct.error, IndexError):
        pass
    return 0, 0


def _zip_kind(path):
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return "zip"
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return "zip"


def _safe_xml(data: bytes):
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", data[:4096], re.I):
        raise ValueError("unsafe XML")
    return ElementTree.fromstring(data)


def _text(node):
    return re.sub(r"\s+", " ", "".join(node.itertext())).strip() if node is not None else ""


# --------------------------------------------------------------------------- Elsevier (official API)

ELSEVIER_API = "https://api.elsevier.com/"


class _KeyStaysOnApiHost(urllib.request.HTTPRedirectHandler):
    """urllib repeats every request header after a redirect. Redirects are followed over https only, and the
    API key is dropped when the next address is not the official API host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not newurl.startswith(ELSEVIER_API):
            for name in [name for name in new.headers if name.lower() == "x-els-apikey"]:
                del new.headers[name]
        return new


def _elsevier_get(url, key, accept, max_bytes, urlopen=None, timeout=90):
    if not url.startswith(ELSEVIER_API):
        raise ElsevierError(400, "OFF_HOST")  # the key goes to the official API host only
    request = urllib.request.Request(url, headers={"X-ELS-APIKey": key, "Accept": accept, "User-Agent": USER_AGENT})
    opener = urlopen or urllib.request.build_opener(_KeyStaysOnApiHost()).open
    for attempt in range(3):
        try:
            with opener(request, timeout=timeout) as response:
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ElsevierError(413, "TOO_LARGE")
                return data, response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            if error.code == 429 and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            detail = error.read(4000).decode("utf-8", "replace") if error.fp else ""
            match = re.search(r"(?:<statusCode>|<error-code>|\"statusCode\"\s*:\s*\"|\"error-code\"\s*:\s*\")\s*([A-Z_]+)", detail)
            raise ElsevierError(error.code, match.group(1) if match else "HTTP_ERROR") from None
    raise ElsevierError(429, "RATE_LIMIT")


def _walk_body(node, lines):
    label = _text(node.find(CE + "label"))
    for child in node:
        if child.tag == CE + "section-title":
            lines.append("\n## " + f"{label} {_text(child)}".strip())
        elif child.tag in (CE + "para", CE + "simple-para"):
            lines.append(_text(child))
        elif child.tag in (CE + "figure", CE + "table", CE + "float-anchor"):
            continue
        else:
            _walk_body(child, lines)


def _table_text(table):
    rows = []
    for row in table.iter():
        if row.tag.split("}")[-1] == "row":
            cells = [_text(cell) for cell in row if cell.tag.split("}")[-1] == "entry"]
            if any(cells):
                rows.append(" | ".join(cells))
    label = _text(table.find(CE + "label"))
    caption = _text(table.find(CE + "caption"))
    return "\n".join([f"{label} {caption}".strip(), *rows]).strip()


def elsevier_document(root):
    """Title, readable text, figure list and supplementary components from a FULL-view XML response."""
    title = _text(root.find(f"{SV}coredata/{DC}title"))
    abstracts = [_text(item) for item in root.iter(CE + "abstract") if item.get("class") in (None, "author")]
    body = root.find(f".//{JA}body")
    if body is None:
        body = root.find(f".//{CE}sections")
    lines = []
    if body is not None:
        _walk_body(body, lines)
    else:
        lines = [_text(item) for item in root.iter(CE + "para")]
    graphical_ids, graphical_nodes = set(), set()
    for abstract in root.iter(CE + "abstract"):
        if abstract.get("class") == "graphical":
            for node in abstract.iter():
                if node.tag == CE + "float-anchor" and node.get("refid"):
                    graphical_ids.add(node.get("refid"))
                elif node.tag == CE + "figure":
                    graphical_nodes.add(id(node))
    figures = []
    for figure in root.iter(CE + "figure"):
        link = figure.find(CE + "link")
        graphical = id(figure) in graphical_nodes or figure.get("id") in graphical_ids
        figures.append({"label": _text(figure.find(CE + "label")) or ("Graphical abstract" if graphical else None),
                        "caption": _text(figure.find(CE + "caption")), "graphical": graphical,
                        "locator": link.get("locator") if link is not None else None})
    figures.sort(key=lambda figure: figure["graphical"])  # main-text figures first, numbering unchanged
    tables, table_items = [], []
    for table in root.iter(CE + "table"):
        rows = sum(1 for row in table.iter() if row.tag.split("}")[-1] == "row")
        link = table.find(f".//{CE}link")
        tables.append(_table_text(table) + ("" if rows else "\n[the table is a picture: see the attached table image]"))
        table_items.append({"label": _text(table.find(CE + "label")), "caption": _text(table.find(CE + "caption"))[:2500],
                            "rows": rows, "locator": link.get("locator") if link is not None and not rows else None})
    components = {}
    for component in root.iter(CE + "e-component"):
        link = component.find(CE + "link")
        if link is not None and link.get("locator"):
            components[link.get("locator")] = (_text(component.find(CE + "label")) + " " + _text(component.find(CE + "caption"))).strip()
    sections = ["ABSTRACT\n" + "\n".join(abstracts)] if abstracts else []
    sections.append("MAIN TEXT\n" + "\n".join(line for line in lines if line.strip()))
    if tables:
        sections.append("TABLES\n" + "\n\n".join(tables))
    if figures:
        sections.append("FIGURE CAPTIONS\n" + "\n".join(f"{f['label'] or ''} {f['caption']}".strip() for f in figures))
    body_words = sum(len(line.split()) for line in lines)
    return {"title": title, "text": "\n\n".join(sections), "body_words": body_words, "figures": figures, "tables": table_items,
            "components": components}


def elsevier_objects(root):
    objects = []
    for item in root.findall(f"{SV}objects/{SV}object"):
        objects.append({"ref": item.get("ref") or "", "type": item.get("type") or "", "mimetype": item.get("mimetype") or "",
                        "size": int(item.get("size") or 0), "url": (item.text or "").strip()})
    return objects


def _pick_object(objects, locator, types):
    for wanted in types:
        for item in objects:
            if item["type"] == wanted and item["ref"] == locator and item["url"].startswith("https://api.elsevier.com/"):
                return item
    return None


def _supplement_name(index, ref, kind):
    suffix = {"pdf": ".pdf", "docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx", "zip": ".zip", "ole": ".doc",
              "text": ".dat"}.get(kind, ".bin")
    return f"{index:02d}-{re.sub(r'[^A-Za-z0-9_-]', '_', ref)[:40]}{suffix}"


def collect_elsevier(paper, key, limits, urlopen=None):
    doi, folder = paper["doi"], Path(paper["dir"])
    (folder / "figures").mkdir(parents=True, exist_ok=True)
    (folder / "si").mkdir(parents=True, exist_ok=True)
    result = {"doi": doi, "route": "elsevier_api", "status": "failed", "notes": [], "figures": [], "tables": [],
              "supplements": [], "url": "https://doi.org/" + doi}
    try:
        data, _ = _elsevier_get(ELSEVIER_ARTICLE + urllib.parse.quote(doi, safe="/()") + "?view=FULL", key,
                                "text/xml", 60 * 1024 * 1024, urlopen)
        root = _safe_xml(data)
    except ElsevierError as error:
        result["status"] = "no_access" if error.status in (401, 403, 404) else "failed"
        result["notes"].append(f"elsevier_api: HTTP {error.status} {error.code}")
        return result
    except (OSError, ValueError, ElementTree.ParseError) as error:
        result["notes"].append(f"elsevier_api: {type(error).__name__}")
        return result
    document = elsevier_document(root)
    objects = elsevier_objects(root)
    (folder / "body.txt").write_text(document["text"], encoding="utf-8")
    result.update(title=document["title"], body={"file": str(folder / "body.txt"), "words": document["body_words"]},
                  status="full" if document["body_words"] >= FULL_TEXT_WORDS else "partial")
    for index, figure in enumerate(document["figures"][:limits["figures"]], 1):
        found = _pick_object(objects, figure["locator"], ("IMAGE-HIGH-RES", "IMAGE-DOWNSAMPLED"))
        if not found:
            result["notes"].append(f"figure_object_missing: {figure['label'] or index}")
            continue
        try:
            image, _ = _elsevier_get(found["url"], key, "*/*", 40 * 1024 * 1024, urlopen)
        except (ElsevierError, OSError) as error:
            result["figures"].append({"label": figure["label"], "caption": figure["caption"], "ok": False,
                                      "attempts": [str(error)[:120]]})
            continue
        kind = sniff(image)
        if kind not in IMAGE_EXT:
            result["notes"].append(f"figure_not_image: {figure['label'] or index}")
            continue
        path = folder / "figures" / f"fig{index:02d}{IMAGE_EXT[kind]}"
        path.write_bytes(image)
        result["figures"].append({"label": figure["label"], "caption": figure["caption"], "ok": True, "file": str(path),
                                  "url": found["url"], "bytes": len(image), "kind": kind})
        time.sleep(0.2)
    if len(document["figures"]) > limits["figures"]:
        result["notes"].append(f"figures_truncated: {len(document['figures'])}")
    for index, table in enumerate(document["tables"][:limits["tables"]], 1):
        item = {"label": table["label"], "caption": table["caption"], "source": "xml", "rows": table["rows"]}
        result["tables"].append(item)
        found = _pick_object(objects, table["locator"], ("IMAGE-HIGH-RES", "IMAGE-DOWNSAMPLED")) if table["locator"] else None
        if found:  # a table given only as a picture
            try:
                image, _ = _elsevier_get(found["url"], key, "*/*", 40 * 1024 * 1024, urlopen)
            except (ElsevierError, OSError) as error:
                item["image"] = {"ok": False, "attempts": [str(error)[:120]]}
                continue
            if sniff(image) in IMAGE_EXT:
                (folder / "tables").mkdir(exist_ok=True)
                path = folder / "tables" / f"tab{index:02d}{IMAGE_EXT[sniff(image)]}"
                path.write_bytes(image)
                item["image"] = {"ok": True, "file": str(path), "bytes": len(image)}
    if len(document["tables"]) > limits["tables"]:
        result["notes"].append(f"tables_truncated: {len(document['tables'])}")
    media = [item for item in objects if item["ref"].startswith("mmc") and item["type"] == "APPLICATION"
             and item["mimetype"].startswith(("video/", "audio/"))]
    for item in media:  # supplementary videos and sound files cannot be read: left out, like on the publisher pages
        result["notes"].append(f"supplement_media_skipped: {item['ref']} ({item['mimetype']})")
    supplements = sorted((item for item in objects if item["ref"].startswith("mmc") and item["type"] == "APPLICATION"
                          and item not in media), key=lambda item: int(re.sub(r"\D", "", item["ref"]) or 0))
    if not supplements:
        result["notes"].append("no_supplement_objects")
    elif len(supplements) > limits["si_files"]:
        result["notes"].append(f"supplements_truncated: {len(supplements)}")
    for index, item in enumerate(supplements[:limits["si_files"]], 1):
        label = document["components"].get(item["ref"]) or item["ref"]
        if item["size"] > limits["si_bytes"]:
            result["supplements"].append({"label": label, "url": item["url"], "ok": False, "attempts": ["too_large"]})
            continue
        try:
            data, _ = _elsevier_get(item["url"], key, "*/*", limits["si_bytes"], urlopen)
        except (ElsevierError, OSError) as error:
            result["supplements"].append({"label": label, "url": item["url"], "ok": False, "attempts": [str(error)[:120]]})
            continue
        kind = sniff(data)
        if kind == "unknown" and (item["mimetype"].startswith("text/") or _looks_text(data[:65536])):
            kind = "text"
        path = folder / "si" / _supplement_name(index, item["ref"], kind)
        path.write_bytes(data)
        result["supplements"].append({"label": label, "url": item["url"], "ok": True, "file": str(path), "kind": kind,
                                      "bytes": len(data), "via": "elsevier_api"})
    return result


# --------------------------------------------------------------------------- ego lite browser

def run_browser(papers, renders, out_dir, limits, progress=None, executable=None, timeout=BROWSER_TIMEOUT,
                stop_event=None):
    """Run the fixed collector script in ego lite. Returns its JSON result (possibly partial)."""
    executable = executable or ego_executable()
    out_dir = Path(out_dir).resolve()
    if executable is None:
        return {"papers": [], "renders": [], "unavailable": True, "notices": []}
    if not browser_ready(executable, progress, stop_event):
        return {"papers": [], "renders": [], "unavailable": True, "notices": [], "connect_failed": True}
    result_path = out_dir / "browser-result.json"
    result_path.unlink(missing_ok=True)
    job_path = out_dir / "browser-job.json"
    job = {"space_name": "뉴스 논문 수집 " + dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3),
           "papers": [{"doi": p["doi"], "dir": Path(p["dir"]).resolve().as_posix()} for p in papers],
           "render": [{"doi": r["doi"], "pdf": Path(r["pdf"]).resolve().as_posix(), "out": Path(r["out"]).resolve().as_posix()}
                      for r in renders],
           "limits": limits, "result_url": result_path.as_uri()}
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    code = (f"await (await import('{COLLECTOR.resolve().as_uri()}')).run('{job_path.as_uri()}', "
            "{ taskSpace: globalThis.taskSpace || taskSpace })")
    process = subprocess.Popen([str(executable), "nodejs", "-e", code], cwd=str(out_dir), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                               errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    timed_out = threading.Event()

    def stop():
        timed_out.set()
        if os.name == "nt":  # end the whole tree: ego-browser runs the script in a child Node.js process
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        process.kill()

    timer = threading.Timer(timeout, stop)
    timer.start()
    finished = threading.Event()

    def watch():  # a cancelled news job must not leave the browser collector running
        while not finished.wait(0.5):
            if stop_event is not None and stop_event.is_set():
                stop()
                return

    threading.Thread(target=watch, daemon=True).start()
    notices, tail = [], []
    try:
        for line in process.stdout:
            line = line.strip()
            if line.startswith("PROGRESS ") and progress:
                try:
                    progress(json.loads(line[9:]).get("message", ""))
                except ValueError:
                    pass
            elif "[ego-browser:notice]" in line:
                notices.append(line[:300])
            elif line and not line.startswith("PROGRESS "):
                tail = (tail + [line[:300]])[-20:]
    finally:
        timer.cancel()
        process.wait()
        process.stdout.close()
        finished.set()
    _check_stop(stop_event)
    try:
        result = json.loads(result_path.read_text("utf-8"))
    except (OSError, ValueError):
        result = {"papers": [], "renders": []}
    result.update(returncode=process.returncode, notices=notices, timed_out=timed_out.is_set(),
                  log_tail=[] if process.returncode == 0 else tail)
    return result


# --------------------------------------------------------------------------- supplements: text and figures

# Input and output are plain "src|dst" / "ok|src" lines ('|' cannot occur in Windows paths), which
# avoids Windows PowerShell 5.1's JSON array quirks.
CONVERT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$max = [double]$env:NEWS_IMAGE_MAX
$jpeg = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
$quality = New-Object System.Drawing.Imaging.EncoderParameters(1)
$quality.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality, [long]90)
$done = New-Object System.Collections.Generic.List[string]
foreach ($row in @(Get-Content -LiteralPath $env:NEWS_IMAGE_JOBS -Encoding UTF8)) {
  if (-not $row) { continue }
  $parts = $row.Split('|')
  $src = $parts[0]; $dst = $parts[1]
  try {
    $image = [System.Drawing.Image]::FromFile($src)
    try {
      $w = [double]$image.Width; $h = [double]$image.Height
      $longest = [Math]::Max($w, $h)
      if ($image -is [System.Drawing.Imaging.Metafile]) { $scale = [Math]::Min(4.0, $max / $longest) }
      else { $scale = [Math]::Min(1.0, $max / $longest) }
      $nw = [Math]::Max(1, [int]($w * $scale)); $nh = [Math]::Max(1, [int]($h * $scale))
      $bitmap = New-Object System.Drawing.Bitmap($nw, $nh)
      try {
        $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
        try {
          $graphics.Clear([System.Drawing.Color]::White)
          $graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
          $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
          $graphics.DrawImage($image, 0, 0, $nw, $nh)
        } finally { $graphics.Dispose() }
        if ($dst.ToLower().EndsWith('.jpg')) { $bitmap.Save($dst, $jpeg, $quality) }
        else { $bitmap.Save($dst, [System.Drawing.Imaging.ImageFormat]::Png) }
      } finally { $bitmap.Dispose() }
    } finally { $image.Dispose() }
    $done.Add('ok|' + $src)
  } catch {
    $done.Add('fail|' + $src)
  }
}
[System.IO.File]::WriteAllLines($env:NEWS_IMAGE_RESULT, $done, (New-Object System.Text.UTF8Encoding($false)))
"""


# PDF pages are rendered from the file by Windows' own PDF engine (Windows.Data.Pdf, Windows 8.1 and later), not by the
# browser: a browser PDF extension (Adobe Acrobat's in ego lite since 2026-12-04) ignores '#page=N' and turns page
# screenshots into its own loading screen. Each page is kept as PNG or JPEG, whichever file is smaller. Rows of the job
# file are "cap|pdf|out_dir"; result rows are "ok|pages|rendered|pdf" or "fail|0|0|pdf|message". The script must run in
# an MTA PowerShell (-Mta): waiting on WinRT calls from the default STA thread can hang.
PDF_PAGE_WIDTH = 1240
PDF_RENDER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
$methods = [System.WindowsRuntimeSystemExtensions].GetMethods()
$asTaskOp = $methods | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
$asTaskAction = $methods | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' } | Select-Object -First 1
function Wait-Op($op, [type]$type) { $task = $asTaskOp.MakeGenericMethod($type).Invoke($null, @($op)); if (-not $task.Wait(120000)) { throw 'timeout' }; $task.Result }
function Wait-Action($action) { $task = $asTaskAction.Invoke($null, @($action)); if (-not $task.Wait(120000)) { throw 'timeout' } }
function Render-Page($page, $width, $encoder) {
  $options = New-Object Windows.Data.Pdf.PdfPageRenderOptions
  $options.DestinationWidth = [uint32]$width
  $options.DestinationHeight = [uint32][Math]::Max(1, [Math]::Round($width * $page.Size.Height / [Math]::Max(1, $page.Size.Width)))
  $options.BitmapEncoderId = $encoder
  $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
  try {
    Wait-Action ($page.RenderToStreamAsync($stream, $options))
    $input = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream.GetInputStreamAt(0))
    $memory = New-Object System.IO.MemoryStream
    try { $input.CopyTo($memory) } finally { $input.Dispose() }
    ,$memory.ToArray()
  } finally { $stream.Dispose() }
}
$width = [int]$env:NEWS_PDF_WIDTH
$png = [Windows.Graphics.Imaging.BitmapEncoder]::PngEncoderId
$jpeg = [Windows.Graphics.Imaging.BitmapEncoder]::JpegEncoderId
$done = New-Object System.Collections.Generic.List[string]
foreach ($row in @(Get-Content -LiteralPath $env:NEWS_PDF_JOBS -Encoding UTF8)) {
  if (-not $row) { continue }
  $parts = $row.Split('|')
  $cap = [int]$parts[0]; $pdf = $parts[1]; $out = $parts[2]
  try {
    $file = Wait-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync($pdf)) ([Windows.Storage.StorageFile])
    $doc = Wait-Op ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
    $count = [int]$doc.PageCount
    [void][System.IO.Directory]::CreateDirectory($out)
    $made = 0
    for ($i = 0; $i -lt [Math]::Min($count, $cap); $i++) {
      $page = $doc.GetPage([uint32]$i)
      try { $a = Render-Page $page $width $png; $b = Render-Page $page $width $jpeg } finally { $page.Dispose() }
      if ($b.Length -lt $a.Length) { $bytes = $b; $ext = 'jpg' } else { $bytes = $a; $ext = 'png' }
      [System.IO.File]::WriteAllBytes((Join-Path $out ('p{0:D3}.{1}' -f ($i + 1), $ext)), $bytes)
      $made++
    }
    $done.Add('ok|' + $count + '|' + $made + '|' + $pdf)
  } catch {
    $done.Add('fail|0|0|' + $pdf + '|' + ($_.Exception.Message -replace '[|\r\n]', ' '))
  }
  [System.IO.File]::WriteAllLines($env:NEWS_PDF_RESULT, $done, (New-Object System.Text.UTF8Encoding($false)))
}
"""


def windows_pdf_renderer():
    """Whether PDF pages come from Windows' own PDF engine (render_pdfs) rather than the browser's PDF viewer."""
    return os.name == "nt"


def render_pdfs(items, limits, work_dir):
    """Page images of PDFs ({"pdf", "out", "article"?}) made by Windows' PDF engine, at most limits["pdf_pages"]
    (limits["article_pages"] for the article itself) per file. Returns one record per item, like the browser renderer's:
    {**item, "pages": page count, "files": [...], "truncated": bool} or {**item, "error": text}."""
    if not items:
        return []
    if os.name != "nt":
        return [dict(item, error="unsupported_platform") for item in items]
    work_dir = Path(work_dir)
    jobs_path, result_path = work_dir / "pdf-render-jobs.txt", work_dir / "pdf-render-result.txt"
    caps = [int(limits["article_pages"] if item.get("article") else limits["pdf_pages"]) for item in items]
    jobs_path.write_text("".join(f"{cap}|{Path(item['pdf']).resolve()}|{Path(item['out']).resolve()}\n"
                                 for cap, item in zip(caps, items)), encoding="utf-8")
    result_path.unlink(missing_ok=True)
    encoded = base64.b64encode(PDF_RENDER_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ, NEWS_PDF_JOBS=str(jobs_path), NEWS_PDF_RESULT=str(result_path), NEWS_PDF_WIDTH=str(PDF_PAGE_WIDTH))
    failure = None
    try:
        subprocess.run(["powershell.exe", "-Mta", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=120 + 2 * sum(caps), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        failure = "timeout"
    except (OSError, subprocess.SubprocessError) as error:
        failure = str(error)[:120]
    try:
        rows = result_path.read_text("utf-8-sig").splitlines()
    except OSError:
        rows = []
    finally:
        jobs_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
    states = {}
    for row in rows:
        state, count, _, rest = (row.split("|", 3) + ["", "", ""])[:4]
        pdf, _, message = rest.partition("|")
        states[str(Path(pdf).resolve()).lower()] = (state, int(count or 0), message)
    records = []
    for item in items:
        state, count, message = states.get(str(Path(item["pdf"]).resolve()).lower(), ("", 0, failure or "no_result"))
        if state != "ok":
            records.append(dict(item, error=(message or "render_failed")[:160]))
            continue
        files = sorted(str(path) for path in Path(item["out"]).glob("p[0-9][0-9][0-9].*") if path.suffix in (".png", ".jpg"))
        records.append(dict(item, pages=count, rendered=len(files), files=files, truncated=count > len(files)))
    return records


def convert_images(jobs, max_side, work_dir):
    """Convert TIFF/EMF/WMF/BMP files to PNG, or shrink large images to JPEG (a ".jpg" destination),
    with Windows' System.Drawing in one PowerShell process.

    Returns {src: None on success, or an error code}."""
    if not jobs:
        return {}
    errors = {job["src"]: "conversion_failed" for job in jobs}
    if os.name != "nt":
        return dict.fromkeys(errors, "unsupported_platform")
    work_dir = Path(work_dir)
    jobs_path, result_path = work_dir / "convert-jobs.txt", work_dir / "convert-result.txt"
    jobs_path.write_text("\n".join(f"{job['src']}|{job['dst']}" for job in jobs) + "\n", encoding="utf-8")
    result_path.unlink(missing_ok=True)
    encoded = base64.b64encode(CONVERT_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ, NEWS_IMAGE_JOBS=str(jobs_path), NEWS_IMAGE_RESULT=str(result_path), NEWS_IMAGE_MAX=str(max_side))
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60 + 10 * len(jobs), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = result_path.read_text("utf-8-sig").splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        return errors
    finally:
        jobs_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
    for row in rows:
        state, _, src = row.partition("|")
        if src in errors and state == "ok":
            errors[src] = None
    for job in jobs:
        if errors[job["src"]] is None and not Path(job["dst"]).is_file():
            errors[job["src"]] = "conversion_failed"
    return errors


def docx_figures(path, out_dir, limits):
    """Embedded figures of a DOCX in document order, with the nearest figure caption. Returns (items, pending, notes)."""
    out_dir = Path(out_dir)
    items, pending, notes = [], [], []
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > 5000 or sum(info.file_size for info in infos) > 600 * 1024 * 1024:
                return [], [], ["docx_too_large"]
            relations = {}
            try:
                for relation in _safe_xml(archive.read("word/_rels/document.xml.rels")):
                    relations[relation.get("Id")] = relation.get("Target") or ""
            except KeyError:
                pass
            body = _safe_xml(archive.read("word/document.xml")).find(W + "body")
            if body is None:
                return [], [], ["docx_no_body"]
            paragraphs = list(body.iter(W + "p"))
            texts = ["".join(node.text or "" for node in paragraph.iter(W + "t")).strip() for paragraph in paragraphs]
            ordered, seen = [], set()
            for index, paragraph in enumerate(paragraphs):
                for node in paragraph.iter():
                    rid = node.get(R + "embed") if node.tag == A + "blip" else node.get(R + "id") if node.tag == V + "imagedata" else None
                    target = relations.get(rid) if rid else None
                    if target and target not in seen and not target.startswith(("http:", "https:")):
                        seen.add(target)
                        ordered.append((target, index))
            out_dir.mkdir(parents=True, exist_ok=True)
            for number, (target, index) in enumerate(ordered[:limits["docx_images"]], 1):
                member = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "word/" + target)
                try:
                    info = archive.getinfo(member)
                except KeyError:
                    notes.append(f"docx_image_missing: {target}")
                    continue
                if info.file_size > 60 * 1024 * 1024:
                    notes.append(f"docx_image_too_large: {target}")
                    continue
                data = archive.read(info)
                caption = next((texts[i] for i in [index, *range(index + 1, min(index + 4, len(texts))), index - 1]
                                if 0 <= i < len(texts) and CAPTION_RE.match(texts[i] or "")), "")
                kind = sniff(data)
                suffix = Path(target).suffix.lower()
                if kind in IMAGE_EXT:
                    file = out_dir / f"img{number:02d}{IMAGE_EXT[kind]}"
                    file.write_bytes(data)
                    items.append({"file": str(file), "caption": caption[:1500]})
                elif suffix in CONVERTIBLE:
                    source = out_dir / f"img{number:02d}.source{suffix}"
                    source.write_bytes(data)
                    file = out_dir / f"img{number:02d}.png"
                    items.append({"file": str(file), "caption": caption[:1500], "source": str(source)})
                    pending.append({"src": str(source), "dst": str(file)})
                else:
                    notes.append(f"docx_image_unsupported: {suffix or kind}")
            if len(ordered) > limits["docx_images"]:
                notes.append(f"docx_images_truncated: {len(ordered)}")
    except (OSError, zipfile.BadZipFile, ValueError, ElementTree.ParseError, KeyError) as error:
        notes.append(f"docx_unreadable: {type(error).__name__}")
    return items, pending, notes


def _looks_text(data: bytes) -> bool:
    """Plain data files (CSV, CIF, XYZ, ...) have no magic number: no NUL bytes and almost only printable characters."""
    head = data[:65536]
    if not head or b"\x00" in head:
        return False
    printable = sum(1 for byte in head if byte in (9, 10, 13) or 32 <= byte != 127)
    return printable / len(head) >= 0.97


def _normalise_supplement(item):
    """Give a downloaded supplement the extension its content really has (needed by the text extractor)."""
    path = Path(item["file"])
    kind = item.get("kind") or "unknown"
    if kind == "zip":
        kind = _zip_kind(path)
    if kind == "unknown":
        try:
            with path.open("rb") as handle:
                kind = "text" if _looks_text(handle.read(65536)) else kind
        except OSError:
            pass
    wanted = {"pdf": ".pdf", "docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx", "ole": ".doc"}.get(kind)
    if kind == "text" and path.suffix.lower() not in TEXT_SUFFIXES:
        wanted = ".dat"
    if wanted and path.suffix.lower() != wanted:
        target = path.with_suffix(wanted)
        if target.exists():
            target = path.with_name(path.stem + "-" + secrets.token_hex(2) + wanted)
        path.rename(target)
        path = target
    item.update(file=str(path), kind=kind)
    return path, kind


def _decode(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace") if data[:3] != b"\xef\xbb\xbf" else data[3:].decode("utf-8", errors="replace")
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)


SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _column(reference):
    letters = re.match(r"[A-Z]+", reference or "")
    number = 0
    for letter in letters.group(0) if letters else "":
        number = number * 26 + ord(letter) - 64
    return number - 1


def xlsx_text(source, limit=SI_TEXT_LIMIT):
    """Every sheet of an Excel workbook as ' | '-separated rows (standard library only). source: path or file object."""
    lines, total = [], 0
    with zipfile.ZipFile(source) as archive:
        infos = archive.infolist()
        if len(infos) > 3000 or sum(info.file_size for info in infos) > 400 * 1024 * 1024:
            raise ValueError("xlsx_too_large")
        names = set(archive.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            for item in _safe_xml(archive.read("xl/sharedStrings.xml")).iter(SHEET + "si"):
                shared.append("".join(node.text or "" for node in item.iter(SHEET + "t")))
        targets = {}
        if "xl/_rels/workbook.xml.rels" in names:
            for relation in _safe_xml(archive.read("xl/_rels/workbook.xml.rels")).iter(PACKAGE_REL + "Relationship"):
                targets[relation.get("Id")] = relation.get("Target") or ""
        for sheet in _safe_xml(archive.read("xl/workbook.xml")).iter(SHEET + "sheet"):
            target = targets.get(sheet.get(R + "id"), "")
            member = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
            if member not in names:
                continue
            if archive.getinfo(member).file_size > 80 * 1024 * 1024:
                lines.append(f"## sheet: {sheet.get('name')} (too large to read)")
                continue
            lines.append(f"## sheet: {sheet.get('name')}")
            for row in _safe_xml(archive.read(member)).iter(SHEET + "row"):
                cells = []
                for cell in row.iter(SHEET + "c"):
                    kind, value = cell.get("t"), cell.find(SHEET + "v")
                    if kind == "s" and value is not None and (value.text or "").isdigit() and int(value.text) < len(shared):
                        text = shared[int(value.text)]
                    elif kind == "inlineStr":
                        text = "".join(node.text or "" for node in cell.iter(SHEET + "t"))
                    else:
                        text = value.text if value is not None and value.text else ""
                    position = _column(cell.get("r"))
                    if 0 <= position < 500 and position > len(cells):
                        cells.extend([""] * (position - len(cells)))
                    cells.append(re.sub(r"\s+", " ", text).strip())
                if any(cells):
                    line = " | ".join(cells).rstrip(" |")
                    lines.append(line)
                    total += len(line) + 1
                    if total > limit:
                        lines.append("... (truncated)")
                        return "\n".join(lines)
    return "\n".join(lines)


def zip_text(path, limit=SI_TEXT_LIMIT):
    """The text and spreadsheet files inside a supplementary ZIP archive, with a list of every file in it."""
    parts, total = [], 0
    with zipfile.ZipFile(path) as archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > 5000 or sum(info.file_size for info in infos) > 600 * 1024 * 1024:
            raise ValueError("zip_too_large")
        listing = "ZIP 안의 파일: " + ", ".join(info.filename for info in infos[:200]) + (" ..." if len(infos) > 200 else "")
        for info in infos:
            if total > limit:
                parts.append("... (truncated)")
                break
            suffix = posixpath.splitext(info.filename)[1].lower()
            try:
                if suffix in TEXT_SUFFIXES and info.file_size <= 30 * 1024 * 1024:
                    data = archive.read(info)
                    if not _looks_text(data):
                        continue
                    text = _decode(data)[:limit - total]
                elif suffix == ".xlsx" and info.file_size <= 60 * 1024 * 1024:
                    text = xlsx_text(io.BytesIO(archive.read(info)), limit - total)
                else:
                    continue
            except (OSError, ValueError, KeyError, zipfile.BadZipFile, ElementTree.ParseError):
                continue
            parts.append(f"## {info.filename}\n{text}")
            total += len(text)
    return "\n\n".join([listing, *parts])


def _supplement_text(path, kind):
    """(text, page count) of a supplement; the page count is known for PDFs only."""
    if kind == "xlsx":
        return xlsx_text(path), None
    if kind == "zip":
        return zip_text(path), None
    if kind == "text":
        with open(path, "rb") as handle:
            return _decode(handle.read(SI_TEXT_LIMIT * 2))[:SI_TEXT_LIMIT], None
    import paper_chat_documents as documents
    blocks = documents._extract(path)
    if kind == "pdf":
        return "\n\n".join(f"[page {number}]\n{text}" for number, text in enumerate(blocks, 1) if text.strip()), len(blocks)
    return "\n".join(blocks), None


def mentioned_tables(text):
    """How many different main-text tables ('Table 2', 'Extended Data Table 1') the article text refers to."""
    return len({(match.group(1) or "").lower() + match.group(2) for match in TABLE_MENTION.finditer(text or "")})


# --------------------------------------------------------------------------- orchestration

def pdf_matches(entry, blocks):
    """Whether a PDF is this article: its DOI, or most words of its title, appear on the first three pages."""
    first = " ".join(blocks[:3]).lower()
    doi = str(entry.get("doi") or "").lower()
    if doi and doi in re.sub(r"\s+", "", first):
        return True
    title = [word for word in re.findall(r"[a-z0-9]+", str(entry.get("title") or "").lower()) if len(word) > 3]
    present = set(re.findall(r"[a-z0-9]+", first))
    return bool(title) and sum(word in present for word in title) >= 0.7 * len(title)


def _article_from_pdf(entry, path, render, out_dir, say):
    """The publisher's PDF of the article becomes the body when its web page carried no full text (an accepted
    manuscript): the PDF's text replaces the page text, and its page images let the reader see figures and tables."""
    say(f"본문 PDF 원고에서 글자 추출 중: {entry['doi']}")
    try:
        import paper_chat_documents as documents
        blocks = documents._extract(path)
    except Exception as error:  # DocumentError and parser failures: the paper stays without full text
        entry["notes"].append("article_pdf_text: " + str(error)[:160])
        return
    words = sum(len(block.split()) for block in blocks)
    if words < FULL_TEXT_WORDS:
        entry["notes"].append(f"article_pdf_short: {words}")
        return
    if not pdf_matches(entry, blocks):  # a 'Download PDF' link of the page that is not this article
        entry["notes"].append("article_pdf_mismatch: neither the DOI nor the title is on its first pages")
        return
    body_path = Path(out_dir) / entry["body"]["file"]
    try:
        current = body_path.read_text("utf-8")
    except OSError:
        current = ""
    abstract = current.split("\n\nMAIN TEXT")[0] if current.startswith("ABSTRACT") else ""
    text = "\n\n".join(f"[page {number}]\n{block}" for number, block in enumerate(blocks, 1) if block.strip())
    body_path.write_text("\n\n".join(part for part in (abstract, f"MAIN TEXT (출판사 PDF 원고 {len(blocks)}쪽에서 추출한 글자)\n"
                                                      + text) if part), encoding="utf-8")
    files = (render or {}).get("files") or []
    entry["status"] = "full"
    entry["body"].update(words=words, source="pdf", pdf_pages=len(blocks))
    entry["article_pages"] = [_relative(file, out_dir) for file in files]
    entry["notes"].append(f"body_from_article_pdf: {len(blocks)} pages")
    if not files:
        entry["notes"].append("article_pages_not_rendered" + (": " + render["error"] if render and render.get("error") else ""))
    elif len(files) < len(blocks):
        entry["notes"].append(f"article_pages_truncated: {len(files)}/{len(blocks)}")


def _relative(path, base):
    try:
        return Path(path).resolve().relative_to(Path(base).resolve()).as_posix()
    except (ValueError, OSError):
        return None


def collect(dois, out_dir, manager_root, *, progress=None, limits=None, urlopen=None, browser=None, stop_event=None):
    """Collect full text, figures and supplements for each DOI into out_dir; returns and saves manifest.json.

    stop_event (threading.Event) ends the collection early with CollectionStopped, stopping the browser."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    limits = {**LIMITS, **(limits or {})}
    key = elsevier_key(manager_root)
    say = progress or (lambda message: None)
    papers = []
    for index, doi in enumerate(dois, 1):
        doi = doi.strip()
        if not DOI_RE.fullmatch(doi):
            raise ValueError(f"올바른 DOI가 아닙니다: {doi[:80]}")
        route = "elsevier_api" if key and doi.lower().startswith("10.1016/") else "ego_lite"
        papers.append({"doi": doi, "dir": str(out_dir / f"{index:02d}-{_slug(doi)}"), "route": route})
    results, renders = {}, []
    for paper in papers:
        if paper["route"] == "elsevier_api":
            _check_stop(stop_event)
            say(f"Elsevier 공식 API로 원문을 받는 중: {paper['doi']}")
            result = collect_elsevier(paper, key, limits, urlopen)
            results[paper["doi"]] = result
            for item in result["supplements"]:
                if item.get("ok") and item.get("kind") == "pdf":
                    renders.append({"doi": paper["doi"], "pdf": item["file"],
                                    "out": str(Path(item["file"]).with_suffix("")) + "-pages"})
    browser_papers = [paper for paper in papers if paper["route"] == "ego_lite"]
    browser_result = {"papers": [], "renders": [], "notices": []}
    windows_pdf = windows_pdf_renderer()  # PDF pages from Windows' own renderer, not from the browser's PDF viewer
    if browser_papers or (renders and not windows_pdf):
        _check_stop(stop_event)
        say("ego lite 브라우저에서 논문을 여는 중입니다.")
        runner = browser or run_browser
        browser_result = runner(browser_papers, [] if windows_pdf else renders, out_dir,
                                dict(limits, render_pdfs=not windows_pdf), progress, stop_event=stop_event)
    _check_stop(stop_event)
    if windows_pdf:
        for item in browser_result.get("papers", []):
            article = item.get("article_pdf") or {}
            if article.get("ok"):
                renders.append({"doi": item["doi"], "pdf": article["file"], "article": True,
                                "out": str(Path(article["file"]).with_suffix("")) + "-pages"})
            for supplement in item.get("supplements", []):
                if supplement.get("ok") and supplement.get("kind") == "pdf":
                    renders.append({"doi": item["doi"], "pdf": supplement["file"],
                                    "out": str(Path(supplement["file"]).with_suffix("")) + "-pages"})
        done = {Path(render["pdf"]).resolve() for render in browser_result.get("renders", [])}
        todo = [item for item in renders if Path(item["pdf"]).resolve() not in done]
        if todo:
            say("PDF 쪽 이미지를 만드는 중입니다(Windows PDF 렌더러).")
            browser_result["renders"] = list(browser_result.get("renders", [])) + render_pdfs(todo, limits, out_dir)
    _check_stop(stop_event)
    for item in browser_result.get("papers", []):
        results[item["doi"]] = dict(item, route="ego_lite")
    for paper in browser_papers:
        if paper["doi"] not in results:
            status = "browser_unavailable" if browser_result.get("unavailable") else "failed"
            reason = ("ego lite 브라우저에 연결하지 못했습니다." if browser_result.get("connect_failed")
                      else "ego lite가 설치되어 있지 않습니다." if status == "browser_unavailable" else "browser_no_result")
            results[paper["doi"]] = {"doi": paper["doi"], "route": "ego_lite", "status": status, "notes": [reason],
                                     "figures": [], "supplements": []}
    rendered = {}
    for render in browser_result.get("renders", []):
        rendered[Path(render["pdf"]).resolve()] = render
    pending_conversions, manifest_papers = [], []
    for paper in papers:
        _check_stop(stop_event)
        result = results[paper["doi"]]
        folder = Path(paper["dir"])
        entry = {"doi": paper["doi"], "route": result.get("route", paper["route"]), "status": result.get("status", "failed"),
                 "title": result.get("title"), "url": result.get("url"), "notes": list(result.get("notes", [])),
                 "body": None, "figures": [], "tables": [], "supplements": []}
        body = result.get("body")
        if body and body.get("file"):
            entry["body"] = {"file": _relative(body["file"], out_dir), "words": body.get("words", 0),
                             "source": "xml" if entry["route"] == "elsevier_api" else "html"}
        article = result.get("article_pdf") or {}
        if article and not article.get("ok"):
            entry["notes"].append(("article_pdf_failed: " + ", ".join(map(str, article.get("attempts", []))))[:200])
        if article.get("ok") and entry["body"] and entry["status"] != "full":
            _article_from_pdf(entry, Path(article["file"]), rendered.get(Path(article["file"]).resolve()), out_dir, say)
        figure_hashes = set()
        for figure in result.get("figures", []):
            if figure.get("ok") and figure.get("file"):
                digest = hashlib.sha256(Path(figure["file"]).read_bytes()).hexdigest()
                if digest in figure_hashes:  # the same image reached twice through different page elements
                    Path(figure["file"]).unlink(missing_ok=True)
                    entry["notes"].append(f"duplicate_figure_removed: {figure.get('label') or '?'}")
                    continue
                figure_hashes.add(digest)
                width, height = image_size(figure["file"])
                entry["figures"].append({"label": figure.get("label"), "caption": figure.get("caption", ""),
                                         "file": _relative(figure["file"], out_dir), "width": width, "height": height,
                                         "bytes": figure.get("bytes")})
            else:
                entry["notes"].append(f"figure_failed: {figure.get('label') or '?'}")
        for table in result.get("tables", []):
            item = {"label": table.get("label"), "caption": table.get("caption", ""), "source": table.get("source"),
                    "rows": table.get("rows", 0)}
            image = table.get("image") or {}
            if image.get("ok") and image.get("file"):
                width, height = image_size(image["file"])
                item.update(file=_relative(image["file"], out_dir), width=width, height=height)
            elif image:
                entry["notes"].append(f"table_image_failed: {table.get('label') or '?'}")
            elif table.get("error"):
                entry["notes"].append(f"table_page_failed: {table.get('label') or '?'}")
            entry["tables"].append(item)
        if entry["body"]:
            try:
                body_text = (out_dir / entry["body"]["file"]).read_text("utf-8", errors="replace")
            except OSError:
                body_text = ""
            entry["body"].update(tables=len(entry["tables"]), tables_mentioned=mentioned_tables(body_text))
        for item in result.get("supplements", []):
            supplement = {"label": item.get("label"), "url": item.get("url"), "ok": bool(item.get("ok")), "notes": []}
            entry["supplements"].append(supplement)
            if not item.get("ok"):
                supplement["notes"].extend(item.get("attempts", []))
                continue
            path, kind = _normalise_supplement(item)
            pdf_render = rendered.get(Path(path).resolve())
            if kind == "pdf" and pdf_render is None and path.suffix == ".pdf":
                pdf_render = next((value for key_path, value in rendered.items() if key_path.stem == path.stem), None)
            supplement.update(kind=kind, bytes=path.stat().st_size, file=_relative(path, out_dir))
            if kind in ("pdf", "docx", "xlsx", "text", "zip"):
                say(f"보충자료 글자 추출 중: {paper['doi']}")
                try:
                    text, page_count = _supplement_text(path, kind)
                    text_path = path.with_name(path.stem + ("-text" if path.suffix.lower() == ".txt" else "") + ".txt")
                    text_path.write_text(text, encoding="utf-8")
                    supplement.update(text_file=_relative(text_path, out_dir), text_chars=len(text))
                    if page_count:
                        supplement["page_count"] = page_count
                except Exception as error:  # DocumentError and parser failures: keep going with images
                    supplement["notes"].append("text: " + str(error)[:160])
            else:
                supplement["notes"].append(f"not_processed: {kind}")
            if kind == "pdf":
                if pdf_render and pdf_render.get("files"):
                    files = pdf_render["files"]
                    count = supplement.get("page_count") or pdf_render.get("pages")
                    supplement.update(page_count=count, truncated=bool(pdf_render.get("truncated") or (count and count > len(files))),
                                      pages=[_relative(file, out_dir) for file in files])
                else:
                    supplement["notes"].append("pdf_pages_not_rendered" + (": " + pdf_render["error"] if pdf_render and pdf_render.get("error") else ""))
            if kind == "docx":
                images, pending, notes = docx_figures(path, path.with_name(path.stem + "-images"), limits)
                supplement["images"] = images
                supplement["notes"].extend(notes)
                pending_conversions.extend(pending)
        manifest_papers.append(entry)
    _check_stop(stop_event)
    if pending_conversions:
        say("보충자료 그림 형식을 변환하는 중입니다.")
        failures = convert_images(pending_conversions, limits["image_side"], out_dir)
    else:
        failures = {}
    for entry in manifest_papers:
        for supplement in entry["supplements"]:
            images = []
            for image in supplement.pop("images", []) or []:
                source = image.pop("source", None)
                if source:
                    Path(source).unlink(missing_ok=True)
                    if failures.get(source):
                        supplement["notes"].append(f"image_conversion_failed: {Path(source).suffix}")
                        continue
                width, height = image_size(image["file"])
                if width and height and max(width, height) < 100:
                    Path(image["file"]).unlink(missing_ok=True)
                    continue
                images.append({"file": _relative(image["file"], out_dir), "caption": image["caption"],
                               "width": width, "height": height})
            if images:
                supplement["images"] = images
    manifest = {"created_at": _stamp(), "limits": limits, "papers": manifest_papers,
                "browser": {key: browser_result.get(key) for key in ("returncode", "timed_out", "notices", "log_tail",
                                                                     "unavailable", "connect_failed")
                            if browser_result.get(key) not in (None, [], False)}}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def prune(out_dir):
    """Delete downloaded files (figures, supplements, page images) after a news job; keep JSON and text records."""
    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return 0
    removed = 0
    for path in sorted(out_dir.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        try:
            if path.is_symlink() or (path.is_file() and path.suffix.lower() not in (".json", ".txt")):
                path.unlink()
                removed += 1
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        except OSError:
            pass
    return removed


def summary_lines(manifest):
    lines = []
    for paper in manifest["papers"]:
        supplements = paper["supplements"]
        body = paper["body"] or {}
        source = f" (PDF 원고 {body.get('pdf_pages')}쪽, 쪽 이미지 {len(paper.get('article_pages', []))}장)" if body.get("source") == "pdf" else ""
        lines.append(
            f"{paper['doi']} [{paper['route']}] {paper['status']} | 본문 {body.get('words', 0)}단어{source}"
            f" | 그림 {len(paper['figures'])}장 | 표 {len(paper.get('tables', []))}개(본문 언급 {body.get('tables_mentioned', 0)}개)"
            f" | 보충자료 {sum(1 for s in supplements if s.get('ok'))}/{len(supplements)}개"
            f" (페이지 이미지 {sum(len(s.get('pages', [])) for s in supplements)}장, 문서 속 그림 {sum(len(s.get('images', [])) for s in supplements)}장,"
            f" 추출 글자 {sum(s.get('text_chars', 0) for s in supplements)})")
        for note in paper["notes"] + [note for s in supplements for note in s.get("notes", [])]:
            lines.append("    - " + note)
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description="논문 본문·그림·보충자료 수집 (뉴스 검증용)")
    parser.add_argument("dois", nargs="+")
    parser.add_argument("--out", required=True, help="결과 폴더")
    parser.add_argument("--manager-root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    engine = Path(__file__).resolve().parents[1]
    if str(engine) not in sys.path:
        sys.path.insert(0, str(engine))
    manifest = collect(args.dois, args.out, args.manager_root, progress=lambda message: print("…", message, flush=True))
    print("\n".join(summary_lines(manifest)))


if __name__ == "__main__":
    main()
