"""Start the local reader and keep actionable errors in a UTF-8 log."""
from __future__ import annotations

import argparse
from contextlib import closing
import datetime as dt
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
import webbrowser

ENGINE_ROOT = Path(__file__).resolve().parent
ROOT = ENGINE_ROOT
# The Windows shortcut uses isolated Python; only import the shared installation.
sys.path.insert(0, str(ENGINE_ROOT))
DESKTOP_PORTS = (8765, *range(8767, 8776))  # 8766 is the separate mobile listener.


class LocalOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Other listeners on a candidate port cannot redirect the probe.


def read_config(root: Path | None = None) -> dict:
    root = ROOT if root is None else root
    config_path = root / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError("config.json은 설정 객체여야 합니다.")
    return config


def validate_port(value, label: str = "포트") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError(f"{label}는 1~65535 범위의 정수여야 합니다.")
    return value


def network_ports(root: Path | None = None) -> dict:
    root = ROOT if root is None else root
    network = read_config(root).get("network", {})
    if not isinstance(network, dict):
        raise ValueError("config.json의 network는 설정 객체여야 합니다.")
    ports = {"desktop_port": None, "mobile_port": 8766, "https_port": 443}
    for name in ports:
        if name in network:
            ports[name] = validate_port(network[name], "network." + name)
    if ports["desktop_port"] == ports["mobile_port"]:
        raise ValueError("데스크톱 포트와 모바일 포트는 서로 달라야 합니다.")
    return ports


def archive_path(root: Path | None = None) -> Path:
    root = ROOT if root is None else root
    config = read_config(root)
    configured = config.get("data_dir", "newsletters")
    if not isinstance(configured, str) or not configured.strip():
        raise ValueError("config.json의 data_dir는 비어 있지 않은 폴더 경로여야 합니다.")
    path = Path(configured).expanduser()
    return (path if path.is_absolute() else root / path).resolve()


def archive_id(data_dir: Path, root: Path | None = None) -> str:
    root = ROOT if root is None else root
    from library_identity import archive_identifier
    return archive_identifier(root, data_dir)


def same_archive(url: str, data_dir: Path, root: Path | None = None) -> bool:
    """Never reuse a different application's server merely because a port is open."""
    root = ROOT if root is None else root
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalOnlyRedirect)
    try:
        with opener.open(url + "/api/config", timeout=0.5) as response:
            config = json.loads(response.read(65536).decode("utf-8"))
        if (config.get("application") != "research-news" or config.get("read_only", False) is not False
                or config.get("allowed_host") is not None):
            return False
        if "archive_id" in config:
            return config["archive_id"] == archive_id(data_dir, root)
        # Keep compatibility with a desktop reader started before this update.
        return (Path(config.get("project_root", "")) == root.resolve()
                and Path(config.get("data_dir", "")) == data_dir.resolve())
    except (OSError, ValueError, TypeError, AttributeError, HTTPException):
        return False


def port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def stop_child(child) -> None:
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def manager_enabled(engine_root: Path | None = None) -> bool:
    engine_root = ENGINE_ROOT if engine_root is None else engine_root
    settings = read_config(engine_root).get("manager")
    return (isinstance(settings, dict) and settings.get("enabled") is True
            and (engine_root / "manager.py").is_file())


def ensure_manager(data_dir: Path) -> None:
    """Start the opted-in shared manager only for this configured live library."""
    if manager_enabled() and data_dir.resolve() == archive_path(ROOT):
        from news_manager.daemon import ensure
        ensure(ENGINE_ROOT, ENGINE_ROOT)


def check_managed_launch(root, *, mobile=False):
    if not manager_enabled(ENGINE_ROOT):
        return
    from news_manager.registry import Registry
    registry = Registry(ENGINE_ROOT, ENGINE_ROOT)
    if Path(root).resolve() == ENGINE_ROOT:
        registry.ensure_primary()
    record = registry.for_root(root)
    if not record:
        raise ValueError("공통 관리 목록에서 이 보관함 위치를 확인하지 못했습니다.")
    with registry.operation_lock(record["id"]):
        current = registry.get(record["id"])
        if ((current.get("state", "active") != "active" or current.get("lifecycle_pending")
             or current.get("lifecycle_error")) and not (current.get("primary") and not mobile)):
            raise ValueError("보관함이 중지되어 있습니다. 기본 관리 화면에서 재개하세요.")


def _last_error(log) -> str:
    """The reader's own last error line in the launcher log, so the window shows the reason as well."""
    try:
        log.flush()
        lines = Path(log.name).read_text(encoding="utf-8", errors="replace").splitlines()
    except (AttributeError, OSError, TypeError, ValueError):
        return ""
    return next((line.strip() for line in reversed(lines[-40:]) if line.startswith("오류:")), "")


