# AGENTS.md

## Agent interface delivery

Agent is a first-class client of the same source-owned business services as
the Web UI. Follow `docs/agent/development-plan.md` and register business HTTP
entrypoints in `config/agent_features.json`. Changes to business routes require
an explicit coverage review; pending/partial entries are implementation gaps,
not exemptions. Background-only features and field changes also need scenario
and contract review even when no route changes.

Update capability models, behavior_version, adapters, generated discovery,
contract snapshots, documentation and meaningful scenario checks in the same
change. Run `scripts/check_agent_coverage.py`,
`scripts/generate_agent_contracts.py --check` and
`scripts/check_contract_version_discipline.py` through the canonical checks.
The final full-openness release requires `--require-complete` coverage.

The current Agent contract replaces the historical one; do not add old-protocol
aliases or migration windows. Dynamic invocation must check the exact capability
contract revision, validate input and enforce the actual capability scope before
executing. Do not blindly retry unknown-result writes with a fresh idempotency key.
Agent API/MCP/CLI adapters must not duplicate business algorithms or bypass the
gateway-global generation governor, resource ownership, or invalidation rules.

## Production Pipeline

`storyboard_planning.py` owns pure Step 2 plan normalization, narration-to-
visual mapping validation, minimal AI user-input serialization, and Visual
Contract composition. `storyboard_service.py` re-exports those functions for
compatibility but must keep request orchestration, persistence, and finalization
separate from the pure planning layer.
`storyboard_profiles.py` owns pipeline-profile sanitization, YAML validation,
editor patches, project profile loading, and built-in storyboard rules. Profile
logic must not return to the request-oriented service module.
`storyboard_prompt_templates.py` owns Step 2 Prompt file paths, built-in and
custom Prompt templates, legacy Prompt migration, compatibility detection, and
composed Prompt responses. Runtime persistence/name/timestamp capabilities are
injected once by `configure_storyboard_dependencies`.
`storyboard_llm.py` owns bounded Step 2 chat-completion execution, JSON-mode
fallback, response cleanup/repair, timeout translation, logging, and client
closure. `storyboard_service.py` owns only the configured wrapper and vendor
selection; keep direct model-client calls out of it.
`storyboard_plan_store.py` owns Step 2 plan-file persistence and freshness,
including unchanged-page reorder reuse. `storyboard_template_store.py` owns
reusable storyboard-template storage with an explicitly supplied canonical
path. The request service keeps compatibility adapters for both.
`generation_control.py` owns process-local, exact-operation cooperative stop
signals. Services check safe boundaries; never present a client disconnect as
server cancellation. Persistent TTS/video terminal states stay in their job
stores. `generation_control_routes.py` owns account-scoped web control routes;
Agent request/result schemas remain in `agent_contract/models.py`.

The workspace shows eight numbered steps; digital human is optional, and
annotation completion follows its saved decision state:

1. Import an article or generate one from a topic.
2. Plan article-to-slide and slide-to-visualization output.
3. Configure image style/background and generate or upload images in the project's selected canvas ratio.
4. Run automatic multimodal AI Mask annotation.
5. Edit narration, generate audio, and confirm audio.
6. Review and decide whether to use handwritten annotations.
7. Optionally configure a digital-human presenter.
8. Export and manage videos or image-only PPTX presentations.

The optional digital-human step keeps its visible Step 7 position even when
disabled and never blocks Step 8 or counts toward required progress.

### User-visible steps vs internal step numbers

The UI uses eight stable visible positions, while the backend and historical validation
scripts still use internal Step numbers.

| User-visible step | Internal API / artifact stage | Main artifacts |
| --- | --- | --- |
| Step 1 Import article | Step 1 import | `inputs/article.md` |
| Step 2 Plan storyboard | Step 2 storyboard / visual contract | `planning/visual_contract.json` |
| Step 3 Images | Step 3 images + Step 4 confirmation | `slides/<slide_id>/visual_draft.png`, `reveal_manifest.json` |
| Step 4 Mask | Step 5 reveal manifest / mask assets | `reveal_manifest.json`, reveal layer assets |
| Step 5 Narration and audio | Step 6 narration + Step 7 TTS/audio confirmation | `planning/narration_beats.json`, audio, subtitles, timelines |
| Step 6 勾画标注 (annotation) | internal Step 10 annotation settings / OCR jobs / planning / confirm | `planning/annotation_settings.json`, `slides/<slide_id>/text_layout.json`, `slides/<slide_id>/annotations.json`, `slides/<slide_id>/annotation_timeline.json` |
| Optional Step 7 Digital human | internal Step 9 digital-human config / jobs | `planning/digital_human.json`, `planning/digital_human/` |
| Step 8 Output works | internal Step 8 Remotion render / PPTX export | `remotion_props.json`, rendered video, `.render.json` sidecar, image-only `.pptx` |

When writing user-facing documentation, prefer the visible steps above. When changing API routes, validators, or runtime artifacts, use the internal step numbers and keep this mapping accurate.

## UI Style Source of Truth

