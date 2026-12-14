# DeerFlow × openJiuwen AgentMemory：长期记忆后端原型设计说明

> 状态：原型，仅存在于本 fork 的 `proto/jiuwen-memory-backend` 分支。未向任何上游提交 PR、issue 或评论。
> 文中所有数字都来自本环境中实际执行的命令。没有执行的项目明确标为「未运行」或「未验证」。

## 0. 基线与版本

| 仓库 | 提交 | 说明 |
|---|---|---|
| bytedance/deer-flow `main` | `ae80d6ad734a62b16a060129d7a9ad635390a698` | 本分支的基点；DeerFlow 核心代码未做任何修改 |
| openJiuwen-ai/agent-memory | `4455e918216da24173f9b88f05a33a5b13d17fc6`（2026-12-14） | 适配器在此提交之上开发，副本放在 `proto/openjiuwen/` |

运行环境：Linux，Python 3.12。

- openJiuwen 虚拟环境：`pip install -e ".[dev]"`。
- DeerFlow 虚拟环境：`uv sync`。
- 交叉环境 `/home/user/venv-cross` 同时装有两者：先对 DeerFlow 执行 `uv sync`，再执行 `uv pip install -e agent-memory`，并补装 `watchdog`（见 §6 观察 1）。

## 1. 根因与动机（Root Cause / Motivation）

- **openJiuwen 侧**：#817 需求 1 要求为主流 Agent 宿主补齐适配器，内容包括安装文档、可用的召回与写入、能力矩阵和集成测试。宿主注册表 `jiuwen_memory_entry/local/hosts/registry.py` 中目前没有 DeerFlow。
- **DeerFlow 侧**：长期记忆本身是可插拔的。`memory.manager_class` 接受点分路径 `pkg.mod:Cls`（`_resolve_manager_class`）。树内只有 DeerMem、mem0、openviking、honcho、noop 五种后端，其中只有 DeerMem 支持事实 CRUD，其余后端在 Gateway 上返回 501。
- **结论**：两边的契约正好互补，DeerFlow 核心不需要任何改动。
  - DeerFlow 每轮注入前调用 `get_context`，对应 openJiuwen 的 `/local/hook/recall`。
  - 每次运行结束调用 `add`，压缩前调用 `add_nowait`，二者都对应 `/local/hook/capture`。
  - 记忆工具和设置页的管理操作对应 `/v1/<verb>`。
  - 因此原型的形态是 openJiuwen 仓库里的一个 `MemoryManager` 子类，按 DeerFlow 规则作为树外后端加载。

## 2. 方法映射表

DeerFlow 契约以上游 `main` 的 `backend/packages/harness/deerflow/agents/memory/manager.py` 为准。openJiuwen 端点以 `jiuwen_memory_entry/local` 为准。

