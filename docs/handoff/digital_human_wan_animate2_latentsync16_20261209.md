# 数字人引擎整体升级交接文档：Wan-Animate-2 + LatentSync 1.6（RTX 5080 16G 同机部署）

> **日期**：2026-12-09  
> **目标硬件**：单机同机部署（PPT Studio + ComfyUI + LatentSync 1.6 运行在同一台 **RTX 5080 16GB** Windows 主机，建议系统内存 ≥ 64GB、底线 32GB）  
> **决策结论**：**彻底移除旧引擎（LivePortrait + MuseTalk 1.5）**，将现有 `portrait` 两段式数字人管线整体替换为 **Wan-Animate-2（动作迁移 + 永久动作底片库）+ LatentSync 1.6（按页精准对口型）**。

---

## 一、方案是否最优？核心结论与关键架构修正

### 1. 架构最优性结论

在同时满足以下 5 个业务约束的前提下，**`Wan-Animate-2 + LatentSync 1.6` 是 2026 年开源界的最优组合**：
1. 本地 **RTX 5080 16GB** 单卡可运行；
2. 音频来自 **字节 TTS（Seed Audio / 火山引擎）**，需要高质量中文口型与牙齿清晰度；
3. 需要**指定全身/手势动作迁移**（而非随机口播摇头），支持动作资产跨项目复用；
4. 动作与声音解耦：一次建好的动作底片库，可配 N 条文案、N 种语言；
5. 复用现有 PPT Studio 的内容寻址缓存、任务快照、并发锁与 Remotion 合成框架，无需推倒重来。

### 2. 必须前置解决的核心问题：参考视频太长会不会严重拖慢速度？

**结论：会！而且对两段的影响完全不同，必须用「多段短动作切片库（Clip Pool）」取代“单条超长参考视频”。**

| 阶段 | 长参考视频的耗时规律 | 直接风险 | 正确工程做法 |
| --- | --- | --- | --- |
| **第一段：Wan-Animate-2 动作迁移** | **严格线性放大**（每 81 帧 ≈ 3.2–5 秒一个扩散窗口；60 秒需跑 12 个窗口，5080 上约 40–90 分钟） | 越长越容易在窗口接缝处出现**身份漂移、手部畸变**，且中途失败重跑成本极高 | **拆成 4–6 段独立的 6–10 秒原子动作视频**（每段仅 1–2 个窗口，稳定、失败只重跑单段），逐段离线生成并永久缓存 |
| **第二段：LatentSync 1.6 对口型** | **只与“当前页 TTS 旁白时长”线性相关**（1 分钟音频在 5080 `12步 + DeepCache` 下约 1–1.5 分钟） | 若代码偷懒把 60 秒整条底片喂给 15 秒旁白，会白白浪费前处理人脸检测与多余帧推理 | **按当前页 `audio_duration_sec` 精确裁切底片窗口后再送入 LatentSync 1.6**；不同页自动轮换不同动作切片 |

### 3. 避免动作重复的最佳方案：原子动作切片库（Action Clip Pool）

不要录 1 条 2 分钟长驱动视频，改为给每个讲师维护 **4–6 段 6–10 秒的原子讲解动作切片**：
- `clip_01_intro.mp4`：微笑点头 / 挥手开场（6–8s）
- `clip_02_explain_a.mp4`：右手摊开自然讲解（8–10s）
- `clip_03_emphasize.mp4`：双手合拢/强调重点（8–10s）
- `clip_04_point_canvas.mp4`：微侧身配合手势指向 PPT 画面（8–10s）
- `clip_05_think_transition.mp4`：停顿点头过渡（6–8s）
- `clip_06_closing.mp4`：总结收尾微笑（6–8s）

