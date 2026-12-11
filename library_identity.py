"""Keep a library's browser chat namespace when its owned folder is relocated."""
import hashlib
import json
import os
from pathlib import Path
import re


def archive_identifier(root, data):
    root, data = Path(root).resolve(), Path(data).resolve()
    try:
        metadata = json.loads((root / "library.json").read_text(encoding="utf-8-sig"))
        relative = data.relative_to(root).as_posix()
        if (isinstance(metadata, dict)
                and re.fullmatch(r"[a-f0-9]{24,64}", str(metadata.get("id", "")))
                and re.fullmatch(r"[a-f0-9]{64}", str(metadata.get("archive_id", "")))
                and metadata.get("archive_data_dir") == relative):
            return metadata["archive_id"]
    except (OSError, ValueError, TypeError):
        pass
    identity = os.path.normcase(str(root)) + "\0" + os.path.normcase(str(data))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def frozen_metadata(root, data):
    """Return relocation metadata; the lifecycle transaction owns the write."""
    root, data = Path(root).resolve(), Path(data).resolve()
    relative = data.relative_to(root).as_posix()
    value = json.loads((root / "library.json").read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict) or not re.fullmatch(r"[a-f0-9]{24,64}", str(value.get("id", ""))):
        raise ValueError("보관함 식별 정보를 확인할 수 없습니다.")
    return dict(value, archive_id=archive_identifier(root, data), archive_data_dir=relative)