| DeerFlow `MemoryManager` | 调用方（DeerFlow） | openJiuwen 端点 | 适配器行为 |
|---|---|---|---|
| `get_context(user_id, *, agent_name, thread_id, query)` | `DynamicContextMiddleware` → `prompt._get_memory_context`（**不传 thread_id**） | `POST /local/hook/recall` | 检查 owner；query 为空时不调用。`host_session_id="deerflow[:<thread>]"`，`turn_id=sha256(thread\0query)`。条目经标记中和后，在预算内按整条保留，外层套上 `<agent-memory-context>`。任何失败都返回 `""` |
| `add(thread_id, messages, *, agent_name, user_id, trace_id)` | `MemoryMiddleware.after_agent` | 每轮先 `recall(top_k=1)` 登记，再 `capture` | 逐轮配对：可见的用户消息配上其后最后一条最终回答。已有终态结果的轮次在进程内跳过。默认放后台队列；失败不抛 |
| `add_nowait(...)` | `summarization_hook.memory_flush_hook` | 同上 | 沿用默认实现，委托给 `add`（后台队列本身不阻塞） |
| `search(query, *, user_id, agent_name, category, limit)` | `memory_search` 工具 | `POST /v1/search` | 作用域为安装主体加项目，过滤凭据，可按 `user_metadata.deerflow_category` 过滤。每条结果单独隔离，失败返回 `[]` |
| `get_memory` / `reload_memory` | Gateway `GET /api/memory` | `POST /v1/list` | 只列 `lifecycle ∈ {active, ""}` 的单元，转换成 DeerMem 形状（`facts[]`）。失败抛 `OSError`，Gateway 返回 500 |
| `create_fact` | Gateway、记忆工具 | `POST /v1/add` | 加 tag `deerflow_fact`；category 和 confidence 写入 `user_metadata`；confidence 越界时抛 `ValueError` |
| `update_fact` | 同上 | `POST /v1/update` | 默认 `overwrite`（ID 不变），可配置为 `supersede`。404 时抛 `KeyError` |
| `delete_fact` | 同上 | `POST /v1/delete`（`mode=forget`，可配置） | 返回列表中没有该 ID 时抛 `KeyError` |
| `clear_memory` / `import_memory` / `export_memory` / `delete_memory` | Gateway | —— | 继承默认实现，抛 `NotImplementedError`，Gateway 返回 501（语义见 §5） |
| `shutdown_flush(timeout)` / `close()` | Gateway 关停 | —— | 排空后台写入队列 |
| `aadd` / `aget_context` / `asearch` | 异步路径 | —— | 包一层 `asyncio.to_thread` |
| `on_pre_compress` / `on_turn_start` | **DeerFlow 内无调用方** | —— | 不实现。压缩前的真实钩子是 `add_nowait` |
| `warm` / `cancel_by_agent` / `refresh_judge` / `read_failures_are_fatal_for_config` | Gateway | —— | 继承默认实现：无需预热；没有按 agent 缓冲的工作；没有 judge；读失败不致命 |
| ClassVar `supports_search=True` | `_check_invariants`、`mode="tool"` | —— | 与覆写 `search` 一致 |
| ClassVar `requires_passive_writes_in_tool_mode=True` | tool 模式下仍保留 `MemoryMiddleware` 写入 | —— | 写入是会话级的，不依赖模型调用工具 |
| ClassVar `supports_agent_scoped_management=False` | Gateway 按 agent 管理时返回 501 | —— | 一个安装主体对应一个记忆空间，不按 DeerFlow agent 细分 |

## 3. 能力矩阵（openJiuwen 格式，拟议 `CAPABILITIES["deerflow"]`）

| MCP | 自动召回 | 自动写入 | 记忆导入 | 会话导入 | 接管自带记忆 |
|---|---|---|---|---|---|
| unverified | supported | supported | unsupported | unsupported | unsupported |

- **MCP**：DeerFlow 可以在 `extensions_config.json` 中配置 MCP 服务器，但本原型没有验证 openJiuwen 的连续性 MCP 桥。
- **记忆导入**：DeerMem 的每条事实是一个 Markdown 文件，可以写同步读取器，但本原型没有实现。
- **接管**：切换 `manager_class` 本身就替换了 DeerMem。`TakeoverWriter` 则需要改写 DeerFlow 的 `config.yaml`。DeerFlow 规定该文件由运维方控制、Gateway 可写，因此需要先与维护者确认。

拟议的注册表条目（**只写在笔记中，未提交到 openJiuwen**）。端到端脚本在进程内临时登记了同样的条目：

```python
HOSTS["deerflow"] = HostSpec(name="deerflow", ...)   # 不写宿主配置：write_host_config=False
CAPABILITIES["deerflow"] = HostCapabilities(
    mcp="unverified", auto_recall="supported", auto_capture="supported",
    memory_import="unsupported", session_import="unsupported", takeover="unsupported",
)
```

## 4. 设计决策（含被否决的方案）

