"""DeerFlow MemoryManager backed by the local Jiuwen Memory service.

DeerFlow loads this class from ``config.yaml``::

    memory:
      manager_class: jiuwen_memory_adapter.deerflow.manager:JiuwenMemoryManager
      backend_config: {install_id: deerflow-..., owner_user_id: default}

Only the service's HTTP surface is used: ``/local/hook/recall`` and
``/local/hook/capture`` for automatic recall and capture (the service decides
what is written), and ``/v1/<verb>`` for the management calls DeerFlow's
Settings page and memory tools make. Recall and capture never raise into the
DeerFlow turn. Management calls report failures, because an empty answer there
would read as "your memory is empty".

Portability: the only DeerFlow import is the contract line below. openJiuwen
modules are imported lazily, the same way the Hermes provider does it.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import os
import queue
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal

# DeerFlow contract: the one allowed ``from deerflow`` import in a backend.
from deerflow.agents.memory.manager import MemoryManager
from pydantic import PrivateAttr

logger = logging.getLogger(__name__)

# S11 recall-injection markers. The Codex, Hermes and DSH adapters define the same
# constants; a unit test checks them against ``capture_filter``.
CONTEXT_OPEN = "<agent-memory-context>"
CONTEXT_CLOSE = "</agent-memory-context>"
NEUTRAL_OPEN = "‹agent-memory-context›"
NEUTRAL_CLOSE = "‹/agent-memory-context›"
# DeerFlow wraps whatever get_context returns in <memory>...</memory>
# (lead_agent/prompt.py). Recalled text must not close that wrapper either.
_HOST_MARKERS = (("<memory>", "‹memory›"), ("</memory>", "‹/memory›"))

SESSION_PREFIX = "deerflow"
FACT_TAG = "deerflow_fact"
CATEGORY_KEY = "deerflow_category"
CONFIDENCE_KEY = "deerflow_confidence"
_CREDENTIAL_FILTER = {"system_metadata.is_credential": {"ne": "true"}}
RECALL_PATH = "/local/hook/recall"
CAPTURE_PATH = "/local/hook/capture"
# Capture outcomes that end a turn's capture. A timed-out capture is final as well:
# the write may have happened, and the service's recovery owns an unknown outcome.
_TERMINAL_CAPTURE = frozenset({"committed", "conflict", "rejected", "not_written", "timeout"})
# Failure classes that describe the service or the install rather than one endpoint.
_SERVICE_STATES = frozenset({"not_connected", "unavailable", "auth", "no_project"})
# Lifecycle states shown as facts; forget/archive hide a unit, downweight keeps it active.
_LIVE = frozenset({"active", ""})
_SEEN_TURNS_MAX = 4096
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def neutralize_markers(text: str) -> str:
    """Keep recalled text from closing either wrapper or forging a new block."""
    text = text.replace(CONTEXT_OPEN, NEUTRAL_OPEN).replace(CONTEXT_CLOSE, NEUTRAL_CLOSE)
    for marker, neutral in _HOST_MARKERS:
        text = text.replace(marker, neutral)
    return text


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).strftime(_UTC_FORMAT)


def _content_text(content: Any) -> str:
    """LangChain message content (str or block list) as plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type", "text") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _attempts_tool_call(message: Any) -> bool:
    """An AI message with any tool-call trace is not a final answer.

    DeerFlow rule: tool-call intent is not memory, even when the parsed call
    list is empty, so the presence of the keys counts, not their length.
    """
    if getattr(message, "tool_calls", None) or getattr(message, "invalid_tool_calls", None):
        return True
    if getattr(message, "tool_call_chunks", None):
        return True
    extra = getattr(message, "additional_kwargs", None) or {}
    return "tool_calls" in extra or "function_call" in extra


@dataclass(frozen=True)
class Turn:
    """One user prompt and the final assistant answer that followed it."""

    turn_id: str
    prompt: str
    answer: str


