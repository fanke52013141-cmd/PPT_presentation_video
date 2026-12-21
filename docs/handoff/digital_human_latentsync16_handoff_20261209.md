# 数字人极简终极方案交接文档：真人实拍底片 + LatentSync 1.6（RTX 5080 16G 待真机验收）

> **日期**：2026-12-09  
> **待验收硬件**：单机同机部署（PPT Studio + LatentSync 1.6 运行在同一台 **RTX 5080 16GB** Windows 主机）
> **最终架构决策**：**彻底移除所有动作迁移与旧引擎**（LivePortrait、MuseTalk 1.5、ComfyUI / Wan-Animate-2 / Wan2.2 S2V / InfiniteTalk），全系统收敛为唯一最快、最清、最稳的生产主线：
>
> **`2–3 分钟真人实拍底片（25fps，硬盘永久复用）` + `字节 TTS 干净音频（44.1k/16bit WAV）` → `LatentSync 1.6（512 高清对口型）` → `Remotion 合成`**

---

## 一、为什么这是当前最优、最快、最稳的方案

| 维度 | 实拍底片 + LatentSync 1.6（本方案） | 照片 + 动作迁移 + 对口型（已弃用） |
| --- | --- | --- |
| **建库耗时** | **3 分钟**（手机架三脚架一次实拍 3 分钟，永久存硬盘） | 30 分钟–数小时（需要跑 14B 视频扩散模型） |
| **画质与真实度** | **100% 真人原生 1080p**，手指/皮肤/眼神/衣褶零 AI 畸变 | 480p 放大、易出现手指畸变、闪帧、身份轻微漂移 |
| **日常生成速度** | **1–2 分钟出 1 分钟成片**（`12 步 + DeepCache`，仅推理当前页秒数） | 同为 1–2 分钟，但前置换动作/换装成本极高 |
| **环境与显存复杂度** | **极简**：只需 1 个独立 LatentSync 1.6 `.venv`，16G 显存需实测，零 ComfyUI 依赖 | 需维护 ComfyUI + 量化模型 + 跨进程显存释放 |
| **动作丰富度** | 3 分钟实拍按页连续时间窗裁切，整期课动作**自然连贯、零重复** | 依赖短切片拼接 |

---

## 二、核心运行机制：3 分钟底片如何做到“动作不重复 + 速度最快”

### 1. 底片一次入库、关机永久复用
- 用户上传一次 2–3 分钟真人实拍底片视频后，系统在入库时用 `ffmpeg` **一次性规范化为 25fps H.264 `yuv420p` 静音底片**并存盘于 `data/digital_human/avatars/<avatar_id>/base_25fps.mp4`（同时记录精确时长 `duration_sec` 与 `sha256`）。
- 存在全局 `data/` 目录，**关机重启、新建其他课程项目全部永久复用**，永不重复转码。

### 2. 按页顺序时间窗裁切（Sequential Window Slicing）
- 生成第 `i` 页数字人时，先读取当前页已确认的字节 TTS 旁白时长 `dur_sec`（例如第 1 页 16s、第 2 页 22s、第 3 页 19s）；
- 按累计偏移 `offset_sec` 从 `base_25fps.mp4` 中精准裁切出 `[offset_sec, offset_sec + dur_sec + 0.1s]` 的短片段 `segment.mp4`（例如第 1 页取 `0–16s`、第 2 页取 `16–38s`、第 3 页取 `38–57s`；若课程总长超过底片时长，在页边界自然取模回绕 `offset_sec % base_duration`）；
- **核心收益**：
  1. **只算需要的秒数**：180 秒底片配 16 秒旁白，LatentSync 1.6 只推理这 **16 秒**（约 15–25 秒完成），绝不浪费算力；
  2. **整期课零重复**：3 分钟底片足以覆盖整期 3 分钟课程，讲师动作从头到尾 100% 真实自然；
  3. **单页改稿秒级重跑**：只改第 3 页文案时，只重跑第 3 页这 19 秒，其他页面缓存原封不动。

### 3. 音频质量与无损音轨回填
- 喂给 LatentSync 1.6 前，把确认后的字节 TTS 音频转为 **44.1kHz / 16-bit PCM WAV**（干净干声、无 BGM、无混响，避免 MP3 有损压缩损伤中文齿音与爆破音细节）；
- LatentSync 1.6 推理输出无声/重采样视频后，用 `ffmpeg -map 0:v:0 -map 1:a:0 -c:v copy -c:a aac -shortest` **无损合回原版高音质 TTS 音轨**，强校验音画时长误差 `<= 0.25s` 后原子发布。

