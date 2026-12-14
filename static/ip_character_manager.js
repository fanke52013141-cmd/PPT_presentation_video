// IP Character Manager - Step 3 IP 形象管理前端逻辑
// 依赖全局 API / state / showToast / escHtml

(function () {
  "use strict";

  const MAX_CHARACTERS = 2;
  const DEFAULT_PROMPT_TEMPLATE =
    "<IPCharacterRequirements>\n" +
    "【IP 形象融入要求】\n" +
    "请把以下 IP 形象角色自然融入本页画面，保持每个角色的外观、配色与风格高度一致：\n" +
    "{characters}\n" +
    "约束（与生图固定规则同等重要，不得违反）：\n" +
    "1. 每个已列出的角色都必须出现在画面中，不得省略或替换。\n" +
    "2. 多个角色互不重叠，也不得遮挡标题、正文文字、图表或关键标签；角色与其它视觉元素之间保留清晰间隙。\n" +
    "3. 角色必须位于画面内容区（y<930），不得进入底部字幕安全区，不得覆盖页面上方主标题区。\n" +
    "4. 若某个角色标注了放置位置，请尽量放在该位置；仅当该位置会遮挡关键文字或与其它元素冲突时才可调整。\n" +
    "5. 请确保 IP 形象与页面其它视觉元素和谐共存，整体保持专业、美观的排版。\n" +
    "</IPCharacterRequirements>";
  const FALLBACK_POSITIONS = [
    { value: "", label: "不限制" },
    { value: "left_top", label: "左上角" },
    { value: "left_bottom", label: "左下角" },
    { value: "right_top", label: "右上角" },
    { value: "right_bottom", label: "右下角" },
    { value: "center", label: "居中" },
  ];

  let ipManifest = null;
  const panel = () => document.getElementById("modal-ip-character");
  const cardCount = () => panel().querySelectorAll(".ip-character-card").length;

  function invalidateImagePrompts() {
    window.invalidateStep3PromptCache?.();
    void window.refreshStep3Prompts?.().catch(() => {});
  }

  function getProjectId() {
    // workflow_state.js 中 state 用 const 声明，属于全局词法作用域而非 window 的属性，
    // 因此不能通过 window.state 访问。这里优先直接引用全局 state，
    // 并兼容 window.PPTStudio.getCurrentProject() 运行时桥接（与其它扩展脚本一致）。
    var project = null;
    try {
      if (typeof state !== "undefined" && state && state.currentProject) {
        project = state.currentProject;
      }
    } catch (e) {
      /* state 尚未定义时忽略 */
    }
    if (!project && window.PPTStudio && typeof window.PPTStudio.getCurrentProject === "function") {
      project = window.PPTStudio.getCurrentProject();
    }
    return (project && project.id) || null;
  }

  function getPositions() {
    return (ipManifest && ipManifest.positions) || FALLBACK_POSITIONS;
  }

  function renderSlideChecklist(selectedIds) {
    var container = document.getElementById("ip-character-slide-checklist");
    if (!container) return;
    var slides = [];
    try {
      slides = (typeof state !== "undefined" && state && state.slides) || [];
    } catch (e) {
      slides = [];
    }
    if (slides.length) {
      _drawSlideChecklist(container, slides, selectedIds || []);
      return;
    }
    // state.slides 为空时尝试从步骤 2 结果 API 拉取（用户可能跳步进入）
    var pid = getProjectId();
    if (!pid) {
      container.innerHTML = '<div class="ip-character-slide-empty">暂无可用页面，请先完成第二步"分镜规划"。</div>';
      return;
    }
    container.innerHTML = '<div class="ip-character-slide-empty">正在加载页面列表...</div>';
    const session = earlyDialogSessions.get(panel());
    API.get("/api/projects/" + pid + "/steps/2/result").then(function (res) {
      if (!session?.current()) return;
      var fetched = (res && res.contract && res.contract.slides) || [];
      if (fetched.length) {
        _drawSlideChecklist(container, fetched, selectedIds || []);
      } else {
        container.innerHTML = '<div class="ip-character-slide-empty">暂无可用页面，请先完成第二步"分镜规划"。</div>';
      }
    }).catch(function () {
      if (!session?.current()) return;
      container.innerHTML = '<div class="ip-character-slide-empty">页面列表加载失败，请稍后重试。</div>';
    });
  }

  function _drawSlideChecklist(container, slides, selectedIds) {
    var selectedSet = {};
    selectedIds.forEach(function (id) { selectedSet[id] = true; });
    container.innerHTML = slides.map(function (slide, index) {
      var sid = slide.slide_id || ("slide_" + String(index + 1).padStart(3, "0"));
      var title = slide.main_title || "";
      var label = title || "未命名分镜";
      var checked = selectedSet[sid] ? " checked" : "";
      return (
        '<label class="ip-character-slide-item">' +
        '<input type="checkbox" value="' + escHtml(sid) + '" class="ip-character-slide-check"' + checked + ">" +
        "<span><strong>" + escHtml(label) + "</strong><small>第 " + (index + 1) + " 页</small></span>" +
        "</label>"
      );
    }).join("");
  }

  function openModal() {
    const modal = document.getElementById("modal-ip-character");
    if (!modal) return;
    if (!modal.dataset.earlyIPLayout) {
      modal.dataset.earlyIPLayout = 'true';
      const scroll = modal.querySelector('.config-editor-scroll');
      const header = scroll.querySelector('.prompt-title-row');
      header.classList.add('early-prompt-header');
      scroll.before(header);
      document.getElementById('btn-ip-character-save-config')?.before(document.getElementById('ip-character-btn-add'));
    }
    loadConfig();
  }

  function closeModal() {
    const modal = document.getElementById("modal-ip-character");
    if (modal) modal.style.display = "none";
  }

  async function loadConfig() {
    const projectId = getProjectId();
    if (!projectId) {
      showToast("请先选择一个项目");
      return;
    }
    const modal = panel();
    const session = beginEarlyDialog(modal, ".config-editor-scroll",
      "#btn-ip-character-save-config, #ip-character-btn-add", loadConfig);
    ipManifest = null;
    modal.querySelector(".ip-character-template-block").open = false;
    try {
      const res = await API.get("/api/projects/" + projectId + "/ip-characters");
      if (!session.current()) return;
      if (!res.data) return session.failed();
      ipManifest = res.data;
      renderConfig();
      session.ready();
      updateAddButtonState();
    } catch {
      session.failed();
    }
  }

  function renderConfig() {
    if (!ipManifest) return;
    const enabledCheckbox = document.getElementById("ip-character-enabled");
    const scopeSelect = document.getElementById("ip-character-page-scope");
    const selectedRow = document.getElementById("ip-character-selected-row");

    if (enabledCheckbox) enabledCheckbox.checked = !!ipManifest.enabled;
    if (scopeSelect) scopeSelect.value = ipManifest.page_scope || "all";
    if (selectedRow) selectedRow.style.display = ipManifest.page_scope === "selected" ? "" : "none";
    renderSlideChecklist(ipManifest.selected_slide_ids || []);
    const templateInput = document.getElementById("ip-character-prompt-template");
    if (templateInput) templateInput.value = ipManifest.prompt_template || "";

    bindScopeToggle();
    renderCharacterList();
    updateAddButtonState();
  }

  function updateAddButtonState() {
    const addBtn = document.getElementById("ip-character-btn-add");
    if (!addBtn) return;
    const count = cardCount();
    addBtn.disabled = count >= MAX_CHARACTERS;
    addBtn.title = addBtn.disabled ? "最多添加 2 个角色；删除一个后可继续添加。" : "";
  }

  function renderCharacterList() {
    const container = document.getElementById("ip-character-list");
    if (!container) return;
    const characters = (ipManifest && ipManifest.characters) || [];
    if (characters.length === 0) {
      container.innerHTML = '<div class="ip-character-empty">暂无 IP 形象角色。使用底部的「添加角色」开始设置。</div>';
      return;
    }
    container.innerHTML = characters.map(renderCharacterCard).join("");
    bindCardEvents();
  }

  function renderCharacterCard(char) {
    const positions = getPositions();
    const options = positions
      .map(function (p) {
        const val = p.value === null || p.value === undefined ? "" : p.value;
        const sel = (char.position || "") === val ? " selected" : "";
        return '<option value="' + escHtml(val) + '"' + sel + ">" + escHtml(p.label) + "</option>";
      })
      .join("");

    const imgPreview = char.image_url
      ? '<img src="' + char.image_url + "?t=" + Date.now() + '" alt="' + escHtml(char.name || "") + '" class="ip-character-img">'
      : '<span class="ip-character-no-image">未上传参考图</span>';

    return (
      '<div class="ip-character-card" data-id="' + escHtml(char.id || "") + '">' +
      '<div class="ip-character-card-header">' +
      "<strong>" + escHtml(char.name || "未命名角色") + "</strong>" +
      '<button class="danger ip-character-btn-delete" type="button" data-id="' + escHtml(char.id || "") + '">删除</button>' +
      "</div>" +
      '<div class="ip-character-fields">' +
      '<label class="storyboard-config-field">' +
      "<span>名称</span>" +
      '<input type="text" maxlength="100" class="ip-character-input ip-char-name" value="' + escHtml(char.name || "") + '" placeholder="角色名称">' +
      "</label>" +
      '<label class="storyboard-config-field">' +
      "<span>位置预设</span>" +
      '<select class="ip-character-input ip-char-position">' + options + "</select>" +
      "</label>" +
      "</div>" +
      '<p class="ip-character-reference-hint">该角色的外观、配色、风格将通过下方参考图传给图像模型。</p>' +
      '<div class="ip-character-upload-row">' +
      '<div class="ip-character-preview">' + imgPreview + "</div>" +
      '<label class="btn secondary ip-character-upload-label">' +
      "上传/更换参考图" +
      '<input type="file" accept="image/*" class="ip-char-file" style="display:none;">' +
      "</label>" +
      "</div>" +
      '<button class="success ip-character-btn-save" type="button" data-id="' + escHtml(char.id || "") + '" style="margin-top:0.6rem;width:100%;">保存该角色</button>' +
      "</div>"
    );
  }

  function bindCardEvents() {
    document.querySelectorAll(".ip-character-btn-delete").forEach(function (btn) {
      btn.onclick = async function () {
        const id = btn.getAttribute("data-id");
        const session = editableEarlyDialog(panel());
        if (!session) return;
        if (!await window.confirmAction('删除 IP 形象', '确定删除该 IP 形象角色？关联的参考图也会一并移除，删除后无法恢复。', { danger: true })) return;
        if (session.current()) await deleteCharacter(id, session);
      };
    });

    document.querySelectorAll(".ip-character-btn-save").forEach(function (btn) {
      btn.onclick = async function () {
        const card = btn.closest(".ip-character-card");
        if (card) await saveConfig(card);
      };
    });

    document.querySelectorAll(".ip-char-file").forEach(function (input) {
      input.onchange = function () {
        const card = input.closest(".ip-character-card");
        if (!card || !input.files[0]) return;
        const preview = card.querySelector(".ip-character-preview");
        const file = input.files[0];
        const reader = new FileReader();
        reader.onload = function (e) {
          if (file === input.files[0]) preview.innerHTML = '<img src="' + e.target.result + '" alt="角色参考图预览" class="ip-character-img">';
        };
        reader.readAsDataURL(input.files[0]);
      };
    });

  }

  function removeCard(id) {
    const card = panel().querySelector('.ip-character-card[data-id="' + CSS.escape(id) + '"]');
    card?.remove();
    if (!cardCount()) renderCharacterList();
  }

  async function deleteCharacter(id, session) {
    if (!id || id.startsWith("new_")) {
      removeCard(id);
      updateAddButtonState();
      return;
    }
    const projectId = getProjectId();
    session.busy(true);
    try {
      const res = await API.delete("/api/projects/" + projectId + "/ip-characters/" + encodeURIComponent(id));
      if (!session.current()) return;
      ipManifest = res.data || ipManifest;
      removeCard(id);
      invalidateImagePrompts();
      showToast("IP 形象角色已删除");
    } catch {
      // Shared API error; keep all cards and their draft inputs.
    } finally {
      session.busy(false);
      if (session.current()) updateAddButtonState();
    }
  }

  // Saving one character must not redraw its siblings or discard global edits.
  async function saveConfig(singleCard = null) {
    const session = editableEarlyDialog(panel());
    if (!session) return;
    const projectId = getProjectId();
    const cards = singleCard ? [singleCard] : [...panel().querySelectorAll(".ip-character-card")];
    const empty = cards.map(card => card.querySelector(".ip-char-name")).find(input => !input.value.trim());
    if (empty) return showFieldError(empty, "请填写角色名称，或删除这个空白角色。");
    if (!singleCard && panel().querySelector("#ip-character-enabled").checked) {
      if (!cards.length) {
        showToast("请先添加一个角色，或关闭 IP 形象融入。");
        panel().querySelector("#ip-character-btn-add").focus();
        return;
      }
      if (panel().querySelector("#ip-character-page-scope").value === "selected"
          && !panel().querySelector(".ip-character-slide-check:checked")) {
        showToast("请选择至少一个使用 IP 形象的页面。");
        panel().querySelector(".ip-character-slide-check")?.focus();
        return;
      }
    }
    const failed = [];
    session.busy(true);
    try {
      for (const card of cards) {
        if (!session.current()) return;
        const name = card.querySelector(".ip-char-name").value.trim();
        // A stable ID prevents duplicate characters on a retry.
        const id = card.dataset.id.replace(/^new_/, "");
        const position = card.querySelector(".ip-char-position").value || null;
        const fileInput = card.querySelector(".ip-char-file");
        const formData = new FormData();
        formData.append("data", JSON.stringify({ name, position, id }));
        if (fileInput.files[0]) formData.append("file", fileInput.files[0]);
        try {
          const res = await API.post("/api/projects/" + projectId + "/ip-characters", formData);
          if (!session.current()) return;
          ipManifest = res.data || ipManifest;
          card.dataset.id = id;
          card.querySelector(".ip-character-card-header strong").textContent = name;
          card.querySelectorAll("[data-id]").forEach(button => { button.dataset.id = id; });
          fileInput.value = "";
        } catch {
          failed.push(name);
        }
      }
      if (!session.current()) return;
      if (cards.length > failed.length) invalidateImagePrompts();
      if (failed.length) {
        showToast(`以下角色未保存：${failed.join('、')}。全局设置未修改，可修正后重试。`);
        return;
      }
      if (singleCard) showToast("IP 形象角色已保存");
      else await saveGlobalIpConfig(projectId, session);
    } finally {
      session.busy(false);
      if (session.current()) updateAddButtonState();
    }
  }

  async function saveGlobalIpConfig(projectId, session) {
    const enabledCheckbox = document.getElementById("ip-character-enabled");
    const scopeSelect = document.getElementById("ip-character-page-scope");
    const enabled = enabledCheckbox ? enabledCheckbox.checked : false;
    const page_scope = scopeSelect ? scopeSelect.value : "all";
    const selected_slide_ids = Array.prototype.slice
      .call(document.querySelectorAll(".ip-character-slide-check:checked"))
      .map(function (cb) { return cb.value; });
    const templateInput = document.getElementById("ip-character-prompt-template");
    const prompt_template = templateInput ? templateInput.value.trim() : "";

    try {
      const res = await API.put("/api/projects/" + projectId + "/ip-characters/config", {
        enabled: enabled,
        page_scope: page_scope,
        selected_slide_ids: selected_slide_ids,
        prompt_template: prompt_template,
      });
      if (!session.current()) return;
      ipManifest = res.data || ipManifest;
      renderConfig();
      invalidateImagePrompts();
      showToast("IP 形象全局设置已保存");
    } catch (e) {
      console.error("[IPCharacter] saveConfig failed:", e);
    }
  }

  function addNewCharacter() {
    const container = document.getElementById("ip-character-list");
    if (!container) return;
    if (cardCount() >= MAX_CHARACTERS) {
      showToast("最多支持 " + MAX_CHARACTERS + " 个 IP 形象角色");
      return;
    }
    const empty = container.querySelector(".ip-character-empty");
    if (empty) empty.remove();

    const tempId = "new_" + Array.from(crypto.getRandomValues(new Uint32Array(3))).join("_");
    const blankChar = { id: tempId, name: "", description: "", position: null, image_url: null };
    container.insertAdjacentHTML("beforeend", renderCharacterCard(blankChar));
    bindCardEvents();
    updateAddButtonState();
    container.lastElementChild.querySelector(".ip-char-name").focus();
  }

  function resetPromptTemplate() {
    const templateInput = document.getElementById("ip-character-prompt-template");
    if (!templateInput) return;
    templateInput.value = DEFAULT_PROMPT_TEMPLATE;
    showToast("已恢复默认 IP 融入提示词模板，点击「保存设置」生效");
  }

  function bindScopeToggle() {
    const scopeSelect = document.getElementById("ip-character-page-scope");
    if (!scopeSelect) return;
    if (scopeSelect.dataset.ipBound === "1") return;
    scopeSelect.dataset.ipBound = "1";
    scopeSelect.addEventListener("change", function () {
      const selectedRow = document.getElementById("ip-character-selected-row");
      if (!selectedRow) return;
      if (scopeSelect.value === "selected") {
        selectedRow.style.display = "";
        // Preserve draft selections when the scope changes back and forth.
        if (!selectedRow.querySelector(".ip-character-slide-check")) {
          renderSlideChecklist((ipManifest && ipManifest.selected_slide_ids) || []);
        }
      } else {
        selectedRow.style.display = "none";
      }
    });
  }

  function init() {
    const btnOpen = document.getElementById("step3-btn-ip-character");
    const btnCancel = document.getElementById("btn-ip-character-cancel");
    const btnSaveConfig = document.getElementById("btn-ip-character-save-config");
    const btnAdd = document.getElementById("ip-character-btn-add");
    const btnResetTemplate = document.getElementById("btn-ip-character-reset-template");

    if (btnOpen) btnOpen.addEventListener("click", openModal);
    if (btnCancel) btnCancel.addEventListener("click", closeModal);
    if (btnSaveConfig) btnSaveConfig.addEventListener("click", () => saveConfig());
    if (btnAdd) btnAdd.addEventListener("click", addNewCharacter);
    if (btnResetTemplate) btnResetTemplate.addEventListener("click", resetPromptTemplate);

    bindScopeToggle();

    const modal = document.getElementById("modal-ip-character");
    if (modal) {
      modal.addEventListener("click", function (e) {
        if (e.target === modal) closeModal();
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
