# H5 Game Factory 后端

[返回工作台](../README.md) · [初始化数据库](#在新环境初始化) · [运行 Worker](#worker-与检查点) · [生产流程](#生产步骤与决策) · [迁移与测试](#迁移与测试)

项目使用 FastAPI、Pydantic Settings、PostgreSQL、SQLAlchemy 2.1、Psycopg 3 和 Alembic。依赖版本由 [uv.lock](uv.lock) 固定。业务数据在 PostgreSQL 中，游戏源码、素材、测试证据和 ZIP 只保存文件引用。LangGraph 的检查点由工作流模块单独初始化。

## 系统结构

工作台通过 API 创建任务，Worker 从 PostgreSQL 领取可执行步骤。关掉浏览器后，Worker 仍能继续运行。重新打开工作台时，页面根据事件序号补读进度。

~~~mermaid
flowchart TB
    UI["React 工作台"] <-->|指令与进度事件| API["FastAPI"]
    API <-->|任务与预算| DB[(PostgreSQL)]
    DB <-->|领取步骤与保存检查点| W["Worker · LangGraph"]
    W --> H["Harness · 执行生产步骤"]
    H --> AI["模型服务"]
    H --> B["esbuild 与 Chromium"]
    H -->|写入产物| F["源码、素材、报告和 ZIP"]
    API -.->|预览与下载| F
~~~

API 通过 SSE 把进度推送给工作台。业务表记录状态、预算和文件引用，`h5_workflow` 单独保存检查点。需要恢复工作时，请同时保留数据库和 `H5_DATA_ROOT` 指向的目录。详见 [Worker 调度](app/workflow/worker.py)、[检查点](app/workflow/checkpoints.py) 和 [Harness 执行上下文](app/harness/context.py)。

## 启动后端

在 `backend` 目录安装锁定依赖并启动本地 API。需要先按下文配置数据库连接。

```powershell
uv sync --locked
uv run --locked python -m app.server
```

当前基础 API 提供两个健康端点。`GET /health/live` 只报告进程是否能响应，不连接数据库。`GET /health/ready` 检查 PostgreSQL 连通性、业务表、`passed_tests` 视图和当前 Alembic 迁移版本。服务为每个请求生成新的 `X-Request-ID`，不会采用客户端传入的同名值。应用错误采用稳定的 JSON 错误结构，校验失败不会回显请求值，未处理异常不会把堆栈或连接信息返回给客户端。

配置通过环境变量或本目录的 `.env` 提供。可设置 `H5_APP_NAME`、`H5_APP_ENV`、`H5_LOG_LEVEL`、`H5_SERVER_HOST`、`H5_SERVER_PORT`。数据库可用 `H5_DATABASE_URL` 或 `H5_DB_HOST`、`H5_DB_PORT`、`H5_DB_NAME`、`H5_DB_USER`、`H5_DB_PASSWORD` 配置。`H5_DATABASE_URL` 优先。密钥字段使用 SecretStr，禁止将 `.env` 纳入版本控制或复制到日志和交付包。示例变量见 [.env.example](.env.example)。

## 模型服务

在[系统设置](../README.md#在设置页管理供应商)填写供应商信息。`LLM_BASE_URL`、`LLM_MODEL`、`LLM_VISION_MODEL` 和 `LLM_API_KEY` 用作初始值。地址应为兼容 API 根路径，通常以 `/v1` 结尾。仅本机允许明文 HTTP。缺少凭证时应用仍可启动，调用会明确返回未配置。运行时不读取设计资料目录，不向浏览器回传已保存的完整密钥。

[模型适配器](app/ai/gateway.py) 使用 LangChain ChatOpenAI，经 HTTPX 发送流式请求。SDK 的自动重试和远端追踪均关闭。模型返回的工具请求只作为数据，实际执行由 Harness 授权。传入 Pydantic 类型可以请求 JSON Schema，接收方须调用 `Reply.parse` 做严格校验。仅支持 JSON 对象的兼容服务可设置 `LLM_RESPONSE_FORMAT=json_object`。服务未返回用量时保留未知值。

默认 `LLM_TRANSPORT=httpx`。部分 Windows 设备上的 Python TLS 握手会被代理断开，可在页面改选系统 curl，保留证书校验和代理设置。图片服务的 `H5_IMAGE_TRANSPORT` 缺省时初始沿用 LLM 传输，之后可单独修改。两种传输不会在失败后自动互相重试。生产请求超时默认 180 秒。

### 供应商配置与凭证

`.env` 和环境变量只提供初始模型与运行参数。`data/settings/runtime.json` 不存在时，API 与 Worker 需使用一致的初始值。旧版文件保留非敏感选项，从初始配置补足连接。首次保存会生成版本 2 密文文件，后续优先读取这份完整配置，清除密钥后也不会重新启用环境中的旧值。应用不会改写原 `.env`，该文件仍须单独保护。数据库、端口、日志和数据根目录继续由后端环境控制。

| 本机接口 | 用途 |
| --- | --- |
| `GET /api/system/providers` | 读取配置来源、版本、两类供应商和运行参数。只返回密钥掩码，长度至少 12 的密钥附带末四位 |
| `POST /api/system/providers` | 带 `revision` 保存完整 `book`，每类最多 32 套，首项为选中项。显式列出删除的 `removed` 编号。提交前移除只读 `key_hint` |
| `POST /api/system/providers/models` | 使用已确认的密钥或草稿连接查询 `GET /models`。超时上限 15 秒，响应上限 2 MiB，支持 `data`、`models` 或数组。去重排序，失败可手填 |
| `POST /api/system/providers/test` | 测试目标 `text`、`vision`、`image`，须显式传入 `confirm_cost=true`。文本检查流式回复，视觉识别随机色块，图片请求单张 1024×1024 并解码。文本和视觉最多等 45 秒，图片最多等 90 秒，均受页面请求超时限制。单次测试不自动重试，费用不进入任务预算 |
| `GET/POST /api/system/settings` | 兼容旧客户端读取和修改非敏感选项，保留各供应商的连接与备用配置 |

[接口定义](app/api/providers.py)与[校验规则](app/providers.py)共用供应商编号、服务类型和根地址。`api_key` 只写，省略时沿用匹配条目，清除须传 `clear_key=true`。换地址须重新输入密钥。切换至其他已保存的供应商或重新启用时，须明确 `confirm_key=true` 或提交新密钥。草稿请求只发到当前指定的 API 根地址，禁止重定向。连接诊断返回归类后的错误、可用的上游状态和本机请求编号，不回传原始响应。管理接口仅限本机工作台，避免向局域网或公共网络代理转发。

[本机加密](app/credentials.py)在 Windows 使用当前用户 DPAPI。其他受支持的 POSIX 环境使用 Fernet，密钥位于 `~/.config/h5-game-factory/settings.key`，要求私有目录和文件权限，通常分别为 0700 和 0600。API 与 Worker 使用相同系统账户、数据库和数据目录。备份覆盖数据库、数据目录及独立保管的系统用户解密材料。Windows 跨机器迁移须事先验证原用户的 DPAPI 恢复能力。密文损坏或无法解密时停止读取并提示恢复，避免无意启用旧环境凭证。加密无法防止能以当前系统用户身份运行的其他程序使用凭证。

[运行配置](app/runtime.py)以数据库锁协调并发保存和领取。先暂存密文，为升级前已启动的非终态任务和未结操作补齐快照，提交事务成功后再加锁核对版本并同卷原子替换。提交失败继续使用旧文件，版本过期返回 409。首次领取时在同一事务写入 [task_settings](app/task_settings.py)，只保存选中供应商和本任务使用的配置。每次执行及原操作查询都使用这份加密快照。终态且操作已结清的快照在回执扫描或保存时清理。独立创意生成按请求选择当前设置，并发数及核对间隔由常驻池动态读取。

普通重试、暂停恢复和改需求继续使用原配置。通过 `POST /api/tasks/{id}/commands` 发出 `resolve` 时，只有主动选择更换才提交最新版 `settings_revision`。后台检查待复核状态、原操作结算、待确认节点和当前步骤成功操作的可重放性。更新成功写入 `task.settings_changed`，不记录连接和密钥。

先构建前端，再运行 `uv run --locked pytest -q -W error tests/test_providers.py tests/test_provider_ui.py tests/test_process_recovery.py`。这些测试使用临时目录、独立 PostgreSQL schema、回环 HTTP 服务和 Chromium，不向外部供应商提交生成请求。

默认测试使用模拟 HTTP 边界。以下命令会向已配置的真实服务发送三条小请求，可能产生费用。内容为随机算术、工具参数及随机纯色图。

```powershell
$env:H5_LIVE_MODEL='1'
try { uv run --locked pytest -q tests/test_live_model.py -W error } finally { Remove-Item Env:H5_LIVE_MODEL }
```

## Harness 执行与恢复

[执行上下文](app/harness/context.py) 从已提交的领取记录加载需求、基线、方案和候选版本。在调用外部工具前再次校验任务、步骤、需求、执行编号和租约。只允许开发阶段修改文件。配置 `H5_DATA_ROOT` 指定数据目录，默认在项目的 `data/` 下，每个游戏有独立 Git 仓库。每次执行从指定提交建立独立的 detached worktree。请将数据库和数据目录一起备份。

[编辑工具](app/harness/tools.py) 支持列出和读取源码、整文件写入、唯一文本替换、检查改动和提交。只允许 `src/` 下的指定文本格式，拒绝链接、隐藏目录和越界路径。模型无法执行任意命令。差异单独归档，事件只记录文件引用和摘要。单步执行时限与源码总容量可使用 `H5_STEP_TIMEOUT` 和 `H5_SOURCE_BYTES` 调整。

[操作记录](app/harness/actions.py) 在发出模型请求或执行写操作前预留额度，收到结果后结算。按需指定 `TOK` 表示输入和输出 token 合计。未设置金额预算时也记录实际 token，不将它当作货币。使用金额预算前需配置同一币种和每百万 token 的输入输出单价，按配置估算费用。服务未报告用量或请求超时会保留预留并要求核对。重试会检查输入与回执摘要，已确认成功的请求直接复用。

设置 `H5_LIVE_MODEL=1` 后可运行 `uv run --locked pytest -q tests/test_harness.py`。此测试使用临时 Git 工程和独立 PostgreSQL schema，真实调用模型生成并提交一份随机命名的 TypeScript 文件。

## Worker 与检查点

在数据库升级后运行 `uv run --locked python -m app.workflow setup`。官方 LangGraph 检查点保存在独立的 `h5_workflow` schema，初始化可重复执行，不影响 Alembic 管理的业务表。Windows 中为支持 Playwright 子进程，异步调度通过线程调用同步 PostgreSQL Saver。

[Worker](app/workflow/worker.py) 每次只领取一个步骤。执行中定时续租，失效后撤销本机执行。成功时在同一事务更新产物引用、状态、事件与执行编号。发生短暂的浏览器或存储错误且没有在途请求时，按 2、4、8 秒退避，之后待复核。修复循环单独判断证据变化和预算。未知的外部结果始终先对账。

[确认节点](app/workflow/graph.py) 只调用 interrupt。用户确认后沿用原线程与检查点，检查步骤和指令，恢复本身不再调用模型。[用户指令](app/workflow/commands.py) 以任务编号和指令编号去重，改需求后旧确认失效。新要求只影响对应游戏。调度测试用隔离 schema 中的真实 PostgreSQL Saver，业务步骤用测试函数提供输入。

### 进度与事件接口

- `GET /api/tasks/{id}` 在同一可重复读快照中返回任务、事件序号 `seq`、最近 100 条事件和 `progress`。其中 `next` 描述通过、入选或确认之后的去向。尚无评审结论、暂停、待复核和终态不预测后续阶段。`recent` 按结束时间倒序列出最近 30 次执行，`more` 表示是否仍有更早的执行。摘要仅选择界面所需字段，不返回原始模型回执、完整步骤结果或检查点。
- `GET /api/tasks/{id}/events?after=0&limit=100` 按任务序号升序返回事件。传入 `run_id` 可筛选单次执行。过滤后的序号允许间隔，下一页取本页最后一条的 `seq` 作为 `after`。默认 200 条，最多 500 条。任务创建、部分指令和试玩记录归属于整个任务。
- `GET /api/tasks/{id}/stream?after=...` 推送 SSE，重连时优先使用 `Last-Event-ID`。客户端用任务编号和序号去重。单次集中收到超过 100 条事件时，先补读缺口，再更新显示。已结束任务的回放在追到最新序号后发送 `closed` 事件。
- `GET /api/tasks/{id}/reports?run_id=...` 只返回与任务和本次执行均匹配的已封存报告。返回空数组表示这次执行没有已封存报告。决策、构建和报告通过 `run_id` 关联，不能仅凭步骤号或需求版本认定执行相同。

## 批量执行与恢复

常驻服务使用 `uv run --locked python -m app.workflow serve`。默认读取 H5_WORKERS（2，允许 1 至 12），也可以用 `serve --workers 3` 固定本进程容量。多个进程的容量相加。首版建议在同一台机器上运行一个池，与 API 共用数据库与 H5_DATA_ROOT。任务列表依照各池最近十五秒的心跳估算在线容量，任务实际执行权以 PostgreSQL 租约为准。缩容只停止超出目标的槽位领取新任务。退出前检查在途请求，进程被强制终止时仍须按原编号核账。

维护时在同一数据目录的环境执行 `uv run --locked python -m app.workflow drain --timeout 300`，或从应用目录运行 [Stop-Worker.ps1](../Stop-Worker.ps1)。[停机命令](app/workflow/control.py)只针对发出请求时有有效心跳的常驻进程。新进程使用不同编号，单步命令和 API 不受影响。旧版进程不支持平稳停机时会明确报错。

收到请求后，Worker 上报零容量，继续续租已领取步骤，并等待尚未返回的调用结束。进程正常完成时移除心跳和停机标记。等待超时不会强停，重新执行可继续等待。心跳过期时无法确认原进程是否正常停止，需检查日志和在途操作。已有待核对费用仍按[查询原操作](#查询原操作)处理。见[停机与重启测试](tests/test_worker_control.py)。

在系统设置中为不同供应商分别维护计价。H5_DEFAULT_UNIT 默认为 TOK，H5_DEFAULT_BUDGET 缺省表示没有上限，0 则不允许新的正额预留。默认值只影响新批次。已开始的任务沿用[原配置快照](#供应商配置与凭证)。

批次详情通过 `GET /api/batches/{id}` 读取。修改上限使用 `POST /api/batches/{id}/budget`，提交唯一指令号、原上限、新上限、计费单位和理由。不能改变原币种或降至已结算与预留之和以下。增加上限并选择 resume_waiting 只会恢复单纯因预算不足停止的任务。调整与结算都在事务中先锁批次。费用按十进制计算，小数保留至多六位。TOK 为用量统计，金额单价须由操作者按实际计费方式维护。

### 查询原操作

`GET /api/overview` 的 `receipts_due` 是原执行已结束且未结算的操作数。批次列表和详情的 `pending` 是所有未结算操作数，包含仍由执行进程处理的请求。按 `GET /api/batches?needs_receipt=true` 筛选待核对的批次，先筛选再分页，已交付任务的未决操作同样可追溯。查询不会提交新的生成请求。

收到模型或图片结果先在 `data/receipts/<操作编号>.json` 保存原始回复和 SHA-256 摘要，再结算数据库。该目录可能包含项目源码和供应商响应，应与数据库一同备份并禁止公开访问。API 可以通过 `POST /api/operations/{id}/check` 单独复核。命令 `uv run --locked python -m app.workflow reconcile` 检查已结束执行的待核对记录。常驻池默认每 60 秒核对一次，时间通过 H5_RECEIPT_POLL_SECONDS 配置（10 至 86400）。查询与生产分别调度，查询最多同时处理四笔。仅有新逻辑动作或经确认可重试的失败动作允许新建预留。

只在供应商明确支持项目的查询协议时，填写对应配置的「服务与回执选项 → 回执查询相对路径」。初始值可通过 `H5_LLM_RECEIPT_PATH` 或 `H5_IMAGE_RECEIPT_PATH` 提供。例如相对路径 `receipts/` 表示向原服务根地址下的 `receipts/<操作 UUID>` 发起带原服务凭证的 GET。操作 UUID 是原始 POST 的 Idempotency-Key。地址不匹配、查询路径未配置时不会发出 GET。回环地址直连。拒绝重定向，202、204 和 404 均视为没有可确认的结果。

- 200 的 JSON 必须满足 [Receipt](app/harness/receipts.py) 和 [Reply](app/ai/gateway.py)，含相同的 operation_id、有效 provider_id 和 status。模型成功回执使用 reply，图片成功回执使用 b64_json。模型用量和原计价快照决定结算金额，图片按原许可、尺寸和固定单价处理。failed 或 cancelled 必须明确 actual_cost 和 currency。
- 不支持查询的服务可以保留未决状态。只有取得实际账单后才能通过 `POST /api/operations/{id}/account` 入账。提供供应商、输入摘要、供应商回执号、实际费用、计费单位、结果类型和依据。已保存回复缺少用量时选 confirmed_reply。已扣费但未返回结果选 billed_without_result。该接口不接收人工编写的模型结果。相同凭证重复提交不会再次扣费。
- 已失效的执行只能补交回执。原需求未变且仅因回执停下的任务可在自动核对成功后恢复。暂停、等待确认和人工复核会继续保持。已结算但格式无效的程序绘图或音效设计保留原账单，复核后只替换该项。已成功的前置素材不重复计费。

### 批次验收

全自动模式可用 `uv run --locked pytest -q -W error tests/test_automatic.py` 单独验证。测试在供应商 HTTP 边界返回受控的流式工具请求和结构化数据，调用真实的批次接口、Worker、LangGraph、Harness、Git、素材渲染、构建、三轮浏览器测试、入库和下载。第一项检查全程没有人工指令和重复计费。第二项从暂存原型创建新批次，检查原件受损时拒绝继续、恢复后复用素材并保留旧预览与账目。两项都使用隔离数据库和临时游戏目录，不请求外部模型。真实模型生产的四款作品另见[验收记录](../验收记录.md)。

普通回归中的 `tests/test_process_recovery.py` 使用隔离 schema 和本机 HTTP 测试服务。在收到 POST 后终止独立 Worker 进程，再由新进程处理一次 202 和一次成功回执，检查单次提交、单次计费。另有实际批次数据时可执行下面的只读检查。它会核对本次双款实测的暂停、关闭、恢复、重启记录，逐笔比对用量、提交次数、ZIP、报告、输入和截图摘要，不发起模型请求。

~~~powershell
$env:H5_AUDIT_BATCH = '../data/qa/m3-e4xk77ejjx'
uv run --locked pytest -q -W error tests/test_acceptance_batch.py
~~~

## 创意库

工作台支持手动录入、真实模型生成和上传 CSV 或 JSON。上传不超过 8 MiB，命令行导入方法见下文。按正文、来源序号、来源类型和标签检索，开发次数来自本平台任务，历史调用按每条来源单独显示。正文相似度使用相邻字符对的 Jaccard 比较，最多提示 5 条，不据此自动合并。

立项前的 AI 创意请求尚无游戏任务，不能挂到某个游戏的批次。后端先独占创建本地请求记录，再发起调用，将校验过的结果与摘要保存到 `catalog/requests/`，最后在一个数据库事务内导入。相同编号复用已确认结果，未确认的调用不会自动重发。工作台内的 AI 生成会独立使用模型额度。

## 在本机检查

从仓库根目录执行以下命令。

```powershell
Set-Location -LiteralPath 'backend'
uv run --locked python -m app.db status
uv run --locked alembic check
```

`status` 会显示当前数据库、迁移版本、缺少的业务表、验收视图和创意记录数。当前版本为 `0004`，共 20 张业务表、1 个验收视图和 1 张 Alembic 版本表。验收环境首次导入项目清单后有 717 条来源、715 条创意。新数据库可以从零条创意开始。

本机连接使用 `127.0.0.1:5432`，数据库和角色均为 `h5_game_factory`。登录配置保存在本地 `.env`。请勿提交、截图或打包该文件。后端不会读取根目录的管理员密码文件。

## 在新环境初始化

1. 准备 Python 3.11 或以上版本、uv 和 PostgreSQL。本机已在 Python 3.14 与 PostgreSQL 18 上验证。
2. 准备一个由专用角色拥有的空数据库。已有项目库可以跳过建库步骤。以下命令供 PostgreSQL 管理员在 `psql` 中使用，密码由交互提示输入。

```sql
CREATE ROLE h5_game_factory LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
\password h5_game_factory
CREATE DATABASE h5_game_factory OWNER h5_game_factory TEMPLATE template0 ENCODING 'UTF8';
REVOKE ALL ON DATABASE h5_game_factory FROM PUBLIC;
```

3. 在 `backend` 下复制 [.env.example](.env.example) 为 `.env`，填写专用角色的密码。已有配置时保留原文件。同名系统环境变量优先于文件值。也可直接设置 `H5_DATABASE_URL`，此时它优先于所有分项配置，连接串内的特殊字符需按 URL 规则编码。
4. 在 `backend` 目录运行以下命令。

```powershell
uv sync --locked
uv run --locked alembic upgrade head
uv run --locked python -m app.workflow setup
uv run --locked python -m app.db status
```

启动后可以在「创意库 → 手动录入」添加玩法。已有 CSV 或 JSON 文件时，也可在 `backend` 目录执行 `uv run --locked python -m app.db import-ideas "D:\data\ideas.csv"`，请换成实际的文件路径。省略路径时会读取相对于 `backend` 的 `../../source/ideas/创意玩法清单.csv`，这份本机清单未随仓库发布。

## 导入规则

- CSV 表头为 `序号,创意描述,调用次数`。支持 UTF-8、UTF-8 BOM 和 GBK，带引号的多行描述按一条记录处理。JSON 使用对象数组，可用同名中文字段，或 `source_no`、`description`、可选的 `prior_uses`。
- 保留来源序号、原文和调用次数。创意正文只统一换行、去掉首尾空白，按 SHA-256 查重并核对正文。首行为展示标题。
- 文件类型和原始文件摘要确定来源。重复导入同一文件不会叠加次数。文件内容变化会产生新来源，正文相同的创意仍共用一条记录。校验或写入失败时整次导入回滚。

## 数据库接口

| 位置 | 作用 |
| --- | --- |
| [模型](app/db/models) | 创意和批次、任务执行、素材、构建、验收与成品的 SQLAlchemy 映射 |
| [连接](app/db/connection.py) | 每个进程创建一个同步 Engine，每个短事务使用单独的 Session |
| [任务](app/db/tasks.py) | 创建创意批次、领取步骤、续租、回收过期执行、暂停与恢复、指令去重和事件记录 |
| [费用](app/db/operations.py) | 先锁批次再锁任务，登记外部调用、预留预算、处理迟到和重复回执 |
| [发布](app/db/publication.py) | 核对执行权与候选构建，原子更新可玩版，或登记通过验收的正式包 |

```python
from sqlalchemy import select

from app.db.connection import build_engine, session_factory
from app.db.models import Idea, IdeaSource

engine = build_engine()
sessions = session_factory(engine)
with sessions.begin() as session:
    titles = session.execute(
        select(IdeaSource.source_no, Idea.title)
        .join(Idea, Idea.id == IdeaSource.idea_id)
        .where(IdeaSource.source_no.in_(["1", "499"]))
        .order_by(IdeaSource.source_no)
    ).all()
engine.dispose()
```

调用方负责事务边界。领取步骤或预留费用的事务提交后再调用外部服务。只有 `reserve_operation` 返回 `created=True` 且事务提交成功，才可首次发出请求。金额使用 `Decimal`。结果不明时核对原请求，不能直接重发。预算不足抛出 `BudgetExceeded`，由工作流决定如何暂停该任务。

策划先写入 `plans` 与 `test_cases`，再设置 `frozen_at`。测试先写入 `test_runs` 和 `test_results`，再填写报告路径和 `sealed_at`。封存后无法修改原有快照或补写明细。重新策划或复测时创建新记录。Harness 负责文件摘要、断网试玩、截图和资源清单核对。

## 生产步骤与决策

下图按[实际阶段转换规则](app/workflow/transitions.py)展示从立项到交付的主流程。策划、素材制作、开发和试玩会在原型与精修阶段分别执行。

~~~mermaid
flowchart TD
    A["AI 选题"] -->|立项| P["制定方案并冻结用例"]
    P --> S["制作或复用素材"] --> D["开发并构建预览"] --> T{"试玩测试"}
    T -->|修复代码| D
    T -->|修复素材| S
    T -->|原型通过| J{"原型评审"}
    J -->|调整或进入精修| P
    J -->|暂存| H["保留可玩版本"]
    T -->|精修通过| Z["正式打包"]
    Z --> V{"解压验收"}
    V -->|修复打包| Z
    V -->|通过| R["成品库 · 可下载 ZIP"]
~~~

选题未立项时会跳过该创意。解压验收还可以退回修复代码或素材。遇到需要人工核实的结果，任务进入待复核状态。采用分阶段确认模式时，Worker 会在选定的节点等待确认，恢复后继续下一步。

独立 Worker 通过 [生产节点表](app/production/__init__.py) 选择执行器，执行前按阶段过滤队列。选题使用创意原文、本任务历次要求、锁定项、设备、可用引擎和批次预算进行结构化评估。模型异常不会写入跳过结论。质量分供同批候选排序，历史调用次数不作为热度。没有可比的热度数据时，完全同分用任务编号稳定排序。

原型评审必须引用刚通过的实测报告编号。报告中的 frames 数组按顺序给出截图文件名、说明和摘要，文件相对于 `games/<游戏编号>/evidence/<报告编号>/`。评审重新核对预览清单、冻结方案、已封存的实测结果与截图内容，缺失或变化时待复核。模型可以建议精修、调整或暂存。是否允许入库始终由正式包验收决定。

## 可执行方案

[方案结构](app/production/spec.py) 约束素材、设备、操作、画面、规则及性能预算。首轮由模型生成，工作台「方案」页可以编辑。保存时检查当前任务、需求与原方案编号，追加需求并撤销旧确认。手动修订的有效字段直接冻结为新快照。自然语言修改会把原方案、锁定规则及用户原话交给模型。原型精修时保留上一轮实测的首局用例。

每台设备依次重放 load、play、finish、restart，其余用例从独立初态开始。手机 390×844、小屏 320×568、桌面 1280×720 分别建必测项，后两组的用例键追加设备名。动作引用游戏内可见控件或与画布对象对齐的可访问元素 id，禁止在方案里注入脚本。规则检查读取真实 HUD 数值和状态，结算检查重开按钮可见性及实际点击。方案和预期只存放在数据库，不进入可写游戏工程。

## 实际试玩与问题复核

实测面板按构建和报告切换。每项可查看预期、实际读数、动作耗时、逐点轨迹和截图。Chromium 使用三个视口和真实鼠标或触摸输入，屏蔽游戏目录以外的网页请求。设备模拟不等于手机硬件实测。drag_tap 用两根触点模拟持续拖拽和副指按键，只在触摸视口运行。等待操作可达 120 秒，单项总动作时长不超过 180 秒。性能记录包含首帧、连续帧间隔的第 95 百分位和静态文件总字节数。

浏览器错误、素材未加载、按钮被遮挡、关键读数不符或超出预算均阻止通过。确定性检查通过后才用视觉模型检查关键画面，缺少可用结论就保留证据待复核。报告位于游戏目录下的 evidence 文件夹。报告、每项 JSON 记录与 JPEG 均校验摘要。修复时重新检出原构建，保留原测试和证据。重复遇到同一失败且没有进展时停止自动修复。

开发阶段如需人工处理源码，可在后端目录运行 `uv run --locked python -m app.workflow.local_patch <任务编号> <补丁.json>`。补丁格式见 [Patch](app/workflow/local_patch.py)。需要待复核的需求编号、步骤号、待修复 Git 提交、说明和唯一匹配的源码替换列表。该命令新建离线编辑步骤，不覆盖原构建，不替代后续构建、试玩和视觉验收。仅允许保留结果不明的旧模型编辑请求，已提交仍在处理的请求和其他待核对操作会阻止补丁。原调用不重发、不视为零费用，仍须核对供应商账单。

## 素材与授权

模型按每种素材的具体描述给出分层形状或短音效参数。[渲染器](app/production/media.py) 在本地用 Pillow 生成透明 PNG，用扫频、包络与噪声合成 24 kHz PCM WAV。工作台可导入有使用权的单帧图片或短音效，记录来源和条件，在「方案 → 编辑方案 → 编辑素材、用例和性能参数」中选择复用。原型阶段只准备标记为 prototype 的文件。每次取用、构建和交付都应核对授权和 SHA-256。导入及生成记录不会代替对外发行所需的权利审核。

在「系统设置 → Image 图片生成」配置独立图片服务，初始值可通过 `H5_IMAGE_*` 提供。需要兼容 POST /images/generations、单图固定价格、1024×1024 和 data[0].b64_json 回执。单价和许可按服务协议填写，计价单位必须与批次一致。服务地址要求 HTTPS 或本机，不能返回需要二次下载的远端链接。未配置时可用模型设计的程序绘图或导入文件。外部回执不明时停止并保留预留费用。

## 三维运行与证据复查

![黑洞吞噬 v5 的解压验收，右侧按视口列出首帧时间、操作帧间隔和 WebGL 2 深度绘制次数](../docs/images/workspace/3d-report.png)

在「实测」里先核对版本和报告类型，再看视口读数。图中 390×844 视口首帧为 380 ms，操作帧间隔 P95 为 33.3 ms。这里的数值来自该版解压验收，另一次[独立复跑](../验收记录.md#交付包独立复跑)的读数单独记录。

以下检查读取项目库中已经交付的《黑洞吞噬》，无需发起新的模型请求。在独立测试 schema 和 data/qa 目录中重建历史源码，核对迟到执行、切换预览与回退的隔离效果。审计对截图和轨迹的损坏注入仅在临时副本上执行。H5_AUDIT_ZIP 会通过本机成品库实际打开和下载，对应的试玩事件会留痕。

~~~powershell
$env:H5_SPATIAL_PREVIEW = '<增加粒子后通过的精修构建 UUID>'
$env:H5_AUDIT_3D = '<正式 ZIP 构建 UUID>'
$env:H5_AUDIT_ZIP = $env:H5_AUDIT_3D
uv run --locked pytest -q -W error tests/test_motion.py tests/test_spatial_live.py tests/test_acceptance_3d.py tests/test_library_ui.py
~~~

原始模型在源码写入成功后失联时，可用 app.workflow.local_patch 提交本地复核。缺少已提交基线的首版也可填写 draft_run 和 draft_digest，后者为最后一次成功写入的各源码路径与 SHA-256 映射的规范 JSON 摘要。导入时按原执行、需求、步骤、写入回执和文件逐项核验，仅在新工作树还原。原有费用预留继续参与预算约束，原请求不再发送。

## 复查真实 2D 生产证据

已有正式任务和隔离故障试验时，可用以下命令只读复查，验证独立于游戏代码。H5_AUDIT_CATS 指向通过的精修或正式包报告，H5_AUDIT_FAULT 指向含 acceptance.json 的单次故障试验目录。两项可单独运行。未配置时跳过相应检查，不产生模型费用。

~~~powershell
$env:H5_AUDIT_CATS = '<报告 UUID>'
$env:H5_AUDIT_FAULT = '../data/qa/<试验编号>'
uv run --locked pytest -q -W error tests/test_acceptance_2d.py
~~~

测试读取报告、所有用例证据和截图摘要，核对真实计分、胜负、重开、双指操作以及超时的实际经过时间。故障试验通过 H5_FAULT_PREVIEW 指定原型构建，并显式设置 H5_LIVE_MODEL=1 后运行 tests/test_fault_repair.py，使用独立测试库命名空间及单独游戏目录，修复及视觉调用会计费。

## 打包、验收和下载

package 核实精修报告、素材授权和实际加载记录，从固定 Git 提交重建并逐项比对。只允许根目录入口、game.js、game.css、方案中的 PNG/WAV 和 Three.js 许可。verify 必须在新目录按 ZIP 字节摘要及源清单解压。禁止多余文件、重复路径、越界、链接、加密和超限内容。缺图时记录缺项及 HTTP 加载错误，退回原精修预览重新打包。每轮新包独立验收，不能复用之前的报告。

仅 releases 已登记版本能下载和作为成品试玩。服务会重新核对素材原件、授权、正式 ZIP 和两轮报告的证据。试玩站点按 ZIP 摘要解压，仅由静态服务读取。缓存损坏时保留异常副本，重新从原件解压。验收不读取缓存。前端收到下载内容后再校验一次 SHA-256。使用以下命令可核对指定本机成品和浏览器下载，并在干净目录重演各设备的完整首局。这会在本机试玩记录里增加一次真实打开。

~~~powershell
$env:H5_AUDIT_ZIP = '<已验收的 ZIP 构建 UUID>'
uv run --locked pytest -q -W error tests/test_library_ui.py -k production
~~~

缺图与旧报告试验使用 tests/test_archive_live.py，要求提供 H5_ZIP_PREVIEW（精修猫咪游戏预览 UUID）和 H5_LIVE_MODEL=1。测试只修改独立副本，会使用视觉模型。普通回归 tests/test_archive.py 使用隔离夹具，不消耗模型费用。

### 独立静态站点复跑

在本机已有交付文件、数据库和报告的情况下，运行下列命令可验证从成品库下载的文件。测试按 `downloads.json` 的 `downloads` 列表读取每项的 `filename`、`build_id`、`report`、`bytes`、`files` 和 `sha256`，逐一与入库原件及已封存报告核对。每款解压到独立临时目录，在普通 Python HTTP 服务下复跑 412×915 触摸及 1366×768 鼠标的加载、核心操作、结算和重开。浏览器阻止站点以外的请求。该测试不调用模型、不写试玩计数、不更改原报告。

~~~powershell
$env:H5_AUDIT_DELIVERY = '../data/qa/m3-e4xk77ejjx/downloads.json'
$env:H5_DELIVERY_DIR = '../交付'
$env:H5_SCREENSHOTS = Join-Path $env:TEMP 'h5-delivery-qa'
uv run --locked pytest -q -W error tests/test_static_delivery.py
~~~

## 迁移与测试

| 版本 | 内容 |
| --- | --- |
| [0001](migrations/versions/0001_core.py) | 创意、来源、批次、游戏、任务、需求、执行、决策、外部调用、指令和事件 |
| [0002](migrations/versions/0002_builds.py) | 方案、用例、素材、构建、素材引用、实测报告和结果 |
| [0003](migrations/versions/0003_releases.py) | `passed_tests`、成品库、验收版本指针和快照保护触发器 |
| [0004](migrations/versions/0004_task_settings.py) | 新增任务级加密配置表 `task_settings`，保留现有操作和费用记录 |

使用 Alembic 迁移创建数据库对象，直接调用 `create_all()` 会遗漏视图和触发器。已有数据的库升级前备份。回退会删除对应版本引入的数据，往返测试只在隔离环境执行。

如需通过 pgAdmin 或 psql 初始化**另一个空库**，可一次性执行 [0004_schema.sql](sql/0004_schema.sql)。此文件由 `uv run --locked alembic upgrade 0004 --sql` 生成，包含版本记录，不含账号、密码和创意数据。它与首次运行迁移二选一。已有项目库不要重复运行该 SQL，后续升级使用 `alembic upgrade head`。

```powershell
uv run --locked pytest -q --tb=short -W error
uv run --locked ruff check app migrations tests
uv run --locked ruff format --check app migrations tests
```

数据库夹具使用真实 PostgreSQL，每个用例创建随机命名的独立 schema，连接搜索路径只含该 schema。用例结束后删除该测试 schema。可用环境变量 `H5_TEST_DATABASE_URL` 指定另一个测试库，默认使用本机项目库中的独立 schema。测试账号需要在指定数据库内创建 schema 的权限。普通回归无需模型密钥。显式启用的真实交付审计会读取已有项目库与数据目录。

### 只读复核本次交付

> 以下复核和重放命令需要本机验收存档。仅有仓库文件时，可以直接[核对四个游戏包](../交付/README.md#核对原件)或查看[实测截图](../验收记录.md#整体验收)。

在 `backend` 目录执行以下命令。第一条只用 Python 标准库，检查已归档的交付包、库中原件、包内文件摘要、封存报告、用例截图、独立站点复测和回归证据。第二条还需要工作台在线，使用本机 GET 请求对照成品下载、任务事件、断线续传、单次执行和报告。两条命令都不启动 Worker、不调用模型、不登记试玩。任务在复核期间新增事件时，请在操作结束后重试。

~~~powershell
$index = '../data/qa/m3-e4xk77ejjx/acceptance.json'
python -m tests.verify_acceptance $index
python -m tests.verify_acceptance $index --port 8175
~~~

[复核脚本](tests/verify_acceptance.py)以本机验收快照为核对基准。需要保留应用目录下的 `交付`、`data/games` 和 `data/qa` 原始相对路径。复核只比较已有文件和记录。若要重新驱动浏览器、模拟故障或运行数据库测试，请使用下一节的命令。

- 以生产清单为准，比对浏览器下载、重建、ZIP 字节和包内清单、报告对应的精修版本、每个用例的检查与截图、视觉帧、独立站点记录。对有轨迹对比的游戏，读取新旧轨迹文件和全部截图，核对输入、时间线、报告中的偏差和容差。
- 对封存用例和独立复跑，核对触摸或鼠标、采样时序与坐标、实际等待和拖动时长、双指点按的目标与时点。三维引力场景的两个触摸视口还要各有两次独立重试，使用同一种子，保留核心操作与结算检查。
- [回归核对](tests/regression.py)读取 pytest 的 JUnit XML 明细，核对失败、报错、重复项和跳过原因。主报告中的全部测试名称必须与同目录的 `collected.txt` 完全一致。单独重跑只统计新增的通过项，不能补齐主报告里遗漏的名称。
- 生产批次的用量和预留核对的是验收时的快照。此命令不查询供应商账单。若提示某个文件摘要不一致，先核实该文件及其来源。新一轮截图、收集清单和测试报告应写入独立目录，保留原件供复查。

### 对四个交付包重放全部用例

在 `backend` 下执行。需要本机生产数据库、原始游戏工程与证据、浏览器下载清单、交付文件和 Playwright Chromium。独立命令不需要先启动工作台或 Worker。

~~~powershell
uv run --locked python -m tests.replay_delivery ../data/qa/m3-e4xk77ejjx/downloads.json
~~~

[复跑工具](tests/replay_delivery.py)默认从应用下的「交付」目录取包，也可以通过 `--delivery` 指定副本目录。它用 PostgreSQL 只读事务读取入库记录，核对 ZIP 原件、报告编号、精修来源和素材摘要。按[正式验收共用的规则](app/production/reports.py)核对已冻结方案和必测项，再逐款解压到独立临时目录，限制 Chromium 仅访问该游戏。原测试报告和本机试玩次数不变。

四款共 156 个用例，包含 390×844 和 320×568 触摸、1280×720 鼠标、真实的 60 秒与 90 秒计时、WebGL 2 绘制及相同输入下的三维轨迹对照。本机全套耗时约 20 至 25 分钟，其他高负载程序可能影响帧耗时。此命令不调用模型。原封存报告中的视觉判断单独保存，复跑不生成新的视觉判断。

每次自动新建 `data/qa/replay-*/`。终端按视口提示启动和长计时场景的计划时长。遇到阻断项会显示首个失败用例与原因。`summary.json` 按构建列出通过项和错误，发生错误时返回非零退出码。构建目录里的 `replay.json`、截图和三维轨迹可独立核查。若某款在解压前被拒绝，错误会出现在汇总中。核对工具还会根据验收索引中的 `independent_replay` 逐一校验动作、检查项、截图及轨迹与原始方案的对应关系。

### 用本次生产记录复跑

仅在保留本机数据库、`data` 目录、四款交付包、锁定依赖和前端构建时使用。新开一个 PowerShell 终端，进入 `backend` 后执行以下命令。它会使用隔离 schema 验证工作流、读取历史实测证据，在副本里重放三维回退，并在普通静态 HTTP 服务上复跑四款游戏的 412×915 触摸与 1366×768 鼠标首局，共 32 项。上节的完整复跑需要单独执行。成品库下载用例会增加一次《游乐场打气球》的本机试玩记录。没有启用新的付费模型调用。若使用其他数据集，请按各小节设置对应的审计参数。

~~~powershell
$env:H5_LIVE_MODEL = '0'
$env:H5_LOG_LEVEL = 'WARNING'
$run = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ("h5-factory-qa-" + [guid]::NewGuid()))
$env:H5_SCREENSHOTS = Join-Path $run.FullName 'browser'
$env:H5_AUDIT_BATCH = '../data/qa/m3-e4xk77ejjx'
$env:H5_AUDIT_DELIVERY = Join-Path $env:H5_AUDIT_BATCH 'downloads.json'
$env:H5_DELIVERY_DIR = '../交付'
$env:H5_AUDIT_FAULT = '../data/qa/eb37dbafd029'
$env:H5_AUDIT_CATS = 'c2b4a8bf-3b95-43b6-b9a6-65b82603e2d2'
$env:H5_AUDIT_3D = '81405752-0bba-4a87-ac27-b1ca474024f5'
$env:H5_SPATIAL_PREVIEW = 'd9348df0-913f-4efc-8516-69f87294dbe2'
$env:H5_AUDIT_ZIP = '0d1a5ea9-9478-4d56-950a-47167644b47b'
$collected = uv run --locked pytest --collect-only -q -W error
if ($LASTEXITCODE -ne 0) { throw '收集测试用例失败' }
$collected | Where-Object { $_ -like 'tests/*.py::*' } | Set-Content -Encoding utf8 -LiteralPath (Join-Path $run.FullName 'collected.txt')
$report = Join-Path $run.FullName 'regression.xml'
uv run --locked pytest -q -W error --tb=short --durations=10 --junitxml $report
~~~
