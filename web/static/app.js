(() => {
  "use strict";

  const TABS = ["extract", "words", "prompts", "settings"];
  const HTML_ESCAPES = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  };

  const state = {
    activeTab: "extract",
    templates: [],
    activeTemplateId: null,
    editingPromptId: null,
    creatingPrompt: false,
    promptDirty: false,
    extractTemplateId: null,
    extractImages: [],
    imageSeq: 0,
    extractDraft: null,
    draftSeq: 0,
    filteredOpen: false,
    extractBusy: false,
    words: [],
    wordStats: {
      total_words: 0,
      stubborn_words: 0,
      total_correct: 0,
      total_wrong: 0,
    },
    wordFilters: {
      search: "",
      importance: "",
      only_wrong: false,
      only_stubborn: false,
    },
    selectedWordKeys: new Set(),
    wordsRequestSeq: 0,
    wordsLoaded: false,
    editingWordKey: null,
    settings: null,
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (character) => HTML_ESCAPES[character]);
  }

  function formatNumber(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number.toLocaleString("zh-CN") : "0";
  }

  function closestElement(target, selector) {
    return target instanceof Element ? target.closest(selector) : null;
  }

  function dismissToast(toast) {
    if (!toast || toast.classList.contains("leaving")) return;
    toast.classList.add("leaving");
    window.setTimeout(() => toast.remove(), 190);
  }

  function showToast(message, type = "success") {
    const container = $("#toast-container");
    if (!container) return null;
    const kind = ["success", "error", "info"].includes(type) ? type : "info";
    const toast = document.createElement("div");
    toast.className = `toast toast-${kind}`;
    toast.setAttribute("role", kind === "error" ? "alert" : "status");

    const dot = document.createElement("span");
    dot.className = "toast-dot";
    dot.setAttribute("aria-hidden", "true");

    const text = document.createElement("p");
    text.className = "min-w-0 flex-1 break-words";
    text.textContent = String(message ?? "");

    const close = document.createElement("button");
    close.type = "button";
    close.className = "icon-btn -mr-1 -mt-1 shrink-0 text-stone-400 hover:bg-stone-100 hover:text-stone-700";
    close.setAttribute("aria-label", "关闭提示");
    close.innerHTML = '<svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>';
    close.addEventListener("click", () => dismissToast(toast));

    toast.append(dot, text, close);
    while (container.children.length >= 4) {
      container.firstElementChild.remove();
    }
    container.append(toast);
    window.setTimeout(() => dismissToast(toast), kind === "error" ? 6500 : 4200);
    return toast;
  }

  async function apiRequest(url, options = {}) {
    const { method = "GET", json, body, headers = {}, ...rest } = options;
    const init = { method, ...rest, headers: { ...headers } };
    if (json !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(json);
    } else if (body !== undefined) {
      init.body = body;
    }

    let response;
    try {
      response = await fetch(url, init);
    } catch (_error) {
      throw new Error("无法连接本地服务，请确认 Web 服务仍在运行。");
    }

    let data = null;
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      data = await response.json().catch(() => null);
    } else {
      const text = await response.text().catch(() => "");
      if (text) data = { detail: text };
    }

    if (!response.ok) {
      let detail = data && data.detail !== undefined ? data.detail : null;
      if (Array.isArray(detail)) {
        detail = detail
          .map((item) =>
            item && typeof item === "object" ? item.msg || "参数无效" : String(item)
          )
          .join("；");
      }
      if (detail && typeof detail === "object") detail = JSON.stringify(detail);
      throw new Error(detail ? String(detail) : `请求失败（HTTP ${response.status}）`);
    }
    return data;
  }

  async function withBusy(button, loadingLabel, task) {
    if (!button || button.dataset.busy === "1") return undefined;
    const originalHtml = button.innerHTML;
    const originalDisabled = button.disabled;
    button.dataset.busy = "1";
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.innerHTML = `<span class="spinner"></span><span>${escapeHtml(loadingLabel)}</span>`;
    try {
      return await task();
    } catch (error) {
      showToast(error && error.message ? error.message : String(error), "error");
      return undefined;
    } finally {
      delete button.dataset.busy;
      button.removeAttribute("aria-busy");
      button.innerHTML = originalHtml;
      button.disabled = originalDisabled;
    }
  }

  // ---------------------------------------------------------------------------
  // Tabs
  // ---------------------------------------------------------------------------

  function activateTab(tab, { updateHash = true } = {}) {
    if (!TABS.includes(tab)) tab = "extract";
    const previousTab = state.activeTab;
    state.activeTab = tab;
    $$(".tab-btn").forEach((button) => {
      const active = button.dataset.tab === tab;
      button.classList.toggle("tab-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
    });
    $$(".tab-panel").forEach((panel) => {
      panel.hidden = panel.id !== `panel-${tab}`;
    });
    if (previousTab !== tab) window.scrollTo({ top: 0, behavior: "auto" });
    if (updateHash) {
      window.history.replaceState(null, "", `#${tab}`);
    }
  }

  function initTabs() {
    $$(".tab-btn").forEach((button) => {
      button.addEventListener("click", () => activateTab(button.dataset.tab));
    });
    document.addEventListener("click", (event) => {
      const trigger = closestElement(event.target, "[data-tab-link]");
      if (!trigger) return;
      event.preventDefault();
      activateTab(trigger.dataset.tabLink);
    });
    window.addEventListener("hashchange", () => {
      activateTab(window.location.hash.replace(/^#/, ""), { updateHash: false });
    });
  }

  // ---------------------------------------------------------------------------
  // Prompt 工坊与导词模板选择器
  // ---------------------------------------------------------------------------

  function renderPromptList() {
    const list = $("#prompt-list");
    if (!state.templates.length) {
      list.innerHTML = '<div class="empty-mini">还没有 Prompt 模板，点击“新建”开始。</div>';
      return;
    }
    list.innerHTML = state.templates
      .map((template) => {
        const selected = !state.creatingPrompt && template.id === state.editingPromptId;
        const typeClass = template.is_builtin ? "type-badge-builtin" : "type-badge-custom";
        const typeLabel = template.is_builtin ? "内置" : "自定义";
        return `
          <button type="button" class="prompt-card ${selected ? "prompt-card-active" : ""}" data-action="select-prompt" data-id="${template.id}">
            <span class="flex items-start justify-between gap-2">
              <span class="min-w-0 break-words text-sm font-bold leading-5 text-stone-900">${escapeHtml(template.name)}</span>
              ${template.is_active === 1 ? '<span class="type-badge type-badge-active">当前默认</span>' : ""}
            </span>
            <span class="mt-2 flex flex-wrap items-center gap-1.5">
              <span class="type-badge ${typeClass}">${typeLabel}</span>
              <span class="text-xs text-stone-400">阶段：${escapeHtml(template.stage)}</span>
            </span>
          </button>`;
      })
      .join("");
  }

  function fillPromptEditor() {
    const nameInput = $("#prompt-name");
    const stageInput = $("#prompt-stage");
    const contentInput = $("#prompt-content");
    const saveButton = $("#save-prompt-btn");
    const activateButton = $("#activate-prompt-btn");
    const resetButton = $("#reset-prompt-btn");
    const deleteButton = $("#delete-prompt-btn");
    const note = $("#prompt-builtin-note");
    const fields = [nameInput, stageInput, contentInput];

    if (state.creatingPrompt) {
      $("#prompt-editor-title").textContent = "新建模板";
      $("#prompt-editor-subtitle").textContent = "保存后会创建为自定义模板，可以立即到 AI 导词里使用。";
      fields.forEach((field) => {
        field.disabled = false;
        field.value = "";
      });
      saveButton.textContent = "创建模板";
      saveButton.disabled = false;
      activateButton.hidden = true;
      resetButton.hidden = true;
      deleteButton.hidden = true;
      note.textContent = "模板名称不可与现有模板重复；阶段会显示在 AI 导词页。";
      state.promptDirty = false;
      return;
    }

    const template = state.templates.find((item) => item.id === state.editingPromptId);
    if (!template) {
      $("#prompt-editor-title").textContent = "暂无模板";
      $("#prompt-editor-subtitle").textContent = "请在左侧新建一个自定义模板。";
      fields.forEach((field) => {
        field.value = "";
        field.disabled = true;
      });
      saveButton.disabled = true;
      saveButton.textContent = "保存修改";
      activateButton.hidden = true;
      resetButton.hidden = true;
      deleteButton.hidden = true;
      note.textContent = "";
      state.promptDirty = false;
      return;
    }

    const builtin = Boolean(template.is_builtin);
    $("#prompt-editor-title").textContent = template.name;
    $("#prompt-editor-subtitle").textContent = builtin
      ? "内置模板：名称与阶段保持只读，评分正文可以自由修改并随时恢复默认。"
      : "自定义模板：名称、阶段与评分正文都可以自由编辑。";
    nameInput.value = template.name;
    stageInput.value = template.stage;
    contentInput.value = template.content;
    nameInput.disabled = builtin;
    stageInput.disabled = builtin;
    contentInput.disabled = false;
    saveButton.textContent = "保存修改";
    saveButton.disabled = false;
    activateButton.hidden = template.is_active === 1;
    resetButton.hidden = !builtin;
    deleteButton.hidden = builtin;
    note.textContent = builtin
      ? "名称与阶段为只读；正文改动随时可以通过“恢复内置默认”找回原始内容。"
      : "自定义模板可以随时删除；如果删除的是当前默认模板，系统会自动选择另一套。";
    state.promptDirty = false;
  }

  function syncExtractTemplates() {
    const select = $("#extract-template");
    const badge = $("#extract-stage-badge");
    const content = $("#extract-template-content");
    select.replaceChildren();

    state.templates.forEach((template) => {
      const option = document.createElement("option");
      option.value = String(template.id);
      option.textContent = `${template.name} · ${template.stage}`;
      select.append(option);
    });

    let chosen = state.templates.find((template) => template.id === state.extractTemplateId);
    if (!chosen && state.activeTemplateId != null) {
      chosen = state.templates.find((template) => template.id === state.activeTemplateId);
    }
    if (!chosen) chosen = state.templates[0] || null;

    state.extractTemplateId = chosen ? chosen.id : null;
    select.disabled = !chosen;
    select.value = chosen ? String(chosen.id) : "";
    badge.textContent = chosen ? chosen.stage : "未选择";
    content.value = chosen ? chosen.content : "";
  }

  function confirmDiscardPromptChanges() {
    if (!state.promptDirty) return true;
    return window.confirm("当前 Prompt 有未保存的修改，继续将丢失这些修改。是否继续？");
  }

  function selectPromptForEdit(templateId) {
    if (!state.creatingPrompt && state.editingPromptId === templateId) return;
    if (!confirmDiscardPromptChanges()) return;
    state.creatingPrompt = false;
    state.editingPromptId = templateId;
    state.promptDirty = false;
    renderPromptList();
    fillPromptEditor();
  }

  function startNewPrompt() {
    if (!confirmDiscardPromptChanges()) return;
    state.creatingPrompt = true;
    state.editingPromptId = null;
    state.promptDirty = false;
    renderPromptList();
    fillPromptEditor();
    $("#prompt-name").focus();
  }

  async function loadPrompts(preferredEditId = undefined) {
    try {
      const data = await apiRequest("/api/prompts");
      state.templates = Array.isArray(data.items) ? data.items : [];
      state.activeTemplateId = data.active_id ?? null;
      const ids = new Set(state.templates.map((template) => template.id));
      if (preferredEditId !== undefined) {
        state.editingPromptId = preferredEditId;
        state.creatingPrompt = false;
      }
      if (!state.creatingPrompt) {
        if (state.editingPromptId == null || !ids.has(state.editingPromptId)) {
          state.editingPromptId =
            state.activeTemplateId != null && ids.has(state.activeTemplateId)
              ? state.activeTemplateId
              : state.templates[0]?.id ?? null;
        }
      }
      state.promptDirty = false;
      renderPromptList();
      fillPromptEditor();
      syncExtractTemplates();
      return true;
    } catch (error) {
      showToast(error.message || "加载 Prompt 模板失败", "error");
      return false;
    }
  }

  async function savePrompt() {
    const name = $("#prompt-name").value.trim();
    const stage = $("#prompt-stage").value.trim();
    const content = $("#prompt-content").value.trim();
    if (!name || !stage || !content) {
      showToast("请填写模板名称、目标阶段和评分标准正文。", "info");
      (!name ? $("#prompt-name") : !stage ? $("#prompt-stage") : $("#prompt-content")).focus();
      return;
    }
    const wasCreating = state.creatingPrompt;
    const editingId = state.editingPromptId;
    const saveButton = $("#save-prompt-btn");
    const succeeded = await withBusy(saveButton, "保存中…", async () => {
      let saved;
      if (wasCreating) {
        saved = await apiRequest("/api/prompts", {
          method: "POST",
          json: { name, stage, content },
        });
      } else {
        saved = await apiRequest(`/api/prompts/${editingId}`, {
          method: "PUT",
          json: { name, stage, content },
        });
      }
      state.promptDirty = false;
      showToast(wasCreating ? "已创建自定义模板。" : "模板已保存。", "success");
      await loadPrompts(saved.id);
      return true;
    });
    // 新建成功后编辑器已切换为“编辑已有模板”，此时同步“创建模板”→“保存修改”。
    if (succeeded) fillPromptEditor();
  }

  async function activateSelectedPrompt() {
    const templateId = state.editingPromptId;
    if (templateId == null) return;
    if (!confirmDiscardPromptChanges()) return;
    const button = $("#activate-prompt-btn");
    await withBusy(button, "切换中…", async () => {
      const saved = await apiRequest(`/api/prompts/${templateId}/activate`, {
        method: "POST",
      });
      showToast(`已将“${saved.name}”设为当前默认模板。`, "success");
      await loadPrompts(saved.id);
    });
  }

  async function resetSelectedPrompt() {
    const templateId = state.editingPromptId;
    const template = state.templates.find((item) => item.id === templateId);
    if (!template) return;
    if (!window.confirm(`确定将“${template.name}”恢复为内置默认正文？当前修改将被覆盖。`)) return;
    const button = $("#reset-prompt-btn");
    await withBusy(button, "恢复中…", async () => {
      const saved = await apiRequest(`/api/prompts/${templateId}/reset`, {
        method: "POST",
      });
      showToast(`“${saved.name}”已恢复内置默认。`, "success");
      await loadPrompts(saved.id);
    });
  }

  async function deleteSelectedPrompt() {
    const templateId = state.editingPromptId;
    const template = state.templates.find((item) => item.id === templateId);
    if (!template) return;
    if (!window.confirm(`确定删除自定义模板“${template.name}”？此操作无法撤销。`)) return;
    const button = $("#delete-prompt-btn");
    await withBusy(button, "删除中…", async () => {
      await apiRequest(`/api/prompts/${templateId}`, { method: "DELETE" });
      state.promptDirty = false;
      showToast("自定义模板已删除。", "success");
      await loadPrompts();
    });
  }

  function initPrompts() {
    $("#new-prompt-btn").addEventListener("click", startNewPrompt);
    $("#save-prompt-btn").addEventListener("click", () => void savePrompt());
    $("#activate-prompt-btn").addEventListener("click", () => void activateSelectedPrompt());
    $("#reset-prompt-btn").addEventListener("click", () => void resetSelectedPrompt());
    $("#delete-prompt-btn").addEventListener("click", () => void deleteSelectedPrompt());
    ["#prompt-name", "#prompt-stage", "#prompt-content"].forEach((selector) => {
      $(selector).addEventListener("input", () => {
        if (state.creatingPrompt || state.editingPromptId !== null) state.promptDirty = true;
      });
    });
  }

  // ---------------------------------------------------------------------------
  // AI 导词、图片与结果预览
  // ---------------------------------------------------------------------------

  function updateExtractTextCount() {
    $("#extract-text-count").textContent = `${$("#extract-text").value.length} 字符`;
  }

  function renderExtractImages() {
    const previews = $("#image-previews");
    previews.replaceChildren();
    state.extractImages.forEach((image) => {
      const thumb = document.createElement("div");
      thumb.className = "image-thumb";
      const picture = document.createElement("img");
      picture.src = image.url;
      picture.alt = image.file.name || "已粘贴的图片";
      picture.loading = "lazy";
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "icon-btn image-remove";
      remove.dataset.action = "remove-image";
      remove.dataset.id = String(image.id);
      remove.setAttribute("aria-label", `移除图片 ${image.file.name || ""}`.trim());
      remove.innerHTML = '<svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>';
      thumb.append(picture, remove);
      previews.append(thumb);
    });
    $("#image-count").textContent = `${state.extractImages.length} 张`;
  }

  function addExtractImages(fileList) {
    if (state.extractBusy) {
      showToast("AI 正在分析，请稍候再调整图片。", "info");
      return;
    }
    const supplied = Array.from(fileList || []);
    const files = supplied.filter(
      (file) => file && typeof file.type === "string" && file.type.startsWith("image/")
    );
    let added = 0;
    let duplicates = 0;
    files.forEach((file) => {
      const duplicate = state.extractImages.some(
        (image) =>
          image.file.name === file.name &&
          image.file.size === file.size &&
          image.file.lastModified === file.lastModified
      );
      if (duplicate) {
        duplicates += 1;
        return;
      }
      state.extractImages.push({
        id: ++state.imageSeq,
        file,
        url: URL.createObjectURL(file),
      });
      added += 1;
    });
    if (added > 0) renderExtractImages();
    if (!files.length && supplied.length) {
      showToast("请选择 PNG / JPG / WebP / GIF 图片文件。", "info");
    } else if (!added && duplicates) {
      showToast("这些图片已经在待分析列表中了。", "info");
    }
  }

  function removeExtractImage(imageId) {
    if (state.extractBusy) {
      showToast("AI 正在分析，请稍候再调整图片。", "info");
      return;
    }
    const index = state.extractImages.findIndex((image) => image.id === imageId);
    if (index < 0) return;
    URL.revokeObjectURL(state.extractImages[index].url);
    state.extractImages.splice(index, 1);
    renderExtractImages();
  }

  function scoreBadge(score) {
    const value = Math.min(5, Math.max(1, Number(score) || 1));
    return `<span class="score-badge score-${value}">${value} 分</span>`;
  }

  function clampImportance(value) {
    const number = Number(value);
    return Number.isFinite(number) ? Math.min(5, Math.max(1, Math.round(number))) : 1;
  }

  function buildExtractDraft(result) {
    const fallback = [
      ...(Array.isArray(result.selected_items) ? result.selected_items : []),
      ...(Array.isArray(result.filtered_items) ? result.filtered_items : []),
    ];
    const rawItems = Array.isArray(result.items) ? result.items : fallback;
    state.extractDraft = rawItems.map((item) => {
      const importance = clampImportance(item.importance);
      return {
        id: ++state.draftSeq,
        word: String(item.word ?? ""),
        meaning: String(item.meaning ?? ""),
        importance,
        reason: String(item.reason ?? ""),
        checked: importance >= 2,
      };
    });
    state.filteredOpen = false;
  }

  function draftRowHtml(item) {
    const options = [5, 4, 3, 2, 1]
      .map(
        (score) =>
          `<option value="${score}" ${score === item.importance ? "selected" : ""}>${score} 分</option>`
      )
      .join("");
    const word = escapeHtml(item.word);
    const meaning = escapeHtml(item.meaning);
    return `
      <div class="draft-row ${item.checked ? "is-checked" : ""}" data-draft-id="${item.id}">
        <input type="checkbox" class="draft-check" data-role="draft-check" data-draft-id="${item.id}" aria-label="选择词条 ${word}" ${item.checked ? "checked" : ""}>
        <div class="min-w-0 flex-1">
          <div class="grid gap-3 md:grid-cols-[minmax(120px,0.75fr)_minmax(160px,1.4fr)_104px] md:items-start">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="break-words text-[15px] font-bold leading-6 text-stone-900">${word}</span>
                ${scoreBadge(item.importance)}
              </div>
              <p class="mt-1 break-words text-xs leading-5 text-stone-400">AI 理由：${escapeHtml(item.reason || "—")}</p>
            </div>
            <div>
              <label class="sr-only" for="draft-meaning-${item.id}">释义</label>
              <input id="draft-meaning-${item.id}" type="text" class="input" data-role="draft-meaning" data-draft-id="${item.id}" value="${meaning}" placeholder="中文释义" autocomplete="off">
            </div>
            <div>
              <label class="sr-only" for="draft-importance-${item.id}">分数</label>
              <select id="draft-importance-${item.id}" class="input" data-role="draft-importance" data-draft-id="${item.id}" aria-label="${word} 的重要度">${options}</select>
            </div>
          </div>
        </div>
      </div>`;
  }

  function updateExtractSelectionSummary() {
    if (!state.extractDraft) return;
    const checkedCount = state.extractDraft.filter((item) => item.checked).length;
    $("#extract-result-summary").textContent = state.extractDraft.length
      ? `共识别 ${state.extractDraft.length} 个词，已选择 ${checkedCount} 个待入库。`
      : "没有识别到可入库的词条，可以补充材料或调整提示词后重试。";
    const button = $("#import-selected-btn");
    button.disabled = checkedCount === 0;
    const label = button.querySelector("span");
    if (label) {
      label.textContent =
        checkedCount > 0 ? `确认导入所选词库（${checkedCount}）` : "确认导入所选词库";
    }
  }

  function renderExtractResults() {
    const section = $("#extract-result");
    if (!state.extractDraft) {
      section.hidden = true;
      return;
    }
    section.hidden = false;
    const recommended = state.extractDraft.filter((item) => item.importance >= 2);
    const filtered = state.extractDraft.filter((item) => item.importance === 1);

    $("#selected-list").innerHTML = recommended.length
      ? recommended.map(draftRowHtml).join("")
      : '<div class="empty-mini">没有发现 2~5 分的推荐词。</div>';
    $("#filtered-list").innerHTML = filtered.length
      ? filtered.map(draftRowHtml).join("")
      : "";
    $("#selected-count").textContent = `${recommended.length} 个`;
    $("#filtered-count").textContent = `${filtered.length} 个`;
    const details = $("#filtered-details");
    details.hidden = filtered.length === 0;
    details.open = filtered.length > 0 && state.filteredOpen;
    updateExtractSelectionSummary();
  }

  async function runExtraction() {
    if (state.extractBusy) return;
    const text = $("#extract-text").value.trim();
    const images = state.extractImages.slice();
    if (!text && !images.length) {
      showToast("请先粘贴英文文本，或添加至少一张图片。", "info");
      return;
    }
    const template = state.templates.find((item) => item.id === state.extractTemplateId);
    if (!template) {
      showToast("还没有可用的 Prompt 模板，请先到 Prompt 工坊创建或选择一套。", "error");
      return;
    }
    const templateContent = $("#extract-template-content").value.trim();
    if (!templateContent) {
      $("#extract-tune-details").open = true;
      $("#extract-template-content").focus();
      showToast("评分模板正文不能为空。", "info");
      return;
    }

    const formData = new FormData();
    if (text) formData.append("text", text);
    formData.append("template_id", String(template.id));
    formData.append("template_content", templateContent);
    formData.append("stage", template.stage);
    images.forEach((image) => {
      formData.append("images", image.file, image.file.name || "pasted-image.png");
    });

    const submitButton = $("#extract-submit");
    const status = $("#extract-inline-status");
    state.extractBusy = true;
    try {
      const result = await withBusy(
        submitButton,
        images.length ? `正在分析 ${images.length} 张图片…` : "AI 正在分级…",
        async () => {
          status.textContent = "模型正在阅读材料并整理词汇，请稍候…";
          return apiRequest("/api/extract", { method: "POST", body: formData });
        }
      );
      if (result) {
        buildExtractDraft(result);
        renderExtractResults();
        $("#filtered-details").open = false;
        showToast("分级完成，请检查并确认要导入的词条。", "success");
        window.requestAnimationFrame(() => {
          $("#extract-result").scrollIntoView({ behavior: "smooth", block: "start" });
        });
      }
    } finally {
      state.extractBusy = false;
      status.textContent = "";
    }
  }

  function clearExtractInput() {
    if (state.extractBusy) {
      showToast("AI 正在分析，请稍候再清空输入。", "info");
      return;
    }
    state.extractImages.forEach((image) => URL.revokeObjectURL(image.url));
    state.extractImages = [];
    renderExtractImages();
    $("#extract-text").value = "";
    updateExtractTextCount();
    state.extractDraft = null;
    state.filteredOpen = false;
    $("#filtered-details").open = false;
    renderExtractResults();
    $("#extract-inline-status").textContent = "";
    $("#extract-tune-details").open = false;
    const template = state.templates.find((item) => item.id === state.extractTemplateId);
    if (template) {
      $("#extract-template-content").value = template.content;
      $("#extract-stage-badge").textContent = template.stage;
    }
    $("#image-input").value = "";
    $("#extract-text").focus();
  }

  function initExtract() {
    $("#extract-text").addEventListener("input", updateExtractTextCount);
    $("#extract-template").addEventListener("change", (event) => {
      const templateId = Number(event.target.value);
      const template = state.templates.find((item) => item.id === templateId);
      if (!template) return;
      state.extractTemplateId = template.id;
      $("#extract-stage-badge").textContent = template.stage;
      $("#extract-template-content").value = template.content;
    });

    $("#image-input").addEventListener("change", (event) => {
      addExtractImages(event.target.files);
      event.target.value = "";
    });

    const dropzone = $("#image-dropzone");
    ["dragenter", "dragover"].forEach((eventName) => {
      dropzone.addEventListener(eventName, (event) => {
        event.preventDefault();
        event.stopPropagation();
        dropzone.classList.add("drag-active");
      });
    });
    ["dragleave", "drop"].forEach((eventName) => {
      dropzone.addEventListener(eventName, (event) => {
        event.preventDefault();
        event.stopPropagation();
        dropzone.classList.remove("drag-active");
      });
    });
    dropzone.addEventListener("drop", (event) => {
      addExtractImages(event.dataTransfer ? event.dataTransfer.files : []);
    });

    document.addEventListener("paste", (event) => {
      if (state.activeTab !== "extract") return;
      const items = event.clipboardData ? event.clipboardData.items : null;
      if (!items) return;
      const files = [];
      for (let index = 0; index < items.length; index += 1) {
        const item = items[index];
        if (item.kind === "file" && typeof item.type === "string" && item.type.startsWith("image/")) {
          const file = item.getAsFile();
          if (file) files.push(file);
        }
      }
      if (files.length) {
        event.preventDefault();
        addExtractImages(files);
      }
    });

    $("#extract-submit").addEventListener("click", () => void runExtraction());
    $("#extract-clear").addEventListener("click", clearExtractInput);

    $("#extract-result").addEventListener("change", (event) => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || !state.extractDraft) return;
      const item = state.extractDraft.find((entry) => entry.id === Number(target.dataset.draftId));
      if (!item) return;
      if (target.matches('input[data-role="draft-check"]')) {
        item.checked = target.checked;
        const row = target.closest(".draft-row");
        if (row) row.classList.toggle("is-checked", item.checked);
        updateExtractSelectionSummary();
      } else if (target.matches('select[data-role="draft-importance"]')) {
        const nextScore = Number(target.value);
        if (!Number.isInteger(nextScore) || nextScore < 1 || nextScore > 5) return;
        const previousScore = item.importance;
        item.importance = nextScore;
        if (previousScore === 1 && nextScore >= 2) item.checked = true;
        if (previousScore >= 2 && nextScore === 1) item.checked = false;
        renderExtractResults();
      }
    });

    $("#extract-result").addEventListener("input", (event) => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || !state.extractDraft) return;
      if (!target.matches('input[data-role="draft-meaning"]')) return;
      const item = state.extractDraft.find((entry) => entry.id === Number(target.dataset.draftId));
      if (item) item.meaning = target.value;
    });

    $("#filtered-details").addEventListener("toggle", (event) => {
      state.filteredOpen = event.currentTarget.open;
    });

    $("#import-selected-btn").addEventListener("click", async () => {
      if (!state.extractDraft) return;
      const items = [];
      let emptyMeaning = null;
      state.extractDraft
        .filter((item) => item.checked)
        .forEach((item) => {
          const meaning = item.meaning.trim();
          if (!meaning && !emptyMeaning) emptyMeaning = item;
          items.push({
            word: item.word.trim(),
            meaning,
            importance: item.importance,
            reason: item.reason.trim(),
          });
        });
      if (!items.length) {
        showToast("请先勾选至少一个要导入的词条。", "info");
        return;
      }
      if (emptyMeaning) {
        showToast(`“${emptyMeaning.word}” 的中文释义不能为空。`, "info");
        const input = $(`#draft-meaning-${emptyMeaning.id}`);
        if (input) input.focus();
        return;
      }
      const button = $("#import-selected-btn");
      await withBusy(button, "正在写入词库…", async () => {
        const data = await apiRequest("/api/words/batch", { method: "POST", json: items });
        showToast(`已导入 ${data.count ?? items.length} 个词条。`, "success");
        await loadWords();
      });
      updateExtractSelectionSummary();
    });
  }

  // ---------------------------------------------------------------------------
  // 词库与顽固词
  // ---------------------------------------------------------------------------

  function renderExampleSentence(sentence) {
    return String(sentence ?? "")
      .split(/(\[\[[^\[\]]+\]\])/g)
      .map((part) => {
        const match = /^\[\[([^\[\]]+)\]\]$/.exec(part);
        if (match) return `<strong class="sentence-highlight">${escapeHtml(match[1])}</strong>`;
        return escapeHtml(part);
      })
      .join("");
  }

  function wordStatsMarkup(word) {
    const correct = Number(word.correct) || 0;
    const wrong = Number(word.wrong) || 0;
    const net = Number.isFinite(Number(word.net_wrong)) ? Number(word.net_wrong) : wrong - correct;
    const netClass = net > 0 ? "text-rose-600" : net < 0 ? "text-teal-700" : "text-stone-700";
    const netText = `${net > 0 ? "+" : ""}${net}`;
    return `
      <span>对 <strong class="font-semibold tabular-nums text-stone-800">${correct}</strong></span>
      <span>错 <strong class="font-semibold tabular-nums text-stone-800">${wrong}</strong></span>
      <span>净错 <strong class="font-semibold tabular-nums ${netClass}">${netText}</strong></span>`;
  }

  function wordSentenceMarkup(word) {
    const sentence = word.example_sentence ? String(word.example_sentence) : "";
    const translation = word.sentence_translation ? String(word.sentence_translation) : "";
    const status = word.sentence_status || "none";
    if (sentence) {
      const translated = translation
        ? `<p class="mt-1.5 text-xs leading-5 text-stone-500">${escapeHtml(translation)}</p>`
        : "";
      const note =
        status === "failed"
          ? '<p class="mt-1.5 text-[11px] leading-4 text-rose-600">上次生成失败，这里仍保留旧例句。</p>'
          : status === "pending"
            ? '<p class="mt-1.5 text-[11px] leading-4 text-amber-700">例句状态：重新生成中…</p>'
            : "";
      return `<div class="sentence-box"><p class="break-words text-[13px] leading-6 text-stone-800">${renderExampleSentence(sentence)}</p>${translated}${note}</div>`;
    }
    if (status === "pending") {
      return '<div class="sentence-box text-xs leading-5 text-amber-700">例句生成中，完成后会出现在这里。</div>';
    }
    if (status === "failed") {
      return '<div class="sentence-box text-xs leading-5 text-rose-600">上次生成例句失败，可点击“生成 / 换一句”重试。</div>';
    }
    return '<div class="sentence-box text-xs leading-5 text-stone-400">暂无例句，可手动生成一句助记例句。</div>';
  }

  function wordCardHtml(word) {
    const key = String(word.word_key ?? "");
    const safeKey = escapeHtml(key);
    const stubborn = Boolean(word.is_stubborn);
    return `
      <article class="word-card">
        <div class="flex items-start gap-3">
          <input type="checkbox" class="word-check" data-role="word-check" data-key="${safeKey}" aria-label="选择词条 ${escapeHtml(word.word)}" ${state.selectedWordKeys.has(key) ? "checked" : ""}>
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="word-title">${escapeHtml(word.word)}</h3>
              ${scoreBadge(word.importance)}
              ${stubborn ? '<span class="inline-flex items-center rounded-full bg-rose-50 px-2 py-0.5 text-[10px] font-semibold text-rose-700 ring-1 ring-inset ring-rose-200">顽固词</span>' : ""}
            </div>
            <p class="mt-1 break-words text-sm leading-6 text-stone-600">${escapeHtml(word.meaning)}</p>
            ${word.ai_reason ? `<p class="mt-1 break-words text-xs leading-5 text-stone-400">AI 理由：${escapeHtml(word.ai_reason)}</p>` : ""}
          </div>
          <div class="hidden shrink-0 flex-wrap items-center justify-end gap-x-3 gap-y-1 text-xs text-stone-500 sm:flex">
            ${wordStatsMarkup(word)}
          </div>
        </div>
        <div class="mt-3 grid gap-3 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-center">
          ${wordSentenceMarkup(word)}
          <div class="flex flex-wrap items-center gap-2 lg:justify-end">
            <span class="mr-auto flex flex-wrap gap-x-3 gap-y-1 text-xs text-stone-500 sm:hidden">${wordStatsMarkup(word)}</span>
            <button type="button" class="switch-btn" data-action="toggle-stubborn" data-key="${safeKey}" aria-pressed="${stubborn ? "true" : "false"}" title="${stubborn ? "点击解除顽固词锁定" : "点击设为顽固词"}">
              <span class="switch-track"><span class="switch-thumb"></span></span>
              <span>${stubborn ? "已锁定 · 解除" : "设为顽固词"}</span>
            </button>
            <button type="button" class="btn btn-secondary btn-sm" data-action="generate-sentence" data-key="${safeKey}">
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 12a8 8 0 1 1-2.34-5.66M20 4v5h-5"/></svg>
              <span>生成 / 换一句</span>
            </button>
            <button type="button" class="btn btn-ghost btn-sm" data-action="edit-word" data-key="${safeKey}">
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20h4L18.5 9.5a2.12 2.12 0 0 0-3-3L5 17v3Z"/><path d="m13.5 6.5 4 4"/></svg>
              <span>编辑</span>
            </button>
          </div>
        </div>
      </article>`;
  }

  function renderWordStats() {
    const stats = state.wordStats;
    $("#stat-total").textContent = formatNumber(stats.total_words);
    $("#stat-stubborn").textContent = formatNumber(stats.stubborn_words);
    $("#stat-correct").textContent = formatNumber(stats.total_correct);
    $("#stat-wrong").textContent = formatNumber(stats.total_wrong);
  }

  function hasActiveWordFilters() {
    const filters = state.wordFilters;
    return Boolean(
      filters.search.trim() || filters.importance || filters.only_wrong || filters.only_stubborn
    );
  }

  function updateWordSelectionUi() {
    const visibleKeys = state.words.map((word) => word.word_key);
    let selectedCount = 0;
    visibleKeys.forEach((key) => {
      if (state.selectedWordKeys.has(key)) selectedCount += 1;
    });

    const deleteButton = $("#delete-selected-btn");
    const deleteLabel = $("#delete-selected-label");
    if (deleteButton) deleteButton.disabled = selectedCount === 0;
    if (deleteLabel) {
      deleteLabel.textContent = selectedCount > 0 ? `批量删除（${selectedCount}）` : "批量删除";
    }

    const selectAll = $("#select-all-words");
    selectAll.disabled = visibleKeys.length === 0;
    selectAll.checked = visibleKeys.length > 0 && selectedCount === visibleKeys.length;
    selectAll.indeterminate = selectedCount > 0 && selectedCount < visibleKeys.length;
    $("#words-filter-summary").textContent = `当前显示 ${visibleKeys.length} 个词条`;
  }

  function renderWords() {
    const list = $("#words-list");
    if (!state.words.length) {
      const filtersActive = hasActiveWordFilters();
      list.innerHTML = `
        <div class="card px-6 py-10 text-center">
          <div class="mx-auto grid h-12 w-12 place-items-center rounded-2xl bg-stone-100 text-stone-400">
            <svg class="h-5 w-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6.5A2.5 2.5 0 0 1 6.5 4H11v16H6.5A2.5 2.5 0 0 0 4 21V6.5Z"/><path d="M20 6.5A2.5 2.5 0 0 0 17.5 4H13v16h4.5A2.5 2.5 0 0 1 20 21V6.5Z"/></svg>
          </div>
          <h3 class="mt-3 text-base font-bold text-stone-800">${filtersActive ? "没有符合条件的词条" : "词库还是空的"}</h3>
          <p class="mx-auto mt-1 max-w-md text-sm leading-6 text-stone-500">${filtersActive ? "调整搜索关键词或筛选条件再试试。" : "去 AI 导词粘贴一段英文或上传图片，把第一批值得背的词收进来。"}</p>
          ${filtersActive ? "" : '<button type="button" class="btn btn-primary mt-4" data-action="goto-extract">去 AI 导词</button>'}
        </div>`;
    } else {
      list.innerHTML = state.words.map(wordCardHtml).join("");
    }
    updateWordSelectionUi();
  }

  async function loadWords() {
    const requestId = ++state.wordsRequestSeq;
    const indicator = $("#words-loading-indicator");
    indicator.classList.remove("hidden");
    indicator.classList.add("inline-flex");
    const params = new URLSearchParams();
    const filters = state.wordFilters;
    if (filters.search.trim()) params.set("search", filters.search.trim());
    if (filters.importance !== "") params.set("importance", filters.importance);
    if (filters.only_wrong) params.set("only_wrong", "true");
    if (filters.only_stubborn) params.set("only_stubborn", "true");

    try {
      const query = params.toString();
      const data = await apiRequest(`/api/words${query ? `?${query}` : ""}`);
      if (requestId !== state.wordsRequestSeq) return;
      state.words = Array.isArray(data.items) ? data.items : [];
      state.wordStats = data.stats || state.wordStats;
      state.selectedWordKeys.clear();
      state.wordsLoaded = true;
      renderWordStats();
      renderWords();
    } catch (error) {
      if (requestId === state.wordsRequestSeq) {
        showToast(error.message || "加载词库失败", "error");
      }
    } finally {
      if (requestId === state.wordsRequestSeq) {
        indicator.classList.add("hidden");
        indicator.classList.remove("inline-flex");
      }
    }
  }

  function openWordEditDialog(wordKey) {
    const word = state.words.find((item) => item.word_key === wordKey);
    if (!word) return;
    state.editingWordKey = word.word_key;
    $("#edit-word-title").textContent = `编辑 “${word.word}”`;
    $("#edit-word-meaning").value = word.meaning;
    $("#edit-word-importance").value = String(word.importance);
    const dialog = $("#word-edit-dialog");
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    window.setTimeout(() => $("#edit-word-meaning").focus(), 0);
  }

  function closeWordEditDialog() {
    const dialog = $("#word-edit-dialog");
    if (dialog.open) dialog.close();
    else dialog.removeAttribute("open");
  }

  async function saveWordEdit() {
    const key = state.editingWordKey;
    if (!key) return;
    const meaning = $("#edit-word-meaning").value.trim();
    const importance = Number($("#edit-word-importance").value);
    if (!meaning) {
      showToast("中文释义不能为空。", "info");
      $("#edit-word-meaning").focus();
      return;
    }
    if (!Number.isInteger(importance) || importance < 1 || importance > 5) {
      showToast("重要度必须是 1~5 的整数。", "info");
      $("#edit-word-importance").focus();
      return;
    }
    const button = $("#edit-word-save");
    await withBusy(button, "保存中…", async () => {
      const updated = await apiRequest(`/api/words/${encodeURIComponent(key)}`, {
        method: "PATCH",
        json: { meaning, importance },
      });
      closeWordEditDialog();
      showToast(`“${updated.word}”已更新。`, "success");
      await loadWords();
    });
  }

  async function toggleStubborn(button) {
    const key = button.dataset.key || "";
    const word = state.words.find((item) => item.word_key === key);
    if (!word) return;
    const nextValue = !Boolean(word.is_stubborn);
    await withBusy(button, nextValue ? "锁定中…" : "解除中…", async () => {
      await apiRequest(`/api/words/${encodeURIComponent(key)}`, {
        method: "PATCH",
        json: { is_stubborn: nextValue },
      });
      showToast(
        nextValue
          ? `已将“${word.word}”设为顽固词。`
          : `已解除“${word.word}”的顽固词锁定。`,
        "success"
      );
      await loadWords();
    });
  }

  async function generateSentence(button) {
    const key = button.dataset.key || "";
    const word = state.words.find((item) => item.word_key === key);
    if (!word) return;
    await withBusy(button, "生成中…", async () => {
      try {
        const updated = await apiRequest(
          `/api/words/${encodeURIComponent(key)}/generate-sentence`,
          { method: "POST" }
        );
        showToast(`已为“${updated.word}”生成新例句。`, "success");
      } catch (error) {
        showToast(error && error.message ? error.message : String(error), "error");
      } finally {
        await loadWords();
      }
    });
  }

  async function deleteSelectedWords(button) {
    const keys = Array.from(state.selectedWordKeys);
    if (!keys.length) return;
    if (!window.confirm(`确定删除选中的 ${keys.length} 个词条吗？删除后无法恢复。`)) return;
    await withBusy(button, "删除中…", async () => {
      const data = await apiRequest("/api/words/delete", {
        method: "POST",
        json: { word_keys: keys },
      });
      showToast(`已删除 ${data.deleted} 个词条。`, "success");
      await loadWords();
    });
    updateWordSelectionUi();
  }

  function initWords() {
    let searchTimer = null;
    $("#word-search").addEventListener("input", (event) => {
      state.wordFilters.search = event.target.value;
      window.clearTimeout(searchTimer);
      searchTimer = window.setTimeout(() => void loadWords(), 280);
    });
    $("#word-importance").addEventListener("change", (event) => {
      state.wordFilters.importance = event.target.value;
      void loadWords();
    });
    $("#filter-wrong").addEventListener("change", (event) => {
      state.wordFilters.only_wrong = event.target.checked;
      void loadWords();
    });
    $("#filter-stubborn").addEventListener("change", (event) => {
      state.wordFilters.only_stubborn = event.target.checked;
      void loadWords();
    });

    $("#select-all-words").addEventListener("change", (event) => {
      if (event.target.checked) {
        state.words.forEach((word) => state.selectedWordKeys.add(word.word_key));
      } else {
        state.selectedWordKeys.clear();
      }
      renderWords();
    });

    $("#words-list").addEventListener("change", (event) => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || !target.matches('input[data-role="word-check"]')) return;
      const key = target.dataset.key || "";
      if (target.checked) state.selectedWordKeys.add(key);
      else state.selectedWordKeys.delete(key);
      updateWordSelectionUi();
    });

    $("#delete-selected-btn").addEventListener("click", () => {
      void deleteSelectedWords($("#delete-selected-btn"));
    });

    const importButton = $("#import-words-btn");
    const importInput = $("#word-import-input");
    importButton.addEventListener("click", () => importInput.click());
    importInput.addEventListener("change", async () => {
      const file = importInput.files && importInput.files[0];
      if (!file) return;
      await withBusy(importButton, "导入中…", async () => {
        const formData = new FormData();
        formData.append("file", file, file.name);
        const data = await apiRequest("/api/words/import-file", {
          method: "POST",
          body: formData,
        });
        showToast(`成功导入 ${data.imported} 个词条。`, "success");
        await loadWords();
      });
      importInput.value = "";
    });

    const dialog = $("#word-edit-dialog");
    $("#edit-word-cancel").addEventListener("click", closeWordEditDialog);
    $("#edit-word-cancel-icon").addEventListener("click", closeWordEditDialog);
    $("#word-edit-form").addEventListener("submit", (event) => {
      event.preventDefault();
      void saveWordEdit();
    });
    dialog.addEventListener("close", () => {
      state.editingWordKey = null;
    });
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) closeWordEditDialog();
    });
  }

  // ---------------------------------------------------------------------------
  // 设置、Key 脱敏与连通性测试
  // ---------------------------------------------------------------------------

  function populateSettings(data) {
    if (!data || !data.app_settings || !data.models) return;
    state.settings = data;
    const appSettings = data.app_settings;
    const models = data.models;

    $("#app-interval").value = String(appSettings.interval);
    $("#app-unit").value = appSettings.unit;
    $("#app-corner").value = appSettings.corner;
    $("#app-threshold").value = String(appSettings.stubborn_threshold);
    $("#timeout-seconds").value = String(models.timeout_seconds);

    const vision = models.vision_model;
    $("#vision-base-url").value = vision.base_url || "";
    $("#vision-model").value = vision.model || "";
    const visionKey = $("#vision-api-key");
    visionKey.value = "";
    visionKey.placeholder = vision.has_api_key ? "留空则保留已保存的 Key" : "请输入 API Key";
    $("#vision-key-hint span").textContent = vision.has_api_key
      ? `已保存 API Key：${vision.api_key_masked} · 留空保持不变`
      : "尚未保存 API Key";

    const sentence = models.sentence_model;
    $("#sentence-base-url").value = sentence.base_url || "";
    $("#sentence-model").value = sentence.model || "";
    const sentenceKey = $("#sentence-api-key");
    sentenceKey.value = "";
    sentenceKey.placeholder = sentence.has_api_key
      ? "留空则保留已保存的 Key"
      : "留空则复用主模型 Key";
    $("#sentence-key-hint span").textContent = sentence.has_api_key
      ? `已单独保存 API Key：${sentence.api_key_masked} · 留空保持不变`
      : "尚未单独保存 API Key";
    $("#sentence-fallback-hint").textContent =
      !sentence.has_api_key || !sentence.model
        ? "当前状态：自动复用主模型"
        : "当前状态：使用独立造句模型";

    const autoStart = $("#auto-start-enabled");
    const autoStartSupported = Boolean(data.auto_start_supported);
    autoStart.disabled = !autoStartSupported;
    autoStart.checked = autoStartSupported && Boolean(data.auto_start);
    const autoStartToggle = $("#auto-start-toggle");
    if (autoStartToggle) autoStartToggle.classList.toggle("is-disabled", !autoStartSupported);
    $("#auto-start-hint").textContent = autoStartSupported
      ? autoStart.checked
        ? "已开启：登录 Windows 后会静默启动并进入前 5 分钟免打扰，不会自动弹出浏览器。"
        : "未开启：登录 Windows 时不会自动启动；仍可手动双击启动词境。"
      : "当前系统不是 Windows，不支持登录自启动。";
  }

  async function loadSettings() {
    try {
      const data = await apiRequest("/api/settings");
      populateSettings(data);
    } catch (error) {
      showToast(error.message || "加载设置失败", "error");
    }
  }

  function readModelSettings(clearSentence = false) {
    const timeout = Number($("#timeout-seconds").value);
    if (!Number.isInteger(timeout) || timeout < 1) {
      showToast("请求超时必须是不小于 1 的整数。", "info");
      $("#timeout-seconds").focus();
      return null;
    }
    return {
      vision_model: {
        base_url: $("#vision-base-url").value.trim(),
        api_key: $("#vision-api-key").value.trim(),
        model: $("#vision-model").value.trim(),
      },
      sentence_model: {
        base_url: $("#sentence-base-url").value.trim(),
        api_key: $("#sentence-api-key").value.trim(),
        model: $("#sentence-model").value.trim(),
        clear_api_key: Boolean(clearSentence),
      },
      timeout_seconds: timeout,
    };
  }

  async function saveModelSettings() {
    const payload = readModelSettings(false);
    if (!payload) return;
    const button = $("#save-models-btn");
    await withBusy(button, "保存中…", async () => {
      const data = await apiRequest("/api/settings/models", {
        method: "PUT",
        json: payload,
      });
      populateSettings(data);
      showToast("模型配置已保存。", "success");
    });
  }

  async function clearSentenceModel() {
    if (
      !window.confirm(
        "将清空 sentence_model 的地址、模型与已保存 Key，并恢复自动复用主模型。继续吗？"
      )
    ) {
      return;
    }
    const payload = readModelSettings(true);
    if (!payload) return;
    payload.sentence_model = {
      base_url: "",
      api_key: "",
      model: "",
      clear_api_key: true,
    };
    const button = $("#clear-sentence-btn");
    await withBusy(button, "清空中…", async () => {
      const data = await apiRequest("/api/settings/models", {
        method: "PUT",
        json: payload,
      });
      populateSettings(data);
      showToast("已清空 sentence_model，自动复用主模型。", "success");
    });
  }

  async function testModelConnection(role, button) {
    const prefix = role === "vision" ? "#vision-" : "#sentence-";
    const payload = {
      role,
      base_url: $(`${prefix}base-url`).value.trim(),
      api_key: $(`${prefix}api-key`).value.trim(),
      model: $(`${prefix}model`).value.trim(),
      timeout_seconds: 15,
    };
    const label = role === "vision" ? "主模型" : "造句模型";
    await withBusy(button, "测试中…", async () => {
      const result = await apiRequest("/api/settings/test-model", {
        method: "POST",
        json: payload,
      });
      if (result && result.ok) {
        showToast(`${label}：${result.message}（${result.latency_ms} ms）`, "success");
      } else {
        showToast(`${label}：${result ? result.message : "连接失败"}`, "error");
      }
    });
  }

  function readAppSettings() {
    const interval = Number($("#app-interval").value);
    const threshold = Number($("#app-threshold").value);
    if (!Number.isInteger(interval) || interval < 1 || interval > 86400) {
      showToast("弹窗间隔必须是 1~86400 的整数。", "info");
      $("#app-interval").focus();
      return null;
    }
    if (!Number.isInteger(threshold) || threshold < 1) {
      showToast("顽固词净错阈值必须是正整数。", "info");
      $("#app-threshold").focus();
      return null;
    }
    return {
      interval,
      unit: $("#app-unit").value,
      corner: $("#app-corner").value,
      stubborn_threshold: threshold,
    };
  }

  async function saveAppSettings() {
    const payload = readAppSettings();
    if (!payload) return;
    const button = $("#save-app-settings-btn");
    await withBusy(button, "保存中…", async () => {
      const data = await apiRequest("/api/settings/app", {
        method: "PUT",
        json: payload,
      });
      populateSettings(data);
      showToast("桌面弹窗与顽固词参数已保存。", "success");
    });
  }

  async function updateAutoStartSetting(enabled) {
    const checkbox = $("#auto-start-enabled");
    const previous = Boolean(state.settings && state.settings.auto_start);
    if (!state.settings || !state.settings.auto_start_supported) {
      checkbox.checked = previous;
      return;
    }
    checkbox.disabled = true;
    $("#auto-start-toggle")?.classList.add("is-disabled");
    try {
      const data = await apiRequest("/api/settings/startup", {
        method: "PUT",
        json: { enabled },
      });
      populateSettings(data);
      showToast(enabled ? "已开启 Windows 登录自启动。" : "已关闭 Windows 登录自启动。", "success");
    } catch (error) {
      checkbox.checked = previous;
      checkbox.disabled = false;
      $("#auto-start-toggle")?.classList.remove("is-disabled");
      showToast(error.message || "更新开机自启失败", "error");
    }
  }

  function initSettings() {
    $("#model-settings-form").addEventListener("submit", (event) => {
      event.preventDefault();
      void saveModelSettings();
    });
    $("#app-settings-form").addEventListener("submit", (event) => {
      event.preventDefault();
      void saveAppSettings();
    });
    $("#test-vision-btn").addEventListener("click", () => {
      void testModelConnection("vision", $("#test-vision-btn"));
    });
    $("#test-sentence-btn").addEventListener("click", () => {
      void testModelConnection("sentence", $("#test-sentence-btn"));
    });
    $("#clear-sentence-btn").addEventListener("click", () => void clearSentenceModel());
    $("#auto-start-enabled").addEventListener("change", (event) => {
      void updateAutoStartSetting(Boolean(event.target.checked));
    });
  }

  // ---------------------------------------------------------------------------
  // 全局动态操作与启动
  // ---------------------------------------------------------------------------

  function initGlobalActions() {
    document.addEventListener("click", async (event) => {
      const trigger = closestElement(event.target, "[data-action]");
      if (!trigger) return;
      const action = trigger.dataset.action;
      switch (action) {
        case "goto-extract":
          activateTab("extract");
          break;
        case "remove-image":
          removeExtractImage(Number(trigger.dataset.id));
          break;
        case "select-prompt":
          selectPromptForEdit(Number(trigger.dataset.id));
          break;
        case "toggle-stubborn":
          await toggleStubborn(trigger);
          break;
        case "generate-sentence":
          await generateSentence(trigger);
          break;
        case "edit-word":
          openWordEditDialog(trigger.dataset.key || "");
          break;
        default:
          break;
      }
    });
  }

  async function bootstrap() {
    initTabs();
    initPrompts();
    initExtract();
    initWords();
    initSettings();
    initGlobalActions();
    const initialTab = window.location.hash.replace(/^#/, "");
    activateTab(TABS.includes(initialTab) ? initialTab : "extract", { updateHash: false });
    await Promise.allSettled([loadPrompts(), loadWords(), loadSettings()]);
  }

  void bootstrap();
})();
