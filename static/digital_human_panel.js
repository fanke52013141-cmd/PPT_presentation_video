// Digital Human Panel - 数字人讲解配置面板（上传形式 + 圆形窗口三向自定义）
// 三向自定义：
//   ① 圆内拖动 = 调整视频与框的相对位置（video.ox/oy）
//   ② 右下角手柄拖动 = 调整框大小（circle.r）
//   ③ 圆外拖动 = 调整框在页面上的位置（circle.cx/cy）
// 依赖全局 API / state / showToast / escHtml

(function () {
  "use strict";

  var PROJECT_PREFIX = "/api/projects";

  function initialState() {
    return {
      config: {
        enabled: false, mode: "latentsync", engine: "auto", shape: "circle",
        matting_mode: "auto", matting_color: "auto", matting_similarity: 0.15, matting_blend: 0.08,
        avatar_id: "",
        circle: { cx: 0.85, cy: 0.76, r: 0.12 },
        video: { ox: 0.65, oy: 0.75, zoom: 1 },
        slides: {},
      },
      audioReady: {}, audioExportIssue: "", outputReadiness: null,
      polling: {}, uploadVideoExists: false, videoSize: null,
      avatarUploaded: false, avatarUploadFeedback: null, audioReadyCount: 0, totalSlides: 0,
    };
  }

  var dhState = initialState();
  var persistence = new Map();
  const pendingAudioExports = new Set();
  var dhHealthSequence = 0;
  var dhConfigReadSequence = 0;
  var dhConfigWriteRevision = 0;
  var dhPreviewSequence = 0;
  let railStatus = null;
  let railRefreshTimer = null;
  let railReadSequence = 0;
  const presenterRunning = new Set(['submitting', 'queued', 'processing', 'waiting_external', 'publishing', 'submission_unknown']);

  function projectId() {
    return state.currentProject?.id || null;
  }

  function base(pid = projectId()) {
    return PROJECT_PREFIX + "/" + encodeURIComponent(pid) + "/digital-human";
  }

  function projectContext() {
    const pid = projectId();
    const version = workspaceNavigationVersion;
    return { pid, api: pid ? base(pid) : null, owns: () => isCurrentWorkspaceProject(pid, version) };
  }

  function enqueuePersistence(context, channel, execute) {
    let pending = persistence.get(context.pid);
    if (!pending) {
      pending = { tail: Promise.resolve(), errors: new Map() };
      persistence.set(context.pid, pending);
    }
    const operation = pending.tail.then(execute).then(result => {
      pending.errors.delete(channel);
      return result;
    }, error => {
      pending.errors.set(channel, error);
      throw error;
    });
    // All mutations for a project run in issue order. Their callers can see a
    // failure without poisoning another project or preventing an explicit retry.
    const settled = operation.catch(() => {});
    pending.tail = settled;
    settled.then(() => {
      if (pending.tail === settled && !pending.errors.size) persistence.delete(context.pid);
    });
    return operation;
  }

  async function waitForPendingPersistence(context = projectContext(), { allowFailure = false } = {}) {
    const pending = persistence.get(context.pid);
    if (!pending) return;
    let tail;
    do {
      tail = pending.tail;
      await tail;
    } while (tail !== pending.tail);
    if (!allowFailure && pending.errors.size) throw pending.errors.values().next().value;
  }

  function resetProjectState() {
    railStatus = null;
    ++railReadSequence;
    clearTimeout(railRefreshTimer);
    dhState = initialState();
    dhConfigReadSequence++;
    dhConfigWriteRevision++;
    setConfigReadFailure(false);
    const status = document.getElementById("dh-generate-status");
    if (status) { status.hidden = true; status.textContent = ""; }
    renderPageTaskState(status?.parentElement, 'digital-human-submit', null, '');
    const generate = document.getElementById("dh-btn-generate-all");
    if (generate) generate.disabled = false;
    syncAudioExportState();
    applyConfigToUI();
    loadPreview();
    const image = document.getElementById("dh-preview-slide");
    if (image) {
      image.hidden = true;
      image.removeAttribute("src");
    }
  }

  // ---------------- 加载与保存配置 ----------------

  function setConfigReadFailure(failed) {
    const warning = document.getElementById("dh-config-error");
    const enabled = document.getElementById("dh-enabled");
    if (warning) warning.hidden = !failed;
    if (enabled) enabled.disabled = failed;
    if (failed) {
      ++dhHealthSequence;
      const service = document.getElementById("dh-service-status");
      if (service) setUiTaskState(service, "error", "未能读取配置");
      const panel = document.getElementById("dh-panel-body");
      if (panel) panel.style.display = "none";
    }
  }

  async function loadConfig() {
    const context = projectContext();
    if (!context.owns()) return;
    var readSequence = ++dhConfigReadSequence;
    var writeRevision = dhConfigWriteRevision;
    var ownsCurrentConfig = function () {
      return context.owns() && readSequence === dhConfigReadSequence && writeRevision === dhConfigWriteRevision;
    };
    try {
      // Read after queued writes, but do not apply a response overtaken by a
      // newer read or by an input that the user changed while it was pending.
      await waitForPendingPersistence(context, { allowFailure: true });
      if (!ownsCurrentConfig()) return;
      var res = await API.get(context.api + "/config", { silent: true });
      if (!ownsCurrentConfig()) return;
      setConfigReadFailure(false);
      if (res && res.config) {
        dhState.config = res.config;
        if (!dhState.config.circle) dhState.config.circle = { cx: 0.85, cy: 0.76, r: 0.12 };
        if (!dhState.config.video) dhState.config.video = { ox: 0.65, oy: 0.75, zoom: 1 };
        if (!["circle", "rect", "cutout"].includes(dhState.config.shape)) dhState.config.shape = "circle";
        if (!["auto", "musetalk", "latentsync"].includes(dhState.config.engine)) dhState.config.engine = "auto";
        if (!["auto", "chromakey", "ai"].includes(dhState.config.matting_mode)) dhState.config.matting_mode = "auto";
        if (!dhState.config.matting_color) dhState.config.matting_color = "auto";
      }
      if (res && res.audio_ready) dhState.audioReady = res.audio_ready;
      if (res && res.audio_ready_count !== undefined) dhState.audioReadyCount = res.audio_ready_count;
      if (res && res.total_slides !== undefined) dhState.totalSlides = res.total_slides;
      if (res && res.slides) {
        dhState.config.slides = res.slides;
      }
      dhState.uploadVideoExists = !!(res && res.upload_video_exists);
      dhState.outputReadiness = res?.output_readiness || null;
      dhState.audioExportIssue = res?.audio_export_issue || "";
      syncAudioExportState();
      dhState.avatarUploaded = !!dhState.config.avatar_id;
      updateAudioStatus();
      applyConfigToUI();
      loadHealth();
      loadPreview();
      // 恢复未完成 job 的轮询（页面刷新后），静默处理已结束的旧任务
      if (dhState.config.slides) {
        Object.keys(dhState.config.slides).forEach(function (slideId) {
          var slide = dhState.config.slides[slideId];
          if (slide && slide.job_id &&
              (["submitting", "queued", "processing", "waiting_external", "publishing", "submission_unknown"].includes(slide.status))) {
            pollJob(slideId, slide.job_id, true);
          }
        });
      }
      publishRailStatus(context, presenterOutputStatus(res));
    } catch (e) {
      if (!ownsCurrentConfig()) return;
      publishRailStatus(context, { state: 'unknown' });
      setConfigReadFailure(true);
      console.error("[DH] loadConfig failed:", e);
    }
  }

  function applyConfigToUI() {
    var enabledEl = document.getElementById("dh-enabled");
    var body = document.getElementById("dh-panel-body");
    if (enabledEl) enabledEl.checked = !!dhState.config.enabled;
    if (body) body.style.display = dhState.config.enabled ? "" : "none";
    // 形状切换高亮
    var currentShape = ["circle", "rect", "cutout"].includes(dhState.config.shape) ? dhState.config.shape : "circle";
    document.querySelectorAll("[data-dh-shape]").forEach(function (btn) {
      var active = btn.getAttribute("data-dh-shape") === currentShape;
      btn.classList.toggle("dh-shape-active", active);
      btn.setAttribute("aria-pressed", String(active));
    });
    var mattingControls = document.getElementById("dh-matting-controls");
    if (mattingControls) mattingControls.hidden = currentShape !== "cutout";
    var mattingModeEl = document.getElementById("dh-matting-mode");
    if (mattingModeEl) mattingModeEl.value = dhState.config.matting_mode || "auto";
    var mattingColorEl = document.getElementById("dh-matting-color");
    if (mattingColorEl) {
      var targetColor = dhState.config.matting_color || "auto";
      var hasOption = Array.from(mattingColorEl.options).some(opt => opt.value === targetColor);
      mattingColorEl.value = hasOption ? targetColor : "auto";
    }
    // 模式选项卡
    updateModeTabs();
    var engineEl = document.getElementById("dh-engine");
    if (engineEl) engineEl.value = dhState.config.engine || "auto";
    var quality = document.getElementById("dh-sync-mode");
    if (quality) quality.value = dhState.config.sync_mode || "fast";
    var uploadStart = document.getElementById("dh-upload-start");
    if (uploadStart) uploadStart.value = dhState.config.upload_start_sec || 0;
    var uploadPolicy = document.getElementById("dh-upload-short-policy");
    if (uploadPolicy) uploadPolicy.value = dhState.config.upload_short_video_policy || "reject";
    // Restore the visible values together with the saved configuration.
    window.refreshPptSelectMenus?.();
    // 上传视频状态
    var uploadStatus = document.getElementById("dh-upload-video-status");
    if (uploadStatus) {
      const blocked = dhState.uploadVideoExists && dhState.outputReadiness?.ready === false;
      uploadStatus.textContent = blocked ? "已上传，暂不能合成" : dhState.uploadVideoExists ? "已上传" : "未上传";
      uploadStatus.style.color = "";
    }
    renderUploadTiming();
    // 上传按钮选中态视觉反馈
    var uploadVideoBtn = document.querySelector("#dh-upload-video-file");
    if (uploadVideoBtn && uploadVideoBtn.parentElement) {
      uploadVideoBtn.parentElement.classList.toggle("dh-uploaded", !!dhState.uploadVideoExists);
    }
    // 实拍底片状态
    updateAvatarUploadStatus();
    var avatarBtn = document.querySelector("#dh-comfyui-avatar-file");
    if (avatarBtn && avatarBtn.parentElement) {
      avatarBtn.parentElement.classList.toggle("dh-uploaded", !!dhState.avatarUploaded);
    }

  }

  function renderUploadTiming(error = "") {
    const feedback = document.getElementById("dh-upload-timing");
    const input = document.getElementById("dh-upload-start");
    const readiness = dhState.outputReadiness;
    const visible = dhState.config.enabled && dhState.config.mode === "upload";
    const invalid = visible && (!!error || readiness?.issues?.includes("upload_start_invalid"));
    if (input) input.setAttribute("aria-invalid", String(!!invalid));
    if (!feedback) return;
    const duration = readiness?.duration_sec;
    const expected = readiness?.expected_duration_sec;
    const details = [];
    if (Number.isFinite(duration)) details.push("素材 " + Number(duration.toFixed(2)) + " 秒");
    if (Number.isFinite(expected)) details.push("课程 " + Number(expected.toFixed(2)) + " 秒");
    // Use the renderer's measured duration and tolerance, not an independent
    // browser calculation that may disagree with the final MP4 preflight.
    const start = Number(dhState.config.upload_start_sec);
    if (!error && Number.isFinite(duration) && start > 0 && start < duration) {
      details.push("可用 " + Number((duration - start).toFixed(2)) + " 秒");
    }
    let issue = error || (dhState.uploadVideoExists && readiness?.ready === false && readiness.message);
    if (!error && readiness?.issues?.includes("upload_video_too_short") && start === 0) {
      issue = "讲师视频短于课程，请更换较长的视频或选择循环播放。";
    }
    const message = [details.join(" · "), issue].filter(Boolean).join("。");
    feedback.hidden = !visible || !message;
    if (feedback.hidden) feedback.textContent = "";
    else setUiTaskState(feedback, issue ? "error" : "done", message);
  }

  function updateAvatarUploadStatus() {
    const status = document.getElementById("dh-comfyui-avatar-status");
    if (!status) return;
    const feedback = dhState.avatarUploadFeedback;
    status.textContent = feedback?.message || (dhState.avatarUploaded ? "已上传" : "未上传实拍底片");
    status.style.color = !feedback && dhState.avatarUploaded ? "#4CAF50" : "";
    if (feedback) status.dataset.uploadState = feedback.state;
    else delete status.dataset.uploadState;
  }

  function updateModeTabs() {
    var mode = dhState.config.mode || "latentsync";
    var tabComfyui = document.getElementById("dh-tab-comfyui");
    var tabUpload = document.getElementById("dh-tab-upload");
    var panelComfyui = document.getElementById("dh-mode-panel-comfyui");
    var panelUpload = document.getElementById("dh-mode-panel-upload");
    if (tabComfyui) tabComfyui.classList.toggle("dh-tab-active", mode !== "upload");
    if (tabUpload) tabUpload.classList.toggle("dh-tab-active", mode === "upload");
    tabComfyui?.setAttribute("aria-pressed", String(mode !== "upload"));
    tabUpload?.setAttribute("aria-pressed", String(mode === "upload"));
    if (panelComfyui) panelComfyui.style.display = mode !== "upload" ? "" : "none";
    if (panelUpload) panelUpload.style.display = mode === "upload" ? "" : "none";
  }

  function switchMode(mode) {
    const context = projectContext();
    dhState.config.mode = mode;
    updateModeTabs();
    updateAudioStatus();
    loadHealth();
    saveConfig({ mode }).then(() => {
      if (context.owns()) loadConfig();
    }, () => {});
  }

  function saveConfig(fields) {
    const context = projectContext();
    if (!context.owns()) return Promise.resolve();
    const revision = ++dhConfigWriteRevision;
    const ownsCurrentWrite = () => context.owns() && revision === dhConfigWriteRevision;
    const enabledEl = document.getElementById("dh-enabled");
    const enabledOnly = fields === true;
    const patch = fields && Object.getPrototypeOf(fields) === Object.prototype ? fields : null;
    const payload = enabledOnly ? { enabled: !!enabledEl?.checked } : patch || {
      // The explicit layout save must not overwrite mode, upload state or
      // selected footage from an upload queued just before it.
      shape: dhState.config.shape || "circle",
      position: dhState.config.position || null,
      circle: { ...dhState.config.circle },
      video: { ...dhState.config.video },
    };
    const channel = "config:" + Object.keys(payload).sort().join(",");
    const operation = enqueuePersistence(context, channel, async () => {
      const res = await API.put(context.api + "/config", payload, { silent: true });
      if (ownsCurrentWrite()) {
        showToast("数字人讲解设置已保存");
        if (payload.enabled === false) publishRailStatus(context, { state: 'off' });
        else if ("enabled" in payload || "mode" in payload) {
          publishRailStatus(context, { state: 'unknown' });
        }
      }
      const errors = persistence.get(context.pid)?.errors;
      // Supersede errors only after the switch was accepted. A failed switch
      // or an unrelated edit in the active mode must still block submission.
      if (payload.enabled === false) {
        // This queue belongs exclusively to this project's optional presenter.
        errors?.clear();
      } else if (payload.mode === "latentsync") {
        for (const key of ["video", "config:upload_start_sec", "config:upload_short_video_policy"]) errors?.delete(key);
      } else if (payload.mode === "upload") {
        errors?.delete("avatar");
        errors?.delete("config:sync_mode");
      }
      return res;
    });
    operation.catch(error => {
      if (ownsCurrentWrite()) showToast("数字人设置保存失败：" + (error.message || "请重试"));
    }).finally(() => {
      if (enabledOnly && ownsCurrentWrite()) loadConfig();
    });
    return operation;
  }

  // ---------------- 服务状态 ----------------

  async function loadHealth() {
    var el = document.getElementById("dh-service-status");
    const context = projectContext();
    if (!el || !context.owns()) return;
    var request = ++dhHealthSequence;
    var isCurrent = function () { return request === dhHealthSequence && context.owns(); };
    el.setAttribute("role", "status");

    if (!dhState.config.enabled || dhState.config.mode === "upload") {
      // Neither skipping this optional step nor importing an existing video
      // requires a running lip-sync service.
      el.className = "dh-service-status";
      delete el.dataset.taskState;
      el.removeAttribute("aria-busy");
      el.textContent = dhState.config.enabled ? "直接上传 · 本地合成" : "未启用，可直接进入作品输出";
      return;
    }

    el.className = "dh-service-status";
    setUiTaskState(el, 'loading', '正在检查对口型服务');
    try {
      var res = await API.get(context.api + "/health", { silent: true });
      if (!isCurrent()) return;
      var mtReady = !!res?.musetalk_ready;
      var lsReady = !!res?.latentsync_ready;
      var anyReady = !!(res?.model_ready || mtReady || lsReady);
      if (mtReady && lsReady) {
        el.textContent = "双引擎就绪（MuseTalk 1.5 + LatentSync 1.6）";
      } else if (mtReady) {
        el.textContent = "MuseTalk 1.5 已就绪";
      } else if (lsReady) {
        el.textContent = "LatentSync 1.6 已就绪";
      } else if (res?.mock_mode && anyReady) {
        el.textContent = "对口型服务模拟模式已就绪";
      } else {
        el.textContent = res ? "对口型服务缺少模型文件" : "对口型服务状态未知";
      }
      el.className = "dh-service-status " + (anyReady ? "dh-ok" : "dh-warn");
    } catch (e) {
      if (!isCurrent()) return;
      el.textContent = "对口型服务未启动，仍可直接上传成品视频";
      el.className = "dh-service-status dh-error";
    } finally {
      if (isCurrent()) {
        setUiTaskState(el, el.classList.contains("dh-error") ? "error"
          : el.classList.contains("dh-ok") ? "done" : "pending", el.textContent);
      }
    }
  }

  // ---------------- 上传已生成视频（upload 模式） ----------------

  function uploadDigiVideo(file) {
    const context = projectContext();
    if (!file || !context.owns()) return;
    const revision = ++dhConfigWriteRevision;
    const owns = () => context.owns() && revision === dhConfigWriteRevision;
    const fd = new FormData();
    fd.append("file", file);
    const uploadStatus = document.getElementById("dh-upload-video-status");
    if (uploadStatus) {
      uploadStatus.textContent = "上传并保存中...";
      uploadStatus.style.color = "";
    }
    enqueuePersistence(context, "video", async () => {
      const res = await API.post(context.api + "/upload", fd, { silent: true });
      if (!res?.success) throw new Error(res?.detail || "服务器未确认数字人视频上传成功。");
      // The upload endpoint already persists enabled/mode. Never issue a
      // second PUT using a stale UI snapshot.
      persistence.get(context.pid)?.errors.delete("avatar");
      return res;
    }).then(() => {
      if (!context.owns()) return;
      loadConfig();
      if (owns()) showToast("讲师视频已上传，正在核对素材时长。");
    }, error => {
      if (!owns()) return;
      const message = "上传失败：" + (error.message || "未知错误");
      if (uploadStatus) {
        uploadStatus.textContent = message;
        uploadStatus.style.color = "#d73333";
      }
      showToast(message);
    });
  }

  // ---------------- 圆形窗口预览（三向自定义） ----------------

  function canvasSize() {
    var c = document.getElementById("dh-circle-canvas");
    if (!c) return { w: 640, h: 360 };
    return { w: c.clientWidth || 640, h: c.clientHeight || 360 };
  }

  function boundedNumber(value, min, max, fallback) {
    if (value == null || value === "") return fallback;
    const n = Number(value);
    return Number.isFinite(n) ? Math.min(max, Math.max(min, n)) : fallback;
  }

  function coverGeometry(diameter, width, height, cfg) {
    const zoom = boundedNumber(cfg.zoom, 1, 4, 1);
    const scale = diameter * zoom / Math.min(width, height);
    const sw = width * scale;
    const sh = height * scale;
    const excessX = Math.max(0, sw - diameter);
    const excessY = Math.max(0, sh - diameter);
    return {
      sw, sh, excessX, excessY,
      cropX: excessX * boundedNumber(cfg.ox, 0, 1, 0.5),
      cropY: excessY * boundedNumber(cfg.oy, 0, 1, 0.5),
    };
  }

  function presenterFrame(canvas, circle) {
    const diameter = Math.max(2, circle.r * 2 * Math.min(canvas.w, canvas.h));
    const position = dhState.config.position;
    const nativeSize = typeof getProjectCanvasGeometry === "function" ? getProjectCanvasGeometry(state.currentProject) : null;
    const left = nativeSize?.width && Number.isFinite(position?.x)
      ? position.x * canvas.w / nativeSize.width : circle.cx * canvas.w - diameter / 2;
    const top = nativeSize?.height && Number.isFinite(position?.y)
      ? position.y * canvas.h / nativeSize.height : circle.cy * canvas.h - diameter / 2;
    return { diameter, left, top };
  }

  function applyCircleToPreview() {
    var circle = dhState.config.circle || { cx: 0.85, cy: 0.76, r: 0.12 };
    var videoCfg = dhState.config.video || { ox: 0.65, oy: 0.75, zoom: 1 };
    var layer = document.getElementById("dh-circle-layer");
    var videoEl = document.getElementById("dh-preview-video");
    var handle = document.getElementById("dh-circle-resize");
    if (!layer) return;

    var c = canvasSize();
    const { diameter: D, left, top } = presenterFrame(c, circle);
    var canvas = document.getElementById("dh-circle-canvas");
    var edge = document.getElementById("dh-preview-boundary-status");
    if (canvas && edge) {
      var clipped = left < -.5 || left + D > c.w + .5 || top < -.5 || top + D > c.h + .5;
      edge.hidden = !clipped;
      canvas.classList.toggle("is-frame-cropped", clipped);
    }
    var shape = ["circle", "rect", "cutout"].includes(dhState.config.shape) ? dhState.config.shape : "circle";
    layer.style.left = left + "px";
    layer.style.top = top + "px";
    layer.style.width = D + "px";
    layer.style.height = D + "px";
    layer.style.clipPath = shape === "circle" ? "circle(50% at 50% 50%)" : "none";
    layer.style.borderRadius = shape === "circle" ? "50%" : shape === "cutout" ? "8px" : "0";
    layer.classList.toggle("is-cutout-preview", shape === "cutout");

    // 视频在框内 cover 缩放 + 平移（与后端 crop 逻辑一致）
    if (videoEl && dhState.videoSize?.w > 0 && dhState.videoSize?.h > 0) {
      const { sw, sh, cropX, cropY } = coverGeometry(D, dhState.videoSize.w, dhState.videoSize.h, videoCfg);
      videoEl.style.width = sw + "px";
      videoEl.style.height = sh + "px";
      videoEl.style.left = -cropX + "px";
      videoEl.style.top = -cropY + "px";
    } else if (videoEl) {
      videoEl.style.width = "100%";
      videoEl.style.height = "100%";
      videoEl.style.left = "0px";
      videoEl.style.top = "0px";
    }
    if (handle) {
      var handleSize = 18;
      handle.style.width = handleSize + "px";
      handle.style.height = handleSize + "px";
      // 手柄定位到圆形左上角边缘（canvas 坐标），避开 clip-path 裁剪
      handle.style.left = (left - handleSize / 2) + "px";
      handle.style.top = (top - handleSize / 2) + "px";
    }

    syncSliders(circle, videoCfg);
  }

  function loadPreview() {
    var video = document.getElementById("dh-preview-video");
    if (!video) return;
    const context = projectContext();
    var src = null;
    const version = Date.now() + "-" + (++dhPreviewSequence);
    var mode = dhState.config.mode || "latentsync";
    if (mode === "upload") {
      if (dhState.uploadVideoExists) src = context.api + "/upload/video?t=" + version;
    } else {
      // 优先用整段已生成的数字人视频
      var slides = dhState.config.slides || {};
      if (slides["full"] && slides["full"].video_exists) {
        src = base() + "/slides/full/video?t=" + version;
      } else {
        var firstDone = Object.keys(slides).find(function (sid) {
          return slides[sid] && slides[sid].video_exists;
        });
        if (firstDone) {
          src = base() + "/slides/" + encodeURIComponent(firstDone) + "/video?t=" + version;
        }
      }
    }
    video.parentElement?.classList.toggle("has-preview-video", Boolean(src));
    video.onloadedmetadata = video.onloadeddata = video.oncanplay = video.onseeked = video.ontimeupdate = null;
    if (!src) {
      video.pause();
      if (video.hasAttribute("src")) {
        video.removeAttribute("src");
        video.load();
      }
      dhState.videoSize = null;
      const refBox = document.getElementById("dh-video-ref-box");
      if (refBox) refBox.style.display = "none";
      applyCircleToPreview();
      return;
    }
    const requestedStart = mode === "upload" ? Number(dhState.config.upload_start_sec || 0) : 0;
    let start = 0;
    let captured = false;
    const ownSource = () => context.owns() && video.getAttribute("src") === src;
    const showFrame = () => {
      if (!ownSource() || captured || video.readyState < 2 || video.seeking) return;
      captured = true;
      captureFirstFrame(video);
      video.play()?.catch(() => {});
    };
    video.onloadedmetadata = () => {
      if (!ownSource()) return;
      dhState.videoSize = { w: video.videoWidth, h: video.videoHeight };
      applyCircleToPreview();
      start = Number.isFinite(requestedStart) && requestedStart > 0 && requestedStart < video.duration ? requestedStart : 0;
      if (start) video.currentTime = start;
      showFrame();
    };
    video.onloadeddata = showFrame;
    video.onseeked = showFrame;
    video.ontimeupdate = () => {
      if (ownSource() && start > 0 && video.currentTime + 0.05 < start) video.currentTime = start;
    };
    video.src = src;
    video.load();
  }

  // 从预览视频中抽取第一帧，显示到参考图区（dh-video-ref）
  function captureFirstFrame(video) {
    if (!video || video.readyState < 2) return;  // 需至少有当前帧数据
    try {
      var cv = document.createElement("canvas");
      var vw = video.videoWidth || 320;
      var vh = video.videoHeight || 320;
      cv.width = 320;
      cv.height = Math.round(320 * vh / Math.max(1, vw));
      var ctx = cv.getContext("2d");
      ctx.drawImage(video, 0, 0, cv.width, cv.height);
      var dataUrl = cv.toDataURL("image/jpeg", 0.85);
      var refImg = document.getElementById("dh-video-ref");
      var refBox = document.getElementById("dh-video-ref-box");
      if (refImg && dataUrl && dataUrl.length > 100) {
        refImg.src = dataUrl;
        if (refBox) refBox.style.display = "";
      }
    } catch (e) {
      console.warn("[DH] captureFirstFrame failed:", e);
    }
  }

  // ---------------- 三向拖动 ----------------

  function initCircleDrag() {
    var canvas = document.getElementById("dh-circle-canvas");
    if (!canvas || canvas.dataset.dhBound === "1") return;
    canvas.dataset.dhBound = "1";
    var dragging = null; // 'panVideo' | 'moveFrame' | 'resize'
    var last = { x: 0, y: 0 };

    function circleInfo() {
      var c = canvasSize();
      var circle = dhState.config.circle || { cx: 0.85, cy: 0.76, r: 0.12 };
      const { diameter: D, left, top } = presenterFrame(c, circle);
      return { c, circle, D, cx: left + D / 2, cy: top + D / 2 };
    }

    canvas.addEventListener("pointerdown", function (e) {
      var rect = canvas.getBoundingClientRect();
      var px = e.clientX - rect.left;
      var py = e.clientY - rect.top;
      var info = circleInfo();
      var dx = px - info.cx;
      var dy = py - info.cy;
      var dist = Math.sqrt(dx * dx + dy * dy);
      // 命中左上角手柄 → 调整大小
      var hx = info.cx - info.D / 2 - px;
      var hy = info.cy - info.D / 2 - py;
      if (hx <= 20 && hy <= 20 && hx >= -10 && hy >= -10 && dist > info.D * 0.4) {
        dragging = "resize";
      } else if (dist <= info.D / 2) {
        dragging = "panVideo"; // 圆内 → 平移视频
      } else {
        dragging = "moveFrame"; // 圆外 → 移动框
      }
      last.x = px;
      last.y = py;
      canvas.setPointerCapture(e.pointerId);
      e.preventDefault();
    });

    canvas.addEventListener("pointermove", function (e) {
      if (!dragging) return;
      var rect = canvas.getBoundingClientRect();
      var px = e.clientX - rect.left;
      var py = e.clientY - rect.top;
      var info = circleInfo();
      var circle = info.circle;
      var videoCfg = dhState.config.video || { ox: 0.65, oy: 0.75, zoom: 1 };

      if (dragging === "moveFrame") {
        dhState.config.position = null;
        circle.cx = Math.min(1, Math.max(0, info.cx / info.c.w + (px - last.x) / info.c.w));
        circle.cy = Math.min(1, Math.max(0, info.cy / info.c.h + (py - last.y) / info.c.h));
      } else if (dragging === "resize") {
        var dist = Math.sqrt((px - info.cx) * (px - info.cx) + (py - info.cy) * (py - info.cy));
        circle.r = Math.min(0.6, Math.max(0.06, dist / Math.min(info.c.w, info.c.h)));
      } else if (dragging === "panVideo") {
        if (dhState.videoSize?.w > 0 && dhState.videoSize?.h > 0) {
          const { excessX, excessY, cropX, cropY } = coverGeometry(info.D, dhState.videoSize.w, dhState.videoSize.h, videoCfg);
          if (excessX) videoCfg.ox = Math.max(0, Math.min(1, (cropX + px - last.x) / excessX));
          if (excessY) videoCfg.oy = Math.max(0, Math.min(1, (cropY + py - last.y) / excessY));
        }
      }
      last.x = px;
      last.y = py;
      applyCircleToPreview();
    });

    canvas.addEventListener("pointerup", function () {
      if (dragging) {
        dragging = null;
        saveConfig();
      }
    });
    canvas.addEventListener("pointercancel", function () {
      dragging = null;
    });
  }

  // ---------------- 滑块同步 ----------------

  function syncSliders(circle, videoCfg) {
    var map = [
      { s: "dh-slider-cx", v: "dh-val-cx", val: circle.cx, fmt: function (x) { return x.toFixed(2); } },
      { s: "dh-slider-cy", v: "dh-val-cy", val: circle.cy, fmt: function (x) { return x.toFixed(2); } },
      { s: "dh-slider-r", v: "dh-val-r", val: circle.r, fmt: function (x) { return x.toFixed(2); } },
      { s: "dh-slider-zoom", v: "dh-val-zoom", val: videoCfg.zoom, fmt: function (x) { return Math.round(x * 100) + "%"; } },
      { s: "dh-slider-ox", v: "dh-val-ox", val: videoCfg.ox, fmt: function (x) { return x.toFixed(2); } },
      { s: "dh-slider-oy", v: "dh-val-oy", val: videoCfg.oy, fmt: function (x) { return x.toFixed(2); } },
    ];
    map.forEach(function (m) {
      var sl = document.getElementById(m.s);
      var vl = document.getElementById(m.v);
      if (sl) {
        sl.value = String(m.val);
        sl.style.setProperty("--dh-progress", ((sl.value - sl.min) / (sl.max - sl.min) * 100) + "%");
      }
      if (vl && document.activeElement !== vl) vl.value = m.fmt(Number(m.val) || 0).replace("%", "");
    });
  }

  // ---------------- 固定布局（全局默认值） ----------------

  var FIXED_KEY = "PPT_DH_FIXED_LAYOUT";

  function getFixedLayout() {
    try {
      var raw = localStorage.getItem(FIXED_KEY);
      if (!raw) return null;
      var data = JSON.parse(raw);
      if (data && data.circle && data.video) return data;
    } catch (e) {}
    return null;
  }

  function applyFixedLayout() {
    var fixed = getFixedLayout();
    if (!fixed) return;
    dhState.config.circle = Object.assign({}, fixed.circle);
    dhState.config.video = Object.assign({}, fixed.video);
    dhState.config.position = null;
    if (fixed.shape) dhState.config.shape = fixed.shape;
  }

  function lockLayout() {
    var fixed = getFixedLayout();
    if (fixed) {
      localStorage.removeItem(FIXED_KEY);
      showToast("已解除固定布局");
    } else {
      try {
        localStorage.setItem(FIXED_KEY, JSON.stringify({
          circle: dhState.config.circle,
          video: dhState.config.video,
          shape: dhState.config.shape,
        }));
        showToast("当前布局已固定，可在其他项目点击「应用固定布局」。");
      } catch (e) {
        showToast("固定失败：" + ((e && e.message) || "未知错误"));
      }
    }
    updateLockUI();
  }

  function updateLockUI() {
    var btn = document.getElementById("dh-btn-lock");
    var status = document.getElementById("dh-lock-status");
    var fixed = getFixedLayout();
    if (btn) {
      btn.textContent = fixed ? "解除固定" : "固定当前布局";
      btn.classList.toggle("dh-locked", !!fixed);
      btn.setAttribute("aria-pressed", String(!!fixed));
    }
    if (status) status.hidden = !!fixed;
    const apply = document.getElementById("dh-btn-apply-layout");
    if (apply) apply.hidden = !fixed;
  }

  // ---------------- 位置预设 / 重置（保留函数，按钮已移除） ----------------

  function setShape(shape) {
    dhState.config.shape = ["circle", "rect", "cutout"].includes(shape) ? shape : "circle";
    applyConfigToUI();
    applyCircleToPreview();
    saveConfig();
  }

  // ---------------- 整段语音导出 ----------------

  function audioExportBlockReason() {
    if (window.hasStep6PendingEdits?.()) return "旁白尚未保存，请保存后补齐音频。";
    if (window.step7IsBusy?.()) return "正在生成音频，请在完成后再导出。";
    return dhState.audioExportIssue;
  }

  function syncAudioExportState(status = "") {
    const running = pendingAudioExports.has(projectId());
    const blocked = audioExportBlockReason();
    for (const id of ["step6-btn-export-audio", "dh-btn-export-audio"]) {
      const button = document.getElementById(id);
      if (!button) continue;
      button.dataset.exportLabel ??= button.textContent;
      button.textContent = running ? "语音导出中…" : button.dataset.exportLabel;
      button.dataset.exportTitle ??= button.title || "";
      button.title = blocked || button.dataset.exportTitle;
      button.disabled = running || !!blocked;
      button.setAttribute("aria-busy", String(running));
    }
    const feedback = document.getElementById("dh-audio-export-status");
    if (feedback) feedback.textContent = running ? "导出中…" : blocked || status;
  }

  async function exportFullAudio() {
    const context = projectContext();
    if (!context.owns() || pendingAudioExports.has(context.pid)) return;
    // The two manual buttons belong to one project, not one step. Navigation
    // within that workspace must not unlock a second export or lose the file.
    const owner = dhState;
    const ownsExport = () => projectId() === context.pid && dhState === owner;
    pendingAudioExports.add(context.pid);
    syncAudioExportState();
    let status = "";
    try {
      if (window.hasStep6PendingEdits?.()) {
        const saved = await window.flushStep6PendingEdits?.();
        if (!ownsExport()) return;
        if (!saved) throw new Error("旁白保存失败，请先保存修改。");
      }
      if (audioExportBlockReason()) throw new Error(audioExportBlockReason());
      const res = await API.post(context.api + "/export-audio", { gap_sec: 0.6 }, { timeoutMs: 900000, silent: true });
      if (!ownsExport()) return;
      if (!res?.success || !res.url) throw new Error(res?.detail || res?.message || "未收到音频下载链接");
      if (audioExportBlockReason()) throw new Error(audioExportBlockReason());
      // The GET rechecks freshness. Do not download an HTTP 409 as an MP3,
      // or deliver a previous draft after an edit made during transfer.
      const file = await API.getBinary(res.url, { timeoutMs: 900000, silent: true, cache: "no-store" });
      if (!ownsExport()) return;
      if (audioExportBlockReason()) throw new Error(audioExportBlockReason());
      if (!file?.size) throw new Error("未收到完整音频，请重新导出。");
      const url = URL.createObjectURL(file);
      try {
        const a = document.createElement("a");
        a.href = url;
        a.download = "course_audio_full.mp3";
        document.body.appendChild(a);
        a.click();
        a.remove();
      } finally {
        setTimeout(() => URL.revokeObjectURL(url), 10000);
      }
      const seconds = Number(res.duration_sec);
      status = "已导出 " + res.slides + " 页" + (seconds > 0 ? "，时长约 " + Math.ceil(seconds) + " 秒" : "");
    } catch (e) {
      if (!ownsExport()) return;
      status = "导出失败：" + (e?.detail || e?.message || "请重试");
      showToast(status, 7000);
      if (e?.status === 409) {
        if (state.currentStep === 6) void window.loadStep7Data?.().catch(() => {});
        else if (state.currentStep === 9) void loadConfig();
      }
    } finally {
      pendingAudioExports.delete(context.pid);
      if (projectId() === context.pid) syncAudioExportState(status);
    }
  }

  // ---------------- 实拍对口型生成 ----------------

  function updateGenerateButton() {
    const button = document.getElementById("dh-btn-generate-all");
    if (!button) return;
    const running = ["submitting", "queued", "processing", "waiting_external",
      "publishing", "submission_unknown"].includes(dhState.config.slides?.full?.status);
    const reason = running ? "已有讲师视频任务，请等待结果。"
      : !dhState.config.avatar_id ? "请先上传真人实拍底片。"
      : audioExportBlockReason() || (!dhState.audioReadyCount || dhState.audioReadyCount < dhState.totalSlides
        ? "请先完成第 5 步的旁白音频。" : "");
    button.disabled = !!reason || !!dhState.submitting;
    button.title = reason;
  }

  function updateAudioStatus() {
    updateGenerateButton();
    var el = document.getElementById("dh-slide-status");
    if (!el) return;
    var ready = dhState.audioReadyCount || 0;
    var total = dhState.totalSlides || 0;
    if (dhState.config.mode === "upload") {
      var prefix = total ? "旁白音频 " + ready + " / " + total + " 页就绪。" : "请先准备分镜和旁白。";
      el.replaceChildren();
      var hint = document.createElement("p");
      hint.className = "dh-slide-status-note";
      hint.textContent = prefix + (total && ready < total ? "请到第 5 步补齐旁白音频。" : "");
      el.append(hint);
      return;
    }
    var slides = dhState.config.slides || {};
    var labels = {
      queued: "排队中", processing: "生成中", waiting_external: "等待原任务结果",
      submitting: "正在提交", submission_unknown: "正在确认原任务", publishing: "正在保存结果",
      done: "完成", failed: "失败", awaiting_retry: "未找到原任务，可重试",
      submission_rejected: "提交被拒绝，请检查后重试",
      stale_source: "素材或旁白已变化，请重新生成", stale_audio: "旁白已变化，请重新生成",
      missing: "视频文件已缺失，请重新生成",
      unavailable: "任务不可用，请检查对口型服务",
      interrupted: "任务已中断，请重新生成", cancelled: "已停止，可重新生成",
    };

    // 优先显示整段数字人生成状态
    var fullItem = slides["full"];
    if (fullItem && fullItem.status) {
      var fst = fullItem.status;
      if (fst === "done" && fullItem.video_stale) fst = "stale_source";
      else if (fst === "done" && fullItem.video_exists === false) fst = "missing";
      const failed = ["failed", "awaiting_retry", "submission_rejected", "unavailable",
        "stale_source", "stale_audio", "missing", "interrupted", "cancelled"].includes(fst) || !labels[fst];
      var fcls = fst === "done" ? "dh-done" : failed ? "dh-failed" : "dh-busy";
      var baseLabel = labels[fst] || "无法确认任务状态，请重新打开本页";
      var progNum = Number(fullItem.progress);
      var progDetail = fullItem.progress_detail ? String(fullItem.progress_detail) : "";
      var label = (fst === "processing" && (Number.isFinite(progNum) && progNum > 0 || progDetail))
        ? baseLabel + (Number.isFinite(progNum) && progNum > 0 ? " " + Math.round(progNum) + "%" : "") + (progDetail ? " · " + progDetail : "")
        : baseLabel;
      var chips = '<span class="dh-slide-status-note">整段数字人视频</span>';
      chips += '<div style="margin-top:0.3rem;"><span class="dh-slide-chip ' + fcls + '">' +
               escHtml(label) + '</span></div>';
      if (fst === "done" && fullItem.video_exists) {
        chips += '<div style="margin-top:0.3rem;"><span class="dh-slide-status-note dh-video-ready">整段视频已生成，可在预览中查看</span></div>';
      }
      el.innerHTML = chips;
      renderPageTaskState(document.getElementById('dh-generate-status')?.parentElement, 'digital-human-submit', null, '');
      if (!failed && fst !== 'done') {
        renderPageTaskState(el, 'digital-human', fst === 'queued' ? 'queued' : 'running',
          fst === 'queued' ? '数字人任务排队中' : '数字人视频 · ' + label, 'video');
      } else {
        el.setAttribute('aria-busy', 'false');
        el.classList.remove('is-page-task-loading');
      }
      var chip = el.querySelector('.dh-slide-chip');
      setUiTaskState(chip, fst === 'done' ? 'done' : failed ? 'error' : fst === 'queued' ? 'queued' : 'running', label);
      return;
    }

    var chips = "";
    if (total === 0) {
      chips = '<span class="dh-slide-status-note">尚未导入文章或生成故事板</span>';
    } else if (ready === 0) {
      chips = '<span class="dh-slide-status-note">⚠️ 尚无已合成的旁白音频（0 / ' + total + ' 页）。请先完成第 5 步「旁白与音频」。</span>';
    } else {
      chips = '<span class="dh-slide-status-note">音频就绪：' + ready + '/' + total + ' 页。生成整段讲师视频时会合并这些旁白。</span>';
    }
    el.innerHTML = chips;
  }


  function markSlideStatus(slideId, status, extra) {
    if (!dhState.config.slides) dhState.config.slides = {};
    dhState.config.slides[slideId] = Object.assign({}, dhState.config.slides[slideId], extra || {}, { status: status });
    updateAudioStatus();
  }

  async function pollJob(slideId, jobId, silent = false) {
    const context = projectContext();
    if (!context.owns()) return;
    const polling = dhState.polling;
    if (polling[jobId]) return;
    polling[jobId] = true;
    var label = slideId === "full" ? "整段" : "页面 " + slideId;
    try {
      var lastWarning = 0;
      let retryDelay = 2000;
      while (true) {
        await sleep(retryDelay);
        if (!context.owns()) return;
        var res;
        try {
          res = await API.get(context.api + "/jobs/" + encodeURIComponent(jobId), { silent: true });
        } catch (error) {
          if (!context.owns()) return;
          if (error.status === 404) {
            await loadConfig();
            return;
          }
          if (Date.now() - lastWarning > 60000) {
            showToast("暂时无法查询数字人任务，正在重试；请勿重复提交。");
            lastWarning = Date.now();
          }
          retryDelay = Math.min(30000, retryDelay * 2);
          continue;
        }
        if (!context.owns()) return;
        retryDelay = 2000;
        var job = res && res.job ? res.job : res;
        if (job && job.stale) {
          markSlideStatus(slideId, "stale_source");
          if (!silent) showToast("讲师素材或旁白已变化，请重新生成讲师视频");
          await loadConfig();
          break;
        }
        var status = job && job.status;
        if (status === "done" && job.video_exists === true) {
          markSlideStatus(slideId, "done");
          // 标记视频已存在，使 loadPreview 能定位到视频源
          if (!dhState.config.slides) dhState.config.slides = {};
          if (!dhState.config.slides[slideId]) dhState.config.slides[slideId] = {};
          dhState.config.slides[slideId].video_exists = true;
          dhState.config.slides[slideId].video_stale = false;
          updateAudioStatus();
          loadPreview();
          if (!silent) showToast(label + " 数字人已生成");
          break;
        } else if (["failed", "awaiting_retry", "submission_rejected"].includes(status)) {
          markSlideStatus(slideId, status);
          if (!silent) showToast(label + " 生成失败：" + ((job && job.error) || "未知错误"));
          break;
        } else if (status === "unavailable") {
          markSlideStatus(slideId, "failed");
          if (!silent) showToast("该任务不可用，请确认模型与服务状态");
          break;
        } else if (status === "publication_failed") {
          markSlideStatus(slideId, "publishing");
          if (Date.now() - lastWarning > 60000) {
            showToast(job.publication_error || "数字人视频保存失败，正在重试。");
            lastWarning = Date.now();
          }
          retryDelay = 7000;
        } else {
          if (Number(job?.retry_after_sec) > 0) {
            retryDelay = Math.min(30000, Number(job.retry_after_sec) * 1000);
          }
          markSlideStatus(slideId, status === "done" ? "publishing" : status || "processing", {
            progress: job?.progress,
            progress_detail: job?.progress_detail,
          });
        }
      }
    } catch (e) {
      console.error("[DH] pollJob failed:", e);
      if (context.owns()) markSlideStatus(slideId, "failed");
    } finally {
      delete polling[jobId];
      if (context.owns()) void refreshRailStatus();
    }
  }

  async function generateAll() {
    const context = projectContext();
    if (!context.owns()) return;
    if (!dhState.config.avatar_id) {
      showToast("请先上传真人实拍底片");
      return;
    }
    var ready = dhState.audioReadyCount || 0;
    var total = dhState.totalSlides || 0;
    if (audioExportBlockReason() || !ready || ready < total) {
      showToast(audioExportBlockReason() || "旁白音频未就绪（" + ready + " / " + total + " 页），请先补齐音频。");
      return;
    }

    var btn = document.getElementById("dh-btn-generate-all");
    dhState.submitting = true;
    if (btn) btn.disabled = true;

    const statusEl = document.getElementById("dh-generate-status");
    try {
      await waitForPendingPersistence(context);
      if (!context.owns()) return;
      await saveConfig();
      if (!context.owns()) return;
      // Match the same continuous audio timeline used for the final video.
      if (statusEl) statusEl.hidden = false;
      setUiTaskState(statusEl, 'running', '正在合并 ' + ready + ' 页音频');
      renderPageTaskState(statusEl?.parentElement, 'digital-human-submit', 'running', '正在准备数字人视频与旁白音频', 'video');
      var gapSec = dhState.config.mode === "latentsync" ? 0.4 : 0.6;
      var exportRes = await API.post(context.api + "/export-audio", { gap_sec: gapSec, align_to_video: true }, { timeoutMs: 900000, silent: true });
      if (!context.owns()) return;
      if (!exportRes || !exportRes.success) {
        setUiTaskState(statusEl, 'error', "音频合并失败");
        showToast((exportRes && exportRes.detail) || "导出整段语音失败");
        updateAudioStatus();
        return;
      }

      // 第二步：使用整段音频创建单个数字人生成任务
      setUiTaskState(statusEl, 'running', '正在提交数字人生成任务');
      var res = await API.post(context.api + "/generate-full", {
        avatar_id: dhState.config.avatar_id,
      }, { silent: true });
      if (!context.owns()) return;
      if (res && res.job_id) {
        if (statusEl) statusEl.hidden = true;
        markSlideStatus("full", res.status === "done" ? "publishing" : res.status || "queued");
        pollJob("full", res.job_id);
        showToast("已提交整段讲师视频任务（" + exportRes.slides + " 页音频已合并），可在此查看生成进度。");
      } else if (res && res.detail) {
        setUiTaskState(statusEl, 'error', res.detail);
        showToast(res.detail);
        updateAudioStatus();
      } else {
        setUiTaskState(statusEl, "error", "未收到生成任务，请重试");
      }
    } catch (e) {
      if (!context.owns()) return;
      console.error("[DH] generateAll failed:", e);
      setUiTaskState(statusEl, 'error', "生成失败：" + (e?.message || "请求未完成"));
      renderPageTaskState(statusEl?.parentElement, 'digital-human-submit', 'error', '数字人生成失败，请重试', 'video');
      showToast("生成失败：" + ((e && (e.detail || e.message)) || "未知错误"));
      updateAudioStatus();
    } finally {
      if (context.owns()) {
        dhState.submitting = false;
        updateGenerateButton();
        renderPageTaskState(statusEl?.parentElement, 'digital-human-submit', null, '');
        if (statusEl) statusEl.hidden = statusEl.dataset.taskState !== 'error';
      }
    }
  }

  // renderSlideStatus 已合并到 updateAudioStatus

  function sleep(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }


  // ---------------- 初始化 ----------------

  function init() {
    var panel = document.getElementById("digital-human-panel");
    if (!panel) return;
    var preview = panel.querySelector("#dh-circle-canvas");
    if (preview && !document.getElementById("dh-preview-boundary-status")) {
      var boundary = document.createElement("p");
      boundary.id = "dh-preview-boundary-status";
      boundary.setAttribute("role", "status");
      boundary.hidden = true;
      boundary.textContent = "画框部分超出画面，成片会裁掉超出部分。可移动或缩小画框。";
      preview.after(boundary);
    }

    var enabledEl = document.getElementById("dh-enabled");
    var btnGenAll = document.getElementById("dh-btn-generate-all");
    var btnSave = document.getElementById("dh-btn-save");
    var btnLock = document.getElementById("dh-btn-lock");

    document.getElementById("dh-config-retry")?.addEventListener("click", async function () {
      this.disabled = true;
      this.textContent = "读取中…";
      await loadConfig();
      this.disabled = false;
      this.textContent = "重试读取";
      if (document.getElementById("dh-config-error")?.hidden) enabledEl?.focus();
    });
    if (enabledEl) {
      enabledEl.addEventListener("change", function () {
        var body = document.getElementById("dh-panel-body");
        if (body) body.style.display = enabledEl.checked ? "" : "none";
        dhState.config.enabled = enabledEl.checked;
        loadHealth();
        updateAudioStatus();
        saveConfig(true);
      });
    }
    // 数值精调滑块
    var dhSliders = [
      { id: "dh-slider-cx", key: "circle", prop: "cx" },
      { id: "dh-slider-cy", key: "circle", prop: "cy" },
      { id: "dh-slider-r", key: "circle", prop: "r" },
      { id: "dh-slider-zoom", key: "video", prop: "zoom" },
      { id: "dh-slider-ox", key: "video", prop: "ox" },
      { id: "dh-slider-oy", key: "video", prop: "oy" },
    ];
    dhSliders.forEach(function (s) {
      var el = document.getElementById(s.id);
      if (!el) return;
      const field = document.getElementById(s.id.replace("slider", "val"));
      const factor = s.prop === "zoom" ? 100 : 1;
      if (field) {
        for (const key of ["min", "max", "step"]) field[key] = String(Math.round(Number(el[key]) * factor * 100) / 100);
        const apply = () => {
          if (!dhState.config[s.key] || field.value === "") return;
          el.value = String(Number(field.value) / factor);
          dhState.config[s.key][s.prop] = Number(el.value);
          applyCircleToPreview();
        };
        field.addEventListener("input", apply);
        field.addEventListener("change", () => {
          apply();
          field.value = String(Math.round(Number(el.value) * factor * 100) / 100);
          saveConfig();
        });
        field.addEventListener("blur", () => { field.value = String(Math.round(Number(el.value) * factor * 100) / 100); });
        field.addEventListener("keydown", event => { if (event.key === "Enter") field.blur(); });
      }
      el.addEventListener("input", function () {
        if (!dhState.config[s.key]) return;
        dhState.config[s.key][s.prop] = Number(el.value);
        applyCircleToPreview();
      });
      el.addEventListener("change", function () {
        saveConfig();
      });
    });
    if (btnGenAll) btnGenAll.addEventListener("click", generateAll);
    if (btnSave) btnSave.addEventListener("click", () => saveConfig());
    document.getElementById("dh-btn-apply-layout")?.addEventListener("click", () => {
      if (!getFixedLayout()) { updateLockUI(); return; }
      applyFixedLayout();
      applyConfigToUI();
      applyCircleToPreview();
      saveConfig();
    });
    if (btnLock) btnLock.addEventListener("click", lockLayout);

    // 模式选项卡切换
    var tabComfyui = document.getElementById("dh-tab-comfyui");
    var tabUpload = document.getElementById("dh-tab-upload");
    if (tabComfyui) tabComfyui.addEventListener("click", function () { switchMode("latentsync"); });
    if (tabUpload) tabUpload.addEventListener("click", function () { switchMode("upload"); });
    var engineEl = document.getElementById("dh-engine");
    if (engineEl) engineEl.addEventListener("change", function () {
      dhState.config.engine = engineEl.value;
      saveConfig({ engine: engineEl.value });
    });
    var quality = document.getElementById("dh-sync-mode");
    if (quality) quality.addEventListener("change", function () {
      dhState.config.sync_mode = quality.value;
      saveConfig({ sync_mode: quality.value });
    });
    var mattingModeEl = document.getElementById("dh-matting-mode");
    if (mattingModeEl) mattingModeEl.addEventListener("change", function () {
      dhState.config.matting_mode = mattingModeEl.value;
      saveConfig({ matting_mode: mattingModeEl.value });
    });
    var mattingColorEl = document.getElementById("dh-matting-color");
    if (mattingColorEl) mattingColorEl.addEventListener("change", function () {
      dhState.config.matting_color = mattingColorEl.value;
      saveConfig({ matting_color: mattingColorEl.value });
    });
    var uploadStart = document.getElementById("dh-upload-start");
    if (uploadStart) uploadStart.addEventListener("change", function () {
      dhState.config.upload_start_sec = Number(uploadStart.value);
      const context = projectContext();
      const requested = dhState.config.upload_start_sec;
      saveConfig({ upload_start_sec: requested }).then(() => {
        if (context.owns()) loadConfig();
      }, error => {
        if (context.owns() && requested === dhState.config.upload_start_sec) {
          renderUploadTiming(error.message || "视频起点未保存，请重新设置。");
        }
      });
    });
    var uploadPolicy = document.getElementById("dh-upload-short-policy");
    if (uploadPolicy) uploadPolicy.addEventListener("change", function () {
      dhState.config.upload_short_video_policy = uploadPolicy.value;
      const context = projectContext();
      saveConfig({ upload_short_video_policy: uploadPolicy.value }).then(() => {
        if (context.owns()) loadConfig();
      }, () => {});
    });

    // 导入视频上传
    var uploadVideoFile = document.getElementById("dh-upload-video-file");
    if (uploadVideoFile) {
      uploadVideoFile.addEventListener("change", function () {
        uploadDigiVideo(uploadVideoFile.files?.[0]);
        uploadVideoFile.value = "";
      });
    }

    // event_bindings.js 在此扩展模块之前注册了原有的点击处理器。用捕获
    // 阶段等待未完成上传/配置保存后再导航，确保“进入作品输出”不会抢在
    // enabled 与 mode 写入项目配置之前执行。
    var enterOutputBtn = document.getElementById("step9-btn-skip");
    if (enterOutputBtn) {
      enterOutputBtn.addEventListener("click", async function (event) {
        event.preventDefault();
        event.stopImmediatePropagation();
        const context = projectContext();
        try {
          await waitForPendingPersistence(context);
          if (context.owns()) await window.navigateToStep(8);
        } catch (e) {
          if (context.owns()) showToast("数字人设置保存失败，请重试后再进入作品输出。", 7000);
        }
      }, true);
    }

    var cfAvatarFile = document.getElementById("dh-comfyui-avatar-file");
    if (cfAvatarFile) {
      cfAvatarFile.addEventListener("change", function () {
        uploadAvatar(cfAvatarFile.files?.[0]);
        cfAvatarFile.value = "";
      });
    }

    var btnExportAudio = document.getElementById("dh-btn-export-audio");
    if (btnExportAudio) btnExportAudio.addEventListener("click", exportFullAudio);
    // 第 6 步工具栏的导出按钮也复用同一逻辑
    var btnStep6Export = document.getElementById("step6-btn-export-audio");
    if (btnStep6Export) btnStep6Export.addEventListener("click", exportFullAudio);
    document.addEventListener("ppt:workspace-opened", () => syncAudioExportState());

    document.querySelectorAll("[data-dh-shape]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        setShape(btn.getAttribute("data-dh-shape"));
      });
    });

    var video = document.getElementById("dh-preview-video");
    if (video) {
      video.addEventListener("error", function () {
        dhState.videoSize = null;
      });
    }

    initCircleDrag();
    const canvas = document.getElementById("dh-circle-canvas");
    if (canvas && typeof ResizeObserver === "function") {
      new ResizeObserver(() => {
        if (canvas.clientWidth && canvas.clientHeight) applyCircleToPreview();
      }).observe(canvas);
    }
    updateLockUI();
    loadHealth();
    loadConfig();
  }

  function uploadAvatar(file) {
    const context = projectContext();
    if (!file || !context.owns()) return;
    ++dhConfigWriteRevision;
    const feedback = dhState.avatarUploadFeedback = {state: "loading", message: "正在上传实拍底片…"};
    const ownsFeedback = () => context.owns() && dhState.avatarUploadFeedback === feedback;
    updateAvatarUploadStatus();
    const fd = new FormData();
    fd.append("file", file);
    fd.append("name", file.name);
    enqueuePersistence(context, "avatar", async () => {
      const res = await API.post(context.api + "/avatars", fd, { silent: true });
      if (!res?.avatar_id) throw new Error(res?.detail || "服务器未确认实拍底片上传成功。");
      // Uploading the footage registers it; choose it only for the original
      // project, even if the user has left the workspace meanwhile.
      await API.put(context.api + "/config", { avatar_id: res.avatar_id }, { silent: true });
    }).then(() => {
      if (!context.owns()) return;
      if (ownsFeedback()) {
        dhState.avatarUploadFeedback = null;
        dhState.avatarUploaded = true;
        updateAvatarUploadStatus();
      }
      loadConfig();
    }, error => {
      if (!ownsFeedback()) return;
      const detail = error.detail || error.message || "未知错误";
      const unavailable = [500, 502, 503, 504].includes(error.status)
        && /数字人服务不可用|connection refused|ECONNREFUSED|\[WinError 10061\]|\[Errno (?:111|61)\]/i.test(detail);
      feedback.state = "error";
      feedback.message = unavailable
        ? "上传失败：请启动对口型服务后重试，或切换到「直接上传视频」。"
        : "实拍底片上传失败：" + detail;
      updateAvatarUploadStatus();
      showToast(feedback.message);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  // 步骤 8 面板显示时刷新一次
  var dhRefreshTimer = null;
  function scheduleRefresh() {
    if (dhRefreshTimer) clearTimeout(dhRefreshTimer);
    const context = projectContext();
    dhRefreshTimer = setTimeout(function () {
      if (!context.owns()) return;
      loadHealth();
      loadConfig();
    }, 400);
  }
  window.addEventListener("dh-step8-visible", scheduleRefresh);

  // ---- 统一命名空间挂载（兼容旧接口） ----
  // 所有公开接口通过 window.DigitalHumanPanel 暴露，
  // 同时保留原有 window.loadStep9Data 等别名确保向后兼容
  async function loadPreviewSlide() {
    const image = document.getElementById("dh-preview-slide");
    const context = projectContext();
    if (!image || !context.owns()) return;
    image.hidden = true;
    image.removeAttribute("src");
    try {
      const result = await API.get(`/api/projects/${encodeURIComponent(context.pid)}/steps/3/images`, { silent: true });
      if (!context.owns()) return;
      const cover = result.images?.find(item => item.exists && item.url);
      if (!cover) return;
      image.src = cover.url;
      image.hidden = false;
    } catch (_) {
      // A failed slide preview must not prevent configuring the presenter.
    }
  }

  function presenterOutputStatus(res) {
    const config = res?.config || {};
    const readiness = res?.output_readiness;
    const enabled = readiness?.enabled ?? (config.enabled === true);
    if (!enabled) {
      return { state: 'off', enabled: false, canRender: true, message: '本次 MP4 不包含数字人。' };
    }
    const mode = config.mode || 'latentsync';
    const full = res?.slides?.full;
    const sourceReady = typeof readiness?.ready === 'boolean' ? readiness.ready
      : mode === 'upload' ? !!res?.upload_video_exists : !!(full?.video_exists && !full.video_stale);
    if (sourceReady) {
      return { state: 'ready', enabled: true, canRender: true,
        message: '数字人素材已就绪，本次生成 MP4 将包含数字人。',
        whenOutputReadyMessage: '数字人素材已就绪，本次生成 MP4 将包含数字人。' };
    }
    const issues = readiness?.issues || [];
    if (issues.includes('presenter_config_invalid')) {
      return { state: 'unknown', enabled: true, canRender: false,
        message: readiness.message || '数字人设置无法读取，请检查后重试。' };
    }
    const stale = full?.video_stale || full?.status === 'stale_audio'
      || issues.some(issue => issue === 'presenter_source_stale' || issue === 'presenter_audio_stale');
    const running = mode !== 'upload' && presenterRunning.has(full?.status);
    const sourceLabel = mode === 'upload' ? '已上传的数字人视频' : '已生成的整段数字人视频';
    return {
      state: running ? 'running' : stale ? 'stale' : 'waiting', enabled: true, canRender: false,
      message: running ? '数字人视频正在生成，完成后可继续导出。'
        : readiness?.message || (stale ? '数字人素材或旁白已变化，请重新生成数字人视频。'
          : '数字人已启用，但' + sourceLabel + '未就绪；请先完成数字人视频准备。'),
    };
  }

  function publishRailStatus(context, status) {
    if (!context.owns()) return;
    if (railStatus?.projectId === context.pid && railStatus.state === status.state) return;
    railStatus = { projectId: context.pid, state: status.state };
    // Updating presenter state must never change the actual selected step.
    if (typeof updateStepperUI === 'function') updateStepperUI(state.currentStep, state.currentProject.step_status);
  }

  async function getPresenterOutputStatus() {
    const context = projectContext();
    const request = ++railReadSequence;
    if (!context.owns()) return { state: 'off', enabled: false, canRender: true, message: '未选择项目。' };
    try {
      await waitForPendingPersistence(context);
      if (!context.owns()) throw new Error('项目已切换，请重新检查数字人设置。');
      const res = await API.get(context.api + '/config', { silent: true });
      if (!context.owns()) throw new Error('项目已切换，请重新检查数字人设置。');
      if (res?.success === false || !res?.config) throw new Error('未能读取数字人配置');
      const status = presenterOutputStatus(res);
      if (request === railReadSequence) publishRailStatus(context, status);
      return status;
    } catch (error) {
      if (request === railReadSequence) publishRailStatus(context, { state: 'unknown' });
      throw error;
    }
  }

  async function refreshRailStatus() {
    if (!document.getElementById('step-panel-9')) return;
    await getPresenterOutputStatus().catch(() => {});
  }

  document.addEventListener('ppt:project-write', event => {
    const { projectId, path } = event.detail || {};
    if (projectId !== state.currentProject?.id || !(/^(steps\/(?:6|7)\/|digital-human(?:\/|$)|creation-config(?:\/|$))/.test(path))) return;
    clearTimeout(railRefreshTimer);
    const entry = workspaceEntryGeneration;
    railRefreshTimer = setTimeout(() => {
      if (entry === workspaceEntryGeneration && state.currentProject?.id === projectId) void refreshRailStatus();
    }, 200);
  });

  const dhPanel = {
    loadStep9Data: async function () {
      await Promise.all([loadHealth(), loadConfig(), loadPreviewSlide()]);
    },
    navigateToStep: (...args) => window.navigateToStep?.(...args),
    getRailState: pid => railStatus?.projectId === pid ? railStatus.state : 'unknown',
    refreshRailStatus,
    getStateSnapshot: () => JSON.parse(JSON.stringify(dhState)),
    resetProjectState,
    syncAudioExportState,
    setNarrationReadiness: function (reason) {
      dhState.audioExportIssue = reason || '';
      syncAudioExportState();
    },
    waitForPendingPersistence: () => waitForPendingPersistence(),
    getOutputStatus: async function () { return getPresenterOutputStatus(); },
  };

  window.DigitalHumanPanel = dhPanel;
  window.loadStep9Data = dhPanel.loadStep9Data;
})();
