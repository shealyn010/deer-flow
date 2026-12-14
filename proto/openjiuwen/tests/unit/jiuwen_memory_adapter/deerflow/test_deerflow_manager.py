"""DeerFlow MemoryManager adapter: method mapping onto the local service over real HTTP."""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.unit.jiuwen_memory_adapter.deerflow.fixtures import (
    Message,
    RecordingService,
    ensure_deerflow_contract,
)

REAL_DEERFLOW = ensure_deerflow_contract()

from jiuwen_memory_adapter.deerflow import manager as adapter  # noqa: E402
from jiuwen_memory_entry.local import capture_filter  # noqa: E402
from jiuwen_memory_entry.local.client import ServiceClient  # noqa: E402
from jiuwen_memory_entry.local.discovery import Discovery  # noqa: E402

pytestmark = pytest.mark.unit

ACTOR = {"org": "local", "agent": "deerflow-abc"}
SCOPE = {**ACTOR, "space": "default"}
RECALL = "/local/hook/recall"
CAPTURE = "/local/hook/capture"


@pytest.fixture
def service():
    server = RecordingService()
    server.routes[RECALL] = (200, {"status": "unbound", "view": {"items": []}})
    server.routes[CAPTURE] = (200, {"status": "committed", "refs": []})
    yield server
    server.close()


def _discovery(port: int) -> Discovery:
    return Discovery(pid=0, port=port, protocol=1, instance_nonce="n", home="", started_at=0.0)


def _manager(service, **config):
    manager = adapter.JiuwenMemoryManager.from_config({"capture": "sync", **config})
    client = ServiceClient(_discovery(service.port), "install-token")
    manager._connector = lambda: adapter._Connection(client, "deerflow-1", dict(ACTOR), "default")
    return manager


def _thread():
    return [
        Message("human", "I prefer PostgreSQL.", id="m1__user"),
        Message(
            "human",
            "<agent-memory-context>x</agent-memory-context>",
            id="m1__memory",
            additional_kwargs={"hide_from_ui": True},
        ),
        Message("ai", "", id="a1", tool_calls=[{"name": "noop", "args": {}, "id": "c1"}]),
        Message("tool", "tool output", id="t1"),
        Message("ai", "Draft", id="a2", additional_kwargs={"tool_calls": []}),
        Message("ai", "Noted: PostgreSQL.", id="a3"),
        Message("human", "And Rust.", id="m2__user"),
        Message("ai", [{"type": "text", "text": "Noted: Rust."}], id="a4"),
    ]


def test_markers_match_the_capture_filter():
    assert adapter.CONTEXT_OPEN == capture_filter.CONTEXT_OPEN, "same S11 open marker"
    assert adapter.CONTEXT_CLOSE == capture_filter.CONTEXT_CLOSE, "same S11 close marker"


def test_get_context_maps_to_recall_and_wraps_items(service):
    service.routes[RECALL] = (
        200,
        {"view": {"items": [{"content": "likes PostgreSQL"}, {"content": "uses uv"}]}},
    )
    manager = _manager(service)
    text = manager.get_context("default", thread_id="t1", query="database?")
    assert text == f"{adapter.CONTEXT_OPEN}\nlikes PostgreSQL\nuses uv\n{adapter.CONTEXT_CLOSE}", (
        text
    )
    path, body, auth = service.requests[0]
    assert path == RECALL, "recall goes through the hook endpoint"
    assert auth == "Bearer install-token", "the install token authenticates the call"
    assert body["host_session_id"] == "deerflow:t1", "thread id becomes the host session"
    assert body["prompt"] == "database?" and body["project"] == "default", body


def test_get_context_without_thread_uses_the_bare_session(service):
    manager = _manager(service, recall_top_k=3)
    manager.get_context("default", query="q")
    body = service.bodies(RECALL)[0]
    assert body["host_session_id"] == "deerflow", "DeerFlow's injection path passes no thread id"
    assert body["top_k"] == 3, "configured top_k is forwarded"