The UI is a 1:1 implementation of the supplied Stitch design code. The current
reference is the Bright Sunny Butter & Crisp White set
(`references/ui_extract/stitch_extract/stitch_web_ui_style_extractor/ppt_studio_sunny_butter/`,
38 screens listed in its `index.json`; embedded screenshots under each screen's
`assets/` stay local and are not committed). Its palette, typography and
component roles are defined in `ppt_studio_design_system.md`: pure white and
warm-neutral surfaces (`#FFFFFF`, `#FCFCF9`, `#FDFBF3`), charcoal ink
`#1E1E1C`, one butter focal colour (`#FFE066` pills, `#F5C518` accents and
progress, `#FFF6CC` active tints), and green `#2F7A4D` reserved for completion.
The implementation is `static/sunny_butter.css` (the `Sunny Butter
parity layer`, loaded after `workspace_content.css`); it wins over every
earlier layer. The earlier orange
`#f46a38` / `#ee5d36` brand, the dark primary buttons, the blue logo and the
"Soft Pastel Studio" mandate are retired; do not restore them. The early
`Flat Outline UI`, `Soft Pastel Studio`, Stitch parity and spec layers in
`static/style.css` / `static/stitch.css` are legacy compatibility foundations
only — visible surfaces are styled by the appended layers.

The butter pill is reserved for progression CTAs (进入…, 生成 MP4), the home
新建视频 action and non-destructive modal confirms; ordinary secondary actions are
white with a 1px `#E8E7E0` outline. Destructive confirms use the documented
error color and explicit action text (see `docs/DESIGN.md` D09). Use `#946200` when a brand colour is
needed for text on a light surface, never `#F5C518`/`#FFE066`. Home video cards
follow p01: a 16:9 cover (`aspect-ratio`), 14/10 content padding and 6px between
the title and the progress block. Keep the default single-line visual intent;
for long titles, permit up to two lines or an equivalent visible full-name
entry without shifting the cover or progress baseline (H01). Do not use a
fixed-height cover. See `docs/DESIGN.md` D06 for the current acceptance rule.

Parity rules are restated from the design code with its own tokens (gutter
4/8/16/24, radius 12/16/20, DM Sans labels, Noto Sans SC body, JetBrains Mono
numbers), never estimated from screenshots: read the screen's `code.html`
first, then measure the live DOM. The design draws Material Symbols Rounded;
restyled surfaces emit `<span class="sb-icon">name</span>` (the `msr()` helper
in `courses.js` keeps the stroke SVG as fallback) and `event_bindings.js` adds
`html.icons-msr` only once that font has loaded, so an offline machine never
shows raw ligature names. Modal grammar follows m01/m09/m10: a 24/16 header
with a 36px outlined close button, one-layer focus (brand border, no halo),
32px outlined secondary buttons with a 12px radius, and the butter pill for
the non-destructive confirm. Review live Chromium at 1366×768 and 1024×650
with the relevant menu expanded, actual mouse scroll to the last option,
input focus and repeated close/reopen; an accessible DOM or static screenshot
alone is not a visual acceptance result. See `docs/DESIGN.md` D04–D11.

### Workspace shell spec (docs/DESIGN.md and docs/ui-spec.md)

The workspace shell (yellow gradient Möbius logo, 8-step rail states, secondary bottom CTA,
首页 button, per-step title card with 28px buttons, segmented page tabs on a
grey track, auto-height content cards, and the Step 2 two-phase 生成演讲稿 →
内容可视化 gating) is governed by `docs/ui-spec.md`; its 明媚鹅黄改版 section
outranks the older values in the same file. The behavioral rules live in
`static/storyboard.js`. New workspace surfaces must reuse the `--sb-*` tokens
and that geometry instead of introducing a second accent colour or new button
sizes.

## Frontend Module Boundaries

- `static/workflow_state.js` is the only shared workflow-state entry. It owns
  flow imports, state construction, `projectFlowContext`, and the explicit
  `window.PPTStudio.runtime` bridge. Do not recreate `static/app.js`.
- `static/ui_foundation.js` owns Toast presentation, the shared confirmation
  modal, HTML escaping, narration de-duplication, and textarea sizing. Load it
  before transport and feature modules; keep these primitives out of the shared
  workflow-state entry.
- `static/api_client.js` owns the shared HTTP transport, request marker, response
  decoding, and error propagation. `static/artifact_repair.js` owns the
  project-scoped legacy-artifact repair prompt and retry guard. Keep both out of
  the workflow-state entry, with the API client loaded before every feature module.
- `static/settings.js` owns LLM provider presets/detection, settings form
  synchronization, configuration package import/export, and LLM/image/TTS
  connection checks. Keep these functions and provider constants out of
  `workflow_state.js`; the classic script order intentionally preserves existing inline
  handlers and event registration.
- `static/projects.js` owns project-library rendering, project creation, and
  deletion. Render user-provided names/descriptions through `escHtml` and bind
  card actions with event listeners instead of interpolated inline handlers.
- `static/article.js` owns the visible Step 1 article workflow: source-mode
  switching, topic generation, manual import/editing, and article-generation
  System Content. Keep Step 1 functions out of `workflow_state.js`; a saved article must
  restore the edit action when the project is reopened.
