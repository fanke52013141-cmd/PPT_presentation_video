# 当前 Agent 契约接入

本页描述已实现的 API 5.5.0 接入方式，URL 命名空间仍为 `/api/agent/v1`。能力清单与测试覆盖见 `capability-matrix.md`、`feature-coverage.md`。升级后请重新读取能力详情及其 `contract_revision`，不要用旧指纹盲目重放写操作。

## 批注、自动制作与导出（自 5.3 起）

- **分开判断“任务结束”和“页面可用”。** `annotation.jobs.get` 与 `operation.get`（`operation_id=job:{job_id}`）保留原 `status`；结束后另查 `outcome`（`completed`、`partial`、`blocked`、`failed`、`cancelled`、`interrupted`）和 `page_outcomes`。跳过缺语块页、未执行页或超时页不能算成功。重跑后仍需核对的草稿或无法定位的候选继续出现在 `review_slide_ids`；不要把没有生成笔迹当成没有问题。缺少业务结果时不要推断全部完成。
- **只补问题页。** `blocked_slide_ids` 先补素材，`review_slide_ids` 先核对候选，`retry_slide_ids` 只重试其中未成功的页。重试时把范围和新请求键放在 `annotation.jobs.submit` 的 `arguments.payload` 内，例如 `{"operation":"plan","slide_ids":["slide_002"],"request_key":"plan-2-v2"}`。省略范围代表当前项目全页，空数组不是全选。相同账号、项目、请求键及等效请求返回原任务；同键改变范围或参数返回 409 `IDEMPOTENCY_CONFLICT`。网络超时先查原任务，不要直接换键重跑。
- **不替用户改决定。** 老项目无需迁移。用户明确关闭勾画时，一键制作不会因创作包开启勾画而覆盖该决定；手改、禁用和已确认内容受保护。自动制作只把本次成功的新结果纳入自动确认，不把人工草稿当作自动结果。检查 `annotation.summary.get` 的 `readiness.can_render`、`blocking` 和可选 `auto_scope`；批任务成功不能替代最终视频验收。
- **分出口判断。** `video.render` 仅使用已确认且与当前输入一致的时间轴。混合页面仅在现有确认结果有效时可跳过未手改的新鲜 AI 草稿；查看 `readiness.skipped_ai_drafts` 和 `readiness.skipped_by_slide`，不要把跳过理解为验收通过。手工草稿、过期结果和未完成的自动流程仍阻塞。编辑器可用 `include_ai_drafts: true` 核对草稿，导出不使用它们。PPTX 和字幕不依赖勾画确认，各自检查 `pptx.readiness`、`subtitles.readiness`，不要把视频阻塞当作所有导出失败。
- **不要用百分比判断成功。** 流程事件流进度为 0–1，统一操作进度为 0–100，均计入正在运行节点的进度。视频任务可返回 `render_progress`（阶段、已完成页数、总页数、复用页数和回退标记）；旧任务没有这些字段仍可读取，最终交付以操作状态及产物为准。

## 认证与账号

Agent API 有两种运行态，由环境变量 `PPT_AGENT_API_KEY` 决定：

- **开发态（未设置该变量）**：本地/回环使用默认匿名开放，可用请求头
  `X-PPT-Account-ID` 显式选择操作账号（缺省 `default`）。该形态**不可用于
  非回环地址**——启动器在非回环绑定时会因缺少该密钥而拒绝启动（显式豁免需
  设置 `PPT_AGENT_ALLOW_INSECURE_AGENT_API=1`）。
- **部署态（已设置该变量）**：所有请求必须携带密钥，匿名请求返回
  `401 UNAUTHORIZED`。三种等价传递方式（按优先级）：
  1. `Authorization: Bearer <key>`
  2. `X-API-Key: <key>`
  3. `X-Agent-Token: <key>`
  GET 请求也接受 `?token=<key>` 查询参数，但该形式会进入访问日志，仅在
  无法设置请求头的场景使用。

密钥有两类：

1. **进程级密钥**（`PPT_AGENT_API_KEY` 环境变量）：绑定 `default` 账号，拥有
   全部能力，适合本机自用。
2. **账号级 Agent 令牌**（`accounts.agent_token.create` 创建）：绑定创建时
   指定的账号与 scope 集合，原始令牌**仅在创建响应中出现一次**，服务端只存
   SHA-256 摘要。令牌可随时停用（`accounts.delete` 会使其立即失效）。