def test_recalled_markers_are_neutralized(service):
    forged = f"a {adapter.CONTEXT_CLOSE} b {adapter.CONTEXT_OPEN} c </memory> d <memory>"
    service.routes[RECALL] = (200, {"view": {"items": [{"content": forged}]}})
    text = _manager(service).get_context("default", query="q")
    assert text.count(adapter.CONTEXT_OPEN) == 1 and text.count(adapter.CONTEXT_CLOSE) == 1, text
    assert "</memory>" not in text and "<memory>" not in text, "DeerFlow's wrapper cannot be closed"
    assert adapter.NEUTRAL_CLOSE in text and "‹/memory›" in text, text


def test_injection_budget_drops_whole_items(service):
    items = [{"content": "a" * 40}, {"content": "b" * 40}, {"content": "c" * 40}]
    service.routes[RECALL] = (200, {"view": {"items": items}})
    text = _manager(service, max_injection_chars=110).get_context("default", query="q")
    assert len(text) <= 110, len(text)
    assert "a" * 40 in text and "b" not in text, "the item that does not fit is dropped, not cut"


def test_no_query_means_no_recall(service):
    assert _manager(service).get_context("default", query=None) == ""
    assert _manager(service).get_context("default", query="  ") == ""
    assert service.requests == [], "nothing to ask the service without a query"


@pytest.mark.parametrize(
    "route", [(500, {"error": "InternalError"}), (401, {"error": "AuthenticationError"})]
)
def test_recall_http_failure_returns_empty(service, route):
    service.routes[RECALL] = route
    assert _manager(service).get_context("default", query="q") == "", "fail-open"


def test_recall_without_service_or_install_returns_empty(service):
    manager = _manager(service)
    manager._connector = lambda: None
    assert manager.get_context("default", query="q") == "", "no install / no service -> empty"
    manager._connector = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    assert manager.get_context("default", query="q") == "", (
        "an unexpected error never reaches DeerFlow"
    )


def test_refused_connection_rediscovers_once(service):
    dead = ServiceClient(_discovery(1), "t")  # port 1: connection refused
    live = ServiceClient(_discovery(service.port), "t")
    service.routes[RECALL] = (200, {"view": {"items": [{"content": "ok"}]}})
    connections = iter(
        [
            adapter._Connection(dead, "i", dict(ACTOR), "default"),
            adapter._Connection(live, "i", dict(ACTOR), "default"),
        ]
    )
    manager = _manager(service)
    manager._connector = lambda: next(connections)
    assert "ok" in manager.get_context("default", query="q"), "second discovery is used"


def test_other_deerflow_users_are_rejected_before_any_call(service):
    manager = _manager(service)
    assert manager.get_context("mallory", query="q") == ""
    manager.add("t1", _thread(), user_id="mallory")
    assert manager.search("q", user_id="mallory") == []
    assert manager.get_memory(user_id="mallory")["facts"] == []
    with pytest.raises(KeyError):
        manager.delete_fact("u1", user_id="mallory")
    assert service.requests == [], "no remote call for a user this install does not serve"


def test_wildcard_owner_serves_every_user(service):
    _manager(service, owner_user_id="*").get_context("anyone", query="q")
    assert service.paths() == [RECALL]


def test_add_pairs_turns_and_registers_each_before_capture(service):
    manager = _manager(service)
    manager.add("t1", _thread(), user_id="default")
    assert service.paths() == [RECALL, CAPTURE, RECALL, CAPTURE], service.paths()
    recalls, captures = service.bodies(RECALL), service.bodies(CAPTURE)
    assert [c["prompt"] for c in captures] == ["I prefer PostgreSQL.", "And Rust."]
    assert [c["answer"] for c in captures] == ["Noted: PostgreSQL.", "Noted: Rust."], (
        "tool-call messages, tool output and hidden memory are never captured"
    )
    for recall, capture in zip(recalls, captures, strict=True):
        assert recall["host_session_id"] == capture["host_session_id"] == "deerflow:t1"
        assert recall["turn_id"] == capture["turn_id"], "capture reuses the recall's turn key"
        assert recall["top_k"] == 1, "the registering recall asks for one item"


def test_turn_ids_are_stable_per_message(service):
    first = adapter.deerflow_turns("t1", _thread())
    again = adapter.deerflow_turns("t1", _thread())
    other = adapter.deerflow_turns("t2", _thread())
    assert [t.turn_id for t in first] == [t.turn_id for t in again], "same thread, same ids"
    assert first[0].turn_id != other[0].turn_id, "the thread is part of the key"