- `static/storyboard.js` owns the visible Step 2 storyboard workflow: result
  loading, AI generation, manual slide editing, batch import/delete, visual and
  narration mapping, autosave, and contract persistence. Keep those functions
  out of `workflow_state.js`.
- `static/storyboard_prompts.js` owns the Step 2 Prompt editor and reusable
  Prompt-template lifecycle: modal loading, full-Prompt preview composition,
  template selection/create/delete, and prompt persistence. Keep this workflow
  out of both `workflow_state.js` and `storyboard.js`.
- `static/images.js` owns the visible Step 3 image workflow: image-state loading,
  grid and preview rendering, single/batch generation, single/batch upload,
  deletion, drag reassignment, candidate application, and Step 3 confirmation.
  Keep these functions and their transient state out of `workflow_state.js`; Step 3 Prompt
  settings and project image-style management remain separate concerns.
- `static/image_prompts.js` owns Step 3 image-generation Prompt loading, full
  preview composition, editing, reset, and persistence. It also exposes the
  explicit `window.refreshStep3Prompts` bridge consumed by image-style changes.
  Keep these functions out of both `workflow_state.js` and `images.js`.
- `static/mask_reveal.js` owns Reveal animation presets and their
  project-wide propagation into Mask groups and semantic blocks. Keep these
  constants and functions out of `workflow_state.js`; load it before the Mask workspace.
- `static/mask_workspace.js` owns the visible Step 5 Mask workspace shell:
  project-scoped state reset/loading, reveal and narration normalization, Slide
  navigation, workspace/semantic-card/narration rendering, fragment mapping,
  selection, review focus, and the explicit workspace bridges consumed by the
  AI Mask extension. Keep Canvas editing and persistence out of this module.
- `static/mask_editor.js` owns the Step 5 Canvas editing lifecycle: brush and
  eraser input, pointer/touch sampling, zoom, manual Mask rasterization, source/
  Mask/final previews, animation settings and preview, draft autosave/flush,
  semantic-block execution, final confirmation, and its explicit global bridges.
  Keep these functions out of `workflow_state.js` and `mask_workspace.js`.
- `static/subtitle_settings.js` owns subtitle form normalization, project font
  loading, live preview, reset, and persistence. Keep subtitle configuration out
  of `workflow_state.js` and the narration/audio editor.
- `static/narration_audio.js` owns the visible narration-and-audio workspace:
  narration initialization/rendering, AI annotation Prompt and execution,
  TTS-markup normalization, editor autosave/flush, audio-status rendering, TTS
  generation, playback readiness, and audio confirmation. Keep these functions
  out of `workflow_state.js`.
- `static/output_render.js` owns the visible output workspace: persistent PPTX
  and video job polling/recovery, readiness and error presentation, artifact
  lists/download/delete actions, render submission, and playback-speed variants.
  Keep output task state and handlers out of `workflow_state.js`.
- `static/prompt_help.js` owns the shared Prompt input/output help catalog and
  help modal. Keep help content and modal construction out of `workflow_state.js`.
- `static/workspace_navigation.js` owns project workspace entry/exit, AI-mode
  switching, stepper state refresh, visible-step navigation, and step data
  routing. It must load before extension scripts that wrap workspace navigation.
- `static/annotations_core.js` owns the annotation module's pure logic:
  UTF-16/codepoint index conversion, occurrence disambiguation, region
  geometry helpers, page-isolated undo history, operation builders, and
  conflict classification. It stays DOM-free (UMD, testable in Node).
- `static/annotations_workspace.js` owns the visible Step 10 annotation
  workspace shell: project/page lifecycle, three-pane rendering, autosave
  with revision-conflict handling, candidates/AI-plan job polling, and the
  project enable toggle. Canvas interaction and property editing live in
  `static/annotations_editor.js`; shared frame sampling lives in
  `static/annotation_playback.js` (UMD, also consumed by Remotion's
  `AnnotationOverlay.tsx`).
- `static/flow.js` owns visible-flow rules, progress, unlock checks, edit-impact
  calculation, and the Step 3→Mask click guard; workflow_state imports it.
- `static/creation_config_management.js` owns creation-package editing/import/export.
- `static/courses.js` owns course-library navigation, chapters and course cards.
- `static/style_reference_manager_extension.js` owns project style references/templates.
- `static/one_click_extension.js` owns One-click controls and persistent status polling.
- `static/ip_character_manager.js` owns project IP characters and reference management.
- `static/project_profile_extension.js` owns project profile selection and creation setup.
- `static/account_management.js` owns account selection and management views.
- `static/storyboard_background_extension.js` owns the video-background settings modal;
  writes must use runtime.state.currentProject, never a sessionStorage fallback.
- `static/select_menus.js` owns custom select-menu presentation and interaction.
- `static/ai_mask_extension.js` owns AI Mask settings, explicit-click execution, and preview controls; merely opening the guided workspace must not request a model.
- `static/digital_human_panel.js` owns optional visible Step 7 configuration and jobs.
- Extension-local DOM bindings are allowed and must be idempotent; transport and
  HTML escaping reuse api_client.js and ui_foundation.js.
- `static/event_bindings.js` owns shared DOM startup and core page-level event binding. It also runs `initDesignIconFont`, which enables the design icon font once it has loaded.
  It must load after every core workflow module, while its DOMContentLoaded
  callback remains the shared core frontend boot entry.
