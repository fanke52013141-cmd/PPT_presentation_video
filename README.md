# PPT Presentation Video

本项目把文章转换为 PPT 风格讲解作品，提供本地 Web 界面完成分镜、图片、Mask、旁白、音频、视频渲染和图片型 PPTX 导出。

## 后续开发重点

- [2026-10-21 开发交接与验证状态](docs/HANDOFF_2026-10-21.md)：已完成的勾画与 Mask 改动、真实闭环证据、部署提醒和后续精准度优先级；以此文档了解当前进展。
- [勾画标注模块开发与验收交接](docs/plans/勾画标注模块开发与验收交接.md)：独立模块的实施契约，包含导航与 UI、代码/数据边界、API、分阶段开发、验证和最终回归，可直接交给开发 Agent 使用。
- [勾画优化方案](docs/plans/勾画优化方案.md)：早期方案与验收依据；实现进展和剩余工作参见最新交接文档。

## 本地启动

Windows 先安装 Python 3.13，再运行 `.\run_local.ps1`（也可双击 `start_here.bat`）。启动器使用
`requirements.lock`，仅在依赖清单变化或上一次未完成时同步 `.venv`。服务就绪才打开浏览器，默认
[http://127.0.0.1:8000](http://127.0.0.1:8000)，也可用 `PPT_STUDIO_PORT` 设置端口。相同数据
目录只允许一个实例；再次启动会提示已有地址。`停止.bat` 只请求此安装启动的实例退出。

手动启动（按 [.python-version](.python-version) 选择解释器）：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe start_server.py --open-browser
```

使用画面内字幕、分层动效、勾画或配乐等动态效果时，源码安装请先备好 Node.js，
在 `scripts/remotion` 目录依次执行 `npm ci` 和 `npx remotion browser ensure`。
已有兼容的 Chrome / Chromium 时，可用 `PPT_STUDIO_REMOTION_BROWSER` 指定可执行文件绝对路径，代替第二条命令。
无画内字幕、配乐和覆盖动效的整页静态项目，在音频从页首播放且保留默认逐页缓存时可只用 FFmpeg 合成，独立 SRT 仍可导出。

`requirements.txt` 只用于有意刷新依赖；刷新后更新锁定文件和完整回归。网络、存储、可选数字人及
FFmpeg 配置见 [环境变量](docs/environment.md)。

## 用户流程

**一键生成视频**：新建项目时选「自动模式」并粘贴文章，点击「创建并生成视频」；也可先建草稿，在第 1 步输入文章或根据话题生成文章，再点击「生成视频」并确认。仅想保存文章、自己规划分镜时，点「进入分镜规划」。调用模型可能产生费用。

打开已有项目、切换到自动模式都不会启动新任务。点击侧栏「一键生成视频」查看进度、处理预检查提示或「智能继续」。手动模式须先切换为自动模式；若创作配置指定了暂停点，任务会在对应阶段等待确认。

完整版有 8 个固定可见步骤，后端仍使用既有内部编号。界面与一键进度共享
[`static/flow.js`](static/flow.js)；下表列出两套编号，便于对照日志和接口。

| 用户可见步骤 | 内部 API / 产物阶段 | 主要产物与用户动作 |
| --- | --- | --- |
| Step 1 导入文章 | Step 1 import | 手动导入或从主题生成 `inputs/article.md` |
| Step 2 分镜规划 | Step 2 storyboard / visual contract | 编辑讲稿分镜和可视化，`planning/visual_contract.json` |
| Step 3 图片生成 | Step 3 images + Step 4 image confirmation | 生成或上传每页图片，再确认；`slides/<slide_id>/visual_draft.png` |
| Step 4 AI Mask 标注 | Step 5 reveal manifest / mask assets | 多模态关联画面与讲稿；`reveal_manifest.json`、Reveal 图层 |
| Step 5 旁白与音频 | Step 6 narration + Step 7 TTS/audio confirmation | 编辑旁白、生成并试听确认；旁白、音频、字幕与时间轴 |
| Step 6 勾画标注 | Step 10 annotation settings / OCR / planning / confirm | 保存“确认标注”或“不使用标注”；启用后写入视频，`annotations.json` 与 `annotation_timeline.json` |
| Step 7 数字人讲解 | Step 9 digital-human configuration / jobs | 可选；未启用时不阻塞作品输出，不计入必做进度 |
| Step 8 作品输出 | Step 8 Remotion render / PPTX export | 生成、下载和管理 MP4、调速版或图片型 PPTX |

视频与 PPTX 的后台任务保存在本机 SQLite。刷新可恢复任务查看，异常退出后的未完成任务会标为
已中断或已取消，可重新执行。成功产物与登记记录同步发布、删除。

### Windows 便携版

用 `scripts/prepare_portable_runtime.ps1 -DryRun` 查看准备项，再执行该脚本补齐内置运行时；
另需 `scripts/remotion` 的锁定 Node 依赖、离线 Windows Chromium 和有分发许可的字体。
`scripts/build_portable_package.ps1` 默认构建**公开分发版**，不从当前安装读取账号、令牌、API 凭据、
本地模板或历史项目。显式使用 `-PrivateMigration` 才会加入个人设置与凭据，同样不包含历史项目，
不要把私人迁机包发给他人。便携版没有可选数字人和本地 ComfyUI/IndexTTS；复制后的旧创作包会清除不可用的数字人暂停点，作品输出仍称第 8 步。

## 当前 Mask 渲染规则

当前使用 `exact_rle_mask_with_manual_corrections_v6`：自动像素标注为主，手动工具作为兜底：

- 没有 Mask：直接显示完整图片。
- 图片生成提示词强制要求外围背景为纯白色。
- AI 先检测连通像素组件，再结合分镜和演讲稿确定语义锚点；正文、装饰和细小边缘组件会确定性归入最近的旁白语块。
- 自动标注写入精确 `row_runs_v1` RLE；每个像素只能属于一个语块，质量门禁要求覆盖率至少 99.5%、零未分配组件、零跨组重叠。
- 图像内部被内容包围的白色不会被抠除。
- 非白色内容按原图保留；边缘只做少量抗锯齿透明度和白边去色。
- 不使用原图作为背景。
- Reveal 构建阶段直接消费精确 RLE，并在其上按顺序应用手动画笔或橡皮修正。
- Mask 页面默认展示自动结果，同时保留添加语块、画笔、橡皮、删除和清除当前页作为人工兜底。
- 每次渲染前都会清理并重建 Reveal 与 Remotion 运行时素材。

生产构建顺序：

```text
visual_draft.png
-> 自动元素检测 + 多模态演讲稿关联
-> reveal_manifest.json（精确 RLE + 可选手动修正 strokes）
-> scripts/build_reveal_scene.py
-> scripts/bind_reveal_timeline.py
-> scripts/build_remotion_props.py
-> Remotion ArticleVideo
```

## 主要目录

```text
server.py                  FastAPI 后端
static/                    本地 Web 前端
scripts/build_reveal_scene.py
                           外围白底与兼容 Mask strokes 构建器
scripts/bind_reveal_timeline.py
                           将 Reveal 事件绑定到音频时间
scripts/build_remotion_props.py
                           生成 Remotion 配置并复制运行时素材
scripts/remotion/          Remotion 视频工程
checks/                    回归检查
runs/                      本地项目运行数据，不提交
outputs/                   本地交付文件，不提交
```

## 系统设置

界面支持配置：

- 文本模型 Base URL、API Key、模型、温度和最大 Token。
- 生图 Base URL、API Key、模型和图片尺寸。
- MiniMax TTS 地址、API Key、模型、音色、语速、音量和音调。
- 图片生成页可设置最终视频背景色，默认 `#FEFDF9`。

设置保存在本机数据库中。不要把真实凭据写入 Git。

Step 3 的原生生图、候选图应用和本地上传都会写入逐页 `visual_provenance.json`。
生产校验默认接受 `codex_image_gen` 和 `openai_compatible`；如发布规范不同，可通过
`PPT_STUDIO_PRODUCTION_IMAGE_PROVIDERS` 或重复传入 `--allowed-image-provider` 明确配置。
日常渲染默认也要求逐页 provenance 完整，允许范围可用 `PPT_STUDIO_RENDER_IMAGE_PROVIDERS` 调整；
历史图片缺少 provenance 时需要在 Step 3 重新生成或重新上传，系统不会伪造来源记录。

### 安全模式说明

默认模式面向本机开发和本地使用。若把服务暴露到局域网或公网，必须开启运行时访问控制和密钥脱敏：

```bash
export PPT_STUDIO_ACCESS_TOKEN="replace-with-long-random-token"
export PPT_STUDIO_ALLOWED_ORIGINS="https://studio.example.com"
export PPT_STUDIO_ALLOWED_HOSTS="studio.example.com"
python server.py
```

默认仅允许同源浏览器访问，跨域来源必须显式加入白名单；浏览器写请求还必须携带应用专用请求头。`/api/settings` 和普通配置导出默认隐藏密钥，只有带明确确认值的独立 POST 接口可以导出密钥。历史 runtime bridge 迁移计划见 `docs/runtime_hotfixes_and_security.md` 和 issue #7。

## 数据库迁移与下游失效

- 正常启动由 `database_migrations.py` 依次执行 `migrations/NNNN_name.sql`，不再使用 `create_all` 或启动时手写 `ALTER TABLE` 维护生产库。
- 每个迁移的编号、名称、SHA-256 和执行时间会写入 `schema_migrations`；迁移失败时 SQL 与版本记录一起回滚。
- 已发布的迁移文件不可修改。新增数据库结构时继续添加连续编号的 SQL 文件；checksum 不一致或数据库含有当前代码未知的版本时，应用会拒绝启动。
- 旧版两列迁移标记表会按实际表和字段安全接管，不重复创建已有结构，也不删除项目数据。
- 编辑文章、分镜、图片、Mask、旁白、字幕样式或视频背景后的派生文件清理与步骤降级，由 `invalidation_service.py` 统一决定。服务本身不提交数据库，API 路由在文件与状态更新成功后只提交一次。

## 验证

CI 与本地以 `scripts/run_checks.py` 为统一入口。`--level quick` 跑优先检查；
`--level full --with-remotion` 另跑全部 Node/Chromium、预览 bundle 内容比较、完整 pytest、
TypeScript 和 Agent 契约。浏览器加载真实前端、拦截外部 URL，API 使用假响应；不会调用真实
LLM、图像、TTS 或进行收费渲染。默认测试库、业务数据、日志和运行目录都是一次性的，不能用
环境变量误指到正在运行的应用。

在 Windows PowerShell 装好开发依赖，再验证：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
npm --prefix scripts/remotion ci
$browserTests = Join-Path (Get-Location) ".tmp\ppt-playwright"
$env:NODE_PATH = Join-Path $browserTests "node_modules"
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $browserTests "browsers"
npm install --prefix $browserTests --no-audit --no-fund playwright@1.62.1
node (Join-Path $env:NODE_PATH "playwright\cli.js") install chromium
.\.venv\Scripts\python.exe scripts\run_checks.py --level full --with-remotion
```

Linux 如果要约束 Python 原生扩展和子进程也完全不能外连，在安装依赖之后运行
`python scripts/run_checks_offline_linux.py python scripts/run_checks.py --level full --with-remotion`。
这需要可用的 Linux 用户/网络命名空间，测试 URL 只允许新命名空间的回环。只验证前端可使用
`--frontend-only --with-remotion`。没有 Chromium 或其他必要依赖时，完整验证应明确报失败，
不得计作通过。CI 的 Agent 版本检查比较 PR 基线，而不只比较已提交的 HEAD。

验证已有运行项目：

```powershell
.\.venv\Scripts\python.exe scripts\validate_reveal_scene.py `
  --run-dir runs\<run_id> `
  --repo-root .

.\.venv\Scripts\python.exe scripts\validate_run_assets.py `
  --run-dir runs\<run_id> `
  --repo-root . `
  --require-layered
```

## Git 范围

提交应用和可复用代码；不要提交：

- `runs/**`
- `outputs/**`
- `logs/**`
- `data/**`
- 音视频、字幕、API Key 或 `.env`

## 维护注意事项

- `sitecustomize.py` 已删除；Manifest 对齐、子进程超时和校验器 JSON 处理都已迁入正式源码。不得重新引入 Python 自动启动补丁或全局 `subprocess.run` 替换。
- AI Mask 与项目样式的兼容模块仍由正式启动路径显式注册，后续继续按服务边界迁出。
- 新修复优先落在 `server.py`、`static/**` 或正常启动路径中；只有无法安全改大文件时才使用 runtime bridge。
- 已合并且相对 `main` 没有 ahead commits 的临时分支可以清理。
- `scripts/remotion` 已提交 `package-lock.json`；可复现验证应使用 `npm ci`。