| # | 决策 | 理由（对应代码） | 被否决的方案及原因 |
|---|---|---|---|
| D1 | 以 DeerFlow 记忆后端的形态接入 | 召回和写入由中间件自动触发，不依赖模型主动调用工具 | **MCP 工具**：召回需要模型主动调用，做不到自动注入。**DeerFlow 扩展插件**：记忆后端本就是独立扩展点，不需要再套一层 |
| D2 | `get_context`/`add` 走 hook 端点，管理调用走 `/v1` | 预算（16 KiB）、凭据过滤、作用域合并、写入判定都只在服务侧维护 | **`get_context` 改用 `/v1/search`**：可以避免登记待写记录，但会绕开服务侧的上述判定 |
| D3 | `add` 写入前先发一次 `recall(top_k=1)` 登记 | capture 只写 recall 登记过的轮次；DeerFlow 注入路径不传 thread_id，注入时那次 recall 和这次写入无法配对 | **在适配器内存里记录注入时的 turn**（Hermes 的 `_turns` 做法）：DeerFlow 的注入与写入可能不在同一进程或同一 manager 实例，状态对不上 |
| D4 | turn_id 无状态、可复现：`sha256(thread\0message_id 或 index\0text)` | 同一线程重发时 ID 稳定，服务按回答摘要幂等 | **自增计数**：重启后重复写入 |
| D5 | 一次安装只服务一个 DeerFlow 用户（`owner_user_id`，默认 `default`；`"*"` 表示共享） | 安装令牌只带一个主体。DeerFlow 记忆 AGENTS.md 规定「在任何远端调用前拒绝其他所有者」 | **把 DeerFlow 用户映射成 openJiuwen 空间**：需要服务侧授权变更，超出适配器职责 |
| D6 | 热路径（召回、写入、检索）失败时返回空结果；管理调用失败时抛错 | 不拖垮宿主回合；设置页不能把服务故障显示成「记忆为空」 | **全部降级为空**：用户会误以为记忆被清空 |
| D7 | 写入默认放后台队列（`capture: background`），由 `shutdown_flush` 排空 | `after_agent` 是同步调用，两次 HTTP 往返不应阻塞回合 | **同步写入**：可配置为 `sync`，单测使用这种模式 |
| D8 | `update_fact` 默认 `overwrite` | DeerFlow 工具按 ID 修改事实，要求 ID 稳定 | **默认 `supersede`**：保留版本链但 ID 会变，DeerFlow 侧随后的 delete 会 404 |
| D9 | `delete_fact` 默认 `forget`，`get_memory` 过滤非 active 单元 | 非破坏式、可审计。端到端测试发现 `/v1/list` 也会返回已遗忘的单元 | **默认 `purge`**：不可恢复 |
| D10 | 不默认 `ensure_service` | 宿主回合里不应拉起进程；`autostart_service` 可显式开启 | **跟随 Hermes 自动拉起** |

### 与 Hermes 模板的偏差（逐条说明）

1. **无状态 turn ID 代替 `_turns` 字典**：见 D3、D4。
2. **owner 门控**：Hermes 是单用户 CLI，DeerFlow 是多用户服务。
3. **管理面走 `/v1`**：Hermes 没有设置页。DeerFlow 的事实 CRUD 是用户可见功能。
4. **不映射 `on_memory_write` 和镜像写**：DeerFlow 没有对应钩子。
5. **额外中和 DeerFlow 的 `<memory>` 标记**：DeerFlow 会在注入结果外再包一层 `<memory>…</memory>`，召回内容中的同名字面量可能提前闭合这一层。
6. **后台写入队列**：见 D7。
7. **默认不自动拉起服务**：见 D10。
8. **日志去重和显式故障分类**：见 §7。

## 5. 哪些能用，哪些不支持或未验证

**已用真实服务端到端验证**（脚本 `proto/e2e/e2e_deerflow_jiuwen.py`）：

- DeerFlow 真实工厂解析点分类名，tool 模式下的被动写入开关正确。
- 真实 `MemoryMiddleware.after_agent` 写入（含 tool_calls、ToolMessage 和隐藏的记忆消息），重发不重复写入。
- `_get_memory_context` 注入格式为 `<memory>\n<agent-memory-context>…`；其他用户得到 `""`。
- search；事实的 create、按分类 search、update（ID 不变）、delete（之后 get_memory 和 search 都看不到）；删除不存在的事实抛 KeyError；trace 可以调用。
- 用 Gateway 的 `MemoryResponse` 校验 `get_memory` 的形状。
- 停掉服务后，召回返回 `""`，写入不抛异常。

**不支持（有意为之）**：

- `clear_memory`：按作用域批量遗忘的语义需要先与 openJiuwen 确认。
- `import_memory` / `export_memory`：需要定义替换式导入的语义。
- `delete_memory`。
- 按 agent 细分的记忆（`supports_agent_scoped_management=False`）。