scope 模型（2026-10-24 收口后，fail-closed）：

| scope | 覆盖面 |
|---|---|
| `project:read` | 全部 GET 类业务能力（含 accounts.list/current） |
| `project:write` | 除下列特判外的全部写能力 |
| `pipeline:write` | 一键运行/恢复、检查点审批、视频渲染 |
| `artifact:read` | 产物与媒体二进制读取 |
| `account:manage` | 账号创建/改名/删除/预置、默认配置、**Agent 令牌铸造** |

规则：创建令牌时**省略 scopes 只授予 `project:read`**；包含未知 scope 直接
拒绝创建（422），不会静默放宽。持有 `project:write` 的令牌**不能**铸造新令牌
或管理账号（需 `account:manage`，防止自我提权）。账号隔离：令牌绑定账号，
跨账号数据一律 404。

## 限流

Agent 网关按滑动窗口限流：**每客户端 120 请求 / 60 秒**（`/api/agent/v1` 全部
路径，含发现与 invoke）。客户端按认证凭据区分（无凭据时按来源 IP）。超限返回
`429 RATE_LIMITED`，响应携带 `Retry-After` 与 `X-RateLimit-*` 头，错误体
`error.retryable=true` 并给出 `retry_after_seconds`。限流计数在认证之前，
幂等请求同样计入；长时间编排应优先使用 operation 轮询（一次 wait 覆盖多次
状态读取）而不是高频 invoke 重查。

## 发现与调用

1. 读取 `GET /api/agent/v1/meta`，验证 `bootstrap_version` 为 `1`。
2. 使用 `GET /api/agent/v1/capabilities?q=...&domain=...&offset=0&limit=50` 搜索摘要；继续读取 next_offset，直到为 null。
3. 使用 `GET /api/agent/v1/capabilities/{id}` 读取完整输入/输出 Schema、权限、响应类型和 contract_revision。
4. 根据该 Schema 准备参数，用同一个 contract_revision 调用 `POST /api/agent/v1/invoke`。

目录和详情支持 `ETag` / `If-None-Match` 条件刷新；表示未改变时返回无正文的
304。缓存为 `private, no-cache`，每次使用前必须向服务端验证，不能把目录指纹当作
项目状态缓存。AgentClient 自动按服务地址、身份和完整查询区分缓存，并返回独立
对象；重连时可调用 `clear_discovery_cache()` 清除。契约变化后仍须重新理解参数，
客户端不会自动替换调用方指定的 revision 或重试写操作。

```json
{
  "capability_id": "project.create",
  "expected_contract_revision": "从 describe 返回值读取",
  "arguments": {
    "name": "Agent 创建的项目",
    "idempotency_key": "为本次逻辑创建操作生成并保存的唯一键"
  }
}
```

通用调用只支持响应类型为 json 的能力。二进制文件及事件流按详情里的 method/path 通过专用资源传输获取；这些能力返回 invocable=false，不能通过 invoke 下载。

成功结果与领域接口一致，不增加另一层结果包装。错误返回 error.code、message、details、retryable、repair_actions、trace_id，全部错误（含框架层请求校验 422 与认证错误）都是同一信封形状。仍可能出现 code=HTTP_ERROR 的兜底：未匹配路由的 404、方法不允许等真正的框架层异常——遇到的 Agent 应视为自身调用了错误路径，而不是业务错误。

同步项目创建直接返回 project，不再生成无法查询的临时 operation_id。后台任务提交才返回可查询的 operation_id。

CONTRACT_CHANGED 返回 409，details.executed=false，表示未调用业务入口。重新 describe、理解变化并重新准备参数后才能再调用。不要把旧参数配上新指纹直接重试。

网络断连可能意味着操作已经执行。仅对声明支持幂等的操作保留并复用原 idempotency_key，不创建新键盲目重试。发现详情的 idempotency 字段声明支持范围；仍未完成所有领域写入的幂等保证。