@dataclass(frozen=True)
class JiuwenDeerFlowConfig:
    """``memory.backend_config`` for this backend."""

    memory_home: str = ""
    install_id: str = ""
    install_host: str = "deerflow"
    project: str = ""
    owner_user_id: str = "default"
    autostart_service: bool = False
    recall_timeout_seconds: float = 2.5
    recall_top_k: int = 0
    max_injection_chars: int = 6000
    request_timeout_seconds: float = 10.0
    capture: Literal["background", "sync", "off"] = "background"
    capture_queue_size: int = 256
    update_mode: Literal["overwrite", "supersede"] = "overwrite"
    delete_mode: Literal["forget", "archive", "downweight", "purge"] = "forget"
    list_limit: int = 200

    @classmethod
    def from_backend_config(cls, raw: dict[str, Any] | None) -> JiuwenDeerFlowConfig:
        raw = dict(raw or {})
        # Host-injected keys this backend does not use.
        raw.pop("storage_path", None)
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"unknown jiuwen memory backend_config keys: {unknown}")
        config = cls(**raw)
        for name in ("recall_timeout_seconds", "request_timeout_seconds"):
            value = getattr(config, name)
            if not isinstance(value, (int, float)) or not value > 0:
                raise ValueError(f"{name} must be a positive number")
        for name in ("max_injection_chars", "capture_queue_size", "list_limit"):
            value = getattr(config, name)
            if not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(config.recall_top_k, int) or config.recall_top_k < 0:
            raise ValueError("recall_top_k must be 0 (service default) or a positive integer")
        choices = {
            "capture": ("background", "sync", "off"),
            "update_mode": ("overwrite", "supersede"),
            "delete_mode": ("forget", "archive", "downweight", "purge"),
        }
        for name, allowed in choices.items():
            if getattr(config, name) not in allowed:
                raise ValueError(f"{name} must be one of {allowed}")
        if not config.owner_user_id:
            raise ValueError("owner_user_id must name the DeerFlow user, or be '*'")
        return config


class JiuwenServiceError(OSError):
    """The memory service could not answer a management call."""


class _Failure(JiuwenServiceError):
    """A classified failure. ``failure`` drives logging and the capture retry rule."""

    def __init__(self, failure: str, detail: str = "") -> None:
        super().__init__(f"jiuwen memory: {failure}" + (f" ({detail})" if detail else ""))
        self.failure = failure
        self.detail = detail


def _transport_failure(error: BaseException) -> str:
    """Name a transport failure from its cause chain: timeout, malformed or unavailable."""
    current: object = error
    seen: set[int] = set()
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            return "timeout"
        if isinstance(current, ValueError):
            return "malformed"
        current = getattr(current, "reason", None) or current.__cause__
    return "unavailable"


def _http_failure(status: int) -> str:
    """Failure class of an HTTP status; empty for success."""
    if status == 200:
        return ""
    if status in (401, 403):
        return "auth"
    if status == 409:
        return "conflict"
    return "server_error" if status >= 500 else "rejected"


class _FailureLog:
    """Warn once per failure state; repeats go to DEBUG until a success re-arms it.

    One slot, not a set, so memory stays bounded. The signature is
    ``(failure class, owner)``: service and install states are owned by ``*``, so a
    stopped service is one state however many endpoints notice it each turn. Other
    classes are owned by the endpoint that saw them, so a recall that keeps
    succeeding does not re-arm the warning for a capture that keeps failing.
    """

    def __init__(self) -> None:
        self._slot: tuple[str, str] | None = None
        self._lock = threading.Lock()

    def failed(self, endpoint: str, failure: str, detail: str = "") -> None:
        signature = (failure, "*" if failure in _SERVICE_STATES else endpoint)
        with self._lock:
            repeat = self._slot == signature
            self._slot = signature
        logger.log(
            logging.DEBUG if repeat else logging.WARNING,
            "jiuwen memory: %s degraded: %s%s%s",
            endpoint,
            failure,
            f" ({detail})" if detail else "",
            " [repeat]" if repeat else "",
        )

    def succeeded(self, endpoint: str) -> None:
        with self._lock:
            if self._slot is not None and self._slot[1] in ("*", endpoint):
                self._slot = None


@dataclass
class _Connection:
    client: Any
    install_id: str
    actor: dict[str, str]
    project: str


