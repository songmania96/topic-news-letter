from __future__ import annotations

from contextlib import contextmanager
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from . import brief as research_brief, claude_engine

# A new primary library starts on the user's chosen Claude model (2026-12-04); the schedule dialog changes it.
DEFAULT_NEWS_MODEL, DEFAULT_NEWS_EFFORT = claude_engine.DEFAULT_MODEL, claude_engine.DEFAULT_EFFORT

DEFAULT_SCHEDULE = dict(weekdays=[0, 2, 4], hour=9, minute=0, timezone="Asia/Seoul", enabled=False)
# Written into each added library as 실행_Windows.bat and 모바일_열람_시작.bat. It finds Python in the same order
# as the main launcher (py -3, python, then known install folders) and accepts 3.10 or newer only. ASCII text.
LIBRARY_LAUNCHER = ('@echo off\r\n'
                    'setlocal DisableDelayedExpansion\r\n'
                    'cd /d "%USERPROFILE%"\r\n'
                    'set "PY_EXE="\r\n'
                    'set "PY_ARGS="\r\n'
                    'if defined CO2_NEWS_PYTHON call :try_python "%CO2_NEWS_PYTHON%" ""\r\n'
                    'if defined PY_EXE goto run\r\n'
                    'call :try_python "py" "-3"\r\n'
                    'if defined PY_EXE goto run\r\n'
                    'call :try_python "python" ""\r\n'
                    'if defined PY_EXE goto run\r\n'
                    'call :try_python "%USERPROFILE%\\.cache\\codex-runtimes\\codex-primary-runtime\\dependencies\\python\\python.exe" ""\r\n'
                    'if defined PY_EXE goto run\r\n'
                    'for /d %%D in ("%LOCALAPPDATA%\\Programs\\Python\\Python3*") do if not defined PY_EXE call :try_python "%%~fD\\python.exe" ""\r\n'
                    'if defined PY_EXE goto run\r\n'
                    'echo.\r\n'
                    'echo Python 3.10 or newer could not be started.\r\n'
                    'echo Install Python from python.org, then open this file again.\r\n'
                    'pause\r\n'
                    'exit /b 1\r\n'
                    '\r\n'
                    ':try_python\r\n'
                    'if "%~1"=="" exit /b 1\r\n'
                    '"%~1" %~2 -X utf8 -I -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1\r\n'
                    'if errorlevel 1 exit /b 1\r\n'
                    'set "PY_EXE=%~1"\r\n'
                    'set "PY_ARGS=%~2"\r\n'
                    'exit /b 0\r\n'
                    '\r\n'
                    ':run\r\n'
                    '"%PY_EXE%" %PY_ARGS% -X utf8 "%~dp0start.py" {mode} %*\r\n'
                    'if errorlevel 1 pause\r\n')
MODEL_BLOCK_START = "<!-- news-manager:model:start -->"
MODEL_BLOCK_END = "<!-- news-manager:model:end -->"


IN_USE_ATTEMPTS = 15  # waits 20 ms, 40 ms, ... between tries: about two seconds in all


def retry_while_in_use(action):
    """Run a file read, replacement or folder rename, trying again while Windows refuses it for a moment.

    Windows refuses to replace a file, to rename a folder, or to open a file that is just being replaced, for the
    instant another process has the file (or a file in that folder) open: the status poll of an open page, the
    background manager, a virus scanner. Each of them is done within milliseconds. Measured on 2026-12-09 with three
    readers polling every 20 ms: 23 of 394 replacements, 5 of 376 folder renames and 10 of 817 reads failed with
    PermissionError, and the manager's own log held three failed heartbeat writes. A refusal that lasts is raised.
    """
    for attempt in range(IN_USE_ATTEMPTS):
        try:
            return action()
        except PermissionError:
            if attempt == IN_USE_ATTEMPTS - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


