"""Start the private read-only reader without changing Tailscale settings."""
from __future__ import annotations

import argparse
from contextlib import closing
import datetime as dt
from http.client import HTTPException
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.request

ENGINE_ROOT = Path(__file__).resolve().parent
ROOT = ENGINE_ROOT
# The Windows launcher uses Python's isolated mode; import only this local app.
sys.path.insert(0, str(ENGINE_ROOT))
import app
import launcher

def tailscale_executable() -> str:
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        installed = Path(program_files) / "Tailscale" / "tailscale.exe"
        if installed.is_file():
            return str(installed)
    found = shutil.which("tailscale")
    if found:
        return found
    raise FileNotFoundError("Tailscale을 찾지 못했습니다. PC에 Tailscale을 설치하고 연결한 뒤 다시 실행하세요.")


def tailscale_hostname(executable: str) -> str:
    result = subprocess.run(
        [executable, "status", "--json"], capture_output=True, text=True,
        encoding="utf-8", timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError("Tailscale 상태를 읽지 못했습니다. PC의 Tailscale 앱에서 연결 상태를 확인하세요.")
    try:
        status = json.loads(result.stdout)
    except (ValueError, TypeError) as error:
        raise RuntimeError("Tailscale 상태 응답을 읽지 못했습니다. Tailscale 앱에서 연결 상태를 확인하세요.") from error
    if not isinstance(status, dict) or status.get("BackendState") != "Running":
        raise RuntimeError("Tailscale이 연결되어 있지 않습니다. PC에서 로그인·연결 후 다시 실행하세요.")
    device = status.get("Self")
    hostname = device.get("DNSName") if isinstance(device, dict) else None
    if not isinstance(hostname, str) or not hostname:
        raise RuntimeError("이 PC의 Tailscale DNS 이름이 없습니다. Tailscale 연결과 MagicDNS 설정을 확인하세요.")
    # Tailscale reports an absolute DNS name with one final dot.
    return app.validate_mobile_host(hostname.removesuffix("."), read_only=True)


def https_authority(hostname: str, https_port: int) -> str:
    return hostname if https_port == 443 else f"{hostname}:{https_port}"


def same_mobile_archive(port: int, data_dir: Path, hostname: str, https_port: int) -> bool:
    """Probe locally using the HTTPS authority the mobile listener permits."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), launcher.LocalOnlyRedirect)
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/config",
                                     headers={"Host": https_authority(hostname, https_port)})
    try:
        with opener.open(request, timeout=0.5) as response:
            config = json.loads(response.read(65536).decode("utf-8"))
        return (config.get("application") == "research-news-mobile"
                and config.get("archive_id") == launcher.archive_id(data_dir, ROOT)
                and config.get("read_only") is True
                and config.get("allowed_host") == hostname
                and type(config.get("https_port")) is int
                and config["https_port"] == https_port)
    except (OSError, ValueError, TypeError, AttributeError, HTTPException):
        return False


def start_or_reuse(port: int, data_dir: Path, hostname: str, https_port: int, log, *, background=False):
    if not launcher.port_available(port):
        if same_mobile_archive(port, data_dir, hostname, https_port):
            log.write("Reused the same archive and mobile HTTPS configuration already running.\n")
            return None
        raise RuntimeError(f"모바일 포트 {port}를 다른 서버 또는 다른 설정이 사용하고 있습니다. "
                           "기존 실행 창과 config.json의 network 설정을 확인하세요.")
    command = [sys.executable, "-X", "utf8", "-u", str(ENGINE_ROOT / "app.py"),
               "--library-root", str(ROOT), "--manager-root", str(ENGINE_ROOT),
               "--data-dir", str(data_dir), "--read-only", "--port", str(port),
               "--allowed-host", hostname, "--https-port", str(https_port), "--no-browser"]
    child = subprocess.Popen(command, cwd=ENGINE_ROOT, stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL if background else None,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if background else 0,
                             start_new_session=background and os.name != "nt",
                             env=dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8"))
    log.write(f"Launcher PID: {os.getpid()}; reader PID: {child.pid}; port: {port}\n")
    log.flush()
    try:
        deadline = time.monotonic() + 15
        while child.poll() is None:
            if same_mobile_archive(port, data_dir, hostname, https_port):
                return child
            if time.monotonic() >= deadline:
                raise RuntimeError("모바일 보관함 서버의 응답을 15초 안에 확인하지 못했습니다.")
            time.sleep(0.15)
        if same_mobile_archive(port, data_dir, hostname, https_port):
            return None
        raise RuntimeError(f"모바일 서버를 시작하지 못했습니다(종료 코드 {child.returncode}). "
                           f"포트 {port}와 오류 기록을 확인하세요.")
    except BaseException:
        launcher.stop_child(child)
        raise


def ensure_manager(data_dir: Path) -> None:
    """A mobile-only launch must start the same manager for this actual library."""
    if launcher.manager_enabled(ENGINE_ROOT) and data_dir.resolve() == launcher.archive_path(ROOT):
        from news_manager.daemon import ensure
        ensure(ENGINE_ROOT, ENGINE_ROOT)


def manager_running() -> bool:
    """Require both a recent live-worker heartbeat and an OS-held daemon lease."""
    from news_manager.daemon import alive
    lease = ENGINE_ROOT / "manager_data/daemon.sqlite3"
    if not lease.is_file() or not alive(ENGINE_ROOT):
        return False
    with closing(sqlite3.connect(lease, timeout=0)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            return "locked" in str(error).lower()
        connection.rollback()
    return False


def confirm_managed_reader(port: int, data_dir: Path, hostname: str, https_port: int) -> None:
    """Do not release a new reader until the manager and exact listener are ready."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if manager_running() and same_mobile_archive(port, data_dir, hostname, https_port):
            return
        time.sleep(0.15)
    raise RuntimeError("공통 관리 프로그램과 모바일 서버의 준비를 확인하지 못했습니다. 오류 기록을 확인하세요.")


def run(args: argparse.Namespace, log, log_path: Path) -> int:
    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10 이상이 필요합니다.")
    if not args.check and ROOT.resolve() == ENGINE_ROOT.resolve():
        from starter_runtime import prepare_starter
        prepare_starter(ROOT, mobile_port=getattr(args, "port", None),
                        https_port=getattr(args, "https_port", None))
    app.configure_roots(ROOT, ENGINE_ROOT)
    configured = launcher.network_ports(ROOT)
    port = getattr(args, "port", None)
    port = configured["mobile_port"] if port is None else launcher.validate_port(port)
    if port == configured["desktop_port"]:
        raise ValueError("모바일 포트는 network.desktop_port와 달라야 합니다.")
    https_port = getattr(args, "https_port", None)
    https_port = configured["https_port"] if https_port is None else launcher.validate_port(https_port, "HTTPS 포트")
    data_dir = app.resolve_data_dir()
    if not data_dir.is_dir():
        raise FileNotFoundError("뉴스 보관 폴더가 없습니다. PC의 기본 뉴스 앱에서 보관 폴더를 확인하세요.")
    executable = tailscale_executable()
    hostname = tailscale_hostname(executable)
    authority = https_authority(hostname, https_port)
    log.write(f"Python: {sys.executable}\nArchive: {data_dir}\nTailscale: {executable}\nHost: {authority}\nPort: {port}\n")
    log.flush()
    print("Tailscale 연결 확인: " + hostname, flush=True)
    print("이 실행기는 Tailscale 로그인·Serve·네트워크 설정을 변경하지 않습니다.", flush=True)
    if args.check:
        print("READY: 실행 환경 확인 완료. 서버는 열지 않았으며 휴대폰 연결·Serve 설정은 별도 확인이 필요합니다.", flush=True)
        return 0
    managed = launcher.manager_enabled(ENGINE_ROOT)
    launcher.check_managed_launch(ROOT, mobile=True)
    child = None
    try:
        # A repeated double-click waits for the first launch to become ready.
        # SQLite releases this short lock even if a launcher is interrupted.
        with closing(sqlite3.connect(log_path.parent / ".mobile-launch.sqlite3", timeout=30)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            child = start_or_reuse(port, data_dir, hostname, https_port, log, background=managed)
        ensure_manager(data_dir)
        reused = child is None
        if managed:
            confirm_managed_reader(port, data_dir, hostname, https_port)
            # The hidden reader is registered with the shared manager. It no
            # longer belongs to this launcher's finally block or console.
            child = None
        status = "모바일 서버 상태: 이미 실행 중입니다." if reused else "모바일 서버 상태: 정상적으로 시작됨."
        print(status, flush=True)
        log.write(status + "\n")
        log.flush()
        print("휴대폰 주소: https://" + authority + "/", flush=True)
        print("휴대폰 연결 상태는 홈 하단의 보관함 표에서 확인할 수 있습니다.", flush=True)
        if managed:
            print("공통 관리 프로그램이 백그라운드에서 모바일 보관함과 예약을 담당합니다.", flush=True)
            print("이 확인 창을 닫아도 모바일 서버와 공통 관리 프로그램은 계속 실행됩니다. 예약·모바일 연결은 관리 화면에서 끄세요.", flush=True)
            print("재부팅 후 바로 읽으려면 실행_Windows.bat를 여세요. 자동 복구를 등록했다면 홈의 예약 날짜·시각에만 작동합니다.", flush=True)
            print("실행 기록: " + str(log_path), flush=True)
            return 0
        if child is None:
            print("같은 보관함의 모바일 서버가 이미 실행 중입니다. 서버를 처음 연 기존 실행 창을 계속 사용하세요.", flush=True)
            return 0
        print("공통 관리 프로그램을 사용하지 않는 보관함입니다. 모바일 열람 중에는 이 창을 켜 두세요.", flush=True)
        print("이 창을 닫거나 Ctrl+C를 누르면 이 창에서 시작한 모바일 서버도 종료됩니다.", flush=True)
        print("종료: Ctrl+C · 실행 기록: " + str(log_path), flush=True)
        code = child.wait()
        if code and not same_mobile_archive(port, data_dir, hostname, https_port):
            raise RuntimeError(f"모바일 서버를 시작하거나 유지하지 못했습니다(종료 코드 {code}). "
                               "오류 기록을 확인하세요.")
        return 0
    except KeyboardInterrupt:
        print("\n이번 실행 준비를 취소했습니다. 기존에 실행 중이던 보관함과 저장된 뉴스는 유지됩니다." if managed else
              "\n모바일 읽기 서버를 종료합니다. 저장된 뉴스는 유지됩니다.", flush=True)
        return 0
    finally:
        launcher.stop_child(child)


def wait_for_confirmation(args: argparse.Namespace, code: int) -> int:
    """Only a double-click console waits; checks and redirected runs never do."""
    if (code or not getattr(args, "wait_on_exit", False) or args.check
            or not sys.stdin.isatty() or not sys.stdout.isatty()):
        return code
    try:
        input("\n확인 후 Enter 키를 누르면 이 창을 닫습니다. ")
    except (EOFError, KeyboardInterrupt):
        pass
    return code


def main() -> int:
    global ROOT
    os.chdir(ENGINE_ROOT)
    parser = argparse.ArgumentParser(description="Tailscale용 모바일 읽기 전용 뉴스 서버 실행")
    parser.add_argument("--library-root", type=Path, help="공통 프로그램으로 열 독립 뉴스 보관함 폴더")
    parser.add_argument("--check", action="store_true", help="Tailscale 연결과 보관 폴더만 확인하고 종료")
    parser.add_argument("--port", type=int, help="로컬 모바일 포트 (network.mobile_port보다 우선)")
    parser.add_argument("--https-port", type=int, help="Tailscale Serve HTTPS 포트 (network.https_port보다 우선)")
    parser.add_argument("--wait-on-exit", action="store_true", help="대화형 실행 창에서 결과 확인 후 Enter로 닫기 (--check 제외)")
    args = parser.parse_args()
    if args.library_root is not None:
        ROOT = args.library_root.expanduser().resolve()
    if not ROOT.is_dir():
        print("선택한 뉴스 보관함 폴더가 없습니다.", file=sys.stderr, flush=True)
        return wait_for_confirmation(args, 1)
    try:
        log_root = ENGINE_ROOT / "manager_data/logs" if launcher.manager_enabled(ENGINE_ROOT) else ROOT / "logs"
        log_path = log_root / ("mobile-launcher-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".log")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            try:
                code = run(args, log, log_path)
            except Exception as error:
                traceback.print_exc(file=log)
                print("실행 오류: " + str(error), file=sys.stderr, flush=True)
                print("오류 기록: " + str(log_path), file=sys.stderr, flush=True)
                code = 1
    except (OSError, ValueError, TypeError) as error:
        print("실행 기록을 저장할 수 없습니다: " + str(error), file=sys.stderr, flush=True)
        code = 1
    return wait_for_confirmation(args, code)


if __name__ == "__main__":
    raise SystemExit(main())
