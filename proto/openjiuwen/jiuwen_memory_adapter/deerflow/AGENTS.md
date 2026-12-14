# DeerFlow adapter

## 模块地图

- `manager.py`：`JiuwenMemoryManager`，DeerFlow `MemoryManager` 的实现；自动召回/写入走本机服务 hook 端点，
  记忆工具与设置页的管理调用走 `/v1/<verb>`。
- `__init__.py`：不导入 `manager`，未安装 DeerFlow 时本包仍可导入。

## 行为铁律

- 只经本机服务 HTTP 读写，不直接访问内核存储；从内核只允许导入 `jiuwen_memory.api`（本模块实际不导入内核）。
- 来自 DeerFlow 的导入只有契约行 `from deerflow.agents.memory.manager import MemoryManager`，
  换宿主只改这一行（DeerFlow 后端可移植性约定）。
- `get_context` / `add` / `search` 失败返回空，不打断 DeerFlow 的回合；管理调用（list/add/update/delete）
  失败抛错，由 Gateway 报告，避免把服务故障显示为“记忆为空”。
- 一次安装是一个主体。`owner_user_id` 之外的 DeerFlow 用户在任何远端调用前被拒绝；`"*"` 才表示多用户共享。
- 写入只经 capture：每轮先 recall（`top_k=1`）登记待写记录，再用同一 `(host_session_id, turn_id)` capture；
  `turn_id` 由线程 ID 与用户消息 ID 推导，重复提交由服务按回答摘要判重。
- 带工具调用痕迹的 AI 消息（含空调用列表）与 `hide_from_ui` 的用户消息不进入 capture，宿主钩子
  `should_keep_hidden_message` 放行的除外。
- 注入文本包在 `<agent-memory-context>` 中，并中和 S11 标记与 DeerFlow 的 `<memory>` 标记；预算按整条丢弃，不截断条目。
- 已连接安装按 `<install_host>-*` 选择：恰好一个 `connected` 才选中，0 个或多个都不选。

## 与其他子目录的边界

安装、令牌、项目与写入判定归 `jiuwen_memory_entry/local/`（`install.py`、`hooks.py`）；本模块只翻译 DeerFlow 的调用并转发。
宿主注册表尚无 `deerflow` 条目，接入步骤与能力声明见特性文档「DeerFlow 宿主适配」。