- New extractions must preserve current DOM IDs and API paths, add an explicit
  script tag in `static/index.html`, and extend `checks/test_frontend_quality.js`
  with an ownership guard.

The production visual path is:

```text
article.md
-> visual_contract.json
-> visual_prompt.md
-> visual_draft.png
-> automatic element detection and multimodal narration matching
-> exact RLE Masks plus optional manual correction strokes in reveal_manifest.json
-> scripts/build_reveal_scene.py
-> scripts/bind_reveal_timeline.py
-> scripts/build_remotion_props.py
-> Remotion MP4
```

## Automatic AI Mask Contract

`ai_mask_component_detection.py` owns deterministic white-background flood
fill, morphology, connected components, projection splitting, exact row-run RLE,
and the detection cache. `ai_mask_object_graph.py` owns atomic-object and
layout-box ownership graph construction. `ai_mask_engine.py` may re-export its public helpers for
compatibility, but must not take component-detection implementations back.
`ai_mask_contracts.py` owns cross-stage constants. `ai_mask_manifest_apply.py`
owns exact Mask construction, manual-correction protection, review issue
generation, and mutation of `reveal_manifest.json` groups. Keep those
implementations out of `ai_mask_engine.py` as well.
`ai_mask_assignment.py` owns fallback matching, model-result cleanup, shared
sparse-container rebinding to the narrated title group, title region
consolidation, narrated-group anchoring, deterministic residual component
completion, and semantic/coverage quality gates. The engine remains
the prompt/config compatibility surface, multimodal request adapter, and
project-level orchestrator. Each semantic-object vision batch retries one
truncated or malformed JSON completion before falling back deterministically.
Semantic-object preparation must never merge a row of visual islands (same-size
grid cards) into one text-line object; only sub-island glyph fragments may
merge, and the container-island gate is the single shared predicate for both.
Deterministic residual completion measures a group's distance as the closer of
its frozen anchor envelope or any member box it already owns, so a group's
sparse periphery keeps ownership local instead of being stolen by a neighboring
envelope. The VL-correction recheck pass stays envelope-only: a mis-bound
component must never be defended by the wrong owner's adjacent member box, so
that pass compares frozen anchor envelopes exclusively.

`scripts/build_reveal_scene.py` is the only production reveal builder.

- Pipeline version: `exact_rle_mask_with_manual_corrections_v6`.
- Every Step 3 slide image write keeps a raw source pair: the fitted canvas
  before the outer-connected white wash is stored as `visual_draft.raw.png`
  next to the normalized master and sealed by `visual_draft.raw.sha256`, a
  content-hash marker. AI Mask detection, candidate crops, the multimodal
  full image, reveal-layer extraction, and PPTX reveal crops read the raw file
  only while the marker matches the current master bytes; any other consumer
  or a broken pair falls back to the normalized master byte-for-byte. Static
  pages, PPTX static slides, and previews keep the normalized master. When a
  raw pair is active the layer cutout raises its boundary-white floor to 254
  so intentional pale content survives inside the Mask boundary flood.
- AI Mask detects separable elements, names candidate crops, and maps narrated
  visual groups to those candidates with a multimodal model.
- Every foreground component is required. Visual-only and decorative components
  are attached to the nearest narrated semantic anchor.
- The automatic result is stored as exact `manual_mask.rle` row runs. Optional
  manual paint/erase strokes are applied on top as corrections.
- A slide without a Mask is a static full-slide image.
- A slide with an exact or manually painted Mask starts from the configured video background.
- Generated images must use a pure-white outer background.
- Each automatic Mask is a processing boundary; only near-white pixels connected
  inward from that boundary are removed.
- White areas enclosed by content are preserved.
- A reveal layer retains non-white source content inside that group's saved
  Mask, with soft antialias alpha and white-edge decontamination.
- The source image must never be reused as the background of a masked slide.
- Automatic masks must reach at least 99.5% foreground coverage with zero
  unassigned components and zero cross-group pixel overlap.
- The reveal builder must not rematch semantic ownership; that belongs to the
  AI Mask stage. Manual brush, eraser, add, and delete remain available as fallback.
- Rebuild slide assets and Remotion runtime assets before every render.
- Validate the pipeline version and reject unreferenced legacy assets before rendering.

## Image Rules

- The PPT body comes from an approved bitmap image.
- Use the project canvas: 1920×1080 (16:9) or 1080×1920 (9:16).
- Generate a pure-white (`#FFFFFF`) outer background.
- The final video canvas color is configurable; the default is `#FEFDF9`.
- Keep independent visual groups separated.
- Keep important body content above the subtitle area.
- Remotion may display PNGs, animate reveal PNGs, play audio, and draw
  transparent-background subtitles. It must not redraw PPT body content with
  HTML, SVG, Canvas, or React shapes.

## State and File Lifecycle

- The application runs as one single-machine local process: the Step 3 image
  generation dedupe guard, TTS launch throttle, LLM concurrency gate, and all
  artifact locks are process-local threading primitives. Both the desktop
  launcher and ASGI lifecycle require OS locks for the normalized database,
  runs and data paths. The launcher binds before composition; migration and
  job recovery start only after ownership. Never bypass those checks or turn
  the process-local generation gates into per-request objects.
