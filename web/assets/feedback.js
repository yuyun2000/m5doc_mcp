(() => {
  const A = window.MCPAnalytics;
  const state = { page: 1, pages: 1, selected: null, items: [] };
  const startInput = document.getElementById("start-date");
  const endInput = document.getElementById("end-date");
  const searchInput = document.getElementById("feedback-search");
  const categoryInput = document.getElementById("category-filter");
  const priorityInput = document.getElementById("priority-filter");
  const severityInput = document.getElementById("severity-filter");
  const processingStatusInput = document.getElementById("processing-status-filter");
  const sourceOriginInput = document.getElementById("source-origin-filter");
  const noiseInput = document.getElementById("noise-filter");
  const refreshButton = document.getElementById("refresh-button");

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function tag(text, className = "") {
    return element("span", `tag ${className}`.trim(), text || "--");
  }

  function renderOptions(select, items, initialLabel) {
    const current = select.value;
    select.replaceChildren(new Option(initialLabel, ""));
    (items || []).forEach((item) => {
      select.appendChild(new Option(`${item.label || item.name} (${item.count})`, item.name));
    });
    if ([...select.options].some((option) => option.value === current)) select.value = current;
  }

  function renderList(payload) {
    state.items = payload.items;
    state.page = payload.pagination.page;
    state.pages = payload.pagination.pages;
    const list = document.getElementById("feedback-list");
    list.replaceChildren();
    const noiseNote = noiseInput.checked ? "包含已标记噪声" : "默认排除测试与空反馈";
    document.getElementById("feedback-count").textContent = `共 ${A.formatNumber(payload.pagination.total)} 条，${noiseNote}`;
    document.getElementById("page-label").textContent = `${state.page} / ${state.pages}`;
    document.getElementById("previous-page").disabled = state.page <= 1;
    document.getElementById("next-page").disabled = state.page >= state.pages;
    renderOptions(categoryInput, payload.filters.category, "全部分类");
    renderOptions(priorityInput, payload.filters.priority, "全部优先级");
    renderOptions(severityInput, payload.filters.severity, "全部严重度");
    renderOptions(processingStatusInput, payload.filters.processing_status, "全部状态");
    renderOptions(sourceOriginInput, payload.filters.source_origin, "全部来源");
    renderSummary(payload.filters);

    if (!payload.items.length) {
      list.appendChild(element("div", "empty-row", "当前筛选条件下没有 Feedback"));
      renderEmptyDetail();
      return;
    }
    payload.items.forEach((item) => {
      const button = element("button", "feedback-card");
      button.type = "button";
      button.dataset.id = item.feedback_id;
      if (item.feedback_id === state.selected) button.classList.add("active");
      const top = element("div", "feedback-card-top");
      const tags = element("div", "feedback-card-tags");
      tags.append(
        tag(
          item.source_origin_label,
          item.source_origin === "m5_official_chatbot" ? "official" : "third-party",
        ),
        tag(item.category, "category"),
        tag(
          item.processing_status_label || "未处理",
          `processing-${item.processing_status || "pending"}`,
        ),
        tag(`优先级 ${item.priority || "--"}`, item.priority),
        tag(`严重度 ${item.severity || "--"}`, item.severity),
      );
      if (item.is_noise) tags.append(tag("噪声", "noise"));
      top.append(tags, element("time", "feedback-time", A.formatDateTime(item.timestamp)));
      const question = element("div", "feedback-question", item.original_question || "未提供原始问题");
      const meta = element("div", "feedback-card-meta");
      meta.append(
        element("span", "", item.product || "未标注产品"),
        element("span", "", item.client_type || "Unknown"),
        element("span", "", item.processing_updated_by || "尚未处理"),
      );
      button.append(top, question, meta);
      button.addEventListener("click", () => selectFeedback(item.feedback_id));
      list.appendChild(button);
    });

    const nextSelected = payload.items.some((item) => item.feedback_id === state.selected)
      ? state.selected
      : payload.items[0].feedback_id;
    selectFeedback(nextSelected, false);
  }

  function renderSummary(filters) {
    const target = document.getElementById("feedback-summary");
    target.replaceChildren();
    (filters.processing_status || []).forEach((item) => {
      target.appendChild(tag(
        `${item.label || item.name} ${item.count}`,
        `processing-${item.name}`,
      ));
    });
    (filters.source_origin || []).forEach((item) => {
      target.appendChild(tag(
        `${item.label} ${item.count}`,
        item.name === "m5_official_chatbot" ? "official" : "third-party",
      ));
    });
    (filters.severity || []).slice(0, 4).forEach((item) => {
      target.appendChild(tag(`严重度 ${item.name} ${item.count}`, item.name));
    });
  }

  function detailBlock(title, content) {
    const block = element("section", "detail-block");
    block.append(element("h3", "", title), element("p", "", content || "--"));
    return block;
  }

  function metadataItem(term, description) {
    const wrapper = document.createElement("div");
    const dl = document.createElement("dl");
    dl.append(element("dt", "", term), element("dd", "", description || "--"));
    wrapper.appendChild(dl);
    return wrapper;
  }

  function formField(labelText, control, wide = false) {
    const label = element("label", `processing-field${wide ? " wide" : ""}`);
    label.append(element("span", "", labelText), control);
    return label;
  }

  function renderProcessingEditor(item) {
    const section = element("section", "processing-panel");
    const heading = element("div", "processing-heading");
    const headingText = document.createElement("div");
    headingText.append(
      element("h3", "", "处理记录"),
      element(
        "p",
        "",
        item.processing_updated_at
          ? `${item.processing_updated_by || "--"} · ${A.formatDateTime(item.processing_updated_at, true)}`
          : "尚未处理",
      ),
    );
    heading.append(
      headingText,
      tag(
        item.processing_status_label || "未处理",
        `processing-${item.processing_status || "pending"}`,
      ),
    );

    const form = element("form", "processing-form");
    const statusSelect = document.createElement("select");
    [
      ["pending", "未处理"],
      ["resolved", "已处理"],
      ["ignored", "不处理"],
    ].forEach(([value, label]) => statusSelect.appendChild(new Option(label, value)));
    statusSelect.value = item.processing_status || "pending";

    const operatorInput = document.createElement("input");
    operatorInput.type = "text";
    operatorInput.maxLength = 200;
    operatorInput.placeholder = "姓名或团队";
    operatorInput.autocomplete = "off";

    const resultInput = document.createElement("textarea");
    resultInput.rows = 4;
    resultInput.maxLength = 20000;
    resultInput.value = item.processing_result || "";

    const reasonInput = document.createElement("textarea");
    reasonInput.rows = 3;
    reasonInput.maxLength = 20000;
    reasonInput.value = item.processing_reason || "";

    const saveButton = element("button", "primary-button processing-save");
    saveButton.type = "submit";
    const saveIcon = document.createElement("i");
    saveIcon.dataset.lucide = "save";
    saveButton.append(saveIcon, element("span", "", "保存处理记录"));

    function updateRequiredFields() {
      resultInput.required = statusSelect.value === "resolved";
      reasonInput.required = statusSelect.value === "ignored";
    }
    statusSelect.addEventListener("change", updateRequiredFields);
    updateRequiredFields();

    form.append(
      formField("处理状态", statusSelect),
      formField("处理人", operatorInput),
      formField("处理结果", resultInput, true),
      formField("处理原因 / 备注", reasonInput, true),
      saveButton,
    );
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      saveButton.disabled = true;
      try {
        await A.apiFetch(`/api/feedback/${encodeURIComponent(item.feedback_id)}/processing`, {
          method: "PATCH",
          body: JSON.stringify({
            status: statusSelect.value,
            result: resultInput.value,
            reason: reasonInput.value,
            operator: operatorInput.value,
          }),
        });
        A.showToast("处理记录已保存");
        await load();
      } catch (error) {
        A.showToast(error.message);
      } finally {
        saveButton.disabled = false;
      }
    });
    section.append(heading, form);
    return section;
  }

  function renderProcessingHistory(items) {
    const section = element("section", "processing-history");
    section.appendChild(element("h3", "", "处理历史"));
    if (!items?.length) {
      section.appendChild(element("p", "processing-history-empty", "暂无处理记录"));
      return section;
    }
    items.forEach((item) => {
      const row = element("div", "processing-history-row");
      const head = element("div", "processing-history-head");
      head.append(
        tag(
          item.processing_status_label,
          `processing-${item.processing_status}`,
        ),
        element(
          "span",
          "",
          `${item.updated_by || "--"} · ${A.formatDateTime(item.updated_at, true)} · ${item.source}`,
        ),
      );
      row.appendChild(head);
      if (item.processing_result) row.appendChild(detailBlock("处理结果", item.processing_result));
      if (item.processing_reason) row.appendChild(detailBlock("原因 / 备注", item.processing_reason));
      section.appendChild(row);
    });
    return section;
  }

  async function selectFeedback(id, scrollOnMobile = true) {
    if (!id) return;
    state.selected = id;
    document.querySelectorAll(".feedback-card").forEach((card) => card.classList.toggle("active", card.dataset.id === id));
    try {
      const item = await A.apiFetch(`/api/feedback/${encodeURIComponent(id)}`);
      renderDetail(item);
      const detail = document.getElementById("feedback-detail");
      if (scrollOnMobile && window.matchMedia("(max-width: 760px)").matches) {
        detail.classList.add("mobile-open");
        detail.scrollTop = 0;
      }
    } catch (error) {
      A.showToast(error.message);
    }
  }

  function renderDetail(item) {
    const detail = document.getElementById("feedback-detail");
    detail.replaceChildren();
    const close = element("button", "icon-button detail-close");
    close.type = "button";
    close.title = "关闭详情";
    close.setAttribute("aria-label", "关闭详情");
    const closeIcon = document.createElement("i");
    closeIcon.dataset.lucide = "x";
    close.appendChild(closeIcon);
    close.addEventListener("click", () => detail.classList.remove("mobile-open"));

    const titleRow = element("div", "detail-title-row");
    const titleWrap = document.createElement("div");
    titleWrap.appendChild(element("h2", "", item.original_question || "未提供原始问题"));
    const tags = element("div", "detail-tags");
    tags.append(
      tag(
        item.source_origin_label,
        item.source_origin === "m5_official_chatbot" ? "official" : "third-party",
      ),
      tag(item.category, "category"),
      tag(
        item.processing_status_label || "未处理",
        `processing-${item.processing_status || "pending"}`,
      ),
      tag(`优先级 ${item.priority || "--"}`, item.priority),
      tag(`严重度 ${item.severity || "--"}`, item.severity),
    );
    if (item.is_noise) tags.append(tag(`噪声：${item.noise_reason}`, "noise"));
    titleWrap.appendChild(tags);
    titleRow.append(titleWrap, element("time", "", A.formatDateTime(item.timestamp, true)));

    const metadata = element("div", "detail-metadata");
    metadata.append(
      metadataItem("产品", item.product),
      metadataItem("来源工具", item.source_tool),
      metadataItem("Agent 类型", item.client_type),
      metadataItem("来源归属", item.source_origin_label),
      metadataItem("审核状态", item.review_status),
      metadataItem("优先级", item.priority),
      metadataItem("严重度", item.severity),
      metadataItem("Feedback ID", item.feedback_id),
      metadataItem("Request ID", item.request_id),
    );
    detail.append(
      close,
      titleRow,
      detailBlock("反馈原因", item.feedback_reason),
      detailBlock("期望补充的信息", item.expected_information),
      renderProcessingEditor(item),
      metadata,
      renderProcessingHistory(item.processing_history),
    );
    A.refreshIcons();
  }

  function renderEmptyDetail() {
    const detail = document.getElementById("feedback-detail");
    detail.replaceChildren();
    const empty = element("div", "detail-empty");
    const icon = document.createElement("i");
    icon.dataset.lucide = "message-square-text";
    empty.append(icon, element("p", "", "选择一条 Feedback"));
    detail.appendChild(empty);
    A.refreshIcons();
  }

  function params() {
    return new URLSearchParams({
      start_date: startInput.value,
      end_date: endInput.value,
      q: searchInput.value.trim(),
      category: categoryInput.value,
      priority: priorityInput.value,
      severity: severityInput.value,
      processing_status: processingStatusInput.value,
      source_origin: sourceOriginInput.value,
      include_noise: String(noiseInput.checked),
      page: String(state.page),
      page_size: "30",
    });
  }

  async function load(resetPage = false) {
    if (resetPage) state.page = 1;
    refreshButton.classList.add("loading");
    try {
      renderList(await A.apiFetch(`/api/feedback?${params()}`));
    } catch (error) {
      if (error.message !== "请先登录") A.showToast(error.message);
    } finally {
      refreshButton.classList.remove("loading");
    }
  }

  startInput.value = "2026-08-01";
  endInput.value = A.localDateString();
  refreshButton.addEventListener("click", () => load());
  [startInput, endInput, categoryInput, priorityInput, severityInput, processingStatusInput, sourceOriginInput, noiseInput].forEach((input) => input.addEventListener("change", () => load(true)));
  let searchTimer;
  searchInput.addEventListener("input", () => {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => load(true), 300);
  });
  document.getElementById("previous-page").addEventListener("click", () => {
    if (state.page > 1) { state.page -= 1; load(); }
  });
  document.getElementById("next-page").addEventListener("click", () => {
    if (state.page < state.pages) { state.page += 1; load(); }
  });
  document.addEventListener("analytics:authenticated", () => load(true));
  A.ready.then((authenticated) => authenticated && load(true));
})();