def read(path, default=None):
    if not path.is_file():
        return copy.deepcopy(default)
    return json.loads(retry_while_in_use(lambda: path.read_text(encoding="utf-8-sig")))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + os.urandom(6).hex())
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        retry_while_in_use(lambda: temp.replace(path))
    finally:
        temp.unlink(missing_ok=True)


def _write_bytes(path, content):
    """Replace a prepared document without exposing a partly written file."""
    temp = path.with_name(path.name + ".tmp-" + secrets.token_hex(6))
    try:
        temp.write_bytes(content)
        retry_while_in_use(lambda: temp.replace(path))
    finally:
        temp.unlink(missing_ok=True)


def model_preferences_text(previous, model, effort):
    """Keep the owner's policy/history while identifying the next news model."""
    if MODEL_BLOCK_START in previous or MODEL_BLOCK_END in previous:
        if (previous.count(MODEL_BLOCK_START) != 1 or previous.count(MODEL_BLOCK_END) != 1
                or previous.index(MODEL_BLOCK_START) > previous.index(MODEL_BLOCK_END)):
            raise ValueError("MODEL_PREFERENCES.md의 모델 선택 영역을 확인하세요. 설정을 변경하지 않았습니다.")
        start = previous.index(MODEL_BLOCK_START)
        end = previous.index(MODEL_BLOCK_END) + len(MODEL_BLOCK_END)
        previous = previous[:start] + previous[end:]
    # Only selection labels become historical. Detailed policies and evidence
    # remain in their original wording rather than being rewritten wholesale.
    labels = {"- 현재 로컬 생성 설정 확인:": "- 이전 로컬 생성 설정 확인:",
              "모델:": "이전 선택 모델:", "추론 수준:": "이전 선택 추론 수준:"}
    for before, after in labels.items():
        previous = re.sub(r"(?m)^" + re.escape(before), lambda match: after, previous)
    block = (f"{MODEL_BLOCK_START}\n# 이 보관함의 뉴스 조사·작성·검토 모델\n\n"
             f"모델: {model}\n추론 수준: {effort}\n\n"
             "예약 설정에서 선택한 Claude 모델과 추론 수준을 다음 뉴스의 조사·작성·그림 검토에 적용합니다"
             "(이 PC의 Claude Code 로그인 사용). "
             "사용할 수 없으면 실패를 기록하고 다른 모델로 자동 대체하지 않습니다.\n"
             "아래의 이전 뉴스 생성 모델명은 변경 전 기록입니다. 이 보관함의 다음 뉴스 생성에는 위 선택을 적용하며, "
             "개발·현재 채팅·기타 AI 작업에 관한 사용자의 기존 모델 선택과 지침은 유지합니다. "
             "이 문서만으로 실제 실행 모델이 확인되지는 않습니다.\n"
             f"{MODEL_BLOCK_END}\n")
    return block + ("\n" + previous.strip() + "\n" if previous.strip() else "")


def library_id(root):
    return hashlib.sha256(os.path.normcase(str(Path(root).resolve())).encode()).hexdigest()[:24]


def schedule(value):
    if not isinstance(value, dict):
        raise ValueError("요일과 시간을 지정하세요.")
    result = {k: value.get(k, DEFAULT_SCHEDULE[k]) for k in DEFAULT_SCHEDULE}
    days = result["weekdays"]
    if (not isinstance(days, list) or not days or len(days) > 7
            or any(type(d) is not int or not 0 <= d < 7 for d in days) or len(set(days)) != len(days)
            or type(result["hour"]) is not int or not 0 <= result["hour"] <= 23
            or type(result["minute"]) is not int or not 0 <= result["minute"] <= 59
            or type(result["enabled"]) is not bool):
        raise ValueError("요일을 하나 이상 고르고 올바른 시각을 입력하세요.")
    zone = result["timezone"]
    if not isinstance(zone, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+/-]{0,80}", zone):
        raise ValueError("시간대 이름을 확인하세요.")
    if zone not in {"Asia/Seoul", "UTC"}:
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError("이 PC에서 사용할 수 없는 시간대입니다. Windows 기본 설치의 Python에서는 Asia/Seoul과 UTC만 쓸 수 있습니다.") from exc
    result["weekdays"] = sorted(days)
    return result