支持幂等的写入将键绑定账号、能力、目标资源、规范化参数和当前契约。完成后 7 天内可重放已存响应；过期响应被清理，键墓碑保留并返回 IDEMPOTENCY_EXPIRED。失败分两类：副作用发生前的 4xx 契约失败（参数校验、资源不存在、CAS 冲突）标记为可重试，同键同体重试会重新执行；其余失败与超时的 in_progress 一律返回 OPERATION_OUTCOME_UNKNOWN 并附带 repair_actions（检查原操作状态后换新键重试），不会自动重新执行——长任务（如视频渲染）可能在客户端超时后仍在服务端运行。执行中的重复请求返回 OPERATION_IN_PROGRESS；相同键配不同参数/资源/契约返回 IDEMPOTENCY_CONFLICT。

项目元数据及旁白编辑在产生业务写入前，用数据库 compare-and-swap 抢占项目 revision。同一版本并发编辑只有一个成功，冲突返回 REVISION_CONFLICT；重复保存相同内容不推进版本。其他领域和 Web 编辑尚未统一推进该版本，不能据此宣称跨全系统的并发保护已经完成。

## 错误码全集

全部 Agent 错误共用同一信封：`error.code / message / details / retryable /
repair_actions / trace_id`（HTTP 状态码另计）。机器处理只应依赖 `code` 与
`repair_actions`，不要解析 `message` 文本。

| code | HTTP | 触发场景 | 建议恢复动作 |
|---|---|---|---|
| `UNAUTHORIZED` | 401 | 未带密钥/密钥错误、密钥导出未确认 access token | 检查凭据传递方式 |
| `FORBIDDEN` | 403 | 令牌 scope 不足（含 accounts.* 写操作缺 `account:manage`） | 换用具备所需 scope 的令牌 |
| `RATE_LIMITED` | 429 | 120 req/60s 超限 | 按 `retry_after_seconds` 退避 |
| `VALIDATION_ERROR` | 400/422 | 请求体校验失败、invoke 参数不符合 Schema、资源 ID 含路径分隔符、配置导入内容非法 | 按 `details.errors` 修正请求 |
| `VALIDATION_FAILED` | 422 | 标注结构化编辑的业务校验失败 | 按 `details.issues` 中的 path/code/message 修正；未成功的编辑不能当作已保存 |
| `CAPABILITY_NOT_FOUND` | 404 | capability_id 不存在或已移除 | 重新发现目录 |
| `UNSUPPORTED_TRANSPORT` | 422 | 对 binary/file_upload/event_stream 能力调用 invoke | 按详情 method/path 走专用 HTTP 传输 |
| `CONTRACT_CHANGED` | 409 | `expected_contract_revision` 与当前不符，**未执行**（executed=false） | 重新 describe，理解差异后重准备参数 |
| `NOT_FOUND` / `PROJECT_NOT_FOUND` / `OPERATION_NOT_FOUND` / `ARTIFACT_NOT_FOUND` | 404 | 资源不存在或归属其他账号；任务/产物未知 ID 绝不回退 latest | 确认 ID 与账号；列表接口重新检索 |
| `CONFLICT` | 409 | 业务态冲突（如最后一账号删除被拒） | 按 message 处理前置条件 |
| `REVISION_CONFLICT` | 409 | project revision CAS 失败 | 读取当前 revision 后重试（写操作需新幂等键） |
| `IDEMPOTENCY_CONFLICT` | 409 | 同键不同参数/资源/契约 | 换新键 |
| `OPERATION_IN_PROGRESS` | 409 | 同键同参操作仍在执行 | 轮询 operation 状态，勿重复提交 |
| `OPERATION_OUTCOME_UNKNOWN` | 409 | 上次结果不可得（失败非 4xx、悬挂超时、过期重放） | 检查原操作/项目状态后**换新键** |
| `IDEMPOTENCY_EXPIRED` | 409 | 7 天重放窗口已过（墓碑保留） | 换新键 |
| `CANCELLATION_UNSUPPORTED` | 422 | 该生产者不支持精确取消（现支持 TTS/视频） | 使用生产者自身的取消/等待语义 |
| `OPERATION_UNAVAILABLE` | 503 | 一键运行记录文件不可读/损坏 | 稍后重试；持续出现则检查运行目录 |
| `RENDER_PRECONDITION_FAILED` | 409 | 视频渲染前置门禁未满足（音频、勾画等） | 按 message 与 repair_actions 核对阻塞页；修复后重提渲染（写操作用新幂等键） |
| `OPERATION_FAILED` | 500 | 业务执行失败（非契约问题） | 按 message 排查；写操作按幂等规则重试 |
| `OUTPUT_CONTRACT_ERROR` | 500 | 服务输出不符合契约（**可能已执行**，details.execution_may_have_completed=true） | 先 inspect_operation_before_retry，勿盲目重试 |
| `HTTP_ERROR` | 任意 | 框架层兜底（未匹配路由 404、方法不允许等） | 视为调用了错误路径，核对 method/path |

