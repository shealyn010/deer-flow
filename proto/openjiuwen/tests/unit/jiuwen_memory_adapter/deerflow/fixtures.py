"""Helpers for the DeerFlow adapter tests: a contract stand-in and a recording service."""

from __future__ import annotations

import json
import sys
import threading
import types
from abc import abstractmethod
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar


def ensure_deerflow_contract() -> bool:
    """Import DeerFlow's ``MemoryManager``; install a minimal stand-in when absent.

    Returns ``True`` when the real contract is installed. The stand-in mirrors the
    parts of the contract the adapter relies on (pydantic model, ``backend_config``
    coercion, the ``supports_search`` invariant and the abstract tier-1 methods).
    """
    try:
        import deerflow.agents.memory.manager  # noqa: F401
    except ImportError:
        pass
    else:
        return True

    from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

    class MemoryManager(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        backend_config: dict[str, Any] = Field(default_factory=dict)
        mode: str = "middleware"
        callbacks: Any = None
        supports_search: ClassVar[bool] = False
        requires_passive_writes_in_tool_mode: ClassVar[bool] = False

        @field_validator("backend_config", mode="before")
        @classmethod
        def _coerce(cls, value):
            return value or {}

        @model_validator(mode="after")
        def _check_invariants(self):
            overridden = type(self).search is not MemoryManager.search
            if type(self).supports_search != overridden:
                raise ValueError("supports_search does not match search()")
            return self

        @abstractmethod
        def add(self, thread_id, messages, *, agent_name=None, user_id=None, trace_id=None):
            raise NotImplementedError

        @abstractmethod
        def get_context(self, user_id, *, agent_name=None, thread_id=None, query=None):
            raise NotImplementedError

        def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
            raise NotImplementedError

        def clear_memory(self, *, user_id=None, agent_name=None):
            raise NotImplementedError

        def import_memory(self, memory_data, *, user_id=None, agent_name=None):
            raise NotImplementedError

        def export_memory(self, *, user_id=None, agent_name=None):
            raise NotImplementedError

        def shutdown_flush(self, timeout):
            return True

    for name in ("deerflow", "deerflow.agents", "deerflow.agents.memory"):
        sys.modules.setdefault(name, types.ModuleType(name))
    module = types.ModuleType("deerflow.agents.memory.manager")
    module.MemoryManager = MemoryManager
    sys.modules["deerflow.agents.memory.manager"] = module
    return False


class Message:
    """Duck-typed LangChain message: the adapter reads only these attributes."""

    def __init__(self, type_, content, *, id=None, additional_kwargs=None, tool_calls=None):
        self.type = type_
        self.content = content
        self.id = id
        self.additional_kwargs = additional_kwargs or {}
        self.tool_calls = tool_calls or []


class RecordingService:
    """Loopback HTTP server that records requests and answers from a route table."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict, str]] = []
        self.routes: dict[str, Any] = {}
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                return None

            def do_POST(self) -> None:  # noqa: N802 - http.server naming
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                recorder.requests.append((self.path, body, self.headers.get("Authorization", "")))
                route = recorder.routes.get(self.path, (404, {"error": "NotFoundError"}))
                status, payload = route(body) if callable(route) else route
                # bytes are sent verbatim, so a test can answer with malformed JSON.
                data = (
                    payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def paths(self) -> list[str]:
        return [path for path, _body, _auth in self.requests]

    def bodies(self, path: str) -> list[dict]:
        return [body for seen, body, _auth in self.requests if seen == path]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