---

## 三、代码库精准瘦身与改造清单（彻底清除其余方案）

> 当前仓库基线：`main` 分支（已推送 `dc2726c`）。

### 1. 彻底删除的文件与模块（零残留）
- **删除文件**：
  - `digital_human_motion.py`（旧 LivePortrait 动作迁移模块）
  - `digital_human_portrait_service.py`（旧 LivePortrait + MuseTalk 编排模块）
  - `presenter_templates/lecturer_default.mp4`（旧动作驱动模板）
  - `checks/test_digital_human_motion.py`（旧动作迁移单测）
- **清除全部历史/冗余引用**：
  - 删除 **LivePortrait**、**MuseTalk 1.5**、**ComfyUI**（`/comfyui/workflow` 路由与模板读写）、**Wan / InfiniteTalk / `motion_source`** 相关常量、路由、前端选项与旧测试代码。

### 2. 保留不动的核心资产
- `digital_human_job_submission.py`：输入音频快照、幂等重试保护、并发锁与状态保护（移除 `driving_path` 快照分支即可）
- `digital_human_impact.py`：下游失效与状态联动
- `digital_human_audio_service.py`：整片音频拼接与指纹校验
- Remotion 合成侧（画中画圆形/矩形窗口、位置、缩放、边框）：**零改动**

### 3. 精简改造清单（共 6 个核心文件）

| 文件 | 改造目标 | 具体改动 |
| --- | --- | --- |
| `repository_paths.py` | 精简外部模型路径 | 删除 `PORTRAIT_ASSETS_DIR`、`LIVEPORTRAIT_REPO`、`MUSETALK_REPO`、`DEFAULT_PORTRAIT_MOTION_VIDEO`、`PORTRAIT_CACHE_DIR`；新增 `LATENTSYNC_REPO`（默认 `D:/PPT_Studio_Assets/LatentSync`）、`LATENTSYNC_PYTHON`、`LATENTSYNC_CONFIG`（`configs/unet/stage2_512.yaml`）、`LATENTSYNC_CKPT`（`checkpoints/latentsync_unet.pt`） |
| `digital_human_contracts.py` | 精简模式枚举 | `DigitalHumanMode` 收敛为 **`latentsync`**（默认：实拍底片 + LatentSync 1.6 对口型）与 **`upload`**（直接上传成品数字人视频）；删除 `portrait` / `comfyui` / `generate` / `motion_source` 字段 |
| `digital_human_lipsync.py` | 重写为纯 **LatentSync 1.6 适配器** | 1. 删除全部 MuseTalk 1.5 代码；<br>2. 实现 `normalize_avatar_video(src, dst_25fps, ffmpeg)`：上传底片时一次性转 25fps H.264 静音文件并记录时长；<br>3. 实现 `slice_avatar_window(base_25fps, offset_sec, duration_sec, dst_segment, ffmpeg)`：按当前页旁白时长精准裁切底片（支持超长时无缝循环/拼接）；<br>4. 实现 `synthesize_lipsync(base_25fps, audio, output, runtime, *, offset_sec=0.0, sync_mode="fast")`：裁切底片 + 转 44.1k/16bit WAV + 调用 `python -m scripts.inference --unet_config_path configs/unet/stage2_512.yaml --inference_ckpt_path checkpoints/latentsync_unet.pt --inference_steps {12|20} --guidance_scale 1.5 --enable_deepcache` + 无损合回原版 TTS 音轨 + `<= 0.25s` 时长强校验 + 原子落盘 |
| `digital_human_source_service.py` | 精简底片指纹与就绪检查 | 删除 `motion_path` / `motion_summary` / `save_motion_video`；`generation_source_fingerprint` 改为基于 `avatar_id` + `base_25fps.mp4` SHA-256 + `offset_sec` + `sync_mode` |
| `digital_human_routes.py` & `digital_human_service.py` | 精简路由与同机调用 | 移除 `/digital-human/motion`、`/digital-human/comfyui/workflow` 等废弃路由；`/digital-human/avatars` 明确接收 2–3 分钟真人实拍 MP4/MOV 并自动规范化 25fps；`/digital-human/health` 真实检测 LatentSync 1.6 `.venv` + `stage2_512.yaml` + `latentsync_unet.pt` 就绪状态 |
| `static/digital_human_panel.js` & `static/index.html` | 精简 Step 7 面板 UI | 移除“动作模板/ComfyUI工作流”控件，只留 2 个清晰模式：① **实拍底片对口型（LatentSync 1.6）**（上传/选择实拍底片 + 选择 `极速 12 步` / `高清 20 步` + 生成）；② **直接上传成品视频** |