客户端传输层错误码（`agent_client.transfers`，不来自服务端）：`RESOURCE_TOO_LARGE`、
`RESOURCE_INCOMPLETE`、`RESOURCE_HASH_MISMATCH`、`UNSAFE_RESOURCE_URL`、
`RESOURCE_TRANSFER_FAILED`、`UPLOAD_SOURCE_MISSING`。

`project.delete` 支持 `expected_revision` 和 `idempotency_key`。直接 HTTP DELETE
通过查询参数传递，invoke/MCP 使用发现 Schema 的同名字段，CLI delete 提供对应
选项。删除前检查版本并使用 CAS；携带同一个键重试成功删除会返回原结果，即便
项目已经不存在。删除键在账号和能力内绑定目标与参数，改换项目或 revision 冲突；
提交后结果丢失会报告 `OPERATION_OUTCOME_UNKNOWN`，不再次执行。未携带键的
删除不提供重放保证。此改进不代表其他所有写入已具有同样保证。

## 可见 Step 1–2：文章与分镜规划

API 2.5.0 起开放可见 Step 1（文章）与可见 Step 2（分镜规划）的分步操控，
共 28 个能力。除 LLM 生成类（`storyboard.script.execute`、
`storyboard.visual.execute`、`storyboard.compose`、`storyboard.execute`）
仍按同步业务调用执行外，其余能力均有隔离场景验收。

| 领域 | 能力 |
|---|---|
| 文章设置 | `article.settings.get` / `article.settings.update` |
| 文章结果 | `article.result.get` / `article.result.update`（相同内容保存为 no-op） |
| 模板管理 | `storyboard.templates.*`、`storyboard.prompt_templates.*`（内置模板受保护） |
| 规划配置 | `storyboard.rules.get/update`、`storyboard.prompts.get/update`、`storyboard.preview` |
| 两阶段规划 | `storyboard.script.get/update`、`storyboard.visual.get/update`、LLM 生成用 `storyboard.script.execute` / `storyboard.visual.execute` |
| 合约 | `storyboard.contract.get/update/repair`、`storyboard.compose`、`storyboard.skeleton.submit` |

推荐流程：`source.set` → `storyboard.script.execute`（或 `script.update` 手工编辑）→
`storyboard.visual.execute`（或 `visual.update`）→ `storyboard.compose` →
`storyboard.contract.get` 读取 `contract_sha256` 基线 → 后续修改一律带
`expected_contract_sha256` 调 `storyboard.contract.update`。

合约保存是 CAS 写入：基线不匹配返回 409 且零副作用；相同内容保存返回
`changed=false` 并保留全部下游工作；`slides` 内部字段由业务规划层归一化校验，
契约 Schema 只声明信封。手动模式可跳过 LLM：`storyboard.skeleton.submit`
直接用"标题 + 演讲稿"生成静态页合约并将项目置为 manual 模式。

## 全域分步操控（API 2.6.0）

2.6.0 起全部业务域开放分步能力，共 273 个能力。按可见步骤：

| 步骤 | 能力域前缀 | 说明 |
|---|---|---|
| Step 1–2 | `article.*` / `storyboard.*` | 文章与分镜规划（CAS 合约写入） |
| Step 3 | `image.*` / `style.*` / `global_style.*` / `ip.*` | 图片生成/上传/候选/确认、项目风格、参考图、模板、IP 角色 |
| Step 4 | `mask.*` | AI Mask 标注、Manifest 草稿/终稿、精确预览 |
| Step 5 | `narration.*` / `tts.*` / `media.*` | 旁白、TTS（含音频确认门禁）、背景/字幕设置 |
| Step 6 | `annotation.*` | 勾画标注设置、结构化补丁、任务、预览 |
| Step 7 | `digital_human.*` | 可选数字人配置、任务与产物 |
| Step 8 | `video.*` / `pptx.*` / `subtitles.*` | 视频集合、PPTX 导出任务、SRT 字幕 |
| 横向 | `settings.*` / `credentials.*` / `connections.*` / `course.*` / `config.*` / `accounts.*` / `diagnostics.*` / `project.impacts.*` 等 | 设置、凭据、模型连接、课程库、创作配置包、账号、诊断、影响决策 |

