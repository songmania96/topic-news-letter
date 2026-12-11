"""Exact, per-library private Serve routes. Never resets unrelated routes."""
from __future__ import annotations
from contextlib import contextmanager
from http.client import HTTPException
import hashlib
import json
import os
from pathlib import Path
import subprocess
import secrets
import sqlite3
import sys
import threading
import time
import urllib.request
from .registry import Registry, read, write


def _run(*arguments):
    program = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale/tailscale.exe"
    if not program.is_file():
        raise RuntimeError("PC에 설치된 Tailscale을 찾지 못했습니다. 설치와 로그인 후 다시 시도하세요.")
    result = subprocess.run([str(program), *arguments], capture_output=True, text=True, encoding="utf-8",
                            timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("Tailscale 설정을 확인하거나 변경하지 못했습니다. PC의 연결·실행 계정을 확인하세요.")
    return result.stdout


def serve_state():
    return json.loads(_run("serve", "status", "--json"))


def identity():
    data = json.loads(_run("status", "--json"))
    host = data.get("Self", {}).get("DNSName", "").rstrip(".").lower()
    if data.get("BackendState") != "Running" or not host.endswith(".ts.net"):
        raise RuntimeError("PC의 Tailscale을 먼저 연결하세요.")
    return host


def authority(host, port):
    return host if port == 443 else f"{host}:{port}"


def route(state, host, port):
    return state.get("Web", {}).get(f"{host}:{port}", {}).get("Handlers", {}).get("/", {}).get("Proxy")


def is_private(state, host, port):
    return state.get("AllowFunnel", {}).get(f"{host}:{port}") is not True


def used_https():
    try:
        return [int(p) for p in serve_state().get("TCP", {})]
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        # Existing configuration could not be inspected. Do not guess a free external port.
        raise RuntimeError("모바일 접속 번호 확인을 위해 PC의 Tailscale 연결 상태를 확인하세요.")


def archive_identifier(root, data):
    from library_identity import archive_identifier as identifier
    return identifier(root, data)


def reader_matches(record, mobile=False):
    root = Path(record["root"])
    config = read(root / "config.json", {})
    data = (root / config.get("data_dir", "newsletters")).resolve()
    network = record["network"]
    port = network["mobile_port" if mobile else "desktop_port"]
    headers = {"Host": authority(record["mobile_host"], network["https_port"])} if mobile else {}
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/config", headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(request, timeout=1) as response:
            state = json.loads(response.read(100_000))
        return (state.get("archive_id") == archive_identifier(root, data)
                and state.get("read_only") is mobile
                and (not mobile or state.get("https_port") == network["https_port"]))
    except (OSError, ValueError, TypeError, HTTPException):
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def start_reader(record, engine_root, manager_root, mobile=False):
    registry = Registry(engine_root, manager_root)
    with registry.operation_lock(record["id"]):
        current = registry.get(record["id"])
        if not current or Path(current["root"]).resolve() != Path(record["root"]).resolve():
            raise ValueError("보관함 위치가 바뀌어 서버를 시작하지 않았습니다.")
        if ((current.get("state", "active") != "active" or current.get("lifecycle_error") or current.get("lifecycle_pending"))
                and not (current.get("primary") and not mobile)):
            raise ValueError("중지 또는 휴지통 상태의 보관함은 먼저 재개하세요.")
        # The child acquires this same operation lock before binding its socket.
        # Release it before waiting for readiness to avoid a parent/child deadlock.
        record = dict(current, mobile_host=record.get("mobile_host", current.get("mobile_host", "")))
    directory = Path(manager_root) / "manager_data"
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "reader-start.sqlite3", timeout=30)
    try:
        connection.execute("BEGIN IMMEDIATE")
        return _start_reader(record, engine_root, manager_root, mobile)
    finally:
        connection.close()


