# 工作流优化交接

日期为 2026-12-10，适用于 PPT Studio 的八步工作流。清单中的生图、质量检查、AI Mask、标注 OCR、视频转场和模块拆分已交付。第 7 步数字人仍使用现有引擎，LatentSync 1.6 切换待目标机验收。

## 已交付的行为

| 位置 | 本次变更 | 维护入口 |
| --- | --- | --- |
| 第 3 步生图和一键流程 | 需要首页风格锚点时先出首页，再派发后续页面。仅接受文本提示的中转通道可以复用首页风格指纹。`api.999555999.com` 的全局生图并发上限为 2，系统配置可以设得更低。 | `image_style_anchor.py`、`image_workflow_service.py`、`generation_governor.py`、`one_click_orchestrator.py` |
| 第 3 步手动批量生图 | 后端持久化任务并按最多两页并行派发。刷新或关页后任务继续执行，重开项目可查看最近任务和逐页结果。停止按任务 ID 生效，已发出的页面可以完成。 | `image_batch_service.py`、`image_workflow_routes.py`、`static/images.js` |
| 第 3 步图片质量检查 | `step3_image_qa_audit` 复用最终采用的候选报告，使用分镜中的正文元素数和布局判断粘连。原始边缘只计算白度。 | `image_workflow_service.py`、`image_layout_service.py` |
| 第 4 步 AI Mask | 紧邻锚点、尺寸较小且总面积低于前景面积 1% 的候选碎片记录为 `tiny_anchor_fragments_completed`。较大或分离的组件仍走原有复核规则，覆盖和重叠门槛沿用现有契约。 | `ai_mask_assignment.py`、`ai_mask_flow_ownership.py` |
| 第 6 步勾画标注 | 优先使用百度 OCR。缺少密钥或遇到认证、配额、限流等供应商故障时，可用系统设置中的视觉模型做行级定位。结果记录实际识别引擎和粒度，同图同配置可复用布局缓存。 | `annotation_ocr_vision.py`、`annotation_jobs.py`、`annotation_text_layout.py` |
| 第 8 步视频 | 分页缓存用 FFmpeg 在原页面边界淡入淡出，旁白保留各页原起点。拼接失败时记录 `step8_crossfade_concat_error` 和 `step8_crossfade_concat_fallback`，并回退完整 Remotion 渲染。 | `remotion_runner.py` |

AI Mask 内置提示词与流向连接线归属、分镜视觉规划与合同校验，以及一键流程的勾画标注执行均已拆到各自模块。原有服务入口继续为调用方提供适配。Agent 契约升级到 `3.8.0`，新增 `image.batch.submit`、`image.batch.get` 和 `image.batch.stop`，与 Web 共用同一批量服务。发现目录与快照见 [Agent 契约目录](../agent/capability-matrix.md)。

## 接手和验收

- 在服务运行期间刷新浏览器或关闭标签页，再打开同一项目的第 3 步，确认批次进度和已完成图片能恢复显示。服务重启会把遗留活动任务标为 `interrupted`。检查已保存的页面后，可以通过 Agent 的 `slide_ids` 补跑剩余页。提交结果未知时沿用同一 `request_id` 查询重放。
- 用有模板参考图的项目和目标中转通道确认首页先完成。需要核对图片质量时，查看 `step3_image_qa_audit` 的 `major_component_count` 和 `elements_merged`。
- 用启用了 `crossfade` 的多页项目导出视频，检查页间画面和旁白。启用分页缓存时可在 `step8_slide_clip_cache_summary` 日志中查看 `crossfade_used`。
- 验收备用 OCR 时，在测试账号配置可读图的视觉模型，检查 `text_layout.json` 的 `engine.engine_version` 是否为 `vision_ocr_line_v1`，以及 `engine.granularity` 是否为 `line`。行级框适合整行定位，逐字精确标注应使用字级识别结果。

## 已完成的验证

- 仓库标准快速检查通过，最终定向回归 202 项通过，包含全量首轮出现的全部失败项。Agent 覆盖、生成快照一致性、版本纪律、Ruff 和 `git diff --check` 通过。
- 批量任务以模拟供应商验证了先出首页、两路并行、断线重连、同请求重放、跨账号隔离、停止和进程重启恢复。
- 用真实 FFmpeg 生成三页测试视频，验证转场区间的混色、总帧数和音轨时长。视觉 OCR 回退使用模拟供应商验证，真实供应商的识别质量与用时留待验收。

```powershell
.venv\Scripts\python.exe scripts/run_checks.py --level quick
.venv\Scripts\python.exe -m pytest -q checks/test_image_batch_service.py checks/test_generation_governor.py checks/test_remotion_slide_cache.py checks/test_ai_mask_provenance.py checks/test_annotation_stability.py checks/test_architecture_size_boundaries.py
```

## 待完成的数字人切换

本次开发机为 RTX 3050 Laptop，缺少交接指定的 LatentSync 1.6 环境。RTX 5080 目标机接手后，先用真人实拍底片和确认过的旁白跑通 15 秒独立推理，再切换底片入库、按页裁切、音频回填与数字人接口。目标机应同时验证成片时长、音画同步和旧能力下线后的 Agent 契约。[LatentSync 1.6 交接文档](digital_human_latentsync16_handoff_20261209.md)