**未验证（未运行）**：

- 真实 LLM 抽取质量：端到端使用 echo LLM、hashing 向量和 keyword 抽取。
- MCP 桥。
- `trace` 的内容：调用返回 `[]`，未查明原因。
- `with_trajectory`。
- `audit`：安装令牌调用返回 403，属于预期权限，但未用管理令牌验证。
- `jiuwen-memory connect deerflow`：注册表中还没有条目。
- Windows。
- 真实 Gateway 进程加前端。端到端在 Python 进程内调用 DeerFlow 组件，没有起 nginx 和 Gateway。

## 6. 代码改动（文件表）

DeerFlow 仓库：**核心代码零改动**，只新增 `proto/` 目录。

| 路径（本分支） | 对应的 openJiuwen 路径 | 内容 |
|---|---|---|
| `proto/openjiuwen/jiuwen_memory_adapter/deerflow/__init__.py` | 同名 | 只有文档字符串，不导入 manager，保证没装 DeerFlow 时 openJiuwen 仍可导入 |
| `proto/openjiuwen/jiuwen_memory_adapter/deerflow/manager.py` | 同名 | `JiuwenMemoryManager`。对 DeerFlow 只有一处导入 `from deerflow.agents.memory.manager import MemoryManager`；对 openJiuwen 只在方法内延迟导入 `jiuwen_memory_entry.local.*` 客户端 |
| `proto/openjiuwen/jiuwen_memory_adapter/deerflow/README.md` | 同名 | 安装、配置、能力矩阵（英文，与 Hermes README 一致） |
| `proto/openjiuwen/jiuwen_memory_adapter/deerflow/AGENTS.md` | 同名 | 模块地图、行为铁律、与其他子目录的边界（中文） |
| `proto/openjiuwen/tests/unit/jiuwen_memory_adapter/deerflow/{__init__,fixtures,test_deerflow_manager}.py` | 同名 | 回环 HTTP 服务记录请求，经真实 `ServiceClient` 收发；没装 DeerFlow 时用桩契约 |
| `proto/openjiuwen/docs/features/construction/F21-deerflow-host-adapter.md` | 同名 | 特性文档（中文） |
| `proto/e2e/e2e_deerflow_jiuwen.py` | —— | 真实服务加真实 DeerFlow 组件的端到端脚本 |
| `proto/redgreen/guard_removal.py` | —— | 逐个去掉防护再跑测试，作为 RED 证据 |
| `proto/notes/design-zh.md`、`proto/notes/learning-zh.md` | —— | 本文与学习笔记 |

关于导入规则，`deerflow/agents/memory/backends/README.md` 写着「只允许导入 `MemoryManager`」，但树内 mem0、openviking、honcho 都还导入了 `MemoryManagerError` 和 `MemoryReadError`。本原型遵守更严格的写法，只导入 `MemoryManager`，管理错误使用 `OSError` 子类，Gateway 会把它映射为 500。

## 7. 验证（真实命令与数字）

所有命令都在本环境中实际执行过。`manager.py` 最终版本的 sha256 为
`6d257648782d22a03c918763101a4c0cc74e8ada6e0ec2129d6557a9b3ec3700`，与 `proto/openjiuwen/` 中的副本一致。

### 7.1 最终结果（最终代码）

