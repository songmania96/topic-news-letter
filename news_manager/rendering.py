"""Render validated, local SVGs to real screenshots; never execute AI code.

2026-12-03 user decision: the rendered check uses the user's ego lite browser (news_manager/ego_pages.mjs
through news_manager/ego_tasks.py). Headless Microsoft Edge/Chrome is used only on a PC without ego lite.
"""
from __future__ import annotations

import base64
import hashlib
import html
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

from . import ego_tasks

WINDOWS = os.name == "nt"

# Edge can relaunch itself and return at once while the relaunched browser renders (seen on
# 2026-12-03 with an Edge update pending): wait for a whole screenshot, then for the profile release.
RENDER_WAIT_SECONDS = 40
PROFILE_RELEASE_SECONDS = 15
POLL_SECONDS = 0.2
PNG_END = b"\0\0\0\0IEND\xaeB`\x82"


def _png_complete(path: Path) -> bool:
    """True once the file is a whole PNG: the signature first and the IEND chunk last."""
    try:
        with path.open("rb") as handle:
            head = handle.read(8)
            if handle.seek(0, os.SEEK_END) < 8 + 25 + len(PNG_END):
                return False
            handle.seek(-len(PNG_END), os.SEEK_END)
            tail = handle.read()
    except OSError:
        return False
    return head == b"\x89PNG\r\n\x1a\n" and tail == PNG_END