def clean_form(value):
    if not isinstance(value, dict):
        raise ValueError("주제 설정이 필요합니다.")
    limits = dict(name=80, topic=4000, include=4000, exclude=4000, context=20000,
                  language=50, model=100, effort=30)
    result = {}
    for key, limit in limits.items():
        text = value.get(key, "")
        if not isinstance(text, str) or len(text) > limit or "\x00" in text:
            raise ValueError(f"{key} 입력 길이 또는 형식을 확인하세요.")
        result[key] = text.strip()
    if any(not result[key] for key in ("name", "topic", "language", "model", "effort")):
        raise ValueError("이름, 주제, 언어, 모델과 추론 강도를 입력하세요.")
    result["kind"] = value.get("kind")
    if result["kind"] not in {"research", "general"}:
        raise ValueError("학술 논문 또는 일반 뉴스를 선택하세요.")
    sources = value.get("sources")
    if (not isinstance(sources, list) or not 1 <= len(sources) <= 40
            or any(not isinstance(s, str) or not s.strip() or len(s) > 500 for s in sources)):
        raise ValueError("사용할 저널 또는 출처를 한 줄에 하나씩 입력하세요.")
    result["sources"] = list(dict.fromkeys(s.strip() for s in sources))
    if result["kind"] == "research" and any("://" in source for source in result["sources"]):
        raise ValueError("학술 뉴스 출처는 주소 대신 논문에 표시된 정확한 저널명으로 입력하세요.")
    if result["kind"] == "general":
        for source in result["sources"]:
            parsed = urlsplit(source)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise ValueError("일반 뉴스 출처에는 https://로 시작하는 기관·언론사 주소를 입력하세요.")
    result["minutes"] = value.get("minutes", 10)
    if type(result["minutes"]) is not int or not 3 <= result["minutes"] <= 30:
        raise ValueError("읽는 분량은 3~30분으로 지정하세요.")
    result["expansion"] = value.get("expansion", False)
    if type(result["expansion"]) is not bool:
        raise ValueError("출처 확장 설정을 확인하세요.")
    if result["kind"] == "general":
        result["expansion"] = False
    return result