**跨页编排规则**：
- PPT 本身天然按 `slide_001`、`slide_002`… 分页（每页通常 12–25 秒）。
- 渲染/生成时按页序自动轮换动作切片（`clip_idx = (slide_index - 1) % len(clips)`，后续可扩展为按页角色/讲稿意图挑选）；
- 若单页旁白时长超过单个切片时长（如旁白 22 秒、单个切片 8 秒），用 `ffmpeg` 在裁切层将 **2–3 个不同动作切片做 0.25s 柔和叠化（`xfade`）或无缝乒乓拼接**到精确等于 `audio_duration_sec`，再送入 LatentSync 1.6 对口型；
- **效果**：3 分钟整片动作丰富自然、零机械重复；第一段每段 8 秒只跑一次永久复用；日常生成每分钟视频稳定在 **1–2 分钟**！

### 4. 适用边界提醒（重要）
- **真人 / 写实 3D 讲师**：本方案效果处于第一梯队。
- **二次元 / Q 版手绘卡通 IP**：LatentSync 1.6 依赖人脸检测，强风格动漫脸可能检出失败或嘴型违和，此类角色不建议强走 LatentSync，应走上传成品或支持动漫的独立管线。

---

## 二、现有代码库盘点：保留什么、删除什么、替换什么

> 当前仓库基线：`main` 分支（已推送 `dc2726c`）。现有数字人模块位于根目录 `digital_human_*.py`。

### 1. 直接保留（无需推倒重来）
- `digital_human_contracts.py`：配置模型与渲染投影（`portrait` / `upload` 模式、圆窗/矩形窗坐标与边框）
- `digital_human_job_submission.py`：输入快照（防生成期间源文件被改）、幂等重试保护、原子状态更新
- `digital_human_impact.py`：下游失效与状态联动
- `digital_human_audio_service.py`：整片音频拼接与指纹校验
- `digital_human_routes.py` & `digital_human_client.py` & `static/digital_human_panel.js`：前端配置面板、上传/预览/任务轮询路由（仅按需新增动作切片库列表接口）
- Remotion 合成侧（`remotion_props` 与画中画合成）：**零改动**

### 2. 彻底删除的旧引擎代码与引用
1. **删除 LivePortrait 依赖与配置**：
   - `repository_paths.py`：移除 `LIVEPORTRAIT_REPO`
   - `digital_human_motion.py`：删除 `LivePortrait` 的 `PortraitRuntime`、`MOTION_RECIPE_VERSION = "liveportrait-head-motion-v1"` 与 `inference.py --flag-crop-driving-video` 调用逻辑
   - `digital_human_portrait_service.py`：删除 `LivePortrait` 权重校验清单
2. **删除 MuseTalk 1.5 依赖与配置**：
   - `repository_paths.py`：移除 `MUSETALK_REPO`
   - `digital_human_lipsync.py`：删除 `MuseTalk 1.5` 的 `LipSyncRuntime`、`scripts.realtime_inference`、`results/v15/avatars` 逻辑
   - `digital_human_portrait_service.py`：删除 `MuseTalk` 权重校验清单
3. **清理历史测试与残留文档引用**：
   - 重写 `checks/test_digital_human_motion.py`、`checks/test_digital_human_lipsync.py`、`checks/test_digital_human_two_modes.py` 适配新双段引擎契约

### 3. 改造替换清单（核心开发工作量）

