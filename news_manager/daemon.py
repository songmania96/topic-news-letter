"""One background owner for the shared readers and local research queue."""
from __future__ import annotations
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import traceback

from .registry import Registry, read, write


def _event(event, **details):
    """Keep a process timeline even when no research job was created."""
    value = {"time": dt.datetime.now(dt.timezone.utc).isoformat(), "pid": os.getpid(),
             "event": event, **details}
    try:
        print(json.dumps(value, ensure_ascii=False), flush=True)
    except (OSError, ValueError):
        # Losing the diagnostic stream must not stop an active research worker.
        pass


def _busy(error):
    code = getattr(error, "sqlite_errorcode", None)
    return ((code is not None and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
            or str(error).lower() in ("database is locked", "database table is locked"))


def ensure(engine_root, manager_root):
    directory = Path(manager_root) / "manager_data"
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "daemon.sqlite3", timeout=0)
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            return  # Another daemon owns the lifetime lease.
        raise
    finally:
        connection.close()
    with (directory / "daemon.log").open("ab") as log:
        subprocess.Popen([sys.executable, "-X", "utf8", str(Path(engine_root) / "manager.py"),
                          "--daemon", "--manager-root", str(manager_root)], cwd=engine_root,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def run(engine_root, manager_root, stop_event=None, on_ready=None):
    from . import runner, mobile
    registry = Registry(engine_root, manager_root)
    registry.directory.mkdir(parents=True, exist_ok=True)
    lease = sqlite3.connect(registry.directory / "daemon.sqlite3", timeout=0)
    try:
        lease.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        lease.close()
        if _busy(exc):
            _event("daemon_duplicate_exit")
            return
        raise
    stop_event = stop_event or threading.Event()
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    worker = None
    heartbeat_failures = 0
    ready_reported = False
    stop_reason = "stop_requested"

    def start_worker():
        def work():
            _event("worker_start")
            try:
                runner.run_loop(registry.records, engine_root, manager_root, stop_event=stop_event)
            except BaseException as exc:
                _event("worker_exception", exception=type(exc).__name__, message=str(exc),
                       traceback=traceback.format_exc())
            finally:
                _event("worker_exit", stop_requested=stop_event.is_set())

        thread = threading.Thread(target=work, name="news-manager-worker", daemon=True)
        thread.start()
        return thread

    def heartbeat(worker_alive):
        nonlocal heartbeat_failures, ready_reported
        try:
            write(registry.directory / "heartbeat.json", {
                "time": dt.datetime.now(dt.timezone.utc).isoformat(), "pid": os.getpid(),
                "started_at": started_at, "worker_alive": worker_alive})
        except OSError as exc:
            heartbeat_failures += 1
            if heartbeat_failures == 1 or heartbeat_failures % 12 == 0:
                _event("heartbeat_error", exception=type(exc).__name__, message=str(exc),
                       consecutive_failures=heartbeat_failures)
        else:
            if heartbeat_failures:
                _event("heartbeat_recovered", consecutive_failures=heartbeat_failures)
                heartbeat_failures = 0
            if worker_alive and on_ready is not None and not ready_reported:
                try:
                    on_ready()
                except Exception as exc:
                    _event('daemon_ready_callback_error', exception=type(exc).__name__, message=str(exc))
                else:
                    ready_reported = True

    try:
        _event("daemon_start", started_at=started_at)
        mobile.adopt_primary(registry)
        worker = start_worker()
        last_readers = 0
        while not stop_event.is_set():
            if not worker.is_alive():
                # The old thread must have exited before a replacement can run.
                # runner's OS-held worker lock also protects unfinished processes.
                worker.join()
                _event("worker_restart")
                worker = start_worker()
            heartbeat(worker.is_alive())
            if time.monotonic() - last_readers > 30:
                try:
                    records = registry.records()
                except Exception as exc:
                    _event("reader_registry_error", exception=type(exc).__name__, message=str(exc))
                    records = []
                for record in records:
                    try:
                        if record.get("state", "active") != "active" or record.get("lifecycle_error"):
                            # The primary PC reader is also the recovery console.
                            if record.get("primary"):
                                mobile.start_reader(record, engine_root, manager_root)
                            continue
                        mobile.start_reader(record, engine_root, manager_root)
                        if record.get("mobile_enabled") and record.get("mobile_host"):
                            mobile.start_reader(record, engine_root, manager_root, mobile=True)
                    except Exception as exc:
                        _event("reader_error", library_id=record.get("id"),
                               exception=type(exc).__name__, message=str(exc))
                last_readers = time.monotonic()
            time.sleep(5)
    except BaseException as exc:
        stop_reason = type(exc).__name__
        _event("daemon_exception", exception=type(exc).__name__, message=str(exc),
               traceback=traceback.format_exc())
        raise
    finally:
        stop_event.set()
        try:
            if worker is not None:
                # Do not hold up an app update for a whole research job. An active
                # worker retains its separate OS lock until process termination.
                worker.join(timeout=2)
            heartbeat(False)
            _event("daemon_stop", reason=stop_reason,
                   worker_alive=worker is not None and worker.is_alive())
        finally:
            lease.close()


def alive(manager_root):
    try:
        value = read(Path(manager_root) / "manager_data/heartbeat.json", {})
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(value["time"])
        return 0 <= age.total_seconds() < 75 and value.get("worker_alive") is True
    except (OSError, ValueError, KeyError, TypeError):
        return False
