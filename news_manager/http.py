"""Authenticated, same-origin management shared by all library readers."""
from __future__ import annotations
import copy
from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
from urllib.parse import urlsplit
import manager_recovery
from .registry import Registry, read, write, clean_form, schedule as schedule_spec
from . import brief as research_brief, claude_engine, daemon, mobile, runner, scheduler
from .lifecycle import Lifecycle


def model_catalog():
    """The Claude models and reasoning levels a library can choose for its news (2026-12-04 user decision)."""
    return [{"id": m["id"], "name": m["label"], "efforts": m["efforts"]}
            for m in claude_engine.model_options(None, None)["models"]]


CONNECTION_FILE = "manager_data/claude_connection.json"


def public_login(login):
    return {"installed": login.get("installed") is True, "logged_in": login.get("logged_in"),
            "message": str(login.get("message") or "")}


def public_test(value):
    """A connection-test result as the page may show it: fixed text and numbers, nothing else that was saved."""
    if not isinstance(value, dict) or type(value.get("ok")) is not bool or not isinstance(value.get("at"), str):
        return None
    seconds = value.get("seconds")
    return {"ok": value["ok"], "at": value["at"][:40],
            "seconds": round(float(seconds), 1) if type(seconds) in (int, float) and 0 <= seconds < 100000 else None,
            **{key: str(value.get(key) or "")[:limit] for key, limit in
               (("kind", 20), ("message", 400), ("model", 80), ("effort", 25), ("label", 80), ("claude_code", 40))}}


def last_connection_test(manager_root):
    try:
        return public_test(read(Path(manager_root) / CONNECTION_FILE, None))
    except (OSError, ValueError, TypeError):
        return None


