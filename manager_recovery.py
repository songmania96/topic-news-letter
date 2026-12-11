"""Opt-in Windows-owned manager recovery; planning never registers a task.

The task runs the manager in its own foreground process. It does not schedule
news itself, store passwords, elevate the manager, or change power settings.
"""
from __future__ import annotations

import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET

from news_manager import daemon
from news_manager.registry import library_id, read, write
from news_manager import recovery_schedule

ENGINE_ROOT = Path(__file__).resolve().parent
NS = 'http://schemas.microsoft.com/windows/2004/02/mit/task'
ET.register_namespace('', NS)
CONTROL = 'recovery-control.json'

# Paths and XML are passed as JSON data, never interpolated into PowerShell code.
TASK_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
try {
    $request = $env:NEWS_RECOVERY_REQUEST | ConvertFrom-Json
    if ($request.mode -eq 'identity') {
        @{sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value} | ConvertTo-Json -Compress
        exit 0
    }
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $folder = $service.GetFolder('\')
    if ($request.mode -eq 'validate') {
        # TASK_VALIDATE_ONLY=1 checks the XML without registering anything.
        $null = $folder.RegisterTask($request.name, $request.xml, 1, $request.sid, $null, 3, $null)
        @{validated=$true; registered=$false} | ConvertTo-Json -Compress
        exit 0
    }
    $existing = $null
    try { $existing = $folder.GetTask($request.name) }
    catch {
        if ($_.Exception.HResult -ne -2147024894) { throw }
    }
    if ($request.mode -eq 'query') {
        if ($null -eq $existing) { @{registered=$false} | ConvertTo-Json -Compress }
        else {
            @{registered=$true; enabled=[bool]$existing.Enabled; state=[int]$existing.State;
              last_result=[int64]$existing.LastTaskResult;
              last_run=$existing.LastRunTime.ToString('o'); next_run=$existing.NextRunTime.ToString('o');
              xml=$existing.Xml} | ConvertTo-Json -Compress -Depth 5
        }
        exit 0
    }
    if ($request.mode -eq 'install') {
        if ($null -ne $existing) { throw 'A task with this name already exists; it was not overwritten.' }
        $created = $folder.RegisterTask($request.name, $request.xml, 2, $request.sid, $null, 3, $null)
        @{registered=$true; xml=$created.Xml} | ConvertTo-Json -Compress -Depth 5
        exit 0
    }
    if ($null -eq $existing) { throw 'The approved recovery task is not registered.' }
    # Recheck exact ownership immediately before any operation on a saved task.
    if ($existing.Xml -ne $request.expected_xml) { throw 'Task changed since it was checked; no action taken.' }
    if ($request.mode -eq 'update') {
        $task = $folder.RegisterTask($request.name, $request.xml, 4, $request.sid, $null, 3, $null)
        @{updated=$true; xml=$task.Xml} | ConvertTo-Json -Compress
    }
    elseif ($request.mode -eq 'start') {
        $null = $existing.Run($null)
        @{started=$true} | ConvertTo-Json -Compress
    } elseif ($request.mode -eq 'remove') {
        $folder.DeleteTask($request.name, 0)
        @{removed=$true} | ConvertTo-Json -Compress
    } else { throw 'Unsupported recovery operation.' }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
'''


def powershell(payload: dict) -> dict:
    if os.name != 'nt':
        raise RuntimeError('Windows 작업 스케줄러는 Windows에서만 설정할 수 있습니다.')
    executable = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run([str(executable), '-NoProfile', '-NonInteractive', '-Command', TASK_SCRIPT],
        env=dict(os.environ, NEWS_RECOVERY_REQUEST=json.dumps(payload, ensure_ascii=True)),
        stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8', errors='replace', timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError('Windows 복구 작업 확인 실패: ' + result.stderr.strip()[:1500])
    return json.loads(result.stdout.lstrip('\ufeff'))


def manager_root(value) -> Path:
    root = Path(value).expanduser().resolve()
    if not root.is_dir() or not (root / 'config.json').is_file():
        raise ValueError('기존 공통 뉴스 관리자 폴더를 지정하세요.')
    config = read(root / 'config.json', {})
    registry = read(root / 'manager_data/libraries.json', {})
    if config.get('manager', {}).get('enabled') is not True or not registry.get('libraries'):
        raise ValueError('이미 설정된 공통 뉴스 관리자에서만 자동 복구를 사용할 수 있습니다.')
    return root


def plan(root, sid: str, pythonw: Path | None = None, current: dt.datetime | None = None,
         *, require_executable=True) -> dict:
    root = manager_root(root)
    if not isinstance(sid, str) or not re.fullmatch(r'S-1-[0-9-]{3,160}', sid):
        raise ValueError('현재 Windows 사용자 식별자를 확인하지 못했습니다.')
    pythonw = (pythonw or Path(sys.executable).with_name('pythonw.exe')).resolve()
    if require_executable and not pythonw.is_file():
        raise ValueError('현재 Python 설치의 pythonw.exe를 찾지 못했습니다. 프로그램 설치는 별도 승인이 필요합니다.')
    identifier = library_id(root)[:12]
    name = 'ResearchNews-ManagerRecovery-' + identifier
    marker = 'ResearchNews manager recovery v2:' + identifier
    instant = current or dt.datetime.now().astimezone()
    state = read(root / 'manager_data/recovery-state.json', {})
    calendar = recovery_schedule.plan(root, now=instant, state=state)
    arguments = subprocess.list2cmdline(['-X', 'utf8', str(ENGINE_ROOT / 'manager_recovery.py'),
                                       'run', '--manager-root', str(root)])
    task = ET.Element(f'{{{NS}}}Task', version='1.2')

    def add(parent, tag, text=None, **attrs):
        node = ET.SubElement(parent, f'{{{NS}}}{tag}', attrs)
        if text is not None:
            node.text = str(text)
        return node

    info = add(task, 'RegistrationInfo')
    add(info, 'Description', marker + '\n' + str(root))
    add(info, 'URI', '\\' + name)
    triggers = add(task, 'Triggers')
    for spec in calendar['triggers']:
        timer = add(triggers, 'CalendarTrigger', id=spec['id'])
        if int(spec['duration'][2:-1]) >= 300:
            repetition = add(timer, 'Repetition')
            add(repetition, 'Interval', 'PT5M')
            add(repetition, 'Duration', spec['duration'])
            add(repetition, 'StopAtDurationEnd', 'false')
        add(timer, 'StartBoundary', spec['start_boundary'])
        add(timer, 'Enabled', 'true')
        weekly = add(timer, 'ScheduleByWeek')
        add(weekly, 'WeeksInterval', '1')
        add(add(weekly, 'DaysOfWeek'), spec['weekday'])
    verification = state.get('verification') or {}
    if verification.get('active') is True and dt.datetime.fromisoformat(verification['expires_at']) > instant:
        timer = add(triggers, 'TimeTrigger', id='ApprovedRecoveryTest')
        add(timer, 'StartBoundary', verification['fire_at'])
        add(timer, 'EndBoundary', verification['expires_at'])
        add(timer, 'Enabled', 'true')
    principals = add(task, 'Principals')
    principal = add(principals, 'Principal', id='Owner')
    add(principal, 'UserId', sid)
    add(principal, 'LogonType', 'InteractiveToken')
    add(principal, 'RunLevel', 'LeastPrivilege')
    settings = add(task, 'Settings')
    for key, value in [('MultipleInstancesPolicy', 'Parallel'), ('DisallowStartIfOnBatteries', 'false'),
                       ('StopIfGoingOnBatteries', 'false'), ('StartWhenAvailable', 'false'),
                       ('RunOnlyIfNetworkAvailable', 'false'), ('AllowStartOnDemand', 'true'),
                       ('Enabled', 'true' if len(triggers) else 'false'), ('Hidden', 'false'), ('WakeToRun', 'false'),
                       ('ExecutionTimeLimit', 'PT0S')]:
        add(settings, key, value)
    actions = add(task, 'Actions', Context='Owner')
    action = add(actions, 'Exec')
    add(action, 'Command', str(pythonw))
    add(action, 'Arguments', arguments)
    add(action, 'WorkingDirectory', str(ENGINE_ROOT))
    ET.indent(task)
    return {'task_name': name, 'marker': marker, 'manager_root': str(root), 'engine_root': str(ENGINE_ROOT),
            'sid': sid, 'pythonw': str(pythonw), 'arguments': arguments, 'interval_minutes': 5,
            'mode': 'scheduled_window', 'logon_trigger': False, 'wake_pc': False, 'elevated': False,
            'schedule_signature': calendar['signature'], 'calendar': calendar,
            'xml': ET.tostring(task, encoding='unicode')}


def owned(xml: str, proposal: dict) -> bool:
    try:
        task = ET.fromstring(xml)
        get = lambda path: task.findtext(path, namespaces={'t': NS})
        return (get('t:RegistrationInfo/t:Description') == proposal['marker'] + '\n' + proposal['manager_root']
                and get('t:Actions/t:Exec/t:Command') == proposal['pythonw']
                and get('t:Actions/t:Exec/t:Arguments') == proposal['arguments']
                and get('t:Actions/t:Exec/t:WorkingDirectory') == proposal['engine_root']
                and get('t:Principals/t:Principal/t:UserId') == proposal['sid']
                and get('t:Principals/t:Principal/t:LogonType') == 'InteractiveToken'
                # Windows omits the schema-default least-privilege value when
                # serializing a registered task. HighestAvailable stays explicit.
                and get('t:Principals/t:Principal/t:RunLevel') in (None, 'LeastPrivilege')
                and len(task.findall('t:Actions/*', {'t': NS})) == 1)
    except (ET.ParseError, KeyError, TypeError):
        return False


def task_status(proposal: dict) -> dict:
    value = powershell({'mode': 'query', 'name': proposal['task_name']})
    if value.get('registered'):
        value['owned'] = owned(value.get('xml', ''), proposal)
        value['runtime_exists'] = Path(proposal['pythonw']).is_file()
    return value


def existing_plan(root, sid):
    """Inspect/remove the approved task even if an update changed Python paths."""
    root = manager_root(root)
    control = read(root / 'manager_data' / CONTROL, {})
    if control.get('enabled') is True:
        if (control.get('manager_root') != str(root) or control.get('engine_root') != str(ENGINE_ROOT)
                or control.get('sid') != sid or not isinstance(control.get('pythonw'), str)):
            raise ValueError('등록된 복구 작업의 사용자·폴더 정보를 확인하세요.')
        return plan(root, sid, Path(control['pythonw']), require_executable=False)
    return plan(root, sid)


def install(proposal: dict) -> dict:
    """Call only after the owner approves this exact Windows setting change."""
    current = task_status(proposal)
    if current.get('registered'):
        raise RuntimeError('같은 이름의 Windows 작업이 이미 있습니다. 덮어쓰지 않았습니다.')
    powershell({'mode': 'validate', 'name': proposal['task_name'], 'xml': proposal['xml'], 'sid': proposal['sid']})
    root = manager_root(proposal['manager_root'])
    control = root / 'manager_data' / CONTROL
    previous = control.read_bytes() if control.exists() else None
    write(control, {'enabled': True, 'task_name': proposal['task_name'], 'engine_root': proposal['engine_root'],
                    'manager_root': str(root), 'pythonw': proposal['pythonw'], 'sid': proposal['sid'],
                    'mode': 'scheduled_window', 'interval_minutes': 5,
                    'schedule_signature': proposal['schedule_signature'],
                    'sync_ok': True, 'last_sync_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                    'next_check_at': next_check(proposal),
                    'requested_at': dt.datetime.now(dt.timezone.utc).isoformat()})
    try:
        powershell({'mode': 'install', 'name': proposal['task_name'], 'xml': proposal['xml'], 'sid': proposal['sid']})
    except Exception:
        # A lost response may follow a successful registration: do not disable
        # an existing owned task and then falsely report clean rollback.
        try:
            check = task_status(proposal)
        except Exception:
            raise RuntimeError('등록 결과를 확인하지 못했습니다. 같은 이름의 작업을 확인한 뒤 다시 진행하세요.')
        if check.get('registered'):
            raise RuntimeError('작업이 존재하지만 등록 결과를 확인하지 못했습니다. 상태를 먼저 확인하세요.')
        if previous is None:
            control.unlink(missing_ok=True)
        else:
            control.write_bytes(previous)
        raise
    result = task_status(proposal)
    if not result.get('registered') or not result.get('owned'):
        raise RuntimeError('등록한 복구 작업을 다시 확인하지 못했습니다. 상태를 확인하세요.')
    return result


def remove(proposal: dict) -> dict:
    current = task_status(proposal)
    if not current.get('registered'):
        return {'removed': False, 'message': '등록된 복구 작업이 없습니다.'}
    if not current.get('owned'):
        raise RuntimeError('이 프로그램 소유로 확인되지 않는 작업은 변경하지 않습니다.')
    result = powershell({'mode': 'remove', 'name': proposal['task_name'], 'expected_xml': current['xml']})
    write(Path(proposal['manager_root']) / 'manager_data' / CONTROL, {'enabled': False})
    return result


def lease_held(root) -> bool:
    path = Path(root) / 'manager_data/daemon.sqlite3'
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)) as connection:
        try:
            connection.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as error:
            if 'locked' in str(error).lower():
                return True
            raise
        connection.rollback()
    return False


def next_check(proposal):
    instant = dt.datetime.now().astimezone()
    values = []
    for item in proposal['calendar']['triggers']:
        start = dt.datetime.fromisoformat(item['start_boundary'])
        duration = int(item['duration'][2:-1])
        candidate = start
        if start <= instant:
            seconds = ((instant - start).total_seconds() // 300 + 1) * 300
            candidate = start + dt.timedelta(seconds=seconds)
            if duration < 300 or candidate > start + dt.timedelta(seconds=duration):
                candidate = start + dt.timedelta(days=7)
        values.append(candidate)
    return min(values).isoformat(timespec='seconds') if values else None


def _state_lock(root):
    import app
    return app.file_lock(Path(root) / 'manager_data', '.recovery.lock')


def _error(root, exc):
    try:
        with (Path(root) / 'manager_data/recovery-errors.log').open('a', encoding='utf-8') as log:
            log.write(json.dumps({'time': dt.datetime.now(dt.timezone.utc).isoformat(), 'pid': os.getpid(),
                                  'event': 'windows_recovery_error', 'exception': type(exc).__name__,
                                  'message': str(exc)}, ensure_ascii=False) + '\n')
    except OSError:
        pass


def sync(root, *, force=False):
    """Mirror only this manager's approved task after a home-calendar change."""
    root = Path(root).resolve()
    with _state_lock(root):
        control_path = root / 'manager_data' / CONTROL
        control = read(control_path, {})
        if control.get('enabled') is not True:
            return False
        try:
            proposal = existing_plan(root, control['sid'])
            if not force and control.get('sync_ok') is True and control.get('schedule_signature') == proposal['schedule_signature']:
                return True
            current = task_status(proposal)
            if not current.get('registered') or not current.get('owned'):
                raise RuntimeError('등록한 복구 작업을 확인하지 못했습니다. Windows 예약을 확인하세요.')
            powershell({'mode': 'update', 'name': proposal['task_name'], 'xml': proposal['xml'],
                        'sid': proposal['sid'], 'expected_xml': current['xml']})
            control.update(sync_ok=True, sync_error=None, schedule_signature=proposal['schedule_signature'],
                           last_sync_at=dt.datetime.now(dt.timezone.utc).isoformat(), next_check_at=next_check(proposal))
            write(control_path, control)
            return True
        except Exception as exc:
            control.update(sync_ok=False, sync_error=str(exc)[:1000])
            write(control_path, control)
            _error(root, exc)
            return False


def public_status(root):
    """Disk-only status for the home screen, never a Windows task operation."""
    try:
        control = read(Path(root) / 'manager_data' / CONTROL, {})
        state = read(Path(root) / 'manager_data/recovery-state.json', {})
        enabled = control.get('enabled') is True
        ok = control.get('sync_ok') is True
        message = ('홈 예약 시각부터 5분 간격 · 당일 복구 1회 후 확인 종료' if ok else
                   '홈 예약과 자동 복구 일정의 동기화 확인 필요: ' + str(control.get('sync_error', '등록 상태 확인 필요')))
        return {'enabled': enabled, 'mode': 'scheduled_window', 'interval_minutes': 5,
                'sync_ok': ok, 'message': message, 'last_recovery_at': state.get('last_recovery_at'),
                'last_sync_at': control.get('last_sync_at'), 'next_check_at': control.get('next_check_at')}
    except (OSError, ValueError, TypeError):
        return {'enabled': True, 'mode': 'scheduled_window', 'interval_minutes': 5, 'sync_ok': False,
                'message': '자동 복구 상태 파일 확인이 필요합니다.', 'last_recovery_at': None,
                'last_sync_at': None, 'next_check_at': None}


def _finished_windows(root, windows):
    path = root / 'manager_data/jobs/queue.sqlite3'
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as connection:
        finished = []
        for window in windows:
            row = connection.execute('SELECT status FROM jobs WHERE library_id=? AND date=? '
                                     'ORDER BY created_at DESC,rowid DESC LIMIT 1',
                                     (window['library_id'], window['date'])).fetchone()
            if row and row[0] in ('success', 'already_exists', 'failed', 'cancelled'):
                finished.append(window['library_id'] + '|' + window['date'])
        return finished


def _ready(root, day, verification=False):
    with _state_lock(root):
        path = root / 'manager_data/recovery-state.json'
        state = read(path, {})
        instant = dt.datetime.now(dt.timezone.utc).isoformat()
        if verification:
            state.setdefault('verification', {}).update(active=False, completed_at=instant, recovered_pid=os.getpid())
        else:
            dates = set(state.get('recovered_dates', []))
            dates.add(day)
            state.update(recovered_dates=sorted(dates)[-60:], last_recovery_at=instant)
        state.pop('pending_recovery', None)
        write(path, state)
    # Once a recovery succeeds, remove that day's remaining check triggers.
    sync(root, force=True)


def arm_test(root):
    """Explicitly requested one-off interruption test; no change to news dates."""
    root = manager_root(root)
    control = read(root / 'manager_data' / CONTROL, {})
    proposal = existing_plan(root, control.get('sid'))
    status = task_status(proposal)
    if not status.get('registered') or not status.get('owned') or control.get('enabled') is not True:
        raise RuntimeError('승인하여 등록한 복구 작업이 있어야 시험할 수 있습니다.')
    instant = dt.datetime.now().astimezone()
    with _state_lock(root):
        path = root / 'manager_data/recovery-state.json'
        state = read(path, {})
        state['verification'] = {'active': True, 'fire_at': (instant + dt.timedelta(seconds=45)).isoformat(timespec='seconds'),
                                 'expires_at': (instant + dt.timedelta(minutes=10)).isoformat(timespec='seconds')}
        write(path, state)
    if not sync(root, force=True):
        raise RuntimeError('시험 실행 시각을 Windows에 적용하지 못했습니다.')
    return state['verification']


def run(root) -> int:
    root = manager_root(root)
    control = read(root / 'manager_data' / CONTROL, {})
    if control.get('enabled') is not True:
        return 0
    if (control.get('engine_root') != str(ENGINE_ROOT) or control.get('manager_root') != str(root)
            or control.get('task_name') != 'ResearchNews-ManagerRecovery-' + library_id(root)[:12]):
        raise ValueError('자동 복구의 승인된 폴더 정보와 현재 경로가 다릅니다.')
    state_path = root / 'manager_data/recovery-state.json'
    state = read(state_path, {})
    instant = dt.datetime.now().astimezone()
    calendar = recovery_schedule.plan(root, now=instant, state=state)
    test = state.get('verification') or {}
    verification = test.get('active') is True and dt.datetime.fromisoformat(test['expires_at']) > instant
    if not verification and not calendar['active_windows']:
        sync(root)
        return 0
    finished = _finished_windows(root, calendar['active_windows'])
    if finished:
        with _state_lock(root):
            state = read(state_path, {})
            state.setdefault('completed_windows', {}).update({key: True for key in finished})
            write(state_path, state)
        sync(root, force=True)
        calendar = recovery_schedule.plan(root, now=instant, state=state)
        if not verification and not calendar['active_windows']:
            return 0
    if lease_held(root):
        if not daemon.alive(root):
            _error(root, RuntimeError('관리자 잠금은 있으나 최근 정상 상태를 확인하지 못했습니다. 중복 실행하지 않습니다.'))
            return 0
        return 0
    # Stay in the Task Scheduler-owned process. Never detach a child and then
    # let the task finish; the repeating trigger can restart this exact owner.
    with (root / 'manager_data/daemon.log').open('a', encoding='utf-8', buffering=1) as log:
        with redirect_stdout(log), redirect_stderr(log):
            print(json.dumps({'time': dt.datetime.now(dt.timezone.utc).isoformat(), 'event': 'windows_recovery_start',
                              'pid': os.getpid()}, ensure_ascii=False), flush=True)
            daemon.run(ENGINE_ROOT, root, on_ready=lambda: _ready(root, calendar['date'], verification))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='뉴스 관리자 Windows 자동 복구 (등록은 명시적 승인 후 실행)')
    parser.add_argument('action', choices=['plan', 'validate', 'status', 'install', 'start', 'remove', 'run', 'test', 'sync'])
    parser.add_argument('--manager-root', type=Path, default=ENGINE_ROOT)
    args = parser.parse_args()
    try:
        if args.action == 'run':
            return run(args.manager_root)
        if args.action == 'sync':
            return 0 if sync(args.manager_root, force=True) else 1
        if args.action == 'test':
            print(json.dumps(arm_test(args.manager_root), ensure_ascii=False, indent=2))
            return 0
        sid = powershell({'mode': 'identity'})['sid']
        proposal = (existing_plan(args.manager_root, sid) if args.action in {'status', 'start', 'remove'}
                    else plan(args.manager_root, sid))
        if args.action in {'plan', 'validate'}:
            directory = Path(proposal['manager_root']) / 'manager_data'
            write(directory / 'recovery-plan.json', proposal)
            (directory / 'recovery-task.xml').write_text(proposal['xml'], encoding='utf-16')
            result = {k: v for k, v in proposal.items() if k != 'xml'}
            if args.action == 'validate':
                result.update(powershell({'mode': 'validate', 'name': proposal['task_name'], 'xml': proposal['xml'], 'sid': sid}))
        elif args.action == 'install':
            result = install(proposal)
        elif args.action == 'remove':
            result = remove(proposal)
        else:
            result = task_status(proposal)
            if args.action == 'start':
                if not result.get('registered') or not result.get('owned'):
                    raise RuntimeError('승인하여 등록한 복구 작업을 확인하지 못했습니다.')
                result = powershell({'mode': 'start', 'name': proposal['task_name'], 'expected_xml': result['xml']})
        result.pop('xml', None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        if args.action == 'run':
            # pythonw has no console; retain startup failures before daemon.log
            # opens, without creating directories outside an existing manager.
            directory = args.manager_root.resolve() / 'manager_data'
            try:
                if directory.is_dir():
                    with (directory / 'recovery-errors.log').open('a', encoding='utf-8') as log:
                        log.write(json.dumps({'time': dt.datetime.now(dt.timezone.utc).isoformat(),
                                              'pid': os.getpid(), 'event': 'windows_recovery_error',
                                              'exception': type(exc).__name__, 'message': str(exc)},
                                             ensure_ascii=False) + '\n')
            except OSError:
                pass
        if sys.stderr is not None:
            print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