| 文件 | 改造目标 | 关键实现细节 |
| --- | --- | --- |
| `repository_paths.py` | 替换外部模型路径注册 | 新增 `COMFYUI_BASE_URL`（默认 `http://127.0.0.1:8188`）、`WAN_ANIMATE2_WORKFLOW_PATH`（指向仓库内 `templates/comfyui/wan_animate2_5080_int8.json`）、`LATENTSYNC_REPO`（默认 `D:/PPT_Studio_Assets/LatentSync`）、`LATENTSYNC_PYTHON`、`LATENTSYNC_CKPT`、`LATENTSYNC_CONFIG` |
| `digital_human_motion.py` | **第一段：Wan-Animate-2（ComfyUI API）** | 1. 新建 `WanAnimate2Runtime(comfyui_url, workflow_template, ffmpeg, revision)`；<br>2. `MOTION_RECIPE_VERSION = "wan-animate2-int8-fps25-v1"`；<br>3. 保留 `_preparation_lock` 与内容寻址缓存 `motion_cache_key(photo, driving, workflow_hash)`；<br>4. 执行流程：规范化输入视频 → 调用 ComfyUI `/upload/image` & 驱动视频 → 注入工作流节点参数 → `POST /prompt` → 轮询 `/history/{prompt_id}`（支持 `_cancel_event` / 超时终止）→ 下载产物 → **`ffmpeg` 强制统一转 25fps H.264 `yuv420p` 静音 `base.mp4`** → 校验有效后原子落盘 `complete.json`；<br>5. **关键显存保护**：任务完成或异常的 `finally` 块中，必须调用 `POST {comfyui_url}/free`（`{"unload_models": true, "free_memory": true}`）释放 5080 16G 显存！ |
| `digital_human_lipsync.py` | **第二段：LatentSync 1.6** | 1. 新建 `LatentSyncRuntime(repository, python, config_path, ckpt_path, revision, ffmpeg)`；<br>2. **按页裁切底片（防长底片拖慢）**：先 `ffprobe` 测当前 `audio` 精确时长 `dur_sec`；从 `base.mp4`（或多切片拼接池）精确截取 `dur_sec + 0.1s` 的 25fps 片段 `segment.mp4`；<br>3. **音频预处理**：把确认后的 TTS 音频转为 **44.1kHz / 16-bit PCM WAV**（干净人声、不经 mp3 二次有损压缩；若原 TTS 已输出 WAV 则直接复用），并确保单页静音/停顿边界干净；<br>4. 调用 LatentSync 1.6 子进程（`run_subprocess_killable`，`cwd=LatentSync` 根目录）：<br>   `python -m scripts.inference --unet_config_path configs/unet/stage2_512.yaml --inference_ckpt_path checkpoints/latentsync_unet.pt --inference_steps {12|20} --guidance_scale 1.5 --enable_deepcache --video_path segment.mp4 --audio_path voice.wav --video_out_path raw_out.mp4`<br>   （`sync_mode == "fast"` 用 `12` 步，`accurate` 用 `20` 步）；<br>5. **原音轨无损回填**：用 `ffmpeg -map 0:v:0 -map 1:a:0 -c:v copy -c:a aac -shortest` 合回原版高音质 TTS 音频，校验音画时长误差 `<= 0.25s` 后原子发布。 |
| `digital_human_portrait_service.py` | 串行编排与严格显存隔离 | 1. 保持全局 `_pipeline_lock` 串行（5080 16G 严禁并发跑视频扩散）；<br>2. 第一段缓存命中时耗时 ~0ms，直接进第二段；<br>3. 第一段新生成时：Wan-Animate-2 跑完 + ComfyUI `/free` 释放显存 + 短暂 `time.sleep(1.0)` 确认释放 → 再启动 LatentSync 1.6；<br>4. 透传 `sync_mode`（`fast` / `accurate`）给第二段。 |
| `digital_human_source_service.py` | 支持**多段动作切片库（Clip Pool）**（建议 P1 顺手落地） | 1. 在保留现有单文件 `motion_reference.mp4` 兼容的前提下，扩展 `planning/digital_human/motion_clips/` 目录支持上传 1–6 段 6–10s 原子动作模板；<br>2. `select_motion_clip_for_slide(run_dir, slide_index)` 按页自动轮换不同动作切片，彻底消除单动作重复感；<br>3. `generation_source_fingerprint` 包含所选切片列表哈希，确保任一切片变更正确触发失效。 |
| `digital_human_service.py` | 统一健康检查与端口服务清理 | 若同机部署直接由主进程通过 `digital_human_portrait_service.py` 调用本地 ComfyUI + LatentSync，确保 `/api/projects/{id}/digital-human/health` 真实探测两项依赖：① ComfyUI `/system_stats` 在线且 Wan-Animate-2 节点齐全；② LatentSync 1.6 `.venv` + `stage2_512.yaml` + `latentsync_unet.pt` 就绪。 |
| `templates/comfyui/wan_animate2_5080_int8.json` | 新增 5080 16G 标准 API 工作流模板 | 固定输入占位节点 ID（角色图、驱动视频、帧数/分段参数），默认开启 INT8 convrot + 蒸馏加速 LoRA + `WanAnimate2Cache` + 81 帧窗口。 |

