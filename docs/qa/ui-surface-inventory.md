# PPT Studio UI 入口清单

这是源码入口清单，用于发现容易漏掉的表面。登记不代表通过；请以逐项复测记录为准。动态渲染后，同一选择器可能在多个页、模型、主题或数据条件下出现，不能用源码数量代替状态覆盖数。

正式入口为主页及 8 个可见工作步骤；`task_states_preview.html` 是仓库说明用途的状态预览，不是制作流程。设计口径见 [DESIGN.md](../DESIGN.md) D10–D12。注意界面编号与源码编号不同：界面步骤 4 为内部 Step 5，界面步骤 5 对应内部 6/7，界面步骤 6 为内部 10，界面步骤 7 为内部 9。

## 必查状态
- 页面：刚打开、初次使用、无结果、已有数据、超长名称、旧产物、重新打开，及项目/账号切换后旧请求迟到。
- 任务：启动、排队、运行（有/无可计算进度）、成功、部分成功、错误/取消/重试、重新打开与过期；空依赖时明确为什么不能继续。
- 弹窗：打开、确认/取消/关闭、键盘焦点、Esc 层级、底部可滚达、加载/禁用、输入校验和失败重试。
- 下拉：关闭/打开、方向键/Home/End/Enter、鼠标滚动到最后、已选/禁用/暂无选项、缩放/改视口/跨弹窗、收起后的焦点；不同选项触发的表单另验。
- 页面工具：右键/三点、侧栏、分段控件、标签页、工具提示、可折叠面板、拖放、文件选择、播放器倍速/静音/全屏、确认和提示消息。
- 观察量级：主档 1366×768 / 1024×650，并补 390px 窄窗。原生 Windows 文件选择、电源/GPU、外部付费服务、弹出画中画权限需另外记录。

## 一次列表还要补的自定义或条件式入口
| 区域 | 不应漏掉 |
| --- | --- |
| 主页与全局 | 账号下拉、课程/文件夹/项目卡菜单与右键、筛选和空结果、创建/重命名/移动/删除、多选批量操作、配置导入/导出确认、模型探测结果、Agent 对接。 |
| 1–3 | 话题/正文切换、提示词帮助和模板、人工输入/批量分镜导入、参考图风格库和反推、背景、上传审查、图历史、修复标记、角色库与范围。 |
| 4–5 | AI Mask 全屏编辑和可选/不可选语块、高级设定、蒙版预览/确认/重画、旁白句段选择、字幕/动画设置、试听播放与失败重试。 |
| 6–8 | 批注画布、讲稿、时间轨、核对列表、AI 工具、补绑定、逐页/同步预览、数字人选取/上传/短素材策略、输出设置、进度、作品列表与播放器。 |
| 跨页 | 通用确认、帮助、单键生成、全局反馈与通知、共享选择器，以及弹层叠放顺序。 |

## 静态弹窗 / 原生对话框
- `step5-smart-bar`（非模态画布选区工具）
- `modal-create`
- `modal-edit-project`
- `modal-settings`（旧版入口隐藏）
- `modal-creation-config-management`
- `modal-creation-config-style`
- `modal-model-management`
- `modal-confirm`
- `modal-step3-ai`
- `modal-step3-prompt-settings`
- `modal-ip-character`
- `modal-step2-generate`
- `modal-step2-batch-import`
- `modal-step6-ai-prompt`
- `modal-storyboard-rules`
- `modal-subtitle-settings`
- `modal-animation-settings`
- `storyboard-settings-modal`

## 动态弹窗声明
- `account-create-dialog — account_management.js`
- `agent-token-dialog — account_management.js`
- `modal-ai-mask-settings — ai_mask_extension.js`
- `annotation-sync-preview — annotation_preview.js`
- `modal-article-system-content — article.js`
- `step3-reconfirm — images.js`
- `step3-image-history — images.js`
- `step3-upload-review — images.js`
- `modal-model-output-test — model_connection_tests.js`
- `modal-one-click-generate — one_click_extension.js`
- `modal-prompt-io-help — prompt_help.js`
- `modal-storyboard-background — storyboard_background_extension.js`
- `modal-style-reference-manager — style_reference_manager_extension.js`
- `modal-style-reverse-prompt — style_reference_manager_extension.js`
- `modal-style-reference-generation-prompt — style_reference_manager_extension.js`
- 配置包复制名称：`requestTextInput / .modal-content.text-input-modal — ui_foundation.js`（动态命名弹窗）

## 静态下拉源控件
- `current-account-select`
- `step2-slide-diagram-layout`
- `annotation-new-style`
- `annotation-range-mode`
- `annotation-ai-emphasis`
- `dh-sync-mode`
- `dh-upload-short-policy`
- `input-creation-config`
- `input-project-canvas-profile`
- `input-project-target-duration`
- `edit-project-ai-mode`
- `setting-llm-provider`
- `setting-tts-provider`
- `creation-config-image-style-template`
- `creation-config-image-style-minimum`
- `(anonymous)`
- `creation-config-mask-default-reveal`
- `creation-config-scratch-pen-mode`
- `creation-config-transition-type`
- `creation-config-render-acceleration`
- `model-form-protocol`
- `model-form-image-max-references`
- `model-form-toapis-resolution`
- `model-form-toapis-quality`
- `model-form-tts-provider`
- `ip-character-page-scope`
- `step2-prompt-template-select`
- `subtitle-font-key`
- `animation-setting-type`

## 动态下拉声明
- ai_mask_extension.js: `<select class="ai-mask-setting-input" data-key="${def.key}">`
- annotation_preview.js: `<select id="annotation-video-item">`
- annotations_editor.js: `<select id="annotation-edit-trigger-mode">`
- annotations_editor.js: `<select id="annotation-edit-mask-group">`
- annotations_editor.js: `<select id="annotation-edit-style-type">`
- annotations_editor.js: `<select id="annotation-edit-timing-hold">`
- ip_character_manager.js: `<select class="ip-character-input ip-char-position">`
- output_render.js: `<select aria-label="导出语速" class="step8-speed-select" data-filename="${escHtml(item.filename || '')}">`
- project_profile_extension.js: `<select id="input-creation-config" aria-label="选择创作配置包">`
- project_profile_extension.js: `<select id="input-project-target-duration">`
- storyboard.js: `<select class="step2-soft-input" data-step2-inline-diagram-layout aria-label="本页信息图蓝图">`
- style_reference_manager_extension.js: `<select id="style-panel-template-select" hidden>`

## 下轮变更的验收动作
- 新增入口：在此文件补登记；在对应 Chromium 检查中新增真实点击入口与至少一个空/失败态。每轮标出未实点项，不把“样式看起来一致”记成通过。
- 新增弹窗：核对打开、取消、关闭、Esc、焦点回到实触发器；在 1024×650 核对底部操作可达；有异步数据则验证关闭重开、旧响应晚到和读取失败重试。
- 新增下拉：共用下拉回归之外，检查本项的长列表、滚动到底、无数据与禁用值；验证切换选项后实际改变的表单与保存结果。
- 分区回归从真实操作触发，分别保留源码核对、模拟接口、隔离后端、原生设备四级证据。截图必须带状态和视口，不能用渲染设计稿冒充测试画面。