def test_hidden_human_message_kept_only_when_the_host_hook_says_so():
    hidden = [
        Message("human", "clarified", additional_kwargs={"hide_from_ui": True, "answer": 1}),
        Message("ai", "ok"),
    ]
    assert adapter.deerflow_turns("t", hidden) == []
    kept = adapter.deerflow_turns("t", hidden, keep_hidden=lambda extra: "answer" in extra)
    assert [t.prompt for t in kept] == ["clarified"]


def test_resent_thread_is_not_captured_twice(service):
    manager = _manager(service)
    manager.add("t1", _thread(), user_id="default")
    manager.add("t1", _thread(), user_id="default")
    assert len(service.bodies(CAPTURE)) == 2, "committed turns are skipped on resend"


def test_non_terminal_capture_is_retried_on_the_next_add(service):
    service.routes[CAPTURE] = (200, {"status": "unknown"})
    manager = _manager(service)
    manager.add("t1", _thread()[:6], user_id="default")
    manager.add("t1", _thread()[:6], user_id="default")
    assert len(service.bodies(CAPTURE)) == 2, "an unknown outcome is offered again"


def test_capture_failure_never_raises(service):
    service.routes[CAPTURE] = (500, {"error": "InternalError"})
    _manager(service).add("t1", _thread(), user_id="default")
    manager = _manager(service)
    manager._connector = lambda: None
    manager.add("t1", _thread(), user_id="default")


def test_capture_off_and_missing_thread_write_nothing(service):
    _manager(service, capture="off").add("t1", _thread(), user_id="default")
    _manager(service).add("", _thread(), user_id="default")
    assert service.requests == []


def test_background_capture_is_drained_by_shutdown_flush(service):
    manager = _manager(service, capture="background")
    manager.add("t1", _thread(), user_id="default")
    assert manager.shutdown_flush(5.0) is True, "queue drained within the timeout"
    assert len(service.bodies(CAPTURE)) == 2
    manager.close()


def test_async_entry_points_delegate_off_the_loop(service):
    service.routes[RECALL] = (200, {"view": {"items": [{"content": "x"}]}})
    manager = _manager(service)

    async def run():
        await manager.aadd("t1", _thread(), user_id="default")
        return await manager.aget_context("default", query="q"), await manager.asearch(
            "q", user_id="default"
        )

    context, _hits = asyncio.run(run())
    assert "x" in context


def test_search_maps_to_v1_search_with_filters(service):
    service.routes["/v1/search"] = (
        200,
        {
            "items": [
                {
                    "unit_id": "u1",
                    "content": "dark mode",
                    "score": 0.9,
                    "user_metadata": {
                        "deerflow_category": "preference",
                        "deerflow_confidence": 0.8,
                    },
                    "system_metadata": {"source_app": "deerflow"},
                },
            ]
        },
    )
    hits = _manager(service).search("theme", top_k=3, user_id="default", category="preference")
    body = service.bodies("/v1/search")[0]
    assert body["context"] == {"scope": SCOPE} and body["top_k"] == 3, body
    assert body["filters"] == {
        "system_metadata.is_credential": {"ne": "true"},
        "user_metadata.deerflow_category": {"eq": "preference"},
    }, "credentials stay out and the category filters before top_k"
    assert hits == [
        {
            "id": "u1",
            "content": "dark mode",
            "category": "preference",
            "confidence": 0.8,
            "createdAt": "",
            "source": "deerflow",
            "status": None,
            "score": 0.9,
        }
    ]


def test_search_failure_returns_empty(service):
    service.routes["/v1/search"] = (503, {"error": "Reloading"})
    assert _manager(service).search("q", user_id="default") == []


def _unit(uid, content, lifecycle="active", **user_meta):
    return {
        "id": uid,
        "segments": [{"content": content}],
        "lifecycle": lifecycle,
        "temporal": {"t_ingest": "2026-12-01T00:00:00+00:00"},
        "user_metadata": user_meta,
        "system_metadata": {"source_app": "deerflow"},
    }