### 4. Agent 契约同步纪律（必须遵循 `AGENTS.md`）
由于本次移除旧模式/废弃路由（`/motion`、`/comfyui/workflow`）并更新 `DigitalHumanMode` 枚举，**必须在同一变更集内完成**：
- 更新 `config/agent_features.json`（移除已删除路由条目）
- 更新 `agent_contract/` 对应模型、`behavior_version` 及 `agent_contract/versions.py`（`AGENT_API_VERSION` 按规范递增）
- 重新生成并校验：
  ```powershell
  .venv\Scripts\python.exe scripts/generate_agent_contracts.py
  .venv\Scripts\python.exe scripts/check_agent_coverage.py
  .venv\Scripts\python.exe scripts/generate_agent_contracts.py --check
  .venv\Scripts\python.exe scripts/check_contract_version_discipline.py
  ```

---

## 四、RTX 5080 16G 目标机极简环境部署指南

> 只需装 **1 个** 独立虚拟环境，无需 ComfyUI、无需 LivePortrait、无需 MuseTalk。

### 1. 环境铁律（Blackwell `sm_120`）
- **NVIDIA 驱动**：≥ `580.x`
- **隔离目录**：`D:\PPT_Studio_Assets\LatentSync`（**路径严禁包含空格或中文**）
- **PyTorch**：必须 **CUDA 12.8 (`cu128`) 或 CUDA 13.0 (`cu130`)** 正式构建
- **严禁安装 `xformers`**：会强制降级 `torch` 导致 `sm_120` 核函数失效
- **装完依赖后必验命令**：
  ```powershell
  D:\PPT_Studio_Assets\LatentSync\.venv\Scripts\python.exe -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_capability())"
  # 必须输出包含 +cu128 或 +cu130，True，(12, 0)
  ```

### 2. 必放权重文件（提前离线下载好）
- `configs/unet/stage2_512.yaml`（LatentSync 1.6 的 512 嘴部配置）
- `checkpoints/latentsync_unet.pt`（1.6 主权重，含中文口型优化）
- 人脸检测器权重 + Whisper 音频编码器权重（放本地缓存目录，运行时断网不卡）

### 3. 待测推理参数（5080 16G）
- **默认日常档（`sync_mode="fast"`）**：`--inference_steps 12 --guidance_scale 1.5 --enable_deepcache`（**待测耗时**）
- **精修终片档（`sync_mode="accurate"`）**：`--inference_steps 20 --guidance_scale 1.5 --enable_deepcache`（**待测耗时**）
- **细致档（`sync_mode="detailed"`）**：30 步、引导强度 1.5，关闭 DeepCache。RTX 5080 上单独测试 5 秒素材约 3 分钟；实际课程耗时和右下角小窗效果需以项目成片验证为准。

---

## 五、3 分钟真人底片拍摄规范（一次拍好、长期复用）

直接拿手机/相机架三脚架拍 **2–3 分钟**，遵守这 5 条就能做到商业级直出：
1. **嘴巴自然微闭或轻微笑**：拍摄时不说话、不张大嘴喊叫，只需自然微笑、正常眨眼、配合节奏轻微点头和做手势，LatentSync 1.6 重绘嘴型最干净自然。
2. **手绝对不要遮挡嘴巴和下巴**：手势幅度适中流畅，一挡住嘴部区域 LatentSync 会糊或跳帧。
3. **固定机位、无剪辑、正面柔光**：三脚架架稳一镜到底，均匀正面补光，避免侧逆光大阴影和镜头晃动。
4. **干净背景 + 合身纯色上衣**：纯白/纯灰墙面或纯色幕布，长发尽量不遮脸。
5. **构图留足头顶与肩部余量**：与 PPT 画面右下角画中画（或半屏讲师位）景别匹配，原生 1080p 录制即可（上传后系统自动统一 25fps）。

---

## 六、后期开发与真机验收 Checklist（约 1.5 天落地）