| # | 命令（工作目录） | 结果 |
|---|---|---|
| 1 | `.venv/bin/python -m pytest tests/unit/jiuwen_memory_adapter/deerflow -q -o addopts=""`（openJiuwen，未装 DeerFlow，使用桩契约） | **68 passed, 1 skipped**（跳过的是需要真实 DeerFlow 的用例） |
| 2 | `/home/user/venv-cross/bin/python -m pytest tests/unit/jiuwen_memory_adapter/deerflow -q -o addopts=""`（交叉环境，真实 DeerFlow 契约） | **69 passed** |
| 3 | `.venv/bin/python -m pytest tests/unit/api/test_access_api_boundary.py tests/unit/jiuwen_memory_adapter tests/unit/jiuwen_memory_entry/local -q -o addopts=""`（openJiuwen，含 API 访问边界检查） | **1135 passed, 3 skipped** |
| 4 | `.venv/bin/python -m pytest tests/unit -q -o addopts=""`（openJiuwen 全量单测） | **11506 passed, 30 skipped（337 s，exit 0）** |
| 5 | `cd backend && PYTHONPATH=. /home/user/venv-cross/bin/python -W ignore ../proto/e2e/e2e_deerflow_jiuwen.py`（真实服务加真实 DeerFlow 组件） | **SUMMARY: 21 passed, 0 failed** |
| 6 | `cd backend && .venv/bin/python -m pytest tests -q -k "memory or deermem or mem0 or honcho or openviking"`（DeerFlow 记忆相关套件，`upstream/main` 基点） | **3331 passed, 63 skipped, 45106 deselected**。与改动前的基线完全一致，符合「核心零改动」 |
| 7 | `ruff check` 和 `ruff format --check`，openJiuwen 配置（ruff 0.17.7），检查适配器和测试 | All checks passed；7 files already formatted |
| 8 | `ruff check` 和 `ruff format --check`，DeerFlow 配置（ruff 0.15.12），检查 `proto/` 和适配器 | All checks passed |

**未运行**：DeerFlow 的 `make test` 全量和 `make test-blocking-io`。理由是核心代码零改动，只跑了记忆相关子集（第 6 行）。

### 7.2 RED → GREEN 记录（如实记录，包括失误）

| 阶段 | 结果 | 说明 |
|---|---|---|
| RED 第 1 轮：新增的加固测试对照加固前的代码 | 13 failed, 52 passed, 1 skipped | `test_timed_out_capture_is_not_resent` **空跑通过**：写入沿用 10 秒默认超时，测试中 1 秒的延迟没有触发超时 |
| 修复：每次请求都显式传 timeout | —— | 只改了超时传递 |
| RED 第 2 轮 | **14 failed, 51 passed, 1 skipped** | 失败的是：召回条目隔离（一坏 / 多坏 / 全坏）、消息隔离（一坏 / 多坏）、超时写入不重发、401/403、409 终态、5 个日志去重用例 |
| GREEN（加固后） | **65 passed, 1 skipped** | |
| 第一次去掉防护实验 | 16 处中 **14 处**被抓住，**2 处没有被抓住** | 没抓住的是工具调用过滤和 409 终态，见 7.3 |
| 补两个测试后 GREEN | **68 passed, 1 skipped**（交叉环境 69 passed） | |
| 第二次去掉防护实验 | **16/16 全部被抓住** | 见下表 |

### 7.3 去掉防护实验（`proto/redgreen/guard_removal.py`）

每次对 `manager.py` 做一处文本替换，去掉一处防护，再跑适配器测试，跑完后还原（还原后 sha256 校验 OK）。
第一次实验中有两处防护被去掉后仍然全部通过：

- 「保留带工具调用的 AI 消息」：原有测试数据里每个工具调用后面都跟着最终回答，去掉过滤结果也一样。为此新增 `test_tool_call_intent_is_never_the_captured_answer`，参数化 tool_calls、空调用列表、function_call 三种情况。
- 「409 不再是终态」：被改成 `rejected` 后同样是终态，测试区分不出来。为此在 `test_capture_conflict_is_final` 中增加断言，要求告警里写明故障类为 `conflict`。

第二次实验（最终测试集）的结果：