def run_connection_test(manager_root, form):
    """Ask the library's saved news model (the defaults before the first setup) for one short answer and keep
    the outcome for the other readers. A busy answer is not a result and replaces nothing."""
    model, effort = str((form or {}).get("model") or ""), str((form or {}).get("effort") or "")
    if not model and not effort:
        model, effort = claude_engine.TEST_MODEL, claude_engine.TEST_EFFORT
    result = claude_engine.connection_test(model, effort)
    shown = public_test({**result, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
                        if isinstance(result, dict) else None)
    if shown is None:
        raise RuntimeError("연결 시험 결과를 확인하지 못했습니다. 다시 시도하세요.")
    if shown["kind"] != "busy":
        try:
            write(Path(manager_root) / CONNECTION_FILE, shown)
        except OSError:
            pass  # the answer still reaches this page; only the other readers miss it
    return shown


def model_payload(fresh=False, manager_root=None):
    """The model list plus the PC's Claude Code login state, without the account's e-mail or organisation."""
    login = claude_engine.login_status(force=fresh)
    return {"engine": "claude_code", "models": model_catalog(), "effort_labels": claude_engine.EFFORT_LABELS,
            "default_model": claude_engine.DEFAULT_MODEL, "default_effort": claude_engine.DEFAULT_EFFORT,
            "login": public_login(login),
            "last_test": last_connection_test(manager_root) if manager_root is not None else None}


def model_choice(form):
    """How the saved news model reads on the home screen; an earlier GPT choice is flagged, never replaced."""
    model, effort = str(form.get("model") or ""), str(form.get("effort") or "")
    try:
        claude_engine.check_choice(model, effort)
        valid = True
    except claude_engine.EngineError:
        valid = False
    return {"model": model, "effort": effort, "label": claude_engine.label(model) if valid else "", "valid": valid,
            "legacy": bool(model) and bool(claude_engine.LEGACY_MODEL.match(model))}


def manager_running(manager_root):
    """A recent heartbeat alone may outlive a crashed manager process."""
    lease = Path(manager_root) / "manager_data/daemon.sqlite3"
    if not lease.is_file() or not daemon.alive(manager_root):
        return False
    try:
        with closing(sqlite3.connect(lease.as_uri() + "?mode=rw", uri=True, timeout=0)) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                return "locked" in str(error).lower()
            connection.rollback()
    except (OSError, sqlite3.Error):
        pass
    return False


def brief_details(record):
    try:
        return research_brief.snapshot(Path(record["root"]) / "RESEARCH_BRIEF.md", record.get("form"))
    except (OSError, ValueError, KeyError, TypeError):
        # A damaged/missing document must not hide recovery controls for every
        # library. Its absent checksum also prevents an uninformed setup save.
        return dict(text="", sha256=None, editable_in_form=False, has_extra_instructions=None,
                    error="상세 기준 문서를 읽지 못했습니다. PC에서 RESEARCH_BRIEF.md를 확인하세요.")


def pick_folder(value=None):
    """PC-only directory navigation; return no files and execute no GUI shell."""
    if value is not None and (not isinstance(value, str) or len(value) > 4000 or "\0" in value):
        raise ValueError("폴더 경로를 확인하세요.")
    home = Path.home()
    default = home / "Documents" if (home / "Documents").is_dir() else home
    try:
        selected = Path(value).expanduser().resolve(strict=True) if value else default.resolve()
        if not selected.is_dir():
            raise ValueError("폴더를 선택하세요.")
        folders = []
        truncated = False
        with os.scandir(selected) as entries:
            for entry in entries:
                if entry.name.startswith((".", "$")):
                    continue
                try:
                    directory = entry.is_dir()
                except OSError:
                    continue
                if directory:
                    if len(folders) == 500:
                        truncated = True
                        break
                    folders.append(dict(name=entry.name, path=str(selected / entry.name)))
    except OSError as exc:
        raise ValueError("폴더를 열지 못했습니다. 접근 가능한 다른 위치를 선택하세요.") from exc
    roots = [("문서", default), ("바탕화면", home / "Desktop"), ("내 사용자 폴더", home)]
    if os.name == "nt":
        import ctypes
        drives = ctypes.windll.kernel32.GetLogicalDrives()
        roots.extend((f"{chr(65 + n)}: 드라이브", Path(f"{chr(65 + n)}:\\")) for n in range(26) if drives & (1 << n))
    else:
        roots.append(("파일 시스템", Path("/")))
    return dict(path=str(selected), parent=str(selected.parent) if selected.parent != selected else None,
                folders=sorted(folders, key=lambda item: item["name"].casefold()),
                roots=[dict(name=name, path=str(path)) for name, path in roots if path.is_dir()], truncated=truncated)


class ManagerHTTP:
    def __init__(self, engine_root, root, data_dir, read_only, allowed_host, https_port):
        import app
        self.engine_root, self.root, self.data_dir = Path(engine_root), Path(root), Path(data_dir)
        self.registry = Registry(engine_root, getattr(app, "MANAGER_ROOT", engine_root))
        self.read_only, self.allowed_host, self.https_port = read_only, allowed_host, https_port
        self.token = secrets.token_urlsafe(32)
        self._network_state, self._network_time = None, 0
        self._readers = {}
        self.lifecycle = Lifecycle(self.registry)

    def authorized(self, request, sending=False):
        if request.client_address[0] != "127.0.0.1" or not request.host_ok():
            return False
        host = request.headers.get("Host", "").lower()
        if self.read_only:
            allowed = mobile.authority(self.allowed_host, self.https_port) if self.allowed_host else None
            hosts = {allowed, self.allowed_host + ":443"} if self.allowed_host and self.https_port == 443 else {allowed}
            login = read(self.root / "config.json", {}).get("paper_chat", {}).get("mobile_login")
            if (not login or host not in hosts
                    or request.headers.get_all("Tailscale-User-Login", []) != [login]
                    or request.headers.get_all("X-Forwarded-Proto", ["https"]) != ["https"]):
                return False
            origin = "https://" + allowed
        else:
            if host not in {f"127.0.0.1:{request.server.server_port}", f"localhost:{request.server.server_port}"}:
                return False
            origin = "http://" + host
        origins = request.headers.get_all("Origin", [])
        if origins != [origin] and (sending or origins):
            return False
        if sending:
            tokens = request.headers.get_all("X-Manager-Token", [])
            if len(tokens) != 1 or not tokens[0].isascii() or not secrets.compare_digest(tokens[0], self.token):
                return False
        return True

    def _initialize(self):
        # Constructor and unrelated reader requests stay side-effect-free for tests/export.
        actual = read(self.root / "config.json", {}).get("data_dir", "newsletters")
        if (self.root / actual).resolve() != self.data_dir.resolve():
            raise ValueError("관리 화면은 등록된 보관 경로에서만 사용할 수 있습니다.")
        self.registry.ensure_primary()
        if not self.registry.for_root(self.root):
            raise ValueError("이 보관함은 공통 관리 목록에 등록되어 있지 않습니다.")
        daemon.ensure(self.engine_root, self.registry.manager_root)

    def _network(self):
        if time.monotonic() - self._network_time > 10:
            try:
                self._network_state = mobile.serve_state()
            except Exception:
                self._network_state = None
            self._network_time = time.monotonic()
        return self._network_state

    def _reader_status(self, record, mobile_reader=False):
        key = (record["id"], mobile_reader)
        now = time.monotonic()
        checked, status, stamp = self._readers.get(key, (-float("inf"), "unknown", ""))
        if now - checked > 10:
            try:
                status = "running" if mobile.reader_matches(record, mobile_reader) else "unavailable"
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                status = "unknown"
            stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            self._readers[key] = (now, status, stamp)
        return status, stamp

    def _runtime(self, record, live):
        inactive = record.get("state", "active") != "active"
        uncertain = bool(record.get("lifecycle_error") or record.get("lifecycle_pending"))
        stamps = [dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")]
        values = dict(manager="running" if live else "unknown")
        for name, is_mobile in (("desktop", False), ("mobile", True)):
            if inactive and not (record.get("primary") and not is_mobile):
                values[name] = "unknown" if uncertain else "stopped"
            elif is_mobile and not record.get("mobile_enabled"):
                values[name] = "stopped"  # the daemon starts a mobile reader only while mobile access is on
            elif is_mobile and not record.get("mobile_host"):
                values[name] = "unknown"
            else:
                values[name], stamp = self._reader_status(record, is_mobile)
                stamps.append(stamp)
        return dict(values, checked_at=min(stamps))

    def _public_record(self, record, live):
        network = record["network"]
        state = record.get("state", "active")
        host = record.get("mobile_host", "")
        runtime = self._runtime(record, live)
        network_state = self._network() if host else None
        # A reserved port or a running reader does not establish a mobile URL.
        # Keep route creation separate from the reader's current availability.
        address_created = (None if host and network_state is None else
                           bool(host) and mobile.is_private(network_state, host, network["https_port"]) and
                           mobile.route(network_state, host, network["https_port"]) == f"http://127.0.0.1:{network['mobile_port']}")
        confirmed = state == "active" and address_created is True and runtime["mobile"] == "running"
        if state != "active":
            mobile_status = "보관함 중지됨 · 모바일 접속 중지"
        elif address_created is None:
            mobile_status = "Tailscale 연결 상태를 확인할 수 없습니다."
        elif confirmed:
            mobile_status = "이 보관함 연결 확인됨"
        elif address_created:
            mobile_status = "주소는 생성됨 · 보관함 서버 확인 필요"
        elif record.get("mobile_enabled"):
            mobile_status = "등록된 연결을 찾지 못했습니다. 다시 연결하세요."
        else:
            mobile_status = "이 보관함의 모바일 주소를 만들 수 있습니다."
        job = runner.status(record["id"], self.registry.manager_root)
        config = read(Path(record["root"]) / "config.json", {})
        saved = read(Path(record["root"]) / config.get("data_dir", "newsletters") / "update_status.json", {})
        job["last_success_at"] = saved.get("last_success_at")
        if job.get("status") == "idle" and saved.get("last_success_at"):
            job["message"] = "기존 뉴스 저장 기록이 있습니다."
        spec = record["schedule"]
        if state != "active":
            label = "휴지통에 보관 중" if state == "trashed" else "보관함 중지됨"
        elif record.get("scheduler_kind") == "external":
            label = "기존 외부 예약 사용 중"
        elif not spec.get("enabled"):
            label = "자동 조사 꺼짐"
        else:
            label = "자동 조사 대기" if live else "관리 프로그램 연결 확인 필요"
        return dict(id=record["id"], name=record["name"], topic=record.get("form", {}).get("topic", "주제 설정 필요"),
                    research_brief=brief_details(record),
                    runtime=runtime,
                    state=state, root=record["root"] if not self.read_only else "",
                    is_primary=bool(record.get("primary")), can_lifecycle=not self.read_only and not record.get("primary", False),
                    lifecycle_error=record.get("lifecycle_error", ""), original_root=record.get("original_root", "") if not self.read_only else "",
                    lifecycle_pending=bool(record.get("lifecycle_pending")), runtime_starting=bool(record.get("runtime_starting")),
                    trash_inventory=record.get("trash_inventory"),
                    desktop_url=f"http://127.0.0.1:{network['desktop_port']}/",
                    mobile_url="https://" + mobile.authority(host, network["https_port"]) + "/" if host else "",
                    mobile_enabled=confirmed, mobile_address_created=address_created,
                    mobile_requested=bool(record.get("mobile_enabled") or address_created), mobile_status=mobile_status,
                    https_port=network["https_port"], schedule=spec, schedule_status=label,
                    scheduler_kind="external" if record.get("scheduler_kind") == "external" else "manager",
                    next_run_at=scheduler.next_due(record) if state == "active" else None, configured=record["configured"],
                    generation=job, availability=runner.availability(record, self.registry.manager_root),
                    form=record.get("form", {}), model_choice=model_choice(record.get("form", {})))

    def get(self, request, path):
        if path not in {"/api/manager", "/api/manager/models"}:
            return False
        if not self.authorized(request):
            request.json_response(200 if path == "/api/manager" else 403,
                                  {"enabled": False, "can_manage": False, "libraries": [], "error": "본인 인증이 필요합니다."})
            return True
        try:
            self._initialize()
            if path.endswith("/models"):
                fresh = "fresh=1" in urlsplit(request.path).query.split("&")
                request.json_response(200, model_payload(fresh, self.registry.manager_root))
                return True
            live = manager_running(self.registry.manager_root)
            all_records = [self._public_record(r, live) for r in self.registry.records()]
            records = [r for r in all_records if r["state"] != "trashed"]
            trash = [r for r in all_records if r["state"] == "trashed"]
            current = next(r for r in records if r["id"] == self.registry.for_root(self.root)["id"])
            primary = next(r for r in records if r["is_primary"])
            payload = dict(enabled=True, current_id=current["id"], can_manage=True, can_create=not self.read_only,
                           token=self.token, libraries=records, trash=trash, can_lifecycle=not self.read_only,
                           controller_url=primary["desktop_url"], can_stop_current=not self.read_only and current["is_primary"],
                           current=current, models=[], scheduler_alive=live,
                           recovery=manager_recovery.public_status(self.registry.manager_root))
            if not self.read_only:
                payload["default_parent"] = str(Path.home() / "Documents")
            request.json_response(200, payload)
        except (OSError, ValueError, RuntimeError) as exc:
            request.json_response(400, {"error": str(exc) if not self.read_only else "관리 기록을 읽지 못했습니다. PC에서 확인하세요."})
        return True

    def post(self, request, path):
        if not path.startswith("/api/manager/"):
            return False
        if not self.authorized(request, sending=True):
            request.json_response(403, {"error": "허용되지 않는 관리 요청입니다. 화면을 새로고침하세요."})
            return True
        try:
            if request.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("JSON 설정이 필요합니다.")
            if request.headers.get("Transfer-Encoding") or len(request.headers.get_all("Content-Length", [])) != 1:
                raise ValueError("잘못된 요청 길이입니다.")
            size = int(request.headers["Content-Length"])
            if not 0 < size <= 128_000:
                raise ValueError("설정 내용이 너무 큽니다.")
            value = json.loads(request.rfile.read(size).decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("설정 객체가 필요합니다.")
            self._initialize()
            action = path.rsplit("/", 1)[1]
            if action in {"pick-folder", "create"}:
                if self.read_only:
                    raise ValueError("새 보관함 폴더는 PC 화면에서 만들어 주세요.")
                if action == "pick-folder":
                    result = pick_folder(value.get("path"))
                else:
                    try:
                        occupied = mobile.used_https()
                    except RuntimeError:
                        occupied = []
                    record = self.registry.create(value.get("parent_path"), value.get("folder_name"), value.get("name", ""), occupied)
                    mobile.start_reader(record, self.engine_root, self.registry.manager_root)
                    result = {"id": record["id"], "url": f"http://127.0.0.1:{record['network']['desktop_port']}/"}
            else:
                identifier = value.get("id")
                record = self.registry.get(identifier)
                if not record:
                    raise ValueError("등록되지 않은 보관함입니다.")
                if action in {"lifecycle-preview", "move", "trash", "restore", "purge"}:
                    if self.read_only:
                        raise ValueError("보관함 이동·휴지통·영구삭제는 PC 화면에서 진행해 주세요.")
                    if action == "lifecycle-preview":
                        result = self.lifecycle.preview(identifier, value.get("action"),
                                                        parent_path=value.get("parent_path"), folder_name=value.get("folder_name"))
                    else:
                        token = value.get("confirmation_token")
                        if action == "move":
                            self.lifecycle.move(identifier, value.get("parent_path"), value.get("folder_name"), token)
                            message = "보관함 폴더를 이동했습니다. 다시 시작하면 기존 주소로 열립니다."
                        elif action == "trash":
                            self.lifecycle.trash(identifier, value.get("typed_name"), token)
                            message = "보관함을 휴지통으로 옮겼습니다. 뉴스와 첨부파일은 복원할 수 있습니다."
                        elif action == "restore":
                            self.lifecycle.restore(identifier, token, parent_path=value.get("parent_path"), folder_name=value.get("folder_name"))
                            message = "보관함을 복원했습니다. 다시 시작을 누르면 열람과 예약이 재개됩니다."
                        else:
                            self.lifecycle.purge(identifier, value.get("typed_name"), token)
                            message = "휴지통의 보관함 폴더와 그 안의 파일을 영구삭제했습니다."
                        result = {"message": message}
                elif action in {"stop", "resume"}:
                    if action == "stop":
                        current = self.registry.for_root(self.root)
                        if current and current["id"] == identifier and (self.read_only or not record.get("primary")):
                            primary = next(r for r in self.registry.records() if r.get("primary"))
                            raise ValueError(f"이 화면 자체를 종료하는 작업입니다. 공통 PC 관리 화면 http://127.0.0.1:{primary['network']['desktop_port']}/ 에서 해당 보관함을 중지해 주세요.")
                        mobile.stop_record(self.registry, identifier)
                        message = "뉴스 조사와 모바일 열람을 중지했습니다. 공통 관리 화면은 계속 열려 있습니다." if record.get("primary") else "보관함의 뉴스 조사와 PC·모바일 열람을 중지했습니다."
                    else:
                        mobile.resume_record(self.registry, identifier)
                        message = "보관함을 다시 시작했습니다. 저장된 예약 설정이 적용됩니다."
                    self._network_time = 0
                    for key in ((identifier, False), (identifier, True)):
                        self._readers.pop(key, None)
                    result = {"message": message}
                elif action == "claude-test":
                    test = run_connection_test(self.registry.manager_root, record.get("form"))
                    lead = "" if test["kind"] == "busy" else "Claude 연결을 확인했습니다. " if test["ok"] else "Claude 연결 시험에 실패했습니다. "
                    result = {"test": test, "login": public_login(claude_engine.login_status()),
                              "message": lead + test["message"]}
                elif record.get("state", "active") != "active":
                    raise ValueError("중지되거나 휴지통에 있는 보관함입니다. 먼저 다시 시작해 주세요.")
                elif action == "model":
                    record = self.registry.set_model(identifier, value.get("model"), value.get("effort"), model_catalog())
                    result = {"message": "이 보관함의 모델과 추론 수준을 저장했습니다. 다음 뉴스 생성부터 적용됩니다.",
                              "model": record["form"]["model"], "effort": record["form"]["effort"]}
                elif action == "setup":
                    if runner.status(identifier, self.registry.manager_root).get("status") in {"queued", "running", "cancelling"}:
                        raise ValueError("이 보관함의 뉴스 조사가 대기 중이거나 진행 중입니다. 완료 후 주제·모델 설정을 저장하세요.")
                    form = clean_form(value.get("form"))
                    catalog = model_catalog()
                    if not any(m["id"] == form["model"] and form["effort"] in m["efforts"] for m in catalog):
                        raise ValueError("이 PC에서 확인한 모델과 지원 추론 강도를 선택하세요.")
                    if type(value.get("generate", True)) is not bool:
                        raise ValueError("첫 뉴스 생성 선택을 확인하세요.")
                    checksum = value.get("brief_sha256")
                    if not isinstance(checksum, str) or len(checksum) != 64:
                        raise ValueError("상세 기준 확인 정보가 없습니다. 화면을 새로고침한 뒤 설정을 다시 열어 주세요.")
                    record = self.registry.setup(identifier, form, brief_sha256=checksum)
                    job = runner.enqueue(record, self.engine_root, self.registry.manager_root) if value.get("generate", True) else None
                    result = {"message": ("설정을 저장했습니다. " + job.get("message", "작성 상태를 확인하세요.")) if job else "주제에 맞는 뉴스보관함 설정을 완료했습니다.", "job": job,
                              "availability": runner.availability(record, self.registry.manager_root)}
                elif action == "generate":
                    if not record["configured"]:
                        raise ValueError("먼저 주제와 출처 설정을 완료하세요.")
                    job = runner.enqueue(record, self.engine_root, self.registry.manager_root)
                    result = {"job": job, "message": job.get("message", "작성 상태를 확인하세요."),
                              "availability": runner.availability(record, self.registry.manager_root)}
                elif action == "cancel-generation":
                    job = runner.cancel(record, self.engine_root, self.registry.manager_root, value.get("job_id"))
                    result = {"job": job, "message": job.get("message", "작성 취소 상태를 확인하세요."),
                              "availability": runner.availability(record, self.registry.manager_root)}
                elif action == "schedule":
                    saved = self.registry.set_schedule(identifier, value.get("schedule"))
                    result = {"message": "뉴스 조사 주기를 저장했습니다. 관리 프로그램 실행 중에 적용됩니다.",
                              "schedule": saved["schedule"], "next_run_at": scheduler.next_due(saved)}
                elif action == "schedule-settings":
                    # The top "예약 설정" dialog saves the schedule and the news model together. Both are validated
                    # first; the model is written only when it changed (set_model refuses while a job is pending).
                    spec = schedule_spec(value.get("schedule"))
                    model, effort = value.get("model"), value.get("effort")
                    form = record.get("form", {})
                    changed = (model is not None or effort is not None) and (model, effort) != (form.get("model"), form.get("effort"))
                    if changed:
                        record = self.registry.set_model(identifier, model, effort, model_catalog())
                    try:
                        saved = self.registry.set_schedule(identifier, spec)
                    except ValueError as exc:
                        if changed:
                            raise ValueError("작성 모델은 저장했지만 일정은 저장하지 못했습니다. " + str(exc)) from exc
                        raise
                    form = saved.get("form", {})
                    result = {"message": ("예약 일정과 작성 모델을 저장했습니다. 모델은 다음 뉴스 작성부터 적용됩니다." if changed else
                                          "예약 일정을 저장했습니다. 관리 프로그램 실행 중에 적용됩니다."),
                              "schedule": saved["schedule"], "next_run_at": scheduler.next_due(saved),
                              "model_changed": changed, "form": {"model": form.get("model"), "effort": form.get("effort")},
                              "model_choice": model_choice(form),
                              "availability": runner.availability(saved, self.registry.manager_root)}
                elif action == "mobile":
                    mobile.set_enabled(self.registry, record, value.get("enabled"))
                    self._network_time = 0
                    self._readers.pop((identifier, True), None)
                    result = {"message": "모바일 연결 설정을 확인했습니다."}
                else:
                    request.json_response(404, {"error": "지원하지 않는 관리 작업입니다."})
                    return True
            request.json_response(200, {"ok": True, **result})
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            request.json_response(400, {"error": str(exc) if not self.read_only or isinstance(exc, (ValueError, RuntimeError)) else "PC에서 작업 결과를 확인하세요."})
        return True
