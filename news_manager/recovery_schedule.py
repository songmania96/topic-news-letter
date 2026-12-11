"""Read-only calendar for the opt-in Windows recovery task.

Weekly Windows triggers cannot carry an arbitrary IANA timezone. Reject offset
changes in the coming year rather than silently moving checks outside a library's
day after a DST transition. The application scheduler remains unchanged.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re

from .registry import Registry, read
from .scheduler import UTC, calendar

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _pc_local(instant):
    return instant.astimezone()


def _require_stable_offset(convert, current, label):
    offset = convert(current).utcoffset()
    for days in range(1, 371):
        if convert(current + dt.timedelta(days=days)).utcoffset() != offset:
            raise ValueError(f"{label}의 일광절약시간 또는 시간대 변경은 Windows 주간 자동 복구에서 지원하지 않습니다.")


def _state(root, value):
    value = read(root / "manager_data/recovery-state.json", {}) if value is None else value
    if not isinstance(value, dict):
        raise ValueError("자동 복구 날짜 기록을 읽지 못했습니다.")
    recovered = value.get("recovered_dates", [])
    completed = value.get("completed_windows", {})
    if not isinstance(recovered, (list, tuple, set, dict)) or not isinstance(completed, dict):
        raise ValueError("자동 복구 날짜 기록의 형식이 올바르지 않습니다.")
    dates = {day for day in recovered if isinstance(day, str)
             and (not isinstance(recovered, dict) or recovered[day])}
    return dates, completed


def plan(root, now=None, state=None):
    root = Path(root).resolve()
    current = now or dt.datetime.now(UTC)
    if not isinstance(current, dt.datetime) or current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("자동 복구 계획에는 시간대가 있는 현재 시각이 필요합니다.")
    current = current.astimezone(UTC)
    config = read(root / "config.json", {})
    if not isinstance(config, dict) or not isinstance(config.get("schedule", {}), dict):
        raise ValueError("공통 관리자의 시간대 설정을 읽지 못했습니다.")
    manager_zone = calendar({"schedule": {"weekdays": [0], "hour": 0, "minute": 0,
        "timezone": config.get("schedule", {}).get("timezone", "Asia/Seoul")}})[1]
    manager_day = current.astimezone(manager_zone).date().isoformat()
    recovered, completed = _state(root, state)
    active_windows, triggers = [], []
    eligible = []
    for record in Registry(root, root).records():
        spec = record.get("schedule")
        if (record.get("state", "active") == "active" and record.get("configured") is True
                and record.get("scheduler_kind") == "manager" and isinstance(spec, dict)
                and spec.get("enabled") is True and not any(record.get(key) for key in
                    ("lifecycle_error", "lifecycle_pending", "runtime_starting"))):
            eligible.append(record)
    if eligible:
        _require_stable_offset(_pc_local, current, "PC")
    identifiers, checked_zones = set(), set()
    for record in sorted(eligible, key=lambda item: str(item.get("id", ""))):
        identifier = record.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier) or identifier in identifiers:
            raise ValueError("자동 복구 보관함 식별자가 올바르지 않거나 중복됐습니다.")
        identifiers.add(identifier)
        spec, zone = calendar(record)
        if spec["timezone"] not in checked_zones:
            _require_stable_offset(lambda instant: instant.astimezone(zone), current, spec["timezone"])
            checked_zones.add(spec["timezone"])
        local = current.astimezone(zone)
        today = local.date()

        def due_on(day):
            return dt.datetime.combine(day, dt.time(spec["hour"], spec["minute"]), zone)

        def finished(day, due):
            return (completed.get(identifier + "|" + day.isoformat()) is True
                    or due.astimezone(manager_zone).date().isoformat() in recovered
                    or (day == today and current >= due and manager_day in recovered))

        due = due_on(today)
        end = dt.datetime.combine(today + dt.timedelta(days=1), dt.time(), zone) - dt.timedelta(seconds=1)
        if (today.weekday() in spec["days"] and due <= local <= end
                and manager_day not in recovered and not finished(today, due)):
            active_windows.append({"library_id": identifier, "date": today.isoformat(),
                                   "due_at": due.isoformat(timespec="seconds")})
        for weekday in sorted(spec["days"]):
            for offset in range(371):
                day = today + dt.timedelta(days=offset)
                if day.weekday() != weekday:
                    continue
                due = due_on(day)
                end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), zone) - dt.timedelta(seconds=1)
                if end < local or finished(day, due):
                    continue
                converted = _pc_local(due)
                triggers.append({"id": f"recovery_{identifier}_{weekday}",
                    "start_boundary": converted.isoformat(timespec="seconds"),
                    "weekday": WEEKDAYS[converted.weekday()],
                    "duration": f"PT{int((end - due).total_seconds())}S"})
                break
            else:
                raise ValueError("다음 자동 복구 날짜를 계산하지 못했습니다.")
    active_windows.sort(key=lambda item: (item["due_at"], item["library_id"]))
    payload = {"date": manager_day, "triggers": triggers}
    signature = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {**payload, "active_windows": active_windows, "signature": signature}