---

## 三、RTX 5080 16G 目标机环境部署清单（踩坑预防）

> **⚠️ 硬件铁律**：RTX 5080 是 Blackwell 架构（`sm_120`），环境装错一步就会直接报 `no kernel image is available for execution on the device`。

### 1. 基础驱动与 CUDA / PyTorch
- **NVIDIA 驱动**：≥ `580.x`
- **PyTorch**：必须 **CUDA 12.8 (`cu128`) 或 CUDA 13.0 (`cu130`)** 正式构建（如 `torch>=2.7+cu128`）
- **绝对禁止安装 `xformers`**：安装 `xformers` 会强行把 `torch` 降级到旧 CUDA 版本，直接摧毁 `sm_120` 支持；改用 PyTorch 原生 SDPA / SageAttention（sm_120 适配版）。
- **每次装完自定义节点必做校验**：
  ```powershell
  python -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_capability())"
  # 预期输出包含 +cu128 或 +cu130，True，(12, 0)
  ```

### 2. 环境一：ComfyUI + Wan-Animate-2（第一段动作迁移）
- **隔离目录**：建议 `D:\PPT_Studio_Assets\ComfyUI`（**路径禁止包含空格与中文**）
- **模型档位（针对 16G 显存）**：
  - 主模型：**Wan-Animate-2 INT8 (`convrot` 量化版)**（FP16 约 28G 必爆显存，FP8 刚好卡死 16G 极易 OOM）
  - 加速组件：**蒸馏加速 LoRA**（4–8 步出片）+ **`WanAnimate2Cache`**（缓存姿态分支省约一半时间，依赖系统内存，因此主机内存强烈建议 **64GB**）
  - 分辨率与窗口：**480p / 640p 起步**，**81 帧/段**（不要在 16G 上硬追 720p 实时）
- **启动参数建议**：`--listen 127.0.0.1 --port 8188 --lowvram`（或 `--normalvram` 视实测调整），并保证 `/free` API 可释放显存。

### 3. 环境二：LatentSync 1.6 独立 `.venv`（第二段高清对口型）
- **隔离目录**：`D:\PPT_Studio_Assets\LatentSync`（与 ComfyUI **严格分 venv**，防止依赖互相覆盖 `torch`）
- **关键文件**：
  - `scripts/inference.py`
  - `configs/unet/stage2_512.yaml`（LatentSync 1.6 的 512 嘴部配置）
  - `checkpoints/latentsync_unet.pt`（1.6 权重，含中文优化）
  - 人脸检测权重与 Whisper 音频编码器权重（提前离线下载到本地，运行时断网不卡）
- **速度与画质参数**：
  - 日常推荐（`sync_mode=fast`）：`--inference_steps 12 --guidance_scale 1.5 --enable_deepcache`（5080 16G 约 **1–1.5 分钟/分钟视频**）
  - 精修终片（`sync_mode=accurate`）：`--inference_steps 20 --guidance_scale 1.5 --enable_deepcache`（约 **2–3 分钟/分钟视频**）
- **音频质量硬约束**：
  - 字节 TTS 输出务必为**纯净干声**（无 BGM、无混响、无多人声）；
  - 传给 LatentSync 1.6 之前统一转 **44.1kHz / 16-bit PCM WAV**（内部再重采样 16k，保住中文齿音与爆破音细节）；
  - 按句切分并保留 200–300ms 自然停顿，防止长快句口型漂移。

