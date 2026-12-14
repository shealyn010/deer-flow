"""End-to-end: DeerFlow's real memory path against a real local jiuwen-memory service.

Run in a venv that has both deerflow-harness and JiuwenMemory installed (see
proto/notes/design-zh.md for the exact commands). No external model is used:
the service config is the same local-only override openJiuwen's own
integration test applies (echo LLM, hashing embedder, keyword extractor).

The ``deerflow`` host is registered in-process only, because the openJiuwen
host registry has no DeerFlow entry yet; ``connect`` runs with
``write_host_config=False`` so no host file is written.

Prints one line per check and exits non-zero on the first failed check.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import yaml
from jiuwen_memory_entry.local import discovery as service_discovery
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hosts import CAPABILITIES, HostCapabilities, registry
from jiuwen_memory_entry.local.install import connect
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

DOTTED = "jiuwen_memory_adapter.deerflow.manager:JiuwenMemoryManager"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(
        f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""),
        flush=True,
    )
    if not ok:
        raise SystemExit(1)


def local_only(path: Path) -> None:
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    api = settings["memory_api"]
    api["tokenizer"] = {"default": {"target": "whitespace"}}
    api["llm"] = {"default": "echo"}
    api["embedder"] = {
        "default": {
            "target": "hashing",
            "params": {"tokenizer": "default", "embedder_dim": 64},
        }
    }
    api["extractor"] = {"default": {"target": "keyword", "params": {"tokenizer": "default"}}}
    api["reranker"] = {"default": {"target": "overlap", "params": {"tokenizer": "default"}}}
    path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")


def register_deerflow_host(root: Path) -> None:
    def no_host_writer():
        raise RuntimeError("the prototype writes no DeerFlow host configuration")

    CAPABILITIES["deerflow"] = HostCapabilities(
        "unverified",
        "supported",
        "supported",
        "unsupported",
        "unsupported",
        takeover="unsupported",
    )
    registry.HOSTS["deerflow"] = registry.HostSpec(
        "deerflow",
        CAPABILITIES["deerflow"],
        no_host_writer,
        instance=lambda **_kwargs: {"config_root": str(root / "deerflow")},
    )


def stop_service(home: MemoryHome) -> None:
    entry = service_discovery.read_discovery(home)
    if entry is None:
        return
    try:
        os.kill(entry.pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and service_discovery.read_discovery(home):
        time.sleep(0.1)


def main() -> int:
    from app.gateway.routers.memory import MemoryResponse
    from deerflow.agents.lead_agent.prompt import _get_memory_context
    from deerflow.agents.memory.manager import (
        _resolve_manager_class,
        backend_requires_passive_writes_in_tool_mode,
        get_memory_manager,
        reset_memory_manager,
    )
    from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware
    from deerflow.config.memory_config import MemoryConfig, set_memory_config

    root = Path(tempfile.mkdtemp(prefix="jw-deerflow-e2e-"))
    home = MemoryHome(root / "home")
    init_home(
        home,
        document_root=root / "docs",
        model=ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m"),
    )
    local_only(home.service_config)
    register_deerflow_host(root)
    try:
        result = connect(
            home,
            "deerflow",
            capture="all",
            hooks=False,
            confirm=lambda _text: True,
            write_host_config=False,
        )
        check(
            "openJiuwen connect creates a deerflow install",
            result.state == "complete",
            f"{result.install_id} state={result.state} {getattr(result, 'message', '')}",
        )

        cls = _resolve_manager_class(DOTTED)
        check(
            "DeerFlow resolves the dotted manager_class",
            cls.__name__ == "JiuwenMemoryManager",
        )
        check(
            "tool mode keeps passive writes",
            backend_requires_passive_writes_in_tool_mode(DOTTED) is True,
        )

        backend_config = {
            "memory_home": str(home.root),
            "install_id": result.install_id,
            "capture": "sync",
        }
        set_memory_config(
            MemoryConfig(
                enabled=True,
                injection_enabled=True,
                manager_class=DOTTED,
                backend_config=backend_config,
            )
        )
        reset_memory_manager()
        manager = get_memory_manager()
        check(
            "DeerFlow factory builds the backend (invariants pass)",
            type(manager).__name__ == "JiuwenMemoryManager",
        )

        thread_id = "thread-e2e-1"
        messages = [
            HumanMessage(
                content="Remember this: my favourite database is PostgreSQL.",
                id="m1__user",
            ),
            HumanMessage(
                content="<agent-memory-context>old</agent-memory-context>",
                id="m1__memory",
                additional_kwargs={"hide_from_ui": True},
            ),
            AIMessage(
                content="",
                id="a1",
                tool_calls=[{"name": "noop", "args": {}, "id": "call1"}],
            ),
            ToolMessage(content="tool output must not be stored", tool_call_id="call1", id="t1"),
            AIMessage(content="Noted: your favourite database is PostgreSQL.", id="a2"),
        ]
        runtime = SimpleNamespace(context={"thread_id": thread_id, "user_id": "default"})
        middleware = MemoryMiddleware(memory_config=MemoryConfig(enabled=True, manager_class=DOTTED, backend_config=backend_config))
        middleware.after_agent({"messages": messages}, runtime)
        check("MemoryMiddleware.after_agent -> add() returned without error", True)

        doc = manager.get_memory(user_id="default")
        contents = [fact["content"] for fact in doc["facts"]]
        check(
            "captured turn is listed in DeerMem shape",
            any("PostgreSQL" in text for text in contents),
            json.dumps(contents, ensure_ascii=False),
        )
        check(
            "tool output and hidden memory block were not captured",
            not any("tool output" in t or "agent-memory-context" in t for t in contents),
        )
        MemoryResponse(**doc)
        check("get_memory validates as Gateway MemoryResponse", True)

        before = len(doc["facts"])
        middleware.after_agent({"messages": messages}, runtime)
        check(
            "re-sending the same thread writes nothing new",
            len(manager.get_memory(user_id="default")["facts"]) == before,
        )

        block = _get_memory_context(None, user_id="default", query="favourite database PostgreSQL")
        check(
            "DeerFlow injection path returns <memory><agent-memory-context>...",
            block.startswith("<memory>\n<agent-memory-context>") and "PostgreSQL" in block,
            block.replace("\n", " | ")[:200],
        )
        check(
            "foreign DeerFlow user gets no memory",
            _get_memory_context(None, user_id="someone-else", query="PostgreSQL") == "",
        )

        hits = manager.search("PostgreSQL", top_k=3, user_id="default")
        check(
            "search returns ranked facts",
            bool(hits) and "PostgreSQL" in hits[0]["content"],
            json.dumps(hits[:1], ensure_ascii=False)[:200],
        )

        doc, fact_id = manager.create_fact(
            "The user prefers dark mode.",
            category="preference",
            confidence=0.9,
            user_id="default",
        )
        MemoryResponse(**doc)
        check(
            "create_fact returns (document, id)",
            bool(fact_id) and any(f["id"] == fact_id for f in doc["facts"]),
        )
        cat = manager.search("dark mode", top_k=5, user_id="default", category="preference")
        check(
            "category search filters on the stored category",
            bool(cat) and all(h["category"] == "preference" for h in cat),
        )
        doc = manager.update_fact(
            fact_id,
            content="The user prefers light mode.",
            confidence=0.6,
            user_id="default",
        )
        updated = next(f for f in doc["facts"] if f["id"] == fact_id)
        check(
            "update_fact overwrites in place (id stable)",
            updated["content"] == "The user prefers light mode." and updated["confidence"] == 0.6 and updated["category"] == "preference",
        )
        doc = manager.delete_fact(fact_id, user_id="default")
        remaining = [f for f in doc["facts"] if f["id"] == fact_id]
        check(
            "delete_fact hides the fact from get_memory",
            not remaining,
            json.dumps(remaining, ensure_ascii=False)[:200],
        )
        after = manager.search("light mode", top_k=5, user_id="default", category="preference")
        check(
            "a forgotten fact is not returned by search",
            all(hit["id"] != fact_id for hit in after),
            json.dumps(after, ensure_ascii=False)[:200],
        )
        trace = manager._call("trace", {"unit_id": hits[0]["id"], "scope": manager._scope()})
        check(
            "trace (lineage) is reachable with the install token",
            isinstance(trace, list),
            json.dumps(trace, ensure_ascii=False)[:160],
        )
        try:
            manager.delete_fact("no-such-id", user_id="default")
            check("delete of a missing id raises KeyError (Gateway 404)", False)
        except KeyError:
            check("delete of a missing id raises KeyError (Gateway 404)", True)

        stop_service(home)
        check(
            "recall with the service stopped degrades to empty context",
            manager.get_context("default", query="PostgreSQL") == "",
        )
        manager.add("thread-e2e-2", messages, user_id="default")
        check("capture with the service stopped does not raise", True)
    finally:
        stop_service(home)
        print("data dir:", root)
    print(f"SUMMARY: {sum(ok for _n, ok, _d in RESULTS)} passed, {sum(not ok for _n, ok, _d in RESULTS)} failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