| guard removed | tests failed | first failing tests |
|---|---|---|
| no marker neutralization | 1 failed, 67 passed, 1 skipped in 29.54s | test_recalled_markers_are_neutralized |
| no owner check | 1 failed, 67 passed, 1 skipped in 29.53s | test_other_deerflow_users_are_rejected_before_any_call |
| tool-call AI messages kept | 3 failed, 65 passed, 1 skipped in 29.50s | test_tool_call_intent_is_never_the_captured_answer[empty-call-list], test_tool_call_intent_is_never_the_captured_answer[function_call], test_tool_call_intent_is_never_the_captured_answer[tool_calls] |
| hidden human messages kept | 2 failed, 66 passed, 1 skipped in 29.47s | test_add_pairs_turns_and_registers_each_before_capture, test_hidden_human_message_kept_only_when_the_host_hook_says_so |
| no seen-turn cache | 3 failed, 65 passed, 1 skipped in 29.69s | test_capture_conflict_is_final, test_resent_thread_is_not_captured_twice, test_timed_out_capture_is_not_resent |
| recall item isolation removed | 3 failed, 65 passed, 1 skipped in 29.51s | test_malformed_recall_items_drop_only_themselves[all-bad], test_malformed_recall_items_drop_only_themselves[one-bad], test_malformed_recall_items_drop_only_themselves[several-bad] |
| message isolation removed | 2 failed, 66 passed, 1 skipped in 29.42s | test_unconvertible_messages_are_skipped_not_the_capture[one-bad], test_unconvertible_messages_are_skipped_not_the_capture[several-bad] |
| injection budget removed | 2 failed, 66 passed, 1 skipped in 29.44s | test_injection_budget_drops_whole_items, test_oversize_recall_is_cut_to_whole_items_within_budget |
| recall fails closed | 13 failed, 55 passed, 1 skipped in 28.46s | test_a_different_failure_class_warns, test_empty_recall_view_shapes_give_empty_context, test_malformed_json_degrades ... |
| timed-out capture re-offered | 1 failed, 67 passed, 1 skipped in 29.66s | test_timed_out_capture_is_not_resent |
| 409 not final | 1 failed, 67 passed, 1 skipped in 29.47s | test_capture_conflict_is_final |
| token not re-read after 401/403 | 2 failed, 66 passed, 1 skipped in 29.42s | test_revoked_token_degrades_and_rereads_the_install[401], test_revoked_token_degrades_and_rereads_the_install[403] |
| timeout retried like a refusal | 2 failed, 66 passed, 1 skipped in 29.80s | test_recall_timeout_returns_empty_without_retry, test_timed_out_capture_is_not_resent |
| no log dedup | 5 failed, 63 passed, 1 skipped in 29.41s | test_a_different_failure_class_warns, test_an_endpoint_failure_survives_other_endpoints_succeeding, test_same_failure_warns_once_then_logs_at_debug ... |
| no re-arm on success | 1 failed, 67 passed, 1 skipped in 29.40s | test_success_rearms_the_warning |
| service states owned per endpoint | 1 failed, 67 passed, 1 skipped in 29.40s | test_service_down_across_endpoints_is_one_state |

### 7.4 没有验证的内容

- 真实 LLM 和真实向量模型下的抽取与召回质量：端到端使用本地离线配置（echo LLM、hashing 向量、keyword 抽取）。
- 真实 Gateway 进程、nginx 和前端：端到端在 Python 进程内直接调用 DeerFlow 组件。
- `jiuwen-memory connect deerflow` 命令：注册表中没有条目，端到端只在进程内临时登记。
- MCP 桥、`trace` 的返回内容（本次为空）、`with_trajectory`、管理令牌下的 `audit`、Windows。
- 上游 PR 8400 和 8613 合入后的实际行为：只做了静态比对。
- openJiuwen 侧与宿主注册表相关的 PR：没有检查，原因见 §9。

## 8. 工程反思（Engineering Reflection）

每一条都对应到具体代码（`manager.py`），并由 §7 的「去掉防护」实验锁定。

- **故障隔离到最小单元**：
  - 召回条目由 `_format_view` 逐条检查，非 dict 或非 str 的条目只丢弃自身。
  - 消息由 `deerflow_turns` 逐条 try/except，读不了的消息跳过，不影响其余轮次配对。
  - 检索结果和 `get_memory` 的单元由 `_fact` 逐条隔离。
  - 测试覆盖了 无条目 / 全好 / 一坏 / 多坏 / 全坏 的矩阵。
- **按故障比例降级**：
  - `_transport_failure` 和 `_http_failure` 把故障分为 unavailable、timeout、malformed、auth（401/403）、conflict（409）、server_error（5xx）、rejected、not_connected、no_project、unexpected 这些类别。
  - 只有连接被拒才重新发现服务并重试一次（`is_connection_refused`）。已发出但超时的请求不重试；超时的写入记为终态，不重发，未知结果由服务端恢复逻辑负责。
  - 401/403 会丢弃连接，下次重新读取 token 文件，本次不立即重试。
  - 409 是终态；5xx 不是写入，下次 `add` 时再提交，服务按摘要幂等。