- Production schema changes use consecutive `migrations/NNNN_name.sql` files
  through `database_migrations.py`; never restore `create_all` or startup-time
  handwritten `ALTER TABLE` calls. Applied migrations are immutable and
  checksum protected.
- Business-level downstream invalidation belongs in
  `invalidation_service.py`. The service updates files and project state but
  never commits; API callers own one database commit.
- Replacing or deleting a slide image invalidates that slide's Masks and reveal
  assets plus Remotion props. Audio confirmation is retained and validated by
  its artifact hashes; unrelated audio steps remain completed.
- A semantic narration change retains the confirmation record for recovery;
  artifact hash validation rejects a changed TTS input. An identical save is a
  no-op and must preserve downstream work.
- Rendering is blocked until all slide audio has been generated and confirmed.
- Rendered videos carry a `.render.json` sidecar with the reveal pipeline
  version.
- Video render jobs and PPTX export jobs are persisted in the `local_jobs`
  SQLite table. In-memory task maps are compatibility caches, not the source of
  truth. Jobs left active by an exited process are marked `interrupted`.
- A successful video job must clear any earlier error text: its persistent
  terminal state is `succeeded` / `completed` / `100` with `error = NULL`.
- End-to-end entrypoints must not import `server` at module import time. Load
  the composition root only after side-effect-free provider preflight passes,
  so test discovery cannot mutate live job recovery state.
- Newly rendered and speed-adjusted MP4 files are registered in
  `artifact_records`; deleting a video must remove the matching record.
- Deleting a rendered video deletes both the MP4 and its sidecar.
- Runtime data under `runs/`, `outputs/`, `logs/`, and Remotion `public/runtime`
  is never committed.
- Tests must never write into a real installation or use real providers.
  `scripts/run_checks.py` creates disposable paths for every child process.
  `checks/conftest.py` and standalone checks that import the application use
  `scripts/check_isolation.py` before any storage import; never inherit a
  caller's DB, runs, data, credentials, logs, or API limiter paths. Mock remote
  requests; the Python checks permit loopback only. Use per-test temporary
  directories for explicit fixtures.
- Additive `ALTER TABLE ... ADD COLUMN` statements are applied idempotently: a
  database that already has the current schema but an empty ledger (created by
  `Base.metadata.create_all`, or restored from a newer snapshot) must still
  initialize. Only that exact case is tolerated — every other statement error
  keeps failing loudly.

## Runtime Bridge Policy

The Python startup monkey patch has been retired. AI Mask is now source-owned:

- `ai_mask_config.py` owns persisted settings and Prompt migration.
- `ai_mask_service.py` owns project task orchestration through narrow
  dependencies.
- `ai_mask_routes.py` owns the explicit FastAPI routes.
- `ai_mask_engine.py` owns the deterministic and multimodal matching engine.
- `ai_mask_semantic_matcher.py` owns semantic-object preparation and is
  injected explicitly into the task service; it must never monkey-patch the
  engine.
- AI Mask algorithm code receives only `AiMaskEngineDependencies`; never pass
  a server module, application namespace, or mutable `SimpleNamespace` into
  `ai_mask_engine.py` or `ai_mask_semantic_matcher.py`.
- `project_style_routes.py` owns the Project Profile and Step 3 image-style
  HTTP contract. Its dependencies are configured through
  `project_style_context.py`; storage, reference generation, reverse analysis,
  and templates live in normal `project_*_service.py` / `*_store.py` modules.
- Project-style services receive `ProjectStyleDependencies` directly; do not
  recreate a mutable compatibility namespace or name that dependency
  `server_module`.
- Never restore `register_project_style_routes(server_module)`, route-order
  shadowing, or `runtime_project_*` modules.
- `global_image_style_service.py` owns legacy-compatible global image-style
  settings, reference images, and templates.
  `global_image_style_routes.py` owns the unchanged `/api/image-style/**`
  contract.
- `image_workflow_service.py` owns Step 3 prompt settings, image generation,
  uploads, candidates, ordering, provenance, deletion, and confirmation.
  `image_workflow_routes.py` owns the corresponding HTTP paths.
- `visual_settings_service.py` owns per-project video background and subtitle
  settings, input normalization, file persistence, preview selection, Reveal
  Manifest background synchronization, and downstream invalidation.
  `visual_settings_routes.py` owns their HTTP paths. The service receives only
  storage/lock/contract-reference primitives; never restore business-operation
  callbacks from `server.py`.
- Step 3 service modules must not import `get_db`, declare `Depends`, own an
  `APIRouter`, or import the complete application module.
- `mask_manifest_service.py` owns Step 5 semantic blocks, Manifest repair,
  draft/final persistence, stale-group pruning, and production Reveal builds.
  `mask_preview_service.py` owns exact single-slide preview builds and reports,
  while `mask_editor_routes.py` owns the seven unchanged editor HTTP routes.
  Mask services receive only their frozen dependency records and must not
  import `server`, `get_db`, declare `Depends`, or own an `APIRouter`.
