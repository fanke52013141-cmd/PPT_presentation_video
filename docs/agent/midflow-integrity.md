# 画面切层、旁白与勾画的保存约定

- **Mask 清单**：先调用 `mask.result.get` 获取完整 `manifest` 与 `manifest_sha256`。调用 `mask.draft.update` 或 `mask.result.update` 时分别传 `payload` 和 `expected_manifest_sha256`，不要把期望版本写进清单。修改某页也必须带当前完整页面列表。过期版本返回 409，不把旧工作覆盖到新版。整份内容相同的安全重放不重写文件。AI Mask 可以同时传期望版本，在运行模型之前就会识别冲突。
- **影响范围**：有效的 Mask 像素、显现时间或画面属性修改，会让待输出视频需要重建；诊断日志和识别耗时不参与输出输入指纹。既有音频确认和已输出文件不删除。此前按整份清单原始文件校验的历史输出可能提示重新输出一次。
- **旁白**：`narration.result.get` 返回 `narration_sha256`，完整更新附带 `expected_narration_sha256`，首次更新允许显式 `null`。不同句段 ID 不因口播文字相同而去重。直接编辑单页用 `narration.update`：只有一个句段时可传完整文字；多个句段按实际顺序每行一段，保留全部 ID。AI 停顿和语气若发现旁白或分镜已变化，会放弃旧响应并返回 409。
- **音频**：`tts.synthesize` 省略 `slide_ids` 生成全项目的缺失/过期音频，含一个元素时只处理该页；`force=true` 重新生成请求范围。以任务详情的终态为准，单页任务不会要求其他页已有音频。复用音频必须有当前文本指纹或未改变的旧确认记录；没有可核对来源时保留文件但显示待重新生成。
- **勾画**：`annotation.jobs.submit` 省略 `slide_ids` 表示项目范围，显式空数组和重复 ID 会被拒绝。过期 OCR/建议不再推进到下一步。图片替换后，旧位置不得确认。重新框选或重画时在更新操作附上 `expected_image_hash`（当前 `annotation.slide.get` 中 `image.hash`）。预览不会改变已确认音频的播放延迟，明确了音频起止区间的手工批注不依赖字级对齐文件。
- **定位讲稿**：`annotation.slide.get` 的 `narration_cues` 是当前页可核验的语块，不要求页面已有勾画。`start_sec` 和 `end_sec` 均以本页旁白音频的零点为准，换算到画面时间才加 `audio_start_sec`。`word_alignment_measured` 表示语块来自实测词，`provider_sentence_timestamps` 仅表示有真实句级时间。`words` 中的 `range` 是该 `beat_id` 原讲稿的 Unicode 码点半开区间，可与原文 `text` 一起用于 `anchor_start`；不要按字数平分多字词、补齐缺词或按文字搜索重定位同名词。缺少依据时保留试听和手动落点，打开页面不会触发识别或合成任务。
- **整页场景**：`full_frame` 项目确认好所有图片后调用 `image.confirm`，它会准备静态画面和时间轴，返回 `static_scene_ready=true` 后不需要再调用 Mask。首次从分镜直接合成时，若还没有任何讲稿或配音，系统会先初始化分镜中的讲稿；保留已有讲稿与音频。分层项目仍需从 `mask.result.get` 取完整清单和版本，调用 `mask.result.update` 并指定 `build_assets=true`。
- **修复时间轴**：合成请求会在排队和请求供应商之前检查目标页；缺失或损坏返回 409 `SCENE_TIMELINE_UNAVAILABLE`，见 `error.details.slide_ids` 与 `error.repair_actions`。按上一条重建画面后，已有且仍匹配的配音直接调用 `tts.audio.confirm` 重新绑定；只有音频缺失或已过期才需要 `tts.synthesize`，不要传 `force=true`。再检查 `project.state` 的 `confirm_images` 和 `tts`，两项都应为空列表。