传输约定：JSON 业务调用走 `POST /invoke`；二进制下载与 multipart 上传声明为
`binary` / `file_upload` 传输，发现详情 `invocable=false`，按详情里的
method/path 走专用 HTTP 传输，不能用 invoke 下载或上传。自由形态的业务载荷
使用 `payload` 信封字段，字段级校验仍由 source-owned 服务负责；
`project.change_preview` 提供合约变更的只读影响预检。

## 数字人讲师（API 4.4.0）

可见 Step 7 可选择 `latentsync`（上传人物视频并按已确认旁白对口型）或 `upload`（直接上传成品视频）。数字人是可选步骤。
`digital_human.config.get/update` 共享 Web 的配置、校验与来源失效规则。

| 字段 | 取值 / 默认 | 说明 |
|---|---|---|
| `enabled` | 布尔 / `false` | 是否在输出中使用讲师窗口 |
| `mode` | `latentsync` `upload` / `latentsync` | 对口型或直接上传 |
| `sync_mode` | `fast` `accurate` `detailed` / `fast` | 分别为 12 步加速、20 步加速、30 步无 DeepCache；细致档耗时更长 |
| `avatar_id` | 字符串 | 当前项目已上传并验证的底片 |
| `upload_start_sec` | 非负数 / `0` | 成品视频取画面起点 |
| `upload_short_video_policy` | `reject` `loop` / `reject` | 成品视频短于旁白时的处理 |
| `shape` / `circle` / `video` / `position` / `border` | — | 窗口布局和样式 |

切换质量档位会使既有讲师结果需要重新生成，旧视频保留；重复保存相同值是 no-op。生成需要选用本项目底片和已确认旁白。生成任务通过 `digital_human.generate` / `digital_human.slide.generate` 提交，并通过 `digital_human.jobs.get` 查询；结果未知时检查原任务，不使用新幂等键盲目重试。上传素材和下载视频属于文件传输，按发现目录中的 HTTP 契约操作。

`digital_human.config.get` 的 `audio_ready` 逐页核对旁白、语音配置和合成状态；`audio_export_issue` 给出阻塞原因。直接上传时，`output_readiness.duration_sec` 是素材秒数，`expected_duration_sec` 是禁止循环时的课程秒数；未知时为 null。关闭数字人不要求准备讲师视频。

`digital_human.audio.export` 和 `digital_human.audio.file` 均拒绝过期、缺失、合成中或无法核验语音配置的音轨（409）。先到第 5 步补齐提示页，再重新导出。无需为单独导出而提前确认整段音频。

`digital_human.audio.export` 默认按最终视频逐页时间线导出，页面时间线改变后需重新导出并生成讲师视频。设置 `align_to_video=false` 只用于按固定间隔导出音频，不能用于整段数字人生成。结果由后台恢复并发布；`publication_failed` 表示结果保存失败且可继续查询同一任务重试。

## 精确产物与二进制下载

`artifacts.list` / `artifact.get` 的已注册产物使用
`ppt://projects/{project_id}/artifacts/{artifact_id}`，不会把旧视频替换为最新成片。
MCP 读取该资源返回元数据及受控下载路径，不把视频编码到工具文本中。
`artifact.get` 计算当前文件的 SHA-256；文件不可用时为 null。图片和音频的 ID
按项目内相对路径区分，同名页面文件不会相互覆盖；同一路径更新后以新 hash
识别当前内容，因此 ID 本身不承诺字节不可变。

```powershell
python -m cli.pptctl artifact download --project <project_id> --artifact <artifact_id> --out video.mp4
```

CLI 默认使用详情 hash 校验，支持 `--sha256` 指定预期版本和 `--max-bytes`
设置上限（默认 1 GiB）。AgentClient 的 `download_file(path, destination, ...)`
按 64 KiB 分块读取；只接受 `/api/agent/v1/` 资源路径，拒绝跨域重定向。
完整长度、大小上限和可选 hash 均通过后才原子替换目标文件；失败保留原文件。
当前仅补齐读取/下载，统一上传及所有领域版本控制仍待实现。