- `diagnostics_routes.py` and `storyboard_background.py` own explicit
  `APIRouter` instances and are included directly by `server.py`.
- `storyboard_service.py` owns Step 2 prompt/profile normalization, planning,
  visual-contract composition, validation, repair, and manual skeleton logic.
  `storyboard_routes.py` owns all Step 2 and storyboard-template HTTP paths.
  Dependencies are configured explicitly with `StoryboardDependencies`; never
  restore Step 2 route decorators in `server.py` or import the server module
  from storyboard code.
- `visual_contract_service.py` owns shared visual-type normalization,
  narration deduplication, visual-contract normalization, and contract slide
  identity reads. It must remain independent of FastAPI, database wiring, and
  the application module; Storyboard, Narration, TTS, Image, and Mask code
  should reuse this source of truth instead of duplicating contract rules.
- `runtime_support.py` owns bounded subprocess execution, safe validator
  stdout parsing, fallback JSON reads, JSON Markdown cleanup, debug-text
  persistence, bounded numeric parsing, range parsing, and nested timeout
  detection. It must remain independent of FastAPI, database wiring, and the
  application module; `server.py` may re-export these helpers for compatibility
  but must not restore their implementations.
- `json_llm_service.py` owns shared configured JSON generation and the bounded
  one-shot JSON repair path. `server.py` may re-export these helpers for route
  dependency wiring, but must not own model request or repair implementations.
- `project_path_service.py` owns validated project run directories, current
  Visual Contract slide identity checks, and slide artifact paths translated
  into stable HTTP errors. `template_utils.py` owns reusable template name
  validation and timestamps. Keep both independent of the application module.
- `server.py` is a composition root only: it configures dependency records,
  includes routers, installs middleware, and mounts static files. Do not add
  top-level business functions or request models to it. Size-boundary checks
  protect this rule and the previously extracted frontend, AI Mask, and
  Storyboard modules from regressing into monoliths.
- `project_runtime_service.py` owns project-scoped logging and secret
  redaction, artifact locks, current-slide image completeness, Reveal Manifest
  synchronization, TTS artifact adapters, and commit-owning workflow
  transitions. Initial article import completes Step 1 and begins Step 2 in one
  commit through `begin_storyboard_after_article_import`. It must remain
  independent of FastAPI, database wiring, and the
  application module; `server.py` may re-export these helpers for compatibility
  but must not restore their implementations.
- `repository_paths.py` is the only source of repository-root, runtime-data,
  style asset, storyboard template, and Prompt template file paths. Consumers
  may re-export or monkey-patch imported module-level names for compatibility,
  but must not recalculate these paths or add application wiring to the path
  registry. Global image-style storage initialization remains owned by
  `global_image_style_service.py`.
- `narration_service.py` and `narration_routes.py` own Step 6 initialization,
  annotation, repair, persistence, and HTTP paths. `tts_service.py` and
  `tts_routes.py` own Step 7 synthesis, retry/status, audio download, and
  confirmation. Both services receive narrow dependency records and must not
  import the application module or restore route decorators in `server.py`.
- `narration_audio_service.py` owns narration source/TTS synchronization,
  Minimax delivery markup, subtitle segmentation, narration file persistence,
  and beat-aligned audio timeline rewriting. It receives only
  `NarrationAudioDependencies`; never move these implementations back into
  `server.py` or add FastAPI/database wiring to the service.
- `project_service.py` and `project_routes.py` own project creation, listing,
  detail, AI mode, and deletion. Creating a project must remain independent
  from importing article content; an empty Step 1 project is valid.
- `one_click_routes.py` owns the One-click HTTP contract.
  `one_click_orchestrator.py` receives only `OneClickDependencies`; it must
  never receive the FastAPI application or the complete `server` module.
- `pipeline_services.py` receives an immutable `PipelineOperations` graph,
  grouped into storyboard, images, Mask, narration, and media capabilities.
  Add a named operation when the pipeline grows; never pass `server`,
  `ModuleType`, or an application namespace into this facade.
- `pptx_routes.py` owns the explicit PPTX HTTP contract.
  `pptx_service.py` owns persistent export jobs and artifact lifecycle, and
  receives only `PptxServiceDependencies` (`session_factory`, `runs_root`, and
  an optional executor). Never restore `register_pptx_routes(server_module)`.
- `video_routes.py` owns the explicit render, polling, MP4 collection,
  download, speed-adjustment, deletion, and legacy final-video routes.
  `video_render_service.py` owns only orchestration, the in-memory task cache,
  and per-project locks. `video_job_store.py` owns persistent SQLite jobs,
  `video_artifact_service.py` owns MP4 paths, freshness metadata, speed
  variants, and registry lifecycle, while `remotion_runner.py` owns bounded
  subprocess stages and color validation. Shared configuration and errors live
  in `video_contracts.py`. Never collapse these boundaries or move Step 8
  workers and route decorators back into `server.py`.
- Never restore `_register(server_module)` in diagnostics, storyboard
  background, or One-click code.
- Access control is installed explicitly from `app_security.py`.
- `route_inventory.py` is the only production inspection API for the effective
  HTTP route surface. FastAPI may retain included routers as nested entries;
  diagnostics and route-contract tests must not infer public routes from a
  direct `app.routes` scan.
