#!/usr/bin/env python3
"""Bookkeeping and atomic publication for one news research run (the manager's Claude session).

This module does not search the web or generate claims. The AI run must perform that
work between begin and complete; failed research must call fail instead.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
import re
import secrets
import sys
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import app

KST = dt.timezone(dt.timedelta(hours=9), "Asia/Seoul")
STALE_HOURS = 6
DEFAULT_SCHEDULE = {"weekdays": [0, 2, 4], "hour": 9, "minute": 0, "timezone": "Asia/Seoul"}


def weekly_schedule() -> tuple[dict, dt.tzinfo]:
    """The local publication calendar. Registration is a separate external action."""
    path = app.ROOT / "config.json"
    config = app.read_json(path) if path.is_file() else {}
    spec = config.get("schedule", DEFAULT_SCHEDULE)
    if not isinstance(spec, dict) or spec.keys() != DEFAULT_SCHEDULE.keys():
        raise ValueError("config.json의 schedule에 weekdays, hour, minute, timezone을 지정하세요.")
    days, hour, minute, name = (spec[key] for key in ("weekdays", "hour", "minute", "timezone"))
    if (not isinstance(days, list) or not 1 <= len(days) <= 7
            or any(type(day) is not int or not 0 <= day < 7 for day in days)
            or len(set(days)) != len(days) or type(hour) is not int or not 0 <= hour < 24
            or type(minute) is not int or not 0 <= minute < 60):
        raise ValueError("요일은 월요일 0~일요일 6, 시각은 24시간제로 설정하세요.")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+/-]{0,80}", name):
        raise ValueError("config.json의 timezone에 IANA 시간대 이름을 지정하세요.")
    fixed = {"Asia/Seoul": KST, "UTC": dt.timezone.utc}
    try:
        zone = fixed[name] if name in fixed else ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"이 PC에서 시간대 {name}을 읽을 수 없습니다. 시간대 이름과 시간대 데이터 설치 여부를 확인하세요.") from exc
    return dict(spec, weekdays=sorted(days)), zone


def schedule_label(spec: dict) -> str:
    days = "·".join("월화수목금토일"[day] for day in spec["weekdays"])
    return f"{days} {spec['hour']:02d}:{spec['minute']:02d} {spec['timezone']}"


def now() -> dt.datetime:
    return dt.datetime.now(weekly_schedule()[1])


def stamp() -> str:
    return now().isoformat(timespec="seconds")


def _load_state(data_dir: Path) -> dict:
    path = data_dir / "update_status.json"
    if path.exists():
        return app.read_json(path)
    return {"status": "idle", "message": "아직 로컬 뉴스 생성 기록이 없습니다.",
            "last_attempt_at": None, "last_success_at": None,
            "last_success_date": None, "started_at": None, "finished_at": None}


def _save_state(data_dir: Path, state: dict) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    # The aggregate is authoritative. A failure in optional history storage must
    # not leave a new running token on disk that begin could not return.
    run_id = state.get("run_id")
    if run_id:
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("실행 기록의 run_id가 올바르지 않습니다.")
    state.pop("history_warning", None)
    if run_id:
        runs = data_dir / ".runs"
        try:
            runs.mkdir(exist_ok=True)
            app.write_json(runs / (run_id + ".json"), state)
        except OSError as error:
            state["history_warning"] = str(error)
            state["message"] = state.get("message", "") + " 실행별 보조 기록 저장 실패: " + str(error)
            if state.get("status") == "success":
                state["status"] = "saved_with_warning"
    app.write_json(data_dir / "update_status.json", state)


def _reconcile(state: dict, data_dir: Path) -> dict:
    """Recover a committed issue if a process died before updating its status."""
    state = copy.deepcopy(state)
    state["stale"] = False
    if state.get("status") not in ("running", "failed", "interrupted", "cancelled"):
        return state
    day = state.get("date", "")
    path = data_dir / day / "issue.json" if app.is_date(day) else None
    if path and path.is_file():
        issue = app.read_json(path)
        provenance = issue.get("provenance", {})
        if provenance.get("generation_run_id") == state.get("run_id"):
            state.update(status="saved_with_warning", message="뉴스는 저장됐습니다. 중단된 실행의 DOI 색인·상태 확인이 필요합니다.",
                         last_success_at=provenance.get("generated_at"), last_success_date=day,
                         finished_at=provenance.get("generated_at"))
            return state
    if app.is_date(day) and app.publication_on_date(data_dir, day):
        # The published folder may already have been deliberately removed. A
        # durable date receipt still makes cancellation/retry too late.
        state.update(status="saved_with_warning", last_success_date=day,
                     message="이 날짜의 발행 이력을 확인했습니다. 삭제한 호를 다시 발행하지 않습니다.")
        return state
    if state.get("status") != "running":
        return state
    try:
        age = now() - dt.datetime.fromisoformat(state["started_at"])
        stale = age > dt.timedelta(hours=STALE_HOURS)
    except (ValueError, KeyError, TypeError):
        stale = True
    if stale:
        state.update(status="interrupted", stale=True,
                     message="생성 시작 후 6시간 동안 완료 기록이 없습니다. 실행이 중단되었거나 지연됐습니다.")
    return state


def read_status(data_dir: Path) -> dict:
    try:
        state = _reconcile(_load_state(data_dir), data_dir)
    except (ValueError, OSError, TypeError) as error:
        state = {"status": "failed", "message": "상태 기록을 읽지 못했습니다: " + str(error),
                 "last_success_at": None, "last_success_date": None}
    state.update(data_dir=str(data_dir.resolve()), timezone=weekly_schedule()[0]["timezone"])
    state.pop("run_id", None)
    state.pop("manager_job_id", None)
    state.pop("manager_recovery", None)
    try:
        state["schedule"] = app.read_json(data_dir / "automation.json") if (data_dir / "automation.json").exists() else None
    except (ValueError, OSError):
        state["schedule"] = None
    return state


def scheduled_gate() -> dict | None:
    """Hold early scheduler dispatches without creating a run or a lock file."""
    spec, zone = weekly_schedule()
    current = now().astimezone(zone)
    start = dt.time(spec["hour"], spec["minute"], tzinfo=zone)
    for offset in range(8):
        day = current.date() + dt.timedelta(days=offset)
        if day.weekday() not in spec["weekdays"]:
            continue
        # A nonexistent spring-forward time rolls forward by the DST gap.
        candidate = dt.datetime.fromtimestamp(dt.datetime.combine(day, start).timestamp(), zone)
        wait = candidate.timestamp() - current.timestamp()
        if offset == 0 and wait <= 0:
            return None
        return {"status": "not_due", "retry_at": candidate.isoformat(timespec="seconds"),
                "wait_seconds": math.ceil(wait),
                "message": f"설정한 조사 시작 시각({schedule_label(spec)})을 기다립니다."}
    raise RuntimeError("다음 예약 시각을 계산하지 못했습니다.")


def begin(data_dir: Path, scheduled: bool = False, job_id: str | None = None,
          recovery_token: str | None = None) -> dict:
    profile = app.read_json(app.ROOT / "profile.json")
    if profile.get("kind", "research") == "general":
        sources = profile.get("allowed_sources")
        if not isinstance(sources, list) or not sources or any(not app.https_source(s) for s in sources):
            raise RuntimeError("먼저 뉴스 주제와 허용 출처를 설정하세요.")
    elif "설정 필요" in app.editorial_policy()["journals"]:
        raise RuntimeError("먼저 뉴스 주제와 우선 저널을 설정하세요.")
    if job_id is not None and not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValueError("작업 식별자가 올바르지 않습니다.")
    if scheduled:
        gate = scheduled_gate()
        if gate is not None:
            return gate
    with app.file_lock(data_dir, ".generation.lock"):
        state = _reconcile(_load_state(data_dir), data_dir)
        if state.get("status") == "running":
            raise RuntimeError("다른 뉴스 생성이 진행 중입니다. 중복 실행을 시작하지 않았습니다.")
        if state.get("stale") or state.get("status") == "saved_with_warning":
            _save_state(data_dir, state)
        day = now().date().isoformat()
        if app.publication_on_date(data_dir, day) or (data_dir / day).exists():
            return {"status": "already_exists", "date": day, "data_dir": str(data_dir),
                    "message": "오늘은 이미 발행했습니다. 기사를 삭제해도 같은 날짜를 다시 생성하지 않습니다."}
        recovery = state.get("manager_recovery") or {}
        if recovery_token is not None:
            if (not job_id or state.get("manager_job_id") != job_id
                    or state.get("status") != "interrupted" or state.get("date") != day
                    or state.get("manager_recovery_count", 0) != 0
                    or not isinstance(recovery_token, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", recovery_token)
                    or not secrets.compare_digest(str(recovery.get("token", "")), recovery_token)):
                raise RuntimeError("중단된 작업의 복구 허가가 일치하지 않습니다. 새 실행을 시작하지 않았습니다.")
        elif job_id and state.get("manager_job_id") == job_id:
            # An orphaned begin helper may arrive after recover revoked its job.
            # Only the newly granted attempt may create another publication token.
            raise RuntimeError("이미 시작하거나 종료한 작업입니다. 복구 허가 없이 다시 시작하지 않습니다.")
        if scheduled and state.get("date") == day and state.get("status") in ("cancelled", "failed", "interrupted"):
            return {"status": "already_attempted", "date": day,
                    "message": "오늘 중단된 생성을 자동으로 다시 시작하지 않습니다. 필요하면 직접 다시 생성하세요."}
        instant = stamp()
        state.update(status="running", message="웹 조사와 뉴스 작성을 시작했습니다.",
                     run_id=secrets.token_hex(16), date=day, started_at=instant,
                     last_attempt_at=instant, finished_at=None, stale=False, manager_job_id=job_id,
                     manager_recovery_count=1 if recovery_token is not None else 0)
        state.pop("manager_recovery", None)
        _save_state(data_dir, state)
        return {"status": "running", "run_id": state["run_id"], "date": day,
                "data_dir": str(data_dir), "started_at": instant,
                "history_warning": state.get("history_warning")}


def _active(data_dir: Path, run_id: str) -> dict:
    state = _load_state(data_dir)
    if state.get("status") != "running" or not secrets.compare_digest(state.get("run_id", ""), run_id):
        raise RuntimeError("현재 실행과 run-id가 일치하지 않습니다. 파일을 변경하지 않았습니다.")
    return state


def fail(data_dir: Path, run_id: str, message: str) -> dict:
    with app.file_lock(data_dir, ".generation.lock"):
        state = _active(data_dir, run_id)
        recovered = _reconcile(state, data_dir)
        if recovered.get("status") == "saved_with_warning":
            state = recovered
            state["message"] += " " + message.strip()
        else:
            state.update(status="failed", message=message.strip() or "실행이 실패했습니다.", finished_at=stamp())
        _save_state(data_dir, state)
        return read_status(data_dir)


def cancel(data_dir: Path, run_id: str | None = None, job_id: str | None = None) -> dict:
    """Revoke exactly one run under the publication lock, never a newer token."""
    if not run_id and not job_id:
        raise ValueError("취소할 실행 또는 작업 식별자가 필요합니다.")
    with app.file_lock(data_dir, ".generation.lock"):
        state = _load_state(data_dir)
        if ((run_id and not secrets.compare_digest(str(state.get("run_id", "")), run_id))
                or (job_id and state.get("manager_job_id") != job_id)):
            return {"status": "not_active", "message": "이 작업의 진행 중인 실행이 없습니다."}
        recovered = _reconcile(state, data_dir)
        if recovered.get("status") in ("success", "saved_with_warning"):
            _save_state(data_dir, recovered)
            return dict(read_status(data_dir), too_late=True,
                        message="이미 발행이 완료되어 취소하지 않았습니다.")
        if recovered.get("status") not in ("running", "interrupted", "cancelled"):
            return dict(read_status(data_dir), too_late=False)
        state.update(status="cancelled", message="뉴스 생성을 취소했습니다. 작성 중인 자료는 발행하지 않았습니다.",
                     finished_at=stamp(), stale=False)
        _save_state(data_dir, state)
        return dict(read_status(data_dir), too_late=False)


def recover(data_dir: Path, job_id: str, day: str, run_id: str | None = None, *, retry: bool = True) -> dict:
    """Fence a dead manager's job before granting one fresh research attempt.

    The caller must own the manager worker lock. This operation is idempotent
    across a crash before the queue records the grant; failed/cancelled runs
    never receive one. Even a crash before begin gets a tombstone, preventing
    a delayed old begin helper from creating an unrevoked publication token.
    """
    if (not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id)
            or not app.is_date(day)
            or (run_id is not None and (not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id)))):
        raise ValueError("복구할 작업·날짜·실행 식별자가 올바르지 않습니다.")
    with app.file_lock(data_dir, ".generation.lock"):
        state = _load_state(data_dir)
        today = now().date().isoformat()
        if app.publication_on_date(data_dir, day):
            if state.get("manager_job_id") == job_id and state.get("date") == day:
                _save_state(data_dir, _reconcile(state, data_dir))
            return {"status": "saved_with_warning", "date": day, "current_date": today,
                    "retryable": False, "message": "이미 발행한 뉴스를 확인했습니다. 중복 생성하지 않습니다."}
        owned = state.get("manager_job_id") == job_id
        if run_id is not None and (not owned or not secrets.compare_digest(str(state.get("run_id", "")), run_id)):
            return {"status": "not_active", "retryable": False}
        marker = state.get("manager_recovery") or {}
        if owned and state.get("status") == "interrupted" and marker.get("date") == day:
            # Reuse the durable grant if the manager died between file and DB commits.
            if not retry:
                marker["token"] = None
                _save_state(data_dir, state)
        elif owned and state.get("status") == "running":
            marker = {"date": day, "token": secrets.token_hex(16)}
            state.update(status="interrupted", finished_at=stamp(), stale=False,
                         message="관리 프로그램 중단으로 이전 실행을 폐기했습니다.", manager_recovery=marker)
            _save_state(data_dir, state)
        elif not owned and run_id is None and state.get("status") in ("idle", "failed", "cancelled", "success", "saved_with_warning"):
            # No matching begin committed. Preserve success metadata, but not
            # another job's run ID or any candidate draft.
            marker = {"date": day, "token": secrets.token_hex(16)}
            state.pop("run_id", None)
            state.update(status="interrupted", date=day, manager_job_id=job_id,
                         manager_recovery=marker, manager_recovery_count=0, stale=False,
                         finished_at=stamp(), message="시작 전 중단된 관리 작업을 폐기했습니다.")
            _save_state(data_dir, state)
        else:
            return {"status": state.get("status", "not_active"), "retryable": False}
        token = marker.get("token")
        if not retry and token is not None:
            marker["token"] = token = None
            _save_state(data_dir, state)
        retryable = (state.get("date") == day == today and state.get("manager_recovery_count", 0) == 0
                     and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token) is not None)
        return {"status": "interrupted", "date": state.get("date"), "current_date": today,
                "retryable": retryable, "recovery_token": token if retryable else None,
                "message": state.get("message", "관리 프로그램이 중단되었습니다.")}


def complete(data_dir: Path, run_id: str, source: Path) -> dict:
    with app.file_lock(data_dir, ".generation.lock"):
        state = _active(data_dir, run_id)
        try:
            if app.publication_on_date(data_dir, state["date"]):
                raise ValueError("이 날짜는 이미 발행했습니다. 삭제한 기사도 같은 날 다시 생성하지 않습니다.")
            issue = app.read_json(source)
            if issue.get("date") != state["date"] or issue.get("date") != now().date().isoformat():
                raise ValueError("뉴스 날짜는 설정한 시간대의 실제 작성일과 같아야 합니다. 날짜가 바뀌면 새로 실행하세요.")
            errors = app.validate_issue(issue)
            if errors:
                raise ValueError(" / ".join(errors))
            provenance = issue.get("provenance", {})
            if provenance.get("kind") != "web_researched" or provenance.get("checked_at") != issue["date"]:
                raise ValueError("실제 웹 조사 provenance.kind=web_researched와 오늘 checked_at 기록이 필요합니다.")
            if not str(provenance.get("note", "")).strip():
                raise ValueError("웹 확인 범위와 DOI/원출처 중복 점검 범위를 provenance.note에 기록하세요.")
            for article in issue["articles"]:
                if not article.get("sources") and not (app.article_kind(issue, article) == "general"
                                                       and app.https_source(article.get("source_url"))):
                    raise ValueError("기사별로 실제 확인한 공개 출처 URL이 필요합니다.")
                if not article.get("illustration_svg") and not article.get("illustration"):
                    raise ValueError("기사별 설명용 개념도가 필요합니다.")
            published_at = stamp()
            provenance.update(generation_run_id=run_id, generated_at=published_at)
            issue["provenance"] = provenance
            result = {}
            evidence_files = tuple(name for name in ("research-evidence.md", "runtime-evidence.json")
                                   if (source.parent / name).exists())
            destination = app.import_issue(issue, data_dir, source.parent, result, evidence_files=evidence_files)
        except Exception as error:
            state.update(status="failed", message=str(error), finished_at=stamp())
            _save_state(data_dir, state)
            raise
        warning = result.get("index_warning")
        state.update(status="saved_with_warning" if warning else "success",
                     message=("뉴스 저장 완료. 중복 색인 갱신 실패: " + warning) if warning else "웹 조사 뉴스와 그림을 보관함에 저장했습니다.",
                     finished_at=stamp(), last_success_at=published_at,
                     last_success_date=issue["date"], destination=str(destination))
        _save_state(data_dir, state)
        return read_status(data_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description="뉴스 생성 상태 기록 및 안전한 저장")
    parser.add_argument("--library-root", type=Path)
    parser.add_argument("--manager-root", type=Path)
    parser.add_argument("--data-dir", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("begin")
    start.add_argument("--scheduled", action="store_true", help="config.json의 조사 요일과 시작 시각 적용")
    start.add_argument("--job-id")
    start.add_argument("--recovery-token")
    commands.add_parser("status")
    finish = commands.add_parser("complete")
    finish.add_argument("--run-id", required=True)
    finish.add_argument("--issue", type=Path, required=True)
    failure = commands.add_parser("fail")
    failure.add_argument("--run-id", required=True)
    failure.add_argument("--message", required=True)
    cancellation = commands.add_parser("cancel")
    cancellation.add_argument("--run-id")
    cancellation.add_argument("--job-id")
    recovery = commands.add_parser("recover")
    recovery.add_argument("--job-id", required=True)
    recovery.add_argument("--date", required=True)
    recovery.add_argument("--run-id")
    recovery.add_argument("--no-retry", action="store_true")
    args = parser.parse_args()
    try:
        app.configure_roots(args.library_root, args.manager_root)
        data_dir = app.resolve_data_dir(args.data_dir)
        if args.command == "begin":
            result = begin(data_dir, scheduled=args.scheduled, job_id=args.job_id, recovery_token=args.recovery_token)
        elif args.command == "complete":
            result = complete(data_dir, args.run_id, args.issue.expanduser().resolve())
        elif args.command == "fail":
            result = fail(data_dir, args.run_id, args.message)
        elif args.command == "cancel":
            result = cancel(data_dir, args.run_id, args.job_id)
        elif args.command == "recover":
            result = recover(data_dir, args.job_id, args.date, args.run_id, retry=not args.no_retry)
        else:
            result = read_status(data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        print(json.dumps({"status": "error", "message": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