def _start_reader(record, engine_root, manager_root, mobile=False):
    if reader_matches(record, mobile):
        return
    from launcher import port_available
    network = record["network"]
    port = network["mobile_port" if mobile else "desktop_port"]
    if not port_available(port):
        raise RuntimeError(f"접속 번호 {port}를 다른 프로그램이 사용하고 있습니다. 기존 서버를 덮어쓰지 않았습니다.")
    root = Path(record["root"])
    log_dir = Path(manager_root) / "manager_data/logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-X", "utf8", "-u", str(Path(engine_root) / "app.py"),
               "--library-root", str(root), "--manager-root", str(manager_root), "--port", str(port), "--no-browser"]
    if mobile:
        command += ["--read-only", "--allowed-host", record["mobile_host"], "--https-port", str(network["https_port"])]
    with (log_dir / f"{record['id']}-{'mobile' if mobile else 'desktop'}.log").open("ab") as log:
        child = subprocess.Popen(command, cwd=engine_root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(70):
        if reader_matches(record, mobile):
            threading.Thread(target=child.wait, daemon=True).start()
            return
        if child.poll() is not None:
            raise RuntimeError("보관함 서버를 시작하지 못했습니다. 관리 기록의 실행 로그를 확인하세요.")
        time.sleep(.15)
    child.terminate()
    child.wait(timeout=5)
    raise RuntimeError("보관함 서버의 준비 응답을 확인하지 못했습니다.")


def set_enabled(registry, record, enabled):
    registry.directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(registry.directory / "mobile-settings.sqlite3", timeout=30)
    try:
        connection.execute("BEGIN IMMEDIATE")
        return _set_enabled(registry, record, enabled)
    finally:
        connection.close()


def _set_enabled(registry, record, enabled):
    if type(enabled) is not bool:
        raise ValueError("모바일 연결은 O 또는 X로 선택하세요.")
    current_record = registry.get(record["id"])
    if (not current_record or current_record.get("state", "active") != "active"
            or current_record.get("lifecycle_pending") or current_record.get("lifecycle_error")):
        raise ValueError("중지 또는 휴지통 상태의 보관함은 먼저 재개하세요.")
    record = current_record
    host = identity()
    port = record["network"]["https_port"]
    target = f"http://127.0.0.1:{record['network']['mobile_port']}"
    before = serve_state()
    if not is_private(before, host, port):
        raise RuntimeError("이 주소에 공개 Funnel 연결이 있어 비공개 모바일 주소로 사용하지 않았습니다. 기존 설정을 확인하세요.")
    current = route(before, host, port)
    # Never adopt an unrelated web route or an occupied non-HTTP Serve port.
    if current not in {None, target} or (str(port) in before.get("TCP", {}) and current is None):
        raise RuntimeError("이 모바일 번호에는 다른 연결이 있습니다. 기존 연결은 변경하지 않았습니다.")
    record = dict(record, mobile_host=host)
    if enabled:
        start_reader(record, registry.engine_root, registry.manager_root, mobile=True)
    with registry.operation_lock(record["id"]):
        fresh = registry.get(record["id"])
        if (not fresh or fresh.get("state", "active") != "active" or fresh.get("lifecycle_pending")
                or fresh.get("lifecycle_error")):
            raise ValueError("보관함이 중지되어 모바일 연결을 변경하지 않았습니다.")
        # Reinspect while serialized with stop/move; pre-start snapshots expire.
        before = serve_state()
        current = route(before, host, port)
        if (not is_private(before, host, port) or current not in {None, target}
                or (str(port) in before.get("TCP", {}) and current is None)):
            raise RuntimeError("모바일 번호의 기존 연결이 바뀌어 변경하지 않았습니다.")
        if enabled:
            if current != target:
                _run("serve", "--bg", f"--https={port}", target)
            after = serve_state()
            if route(after, host, port) != target or not is_private(after, host, port) or not reader_matches(record, True):
                raise RuntimeError("모바일 연결 완료를 확인하지 못했습니다. 실제 설정을 확인하세요.")
        elif current == target:
            _disconnect_route(record, before=before)
        return registry.update(record["id"], mobile_host=host, mobile_enabled=enabled,
                               mobile_status="연결됨" if enabled else "연결 안 됨")


def adopt_primary(registry):
    record = registry.ensure_primary()
    if record.get("starter") or record.get("state", "active") != "active":
        return
    try:
        host = identity()
        expected = f"http://127.0.0.1:{record['network']['mobile_port']}"
        state = serve_state()
        connected = (route(state, host, record["network"]["https_port"]) == expected
                     and is_private(state, host, record["network"]["https_port"]))
        if not record.get("mobile_host"):
            registry.update(record["id"], mobile_host=host, mobile_enabled=connected,
                            mobile_status="연결됨" if connected else "연결 안 됨")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        pass  # Reading the PC library must work even when Tailscale is offline.


def _disconnect_route(record, before=None):
    """Remove only the exact private route, preserving every unrelated handler."""
    host = record.get("mobile_host")
    if not host:
        if record.get("mobile_enabled"):
            raise RuntimeError("모바일 연결의 소유 주소를 확인하지 못했습니다. PC에서 연결을 확인하세요.")
        return
    port = record["network"]["https_port"]
    target = f"http://127.0.0.1:{record['network']['mobile_port']}"
    state = serve_state() if before is None else before
    current = route(state, host, port)
    if current is None:
        return
    if current != target:
        raise RuntimeError("모바일 번호를 다른 연결이 사용합니다. 기존 연결을 변경하지 않았습니다.")
    handlers = state["Web"][f"{host}:{port}"].get("Handlers", {})
    if not is_private(state, host, port) or set(handlers) != {"/"}:
        raise RuntimeError("같은 HTTPS 번호의 다른 경로 또는 공개 연결을 자동 해제하지 않았습니다.")
    _run("serve", f"--https={port}", "off")
    if route(serve_state(), host, port) is not None:
        raise RuntimeError("모바일 연결 해제를 확인하지 못했습니다.")


def runtime_path(registry, identifier, port):
    return registry.directory / "readers" / f"{identifier}-{int(port)}.json"


def _process_exited(pid):
    """Read a recorded process lifetime; never send termination signals."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
        if not handle:
            return ctypes.get_last_error() == 87  # An absent PID, not access denied.
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # POSIX existence probe, not a terminating signal.
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _process_identity(pid):
    """(image name in lower case, start time in epoch seconds) of a live process; None for what cannot be read."""
    name = started = None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", wintypes.WCHAR * 260)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        kernel.Process32FirstW.restype = kernel.Process32NextW.restype = wintypes.BOOL
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)  # the process list; needs no access to them
        if snapshot and snapshot != wintypes.HANDLE(-1).value:
            try:
                entry = Entry()
                entry.dwSize = ctypes.sizeof(Entry)
                more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
                while more:
                    if entry.th32ProcessID == pid:
                        name = entry.szExeFile.lower()
                        break
                    more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
            finally:
                kernel.CloseHandle(snapshot)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                if kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
                    ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                    started = ticks / 10_000_000 - 11_644_473_600  # 100 ns units since 1601 -> epoch seconds
            finally:
                kernel.CloseHandle(handle)
    else:
        try:
            started = os.stat(f"/proc/{pid}").st_mtime  # Linux; elsewhere it stays unknown
        except OSError:
            pass
    return name, started


def _previous_reader_running(prior_path, prior):
    """True while the reader that wrote this record may still be finishing its work. After a reboot or a
    forced stop the record stays and its process number is handed to some other program, so a live process
    counts only when it can be that reader: the same interpreter, started before the record was written."""
    pid = prior.get("pid")
    if _process_exited(pid):
        return False
    name, started = _process_identity(pid)
    expected = prior.get("exe")
    if name is not None and (name != expected if isinstance(expected, str) and expected else not name.startswith("py")):
        return False
    try:
        written = Path(prior_path).stat().st_mtime
    except OSError:
        return True
    return started is None or started <= written + 2


@contextmanager
def reader_startup(engine_root, manager_root, root, data_dir, port, mobile):
    """Serialize binding and registration against stop/move, even for direct app.py."""
    registry = Registry(engine_root, manager_root)
    managed = read(Path(manager_root) / "config.json", {}).get("manager", {}).get("enabled") is True
    if managed and Path(root).resolve() == Path(engine_root).resolve():
        registry.ensure_primary()
    record = registry.for_root(root)
    if record is None:
        if (Path(root) / "library.json").exists() or (managed and Path(root).resolve() != Path(engine_root).resolve()):
            raise ValueError("공통 관리 목록에서 이 보관함 위치를 확인하지 못했습니다.")
        yield None
        return
    with registry.operation_lock(record["id"]):
        record = registry.get(record["id"])
        if (not record or Path(record["root"]).resolve() != Path(root).resolve()
                or ((record.get("state", "active") != "active" or record.get("lifecycle_error") or record.get("lifecycle_pending"))
                    and not (record.get("primary") and not mobile))):
            raise ValueError("보관함이 중지되었거나 위치가 바뀌었습니다. 기본 관리 화면에서 재개하세요.")
        actual = (Path(root) / read(Path(root) / "config.json", {}).get("data_dir", "newsletters")).resolve()
        if actual != Path(data_dir).resolve():
            raise ValueError("관리 보관함의 지정 데이터 폴더와 다른 서버를 시작하지 않았습니다.")
        prior_path = runtime_path(registry, record["id"], port)
        if prior_path.exists():
            prior = read(prior_path, {})
            if _previous_reader_running(prior_path, prior):
                raise ValueError("이전 서버가 작업을 마치는 중입니다. 종료 확인 후 재개하세요.")
            prior_path.unlink()
        info = dict(id=record["id"], root=str(Path(root).resolve()), port=port, read_only=mobile,
                    archive_id=archive_identifier(Path(root), actual), pid=os.getpid(),
                    exe=Path(sys.executable).name.lower(), nonce=secrets.token_urlsafe(32))
        yield (registry, record, info)


def register_reader(registration):
    if registration:
        registry, record, info = registration
        write(runtime_path(registry, record["id"], info["port"]), info)


def unregister_reader(registration):
    if registration:
        registry, record, info = registration
        path = runtime_path(registry, record["id"], info["port"])
        if read(path, {}).get("nonce") == info["nonce"]:
            path.unlink(missing_ok=True)


def watch_reader(registration, server, done):
    if not registration:
        return
    registry, original, info = registration
    while not done.wait(1):
        try:
            current = registry.get(original["id"])
            should_stop = (not current or Path(current["root"]).resolve() != Path(info["root"])
                           or ((current.get("state", "active") != "active" or current.get("lifecycle_pending")
                                or current.get("lifecycle_error"))
                               and not (current.get("primary") and not info["read_only"])))
            if should_stop:
                server.shutdown()
                return
        except (OSError, ValueError, TypeError):
            # Fail closed if management identity is unreadable.
            server.shutdown()
            return


def _runtime_records(registry, record):
    found = {}
    for path in (registry.directory / "readers").glob(record["id"] + "-*.json"):
        value = read(path, {})
        if (value.get("id") != record["id"] or Path(value.get("root", "")).resolve() != Path(record["root"]).resolve()
                or type(value.get("port")) is not int or not 1 <= value["port"] <= 65535):
            raise RuntimeError("서버 실행 기록의 보관함 위치가 일치하지 않아 중단했습니다.")
        found[value["port"]] = (path, value)
    for mobile, key in ((False, "desktop_port"), (True, "mobile_port")):
        if record.get("primary") and not mobile:
            continue
        port = record["network"][key]
        found.setdefault(port, (runtime_path(registry, record["id"], port), dict(port=port, read_only=mobile)))
    return [(path, info) for path, info in found.values() if not (record.get("primary") and not info.get("read_only"))]


def _wait_reader_stopped(path, info, timeout=12):
    """Observe shutdown without sending control to an unverified listener."""
    from launcher import port_available
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_available(info["port"]):
            if info.get("pid") and _process_exited(info["pid"]):
                path.unlink(missing_ok=True)
                return True
            if not path.exists() and not info.get("pid"):
                return True
        time.sleep(.1)
    return False


def _stop_reader(registry, record, path, info):
    from launcher import port_available
    port = info["port"]
    if port_available(port):
        if not _wait_reader_stopped(path, info):
            raise RuntimeError("서버의 남은 작업 또는 이전 실행 기록을 확인해야 합니다. 재개 후 중지를 다시 시도하세요.")
        return
    probe = dict(record, network=dict(record["network"]))
    probe["network"]["mobile_port" if info["read_only"] else "desktop_port"] = port
    if not reader_matches(probe, info["read_only"]):
        # Setting stopped wakes the reader's lifetime watcher. It may stop
        # answering between the port probe and identity request. Observe the
        # recorded process drain; never send its nonce to this unverified port.
        if info.get("nonce") and info.get("pid") and _wait_reader_stopped(path, info):
            return
        raise RuntimeError(f"접속 번호 {port}의 서버가 이 보관함과 일치하지 않습니다. 다른 서버는 종료하지 않았습니다.")
    if not info.get("nonce") or not info.get("archive_id"):
        raise RuntimeError(f"접속 번호 {port}는 이전 버전 서버입니다. 해당 실행 창을 닫은 뒤 중지를 다시 누르세요.")
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/runtime/stop", data=b"{}", method="POST",
        headers={"Content-Type": "application/json", "X-Reader-Control": info["nonce"],
                 "X-Archive-Id": info["archive_id"]})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(request, timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("서버 종료 요청이 승인되지 않았습니다.")
    except OSError as exc:
        if _wait_reader_stopped(path, info):
            return
        raise RuntimeError("서버 종료 요청을 확인하지 못했습니다. 실행 창을 확인하세요.") from exc
    if _wait_reader_stopped(path, info):
        return
    raise RuntimeError("서버가 아직 작업을 마치고 있습니다. 잠시 뒤 중지를 다시 누르세요.")


def assert_quiescent(registry, record):
    """Caller holds operation_lock. Never kill a PID or an unrelated listener."""
    from .runner import assert_not_running
    from launcher import port_available
    assert_not_running(record["id"], registry.manager_root)
    if record.get("state", "active") not in {"stopped", "trashed"} or record.get("lifecycle_error"):
        raise ValueError("보관함 중지가 확인된 뒤 이동하거나 휴지통으로 보낼 수 있습니다.")
    for path, info in _runtime_records(registry, record):
        if not port_available(info["port"]) or path.exists():
            raise ValueError("보관함 서버가 아직 실행 중입니다. 중지 완료 후 다시 시도하세요.")


def stop_record(registry, identifier):
    from .runner import cancel_pending
    with registry.operation_lock(identifier):
        record = registry.get(identifier)
        if not record or record.get("state", "active") == "trashed":
            raise ValueError("휴지통의 보관함은 먼저 복원하세요.")
        if record.get("lifecycle_pending"):
            raise ValueError("이전 폴더 작업의 복구 확인이 필요합니다. 재개하지 않았습니다.")
        cancel_pending(identifier, registry.manager_root)
        record = registry.update(identifier, state="stopped", lifecycle_error="",
            runtime_starting=False, resume_nonce="",
            mobile_resume_enabled=record.get("mobile_enabled") is True or record.get("mobile_resume_enabled") is True)
        try:
            _disconnect_route(record)
            record = registry.update(identifier, mobile_enabled=False, mobile_status="중지됨")
            for path, info in _runtime_records(registry, record):
                _stop_reader(registry, record, path, info)
            assert_quiescent(registry, record)
            return record
        except Exception as exc:
            registry.update(identifier, lifecycle_error=str(exc)[:1000], mobile_status="중지 확인 필요")
            raise


def resume_record(registry, identifier):
    nonce = secrets.token_hex(16)
    with registry.operation_lock(identifier):
        record = registry.get(identifier)
        if not record or record.get("state", "active") == "trashed":
            raise ValueError("휴지통의 보관함은 먼저 복원하세요.")
        if record.get("lifecycle_pending"):
            raise ValueError("이전 폴더 작업의 복구 확인이 필요합니다. 재개하지 않았습니다.")
        if not Path(record["root"]).is_dir():
            raise ValueError("보관함 폴더가 없습니다. 위치를 확인하세요.")
        desired_mobile = record.get("mobile_resume_enabled", record.get("mobile_enabled", False)) is True
        record = registry.update(identifier, state="active", lifecycle_error="", runtime_starting=True, resume_nonce=nonce)
    try:
        start_reader(record, registry.engine_root, registry.manager_root)
        if desired_mobile:
            record = set_enabled(registry, record, True)
        with registry.operation_lock(identifier):
            current = registry.get(identifier)
            if not current or current.get("resume_nonce") != nonce or current.get("state") != "active":
                raise ValueError("재개 중 보관함 상태가 바뀌었습니다. 관리 화면을 확인하세요.")
            return registry.update(identifier, mobile_resume_enabled=False, runtime_starting=False, resume_nonce="")
    except Exception as exc:
        with registry.operation_lock(identifier):
            current = registry.get(identifier)
            if current and current.get("resume_nonce") == nonce:
                registry.update(identifier, state="stopped", runtime_starting=False, resume_nonce="",
                                lifecycle_error=str(exc)[:1000])
                try:
                    _disconnect_route(current)
                    registry.update(identifier, mobile_enabled=False, mobile_status="중지됨")
                    for path, info in _runtime_records(registry, current):
                        _stop_reader(registry, current, path, info)
                except Exception as cleanup:
                    registry.update(identifier, lifecycle_error=f"{exc}; {cleanup}"[:1000], mobile_status="중지 확인 필요")
        raise
