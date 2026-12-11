"""Claude sessions for news writing, paper reading and paper questions.

2026-12-04 user decision: the news programme uses Claude models (chosen per library on the news page,
in the schedule settings) instead of GPT models through Codex. Every session runs the user's installed
Claude Code (`claude -p`) with the user's own Claude login: no API key is read or stored here.

Each session is isolated from the user's own Claude Code setup and from the computer:
- --setting-sources "", --strict-mcp-config and --disable-slash-commands: no user or project settings, hooks,
  CLAUDE.md, AGENTS.md, skills, installed plugins or other MCP servers (Claude Code's built-in plugins only);
  each conversation runs in its own empty folder under the system temp folder, outside the programme;
- --tools "" and --disallowedTools: no shell, file, web search, web fetch or agent tools;
- --permission-mode dontAsk: anything not allowed is refused without asking;
- the only tools are the host's own (mcp_bridge: Crossref, Elsevier API and ego lite pages for research
  news; ego lite search and pages for general news) and Claude Code's StructuredOutput for --json-schema.
The host checks the session's reported model, tools and MCP servers and stops at any other tool use.
Turns of one conversation resume the same session id; the transcripts are removed at the end of the job.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import functools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

MODELS = (
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-fable-5-2", "Claude Fable 5.2"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-haiku-5-5", "Claude Haiku 5.5"),
)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_LABELS = {"low": "low · 빠르게", "medium": "medium", "high": "high", "xhigh": "xhigh",
                 "max": "max · 가장 깊게"}
DEFAULT_MODEL, DEFAULT_EFFORT = "claude-opus-5-5", "max"
MODEL_ID = re.compile(r"[a-z][a-z0-9.-]{0,79}\Z")
EFFORT_ID = re.compile(r"[a-z][a-z0-9_-]{0,24}\Z")
LEGACY_MODEL = re.compile(r"gpt-|o\d", re.I)  # the earlier Codex models: no longer runnable here

SERVER_TOOL = "StructuredOutput"
WEB_TOOLS = ("WebSearch", "WebFetch")  # only for a PC without ego lite (the earlier web-only flow)
BLOCKED_TOOLS = ("Bash", "PowerShell", "BashOutput", "KillShell", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit",
                 "Glob", "Grep", "LS", "WebSearch", "WebFetch", "Agent", "Task", "TodoWrite", "Skill", "SlashCommand",
                 "ExitPlanMode", "EnterPlanMode", "ToolSearch", "Monitor", "Workflow", "SendUserMessage")
MAX_LINE = 96_000_000
MAX_OUTPUT_CHARS = 8_000_000
IMAGE_SIDE = 2000  # the API's limit for each image once a request holds more than 20 images
IMAGE_BYTES = 3_700_000  # stays under the 5 MB per-image limit after base64
STDERR_KEEP = 4000
AUTH_CACHE_SECONDS = 300

NOT_INSTALLED = ("PC에서 Claude Code 실행 파일을 찾지 못했습니다. Claude 데스크톱 앱이나 Claude Code를 설치한 뒤 "
                 "다시 시도하세요.")
AUTH = ("PC의 Claude Code 로그인이 필요합니다(만료 포함). 이 PC의 Claude Code에 Claude 계정으로 다시 로그인한 뒤 "
        "시도하세요.")
UNAVAILABLE = "Claude 연결에 실패했습니다. PC의 Claude 로그인과 인터넷 연결을 확인하세요."
MODEL_ERROR = ("선택한 Claude 모델과 추론 수준을 이 PC의 Claude 계정에서 사용할 수 없습니다. "
               "예약 설정에서 다른 조합을 선택하세요.")
LEGACY = "저장된 모델이 이전 GPT 모델입니다. 예약 설정에서 Claude 모델과 추론 수준을 다시 선택하세요."
ISOLATION = "Claude 세션의 도구 제한을 확인하지 못해 중단했습니다. 발행하지 않았습니다."
INCOMPLETE = "AI가 생성을 완료하지 못했습니다. Claude 사용 한도와 연결 상태를 확인하세요."
BLOCKED = "허용되지 않은 AI 도구 요청을 차단했습니다. 발행하지 않았습니다."


class EngineError(RuntimeError):
    """Only fixed, user-facing text leaves this module."""

    def __init__(self, message, *, tool_blocked=False, kind="error", detail=None):
        super().__init__(message)
        self.tool_blocked = tool_blocked
        self.kind = kind
        self.detail = detail  # a refused tool's name, for local diagnostics


# ---------------------------------------------------------------------- catalogue
def model_options(default_model=DEFAULT_MODEL, default_effort=DEFAULT_EFFORT) -> dict:
    """The Claude models offered on the news page; the running session confirms the exact model."""
    if not isinstance(default_model, str) or default_model not in dict(MODELS):
        default_model = None
    if not isinstance(default_effort, str) or default_effort not in EFFORTS:
        default_effort = None
    models = [{"id": model, "label": label, "efforts": list(EFFORTS),
               "default_effort": default_effort if model == default_model else "high"} for model, label in MODELS]
    return {"models": models, "default_model": default_model, "default_effort": default_effort,
            "effort_labels": EFFORT_LABELS}


def label(model) -> str:
    return dict(MODELS).get(model, str(model or ""))


def check_choice(model, effort):
    """Raise EngineError unless (model, effort) is a Claude choice this programme can run."""
    if isinstance(model, str) and LEGACY_MODEL.match(model):
        raise EngineError(LEGACY, kind="model")
    if model not in dict(MODELS) or effort not in EFFORTS:
        raise EngineError(MODEL_ERROR, kind="model")


# ---------------------------------------------------------------------- executable and login
def _version_key(name):
    return tuple(int(part) for part in re.findall(r"\d+", str(name))[:4]) or (0,)


def executable() -> str:
    """The user's Claude Code: a standalone install first, then the copy that ships with the desktop app."""
    candidates = []
    home = Path.home()
    if os.name == "nt":
        candidates.append(home / ".local" / "bin" / "claude.exe")
        for entry in os.get_exec_path():
            path = Path(entry.strip('"'))
            if path.is_absolute() and path.resolve() != Path.cwd().resolve():
                candidates.append(path / "claude.exe")
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        if local.is_absolute():
            bundled = []
            for path in local.glob("Claude-Data/*/claude-code/*/*/claude.exe"):
                try:
                    bundled.append((_version_key(path.parent.parent.name), path.stat().st_mtime, path))
                except OSError:
                    continue
            candidates.extend(path for _, _, path in sorted(bundled, reverse=True))
    else:
        if found := shutil.which("claude"):
            candidates.append(Path(found))
        candidates.extend([home / ".local" / "bin" / "claude", home / ".claude" / "local" / "claude"])
    for candidate in candidates:
        if candidate.is_absolute() and candidate.is_file():
            return str(candidate)
    raise EngineError(NOT_INSTALLED, kind="install")