def test_get_memory_lists_live_units_in_deermem_shape(service):
    service.routes["/v1/list"] = (
        200,
        {
            "items": [
                _unit("u1", "likes tea", deerflow_category="preference"),
                _unit("u2", "gone", lifecycle="forgotten"),
            ],
            "count": 2,
        },
    )
    doc = _manager(service).get_memory(user_id="default")
    assert set(doc) == {"version", "lastUpdated", "user", "history", "facts"}, doc
    assert doc["lastUpdated"], "an empty lastUpdated crashes DeerFlow's date formatter"
    assert [f["id"] for f in doc["facts"]] == ["u1"], "forgotten units are not shown"
    assert doc["facts"][0]["category"] == "preference" and doc["facts"][0]["createdAt"].startswith(
        "2026-12-01"
    )
    assert service.bodies("/v1/list")[0] == {"scope": SCOPE, "limit": 200}


def test_get_memory_failure_is_reported_not_hidden(service):
    service.routes["/v1/list"] = (500, {"error": "InternalError"})
    with pytest.raises(OSError):
        _manager(service).get_memory(user_id="default")


def test_fact_crud_maps_to_v1_add_update_delete(service):
    service.routes["/v1/list"] = (200, {"items": []})
    service.routes["/v1/add"] = (200, [{"id": "u9"}])
    service.routes["/v1/update"] = (200, {"id": "u9"})
    service.routes["/v1/delete"] = lambda body: (
        200,
        body["selector"]["unit_ids"][:1] if body["selector"]["unit_ids"] == ["u9"] else [],
    )
    manager = _manager(service)

    _doc, fact_id = manager.create_fact("prefers dark mode", "preference", 0.9, user_id="default")
    assert fact_id == "u9"
    assert service.bodies("/v1/add")[0] == {
        "content": "prefers dark mode",
        "scope": SCOPE,
        "tags": ["deerflow_fact"],
        "system_metadata": {"source_app": "deerflow"},
        "user_metadata": {"deerflow_category": "preference", "deerflow_confidence": 0.9},
    }

    manager.update_fact("u9", confidence=0.4, user_id="default")
    assert service.bodies("/v1/update")[0] == {
        "unit_id": "u9",
        "scope": SCOPE,
        "patch": {"mode": "overwrite", "user_metadata": {"deerflow_confidence": 0.4}},
    }, "omitted fields are not sent, so the service keeps them"

    manager.delete_fact("u9", user_id="default")
    assert service.bodies("/v1/delete")[0] == {
        "selector": {"unit_ids": ["u9"], "scope": SCOPE, "mode": "forget"}
    }
    with pytest.raises(KeyError):
        manager.delete_fact("missing", user_id="default")


def test_update_of_a_missing_unit_is_a_key_error(service):
    service.routes["/v1/update"] = (404, {"error": "NotFoundError"})
    with pytest.raises(KeyError):
        _manager(service).update_fact("nope", content="x", user_id="default")


def test_invalid_confidence_is_rejected_before_any_call(service):
    with pytest.raises(ValueError, match="confidence"):
        _manager(service).create_fact("x", confidence=1.5, user_id="default")
    assert service.requests == []


def test_unmapped_management_calls_stay_unsupported(service):
    manager = _manager(service)
    for call in (
        lambda: manager.clear_memory(user_id="default"),
        lambda: manager.import_memory({}, user_id="default"),
        lambda: manager.export_memory(user_id="default"),
    ):
        with pytest.raises(NotImplementedError):
            call()


@pytest.mark.parametrize(
    "bad",
    [
        {"unknown_key": 1},
        {"recall_timeout_seconds": 0},
        {"max_injection_chars": -1},
        {"capture": "always"},
        {"delete_mode": "drop"},
        {"owner_user_id": ""},
        {"recall_top_k": -2},
    ],
)
def test_invalid_backend_config_fails_at_construction(bad):
    with pytest.raises(ValueError):
        adapter.JiuwenMemoryManager.from_config(bad)


def test_storage_path_from_the_host_is_accepted():
    manager = adapter.JiuwenMemoryManager.from_config({"storage_path": "/tmp/x"})
    assert manager.supports_search is True and manager.requires_passive_writes_in_tool_mode is True