- **可观测性但不泄露内容**：日志只记录端点、故障类和异常类型名，不记录记忆内容（DeerFlow 记忆 AGENTS.md 的要求）。
- **日志去重**（`_FailureLog`）：
  - 单槽签名 `(failure, owner)`。服务级状态（unavailable、not_connected、auth、no_project）的 owner 记为 `*`，因此服务宕机时 recall、capture、search 一共只告警一次；端点级故障的 owner 是端点本身。
  - 重复故障降为 DEBUG 并标 `[repeat]`，不会被丢弃。
  - 同一 owner 或 `*` 的请求成功后清空槽位，之后再次出现同样故障时重新告警。
  - 没有采用「按签名集合」去重：交替出现的两类故障会被永久静默。
- **向后兼容**：`from_config(**host_hooks)` 吸收未知钩子。`get_context` 签名已经接受 `thread_id`，上游 PR 8400 如果开始传入 thread_id，本适配器不需要改动（见 §9）。配置中的未知键直接拒绝，拼错的键不会被静默忽略。
- **范围控制**：两个仓库都没有修改任何已有文件，没有删除或跳过测试。DeerFlow 侧的贡献只做评估，不实现（见 §10）。
- **超时必须显式传入**：RED 第 1 轮中，`test_timed_out_capture_is_not_resent` 空跑通过了。原因是写入调用沿用了 `ServiceClient` 默认的 10 秒超时，测试中 1 秒的延迟根本没有触发超时。修复办法是每次请求都显式传 timeout。教训是：只有绿灯的测试不能证明它真的覆盖了目标行为，所以才有 §7 的去掉防护实验。

## 9. 与上游的兼容性检查

GitHub API 在本会话只能访问 `shealyn010/deer-flow`，因此改用 git 读取上游公开的 `refs/pull/*`，只读不写。

- **DeerFlow**：
  - **#9173（Synap）是 DeerFlow 的 issue，不是 PR**。这一点来自协作会话的说明。本会话能独立确认的只有一点：`git ls-remote upstream 'refs/pull/*'` 中没有 `refs/pull/9173/*`，与「不是 PR」一致。issue 正文无法通过 API 读取，**内容未核实**。因为它不是 PR，所以不存在可以比对的代码改动。
  - 有 483 个 `refs/pull/*/merge`。merge ref 通常对应未关闭的 PR，但旧 ref 可能残留，所以这里**不能据此断言 PR 仍然开放**。
  - 对这些 ref 计算 `git diff --name-only <merge>^1 <merge>`，其中 23 个触及记忆契约相关路径，6 个触及 `agents/memory/manager.py`：4732、4885、5125、8400、8613、8624。
  - 与本适配器相关的两个：
    - **PR 8400**（最近一次 merge ref 为 2026-12-13）新增 `MemoryContextResult` 和 `get_context_result(..., thread_id=None)`，会把 thread_id 作为关键字传给 `get_context`。本适配器的 `get_context` 已接受 `thread_id`，**兼容**。合入后注入时的 recall 会以 `deerflow:<thread>` 为会话键，能把 §11 遗留 2 中的孤儿待写记录归到线程下。
    - **PR 8613** 新增 `needs_host_model()`（默认 False）和 `refresh_llm()`（默认空操作），本适配器**无需改动**。
  - 其余几个只改动 DeerMem 内部或文档。
  - 以上检查**没有运行**这些 PR 的测试，只是静态比对。
- **openJiuwen**：没有检查宿主注册表相关的 PR。上游仓库不在本会话的 GitHub 范围内，本地克隆也没有拉取 PR ref。建议用户自行运行：`git ls-remote https://github.com/openJiuwen-ai/agent-memory 'refs/pull/*/head'`，或在网页上搜索 `is:pr registry.py hosts`。

## 10. DeerFlow 侧可做的贡献（评估，均未实现）

