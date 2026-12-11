#!/usr/bin/env python3
"""내 관심 분야 뉴스 — Python 3.10+ / standard library only / localhost only.

Run: python app.py
     python app.py --data-dir "/path/to/newsletters" --port 8765
     python app.py --import-issue "news_2026-11-04.json"
     python app.py --validate
     python app.py --export-static "research_news.html"
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import html
import json
import math
import mimetypes
import os
import posixpath
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

CODE_ROOT = Path(__file__).resolve().parent
ROOT = CODE_ROOT
MANAGER_ROOT = CODE_ROOT
# generation and paper_chat_http import app. Running this file directly must
# expose the same configured module, rather than a second default-root copy.
if __name__ == "__main__":
    sys.modules["app"] = sys.modules[__name__]
MAX_JSON = 8 * 1024 * 1024
MAX_SVG = 512 * 1024
EXCLUDED_DOIS = set()
JOURNALS = {"설정 필요"}
MEDIA_TYPES = {".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
               ".jpeg": "image/jpeg", ".webp": "image/webp"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DOI_RE = re.compile(r"^10\.\d{4,9}/[^\s<>\"\\]+$", re.I)
JOURNAL_EXPANSION = {"enabled": False, "years": 3, "min_jif": 10}


def configure_roots(library_root: Path | str | None = None,
                    manager_root: Path | str | None = None) -> None:
    """Select one library for this process; never change roots per HTTP request."""
    global ROOT, MANAGER_ROOT
    if library_root is not None:
        selected = Path(library_root).expanduser().resolve()
        if not selected.is_dir():
            raise ValueError("선택한 뉴스 보관함 폴더가 없습니다.")
        ROOT = selected
    if manager_root is not None:
        selected = Path(manager_root).expanduser().resolve()
        if not selected.is_dir():
            raise ValueError("공통 뉴스 관리 폴더가 없습니다.")
        MANAGER_ROOT = selected


def _retry_while_in_use(action):
    """Try again for about two seconds while Windows refuses a file for a moment.

    Another process reading the file (a status poll, the background manager, a virus scanner) makes Windows refuse
    its replacement, and a file that is just being replaced can refuse to open. See news_manager.registry.
    """
    for attempt in range(15):
        try:
            return action()
        except PermissionError:
            if attempt == 14:
                raise
            time.sleep(0.02 * (attempt + 1))


def read_json(path: Path) -> dict:
    if path.stat().st_size > MAX_JSON:
        raise ValueError(f"파일이 너무 큽니다(최대 8 MB): {path.name}")
    obj = json.loads(_retry_while_in_use(lambda: path.read_text(encoding="utf-8-sig")))
    if not isinstance(obj, dict):
        raise ValueError("JSON 최상위 값은 객체여야 합니다.")
    return obj


def write_json(path: Path, obj: object) -> None:
    """Atomically replace one JSON file."""
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        _retry_while_in_use(lambda: os.replace(name, path))
    finally:
        if os.path.exists(name):
            os.unlink(name)


def is_date(value: object) -> bool:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        return False
    try:
        dt.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def normalize_doi(value: str) -> str:
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.I)
    return value.lower()


def editorial_policy() -> dict:
    """Optional per-copy policy; absence preserves the starter defaults."""
    profile_path = ROOT / "profile.json"
    profile = read_json(profile_path) if profile_path.exists() else {}
    general = profile.get("kind") == "general"
    journals = profile.get("allowed_journals", [] if general else sorted(JOURNALS))
    excluded = profile.get("excluded_dois", [] if general else sorted(EXCLUDED_DOIS))
    interest = profile.get("interest_reference_doi", None)
    expansion = profile.get("journal_expansion", JOURNAL_EXPANSION)
    if (not isinstance(journals, list) or (not journals and profile.get("kind") != "general")
            or any(not isinstance(j, str) or not j.strip() for j in journals)):
        raise ValueError("profile.allowed_journals는 저널명 문자열을 1개 이상 담은 배열이어야 합니다.")
    if not isinstance(excluded, list) or any(not isinstance(d, str) or not DOI_RE.fullmatch(normalize_doi(d)) for d in excluded):
        raise ValueError("profile.excluded_dois는 DOI 문자열 배열이어야 합니다.")
    if interest is not None and (not isinstance(interest, str) or not DOI_RE.fullmatch(normalize_doi(interest))):
        raise ValueError("profile.interest_reference_doi는 DOI 문자열 또는 null이어야 합니다.")
    if (not isinstance(expansion, dict) or type(expansion.get("enabled")) is not bool
            or type(expansion.get("years")) is not int or expansion["years"] != 3
            or not finite_number(expansion.get("min_jif")) or expansion["min_jif"] != 10):
        raise ValueError("profile.journal_expansion은 enabled 불리언, years=3, min_jif=10을 담은 객체여야 합니다.")
    return {"journals": set(journals), "excluded": {normalize_doi(d) for d in excluded},
            "interest": normalize_doi(interest) if interest else None,
            "journal_expansion": dict(expansion)}


def finite_number(value: object) -> bool:
    # Avoid treating booleans as numbers or overflowing on large JSON integers.
    return type(value) is int or (type(value) is float and math.isfinite(value))


def https_source(value: object) -> bool:
    if not isinstance(value, str) or not value or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme == "https" and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and (parsed.port is None or 1 <= parsed.port <= 65535))
    except ValueError:
        return False


def canonical_source_url(value: str) -> str:
    """A source identity, without fragments or common advertising parameters."""
    if not https_source(value):
        raise ValueError("source_url은 인증정보 없는 HTTPS 주소여야 합니다.")
    parsed = urlsplit(value)
    host = parsed.hostname.lower().encode("idna").decode("ascii")
    if ":" in host:
        host = "[" + host + "]"
    authority = host + (f":{parsed.port}" if parsed.port not in (None, 443) else "")
    query = [(key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
             if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid", "msclkid"}]
    return urlunsplit(("https", authority, parsed.path or "/", urlencode(query), ""))


def article_kind(issue: dict, article: dict) -> str:
    return article.get("kind", issue.get("kind", "research"))


def source_matches(value: str, allowed: str) -> bool:
    """Match an exact HTTPS host/port and a path subtree; only www is an alias."""
    if not https_source(value) or not https_source(allowed):
        return False
    candidate, configured = urlsplit(value), urlsplit(allowed)

    def host(parsed):
        name = parsed.hostname.lower().encode("idna").decode("ascii")
        return name[4:] if name.startswith("www.") else name

    def path(parsed):
        decoded = unquote(parsed.path or "/", errors="strict")
        if "\\" in decoded or re.search(r"[\x00-\x1f\x7f]", decoded):
            raise ValueError("안전하지 않은 출처 경로입니다.")
        # Encoded dot segments must not escape a configured source subtree.
        return "/" + posixpath.normpath("/" + decoded.lstrip("/")).lstrip("/")

    try:
        if host(candidate) != host(configured) or (candidate.port or 443) != (configured.port or 443):
            return False
        actual, prefix = path(candidate), path(configured).rstrip("/")
        return not prefix or actual == prefix or actual.startswith(prefix + "/")
    except (ValueError, UnicodeError):
        return False


def validate_journal_eligibility(value: object, issue_day: object) -> list[str]:
    """Check the author's evidence record against the fixed v1 route, without web access."""
    if not isinstance(value, dict):
        return ["journal_eligibility는 객체여야 합니다."]
    errors = []
    if value.get("route") != "recent_high_impact":
        errors.append("journal_eligibility.route는 recent_high_impact여야 합니다.")
    for key in ("relevance_note", "priority_search_note"):
        if not isinstance(value.get(key), str) or not value[key].strip():
            errors.append(f"journal_eligibility.{key}에 비어 있지 않은 문자열이 필요합니다.")
    if not https_source(value.get("publication_date_source_url")):
        errors.append("journal_eligibility.publication_date_source_url은 인증정보 없는 HTTPS 주소여야 합니다.")
    first_online = value.get("first_online_date")
    if not is_date(first_online):
        errors.append("journal_eligibility.first_online_date는 실제 날짜 YYYY-MM-DD여야 합니다.")
    elif is_date(issue_day):
        day = dt.date.fromisoformat(issue_day)
        try:
            earliest = day.replace(year=max(1, day.year - JOURNAL_EXPANSION["years"]))
        except ValueError:
            # February 29 maps to February 28 when the target year is not a leap year.
            earliest = day.replace(year=max(1, day.year - JOURNAL_EXPANSION["years"]), day=28)
        if not earliest <= dt.date.fromisoformat(first_online) <= day:
            errors.append(f"journal_eligibility.first_online_date는 {earliest}~{day} 범위여야 합니다(양 끝 포함).")
    impact = value.get("impact_factor")
    if not isinstance(impact, dict):
        return errors + ["journal_eligibility.impact_factor는 객체여야 합니다."]
    if impact.get("metric") != "Journal Impact Factor":
        errors.append("impact_factor.metric은 Journal Impact Factor여야 합니다(CiteScore 등은 대체 불가).")
    if not finite_number(impact.get("value")) or impact["value"] < JOURNAL_EXPANSION["min_jif"]:
        errors.append("impact_factor.value는 10 이상의 유한한 숫자여야 합니다.")
    year = impact.get("year")
    if type(year) is not int:
        errors.append("impact_factor.year는 정수여야 합니다.")
    elif is_date(issue_day):
        issue_year = dt.date.fromisoformat(issue_day).year
        if not issue_year - 2 <= year <= issue_year - 1:
            errors.append("impact_factor.year는 발행 연도의 1~2년 전이어야 합니다. 확인 가능한 최신 공식 JIF를 사용하세요.")
    if not https_source(impact.get("source_url")):
        errors.append("impact_factor.source_url은 인증정보 없는 HTTPS 주소여야 합니다.")
    if not is_date(impact.get("checked_at")) or impact["checked_at"] != issue_day:
        errors.append("impact_factor.checked_at은 호 발행일과 같은 실제 날짜 YYYY-MM-DD여야 합니다.")
    return errors