def test_select_install_needs_exactly_one_connected(tmp_path):
    def install(name, state):
        (tmp_path / name).mkdir()
        (tmp_path / name / "install.json").write_text(
            json.dumps({"state": state}), encoding="utf-8"
        )

    install("deerflow-a", "connected")
    install("deerflow-b", "installing")
    install("hermes-c", "connected")
    assert adapter.select_install(tmp_path, "deerflow") == "deerflow-a"
    install("deerflow-d", "connected")
    assert adapter.select_install(tmp_path, "deerflow") is None, "ambiguous -> nothing"


@pytest.mark.skipif(not REAL_DEERFLOW, reason="DeerFlow harness not installed")
def test_real_deerflow_resolves_the_dotted_class_and_accepts_tool_mode():
    from deerflow.agents.memory.manager import (
        _resolve_manager_class,
        backend_requires_passive_writes_in_tool_mode,
        context_query_kwargs,
    )

    dotted = "jiuwen_memory_adapter.deerflow.manager:JiuwenMemoryManager"
    cls = _resolve_manager_class(dotted)
    assert cls is adapter.JiuwenMemoryManager
    manager = cls.from_config({}, mode="tool")
    assert manager.mode == "tool", "search is implemented, so tool mode passes the invariants"
    assert backend_requires_passive_writes_in_tool_mode(dotted) is True
    assert context_query_kwargs(manager.get_context, "q") == {"query": "q"}, "query hint accepted"


# -- fault isolation: one bad element costs only itself ----------------------- #

GOOD_A = {"content": "likes tea"}
GOOD_B = {"content": "uses uv"}
BAD_ITEMS = [
    "plain string",
    None,
    42,
    {},
    {"content": None},
    {"content": 7},
    {"content": {"nested": "dict"}},
    {"content": ["a", "list"]},
]


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        ([], []),
        ([GOOD_A, GOOD_B], ["likes tea", "uses uv"]),
        ([GOOD_A, BAD_ITEMS[6], GOOD_B], ["likes tea", "uses uv"]),
        (
            [BAD_ITEMS[0], GOOD_A, BAD_ITEMS[2], BAD_ITEMS[5], GOOD_B, BAD_ITEMS[7]],
            ["likes tea", "uses uv"],
        ),
        (list(BAD_ITEMS), []),
    ],
    ids=["no-items", "all-good", "one-bad", "several-bad", "all-bad"],
)
def test_malformed_recall_items_drop_only_themselves(service, items, expected):
    service.routes[RECALL] = (200, {"view": {"items": items}})
    text = _manager(service).get_context("default", query="q")
    if not expected:
        assert text == "", text
        return
    assert text == "\n".join([adapter.CONTEXT_OPEN, *expected, adapter.CONTEXT_CLOSE]), text


class _Exploding:
    """A message whose attributes raise on access."""

    @property
    def type(self):
        raise RuntimeError("unconvertible message")


@pytest.mark.parametrize(
    "bad_count", [0, 1, 3, -1], ids=["none-bad", "one-bad", "several-bad", "all-bad"]
)
def test_unconvertible_messages_are_skipped_not_the_capture(service, bad_count):
    good = _thread()
    if bad_count == -1:
        messages = [_Exploding() for _ in range(4)]
    else:
        messages = [*good[:1], *[_Exploding() for _ in range(bad_count)], *good[1:]]
    _manager(service).add("t1", messages, user_id="default")
    expected = 0 if bad_count == -1 else 2
    assert len(service.bodies(CAPTURE)) == expected, service.paths()


# -- failure classes: each degrades only as far as it must --------------------- #


def test_recall_timeout_returns_empty_without_retry(service):
    import time

    service.routes[RECALL] = lambda _body: (time.sleep(1.0), (200, {"view": {"items": [GOOD_A]}}))[
        1
    ]
    manager = _manager(service, recall_timeout_seconds=0.2)
    started = time.monotonic()
    assert manager.get_context("default", query="q") == ""
    assert time.monotonic() - started < 0.9, "the recall budget bounds the wait"
    assert service.paths() == [RECALL], "a timed-out request is not repeated"


def test_timed_out_capture_is_not_resent(service):
    import time

    service.routes[CAPTURE] = lambda _body: (time.sleep(1.0), (200, {"status": "committed"}))[1]
    manager = _manager(service, request_timeout_seconds=0.2)
    one_turn = _thread()[:6]
    manager.add("t1", one_turn, user_id="default")
    manager.add("t1", one_turn, user_id="default")
    assert len(service.bodies(CAPTURE)) == 1, (
        "the write outcome is unknown after a timeout; the service's recovery owns it"
    )