| 候选 | 规模 | 判断 |
|---|---|---|
| 后端一致性测试套件（conformance kit）：把 `_check_invariants`、owner 拒绝、失败降级、Gateway 错误映射写成可复用的 pytest 套件，供树外后端引用 | 中等，并且涉及公开 API 的决定（放在 `deerflow-extension-api` 还是 harness） | **不实现**，需要先提 Extension proposal。本原型的单测可以作为第一个使用方 |
| 注入路径传 thread_id | 改动小 | **不安全**：mem0 会把 `thread_id` 转成 `run_id` 过滤，召回范围会缩小到当前线程。契约没有定义 thread_id 是过滤条件还是提示，需要先澄清。PR 8400 已经在做这件事 |
| README 导入规则与实际代码漂移 | 很小（文档） | 是真实问题，可以作为文档修正提出，本原型未改 |

## 11. 观察与已知遗留

1. `watchdog` 只在 openJiuwen 的 dev/deploy extras 中，但默认模板开启了 `watch_document: true`。只装基础包时服务启动失败，connect 状态变成 `incomplete`。这是本环境中实际观察到的。
2. 在 `capture: all` 下，`get_context` 的 recall 会登记一条不会被 capture 的待写记录。这条记录按 `turn_id` 去重，保留期后过期。如果服务提供「只召回不登记」的选项，就可以消除它。
3. `/v1/list` 会返回已遗忘的单元，需要调用方按 `lifecycle` 过滤。
4. `/v1/trace` 对有 provenance 的抽取单元也返回 `[]`，原因未查明。
5. DeerFlow 的 `on_pre_compress` 和 `on_turn_start` 在树内没有调用方。所以「openJiuwen 获得压缩前写入」这一收益，实际来自 `add_nowait`。
6. 宿主注册表中没有 `deerflow` 条目；`features/README.md` 目录页需要同步更新。

## 12. 各自得到什么（以代码为据）

- **DeerFlow 得到**：
  - **跨 agent 和跨宿主的共享记忆**：同一安装主体、同一空间下，Claude Code、Hermes 等宿主写入的记忆对 DeerFlow 可见，反之亦然。
  - **治理能力**：forget、archive、downweight、purge 四种删除模式；`supersede` 版本链；服务端统一的凭据过滤和注入预算。
  - **事实 CRUD**：树内只有 DeerMem 支持，mem0、openviking、honcho 返回 501。
  - **检索可追溯**：`trace` 可以调用，但本次返回为空，收益未验证。
  - `audit` 需要管理权限，未验证。
- **openJiuwen 得到**：
  - 一个多用户、服务端形态的新宿主。
  - DeerFlow 压缩前的 `add_nowait` 刷写：上下文被摘要删除前，旧轮次先写入记忆。
  - 被证伪的一点：`on_pre_compress` 在 DeerFlow 中没有调用方，不能当作收益来宣称。

## 13. #817 认领评论草稿（未发布）

> 以下只是草稿，**没有发布**到任何地方。

```
Hi，我想认领 #817 需求 1 中的 DeerFlow 适配器。

DeerFlow 的长期记忆是可插拔后端（`memory.manager_class` 支持 `pkg.mod:Cls`），
因此适配器是一个 `MemoryManager` 子类，DeerFlow 核心不需要改动：
- get_context → /local/hook/recall（服务侧的预算、凭据过滤、作用域合并都保留）
- add / add_nowait → 每轮先 recall 登记，再 capture（同一 session 与 turn）
- search 和事实 CRUD → /v1/search、list、add、update、delete，使用安装令牌的作用域

我在个人 fork 上做了原型：真实服务（本地离线模型配置）加真实 DeerFlow 中间件，
端到端检查全部通过。召回和写入失败时返回空结果、不影响宿主回合；管理调用失败时抛错。

想先确认三点：
1. 注册表条目：DeerFlow 的配置在运维方控制的 config.yaml 中，`connect deerflow`
   是只打印配置片段，还是也写宿主配置？
2. 注入时的 recall 会留下一条不会被 capture 的待写记录。服务是否愿意加一个
   「只召回不登记」的选项？
3. 能力矩阵拟为 MCP unverified，自动召回和自动写入 supported，其余 unsupported，是否认可？

确认后我会按「一个 PR 一个提交」提交 jiuwen_memory_adapter/deerflow/、
单测和 docs/features/construction/F21 特性文档。
```
