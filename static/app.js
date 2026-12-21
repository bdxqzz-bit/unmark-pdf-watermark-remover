/* Unmark — front-end controller */
(() => {
  "use strict";

  const MAX_UPLOAD = 60 * 1024 * 1024;
  const MAX_PAGES = 400;
  const $ = (id) => document.getElementById(id);

  const els = {
    app: $("app"),
    uploadView: $("uploadView"),
    workspaceView: $("workspaceView"),
    dropzone: $("dropzone"),
    fileInput: $("fileInput"),
    trySample: $("trySample"),
    uploadError: $("uploadError"),
    newFileTop: $("newFileTop"),
    newFileBtn: $("newFileBtn"),
    brandLink: $("brandLink"),
    busyOverlay: $("busyOverlay"),
    busyTitle: $("busyTitle"),
    busyText: $("busyText"),
    toast: $("toast"),

    fileName: $("fileName"),
    fileMeta: $("fileMeta"),
    foundSummary: $("foundSummary"),
    foundSub: $("foundSub"),
    toggleAllBtn: $("toggleAllBtn"),
    candidateList: $("candidateList"),
    emptyCandidates: $("emptyCandidates"),
    keywordInput: $("keywordInput"),
    clearKeyword: $("clearKeyword"),
    colorInput: $("colorInput"),
    addColorBtn: $("addColorBtn"),
    colorChips: $("colorChips"),
    rangeInput: $("rangeInput"),
    rangeHelp: $("rangeHelp"),
    customRangeWrap: $("customRangeWrap"),
    aggressiveToggle: $("aggressiveToggle"),
    selectionNote: $("selectionNote"),
    downloadBtn: $("downloadBtn"),
    downloadLabel: $("downloadLabel"),
    resultPanel: $("resultPanel"),
    resultTitle: $("resultTitle"),
    resultText: $("resultText"),
    redownloadBtn: $("redownloadBtn"),
    segButtons: Array.from(document.querySelectorAll(".seg-btn")),

    previewStage: $("previewStage"),
    paperFrame: $("paperFrame"),
    previewShade: $("previewShade"),
    stageNotice: $("stageNotice"),
    compareView: $("compareView"),
    compareHandle: $("compareHandle"),
    beforeImg: $("beforeImg"),
    afterImg: $("afterImg"),
    originalImg: $("originalImg"),
    cleanImg: $("cleanImg"),
    overlayBoxes: $("overlayBoxes"),
    pageLabel: $("pageLabel"),
    prevPage: $("prevPage"),
    nextPage: $("nextPage"),
    viewTabs: Array.from(document.querySelectorAll(".view-tab")),
    legendTextCount: $("legendTextCount"),
    legendImageCount: $("legendImageCount"),
    legendAnnotationCount: $("legendAnnotationCount"),
    previewStats: $("previewStats"),
    previewWarnings: $("previewWarnings"),
    pageRail: $("pageRail"),
  };

  const KIND = {
    text: { label: "Text", icon: "i-text", badge: "Strong" },
    image: { label: "Image", icon: "i-image", badge: "Likely" },
    annotation: { label: "Annotation", icon: "i-annotation", badge: "Strong" },
  };

  const state = {
    analysis: null,
    jobId: null,
    selected: new Set(),
    page: 0,
    view: "compare",
    compare: 50,
    dragging: false,
    preview: null,
    previewSeq: 0,
    previewAbort: null,
    previewTimer: null,
    previewLoading: false,
    result: null,
    colors: [],
    busyDownload: false,
    toastTimer: null,
  };

  /* ------------------------------------------------------------------ */
  /* Small helpers                                                       */
  /* ------------------------------------------------------------------ */

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function plural(count, singular, pluralWord) {
    return `${count} ${count === 1 ? singular : (pluralWord || singular + "s")}`;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 KB";
    if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(bytes > 10 * 1024 * 1024 ? 0 : 1)} MB`;
  }

  function formatPageList(pages) {
    const list = Array.from(new Set(pages || [])).map((p) => Number(p) + 1).sort((a, b) => a - b);
    if (!list.length) return "";
    if (list.length === 1) return `Page ${list[0]}`;
    if (list.length === 2) return `Pages ${list[0]} and ${list[1]}`;
    if (list.length <= 4) return `Pages ${list.slice(0, -1).join(", ")} and ${list[list.length - 1]}`;
    return `${list.length} pages`;
  }

  function summarizePages(pages) {
    const list = Array.from(new Set(pages || [])).sort((a, b) => a - b);
    const total = state.analysis ? state.analysis.page_count : 0;
    if (total > 1 && list.length === total) return "All pages";
    return formatPageList(pages) || "—";
  }

  function renderColorChips() {
    if (!els.colorChips) return;
    els.colorChips.replaceChildren();
    state.colors.forEach((color, index) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "color-chip";
      chip.style.setProperty("--chip-color", color);
      chip.innerHTML = `<span class="color-swatch" style="background:${escapeHtml(color)}"></span><span>${escapeHtml(color)}</span><span class="color-remove" aria-hidden="true">×</span>`;
      chip.addEventListener("click", () => {
        state.colors.splice(index, 1);
        renderColorChips();
        onOptionsChanged(false);
      });
      els.colorChips.appendChild(chip);
    });
  }

  function addColor(color) {
    const value = String(color || "").trim();
    if (!/^#[0-9a-fA-F]{6}$/.test(value)) return;
    if (state.colors.includes(value)) return;
    state.colors.push(value);
    renderColorChips();
    onOptionsChanged(false);
  }

  function parseKeywordList() {
    const raw = (els.keywordInput.value || "").split(/[,;\n]+/);
    const out = [];
    const seen = new Set();
    for (const part of raw) {
      const keyword = part.trim();
      if (!keyword) continue;
      const key = keyword.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(keyword);
    }
    return out;
  }

  function currentScope() {
    if (state.analysis && state.scopeMode === "custom") {
      return { mode: "custom", range: els.rangeInput.value.trim() };
    }
    return { mode: "all", range: "" };
  }

  function previewPayload() {
    return {
      job_id: state.jobId,
      candidate_ids: Array.from(state.selected),
      keywords: els.keywordInput.value || "",
      colors: state.colors.slice(),
      page: state.page,
      scope: currentScope(),
      aggressive: Boolean(els.aggressiveToggle.checked),
    };
  }

  function removePayload() {
    const payload = previewPayload();
    delete payload.page;
    return payload;
  }

  function requestSignature() {
    const payload = removePayload();
    return JSON.stringify({
      ids: payload.candidate_ids.slice().sort(),
      keywords: parseKeywordList().map((k) => k.toLowerCase()),
      colors: (payload.colors || []).slice().sort(),
      scope: payload.scope,
      aggressive: payload.aggressive,
    });
  }

  function icon(name, extraClass) {
    return `<svg class="icon ${extraClass || ""}" aria-hidden="true"><use href="#${name}"></use></svg>`;
  }

  function showToast(message, type, duration) {
    if (!els.toast) return;
    window.clearTimeout(state.toastTimer);
    els.toast.textContent = message;
    els.toast.className = `toast ${type ? `is-${type}` : ""}`;
    els.toast.hidden = false;
    state.toastTimer = window.setTimeout(() => { els.toast.hidden = true; }, duration || 3800);
  }

  async function readJson(response) {
    try {
      return await response.json();
    } catch (_err) {
      return {};
    }
  }

  function friendlyError(err, fallback) {
    if (!err) return fallback;
    if (err.name === "TypeError" && /fetch|network/i.test(String(err.message))) {
      return "Could not reach the server. Check your connection and try again.";
    }
    return err.message || fallback;
  }

  /* ------------------------------------------------------------------ */
  /* Busy overlay & upload                                               */
  /* ------------------------------------------------------------------ */

  function setBusy(active, title, text) {
    if (active) {
      if (title) els.busyTitle.textContent = title;
      if (text) els.busyText.textContent = text;
      els.busyOverlay.hidden = false;
      document.body.classList.add("is-busy");
    } else {
      els.busyOverlay.hidden = true;
      document.body.classList.remove("is-busy");
    }
  }

  function showUploadError(message) {
    els.uploadError.textContent = message;
    els.uploadError.hidden = false;
  }

  function hideUploadError() {
    els.uploadError.hidden = true;
    els.uploadError.textContent = "";
  }

  function validateFile(file) {
    if (!file) return "Choose a PDF file first.";
    if (!(file.type === "application/pdf" || /\.pdf$/i.test(file.name || ""))) {
      return "That file is not a PDF. Choose a file that ends in .pdf.";
    }
    if (file.size === 0) return "That file is empty. Choose a PDF with at least one page.";
    if (file.size > MAX_UPLOAD) return "This PDF is larger than 60 MB. Use a smaller file or compress it first.";
    return "";
  }

  async function handleFile(file) {
    hideUploadError();
    const problem = validateFile(file);
    if (problem) {
      showUploadError(problem);
      return;
    }
    const form = new FormData();
    form.append("file", file, file.name || "document.pdf");
    setBusy(true, "Reading your PDF…", "Looking for text styles, image overlays and annotations across the pages.");
    try {
      const response = await fetch("/api/analyze", { method: "POST", body: form });
      const data = await readJson(response);
      if (!response.ok) throw new Error(data.error || "This PDF could not be scanned. Please try another file.");
      enterWorkspace(data);
    } catch (err) {
      setBusy(false);
      showUploadError(friendlyError(err, "This PDF could not be scanned. Please try another file."));
    }
  }

  async function loadSample() {
    hideUploadError();
    setBusy(true, "Opening the sample report…", "Scanning five pages for text, image and annotation watermarks.");
    try {
      const response = await fetch("/api/sample", { method: "POST" });
      const data = await readJson(response);
      if (!response.ok) throw new Error(data.error || "The sample could not be opened.");
      enterWorkspace(data);
    } catch (err) {
      setBusy(false);
      showUploadError(friendlyError(err, "The sample could not be opened. Please try again."));
    }
  }

  /* ------------------------------------------------------------------ */
  /* Workspace setup                                                     */
  /* ------------------------------------------------------------------ */

  function enterWorkspace(data) {
    if (state.jobId && state.jobId !== data.job_id) {
      deleteJob(state.jobId);
    }
    invalidateResult();
    if (state.previewAbort) {
      try { state.previewAbort.abort(); } catch (_err) { /* ignore */ }
    }
    window.clearTimeout(state.previewTimer);

    state.analysis = data;
    state.jobId = data.job_id;
    state.selected = new Set((data.candidates || []).filter((c) => c.default_selected).map((c) => c.id));
    state.page = 0;
    state.view = "compare";
    state.compare = 50;
    state.dragging = false;
    state.preview = null;
    state.previewSeq += 1;
    state.previewLoading = false;
    state.scopeMode = "all";
    state.rangeError = false;

    els.keywordInput.value = "";
    els.clearKeyword.hidden = true;
    state.colors = [];
    if (els.colorChips) renderColorChips();
    els.aggressiveToggle.checked = false;
    els.rangeInput.value = "";
    els.rangeInput.classList.remove("has-error");
    els.rangeHelp.classList.remove("is-error");
    els.rangeHelp.textContent = "Use page numbers and ranges. Everything else stays untouched.";
    els.customRangeWrap.hidden = true;
    els.segButtons.forEach((btn) => {
      const active = btn.dataset.scope === "all";
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });

    els.fileName.textContent = data.filename || "document.pdf";
    const pages = data.page_count || 0;
    els.fileMeta.textContent = `${pages === 1 ? "PDF" : `${plural(pages, "page")} PDF`} · ${formatBytes(data.file_size)} · scanned just now`;
    document.title = `${data.filename || "Document"} — Unmark`;

    buildCandidateList();
    buildPageRail();
    setView("compare");
    setPreviewLoading(true);
    hideStageNotice();
    els.previewWarnings.hidden = true;
    els.previewStats.textContent = "";
    els.beforeImg.removeAttribute("src");
    els.afterImg.removeAttribute("src");
    els.originalImg.removeAttribute("src");
    els.cleanImg.removeAttribute("src");
    els.overlayBoxes.replaceChildren();
    [els.legendTextCount, els.legendImageCount, els.legendAnnotationCount].forEach((n) => { n.textContent = "0"; });

    els.uploadView.hidden = true;
    els.workspaceView.hidden = false;
    els.newFileTop.hidden = false;
    setBusy(false);
    window.scrollTo(0, 0);
    updateSummary();
    updateControls();
    updatePageChrome();
    requestPreview(0);
  }

  function resetToUpload(deleteRemote) {
    if (state.jobId && deleteRemote) deleteJob(state.jobId);
    if (state.previewAbort) {
      try { state.previewAbort.abort(); } catch (_err) { /* ignore */ }
    }
    window.clearTimeout(state.previewTimer);
    invalidateResult();

    state.analysis = null;
    state.jobId = null;
    state.selected = new Set();
    state.page = 0;
    state.preview = null;
    state.previewSeq += 1;
    state.previewLoading = false;
    state.scopeMode = "all";
    state.rangeError = false;

    els.workspaceView.hidden = true;
    els.uploadView.hidden = false;
    els.newFileTop.hidden = true;
    els.fileInput.value = "";
    els.keywordInput.value = "";
    els.candidateList.replaceChildren();
    els.pageRail.replaceChildren();
    document.title = "Unmark — PDF watermark remover";
    hideUploadError();
    window.scrollTo(0, 0);
  }

  function deleteJob(jobId) {
    if (!jobId) return;
    fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE", keepalive: true }).catch(() => {});
  }

  /* ------------------------------------------------------------------ */
  /* Candidates                                                          */
  /* ------------------------------------------------------------------ */

  function candidateMetaLine(candidate) {
    const kind = KIND[candidate.kind] || KIND.text;
    const pagesText = summarizePages(candidate.pages);
    let countText = "";
    if (candidate.kind === "text") countText = plural(candidate.total, "mark");
    else if (candidate.kind === "image") countText = plural(candidate.total, "placement");
    else countText = plural(candidate.total, "item");
    return `${kind.label} · ${pagesText} · ${countText}`;
  }

  function buildCandidateList() {
    const candidates = (state.analysis && state.analysis.candidates) || [];
    els.candidateList.replaceChildren();
    els.emptyCandidates.hidden = candidates.length > 0;
    els.toggleAllBtn.hidden = candidates.length === 0;

    for (const candidate of candidates) {
      const kind = KIND[candidate.kind] || KIND.text;
      const selected = state.selected.has(candidate.id);
      const badgeText = candidate.confidence === "high" ? kind.badge : "Likely";
      const card = document.createElement("label");
      card.className = `candidate-card${selected ? " is-selected" : ""}`;
      card.dataset.id = candidate.id;
      const reasons = (candidate.reasons || []).slice(0, 4)
        .map((reason) => `<span class="reason-chip">${escapeHtml(reason)}</span>`).join("");
      card.innerHTML = `
        <input type="checkbox" class="cand-input" ${selected ? "checked" : ""} aria-label="Remove ${escapeHtml(candidate.label)}">
        <span class="custom-check" aria-hidden="true">${icon("i-check")}</span>
        <span class="cand-icon kind-${escapeHtml(candidate.kind)}" aria-hidden="true">${icon(kind.icon)}</span>
        <span class="cand-body">
          <span class="cand-top">
            <span class="cand-label" title="${escapeHtml(candidate.label)}">${escapeHtml(candidate.label)}</span>
            <span class="badge ${candidate.confidence === "high" ? "high" : "medium"}">${badgeText}</span>
          </span>
          <span class="cand-meta">${escapeHtml(candidateMetaLine(candidate))}</span>
          <span class="cand-reasons">${reasons}</span>
        </span>`;
      const input = card.querySelector(".cand-input");
      input.addEventListener("change", () => {
        if (input.checked) state.selected.add(candidate.id);
        else state.selected.delete(candidate.id);
        card.classList.toggle("is-selected", input.checked);
        onOptionsChanged(false);
      });
      els.candidateList.appendChild(card);
    }
  }

  function updateSummary() {
    const candidates = (state.analysis && state.analysis.candidates) || [];
    if (!candidates.length) {
      els.foundSummary.textContent = "No matches found";
      els.foundSub.textContent = "Add a word below to target text manually.";
      els.toggleAllBtn.textContent = "Select all";
      return;
    }
    els.foundSummary.textContent = `${plural(candidates.length, "watermark")} found`;
    const marks = candidates.reduce((sum, c) => sum + (c.total || 0), 0);
    els.foundSub.textContent = `${state.selected.size} of ${candidates.length} selected · ${plural(marks, "mark")} in this file`;
    const allSelected = candidates.every((c) => state.selected.has(c.id));
    els.toggleAllBtn.textContent = allSelected ? "Clear all" : "Select all";
  }

  function toggleAllCandidates() {
    const candidates = (state.analysis && state.analysis.candidates) || [];
    if (!candidates.length) return;
    const allSelected = candidates.every((c) => state.selected.has(c.id));
    state.selected = new Set(allSelected ? [] : candidates.map((c) => c.id));
    buildCandidateList();
    onOptionsChanged(false);
  }

  /* ------------------------------------------------------------------ */
  /* Page rail                                                           */
  /* ------------------------------------------------------------------ */

  function buildPageRail() {
    const count = state.analysis.page_count || 0;
    els.pageRail.replaceChildren();
    for (let i = 0; i < count; i += 1) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "rail-thumb";
      button.dataset.page = String(i);
      button.setAttribute("role", "tab");
      button.setAttribute("aria-selected", "false");
      button.setAttribute("aria-label", `Preview page ${i + 1}`);
      const img = document.createElement("img");
      img.loading = "lazy";
      img.decoding = "async";
      img.alt = "";
      img.src = `/api/jobs/${encodeURIComponent(state.jobId)}/thumb/${i}`;
      img.addEventListener("error", () => { img.style.visibility = "hidden"; });
      const label = document.createElement("span");
      label.textContent = String(i + 1);
      button.append(img, label);
      button.addEventListener("click", () => setPage(i));
      els.pageRail.appendChild(button);
    }
    syncRail();
  }

  function syncRail() {
    Array.from(els.pageRail.children).forEach((button) => {
      const active = Number(button.dataset.page) === state.page;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
      if (active) {
        const rail = els.pageRail;
        const left = button.offsetLeft - rail.clientWidth / 2 + button.clientWidth / 2;
        rail.scrollTo({ left: Math.max(0, left), behavior: "smooth" });
      }
    });
  }

  function setPage(pageNo) {
    if (!state.analysis) return;
    const next = Math.max(0, Math.min(state.analysis.page_count - 1, pageNo));
    if (next === state.page) return;
    state.page = next;
    updatePageChrome();
    syncRail();
    requestPreview(0);
  }

  function updatePageChrome() {
    const count = state.analysis ? state.analysis.page_count : 0;
    els.pageLabel.textContent = `Page ${state.page + 1} of ${count}`;
    els.prevPage.disabled = state.page <= 0;
    els.nextPage.disabled = state.page >= count - 1;
  }

  /* ------------------------------------------------------------------ */
  /* Controls                                                            */
  /* ------------------------------------------------------------------ */

  function updateControls() {
    const hasSelection = state.selected.size > 0;
    const keywords = parseKeywordList();
    const colors = state.colors || [];
    const hasWork = hasSelection || keywords.length > 0 || colors.length > 0;
    const customEmpty = Boolean(state.analysis && state.scopeMode === "custom" && !els.rangeInput.value.trim());
    const pageCount = state.analysis ? state.analysis.page_count : 0;

    let note;
    if (customEmpty) {
      note = "Enter page numbers to clean, or switch to All pages.";
    } else if (!hasWork) {
      note = "Select a mark or enter a word to begin.";
    } else {
      const bits = [];
      if (hasSelection) bits.push(`<strong>${plural(state.selected.size, "watermark")}</strong>`);
      if (keywords.length) bits.push(`<strong>${plural(keywords.length, "keyword")}</strong>`);
      if (colors.length) bits.push(`<strong>${plural(colors.length, "color")}</strong>`);
      const scopeText = state.scopeMode === "custom"
        ? `pages ${escapeHtml(els.rangeInput.value.trim() || "—")}`
        : `all ${plural(pageCount, "page")}`;
      note = `${bits.join(" + ")} · ${scopeText}`;
    }
    els.selectionNote.innerHTML = note;

    const disable = !state.analysis || !hasWork || customEmpty || state.busyDownload;
    els.downloadBtn.disabled = disable;
    els.downloadBtn.classList.toggle("is-loading", state.busyDownload);
    if (state.busyDownload) els.downloadBtn.setAttribute("aria-busy", "true");
    else els.downloadBtn.removeAttribute("aria-busy");
    els.downloadLabel.textContent = state.result ? "Download clean PDF again" : "Remove & download PDF";
  }

  function invalidateResult() {
    if (state.result) {
      try { URL.revokeObjectURL(state.result.url); } catch (_err) { /* ignore */ }
      state.result = null;
    }
    els.resultPanel.hidden = true;
  }

  function onOptionsChanged(debounce) {
    updateSummary();
    updateControls();
    if (state.result && state.result.signature !== requestSignature()) {
      invalidateResult();
      updateControls();
    }
    els.rangeInput.classList.remove("has-error");
    els.rangeHelp.classList.remove("is-error");
    els.rangeHelp.textContent = "Use page numbers and ranges. Everything else stays untouched.";
    requestPreview(debounce ? 360 : 0);
  }

  /* ------------------------------------------------------------------ */
  /* Preview                                                             */
  /* ------------------------------------------------------------------ */

  function requestPreview(delay) {
    window.clearTimeout(state.previewTimer);
    if (delay && delay > 0) {
      state.previewTimer = window.setTimeout(fetchPreview, delay);
    } else {
      fetchPreview();
    }
  }

  function setPreviewLoading(loading) {
    state.previewLoading = loading;
    els.previewShade.hidden = !loading;
  }

  function hideStageNotice() {
    els.stageNotice.hidden = true;
    els.stageNotice.classList.remove("is-error");
    els.stageNotice.textContent = "";
  }

  function showStageNotice(message, isError) {
    els.stageNotice.textContent = message;
    els.stageNotice.classList.toggle("is-error", Boolean(isError));
    els.stageNotice.hidden = false;
  }

  function markRangeError(active, message) {
    els.rangeInput.classList.toggle("has-error", Boolean(active));
    els.rangeHelp.classList.toggle("is-error", Boolean(active));
    if (active) {
      els.rangeHelp.textContent = message || "Use numbers like 1-3, 5.";
      if (state.scopeMode === "custom") els.customRangeWrap.hidden = false;
    } else {
      els.rangeHelp.textContent = "Use page numbers and ranges. Everything else stays untouched.";
    }
  }

  async function fetchPreview() {
    if (!state.analysis || !state.jobId) return;
    const seq = ++state.previewSeq;
    if (state.previewAbort) {
      try { state.previewAbort.abort(); } catch (_err) { /* ignore */ }
    }
    // Choosing "Choose pages" is not an error: wait for a range instead of
    // sending an empty one to the server.
    if (state.scopeMode === "custom" && !els.rangeInput.value.trim()) {
      markRangeError(false);
      setPreviewLoading(false);
      state.previewError = null;
      showStageNotice("Enter page numbers like 1-3, 5 to preview the cleaned pages.", false);
      els.previewStats.textContent = "Waiting for page numbers";
      els.previewWarnings.hidden = true;
      return;
    }
    const controller = new AbortController();
    state.previewAbort = controller;
    setPreviewLoading(true);
    const payload = previewPayload();

    try {
      const response = await fetch("/api/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      const data = await readJson(response);
      if (!response.ok) throw new Error(data.error || "The preview could not be drawn. Try again.");
      if (seq !== state.previewSeq) return;
      state.preview = data;
      state.previewError = null;
      markRangeError(false);
      renderPreview(data);
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (seq !== state.previewSeq) return;
      const message = friendlyError(err, "The preview could not be drawn. Try again.");
      state.previewError = message;
      const isRangeError = /page range|page numbers|pages? must be|choose at least one page/i.test(message);
      if (isRangeError) markRangeError(true, message);
      showStageNotice(message, true);
      els.previewWarnings.hidden = true;
      els.previewStats.textContent = "Preview unavailable";
    } finally {
      if (seq === state.previewSeq) {
        setPreviewLoading(false);
        if (els.previewShade) els.previewShade.hidden = true;
      }
    }
  }

  function renderPreview(data) {
    state.preview = data;
    updatePageChrome();

    els.beforeImg.src = data.before;
    els.afterImg.src = data.after;
    els.originalImg.src = data.before;
    els.cleanImg.src = data.after;

    renderOverlayBoxes(data.boxes || []);
    updateCompareUI();

    const counts = { text: 0, image: 0, annotation: 0 };
    for (const box of data.boxes || []) {
      if (counts[box.kind] != null) counts[box.kind] += 1;
    }
    els.legendTextCount.textContent = String(counts.text);
    els.legendImageCount.textContent = String(counts.image);
    els.legendAnnotationCount.textContent = String(counts.annotation);

    const selectedCount = state.selected.size;
    const keywordCount = parseKeywordList().length;
    const hasAnySelection = selectedCount > 0 || keywordCount > 0;
    const stats = data.stats || {};

    let notice = "";
    let isError = false;
    if (!data.in_scope) {
      notice = `Page ${state.page + 1} is outside your cleanup range, so it stays unchanged.`;
    } else if (!data.has_work) {
      if (!hasAnySelection) notice = "Select a mark or enter a word to preview the cleaned page.";
      else if (selectedCount > 0 && !keywordCount) notice = "No selected watermarks on this page. It stays as it is.";
      else notice = "Nothing to remove on this page.";
    }
    if (notice) showStageNotice(notice, isError);
    else if (!state.previewError) hideStageNotice();

    let statsText = "";
    if (data.in_scope && data.has_work) {
      const bits = [];
      if (stats.text) bits.push(plural(stats.text, "text mark"));
      if (stats.image) bits.push(plural(stats.image, "image"));
      if (stats.annotation) bits.push(plural(stats.annotation, "annotation"));
      if (bits.length) statsText = `On this page: ${bits.join(" · ")} removed`;
      else statsText = "No changes on this page";
      if (stats.leftovers) statsText += ` · ${plural(stats.leftovers, "mark")} left as is`;
      if (stats.redacted) statsText += ` · ${plural(stats.redacted, "mark")} cleared by redaction`;
    } else if (!data.in_scope) {
      statsText = "No changes on this page";
    } else {
      statsText = "No changes on this page";
    }
    els.previewStats.textContent = statsText;

    const warnings = stats.warnings || [];
    if (warnings.length) {
      els.previewWarnings.textContent = warnings.join(" ");
      els.previewWarnings.hidden = false;
    } else {
      els.previewWarnings.hidden = true;
      els.previewWarnings.textContent = "";
    }
  }

  function renderOverlayBoxes(boxes) {
    els.overlayBoxes.replaceChildren();
    const meta = state.analysis && state.analysis.pages ? state.analysis.pages[state.page] : null;
    if (!meta) return;
    const width = Math.max(1, meta.width);
    const height = Math.max(1, meta.height);
    const showAllLabels = boxes.length <= 10;

    boxes.forEach((box, index) => {
      const b = box.bbox || [0, 0, 0, 0];
      const x0 = Math.max(0, Math.min(width, Number(b[0])));
      const y0 = Math.max(0, Math.min(height, Number(b[1])));
      const x1 = Math.max(x0, Math.min(width, Number(b[2])));
      const y1 = Math.max(y0, Math.min(height, Number(b[3])));
      const div = document.createElement("div");
      div.className = `overlay-box kind-${box.kind || "text"}`;
      div.style.left = `${(x0 / width) * 100}%`;
      div.style.top = `${(y0 / height) * 100}%`;
      div.style.width = `${Math.max(0.4, ((x1 - x0) / width) * 100)}%`;
      div.style.height = `${Math.max(0.4, ((y1 - y0) / height) * 100)}%`;
      const kindLabel = (KIND[box.kind] || KIND.text).label;
      div.title = `${kindLabel}: ${box.label || ""}`;
      if (y0 / height < 0.09) div.classList.add("is-near-top");
      if (showAllLabels || index < 6) {
        const chip = document.createElement("span");
        chip.className = "box-label";
        chip.textContent = box.label || kindLabel;
        div.appendChild(chip);
      }
      els.overlayBoxes.appendChild(div);
    });
  }

  function updateCompareUI() {
    const pos = Math.max(0, Math.min(100, state.compare));
    els.compareView.style.setProperty("--pos", String(pos));
    els.compareHandle.setAttribute("aria-valuenow", String(Math.round(pos)));
    els.compareHandle.setAttribute("aria-valuetext", `${Math.round(pos)} percent before image, ${100 - Math.round(pos)} percent cleaned`);
  }

  function setCompareFromClientX(clientX) {
    const rect = els.compareView.getBoundingClientRect();
    if (rect.width <= 0) return;
    state.compare = Math.max(0, Math.min(100, ((clientX - rect.left) / rect.width) * 100));
    updateCompareUI();
  }

  function setView(view) {
    state.view = view;
    els.previewStage.dataset.view = view;
    els.viewTabs.forEach((tab) => {
      const active = tab.dataset.view === view;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    });
  }

  /* ------------------------------------------------------------------ */
  /* Download                                                            */
  /* ------------------------------------------------------------------ */

  function decodeStats(header) {
    if (!header) return null;
    try {
      const normalized = header.replace(/-/g, "+").replace(/_/g, "/");
      const padded = normalized + "=".repeat((4 - (normalized.length % 4)) % 4);
      return JSON.parse(atob(padded));
    } catch (_err) {
      return null;
    }
  }

  function filenameFromDisposition(header, fallback) {
    if (!header) return fallback;
    const star = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
    if (star) {
      try { return decodeURIComponent(star[1].trim().replace(/^"|"$/g, "")); } catch (_err) { /* ignore */ }
    }
    const plain = /filename\s*=\s*"?([^";]+)"?/i.exec(header);
    if (plain) return plain[1].trim();
    return fallback;
  }

  function deriveCleanName(name) {
    const base = String(name || "document.pdf").replace(/\.pdf$/i, "");
    return `${base || "document"}-clean.pdf`;
  }

  function triggerDownload(result) {
    const link = document.createElement("a");
    link.href = result.url;
    link.download = result.filename || "document-clean.pdf";
    link.rel = "noopener";
    link.style.display = "none";
    document.body.appendChild(link);
    link.click();
    window.setTimeout(() => link.remove(), 1500);
  }

  function showResultPanel(stats, size) {
    els.resultPanel.hidden = false;
    const total = Number(stats && stats.total) || 0;
    const leftovers = Number(stats && stats.leftovers) || 0;
    els.resultTitle.textContent = total > 0 ? "Clean PDF ready" : "PDF downloaded";
    const parts = [];
    if (total > 0) {
      let line = `${plural(total, "mark")} removed`;
      if (stats.pages_changed) line += ` across ${plural(stats.pages_changed, "page")}`;
      parts.push(line);
    } else {
      parts.push("No marks were removed");
    }
    if (leftovers > 0) parts.push(`${plural(leftovers, "mark")} left as is`);
    parts.push(formatBytes(size));
    els.resultText.textContent = parts.join(" · ");
  }

  async function onDownloadClick() {
    if (!state.analysis || state.busyDownload) return;
    if (state.result && state.result.signature === requestSignature()) {
      triggerDownload(state.result);
      showToast("Saved again — check your downloads.", "success", 2600);
      return;
    }
    const keywords = parseKeywordList();
    if (state.selected.size === 0 && keywords.length === 0) {
      showToast("Select at least one watermark or enter a word first.", "warning");
      return;
    }
    if (state.scopeMode === "custom" && !els.rangeInput.value.trim()) {
      markRangeError(true, "Enter page numbers like 1-3, 5, or choose All pages.");
      els.rangeInput.focus();
      return;
    }

    state.busyDownload = true;
    updateControls();
    try {
      const response = await fetch("/api/remove", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(removePayload()),
      });
      if (!response.ok) {
        const data = await readJson(response);
        throw new Error(data.error || "The cleaned PDF could not be created. Please try again.");
      }
      const blob = await response.blob();
      const stats = decodeStats(response.headers.get("X-Removal-Stats")) || { total: 0, leftovers: 0, warnings: [] };
      const fallbackName = deriveCleanName(state.analysis.filename);
      const filename = filenameFromDisposition(response.headers.get("Content-Disposition"), fallbackName);
      invalidateResult();
      const url = URL.createObjectURL(blob);
      state.result = { url, filename, stats, size: blob.size, signature: requestSignature() };
      triggerDownload(state.result);
      showResultPanel(stats, blob.size);
      if (stats.total > 0) {
        showToast(`Cleaned PDF downloaded — ${plural(stats.total, "mark")} removed.`, "success", 4200);
      } else {
        showToast("Downloaded, but no marks were removed. Check your selections and page range.", "warning", 5200);
      }
      if (stats.warnings && stats.warnings.length) {
        const warning = stats.warnings[0];
        const signature = state.result.signature;
        window.setTimeout(() => {
          if (state.result && state.result.signature === signature) showToast(warning, "warning", 6000);
        }, 4400);
      }
    } catch (err) {
      showToast(friendlyError(err, "The cleaned PDF could not be created. Please try again."), "error", 5600);
    } finally {
      state.busyDownload = false;
      updateControls();
    }
  }

  /* ------------------------------------------------------------------ */
  /* Event wiring                                                        */
  /* ------------------------------------------------------------------ */

  // Upload
  els.dropzone.addEventListener("click", () => els.fileInput.click());
  els.dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      els.fileInput.click();
    }
  });
  els.fileInput.addEventListener("change", () => {
    const file = els.fileInput.files && els.fileInput.files[0];
    els.fileInput.value = "";
    if (file) handleFile(file);
  });
  els.trySample.addEventListener("click", loadSample);

  let dragDepth = 0;
  els.dropzone.addEventListener("dragenter", (event) => {
    event.preventDefault();
    dragDepth += 1;
    els.dropzone.classList.add("is-dragover");
  });
  els.dropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    els.dropzone.classList.add("is-dragover");
  });
  els.dropzone.addEventListener("dragleave", (event) => {
    event.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) els.dropzone.classList.remove("is-dragover");
  });
  els.dropzone.addEventListener("drop", (event) => {
    event.preventDefault();
    dragDepth = 0;
    els.dropzone.classList.remove("is-dragover");
    const files = event.dataTransfer && event.dataTransfer.files;
    if (files && files.length) handleFile(files[0]);
  });
  window.addEventListener("dragover", (event) => {
    if (!els.uploadView.hidden) event.preventDefault();
  });
  window.addEventListener("drop", (event) => {
    if (!els.uploadView.hidden && !els.dropzone.contains(event.target)) event.preventDefault();
  });

  // Start over / replace
  [els.newFileBtn, els.newFileTop].forEach((button) => {
    button.addEventListener("click", () => resetToUpload(true));
  });
  els.brandLink.addEventListener("click", (event) => {
    if (state.jobId) {
      event.preventDefault();
      resetToUpload(true);
    }
  });

  // Candidates and controls
  els.toggleAllBtn.addEventListener("click", toggleAllCandidates);
  els.keywordInput.addEventListener("input", () => {
    els.clearKeyword.hidden = !els.keywordInput.value;
    onOptionsChanged(true);
  });
  if (els.addColorBtn) {
    els.addColorBtn.addEventListener("click", () => {
      addColor(els.colorInput && els.colorInput.value);
    });
  }
  if (els.colorInput) {
    els.colorInput.addEventListener("change", () => {
      // preview only when chips change; no auto-add
    });
  }

  els.clearKeyword.addEventListener("click", () => {
    els.keywordInput.value = "";
    els.clearKeyword.hidden = true;
    state.colors = [];
    if (els.colorChips) renderColorChips();
    els.keywordInput.focus();
    onOptionsChanged(false);
  });
  els.segButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const mode = button.dataset.scope === "custom" ? "custom" : "all";
      if (state.scopeMode === mode) return;
      state.scopeMode = mode;
      els.segButtons.forEach((btn) => {
        const active = btn === button;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      });
      els.customRangeWrap.hidden = mode !== "custom";
      if (mode === "custom") {
        window.setTimeout(() => els.rangeInput.focus(), 30);
      } else {
        markRangeError(false);
      }
      onOptionsChanged(mode === "custom");
    });
  });
  els.rangeInput.addEventListener("input", () => {
    markRangeError(false);
    onOptionsChanged(true);
  });
  els.aggressiveToggle.addEventListener("change", () => onOptionsChanged(false));
  els.downloadBtn.addEventListener("click", onDownloadClick);
  els.redownloadBtn.addEventListener("click", () => {
    if (state.result) {
      triggerDownload(state.result);
      showToast("Saved again — check your downloads.", "success", 2600);
    }
  });

  // Preview navigation and views
  els.prevPage.addEventListener("click", () => setPage(state.page - 1));
  els.nextPage.addEventListener("click", () => setPage(state.page + 1));
  els.viewTabs.forEach((tab) => {
    tab.addEventListener("click", () => setView(tab.dataset.view || "compare"));
  });

  // Comparison slider
  els.compareView.addEventListener("pointerdown", (event) => {
    if (event.button != null && event.button !== 0) return;
    state.dragging = true;
    try { els.compareView.setPointerCapture(event.pointerId); } catch (_err) { /* ignore */ }
    setCompareFromClientX(event.clientX);
    event.preventDefault();
  });
  els.compareView.addEventListener("pointermove", (event) => {
    if (!state.dragging) return;
    setCompareFromClientX(event.clientX);
  });
  const stopDragging = (event) => {
    if (!state.dragging) return;
    state.dragging = false;
    try { els.compareView.releasePointerCapture(event.pointerId); } catch (_err) { /* ignore */ }
  };
  els.compareView.addEventListener("pointerup", stopDragging);
  els.compareView.addEventListener("pointercancel", stopDragging);
  els.compareHandle.addEventListener("keydown", (event) => {
    let next = state.compare;
    if (event.key === "ArrowLeft" || event.key === "ArrowDown") next -= 5;
    else if (event.key === "ArrowRight" || event.key === "ArrowUp") next += 5;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = 100;
    else return;
    event.preventDefault();
    state.compare = Math.max(0, Math.min(100, next));
    updateCompareUI();
  });

  // Keyboard shortcuts on workspace: arrow keys change page when not typing.
  window.addEventListener("keydown", (event) => {
    if (els.workspaceView.hidden) return;
    const tag = (event.target && event.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || (event.target && event.target.isContentEditable)) return;
    if (event.key === "ArrowLeft") setPage(state.page - 1);
    else if (event.key === "ArrowRight") setPage(state.page + 1);
  });

  // Clean up object URLs when leaving the page.
  window.addEventListener("beforeunload", () => {
    if (state.result) {
      try { URL.revokeObjectURL(state.result.url); } catch (_err) { /* ignore */ }
    }
  });

  // Deep link: /?demo=1 opens the sample report.
  if (new URLSearchParams(window.location.search).get("demo") === "1") {
    loadSample();
  }
})();
