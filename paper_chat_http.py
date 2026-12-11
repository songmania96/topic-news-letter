"""Optional personal-reader endpoints. Conversations live in the browser only."""
from __future__ import annotations

from collections import deque
import ipaddress
import json
import re
import secrets
import threading
import time
from urllib.parse import parse_qsl, quote, urlsplit

import app
import paper_chat_documents as documents
import paper_chat_provider as provider
import paper_chat_sources


MAX_BODY = 320 * 1024
MAX_PER_HOUR = 20
MAX_CONCURRENT = 2
FORBIDDEN = "이 연결에서는 논문에 질문할 수 없습니다. 개인 열람 주소에서 새로고침하세요."
DATE_MENTION = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?:-\d{2}(?:-\d{2})?|년(?:\s*\d{1,2}월(?:\s*\d{1,2}일)?)?)?(?!\d)"
)


def valid_text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())


class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def read_body(request, media_type, limit, timeout=10):
    types = request.headers.get_all("Content-Type", [])
    sizes = request.headers.get_all("Content-Length", [])
    if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != media_type:
        raise RequestError(415, "전송 형식을 확인해 주세요.")
    if (request.headers.get_all("Transfer-Encoding") or len(sizes) != 1
            or not re.fullmatch(r"[0-9]{1,8}", sizes[0]) or not 0 < int(sizes[0]) <= limit):
        raise RequestError(413, documents.FILE_SIZE_ERROR if media_type != "application/json"
                           else "전송할 자료의 크기를 줄여 주세요.")
    request.connection.settimeout(timeout)
    content = request.rfile.read(int(sizes[0]))
    if len(content) != int(sizes[0]):
        raise RequestError(400, "전송이 끝나지 않았습니다. 다시 시도해 주세요.")
    return content


def public_source(url):
    if not app.https_source(url) or len(url) > 2048:
        return False
    host = urlsplit(url).hostname.rstrip(".").lower()
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".local", ".localhost", ".internal", ".ts.net"))


def evidence_summary(doi, records):
    # Only describe text actually sent with this answer. Archive source links and
    # coverage notes may describe a different reader's access on an earlier date.
    priority = {"metadata": 0, "abstract": 1, "partial": 2, "excerpt": 3, "full": 4,
                "attached_partial": 5, "attached_excerpt": 6, "attached_full": 7}
    primary = {"scope": "metadata", "scope_label": "서지정보만 확인",
               "url": "https://doi.org/" + quote(doi, safe="/")}
    supplements = {}
    for record in records:
        if not valid_text(record.get("scope_label"), 1500) or not record.get("text"):
            continue
        if record.get("origin") == "local" and valid_text(record.get("filename"), 250):
            source = {key: record[key] for key in ("origin", "scope", "scope_label", "filename")}
            source_key = record.get("document_id") or source["filename"]
        elif public_source(record.get("url")):
            source = {key: record[key] for key in ("scope", "scope_label", "url")}
            source_key = source["url"]
        else:
            continue
        if source["scope"] in ("supplement", "attached_supplement"):
            supplements.setdefault(source_key, source)
        elif priority.get(source["scope"], 0) > priority[primary["scope"]]:
            primary = source
    if supplements:
        primary["supplements"] = list(supplements.values())
    return primary


def valid_request(data, model_efforts):
    keys = {"date", "article_id", "model", "include_research", "question", "history"}
    if not isinstance(data, dict) or data.keys() != keys | {"effort"}:
        return False
    history = data["history"]
    return (app.is_date(data["date"]) and valid_text(data["article_id"], 40)
            and re.fullmatch(r"[A-Za-z0-9_-]+", data["article_id"])
            and isinstance(data["model"], str) and data["model"] in model_efforts
            and isinstance(data["effort"], str) and data["effort"] in model_efforts[data["model"]]
            and type(data["include_research"]) is bool and valid_text(data["question"], 2000)
            and isinstance(history, list) and len(history) <= 8
            and all(isinstance(turn, dict) and turn.keys() == {"role", "content"}
                    and turn["role"] in ("user", "assistant") and valid_text(turn["content"], 8000)
                    for turn in history))