## 精确任务与恢复

TTS 通过现有异步服务提交，返回 `job:<job_id>`；视频返回持久化渲染任务对应的 `job:<task_id>`。一键生产返回 `pipeline:<run_id>`。这些 ID 可原样传给以下能力：

| 能力 | 用途 |
|---|---|
| operation.get | 查询指定项目下的精确任务，未知 ID 返回 404，绝不回退到 latest |
| operation.list | 分页汇总持久任务和一键生产历史 |
| operation.cancel | 对指定 TTS/视频任务请求安全停止；其他生产者明确返回 CANCELLATION_UNSUPPORTED |

查询与列表直接读取源任务存储，不维护第二份任务终态。`local_jobs` 的恢复仍由各生产者负责：例如 TTS 将遗留 running 标 interrupted、queued 重新排队。新一键运行的完整历史保存于 `planning/one_click_runs/<run_id>.json`，当前状态文件作为工作区镜像；进程失去 worker 的运行会在精确查询中报告 interrupted。已存在且从未保存过历史的 ID 不会凭空重建。

accepted=true 仅表示接受停止请求。运行中的上游请求或渲染阶段会到安全边界才停止；queued TTS 若成功从队列取消，可直接读到 cancelled。读取 cancellation_supported 与 cancellation_requested 判断当前可控性；任务结束后重复取消返回 accepted=false 及真实终态。

状态包含 queued、running、waiting_for_review、waiting_for_user、succeeded、failed、cancelled、interrupted、unknown。unknown 保留 raw_status，客户端等待工具立即要求检查，不无限轮询。结果不会直接泄露内部任务 payload，只提供状态、错误、时间与产物引用。

```powershell
.\.venv\Scripts\python.exe -m cli.pptctl operation list --project <project_id>
.\.venv\Scripts\python.exe -m cli.pptctl operation get --project <project_id> --operation-id job:<job_id>
.\.venv\Scripts\python.exe -m cli.pptctl operation wait --project <project_id> --operation-id job:<job_id> --timeout 300
.\.venv\Scripts\python.exe -m cli.pptctl operation cancel --project <project_id> --operation-id job:<job_id> --contract-revision <operation.cancel的当前指纹>
```

等待超时只结束本地等待，不会取消服务端任务。一键内部等待超过上限也不等于子渲染失败：用原 `pipeline:<run_id>` 查询，仍以它绑定的渲染任务 ID 为准，不要先发起一份新的渲染。一键流程可用 `pipeline.pause` 在安全边界暂停；标注/PPTX 等生产者的统一取消、所有同步生成的持久任务化属于后续范围。

## MCP

```powershell
.\.venv\Scripts\python.exe -m mcp_server
```

连接地址由 PPT_AGENT_API_URL 指定，认证优先使用 PPT_AGENT_API_KEY。固定工具为：

- ppt_capabilities_search：搜索运行服务的当前目录。
- ppt_capability_describe：读取当前能力详情。
- ppt_capability_invoke：传入 capability_id、expected_contract_revision 和 arguments。

业务能力更新后，固定工具仍可使用。初始化只验证发现协议，业务版本号变化不要求更新 MCP 代码。常用命名工具使用本地展示的 Schema 对应的指纹，服务端变化会返回明确错误；此时使用固定工具重新发现。

## CLI

```powershell
.\.venv\Scripts\python.exe -m cli.pptctl capability list --domain project
.\.venv\Scripts\python.exe -m cli.pptctl capability show project.create
.\.venv\Scripts\python.exe -m cli.pptctl invoke project.create --contract-revision <describe返回的指纹> --arguments-file create-project.json
```

JSON 参数文件作为 UTF-8 保存。密钥通过环境变量设置。通用 CLI 调用要求明确传入刚读取的指纹；不自动更新过期指纹或自动重试写入。

## 开发与检查

业务入口覆盖决策在 `config/agent_features.json`。新入口或路由变化未登记时检查失败。pending/partial 是待实现范围，不表示已开放。

