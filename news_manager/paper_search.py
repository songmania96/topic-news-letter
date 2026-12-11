"""Host tools for choosing research-news papers from their abstracts.

2026-12-03 user decision: today's papers are chosen from abstracts; only the chosen papers are read
in full (body, figures, supporting information) for writing. A paper must never be left out of the
candidates just because a publisher page did not open, and every web page goes through the user's
ego lite browser (the hosted web search of the AI is switched off in this flow).

The editor model calls three host-run tools (offered to the Claude session through mcp_bridge):
- search_papers: the Crossref index of journal articles, by topic, journal and date. Elsevier papers
  are listed there too, although their pages show a human check to automated browsers.
- paper_details: the verified first online date and the abstract of each DOI, from Crossref, the
  official Elsevier API (Elsevier papers) or, failing those, the article page opened in ego lite.
- open_page: a public page of a scholarly site opened in ego lite (publisher search results,
  journal metric pages). Check pages and CAPTCHAs are never touched; they are reported as blocked.
Crossref and the Elsevier API are data services, not browsers. The Elsevier key is sent only as a
request header and never appears in a result, receipt or log.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import ipaddress
import json
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.etree import ElementTree

from . import ego_tasks, papers

CROSSREF_WORKS = "https://api.crossref.org/works"
CROSSREF_JOURNALS = "https://api.crossref.org/journals"
SELECT = ("DOI,title,container-title,publisher,type,published-online,published-print,issued,created,"
          "is-referenced-by-count,abstract,ISSN,update-to")
SEARCH_ROWS, MAX_ROWS, MAX_OFFSET = 20, 40, 400
DETAIL_BATCH = 8
SEARCH_ABSTRACT_CHARS = 500
ABSTRACT_CHARS = 3500
PAGE_TEXT_CHARS = 9000
PAGE_LINKS = 60
MAX_TOOL_TEXT = 60_000
BUDGETS = {"candidates": 160, "writing": 30, "review": 0}
CANDIDATE_SECONDS = 45 * 60
PAGE_TIMEOUT = 150
DETAIL_PAGE_SECONDS = 60
PHASE_TOOLS = {"candidates": {"search_papers", "paper_details", "open_page"},
               "writing": {"paper_details", "open_page"}, "review": set()}
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")

# ISSNs of the CO2 library's 13 priority journals (print and electronic). Other names are resolved
# against the Crossref journal list by exact title.
KNOWN_ISSNS = {
    "nature catalysis": ("2520-1158",),
    "acs catalysis": ("2155-5435",),
    "applied catalysis b environment and energy": ("0926-3373", "1873-3883"),
    "applied catalysis b environmental": ("0926-3373", "1873-3883"),
    "chemical engineering journal": ("1385-8947", "1873-3212"),
    "journal of the american chemical society": ("0002-7863", "1520-5126"),
    "jacs": ("0002-7863", "1520-5126"),
    "angewandte chemie international edition": ("1433-7851", "1521-3773"),
    "energy and environmental science": ("1754-5692", "1754-5706"),
    "nature energy": ("2058-7546",),
    "nature": ("0028-0836", "1476-4687"),
    "science": ("0036-8075", "1095-9203"),
    "nature communications": ("2041-1723",),
    "advanced materials": ("0935-9648", "1521-4095"),
    "separation and purification technology": ("1383-5866", "1873-3794"),
}
_resolved_journals: dict[str, tuple[str, ...]] = {}

# open_page reaches scholarly publishers, indexes and journal-metric pages only: the browser holds the
# user's own sign-ins, so arbitrary sites (and local or private network addresses) are refused.
ALLOWED_SITES = (
    "doi.org", "crossref.org", "nature.com", "springer.com", "springernature.com", "biomedcentral.com",
    "wiley.com", "acs.org", "rsc.org", "science.org", "sciencedirect.com", "elsevier.com", "cell.com",
    "tandfonline.com", "sagepub.com", "iop.org", "aip.org", "aps.org", "pnas.org", "oup.com", "cambridge.org",
    "mdpi.com", "frontiersin.org", "plos.org", "ieee.org", "annualreviews.org", "degruyter.com", "optica.org",
    "ecsdl.org", "electrochem.org", "aiche.org", "iucr.org", "jst.go.jp", "clarivate.com", "europepmc.org",
    "ncbi.nlm.nih.gov", "osti.gov", "chemistry-europe.org", "chemistryviews.org",
)

# 2026-12-07 user decision: the search must not lean on one journal. One Crossref query over all priority journals
# returned mostly the high-volume Elsevier titles (Chemical Engineering Journal, Separation and Purification
# Technology), so a search over several journals interleaves each journal's own top results (_balanced_search).
BALANCE_ROWS, BALANCE_MAX_ROWS, BALANCE_REQUESTS = 100, 500, 8
# Crossref's public pool serves one request at a time and one per second (response headers, 2026-12-07); requests
# beyond that are refused with 429. Every Crossref request of the host waits its turn (_get_json).
CROSSREF_HOST = "https://api.crossref.org/"
CROSSREF_INTERVAL = 1.0
_crossref_lock = threading.Lock()
_crossref_last = 0.0

SEARCH_NOTE = ("Crossref 논문 색인 결과입니다. registered는 DOI 등록일(대개 온라인 공개일과 같거나 며칠 차이), "
               "online은 출판사가 등록한 온라인 공개일입니다. Elsevier 논문은 Crossref에 온라인 공개일이 없으니 "
               "paper_details로 공식 공개일과 초록을 확인하세요. abstract가 없으면 paper_details가 초록을 찾아 줍니다. "
               "Wiley·RSC·Springer Nature·Science는 화학식을 CO<sub>2</sub>처럼 등록해 색인에서 'CO'와 '2'로 나뉘므로 "
               "프로그램이 화학식의 글자 부분(CO2 → CO)도 함께 찾습니다(searched_as). 'carbon dioxide'처럼 낱말로도 검색하세요.")
BALANCE_NOTE = ("여러 저널을 함께 찾은 결과는 저널마다 정렬 기준의 상위 논문을 한 편씩 차례로 섞은 목록입니다(1위들, 그다음 "
                "2위들 …). 논문 수가 많은 저널이 목록을 독차지하지 않게 하려는 것이며, 순서가 앞이라고 관련도가 더 높다는 "
                "뜻은 아닙니다. by_journal에 저널별로 보여 준 편수와 더 있는지(more)가 있습니다. 더 보려면 offset으로 다음 "
                "쪽을 보거나 scope=listed로 그 저널만 찾으세요.")
SUBSCRIPT_DIGITS = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")
FORMULA_TOKEN = re.compile(r"[A-Za-z]+\d[A-Za-z0-9]*")  # CO2, CaCO3, Al2O3, CO2RR


class ToolError(RuntimeError):
    """A tool request the host refused or could not serve; the text goes back to the model."""


def norm_journal(name) -> str:
    text = html.unescape(str(name or "")).lower().replace("&", " and ")
    text = re.sub(r"\(.*?\)", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return re.sub(r"^the ", "", text)


def normalize_doi(value) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.I)
    return value.lower()


_INLINE = re.compile(r"</?(?:jats:)?(?:sub|sup|i|b|em|strong|italic|bold|sc|underline)\b[^>]*>|</?mml:[^>]*>", re.I)


def clean_text(value, limit) -> str:
    text = _INLINE.sub("", str(value or ""))
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(?:abstract|summary)\s*[:.]?\s+", "", text, flags=re.I)
    return text[:limit]


def crossref_query(query) -> str:
    """The text sent to Crossref for a search.

    Wiley, RSC, Springer Nature and AAAS register formulas with markup (CO<sub>2</sub>), which the Crossref index
    splits into "CO" and "2", so a plain "CO2" never matches those titles (2026-12-04 check: no Angewandte or
    Advanced Materials paper in six months). Each formula token also searches its letter parts of two or more
    characters: "CO2 capture" -> "CO2 capture CO", "CaCO3" -> "CaCO3 CaCO"."""
    text = str(query).translate(SUBSCRIPT_DIGITS)
    tokens = re.findall(r"[A-Za-z0-9]+", text)
    seen = {token.lower() for token in tokens}
    extra = []
    for token in tokens:
        if not FORMULA_TOKEN.fullmatch(token):
            continue
        for part in re.split(r"\d+", token):
            if len(part) >= 2 and part.lower() not in seen:
                seen.add(part.lower())
                extra.append(part)
    return " ".join([text, *extra])


def _date_parts(item, key):
    parts = ((item.get(key) or {}).get("date-parts") or [[]])[0] or []
    values = [value for value in parts if isinstance(value, int)]
    if not values:
        return None
    return "-".join([f"{values[0]:04d}", *(f"{value:02d}" for value in values[1:3])])


def _registered(item):
    created = item.get("created") or {}
    stamp = str(created.get("date-time") or "")[:10]
    return stamp if DATE_RE.fullmatch(stamp) else _date_parts(item, "created")


def page_date(value) -> str | None:
    match = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(value or ""))
    if not match:
        return None
    try:
        return dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return None


_PLAIN_NETLOC = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?")


def url_problem(url):
    """(reason, host): why an address may not be opened in the user's browser at all (None when it is a plain
    public https address), and its lower-case host. The site lists are checked by the callers."""
    if not isinstance(url, str) or not url or len(url) > 2000 or any(ord(char) < 33 for char in url):
        return "URL 형식이 올바르지 않습니다.", ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "URL 형식이 올바르지 않습니다.", ""
    if parts.scheme != "https":
        return "https 주소만 열 수 있습니다.", ""
    if parts.username or parts.password or "@" in parts.netloc:
        return "계정 정보가 들어간 주소는 열 수 없습니다.", ""
    # A browser reads a backslash as "/" and resolves "." and ".." path parts before it connects. The host and
    # path approved here must be the ones the browser really opens, so such addresses are refused.
    if "\\" in url or not _PLAIN_NETLOC.fullmatch(parts.netloc):
        return "주소의 호스트 형식이 올바르지 않습니다.", ""
    if any(part in (".", "..") for part in urllib.parse.unquote(parts.path).split("/")):
        return "주소 경로에 '.' 또는 '..' 부분이 있어 열 수 없습니다.", ""
    try:
        port = parts.port
    except ValueError:
        return "주소의 포트가 올바르지 않습니다.", ""
    host = (parts.hostname or "").rstrip(".").lower()
    if port not in (None, 443) or not host:
        return "기본 https 포트의 공개 주소만 열 수 있습니다.", host
    try:
        ipaddress.ip_address(host)
        return "IP 주소로는 열 수 없습니다. 사이트의 도메인 주소를 사용하세요.", host
    except ValueError:
        pass
    return None, host


def scholarly_site(host) -> bool:
    return any(host == site or host.endswith("." + site) for site in ALLOWED_SITES)


def unsafe_url(url) -> str | None:
    """Why a URL may not be opened in the user's browser, or None."""
    reason, host = url_problem(url)
    if reason:
        return reason
    if not scholarly_site(host):
        return ("ego lite에서는 학술 출판사·색인·저널 지표 사이트만 엽니다(" + host + "는 허용 목록 밖). "
                "출판사·DOI 주소로 다시 요청하세요.")
    return None


