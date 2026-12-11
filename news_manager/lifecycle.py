"""Confirmed, whole-folder lifecycle for independently owned news libraries.

The primary/shared engine is never movable or deletable. All mutations share the
runtime's per-library lock, require quiescence, and preserve the stable registry
ID. Only same-volume renames are supported; there is no copy/delete fallback.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time

from .registry import read, retry_while_in_use, write

ISSUE_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}")  # a published date folder directly under the data folder


def _key(path):
    return os.path.normcase(str(path))


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool((getattr(info, "st_file_attributes", 0) or 0) & 0x400)


def checked_path(value, *, exists=True):
    """Check every lexical ancestor before resolving: links/junctions are refused."""
    if not isinstance(value, (str, Path)) or not str(value) or "\0" in str(value):
        raise ValueError("폴더 경로를 확인하세요.")
    path = Path(value).expanduser()
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("상대 경로 대신 전체 폴더 경로를 지정하세요.")
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if part != path or exists:
                raise ValueError("폴더가 없습니다. 현재 위치를 다시 확인하세요.") from None
            continue
        if _linked(info):
            raise ValueError("바로가기·심볼릭 링크·정션이 포함된 경로는 사용할 수 없습니다.")
    resolved = path.resolve(strict=exists)
    if _key(resolved) != _key(path):
        raise ValueError("실제 폴더 위치가 입력한 경로와 다릅니다.")
    return resolved


def _overlap(first, second):
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


PROTECTED_FOLDERS = ("newsletters", "private_papers", "backups", "static", "manager_data",
                     ".git", ".codex", ".agents", "templates", "news_manager", "tests", "dist", "docs")


def _protected_overlap(registry, path, records, excluding=None):
    shared = {registry.engine_root, registry.manager_root}
    shared.update(Path(r["root"]).resolve() for r in records if r.get("primary"))
    # A separate marked library may live in an unprotected child such as staging.
    # The shared root itself, its parents, and all engine/data directories cannot.
    if any(path == base or base.is_relative_to(path) for base in shared):
        return True
    protected = [base / name for base in shared for name in PROTECTED_FOLDERS]
    for record in records:
        if record["id"] == excluding:
            continue
        base = Path(record["root"]).resolve()
        if not record.get("primary"):
            protected.append(base)
        config = read(base / "config.json", {})
        protected.append((base / config.get("data_dir", "newsletters")).resolve())
    return any(_overlap(path, base) for base in protected)


def _folder_name(value):
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 100
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', value) or value.endswith((".", " "))
            or value.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}):
        raise ValueError("새 폴더 이름에 사용할 수 없는 문자가 있습니다.")
    return value


def validate_destination(registry, target, records, *, excluding=None, trash=False):
    """No containment/ancestor overlap with any owned root, data or engine path."""
    target = checked_path(target, exists=False)
    if target.exists():
        raise ValueError("이미 존재하는 폴더입니다. 비어 있는 새 위치를 선택하세요.")
    if not trash and any(part.casefold() == ".news-trash" for part in target.parts):
        raise ValueError("휴지통 안에는 보관함을 만들거나 복원할 수 없습니다.")
    if _protected_overlap(registry, target, records, excluding):
        raise ValueError("공통 프로그램·다른 보관함·뉴스 자료와 겹치지 않는 별도 폴더를 선택하세요.")
    return target


def _identity(info):
    # Windows stat adds executable bits for .py/.bat names; fstat cannot infer
    # those name-based bits. File type and physical identity still must match.
    return (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)


def _read_descriptor(path):
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    # CRT open() omits FILE_SHARE_DELETE. A confirming read must coexist with
    # the exact-object DELETE handle held by the purge transaction.
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 0x7, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "파일을 안전하게 읽지 못했습니다.", str(path))
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        raise


def inventory(root, data_dir="newsletters"):
    """Hash every regular file, refusing links, special files and concurrent edits."""
    root = checked_path(root)
    totals = dict(issue_count=0, article_count=0, attachment_count=0, file_count=0,
                  directory_count=0, bytes=0)
    digest, revision = hashlib.sha256(), hashlib.sha256()
    initial = root.lstat()
    revision.update(repr((initial.st_dev, initial.st_ino)).encode())
    data_parts = Path(data_dir).parts

    def visit(directory):
        before = directory.lstat()
        if _linked(before) or not stat.S_ISDIR(before.st_mode):
            raise ValueError("보관함 안에 바로가기·정션 또는 특수 파일이 있습니다.")
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        for entry in entries:
            path = directory / entry.name
            relative = path.relative_to(root)
            info = path.lstat()
            if _linked(info):
                raise ValueError("보관함 안의 심볼릭 링크·정션은 파일 작업 전에 제거해야 합니다.")
            digest.update(relative.as_posix().encode("utf-8") + b"\0")
            revision.update(relative.as_posix().encode("utf-8") + repr(_identity(info)).encode())
            if stat.S_ISDIR(info.st_mode):
                totals["directory_count"] += 1
                digest.update(b"directory\0")
                visit(path)
            elif stat.S_ISREG(info.st_mode):
                totals["file_count"] += 1
                totals["bytes"] += info.st_size
                file_hash = hashlib.sha256()
                with os.fdopen(_read_descriptor(path), "rb") as source:
                    if _identity(os.fstat(source.fileno())) != _identity(info):
                        raise ValueError("파일이 변경됐습니다. 목록을 새로 확인하세요.")
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        file_hash.update(block)
                    if _identity(os.fstat(source.fileno())) != _identity(info):
                        raise ValueError("파일을 읽는 동안 변경됐습니다. 다시 확인하세요.")
                if _identity(path.lstat()) != _identity(info):
                    raise ValueError("파일 위치가 변경됐습니다. 다시 확인하세요.")
                digest.update(b"file\0" + str(info.st_size).encode() + b"\0" + file_hash.digest())
                # Count only the date folders the reader shows; deleted copies kept in .trash do not count
                # (they are still moved with the folder and included in the file total).
                if (path.name == "issue.json" and len(relative.parts) == len(data_parts) + 2
                        and relative.parts[:len(data_parts)] == data_parts
                        and ISSUE_FOLDER.fullmatch(relative.parts[len(data_parts)])):
                    totals["issue_count"] += 1
                    try:
                        with os.fdopen(_read_descriptor(path), "rb") as source:
                            articles = json.load(source).get("articles", [])
                        totals["article_count"] += len(articles) if isinstance(articles, list) else 0
                    except (ValueError, AttributeError):
                        pass  # File inventory includes unreadable-format issues without rewriting them.
                if relative.parts[0] == "private_papers" and path.suffix.lower() in {".pdf", ".docx"}:
                    totals["attachment_count"] += 1
            else:
                raise ValueError("보관함 안의 특수 파일은 이동·삭제할 수 없습니다.")
        if _identity(directory.lstat()) != _identity(before):
            raise ValueError("폴더 내용이 변경됐습니다. 목록을 새로 확인하세요.")

    visit(root)
    totals["digest"] = digest.hexdigest()
    revision.update(digest.digest())
    totals["revision"] = revision.hexdigest()
    return totals


def _windows_purge(root, expected, data_dir):
    """Delete verified objects by handles; never follow a substituted junction.

    Ancestors and every descendant stay open without FILE_SHARE_DELETE. Files
    also deny writes. Disposition is set on those exact handles, not on paths.
    New entries cause directory deletion to fail safely, leaving a trash record.
    """
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    dispose = kernel.SetFileInformationByHandle
    dispose.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    dispose.restype = wintypes.BOOL
    attributes = kernel.GetFileInformationByHandle
    class FileInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("creation", wintypes.FILETIME),
                    ("access", wintypes.FILETIME), ("write", wintypes.FILETIME),
                    ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                    ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                    ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]
    attributes.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInfo)]
    attributes.restype = wintypes.BOOL
    held, objects = [], []
    def hold(path, deleting):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        # Zero desired access still provides a metadata/query handle and denies
        # deletion sharing; ancestors need no write or read-data permission.
        access = (0x80 | 0x10000) if deleting else 0  # READ_ATTRIBUTES | DELETE
        handle = create(str(path), access, 0x1 | (0x2 if directory else 0), None, 3, 0x02200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise OSError(ctypes.get_last_error(), "사용 중인 파일 또는 폴더를 안전하게 잠글 수 없습니다.", str(path))
        held.append(handle)
        actual = FileInfo()
        if not attributes(handle, ctypes.byref(actual)) or actual.attributes & 0x400:
            raise ValueError("폴더 위치가 링크·정션으로 바뀌었습니다. 삭제하지 않았습니다.")
        if (actual.index_high << 32 | actual.index_low) != info.st_ino:
            raise ValueError("파일의 실제 객체가 변경됐습니다. 삭제하지 않았습니다.")
        if deleting and not directory and actual.attributes & 0x1:
            raise PermissionError("읽기 전용 파일이 있어 삭제하지 않았습니다. 파일 속성을 확인하세요.")
        if _linked(info) or not (directory or stat.S_ISREG(info.st_mode)):
            raise ValueError("삭제할 파일 형식 또는 위치를 확인하세요.")
        if deleting:
            objects.append((path, handle, directory))
        return handle
    try:
        for parent in reversed(root.parents):
            if parent == Path(parent.anchor):
                continue  # A volume root cannot be renamed/replaced by a junction.
            hold(parent, False)
        def visit(directory):
            hold(directory, True)
            for entry in sorted(os.scandir(directory), key=lambda item: item.name):
                path = directory / entry.name
                info = path.lstat()
                if _linked(info):
                    raise ValueError("휴지통에 링크·정션이 추가돼 삭제하지 않았습니다.")
                visit(path) if stat.S_ISDIR(info.st_mode) else hold(path, True)
        visit(root)
        if inventory(root, data_dir) != expected:
            raise ValueError("미리보기 이후 내용이 변경됐습니다. 다시 확인하세요.")
        # Keep the ownership marker until every other file and child is gone.
        ordered = sorted(objects, key=lambda item: (item[0] == root, item[0] == root / "library.json", -len(item[0].parts), item[2]))
        for path, handle, _ in ordered:
            flag = wintypes.BOOL(True)
            if not dispose(handle, 4, ctypes.byref(flag), ctypes.sizeof(flag)):
                raise OSError(ctypes.get_last_error(), "사용 중이거나 변경된 폴더가 남아 삭제를 중단했습니다.")
            close(handle)
            held.remove(handle)
    finally:
        for handle in reversed(held):
            close(handle)


class Lifecycle:
    confirmation_seconds = 300

    def __init__(self, registry):
        self.registry = registry
        self.confirmations = registry.directory / "lifecycle_confirmations"

    def _record(self, identifier, action):
        record = self.registry.get(identifier)
        if not record:
            raise ValueError("등록되지 않은 보관함입니다.")
        if record.get("primary") or _protected_overlap(self.registry, Path(record["root"]).resolve(), self.registry.records(), identifier):
            raise ValueError("기본 보관함과 공통 프로그램은 이동하거나 삭제할 수 없습니다. 뉴스·모바일 연결만 중지할 수 있습니다.")
        required = "trashed" if action in {"restore", "purge"} else "stopped"
        if record.get("state", "active") != required:
            raise ValueError("휴지통에 있는 보관함만 복원·영구 삭제할 수 있습니다." if required == "trashed" else "먼저 보관함을 중지하고 실행 종료를 확인하세요.")
        if record.get("lifecycle_error") or record.get("lifecycle_pending"):
            raise ValueError("이전 중지·파일 작업이 완료되지 않았습니다. PC에서 실행 상태와 저장 위치를 확인하세요.")
        root = checked_path(record["root"])
        checked_path(root / "library.json")
        checked_path(root / "config.json")
        marker = read(root / "library.json", {})
        if (not isinstance(marker, dict) or marker.get("id") != identifier
                or _key(Path(marker.get("engine_root", "")).resolve()) != _key(self.registry.engine_root)
                or _key(Path(marker.get("manager_root", "")).resolve()) != _key(self.registry.manager_root)):
            raise ValueError("이 폴더가 선택한 보관함의 소유 폴더인지 확인하지 못했습니다.")
        config = read(root / "config.json", {})
        if not isinstance(config, dict):
            raise ValueError("보관함 설정 파일의 형식을 확인하세요.")
        data = config.get("data_dir", "newsletters")
        if not isinstance(data, str) or not data or Path(data).is_absolute() or ".." in Path(data).parts:
            raise ValueError("뉴스 저장 경로는 보관함 안의 상대 경로여야 합니다. 외부 자료는 이동·삭제하지 않습니다.")
        checked_path(root / data)
        if required == "trashed":
            trash = record.get("trash", {})
            container = root.parent
            original = Path(trash.get("original_root", "/"))
            if (trash.get("root") != str(root) or trash.get("owner_id") != identifier
                    or trash.get("container") != str(container) or container.name != ".news-trash"
                    or original.parent != container.parent or trash.get("original_root") != record.get("original_root")
                    or not re.fullmatch(re.escape(identifier) + r"-[a-f0-9]{24}", root.name)):
                raise ValueError("등록된 휴지통의 정확한 보관함 폴더만 변경할 수 있습니다.")
        return record, root, data

    def _target(self, record, root, action, parent_path, folder_name):
        if action == "purge":
            return None
        if action == "trash":
            container = root.parent / ".news-trash"
            # Preview never creates a folder. Validate the nearest existing parent.
            if container.exists():
                checked_path(container)
            target = container / (record["id"] + "-" + secrets.token_hex(12))
            return target
        if action == "restore" and parent_path is None and folder_name is None:
            original = Path(record["original_root"])
            parent_path, folder_name = str(original.parent), original.name
        parent = checked_path(parent_path)
        if not parent.is_dir():
            raise ValueError("이동할 상위 폴더가 없습니다.")
        target = parent / _folder_name(folder_name)
        if _overlap(root, target):
            raise ValueError("현재 보관함 안이나 같은 위치로 이동할 수 없습니다.")
        target = validate_destination(self.registry, target, self.registry.records(), excluding=record["id"])
        if root.stat().st_dev != parent.stat().st_dev:
            raise ValueError("현재 안전한 이동은 같은 드라이브 안에서만 지원합니다. 원본은 변경하지 않았습니다.")
        return target

    @staticmethod
    def _snapshot(record):
        return {key: record.get(key) for key in ("id", "root", "name", "state", "trash", "original_root", "lifecycle_revision")}

    def preview(self, identifier, action, parent_path=None, folder_name=None):
        if action not in {"move", "trash", "restore", "purge"}:
            raise ValueError("지원하지 않는 파일 작업입니다.")
        with self.registry.operation_lock(identifier):
            record, root, data = self._record(identifier, action)
            target = self._target(record, root, action, parent_path, folder_name)
            contents = inventory(root, data)
            token = secrets.token_urlsafe(36)
            expires = time.time() + self.confirmation_seconds
            payload = dict(id=identifier, action=action, name=record["name"], source_root=str(root),
                           target_root=str(target) if target else None, inventory=contents,
                           expires_at=dt.datetime.fromtimestamp(expires, dt.timezone.utc).isoformat(),
                           same_volume=True, confirmation_token=token)
            saved = dict(payload, expires=expires, snapshot=self._snapshot(record))
            saved.pop("confirmation_token")
            write(self.confirmations / (hashlib.sha256(token.encode()).hexdigest() + ".json"), saved)
            return payload

    def _consume(self, token, identifier, action):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{48}", token):
            raise ValueError("미리보기를 열고 다시 확인하세요.")
        path = self.confirmations / (hashlib.sha256(token.encode()).hexdigest() + ".json")
        saved = read(path, {})
        path.unlink(missing_ok=True)
        if saved.get("id") != identifier or saved.get("action") != action or saved.get("expires", 0) <= time.time():
            raise ValueError("확인이 만료됐거나 이미 사용됐습니다. 미리보기를 새로 확인하세요.")
        return saved

    def move(self, identifier, parent_path, folder_name, confirmation_token):
        return self._execute(identifier, "move", confirmation_token, parent_path=parent_path, folder_name=folder_name)

    def trash(self, identifier, typed_name, confirmation_token):
        return self._execute(identifier, "trash", confirmation_token, typed_name=typed_name)

    def restore(self, identifier, confirmation_token, parent_path=None, folder_name=None):
        return self._execute(identifier, "restore", confirmation_token, parent_path=parent_path, folder_name=folder_name)

    def purge(self, identifier, typed_name, confirmation_token):
        return self._execute(identifier, "purge", confirmation_token, typed_name=typed_name)

    def _execute(self, identifier, action, token, *, typed_name=None, parent_path=None, folder_name=None):
        with self.registry.operation_lock(identifier):
            confirmed = self._consume(token, identifier, action)
            record, root, data = self._record(identifier, action)
            if action in {"trash", "purge"} and typed_name != record["name"]:
                raise ValueError("확인란에 보관함 이름을 정확히 입력하세요.")
            if confirmed["snapshot"] != self._snapshot(record) or inventory(root, data) != confirmed["inventory"]:
                raise ValueError("미리보기 이후 보관함 또는 파일이 변경됐습니다. 다시 확인하세요.")
            if action == "trash":
                target = Path(confirmed["target_root"])
                if target.parent != root.parent / ".news-trash" or not re.fullmatch(re.escape(identifier) + r"-[a-f0-9]{24}", target.name):
                    raise ValueError("휴지통 위치를 다시 확인하세요.")
            else:
                target = self._target(record, root, action, parent_path, folder_name)
            if (str(target) if target else None) != confirmed["target_root"]:
                raise ValueError("미리보기와 이동 위치가 다릅니다. 다시 확인하세요.")
            from .mobile import assert_quiescent
            assert_quiescent(self.registry, record)
            # The registry lock also excludes concurrent creation of overlapping roots.
            with self.registry.locked():
                records = self.registry.records()
                current = next((r for r in records if r["id"] == identifier), None)
                if not current or self._snapshot(current) != confirmed["snapshot"]:
                    raise ValueError("보관함 설정이 변경됐습니다. 다시 확인하세요.")
                if target:
                    if action == "trash":
                        target.parent.mkdir(exist_ok=True)
                        checked_path(target.parent)
                    validate_destination(self.registry, target, records, excluding=identifier, trash=action == "trash")
                checked_path(root)
                if inventory(root, data) != confirmed["inventory"]:
                    raise ValueError("파일이 변경됐습니다. 다시 확인하세요.")
                previous = copy.deepcopy(current)
                current["lifecycle_pending"] = dict(action=action, source_root=str(root), target_root=str(target) if target else None)
                self.registry._save(records)
                if action == "purge":
                    try:
                        if os.name == "nt":
                            _windows_purge(root, confirmed["inventory"], data)
                        elif shutil.rmtree.avoids_symlink_attacks:
                            # fd-based rmtree refuses directory-to-link substitution.
                            shutil.rmtree(root)
                        else:
                            raise RuntimeError("이 환경에서는 링크를 따르지 않는 안전한 영구 삭제를 지원하지 않습니다.")
                        records.remove(current)
                        self.registry._save(records)
                    except Exception as exc:
                        if current not in records:
                            records.append(current)
                        unchanged = False
                        try:
                            unchanged = inventory(root, data) == confirmed["inventory"]
                        except (OSError, ValueError):
                            pass
                        if unchanged:
                            current.pop("lifecycle_pending", None)
                            current["lifecycle_warning"] = "파일을 삭제하지 않았습니다. 읽기 전용 속성·사용 중인 파일을 확인하고 새 미리보기로 다시 시도하세요."
                            message = current["lifecycle_warning"]
                        else:
                            current["lifecycle_error"] = "영구 삭제가 끝나지 않았습니다. 남은 휴지통과 작업 기록을 확인하세요."
                            message = current["lifecycle_error"]
                        self.registry._save(records)
                        raise RuntimeError(message) from exc
                    return dict(id=identifier, purged=True, name=record["name"])
                moved = False
                marker_path = root / "library.json"
                original_marker = marker_path.read_bytes()
                changed_marker = False
                try:
                    from library_identity import frozen_metadata
                    frozen = frozen_metadata(root, root / data)
                    if frozen != read(marker_path):
                        write(marker_path, frozen)
                        changed_marker = True
                    expected = inventory(root, data)
                    # Nothing has moved while the rename is refused, so trying again is safe.
                    retry_while_in_use(lambda: root.rename(target))
                    moved = True
                    if inventory(target, data) != expected:
                        raise RuntimeError("이동 후 파일 검증이 일치하지 않습니다.")
                    current.update(root=str(target), state="trashed" if action == "trash" else "stopped",
                                   mobile_enabled=False, mobile_status="연결 안 됨",
                                   lifecycle_revision=current.get("lifecycle_revision", 0) + 1)
                    current.pop("lifecycle_pending", None)
                    current.pop("lifecycle_warning", None)
                    if action == "trash":
                        current.update(original_root=str(root), trash_inventory=expected, trash=dict(root=str(target), container=str(target.parent),
                            original_root=str(root), owner_id=identifier, trashed_at=dt.datetime.now(dt.timezone.utc).isoformat()))
                    elif action == "restore":
                        current.pop("trash", None)
                        current.pop("original_root", None)
                        current.pop("trash_inventory", None)
                    self.registry._save(records)
                    return copy.deepcopy(current)
                except Exception as exc:
                    try:
                        if moved:
                            if root.exists():
                                raise RuntimeError("이전 위치에 다른 폴더가 생겼습니다.")
                            retry_while_in_use(lambda: target.rename(root))
                        if changed_marker:
                            temporary = marker_path.with_name("library.json.restore-" + secrets.token_hex(8))
                            try:
                                temporary.write_bytes(original_marker)
                                retry_while_in_use(lambda: temporary.replace(marker_path))
                            finally:
                                temporary.unlink(missing_ok=True)
                        current.clear()
                        current.update(previous)
                        self.registry._save(records)
                    except Exception:
                        raise RuntimeError(f"파일 작업을 완료하지 못했습니다. 자료를 삭제하지 않았습니다. 이전 위치: {root}; 대상 위치: {target}. 관리 기록을 확인하세요.") from exc
                    raise
