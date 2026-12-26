(() => {
  const A = window.MCPAnalytics;
  const ALL_START = "2026-08-01";
  const startInput = document.getElementById("start-date");
  const endInput = document.getElementById("end-date");
  const refreshButton = document.getElementById("refresh-button");
  const canvas = document.getElementById("trend-chart");
  let currentData = null;

  function setPreset(days) {
    const end = new Date();
    endInput.value = A.localDateString(end);
    if (days === 0) {
      startInput.value = ALL_START;
    } else {
      const start = new Date(end);
      start.setDate(start.getDate() - days + 1);
      startInput.value = A.localDateString(start);
    }
  }

  function text(id, value) {
    document.getElementById(id).textContent = value;
  }

  function renderBars(targetId, items, className = "") {
    const target = document.getElementById(targetId);
    target.className = `bar-list ${className}`.trim();
    target.replaceChildren();
    if (!items?.length) {
      const empty = document.createElement("div");
      empty.className = "empty-row";
      empty.textContent = "暂无数据";
      target.appendChild(empty);
      return;
    }
    const max = Math.max(...items.map((item) => Number(item.count || 0)), 1);
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "bar-row";
      if (item.source_origin) row.dataset.sourceOrigin = item.source_origin;
      const name = document.createElement("span");
      name.className = "bar-name";
      name.title = item.name || "Unknown";
      name.textContent = item.name || "Unknown";
      const track = document.createElement("span");
      track.className = "bar-track";
      const fill = document.createElement("span");
      fill.className = "bar-fill";
      fill.style.width = `${Math.max(2, (Number(item.count || 0) / max) * 100)}%`;
      track.appendChild(fill);
      const count = document.createElement("span");
      count.className = "bar-count";
      count.textContent = A.formatNumber(item.count);
      row.append(name, track, count);
      target.appendChild(row);
    });
  }

  function renderIpTable(items) {
    const body = document.getElementById("ip-table");
    body.replaceChildren();
    if (!items?.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 5;
      cell.className = "empty-row";
      cell.textContent = "暂无 IP 数据";
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    items.forEach((item) => {
      const row = document.createElement("tr");
      const ip = document.createElement("td");
      ip.textContent = item.ip;
      const origin = document.createElement("td");
      const originTag = document.createElement("span");
      originTag.className = `tag ${item.source_origin === "m5_official_chatbot" ? "official" : "third-party"}`;
      originTag.textContent = item.source_origin_label;
      origin.appendChild(originTag);
      const scope = document.createElement("td");
      const pill = document.createElement("span");
      pill.className = "scope-pill";
      pill.textContent = { public: "公网", private: "私网", loopback: "本机" }[item.scope] || "未知";
      scope.appendChild(pill);
      const location = document.createElement("td");
      location.textContent = item.location || "--";
      const count = document.createElement("td");
      count.className = "numeric";
      count.textContent = A.formatNumber(item.count);
      row.append(ip, origin, scope, location, count);
      body.appendChild(row);
    });
  }

  function renderOrigins(items) {
    const target = document.getElementById("origins-list");
    target.replaceChildren();
    if (!items?.length) {
      const empty = document.createElement("div");
      empty.className = "empty-row";
      empty.textContent = "暂无数据";
      target.appendChild(empty);
      return;
    }
    const max = Math.max(...items.map((item) => Number(item.http_requests || 0)), 1);
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "origin-row";
      row.dataset.sourceOrigin = item.source_origin;
      const head = document.createElement("div");
      head.className = "origin-row-head";
      const name = document.createElement("span");
      name.textContent = item.name;
      const count = document.createElement("span");
      count.textContent = `${A.formatNumber(item.http_requests)} HTTP`;
      head.append(name, count);
      const detail = document.createElement("div");
      detail.className = "origin-row-detail";
      detail.textContent = `工具调用 ${A.formatNumber(item.tool_calls)} · Feedback ${A.formatNumber(item.feedback_count)}`;
      const track = document.createElement("span");
      track.className = "bar-track";
      const fill = document.createElement("span");
      fill.className = "bar-fill";
      fill.style.width = `${Math.max(2, (Number(item.http_requests || 0) / max) * 100)}%`;
      track.appendChild(fill);
      row.append(head, detail, track);
      target.appendChild(row);
    });
  }

  function renderHttpDiagnostics(diagnostics) {
    const data = diagnostics || {};
    renderBars("traffic-list", (data.categories || []).map((item) => ({ ...item, name: item.label })), "paths");
    text("http-diagnostics-note", `发现探测 404：${A.formatNumber(data.oauth_discovery_404)} · 其他 404：${A.formatNumber(data.other_404)} · 旧 SSE 的 POST 405：${A.formatNumber(data.transport_negotiation_405)}`);
    const body = document.getElementById("not-found-table");
    body.replaceChildren();
    (data.not_found_paths || []).forEach((item) => {
      const row = document.createElement("tr");
      [item.http_method, item.http_path, item.label, A.formatNumber(item.count)].forEach((value, index) => {
        const cell = document.createElement("td");
        cell.textContent = value;
        if (index === 3) cell.className = "numeric";
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
    if (!body.children.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 4;
      cell.className = "empty-row";
      cell.textContent = "所选范围没有 404";
      row.appendChild(cell);
      body.appendChild(row);
    }
    text("not-found-caption", data.not_found_paths_truncated ? "仅显示请求数最多的 30 组路径，汇总包含全部记录。" : "汇总和路径表均来自已同步日志；历史数据不会被删除。");
  }

  function drawTrend(data) {
    const rect = canvas.getBoundingClientRect();
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(rect.width * scale));
    canvas.height = Math.max(1, Math.round(rect.height * scale));
    const ctx = canvas.getContext("2d");
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    const width = rect.width;
    const height = rect.height;
    const pad = { top: 28, right: 24, bottom: 42, left: 48 };
    const chartWidth = Math.max(1, width - pad.left - pad.right);
    const chartHeight = Math.max(1, height - pad.top - pad.bottom);
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, width, height);

    const rows = data || [];
    const max = Math.max(1, ...rows.flatMap((row) => [row.tool_calls, row.unique_clients, row.feedback_count]));
    ctx.font = "11px Inter, -apple-system, sans-serif";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let step = 0; step <= 4; step += 1) {
      const y = pad.top + (chartHeight * step) / 4;
      ctx.strokeStyle = "#e4e9e7";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(width - pad.right, y);
      ctx.stroke();
      ctx.fillStyle = "#798580";
      ctx.fillText(Math.round(max * (1 - step / 4)).toString(), pad.left - 9, y);
    }
    if (!rows.length || rows.every((row) => !row.tool_calls && !row.unique_clients && !row.feedback_count)) {
      ctx.textAlign = "center";
      ctx.fillStyle = "#66736f";
      ctx.fillText("所选范围暂无数据", width / 2, height / 2);
      return;
    }

    const xAt = (index) => pad.left + (rows.length === 1 ? chartWidth / 2 : (chartWidth * index) / (rows.length - 1));
    const yAt = (value) => pad.top + chartHeight - (Number(value || 0) / max) * chartHeight;
    const series = [
      ["tool_calls", "#0b756c", 2.5],
      ["unique_clients", "#3f75a5", 2],
      ["feedback_count", "#d3654c", 2],
    ];
    series.forEach(([key, color, lineWidth]) => {
      ctx.beginPath();
      rows.forEach((row, index) => {
        const x = xAt(index);
        const y = yAt(row[key]);
        if (index === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = color;
      ctx.lineWidth = lineWidth;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.stroke();
      rows.forEach((row, index) => {
        const x = xAt(index);
        const y = yAt(row[key]);
        ctx.beginPath();
        ctx.arc(x, y, key === "tool_calls" ? 3 : 2.5, 0, Math.PI * 2);
        ctx.fillStyle = "#fff";
        ctx.fill();
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      });
    });

    const maxLabels = width < 600 ? 4 : 8;
    const every = Math.max(1, Math.ceil(rows.length / maxLabels));
    ctx.fillStyle = "#798580";
    ctx.textBaseline = "top";
    ctx.textAlign = "center";
    rows.forEach((row, index) => {
      if (index % every !== 0 && index !== rows.length - 1) return;
      ctx.fillText(row.date.slice(5), xAt(index), height - pad.bottom + 13);
    });
  }

  function render(data) {
    currentData = data;
    const summary = data.summary;
    text("metric-tool-calls", A.formatNumber(summary.tool_calls));
    text("metric-searches", A.formatNumber(summary.knowledge_searches));
    text("metric-feedback", A.formatNumber(summary.feedback_count));
    text("metric-clients", A.formatNumber(summary.unique_clients));
    text("metric-duration", summary.avg_tool_duration_ms ? `${summary.avg_tool_duration_ms} ms` : "--");
    text("metric-errors", A.formatNumber(summary.errors));
    text("metric-noise-note", `已过滤 ${A.formatNumber(summary.noise_feedback_count)} 条噪声`);
    text("http-request-count", `${A.formatNumber(summary.http_requests)} HTTP 请求`);
    text("range-label", `${data.range.start_date} 至 ${data.range.end_date}`);
    renderBars("tools-list", data.tools);
    renderOrigins(data.source_origins);
    renderBars("clients-list", data.tool_clients || data.clients, "clients");
    renderBars("status-list", data.status_codes, "status");
    renderBars("paths-list", data.paths, "paths");
    renderIpTable(data.ip_sources);
    renderHttpDiagnostics(data.http_diagnostics);
    drawTrend(data.trends);

    const sync = data.sync;
    const syncState = document.getElementById("sync-state");
    const latest = sync.latest_run;
    syncState.className = "sync-state";
    if (sync.active) {
      syncState.innerHTML = '<span class="status-dot"></span>正在同步';
    } else if (latest?.status === "failed") {
      syncState.classList.add("error");
      syncState.innerHTML = '<span class="status-dot"></span>同步异常';
    } else {
      syncState.classList.add("ready");
      syncState.innerHTML = '<span class="status-dot"></span>数据已更新';
    }
  }

  async function load() {
    refreshButton.classList.add("loading");
    try {
      const params = new URLSearchParams({ start_date: startInput.value, end_date: endInput.value });
      render(await A.apiFetch(`/api/stats/overview?${params}`));
    } catch (error) {
      if (error.message !== "请先登录") A.showToast(error.message);
    } finally {
      refreshButton.classList.remove("loading");
    }
  }

  document.getElementById("range-presets").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-days]");
    if (!button) return;
    document.querySelectorAll("#range-presets button").forEach((item) => item.classList.toggle("active", item === button));
    setPreset(Number(button.dataset.days));
    load();
  });
  [startInput, endInput].forEach((input) => input.addEventListener("change", () => {
    document.querySelectorAll("#range-presets button").forEach((item) => item.classList.remove("active"));
    load();
  }));
  refreshButton.addEventListener("click", load);
  document.addEventListener("analytics:authenticated", load);
  let resizeTimer;
  window.addEventListener("resize", () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => currentData && drawTrend(currentData.trends), 100);
  });

  setPreset(7);
  A.ready.then((authenticated) => authenticated && load());
})();
