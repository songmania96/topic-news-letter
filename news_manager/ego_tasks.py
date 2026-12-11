"""Run the fixed ego lite page script (news_manager/ego_pages.mjs) for the host.

2026-12-03 user decision: pages the news programme opens and the rendered check of each illustration
use the user's ego lite browser. The host writes a job file, runs the fixed script with the
ego-browser command and reads its result file. Nothing here clicks inside a page.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time

from . import papers

SCRIPT = Path(__file__).with_name("ego_pages.mjs")
LABELS = {"open": "뉴스 후보 확인", "render": "뉴스 그림 렌더 점검"}
OPEN_LIMITS = {"goto_ms": 45000, "interstitial_ms": 25000, "text_chars": 12000, "links": 100}
READY_SECONDS = 300
_ready = {"until": 0.0}
_lock = threading.Lock()  # one ego lite job at a time from this process


class Unavailable(RuntimeError):
    """ego lite is not installed or could not be reached."""


def available() -> bool:
    return papers.ego_executable() is not None


def _kill_tree(process):
    if os.name == "nt":  # ego-browser runs the script in a child Node.js process
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        process.kill()
    except OSError:
        pass


def run_job(kind, items, out_dir, *, timeout, stop_event=None, executable=None) -> list[dict]:
    """Run one job and return its per-item results in order. Raises Unavailable without ego lite."""
    if kind not in LABELS:
        raise ValueError("ego lite 작업 종류가 올바르지 않습니다.")
    executable = executable or papers.ego_executable()
    if executable is None:
        raise Unavailable("ego lite 브라우저가 설치되어 있지 않습니다.")
    with _lock:
        if time.monotonic() >= _ready["until"] and not papers.browser_ready(executable, stop_event=stop_event):
            raise Unavailable("ego lite 브라우저에 연결하지 못했습니다.")
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(4)
        job_path = out_dir / f"ego-{kind}-{token}.json"
        result_path = out_dir / f"ego-{kind}-{token}-result.json"
        job = {"kind": kind, "items": items, "limits": OPEN_LIMITS, "result_url": result_path.as_uri(),
               "space_name": f"{LABELS[kind]} {dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{token}"}
        job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        code = (f"await (await import('{SCRIPT.resolve().as_uri()}')).run('{job_path.as_uri()}', "
                "{ taskSpace: globalThis.taskSpace || taskSpace })")
        process = subprocess.Popen([str(executable), "nodejs", "-e", code], cwd=str(out_dir), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                   errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        timer = threading.Timer(timeout, _kill_tree, (process,))
        timer.start()
        finished = threading.Event()

        def watch():  # a cancelled news job must not leave the browser task running
            while not finished.wait(0.5):
                if stop_event is not None and stop_event.is_set():
                    _kill_tree(process)
                    return

        threading.Thread(target=watch, daemon=True).start()
        try:
            output, _ = process.communicate()
        finally:
            timer.cancel()
            finished.set()
        try:
            result = json.loads(result_path.read_text("utf-8"))
        except (OSError, ValueError):
            result = {"items": []}
        finally:
            job_path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)
        if process.returncode == 0 and "EGO_PAGES_DONE" in output:
            _ready["until"] = time.monotonic() + READY_SECONDS
        else:
            _ready["until"] = 0.0
        items_out = result.get("items") if isinstance(result.get("items"), list) else []
        # Items the script never reached (timeout or crash) are reported as failed, in order.
        for item in items[len(items_out):]:
            items_out.append(dict(item, ok=False, status="failed",
                                  error="ego lite 작업이 끝나지 않았습니다(시간 초과 또는 중단)."))
        return items_out[:len(items)]