ENV_KEYS = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME",
            "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMW6432", "SYSTEMDRIVE", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "COMPUTERNAME", "USERNAME", "USERDOMAIN",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")


def environment() -> dict:
    """A clean environment: the user's Claude login is read by Claude Code itself; API keys, other
    Claude Code sessions' variables and custom endpoints are not inherited."""
    env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
    env.update({"DISABLE_AUTOUPDATER": "1", "MCP_TIMEOUT": "60000", "MCP_TOOL_TIMEOUT": "1800000",
                "MAX_MCP_OUTPUT_TOKENS": "60000", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "128000"})
    return env


def _creationflags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


_auth_cache = {"at": 0.0, "value": None}
_auth_lock = threading.Lock()


def login_status(force=False) -> dict:
    """{"installed", "logged_in", "method", "subscription", "message"}; never the account's e-mail or organisation."""
    with _auth_lock:
        if not force and _auth_cache["value"] and time.monotonic() - _auth_cache["at"] < AUTH_CACHE_SECONDS:
            return dict(_auth_cache["value"])
        try:
            exe = executable()
        except EngineError as error:
            value = {"installed": False, "logged_in": False, "message": str(error)}
        else:
            try:
                result = subprocess.run([exe, "auth", "status"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=environment(), timeout=60,
                                        creationflags=_creationflags())
                data = json.loads(result.stdout.decode("utf-8", "replace"))
                logged = data.get("loggedIn") is True
                value = {"installed": True, "logged_in": logged,
                         "method": str(data.get("authMethod") or "")[:40],
                         "subscription": str(data.get("subscriptionType") or "")[:40],
                         "message": "" if logged else AUTH}
            except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
                value = {"installed": True, "logged_in": None, "message": "Claude 로그인 상태를 확인하지 못했습니다."}
        _auth_cache.update(at=time.monotonic(), value=value)
        return dict(value)


@functools.lru_cache(maxsize=8)
def version(exe, modified):
    try:
        result = subprocess.run([exe, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=60, env=environment(), creationflags=_creationflags())
        match = re.search(r"\d+\.\d+\.\d+", result.stdout.decode("utf-8", "replace"))
        return match.group(0) if match else ""
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------------------------------------------------------------------- images
def _media_type(kind):
    return {"png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}.get(kind)


def image_block(path, work_dir) -> dict:
    """An inline image block within the API's per-image limits (large images are shrunk to JPEG first)."""
    from . import papers
    path = Path(path)
    data = path.read_bytes()
    kind = papers.sniff(data[:64])
    width, height = papers.image_size(path)
    if _media_type(kind) is None or len(data) > IMAGE_BYTES or max(width, height) > IMAGE_SIDE or not width:
        work_dir = Path(work_dir) / "claude-images"
        work_dir.mkdir(parents=True, exist_ok=True)
        target = work_dir / (path.stem[:60] + f"-{len(list(work_dir.iterdir())):04d}.jpg")
        failures = papers.convert_images([{"src": str(path), "dst": str(target)}], IMAGE_SIDE, work_dir)
        if failures.get(str(path)) is not None or not target.is_file():
            raise EngineError("이미지를 AI에 보낼 수 있는 크기로 줄이지 못했습니다.", kind="image")
        data, kind = target.read_bytes(), "jpeg"
        if len(data) > IMAGE_BYTES:
            raise EngineError("이미지가 너무 커서 AI에 보낼 수 없습니다.", kind="image")
    return {"type": "image", "source": {"type": "base64", "media_type": _media_type(kind),
                                        "data": base64.standard_b64encode(data).decode("ascii")}}


def prompt_tokens(usage):
    """Tokens a request sent: fresh input plus cache reads and cache writes."""
    return sum(value for value in (usage.get(key) for key in ("input_tokens", "cache_read_input_tokens",
                                                              "cache_creation_input_tokens"))
               if isinstance(value, int))


# ---------------------------------------------------------------------- session
def _kill(process):
    if process.returncode is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_creationflags())
    try:
        process.kill()
    except (ProcessLookupError, OSError):
        pass


def _limit_message(info):
    reset = info.get("resetsAt") if isinstance(info, dict) else None
    kind = {"five_hour": "5시간", "seven_day": "주간", "seven_day_opus": "주간(Opus)"}.get(
        info.get("rateLimitType") if isinstance(info, dict) else None, "")
    text = f"Claude 사용 한도{'(' + kind + ')' if kind else ''}에 도달해 작성을 마치지 못했습니다."
    if isinstance(reset, (int, float)) and reset > 0:
        stamp = dt.datetime.fromtimestamp(reset, dt.timezone(dt.timedelta(hours=9))).strftime("%m-%d %H:%M")
        text += f" {stamp}(한국 시각) 이후 다시 시도하세요."
    else:
        text += " 한도가 풀린 뒤 다시 시도하세요."
    return text


def _error_for(result, limit_info, stderr_tail):
    text = " ".join(str(item) for item in ((result or {}).get("result"), (result or {}).get("errors"),
                                           (result or {}).get("api_error_status"), stderr_tail) if item)
    lowered = text.lower()
    if (isinstance(limit_info, dict) and limit_info.get("status") == "rejected") or re.search(
            r"usage limit|rate limit|limit reached|429|overloaded", lowered):
        return EngineError(_limit_message(limit_info or {}), kind="limit")
    if re.search(r"log ?in|logged|auth|401|oauth|credential|token expired|invalid api key", lowered):
        return EngineError(AUTH, kind="auth")
    if re.search(r"model.{0,40}(not found|not available|invalid|unsupported|does not exist)|404", lowered):
        return EngineError(MODEL_ERROR, kind="model")
    return EngineError(INCOMPLETE)


class Session:
    """One Claude conversation. turn() starts it (or resumes it) with a user message and returns the result."""

    def __init__(self, *, model, effort, system_prompt, bridge=None, persist=True, label="", work_dir=None,
                 builtin_web=False):
        check_choice(model, effort)
        self.model, self.effort = model, effort
        self.session_id = str(uuid.uuid4())
        # Each conversation gets its own empty working folder outside the programme, so that removing its
        # transcript (purge works per folder) never touches another conversation of the same job.
        self.cwd = Path(work_dir or default_work_dir()) / f"claude-{self.session_id[:13]}"
        self.system_prompt = system_prompt
        self.bridge = bridge
        self.builtin_web = bool(builtin_web)
        self.persist = persist
        self.label = label
        self.started = False
        self.launched = False
        self.turns = 0
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}
        self.version = ""
        self.peak_context = 0  # the largest prompt of one API request: input + cache read + cache write tokens
        self.context_window = None
        self.process = None

    def allowed_tools(self):
        return {SERVER_TOOL, *(self.bridge.tool_names() if self.bridge else ()), *(WEB_TOOLS if self.builtin_web else ())}

    def command(self, exe, schema=None):
        # --safe-mode would be simpler but it also switches off --mcp-config servers (checked 2026-12-04);
        # --setting-sources "" keeps the user's and any project's settings, hooks, CLAUDE.md and AGENTS.md out.
        command = [exe, "-p", "--model", self.model, "--effort", self.effort,
                   "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                   "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-chrome",
                   "--permission-mode", "dontAsk", "--permission-prompts", "none",
                   "--tools", ",".join(WEB_TOOLS) if self.builtin_web else "",
                   "--disallowedTools", ",".join(tool for tool in BLOCKED_TOOLS
                                                 if not (self.builtin_web and tool in WEB_TOOLS)),
                   "--system-prompt", self.system_prompt]
        if not self.persist:
            command.append("--no-session-persistence")
        elif self.started:
            command += ["--resume", self.session_id]
        else:
            command += ["--session-id", self.session_id]
        if schema is not None:
            command += ["--json-schema", json.dumps(schema, ensure_ascii=False)]
        allowed = [*(self.bridge.tool_names() if self.bridge is not None else ()), *(WEB_TOOLS if self.builtin_web else ())]
        if self.bridge is not None:
            command += ["--mcp-config", json.dumps(self.bridge.config())]
        if allowed:
            command += ["--allowedTools", ",".join(allowed)]
        return command

    def _check_init(self, event):
        if event.get("model") != self.model:
            raise EngineError(MODEL_ERROR, kind="model")
        tools = event.get("tools")
        if not isinstance(tools, list) or not set(tools) <= self.allowed_tools():
            raise EngineError(ISOLATION, kind="isolation")
        servers = event.get("mcp_servers") or []
        if not isinstance(servers, list) or any(not isinstance(server, dict) for server in servers):
            raise EngineError(ISOLATION, kind="isolation")
        expected = [] if self.bridge is None else ["news"]
        if (sorted(str(server.get("name")) for server in servers if isinstance(server, dict)) != expected
                or any(server.get("status") != "connected" for server in servers if isinstance(server, dict))):
            raise EngineError(ISOLATION if self.bridge is None else "프로그램 조사 도구에 연결하지 못했습니다. 발행하지 않았습니다.",
                              kind="isolation")
        if event.get("skills") or event.get("slash_commands"):
            raise EngineError(ISOLATION, kind="isolation")
        plugins = event.get("plugins") or []
        if not isinstance(plugins, list) or any(not isinstance(plugin, dict) or plugin.get("path") != "builtin"
                                                for plugin in plugins):
            raise EngineError(ISOLATION, kind="isolation")  # only Claude Code's own built-in plugins
        if event.get("permissionMode") not in (None, "dontAsk"):
            raise EngineError(ISOLATION, kind="isolation")
        self.version = str(event.get("claude_code_version") or "")[:40]
        if self.persist:
            self.started = True  # later turns resume this conversation even if this turn fails

    async def turn(self, text, images=(), schema=None, image_dir=None):
        """(value, receipts): value is the --json-schema object (or the reply text without a schema)."""
        exe = executable()
        content = [{"type": "text", "text": text}]
        for image in images:
            path = image["path"] if isinstance(image, dict) else image
            content.append(await asyncio.to_thread(image_block, path, image_dir or self.cwd))
        message = json.dumps({"type": "user", "message": {"role": "user", "content": content}}, ensure_ascii=True)
        self.cwd.mkdir(parents=True, exist_ok=True)
        if self.bridge is not None:
            self.bridge.turn_id = f"{self.session_id}:{self.turns + 1}"
        process = await asyncio.create_subprocess_exec(
            *self.command(exe, schema), cwd=str(self.cwd), env=environment(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=MAX_LINE, creationflags=_creationflags())
        self.process = process
        self.launched = True
        stderr = bytearray()

        async def drain_stderr():
            while chunk := await process.stderr.read(65536):
                stderr.extend(chunk)
                del stderr[:-STDERR_KEEP]

        stderr_task = asyncio.create_task(drain_stderr())
        result, limit_info, used, item_types, init_seen = None, None, [], set(), False
        pending, searches, opened = {}, [], []  # WebSearch/WebFetch of the fallback flow: counted when they succeed
        request_peak = 0  # the largest prompt of one API request in this turn, from the assistant messages
        try:
            process.stdin.write(message.encode("ascii") + b"\n")
            await process.stdin.drain()
            process.stdin.close()
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind, subtype = event.get("type"), event.get("subtype")
                if kind == "system" and subtype == "init":
                    self._check_init(event)
                    init_seen = True
                elif kind == "assistant":
                    usage = (event.get("message") or {}).get("usage")
                    if isinstance(usage, dict):
                        request_peak = max(request_peak, prompt_tokens(usage))
                    for block in ((event.get("message") or {}).get("content") or []):
                        if not isinstance(block, dict):
                            continue
                        item_types.add(str(block.get("type")))
                        if block.get("type") in ("tool_use", "server_tool_use"):
                            name = str(block.get("name"))
                            used.append(name)
                            if block.get("type") == "server_tool_use" or name not in self.allowed_tools():
                                raise EngineError(BLOCKED, tool_blocked=True, kind="tool", detail=name[:100])
                            if name in WEB_TOOLS and isinstance(block.get("input"), dict):
                                pending[block.get("id")] = (name, block["input"])
                elif kind == "user":
                    content = (event.get("message") or {}).get("content")
                    for block in content if isinstance(content, list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in pending:
                            name, arguments = pending.pop(block["tool_use_id"])
                            if block.get("is_error"):
                                continue
                            if name == "WebSearch" and isinstance(arguments.get("query"), str):
                                searches.append(arguments["query"][:300])
                            elif name == "WebFetch" and isinstance(arguments.get("url"), str):
                                opened.append(arguments["url"][:2000])
                elif kind == "rate_limit_event":
                    limit_info = event.get("rate_limit_info")
                elif kind == "result":
                    result = event
            await process.wait()
            await stderr_task
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
            _kill(process)
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except (asyncio.TimeoutError, ProcessLookupError):
                    pass
        tail = bytes(stderr).decode("utf-8", "replace")
        if result is None or not init_seen or result.get("is_error") or result.get("subtype") != "success":
            raise _error_for(result, limit_info, tail)
        for usage in (result.get("modelUsage") or {}).values():
            if not self.builtin_web and isinstance(usage, dict) and usage.get("webSearchRequests"):
                raise EngineError(BLOCKED, tool_blocked=True, kind="tool", detail="web_search")
        # modelUsage has no fetch counter: the API usage block counts both hosted web tools.
        usage = result.get("usage")
        server_use = usage.get("server_tool_use") if isinstance(usage, dict) else None
        if not self.builtin_web and isinstance(server_use, dict) and any(
                server_use.get(key) for key in ("web_search_requests", "web_fetch_requests")):
            raise EngineError(BLOCKED, tool_blocked=True, kind="tool", detail="web_search")
        self.started = True
        self.turns += 1
        for key in self.usage:
            value = (result.get("usage") or {}).get(key)
            if isinstance(value, int):
                self.usage[key] += value
        # The result event sums every request of the turn (a --json-schema answer alone is a tool call and one more
        # request), so it only stands in, as an upper bound, when no assistant message carried its usage.
        self.peak_context = max(self.peak_context, request_peak or prompt_tokens(result.get("usage") or {}))
        for usage in (result.get("modelUsage") or {}).values():
            if isinstance(usage, dict) and isinstance(usage.get("contextWindow"), int):
                self.context_window = usage["contextWindow"]
        if schema is not None:
            value = result.get("structured_output")
            if not isinstance(value, dict):
                raise EngineError("AI가 지정한 형식의 결과를 돌려주지 않았습니다. 발행하지 않았습니다.")
            if len(json.dumps(value, ensure_ascii=False)) > MAX_OUTPUT_CHARS:
                raise EngineError(INCOMPLETE)
        else:
            value = result.get("result")
            if not isinstance(value, str) or not value.strip() or len(value) > MAX_OUTPUT_CHARS:
                raise EngineError(INCOMPLETE)
            value = value.strip()
        receipts = {"searches": searches, "opened_urls": opened, "web_events": [],
                    "item_types": sorted(item_types | {"tool:" + name for name in used}),
                    "tool_uses": used}
        return value, receipts

    def summary(self) -> dict:
        return {"model": self.model, "effort": self.effort, "turns": self.turns, "claude_code": self.version,
                **self.usage, "peak_context_tokens": self.peak_context,
                **({"context_window": self.context_window} if self.context_window else {})}

    def close(self):
        """Remove what Claude Code kept of this conversation: its transcript (per working folder), its temp
        files (the images it was sent among them) and the empty working folder."""
        if self.launched and self.persist:
            purge(self.cwd)
        if self.launched:
            remove_temp_copies(self.session_id)
        shutil.rmtree(self.cwd, ignore_errors=True)


def default_work_dir() -> Path:
    return Path(tempfile.gettempdir()) / "news-claude"


def remove_temp_copies(session_id):
    """Claude Code keeps each image it is sent in <temp>/claude/<folder hash>/<session id>/images and a small
    cache file <temp>/claude/cache-break-state-<session id>.json."""
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", str(session_id)):
        return
    root = Path(tempfile.gettempdir()) / "claude"
    for folder in root.glob(f"*/{session_id}"):
        if folder.is_dir() and folder.parent.parent == root:
            shutil.rmtree(folder, ignore_errors=True)
            try:
                folder.parent.rmdir()  # only when nothing else is left in it
            except OSError:
                pass
    try:
        (root / f"cache-break-state-{session_id}.json").unlink(missing_ok=True)
    except OSError:
        pass


def purge(cwd):
    try:
        subprocess.run([executable(), "purge", str(Path(cwd)), "--yes"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=environment(), timeout=120,
                       creationflags=_creationflags())
    except (OSError, EngineError, subprocess.SubprocessError):
        pass


def ask(*, model, effort, system_prompt, prompt, timeout, work_dir=None):
    """One question and its text answer (paper questions): no tools, nothing kept on disk."""
    session = Session(model=model, effort=effort, system_prompt=system_prompt, persist=False, work_dir=work_dir)

    async def run():
        value, _ = await session.turn(prompt)
        return value

    try:
        return asyncio.run(asyncio.wait_for(run(), timeout))
    except (TimeoutError, asyncio.TimeoutError) as error:
        raise EngineError("답변 시간이 초과되었습니다. 잠시 후 다시 시도하세요.", kind="timeout") from error
    finally:
        session.close()


# ---------------------------------------------------------------------- connection test
TEST_SYSTEM = "연결 확인 요청이다. 도구를 쓰지 않고 '확인' 한 단어로만 답한다."
TEST_PROMPT = "연결 확인입니다. '확인'이라고만 답하세요."
TEST_TIMEOUT = 120
# A library whose writing model is not chosen yet is tested with the lightest model: the question is only
# "does this PC's Claude Code answer", and it must not depend on which models the owner's plan includes.
TEST_MODEL, TEST_EFFORT = "claude-haiku-5-5", "low"
TEST_BUSY = "이미 연결 시험이 진행 중입니다. 잠시 후 결과를 확인하세요."
TEST_FAILED = "Claude에서 응답을 받지 못했습니다. 인터넷 연결과 Claude 사용 한도를 확인한 뒤 다시 시험하세요."
TEST_TIMED_OUT = "연결 시험 시간이 초과되었습니다. 인터넷 연결을 확인한 뒤 다시 시험하세요."
TEST_ISOLATION = ("Claude에는 연결됐지만 뉴스 작성용 격리 세션(도구 제한)을 확인하지 못했습니다. 이 상태에서는 뉴스 작성이 "
                  "중단됩니다. Claude Code를 최신 버전으로 업데이트한 뒤 다시 시험하세요.")
_test_lock = threading.Lock()


def connection_test(model, effort, timeout=TEST_TIMEOUT, work_dir=None) -> dict:
    """One real, minimal exchange with the chosen model through this PC's Claude Code login: the first thing a
    news run needs. Returns {"ok", "kind", "message", "model", "effort", "label", "seconds", "claude_code"}
    with fixed text only: never the reply, the account's e-mail or its organisation. The session is isolated
    like every other one here (no tools, settings or MCP servers) and keeps nothing on disk."""
    started = time.monotonic()
    result = {"ok": False, "kind": "error", "message": TEST_FAILED, "model": str(model or "")[:80],
              "effort": str(effort or "")[:25], "label": label(model)[:80], "seconds": 0.0, "claude_code": ""}

    def done(**values):
        result.update(values)
        result["seconds"] = round(time.monotonic() - started, 1)
        return result

    try:
        check_choice(model, effort)
        executable()
    except EngineError as error:
        return done(kind=error.kind, message=str(error))
    login = login_status(force=True)
    if login.get("logged_in") is False:
        return done(kind="auth", message=str(login.get("message") or AUTH))
    if not _test_lock.acquire(blocking=False):
        return done(kind="busy", message=TEST_BUSY)
    session = None
    try:
        session = Session(model=model, effort=effort, system_prompt=TEST_SYSTEM, persist=False, work_dir=work_dir)
        asyncio.run(asyncio.wait_for(session.turn(TEST_PROMPT), timeout))
        return done(ok=True, kind="ok", message=f"{label(model)} · {effort} 응답을 받았습니다.",
                    claude_code=session.version)
    except (TimeoutError, asyncio.TimeoutError):
        return done(kind="timeout", message=TEST_TIMED_OUT)
    except EngineError as error:
        message = {"error": TEST_FAILED, "isolation": TEST_ISOLATION, "tool": TEST_ISOLATION}.get(error.kind, str(error))
        return done(kind=error.kind, message=message.replace("작성을 마치지 못했습니다", "연결 시험을 마치지 못했습니다"),
                    claude_code=session.version if session is not None else "")
    except (OSError, ValueError, RuntimeError):
        return done(kind="error", message=UNAVAILABLE)
    finally:
        if session is not None:
            session.close()
        _test_lock.release()