- `ai_provider_service.py` owns the shared OpenAI-compatible client,
  bounded image decoding, project-canvas white-background normalization, image
  response extraction, and provider-specific image-generation fallbacks.
  It must not import the application module or own FastAPI/database wiring.
- `tts_provider_service.py` owns provider aliases/defaults, credential
  resolution, environment-only secret transport, generic TTS command
  construction, bounded retry/backoff behavior, and the MiniMax
  async/sync endpoint distinction (`is_minimax_async_endpoint`). It receives
  only `TtsProviderDependencies` and must not import `server` or own
  FastAPI/database wiring.
- `generation_governor.py` is the single owner of upstream request budgets and
  per-gateway concurrency. The quota is **gateway-global**, so the limiting key
  is `(resource_kind, gateway_host)` and never a project, account, or api_key —
  keying by project is what let multi-account runs multiply the gateway rate.
  Image traffic is metered per real HTTP request (`request()`), while TTS runs
  inside a helper subprocess whose requests cannot be intercepted, so it
  reserves an estimated page cost up front (`job()` + `tts_async_reservation`).
  Project and creation-package concurrency settings are **sub-quotas**: the
  effective fan-out is `min(global, project)`. Exhausted quota queues and
  retries; only `GovernorTimeout` surfaces, and it must degrade to a paused
  run rather than a hard failure. The module must stay independent of FastAPI,
  database wiring, `config_store`, and the application module — global settings
  access is injected through `GovernorDependencies`.
- `settings_service.py` owns global settings persistence, credential masking,
  masked-placeholder preservation, and provider connection checks.
  `config_portability_service.py` owns configuration export/import and
  validates every image reference before any write.
  `settings_routes.py` owns the eight unchanged `/api/settings` and
  `/api/config` HTTP routes, including bounded request streaming.
  These services receive only frozen dependency records and must not import
  `server`, `get_db`, declare `Depends`, or own an `APIRouter`.
- `article_service.py` owns the Step 1 article Prompt setting, topic-only
  generation contract, `inputs/article.md` source lifecycle, legacy brief
  migration, and change-triggered invalidation. `article_routes.py` owns the
  six unchanged settings/import/result HTTP routes. The service receives only
  `ArticleDependencies` and must not import `server`, `get_db`, declare
  `Depends`, or own an `APIRouter`.

Treat the remaining compatibility modules as migration debt, not as the normal
extension mechanism. Never reintroduce `sitecustomize.py`, polling installers,
or global standard-library monkey patches. New fixes should land in
`server.py`, normal service modules, `static/**`, or explicit application
startup code.

## Agent Contract Synchronization Policy

The application exposes an external Agent integration surface that must stay
in lockstep with every feature change:

- `agent_contract/capabilities.py` is the single capability registry. Agent
  API paths, MCP tool names, and CLI commands must only be declared there.
- `agent_contract/models.py` is the canonical export surface for Agent-facing
  request/response schemas; each schema is defined exactly once in its owning
  `agent_contract/domains/` module. `agent_api/domain_routes/` maps them onto
  internal services; `agent_api/routes.py` only composes routers and exports
  the explicit adapters used by dispatch. Never duplicate parameter definitions
  across layers or restore business adapters to the aggregate module.
- `agent_contract/versions.py` owns `AGENT_API_VERSION` and the contract hash.

Any change in the categories below MUST trigger the listed synchronization
steps in the same change set:

| Trigger | Mandatory synchronization |
| --- | --- |
| Internal service model gains/renames a field (e.g. `project_service.ProjectCreate`, stage result payloads) | Register the field in `checks/agent/test_contract_model_parity.py` mapping tables (contract field name, or `None` = intentionally hidden); expose it in `agent_contract/models.py` + `agent_api/routes.py` when Agents should control/read it; bump capability version |
| New pipeline stage / stage skip logic (e.g. `STAGES`, `mask_enabled` skip) | Verify `agent_contract/operations.py` `CHECKPOINT_STAGES` and progress mapping still hold; ensure skipped stages still report `done` so Agent progress math works |
| New/changed Agent-facing HTTP route | Register an `AgentCapability` in `agent_contract/capabilities.py` with version, models, and mappings; add tests to `checks/agent/test_transport_contract_sync.py` coverage |
| Any change touching request/response models or the capability registry | Bump the affected capability `version` (minor for additive-compatible fields), bump `AGENT_API_VERSION`, run `python scripts/generate_agent_contracts.py` and commit the regenerated `docs/agent/capability-matrix.md` |
| Any change touching request/response models or the capability registry (version discipline) | `scripts/check_contract_version_discipline.py`（quick 检查内置）对比 HEAD 快照：契约内容变化而 `AGENT_API_VERSION` 未递增即失败——版本 bump 是强制同步步骤，不再纯靠人工纪律 |
| Business logic change inside a behavior-sensitive service (generation/deletion/confirm/CAS/idempotency semantics, error codes, scope decisions) | Route decorators do not change, so no automated gate fires (review 2026-10-24 G1): bump the affected capability `behavior_version`, regenerate contract documents, describe the externally observable difference in the PR (`.github/pull_request_template.md` checklist) |
| Business routes declared on an imported router or inside a subdirectory package | Covered since the hardened source scan (`agent_contract/features.py` recurses into unexcluded directories and follows imported router names); standalone worker services must be listed in `_SCAN_EXCLUDED_FILES` with a reason |
| Database migration adding a project-visible column | Check whether `agent_contract/models.py` and `_project_summary` need the new column, and whether `checks/agent/test_contract_model_parity.py` mapping tables must be extended |