def _release_profile(path: Path) -> bool:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _unix_browsers() -> list[Path]:
    """Usual macOS and Linux places of a Chromium-family browser. The author ran the program on Windows only."""
    found = [Path(path) for path in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                                     "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                                     "/Applications/Chromium.app/Contents/MacOS/Chromium")]
    found.extend(Path(item) for item in map(shutil.which, ("google-chrome", "google-chrome-stable", "chromium",
                                                           "chromium-browser", "microsoft-edge")) if item)
    return found


def browser_executable() -> str:
    candidates = []
    for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            candidates.extend((Path(base) / "Microsoft/Edge/Application/msedge.exe",
                               Path(base) / "Google/Chrome/Application/chrome.exe"))
    if not WINDOWS:
        candidates.extend(_unix_browsers())
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("그림 화면 점검에 필요한 Microsoft Edge 또는 Chrome을 찾지 못했습니다.")


def _page_html(encoded: str, width: int, title: str, caption: str) -> str:
    # Give the document its own exact width so the screenshot cannot crop a wider layout.
    return ("<!doctype html><html lang='ko'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; "
            "img-src data:; style-src 'unsafe-inline'\"><style>"
            "*{box-sizing:border-box}html,body{width:" + str(width) + "px;max-width:" + str(width)
            + "px;min-width:0;margin:0}body{padding:16px;background:#fff;"
            "color:#23463f;font:16px 'Malgun Gothic',sans-serif}"
            "h1{font-size:20px;line-height:1.45;margin:0 0 12px;overflow-wrap:anywhere}"
            "img{width:100%;max-width:100%;height:auto;display:block}"
            "p{font-size:13px;line-height:1.5;margin:12px 0;overflow-wrap:anywhere}"
            "</style><h1>" + html.escape(title[:200]) + "</h1><img alt='설명용 개념도' src='data:image/svg+xml;base64,"
            + encoded + "'><p>" + html.escape(caption[:1000]) + "</p></html>")


def _checked_png(path: Path, width: int, height: int) -> dict:
    if not _png_complete(path) or path.stat().st_size > 12_000_000:
        raise RuntimeError("그림 화면 파일을 만들지 못했습니다. 발행하지 않았습니다.")
    content = path.read_bytes()
    if len(content) < 24 or content[:8] != b"\x89PNG\r\n\x1a\n" or struct.unpack(">II", content[16:24]) != (width, height):
        raise RuntimeError("그림 화면 파일이 올바르지 않습니다. 발행하지 않았습니다.")
    return {"path": str(path), "width": width, "height": height, "sha256": hashlib.sha256(content).hexdigest()}


def _render_ego(pages, directory: Path) -> list[dict]:
    """One ego lite task renders every width; the page's own content height sets the screenshot height."""
    items = []
    for width, page, screenshot, _ in pages:
        screenshot.unlink(missing_ok=True)  # never accept an older file as this render
        items.append({"url": page.as_uri(), "width": width, "out": screenshot.as_posix()})
    try:
        results = ego_tasks.run_job("render", items, directory, timeout=90 + 30 * len(items))
    except ego_tasks.Unavailable as exc:
        raise RuntimeError("그림의 실제 화면을 ego lite로 렌더링하지 못했습니다. 발행하지 않았습니다.") from exc
    outputs = []
    for (width, _, screenshot, _), result in zip(pages, results):
        height = result.get("height")
        if not result.get("ok") or type(height) is not int or not 200 <= height <= 3000:
            raise RuntimeError("그림 화면 파일을 만들지 못했습니다. 발행하지 않았습니다.")
        if result.get("image_loaded") is not True or not isinstance(result.get("content_width"), int) \
                or result["content_width"] > width:
            raise RuntimeError("그림이 화면에 온전히 표시되지 않았습니다. 발행하지 않았습니다.")
        outputs.append(_checked_png(screenshot, width, height))
    return outputs


def render_svg(svg: str, directory: Path, name: str, *, title: str = "", caption: str = "",
               widths: tuple[int, ...] = (1200, 390)) -> list[dict]:
    """Return actual screenshot paths and hashes for wide/narrow article-like views."""
    import app
    import re

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
        raise ValueError("그림 점검 파일 이름이 올바르지 않습니다.")
    if len(svg.encode("utf-8")) > 512_000:
        raise ValueError("그림이 허용 크기를 초과했습니다.")
    app.validate_svg(svg)
    element = ET.fromstring(svg)
    try:
        box = [float(v) for v in element.attrib["viewBox"].replace(",", " ").split()]
        if len(box) != 4 or any(not math.isfinite(v) for v in box) or box[2] <= 0 or box[3] <= 0:
            raise ValueError
        ratio = box[3] / box[2]
        if not 0.15 <= ratio <= 2:
            raise ValueError
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise ValueError("그림에 읽을 수 있는 크기의 viewBox가 필요합니다.") from exc
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    pages = []
    for width in widths:
        if width not in (1200, 390):
            raise ValueError("허용되지 않은 그림 점검 너비입니다.")
        # Each width has a separate, inspectable static page.
        page = directory / f"{name}-{width}.html"
        page.write_text(_page_html(encoded, width, title, caption), encoding="utf-8")
        content_width = width - 32
        title_lines = max(1, math.ceil(len(title[:200]) * 20 / content_width))
        caption_lines = max(1, math.ceil(len(caption[:1000]) * 13 / content_width))
        estimate = min(3000, max(500, math.ceil(content_width * ratio + title_lines * 29 + caption_lines * 19.5 + 90)))
        pages.append((width, page, directory / f"{name}-{width}.png", estimate))
    if ego_tasks.available():
        return _render_ego(pages, directory)
    return _render_edge(pages, directory)


def _render_edge(pages, directory: Path) -> list[dict]:
    """Fallback for a PC without ego lite: headless Edge/Chrome with an estimated window height."""
    executable = browser_executable()
    outputs = []
    for width, page, screenshot, height in pages:
        screenshot.unlink(missing_ok=True)  # never accept an older file as this render
        browser_profile = Path(tempfile.mkdtemp(prefix="browser-", dir=directory))
        try:
            command = [executable, "--headless=new", "--disable-gpu", "--disable-extensions",
                       "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
                       "--hide-scrollbars", "--force-device-scale-factor=1", "--virtual-time-budget=1500",
                       "--user-data-dir=" + str(browser_profile), f"--window-size={width},{height}",
                       "--screenshot=" + str(screenshot), page.as_uri()]
            try:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=40, check=False,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError("그림의 실제 화면을 렌더링하지 못했습니다. 발행하지 않았습니다.") from exc
            deadline = time.monotonic() + RENDER_WAIT_SECONDS
            while not result.returncode and not _png_complete(screenshot) and time.monotonic() < deadline:
                time.sleep(POLL_SECONDS)
            deadline = time.monotonic() + PROFILE_RELEASE_SECONDS
            while not _release_profile(browser_profile) and time.monotonic() < deadline:
                time.sleep(POLL_SECONDS)
        finally:
            shutil.rmtree(browser_profile, ignore_errors=True)
        if result.returncode:
            raise RuntimeError("그림 화면 파일을 만들지 못했습니다. 발행하지 않았습니다.")
        outputs.append(_checked_png(screenshot, width, height))
    return outputs