### Step 1：5080 机器跑通 LatentSync 1.6 单步命令（2 小时）
- [ ] 配好 `D:\PPT_Studio_Assets\LatentSync\.venv`（`cu128/cu130`、无 `xformers`、验出 `(12, 0)`）
- [ ] 用 1 段实拍 15 秒 25fps 视频 + 1 段 15 秒字节 TTS WAV 跑通 `stage2_512.yaml` + `12 步` + `--enable_deepcache`，记录单分钟真实耗时并肉眼确认口型与牙齿清晰度

### Step 2：代码瘦身与 LatentSync 1.6 接入（1 天）
- [ ] 删除 `digital_human_motion.py`、`digital_human_portrait_service.py`、旧模板、LivePortrait / MuseTalk / ComfyUI 全部残留代码与路由
- [ ] 完成 `digital_human_lipsync.py`（25fps 规范化 + 按页时间窗裁切 + 44.1k WAV + LatentSync 1.6 调用 + 原音轨无损回填 + 时长校验）
- [ ] 精简 `digital_human_contracts.py`、`digital_human_source_service.py`、`digital_human_routes.py`、`static/digital_human_panel.js`
- [ ] 同步更新 `config/agent_features.json`、`agent_contract/` 与版本号，跑通全部 Agent 契约校验

### Step 3：自动化测试与端到端真机验收（0.5 天）
- [ ] 重写/跑通 `checks/test_digital_human_*.py` 与 `node checks/test_frontend_quality.js`
- [ ] 真机 5080 全流程验收：上传 1 条 3 分钟实拍底片 → 4 页 PPT（共 ~1 分钟字节 TTS 旁白）→ 按页顺序裁切时间窗跑 LatentSync 1.6 → Remotion 合成成片；确认耗时 **1–2 分钟**、口型精准、牙齿清晰、全程动作无重复且关机重启后底片缓存依旧可用

## 当前实现与验收状态

12 月 10 日核对了目标机。RTX 5080 报告 16,303 MiB 显存，CUDA 12.8 版 PyTorch 2.8.0 的 GPU 矩阵运算已通过，计算能力为 (12, 0)。合入前仍须以官方 1.6 权重完成实际推理，记录可用显存、峰值及耗时。

第 7 步默认使用实拍底片与 LatentSync 1.6，支持 MP4/MOV 底片入库、25 fps 静音规范化、已确认旁白、12/20 步质量档位和直接上传成品。底片和相同内容的上传去重按项目授权。整课任务按页顺序裁切，在底片尾部循环，拼接后回填原旁白并校验时长。合成仍使用现有讲师小窗。旧模式需要重新上传实拍底片，现有成品直传模式继续可用。