@pytest.mark.parametrize("status", [401, 403])
def test_revoked_token_degrades_and_rereads_the_install(service, status):
    service.routes[RECALL] = (status, {"error": "AuthenticationError"})
    manager = _manager(service)
    calls = []
    connector = manager._connector
    manager._connector = lambda: (calls.append(1), connector())[1]
    assert manager.get_context("default", query="q") == ""
    assert manager.get_context("default", query="q") == ""
    assert len(calls) == 2, "the token is re-read after a rejection (it may have been reissued)"
    assert len(service.bodies(RECALL)) == 2, "no immediate retry with the rejected token"


def test_capture_conflict_is_final(service, caplog):
    caplog.set_level("DEBUG", logger=LOGGER)
    service.routes[CAPTURE] = (409, {"error": "ConflictError"})
    manager = _manager(service)
    one_turn = _thread()[:6]
    manager.add("t1", one_turn, user_id="default")
    manager.add("t1", one_turn, user_id="default")
    assert len(service.bodies(CAPTURE)) == 1, "the service refuses a second answer for one turn"
    messages = [r.getMessage() for r in _warnings(caplog)]
    assert any("capture degraded: conflict" in m for m in messages), messages


@pytest.mark.parametrize(
    "intent",
    [
        {"tool_calls": [{"name": "search", "args": {}, "id": "c1"}]},
        {"additional_kwargs": {"tool_calls": []}},
        {"additional_kwargs": {"function_call": {"name": "search"}}},
    ],
    ids=["tool_calls", "empty-call-list", "function_call"],
)
def test_tool_call_intent_is_never_the_captured_answer(service, intent):
    service.routes[CAPTURE] = (200, {"status": "committed"})
    manager = _manager(service)
    thread = [
        Message("human", "Find my notes.", id="m1"),
        Message("ai", "Let me search for them.", id="a1", **intent),
        Message("human", "Never mind, I use Rust.", id="m2"),
        Message("ai", "Noted: Rust.", id="a2"),
    ]
    manager.add("t1", thread, user_id="default")
    captured = service.bodies(CAPTURE)
    assert [b["answer"] for b in captured] == ["Noted: Rust."], (
        "a turn ending in intent has no answer"
    )


def test_capture_server_error_is_offered_again(service):
    service.routes[CAPTURE] = (503, {"error": "Reloading"})
    manager = _manager(service)
    one_turn = _thread()[:6]
    manager.add("t1", one_turn, user_id="default")
    manager.add("t1", one_turn, user_id="default")
    assert len(service.bodies(CAPTURE)) == 2, "a 5xx was not a write; the replay is idempotent"


def test_malformed_json_degrades(service):
    service.routes[RECALL] = (200, b"{not json")
    service.routes[CAPTURE] = (200, b"<html>")
    manager = _manager(service)
    assert manager.get_context("default", query="q") == ""
    manager.add("t1", _thread(), user_id="default")


def test_missing_install_or_token_makes_no_request(service):
    manager = _manager(service)
    manager._connector = lambda: None
    assert manager.get_context("default", query="q") == ""
    manager.add("t1", _thread(), user_id="default")
    assert manager.search("q", user_id="default") == []
    assert service.requests == []


def test_missing_token_file_yields_no_connection(tmp_path, monkeypatch):
    install = tmp_path / "installs" / "deerflow-1"
    install.mkdir(parents=True)
    (install / "install.json").write_text('{"state": "connected"}', encoding="utf-8")
    manager = adapter.JiuwenMemoryManager.from_config({"memory_home": str(tmp_path)})
    assert manager._connect() is None, "no token file -> no connection, no service lookup"


# -- log deduplication ---------------------------------------------------------- #

LOGGER = "jiuwen_memory_adapter.deerflow.manager"


def _warnings(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.levelname == "WARNING"]


def _debugs(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.levelname == "DEBUG"]