def start_or_reuse(ports, data_dir, log):
    available = []
    for port in ports:
        url = f"http://127.0.0.1:{port}"
        if port_available(port):
            available.append(port)
        elif same_archive(url, data_dir, ROOT):
            log.write("Reused the same project and archive already running.\n")
            return url, None
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    for port in available:
        url = f"http://127.0.0.1:{port}"
        command = [sys.executable, "-u", str(ENGINE_ROOT / "app.py"),
                   "--library-root", str(ROOT), "--manager-root", str(ENGINE_ROOT),
                   "--no-browser", "--port", str(port)]
        child = subprocess.Popen(command, cwd=ENGINE_ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
        log.write(f"Launcher PID: {os.getpid()}; reader PID: {child.pid}; port: {port}\n")
        log.flush()
        try:
            deadline = time.monotonic() + 15
            while child.poll() is None:
                if same_archive(url, data_dir, ROOT):
                    return url, child
                if time.monotonic() >= deadline:
                    raise RuntimeError("보관함 서버의 응답을 15초 안에 확인하지 못했습니다.")
                time.sleep(0.15)
            # A different project can bind between the port probe and app.py.
            if same_archive(url, data_dir, ROOT):
                return url, None
            if port_available(port):
                reason = _last_error(log)
                raise RuntimeError(f"보관함 서버를 시작하지 못했습니다. 종료 코드: {child.returncode}"
                                   + (f"\n{reason}" if reason else ""))
        except BaseException:
            stop_child(child)
            raise
    port_list = ", ".join(str(port) for port in ports)
    raise RuntimeError(f"데스크톱 보관함 포트를 사용할 수 없습니다 ({port_list}). --port로 다른 포트를 지정하세요.")


def open_reader(url: str, no_browser: bool) -> None:
    print("뉴스 보관함: " + url, flush=True)
    if not no_browser and not webbrowser.open(url):
        print("브라우저가 자동으로 열리지 않았습니다. 위 주소를 브라우저에 입력하세요.", flush=True)


def run(args: argparse.Namespace, log, log_path: Path) -> int:
    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10 이상이 필요합니다.")
    if not (ENGINE_ROOT / "app.py").is_file():
        raise FileNotFoundError("app.py가 없습니다. 프로그램 폴더 전체를 먼저 압축 해제하세요.")
    if not args.check and ROOT.resolve() == ENGINE_ROOT.resolve():
        from starter_runtime import prepare_starter
        prepare_starter(ROOT, desktop_port=args.port)
    configured = network_ports(ROOT)
    selected_port = configured["desktop_port"] if args.port is None else validate_port(args.port)
    if selected_port == configured["mobile_port"]:
        raise ValueError("데스크톱 포트는 network.mobile_port와 달라야 합니다.")
    data_dir = archive_path(ROOT)
    log.write(f"Python: {sys.version}\nExecutable: {sys.executable}\nProject: {ROOT}\nArchive: {data_dir}\n")
    log.flush()
    if args.check:
        print(f"READY: Python {sys.version_info.major}.{sys.version_info.minor}; {data_dir}", flush=True)
        return 0
    ports = (selected_port,) if selected_port is not None else tuple(
        port for port in DESKTOP_PORTS if port != configured["mobile_port"])
    managed = manager_enabled()
    check_managed_launch(ROOT)
    child = None
    try:
        # Serialize startup within this copy. SQLite releases the short lock
        # when the process exits, including after an interrupted double-click.
        with closing(sqlite3.connect(log_path.parent / ".desktop-launch.sqlite3", timeout=30)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            url, child = start_or_reuse(ports, data_dir, log)
        ensure_manager(data_dir)
        open_reader(url, args.no_browser)
        if managed:
            print("공통 관리 프로그램이 백그라운드에서 보관함과 예약을 담당합니다.", flush=True)
            print("브라우저나 이 실행 창을 닫아도 관리 프로그램은 계속 작동합니다. 예약을 멈추려면 화면에서 예약을 끄세요.", flush=True)
            print("재부팅 후 바로 읽으려면 실행_Windows.bat를 여세요. 자동 복구를 등록했다면 홈의 예약 날짜·시각에만 작동합니다.", flush=True)
        if child is None:
            return 0
        print("이 실행 창만 닫기: Ctrl+C (관리 프로그램은 유지됩니다)." if managed else
              "이 창을 켜 두면 보관함을 읽을 수 있습니다. 종료: Ctrl+C", flush=True)
        print("오류 기록: " + str(log_path), flush=True)
        code = child.wait()
        if code and not same_archive(url, data_dir, ROOT):
            raise RuntimeError(f"보관함 서버가 종료됐습니다. 종료 코드: {code}")
        return 0
    except KeyboardInterrupt:
        print("\n이 실행 창을 닫습니다. 백그라운드 관리 프로그램과 저장된 뉴스는 유지됩니다." if managed else
              "\n보관함을 종료합니다. 저장된 뉴스는 유지됩니다.", flush=True)
        return 0
    finally:
        stop_child(child)


def main() -> int:
    global ROOT
    os.chdir(ENGINE_ROOT)
    parser = argparse.ArgumentParser(description="뉴스 보관함 실행 및 오류 기록")
    parser.add_argument("--library-root", type=Path, help="공통 프로그램으로 열 독립 뉴스 보관함 폴더")
    parser.add_argument("--port", type=int, help="이 포트만 사용 (network.desktop_port보다 우선; 둘 다 없으면 자동 선택)")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--check", action="store_true", help="서버를 열지 않고 실행 환경 확인")
    args = parser.parse_args()
    if args.library_root is not None:
        ROOT = args.library_root.expanduser().resolve()
    if not ROOT.is_dir():
        print("선택한 뉴스 보관함 폴더가 없습니다.", file=sys.stderr, flush=True)
        return 1
    # A launcher may outlive its reader. Its open log must not pin a movable library.
    log_root = ENGINE_ROOT / "manager_data/logs" if manager_enabled() else ROOT / "logs"
    log_path = log_root / ("launcher-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".log")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            try:
                return run(args, log, log_path)
            except Exception as error:
                traceback.print_exc(file=log)
                print("실행 오류: " + str(error), file=sys.stderr, flush=True)
                print("오류 기록: " + str(log_path), file=sys.stderr, flush=True)
                return 1
    except OSError as error:
        print("실행 기록을 저장할 수 없습니다: " + str(error), file=sys.stderr, flush=True)
        print("프로그램 폴더에 파일을 저장할 수 있는지 확인하세요.", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