Windows 部署配置由 `PPT_DIGITAL_HUMAN_LATENTSYNC_REPO`、`PPT_DIGITAL_HUMAN_LATENTSYNC_PYTHON`、`PPT_DIGITAL_HUMAN_LATENTSYNC_CONFIG`、`PPT_DIGITAL_HUMAN_LATENTSYNC_CKPT` 提供。安装好外部环境后运行 `scripts/start_digital_human_stack.ps1`。健康检查验证推理脚本、解释器、配置和模型文件是否存在。官方标注 1.6 推理显存最低 18 GB，RTX 5080 16 GB 的实际显存峰值、口型质量与吞吐仍待真机验收。见 [LatentSync 官方说明](https://github.com/bytedance/LatentSync#-inference)。

Agent API 4.0.0 使用 `latentsync` 和 `upload` 两个模式。实拍底片仍经 avatars 上传，动作模板和数字人 ComfyUI 工作流入口已移除。FFmpeg 媒体链路可在模型替身下验证，真实模型场景在能力覆盖表标记为 partial。

## 画质调整

底片规范化、按页截取和最终页片段编码使用 H.264 CRF 16，减少反复编码带来的细节损失。已保存的旧底片仍使用先前版本的编码质量，重新上传原始视频可生成新的高质量底片。使用同一 720p 素材和 5 秒旁白在 RTX 5080 上实测，12 步耗时 59.0 秒，20 步耗时 78.5 秒。两者的同一时刻抽帧中，背景细节较旧输出改善，嘴部细节仍受模型重绘和源画面人物尺寸限制。口型听视质量仍需人工审看。

## 2026-12-12 数字人同步与任务恢复修复

- 整课数字人音频默认依据最终视频的逐页时长、旁白起点及帧率生成；页面时间线变化后旧整课音频和数字人视频需要重新生成，旧视频文件保留。显式 `align_to_video=false` 的固定间隔音频不作为整课数字人生成输入。
- 后台按项目和账号恢复并发布已有任务，页面断线继续查询原任务；发布失败显示可恢复状态并重试。数字人任务记录无法写入时拒绝提交，避免产生无法恢复的未知任务。
- Agent API 4.4.0 已同步相关能力行为版本、发现文档和覆盖审查。隔离 FFmpeg 测试验证页首延迟、动画延长和音频时间线失效；完整 pytest 为 2238 通过、9 跳过，统一快速检查通过。
- **待验收**：尚未使用真实 LatentSync 模型与多页项目完整导出，检查实际右下角小窗、跨页口型、同步与耗时。更新后需重启 PPT Studio 主服务和数字人服务，再重新导出整课旁白及生成数字人视频。

## 2026-12-21 P0 / P1 / P2 工程与能力升级（Agent API 5.8.0）

- **P0 管线提速与稳定性升级**（`digital_human_pipeline.py`、`digital_human_worker_pool.py`、`scripts/latentsync_worker.py`）：
  1. **常驻 GPU 推理 Worker**：通过 stdin/stdout JSONL 协议常驻加载 UNet/VAE/Whisper，消除每页 5 GB 模型冷启动；空闲默认 300 秒（`PPT_DIGITAL_HUMAN_WORKER_IDLE_SEC`）自动卸载释放显存；异常或禁用（`PPT_DIGITAL_HUMAN_PERSISTENT_WORKER=0`）自动回退单次推理。
  2. **页级内容寻址增量缓存**：单页片段落盘缓存于 `data/digital_human/page_cache/`（上限 `PPT_DIGITAL_HUMAN_PAGE_CACHE_MAX_MB`，默认 4096 MB）；按页边界先 `atrim` 后重采样并结合 `audio_full.source.json` 单页音频指纹，修改单页旁白时未变页直接命中缓存。
  3. **静音段直通原生底片**：`detect_speech_intervals()` 自动识别纯静音页、页首/页尾及长停顿，直通清晰闭合嘴型实拍底片，仅对有声片段（两端保留 0.16s 过渡余量）跑对口型推理（可用 `PPT_DIGITAL_HUMAN_SILENCE_BYPASS=0` 关闭）。
  4. **乒乓无缝循环（Ping-Pong）**：课程长于底片时平滑正放→倒放循环，消除 `-stream_loop -1` 尾到头跳帧。
  5. **逐页真实进度 & 320k 整段音频 & 一键生成修复**：修复了 `one_click_digital_human_stage.py` 对 `accurate` / `detailed` 口型档位及百分比进度的处理。
- **P1 双引擎智能路由（MuseTalk 1.5 + LatentSync 1.6）**（`digital_human_musetalk.py`、`scripts/musetalk_worker.py`）：
  - 新增 `engine` 配置（`auto` / `musetalk` / `latentsync`，默认 `auto`）：小窗（`r <= 0.22`）+ 极速档优先走 4–8 GB 显存的 **MuseTalk 1.5**，大窗或高清/细致档走 **LatentSync 1.6**；单机只装其一时自动路由到已就绪引擎。
  - 环境变量：`PPT_DIGITAL_HUMAN_MUSETALK_REPO`（默认 `D:/PPT_Studio_Assets/MuseTalk`）、`PPT_DIGITAL_HUMAN_MUSETALK_PYTHON`、`PPT_DIGITAL_HUMAN_MUSETALK_CONFIG`、`PPT_DIGITAL_HUMAN_MUSETALK_CKPT`；启动脚本 `scripts/start_digital_human_stack.ps1` 支持同时传入 `-LatentSyncRoot` 与 `-MuseTalkRoot`。
- **P2 一次抠像与透明无边框半身讲师**（`digital_human_matting.py`）：
  - 窗口形状新增 `cutout`（`圆形 / 矩形 / 透明抠像`），支持 `matting_mode`（`auto` / `chromakey` / `ai`）、`matting_color`（`auto` 自动识别首帧边缘或 `#RRGGBB`）、`matting_similarity`、`matting_blend`。
  - **零显存即用**：绿幕/蓝幕自动启用 FFmpeg `chromakey` + `despill` 去溢色，纯白/纯灰墙面启用 `colorkey`。
  - **一次 AI 抠像永久复用**：若本地部署了 RobustVideoMatting（`PPT_DIGITAL_HUMAN_RVM_REPO`）或安装了 `rembg`，上传底片时自动一次性生成并校验 `<avatar>.alpha.mp4`，推理时同步乒乓裁切为 `digi_full.alpha.mp4`，合成直接 `alphamerge`。
