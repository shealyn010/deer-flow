# 学习笔记：给两个开源项目做「双向」原型

这份笔记记录做 DeerFlow × openJiuwen 记忆后端原型时学到的东西，供以后自己参考。设计细节见 `design-zh.md`。

## 1. 先读契约，再读调用方

`MemoryManager` 的方法列表并不能说明一切，真正决定行为的是**谁在什么时候调用它**：

- `get_context` 的签名里有 `thread_id`，但 DeerFlow 注入路径（`prompt._get_memory_context`）根本不传。这一点直接决定了「写入前再 recall 一次登记」这个设计。
- `on_pre_compress` 写在契约里，但全仓库没有调用方。真正的压缩前钩子是 `add_nowait`。如果只看契约，就会宣称一个并不存在的收益。
- mem0 把 `thread_id` 当作 `run_id` 过滤条件，DeerMem 则忽略它。同一个参数在不同后端里含义不同，所以「顺手把 thread_id 传下去」并不是一个安全的小改动。

做法：`grep -rn "\.get_context(\|\.add(\|add_nowait(" backend/`，从调用点反推语义。

## 2. 「失败不打断宿主」要按故障类别细分

不能一句 `except Exception: return ""` 了事。需要逐类回答这些问题：

- 这类故障要不要重试？只有「连接被拒」可以重试，因为请求根本没发出去。超时的请求可能已经写入，所以不重试。
- 要不要换凭据？401/403 时丢弃连接，下次重新读 token 文件。
- 下次还要不要再提交？409 是终态；5xx 下次再提交，靠服务端按摘要幂等。
- 日志要不要报？同一种故障只告警一次，之后降为 DEBUG；成功后重新开始告警。

每一类故障都要有一个测试锁定。

## 3. 红灯测试要证明它真的能红

- 第一次 RED 时，「超时写入不重发」的测试空跑通过了，因为客户端默认超时是 10 秒，测试里 1 秒的延迟根本没触发超时。
- 之后用 `proto/redgreen/guard_removal.py` 逐个去掉防护再跑测试，又发现两处测试缺口：
  - 工具调用过滤：每个工具调用后面都跟着最终回答，所以过滤去掉了也测不出来。
  - 409 终态：被改成「rejected」后同样是终态，测试区分不出来。
- 补上这两个测试后，16 处防护全部能被测试抓住。

教训：只看到测试变绿，不能证明它覆盖了目标行为；故意破坏代码，看测试会不会红，才能确认。

## 4. 范围控制

- 两个仓库都没有改任何已有文件。DeerFlow 侧的三个候选贡献只写评估、不实现：一致性测试套件涉及公开 API 的决定；thread_id 透传不安全；README 漂移只是文档问题。
- 不能读的就写明「未验证」。例如 #9173 在 `refs/pull` 里不存在，GitHub API 的范围也不包括上游仓库。

## 5. 环境踩坑

- `uv sync` 会删除 pyproject 中没有声明的包，因此交叉环境要单独建一个（`UV_PROJECT_ENVIRONMENT`）。
- openJiuwen 服务默认开启文档 watchdog，但基础安装不带 `watchdog`，服务会静默启动失败，connect 状态变成 `incomplete`。要去看服务日志才能找到原因。
- `git fetch --depth=2` 拉取 PR ref 时，会把本地仓库变成浅克隆，把 `upstream/main` 截断成 1 个提交。之后用 `git fetch --unshallow upstream main` 恢复了。以后拉取 PR ref 不要加 `--depth`。