```powershell
.\.venv\Scripts\python.exe scripts/check_agent_coverage.py
.\.venv\Scripts\python.exe scripts/generate_agent_contracts.py
.\.venv\Scripts\python.exe scripts/generate_agent_contracts.py --check
.\.venv\Scripts\python.exe -m pytest checks/agent -q
```

最终宣布全功能开放前，必须通过 `scripts/check_agent_coverage.py --require-complete`。部分数字人能力仍缺目标 GPU、口型同步或完整导出验收；请以 `feature-coverage.md` 中的 `partial` 标记为准，不能把契约检查通过当作真机验收。

当前每项 JSON 能力必须有显式 adapter，adapter 由服务端代码登记，客户端无需增加分支。不能把任意 Python 函数名或 URL 当作外部调用目标。

### 创作包、项目覆盖与可恢复的生图冲突

- 项目记录的 `creation_config.content_hash` 是建项时有效快照的摘要，不是实时包版本。
  活动创作包的更新会传递到引用项目的未覆盖项；显式项目覆盖仍优先。
  归档或移除创作包会解除账号默认选择，旧项目仍可使用其建项快照。
  绑定快照不可读时返回可恢复错误，不自动改用另一套全局提示词和模型。
- 配置导入结果的 `missing_model_credentials` 统计引用存在、但未配置的模型凭据。
  脱敏包不会携带秘密；导入后仍可查看和修复缺凭据的模型连接。
- 生图已经发给提供商、但结果因项目变化没能应用时，Agent 返回
  `IMAGE_GENERATION_ALREADY_SUBMITTED`。原幂等键不得再次触发生图；
  先检查原操作与项目当前状态，再决定是否以新意图明确重试。

### 账号权限、协议参数与备份事务

- 本地无令牌路径仅适用于回环部署或显式不安全模式；一旦提交无效 Agent 令牌，不再使用默认账号。
  项目数字人健康检查需要对应的项目读取权限。全局设置写入、全局连接写入和跨账号配置备份需 `account:manage`。
- Web 应用访问令牌与 Agent 令牌可以不同。SDK 使用 `AgentClient(app_token=…,
  agent_token=…)`，CLI 使用 `--app-token` 和 `--token`，MCP 使用
  `PPT_STUDIO_ACCESS_TOKEN` 和 `PPT_AGENT_API_KEY`；只配置一份凭据时保留单 Bearer 请求。
  提供商凭据必须能被本地运行时取回，不是单向哈希；普通接口只显示脱敏元数据。
  POSIX 存储文件仅向本地文件所有者开放；Windows 依赖运行账号的数据目录 ACL。
  明确选择导出密钥后的 ZIP 包有可取回的值，应单独保管。
- 直接 HTTP 和 invoke 使用统一的参数名称：项目过滤 `status_filter`、创作包过滤
  `include_archived`、凭据过滤 `include_disabled`。删除全部图片的选项在请求体，
  不是查询参数。指定创建配置版本按精确编号读取；已存在历史可读，普通保存不增生版本。
- 配置 JSON / invoke 请求在解析前执行配置大小上限；ZIP 的文件大小以及解压内容分别限制。
  导入时先校验，账号和全局设置在同一事务提交，文件在异常时从暂存副本恢复。
  导入硬中断仍建议先核对现有备份，不把文件补偿等同于崩溃后跨资源自动重放。
- MCP 的视频资源为 JSON 下载描述，真正视频仍通过声明的二进制路由下载。
  产物列表保留完整 ID；数字人视频显示可用、待生成、已过期状态。

### 当前可交付版本与对应的字幕

- `pipeline.status` 的 `run_status` 代表该次运行的历史状态；额外读取 `delivery_state` 和 `current_video` 判断项目现在能否交付。不要用上次任务的完成标记保证历史视频仍适用于新稿件。
- `video.latest` 只下载当前完整视频；明确查看历史版本用 `video.list` 再按原文件名调用 `video.download`。若最新接口返回 409，先解决输入变更，不用历史文件掩盖过期。
- 产物的 `subtitle_available` 为真时，`subtitles.download` 传这个视频的 `artifact_id`。调速版会得到对应时间轴。无快照的历史版不退回到当前稿。省略产物 ID 仍只下载当前项目的原速 SRT。
- 为已有项目应用配置包时，先读取当前 `expected_revision` 与用户确认的配置包内容指纹 `expected_config_hash`；应用与普通项目设置更新分开，不隐式启动任务。
