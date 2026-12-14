# DeerFlow memory backend (prototype)

`JiuwenMemoryManager` is a DeerFlow `MemoryManager` that stores DeerFlow's long-term
memory in the local jiuwen-memory service. DeerFlow loads it through its dotted
`memory.manager_class`; no DeerFlow code changes are needed.

- Before each turn DeerFlow calls `get_context`, which posts the turn's query to
  `/local/hook/recall` and returns the items wrapped in `<agent-memory-context>`.
- After each run DeerFlow calls `add` with the thread. The backend pairs each visible
  user message with the final answer that followed it, and for each new pair posts
  `/local/hook/recall` then `/local/hook/capture` under the same session and turn id.
  The service decides what is written.
- The memory tools and the Settings page use `/v1/search`, `/v1/list`, `/v1/add`,
  `/v1/update` and `/v1/delete` with the install's own token and scope.

Recall and capture failures return an empty context and never raise into the DeerFlow
turn. Management calls raise, so the Gateway reports the failure instead of showing an
empty memory.

## Install

The `deerflow` host is not in the host registry yet, so `jiuwen-memory connect deerflow`
does not exist. The prototype's end-to-end script registers it in-process; see
`proto/e2e/e2e_deerflow_jiuwen.py` in the DeerFlow fork.

1. Install this package into DeerFlow's backend environment, and declare it in
   `backend/packages/harness/pyproject.toml`, because `uv sync` removes undeclared
   packages.
2. Connect an install with ordinary capture: `capture: all`.
3. Set DeerFlow's `config.yaml` and restart the Gateway:

```yaml
memory:
  enabled: true
  manager_class: jiuwen_memory_adapter.deerflow.manager:JiuwenMemoryManager
  backend_config:
    install_id: deerflow-0123456789abcdef   # or leave empty: the only connected deerflow-* install
    owner_user_id: default                  # the DeerFlow user this install serves; "*" = all users
```

Other keys: `memory_home`, `install_host`, `project`, `autostart_service`,
`recall_timeout_seconds`, `recall_top_k`, `max_injection_chars`,
`request_timeout_seconds`, `capture` (`background`/`sync`/`off`),
`capture_queue_size`, `update_mode` (`overwrite`/`supersede`), `delete_mode`
(`forget`/`archive`/`downweight`/`purge`) and `list_limit`. Unknown keys are rejected.

## Capability matrix

| MCP | Auto recall | Auto write | Memory import | Session import | Takeover |
|---|---|---|---|---|---|
| unverified | supported | supported | unsupported | unsupported | unsupported |

The service's watchdog needs the `watchdog` package, which the base install does not
pull in; install it next to the service.
