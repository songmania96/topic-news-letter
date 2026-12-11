"""Host tools for general news: the AI finds and reads its sources only through the user's ego lite browser.

2026-12-04 user decision: general news libraries also stop using the AI's own hosted web search. The writer
(a Claude session, claude_engine) gets two host-run tools over the local MCP bridge (mcp_bridge):
- search_web: a DuckDuckGo results page opened in ego lite, limited with site: to the hosts of the library's
  allowed sources (profile.allowed_sources); only result links inside those sources come back.
- open_page: an https page inside the allowed sources, or a scholarly page (paper_search.ALLOWED_SITES) that a
  source cites, opened in ego lite. Check pages and CAPTCHAs are never clicked; they are reported as blocked.
An article may be published only when this job really opened its source_url (runner checks opened_page).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import threading
import time
import urllib.parse

from . import ego_tasks
from .paper_search import ToolError, scholarly_site, url_problem

SEARCH_URL = "https://html.duckduckgo.com/html/"
RECENCY = {"day": "d", "week": "w", "month": "m", "year": "y"}
BUDGETS = {"research": 90, "recheck": 20, "review": 0}
PHASE_TOOLS = {"research": {"search_web", "open_page"}, "recheck": {"open_page"}, "review": set()}
RESEARCH_SECONDS = 40 * 60
PAGE_TIMEOUT = 150
SEARCH_SITES = 4  # one results page per allowed site in a single search
SITE_RESULTS = 15
PAGE_TEXT_CHARS = 12000
PAGE_LINKS = 80
SNIPPET_CHARS = 320
MAX_TOOL_TEXT = 60_000


def _site(url) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def page_key(url) -> str:
    """Comparison form of a page address: https, host without www, no fragment, no advertising parameters,
    no trailing slash. Two addresses with the same key are the same page for the opened-source check."""
    import app
    if not isinstance(url, str) or not app.https_source(url):
        return ""
    try:
        canonical = app.canonical_source_url(url)
    except (ValueError, UnicodeError):
        return ""
    parts = urllib.parse.urlsplit(canonical)
    path = parts.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(("https", _site(canonical) + (f":{parts.port}" if parts.port else ""),
                                    path, parts.query, ""))


def result_target(href) -> str | None:
    """The real address of a DuckDuckGo result link (/l/?uddg=...); ads and DuckDuckGo's own pages give None."""
    try:
        parts = urllib.parse.urlsplit(str(href or ""))
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host == "duckduckgo.com" or host.endswith(".duckduckgo.com"):
        if parts.path.rstrip("/") == "/l":
            values = urllib.parse.parse_qs(parts.query).get("uddg")
            return values[0] if values else None
        return None
    return str(href) if parts.scheme in ("http", "https") else None


def _snippet(text, title):
    if not title:
        return ""
    index = text.find(title[:80])
    if index < 0:
        return ""
    return re.sub(r"\s+", " ", text[index + len(title):index + len(title) + SNIPPET_CHARS]).strip()