def available_port(port):
    with socket.socket() as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class Registry:
    def __init__(self, engine_root, manager_root=None):
        self.engine_root = Path(engine_root).resolve()
        self.manager_root = Path(manager_root or engine_root).resolve()
        self.directory = self.manager_root / "manager_data"
        self.path = self.directory / "libraries.json"

    @contextmanager
    def locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.directory / "registry.sqlite3", timeout=30)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield
            connection.commit()
        finally:
            connection.close()

    def records(self):
        value = read(self.path, {"version": 1, "libraries": []})
        if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("libraries"), list):
            raise ValueError("보관함 관리 기록을 읽지 못했습니다.")
        records = value["libraries"]
        for record in records:
            record.setdefault("state", "active")
        return records

    @contextmanager
    def operation_lock(self, identifier, blocking=True, timeout=30):
        """Serialize lifecycle, starts and enqueue across threads and processes.

        This lock is intentionally not reentrant. Acquire it before locked().
        One database per stable ID lets other libraries continue independently.
        """
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier):
            raise ValueError("보관함 식별자를 확인하세요.")
        directory = self.directory / "operation_locks"
        directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(directory / (identifier + ".sqlite3"), timeout=timeout if blocking else 0)
        try:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise RuntimeError("이 보관함의 다른 작업이 진행 중입니다. 잠시 후 다시 시도하세요.") from exc
            yield
            connection.commit()
        finally:
            connection.close()

    def _save(self, records):
        write(self.path, {"version": 1, "libraries": records})
        # The home settings remain authoritative even if the optional Windows
        # task cannot be refreshed. sync reads this committed snapshot and must
        # never acquire the registry lock already held by callers of _save.
        try:
            control = read(self.directory / "recovery-control.json", {})
            if isinstance(control, dict) and control.get("enabled") is True:
                from manager_recovery import sync
                sync(self.manager_root)
        except Exception as exc:
            try:
                with (self.directory / "recovery-errors.log").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"time": dt.datetime.now(dt.timezone.utc).isoformat(),
                                          "event": "recovery_schedule_sync_failed", "exception": type(exc).__name__,
                                          "message": str(exc)[:1000]}, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def get(self, identifier):
        return next((r for r in self.records() if r["id"] == identifier), None)

    def for_root(self, root):
        location = os.path.normcase(str(Path(root).resolve()))
        record = next((r for r in self.records()
                       if os.path.normcase(str(Path(r["root"]).resolve())) == location), None)
        if record and not record.get("primary"):
            marker = read(Path(root) / "library.json", {})
            if not isinstance(marker, dict) or marker.get("id") != record["id"]:
                return None
        return record

    def ensure_primary(self):
        from app import JOURNALS
        if self.engine_root == self.manager_root:
            from starter_runtime import prepare_starter
            prepare_starter(self.engine_root)
        with self.locked():
            records = self.records()
            found = next((r for r in records if r["id"] == library_id(self.engine_root)), None)
            if found:
                return found
            root = self.engine_root
            config = read(root / "config.json", {})
            profile = read(root / "profile.json", {})
            starter = config.get("manager", {}).get("onboarding_required") is True
            spec = schedule({**config.get("schedule", DEFAULT_SCHEDULE), "enabled": not starter})
            old_schedule = read(root / config.get("data_dir", "newsletters") / "automation.json", {})
            form = dict(name=profile.get("name", "내 뉴스"), topic=profile.get("description", "연구 뉴스"),
                        kind="research", sources=profile.get("allowed_journals", sorted(JOURNALS)), include="", exclude="",
                        context="", language="ko", minutes=10,
                        expansion=profile.get("journal_expansion", {}).get("enabled", False),
                        model=config.get("paper_chat", {}).get("default_model", ""), effort=config.get("paper_chat", {}).get("default_effort", ""))
            if starter:
                form.update(topic="", sources=[], expansion=False, model="", effort="")
            record = dict(id=library_id(root), root=str(root), name=form["name"], form=form, configured=not starter,
                          network=config.get("network", dict(desktop_port=8765, mobile_port=8766, https_port=443)),
                          mobile_enabled=False, mobile_status="미확인", mobile_host="", schedule=spec,
                          scheduler_kind="external" if old_schedule.get("registered") else "manager",
                          external_automation_id=old_schedule.get("id"), primary=True, state="active")
            if starter:
                record.update(starter=True, scheduler_kind="manager", external_automation_id=None,
                              mobile_status="연결 안 됨")
            records.append(record)
            self._save(records)
            return record

    def update(self, identifier, **changes):
        with self.locked():
            records = self.records()
            record = next((r for r in records if r["id"] == identifier), None)
            if record is None:
                raise ValueError("등록되지 않은 보관함입니다.")
            record.update(changes)
            self._save(records)
            return copy.deepcopy(record)

    def create(self, parent_path, folder_name, name="", occupied_https=()):
        if not isinstance(parent_path, str) or not isinstance(folder_name, str):
            raise ValueError("상위 폴더와 새 폴더 이름을 지정하세요.")
        if (not folder_name.strip() or folder_name != folder_name.strip() or len(folder_name) > 100
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', folder_name) or folder_name.endswith((".", " "))
                or folder_name.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}):
            raise ValueError("새 폴더 이름에 사용할 수 없는 문자가 있습니다.")
        from .lifecycle import checked_path, validate_destination
        parent = checked_path(parent_path)
        if not parent.is_dir():
            raise ValueError("상위 폴더가 없습니다.")
        target = parent / folder_name
        with self.locked():
            records = self.records()
            validate_destination(self, target, records)
            if target.exists():
                raise ValueError("이미 존재하는 폴더입니다. 새 폴더 이름을 사용하세요.")
            for record in records:
                base = Path(record["root"]).resolve()
                protected = [base / n for n in ("newsletters", "private_papers", "backups", "static", "manager_data")]
                config = read(base / "config.json", {})
                protected.append((base / config.get("data_dir", "newsletters")).resolve())
                protected = [p.resolve() for p in protected]
                if any(target.is_relative_to(p) for p in protected):
                    raise ValueError("기존 보관함의 자료·프로그램 폴더 안에는 만들 수 없습니다.")
                if not record.get("primary") and target.is_relative_to(base):
                    raise ValueError("다른 보관함 안에 중첩하지 말고 별도 위치를 선택하세요.")
            allocated = {r["network"][key] for r in records for key in ("desktop_port", "mobile_port", "https_port")} | set(occupied_https)
            ports = []
            for port in range(8800, 9800):
                if port not in allocated and available_port(port):
                    ports.append(port)
                if len(ports) == 2:
                    break
            used_https = set(occupied_https) | {r["network"]["https_port"] for r in records}
            https_port = next((p for p in range(8443, 9443) if p not in used_https and p not in allocated and p not in ports), None)
            if len(ports) != 2 or https_port is None:
                raise ValueError("사용 가능한 접속 번호가 부족합니다.")
            network = dict(desktop_port=ports[0], mobile_port=ports[1], https_port=https_port)
            record = dict(id=secrets.token_hex(12), root=str(target), name=(name.strip() if isinstance(name, str) else "")[:80] or folder_name,
                          configured=False, form={}, network=network, mobile_enabled=False, mobile_status="연결 안 됨",
                          mobile_host="", schedule=copy.deepcopy(DEFAULT_SCHEDULE), scheduler_kind="manager", primary=False, state="active")
            target.mkdir()  # Never replace or remove an existing directory.
            try:
                self._initialize_library(record)
                records.append(record)
                self._save(records)
            except Exception:
                # Leave a visible recoverable draft, never recursively delete user locations.
                (target / "생성_중단.txt").write_text("보관함 준비가 중단됐습니다. 다른 폴더는 변경하지 않았습니다.\n", encoding="utf-8")
                raise
            return record

    def _initialize_library(self, record):
        root = Path(record["root"])
        (root / "newsletters").mkdir()
        profile = dict(name=record["name"], description="받고 싶은 뉴스의 주제와 출처를 설정하세요.",
                       kind="research", focus_tags=["주제 설정 필요"], allowed_journals=["설정 필요"],
                       excluded_dois=[], interest_reference_doi=None)
        owner = read(self.engine_root / "config.json", {}).get("paper_chat", {}).get("mobile_login", "")
        config = dict(data_dir="newsletters", network=record["network"],
                      schedule={k: v for k, v in record["schedule"].items() if k != "enabled"},
                      paper_chat=dict(enabled=True, mobile_login=owner, default_model="", default_effort=""))
        write(root / "config.json", config)
        write(root / "profile.json", profile)
        write(root / "newsletters/doi_history.json", {"articles": [], "known_excluded_dois": []})
        write(root / "newsletters/source_history.json", {"articles": []})
        write(root / "public_supplements.json", {})
        write(root / "library.json", {"id": record["id"], "engine_root": str(self.engine_root), "manager_root": str(self.manager_root)})
        from library_identity import frozen_metadata
        write(root / "library.json", frozen_metadata(root, root / "newsletters"))
        for name, template in (("RESEARCH_BRIEF.md", "templates/research_brief_template.md"),
                               ("MODEL_PREFERENCES.md", "templates/model_preferences_template.md")):
            shutil.copyfile(self.engine_root / template, root / name)
        guide = ("# 독립 뉴스 보관함\n\n화면의 주제 설정을 완료하세요. 뉴스와 첨부는 이 폴더에 저장됩니다.\n"
                 f"공통 프로그램은 {self.engine_root} 입니다. 이 공통 폴더를 옮기거나 지우지 마세요.\n"
                 "연구 기준은 RESEARCH_BRIEF.md, 표시 설정은 profile.json, 연결 설정은 config.json입니다.\n"
                 "예약은 공통 프로그램이 켜져 있을 때 실행합니다. PC를 다시 켜면 실행 파일을 여세요.\n")
        (root / "읽어주세요.md").write_text(guide, encoding="utf-8")
        (root / "AGENTS.md").write_text("# 뉴스 보관함\nMODEL_PREFERENCES.md와 RESEARCH_BRIEF.md를 읽습니다.\n"
                                        "library.json의 engine_root에 있는 OUTPUT_FORMAT.md와 ILLUSTRATION_GUIDE.md를 따릅니다.\n"
                                        "기존 날짜 뉴스·첨부·다른 보관함은 변경하지 않습니다. 공통 관리 화면으로 설정합니다.\n", encoding="utf-8")
        # A tiny standard-library shim locates one common engine; no application copies.
        starter = ('import json, os, pathlib, subprocess, sys\n'
                   'root = pathlib.Path(__file__).resolve().parent\n'
                   'info = json.loads((root / "library.json").read_text(encoding="utf-8"))\n'
                   'engine = pathlib.Path(info["engine_root"])\n'
                   'os.chdir(engine)\n'
                   'mode = "mobile_launcher.py" if "--mobile" in sys.argv else "launcher.py"\n'
                   'args = [x for x in sys.argv[1:] if x != "--mobile"]\n'
                   'raise SystemExit(subprocess.call([sys.executable, "-X", "utf8", str(engine / mode), "--library-root", str(root), *args], cwd=engine))\n')
        (root / "start.py").write_text(starter, encoding="utf-8")
        for name, mode in (("실행_Windows.bat", ""), ("모바일_열람_시작.bat", "--mobile")):
            (root / name).write_bytes(LIBRARY_LAUNCHER.format(mode=mode).encode("ascii"))

    def setup(self, identifier, value, *, brief_sha256=None):
        with self.operation_lock(identifier):
            record = self.get(identifier)
            if not record or record.get("state", "active") != "active" or record.get("lifecycle_error") or record.get("lifecycle_pending"):
                raise ValueError("보관함을 재개한 뒤 설정을 변경하세요.")
            from . import runner
            with runner._db(self.manager_root) as queue:
                if queue.execute("SELECT 1 FROM jobs WHERE library_id=? AND status IN ('queued','running','cancelling') LIMIT 1",
                                 (identifier,)).fetchone():
                    raise ValueError("이 보관함의 뉴스 조사가 대기 중이거나 진행 중입니다. 완료 후 주제·모델 설정을 저장하세요.")
            return self._setup(identifier, value, brief_sha256=brief_sha256)

    def _setup(self, identifier, value, *, brief_sha256=None):
        form = clean_form(value)
        with self.locked():
            records = self.records()
            record = next((r for r in records if r["id"] == identifier), None)
            if not record:
                raise ValueError("등록되지 않은 보관함입니다.")
            root = Path(record["root"])
            profile = read(root / "profile.json", {})
            config = read(root / "config.json", {})
            brief_path = root / "RESEARCH_BRIEF.md"
            current_brief = research_brief.snapshot(brief_path, record.get("form"))
            if brief_sha256 is not None and (not isinstance(brief_sha256, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", brief_sha256)
                    or not secrets.compare_digest(brief_sha256, current_brief["sha256"])):
                raise ValueError("설정 화면을 연 뒤 상세 기준이 변경되었습니다. 저장하지 않았습니다. 목록으로 돌아가 설정을 다시 열어 주세요.")
            if form["kind"] != profile.get("kind", "research"):
                from app import is_date
                archive = Path(config.get("data_dir", "newsletters")).expanduser()
                if not archive.is_absolute():
                    archive = root / archive
                # Do not reinterpret saved history with another kind's policy.
                # Unreadable dated records also deserve preservation.
                if archive.is_dir() and any(is_date(folder.name) and (folder / "issue.json").is_file()
                                            for folder in archive.iterdir()):
                    raise ValueError("저장된 뉴스가 있는 보관함의 자료 종류는 바꿀 수 없습니다. "
                                     "기존 뉴스를 보존하려면 ‘새로운 뉴스 만들기’로 별도 보관함을 만들어 주세요.")
            previous_text = current_brief["text"]
            template = self.engine_root / "templates/research_brief_template.md"
            if not record.get("configured") and template.is_file():
                # Only an untouched bundled placeholder is replaceable. A user
                # may already have added real criteria before onboarding.
                placeholder = template.read_bytes().decode("utf-8-sig")
                if previous_text.startswith(placeholder):
                    previous_text = previous_text[len(placeholder):]
            brief = research_brief.render_update(previous_text, record.get("form"), form)
            model_path = root / "MODEL_PREFERENCES.md"
            model_text = model_preferences_text(model_path.read_text(encoding="utf-8-sig") if model_path.is_file() else "",
                                                form["model"], form["effort"])
            backup = root / "backups" / ("settings-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
            backup.mkdir(parents=True)
            for name in ("profile.json", "config.json", "RESEARCH_BRIEF.md", "MODEL_PREFERENCES.md"):
                if (root / name).is_file():
                    shutil.copy2(root / name, backup / name)
            # Saving the form unchanged must not replace the owner's own sidebar tags and journal note:
            # they are regenerated only when the topic/kind (tags) or the source policy (note) changes.
            before = record.get("form") or {}
            same_topic = (profile.get("description") == form["topic"]
                          and profile.get("kind", "research") == form["kind"])
            tags, note = profile.get("focus_tags"), profile.get("journal_note")
            if not (same_topic and isinstance(tags, list) and tags
                    and all(isinstance(tag, str) and tag.strip() for tag in tags)):
                tags = [form["topic"][:50]]
            if not (same_topic and all(before.get(key) == form[key] for key in ("sources", "expansion"))
                    and isinstance(note, str) and note.strip()):
                note = "지정한 출처의 공개 자료를 검증해 작성합니다."
            profile.update(name=form["name"], description=form["topic"], kind=form["kind"],
                           focus_tags=tags, journal_note=note,
                           allowed_journals=form["sources"] if form["kind"] == "research" else [],
                           allowed_sources=form["sources"] if form["kind"] == "general" else [],
                           journal_expansion=dict(enabled=form["expansion"], years=3, min_jif=10))
            if record.get("starter"):
                config.setdefault("manager", {})["onboarding_required"] = False
            if research_brief.snapshot(brief_path)["sha256"] != current_brief["sha256"]:
                raise ValueError("저장 준비 중 상세 기준이 변경되었습니다. 설정을 다시 열어 확인해 주세요.")
            _write_bytes(brief_path, brief.encode("utf-8"))
            _write_bytes(model_path, model_text.encode("utf-8"))
            write(root / "profile.json", profile)
            write(root / "config.json", config)
            record.update(form=form, name=form["name"], configured=True)
            self._save(records)
            return copy.deepcopy(record)

    def set_model(self, identifier, model, effort, catalog):
        if (not isinstance(model, str) or not model or len(model) > 100 or "\0" in model
                or not isinstance(effort, str) or not effort or len(effort) > 30 or "\0" in effort
                or not any(item["id"] == model and effort in item["efforts"] for item in catalog)):
            raise ValueError("목록에 있는 Claude 모델과 추론 수준을 선택하세요.")
        from . import runner
        # Enqueue and worker claim take this same lock before reading a model.
        # Recheck under it so a pending job cannot retain an older selection.
        with self.operation_lock(identifier):
            with self.locked():
                records = self.records()
                record = next((item for item in records if item["id"] == identifier), None)
                if not record or (record.get("state", "active") != "active" or record.get("lifecycle_error")
                                  or record.get("lifecycle_pending") or record.get("runtime_starting")):
                    raise ValueError("보관함을 다시 시작하고 진행 중인 폴더 작업을 마친 뒤 모델을 변경하세요.")
                if not record.get("configured"):
                    raise ValueError("먼저 뉴스 주제와 출처 설정을 완료하세요.")
                if record.get("scheduler_kind") == "external":
                    raise ValueError("기존 외부 예약을 공통 관리 프로그램으로 전환한 뒤 모델을 변경하세요. 기존 예약의 모델은 변경하지 않았습니다.")
                with runner._db(self.manager_root) as queue:
                    if queue.execute("SELECT 1 FROM jobs WHERE library_id=? AND status IN ('queued','running','cancelling') LIMIT 1",
                                     (identifier,)).fetchone():
                        raise ValueError("이 보관함의 뉴스 조사가 대기 중이거나 진행 중입니다. 완료 후 모델을 변경하세요.")
                form = record.get("form", {})
                if form.get("model") == model and form.get("effort") == effort:
                    return copy.deepcopy(record)
                document = Path(record["root"]) / "MODEL_PREFERENCES.md"
                previous_document = document.read_bytes() if document.exists() else None
                previous_registry = self.path.read_bytes()
                content = model_preferences_text((previous_document or b"").decode("utf-8-sig"), model, effort)
                record["form"] = dict(form, model=model, effort=effort)
                try:
                    _write_bytes(document, content.encode("utf-8"))
                    self._save(records)
                except BaseException:
                    # Keep the two selections consistent after a failed write.
                    if previous_document is None:
                        document.unlink(missing_ok=True)
                    else:
                        _write_bytes(document, previous_document)
                    if self.path.read_bytes() != previous_registry:
                        _write_bytes(self.path, previous_registry)
                    raise
                return copy.deepcopy(record)

    def set_schedule(self, identifier, value):
        with self.operation_lock(identifier):
            record = self.get(identifier)
            if not record or record.get("state", "active") != "active" or record.get("lifecycle_error") or record.get("lifecycle_pending"):
                raise ValueError("보관함을 재개한 뒤 예약을 변경하세요.")
            return self._set_schedule(identifier, value)

    def _set_schedule(self, identifier, value):
        spec = schedule(value)
        with self.locked():
            records = self.records()
            record = next((r for r in records if r["id"] == identifier), None)
            if not record:
                raise ValueError("등록되지 않은 보관함입니다.")
            if record.get("scheduler_kind") == "external":
                raise ValueError("기존 외부 예약을 관리 프로그램으로 전환한 뒤 변경할 수 있습니다. 기존 일정은 유지됩니다.")
            if spec["enabled"] and not record["configured"]:
                raise ValueError("먼저 뉴스 주제와 출처 설정을 완료하세요.")
            root = Path(record["root"])
            config = read(root / "config.json", {})
            config["schedule"] = {k: v for k, v in spec.items() if k != "enabled"}
            write(root / "config.json", config)
            # scheduler.due() skips today when the days, time or switch changed after today's time.
            if any((record.get("schedule") or {}).get(key) != spec[key] for key in ("weekdays", "hour", "minute", "timezone", "enabled")):
                record["schedule_changed_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            record["schedule"] = spec
            self._save(records)
            data_dir = root / config.get("data_dir", "newsletters")
            write(data_dir / "automation.json", dict(registered=spec["enabled"], kind="news_manager",
                  id=identifier, timezone=spec["timezone"], status="ACTIVE" if spec["enabled"] else "PAUSED",
                  note="공통 뉴스 관리 프로그램이 실행 중일 때 이 일정으로 조사합니다."))
            return copy.deepcopy(record)