def _install_record(directory: Path) -> dict | None:
    try:
        record = json.loads((directory / "install.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def select_install(installs_dir: Path, host: str) -> str | None:
    """The only connected ``<host>-*`` install, else ``None`` (never the first of many)."""
    candidates = []
    for directory in sorted(installs_dir.glob(f"{host}-*")):
        if not directory.is_dir():
            continue
        record = _install_record(directory)
        if record is None or str(record.get("state", "")) != "connected":
            continue
        candidates.append(directory.name)
    return candidates[0] if len(candidates) == 1 else None


def _read_message(message: Any, keep_hidden: Callable[[dict], bool] | None) -> tuple[str, str, str]:
    """``(kind, text, id)`` of a message that can enter memory; kind is empty otherwise."""
    kind = getattr(message, "type", None)
    if kind == "human":
        extra = getattr(message, "additional_kwargs", None) or {}
        if extra.get("hide_from_ui"):
            try:
                keep = keep_hidden is not None and bool(keep_hidden(extra))
            except Exception:  # noqa: BLE001 - a bad host filter keeps the message out
                keep = False
            if not keep:
                return "", "", ""
        text = _content_text(getattr(message, "content", "")).strip()
        message_id = getattr(message, "id", None)
        return ("human" if text else ""), text, message_id if isinstance(message_id, str) else ""
    if kind in ("ai", "AIMessageChunk") and not _attempts_tool_call(message):
        text = _content_text(getattr(message, "content", "")).strip()
        return ("ai" if text else ""), text, ""
    return "", "", ""


def deerflow_turns(
    thread_id: str,
    messages: list[Any],
    keep_hidden: Callable[[dict], bool] | None = None,
) -> list[Turn]:
    """Pair each visible user message with the last final answer before the next one.

    A message that cannot be read is skipped on its own; the rest still pair up.
    """
    turns: list[Turn] = []
    prompt = ""
    prompt_key = ""
    answer = ""

    def flush() -> None:
        if prompt and answer:
            digest = hashlib.sha256(f"{thread_id}\0{prompt_key}".encode()).hexdigest()
            turns.append(Turn(turn_id=digest[:32], prompt=prompt, answer=answer))

    for index, message in enumerate(messages or []):
        try:
            kind, text, message_id = _read_message(message, keep_hidden)
        except Exception as exc:  # noqa: BLE001 - one unconvertible message costs only itself
            logger.debug("jiuwen memory: skipped an unreadable message: %s", type(exc).__name__)
            continue
        if kind == "human":
            flush()
            prompt, prompt_key, answer = text, message_id or f"{index}\0{text}", ""
        elif kind == "ai" and prompt:
            answer = text
    flush()
    return turns


class JiuwenMemoryManager(MemoryManager):
    """openJiuwen AgentMemory as DeerFlow long-term memory (prototype)."""

    supports_search: ClassVar[bool] = True
    # Capture is conversation-level; keep MemoryMiddleware writes in tool mode.
    requires_passive_writes_in_tool_mode: ClassVar[bool] = True

    _config: JiuwenDeerFlowConfig = PrivateAttr(default=None)
    _keep_hidden: Any = PrivateAttr(default=None)
    _connection: _Connection | None = PrivateAttr(default=None)
    _connection_lock: Any = PrivateAttr(default_factory=threading.Lock)
    _connector: Any = PrivateAttr(default=None)
    _seen: Any = PrivateAttr(default_factory=OrderedDict)
    _seen_lock: Any = PrivateAttr(default_factory=threading.Lock)
    _queue: Any = PrivateAttr(default=None)
    _worker: Any = PrivateAttr(default=None)
    _worker_lock: Any = PrivateAttr(default_factory=threading.Lock)
    _stopping: Any = PrivateAttr(default_factory=threading.Event)
    _failures: Any = PrivateAttr(default_factory=_FailureLog)

    def model_post_init(self, __context: Any) -> None:
        self._config = JiuwenDeerFlowConfig.from_backend_config(self.backend_config)
        self._queue = queue.Queue(maxsize=self._config.capture_queue_size)

    @classmethod
    def from_config(
        cls,
        backend_config: dict[str, Any] | None = None,
        *,
        mode: Literal["middleware", "tool"] = "middleware",
        **host_hooks: Any,
    ) -> JiuwenMemoryManager:
        manager = cls(backend_config=backend_config, mode=mode)
        manager._keep_hidden = host_hooks.get("should_keep_hidden_message")
        return manager

    # -- connection ---------------------------------------------------------- #
    def _connect(self) -> _Connection | None:
        """Resolve home, install, token and the live service, as the Hermes provider does."""
        from jiuwen_memory_entry.local import discovery
        from jiuwen_memory_entry.local.client import ServiceClient
        from jiuwen_memory_entry.local.home import MemoryHome, resolve_home

        config = self._config
        home = (
            MemoryHome(Path(config.memory_home).expanduser())
            if config.memory_home
            else resolve_home()
        )
        install = config.install_id or os.environ.get("JIUWEN_MEMORY_INSTALL", "")
        if not install:
            install = select_install(home.installs_dir, config.install_host)
            if not install:
                return None
        record = _install_record(home.installs_dir / install) or {}
        try:
            token = (home.installs_dir / install / "token").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        entry = discovery.live_discovery(home)
        if entry is None and config.autostart_service:
            entry = discovery.ensure_service(home, timeout=5.0)
        if entry is None:
            return None
        actor = record.get("actor") if isinstance(record.get("actor"), dict) else {}
        project = config.project or str(record.get("project") or "")
        client = ServiceClient(entry, token, timeout=config.request_timeout_seconds)
        return _Connection(client, install, {k: str(v) for k, v in actor.items() if v}, project)

    def _get_connection(self, *, refresh: bool = False) -> _Connection | None:
        with self._connection_lock:
            if refresh:
                self._connection = None
            if self._connection is None:
                connector = self._connector or self._connect
                self._connection = connector()
            return self._connection

    def _drop_connection(self) -> None:
        with self._connection_lock:
            self._connection = None

    def _exchange(
        self, path: str, payload: dict, *, timeout: float | None = None
    ) -> tuple[int, Any]:
        """One HTTP exchange: transport failures raise ``_Failure``, HTTP statuses return.

        Only a refused connection is retried, once, after re-discovery: nothing was
        sent. A request that was sent and timed out is never repeated, because a
        write may already have happened (local service rule).
        """
        from jiuwen_memory_entry.local.client import is_connection_refused
        from jiuwen_memory_entry.local.discovery import ServiceUnavailable

        # Always explicit: the configured budget wins over the client's own default.
        timeout = timeout or self._config.request_timeout_seconds
        for attempt in (0, 1):
            connection = self._get_connection(refresh=attempt == 1)
            if connection is None:
                raise _Failure("not_connected", "no connected install, token or running service")
            try:
                return connection.client.post(path, payload, timeout=timeout)
            except ServiceUnavailable as exc:
                if attempt == 0 and is_connection_refused(exc):
                    continue
                raise _Failure(_transport_failure(exc), type(exc).__name__) from exc
        raise _Failure("unavailable", "connection refused after re-discovery")

    def _hot(
        self,
        endpoint: str,
        path: str,
        payload: Callable[[], dict],
        *,
        timeout: float | None = None,
    ) -> dict:
        """A turn-path call: classify any failure, log it once, re-arm the log on success.

        ``payload`` is built inside the guard, so a missing install or project is
        classified like any other failure.
        """
        try:
            status, body = self._exchange(path, payload(), timeout=timeout)
            failure = _http_failure(status)
            if failure == "auth":
                self._drop_connection()  # a reconnect may have reissued the token file
            if failure:
                raise _Failure(failure, f"HTTP {status}")
            if not isinstance(body, dict):
                raise _Failure("malformed", "the response is not a JSON object")
        except _Failure as exc:
            self._failures.failed(endpoint, exc.failure, exc.detail)
            raise
        except Exception as exc:  # noqa: BLE001 - classified; callers degrade
            self._failures.failed(endpoint, "unexpected", type(exc).__name__)
            raise _Failure("unexpected", type(exc).__name__) from exc
        self._failures.succeeded(endpoint)
        return body

    def _owner_allows(self, user_id: str | None) -> bool:
        owner = self._config.owner_user_id
        return owner == "*" or (user_id or "default") == owner

    def _session(self, thread_id: str | None) -> str:
        return f"{SESSION_PREFIX}:{thread_id}" if thread_id else SESSION_PREFIX

    def _project_field(self) -> dict[str, str]:
        connection = self._get_connection()
        project = connection.project if connection else self._config.project
        return {"project": project} if project else {}

    def _scope(self) -> dict[str, str]:
        """The install's own principal plus project: where ordinary capture lands."""
        connection = self._get_connection()
        if connection is None:
            raise _Failure("not_connected", "no connected install, token or running service")
        if not connection.project:
            raise _Failure("no_project", "the install has no project; set backend_config.project")
        return {**connection.actor, "space": connection.project}

    # -- tier 1: recall ------------------------------------------------------ #
    def get_context(
        self,
        user_id: str | None,
        *,
        agent_name: str | None = None,
        thread_id: str | None = None,
        query: str | None = None,
    ) -> str:
        if not self._owner_allows(user_id) or not (query or "").strip():
            return ""

        def payload() -> dict[str, Any]:
            body: dict[str, Any] = {
                "host_session_id": self._session(thread_id),
                # Deterministic per (session, query): repeated recalls reuse one pending row.
                "turn_id": hashlib.sha256(f"{thread_id}\0{query}".encode()).hexdigest()[:32],
                "prompt": query,
                **self._project_field(),
            }
            if self._config.recall_top_k:
                body["top_k"] = self._config.recall_top_k
            return body

        try:
            body = self._hot(
                "recall", RECALL_PATH, payload, timeout=self._config.recall_timeout_seconds
            )
        except _Failure:
            return ""  # already classified and logged; the turn goes on without memory
        return self._format_view(body.get("view"))

    def _format_view(self, view: Any) -> str:
        items = view.get("items") if isinstance(view, dict) else None
        if not isinstance(items, list):
            text = view.get("text") if isinstance(view, dict) else None
            items = [{"content": text}] if isinstance(text, str) else []
        budget = self._config.max_injection_chars - len(CONTEXT_OPEN) - len(CONTEXT_CLOSE) - 2
        lines: list[str] = []
        used = 0
        for item in items:
            content = item.get("content") if isinstance(item, dict) else None
            if not isinstance(content, str):
                continue  # one malformed item costs only itself
            content = neutralize_markers(content).strip()
            if not content:
                continue
            cost = len(content) + (1 if lines else 0)
            if used + cost > budget:
                break  # drop whole items; never cut one in half
            lines.append(content)
            used += cost
        if not lines:
            return ""
        return f"{CONTEXT_OPEN}\n" + "\n".join(lines) + f"\n{CONTEXT_CLOSE}"

    # -- tier 1: capture ----------------------------------------------------- #
    def add(
        self,
        thread_id: str,
        messages: list[Any],
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        if self._config.capture == "off" or not thread_id or not self._owner_allows(user_id):
            return
        try:
            turns = [
                turn
                for turn in deerflow_turns(thread_id, messages, self._keep_hidden)
                if not self._was_seen(thread_id, turn)
            ]
        except Exception as exc:  # noqa: BLE001 - capture must never break the DeerFlow turn
            self._failures.failed("capture", "unexpected", type(exc).__name__)
            return
        if not turns:
            return
        if self._config.capture == "sync":
            self._capture_turns(thread_id, turns)
            return
        self._ensure_worker()
        try:
            self._queue.put_nowait((thread_id, turns))
        except queue.Full:
            self._failures.failed("capture", "queue_full", f"dropped {len(turns)} turn(s)")

    def _seen_key(self, thread_id: str, turn: Turn) -> str:
        return hashlib.sha256(f"{thread_id}\0{turn.turn_id}\0{turn.answer}".encode()).hexdigest()

    def _was_seen(self, thread_id: str, turn: Turn) -> bool:
        with self._seen_lock:
            return self._seen_key(thread_id, turn) in self._seen

    def _mark_seen(self, thread_id: str, turn: Turn) -> None:
        with self._seen_lock:
            self._seen[self._seen_key(thread_id, turn)] = True
            while len(self._seen) > _SEEN_TURNS_MAX:
                self._seen.popitem(last=False)

    def _capture_turns(self, thread_id: str, turns: list[Turn]) -> None:
        for turn in turns:
            try:
                outcome = self._capture_turn(thread_id, turn)
            except _Failure as exc:
                outcome = exc.failure  # already classified and logged
            except Exception as exc:  # noqa: BLE001 - capture must never break the DeerFlow turn
                self._failures.failed("capture", "unexpected", type(exc).__name__)
                continue
            if outcome in _TERMINAL_CAPTURE:
                self._mark_seen(thread_id, turn)

    def _capture_turn(self, thread_id: str, turn: Turn) -> str:
        """Register the turn with a recall, then capture it under the same key.

        The service writes a turn only when a recall left a pending row for the
        same (session, turn). DeerFlow's injection path does not pass the thread
        id, so the recall that injected context cannot be paired with this write;
        the adapter repeats it here with ``top_k=1``. A failed registering recall
        wrote nothing, so the turn is offered again on the next ``add``.
        """

        def base() -> dict[str, Any]:
            return {
                "host_session_id": self._session(thread_id),
                "turn_id": turn.turn_id,
                **self._project_field(),
            }

        try:
            self._hot(
                "recall",
                RECALL_PATH,
                lambda: {**base(), "prompt": turn.prompt, "top_k": 1},
                timeout=self._config.recall_timeout_seconds,
            )
        except _Failure as exc:
            return f"recall_{exc.failure}"
        body = self._hot(
            "capture",
            CAPTURE_PATH,
            lambda: {**base(), "prompt": turn.prompt, "answer": turn.answer},
        )
        return str(body.get("status") or "")

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stopping.clear()
            self._worker = threading.Thread(
                target=self._drain_forever, name="jiuwen-memory-capture", daemon=True
            )
            self._worker.start()

    def _drain_forever(self) -> None:
        while not self._stopping.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._capture_turns(*item)
            finally:
                self._queue.task_done()

    def shutdown_flush(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for queued captures to finish."""
        if self._queue.unfinished_tasks == 0:
            return True
        done = threading.Event()

        def wait() -> None:
            self._queue.join()
            done.set()

        threading.Thread(target=wait, daemon=True).start()
        return done.wait(timeout)

    def close(self) -> None:
        self._stopping.set()
        worker = self._worker
        if worker is not None:
            worker.join(timeout=2.0)

    # -- tier 2: search ------------------------------------------------------ #
    def search(
        self,
        query: str,
        top_k: int = 5,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self._owner_allows(user_id) or not (query or "").strip():
            return []
        filters: dict[str, Any] = dict(_CREDENTIAL_FILTER)
        if category:
            filters[f"user_metadata.{CATEGORY_KEY}"] = {"eq": category}
        try:
            body = self._hot(
                "search",
                "/v1/search",
                lambda: {
                    "query": query,
                    "context": {"scope": self._scope()},
                    "top_k": top_k,
                    "filters": filters,
                },
                timeout=self._config.recall_timeout_seconds,
            )
        except _Failure:
            return []
        items = body.get("items")
        results = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            try:
                fact = self._fact(item)
            except Exception:  # noqa: BLE001 - one malformed hit costs only itself
                continue
            fact["score"] = item.get("score")
            results.append(fact)
        return results[:top_k]

    # -- tier 2/3: management ------------------------------------------------ #
    def _call(self, verb: str, payload: dict) -> Any:
        """A management call: failures raise, so the Gateway reports them."""
        status, body = self._exchange(f"/v1/{verb}", payload)
        if status == 404:
            raise KeyError(payload.get("unit_id") or verb)
        if status in (401, 403):
            self._drop_connection()
        if status != 200:
            detail = body.get("error") if isinstance(body, dict) else ""
            raise JiuwenServiceError(f"jiuwen memory: {verb} failed: HTTP {status} {detail}")
        return body

    @staticmethod
    def _fact(unit: dict) -> dict[str, Any]:
        """One openJiuwen memory unit in DeerFlow's ``Fact`` shape."""
        user_meta = unit.get("user_metadata") if isinstance(unit.get("user_metadata"), dict) else {}
        system_meta = (
            unit.get("system_metadata") if isinstance(unit.get("system_metadata"), dict) else {}
        )
        temporal = unit.get("temporal") if isinstance(unit.get("temporal"), dict) else {}
        content = unit.get("content")
        if not isinstance(content, str):
            segments = unit.get("segments") if isinstance(unit.get("segments"), list) else []
            content = "\n".join(str(s.get("content", "")) for s in segments if isinstance(s, dict))
        try:
            confidence = float(user_meta.get(CONFIDENCE_KEY, 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        created = (
            temporal.get("t_message") or temporal.get("t_ingest") or temporal.get("t_valid") or ""
        )
        return {
            "id": str(unit.get("unit_id") or unit.get("id") or ""),
            "content": content,
            "category": str(user_meta.get(CATEGORY_KEY) or "context"),
            "confidence": min(max(confidence, 0.0), 1.0),
            "createdAt": str(created or ""),
            "source": str(system_meta.get("source_app") or "jiuwen-memory"),
            "status": str(unit.get("lifecycle") or "") or None,
        }

    def _document(self, facts: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "version": "1.0",
            "lastUpdated": _now_iso(),
            "user": {},
            "history": {},
            "facts": facts,
        }

    def get_memory(
        self, *, user_id: str | None = None, agent_name: str | None = None
    ) -> dict[str, Any]:
        if not self._owner_allows(user_id):
            return self._document([])
        body = self._call("list", {"scope": self._scope(), "limit": self._config.list_limit})
        items = body.get("items") if isinstance(body, dict) else body
        # ``list`` also returns forgotten/archived units; DeerFlow shows live facts only.
        live = [
            unit
            for unit in items or []
            if isinstance(unit, dict) and unit.get("lifecycle", "active") in _LIVE
        ]
        facts = []
        for unit in live:
            try:
                facts.append(self._fact(unit))
            except Exception:  # noqa: BLE001 - one malformed unit costs only itself
                continue
        return self._document(facts)

    def reload_memory(
        self, *, user_id: str | None = None, agent_name: str | None = None
    ) -> dict[str, Any]:
        # Nothing is cached locally; reloading is reading again.
        return self.get_memory(user_id=user_id, agent_name=agent_name)

    def create_fact(
        self,
        content: str,
        category: str = "context",
        confidence: float = 0.5,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        if not self._owner_allows(user_id):
            raise ValueError("user_id")
        if not 0.0 <= float(confidence) <= 1.0:
            raise ValueError("confidence")
        body = self._call(
            "add",
            {
                "content": content,
                "scope": self._scope(),
                "tags": [FACT_TAG],
                "system_metadata": {"source_app": SESSION_PREFIX},
                "user_metadata": {CATEGORY_KEY: category, CONFIDENCE_KEY: float(confidence)},
            },
        )
        units = body.get("result") if isinstance(body, dict) else body
        fact_id = None
        if isinstance(units, list) and units and isinstance(units[0], dict):
            fact_id = str(units[0].get("unit_id") or units[0].get("id") or "") or None
        return self.get_memory(user_id=user_id), fact_id

    def update_fact(
        self,
        fact_id: str,
        content: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if not self._owner_allows(user_id):
            raise KeyError(fact_id)
        if confidence is not None and not 0.0 <= float(confidence) <= 1.0:
            raise ValueError("confidence")
        patch: dict[str, Any] = {"mode": self._config.update_mode}
        if content is not None:
            patch["content"] = content
        user_meta: dict[str, Any] = {}
        if category is not None:
            user_meta[CATEGORY_KEY] = category
        if confidence is not None:
            user_meta[CONFIDENCE_KEY] = float(confidence)
        if user_meta:
            patch["user_metadata"] = user_meta
        self._call("update", {"unit_id": fact_id, "scope": self._scope(), "patch": patch})
        return self.get_memory(user_id=user_id)

    def delete_fact(
        self,
        fact_id: str,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if not self._owner_allows(user_id):
            raise KeyError(fact_id)
        body = self._call(
            "delete",
            {
                "selector": {
                    "unit_ids": [fact_id],
                    "scope": self._scope(),
                    "mode": self._config.delete_mode,
                }
            },
        )
        deleted = body.get("result") if isinstance(body, dict) else body
        if isinstance(deleted, list) and fact_id not in deleted:
            raise KeyError(fact_id)
        return self.get_memory(user_id=user_id)

    # clear_memory / import_memory / export_memory / delete_memory keep the
    # base NotImplementedError: a scope-wide forget or a replacing import has
    # no agreed mapping yet (see the design notes).

    # -- async: keep blocking HTTP off the event loop ------------------------ #
    async def aadd(
        self,
        thread_id: str,
        messages: list[Any],
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            self.add, thread_id, messages, agent_name=agent_name, user_id=user_id, trace_id=trace_id
        )

    async def aget_context(
        self,
        user_id: str | None,
        *,
        agent_name: str | None = None,
        thread_id: str | None = None,
        query: str | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self.get_context, user_id, agent_name=agent_name, thread_id=thread_id, query=query
        )

    async def asearch(
        self,
        query: str,
        top_k: int = 5,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self.search, query, top_k, user_id=user_id, agent_name=agent_name, category=category
        )