def url_key(url) -> str:
    """Comparison form of an https URL: lower-case scheme and host, no fragment, no trailing slash."""
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return ""
    if parts.scheme.lower() != "https" or not parts.netloc:
        return ""
    path = parts.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(("https", parts.netloc.lower(), path, parts.query, ""))


def _get_json(url, urlopen=None, timeout=60):
    if not url.startswith(CROSSREF_HOST):
        return _fetch_json(url, urlopen, timeout)
    global _crossref_last
    with _crossref_lock:  # one Crossref request at a time, at most one per second
        if urlopen is None:  # injected test openers are not the real service
            wait = _crossref_last + CROSSREF_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        try:
            return _fetch_json(url, urlopen, timeout)
        finally:
            _crossref_last = time.monotonic()


def _fetch_json(url, urlopen=None, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": papers.USER_AGENT, "Accept": "application/json"})
    opener = urlopen or urllib.request.urlopen
    for attempt in range(3):
        try:
            with opener(request, timeout=timeout) as response:
                data = response.read(8_000_001)
            if len(data) > 8_000_000:
                raise ValueError("response too large")
            return json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    return None


def _distinct_journals(groups):
    """One entry per journal: names that resolve to the same ISSNs (a journal's old and new names) count once."""
    distinct, taken = [], set()
    for name, issns in groups:
        issns = tuple(dict.fromkeys(issns))
        if not issns or taken & set(issns):
            continue
        taken.update(issns)
        distinct.append((name, issns))
    return distinct


def resolve_journals(names, urlopen=None):
    """({name: ISSNs}, unresolved names). Exact (normalized) title matches only."""
    resolved, unresolved = {}, []
    for name in names:
        key = norm_journal(name)
        if not key:
            continue
        if key in KNOWN_ISSNS:
            resolved[name] = KNOWN_ISSNS[key]
            continue
        if key not in _resolved_journals:
            data = _get_json(CROSSREF_JOURNALS + "?" + urllib.parse.urlencode({"query": name, "rows": "20"}), urlopen)
            found = ()
            for item in ((data or {}).get("message") or {}).get("items", []):
                if norm_journal(item.get("title")) == key and item.get("ISSN"):
                    found = tuple(dict.fromkeys(item["ISSN"]))
                    break
            _resolved_journals[key] = found
        if _resolved_journals[key]:
            resolved[name] = _resolved_journals[key]
        else:
            unresolved.append(name)
    return resolved, unresolved


def elsevier_meta(doi, key, urlopen=None) -> dict:
    """First online date and abstract from the Elsevier Article (META_ABS) API."""
    data, _ = papers._elsevier_get(papers.ELSEVIER_ARTICLE + urllib.parse.quote(doi, safe="/()") + "?view=META_ABS",
                                   key, "text/xml", 3_000_000, urlopen)
    root = papers._safe_xml(data)
    found = {}
    for node in root.iter():
        name = node.tag.rsplit("}", 1)[-1]
        if name in ("title", "publicationName", "coverDate", "available-online-date", "description", "doi") and name not in found:
            found[name] = re.sub(r"\s+", " ", "".join(node.itertext())).strip()
    online = page_date(found.get("available-online-date"))
    return {"title": found.get("title") or None, "journal": found.get("publicationName") or None,
            "online": online, "cover": page_date(found.get("coverDate")),
            "abstract": clean_text(found.get("description"), ABSTRACT_CHARS) or None}


class ToolHost:
    """Serves the editor's dynamic tool calls and keeps per-turn receipts (no secrets, no paper text)."""

    def __init__(self, *, work_dir, manager_root, known_dois=(), priority_journals=(), today=None, progress=None,
                 urlopen=None, candidate_seconds=CANDIDATE_SECONDS):
        self.work_dir = Path(work_dir) / "tool-pages"
        self.manager_root = manager_root
        self.known = {normalize_doi(doi) for doi in known_dois}
        self.today = today or dt.date.today().isoformat()
        self.progress = progress
        self.urlopen = urlopen
        self.candidate_seconds = candidate_seconds
        self.phase = "candidates"
        self.deadline = None
        self.calls = []
        self.details = {}
        self.opened = set()  # every URL this job really opened in ego lite (requested and final)
        self.pages = 0  # pages newly opened in ego lite; a redirect (requested + final address) counts once
        self._order = []
        self.stop = threading.Event()
        self._key = None
        self._key_loaded = False
        self.priority_names = list(priority_journals)
        resolved = {norm_journal(name): KNOWN_ISSNS[norm_journal(name)] for name in self.priority_names
                    if norm_journal(name) in KNOWN_ISSNS}
        self.priority_keys = {norm_journal(name) for name in self.priority_names}
        self.priority_issns = {issn for issns in resolved.values() for issn in issns}
        self._unresolved_priority = [name for name in self.priority_names if norm_journal(name) not in KNOWN_ISSNS]

    # ------------------------------------------------------------------ tool specifications
    @staticmethod
    def specs() -> list[dict]:
        def spec(name, description, properties, required):
            return {"type": "function", "name": name, "description": description,
                    "inputSchema": {"type": "object", "properties": properties, "required": required,
                                    "additionalProperties": False}}
        date = {"type": "string", "description": "YYYY-MM-DD"}
        return [
            spec("search_papers",
                 "Crossref 논문 색인에서 학술지 논문을 주제어로 찾습니다(Elsevier 포함 모든 출판사). "
                 "scope=priority는 이 보관함의 우선 저널만, any는 모든 저널, listed는 journal_names의 저널만 찾습니다. "
                 "registered_from은 DOI 등록일(신작 찾기에 적합), published_from/until은 발행일 범위입니다. "
                 "sort는 relevance(관련도), newest(최근 등록순), most_cited(피인용순). 결과에는 DOI·제목·저널·날짜와 "
                 "색인에 있으면 초록 일부가 있습니다. 여러 저널(scope=priority, 저널 2개 이상의 listed)을 찾으면 저널마다 "
                 "상위 논문을 차례로 섞어 한 저널에 치우치지 않게 보여 주고, by_journal에 저널별 편수가 있습니다. "
                 "일부 출판사는 화학식을 아래첨자 표기(CO<sub>2</sub>)로 등록해 "
                 "'CO2' 그대로는 잘 잡히지 않으므로 프로그램이 글자 부분(CO)도 함께 찾습니다. 'carbon dioxide'처럼 "
                 "낱말로도 검색하세요.",
                 {"query": {"type": "string", "description": "영문 주제어"},
                  "scope": {"type": "string", "enum": ["priority", "any", "listed"]},
                  "journal_names": {"type": "array", "items": {"type": "string"}, "maxItems": 15},
                  "registered_from": date, "published_from": date, "published_until": date,
                  "sort": {"type": "string", "enum": ["relevance", "newest", "most_cited"]},
                  "rows": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS},
                  "offset": {"type": "integer", "minimum": 0, "maximum": MAX_OFFSET}},
                 ["query"]),
            spec("paper_details",
                 "DOI 최대 8개의 확인된 서지와 초록을 돌려줍니다. 최초 온라인 공개일은 Elsevier 공식 API·Crossref·"
                 "출판사 페이지(ego lite) 순으로 확인한 값과 출처를 함께 줍니다. 초록은 Crossref·Elsevier API에 없으면 "
                 "논문 페이지를 ego lite로 열어 찾습니다. 출판사 페이지가 막혀도 다른 경로로 확인한 값을 돌려줍니다.",
                 {"dois": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": DETAIL_BATCH}},
                 ["dois"]),
            spec("open_page",
                 "학술 출판사·색인·저널 지표 사이트의 https 페이지를 사용자 PC의 ego lite 브라우저로 열어 제목·메타데이터·"
                 "본문 일부·링크를 돌려줍니다(출판사 검색 결과, 저널 JIF 공식 페이지 등). 사람 확인 화면은 누르지 않고 "
                 "blocked로 알립니다. ScienceDirect 논문 페이지는 사람 확인이 나오므로 Elsevier 논문은 paper_details를 쓰세요.",
                 {"url": {"type": "string"}}, ["url"]),
        ]

    # ------------------------------------------------------------------ dispatch
    def set_phase(self, phase):
        self.phase = phase
        if phase == "candidates":
            self.deadline = time.monotonic() + self.candidate_seconds

    def close(self):
        self.stop.set()

    async def handle(self, params) -> dict:
        name = params.get("tool") if isinstance(params, dict) else None
        arguments = params.get("arguments") if isinstance(params, dict) else None
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        record = {"turn_id": params.get("turnId") if isinstance(params, dict) else None, "tool": str(name)[:40],
                  "phase": self.phase, "ok": False}
        started = time.monotonic()
        try:
            text = await asyncio.to_thread(self._dispatch, name, arguments if isinstance(arguments, dict) else {}, record)
            record["ok"] = True
        except ToolError as error:
            text = json.dumps({"error": str(error)}, ensure_ascii=False)
            record["error"] = str(error)[:200]
        except Exception as error:  # the message may hold local details: report the type only
            text = json.dumps({"error": f"도구 실행 중 오류가 났습니다({type(error).__name__}). 다른 방법으로 계속하세요."},
                              ensure_ascii=False)
            record["error"] = type(error).__name__
        record["seconds"] = round(time.monotonic() - started, 1)
        self.calls.append(record)
        self._report()
        return {"contentItems": [{"type": "inputText", "text": text[:MAX_TOOL_TEXT]}], "success": record["ok"]}

    def _dispatch(self, name, arguments, record):
        if name not in ("search_papers", "paper_details", "open_page"):
            raise ToolError("알 수 없는 도구입니다.")
        if name not in PHASE_TOOLS.get(self.phase, set()):
            raise ToolError("이 단계에서는 사용할 수 없는 도구입니다.")
        used = sum(1 for call in self.calls if call["phase"] == self.phase)
        if used >= BUDGETS.get(self.phase, 0):
            raise ToolError("이 단계의 도구 사용 한도에 도달했습니다. 지금까지 확인한 내용으로 답을 마무리하세요.")
        if self.phase == "candidates" and self.deadline is not None and time.monotonic() > self.deadline:
            raise ToolError("후보 검색 시간 한도에 도달했습니다. 지금까지 확인한 후보로 답을 마무리하세요.")
        if self.stop.is_set():
            raise ToolError("작업이 중단되었습니다.")
        result = getattr(self, "_" + name)(arguments, record)
        return json.dumps(result, ensure_ascii=False)

    def _report(self):
        if not self.progress or self.phase != "candidates":
            return
        searches = sum(1 for call in self.calls if call["tool"] == "search_papers" and call["ok"])
        checked = len(self.details)
        pages = self.pages
        self.progress(f"후보 논문을 찾고 있습니다: 논문 색인 검색 {searches}회 · 서지·초록 확인 {checked}편 · "
                      f"ego lite 페이지 {pages}개")

    def take(self, turn_id) -> dict:
        """Receipts of one turn's tool calls for the runtime evidence."""
        calls = [call for call in self.calls if call.get("turn_id") == turn_id]
        return {"searches": [call["query"] for call in calls if call["tool"] == "search_papers" and call["ok"]],
                "opened_urls": [url for call in calls for url in call.get("opened", [])],
                "tool_calls": [{key: value for key, value in call.items() if key != "turn_id"} for call in calls]}

    # ------------------------------------------------------------------ search_papers
    def _search_papers(self, arguments, record):
        query = str(arguments.get("query", "")).strip()
        if not 2 <= len(query) <= 300:
            raise ToolError("query는 2~300자의 주제어여야 합니다.")
        scope = arguments.get("scope") or "priority"
        filters, unresolved = ["type:journal-article"], []
        if scope == "priority":
            groups = [(name, KNOWN_ISSNS[norm_journal(name)]) for name in self.priority_names
                      if norm_journal(name) in KNOWN_ISSNS]
            if self._unresolved_priority:
                more, unresolved = resolve_journals(self._unresolved_priority, self.urlopen)
                groups.extend(more.items())
        elif scope == "listed":
            names = [str(name)[:200] for name in arguments.get("journal_names") or [] if str(name).strip()][:15]
            if not names:
                raise ToolError("scope=listed에는 journal_names가 필요합니다.")
            found, unresolved = resolve_journals(names, self.urlopen)
            groups = list(found.items())
            if not groups:
                raise ToolError("journal_names의 저널을 Crossref 저널 목록에서 정확히 찾지 못했습니다: " + ", ".join(unresolved))
        elif scope == "any":
            groups = []
        else:
            raise ToolError("scope는 priority, any, listed 가운데 하나입니다.")
        groups = _distinct_journals(groups)
        for key, name in (("registered_from", "from-created-date"), ("published_from", "from-pub-date"),
                          ("published_until", "until-pub-date")):
            value = arguments.get(key)
            if value:
                if not isinstance(value, str) or not DATE_RE.fullmatch(value) or page_date(value) is None:
                    raise ToolError(f"{key}는 YYYY-MM-DD 날짜여야 합니다.")
                filters.append(f"{name}:{value}")
        rows = SEARCH_ROWS if arguments.get("rows") is None else arguments["rows"]
        offset = 0 if arguments.get("offset") is None else arguments["offset"]
        if type(rows) is not int or not 1 <= rows <= MAX_ROWS or type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
            raise ToolError(f"rows는 1~{MAX_ROWS}, offset은 0~{MAX_OFFSET}입니다.")
        searched = crossref_query(query)
        params = {"query": searched, "select": SELECT}
        sort = arguments.get("sort") or "relevance"
        if sort == "newest":
            params.update(sort="created", order="desc")
        elif sort == "most_cited":
            params.update(sort="is-referenced-by-count", order="desc")
        elif sort != "relevance":
            raise ToolError("sort는 relevance, newest, most_cited 가운데 하나입니다.")
        record.update(query=query, scope=scope, sort=sort)
        if searched != query:
            record["searched_as"] = searched
        balanced = {}
        if len(groups) > 1:
            found, total, balanced = self._balanced_search(groups, filters, params, offset, rows, record)
        else:
            issns = groups[0][1] if groups else ()
            data = _get_json(CROSSREF_WORKS + "?" + urllib.parse.urlencode(dict(
                params, filter=",".join(filters + ["issn:" + issn for issn in sorted(issns)]),
                rows=str(rows), offset=str(offset))), self.urlopen)
            message = (data or {}).get("message") or {}
            found = [item for item in message.get("items", []) if isinstance(item, dict)]
            total = message.get("total-results", 0)
        items = [self._summary(item) for item in found]
        record["results"] = len(items)
        return {"source": "Crossref 논문 색인", "query": query, **({"searched_as": searched} if searched != query else {}),
                "scope": scope, "total_results": total, "offset": offset, "items": items, **balanced,
                "unresolved_journals": unresolved,
                "note": SEARCH_NOTE + (" " + BALANCE_NOTE if balanced else "")}

    def _balanced_search(self, groups, filters, params, offset, rows, record):
        """(items, total, extra): each journal's own top results interleaved, 1st of every journal, then 2nd, ...

        Crossref ranks a work the same whatever the journal filter, so one query over several journals lists each
        journal's results in that journal's own order. The first request covers every journal; the next ones only
        the journals that still have fewer results than the page needs, so the big journals drop out and the small
        ones surface. Pages stay consistent: the merged order is fixed by the ranking, not by the request split."""
        need = offset + rows
        owner = {}
        for name, issns in groups:
            for issn in issns:
                owner.setdefault(issn, name)
        issns_of = dict(groups)
        lists = {name: [] for name, _ in groups}  # per journal: (fetch order, Crossref item) in its own rank order
        seen, exhausted = set(), set()
        depth = -(-need // len(groups))
        total, requests, fetched, cut = None, 0, 0, False
        while True:
            pending = [name for name, _ in groups if name not in exhausted and len(lists[name]) < depth]
            if not pending:
                filled = sum(min(len(lists[name]), depth) for name, _ in groups)
                open_journals = [name for name, _ in groups if name not in exhausted]
                if filled >= need or not open_journals:
                    break
                depth += -(-(need - filled) // len(open_journals))  # exhausted journals leave room for the rest
                continue
            if self.stop.is_set():
                raise ToolError("작업이 중단되었습니다.")
            if requests >= BALANCE_REQUESTS:
                cut = True
                break
            size = min(BALANCE_MAX_ROWS, max(BALANCE_ROWS, depth * len(pending)))
            issn_filter = ["issn:" + issn for issn in sorted({issn for name in pending for issn in issns_of[name]})]
            url = CROSSREF_WORKS + "?" + urllib.parse.urlencode(dict(
                params, filter=",".join(filters + issn_filter), rows=str(size), offset="0"))
            try:
                data = _get_json(url, self.urlopen)
            except Exception:
                if requests == 0:
                    raise
                cut = True  # keep what the earlier requests found
                break
            requests += 1
            message = (data or {}).get("message") or {}
            if total is None:
                total = message.get("total-results", 0)
            items = [item for item in message.get("items", []) if isinstance(item, dict)]
            for item in items:
                name = next((owner[issn] for issn in item.get("ISSN") or [] if issn in owner), None)
                doi = normalize_doi(item.get("DOI"))
                if name is None or not doi or doi in seen:
                    continue
                seen.add(doi)
                lists[name].append((fetched, item))
                fetched += 1
            if len(items) < size:
                exhausted.update(pending)  # every result of these journals has been seen
        merged = sorted(((level, order, name, item) for name, entries in lists.items()
                         for level, (order, item) in enumerate(entries)), key=lambda entry: entry[:2])
        page = merged[offset:offset + rows]
        shown = {}
        for _, _, name, _ in page:
            shown[name] = shown.get(name, 0) + 1
        later = {name for _, _, name, _ in merged[offset + rows:]}
        by_journal = [{"journal": name, "shown": shown.get(name, 0),
                       "more": name not in exhausted or name in later} for name, _ in groups]
        record.update(journals=len(groups), requests=requests)
        extra = {"by_journal": by_journal}
        if cut:
            record["balance_cut"] = True
            extra["balance_note"] = "요청 한도 또는 오류로 일부 저널의 결과를 끝까지 고르게 채우지 못했습니다."
        return [item for _, _, _, item in page], total or 0, extra

    def _summary(self, item):
        doi = normalize_doi(item.get("DOI"))
        value = {"doi": doi, "title": clean_text((item.get("title") or [""])[0], 400),
                 "journal": clean_text((item.get("container-title") or [""])[0], 200),
                 "publisher": str(item.get("publisher") or "")[:120], "online": _date_parts(item, "published-online"),
                 "print": _date_parts(item, "published-print"), "registered": _registered(item),
                 "cited_by": item.get("is-referenced-by-count"),
                 "priority_journal": self._is_priority(item.get("ISSN") or [], (item.get("container-title") or [""])[0])}
        abstract = clean_text(item.get("abstract"), SEARCH_ABSTRACT_CHARS)
        value["abstract"] = abstract or None
        if doi in self.known:
            value["already_published"] = True
        if item.get("update-to"):
            value["update_notice"] = [str(update.get("type"))[:40] for update in item["update-to"][:3]]
        return value

    def _is_priority(self, issns, journal):
        return bool(set(issns) & self.priority_issns) or norm_journal(journal) in self.priority_keys

    # ------------------------------------------------------------------ paper_details
    def _elsevier_key(self):
        if not self._key_loaded:
            self._key = papers.elsevier_key(self.manager_root) if self.manager_root else None
            self._key_loaded = True
        return self._key

    def _paper_details(self, arguments, record):
        dois = arguments.get("dois")
        if not isinstance(dois, list) or not 1 <= len(dois) <= DETAIL_BATCH:
            raise ToolError(f"dois에는 DOI 1~{DETAIL_BATCH}개를 넣으세요.")
        wanted = []
        for value in dois:
            doi = normalize_doi(value)
            if not papers.DOI_RE.fullmatch(doi):
                raise ToolError(f"DOI 형식이 올바르지 않습니다: {str(value)[:80]}")
            if doi not in wanted:
                wanted.append(doi)
        before = len(self._order)
        records = self.details_for(wanted, pages=True)
        record.update(dois=wanted, opened=self._order[before:],
                      sources=sorted({item.get("abstract_source") or "초록 없음" for item in records}))
        return {"papers": [self.public(item) for item in records]}

    def _mark_opened(self, url):
        if url and url not in self.opened:
            self.opened.add(url)
            self._order.append(url)

    def details_for(self, dois, pages=True) -> list[dict]:
        """Verified records for DOIs (cached); pages=True opens article pages in ego lite for a missing abstract
        or first online date (ScienceDirect pages ask automated browsers for a check, so not for an Elsevier date)."""
        need_page = []
        for doi in dois:
            if doi not in self.details:
                self.details[doi] = self._metadata(doi)
            item = self.details[doi]
            missing = not item.get("abstract") or (not item.get("first_online_date") and not doi.startswith("10.1016/"))
            if pages and missing and not item.get("page_checked"):
                need_page.append(doi)
        if need_page and ego_tasks.available():
            try:
                results = ego_tasks.run_job("open", [{"url": "https://doi.org/" + doi} for doi in need_page],
                                            self.work_dir, timeout=60 + DETAIL_PAGE_SECONDS * len(need_page),
                                            stop_event=self.stop)
            except ego_tasks.Unavailable as error:
                results = [{"ok": False, "status": "unavailable", "error": str(error)} for _ in need_page]
            for doi, page in zip(need_page, results):
                self._merge_page(self.details[doi], page)
        elif need_page:
            for doi in need_page:
                self.details[doi]["notes"].append("ego lite가 없어 출판사 페이지에서 초록을 찾지 못함")
                self.details[doi]["page_checked"] = True
        return [self.details[doi] for doi in dois]

    def _metadata(self, doi):
        item = {"doi": doi, "found": False, "title": None, "journal": None, "publisher": None, "type": None,
                "issns": [], "first_online_date": None, "first_online_source": None, "print_date": None,
                "registered": None, "abstract": None, "abstract_source": None, "notes": [],
                "already_published": doi in self.known, "priority_journal": False}
        try:
            data = _get_json(CROSSREF_WORKS + "/" + urllib.parse.quote(doi, safe="/()"), self.urlopen)
        except (urllib.error.URLError, OSError, ValueError) as error:
            data = None
            item["notes"].append(f"Crossref 조회 실패({type(error).__name__})")
        work = (data or {}).get("message") if isinstance(data, dict) else None
        if isinstance(work, dict):
            item.update(found=True, title=clean_text((work.get("title") or [""])[0], 400) or None,
                        journal=clean_text((work.get("container-title") or [""])[0], 200) or None,
                        publisher=str(work.get("publisher") or "")[:120] or None, type=work.get("type"),
                        issns=list(work.get("ISSN") or [])[:4], print_date=_date_parts(work, "published-print"),
                        registered=_registered(work))
            online = _date_parts(work, "published-online")
            if online and len(online) == 10:
                item.update(first_online_date=online, first_online_source="Crossref published-online(출판사 등록)")
            abstract = clean_text(work.get("abstract"), ABSTRACT_CHARS)
            if len(abstract) >= 150:
                item.update(abstract=abstract, abstract_source="Crossref(출판사 등록 초록)")
            if work.get("update-to"):
                item["update_notice"] = [str(update.get("type"))[:40] for update in work["update-to"][:3]]
        if doi.startswith("10.1016/") and self._elsevier_key():
            try:
                meta = elsevier_meta(doi, self._elsevier_key(), self.urlopen)
            except papers.ElsevierError as error:
                item["notes"].append(f"Elsevier API HTTP {error.status}")
            except (urllib.error.URLError, OSError, ValueError, ElementTree.ParseError) as error:
                item["notes"].append(f"Elsevier API 오류({type(error).__name__})")
            else:
                item["found"] = True
                item["title"] = item["title"] or (clean_text(meta["title"], 400) if meta["title"] else None)
                item["journal"] = item["journal"] or meta["journal"]
                if meta["online"]:
                    item.update(first_online_date=meta["online"], first_online_source="Elsevier 공식 API(Available online)")
                if meta["abstract"] and len(meta["abstract"]) >= 150:
                    item.update(abstract=meta["abstract"], abstract_source="Elsevier 공식 API")
        item["priority_journal"] = self._is_priority(item["issns"], item["journal"])
        return item

    def _merge_page(self, item, page):
        item["page_checked"] = True
        if page.get("status") == "blocked":
            item["notes"].append("출판사 페이지가 사람 확인을 요구해 열지 않음(아무것도 누르지 않음)")
            return
        if not page.get("ok"):
            item["notes"].append("출판사 페이지 확인 실패: " + str(page.get("error") or page.get("status"))[:120])
            return
        before = len(self._order)
        self._mark_opened(page.get("final_url") or page.get("url"))
        self.pages += len(self._order) > before
        meta = page.get("meta") or {}
        texts = [page.get("abstract")] + [value for key in ("citation_abstract", "dc.description", "og:description",
                                                           "description") for value in meta.get(key, [])]
        abstracts = sorted((clean_text(text, ABSTRACT_CHARS) for text in texts if text), key=len, reverse=True)
        if not item["abstract"] and abstracts and len(abstracts[0]) >= 200:
            item.update(abstract=abstracts[0], abstract_source="출판사 논문 페이지(ego lite)")
        if not item["first_online_date"]:
            for key in ("citation_online_date", "article:published_time", "dc.date", "citation_publication_date"):
                value = page_date((meta.get(key) or [None])[0])
                if value:
                    item.update(first_online_date=value, first_online_source=f"출판사 페이지 {key}(ego lite)")
                    break
        if not item["found"]:
            cited = normalize_doi((meta.get("citation_doi") or [""])[0])
            if cited == item["doi"]:
                item.update(found=True, title=clean_text((meta.get("citation_title") or [""])[0], 400) or None,
                            journal=clean_text((meta.get("citation_journal_title") or [""])[0], 200) or None)
                item["priority_journal"] = self._is_priority([], item["journal"])

    @staticmethod
    def public(item) -> dict:
        value = {key: item.get(key) for key in ("doi", "found", "title", "journal", "publisher", "type", "priority_journal",
                                                "already_published", "first_online_date", "first_online_source",
                                                "registered", "print_date", "abstract", "abstract_source")}
        if not item.get("first_online_date"):
            value["date_note"] = ("최초 온라인 공개일을 공식 출처에서 확인하지 못함"
                                  + (f"(DOI 등록일 {item['registered']})" if item.get("registered") else ""))
        if item.get("update_notice"):
            value["update_notice"] = item["update_notice"]
        if item.get("notes"):
            value["notes"] = item["notes"][:4]
        return value

    # ------------------------------------------------------------------ open_page
    def _open_page(self, arguments, record):
        url = arguments.get("url")
        reason = unsafe_url(url)
        if reason:
            raise ToolError(reason)
        record["url"] = url
        try:
            page = ego_tasks.run_job("open", [{"url": url}], self.work_dir, timeout=PAGE_TIMEOUT, stop_event=self.stop)[0]
        except ego_tasks.Unavailable as error:
            raise ToolError(str(error)) from None
        record["status"] = page.get("status")
        final = page.get("final_url") if isinstance(page.get("final_url"), str) and page.get("final_url") else url
        if page.get("ok") and unsafe_url(final):
            # Redirected off the allowed sites: nothing of that page is passed on or counted as read.
            record["status"] = "redirected_outside"
            return {"url": url, "final_url": final[:500], "status": "redirected_outside",
                    "note": "허용 목록 밖의 사이트로 이동해 내용을 읽지 않았습니다. 출판사·DOI 주소나 paper_details를 쓰세요."}
        if page.get("ok"):  # only pages that really loaded count as read
            before = len(self._order)
            self._mark_opened(url)
            self._mark_opened(page.get("final_url"))
            record["opened"] = self._order[before:]
            self.pages += bool(record["opened"])
        if page.get("status") == "blocked":
            return {"url": url, "final_url": page.get("final_url"), "status": "blocked",
                    "note": "사이트가 사람 확인을 요구해 열지 않았습니다(아무것도 누르지 않음). Elsevier 논문은 paper_details를 쓰세요."}
        if not page.get("ok"):
            return {"url": url, "status": page.get("status") or "failed", "error": str(page.get("error") or "")[:200]}
        meta = {key: [value[:600] for value in values[:2]] for key, values in (page.get("meta") or {}).items()
                if key.startswith(("citation_", "dc.", "prism.", "og:", "description", "article:"))}
        return {"url": url, "final_url": page.get("final_url"), "status": "ok", "title": str(page.get("title") or "")[:300],
                "meta": dict(list(meta.items())[:30]), "abstract": clean_text(page.get("abstract"), ABSTRACT_CHARS) or None,
                "text": str(page.get("text") or "")[:PAGE_TEXT_CHARS],
                "links": [{"text": str(link.get("text"))[:200], "href": str(link.get("href"))[:500]}
                          for link in (page.get("links") or [])[:PAGE_LINKS] if isinstance(link, dict)]}

    # ------------------------------------------------------------------ host checks after the candidate turn
    def opened_page(self, url) -> bool:
        """True when this job really opened the page (scheme/host case, fragment and a trailing slash ignored)."""
        key = url_key(url)
        return bool(key) and any(url_key(opened) == key for opened in self.opened)
