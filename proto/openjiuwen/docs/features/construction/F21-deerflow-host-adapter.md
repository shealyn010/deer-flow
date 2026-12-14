# DeerFlow 宿主适配（原型）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-14 |
| 状态 | 原型，供 #817 范围讨论；未合入 |
| 影响范围 | jiuwen_memory_adapter/deerflow/{__init__,manager}.py，tests/unit/jiuwen_memory_adapter/deerflow/ |
| 测试基线 | 适配器单测：本仓环境 68 passed、1 skipped（真实 DeerFlow 契约用例跳过）；同时装有 DeerFlow 的环境 69 passed。`tests/unit` 全量 11506 passed, 30 skipped（337 s，exit 0）。本机服务端到端 21 项检查全部通过（本地离线模型配置，见「验证」）。逐处去掉防护的 16 个变异全部被测试抓住 |
| Refs | #817（需求 1） |

## 背景

#817 需求 1 要求为主流 Agent 宿主补充适配器，并附安装文档、可用的召回与写入、能力矩阵和集成测试。
DeerFlow 的长期记忆是可插拔后端：`memory.manager_class` 既接受内置目录名，也接受 `pkg.mod:Cls`
形式的点分路径，后端实现 `MemoryManager` 契约即可，DeerFlow 核心不需要改动。因此 DeerFlow 适配
是一个 `MemoryManager` 子类，而不是写宿主 hook 配置。

## 决策

### D1：以 DeerFlow 记忆后端的形态接入，而不是 MCP 或 hook

DeerFlow 每轮注入前调用 `get_context`，每次运行结束调用 `add`，压缩前调用 `add_nowait`。
这三处正好对应本机服务的 recall 与 capture。用后端形态接入后，召回和写入都是自动的，
不依赖模型主动调用工具。

### D2：召回与写入走 hook 端点，管理调用走 `/v1`

- `get_context` → `/local/hook/recall`：沿用服务的 2 秒超时、16 KiB 预算、凭据过滤和作用域合并。
- `add` → 每轮 `/local/hook/recall`（`top_k=1`）+ `/local/hook/capture`，两次调用使用同一
  `(host_session_id, turn_id)`。capture 只写 recall 登记过的轮次，而 DeerFlow 注入路径不传线程 ID，
  注入时的那次 recall 与这次写入无法配对，所以写入前再登记一次。
- `search` / `get_memory` / `create_fact` / `update_fact` / `delete_fact` → `/v1/search`、`list`、`add`、
  `update`、`delete`，作用域为安装主体 + 项目，也就是 capture 落点。

### D3：一次安装服务一个 DeerFlow 用户

安装令牌只带一个主体。DeerFlow 是多用户服务，`owner_user_id`（默认 `default`，即 DeerFlow
未开认证时的用户）之外的用户在任何远端调用前被拒绝。`"*"` 显式声明所有用户共享一份记忆。

### D4：故障语义分两类

召回、写入、检索失败时返回空结果，不打断宿主回合。管理调用失败则抛错，由 Gateway 返回错误，
否则设置页会把服务故障显示成“记忆为空”。

### D5：事实 CRUD 的版本语义

`update_fact` 默认 `overwrite`，保持 ID 稳定，这是 DeerFlow 记忆工具“按 ID 修改”的前提。
可配置为 `supersede`，保留版本链，但 ID 会变。`delete_fact` 默认 `forget`，非破坏式且可审计；
`get_memory` 只列 `active` 单元。

## 拒绝的方案

- **在 `get_context` 里改用 `/v1/search`**：可以避免登记待写记录，但会绕开 hooks.py 中的预算、凭据过滤
  和作用域合并，这些判定应只在服务侧维护。
- **只在 `add` 时写最后一轮**：压缩前的 `add_nowait` 会交来更早的轮次，只写最后一轮会丢失这些内容。
  改为逐轮配对，已提交的轮次在进程内跳过，跨进程由服务的回答摘要判重。
- **把 DeerFlow 用户映射成空间**：安装策略限定可用项目，逐用户建空间需要服务侧授权变更，超出适配器的职责。

## 能力矩阵（拟议 `CAPABILITIES["deerflow"]`）

| MCP | 自动召回 | 自动写入 | 记忆导入 | 会话导入 | 接管自带记忆 |
|---|---|---|---|---|---|
| unverified | supported | supported | unsupported | unsupported | unsupported |

- MCP：DeerFlow 可通过 `extensions_config.json` 配置 MCP 服务器，本原型未验证连续性 MCP 桥。
- 记忆导入：DeerMem 的每条事实是一个 Markdown 文件，可以写同步读取器，本原型未实现。
- 接管：切换 `manager_class` 本身就替换了 DeerMem，但 TakeoverWriter 需要改写 DeerFlow 的
  `config.yaml`，该文件由运维方控制，需与 DeerFlow 维护者确认。

## 验证

- 单测（`tests/unit/jiuwen_memory_adapter/deerflow/`）使用回环 HTTP 服务记录请求，并通过真实 `ServiceClient` 收发，
  覆盖召回与写入映射、失败返回空、标记中和、预算、用户拒绝、轮次配对与判重、后台队列排空、事实 CRUD 映射、配置校验，
  以及真实 DeerFlow 契约下的类解析和 `tool` 模式。
- 端到端：在本机启动真实服务，配置与 `test_local_onboarding.py` 的本地离线覆盖相同（echo LLM、hashing 向量、
  keyword 抽取）。在进程内登记 `deerflow` 宿主并以 `write_host_config=False` 接入，再经 DeerFlow 的真实工厂、
  `MemoryMiddleware` 与注入函数跑通写入、召回、检索、事实 CRUD 和服务停止后的降级。没有用真实 LLM，
  因此抽取质量未验证。

## 已知遗留

- 宿主注册表没有 `deerflow` 条目，`jiuwen-memory connect deerflow` 尚不可用；需要确定 DeerFlow 的 MCP 写入器写什么。
- `get_context` 的 recall 在 `capture: all` 时会登记一条不会被 capture 的待写记录，按 `turn_id` 去重，保留期后过期。
  若服务提供“只召回不登记”的选项，可以消除这条记录。
- `clear_memory` / `import_memory` 未映射：按作用域批量遗忘、替换式导入的语义需要先确认。
- 服务默认开启文档 watchdog，但 `watchdog` 只在 dev/deploy extras 中；仅装基础包时服务启动失败（本原型环境中观察到）。
- 需同步更新 `features/README.md` 目录页。