_DEVICE_NAMES = frozenset(["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
                          + [stem + digit for stem in ("COM", "LPT") for digit in "0123456789¹²³"])


def _device_name(segment: str) -> bool:
    """Windows opens names such as CON.png or NUL.svg as devices (reading CON never returns) and drops
    trailing dots and spaces, so such path parts are refused on every platform."""
    return segment != segment.rstrip(". ") or segment.split(".", 1)[0].rstrip(" ").upper() in _DEVICE_NAMES


def safe_relative(value: str) -> bool:
    # Cross-platform: reject Windows drives, backslashes and traversal as well.
    return (bool(value) and "\\" not in value and ":" not in value
            and not value.startswith("/")
            and all(x not in {"", ".", ".."} and not _device_name(x) for x in value.split("/")))


def confined(base: Path, relative: str) -> Path:
    if not safe_relative(relative):
        raise ValueError("허용되지 않는 상대 경로입니다.")
    candidate = (base / relative).resolve()
    candidate.relative_to(base.resolve())
    return candidate


def validate_svg(text: str) -> str:
    """Allow inert vector primitives only. No scripts, HTML, references or CSS."""
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_SVG:
        raise ValueError("SVG는 512 KB 이하의 문자열이어야 합니다.")
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        raise ValueError("SVG DTD/ENTITY는 허용하지 않습니다.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"SVG 문법 오류: {e}") from e
    tags = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
            "text", "tspan", "title", "desc", "defs", "marker", "linearGradient",
            "radialGradient", "stop", "clipPath"}
    if root.tag.split("}")[-1] != "svg":
        raise ValueError("SVG 루트가 필요합니다.")
    for node in root.iter():
        local = node.tag.split("}")[-1]
        if local not in tags:
            raise ValueError(f"SVG에서 허용하지 않는 요소: {local}")
        for name, value in node.attrib.items():
            key = name.split("}")[-1].lower()
            if key.startswith("on") or key in {"href", "style", "src"}:
                raise ValueError(f"SVG에서 허용하지 않는 속성: {name}")
            if re.search(r"javascript:|data:|https?:|file:", value, re.I):
                raise ValueError("SVG 외부 참조는 허용하지 않습니다.")
            for u in re.findall(r"url\((.*?)\)", value, flags=re.I):
                if not re.fullmatch(r"#[A-Za-z0-9_-]+", u.strip()):
                    raise ValueError("SVG URL은 내부 ID만 허용합니다.")
    return text


def validate_issue(issue: dict, *, archived: bool = False) -> list[str]:
    errors: list[str] = []
    if not isinstance(issue, dict):
        return ["JSON 최상위 값은 객체여야 합니다."]
    kind = issue.get("kind", "research")
    if kind not in ("research", "general"):
        errors.append("kind는 research 또는 general이어야 합니다.")
    allowed_sources = None
    if not archived:
        profile_path = ROOT / "profile.json"
        profile = read_json(profile_path) if profile_path.is_file() else {}
        if kind != profile.get("kind", "research"):
            errors.append("뉴스 종류가 이 보관함의 연구/일반 뉴스 설정과 다릅니다.")
        if kind == "general" and "allowed_sources" in profile:
            configured = profile["allowed_sources"]
            if (not isinstance(configured, list) or not configured
                    or any(not https_source(source) for source in configured)):
                errors.append("profile.allowed_sources에는 HTTPS 출처 URL을 1개 이상 지정하세요.")
            else:
                allowed_sources = configured
    policy = editorial_policy() if kind != "general" else None
    if not archived and kind == "research" and "설정 필요" in policy["journals"]:
        errors.append("먼저 뉴스 주제와 우선 저널을 설정하세요.")
    if not archived and kind == "general" and not profile.get("allowed_sources"):
        errors.append("먼저 뉴스 주제와 허용 출처를 설정하세요.")
    if issue.get("schema_version") != 1:
        errors.append("schema_version은 1이어야 합니다.")
    if not is_date(issue.get("date")):
        errors.append("date는 실제 날짜 YYYY-MM-DD 형식이어야 합니다.")
    for key in ("title", "summary", "intro_md", "closing_md"):
        if not isinstance(issue.get(key), str):
            errors.append(f"{key}는 문자열이어야 합니다.")
    if not isinstance(issue.get("provenance", {}), dict):
        errors.append("provenance는 객체여야 합니다.")
    articles = issue.get("articles")
    if not isinstance(articles, list) or len(articles) > 3:
        return errors + ["articles는 기사 0~3개의 배열이어야 합니다(점검호는 0개 가능)."]
    ids, identities = set(), set()
    for i, a in enumerate(articles, 1):
        prefix = f"기사 {i}: "
        if not isinstance(a, dict):
            errors.append(prefix + "객체여야 합니다.")
            continue
        ident = a.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", ident):
            errors.append(prefix + "id는 영문/숫자/_/- 조합이어야 합니다.")
        elif ident in ids:
            errors.append(prefix + "id가 중복됩니다.")
        else:
            ids.add(ident)
        current_kind = article_kind(issue, a)
        if current_kind != kind:
            errors.append(prefix + "기사 kind는 이 호의 kind와 같아야 합니다.")
        fields = ("title", "published", "read_scope", "body_md")
        fields += ("source_title", "publisher", "source_url") if kind == "general" else ("paper_title", "journal", "doi")
        for key in fields:
            if not isinstance(a.get(key), str) or not a.get(key, "").strip():
                errors.append(prefix + f"{key}에 비어 있지 않은 문자열이 필요합니다.")
        if kind == "general":
            if a.get("doi") or "journal_eligibility" in a:
                errors.append(prefix + "일반 뉴스에는 논문 DOI나 저널 자격 정보를 넣지 않습니다.")
            try:
                identity = canonical_source_url(a.get("source_url"))
                if allowed_sources is not None and not any(source_matches(identity, source) for source in allowed_sources):
                    errors.append(prefix + "원출처 URL이 설정한 출처 호스트·경로 범위 밖입니다.")
                if identity in identities:
                    errors.append(prefix + "호 안에서 원출처 URL이 중복됩니다.")
                identities.add(identity)
            except (ValueError, UnicodeError) as error:
                errors.append(prefix + str(error))
        else:
            journal = a.get("journal")
            outside_priority = not isinstance(journal, str) or journal not in policy["journals"]
            if outside_priority and not (archived or policy["journal_expansion"]["enabled"]):
                errors.append(prefix + "우선 저널 목록 밖이며 journal_expansion이 비활성 상태입니다.")
            if (outside_priority and not archived) or "journal_eligibility" in a:
                errors.extend(prefix + e for e in validate_journal_eligibility(a.get("journal_eligibility"), issue.get("date")))
            doi = normalize_doi(a.get("doi", "")) if isinstance(a.get("doi"), str) else ""
            if not DOI_RE.fullmatch(doi):
                errors.append(prefix + "DOI 형식이 올바르지 않습니다.")
            if doi in identities:
                errors.append(prefix + "호 안에서 DOI가 중복됩니다.")
            identities.add(doi)
        if "repeat_reason" in a and not isinstance(a["repeat_reason"], str):
            errors.append(prefix + "repeat_reason은 문자열이어야 합니다.")
        image = a.get("illustration", "")
        if image and (not isinstance(image, str) or not safe_relative(image)
                      or Path(image).suffix.lower() not in MEDIA_TYPES):
            errors.append(prefix + "illustration은 안전한 로컬 이미지 상대 경로여야 합니다.")
        if "illustration_svg" in a:
            try:
                validate_svg(a["illustration_svg"])
            except ValueError as e:
                errors.append(prefix + str(e))
        tags = a.get("tags", [])
        if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
            errors.append(prefix + "tags는 문자열 배열이어야 합니다.")
        sources = a.get("sources", [])
        if not isinstance(sources, list):
            errors.append(prefix + "sources는 배열이어야 합니다.")
            continue
        for s in sources:
            if not isinstance(s, dict) or not isinstance(s.get("url"), str):
                errors.append(prefix + "출처에는 url 문자열이 필요합니다.")
                continue
            if not https_source(s["url"]):
                errors.append(prefix + "출처 URL은 인증정보 없는 HTTPS 주소여야 합니다.")
    return errors


def load_issues(data_dir: Path) -> tuple[list[dict], list[str]]:
    issues, warnings = [], []
    if not data_dir.exists():
        return issues, warnings
    for folder in sorted(data_dir.iterdir(), reverse=True):
        if not is_date(folder.name):
            continue
        try:
            if not folder.is_dir():
                continue
            path = folder / "issue.json"
            if not path.is_file():
                continue
            path.resolve().relative_to(data_dir.resolve())
            issue = read_json(path)
            # A later opt-out must not hide previously saved, valid expansion articles.
            # The v1 evidence record is checked against fixed 3-year/JIF-10 rules.
            errors = validate_issue(issue, archived=True)
            if issue.get("date") != folder.name:
                errors.append("폴더명과 JSON 날짜가 다릅니다.")
            if errors:
                raise ValueError(" / ".join(errors))
            # Do not expose raw embedded SVG through JSON if a manually edited file contains it.
            for a in issue["articles"]:
                if a.get("illustration"):
                    img = confined(folder, a["illustration"])
                    if not img.is_file():
                        warnings.append(f"{folder.name}: 그림 없음 — {a['illustration']}")
            issues.append(issue)
        except (OSError, ValueError, TypeError, KeyError) as e:
            warnings.append(f"{folder.name}: {e}")
    return issues, warnings


def doi_index(issues: list[dict]) -> dict:
    policy = editorial_policy()
    return {
        "note": "기사 대상으로 다룬 DOI만 수록. 본문에서 참고한 DOI와 구분합니다. 웹 진위 검증 결과가 아닙니다.",
        "known_excluded_dois": sorted(policy["excluded"]),
        "interest_reference_doi": policy["interest"],
        "articles": [{"date": i["date"], "doi": normalize_doi(a["doi"]),
                      "title": a["title"], "paper_title": a["paper_title"], "journal": a["journal"]}
                     for i in issues for a in i["articles"] if article_kind(i, a) != "general"],
    }


def source_index(issues: list[dict]) -> dict:
    return {"note": "일반 뉴스의 원출처 URL 중복 점검용 색인. 출처의 진위 검증 결과가 아닙니다.",
            "articles": [{"date": issue["date"], "source_url": canonical_source_url(article["source_url"]),
                          "title": article["title"], "source_title": article["source_title"],
                          "publisher": article["publisher"]}
                         for issue in issues for article in issue["articles"]
                         if article_kind(issue, article) == "general"]}


PUBLICATION_HISTORY = "publication_history.json"


def _history_article(value, kind: str) -> dict:
    """Validate an identity independently of this process's selected profile."""
    if not isinstance(value, dict):
        raise ValueError("발행 이력의 기사 항목은 객체여야 합니다.")
    key = "source_url" if kind == "general" else "doi"
    raw = value.get(key)
    if not isinstance(raw, str):
        raise ValueError("발행 이력에 DOI 또는 원출처 URL이 없습니다.")
    identity = canonical_source_url(raw) if kind == "general" else normalize_doi(raw)
    if kind != "general" and not DOI_RE.fullmatch(identity):
        raise ValueError("발행 이력의 DOI 형식을 확인하세요.")
    # Older hand-maintained indexes may know an identity without its date.
    # Keep that exclusion, but never invent a publication date for it.
    result = {key: identity}
    if "date" in value:
        if not is_date(value["date"]):
            raise ValueError("발행 이력의 날짜 형식을 확인하세요.")
        result["date"] = value["date"]
    fields = ("title", "source_title", "publisher") if kind == "general" else ("title", "paper_title", "journal")
    for field in fields:
        if field in value:
            if not isinstance(value[field], str):
                raise ValueError("발행 이력의 기사 설명 형식을 확인하세요.")
            result[field] = value[field]
    return result


def _published_issue_entries(issue, day: str) -> tuple[list[dict], list[dict]]:
    """Read committed identities without consulting app.ROOT or journal policy."""
    if (not isinstance(issue, dict) or issue.get("schema_version") != 1 or issue.get("date") != day
            or not is_date(day) or issue.get("kind", "research") not in {"research", "general"}
            or not isinstance(issue.get("articles"), list) or len(issue["articles"]) > 3):
        raise ValueError("발행된 뉴스의 날짜와 기사 형식을 확인하세요.")
    doi_articles, source_articles, ids = [], [], set()
    for article in issue["articles"]:
        if (not isinstance(article, dict) or not isinstance(article.get("id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", article["id"]) or article["id"] in ids
                or article_kind(issue, article) != issue.get("kind", "research")):
            raise ValueError("발행된 뉴스의 기사 식별자를 확인하세요.")
        ids.add(article["id"])
        kind = article_kind(issue, article)
        entry = _history_article(dict(article, date=day), kind)
        (source_articles if kind == "general" else doi_articles).append(entry)
    return doi_articles, source_articles


def _committed_deletion_issues(data_dir: Path, known_dois, known_sources, known_dates):
    """Recover only this application's exact, completed legacy deletion records."""
    trash = data_dir / ".trash"
    if not trash.is_dir() or trash.is_symlink() or trash.resolve() != trash:
        return
    for operation in trash.iterdir():
        if not re.fullmatch(r"delete-[a-f0-9]{32}", operation.name):
            continue
        try:
            _plain_archive_path(data_dir, operation)
            manifest = read_json(_plain_archive_path(data_dir, operation / "manifest.json"))
            day = manifest.get("date")
            if (manifest.get("schema_version") != 1 or manifest.get("operation") != "delete_article"
                    or manifest.get("reason") != "user_requested_article_deletion"
                    or manifest.get("state") not in {"committed", "prepared", "recovery_required"} or not is_date(day)
                    or manifest.get("backup_directory") != day):
                continue
            backup = _plain_archive_path(data_dir, operation / day)
            issue = read_json(_plain_archive_path(data_dir, backup / "issue.json"))
            research, general = _published_issue_entries(issue, day)
            articles = issue["articles"]
            if (not any(article["id"] == manifest.get("article_id") for article in articles)
                    or type(manifest.get("remaining_articles")) is not int
                    or manifest["remaining_articles"] != len(articles) - 1
                    or type(manifest.get("issue_deleted")) is not bool
                    or manifest["issue_deleted"] != (len(articles) == 1)):
                continue
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if manifest["state"] != "committed":
            # Older versions could finish deletion but fail the final manifest
            # write. A prepared backup alone is not publication proof. Newer
            # transactions already committed the ledger, so they remain usable.
            proven = (day in known_dates and all((day, entry["doi"]) in known_dois for entry in research)
                      and all((day, entry["source_url"]) in known_sources for entry in general))
            if not proven:
                raise ValueError(f"{day}의 이전 기사 삭제 완료 여부를 확인하지 못했습니다. "
                                 "새 발행 전에 PC에서 삭제 기록과 원본 백업을 확인해 주세요.")
            continue
        yield issue


def publication_history(data_dir: Path) -> dict:
    """Read permanent published identities/dates; never inspect draft/run folders.

    This function is read-only and independent of the selected global ROOT.
    Existing indexes are legacy publication evidence, not the current UI list.
    """
    data_dir = Path(data_dir).resolve()
    doi_articles, source_articles, dates = {}, {}, set()

    def merge(values, kind):
        if not isinstance(values, list):
            raise ValueError("발행 이력의 기사 목록 형식을 확인하세요.")
        target = source_articles if kind == "general" else doi_articles
        key = "source_url" if kind == "general" else "doi"
        for value in values:
            entry = _history_article(value, kind)
            target[(entry.get("date", ""), entry[key])] = entry
            if "date" in entry:
                dates.add(entry["date"])

    ledger = data_dir / PUBLICATION_HISTORY
    if ledger.exists():
        value = read_json(_plain_archive_path(data_dir, ledger))
        if value.get("schema_version") != 1 or not isinstance(value.get("published_dates"), list):
            raise ValueError("영구 발행 이력의 형식을 확인하세요.")
        if any(not is_date(day) for day in value["published_dates"]):
            raise ValueError("영구 발행 이력의 날짜 형식을 확인하세요.")
        dates.update(value["published_dates"])
        merge(value.get("doi_articles"), "research")
        merge(value.get("source_articles"), "general")
    for filename, kind in (("doi_history.json", "research"), ("source_history.json", "general")):
        path = data_dir / filename
        if path.exists():
            merge(read_json(_plain_archive_path(data_dir, path)).get("articles", []), kind)
    for issue in _committed_deletion_issues(data_dir, doi_articles, source_articles, dates):
        day = issue["date"]
        research, general = _published_issue_entries(issue, day)
        merge(research, "research")
        merge(general, "general")
        dates.add(day)
    if data_dir.is_dir():
        for folder in data_dir.iterdir():
            if not is_date(folder.name) or not folder.is_dir() or not (folder / "issue.json").is_file():
                continue
            _plain_archive_path(data_dir, folder)
            issue = read_json(_plain_archive_path(data_dir, folder / "issue.json"))
            research, general = _published_issue_entries(issue, folder.name)
            merge(research, "research")
            merge(general, "general")
            dates.add(folder.name)
    return {"doi_articles": [doi_articles[key] for key in sorted(doi_articles, key=lambda key: key[0], reverse=True)],
            "source_articles": [source_articles[key] for key in sorted(source_articles, key=lambda key: key[0], reverse=True)],
            "published_dates": sorted(dates)}


def publication_on_date(data_dir: Path, day: str) -> bool:
    if not is_date(day):
        raise ValueError("발행 날짜 형식이 올바르지 않습니다.")
    return day in publication_history(data_dir)["published_dates"]


def _publication_indexes(data_dir: Path, history: dict | None = None) -> dict:
    history = publication_history(data_dir) if history is None else history
    doi = doi_index([])
    previous = data_dir / "doi_history.json"
    if previous.is_file():
        excluded = read_json(previous).get("known_excluded_dois", [])
        if not isinstance(excluded, list):
            raise ValueError("기존 DOI 제외 목록 형식을 확인하세요.")
        doi["known_excluded_dois"] = sorted(set(doi["known_excluded_dois"]) | {
            normalize_doi(value) for value in excluded if isinstance(value, str) and DOI_RE.fullmatch(normalize_doi(value))})
    doi["articles"] = history["doi_articles"]
    doi["note"] = "발행 후 화면에서 삭제한 기사를 포함한 영구 DOI 중복 이력. 웹 진위 검증 결과가 아닙니다."
    indexes = {PUBLICATION_HISTORY: {"schema_version": 1, **history}, "doi_history.json": doi}
    if history["source_articles"] or (data_dir / "source_history.json").exists():
        indexes["source_history.json"] = {
            "note": "발행 후 화면에서 삭제한 기사를 포함한 영구 원출처 URL 중복 이력.",
            "articles": history["source_articles"]}
    return indexes


def write_indexes(data_dir: Path, issues: list[dict], *, _locked: bool = False) -> None:
    # The supplied viewer list may be stale or a draft. Only on-disk committed
    # publications and permanent evidence can extend publication history.
    data_dir = Path(data_dir).resolve()
    if not _locked:
        with file_lock(data_dir):
            return write_indexes(data_dir, issues, _locked=True)
    for filename, value in _publication_indexes(data_dir).items():
        write_json(data_dir / filename, value)


def issue_markdown(issue: dict) -> str:
    parts = [f"# {issue['date']} | {issue['title']}", issue["intro_md"]]
    provenance = issue.get("provenance", {})
    if provenance.get("note"):
        parts.append("**조사·중복 확인 기록:** " + str(provenance["note"]))
    for a in issue["articles"]:
        general = article_kind(issue, a) == "general"
        title_label, title = ("원출처 제목", a["source_title"]) if general else ("논문", a["paper_title"])
        source_label, source = ("발행처", a["publisher"]) if general else ("저널", a["journal"])
        parts.extend([f"## {a['title']}", f"**{title_label}:** {title}\n\n**{source_label}:** {source}\n\n"
                      f"**공개 시점:** {a['published']}\n\n**확인 범위:** {a['read_scope']}"])
        if "journal_eligibility" in a:
            eligibility = a["journal_eligibility"]
            impact = eligibility["impact_factor"]
            parts.extend([
                "**선정 경로:** 최근 3년 · JIF 10 이상 확장 저널 (작성자 확인 기록)",
                f"**최초 온라인 공개일:** {eligibility['first_online_date']} "
                f"([공개일 근거]({eligibility['publication_date_source_url']}))",
                f"**Journal Impact Factor:** {impact['value']} ({impact['year']}년 지표), "
                f"확인일 {impact['checked_at']} ([JIF 근거]({impact['source_url']}))",
                "**연구 관련성:** " + eligibility["relevance_note"],
                "**우선 저널 조사·최신 논문 부족 기록:** " + eligibility["priority_search_note"],
            ])
        if a.get("illustration"):
            parts.append(f"![{a.get('illustration_alt') or '설명용 개념도'}]({a['illustration']})")
            if a.get("illustration_caption"):
                parts.append(str(a["illustration_caption"]))
        primary_link = (f"[원출처]({a['source_url']})" if general
                        else f"[원 논문 DOI](https://doi.org/{normalize_doi(a['doi'])})")
        parts.extend([a["body_md"], primary_link])
        for s in a.get("sources", []):
            parts.append(f"[{s.get('label', '출처')}]({s['url']})")
    parts.append(issue["closing_md"])
    return "\n\n".join(parts) + "\n"


IMPORT_LOCK = threading.RLock()


def resolve_data_dir(value: Path | str | None = None) -> Path:
    """Use one path resolver for the viewer and every scheduled generation command."""
    if value is None:
        config = ROOT / "config.json"
        value = read_json(config).get("data_dir", "newsletters") if config.exists() else "newsletters"
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("data_dir에는 보관 폴더 경로가 필요합니다.")
    path = Path(value).expanduser()
    return (path if path.is_absolute() else ROOT / path).resolve()


@contextmanager
def file_lock(data_dir: Path, name: str = ".archive.lock"):
    """OS lock shared by HTTP imports, CLI imports and index maintenance.

    The lock file stays on disk; the OS releases the actual lock after a crash.
    Keeping the file avoids the unlink/recreate race between waiting processes.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    with IMPORT_LOCK, (data_dir / name).open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        deadline = time.monotonic() + 15
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("다른 저장 작업이 진행 중입니다. 잠시 후 다시 실행하세요.")
                time.sleep(0.05)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def create_import_staging(data_dir: Path) -> Path:
    """Keep the archive's inherited Windows ACL when a staging folder is renamed."""
    if os.name != "nt":
        return Path(tempfile.mkdtemp(prefix=".import-", dir=data_dir))
    # Windows mkdtemp uses mode 0o700, creating an owner-only DACL that survives
    # rename. A normal mkdir inherits the existing archive ACL without adding
    # permissions or changing the parent directory.
    for _ in range(100):
        staging = data_dir / (".import-" + secrets.token_hex(16))
        try:
            staging.mkdir(mode=0o755, exist_ok=False)
        except FileExistsError:
            continue
        return staging
    raise FileExistsError("가져오기 임시 폴더의 고유한 이름을 만들지 못했습니다.")


def import_issue(issue: dict, data_dir: Path, source_dir: Path | None = None,
                 result: dict | None = None, *, evidence_files: tuple[str, ...] = ()) -> Path:
    """Validate and import exactly one issue. Never execute code or overwrite history."""
    issue = copy.deepcopy(issue)
    errors = validate_issue(issue)
    if errors:
        raise ValueError("\n".join(errors))
    data_dir.mkdir(parents=True, exist_ok=True)
    with file_lock(data_dir):
        destination = data_dir / issue["date"]
        if destination.exists():
            raise FileExistsError(f"{issue['date']} 뉴스가 이미 있습니다. 기존 파일은 덮어쓰지 않았습니다.")
        history = publication_history(data_dir)
        if issue["date"] in history["published_dates"]:
            raise FileExistsError(f"{issue['date']}에는 이미 뉴스를 발행했습니다. 기사를 삭제해도 같은 날짜에 다시 발행하지 않습니다.")
        old, warnings = load_issues(data_dir)
        if warnings:
            raise ValueError("기존 보관함 점검이 필요해 중복 검사를 완료하지 못했습니다: " + " / ".join(warnings))
        seen = {a["doi"] for a in history["doi_articles"]} | editorial_policy()["excluded"]
        seen_sources = {a["source_url"] for a in history["source_articles"]}
        history_path = data_dir / "doi_history.json"
        if history_path.exists():
            index = read_json(history_path)
            seen.update(normalize_doi(d) for d in index.get("known_excluded_dois", []) if isinstance(d, str))
        for a in issue["articles"]:
            if article_kind(issue, a) == "general":
                a["kind"] = "general"
                a["source_url"] = canonical_source_url(a["source_url"])
                if a["source_url"] in seen_sources and not a.get("repeat_reason", "").strip():
                    raise ValueError(f"이미 소개된 원출처: {a['source_url']} — 중요한 후속 증거/정정은 repeat_reason에 사유를 기록하세요.")
            else:
                a["doi"] = normalize_doi(a["doi"])
                if a["doi"] in seen and not a.get("repeat_reason", "").strip():
                    raise ValueError(f"이미 소개/제외된 DOI: {a['doi']} — 중요한 후속 증거/정정은 repeat_reason에 사유를 기록하세요.")
        staging = create_import_staging(data_dir)
        try:
            for a in issue["articles"]:
                svg = a.pop("illustration_svg", None)
                if svg is not None:
                    path = f"illustrations/{a['id']}.svg"
                    a["illustration"] = path
                    image_path = staging / path
                    image_path.parent.mkdir(exist_ok=True)
                    image_path.write_text(validate_svg(svg), encoding="utf-8")
                elif a.get("illustration"):
                    if source_dir is None:
                        raise ValueError("브라우저로 가져올 JSON에는 illustration_svg를 포함해야 합니다. 이미지 파일은 폴더 방식으로 추가할 수 있습니다.")
                    source = confined(source_dir, a["illustration"])
                    if not source.is_file() or source.stat().st_size > MAX_JSON:
                        raise ValueError(f"그림 파일이 없거나 너무 큽니다: {a['illustration']}")
                    dest = confined(staging, a["illustration"])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if source.suffix.lower() == ".svg":
                        dest.write_text(validate_svg(source.read_text(encoding="utf-8")), encoding="utf-8")
                    else:
                        shutil.copyfile(source, dest)
                else:
                    # Never invent a scientific illustration when it is absent.
                    a["illustration"] = ""
            for filename in evidence_files:
                if source_dir is None or filename not in {"research-evidence.md", "runtime-evidence.json"}:
                    raise ValueError("지원하지 않는 조사 기록 파일입니다.")
                source = confined(source_dir, filename)
                if not source.is_file() or source.stat().st_size > MAX_JSON:
                    raise ValueError("조사 기록 파일이 없거나 8 MB보다 큽니다.")
                if filename.endswith(".json"):
                    read_json(source)
                else:
                    source.read_text(encoding="utf-8-sig")
                shutil.copyfile(source, staging / filename)
            if evidence_files:
                issue.setdefault("provenance", {})["evidence_files"] = list(evidence_files)
            issue.setdefault("provenance", {"kind": "imported_file", "note": "작성자가 제공한 자료. 앱은 출처를 자동 검증하지 않습니다."})
            write_json(staging / "issue.json", issue)
            (staging / "original.md").write_text(issue_markdown(issue), encoding="utf-8")
            staging.rename(destination)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        # Library remains usable even if index refresh fails, because it is scanned on demand.
        try:
            write_indexes(data_dir, load_issues(data_dir)[0], _locked=True)
        except (OSError, ValueError) as e:
            print(f"주의: 중복 색인 갱신 실패(호 저장은 완료): {e}", file=sys.stderr)
            if result is not None:
                result["index_warning"] = str(e)
        return destination


def _plain_archive_path(data_dir: Path, path: Path) -> Path:
    """Reject redirected paths before copying or moving archive data."""
    path.relative_to(data_dir)
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("연결된 파일·폴더는 기사 삭제에서 지원하지 않습니다.")
    return path


def _check_archive_tree(data_dir: Path, folder: Path) -> None:
    pending = [_plain_archive_path(data_dir, folder)]
    while pending:
        for path in pending.pop().iterdir():
            _plain_archive_path(data_dir, path)
            if path.is_dir():
                pending.append(path)
            elif not path.is_file():
                raise ValueError("일반 파일이 아닌 항목이 있어 기사 삭제를 중단했습니다.")


def delete_article(data_dir: Path, day: str, article_id: str) -> dict:
    """Delete one article with a full backup and rollback under the archive lock.

    All replacement files are prepared before moving live data. The original
    date directory remains in .trash after success, including unreferenced
    images and attachments. A failure before commit restores the live issue
    and any replaced histories; failure to update the final audit record is
    reported as a warning after the committed deletion.
    """
    if not is_date(day):
        raise ValueError("날짜 형식이 올바르지 않습니다.")
    if not isinstance(article_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", article_id):
        raise ValueError("기사 id는 영문/숫자/_/- 조합이어야 합니다.")
    data_dir = Path(data_dir).resolve()
    if not data_dir.is_dir():
        raise FileNotFoundError("해당 날짜의 뉴스가 없습니다.")
    with file_lock(data_dir):
        destination = _plain_archive_path(data_dir, data_dir / day)
        if not destination.is_dir():
            raise FileNotFoundError("해당 날짜의 뉴스가 없습니다.")
        _check_archive_tree(data_dir, destination)
        issue = read_json(destination / "issue.json")
        errors = validate_issue(issue, archived=True)
        if issue.get("date") != day:
            errors.append("폴더명과 JSON 날짜가 다릅니다.")
        if errors:
            raise ValueError("기존 뉴스 점검이 필요합니다: " + " / ".join(errors))
        if not any(article["id"] == article_id for article in issue["articles"]):
            raise FileNotFoundError("해당 기사가 없습니다. 목록을 새로고침해 주세요.")
        issues, warnings = load_issues(data_dir)
        if warnings:
            raise ValueError("보관함 점검이 필요해 삭제 이력을 갱신할 수 없습니다: " + " / ".join(warnings))
        remaining = [article for article in issue["articles"] if article["id"] != article_id]
        updated = {**issue, "articles": remaining}
        # These identities were already published. Preserve the full history
        # and date marker even when the last visible article is removed.
        indexes = _publication_indexes(data_dir)
        for name in indexes:
            path = _plain_archive_path(data_dir, data_dir / name)
            if path.exists() and not path.is_file():
                raise ValueError("중복 이력 경로가 일반 파일이 아닙니다.")
        trash = _plain_archive_path(data_dir, data_dir / ".trash")
        trash.mkdir(exist_ok=True)
        operation = _plain_archive_path(data_dir, trash / ("delete-" + secrets.token_hex(16)))
        operation.mkdir(exist_ok=False)
        backup = operation / day
        replacement = operation / "replacement"
        staged_indexes = operation / "indexes"
        old_indexes = operation / "previous-indexes"
        staged_indexes.mkdir()
        old_indexes.mkdir()
        manifest = {"schema_version": 1, "operation": "delete_article",
                    "reason": "user_requested_article_deletion", "date": day,
                    "article_id": article_id,
                    "requested_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "remaining_articles": len(remaining), "issue_deleted": not remaining,
                    "backup_directory": day, "state": "prepared"}
        # Preparation failures leave the live directory and both histories intact.
        if remaining:
            shutil.copytree(destination, replacement)
            write_json(replacement / "issue.json", updated)
            (replacement / "original.md").write_text(issue_markdown(updated), encoding="utf-8")
        previous = {}
        for name, value in indexes.items():
            path = data_dir / name
            previous[name] = path.exists()
            if previous[name]:
                shutil.copyfile(path, old_indexes / name)
            write_json(staged_indexes / name, value)
        write_json(operation / "manifest.json", manifest)
        moved_original = False
        installed_replacement = False
        installed_indexes = []
        try:
            _plain_archive_path(data_dir, destination).rename(_plain_archive_path(data_dir, backup))
            moved_original = True
            if remaining:
                _plain_archive_path(data_dir, replacement).rename(destination)
                installed_replacement = True
            for name in indexes:
                os.replace(_plain_archive_path(data_dir, staged_indexes / name),
                           _plain_archive_path(data_dir, data_dir / name))
                installed_indexes.append(name)
        except Exception as error:
            recovery_errors = []
            for name in reversed(installed_indexes):
                try:
                    if previous[name]:
                        os.replace(_plain_archive_path(data_dir, old_indexes / name),
                                   _plain_archive_path(data_dir, data_dir / name))
                    else:
                        _plain_archive_path(data_dir, data_dir / name).unlink()
                except (OSError, ValueError) as recovery_error:
                    recovery_errors.append(str(recovery_error))
            try:
                if installed_replacement:
                    _plain_archive_path(data_dir, destination).rename(replacement)
                if moved_original:
                    _plain_archive_path(data_dir, backup).rename(destination)
            except (OSError, ValueError) as recovery_error:
                recovery_errors.append(str(recovery_error))
            manifest["state"] = "recovery_required" if recovery_errors else "rolled_back"
            try:
                write_json(operation / "manifest.json", manifest)
            except OSError:
                pass
            if recovery_errors:
                raise OSError(f"삭제 복구를 완료하지 못했습니다. 복구 자료: {operation} — "
                              + " / ".join(recovery_errors)) from error
            raise
        result = {"date": day, "article_id": article_id, "remaining_articles": len(remaining),
                  "issue_deleted": not remaining,
                  "message": "마지막 기사와 날짜 슬롯을 삭제했습니다." if not remaining else "기사를 삭제했습니다."}
        manifest["state"] = "committed"
        try:
            write_json(operation / "manifest.json", manifest)
        except OSError as error:
            result["warning"] = f"삭제와 원본 백업은 완료했지만 삭제 기록의 완료 표시를 갱신하지 못했습니다: {error}"
        return result


def summaries(issues: list[dict]) -> list[dict]:
    result = []
    for issue in issues:
        arts = issue["articles"]
        result.append({"date": issue["date"], "title": issue["title"], "summary": issue["summary"],
                       "count": len(arts), "illustration_count": sum(bool(a.get("illustration")) for a in arts),
                       "article_titles": [a["title"] for a in arts],
                       "tags": list(dict.fromkeys(t for a in arts for t in a.get("tags", []))),
                       "search_text": " ".join([issue["date"], issue["title"], issue["summary"]] +
                                                [" ".join([a["title"], a.get("paper_title", a.get("source_title", "")),
                                                           a.get("journal", a.get("publisher", "")), a.get("doi", a.get("source_url", "")),
                                                           " ".join(a.get("tags", []))]) for a in arts])})
    return result


def export_static(data_dir: Path, output: Path) -> None:
    """One-file, offline, read-only viewer; no Python needed to open the export."""
    import base64
    issues, warnings = load_issues(data_dir)
    media = {}
    for issue in issues:
        for a in issue["articles"]:
            if a.get("illustration"):
                p = confined(data_dir / issue["date"], a["illustration"])
                if p.is_file():
                    if p.suffix.lower() == ".svg":
                        validate_svg(p.read_text(encoding="utf-8"))
                    key = issue["date"] + "/" + a["illustration"]
                    media[key] = f"data:{MEDIA_TYPES[p.suffix.lower()]};base64," + base64.b64encode(p.read_bytes()).decode()
    from generation import weekly_schedule
    profile = mobile_profile(read_json(ROOT / "profile.json")) if (ROOT / "profile.json").exists() else {}
    config = read_json(ROOT / "config.json") if (ROOT / "config.json").is_file() else {}
    packed = json.dumps({**archive_metadata(data_dir, config),
                         "issues": issues, "summaries": summaries(issues), "media": media, "warnings": warnings,
                         "profile": profile, "calendar": weekly_schedule()[0]}, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    page = (CODE_ROOT / "static/index.html").read_text(encoding="utf-8")
    page = page.replace('<link rel="stylesheet" href="/static/style.css">', "<style>" + (CODE_ROOT / "static/style.css").read_text(encoding="utf-8") + "</style>")
    js = (CODE_ROOT / "static/app.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    # An exported snapshot has no manager connection or mutable controls.
    page = page.replace('<script src="/static/manager.js" defer></script>', "")
    manager_css = CODE_ROOT / "static/manager.css"
    page = page.replace('<link rel="stylesheet" href="/static/manager.css">',
                        "<style>" + manager_css.read_text(encoding="utf-8") + "</style>" if manager_css.is_file() else "")
    page = page.replace('<script src="/static/app.js" defer></script>', f"<script>window.CO2_EMBEDDED={packed};</script><script defer>{js}</script>")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")


def validate_mobile_host(value: str | None, *, read_only: bool) -> str | None:
    """Accept one configured Tailscale DNS name, never a URL or wildcard."""
    if value is None:
        return None
    if not read_only:
        raise ValueError("--allowed-host는 --read-only와 함께 사용해야 합니다.")
    if not isinstance(value, str):
        raise ValueError("허용할 기기의 정확한 .ts.net 호스트 이름이 필요합니다.")
    hostname = value.lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (len(hostname) > 253 or not hostname.endswith(".ts.net")
            or len(hostname.split(".")) < 3
            or not all(re.fullmatch(label, part) for part in hostname.split("."))):
        raise ValueError("--allowed-host에는 포트·경로·와일드카드 없는 정확한 .ts.net 호스트 이름만 허용합니다.")
    return hostname


def validate_https_port(value: object) -> int:
    """Keep the external HTTPS authority independent of the loopback port."""
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("HTTPS 포트는 1~65535 범위의 정수여야 합니다.")
    return value


def mobile_authority(host: str, https_port: int) -> str:
    return host if https_port == 443 else f"{host}:{https_port}"


def archive_metadata(data_dir: Path, config: dict) -> dict:
    """Stable browser namespace without publishing either local directory."""
    from library_identity import archive_identifier
    settings = config.get("paper_chat")
    return {"archive_id": archive_identifier(ROOT, data_dir),
            "chat_legacy_migration": isinstance(settings, dict) and settings.get("migrate_legacy_history") is True}


def mobile_profile(profile: dict) -> dict:
    """Expose display text only, without the desktop's editorial configuration."""
    result = {key: profile[key] for key in ("name", "description", "journal_note", "kind", "topic")
              if isinstance(profile.get(key), str)}
    tags = profile.get("focus_tags")
    if isinstance(tags, list):
        result["focus_tags"] = [tag for tag in tags if isinstance(tag, str)]
    return result


def mobile_status(state: dict) -> dict:
    """Do not publish paths or arbitrary diagnostic text from generation state."""
    messages = {
        "idle": "아직 자동 작성 기록이 없습니다.",
        "queued": "뉴스 조사 시작을 기다리고 있습니다.",
        "running": "새 뉴스를 조사·작성하고 있습니다.",
        "cancelling": "뉴스 작성을 취소하고 있습니다. 정리가 끝날 때까지 기다려 주세요.",
        "cancelled": "뉴스 작성을 취소했습니다. 발행되지 않은 작업은 이력에 넣지 않습니다.",
        "already_exists": "이 날짜에는 이미 뉴스를 발행했습니다. 삭제한 기사도 발행 이력에 남습니다.",
        "success": "웹 조사 뉴스와 그림이 보관함에 저장됐습니다.",
        "failed": "뉴스 작성에 문제가 있습니다. 자세한 내용은 PC에서 확인하세요.",
        "interrupted": "뉴스 작성이 중단되었거나 지연됐습니다. PC에서 확인하세요.",
        "saved_with_warning": "뉴스는 저장됐습니다. 후속 점검 내용은 PC에서 확인하세요.",
    }
    status = state.get("status")
    if not isinstance(status, str) or status not in messages:
        status = "failed"
    from generation import weekly_schedule
    result = {"status": status, "message": messages[status], "timezone": weekly_schedule()[0]["timezone"]}
    for key in ("last_attempt_at", "last_success_at", "started_at", "finished_at"):
        value = state.get(key)
        try:
            dt.datetime.fromisoformat(value)
        except (TypeError, ValueError):
            value = None
        result[key] = value
    for key in ("date", "last_success_date"):
        value = state.get(key)
        result[key] = value if is_date(value) else None
    result["stale"] = state.get("stale") is True
    schedule = state.get("schedule")
    result["schedule"] = {"registered": isinstance(schedule, dict) and schedule.get("registered") is True}
    return result


class LocalHTTPServer(ThreadingHTTPServer):
    """Keep one reader per port, including on Windows where reuse can overlap."""
    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self):
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


# A reader may answer before it reads a request body (403, 413, 415 ...).
# Closing a socket with unread or still-arriving input makes Windows reset the
# connection, and the reset can discard that answer before the client reads it
# (WinError 10053). So after answering, stop sending and discard the part of
# the body not received yet: until it has arrived, the client closes, or a
# byte budget or deadline runs out.
LINGER_SECONDS = 2.0
LINGER_UNDECLARED_BYTES = 64 * 1024


def linger_budget(headers, largest_body: int) -> int:
    """Bytes of request input to discard after an answer; 0 when no body was sent."""
    if headers is None:  # the request line or headers did not parse
        return LINGER_UNDECLARED_BYTES
    lengths = headers.get_all("Content-Length", [])
    chunked = headers.get_all("Transfer-Encoding", [])
    if not lengths and not chunked:
        return 0
    if len(lengths) == 1 and not chunked and re.fullmatch(r"[0-9]{1,10}", lengths[0]):
        declared = int(lengths[0])
        if declared <= largest_body:
            return declared
    # Invalid, chunked or larger than this reader accepts (413): never read it all.
    return LINGER_UNDECLARED_BYTES


def buffered_input(rfile, connection: socket.socket) -> int:
    """Request bytes already received but not read by the handler; never waits."""
    try:
        connection.setblocking(False)  # an empty buffer then takes only what has arrived
        return len(rfile.peek())
    except (OSError, ValueError, AttributeError):  # timed out, closed or unbuffered
        return 0


def linger_close(connection: socket.socket, budget: int, seconds: float = LINGER_SECONDS) -> None:
    """Half-close an answered connection, then drop at most budget bytes of input.

    Returns once the client closes, the budget is used, the deadline passes or
    the socket fails. socketserver closes the socket afterwards.
    """
    try:
        connection.shutdown(socket.SHUT_WR)
        deadline = time.monotonic() + seconds
        while budget > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            connection.settimeout(remaining)
            data = connection.recv(min(budget, 64 * 1024))
            if not data:
                return
            budget -= len(data)
    except OSError:  # includes the timeout and a client that already reset
        pass


def handler_factory(data_dir: Path, token: str, *, read_only: bool = False,
                    allowed_host: str | None = None, https_port: int = 443,
                    shutdown_token: str | None = None):
    allowed_host = validate_mobile_host(allowed_host, read_only=read_only)
    https_port = validate_https_port(https_port)
    mobile_hosts = {mobile_authority(allowed_host, https_port)} if allowed_host else set()
    owner_cache = {"key": None, "login": None}

    def mobile_reader_allowed(headers) -> bool:
        """Mobile listener: once the owner's Tailscale login is on record, only that login reads the archive.
        Before that (no login saved yet) the Tailscale host check alone decides, as before."""
        settings_path = reader_root / "config.json"
        try:
            stat = settings_path.stat()
            key = (stat.st_mtime_ns, stat.st_size)
            if owner_cache["key"] != key:
                settings = read_json(settings_path).get("paper_chat", {})
                login = settings.get("mobile_login") if isinstance(settings, dict) else None
                owner_cache.update(key=key, login=login if isinstance(login, str) and login.strip() else None)
        except (OSError, ValueError):
            pass  # keep the last value that could be read
        return owner_cache["login"] is None or headers.get_all("Tailscale-User-Login", []) == [owner_cache["login"]]

    if allowed_host and https_port == 443:
        mobile_hosts.add(allowed_host + ":443")
    config = read_json(ROOT / "config.json") if (ROOT / "config.json").is_file() else {}
    metadata = {**archive_metadata(data_dir, config), "read_only": read_only,
                "allowed_host": allowed_host, "https_port": https_port}
    reader_root = ROOT
    article_delete_token = secrets.token_urlsafe(32)
    manager = None
    manager_config_path = MANAGER_ROOT / "config.json"
    manager_config = read_json(manager_config_path) if manager_config_path.is_file() else {}
    manager_settings = manager_config.get("manager")
    if (isinstance(manager_settings, dict) and manager_settings.get("enabled") is True
            and (CODE_ROOT / "news_manager/http.py").is_file()):
        from news_manager.http import ManagerHTTP
        manager = ManagerHTTP(CODE_ROOT, ROOT, data_dir, read_only, allowed_host, https_port)
    chat = None
    largest_body = MAX_JSON  # imports; manager settings and questions are smaller
    if (all((CODE_ROOT / name).is_file() for name in ("paper_chat_http.py", "paper_chat_provider.py"))
            and (ROOT / "config.json").is_file()):
        settings = config.get("paper_chat")
        if isinstance(settings, dict) and settings.get("enabled") is True:
            from paper_chat_http import PaperChat
            from paper_chat_documents import MAX_FILE_BYTES
            chat = PaperChat(ROOT, data_dir, read_only, allowed_host, settings.get("mobile_login"),
                             settings=settings, https_port=https_port, manager_root=MANAGER_ROOT)
            largest_body = max(largest_body, MAX_FILE_BYTES)

    class Handler(BaseHTTPRequestHandler):
        server_version = "CO2News/1.0"
        manager_root = MANAGER_ROOT

        def log_message(self, format, *args):
            # Keep console readable; a library load may request several assets.
            if len(args) > 1 and str(args[1]) not in {"200", "304"}:
                if getattr(self, "path", "").partition("?")[0] == "/api/paper-chat/document":
                    return super().log_message("paper attachment request: %s", args[1])
                super().log_message(format, *args)

        def host_ok(self) -> bool:
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1:
                return False
            host = hosts[0]
            local_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            if host in local_hosts:
                return True
            # Forwarded headers are deliberately ignored. Read-only is a fixed
            # property of this listener, including when Host names loopback.
            return host.lower() in mobile_hosts

        def article_delete_authorized(self, *, sending=False) -> bool:
            # Match the manager/paper-chat trust boundary: only this loopback
            # listener trusts the identity header supplied by Tailscale Serve.
            if self.client_address[0] != "127.0.0.1" or not self.host_ok():
                return False
            host = self.headers["Host"].lower()
            if read_only:
                settings_path = reader_root / "config.json"
                settings = read_json(settings_path).get("paper_chat", {}) if settings_path.is_file() else {}
                login = settings.get("mobile_login") if isinstance(settings, dict) else None
                if (host not in mobile_hosts or not isinstance(login, str) or not login.strip()
                        or self.headers.get_all("Tailscale-User-Login", []) != [login]
                        or self.headers.get_all("X-Forwarded-Proto", ["https"]) != ["https"]):
                    return False
                origin = "https://" + mobile_authority(allowed_host, https_port)
            else:
                origin = "http://" + host
            origins = self.headers.get_all("Origin", [])
            return origins == [origin] if sending or origins else True

        def article_delete_has_token(self) -> bool:
            supplied = self.headers.get_all("X-Article-Delete-Token", [])
            expected = article_delete_token
            if not supplied and not read_only:
                # Keep an already-open PC page working during this update.
                supplied = self.headers.get_all("X-Import-Token", [])
                expected = token
            return len(supplied) == 1 and supplied[0].isascii() and secrets.compare_digest(supplied[0], expected)

        def send(self, code: int, body: bytes, content_type: str = "application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(body)

        def json_response(self, code: int, obj: object):
            self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def finish(self):
            # One request per connection (HTTP/1.0). Let an early answer reach
            # the client instead of being lost to a reset over an unread body.
            budget = linger_budget(getattr(self, "headers", None), largest_body)
            if budget:
                budget -= buffered_input(self.rfile, self.connection)  # needs no draining
            super().finish()
            if budget > 0:
                linger_close(self.connection, budget)

        def do_GET(self):
            if not self.host_ok():
                return self.json_response(403, {"error": "허용되지 않는 호스트입니다." if read_only else "localhost 요청만 허용합니다."})
            try:
                path = unquote(urlsplit(self.path).path)
                # Mobile listener with the owner's login on record: any other account gets the page shell and the
                # listener's identity (the PC's own health checks read it), never the archive.
                outsider = read_only and not mobile_reader_allowed(self.headers)
                if outsider and path not in {"/", "/favicon.ico", "/api/config"} and not path.startswith("/static/"):
                    return self.json_response(403, {"error": "이 보관함을 연결한 본인 Tailscale 계정의 기기에서만 볼 수 있습니다."})
                if manager and manager.get(self, path):
                    return
                if chat and self.path == "/api/paper-chat/options":
                    return chat.options(self)
                if chat and self.path.partition("?")[0] == "/api/paper-chat/documents":
                    return chat.documents(self, "list")
                if path == "/api/config":
                    if outsider:
                        return self.json_response(200, {**metadata, "application": "research-news-mobile"})
                    from generation import weekly_schedule, schedule_label
                    calendar, _ = weekly_schedule()
                    features = {"paper_chat_enabled": True} if chat and chat.authorized(self) else {}
                    features["can_delete_articles"] = self.article_delete_authorized()
                    if features["can_delete_articles"]:
                        features["article_delete_token"] = article_delete_token
                    if read_only:
                        profile = read_json(ROOT / "profile.json") if (ROOT / "profile.json").exists() else {}
                        return self.json_response(200, {**metadata, **features, "application": "research-news-mobile",
                            "storage_label": "이 PC의 뉴스 보관함", "profile": mobile_profile(profile),
                            "schedule": schedule_label(calendar), "calendar": calendar})
                    return self.json_response(200, {**metadata, **features, "data_dir": str(data_dir), "import_token": token,
                        "application": "research-news", "project_root": str(ROOT),
                        "profile": read_json(ROOT / "profile.json") if (ROOT / "profile.json").exists() else {},
                        "schedule": schedule_label(calendar), "calendar": calendar, "automatic_local_delivery": False})
                if path == "/api/status":
                    from generation import read_status
                    status = read_status(data_dir)
                    return self.json_response(200, mobile_status(status) if read_only else status)
                if path == "/api/issues":
                    issues, warnings = load_issues(data_dir)
                    if read_only and warnings:
                        warnings = [f"보관함의 {len(warnings)}개 항목을 PC에서 점검해 주세요."]
                    return self.json_response(200, {"issues": summaries(issues), "warnings": warnings})
                if path == "/api/doi-history":
                    if read_only:
                        return self.json_response(403, {"error": "모바일 읽기 전용 화면에서는 지원하지 않습니다."})
                    return self.json_response(200, _publication_indexes(data_dir)["doi_history.json"])
                if path == "/api/source-history":
                    if read_only:
                        return self.json_response(403, {"error": "모바일 읽기 전용 화면에서는 지원하지 않습니다."})
                    return self.json_response(200, _publication_indexes(data_dir).get("source_history.json", source_index([])))
                if path.startswith("/api/issue/"):
                    day = path[len("/api/issue/"):]
                    if not is_date(day):
                        raise ValueError("날짜 형식이 올바르지 않습니다.")
                    for issue in load_issues(data_dir)[0]:
                        if issue["date"] == day:
                            return self.json_response(200, issue)
                    return self.json_response(404, {"error": "해당 날짜의 뉴스가 없습니다."})
                if path.startswith("/media/"):
                    relative = path[len("/media/"):]
                    parts = relative.split("/", 1)
                    if len(parts) != 2 or not is_date(parts[0]):
                        raise ValueError("잘못된 이미지 경로입니다.")
                    p = confined(data_dir, relative)
                    if p.suffix.lower() not in MEDIA_TYPES:
                        raise ValueError("허용되지 않는 이미지 형식입니다.")
                    if not p.is_file():  # folders and device names are never opened
                        raise FileNotFoundError(relative)
                    data = p.read_bytes()
                    if p.suffix.lower() == ".svg":
                        validate_svg(data.decode("utf-8"))
                    return self.send(200, data, MEDIA_TYPES[p.suffix.lower()])
                assets = {"/": ("index.html", "text/html; charset=utf-8"),
                          "/static/style.css": ("style.css", "text/css; charset=utf-8"),
                          "/static/app.js": ("app.js", "text/javascript; charset=utf-8")}
                if path in {"/static/manager.js", "/static/manager.css"}:
                    name = path.rsplit("/", 1)[1]
                    assets[path] = (name, "text/javascript; charset=utf-8" if name.endswith(".js") else "text/css; charset=utf-8")
                if chat and path in {"/static/paper-chat.js", "/static/paper-chat.css"} and chat.authorized(self):
                    name = path.rsplit("/", 1)[1]
                    assets[path] = (name, "text/javascript; charset=utf-8" if name.endswith(".js") else "text/css; charset=utf-8")
                if path in assets:
                    name, mime = assets[path]
                    return self.send(200, (CODE_ROOT / "static" / name).read_bytes(), mime)
                if path == "/favicon.ico":
                    return self.send(204, b"", "image/x-icon")
                return self.json_response(404, {"error": "찾을 수 없습니다."})
            except (ValueError, TypeError, KeyError) as e:
                return self.json_response(400, {"error": "요청한 자료를 읽을 수 없습니다. PC에서 확인하세요." if read_only else str(e)})
            except FileNotFoundError:
                return self.json_response(404, {"error": "파일이 없습니다."})
            except OSError as e:
                return self.json_response(500, {"error": "파일을 읽지 못했습니다. PC에서 확인하세요." if read_only else f"파일을 읽지 못했습니다: {e}"})

        def do_POST(self):
            if not self.host_ok():
                return self.json_response(403, {"error": "허용되지 않는 호스트입니다."})
            if self.path == "/api/runtime/stop":
                supplied = self.headers.get_all("X-Reader-Control", [])
                local = f"127.0.0.1:{self.server.server_port}"
                if (not shutdown_token or self.client_address[0] != "127.0.0.1"
                        or self.headers.get_all("Host", []) != [local]
                        or self.headers.get("Origin") or self.headers.get("X-Forwarded-Proto")
                        or self.headers.get_all("X-Archive-Id", []) != [metadata["archive_id"]]
                        or len(supplied) != 1 or not supplied[0].isascii()
                        or not secrets.compare_digest(supplied[0], shutdown_token)):
                    return self.json_response(403, {"error": "허용되지 않는 서버 종료 요청입니다."})
                self.json_response(200, {"stopping": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if manager and manager.post(self, unquote(urlsplit(self.path).path)):
                return
            if chat and self.path == "/api/paper-chat/ask":
                return chat.ask(self)
            if chat and self.path.partition("?")[0] == "/api/paper-chat/document":
                return chat.documents(self, "upload")
            if chat and self.path == "/api/paper-chat/document/remove":
                return chat.documents(self, "remove")
            if self.path == "/api/articles/delete":
                try:
                    authorized = self.article_delete_authorized(sending=True) and self.article_delete_has_token()
                except (OSError, ValueError, TypeError, KeyError):
                    authorized = False
                if not authorized:
                    return self.json_response(403, {"error": "기사 삭제 권한을 확인하지 못했습니다. 본인 계정으로 연결한 뒤 화면을 새로고침하세요."})
            else:
                if read_only:
                    return self.json_response(403, {"error": "이 연결에서는 뉴스 가져오기를 지원하지 않습니다. PC에서 사용하세요."})
                origin = self.headers.get("Origin")
                allowed = {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}
                if (not self.host_ok() or (origin is not None and origin not in allowed)
                    or not secrets.compare_digest(self.headers.get("X-Import-Token", ""), token)):
                    return self.json_response(403, {"error": "허용되지 않는 변경 요청입니다."})
            if self.path not in {"/api/import", "/api/articles/delete"}:
                return self.json_response(404, {"error": "찾을 수 없습니다."})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.json_response(415, {"error": "JSON 파일만 지원합니다."})
            try:
                if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                    raise ValueError("잘못된 요청 길이입니다.")
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > MAX_JSON:
                    return self.json_response(413, {"error": "JSON은 8 MB 이하여야 합니다."})
                issue = json.loads(self.rfile.read(size).decode("utf-8-sig"))
                if not isinstance(issue, dict):
                    raise ValueError("JSON 객체가 필요합니다.")
                if self.path == "/api/articles/delete":
                    result = delete_article(data_dir, issue.get("date"), issue.get("article_id"))
                    if read_only and result.get("warning"):
                        result["warning"] = "삭제와 원본 백업은 완료했지만 삭제 기록의 완료 표시를 갱신하지 못했습니다. PC에서 확인해 주세요."
                    return self.json_response(200, result)
                dest = import_issue(issue, data_dir)
                return self.json_response(201, {"date": dest.name, "message": "뉴스와 그림이 로컬 폴더에 저장됐습니다."})
            except FileExistsError as e:
                return self.json_response(409, {"error": "자료 상태가 달라 삭제를 완료하지 못했습니다. PC에서 확인해 주세요." if read_only else str(e)})
            except FileNotFoundError as e:
                return self.json_response(404, {"error": "해당 기사를 찾을 수 없습니다. 목록을 새로고침해 주세요." if read_only else str(e)})
            except (ValueError, TypeError, KeyError) as e:
                return self.json_response(400, {"error": "기사 삭제 요청이나 보관함 상태를 확인해 주세요." if read_only else str(e)})
            except OSError as e:
                return self.json_response(500, {"error": "기사 삭제를 완료하지 못했습니다. PC에서 보관함 상태를 확인해 주세요." if read_only else f"파일을 저장하지 못했습니다: {e}"})
    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="내 관심 분야 뉴스 — 날짜별 로컬 아카이브")
    parser.add_argument("--library-root", type=Path, help="공통 코드를 사용하는 독립 뉴스 보관함 폴더")
    parser.add_argument("--manager-root", type=Path, help="공통 뉴스 관리 설정과 보관함 목록의 폴더")
    parser.add_argument("--data-dir", type=Path, help="날짜 폴더가 들어 있는 뉴스 보관 경로")
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--read-only", action="store_true", help="가져오기와 내부 설정 공개를 차단하는 별도 읽기 전용 서버")
    parser.add_argument("--allowed-host", help="읽기 전용 서버에 추가로 허용할 기기의 정확한 .ts.net 호스트 이름")
    parser.add_argument("--https-port", type=int, help="Tailscale Serve의 HTTPS 포트 (기본: network.https_port 또는 443)")
    parser.add_argument("--import-issue", type=Path, help="JSON 1개를 검증하고 가져온 뒤 종료")
    parser.add_argument("--validate", action="store_true", help="모든 호와 그림을 점검하고 DOI 색인 갱신")
    parser.add_argument("--export-static", type=Path, help="한 파일짜리 오프라인 읽기 전용 HTML 내보내기")
    args = parser.parse_args()
    try:
        configure_roots(args.library_root, args.manager_root)
        allowed_host = validate_mobile_host(args.allowed_host, read_only=args.read_only)
        if args.read_only and (args.import_issue or args.validate or args.export_static):
            raise ValueError("--read-only는 서버 실행 전용이며 가져오기·검사·내보내기 명령과 함께 사용할 수 없습니다.")
        data_dir = resolve_data_dir(args.data_dir)
        if args.read_only:
            if not data_dir.is_dir():
                raise ValueError("읽기 전용 서버를 열기 전에 PC에서 뉴스 보관 폴더를 만들어 주세요.")
        elif args.import_issue or args.validate or args.export_static:
            data_dir.mkdir(parents=True, exist_ok=True)
        if args.import_issue:
            src = args.import_issue.expanduser().resolve()
            dest = import_issue(read_json(src), data_dir, src.parent)
            print(f"저장 완료: {dest}")
            return 0
        if args.validate:
            issues, warnings = load_issues(data_dir)
            for issue in issues:
                for a in issue["articles"]:
                    if a.get("illustration"):
                        p = confined(data_dir / issue["date"], a["illustration"])
                        if p.is_file() and p.suffix.lower() == ".svg":
                            try:
                                validate_svg(p.read_text(encoding="utf-8"))
                            except ValueError as e:
                                warnings.append(f"{p}: {e}")
            print(f"{len(issues)}개 호 / {sum(len(i['articles']) for i in issues)}개 기사")
            for warning in warnings:
                print("주의:", warning)
            with file_lock(data_dir):
                # Rescan while locked so a concurrent completed import is not lost.
                write_indexes(data_dir, load_issues(data_dir)[0], _locked=True)
            return 1 if warnings else 0
        if args.export_static:
            export_static(data_dir, args.export_static.expanduser().resolve())
            print(f"HTML 저장 완료: {args.export_static}")
            return 0
        if ROOT == CODE_ROOT == MANAGER_ROOT:
            from starter_runtime import prepare_starter
            prepare_starter(ROOT, **{"mobile_port" if args.read_only else "desktop_port": args.port},
                            https_port=args.https_port)
        if args.port is None:
            config = read_json(ROOT / "config.json") if (ROOT / "config.json").is_file() else {}
            network = config.get("network", {})
            if not isinstance(network, dict):
                raise ValueError("config.json의 network는 설정 객체여야 합니다.")
            args.port = network.get("mobile_port" if args.read_only else "desktop_port",
                                    8766 if args.read_only else 8765)
        if type(args.port) is not int or not 1 <= args.port <= 65535:
            raise ValueError("포트는 1~65535 범위여야 합니다.")
        https_port = args.https_port
        if https_port is None:
            config = read_json(ROOT / "config.json") if (ROOT / "config.json").is_file() else {}
            network = config.get("network", {})
            if not isinstance(network, dict):
                raise ValueError("config.json의 network는 설정 객체여야 합니다.")
            https_port = network.get("https_port", 443)
        https_port = validate_https_port(https_port)
        token = secrets.token_urlsafe(32)
        from news_manager.mobile import reader_startup, register_reader, unregister_reader, watch_reader
        registration = None
        try:
            with reader_startup(CODE_ROOT, MANAGER_ROOT, ROOT, data_dir, args.port, args.read_only) as registration:
                if not args.read_only:
                    data_dir.mkdir(parents=True, exist_ok=True)
                server = LocalHTTPServer(("127.0.0.1", args.port),
                                         handler_factory(data_dir, token, read_only=args.read_only,
                                                         allowed_host=allowed_host, https_port=https_port,
                                                         shutdown_token=registration[2]["nonce"] if registration else None))
                try:
                    register_reader(registration)
                except Exception:
                    server.server_close()
                    raise
        except OSError as e:
            raise OSError(f"포트 {args.port}를 사용할 수 없습니다. --port 8766 등으로 바꾸세요. ({e})") from e
        # Graceful close waits for uploads/chat/import requests to release files.
        server.daemon_threads = False
        reader_done = threading.Event()
        threading.Thread(target=watch_reader, args=(registration, server, reader_done), daemon=True).start()
        url = f"http://127.0.0.1:{args.port}"
        manager_path = MANAGER_ROOT / "config.json"
        manager_settings = read_json(manager_path).get("manager") if manager_path.is_file() else None
        managed = (isinstance(manager_settings, dict) and manager_settings.get("enabled") is True
                   and (CODE_ROOT / "news_manager/http.py").is_file())
        stop_label = "이 서버 종료: Ctrl+C (공통 관리 프로그램은 별도 실행)" if managed else "종료: Ctrl+C"
        print(f"내 관심 분야 뉴스\n주소: {url}\n보관 폴더: {data_dir}\n{stop_label}\n")
        if args.read_only:
            print("읽기 전용 서버입니다. 가져오기는 PC의 기본 앱에서만 사용할 수 있습니다.")
            if allowed_host:
                print(f"허용한 기기 주소: https://{mobile_authority(allowed_host, https_port)} (외부 연결은 별도의 Tailscale Serve 설정 필요)")
        elif not managed:
            print("이 앱은 로컬 읽기/가져오기 도구입니다. 웹 조사나 예약 작업을 자체 실행하지 않습니다.")
        if managed:
            print("공통 관리 프로그램이 백그라운드에서 보관함과 뉴스 조사·예약을 담당합니다.")
            print("관리 프로그램이 실행 중이면 브라우저나 실행 창을 닫아도 계속 작동합니다. 예약·모바일 연결은 관리 화면에서 끄세요.")
            print("PC를 재부팅한 뒤에는 실행_Windows.bat를 다시 여세요. Windows 자동 시작은 설치하지 않았습니다.")
        if not args.no_browser:
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        try:
            server.serve_forever(poll_interval=0.3)
        except KeyboardInterrupt:
            print("\n이 서버를 닫았습니다. 공통 관리 프로그램이 실행 중이면 보관함을 다시 열 수 있습니다. 저장된 뉴스는 유지됩니다." if managed else
                  "\n종료했습니다. 저장된 뉴스는 그대로 남아 있습니다.")
        finally:
            reader_done.set()
            server.server_close()
            unregister_reader(registration)
        return 0
    except (ValueError, OSError, TypeError) as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