class PaperChat:
    def __init__(self, root, data_dir, read_only, allowed_host, mobile_login, *, settings=None, https_port=443,
                 manager_root=None):
        self.root = root
        # Elsevier DOIs can use the user's own API key kept in the engine folder.
        paper_chat_sources.configure(manager_root)
        self.data_dir = data_dir
        self.read_only = read_only
        self.allowed_host = allowed_host
        self.https_port = app.validate_https_port(https_port)
        self.mobile_authority = app.mobile_authority(allowed_host, self.https_port) if allowed_host else None
        self.mobile_hosts = {self.mobile_authority} if self.mobile_authority else set()
        if allowed_host and self.https_port == 443:
            self.mobile_hosts.add(allowed_host + ":443")
        self.mobile_login = mobile_login
        # Existing readers predate the two keys. New setups store explicit
        # preferences (including null to ask the user in the browser).
        settings = settings or {}
        keys = ("default_model", "default_effort")
        self.preferences = {k: settings.get(k) for k in keys} if any(k in settings for k in keys) else {}
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.in_flight = 0
        self.recent = deque()
        self.upload_slots = threading.BoundedSemaphore(2)

    def authorized(self, request, *, sending=False):
        # The desktop and Serve listeners both bind to loopback. Only the latter
        # trusts Serve's identity header, which Serve strips and sets itself.
        if request.client_address[0] != "127.0.0.1" or not request.host_ok():
            return False
        host = request.headers["Host"].lower()
        if self.read_only:
            if (host not in self.mobile_hosts
                    or not isinstance(self.mobile_login, str) or not self.mobile_login.strip()
                    or request.headers.get_all("Tailscale-User-Login", []) != [self.mobile_login]):
                return False
            if request.headers.get_all("X-Forwarded-Proto", ["https"]) != ["https"]:
                return False
            origin = "https://" + self.mobile_authority
        else:
            origin = "http://" + host
        origins = request.headers.get_all("Origin", [])
        if not origins and not sending:
            return True  # Browsers normally omit Origin on same-origin GET.
        return origins == [origin]

    def options(self, request):
        if not self.authorized(request):
            return request.json_response(403, {"error": FORBIDDEN})
        return request.json_response(200, {**provider.model_options(**self.model_preferences()), "chat_token": self.token})

    def model_preferences(self):
        """Setup can change model defaults without replacing the active listener."""
        path = self.root / "config.json"
        if not path.is_file():
            return self.preferences
        settings = app.read_json(path).get("paper_chat", {})
        if not isinstance(settings, dict):
            raise ValueError("논문 질문의 모델 설정을 읽지 못했습니다.")
        keys = ("default_model", "default_effort")
        return {key: settings.get(key) for key in keys} if any(key in settings for key in keys) else {}

    def has_token(self, request):
        tokens = request.headers.get_all("X-Paper-Chat-Token", [])
        return len(tokens) == 1 and tokens[0].isascii() and secrets.compare_digest(tokens[0], self.token)

    def selected_article(self, data):
        if (not isinstance(data, dict) or not app.is_date(data.get("date"))
                or not valid_text(data.get("article_id"), 40)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", data["article_id"])):
            raise ValueError("Invalid article selection")
        day = data["date"]
        path = app.confined(self.data_dir, day + "/issue.json")
        issue = app.read_json(path)
        if issue.get("date") != day or app.validate_issue(issue, archived=True):
            raise ValueError("invalid archive entry")
        article = next((a for a in issue["articles"] if a["id"] == data["article_id"]), None)
        if article is None:
            raise FileNotFoundError
        return article

    def documents(self, request, action):
        if not self.authorized(request, sending=action != "list") or not self.has_token(request):
            return request.json_response(403, {"error": FORBIDDEN})
        try:
            if action == "remove":
                params = json.loads(read_body(request, "application/json", 4096).decode("utf-8"))
                if (not isinstance(params, dict) or set(params) != {"date", "article_id", "id"}
                        or not isinstance(params["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", params["id"])):
                    raise ValueError
            else:
                pairs = parse_qsl(urlsplit(request.path).query, keep_blank_values=True,
                                  strict_parsing=True, errors="strict", max_num_fields=5)
                params = dict(pairs)
                keys = {"date", "article_id"}
                if action == "upload":
                    keys.update(("role", "filename"))
                    if "replace_id" in params:
                        keys.add("replace_id")
                if len(params) != len(pairs) or params.keys() != keys:
                    raise ValueError
            doi = self.selected_article(params)["doi"]
            if action == "upload":
                role, filename = params["role"], params["filename"]
                expected = params.get("replace_id", "")
                if (role not in ("main", "supplement") or not valid_text(filename, 250)
                        or (expected and (role != "main" or not re.fullmatch(r"[0-9a-f]{32}", expected)))):
                    raise ValueError
                if not self.upload_slots.acquire(blocking=False):
                    raise RequestError(429, "다른 파일을 읽는 중입니다. 잠시 후 다시 시도해 주세요.")
                try:
                    raw = read_body(request, "application/octet-stream", documents.MAX_FILE_BYTES, timeout=60)
                    documents.save_document(self.root, doi, role, filename, raw, expected_main_id=expected)
                finally:
                    self.upload_slots.release()
            elif action == "remove":
                documents.remove_document(self.root, doi, params["id"])
            rows = documents.list_documents(self.root, doi)
            return request.json_response(200, {"documents": [dict(row, name=row["filename"]) for row in rows]})
        except RequestError as e:
            return request.json_response(e.status, {"error": str(e)})
        except documents.DocumentConflict as e:
            return request.json_response(409, {"error": str(e)})
        except documents.DocumentError as e:
            return request.json_response(400, {"error": str(e)})
        except FileNotFoundError:
            return request.json_response(404, {"error": "해당 기사 또는 첨부 파일을 찾을 수 없습니다."})
        except TimeoutError:
            return request.json_response(408, {"error": "파일 전송 시간이 초과되었습니다. 다시 시도해 주세요."})
        except (ValueError, TypeError, KeyError, RecursionError):
            return request.json_response(400, {"error": "논문과 첨부 파일 정보를 확인해 주세요."})
        except Exception:
            return request.json_response(500, {"error": "첨부 보관함을 읽거나 저장하지 못했습니다. PC의 저장 공간을 확인하세요."})

    def paper_context(self, data):
        article = self.selected_article(data)
        # In paper-only mode even the local article headline, source labels,
        # free-form publication notes and read-scope notes may contain research.
        paper = {key: article[key][:1000] for key in ("paper_title", "doi", "journal")}
        paper["published"] = ", ".join(DATE_MENTION.findall(article["published"][:2000])[:6])
        paper["sources"] = [s["url"] for s in article.get("sources", []) if public_source(s["url"])][:12]
        if not data["include_research"]:
            return paper, None
        with (self.root / "RESEARCH_BRIEF.md").open(encoding="utf-8-sig") as brief:
            context = "내 연구 배경\n" + brief.read(12000)
        context += "\n\n선택한 뉴스의 제목 · 확인 범위 · 기사 해설\n" + "\n".join(
            article[key][:limit] for key, limit in (("title", 500), ("read_scope", 1000), ("body_md", 12000)))
        return paper, context

    def reserve(self):
        now = time.monotonic()
        with self.lock:
            while self.recent and self.recent[0] <= now - 3600:
                self.recent.popleft()
            if self.in_flight >= MAX_CONCURRENT or len(self.recent) >= MAX_PER_HOUR:
                return False
            self.recent.append(now)
            self.in_flight += 1
            return True

    def ask(self, request):
        if not self.authorized(request, sending=True) or not self.has_token(request):
            return request.json_response(403, {"error": FORBIDDEN})
        try:
            data = json.loads(read_body(request, "application/json", MAX_BODY).decode("utf-8"))
            # Reject lone surrogate escapes before they reach provider input.
            json.dumps(data, ensure_ascii=False).encode("utf-8")
            catalog = provider.model_options(**self.model_preferences())
            if isinstance(data, dict):
                data.setdefault("effort", catalog["default_effort"])
            if not valid_request(data, {m["id"]: m["efforts"] for m in catalog["models"]}):
                raise ValueError("invalid fields")
        except RequestError as e:
            return request.json_response(e.status, {"error": str(e)})
        except (ValueError, RecursionError):
            return request.json_response(400, {"error": "질문, 모델 또는 대화 기록 형식을 확인해 주세요."})
        except TimeoutError:
            return request.json_response(408, {"error": "질문을 받는 시간이 초과되었습니다."})
        try:
            paper, research = self.paper_context(data)
        except FileNotFoundError:
            return request.json_response(404, {"error": "질문에 필요한 논문이나 연구 자료를 찾지 못했습니다."})
        except (OSError, ValueError, TypeError, KeyError):
            return request.json_response(400, {"error": "선택한 논문 자료를 읽지 못했습니다. PC에서 확인하세요."})
        if not self.reserve():
            return request.json_response(429, {"error": "질문 요청이 많습니다. 잠시 후 다시 시도해 주세요."})
        try:
            earlier = [turn["content"][:600] for turn in data["history"][-4:] if turn["role"] == "user"]
            evidence = documents.document_evidence(self.root, paper["doi"], "\n".join([data["question"], *earlier]))
            answer, records = provider.answer_question(paper=paper, research_context=research, model=data["model"],
                                                       question=data["question"], history=data["history"],
                                                       effort=data["effort"], local_evidence=evidence)
            summary = evidence_summary(paper["doi"], records)
        except provider.ProviderError as exc:
            return request.json_response(502, {"error": str(exc)})
        except documents.DocumentError as exc:
            return request.json_response(400, {"error": str(exc)})
        except TimeoutError:
            return request.json_response(504, {"error": "답변 시간이 초과되었습니다. 다시 시도해 주세요."})
        except Exception:
            return request.json_response(502, {"error": "답변을 받지 못했습니다. PC에서 연결을 확인하세요."})
        finally:
            with self.lock:
                self.in_flight -= 1
        return request.json_response(200, {"answer": answer, "evidence": summary})