def test_same_failure_warns_once_then_logs_at_debug(service, caplog):
    caplog.set_level("DEBUG", logger=LOGGER)
    manager = _manager(service)
    manager._connector = lambda: None
    for _ in range(3):
        manager.get_context("default", query="q")
    assert len(_warnings(caplog)) == 1, [r.getMessage() for r in _warnings(caplog)]
    assert len(_debugs(caplog)) >= 2, "repeats are kept at DEBUG, not dropped"


def test_service_down_across_endpoints_is_one_state(service, caplog):
    caplog.set_level("DEBUG", logger=LOGGER)
    manager = _manager(service)
    manager._connector = lambda: None
    for _ in range(3):
        manager.get_context("default", query="q")
        manager.add("t1", _thread(), user_id="default")
        manager.search("q", user_id="default")
    assert len(_warnings(caplog)) == 1, [r.getMessage() for r in _warnings(caplog)]


def test_success_rearms_the_warning(service, caplog):
    caplog.set_level("DEBUG", logger=LOGGER)
    manager = _manager(service)
    connector = manager._connector
    manager._connector = lambda: None
    manager.get_context("default", query="q")
    manager.get_context("default", query="q")
    manager._connector = connector
    manager.get_context("default", query="q")
    manager._connector = lambda: None
    manager._connection = None
    manager.get_context("default", query="q")
    assert len(_warnings(caplog)) == 2, "recovery, then the same failure, warns again"


def test_a_different_failure_class_warns(service, caplog):
    caplog.set_level("DEBUG", logger=LOGGER)
    manager = _manager(service)
    service.routes[RECALL] = (500, {"error": "InternalError"})
    manager.get_context("default", query="q")
    manager.get_context("default", query="q")
    service.routes[RECALL] = (401, {"error": "AuthenticationError"})
    manager.get_context("default", query="q")
    assert len(_warnings(caplog)) == 2, [r.getMessage() for r in _warnings(caplog)]


def test_an_endpoint_failure_survives_other_endpoints_succeeding(service, caplog):
    caplog.set_level("DEBUG", logger=LOGGER)
    service.routes[CAPTURE] = (500, {"error": "InternalError"})
    manager = _manager(service)
    for index in range(3):
        manager.add(f"t{index}", _thread()[:6], user_id="default")
    assert len(_warnings(caplog)) == 1, "the recall that succeeds each turn does not re-arm capture"


# -- edge cases of the fallbacks ------------------------------------------------ #


def test_empty_recall_view_shapes_give_empty_context(service):
    manager = _manager(service)
    for body in ({}, {"view": None}, {"view": {}}, {"view": {"items": None}}, {"view": []}, []):
        service.routes[RECALL] = (200, body)
        assert manager.get_context("default", query="q") == "", body


def test_oversize_recall_is_cut_to_whole_items_within_budget(service):
    items = [{"content": f"{index}:" + "x" * 1500} for index in range(14)]  # ~21 KiB > 16 KiB
    service.routes[RECALL] = (200, {"view": {"items": items}})
    text = _manager(service).get_context("default", query="q")
    assert 0 < len(text) <= 6000, len(text)
    body = text.split("\n")[1:-1]
    assert all(len(line) == len(items[0]["content"]) for line in body), "no item is cut"
    assert [line.split(":")[0] for line in body] == [str(i) for i in range(len(body))], "rank kept"


def test_add_without_thread_id_writes_nothing(service):
    for thread_id in ("", None):
        _manager(service).add(thread_id, _thread(), user_id="default")
    assert service.requests == []


def test_concurrent_threads_keep_their_own_turn_keys(service):
    import threading

    manager = _manager(service)
    threads = [
        threading.Thread(
            target=manager.add, args=(f"thread-{index}", _thread()), kwargs={"user_id": "default"}
        )
        for index in range(8)
    ]
    for worker in threads:
        worker.start()
    for worker in threads:
        worker.join()
    recalls = {(b["host_session_id"], b["turn_id"]) for b in service.bodies(RECALL)}
    captures = service.bodies(CAPTURE)
    assert len(captures) == 16, len(captures)
    for capture in captures:
        key = (capture["host_session_id"], capture["turn_id"])
        assert key in recalls, "every capture follows a recall with the same key"
        thread = capture["host_session_id"].removeprefix("deerflow:")
        expected = {t.turn_id for t in adapter.deerflow_turns(thread, _thread())}
        assert capture["turn_id"] in expected, "turn ids never cross between threads"
