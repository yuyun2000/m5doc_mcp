(() => {
  const loginLayer = document.getElementById("login-layer");
  const loginForm = document.getElementById("login-form");
  const loginError = document.getElementById("login-error");
  const toast = document.getElementById("toast");
  let toastTimer;
  let authDisabled = false;

  function refreshIcons() {
    if (window.lucide) {
      window.lucide.createIcons({ attrs: { "aria-hidden": "true" } });
    }
  }

  function showLogin() {
    loginLayer.hidden = false;
    window.setTimeout(() => document.getElementById("password")?.focus(), 20);
  }

  function hideLogin() {
    loginLayer.hidden = true;
    if (loginError) loginError.textContent = "";
  }

  async function apiFetch(url, options = {}) {
    const response = await fetch(url, {
      credentials: "same-origin",
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
    });
    if (response.status === 401) {
      showLogin();
      throw new Error("请先登录");
    }
    let payload;
    try {
      payload = await response.json();
    } catch (_) {
      payload = null;
    }
    if (!response.ok) {
      throw new Error(payload?.detail || `请求失败 (${response.status})`);
    }
    return payload;
  }

  async function initAuth() {
    try {
      const response = await fetch("/api/auth/me", { credentials: "same-origin" });
      const payload = await response.json();
      authDisabled = Boolean(payload.auth_disabled);
      document.querySelectorAll("[data-logout]").forEach((button) => {
        button.hidden = authDisabled;
      });
      if (!payload.authenticated) {
        showLogin();
        return false;
      }
      hideLogin();
      return true;
    } catch (_) {
      showLogin();
      return false;
    }
  }

  loginForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    loginError.textContent = "";
    const button = loginForm.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ password: document.getElementById("password").value }),
      });
      hideLogin();
      document.dispatchEvent(new CustomEvent("analytics:authenticated"));
    } catch (error) {
      loginError.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  document.querySelectorAll("[data-logout]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (authDisabled) return;
      try {
        await apiFetch("/api/auth/logout", { method: "POST", body: "{}" });
      } finally {
        showLogin();
      }
    });
  });

  function showToast(message) {
    if (!toast) return;
    toast.textContent = message;
    toast.classList.add("show");
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => toast.classList.remove("show"), 2800);
  }

  function formatNumber(value) {
    return new Intl.NumberFormat("zh-CN").format(Number(value || 0));
  }

  function formatDateTime(value, withYear = false) {
    if (!value) return "--";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat("zh-CN", {
      ...(withYear ? { year: "numeric" } : {}),
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(date);
  }

  function localDateString(date = new Date()) {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  window.MCPAnalytics = {
    apiFetch,
    formatNumber,
    formatDateTime,
    localDateString,
    refreshIcons,
    showToast,
    ready: initAuth(),
  };
  refreshIcons();
})();
