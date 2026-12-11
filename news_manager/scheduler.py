"""Calendar decisions only; queueing and generation are owned by the manager."""
from __future__ import annotations

import datetime as dt
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = dt.timezone.utc
KST = dt.timezone(dt.timedelta(hours=9), "Asia/Seoul")


def calendar(record: dict) -> tuple[dict, dt.tzinfo]:
    spec = record.get("schedule") or {}
    days = spec.get("days", spec.get("weekdays"))
    hour, minute, name = spec.get("hour"), spec.get("minute"), spec.get("timezone", "Asia/Seoul")
    if (not isinstance(days, list) or not days or len(days) > 7
            or any(type(day) is not int or day not in range(7) for day in days)
            or len(set(days)) != len(days) or type(hour) is not int or hour not in range(24)
            or type(minute) is not int or minute not in range(60)):
        raise ValueError("예약 요일과 시각이 올바르지 않습니다.")
    try:
        zone = {"Asia/Seoul": KST, "UTC": UTC}.get(name) or ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError("이 PC에서 예약 시간대를 읽을 수 없습니다.") from exc
    return dict(spec, days=days, hour=hour, minute=minute, timezone=name), zone


def local_now(record: dict, now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(UTC)).astimezone(calendar(record)[1])


def due(record: dict, now: dt.datetime | None = None) -> bool:
    if (record.get("state", "active") != "active" or record.get("lifecycle_error") or record.get("runtime_starting") or record.get("lifecycle_pending")
            or record.get("scheduler_kind") != "manager" or record.get("schedule", {}).get("enabled") is not True):
        return False
    spec, zone = calendar(record)
    current = (now or dt.datetime.now(UTC)).astimezone(zone)
    if current.weekday() not in spec["days"] or (current.hour, current.minute) < (spec["hour"], spec["minute"]):
        return False
    # A schedule that was set or switched on after today's time starts with its next date, as the screen shows.
    try:
        changed = dt.datetime.fromisoformat(record.get("schedule_changed_at") or "")
    except (TypeError, ValueError):
        return True
    if changed.tzinfo is None:
        return True
    return changed.astimezone(zone) <= dt.datetime.combine(current.date(), dt.time(spec["hour"], spec["minute"]), zone)


def next_due(record: dict, now: dt.datetime | None = None) -> str | None:
    if (record.get("state", "active") != "active" or record.get("lifecycle_error") or record.get("runtime_starting") or record.get("lifecycle_pending")
            or record.get("scheduler_kind") != "manager" or record.get("schedule", {}).get("enabled") is not True):
        return None
    spec, zone = calendar(record)
    current = (now or dt.datetime.now(UTC)).astimezone(zone)
    for offset in range(8):
        day = current.date() + dt.timedelta(days=offset)
        if day.weekday() in spec["days"]:
            candidate = dt.datetime.combine(day, dt.time(spec["hour"], spec["minute"]), zone)
            candidate = dt.datetime.fromtimestamp(candidate.timestamp(), zone)
            if candidate > current:
                return candidate.isoformat(timespec="seconds")
    return None


def tick(records, engine_root, manager_root, now: dt.datetime | None = None) -> list[dict]:
    from .runner import enqueue
    results = []
    for record in records:
        try:
            if due(record, now):
                job = enqueue(record, engine_root, manager_root, manual=False, now=now)
                if job.get("newly_queued"):
                    results.append(job)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
            identifier = record.get("id") if isinstance(record, dict) else None
            label = identifier if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier) else "unknown"
            print(f"News manager skipped invalid schedule {label}: {type(exc).__name__}", file=sys.stderr, flush=True)
    return results
