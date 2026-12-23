(function () {
  const $ = (selector, scope = document) => scope.querySelector(selector);
  const $$ = (selector, scope = document) => [...scope.querySelectorAll(selector)];
  let currentUser = null;
  let currentPermissions = [];
  let csrfToken = "";
  let notificationSoundEnabled = true;
  let notificationAudioContext = null;
  let notificationSoundUnlocked = false;
  let latestUnreadNotificationId = null;
  let unreadNotificationCount = null;
  let notificationPollRunning = false;

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[char]));
  }

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (!(options.body instanceof FormData)) headers["Content-Type"] = "application/json";
    if (csrfToken && ["POST", "PUT", "PATCH", "DELETE"].includes((options.method || "GET").toUpperCase())) {
      headers["X-CSRF-Token"] = csrfToken;
    }
    const response = await fetch(path, {
      ...options,
      headers,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
    return data;
  }

  function money(value) {
    return new Intl.NumberFormat("en-PH", { style: "currency", currency: "PHP" }).format(Number(value || 0));
  }

  function toast(message) {
    const el = $("#toast");
    if (!el) return;
    el.textContent = message;
    el.classList.add("show");
    setTimeout(() => el.classList.remove("show"), 2600);
  }

  async function refreshNotificationBadge() {
    const data = await api("/api/notifications/unread-count");
    const count = Number(data.unread_count || 0);
    const latestId = Number(data.latest_unread_id || 0);
    const changed = latestUnreadNotificationId !== null &&
      (latestId !== latestUnreadNotificationId || count !== unreadNotificationCount);
    if (latestUnreadNotificationId === null) {
      latestUnreadNotificationId = latestId;
    } else if (latestId > latestUnreadNotificationId) {
      playNotificationSound();
      latestUnreadNotificationId = latestId;
    } else {
      latestUnreadNotificationId = latestId;
    }
    unreadNotificationCount = count;
    const badge = $("#notificationCount");
    badge.textContent = count > 99 ? "99+" : String(count);
    badge.hidden = count === 0;
    $("#notificationBtn").setAttribute(
      "aria-label",
      count ? `Notifications, ${count} unread` : "Notifications",
    );
    return changed;
  }

  async function pollNotifications() {
    if (document.hidden || notificationPollRunning) return;
    notificationPollRunning = true;
    try {
      const changed = await refreshNotificationBadge();
      if (changed && $(".nav-item.active")?.dataset.view === "notifications") {
        const content = $("#content");
        const scrollTop = window.scrollY;
        await renderNotifications(content);
        window.scrollTo(0, scrollTop);
      }
    } catch (error) {
      console.error("Could not refresh notifications", error);
    } finally {
      notificationPollRunning = false;
    }
  }

  function updateSoundToggle() {
    const button = $("#soundToggle");
    const soundStatus = notificationSoundEnabled
      ? notificationSoundUnlocked ? "on" : "test"
      : "off";
    button.textContent = `Sound: ${soundStatus}`;
    button.setAttribute("aria-pressed", String(notificationSoundEnabled));
    button.setAttribute(
      "aria-label",
      notificationSoundEnabled
        ? notificationSoundUnlocked ? "Turn notification sounds off" : "Activate notification sound for this tab"
        : "Turn notification sounds on",
    );
    button.title = notificationSoundEnabled && !notificationSoundUnlocked
      ? "Click to activate audio for this tab; browser autoplay rules require a user gesture."
      : notificationSoundEnabled
        ? "Notification sounds are on. Click to turn them off."
      : "Notification sounds are off. Click to enable and test.";
  }

  async function unlockNotificationAudio() {
    const AudioContextConstructor = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextConstructor) throw new Error("This browser does not support notification audio");
    if (!notificationAudioContext) notificationAudioContext = new AudioContextConstructor();
    if (notificationAudioContext.state === "suspended") await notificationAudioContext.resume();
    if (notificationAudioContext.state !== "running") {
      throw new Error("The browser has not enabled audio. Click the sound control again to retry.");
    }
    notificationSoundUnlocked = true;
  }

  function playNotificationSound() {
    if (!notificationSoundEnabled || !notificationSoundUnlocked ||
        !notificationAudioContext || notificationAudioContext.state !== "running") return;
    const tones = [784, 988, 1175];
    const start = notificationAudioContext.currentTime;
    tones.forEach((frequency, index) => {
      const oscillator = notificationAudioContext.createOscillator();
      const gain = notificationAudioContext.createGain();
      const toneStart = start + index * 0.16;
      oscillator.type = "triangle";
      oscillator.frequency.setValueAtTime(frequency, toneStart);
      gain.gain.setValueAtTime(0.0001, toneStart);
      gain.gain.exponentialRampToValueAtTime(0.32, toneStart + 0.025);
      gain.gain.exponentialRampToValueAtTime(0.0001, toneStart + 0.29);
      oscillator.connect(gain);
      gain.connect(notificationAudioContext.destination);
      oscillator.start(toneStart);
      oscillator.stop(toneStart + 0.3);
    });
  }

  function initNotificationSound() {
    notificationSoundEnabled = localStorage.getItem("pcms-notification-sound") !== "off";
    updateSoundToggle();
    window.addEventListener("storage", (event) => {
      if (event.key === "pcms-notification-sound") {
        notificationSoundEnabled = event.newValue !== "off";
        if (!notificationSoundEnabled) notificationSoundUnlocked = false;
        updateSoundToggle();
      }
    });
  }

  async function toggleNotificationSound() {
    if (notificationSoundEnabled && !notificationSoundUnlocked) {
      try {
        await unlockNotificationAudio();
        playNotificationSound();
        updateSoundToggle();
        toast("Sound alerts are active for this tab");
      } catch (error) {
        toast(error.message);
      }
      return;
    }
    if (notificationSoundEnabled) {
      notificationSoundEnabled = false;
      notificationSoundUnlocked = false;
      localStorage.setItem("pcms-notification-sound", "off");
      updateSoundToggle();
      toast("Notification sounds disabled");
      return;
    }
    try {
      await unlockNotificationAudio();
      notificationSoundEnabled = true;
      localStorage.setItem("pcms-notification-sound", "on");
      playNotificationSound();
      updateSoundToggle();
      toast("Notification sounds enabled");
    } catch (error) {
      toast(error.message);
    }
  }

  function applyTheme(theme) {
    const isDark = theme === "dark";
    document.body.dataset.theme = isDark ? "dark" : "light";
    $$("[data-theme-toggle]").forEach((button) => {
      button.textContent = isDark ? "Light mode" : "Dark mode";
      button.setAttribute("aria-label", `Switch to ${isDark ? "light" : "dark"} mode`);
      button.setAttribute("aria-pressed", String(isDark));
    });
  }

  function initTheme() {
    const storedTheme = localStorage.getItem("pcms-theme");
    const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    const preferredTheme = prefersDark ? "dark" : "light";
    applyTheme(storedTheme || preferredTheme);
    $$("[data-theme-toggle]").forEach((button) => button.addEventListener("click", () => {
      const nextTheme = document.body.dataset.theme === "dark" ? "light" : "dark";
      localStorage.setItem("pcms-theme", nextTheme);
      applyTheme(nextTheme);
    }));
  }

  function openActionDialog({ title, eyebrow = "System action", submitLabel = "Continue", fields = [] }) {
    return new Promise((resolve) => {
      const dialog = $("#actionDialog");
      const form = $("#actionForm");
      if (!dialog || !form) {
        resolve(null);
        return;
      }
      const closeButton = $("#closeActionDialog");
      const cancelButton = $("#cancelActionDialog");
      const titleElement = $("#actionDialogTitle");
      const eyebrowElement = $("#actionDialogEyebrow");
      const submitElement = $("#submitActionDialog");
      const fieldsElement = $("#actionDialogFields");
      if (titleElement) titleElement.textContent = title;
      if (eyebrowElement) eyebrowElement.textContent = eyebrow;
      if (submitElement) submitElement.textContent = submitLabel;
      if (fieldsElement) fieldsElement.innerHTML = fields.map((field) => {
        const required = field.required ? "required" : "";
        const span = field.span === 2 ? " span-2" : "";
        if (field.type === "select") {
          return `<label class="${span.trim()}">${esc(field.label)}<select name="${esc(field.name)}" ${required}>${(field.options || []).map(option => `<option value="${esc(option.value)}" ${field.value === option.value ? "selected" : ""}>${esc(option.label)}</option>`).join("")}</select></label>`;
        }
        if (field.type === "checkbox") {
          return `<label class="check-field${span}"><input type="checkbox" name="${esc(field.name)}" ${required} ${field.value ? "checked" : ""}> <span>${esc(field.label)}</span></label>`;
        }
        if (field.type === "textarea") {
          return `<label class="${span.trim()}">${esc(field.label)}<textarea name="${esc(field.name)}" ${required} ${field.readonly ? "readonly" : ""} placeholder="${esc(field.placeholder || "")}">${esc(field.value || "")}</textarea></label>`;
        }
        if (field.type === "file") {
          return `<label class="${span.trim()}">${esc(field.label)}<input type="file" name="${esc(field.name)}" ${field.multiple ? "multiple" : ""} ${field.accept ? `accept="${esc(field.accept)}"` : ""} ${required}></label>`;
        }
        return `<label class="${span.trim()}">${esc(field.label)}<input type="${esc(field.type || "text")}" name="${esc(field.name)}" value="${esc(field.value || "")}" ${required} ${field.min !== undefined ? `min="${esc(field.min)}"` : ""} ${field.max !== undefined ? `max="${esc(field.max)}"` : ""} ${field.step ? `step="${esc(field.step)}"` : ""} placeholder="${esc(field.placeholder || "")}"></label>`;
      }).join("");
      const finish = (value) => {
        form.removeEventListener("submit", onSubmit);
        closeButton?.removeEventListener("click", onCancel);
        cancelButton?.removeEventListener("click", onCancel);
        dialog.removeEventListener("cancel", onDialogCancel);
        dialog.close();
        resolve(value);
      };
      const onSubmit = (event) => {
        event.preventDefault();
        const data = new FormData(form);
        const values = {};
        fields.forEach((field) => {
          values[field.name] = field.type === "checkbox"
            ? data.has(field.name)
            : field.type === "file" && field.multiple
              ? data.getAll(field.name)
              : data.get(field.name);
        });
        finish(values);
      };
      const onCancel = () => finish(null);
      const onDialogCancel = (event) => {
        event.preventDefault();
        finish(null);
      };
      form.addEventListener("submit", onSubmit);
      closeButton?.addEventListener("click", onCancel);
      cancelButton?.addEventListener("click", onCancel);
      dialog.addEventListener("cancel", onDialogCancel);
      dialog.showModal();
      setTimeout(() => form.querySelector("input,select,textarea")?.focus(), 0);
    });
  }

  async function init() {
    const loginForm = $("#loginForm");
    if (loginForm) {
      loginForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const submitButton = $("#loginSubmit");
        $("#loginError").textContent = "";
        submitButton.disabled = true;
        submitButton.textContent = "Signing in…";
        try {
          const data = await api("/api/login", { method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(loginForm))) });
          location.reload();
        } catch (error) {
          $("#loginError").textContent = error.message;
          submitButton.disabled = false;
          submitButton.textContent = "Sign in";
        }
      });
      return;
    }
    const me = await api("/api/me");
    if (!me.user) return (location.href = "/");
    currentUser = me.user;
    currentPermissions = me.permissions || [];
    csrfToken = me.csrf_token || "";
    $("#userName").textContent = currentUser.full_name;
    $("#userRole").textContent = currentUser.role;
    $("#userAvatar").textContent = currentUser.full_name.charAt(0);
    $("#todayLabel").textContent = new Intl.DateTimeFormat("en-PH", { dateStyle: "long" }).format(new Date());
    applyNavigationPermissions();
    initNotificationSound();
    bindApp();
    try {
      await refreshNotificationBadge();
    } catch (error) {
      toast(`Notifications could not be loaded: ${error.message}`);
    }
    window.setInterval(pollNotifications, 5000);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) pollNotifications();
    });
    await showView("dashboard");
  }

  function applyNavigationPermissions() {
    $$(".nav-item").forEach((item) => {
      if (item.dataset.role && item.dataset.role !== currentUser.role) item.hidden = true;
      if (item.dataset.permission && !currentPermissions.includes(item.dataset.permission)) item.hidden = true;
    });
    $$(".nav-group").forEach((group) => {
      group.hidden = !$(".nav-item:not([hidden])", group);
    });
  }

  function bindApp() {
    $$(".nav-item").forEach((item) => item.addEventListener("click", () => showView(item.dataset.view)));
    $("#menuBtn")?.addEventListener("click", () => {
      const isOpen = $("#sidebar").classList.toggle("open");
      $("#menuBtn").setAttribute("aria-expanded", String(isOpen));
      $("#menuBtn").setAttribute("aria-label", isOpen ? "Close navigation" : "Open navigation");
    });
    $("#sidebarScrim")?.addEventListener("click", closeNavigation);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeNavigation();
    });
    $("#refreshBtn")?.addEventListener("click", () => showView($(".nav-item.active").dataset.view));
    $("#notificationBtn")?.addEventListener("click", () => showView("notifications"));
    $("#soundToggle")?.addEventListener("click", toggleNotificationSound);
    $("#logoutBtn")?.addEventListener("click", async () => {
      await api("/api/logout", { method: "POST", body: "{}" });
      location.reload();
    });
    $("#createBtn")?.addEventListener("click", () => {
      const view = $(".nav-item.active")?.dataset.view;
      if (view === "vouchers") openVoucherDialog();
      else if (view === "replenishments") prepareReplenishment();
      else if (view === "advances") prepareAdvance();
      else if (view === "liquidations") prepareLiquidation();
      else if (view === "reconciliation") prepareReconciliation();
      else if (view === "adjustments") prepareAdjustment();
      else if (view === "overrides") prepareOverride();
      else if (view === "users") prepareUser();
      else if (view === "funds") prepareFund();
    });
    $("#closeFundDialog")?.addEventListener("click", closeFundDialog);
    $("#cancelFundDialog")?.addEventListener("click", closeFundDialog);
    $("#addBusinessCenterBtn")?.addEventListener("click", () => addBusinessCenter($("#fundBusinessCenter")));
    $("#addExpenseCategoryBtn")?.addEventListener("click", () => addExpenseCategory($("#categorySelect")));
    $("#fundForm")?.addEventListener("submit", (event) => {
      event.preventDefault();
      submitFund(event.currentTarget);
    });
  }

  function closeNavigation() {
    $("#sidebar").classList.remove("open");
    $("#menuBtn").setAttribute("aria-expanded", "false");
    $("#menuBtn").setAttribute("aria-label", "Open navigation");
  }

  async function showView(view) {
    $$(".nav-item").forEach((item) => {
      const active = item.dataset.view === view;
      item.classList.toggle("active", active);
      if (active) item.closest(".nav-group")?.setAttribute("open", "");
      if (active) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    });
    closeNavigation();
    $("#pageTitle").textContent = $(`[data-view="${view}"]`)?.textContent || "Workspace";
    const createLabels = {
      vouchers: "New voucher", replenishments: "New replenishment slip", advances: "New advance",
      liquidations: "Prepare liquidation", reconciliation: "New reconciliation",
      adjustments: "Request adjustment", overrides: "Request override",
      users: "Add user", funds: "Create fund",
    };
    $("#createBtn").textContent = createLabels[view] || "Create";
    const createViews = ["vouchers","replenishments","advances","liquidations","reconciliation","adjustments","overrides","users","funds"];
    $("#createBtn").hidden = !createViews.includes(view) ||
      (view === "vouchers" && !currentPermissions.includes("voucher.create")) ||
      (view === "replenishments" && !currentPermissions.includes("replenishment.create")) ||
      (view === "advances" && !currentPermissions.includes("advance.create")) ||
      (view === "liquidations" && !currentPermissions.includes("liquidation.prepare")) ||
      (view === "reconciliation" && !currentPermissions.includes("cash_reconciliation.perform")) ||
      (view === "adjustments" && !currentPermissions.includes("voucher.adjust")) ||
      (view === "overrides" && !currentPermissions.includes("override.request")) ||
      (view === "users" && !currentPermissions.includes("users.manage")) ||
      (view === "funds" && !currentPermissions.includes("fund.manage"));
    const content = $("#content");
    content.innerHTML = '<div class="empty">Loading...</div>';
    content.setAttribute("aria-busy", "true");
    try {
      if (view === "dashboard") await renderDashboard(content);
      if (view === "notifications") await renderNotifications(content);
      if (view === "funds") await renderFunds(content);
      if (view === "vouchers") await renderVouchers(content);
      if (view === "approvals") await renderApprovals(content);
      if (view === "adjustments") await renderAdjustments(content);
      if (view === "advances") await renderAdvances(content);
      if (view === "replenishments") await renderReplenishments(content);
      if (view === "liquidations") await renderLiquidations(content);
      if (view === "reconciliation") await renderReconciliation(content);
      if (view === "repository") await renderRepository(content);
      if (view === "ledger") await renderLedger(content);
      if (view === "documents") await renderDocuments(content);
      if (view === "reports") await renderReports(content);
      if (view === "users") await renderUsers(content);
      if (view === "audit") await renderAudit(content);
      if (view === "overrides") await renderOverrides(content);
      if (view === "settings") await renderSettings(content);
    } catch (error) {
      content.innerHTML = `<div class="panel"><div class="empty">${esc(error.message)}</div></div>`;
    } finally {
      content.setAttribute("aria-busy", "false");
    }
  }

  function table(headers, rows) {
    return `<div class="panel">${tableMarkup(headers, rows)}</div>`;
  }

  function tableMarkup(headers, rows) {
    return `<div class="table-wrap"><table><thead><tr>${headers.map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows.length ? rows.join("") : `<tr><td class="empty" colspan="${headers.length}">No records found</td></tr>`}</tbody></table></div>`;
  }

  async function renderNotifications(content) {
    const data = await api("/api/notifications");
    content.innerHTML = `<div class="notification-page-header"><div><p class="eyebrow">Your activity inbox</p><h2>Notifications</h2><p>Requests, approvals, declines, returns, and adjustments relevant to your work.</p></div>
      <button class="secondary-btn" id="markAllNotificationsRead" ${data.unread_count ? "" : "disabled"}>Mark all as read</button></div>
      <div class="notification-list">${data.notifications.length ? data.notifications.map((item) => {
        const target = item.entity_type === "cash_voucher" ? "vouchers"
          : item.entity_type === "replenishment" ? "replenishments"
            : item.entity_type === "voucher_adjustment"
              ? (["OPERATIONS MANAGER", "ACCOUNTANT"].includes(currentUser.role) ? "adjustments" : "vouchers")
              : item.entity_type === "cash_advance" || item.entity_type === "cash_advance_liquidation" ? "advances"
                : item.entity_type === "fund_adjustment" ? "funds"
                  : item.entity_type === "override" && currentUser.role !== "CASHIER" ? "overrides"
                    : "notifications";
        const dateLabel = new Intl.DateTimeFormat("en-PH", {dateStyle:"medium",timeStyle:"short"}).format(new Date(item.created_at));
        return `<article class="notification-card ${item.read_at ? "" : "unread"}">
          <div class="notification-copy"><div class="notification-meta"><span class="notification-category ${esc(item.category)}">${esc(item.category)}</span><time>${esc(dateLabel)}</time></div>
          <h3>${esc(item.title)}</h3><p>${esc(item.message)}</p></div>
          <button class="action-btn" data-notification-id="${esc(item.id)}" data-target-view="${target}">${item.read_at ? "Open" : "View &amp; mark read"}</button>
        </article>`;
      }).join("") : `<div class="empty notification-empty"><strong>You're all caught up</strong><span>Updates about requests and decisions will appear here.</span></div>`}</div>`;
    $("#markAllNotificationsRead").addEventListener("click", async () => {
      try {
        await api("/api/notifications/mark-all-read", {method:"POST",body:"{}"});
        await refreshNotificationBadge();
        toast("All notifications marked as read");
        await renderNotifications(content);
      } catch (error) {
        toast(error.message);
      }
    });
    $$("[data-notification-id]", content).forEach((button) => button.addEventListener("click", async () => {
      try {
        await api(`/api/notifications/${button.dataset.notificationId}/read`, {method:"POST",body:"{}"});
        await refreshNotificationBadge();
        await showView(button.dataset.targetView);
      } catch (error) {
        toast(error.message);
      }
    }));
  }

  async function renderDashboard(content, filters = "") {
    const data = await api(`/api/dashboard${filters ? `?${filters}` : ""}`);
    if (!data.totals || !Array.isArray(data.business_centers) || !data.analytics ||
        !Array.isArray(data.analytics.expenses_by_category) ||
        !Array.isArray(data.analytics.daily_cash_movement) ||
        !Array.isArray(data.recent_vouchers)) {
      throw new Error("Dashboard response is incomplete. Restart Flask and reload the page to use matching app versions.");
    }
    const totals = data.totals;
    const cards = [
      ["Authorized petty cash", money(totals.authorized_funds)],
      ["Available cash", money(totals.available_cash)],
      ["Cash disbursed", money(totals.cash_disbursed)],
      ["Replenishments received", money(totals.replenishments_received)],
      ["Pending vouchers", totals.pending_vouchers],
      ["Pending approvals", totals.pending_approvals],
      ["Declined vouchers", totals.declined_vouchers],
      ["For adjustment", totals.vouchers_for_adjustment],
      ["Pending replenishments", totals.pending_replenishments],
      ["Outstanding advances", money(totals.outstanding_cash_advances)],
      ["Unliquidated advances", totals.unliquidated_cash_advances],
      ["Cash shortages", money(totals.cash_shortages)],
      ["Cash overages", money(totals.cash_overages)],
    ];
    content.innerHTML = `
      <div class="toolbar"><input id="dashboardStart" type="date" aria-label="Start date"><input id="dashboardEnd" type="date" aria-label="End date"><select id="dashboardCenter"><option value="">All business centers</option>${data.business_centers.map(b => `<option value="${esc(b.id)}">${esc(b.name)}</option>`).join("")}</select><button class="secondary-btn" id="filterDashboard">Apply filters</button></div>
      <div class="metrics">${cards.map(([label, value]) => `<div class="metric"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join("")}</div>
      <div class="panel"><div class="panel-header"><h2>Expense by category</h2></div>
      ${table(["Category","Amount"],data.analytics.expenses_by_category.map(r=>`<tr><td>${esc(r.label)}</td><td>${money(r.amount)}</td></tr>`))}</div>
      <div class="panel"><div class="panel-header"><h2>Daily cash movement</h2></div>
      ${table(["Date","Cash in","Cash out"],data.analytics.daily_cash_movement.map(r=>`<tr><td>${esc(r.date)}</td><td>${money(r.cash_in)}</td><td>${money(r.cash_out)}</td></tr>`))}</div>
      <div class="panel"><div class="panel-header"><h2>Recent cash vouchers</h2></div>
      ${table(["Control no.", "Payee", "Particulars", "Amount", "Status"],
        data.recent_vouchers.map((r) => `<tr><td><strong>${esc(r.control_number)}</strong></td><td>${esc(r.payee)}</td><td>${esc(r.particulars)}</td><td>${money(r.amount_requested)}</td><td><span class="status ${esc(r.status.toLowerCase().replaceAll(" ", "-"))}">${esc(r.status)}</span></td></tr>`))}</div>`;
    if (currentUser.role === "OPERATIONS MANAGER") await renderReplenishmentMonitoring(content);
    $("#filterDashboard").addEventListener("click", async () => {
      const params = new URLSearchParams();
      if ($("#dashboardStart").value) params.set("start", $("#dashboardStart").value);
      if ($("#dashboardEnd").value) params.set("end", $("#dashboardEnd").value);
      if ($("#dashboardCenter").value) params.set("business_center_id", $("#dashboardCenter").value);
      await renderDashboard(content, params.toString());
    });
  }

  async function renderReplenishmentMonitoring(content, filters = "") {
    let section = $("#replenishmentMonitoring", content);
    if (!section) {
      section = document.createElement("section");
      section.id = "replenishmentMonitoring";
      section.className = "panel replenishment-monitoring";
      content.appendChild(section);
    }
    const data = await api(`/api/replenishments/monitoring${filters ? `?${filters}` : ""}`);
    const metrics = [
      ["Pending Replenishment Requests", data.summary.pending_requests],
      ["Cashier-Initiated Replenishments", data.summary.cashier_initiated],
      ["Accountant-Initiated Replenishments", data.summary.accountant_initiated],
      ["Management-Initiated Replenishments", data.summary.management_initiated],
      ["Approved Replenishments", data.summary.approved],
      ["Declined Replenishments", data.summary.declined],
      ["Awaiting Actual Receipt", data.summary.awaiting_receipt],
      ["Pending Accounting Validation", data.summary.pending_validation],
      ["Posted Replenishments", data.summary.posted],
    ];
    section.innerHTML = `<div class="panel-header"><div><h2>Replenishment monitoring</h2><p>Workflow oversight and independent control status.</p></div></div>
      <div class="toolbar replenishment-filters">
        <select id="monitorInitiator"><option value="">All initiators</option>${data.initiators.map(user => `<option value="${esc(user.id)}">${esc(user.full_name)} · ${esc(user.role)}</option>`).join("")}</select>
        <select id="monitorCenter"><option value="">All business centers</option>${data.business_centers.map(center => `<option value="${esc(center.id)}">${esc(center.name)}</option>`).join("")}</select>
        <input id="monitorStart" type="date" aria-label="Initiation date from">
        <input id="monitorEnd" type="date" aria-label="Initiation date to">
        <select id="monitorStatus"><option value="">All statuses</option>${data.statuses.map(item => `<option>${esc(item)}</option>`).join("")}</select>
        <button class="secondary-btn" id="filterReplenishments">Apply filters</button>
      </div>
      <div class="metrics replenishment-metrics">${metrics.map(([label, value]) => `<div class="metric"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join("")}</div>
      ${table(["Control no.","Initiator","Business center","Initiation date","Amount","Status","Actions"],
        data.replenishments.map(r => `<tr><td><strong>${esc(r.control_number)}</strong><br><span class="muted">${r.management_initiated ? "Management-initiated" : esc((r.initiation_type || "").replaceAll("_", " "))}</span></td><td>${esc(r.initiator_name || "—")}</td><td>${esc(r.business_center)}</td><td>${esc(r.initiation_date || "—")}</td><td>${money(r.requested_amount)}${r.approved_amount ? `<br><span class="muted">Approved ${money(r.approved_amount)}</span>` : ""}${r.received_amount ? `<br><span class="muted">Received ${money(r.received_amount)}</span>` : ""}</td><td><span class="status ${esc(r.status.toLowerCase().replaceAll(" ", "-"))}">${esc(r.status)}</span></td><td>${replenishmentActions(r)}</td></tr>`))}`;
    $("#monitorInitiator", section).value = new URLSearchParams(filters).get("initiator") || "";
    $("#monitorCenter", section).value = new URLSearchParams(filters).get("business_center_id") || "";
    $("#monitorStart", section).value = new URLSearchParams(filters).get("start") || "";
    $("#monitorEnd", section).value = new URLSearchParams(filters).get("end") || "";
    $("#monitorStatus", section).value = new URLSearchParams(filters).get("status") || "";
    $("#filterReplenishments", section).addEventListener("click", async () => {
      const params = new URLSearchParams();
      const values = {
        initiator: $("#monitorInitiator", section).value,
        business_center_id: $("#monitorCenter", section).value,
        start: $("#monitorStart", section).value,
        end: $("#monitorEnd", section).value,
        status: $("#monitorStatus", section).value,
      };
      Object.entries(values).forEach(([key, value]) => { if (value) params.set(key, value); });
      try { await renderReplenishmentMonitoring(content, params.toString()); }
      catch (error) { toast(error.message); }
    });
    bindReplenishmentActions(section);
  }

  async function renderFunds(content) {
    const data = await api("/api/funds");
    content.innerHTML = table(["Fund", "Business center", "Custodian ID", "Authorized", "Available", "Status"],
      data.funds.map((r) => `<tr><td><strong>${esc(r.fund_code)}</strong><br>${esc(r.fund_name)}</td><td>${esc(r.business_center)}</td><td>${esc(r.assigned_cashier_id || "Unassigned")}</td><td>${money(r.authorized_amount)}</td><td>${money(r.current_balance)}</td><td><span class="status approved">${esc(r.status)}</span></td></tr>`));
  }

  async function renderVouchers(content) {
    const data = await api("/api/vouchers");
    content.innerHTML = `
      <div class="toolbar"><input id="voucherSearch" placeholder="Search control number or payee"><select id="voucherFilter"><option value="">All statuses</option>${["Draft","Submitted","Approved","Declined","Released","Voided"].map(s => `<option>${s}</option>`).join("")}</select></div>
      ${table(["Control no.", "Payee", "Particulars", "Requested", "Approved", "Status", "Actions"],
        data.vouchers.map((r) => `<tr class="voucher-row" data-search="${esc((r.control_number + r.payee).toLowerCase())}"><td><strong>${esc(r.control_number)}</strong></td><td>${esc(r.payee)}</td><td>${esc(r.particulars)}</td><td>${money(r.amount_requested)}</td><td>${r.amount_approved ? money(r.amount_approved) : "-"}</td><td><span class="status ${esc(r.status.toLowerCase().replaceAll(" ", "-"))}">${esc(r.status)}</span></td><td>${voucherActions(r)}</td></tr>`))}`;
    $("#voucherSearch").addEventListener("input", (event) => $$(".voucher-row").forEach(row => row.hidden = !row.dataset.search.includes(event.target.value.toLowerCase())));
    $("#voucherFilter").addEventListener("change", async (event) => {
      const response = await api(`/api/vouchers${event.target.value ? `?status=${encodeURIComponent(event.target.value)}` : ""}`);
      await renderVouchersContent(content, response.vouchers);
    });
    bindVoucherActions(content);
  }

  async function renderVouchersContent(content, vouchers) {
    content.innerHTML = table(["Control no.", "Payee", "Particulars", "Requested", "Approved", "Status", "Actions"],
      vouchers.map((r) => `<tr><td><strong>${esc(r.control_number)}</strong></td><td>${esc(r.payee)}</td><td>${esc(r.particulars)}</td><td>${money(r.amount_requested)}</td><td>${r.amount_approved ? money(r.amount_approved) : "-"}</td><td><span class="status ${esc(r.status.toLowerCase().replaceAll(" ", "-"))}">${esc(r.status)}</span></td><td>${voucherActions(r)}</td></tr>`));
    bindVoucherActions(content);
  }

  async function renderApprovals(content) {
    const data = await api("/api/approvals");
    const voucherRows = data.vouchers.map((r) => {
      let action = "";
      if (currentUser.role === "ACCOUNTANT" && r.status === "Submitted") action = `<button class="action-btn" data-approval="review" data-id="${r.id}">Review</button>`;
      if (currentUser.role === "OPERATIONS MANAGER" && r.status === "Pending Approval") action = `<button class="action-btn" data-approval="approve" data-id="${r.id}">Approve</button><button class="action-btn" data-approval="decline" data-id="${r.id}">Decline</button>`;
      return `<tr><td>${esc(r.control_number)}</td><td>${esc(r.payee)}</td><td>${esc(r.particulars)}</td><td>${money(r.amount_requested)}</td><td>${esc(r.status)}</td><td>${action}</td></tr>`;
    });
    const replenishmentRows = data.replenishments.map((r) => {
      return `<tr><td>${esc(r.control_number)}</td><td>${r.management_initiated ? "Management-initiated" : esc(r.initiation_type.replaceAll("_", " "))}</td><td>${money(r.requested_amount)}</td><td>${esc(r.status)}</td><td>${replenishmentActions(r)}</td></tr>`;
    });
    const advanceRows = data.advances.map((r) => `<tr><td>${esc(r.control_number)}</td><td>Cash advance</td><td>${money(r.amount_requested)}</td><td>${esc(r.status)}</td><td>${cashAdvanceActions(r)}</td></tr>`);
    content.innerHTML = `<div class="panel-header"><h2>Voucher, replenishment and advance approvals</h2></div>
      ${table(["Reference","Payee / Type","Particulars / Amount","Requested","Status","Action"], voucherRows)}
      ${table(["Reference","Type","Requested","Status","Action"], replenishmentRows)}
      ${table(["Reference","Type","Requested","Status","Action"], advanceRows)}`;
    bindApprovalActions(content);
    bindReplenishmentActions(content);
    bindAdvanceActions(content);
  }

  function bindApprovalActions(content) {
    $$("[data-approval]", content).forEach((button) => button.addEventListener("click", async () => {
      const id = button.dataset.id;
      const action = button.dataset.approval;
      try {
        if (action === "review") {
          const values = await openActionDialog({ title:"Review voucher", eyebrow:"Voucher review", submitLabel:"Complete review", fields:[{name:"remarks",label:"Review remarks",type:"textarea",span:2,placeholder:"Optional remarks"}] });
          if (!values) return;
          await api(`/api/vouchers/${id}/review`, { method: "POST", body: JSON.stringify({ remarks: values.remarks || "" }) });
        } else if (action === "approve") {
          const values = await openActionDialog({ title:"Approve voucher", eyebrow:"Voucher approval", submitLabel:"Approve", fields:[{name:"amount",label:"Approved amount",type:"number",step:"0.01",min:"0.01",required:true},{name:"remarks",label:"Approval remarks",type:"textarea",span:2,placeholder:"Required if the amount is reduced"}] });
          if (!values) return;
          await api(`/api/vouchers/${id}/approve`, { method: "POST", body: JSON.stringify({ amount_approved: values.amount, remarks: values.remarks || "" }) });
        } else {
          const values = await openActionDialog({ title:"Decline voucher", eyebrow:"Voucher decision", submitLabel:"Decline", fields:[{name:"remarks",label:"Decline reason",type:"textarea",span:2,required:true}] });
          if (!values) return;
          await api(`/api/vouchers/${id}/decline`, { method: "POST", body: JSON.stringify({ remarks: values.remarks }) });
        }
        toast("Approval workflow updated");
        showView("approvals");
      } catch (error) { toast(error.message); }
    }));
  }

  async function renderAdjustments(content) {
    const data = await api("/api/adjustments");
    const rows = data.adjustments.map((r) => {
      const action = currentUser.role === "OPERATIONS MANAGER" && r.status === "Pending Approval"
        ? `<button class="action-btn" data-adjustment-action="approve" data-id="${r.id}">Authorize</button><button class="action-btn" data-adjustment-action="decline" data-id="${r.id}">Decline</button>` : "";
      return `<tr><td>${esc(r.control_number)}</td><td>${esc(r.voucher_number)}</td><td>${money(r.original_amount || r.amount_released || r.amount_requested)}</td><td>${money(r.adjusted_amount)}</td><td>${esc(r.reason)}</td><td>${esc(r.status)}</td><td>${action}</td></tr>`;
    });
    content.innerHTML = table(["Adjustment","Voucher","Original","Proposed","Reason","Status","Action"], rows);
    $$("[data-adjustment-action]", content).forEach((button) => button.addEventListener("click", async () => {
      const approve = button.dataset.adjustmentAction === "approve";
      const values = await openActionDialog({ title:approve?"Authorize adjustment":"Decline adjustment", eyebrow:"Adjustment decision", submitLabel:approve?"Authorize":"Decline", fields:[{name:"remarks",label:approve?"Authorization remarks":"Decline reason",type:"textarea",span:2,required:true}] });
      if (!values) return;
      const path = `/api/adjustments/${button.dataset.id}/${button.dataset.adjustmentAction}`;
      try {
        await api(path, { method: "POST", body: JSON.stringify({ remarks:values.remarks }) });
        toast("Adjustment updated"); showView("adjustments");
      } catch (error) { toast(error.message); }
    }));
  }

  async function renderAdvances(content) {
    const data = await api("/api/cash-advances");
    const rows = data.advances.map((r) => {
      return `<tr><td>${esc(r.control_number)}</td><td>${esc(r.requestor)}</td><td>${esc(r.purpose)}</td><td>${money(r.amount_released || r.amount_requested)}</td><td>${money(r.outstanding_balance)}</td><td>${esc(r.status)}</td><td>${cashAdvanceActions(r)}</td></tr>`;
    });
    content.innerHTML = table(["Control no.","Employee","Purpose","Released / requested","Outstanding","Status","Actions"], rows);
    bindAdvanceActions(content);
  }

  function cashAdvanceActions(advance) {
    if (currentUser.role === "OPERATIONS MANAGER" && advance.status === "Pending Approval") {
      const requestedAmount = esc(advance.amount_requested);
      return `<button class="action-btn" data-advance-action="approve" data-id="${advance.id}" data-amount="${requestedAmount}">Approve</button>
        <button class="action-btn" data-advance-action="adjust" data-id="${advance.id}" data-amount="${requestedAmount}">Adjust</button>
        <button class="action-btn" data-advance-action="decline" data-id="${advance.id}">Decline</button>`;
    }
    if (currentUser.role === "CASHIER" && advance.status === "Approved") {
      return `<button class="action-btn" data-advance-action="release" data-id="${advance.id}">Release</button>`;
    }
    if (currentUser.role === "CASHIER" && ["Released","Pending Liquidation","Partially Liquidated"].includes(advance.status)) {
      const actions = advance.outstanding_balance > 0
        ? `<button class="action-btn" data-advance-action="liquidate" data-id="${advance.id}" data-outstanding="${esc(advance.outstanding_balance)}">Liquidate</button>
          <button class="action-btn" data-advance-action="return" data-id="${advance.id}" data-outstanding="${esc(advance.outstanding_balance)}">Return cash</button>`
        : "";
      return actions;
    }
    return "";
  }

  function bindAdvanceActions(content) {
    $$("[data-advance-action]", content).forEach((button) => button.addEventListener("click", async () => {
      const action = button.dataset.advanceAction, id = button.dataset.id;
      try {
        if (action === "approve") {
          const values = await openActionDialog({
            title:"Approve full cash advance",
            submitLabel:"Approve",
            fields:[{name:"confirm",label:`Approve the full requested amount of ${money(button.dataset.amount)}?`,type:"checkbox",required:true}],
          });
          if (!values) return;
          await api(`/api/cash-advances/${id}/approve`, { method:"POST", body:JSON.stringify({ amount_approved:button.dataset.amount }) });
        } else if (action === "adjust") {
          const values = await openActionDialog({
            title:"Adjust and approve cash advance",
            submitLabel:"Adjust & approve",
            fields:[
              {name:"amount_approved",label:"Adjusted approved amount",type:"number",step:"0.01",min:"0.01",value:button.dataset.amount,required:true},
              {name:"remarks",label:"Reason for amount adjustment",type:"textarea",span:2,required:true},
            ],
          });
          if (!values) return;
          await api(`/api/cash-advances/${id}/approve`, { method:"POST", body:JSON.stringify({ amount_approved:values.amount_approved, remarks:values.remarks, decision:"adjust" }) });
        } else if (action === "decline") {
          const values = await openActionDialog({
            title:"Decline cash advance",
            submitLabel:"Decline request",
            fields:[{name:"remarks",label:"Reason for declining",type:"textarea",span:2,required:true}],
          });
          if (!values) return;
          await api(`/api/cash-advances/${id}/decline`, { method:"POST", body:JSON.stringify({ remarks:values.remarks }) });
        } else if (action === "release") {
          const values=await openActionDialog({title:"Release cash advance",submitLabel:"Release",fields:[{name:"received_by",label:"Cash recipient",required:true}]});
          if(!values)return;
          await api(`/api/cash-advances/${id}/release`, { method: "POST", body: JSON.stringify({ received_by: values.received_by }) });
        } else if (action === "liquidate") {
          const outstanding = button.dataset.outstanding;
          const values=await openActionDialog({title:"Liquidate cash advance",submitLabel:"Submit liquidation",fields:[{name:"expense_amount",label:`Actual expense amount (up to ${money(outstanding)})`,type:"number",step:"0.01",min:"0.01",max:outstanding,required:true},{name:"remarks",label:"Liquidation remarks",type:"textarea",span:2,required:true}]});
          if(!values)return;
          await api(`/api/cash-advances/${id}/liquidations`, { method: "POST", body: JSON.stringify({ expense_amount:values.expense_amount, receipts_submitted: true, remarks:values.remarks }) });
          toast("Submitted for accountant verification");
        } else {
          const values=await openActionDialog({title:"Return unused cash",submitLabel:"Record return",fields:[{name:"amount",label:"Unused cash returned",type:"number",step:"0.01",min:"0.01",required:true}]});
          if(!values)return;
          await api(`/api/cash-advances/${id}/returns`, { method: "POST", body: JSON.stringify({ amount:values.amount }) });
        }
        const messages = {
          approve:"Cash advance approved",
          adjust:"Cash advance adjusted and approved",
          decline:"Cash advance declined",
          release:"Cash advance released",
          liquidate:"Submitted for accountant verification",
          return:"Cash return recorded",
        };
        toast(messages[action] || "Cash advance updated");
        showView($(".nav-item.active")?.dataset.view || "advances");
      } catch (error) { toast(error.message); }
    }));
  }

  function voucherActions(r) {
    const actions = [
      `<a class="action-btn" href="/api/vouchers/${esc(r.id)}/print" target="_blank" rel="noopener">Print voucher</a>`,
    ];
    if (r.status === "Draft" && ["CASHIER","ACCOUNTANT"].includes(currentUser.role)) actions.push(`<button class="action-btn" data-action="submit" data-id="${r.id}">Submit</button>`);
    if (r.status === "Submitted" && currentUser.role === "ACCOUNTANT") actions.push(`<button class="action-btn" data-action="review" data-id="${r.id}">Review</button><button class="action-btn" data-action="return" data-id="${r.id}">Return</button>`);
    if (r.status === "Pending Approval" && currentUser.role === "OPERATIONS MANAGER") actions.push(`<button class="action-btn" data-action="approve" data-id="${r.id}">Approve</button><button class="action-btn" data-action="decline" data-id="${r.id}">Decline</button><button class="action-btn" data-action="return" data-id="${r.id}">Return</button>`);
    if (r.status === "Approved" && currentUser.role === "CASHIER") actions.push(`<button class="action-btn" data-action="release" data-id="${r.id}">Release</button>`);
    if (["Approved","Released","For Adjustment"].includes(r.status) && ["CASHIER","ACCOUNTANT"].includes(currentUser.role)) actions.push(`<button class="action-btn" data-action="adjust" data-id="${r.id}">Adjust</button>`);
    if (["Released","Pending Liquidation"].includes(r.status) && ["CASHIER","ACCOUNTANT"].includes(currentUser.role)) {
      actions.push(`<button class="action-btn" data-action="upload-signed-voucher" data-id="${r.id}">Upload signed voucher</button>`);
      actions.push(`<button class="action-btn" data-action="upload" data-id="${r.id}">Upload other documents</button>`);
    }
    return actions.join(" ");
  }

  function bindVoucherActions(content) {
    $$("[data-action]", content).forEach((button) => button.addEventListener("click", async () => {
      const id = button.dataset.id;
      const action = button.dataset.action;
      if (action === "review") {
        const values=await openActionDialog({title:"Review voucher",submitLabel:"Complete review",fields:[{name:"remarks",label:"Accounting review remarks",type:"textarea",span:2}]});
        if(!values)return;
        try { await api(`/api/vouchers/${id}/review`, { method:"POST", body:JSON.stringify({remarks:values.remarks||""}) }); toast("Voucher reviewed"); showView("approvals"); } catch (e) { toast(e.message); }
      } else if (action === "return") {
        const values=await openActionDialog({title:"Return voucher",submitLabel:"Return",fields:[{name:"remarks",label:"Return reason",type:"textarea",span:2,required:true}]});
        if(!values)return;
        try { await api(`/api/vouchers/${id}/return`, { method:"POST", body:JSON.stringify({remarks:values.remarks}) }); toast("Voucher returned"); showView("approvals"); } catch (e) { toast(e.message); }
      } else if (action === "adjust") {
        const values=await openActionDialog({title:"Request voucher adjustment",submitLabel:"Submit adjustment",fields:[{name:"proposed_amount",label:"Corrected amount",type:"number",step:"0.01",min:"0.01",required:true},{name:"reason",label:"Adjustment reason",type:"textarea",span:2,required:true}]});
        if(!values)return;
        try { await api(`/api/vouchers/${id}/adjustments`, {method:"POST",body:JSON.stringify({proposed_amount:values.proposed_amount,reason:values.reason})}); toast("Adjustment requested"); showView("adjustments"); } catch(e) { toast(e.message); }
      } else if (action === "upload") {
        uploadVoucherFiles(id);
      } else if (action === "upload-signed-voucher") {
        uploadVoucherFiles(id, "Signed Voucher");
      } else if (action === "approve") {
        const values=await openActionDialog({title:"Approve voucher",submitLabel:"Approve",fields:[{name:"amount",label:"Approved amount",type:"number",step:"0.01",min:"0.01",required:true},{name:"remarks",label:"Remarks",type:"textarea",span:2}]});
        if(!values)return;
        try { await api(`/api/vouchers/${id}/approve`, { method:"POST", body:JSON.stringify({amount_approved:values.amount,remarks:values.remarks||""}) }); toast("Voucher approved"); showView("vouchers"); } catch (e) { toast(e.message); }
      } else if (action === "decline") {
        const values=await openActionDialog({title:"Decline voucher",submitLabel:"Decline",fields:[{name:"remarks",label:"Decline remarks",type:"textarea",span:2,required:true}]});
        if(!values)return;
        try { await api(`/api/vouchers/${id}/decline`, { method:"POST", body:JSON.stringify({remarks:values.remarks}) }); toast("Voucher declined"); showView("vouchers"); } catch (e) { toast(e.message); }
      } else if (action === "submit") {
        try { await api(`/api/vouchers/${id}/submit`, {method:"POST",body:"{}"}); toast("Voucher submitted"); showView("vouchers"); } catch(e){toast(e.message);}
      } else if (action === "release") {
        const values=await openActionDialog({title:"Release voucher cash",submitLabel:"Release",fields:[{name:"received_by",label:"Name of cash recipient",required:true}]});
        if(!values)return;
        try { await api(`/api/vouchers/${id}/release`, {method:"POST",body:JSON.stringify({received_by:values.received_by})}); toast("Cash released"); showView("vouchers"); } catch(e){toast(e.message);}
      }
    }));
  }

  async function renderReplenishments(content) {
    const data = await api("/api/replenishments");
    content.innerHTML = `<div class="panel-header"><div><h2>Petty Cash Replenishment Slips</h2><p>Prepare, authorize, receive and validate replenishments using the official company slip.</p></div></div>
      ${table(["Control no. / initiation","Business center / fund","Source particulars","Requested / approved / received","Status","Signatories","Actions"],
      data.replenishments.map(r => `<tr><td><strong>${esc(r.control_number)}</strong><br><span class="muted">${r.management_initiated ? "Management-initiated" : esc((r.initiation_type || "").replaceAll("_", " "))}</span></td><td>${esc(r.business_center)}<br><span class="muted">${esc(r.fund_code)} · ${esc(r.fund_name)}</span></td><td><strong>${esc(r.source_type)}</strong><br>${esc(r.source_particulars)}${r.source_reference ? `<br><span class="muted">${esc(r.source_reference)}${r.source_date ? ` · ${esc(r.source_date)}` : ""}</span>` : ""}</td><td>${money(r.requested_amount)} / ${r.approved_amount ? money(r.approved_amount) : "—"} / ${r.received_amount ? money(r.received_amount) : "—"}</td><td><span class="status ${esc(r.status.toLowerCase().replaceAll(" ", "-"))}">${esc(r.status)}</span>${r.approval_remarks ? `<br><span class="muted">${esc(r.approval_remarks)}</span>` : ""}</td><td><span class="muted">Prepared:</span> ${esc(r.prepared_by_name || "—")}<br><span class="muted">Approved:</span> ${esc(r.approved_by_name || "—")}<br><span class="muted">Received:</span> ${esc(r.received_by_name || "—")}<br><span class="muted">Validated:</span> ${esc(r.validated_by_name || "—")}</td><td>${replenishmentActions(r)}</td></tr>`))}`;
    bindReplenishmentActions(content);
  }

  function replenishmentActions(r) {
    const id = esc(r.id);
    const actions = [`<a class="action-btn" href="/api/replenishments/${id}/slip.pdf" target="_blank" rel="noopener">Official slip</a>`,
      `<button class="action-btn" data-rep-action="history" data-id="${id}">History</button>`];
    const isPreparer = Number(r.prepared_by) === Number(currentUser.id);
    if (isPreparer && ["Draft", "Returned"].includes(r.status)) {
      actions.push(`<button class="action-btn" data-rep-action="upload" data-id="${id}">Supporting documents</button>`);
      actions.push(`<button class="action-btn" data-rep-action="edit" data-id="${id}">Edit slip</button>`);
      if (r.management_initiated && currentUser.role === "OPERATIONS MANAGER") {
        actions.push(`<button class="action-btn" data-rep-action="authorize" data-id="${id}">Authorize</button>`);
      } else if (["CASHIER", "ACCOUNTANT"].includes(currentUser.role)) {
        actions.push(`<button class="action-btn" data-rep-action="submit" data-id="${id}">Submit for approval</button>`);
      }
    }
    if (currentUser.role === "OPERATIONS MANAGER" && r.status === "Submitted" && !r.management_initiated && !isPreparer) {
      actions.push(`<button class="action-btn" data-rep-action="approve" data-id="${id}">Approve</button>`);
      actions.push(`<button class="action-btn" data-rep-action="request-documents" data-id="${id}">Request documents</button>`);
      actions.push(`<button class="action-btn" data-rep-action="return" data-id="${id}">Return</button>`);
      actions.push(`<button class="action-btn" data-rep-action="decline" data-id="${id}">Decline</button>`);
    }
    if (currentUser.role === "CASHIER" && r.status === "Approved") {
      actions.push(`<button class="action-btn" data-rep-action="receive" data-id="${id}">Record receipt</button>`);
    }
    if (currentUser.role === "ACCOUNTANT" && r.status === "Pending Validation" &&
        Number(r.initiated_by) !== Number(currentUser.id)) {
      actions.push(`<button class="action-btn" data-rep-action="validate" data-id="${id}">Validate &amp; post</button>`);
    }
    return actions.join(" ");
  }

  function bindReplenishmentActions(content) {
    $$("[data-rep-action]",content).forEach(button => button.addEventListener("click", async () => {
      const id=button.dataset.id, action=button.dataset.repAction;
      try {
        if (action === "history") {
          const result = await api(`/api/replenishments/${id}/history`);
          const history = result.history.map(item => `${item.created_at} — ${item.action} — ${item.actor_name} (${item.actor_role})${item.remarks ? `\n${item.remarks}` : ""}`).join("\n\n") || "No history recorded.";
          await openActionDialog({title:"Replenishment audit history",eyebrow:"Complete approval trail",submitLabel:"Close",fields:[{name:"history",label:"Recorded actions",type:"textarea",span:2,value:history,readonly:true}]});
          return;
        }
        if (action === "upload") {
          const values = await openActionDialog({title:"Upload supporting documents",eyebrow:"Required before submission or authorization",submitLabel:"Upload documents",fields:[{name:"files",label:"Supporting documents (PDF, JPG or PNG)",type:"file",accept:".pdf,.jpg,.jpeg,.png",multiple:true,required:true,span:2}]});
          if (!values) return;
          const form = new FormData();
          values.files.filter(file => file && file.name).forEach(file => form.append("files", file));
          await api(`/api/replenishments/${id}/documents`,{method:"POST",body:form});
          toast("Supporting documents uploaded");
        } else if (action === "edit") {
          const result = await replenishmentForm(id);
          if (!result) return;
          await api(`/api/replenishments/${id}`,{method:"PUT",body:JSON.stringify(result)});
          toast("Replenishment slip updated");
        } else if (action === "submit") {
          await api(`/api/replenishments/${id}/submit`,{method:"POST",body:"{}"});
          toast("Replenishment submitted for Operations Manager approval");
        } else if (action === "approve" || action === "authorize") {
          const data = await api("/api/replenishments");
          const row = data.replenishments.find(item => String(item.id) === id);
          const values = await openActionDialog({title:action === "authorize" ? "Authorize management-initiated slip" : "Approve replenishment",eyebrow:action === "authorize" ? "Prepared and authorized by Operations Manager" : "Operations Manager approval",submitLabel:action === "authorize" ? "Authorize" : "Approve",fields:[{name:"approved_amount",label:"Approved amount",type:"number",step:"0.01",min:"0.01",value:row?.approved_amount || row?.requested_amount,required:true},{name:"remarks",label:"Approval remarks (required for reduced amount)",type:"textarea",span:2,value:row?.approval_remarks || ""}]});
          if (!values) return;
          await api(`/api/replenishments/${id}/${action === "authorize" ? "authorize" : "approve"}`,{method:"POST",body:JSON.stringify(values)});
          toast(action === "authorize" ? "Management-initiated replenishment authorized" : "Replenishment approved");
        } else if (["decline","return","request-documents"].includes(action)) {
          const title = action === "decline" ? "Decline replenishment" : action === "return" ? "Return for correction" : "Request additional documents";
          const values = await openActionDialog({title,submitLabel:action === "decline" ? "Decline" : action === "return" ? "Return slip" : "Request documents",fields:[{name:"remarks",label:action === "decline" ? "Decline reason" : action === "return" ? "Correction required" : "Additional documents required",type:"textarea",span:2,required:true}]});
          if (!values) return;
          const endpoint = action === "request-documents" ? "request-documents" : action;
          await api(`/api/replenishments/${id}/${endpoint}`,{method:"POST",body:JSON.stringify(values)});
          toast(action === "decline" ? "Replenishment declined" : action === "return" ? "Replenishment returned for correction" : "Additional documents requested");
        } else if (action === "receive") {
          const values = await openActionDialog({title:"Record actual replenishment receipt",eyebrow:"Cashier confirmation",submitLabel:"Record receipt",fields:[{name:"received_amount",label:"Actual amount received",type:"number",step:"0.01",min:"0.01",required:true},{name:"payment_reference",label:"Payment reference",placeholder:"Optional"}]});
          if (!values) return;
          await api(`/api/replenishments/${id}/receive`,{method:"POST",body:JSON.stringify(values)});
          toast("Actual receipt recorded; awaiting independent accounting validation");
        } else if (action === "validate") {
          const values = await openActionDialog({title:"Check and validate replenishment",eyebrow:"Independent Accountant control",submitLabel:"Validate and post",fields:[{name:"source_verified",label:"Source particulars and classification match supporting records",type:"checkbox",required:true,span:2},{name:"receipt_verified",label:"Cashier-confirmed actual receipt is correct",type:"checkbox",required:true,span:2},{name:"documents_verified",label:"Supporting documents have been checked",type:"checkbox",required:true,span:2},{name:"remarks",label:"Validation remarks",type:"textarea",span:2}]});
          if (!values) return;
          await api(`/api/replenishments/${id}/validate`,{method:"POST",body:JSON.stringify({checks:{source_verified:values.source_verified,receipt_verified:values.receipt_verified,documents_verified:values.documents_verified},remarks:values.remarks||""})});
          toast("Replenishment validated and posted to the petty cash ledger");
        }
        showView("replenishments");
      } catch(e){toast(e.message);}
    }));
  }

  async function renderLiquidations(content) {
    const data=await api("/api/liquidations");
    const rows=data.liquidations.map(r=>`<tr><td><strong>${esc(r.control_number)}</strong></td><td>${esc(r.fund_id)}</td><td>${esc(r.liquidation_date)}</td><td>${money(r.ending_balance)}</td><td>${money(r.actual_cash_count)}</td><td>${money(r.cash_variance)}</td><td><span class="status ${esc(r.status.toLowerCase())}">${esc(r.status)}</span></td><td><a href="/api/reports/liquidations/${r.id}.pdf" target="_blank" rel="noopener">Print</a>${currentUser.role==="OPERATIONS MANAGER"&&r.status==="Draft"?` <button class="action-btn" data-validate-liquidation="${r.id}">Validate</button>`:""}</td></tr>`);
    content.innerHTML=table(["Control no.","Fund","Date","Ending balance","Actual count","Variance","Status","Actions"],rows);
    $$("[data-validate-liquidation]",content).forEach(button=>button.addEventListener("click",async()=>{try{await api(`/api/liquidations/${button.dataset.validateLiquidation}/validate`,{method:"POST",body:"{}"});toast("Liquidation validated");showView("liquidations");}catch(e){toast(e.message);}}));
  }

  async function renderReconciliation(content) {
    const data = await api("/api/reconciliations");
    content.innerHTML = table(["Control no.","Fund","Period","Book balance","Physical cash","Shortage","Overage","Status"],
      data.reconciliations.map(r=>`<tr><td>${esc(r.control_number)}</td><td>${esc(r.fund_id)}</td><td>${esc(r.period_start)} to ${esc(r.period_end)}</td><td>${money(r.ending_book_balance)}</td><td>${money(r.actual_cash)}</td><td>${money(r.shortage)}</td><td>${money(r.overage)}</td><td>${esc(r.status)}</td></tr>`));
  }

  async function renderRepository(content) {
    const data = await api("/api/documents");
    const groups = new Map();
    data.documents.forEach((doc) => {
      const key = doc.control_number || "Unassigned";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(doc);
    });
    const rows = [...groups.entries()].map(([pcv, docs]) => `<tr><td><strong>${esc(pcv)}</strong></td><td>${esc(pcv === "Unassigned" ? "N/A" : `PCV/${String(new Date().getFullYear())}/${pcv}`)}</td><td>${docs.length}</td><td>${docs.map(d=>esc(d.category)).join(", ")}</td><td>${docs.map(d=>`<a href="/api/documents/${d.id}/download" target="_blank" rel="noopener">${esc(d.original_name)}</a>`).join("<br>")}</td></tr>`);
    content.innerHTML = table(["PCV folder","Repository path","Documents","Categories","Files"],rows);
  }

  async function renderLedger(content) {
    const data=await api("/api/ledger");
    const latestByFund = new Map();
    data.entries.forEach((row) => {
      if (!latestByFund.has(row.fund_id) || row.id > latestByFund.get(row.fund_id)) latestByFund.set(row.fund_id, row.id);
    });
    const canReverse = currentUser.role === "OPERATIONS MANAGER" && currentPermissions.includes("ledger.reverse");
    content.innerHTML=table(["Date","Type","Reference","Cash in","Cash out","Balance","Actions"],data.entries.map(r=>`<tr><td>${esc(r.transaction_date)}</td><td>${esc(r.transaction_type)}</td><td>${esc(r.reference_number||"-")}</td><td>${money(r.debit)}</td><td>${money(r.credit)}</td><td><strong>${money(r.balance_after)}</strong></td><td>${canReverse && latestByFund.get(r.fund_id)===r.id && !["Opening Balance","Ledger Reversal"].includes(r.transaction_type)?`<button class="action-btn" data-ledger-reverse="${r.id}">Reverse</button>`:"-"}</td></tr>`));
    $$("[data-ledger-reverse]",content).forEach(button=>button.addEventListener("click",async()=>{
      const values=await openActionDialog({title:"Reverse ledger entry",eyebrow:"Financial control",submitLabel:"Reverse entry",fields:[{name:"reason",label:"Reason for reversal",type:"textarea",span:2,required:true}]});
      if(!values)return;
      try{await api(`/api/ledger/${button.dataset.ledgerReverse}/reverse`,{method:"POST",body:JSON.stringify({reason:values.reason})});toast("Ledger entry reversed");showView("ledger");}catch(e){toast(e.message);}
    }));
  }

  async function renderDocuments(content) {
    const data=await api("/api/documents");
    content.innerHTML=table(["File","Voucher","Category","Uploaded","Verification","Actions"],data.documents.map(r=>`<tr><td>${esc(r.original_name)}</td><td>${esc(r.control_number||"System")}</td><td>${esc(r.category)}</td><td>${esc(r.created_at)}</td><td>${esc(r.verification_status)}</td><td><a href="/api/documents/${r.id}/download" target="_blank" rel="noopener">Preview/download</a>${currentUser.role==="ACCOUNTANT"&&r.verification_status!=="Verified"?` <button class="action-btn" data-doc-verify="${r.id}">Verify</button>`:""}</td></tr>`));
    $$("[data-doc-verify]",content).forEach(button=>button.addEventListener("click",async()=>{
      const values=await openActionDialog({title:"Verify document",eyebrow:"Document control",submitLabel:"Save verification",fields:[
        {name:"voucher_number",label:"PCV number matches",type:"checkbox",value:true},{name:"payee",label:"Payee matches",type:"checkbox",value:true},
        {name:"amount",label:"Amount matches",type:"checkbox",value:true},{name:"signatures",label:"Required signatures are present",type:"checkbox",value:true},
        {name:"readability",label:"Document is readable",type:"checkbox",value:true},{name:"receipt",label:"Supporting receipts are available",type:"checkbox",value:true},
        {name:"remarks",label:"Verification remarks",type:"textarea",span:2,placeholder:"Required if any check fails"}
      ]});
      if(!values)return;
      const checks={voucher_number:values.voucher_number,payee:values.payee,amount:values.amount,signatures:values.signatures,readability:values.readability,receipt:values.receipt};
      const remarks=values.remarks||"";
      const status=Object.values(checks).every(Boolean)?"Verified":"Rejected Document";
      try{await api(`/api/documents/${button.dataset.docVerify}/verify`,{method:"POST",body:JSON.stringify({status,checks,remarks})});toast(`Document ${status.toLowerCase()}`);showView("documents");}catch(e){toast(e.message);}
    }));
  }

  async function renderReports(content) {
    const reportTypes = ["daily_liquidation","monthly_liquidation","voucher_register","replenishment_register","cash_ledger","expense_summary","expense_classification","outstanding_advances","unliquidated_advances","cash_variance","adjustments","overrides","missing_documents","signed_verification","approval_history","user_activity","fund_utilization"];
    const [fundsData, categoryData] = await Promise.all([api("/api/funds"),api("/api/categories")]);
    const centers = [...new Map(fundsData.funds.map(f=>[f.business_center_id,{id:f.business_center_id,name:f.business_center}])).values()];
    content.innerHTML=`<div class="toolbar"><select id="reportType">${reportTypes.map(r=>`<option value="${r}">${esc(r.replaceAll("_"," "))}</option>`).join("")}</select><input id="reportStart" type="date"><input id="reportEnd" type="date"><select id="reportCenter"><option value="">All business centers</option>${centers.map(c=>`<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select><select id="reportFund"><option value="">All funds</option>${fundsData.funds.map(f=>`<option value="${f.id}">${esc(f.fund_code)}</option>`).join("")}</select><input id="reportPayee" placeholder="Payee"><select id="reportCategory"><option value="">All categories</option>${categoryData.categories.map(c=>`<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select><input id="reportStatus" placeholder="Status"><button class="primary-btn" id="downloadExcel">Excel</button><button class="secondary-btn" id="downloadPdf">PDF</button></div><div id="reportPreview"></div>`;
    async function download(format){const params=new URLSearchParams();for(const key of ["Start","End","Center","Fund","Payee","Category","Status"]){const el=$(`#report${key}`);if(el.value)params.set(({Start:"start",End:"end",Center:"business_center",Fund:"fund",Payee:"payee",Category:"category",Status:"status"})[key],el.value);}window.open(`/api/reports/${$("#reportType").value}.${format}?${params}`,"_blank","noopener");}
    $("#downloadExcel").addEventListener("click",()=>download("xlsx"));
    $("#downloadPdf").addEventListener("click",()=>download("pdf"));
  }

  async function renderUsers(content) {
    const data=await api("/api/users");
    if (!Array.isArray(data.users)) throw new Error("User list response is incomplete");
    content.innerHTML=table(["Name","Email","Role","Status","Actions"],data.users.map(r=>`<tr><td>${esc(r.full_name)}</td><td>${esc(r.email)}</td><td>${esc(r.role)}</td><td>${r.active?"Active":"Inactive"}</td><td><button class="action-btn" data-user-role="${esc(r.id)}">Change role</button><button class="action-btn" data-user-active="${esc(r.id)}" data-active="${r.active?1:0}">${r.active?"Deactivate":"Activate"}</button></td></tr>`));
    $$("[data-user-role]",content).forEach(button=>button.addEventListener("click",async()=>{const values=await openActionDialog({title:"Change user role",submitLabel:"Update role",fields:[{name:"role",label:"Role",type:"select",required:true,options:["OPERATIONS MANAGER","ACCOUNTANT","CASHIER"].map(role=>({value:role,label:role}))}]});if(!values)return;try{await api(`/api/users/${button.dataset.userRole}/role`,{method:"PATCH",body:JSON.stringify({role:values.role})});showView("users");}catch(e){toast(e.message);}}));
    $$("[data-user-active]",content).forEach(button=>button.addEventListener("click",async()=>{try{await api(`/api/users/${button.dataset.userActive}/active`,{method:"PATCH",body:JSON.stringify({active:button.dataset.active!=="1"})});showView("users");}catch(e){toast(e.message);}}));
  }

  async function renderAudit(content) {
    const data=await api("/api/audit");
    const headers=["Date","Actor","Activity","Details","IP"];
    const rowsFor=(entries)=>entries.map(r=>{
      const timestamp = new Date(r.created_at);
      const date = Number.isNaN(timestamp.getTime()) ? r.created_at : timestamp.toLocaleString();
      return `<tr><td>${esc(date)}</td><td>${esc(r.actor_name||"System")}</td><td>${esc(r.activity)}</td><td>${esc(r.details)}</td><td>${esc(r.ip_address||"-")}</td></tr>`;
    });
    const section=(title,entries)=>`<section class="panel"><div class="panel-header"><h2>${esc(title)}</h2></div>${tableMarkup(headers,rowsFor(entries))}</section>`;
    content.innerHTML=section("Sign-in and sign-out activity",data.entries.filter(r=>r.activity_group==="authentication"))
      +section("System transactions",data.entries.filter(r=>r.activity_group==="transaction"));
  }

  async function renderOverrides(content) {
    const data = await api("/api/overrides");
    content.innerHTML=table(["Control no.","Transaction","Type","Reason","Requested by","Status","Actions"],
      data.overrides.map(r=>`<tr><td>${esc(r.control_number)}</td><td>${esc(r.transaction_type)} #${esc(r.transaction_id)}</td><td>${esc(r.override_type)}</td><td>${esc(r.reason)}</td><td>${esc(r.requested_by)}</td><td>${esc(r.status)}</td><td>${currentUser.role==="OPERATIONS MANAGER"&&r.status==="Pending Approval"?`<button class="action-btn" data-override-auth="${r.id}">Authorize</button>`:""}</td></tr>`));
    $$("[data-override-auth]",content).forEach(button=>button.addEventListener("click",async()=>{const values=await openActionDialog({title:"Authorize override",eyebrow:"Override approval",submitLabel:"Authorize",fields:[{name:"remarks",label:"Authorization justification",type:"textarea",span:2,required:true}]});if(!values)return;try{await api(`/api/overrides/${button.dataset.overrideAuth}/authorize`,{method:"POST",body:JSON.stringify({remarks:values.remarks})});toast("Override authorized");showView("overrides");}catch(e){toast(e.message);}}));
  }

  async function renderSettings(content) {
    const data = await api("/api/settings");
    const permissionData = await api("/api/roles/permissions");
    const section = (title, description, headers, rows, action = "") => `
      <section class="panel settings-panel">
        <div class="panel-header settings-header"><div><h2>${esc(title)}</h2><p>${esc(description)}</p></div>${action}</div>
        ${tableMarkup(headers, rows)}
      </section>`;
    content.innerHTML = `
      ${section(
        "Business centers",
        "Locations associated with petty cash funds.",
        ["Code", "Name", "Status"],
        data.business_centers.map(row => `<tr><td><strong>${esc(row.code)}</strong></td><td>${esc(row.name)}</td><td><span class="status ${row.active ? "approved" : "voided"}">${row.active ? "Active" : "Inactive"}</span></td></tr>`),
        '<button type="button" class="secondary-btn" id="addBusinessCenterSettingsBtn">Add business center</button>',
      )}
      ${section(
        "Expense categories",
        "Categories available when preparing vouchers.",
        ["Category", "Status"],
        data.categories.map(row => `<tr><td>${esc(row.name)}</td><td><span class="status ${row.active ? "approved" : "voided"}">${row.active ? "Active" : "Inactive"}</span></td></tr>`),
        '<button type="button" class="secondary-btn" id="addExpenseCategorySettingsBtn">Add expense category</button>',
      )}
      ${section(
        "Role permissions",
        "Access each role has across the system.",
        ["Role", "Permissions"],
        Object.entries(permissionData.assignments).map(([role, permissions]) =>
          `<tr><td class="role-name">${esc(role)}</td><td><div class="permission-list">${permissions.map(permission => `<span class="permission-chip">${esc(permission)}</span>`).join("")}</div></td></tr>`,
        ),
      )}`;
    $("#addBusinessCenterSettingsBtn", content)?.addEventListener("click", () => addBusinessCenter(null, true));
    $("#addExpenseCategorySettingsBtn", content)?.addEventListener("click", () => addExpenseCategory(null, true));
  }

  async function addExpenseCategory(select, refreshSettings = false) {
    const values = await openActionDialog({
      title: "Add expense category",
      eyebrow: "Expense category",
      submitLabel: "Create category",
      fields: [{name: "name", label: "Category name", required: true}],
    });
    if (!values) return;
    try {
      const result = await api("/api/categories", {
        method: "POST",
        body: JSON.stringify(values),
      });
      const category = result.category;
      if (select) {
        const option = document.createElement("option");
        option.value = String(category.id);
        option.textContent = category.name;
        select.append(option);
        select.value = option.value;
      }
      toast(`Expense category ${category.name} created`);
      if (refreshSettings) showView("settings");
    } catch (error) {
      toast(error.message);
    }
  }

  async function addBusinessCenter(select, refreshSettings = false) {
    const values = await openActionDialog({
      title: "Add business center",
      eyebrow: "Business center",
      submitLabel: "Create business center",
      fields: [
        {name: "code", label: "Center code", required: true},
        {name: "name", label: "Center name", required: true},
      ],
    });
    if (!values) return;
    try {
      const result = await api("/api/business-centers", {
        method: "POST",
        body: JSON.stringify(values),
      });
      const center = result.business_center;
      if (select) {
        const option = document.createElement("option");
        option.value = String(center.id);
        option.textContent = center.name;
        select.append(option);
        select.value = option.value;
      }
      toast(`Business center ${center.name} created`);
      if (refreshSettings) showView("settings");
    } catch (error) {
      toast(error.message);
    }
  }

  async function pickFund() {
    const data = await api("/api/funds");
    const values = await openActionDialog({
      title:"Select petty cash fund", eyebrow:"Fund selection", submitLabel:"Continue",
      fields:[{name:"fund_id",label:"Petty cash fund",type:"select",required:true,options:data.funds.map(f=>({value:String(f.id),label:`${f.fund_code} - ${f.fund_name}`}))}]
    });
    return values ? Number(values.fund_id) : null;
  }

  async function prepareReplenishment() {
    try {
      const values = await replenishmentForm();
      if (!values) return;
      const result = await api("/api/replenishments", { method:"POST", body:JSON.stringify(values) });
      toast(`Draft slip ${result.replenishment.control_number} created. Upload supporting documents before submitting or authorizing.`);
      showView("replenishments");
    } catch (error) { toast(error.message); }
  }

  async function replenishmentForm(id = null) {
    const fundData = await api("/api/funds");
    const replenishmentData = id ? await api("/api/replenishments") : null;
    const row = replenishmentData?.replenishments.find(item => String(item.id) === String(id));
    if (id && !row) throw new Error("Replenishment slip not found");
    const values = await openActionDialog({
      title: id ? "Edit replenishment slip" : "Create replenishment slip",
      eyebrow: currentUser.role === "OPERATIONS MANAGER" ? "Management-initiated workflow" : "Cashier / Accountant initiation",
      submitLabel: id ? "Save draft" : "Create draft slip",
      fields: [
        {name:"fund_id",label:"Petty cash fund",type:"select",required:true,value:String(row?.fund_id || ""),options:fundData.funds.map(fund=>({value:String(fund.id),label:`${fund.fund_code} — ${fund.fund_name}`}))},
        {name:"requested_amount",label:"Amount requested",type:"number",step:"0.01",min:"0.01",value:row?.requested_amount || "",required:true},
        {name:"source_type",label:"Source classification",type:"select",required:true,value:row?.source_type || "",options:[{value:"",label:"Select a source"},{value:"CHECK",label:"CHECK"},{value:"FORECOURT",label:"FORECOURT"},{value:"C-STORE",label:"C-STORE"},{value:"OTHERS",label:"OTHERS"}]},
        {name:"source_particulars",label:"Source particulars",type:"textarea",span:2,value:row?.source_particulars || "",placeholder:"Describe the source or supporting transaction",required:true},
        {name:"source_reference",label:"Check number / adjustment slip number",value:row?.source_reference || "",placeholder:"Required for CHECK, FORECOURT and C-STORE"},
        {name:"source_date",label:"Source date",type:"date",value:row?.source_date || ""},
      ],
    });
    if (!values) return null;
    values.fund_id = Number(values.fund_id);
    if (id) values.requested_amount = String(values.requested_amount);
    return values;
  }

  async function prepareAdvance() {
    try {
      const fund_id = await pickFund();
      if (!fund_id) return;
      const values=await openActionDialog({title:"Create cash advance",eyebrow:"Cash advance",submitLabel:"Submit",fields:[{name:"requestor",label:"Employee / requestor",required:true},{name:"department",label:"Department",required:true},{name:"purpose",label:"Business purpose",type:"textarea",span:2,required:true},{name:"amount_requested",label:"Amount requested",type:"number",step:"0.01",min:"0.01",required:true},{name:"due_date",label:"Expected liquidation date",type:"date"}]});
      if(!values)return;
      await api("/api/cash-advances", { method:"POST", body:JSON.stringify({fund_id,requestor:values.requestor,department:values.department,purpose:values.purpose,amount_requested:values.amount_requested,due_date:values.due_date||""}) });
      toast("Cash advance submitted for approval"); showView("advances");
    } catch (error) { toast(error.message); }
  }

  async function prepareLiquidation() {
    try {
      const fund_id = await pickFund();
      if (!fund_id) return;
      const today=new Date().toISOString().slice(0,10);
      const values=await openActionDialog({title:"Prepare liquidation",eyebrow:"Cash liquidation",submitLabel:"Prepare",fields:[{name:"period_start",label:"Period start",type:"date",value:today,required:true},{name:"period_end",label:"Period end",type:"date",value:today,required:true},{name:"actual_cash_count",label:"Actual physical cash count",type:"number",step:"0.01",min:"0",required:true},{name:"variance_explanation",label:"Variance explanation",type:"textarea",span:2,placeholder:"Leave blank if balanced"}]});
      if(!values)return;
      const result = await api("/api/liquidations", { method:"POST", body:JSON.stringify({fund_id,period_start:values.period_start,period_end:values.period_end,actual_cash_count:values.actual_cash_count,variance_explanation:values.variance_explanation||""}) });
      toast(`Liquidation ${result.liquidation.control_number} prepared`); showView("liquidations");
    } catch (error) { toast(error.message); }
  }

  async function prepareReconciliation() {
    try {
      const fund_id = await pickFund();
      if (!fund_id) return;
      const values=await openActionDialog({title:"Create cash reconciliation",eyebrow:"Cash reconciliation",submitLabel:"Create",fields:[{name:"period_start",label:"Period start",type:"date",required:true},{name:"period_end",label:"Period end",type:"date",required:true},{name:"actual_cash_count",label:"Actual physical cash count",type:"number",step:"0.01",min:"0",required:true},{name:"accounting_policy",label:"Accounting policy",type:"select",options:[{value:"imprest",label:"Imprest"},{value:"cash_on_hand",label:"Cash on hand"}]},{name:"variance_explanation",label:"Variance explanation",type:"textarea",span:2}]});
      if(!values)return;
      const result = await api("/api/reconciliations", {method:"POST",body:JSON.stringify({fund_id,period_start:values.period_start,period_end:values.period_end,actual_cash_count:values.actual_cash_count,accounting_policy:values.accounting_policy,variance_explanation:values.variance_explanation||""})});
      toast(`Reconciliation ${result.reconciliation.control_number} created`); showView("reconciliation");
    } catch (error) { toast(error.message); }
  }

  async function prepareAdjustment() {
    const values=await openActionDialog({title:"Request fund adjustment",eyebrow:"Voucher adjustment",submitLabel:"Submit",fields:[{name:"voucher_id",label:"Voucher database ID",type:"number",min:"1",required:true},{name:"proposed_amount",label:"Corrected amount",type:"number",step:"0.01",min:"0.01",required:true},{name:"reason",label:"Adjustment reason",type:"textarea",span:2,required:true}]});
    if(!values)return;
    try {
      await api(`/api/vouchers/${values.voucher_id}/adjustments`,{method:"POST",body:JSON.stringify({proposed_amount:values.proposed_amount,reason:values.reason})});
      toast("Adjustment submitted for approval"); showView("adjustments");
    } catch (error) { toast(error.message); }
  }

  async function prepareOverride() {
    const values=await openActionDialog({title:"Request override",eyebrow:"Override management",submitLabel:"Submit request",fields:[{name:"transaction_type",label:"Transaction type",type:"select",required:true,options:["cash_voucher","cash_advance","fund_adjustment"].map(value=>({value,label:value.replaceAll("_"," ") }))},{name:"transaction_id",label:"Transaction database ID",type:"number",min:"1",required:true},{name:"override_type",label:"Override type",required:true},{name:"original_value",label:"Original value"},{name:"proposed_value",label:"Proposed value"},{name:"reason",label:"Justification",type:"textarea",span:2,required:true}]});
    if(!values)return;
    try {
      await api("/api/overrides",{method:"POST",body:JSON.stringify({transaction_type:values.transaction_type,transaction_id:values.transaction_id,override_type:values.override_type,original_value:values.original_value||"",proposed_value:values.proposed_value||"",reason:values.reason})});
      toast("Override request submitted"); showView("overrides");
    } catch (error) { toast(error.message); }
  }

  async function prepareUser() {
    const values=await openActionDialog({title:"Add system user",eyebrow:"User management",submitLabel:"Create user",fields:[{name:"full_name",label:"Full name",required:true},{name:"email",label:"Email address",type:"email",required:true},{name:"password",label:"Temporary password",type:"password",placeholder:"Minimum 8 characters",required:true},{name:"role",label:"Role",type:"select",required:true,options:["OPERATIONS MANAGER","ACCOUNTANT","CASHIER"].map(role=>({value:role,label:role}))}]});
    if(!values)return;
    try {
      await api("/api/users",{method:"POST",body:JSON.stringify(values)});
      toast("User created"); showView("users");
    } catch (error) { toast(error.message); }
  }

  async function prepareFund() {
    try {
      const [settings, users] = await Promise.all([api("/api/settings"), api("/api/users")]);
      $("#fundForm").reset();
      $("#addBusinessCenterBtn").hidden = currentUser.role !== "OPERATIONS MANAGER";
      $("#fundBusinessCenter").innerHTML = settings.business_centers
        .map(center => `<option value="${esc(center.id)}">${esc(center.name)}</option>`)
        .join("");
      $("#fundCashier").innerHTML = `<option value="">No cashier assigned</option>` +
        users.users
          .filter(user => user.role === "CASHIER")
          .map(user => `<option value="${esc(user.id)}">${esc(user.full_name)}</option>`)
          .join("");
      $("#fundDialog").showModal();
      $("#fundCode").focus();
    } catch (error) { toast(error.message); }
  }

  function closeFundDialog() {
    $("#fundDialog").close();
  }

  async function submitFund(form) {
    const data = Object.fromEntries(new FormData(form));
    data.business_center_id = Number(data.business_center_id);
    data.authorized_amount = String(data.authorized_amount);
    data.assigned_cashier_id = data.assigned_cashier_id ? Number(data.assigned_cashier_id) : null;
    const submitButton = $("#saveFundBtn");
    submitButton.disabled = true;
    submitButton.textContent = "Creating…";
    try {
      await api("/api/funds", {method:"POST", body:JSON.stringify(data)});
      $("#fundDialog").close();
      toast("Fund created with opening ledger entry");
      showView("funds");
    } catch (error) {
      toast(error.message);
    } finally {
      submitButton.disabled = false;
      submitButton.textContent = "Create fund";
    }
  }

  function uploadVoucherFiles(voucherId, fixedCategory = null) {
    const input = document.createElement("input");
    input.type = "file";
    input.multiple = true;
    input.accept = ".pdf,.jpg,.jpeg,.png";
    input.addEventListener("change", async () => {
      if (!input.files.length) return;
      let category = fixedCategory;
      if (!category) {
        const categories=["Signed Voucher","Official Receipt","Sales Invoice","Delivery Receipt","Supporting Documents","Adjustment Documents","Other Attachments"];
        const values=await openActionDialog({title:"Upload voucher document",eyebrow:"Select the correct document category",submitLabel:"Upload",fields:[{name:"category",label:"Document category",type:"select",required:true,options:categories.map(item=>({value:item,label:item}))}]});
        if(!values)return;
        category=values.category;
      }
      const body = new FormData();
      body.append("category", category);
      [...input.files].forEach(file => body.append("files", file));
      try {
        await api(`/api/vouchers/${voucherId}/documents`,{method:"POST",body});
        toast("Documents uploaded"); showView("documents");
      } catch (error) { toast(error.message); }
    });
    input.click();
  }

  async function openVoucherDialog() {
    const [fundData, categoryData] = await Promise.all([api("/api/funds"), api("/api/categories")]);
    $("#fundSelect").innerHTML=fundData.funds.map(r=>`<option value="${esc(r.id)}">${esc(r.fund_code)} - ${esc(r.fund_name)}</option>`).join("");
    $("#categorySelect").innerHTML=categoryData.categories.map(r=>`<option value="${esc(r.id)}">${esc(r.name)}</option>`).join("");
    $("#addExpenseCategoryBtn").hidden = currentUser.role !== "OPERATIONS MANAGER";
    $("#transactionDate").value=new Date().toISOString().slice(0,10);
    const dialog=$("#voucherDialog");
    dialog.showModal();
    const form=$("#voucherForm");
    form.onsubmit=(event)=>{
      event.preventDefault();
      submitVoucher(new FormData(form));
    };
  }

  async function submitVoucher(form) {
    const data=Object.fromEntries(form.entries());
    data.fund_id=Number(data.fund_id); data.category_id=Number(data.category_id);
    try {
      await api("/api/vouchers",{method:"POST",body:JSON.stringify(data)});
      $("#voucherDialog").close(); toast("Voucher created"); showView("vouchers");
    } catch(e){toast(e.message);}
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    init().catch((error) => {
      const loginError = $("#loginError");
      if (loginError) loginError.textContent = error.message;
      else if ($("#content")) {
        $("#content").innerHTML = `<div class="panel"><div class="empty">${esc(error.message)}</div></div>`;
      }
    });
  });
})();