The parity tests in `checks/agent/test_contract_model_parity.py` fail loudly
whenever an internal model grows a field without a deliberate exposure
decision — treat that failure as a required step in the feature, not as an
obstacle to remove.

## Required Validation

Run before publishing:

```powershell
python -m compileall -q server.py runtime_support.py project_runtime_service.py repository_paths.py ai_provider_service.py generation_governor.py tts_provider_service.py tts_artifacts.py llm_concurrency.py narration_audio_service.py visual_contract_service.py settings_service.py config_portability_service.py settings_routes.py article_service.py article_routes.py diagnostics_routes.py storyboard_background.py storyboard_service.py storyboard_routes.py global_image_style_service.py global_image_style_routes.py image_workflow_service.py image_workflow_routes.py visual_settings_service.py visual_settings_routes.py mask_manifest_service.py mask_preview_service.py mask_editor_routes.py narration_service.py narration_routes.py tts_service.py tts_routes.py one_click_orchestrator.py one_click_routes.py pptx_export.py pptx_service.py pptx_routes.py video_contracts.py video_job_store.py video_artifact_service.py remotion_runner.py video_render_service.py video_routes.py ai_mask_config.py ai_mask_engine.py ai_mask_routes.py ai_mask_semantic_matcher.py ai_mask_service.py project_style_context.py project_style_routes.py project_profile_service.py project_profile_store.py project_style_reference_service.py project_style_reference_store.py project_style_template_service.py image_style_reverse_service.py step3_image_style_service.py database.py database_migrations.py invalidation_service.py reveal_manifest_service.py agent_contract scripts checks
node --check static/workflow_state.js
node --check static/flow.js
node checks/test_visible_flow.js
python -m pytest checks/test_database_migrations.py checks/test_invalidation_service.py -q
python -m pytest checks/test_source_runtime_safeguards.py -q
python -m pytest checks/agent/ -q
python scripts/generate_agent_contracts.py --check
python checks/test_reveal_mask_integrity.py
python checks/test_reveal_pipeline_isolation.py
python checks/test_slide_visual_invalidation.py
python checks/test_audio_confirmation.py
python checks/test_audio_tail_padding.py
Push-Location scripts/remotion
npm install
npx tsc --noEmit -p tsconfig.json
Pop-Location
```

For a populated run:

```powershell
python scripts/validate_reveal_scene.py --run-dir runs/<run_id> --repo-root .
python scripts/validate_run_assets.py --run-dir runs/<run_id> --repo-root . --require-layered
```

Also verify the visible steps in the local browser (including optional visible Step 7
when the digital-human feature is enabled), including the exact
Mask preview and a rendered MP4.

## Prompt Optimization Policy

All new or modified production prompts must use
`.agents/skills/optimize-prompts/SKILL.md` before implementation.

- Trace the real system message, user payload, attached images/files, output
  parser, fallback, and downstream consumer. Do not optimize a template in
  isolation.
- Keep model input minimum and necessary: stable rules appear once in the
  system prompt; each request contains only facts needed for the model's next
  decision; deterministically derivable fields stay in code.
- Do not ask a model to return IDs or fields that are absent from its input, or
  values that the application can expand, sort, count, or validate itself.
- Preserve user-editable prompt settings and complete previews. Migrate only
  recognized legacy built-in defaults; never overwrite genuine custom prompts.
- Add tests that prove the runtime payload, output contract, migration, and UI
  preview remain aligned.

## Git Rules

Commit reusable application and framework files:

```text
server.py
database.py
config_store.py
static/**
scripts/**
checks/**
config/**
references/**
schemas/**
templates/**
README.md
AGENTS.md
.gitignore
.env.example
```

Do not commit:

```text
runs/**
outputs/**
logs/**
data/**
scripts/remotion/public/runtime/**
*.mp4
*.mp3
*.wav
*.srt
.env
API keys or other credentials
```

Merged temporary branches with `ahead_by=0` relative to `main` should be deleted after confirming no follow-up work depends on them.

## Downstream impact registration

Every business edit that changes a generated input must declare its downstream
impact in `impact_registry.py` before adding an invalidation reason. Describe
the source, scope (project or slide), affected artifacts, and reuse policy.
Actual project changes are recorded by `project_impact_service.py`; acknowledging
an item does not override artifact freshness or generation gates.
Keep the user-facing impact inventory in `docs/downstream-impact.md` aligned
with that registration. Read-only navigation and no-op saves must not invalidate
artifacts or confirmations. New write paths need a regression check for no-op
behavior and for the smallest affected scope. Preserve recoverable user work;
generated caches may be rebuilt, while explicit deletion needs a separate action.
