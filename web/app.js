const state = { rules: [], records: [], settings: {}, page: 1, pending: new Set() };
const pageSize = 20;
let settingsDirty = false;
let requestId = 0;
let toastTimer;
const $ = (selector) => document.querySelector(selector);
const esc = (value = "") =>
  String(value).replace(
    /[&<>'"]/g,
    (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[char],
  );

async function api(path, method = "GET", body) {
  const response = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}
function toast(message) {
  const node = $("#toast");
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove("show"), 3800);
}

function navigate() {
  const hash = location.hash.slice(1);
  const view = ["dashboard", "rules", "records", "settings"].includes(hash) ? hash : "dashboard";
  document.querySelectorAll(".view").forEach((n) => n.classList.toggle("active", n.id === view));
  document
    .querySelectorAll(".nav-link")
    .forEach((n) => n.classList.toggle("active", n.dataset.view === view));
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", navigate);
navigate();

function formatPrice(value) {
  return `¥${Number(value).toLocaleString("zh-CN", { maximumFractionDigits: 2 })}`;
}

function sourceName(mode) {
  return mode === "xianyu" ? "真实闲鱼" : "本地演示";
}

function render() {
  const { rules, records, settings, browser } = state;
  $("#rule-count").textContent = rules.length;
  $("#stat-enabled").textContent = rules.filter((r) => r.enabled).length;
  const today = new Date().toLocaleDateString("sv-SE");
  const activeRecords = records.filter((r) => r.source_mode === settings.source_mode);
  $("#today-source").textContent = sourceName(settings.source_mode);
  $("#dashboard-mode").textContent =
    settings.source_mode === "demo"
      ? "当前为本地演示，切换到闲鱼浏览器会话后才会自动检查真实商品。"
      : browser.ready
        ? "闲鱼浏览器已连接，保持登录以便自动检查。"
        : "闲鱼浏览器未连接，请在通知设置中打开登录浏览器。";
  $("#stat-today").textContent = activeRecords.filter((r) => r.found_at?.startsWith(today)).length;
  const latest = [...rules].sort((a, b) => b.last_run_at.localeCompare(a.last_run_at));
  $("#stat-last").textContent = latest[0]?.last_run_at?.replace(today + " ", "") || "—";
  recordList(activeRecords.slice(0, 5), "#recent-records");
  renderHistory();
  $("#activity").innerHTML =
    latest
      .slice(0, 4)
      .map(
        (r) => `
    <div class="activity-row">
      <b>${esc(r.name)}</b><span class="rule-state ${r.enabled ? "" : "off"}">${r.enabled ? "已启用" : "已暂停"}</span>
      <span>${esc(r.running ? "检查中…" : r.last_status)}</span>
      <time>${esc(r.last_run_at || "—")}</time>
    </div>`,
      )
      .join("") || '<div class="empty">新建规则后可查看运行状态</div>';
  renderRules();
  if ($("#checks-modal").open) renderChecks();
  if (!settingsDirty) {
    for (const [key, value] of Object.entries(settings)) {
      const node = document.getElementById(key);
      if (!node || !$("#settings-form").contains(node)) continue;
      if (node.type === "checkbox") node.checked = Boolean(value);
      else node.value = value;
    }
    $("#smtp_password").placeholder = settings.has_smtp_password ? "已保存，留空保持不变" : "填写邮箱授权码";
    $("#clear-row").hidden = !settings.has_smtp_password;
  }
  const live = settings.source_mode === "xianyu";
  $("#source-status").textContent = live ? "闲鱼浏览器会话" : "本地演示模式";
  $("#mode-note").textContent = live
    ? "自动检查和立即检查使用闲鱼网页。"
    : "当前为演示模式。自动检查和立即检查只使用示例商品。";
  $("#browser-state").textContent = browser.ready ? "闲鱼浏览器已连接" : "尚未连接浏览器";
  $("#browser-message").textContent = browser.message;
}

function recordList(records, selector) {
  const node = $(selector);
  node.classList.toggle("empty", !records.length);
  if (!records.length) {
    node.textContent =
      selector === "#recent-records" && state.records.length
        ? "当前采集源还没有命中记录。可在命中记录页查看其他来源。"
        : state.records.length
          ? "没有符合条件的记录"
          : "暂无命中记录。可在监控规则中点击“立即检查”。";
    return;
  }
  node.innerHTML = records
    .map((record) => {
      const drop = record.match_reason === "降价";
      const safe = /^https:\/\/(www\.)?goofish\.com\//i.test(record.url);
      return `<article class="record">
      <span class="record-icon ${drop ? "drop" : ""}">${drop ? "降价" : "命中"}</span>
      <div class="record-main">
        ${safe ? `<a title="${esc(record.title)}" href="${esc(record.url)}" target="_blank" rel="noopener noreferrer">${esc(record.title)} ↗</a>` : esc(record.title)}
        <div class="record-meta">${sourceName(record.source_mode)} · ${esc(record.rule_name)} · ${esc(record.seller || "未知卖家")}</div>
      </div>
      <strong class="price">${formatPrice(record.price)}${drop ? `<del>${formatPrice(record.previous_price)}</del>` : ""}</strong>
      <time>${esc(record.found_at)}</time>
    </article>`;
    })
    .join("");
}

function renderHistory() {
  const term = $("#search").value.trim().toLowerCase();
  const kind = $("#kind").value;
  const source = $("#history-source").value;
  const sort = $("#sort").value;
  const rows = state.records.filter(
    (r) =>
      (!source || r.source_mode === source) &&
      (!kind || r.match_reason === kind) &&
      (r.title + " " + r.rule_name).toLowerCase().includes(term),
  );
  if (sort !== "latest") rows.sort((a, b) => (a.price - b.price) * (sort === "cheap" ? 1 : -1));
  const pages = Math.max(1, Math.ceil(rows.length / pageSize));
  state.page = Math.min(pages, Math.max(1, state.page));
  $("#prev").disabled = state.page === 1;
  $("#next").disabled = state.page === pages;
  $("#total").textContent = `共 ${rows.length} 条 · ${state.page} / ${pages} 页`;
  recordList(rows.slice((state.page - 1) * pageSize, state.page * pageSize), "#all-records");
}
$(".filters").addEventListener("input", () => {
  state.page = 1;
  renderHistory();
});
$("#prev").onclick = () => {
  state.page--;
  renderHistory();
};
$("#next").onclick = () => {
  state.page++;
  renderHistory();
};

function renderRules() {
  $("#rules-list").innerHTML =
    state.rules.map(ruleCard).join("") ||
    '<div class="record-list empty">还没有规则。新建一个规则开始监控。</div>';
}
function renderChecks() {
  const modal = $("#checks-modal");
  const rule = state.rules.find((r) => r.id === modal.dataset.rule);
  if (!rule) return modal.close();
  $("#checks-title").textContent = "检查日志 · " + rule.name;
  $("#checks-list").innerHTML =
    (rule.checks || [])
      .map((entry) => {
        const error = entry.failed || entry.email_error;
        const detail = entry.failed
          ? entry.status
          : `发现 ${entry.checked} 件 · 符合 ${entry.matched} 件 · 去重 ${entry.repeated} 件 · 降价 ${entry.drops} 件`;
        const counts = Object.entries(entry.excluded || {})
          .map(([reason, n]) => `${reason} ${n} 件`)
          .join(" · ");
        return `<article class="check-log">
      <div><time>${esc(entry.at)}</time><span class="rule-state ${error ? "error" : ""}">${entry.failed ? "检查失败" : entry.email_error ? "邮件失败" : "新增 " + esc(entry.hits) + " 件"}</span></div>
      <small>${sourceName(entry.source_mode)} · ${entry.scheduled ? "自动" : "手动"}检查${entry.published_days ? " · " + esc(entry.published_days) + " 天内发布" : ""}</small>
      <p>${esc(detail)}</p>
      ${counts ? `<small>${esc(counts)}</small>` : ""}
      ${entry.email_error ? `<small class="danger">${esc(entry.email_error)}</small>` : ""}
    </article>`;
      })
      .join("") || '<div class="empty">暂无检查日志。运行一次规则后可查看明细。</div>';
}

function ruleCard(rule) {
  const id = esc(rule.id);
  const running = rule.running || state.pending.has(rule.id);
  const price = [rule.min_price, rule.max_price]
    .map((p) => (p == null ? "不限" : formatPrice(p)))
    .join(" — ");
  return `<article class="rule-card ${rule.enabled ? "" : "off"}">
    <div class="rule-head"><div><h2>${esc(rule.name)}</h2><div class="rule-query">${esc(rule.search_url || rule.keyword)}</div>
      ${rule.published_days ? `<small>闲鱼 · ${esc(rule.published_days)} 天内发布</small>` : ""}</div>
      <span class="rule-state">${rule.enabled ? "已启用" : "已暂停"}</span>
    </div>
    <div class="rule-details">
      <div><span>价格范围</span><b>${price}</b></div>
      <div><span>检查间隔</span><b>${esc(rule.interval_seconds)} 秒</b></div>
      <div><span>必须词 · ${rule.required_mode === "any" ? "任一" : "全部"}</span><b>${esc(rule.required_terms || "—")}</b></div>
      <div><span>排除词</span><b>${esc(rule.excluded_terms || "—")}</b></div>
    </div>
    <div class="rule-status">
      <div>${esc(rule.last_status)}<time>${esc(rule.last_run_at)}</time></div>
      <button class="text-button" data-checks="${id}">检查日志 →</button>
    </div>
    <div class="rule-actions">
      <button class="run" data-run="${id}" ${running ? "disabled" : ""}>${running ? "检查中…" : "立即检查"}</button>
      <button data-preview="${id}" ${running ? "disabled" : ""}>闲鱼试搜</button>
      <button data-edit="${id}">编辑</button>
      <button data-toggle="${id}">${rule.enabled ? "暂停" : "启用"}</button>
      <button class="danger" data-delete="${id}">删除</button>
    </div></article>`;
}

async function refresh() {
  const generation = ++requestId;
  try {
    const data = await api("/api/bootstrap");
    if (generation !== requestId) return;
    const fresh = state.lastIds ? data.records.filter((r) => !state.lastIds.has(r.record_id)) : [];
    Object.assign(state, data);
    state.lastIds = new Set(data.records.map((r) => r.record_id));
    $("#server-status").textContent = "本地服务运行中";
    $(".header-status").classList.remove("offline");
    render();
    desktopNotify(fresh);
  } catch (error) {
    if (generation !== requestId) return;
    $("#server-status").textContent = "连接服务失败";
    $(".header-status").classList.add("offline");
    toast(error.message);
  }
}
function desktopNotify(records) {
  if (!records.length || !("Notification" in window) || Notification.permission !== "granted") return;
  const first = records[0];
  const cheapest = records.reduce((a, b) => (a.price <= b.price ? a : b));
  const drops = records.filter((r) => r.match_reason === "降价").length;
  const single = records.length === 1;
  const title = single
    ? `${first.match_reason}：${first.title}`
    : `新命中 ${records.length} 件商品${drops ? `，其中 ${drops} 件降价` : ""}`;
  try {
    const notification = new Notification(title, {
      body: single
        ? `${formatPrice(first.price)} · ${first.rule_name}`
        : `最低 ${formatPrice(cheapest.price)} · ${cheapest.title}`,
      tag: first.record_id,
    });
    notification.onclick = () => {
      window.focus();
      $("#search").value = "";
      $("#kind").value = "";
      $("#history-source").value = "";
      $("#sort").value = "latest";
      state.page = 1;
      renderHistory();
      location.hash = "records";
      notification.close();
    };
  } catch {
    toast("此浏览器无法显示桌面提醒");
  }
}

function openModal(rule) {
  document.querySelector("#form-error").textContent = "";
  const fields = [
    "id",
    "name",
    "keyword",
    "search_url",
    "min_price",
    "max_price",
    "required_terms",
    "required_mode",
    "excluded_terms",
    "interval_seconds",
    "published_days",
    "enabled",
  ];
  const defaults = { interval_seconds: 300, required_mode: "all", published_days: 0 };
  fields.forEach((key) => {
    const node = $(`#${key === "id" ? "rule-id" : key}`);
    if (!node) return;
    if (node.type === "checkbox") node.checked = rule ? Boolean(rule[key]) : true;
    else node.value = rule?.[key] ?? defaults[key] ?? "";
  });
  $("#modal-title").textContent = rule ? "编辑规则" : "新建规则";
  $("#rule-modal").showModal();
}
function readRuleForm() {
  const pick = (id) => $(`#${id}`).value.trim();
  return {
    name: pick("name"),
    keyword: pick("keyword"),
    search_url: pick("search_url"),
    min_price: pick("min_price"),
    max_price: pick("max_price"),
    required_terms: pick("required_terms"),
    required_mode: pick("required_mode"),
    excluded_terms: pick("excluded_terms"),
    interval_seconds: pick("interval_seconds"),
    published_days: Number(pick("published_days")),
    enabled: $("#enabled").checked,
  };
}

let previewRequest = 0;

async function previewRule(rule, path) {
  const request = ++previewRequest;
  const modal = $("#preview-modal");
  const status = $("#preview-status");
  $("#preview-title").textContent = "闲鱼试搜 · " + rule.name;
  status.textContent = rule.published_days
    ? `正在筛选 ${rule.published_days} 天内发布的商品…`
    : "正在读取闲鱼搜索页…";
  $("#preview-summary").textContent = "";
  $("#preview-items").replaceChildren();
  modal.scrollTop = 0;
  modal.showModal();
  try {
    const result = await api(path + "/preview", "POST", {});
    if (request !== previewRequest) return;
    const windowLabel = rule.published_days && result.rows ? `${rule.published_days} 天内发布 · ` : "";
    status.textContent = windowLabel + result.status;
    const rows = result.rows || [];
    if (rows.length) {
      const prices = rows.map((item) => item.price);
      const reasons = new Map();
      for (const row of rows) {
        if (!row.passed) reasons.set(row.reason, (reasons.get(row.reason) || 0) + 1);
      }
      const range = `本页价格 ${formatPrice(Math.min(...prices))} – ${formatPrice(Math.max(...prices))}`;
      const excluded = Array.from(reasons, ([reason, count]) => `${reason} ${count} 件`);
      $("#preview-summary").textContent = [range, ...excluded].join(" · ");
    }
    $("#preview-items").innerHTML = rows
      .sort((a, b) => Number(b.passed) - Number(a.passed) || a.price - b.price)
      .map((item) => {
        const title = esc(item.title);
        const link = /^https:\/\/(www\.)?goofish\.com\//i.test(item.url)
          ? `<a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">${title} ↗</a>`
          : title;
        return `<article class="preview-row">
          <div>${link}<small class="${item.passed ? "passed" : ""}">${esc(item.reason)}</small></div>
          <strong>${formatPrice(item.price)}</strong>
        </article>`;
      })
      .join("");
  } catch (error) {
    if (request === previewRequest) status.textContent = error.message;
  }
}

document.addEventListener("click", async (event) => {
  const btn = event.target.closest("button");
  if (!btn) return;
  if (btn.dataset.goto) {
    location.hash = btn.dataset.goto;
    return;
  }
  if (btn.matches("[data-close]")) return btn.closest("dialog").close();
  if (btn.dataset.checks) {
    const modal = $("#checks-modal");
    modal.dataset.rule = btn.dataset.checks;
    renderChecks();
    modal.showModal();
    modal.scrollTop = 0;
    return;
  }
  if (btn.id === "new-rule" || btn.id === "new-rule-top") return openModal();
  const { run, preview, edit, toggle, delete: remove } = btn.dataset;
  const id = run || preview || edit || toggle || remove;
  if (!id) return;
  const rule = state.rules.find((item) => item.id === id);
  if (edit) return openModal(rule);
  if (remove && !confirm(`删除规则“${rule.name}”？已命中的记录会保留。`)) return;
  const path = "/api/rules/" + encodeURIComponent(id);
  try {
    btn.disabled = true;
    if (remove) {
      await api(path, "DELETE");
      toast("规则已删除");
    } else if (toggle) {
      await api(path, "PUT", { enabled: !rule.enabled });
      toast(rule.enabled ? "规则已暂停" : "规则已启用");
    } else if (run || preview) {
      state.pending.add(id);
      renderRules();
      if (preview) {
        await previewRule(rule, path);
        return;
      }
      const result = await api(path + "/run", "POST", {});
      toast(result.status);
    }
  } catch (error) {
    toast(error.message);
  } finally {
    if (run || preview) state.pending.delete(id);
    btn.disabled = false;
    await refresh();
  }
});

$("#rule-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = $("#rule-id").value;
  const submit = event.submitter;
  try {
    submit.disabled = true;
    await api(
      id ? "/api/rules/" + encodeURIComponent(id) : "/api/rules",
      id ? "PUT" : "POST",
      readRuleForm(),
    );
    $("#rule-modal").close();
    toast(id ? "规则已更新" : "规则已创建");
    location.hash = "rules";
    await refresh();
  } catch (error) {
    $("#form-error").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});

$("#settings-form").addEventListener("input", () => {
  settingsDirty = true;
});
$("#settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const payload = {};
  for (const node of form.querySelectorAll("input,select")) {
    payload[node.id] =
      node.type === "checkbox" ? node.checked : node.type === "password" ? node.value : node.value.trim();
  }
  try {
    for (const node of form.elements) node.disabled = true;
    state.settings = await api("/api/settings", "POST", payload);
    $("#smtp_password").value = "";
    $("#clear_smtp_password").checked = false;
    settingsDirty = false;
    toast("设置已保存");
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    for (const node of form.elements) node.disabled = false;
  }
});
$("#open-login").addEventListener("click", async (event) => {
  const btn = event.currentTarget;
  try {
    btn.disabled = true;
    const result = await api("/api/browser/open-login", "POST", {});
    toast(result.message);
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    btn.disabled = false;
  }
});
$("#notification-test").addEventListener("click", async () => {
  if (!("Notification" in window)) return toast("当前浏览器不支持桌面提醒");
  if (Notification.permission !== "granted") await Notification.requestPermission();
  if (Notification.permission === "granted") {
    new Notification("蹲货助手测试提醒", { body: "桌面提醒已开启，命中好价时会显示在这里。" });
    toast("测试提醒已发送");
  } else toast("请在浏览器设置中允许通知");
});
refresh().then(() => setInterval(refresh, 15000));