class WebToolHost:
    """search_web and open_page for one general-news job; the same interface as paper_search.ToolHost."""

    def __init__(self, *, work_dir, allowed_sources, today=None, progress=None, research_seconds=RESEARCH_SECONDS):
        import app
        self.work_dir = Path(work_dir) / "tool-pages"
        self.allowed = [source for source in (allowed_sources or []) if app.https_source(source)]
        self.today = today
        self.progress = progress
        self.research_seconds = research_seconds
        self.phase = "research"
        self.deadline = None
        self.calls = []
        self.details = {}  # research-news interface; general news has no paper details
        self.opened = set()  # every address this job really opened in ego lite (requested and final)
        self.pages = 0  # pages newly opened in ego lite; a redirect (requested + final address) counts once
        self._order = []
        self.stop = threading.Event()

    # ------------------------------------------------------------------ scope
    def in_sources(self, url) -> bool:
        import app
        return any(app.source_matches(url, source) for source in self.allowed)

    def page_reason(self, url) -> str | None:
        reason, host = url_problem(url)
        if reason:
            return reason
        if self.in_sources(url) or scholarly_site(host):
            return None
        return (f"이 보관함의 허용 출처 범위 밖 주소입니다({host}). 허용 출처: " + ", ".join(self.allowed)
                + " 안의 페이지(또는 그 페이지가 인용한 학술 논문 페이지)만 엽니다.")

    # ------------------------------------------------------------------ tool specifications
    def specs(self) -> list[dict]:
        def spec(name, description, properties, required):
            return {"type": "function", "name": name, "description": description,
                    "inputSchema": {"type": "object", "properties": properties, "required": required,
                                    "additionalProperties": False}}
        sources = ", ".join(self.allowed) or "(없음)"
        return [
            spec("search_web",
                 "사용자 PC의 ego lite 브라우저로 DuckDuckGo 검색을 열어 이 보관함의 허용 출처(" + sources + ") 안의 결과만 "
                 "돌려줍니다(제목·주소·검색 요약). source를 주면 그 출처만, 없으면 모든 허용 출처 사이트를 찾습니다. "
                 "recency로 최근 하루·주·달·해 안의 결과로 좁힐 수 있습니다. 검색 요약은 열람이 아니므로 기사로 쓸 자료는 "
                 "open_page로 직접 여세요. 검색이 막히거나 결과가 없으면 허용 출처의 소식 목록 페이지를 open_page로 여세요.",
                 {"query": {"type": "string", "description": "검색어(출처의 언어에 맞춰 영어 또는 한국어)"},
                  "source": {"type": "string", "enum": list(self.allowed)} if self.allowed else {"type": "string"},
                  "recency": {"type": "string", "enum": ["any", *RECENCY]}},
                 ["query"]),
            spec("open_page",
                 "허용 출처(" + sources + ") 안의 https 페이지, 또는 그 자료가 인용한 학술 논문 페이지를 사용자 PC의 ego lite "
                 "브라우저로 열어 제목·메타데이터(발표일 포함)·본문 글자·링크를 돌려줍니다. 기사로 쓸 원 자료(source_url)는 "
                 "반드시 이 도구로 직접 열어 읽어야 합니다. 사람 확인 화면은 누르지 않고 blocked로 알립니다.",
                 {"url": {"type": "string"}}, ["url"]),
        ]

    # ------------------------------------------------------------------ dispatch
    def set_phase(self, phase):
        self.phase = phase
        if phase == "research":
            self.deadline = time.monotonic() + self.research_seconds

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
        if name not in ("search_web", "open_page"):
            raise ToolError("알 수 없는 도구입니다.")
        if name not in PHASE_TOOLS.get(self.phase, set()):
            raise ToolError("이 단계에서는 사용할 수 없는 도구입니다.")
        used = sum(1 for call in self.calls if call["phase"] == self.phase)
        if used >= BUDGETS.get(self.phase, 0):
            raise ToolError("이 단계의 도구 사용 한도에 도달했습니다. 지금까지 확인한 내용으로 답을 마무리하세요.")
        if self.phase == "research" and self.deadline is not None and time.monotonic() > self.deadline:
            raise ToolError("자료 조사 시간 한도에 도달했습니다. 지금까지 직접 연 자료로 답을 마무리하세요.")
        if self.stop.is_set():
            raise ToolError("작업이 중단되었습니다.")
        result = getattr(self, "_" + name)(arguments, record)
        return json.dumps(result, ensure_ascii=False)

    def _report(self):
        if not self.progress or self.phase != "research":
            return
        searches = sum(1 for call in self.calls if call["tool"] == "search_web" and call["ok"])
        self.progress(f"ego lite로 자료를 찾고 있습니다: 검색 {searches}회 · 직접 연 페이지 {self.pages}개")

    def take(self, turn_id) -> dict:
        """Receipts of one turn's tool calls for the runtime evidence."""
        calls = [call for call in self.calls if call.get("turn_id") == turn_id]
        return {"searches": [call["query"] for call in calls if call["tool"] == "search_web" and call["ok"]],
                "opened_urls": [url for call in calls for url in call.get("opened", [])],
                "tool_calls": [{key: value for key, value in call.items() if key != "turn_id"} for call in calls]}

    def _mark_opened(self, url):
        if isinstance(url, str) and url and url not in self.opened:
            self.opened.add(url)
            self._order.append(url)

    def opened_page(self, url) -> bool:
        """True when this job really opened the page (www, fragment, advertising parameters and a trailing slash ignored)."""
        key = page_key(url)
        return bool(key) and any(page_key(opened) == key for opened in self.opened)

    # ------------------------------------------------------------------ search_web
    def _search_web(self, arguments, record):
        query = re.sub(r"\s+", " ", str(arguments.get("query", ""))).strip()
        if not 2 <= len(query) <= 200:
            raise ToolError("query는 2~200자의 검색어여야 합니다.")
        if re.search(r"\bsite:", query, re.I):
            raise ToolError("query에 site:를 넣지 마세요. 사이트는 source로 고르며 프로그램이 허용 출처로 제한합니다.")
        recency = arguments.get("recency") or "any"
        if recency not in ("any", *RECENCY):
            raise ToolError("recency는 any, day, week, month, year 가운데 하나입니다.")
        source = arguments.get("source")
        if source:
            sources = [item for item in self.allowed if item == source or page_key(item) == page_key(source)]
            if not sources:
                raise ToolError("source는 허용 출처 목록의 주소 가운데 하나여야 합니다: " + ", ".join(self.allowed))
        else:
            sources = list(self.allowed)
        if not sources:
            raise ToolError("이 보관함에 허용 출처가 없습니다. 보관함 설정에서 출처를 지정해야 합니다.")
        sites = []
        for item in sources:
            if _site(item) not in sites:
                sites.append(_site(item))
        if len(sites) > SEARCH_SITES:
            raise ToolError(f"허용 출처 사이트가 많아 한 번에 {SEARCH_SITES}곳까지만 찾습니다. source로 출처를 고르세요.")
        record["query"] = query
        urls = []
        for site in sites:
            params = {"q": f"{query} site:{site}"}
            if recency != "any":
                params["df"] = RECENCY[recency]
            urls.append(SEARCH_URL + "?" + urllib.parse.urlencode(params))
        try:
            pages = ego_tasks.run_job("open", [{"url": url} for url in urls], self.work_dir,
                                      timeout=PAGE_TIMEOUT * len(urls), stop_event=self.stop)
        except ego_tasks.Unavailable as error:
            raise ToolError(str(error)) from None
        results, seen, blocked, failed = [], set(), 0, 0
        for site, page in zip(sites, pages):
            if page.get("status") == "blocked":
                blocked += 1
                continue
            if not page.get("ok"):
                failed += 1
                continue
            text, count = str(page.get("text") or ""), 0
            for link in page.get("links") or []:
                if not isinstance(link, dict):
                    continue
                target = result_target(link.get("href"))
                if not target or url_problem(target)[0] or not self.in_sources(target):
                    continue
                key = page_key(target)
                if not key or key in seen:
                    continue
                seen.add(key)
                title = str(link.get("text") or "")[:220]
                results.append({"title": title, "url": target, "snippet": _snippet(text, title)})
                count += 1
                if count >= SITE_RESULTS:
                    break
        record["results"] = len(results)
        value = {"query": query, "recency": recency, "sites": sites, "results": results}
        notes = []
        if blocked:
            notes.append("검색 사이트가 사람 확인을 요구해 일부 검색을 하지 못했습니다(아무것도 누르지 않음).")
        if failed:
            notes.append("검색 페이지 일부를 열지 못했습니다.")
        if not results:
            notes.append("허용 출처 안의 결과가 없습니다. 다른 검색어로 찾거나 허용 출처의 소식 목록 페이지를 open_page로 여세요.")
        if notes:
            value["note"] = " ".join(notes)
        return value

    # ------------------------------------------------------------------ open_page
    def _open_page(self, arguments, record):
        url = arguments.get("url")
        reason = self.page_reason(url)
        if reason:
            raise ToolError(reason)
        record["url"] = url
        try:
            page = ego_tasks.run_job("open", [{"url": url}], self.work_dir, timeout=PAGE_TIMEOUT, stop_event=self.stop)[0]
        except ego_tasks.Unavailable as error:
            raise ToolError(str(error)) from None
        record["status"] = page.get("status")
        final = page.get("final_url") if isinstance(page.get("final_url"), str) else url
        if page.get("ok") and self.page_reason(final) is None:  # only pages that really loaded count as read
            before = len(self._order)
            self._mark_opened(url)
            self._mark_opened(final)
            record["opened"] = self._order[before:]
            self.pages += bool(record["opened"])
        if page.get("status") == "blocked":
            return {"url": url, "final_url": final, "status": "blocked",
                    "note": "사이트가 사람 확인을 요구해 열지 않았습니다(아무것도 누르지 않음). 이 자료는 기사로 쓰지 마세요."}
        if not page.get("ok"):
            return {"url": url, "status": page.get("status") or "failed", "error": str(page.get("error") or "")[:200]}
        if self.page_reason(final):
            return {"url": url, "final_url": final, "status": "redirected_outside",
                    "note": "허용 범위 밖 주소로 이동해 내용을 돌려주지 않습니다. 이 자료는 기사로 쓰지 마세요."}
        meta = {key: [value[:600] for value in values[:2]] for key, values in (page.get("meta") or {}).items()
                if key.startswith(("og:", "article:", "description", "dc.", "citation_", "prism."))}
        links = []
        for link in page.get("links") or []:
            href = link.get("href") if isinstance(link, dict) else None
            if isinstance(href, str) and self.page_reason(href) is None:
                links.append({"text": str(link.get("text"))[:200], "href": href[:500]})
            if len(links) >= PAGE_LINKS:
                break
        return {"url": url, "final_url": final, "status": "ok", "usable_as_source_url": self.in_sources(final),
                "title": str(page.get("title") or "")[:300], "meta": dict(list(meta.items())[:30]),
                "text": str(page.get("text") or "")[:PAGE_TEXT_CHARS], "links": links}