### 4. 五个必防实操坑（写入自动化校验）
1. **驱动素材规范**：驱动切片必须是**单镜头、固定光线、单人完整入画、无剪辑切换、无遮挡脸部**；否则 Wan-Animate-2 会身份漂移。
2. **帧率强统一**：Wan-Animate-2 常见输出 16fps/24fps，LatentSync 1.6 硬要求 **25fps**；必须在第一段落盘前用 `ffmpeg -vf fps=25` 统一，否则音画逐渐慢半拍。
3. **顺序不可颠倒**：严格 **先动作迁移 → 后 LatentSync 对口型**；反过来会把动作抹平。
4. **严禁两段同时驻留显存**：第一段结束后必须调 ComfyUI `/free` 清空显存再拉起 LatentSync 1.6。
5. **底片必须按页裁切后再对口型**：严禁把整段长动作底片直接喂给短旁白页面。

---

## 四、后期开发执行顺序与验收标准（Checklist）

### Step 1：目标 5080 机器环境跑通（0.5 天）
- [ ] 安装 `cu128/cu130` PyTorch 并验 `(12, 0)`，确认无 `xformers`
- [ ] 在 ComfyUI 手工跑通 1 段 **8 秒 480p** Wan-Animate-2 INT8 Move 工作流，导出 API JSON 存入 `templates/comfyui/wan_animate2_5080_int8.json`
- [ ] 在独立 `.venv` 命令行跑通 LatentSync 1.6（12 步 + `--enable_deepcache`），验证同一段 8 秒动作底片 + 3 条不同字节 TTS 音频的口型同步与耗时

### Step 2：代码整体替换与旧引擎清理（1–1.5 天）
- [ ] 彻底移除 `LivePortrait` 与 `MuseTalk 1.5` 相关路径、代码和环境变量
- [ ] 实现 `digital_human_motion.py` 的 `WanAnimate2Runtime`（含 ComfyUI 上传/轮询/取消/25fps 规范化/内容寻址缓存/`/free` 显存释放）
- [ ] 实现 `digital_human_lipsync.py` 的 `LatentSyncRuntime`（含按 `audio_duration_sec` 裁切底片、44.1k wav 转换、12/20 步 DeepCache 推理、原音轨无损回填、时长校验）
- [ ] 在 `digital_human_source_service.py` 接入多段原子动作切片库与跨页轮播（或先单底片打通、紧接补多切片）
- [ ] 更新 `digital_human_portrait_service.py` 与健康检查端点

### Step 3：测试、契约与端到端验收（0.5 天）
- [ ] 更新并跑通全部数字人单测：`checks/test_digital_human_*.py`（mock ComfyUI HTTP & LatentSync subprocess，验证缓存命中、显存 `/free` 调用、25fps 转码、按页裁切、时长校验、失败不覆盖已发布成品）
- [ ] 如改动了任何数字人 HTTP 路由参数或新增动作切片库接口，按 `AGENTS.md` 同步更新 `config/agent_features.json`、`agent_contract/`、`AGENT_API_VERSION`，并跑通：
  - `scripts/check_agent_coverage.py`
  - `scripts/generate_agent_contracts.py --check`
  - `scripts/check_contract_version_discipline.py`
- [ ] **真机 5080 端到端验收**：
  - 同一讲师图 + 3 段 8 秒原子动作切片 → 离线生成 3 段底片并缓存命中（二次生成第一段 0 秒）；
  - 1 套 4 页 PPT（总计 ~1 分钟字节 TTS 旁白）→ 自动跨页轮播 3 段动作 + LatentSync 1.6 对口型 → 总耗时控制在 **1–2 分钟**；
  - 肉眼核验 Remotion 成片：无口型慢半拍、无牙齿糊、无动作重复僵硬、无 OOM。
