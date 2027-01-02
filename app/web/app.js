/* 字幕猎手 SubHunter · 前端脚本（原生 JS，无外部依赖） */
(function () {
  "use strict";

  const STATUS_META = {
    pending: { label: "等待处理", cls: "blue" },
    searching: { label: "搜索中", cls: "cyan" },
    downloaded: { label: "已下载", cls: "green" },
    skipped: { label: "已跳过", cls: "gray" },
    not_found: { label: "未找到", cls: "amber" },
    failed: { label: "失败", cls: "red" },
    cancelled: { label: "已取消", cls: "gray" },
    ignored: { label: "已忽略", cls: "gray" },
  };
  const VIEW_TITLES = {
    dashboard: ["总览", "查看扫描进度和下载记录"],
    tasks: ["媒体任务", "查看匹配结果，重试或忽略任务"],
    manual: ["手动搜索", "按片名搜索，选择要下载的字幕"],
    providers: ["字幕库", "各字幕库单独保存，修改后再测试连接"],
    settings: ["设置", "管理媒体目录、扫描和下载规则"],
    logs: ["运行日志", "按级别或类别筛选"],
  };
  const CAT_LABELS = {
    all: "全部", system: "系统", scan: "扫描", watch: "监控", search: "搜索", download: "下载",
    provider: "字幕库", task: "任务", worker: "后台", fnos: "飞牛影视",
  };
  const LANG_SHORT = {
    "zh-Hans": "简体中文", "zh-Hant": "繁体中文", "zh-Bi": "双语字幕", en: "英文", ja: "日文", ko: "韩文", other: "其他",
  };

  const state = {
    view: "dashboard",
    stats: null,
    online: false,
    tasks: {
      status: "all", kind: "", query: "", sort: "updated_desc", page: 1, pageSize: 30,
      data: null, loading: false, reload: false, error: "",
      selected: new Set(), cancelling: false,
      // 全选所有：{ key, status, kind, query, total, active, excluded }；excluded 为在「全选所有」下取消勾选的 id
      selectAll: null, statusById: {},
    },
    providers: { items: null, loading: false, tests: {} },
    settingsMeta: null,
    settingsDraft: null,
    dirChecks: {},
    settingsLoading: false,
    manual: {
      mediaId: null, mediaLabel: "", mediaFile: "",
      form: { title: "", alt_title: "", year: "", is_tv: false, season: "", episode: "" },
      languages: null, result: null, loading: false, error: "", downloading: {}, downloaded: {},
    },
    logs: { items: [], level: "all", category: "all", auto: true, loading: false },
    fs: { path: "", data: null, loading: false, target: null, error: "" },
    timers: {},
    subhdWechatTimer: null,
    updateBusy: false,
    updateDialog: "",
    updatePreference: null,
  };

  // ------------------------------------------------------------------
  // 工具函数
  // ------------------------------------------------------------------
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    if (isNaN(d.getTime())) return "—";
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }
  function fmtShortTime(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    if (isNaN(d.getTime())) return "—";
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }
  function fmtBytes(n) {
    n = Number(n || 0);
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + " GB";
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
    return n + " B";
  }
  function basename(p) {
    if (!p) return "";
    const parts = String(p).split(/[\\/]/);
    return parts[parts.length - 1] || p;
  }
  function langLabel(code) { return LANG_SHORT[code] || code || "其他"; }
  function statusPill(status) {
    const m = STATUS_META[status] || { label: status || "未知", cls: "gray" };
    return `<span class="pill ${m.cls}">${esc(m.label)}</span>`;
  }
  function scoreClass(score) {
    if (score == null) return "low";
    if (score >= 70) return "high";
    if (score >= 50) return "mid";
    return "low";
  }
  function deepCopy(obj) { return JSON.parse(JSON.stringify(obj)); }

  function toast(message, type) {
    const wrap = $("#toastWrap");
    if (!wrap) return;
    const el = document.createElement("div");
    el.className = "toast " + (type || "");
    el.textContent = message;
    wrap.appendChild(el);
    setTimeout(() => {
      el.style.transition = "opacity .25s";
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 260);
    }, type === "err" ? 4200 : 2600);
  }

  async function api(method, url, body) {
    const opt = { method, headers: {} };
    if (body !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    let resp;
    try {
      resp = await fetch(url, opt);
    } catch (err) {
      throw new Error("连接中断，请检查服务是否运行");
    }
    let data = null;
    try { data = await resp.json(); } catch (err) { /* 非 JSON 响应 */ }
    if (!data || !resp.ok || data.ok === false) {
      const msg = (data && (data.error || data.message)) || (resp.ok ? "服务响应异常，请刷新后重试" : `请求失败（HTTP ${resp.status}）`);
      const e = new Error(msg);
      e.status = resp.status;
      e.data = data;
      throw e;
    }
    return data || {};
  }

  // ------------------------------------------------------------------
  // 模态框
  // ------------------------------------------------------------------
  function clearSubhdWechatTimer() {
    if (state.subhdWechatTimer) {
      clearInterval(state.subhdWechatTimer);
      state.subhdWechatTimer = null;
    }
  }
  function openModal(title, bodyHtml, footHtml, opts) {
    clearSubhdWechatTimer();
    const root = $("#modalRoot");
    $("#modalTitle").textContent = title || "";
    $("#modalBody").innerHTML = bodyHtml || "";
    $("#modalFoot").innerHTML = footHtml || "";
    root.hidden = false;
    if (opts && opts.wide) $(".modal", root).style.width = "min(860px, 100%)";
    else $(".modal", root).style.width = "";
  }
  function closeModal() {
    clearSubhdWechatTimer();
    if (state.updateDialog) {
      // 点关闭、按 Esc 或下载后均延后提醒。手动查看已忽略的版本时保留原选择。
      if (!updatePreference(state.updateDialog).ignored) rememberUpdate(false);
      state.updateDialog = "";
      $("#app").inert = false;
    }
    $("#modalRoot").hidden = true;
    $("#modalBody").innerHTML = "";
    $("#modalFoot").innerHTML = "";
  }
  function updateModalBody(html) { $("#modalBody").innerHTML = html; }
  function updateModalFoot(html) { $("#modalFoot").innerHTML = html; }

  function confirmDialog(title, message, okText, danger) {
    return new Promise((resolve) => {
      state.modalConfirmResolve = resolve;
      openModal(
        title,
        `<p style="font-size:14px;line-height:1.7">${message}</p>`,
        `<button class="btn" data-action="confirm-no">取消</button>
         <button class="btn ${danger ? "btn-danger" : "btn-primary"}" data-action="confirm-yes">${esc(okText || "确定")}</button>`
      );
    });
  }
  function resolveConfirm(val) {
    const fn = state.modalConfirmResolve;
    state.modalConfirmResolve = null;
    closeModal();
    if (fn) fn(val);
  }

  // ------------------------------------------------------------------
  // 版本提醒。检查由 NAS 调度，浏览器仅从本机接口读取结果。
  // ------------------------------------------------------------------
  const preferenceKey = "SubHunter.updateReminder";
  function updatePreference(version) {
    let p = state.updatePreference;
    try { p = JSON.parse(localStorage.getItem(preferenceKey)) || p; } catch (_) { /* 禁用存储 */ }
    return p?.version === version ? p : {};
  }
  function rememberUpdate(ignored) {
    const pref = { version: state.updateDialog, ignored, until: Date.now() + 86400000 };
    state.updatePreference = pref;
    try { localStorage.setItem(preferenceKey, JSON.stringify(pref)); } catch (_) { /* 仅本页生效 */ }
    if (ignored) $("#updateDot").hidden = true;
  }

  function showRelease(u) {
    const pkg = u.package;
    const date = Date.parse(u.published_at);
    const notes = (u.notes || "").replace(/\*\*|\x60/g, "").replace(/^[-*] /gm, "• ")
      .replace(/\[([^\]\n]+)\]\(https?:\/\/[^)\n]*\)/g, "$1");
    const hint = !u.arch ? "未能识别 NAS 架构，请在发布页确认适用的安装包。"
      : !pkg ? "此版本暂未提供匹配的安装包，请稍后再试。"
      : "下载后，在飞牛「应用中心 → 手动安装」上传 FPK 即可升级。";
    state.updateDialog = u.latest_version;
    openSidebar(false);
    openModal("发现新版本 v" + u.latest_version, `
      <div class="release-info">
        <div class="release-meta">
          <span>当前 v${esc(u.current_version)}</span>
          ${Number.isFinite(date) ? `<span>${fmtTime(date / 1000).slice(0, 10)} 发布</span>` : ""}
          <a href="${esc(u.release_url)}" target="_blank" rel="noopener noreferrer">查看发布页 ↗</a>
        </div>
        ${u.error ? `<p class="muted small">本次检查失败，以下为上次成功获取的信息。</p>` : ""}
        ${notes ? `<div><h4>更新内容</h4><div class="release-notes">${esc(notes)}</div></div>` : ""}
        <div class="release-package">
          <strong>${pkg ? esc(pkg.name) : esc(u.arch || "未知架构")}</strong>
          ${pkg ? `<span class="small muted">${fmtBytes(pkg.size)}</span>` : ""}
          <p class="small">${hint}</p>
        </div>
      </div>`, `
      <button class="btn btn-ghost" data-action="ignore-update">忽略此版本</button>
      <button class="btn" data-close="1" title="24 小时后再提醒">稍后提醒</button>
      ${pkg ? `<a class="btn btn-primary" href="${esc(pkg.url)}" target="_blank" rel="noopener noreferrer" data-action="download-update">立即下载</a>` : ""}
    `);
    $("#app").inert = true;
    $(".modal", $("#modalRoot")).style.width = "min(540px, 100%)";
    $('#modalFoot [data-close]').focus({ preventScroll: true });
  }

  function canRemind(u) {
    if (!u?.enabled || !u.available || u.checking || !state.online || document.hidden ||
        !$("#modalRoot").hidden || document.activeElement?.matches("input, textarea, select, [contenteditable]")) return false;
    const pref = updatePreference(u.latest_version);
    return !pref.ignored && !(pref.until > Date.now());
  }

  async function remindIfAvailable(u) {
    if (state.updateBusy || !canRemind(u)) return;
    state.updateBusy = true;
    try {
      const { update } = await api("GET", "/api/updates");
      if (canRemind(state.stats?.update) && update.available && update.latest_version === u.latest_version) {
        showRelease(update);
      }
    } catch (_) { /* 下次成功刷新状态时再试 */ }
    finally { state.updateBusy = false; }
  }

  async function checkUpdates() {
    if (state.updateBusy) return;
    state.updateBusy = true;
    const buttons = $$('[data-action="check-update"]');
    function markBusy(busy) {
      buttons.forEach(b => {
        b.disabled = busy;
        $(".check-label", b).textContent = busy ? "检查中…" : "检查更新";
      });
    }
    markBusy(true);
    try {
      let { update } = await api("POST", "/api/updates/check", {});
      for (let i = 0; update.checking && i < 20; i++) {
        await new Promise(resolve => setTimeout(resolve, 600));
        update = (await api("GET", "/api/updates")).update;
      }
      if (update.checking) return toast("仍在后台检查，请稍后查看");
      if (!update.available) {
        if (update.error) return toast(update.error, "err");
        return toast("当前已是最新版本 v" + update.current_version, "ok");
      }
      if ($("#modalRoot").hidden) showRelease(update);
      else toast("发现新版本 v" + update.latest_version + "，请点击版本号查看");
    } catch (err) { toast(err.message, "err"); }
    finally { markBusy(false); state.updateBusy = false; }
  }

  // ------------------------------------------------------------------
  // 侧边栏 & 路由
  // ------------------------------------------------------------------
  function openSidebar(open) {
    $("#sidebar").classList.toggle("open", open);
    $("#sidebarMask").classList.toggle("show", open);
  }

  function currentViewFromHash() {
    const h = (location.hash || "#dashboard").replace(/^#/, "");
    return VIEW_TITLES[h] ? h : "dashboard";
  }

  function onHashChange() {
    const view = currentViewFromHash();
    state.view = view;
    openSidebar(false);
    $$(".nav-item").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
    const t = VIEW_TITLES[view];
    $("#pageTitle").textContent = t[0];
    $("#pageSubtitle").textContent = t[1];
    renderView();
  }

  function renderView() {
    const root = $("#viewRoot");
    switch (state.view) {
      case "dashboard": renderDashboard(root); break;
      case "tasks": renderTasksShell(root); break;
      case "manual": renderManual(root); break;
      case "providers": renderProviders(root); break;
      case "settings": renderSettings(root); break;
      case "logs": renderLogs(root); break;
      default: root.innerHTML = "";
    }
  }

  // ------------------------------------------------------------------
  // 全局统计轮询
  // ------------------------------------------------------------------
  async function refreshStats() {
    const previous = state.stats;
    try {
      const data = await api("GET", "/api/stats");
      state.stats = data.stats;
      setOnline(true);
    } catch (err) {
      setOnline(false);
    }
    updateGlobalChrome();
    updateDashboardDynamic();
    if (state.view === "tasks") {
      const st = state.stats;
      const counts = state.tasks.data?.counts || {};
      const changed = st && Object.keys(counts).some(key => st.counts[key] !== counts[key]);
      if (state.online && st && (st.scan.running || st.counts.pending || previous?.scan.running ||
          previous?.counts.pending || previous?.last_scan?.ts !== st.last_scan?.ts || changed)) {
        loadTasks(true);
      }
    }
    if (state.view === "logs" && state.logs.auto && !state.logs.loading) {
      loadLogs(true);
    }
  }

  function setOnline(ok) {
    state.online = ok;
    const dot = $("#svcDot");
    const txt = $("#svcText");
    if (ok) {
      dot.className = "dot ok";
      txt.textContent = "服务运行中";
    } else {
      dot.className = "dot err";
      txt.textContent = "服务连接中断";
    }
  }

  function updateGlobalChrome() {
    const st = state.stats;
    if (!st) return;
    const v = $("#versionText");
    if (v) v.textContent = `v${st.version || "1.2.4"}`;
    const u = st.update;
    $("#updateDot").hidden = !(u?.enabled && u.available && !updatePreference(u.latest_version).ignored);
    remindIfAvailable(u);
    const badge = $("#navPendingBadge");
    const pending = (st.counts && st.counts.pending) || 0;
    if (pending > 0) {
      badge.hidden = false;
      badge.textContent = pending > 99 ? "99+" : String(pending);
    } else {
      badge.hidden = true;
    }
  }

  function updateDashboardDynamic() {
    if (state.view !== "dashboard" || !state.stats) return;
    const root = $("#viewRoot");
    const scan = $("#dashScan", root);
    if (!scan) { renderDashboard(root); return; }
    scan.innerHTML = renderScanBanner();
    const monitor = $("#dashMonitor", root);
    if (monitor) monitor.innerHTML = renderMonitorBody();
    const vals = {
      "stat-total": state.stats.counts.all,
      "stat-downloaded": state.stats.counts.downloaded,
      "stat-pending": state.stats.counts.pending,
      "stat-notfound": state.stats.counts.not_found,
      "stat-skipped": state.stats.counts.skipped,
      "stat-failed": state.stats.counts.failed,
    };
    Object.keys(vals).forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.textContent = String(vals[id]);
    });
    const today = document.getElementById("statToday");
    if (today) today.textContent = `今日自动下载 ${state.stats.downloaded_today || 0} 条`;
    const usage = $("#dashUsage", root);
    if (usage) usage.innerHTML = renderUsageTable();
  }

  // ------------------------------------------------------------------
  // 总览
  // ------------------------------------------------------------------
  function renderScanBanner() {
    const st = state.stats;
    if (!st) return "";
    const scan = st.scan || {};
    if (!st.media_dirs?.length && !scan.running) return "";
    if (scan.running) {
      const mode = scan.mode === "full" ? "全量" : "增量";
      return `<div class="card scan-banner running">
        <div class="scan-ico">⟳</div>
        <div>
          <div class="scan-title">正在${mode}扫描媒体目录…</div>
          <div class="scan-meta">已扫描 ${scan.scanned || 0} 个文件 · 新增 ${scan.added || 0} · 用时 ${scan.elapsed || 0} 秒</div>
        </div>
      </div>`;
    }
    const last = scan.finished_at ? scan : st.last_scan;
    const ts = last?.finished_at || last?.ts;
    const warning = !!last?.errors?.length;
    const detail = [];
    if (ts) detail.push(fmtShortTime(ts));
    if (st.queue_size) detail.push(`排队 ${st.queue_size}`);
    if (warning) detail.push('<a href="#logs" data-action="go" data-view="logs">查看运行日志</a>');
    return `<div class="card scan-banner${warning ? " warning" : ""}">
      <div class="scan-ico">${warning ? "!" : ts ? "✓" : "…"}</div>
      <div>
        <div class="scan-title">${esc(last?.message || "尚未扫描，点击「增量扫描」开始")}</div>
        ${detail.length ? `<div class="scan-meta">${detail.join(" · ")}</div>` : ""}
      </div>
    </div>`;
  }

  function renderMonitorBody() {
    const st = state.stats;
    if (!st) return "";
    const cfg = st.settings || {};
    const w = st.watcher || {};
    let watchText;
    if (!cfg.watch_enabled) watchText = "已关闭";
    else if (!w.enabled) watchText = "已关闭";
    else if (!st.media_dirs?.length) watchText = "未添加目录";
    else if (!w.thread_alive) watchText = "监控未启动";
    else if (!st.media_dirs.some((d) => d.readable)) watchText = "目录不可读";
    else if (w.available) watchText = `<span class="pill green">运行中</span> ${w.watched_dirs || 0} 个目录`;
    else watchText = `<span class="pill amber">轮询</span> 每 ${cfg.poll_interval_seconds || 30} 秒检查一次`;
    const interval = Number(cfg.scan_interval_minutes || 0);
    let schedText = "已关闭";
    if (cfg.scan_enabled && interval > 0) {
      schedText = interval % 60 === 0 ? `每 ${interval / 60} 小时` : `每 ${interval} 分钟`;
      if (st.next_scan_at) schedText += ` · 下次约 ${fmtShortTime(st.next_scan_at)}`;
    } else if (cfg.scan_enabled) {
      schedText = "已关闭";
    }
    const dirs = (st.media_dirs || []).map((d) => {
      let tag = `<span class="pill red">不可访问</span>`;
      if (d.exists && d.readable) tag = `<span class="pill green">正常</span>`;
      else if (d.exists) tag = `<span class="pill amber">无权限</span>`;
      return `<div style="display:flex;gap:8px;align-items:center;justify-content:space-between;padding:6px 0;border-bottom:1px dashed var(--border)">
        <span class="mono" style="font-size:12px;word-break:break-all">${esc(d.path)}</span>${tag}</div>`;
    }).join("") || `<div class="muted small">尚未配置媒体目录，请到「设置」中添加。</div>`;
    return `
      <dl class="kv">
        <dt>实时监控</dt><dd>${watchText}</dd>
        <dt>定时扫描</dt><dd>${esc(schedText)}</dd>
        <dt>字幕语言</dt><dd>${esc((cfg.languages || []).map(langLabel).join(" / ") || "—")} · 最低 ${cfg.auto_threshold ?? "—"} 分</dd>
        <dt>数据目录</dt><dd class="mono" style="font-size:12px">${esc(st.data_dir || "")}</dd>
      </dl>
      <div style="margin-top:12px">
        <div class="muted small" style="margin-bottom:6px;font-weight:600">媒体目录（${(st.media_dirs || []).length}）</div>
        ${dirs}
      </div>`;
  }

  function renderUsageTable() {
    const st = state.stats;
    const usage = (st && st.provider_usage) || [];
    if (!usage.length) return `<div class="muted small">暂无数据</div>`;
    return `<div class="table-wrap"><table class="tbl" style="min-width:0">
      <thead><tr><th>字幕库</th><th>搜索</th><th>下载</th><th>失败</th></tr></thead>
      <tbody>${usage.map((u) => `<tr>
        <td>${esc(u.provider_name || u.provider)}</td>
        <td>${u.searched || 0}</td>
        <td>${u.downloaded || 0}</td>
        <td>${u.failed || 0}</td>
      </tr>`).join("")}</tbody></table></div>`;
  }

  function renderDashboard(root) {
    const st = state.stats;
    if (!st) {
      root.innerHTML = `<div class="loading">正在加载总览…</div>`;
      return;
    }
    const c = st.counts || {};
    const noDirs = !(st.media_dirs || []).length;
    root.innerHTML = `
      <div id="dashScan">${renderScanBanner()}</div>
      ${noDirs ? renderOnboarding() : ""}
      <div class="grid stats-grid section">
        <div class="card stat-card gray"><span class="label">媒体总数</span><span class="val" id="stat-total">${c.all || 0}</span><span class="sub">已扫描入库</span></div>
        <div class="card stat-card green"><span class="label">已下载</span><span class="val" id="stat-downloaded">${c.downloaded || 0}</span><span class="sub" id="statToday">今日自动下载 ${st.downloaded_today || 0} 条</span></div>
        <div class="card stat-card blue"><span class="label">待处理</span><span class="val" id="stat-pending">${c.pending || 0}</span><span class="sub">排队或搜索中</span></div>
        <div class="card stat-card amber"><span class="label">未找到</span><span class="val" id="stat-notfound">${c.not_found || 0}</span><span class="sub">需手动重搜</span></div>
        <div class="card stat-card gray"><span class="label">已跳过</span><span class="val" id="stat-skipped">${c.skipped || 0}</span><span class="sub">已有字幕或已排除</span></div>
        <div class="card stat-card red"><span class="label">失败</span><span class="val" id="stat-failed">${c.failed || 0}</span><span class="sub">可在任务中重试</span></div>
      </div>
      <div class="overview-grid">
        <div class="grid" style="gap:14px;align-content:start">
          <div class="card card-pad">
            <div class="card-head"><h3>扫描与监控</h3><span class="spacer"></span>
              <button class="btn btn-sm" data-action="go" data-view="settings">修改设置</button></div>
            <div id="dashMonitor">${renderMonitorBody()}</div>
          </div>
          <div class="card card-pad">
            <div class="card-head"><h3>字幕库使用统计</h3><span class="spacer"></span>
              <button class="btn btn-sm" data-action="go" data-view="providers">管理字幕库</button></div>
            <div id="dashUsage">${renderUsageTable()}</div>
          </div>
        </div>
        <div class="grid" style="gap:14px;align-content:start">
          <div class="card card-pad">
            <div class="card-head"><h3>最近下载</h3><span class="spacer"></span>
              <button class="btn btn-sm btn-ghost" data-action="go" data-view="tasks">全部任务 →</button></div>
            <div id="recentSubs"><div class="loading">加载中…</div></div>
          </div>
          <div class="card card-pad">
            <div class="card-head"><h3>最近日志</h3><span class="spacer"></span>
              <button class="btn btn-sm btn-ghost" data-action="go" data-view="logs">全部日志 →</button></div>
            <div id="recentLogs"><div class="loading">加载中…</div></div>
          </div>
        </div>
      </div>`;
    loadRecentSubs();
    loadRecentLogs();
  }

  function renderOnboarding() {
    return `<div class="card card-pad section" style="border-color:#bfdbfe;background:linear-gradient(135deg,#eff6ff,#fff)">
      <div class="card-head" style="margin-bottom:8px"><h3>添加媒体目录</h3></div>
      <ol style="margin:0;padding-left:20px;line-height:2;font-size:13.5px;color:var(--text-2)">
        <li>在飞牛「应用设置 → 文件夹授权」中，给字幕猎手开放媒体目录的读写权限。</li>
        <li>在 <a href="#providers" data-action="go" data-view="providers">字幕库</a> 选择来源。Subf2m 和 SubtitleCat 无需登录。</li>
        <li>在 <a href="#settings" data-action="go" data-view="settings">设置</a> 添加媒体目录，保存后自动扫描。</li>
      </ol>
    </div>`;
  }

  async function loadRecentSubs() {
    const el = $("#recentSubs");
    if (!el) return;
    try {
      const data = await api("GET", "/api/subtitles?limit=8");
      const items = data.items || [];
      if (!items.length) { el.innerHTML = `<div class="muted small" style="padding:8px 0">暂无下载记录</div>`; return; }
      el.innerHTML = items.map((s) => `<div style="padding:8px 0;border-bottom:1px dashed var(--border)">
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <span class="pill ${s.manual ? "purple" : "green"}">${s.manual ? "手动" : "自动"}</span>
          <span class="pill blue">${esc(langLabel(s.language))}</span>
          <strong style="font-size:13px;word-break:break-all">${esc(basename(s.file_path))}</strong>
        </div>
        <div class="muted small" style="margin-top:3px">${esc(s.provider_name || s.provider || "")} · ${esc(fmtShortTime(s.downloaded_at))} · ${esc(s.release_name || "")}</div>
      </div>`).join("");
    } catch (err) {
      el.innerHTML = `<div class="muted small">加载失败：${esc(err.message)}</div>`;
    }
  }

  async function loadRecentLogs() {
    const el = $("#recentLogs");
    if (!el) return;
    try {
      const data = await api("GET", "/api/logs?limit=8");
      const items = data.items || [];
      if (!items.length) { el.innerHTML = `<div class="muted small" style="padding:8px 0">暂无日志</div>`; return; }
      el.innerHTML = items.map((ev) => `<div style="display:flex;gap:8px;padding:7px 0;border-bottom:1px dashed var(--border);font-size:12.5px">
        <span class="muted mono" style="flex:0 0 auto">${esc(fmtShortTime(ev.ts))}</span>
        <span class="lvl ${esc(ev.level)}">${esc(ev.level)}</span>
        <span style="flex:1;min-width:0;word-break:break-word">${esc(ev.message)}</span>
      </div>`).join("");
    } catch (err) {
      el.innerHTML = `<div class="muted small">加载失败：${esc(err.message)}</div>`;
    }
  }

  // ------------------------------------------------------------------
  // 扫描按钮
  // ------------------------------------------------------------------
  async function doScan(full) {
    const btn = full ? $("#btnScanFull") : $("#btnScanInc");
    const oldText = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "正在启动…"; }
    try {
      const data = await api("POST", "/api/scan", { full: !!full });
      toast(data.message || "已开始扫描", "ok");
      await refreshStats();
    } catch (err) {
      toast(err.message, err.status === 409 ? "warn" : "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = oldText; }
    }
  }

  // ------------------------------------------------------------------
  // 媒体任务
  // ------------------------------------------------------------------
  function tasksQueryString() {
    const t = state.tasks;
    const p = new URLSearchParams();
    p.set("status", t.status || "all");
    p.set("kind", t.kind || "");
    p.set("query", t.query || "");
    p.set("sort", t.sort || "updated_desc");
    p.set("page", String(t.page || 1));
    p.set("page_size", String(t.pageSize || 30));
    return p.toString();
  }

  function taskItems() {
    return (state.tasks.data && state.tasks.data.items) || [];
  }

  // 与后端 /api/tasks 的筛选参数一致（不含排序与分页）：筛选条件变化时清空选择。
  function tasksFilterKey() {
    const t = state.tasks;
    return JSON.stringify([t.status || "all", t.kind || "", (t.query || "").trim()]);
  }

  function isActiveTaskStatus(status) {
    return status === "pending" || status === "searching";
  }

  function isTaskSelected(id) {
    const mode = state.tasks.selectAll;
    const key = String(id);
    if (mode) return !mode.excluded.has(key);
    return state.tasks.selected.has(key);
  }

  function selectedTaskCount() {
    const mode = state.tasks.selectAll;
    if (mode) return Math.max(0, (mode.total || 0) - mode.excluded.size);
    return state.tasks.selected.size;
  }

  // 已选任务中正在排队或搜索的数量；未知状态不计入（后端取消时会跳过不可取消的任务）。
  function selectedActiveCount() {
    const isActive = (id) => isActiveTaskStatus(state.tasks.statusById[String(id)]);
    const mode = state.tasks.selectAll;
    if (mode) {
      let excludedActive = 0;
      mode.excluded.forEach((id) => { if (isActive(id)) excludedActive += 1; });
      return Math.max(0, (mode.active || 0) - excludedActive);
    }
    let active = 0;
    state.tasks.selected.forEach((id) => { if (isActive(id)) active += 1; });
    return active;
  }

  function clearTaskSelection() {
    state.tasks.selected.clear();
    state.tasks.selectAll = null;
  }

  function taskPageAllSelected() {
    const items = taskItems();
    return items.length > 0 && items.every((r) => isTaskSelected(r.id));
  }

  function setTaskPageSelected(select) {
    const mode = state.tasks.selectAll;
    taskItems().forEach((r) => {
      const id = String(r.id);
      if (mode) {
        if (select) mode.excluded.delete(id);
        else mode.excluded.add(id);
      } else if (select) {
        state.tasks.selected.add(id);
      } else {
        state.tasks.selected.delete(id);
      }
    });
    syncTaskSelection();
  }

  // 「全选所有」切换：未全选时按当前筛选选中全部任务（跨页）；已全选且无排除项时取消选择。
  function toggleTaskSelectAll() {
    const mode = state.tasks.selectAll;
    if (mode && mode.excluded.size === 0) {
      clearTaskSelection();
      syncTaskSelection();
      return;
    }
    const data = state.tasks.data || {};
    const total = data.total || 0;
    if (!total) {
      toast("当前筛选条件下没有任务可选", "info");
      return;
    }
    state.tasks.selected.clear();
    state.tasks.selectAll = {
      key: tasksFilterKey(),
      status: state.tasks.status || "all",
      kind: state.tasks.kind || "",
      query: (state.tasks.query || "").trim(),
      total,
      active: (data.filter_counts && data.filter_counts.active) || 0,
      excluded: new Set(),
    };
    syncTaskSelection();
  }

  function syncTaskSelection() {
    const items = taskItems();
    const total = items.length;
    let checked = 0;
    $$("#tasksTable .task-check").forEach((box) => {
      const on = isTaskSelected(box.dataset.id);
      box.checked = on;
      if (on) checked += 1;
      const tr = box.closest("tr");
      if (tr) tr.classList.toggle("selected", on);
    });
    const all = $("#taskAllCheck");
    if (all) {
      all.checked = total > 0 && checked === total;
      all.indeterminate = checked > 0 && checked < total;
      all.disabled = total === 0;
    }
    const count = selectedTaskCount();
    const busy = !!state.tasks.cancelling;
    const btnPage = $("#taskSelectPageBtn");
    if (btnPage) {
      btnPage.textContent = total > 0 && checked === total ? "取消当页" : "全选当页";
      btnPage.disabled = total === 0 || busy;
    }
    const btnAll = $("#taskSelectAllBtn");
    if (btnAll) {
      const pureAll = !!state.tasks.selectAll && state.tasks.selectAll.excluded.size === 0;
      btnAll.textContent = pureAll ? "取消全选" : "全选所有";
      btnAll.disabled = busy || ((state.tasks.data && state.tasks.data.total) || 0) === 0;
    }
    const btnClear = $("#taskClearSelBtn");
    if (btnClear) btnClear.disabled = count === 0 || busy;
    const info = $("#taskSelInfo");
    if (info) {
      info.hidden = count === 0;
      info.textContent = count === 0 ? "" : (state.tasks.selectAll ? `已全选全部 ${count} 项` : `已选 ${count} 项`);
    }
    const btnCancel = $("#taskCancelBtn");
    if (btnCancel) {
      btnCancel.disabled = count === 0 || busy;
      btnCancel.textContent = count ? `批量取消（${count}）` : "批量取消";
    }
    const btnDelete = $("#taskDeleteBtn");
    if (btnDelete) {
      btnDelete.disabled = count === 0 || busy;
      btnDelete.textContent = count ? `批量删除（${count}）` : "批量删除";
    }
  }

  function renderTasksShell(root, keepData) {
    const counts = (state.tasks.data && state.tasks.data.counts) || (state.stats && state.stats.counts) || {};
    const tabs = [
      ["all", "全部"], ["pending", "待处理"], ["downloaded", "已下载"], ["not_found", "未找到"],
      ["failed", "失败"], ["skipped", "已跳过"], ["cancelled", "已取消"], ["ignored", "已忽略"],
    ];
    root.innerHTML = `
      <div class="tabs" id="taskTabs">
        ${tabs.map(([k, label]) => {
          const cnt = k === "all" ? (counts.all || 0) : (counts[k] || 0);
          return `<button class="tab ${state.tasks.status === k ? "active" : ""}" data-action="tasks-tab" data-status="${k}">${label}<span class="cnt">${cnt}</span></button>`;
        }).join("")}
      </div>
      <div class="card card-pad">
        <div class="toolbar">
          <input type="search" id="taskQuery" class="grow" placeholder="搜索片名、文件名或错误信息" value="${esc(state.tasks.query)}">
          <select id="taskKind">
            <option value="">全部类型</option>
            <option value="video" ${state.tasks.kind === "video" ? "selected" : ""}>视频文件</option>
            <option value="strm" ${state.tasks.kind === "strm" ? "selected" : ""}>STRM 文件</option>
          </select>
          <select id="taskSort">
            <option value="updated_desc" ${state.tasks.sort === "updated_desc" ? "selected" : ""}>最近更新</option>
            <option value="score_desc" ${state.tasks.sort === "score_desc" ? "selected" : ""}>匹配分从高到低</option>
            <option value="name_asc" ${state.tasks.sort === "name_asc" ? "selected" : ""}>片名 A→Z</option>
            <option value="name_desc" ${state.tasks.sort === "name_desc" ? "selected" : ""}>片名 Z→A</option>
          </select>
          <button class="btn" data-action="tasks-refresh">刷新</button>
          <button class="btn" data-action="tasks-retry-failed" title="重试全部失败任务">重试失败${(counts.failed || 0) ? `（${counts.failed}）` : ""}</button>
          <button class="btn" data-action="tasks-retry-not-found" title="重新搜索所有未找到字幕的任务">重试未找到${(counts.not_found || 0) ? `（${counts.not_found}）` : ""}</button>
          <button class="btn" id="taskSelectPageBtn" data-action="tasks-select-page" title="全选 / 取消全选当前页任务">全选当页</button>
          <button class="btn" id="taskSelectAllBtn" data-action="tasks-select-all" title="全选当前筛选条件下的全部任务（跨页）">全选所有</button>
          <button class="btn btn-ghost" id="taskClearSelBtn" data-action="tasks-clear-selection" title="清空已选任务" disabled>清空选择</button>
          <button class="btn btn-danger" id="taskCancelBtn" data-action="tasks-cancel-selected" title="取消勾选的排队中或搜索中任务" disabled>批量取消</button>
          <button class="btn btn-danger" id="taskDeleteBtn" data-action="tasks-delete-selected" title="删除勾选的任务记录（媒体与字幕文件保留）；排队中或搜索中的任务会跳过" disabled>批量删除</button>
          <span class="muted small" id="taskSelInfo" hidden></span>
        </div>
        <div id="tasksTable"><div class="loading">正在加载任务…</div></div>
        <div id="tasksPager"></div>
      </div>`;
    if (keepData && state.tasks.data) {
      fillTasksTable();
    } else {
      loadTasks();
    }
  }

  async function loadTasks(silent) {
    if (state.tasks.loading) {
      state.tasks.reload = true;
      return;
    }
    state.tasks.loading = true;
    if (!silent) {
      const host = $("#tasksTable");
      if (host) host.innerHTML = `<div class="loading">正在加载任务…</div>`;
    }
    try {
      const query = tasksQueryString();
      const data = await api("GET", "/api/tasks?" + query);
      if (query !== tasksQueryString()) return;
      state.tasks.data = data;
      state.tasks.error = "";
      // 记录已知任务状态，供确认框统计「正在排队或搜索」数量。
      const items = data.items || [];
      items.forEach((r) => { state.tasks.statusById[String(r.id)] = r.status; });
      // 全选所有模式沿用当前筛选快照并同步最新总数/待取消数；筛选不一致时直接清空。
      if (state.tasks.selectAll) {
        if (state.tasks.selectAll.key !== tasksFilterKey()) {
          clearTaskSelection();
        } else {
          state.tasks.selectAll.total = data.total || 0;
          state.tasks.selectAll.active = (data.filter_counts && data.filter_counts.active) || 0;
        }
      }
      if (state.view === "tasks") {
        fillTasksTable();
        // 更新标签计数
        $$("#taskTabs .tab").forEach((tab) => {
          const k = tab.dataset.status;
          const cnt = k === "all" ? (data.counts || {}).all : (data.counts || {})[k];
          const span = $(".cnt", tab);
          if (span && cnt != null) span.textContent = String(cnt);
        });
        const cnts = data.counts || {};
        const btnFail = $('[data-action="tasks-retry-failed"]');
        if (btnFail) btnFail.textContent = `重试失败${cnts.failed ? `（${cnts.failed}）` : ""}`;
        const btnNf = $('[data-action="tasks-retry-not-found"]');
        if (btnNf) btnNf.textContent = `重试未找到${cnts.not_found ? `（${cnts.not_found}）` : ""}`;
      }
    } catch (err) {
      state.tasks.error = err.message;
      if (state.view === "tasks" && !silent) {
        const host = $("#tasksTable");
        if (host) host.innerHTML = `<div class="empty"><div class="big">⚠</div>加载失败：${esc(err.message)}</div>`;
      }
    } finally {
      state.tasks.loading = false;
      if (state.tasks.reload) {
        state.tasks.reload = false;
        if (state.view === "tasks") loadTasks(!!state.tasks.data);
      }
    }
  }

  function fillTasksTable() {
    const host = $("#tasksTable");
    const pager = $("#tasksPager");
    const data = state.tasks.data;
    if (!host || !data) return;
    const items = data.items || [];
    if (!items.length) {
      host.innerHTML = `<div class="empty"><div class="big">⌕</div>
        <div>没有符合条件的媒体任务</div>
        <div class="small" style="margin-top:6px">${state.tasks.query || state.tasks.status !== "all" ? "试试切换筛选条件" : "添加媒体目录并保存后会自动扫描"}</div>
      </div>`;
    } else {
      host.innerHTML = `<div class="table-wrap"><table class="tbl responsive task-tbl">
        <thead><tr>
          <th class="col-check"><input type="checkbox" id="taskAllCheck" aria-label="全选当前页任务" title="全选 / 取消全选当前页"></th>
          <th>媒体</th><th>状态</th><th>匹配分</th><th>字幕库</th><th>字幕文件 / 说明</th><th>操作</th>
        </tr></thead>
        <tbody>${items.map(taskRowHtml).join("")}</tbody>
      </table></div>`;
    }
    syncTaskSelection();
    if (pager) {
      const total = data.total || 0;
      const page = data.page || 1;
      const size = data.page_size || 30;
      const pages = Math.max(1, Math.ceil(total / size));
      pager.innerHTML = `<div class="pager">
        <span class="muted small">共 ${total} 条 · 第 ${page} / ${pages} 页</span>
        <div class="pages">
          <button class="btn btn-sm" data-action="tasks-page" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>
          <button class="btn btn-sm" data-action="tasks-page" data-page="${page + 1}" ${page >= pages ? "disabled" : ""}>下一页</button>
          <span class="page-jump">
            跳至
            <input type="number" id="taskPageInput" class="page-input" min="1" max="${pages}" placeholder="页码" inputmode="numeric" aria-label="跳转到页码" ${pages <= 1 ? "disabled" : ""}>
            / ${pages} 页
          </span>
          <button class="btn btn-sm" data-action="tasks-jump" ${pages <= 1 ? "disabled" : ""}>跳转</button>
        </div>
      </div>`;
    }
  }

  function jumpToTaskPage() {
    const input = $("#taskPageInput");
    if (!input || input.disabled) return;
    const data = state.tasks.data || {};
    const total = data.total || 0;
    const size = data.page_size || state.tasks.pageSize || 30;
    const pages = Math.max(1, Math.ceil(total / size));
    const raw = String(input.value == null ? "" : input.value).trim();
    if (!raw) { toast("请输入要跳转的页码", "info"); input.focus(); return; }
    if (!/^\d+$/.test(raw)) { toast("请输入有效的页码", "info"); input.focus(); return; }
    const target = Math.min(pages, Math.max(1, parseInt(raw, 10)));
    const page = data.page || 1;
    if (target !== parseInt(raw, 10)) toast(`页码超出范围，已定位到第 ${target} 页`, "info");
    input.value = "";
    if (target === page) return;
    state.tasks.page = target;
    loadTasks();
  }

  function taskRowHtml(r) {
    const tags = [];
    tags.push(`<span class="pill ${r.kind === "strm" ? "cyan" : "purple"}">${r.kind === "strm" ? "STRM" : "视频"}</span>`);
    if (r.is_tv) {
      const s = r.season != null ? `S${String(r.season).padStart(2, "0")}` : "";
      const e = r.episode != null ? `E${String(r.episode).padStart(2, "0")}` : "";
      tags.push(`<span class="pill blue">剧集 ${s}${e}</span>`);
    } else {
      tags.push(`<span class="pill gray">电影</span>`);
    }
    if (r.year) tags.push(`<span class="pill gray">${r.year}</span>`);
    if (r.resolution) tags.push(`<span class="pill gray">${esc(r.resolution)}</span>`);
    if (r.kind === "video" && r.size) tags.push(`<span class="pill gray">${fmtBytes(r.size)}</span>`);
    let subCell = "";
    if (r.status === "downloaded" && r.subtitle_path) {
      subCell = `<div class="mono" style="font-size:12px;word-break:break-all">${esc(basename(r.subtitle_path))}</div>
        <div class="muted small">${esc(langLabel(r.subtitle_lang))}${r.subtitle_release ? " · " + esc(r.subtitle_release.slice(0, 70)) : ""}</div>`;
    } else if (r.status === "searching") {
      subCell = `<span class="muted small">正在搜索…</span>`;
    } else if (r.status === "pending") {
      subCell = `<span class="muted small">排队中</span>`;
    } else if (r.status === "cancelled") {
      subCell = `<span class="muted small">已取消搜索，可「重试」重新搜索或「删除」移除记录</span>`;
    } else if (r.error) {
      subCell = `<div class="err-text">${esc(r.error.slice(0, 150))}</div>`;
    } else {
      subCell = `<span class="muted small">—</span>`;
    }
    const ignoreBtn = r.status === "ignored"
      ? `<button class="btn btn-sm" data-action="task-unignore" data-id="${r.id}">恢复</button>`
      : `<button class="btn btn-sm" data-action="task-ignore" data-id="${r.id}">忽略</button>`;
    const cancellable = r.status === "pending" || r.status === "searching";
    const cancelBtn = cancellable
      ? `<button class="btn btn-sm btn-danger" data-action="task-cancel" data-id="${r.id}" title="取消该任务；正在搜索的任务会立即停止且不会写入字幕">取消</button>`
      : `<button class="btn btn-sm" data-action="task-cancel" data-id="${r.id}" disabled title="仅排队中或搜索中的任务可以取消">取消</button>`;
    const deleteBtn = r.status === "cancelled"
      ? `<button class="btn btn-sm btn-danger" data-action="task-delete" data-id="${r.id}" title="删除这条已取消的记录；媒体和已下载的字幕文件都会保留">删除</button>`
      : "";
    const selected = isTaskSelected(r.id);
    return `<tr data-id="${r.id}" class="${selected ? "selected" : ""}">
      <td class="col-check no-label">
        <input type="checkbox" class="task-check" data-id="${r.id}" ${selected ? "checked" : ""} aria-label="选择任务 ${esc(r.title || r.filename)}">
      </td>
      <td data-label="媒体" class="no-label">
        <div class="media-cell">
          <span class="mtitle">${esc(r.title || r.filename)}</span>
          <span class="mfile">${esc(r.filename)}</span>
          <span class="mtags">${tags.join("")}</span>
        </div>
      </td>
      <td data-label="状态">${statusPill(r.status)}</td>
      <td data-label="匹配分">${r.score != null ? `<span class="score ${scoreClass(r.score)}">${Number(r.score).toFixed(1)}</span>` : `<span class="muted">—</span>`}</td>
      <td data-label="字幕库">${r.provider_name ? `<span class="pill gray">${esc(r.provider_name)}</span>` : `<span class="muted">—</span>`}</td>
      <td data-label="字幕文件 / 说明">${subCell}</td>
      <td data-label="操作">
        <div class="actions">
          <button class="btn btn-sm" data-action="task-detail" data-id="${r.id}">详情</button>
          <button class="btn btn-sm" data-action="task-search" data-id="${r.id}">搜字幕</button>
          <button class="btn btn-sm btn-primary" data-action="task-retry" data-id="${r.id}">重试</button>
          ${cancelBtn}
          ${ignoreBtn}
          ${deleteBtn}
        </div>
      </td>
    </tr>`;
  }

  async function openTaskDetail(id) {
    openModal("媒体任务详情", `<div class="loading">加载中…</div>`, "");
    try {
      const data = await api("GET", `/api/tasks/${id}`);
      const m = data.item;
      const parsed = m.parsed || {};
      const bc = m.best_candidate;
      const subs = m.subtitles || [];
      const body = `
        <div class="detail-section">
          <h4>基本信息</h4>
          <dl class="kv">
            <dt>状态</dt><dd>${statusPill(m.status)} ${m.error ? `<span class="err-text">${esc(m.error)}</span>` : ""}</dd>
            <dt>片名</dt><dd><strong>${esc(m.title || "—")}</strong>${m.alt_title ? " / " + esc(m.alt_title) : ""}</dd>
            <dt>搜索标题</dt><dd>${esc([...new Set([m.title, m.alt_title, ...(parsed.aliases || [])].filter(Boolean))].join(" / ") || "—")}</dd>
            <dt>类型</dt><dd>${m.is_tv ? `剧集 S${String(m.season ?? 0).padStart(2, "0")}E${String(m.episode ?? 0).padStart(2, "0")}` : "电影"}${m.year ? ` · ${m.year} 年` : ""}${m.resolution ? ` · ${esc(m.resolution)}` : ""}${m.source ? ` · ${esc(m.source)}` : ""}${m.group_name ? ` · ${esc(m.group_name)}` : ""}</dd>
            <dt>媒体路径</dt><dd class="mono" style="font-size:12px">${esc(m.path)}</dd>
            ${m.strm_url ? `<dt>STRM 来源</dt><dd class="mono" style="font-size:12px">${esc(m.strm_url)}</dd>` : ""}
            <dt>文件大小</dt><dd>${m.kind === "strm" ? "STRM 指针文件" : fmtBytes(m.size)} · 指纹 <span class="mono">${esc(m.fingerprint || "—")}</span></dd>
            <dt>匹配结果</dt><dd>${m.score != null ? `评分 <span class="score ${scoreClass(m.score)}">${Number(m.score).toFixed(1)}</span>` : "无"}${m.provider_name ? ` · ${esc(m.provider_name)}` : ""}</dd>
            ${m.subtitle_path ? `<dt>字幕文件</dt><dd class="mono" style="font-size:12px">${esc(m.subtitle_path)}</dd>` : ""}
            ${m.subtitle_release ? `<dt>字幕发布名</dt><dd>${esc(m.subtitle_release)}</dd>` : ""}
            <dt>发现时间</dt><dd>${fmtTime(m.discovered_at)}</dd>
            <dt>上次扫描</dt><dd>${fmtTime(m.last_scan_at)}</dd>
            <dt>上次搜索</dt><dd>${fmtTime(m.last_search_at)}</dd>
            <dt>尝试次数</dt><dd>${m.attempts || 0}${m.force ? " · 已标记强制重搜" : ""}</dd>
          </dl>
        </div>
        ${bc ? `<div class="detail-section">
          <h4>最佳 / 最接近的候选字幕</h4>
          <dl class="kv">
            <dt>候选标题</dt><dd>${esc(bc.title || "—")} ${bc.provider_name ? `<span class="pill gray">${esc(bc.provider_name)}</span>` : ""}</dd>
            <dt>发布名</dt><dd class="mono" style="font-size:12px">${esc(bc.release_name || "—")}</dd>
            <dt>语言 / 格式</dt><dd>${esc(langLabel(bc.language))} · ${esc((bc.fmt || "srt").toUpperCase())}${bc.downloads ? ` · 热度 ${bc.downloads}` : ""}</dd>
            <dt>匹配分</dt><dd>${bc.score != null ? `<span class="score ${scoreClass(bc.score)}">${Number(bc.score).toFixed(1)}</span>` : "—"}${bc.reject_reason ? ` <span class="err-text">（${esc(bc.reject_reason)}）</span>` : ""}</dd>
            ${bc.page_url ? `<dt>来源页面</dt><dd><a href="${esc(bc.page_url)}" target="_blank" rel="noopener">${esc(bc.page_url)}</a></dd>` : ""}
          </dl>
        </div>` : ""}
        <div class="detail-section">
          <h4>下载记录（${subs.length}）</h4>
          ${subs.length ? subs.map((s) => `<div style="padding:7px 0;border-bottom:1px dashed var(--border);font-size:12.5px">
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
              <span class="pill ${s.manual ? "purple" : "green"}">${s.manual ? "手动" : "自动"}</span>
              <span class="pill blue">${esc(s.language_label || langLabel(s.language))}</span>
              <span class="mono" style="word-break:break-all">${esc(s.file_path)}</span>
            </div>
            <div class="muted small" style="margin-top:2px">${esc(s.provider_name || s.provider)} · 评分 ${s.score ?? "—"} · ${esc(fmtTime(s.downloaded_at))} · ${esc(s.release_name || "")}</div>
          </div>`).join("") : `<div class="muted small">暂无下载记录</div>`}
        </div>
        <div class="detail-section">
          <h4>解析信息</h4>
          <div class="detail-pre">${esc(JSON.stringify(parsed, null, 2))}</div>
        </div>`;
      const foot = `
        <button class="btn btn-danger" data-action="task-delete" data-id="${m.id}">删除记录</button>
        <span style="flex:1"></span>
        <button class="btn" data-action="task-detail-search" data-id="${m.id}">手动搜索</button>
        <button class="btn" data-action="task-detail-full" data-id="${m.id}">全量重搜</button>
        <button class="btn btn-primary" data-action="task-detail-retry" data-id="${m.id}">重试</button>`;
      if ($("#modalRoot").hidden) return;
      updateModalBody(body);
      updateModalFoot(foot);
    } catch (err) {
      updateModalBody(`<div class="empty">加载失败：${esc(err.message)}</div>`);
    }
  }

  async function retryTask(id, full) {
    if (full && state.stats?.settings?.overwrite_existing) {
      const ok = await confirmDialog("全量重搜", "已开启覆盖，重搜可能替换同名字幕。继续吗？", "重新搜索", true);
      if (!ok) return;
    }
    try {
      await api("POST", `/api/tasks/${id}/retry`, { full: !!full });
      state.tasks.statusById[String(id)] = "pending";
      toast(full ? "已安排全量重搜" : "已加入重试队列", "ok");
      closeModal();
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
      else if (state.view === "dashboard") loadRecentLogs();
    } catch (err) { toast(err.message, "err"); }
  }

  async function retryGroup(status, skipConfirm = false) {
    const failed = status === "failed";
    const label = failed ? "失败" : "未找到";
    const count = state.tasks.data?.counts?.[status] ?? state.stats?.counts?.[status] ?? 0;
    if (!skipConfirm) {
      if (!count) { toast("没有需要重试的任务", "info"); return; }
      const ok = await confirmDialog(
        failed ? "重试失败任务" : "重新搜索",
        `重新搜索全部 <b>${count}</b> 个「${label}」任务？已移除的文件会跳过。`,
        failed ? "全部重试" : "重新搜索", false
      );
      if (!ok) return;
    }
    try {
      const path = failed ? "retry-failed" : "retry-not-found";
      const data = await api("POST", `/api/tasks/${path}`);
      closeModal();
      const skipped = data.skipped ? `，跳过 ${data.skipped} 个` : "";
      toast(data.total ? `已加入队列 ${data.retried} 个${skipped}` : "没有需要重试的任务", data.retried ? "ok" : "info");
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
      else if (state.view === "dashboard") loadRecentLogs();
    } catch (err) { toast(err.message, "err"); }
  }

  async function cancelTask(id) {
    try {
      const data = await api("POST", `/api/tasks/${id}/cancel`);
      if (data.cancelled) {
        state.tasks.statusById[String(id)] = "cancelled";
        state.tasks.selected.delete(String(id));
        toast("已取消任务，正在进行的搜索不会写入字幕", "ok");
      } else {
        toast(data.message || "任务当前不在搜索队列中，无法取消", "info");
      }
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
    } catch (err) { toast(err.message, "err"); }
  }

  async function cancelSelectedTasks() {
    if (state.tasks.cancelling) return;
    const count = selectedTaskCount();
    if (!count) { toast("请先勾选要取消的任务", "info"); return; }
    const active = selectedActiveCount();
    const ok = await confirmDialog(
      "批量取消任务",
      `取消选中的 <b>${count}</b> 个任务？<br>其中 <b>${active}</b> 个正在排队或搜索，将立即停止且不会写入字幕；已下载的字幕不受影响。`,
      "取消任务", true
    );
    if (!ok) return;
    const mode = state.tasks.selectAll;
    let payload;
    if (mode) {
      payload = {
        all: true,
        status: mode.status,
        kind: mode.kind,
        query: mode.query,
        exclude: Array.from(mode.excluded).map(Number).filter((n) => Number.isFinite(n) && n > 0),
      };
    } else {
      payload = {
        ids: Array.from(state.tasks.selected).map(Number).filter((n) => Number.isFinite(n) && n > 0),
      };
    }
    state.tasks.cancelling = true;
    syncTaskSelection();
    try {
      const data = await api("POST", "/api/tasks/cancel", payload);
      clearTaskSelection();
      const skipped = data.skipped ? `，跳过 ${data.skipped} 个非搜索中任务` : "";
      if (data.cancelled) toast(`已取消 ${data.cancelled} 个任务${skipped}`, "ok");
      else toast(`没有可取消的任务${skipped}`, "info");
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.tasks.cancelling = false;
      if (state.view === "tasks") syncTaskSelection();
    }
  }

  async function deleteSelectedTasks() {
    if (state.tasks.cancelling) return;
    const count = selectedTaskCount();
    if (!count) { toast("请先勾选要删除的任务", "info"); return; }
    const active = selectedActiveCount();
    const ok = await confirmDialog(
      "批量删除任务记录",
      `删除选中的 <b>${count}</b> 条任务记录？<br>媒体文件和已下载的字幕都会保留；` +
      (active ? `其中 <b>${active}</b> 个正在排队或搜索，将跳过（需先取消再删除）。` : "记录删除后不可恢复。"),
      "删除记录", true
    );
    if (!ok) return;
    const mode = state.tasks.selectAll;
    let payload;
    if (mode) {
      payload = {
        all: true,
        status: mode.status,
        kind: mode.kind,
        query: mode.query,
        exclude: Array.from(mode.excluded).map(Number).filter((n) => Number.isFinite(n) && n > 0),
      };
    } else {
      payload = {
        ids: Array.from(state.tasks.selected).map(Number).filter((n) => Number.isFinite(n) && n > 0),
      };
    }
    state.tasks.cancelling = true;
    syncTaskSelection();
    try {
      const data = await api("POST", "/api/tasks/delete", payload);
      clearTaskSelection();
      const skipped = data.skipped ? `，跳过 ${data.skipped} 个排队中或搜索中的任务` : "";
      if (data.deleted) toast(`已删除 ${data.deleted} 条记录${skipped}`, "ok");
      else toast(`没有可删除的记录${skipped}`, "info");
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.tasks.cancelling = false;
      if (state.view === "tasks") syncTaskSelection();
    }
  }

  async function ignoreTask(id, ignore) {
    try {
      await api("POST", `/api/tasks/${id}/${ignore ? "ignore" : "unignore"}`);
      state.tasks.statusById[String(id)] = ignore ? "ignored" : "pending";
      if (ignore) state.tasks.selected.delete(String(id));
      toast(ignore ? "已忽略该媒体" : "已恢复该任务", "ok");
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
    } catch (err) { toast(err.message, "err"); }
  }

  async function deleteTask(id) {
    const ok = await confirmDialog("删除记录", "删除这条记录？媒体和字幕文件都会保留。", "删除", true);
    if (!ok) return;
    try {
      await api("DELETE", `/api/tasks/${id}`);
      state.tasks.selected.delete(String(id));
      if (state.tasks.selectAll) state.tasks.selectAll.excluded.delete(String(id));
      delete state.tasks.statusById[String(id)];
      toast("记录已删除", "ok");
      closeModal();
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
    } catch (err) { toast(err.message, "err"); }
  }

  function taskToManualSearch(id) {
    const data = state.tasks.data;
    let row = data && (data.items || []).find((x) => String(x.id) === String(id));
    closeModal();
    state.manual = { ...state.manual, loading: false, form: {
      title: row?.title || "", alt_title: row?.alt_title || "", year: row?.year ?? "",
      is_tv: !!row?.is_tv, season: row?.season ?? "", episode: row?.episode ?? "",
    }};
    state.manual.mediaId = Number(id);
    state.manual.mediaLabel = row ? (row.title || row.filename) : `任务 #${id}`;
    state.manual.mediaFile = row ? row.filename : "";
    state.manual.result = null;
    state.manual.error = "";
    state.manual.downloaded = {};
    state.manual.downloading = {};
    if (location.hash === "#manual") {
      state.view = "manual";
      renderView();
    } else {
      location.hash = "#manual";
    }
    if (!row || row.title) doManualSearch(true);
  }

  // ------------------------------------------------------------------
  // 手动搜索
  // ------------------------------------------------------------------
  function renderManual(root) {
    const m = state.manual;
    const meta = state.settingsMeta;
    const allLangs = meta?.valid_languages || Object.keys(LANG_SHORT);
    const selected = m.languages || ((meta && meta.settings && meta.settings.languages) || ["zh-Hans", "zh-Hant", "en"]);
    m.languages = selected;
    const linked = !!m.mediaId;
    const f = m.form;
    const banner = linked ? `<div class="shared-box" style="margin:0 0 12px;display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap">
        <div><strong>关联任务：</strong>${esc(m.mediaLabel)} <span class="muted small">${esc(m.mediaFile || "")}</span><div class="muted small">可临时修改片名和季集。字幕仍保存到原视频目录。</div></div>
        <button class="btn btn-sm" type="button" data-action="manual-clear-media">取消关联</button>
      </div>` : "";
    root.innerHTML = `
      <div class="card search-form section">
        <form id="manualForm" autocomplete="off">
          ${banner}
          <div class="form-row">
            <label class="field"><span class="lbl">片名 *</span>
              <input type="text" data-mfield="title" placeholder="例如 流浪地球2" value="${esc(f.title)}"></label>
            <label class="field"><span class="lbl">别名或英文名</span>
              <input type="text" data-mfield="alt_title" placeholder="例如 The Wandering Earth II" value="${esc(f.alt_title)}"></label>
            <label class="field"><span class="lbl">年份（可选）</span>
              <input type="number" data-mfield="year" min="1900" max="2100" placeholder="2023" value="${esc(f.year)}"></label>
            <label class="field"><span class="lbl">类型</span>
              <select data-mfield="is_tv">
                <option value="0" ${!f.is_tv ? "selected" : ""}>电影</option>
                <option value="1" ${f.is_tv ? "selected" : ""}>剧集</option>
              </select></label>
            <label class="field manual-tv ${f.is_tv ? "" : "hidden"}"><span class="lbl">季数</span>
              <input type="number" data-mfield="season" min="0" max="99" placeholder="1" value="${esc(f.season)}"></label>
            <label class="field manual-tv ${f.is_tv ? "" : "hidden"}"><span class="lbl">集数</span>
              <input type="number" data-mfield="episode" min="0" max="9999" placeholder="1" value="${esc(f.episode)}"></label>
          </div>
          <div style="margin-top:13px">
            <div class="lbl" style="font-size:12.5px;color:var(--text-2);font-weight:600;margin-bottom:6px">搜索语言</div>
            <div class="lang-checks">
              ${allLangs.map((l) => `<label class="chk"><input type="checkbox" class="m-lang" value="${l}" ${selected.includes(l) ? "checked" : ""}><span>${esc(langLabel(l))}</span></label>`).join("")}
            </div>
          </div>
          <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">
            <button class="btn btn-primary" type="submit" id="manualSubmitBtn" ${m.loading ? "disabled" : ""}>${m.loading ? "搜索中…" : "搜索字幕"}</button>
            <button class="btn" type="button" data-action="manual-reset">重置</button>
          </div>
        </form>
      </div>
      <div id="manualResult">${renderManualResult()}</div>`;
  }

  function scoreDetailText(detail) {
    if (!detail || typeof detail !== "object") return "";
    const labelMap = {
      title: "片名", year: "年份", group: "制作组", resolution: "分辨率", source: "片源",
      language: "语言", episode: "季集", popularity: "热度",
    };
    return Object.keys(labelMap).filter((k) => typeof detail[k] === "number")
      .map((k) => `${labelMap[k]} ${detail[k]}`).join(" · ");
  }

  function candidateCardHtml(c, rejected) {
    const uid = esc(c.uid);
    const downloading = !!state.manual.downloading[c.uid];
    const done = state.manual.downloaded[c.uid];
    const scoreTxt = rejected || c.score < 0 ? "×" : Number(c.score).toFixed(1);
    const cls = c.score < 0 ? "low" : scoreClass(c.score);
    const names = (c.release_names || []).filter((n) => n && n !== c.release_name).slice(0, 2);
    const meta = [];
    meta.push(`<span class="pill blue">${esc(c.language_label || langLabel(c.language))}</span>`);
    meta.push(`<span class="pill gray">${esc(c.provider_name || c.provider)}</span>`);
    if (c.fmt) meta.push(`<span class="pill gray">${esc(String(c.fmt).toUpperCase())}</span>`);
    if (c.downloads) meta.push(`<span class="pill gray">热度 ${c.downloads}</span>`);
    if (c.is_tv && c.season != null && c.episode != null) meta.push(`<span class="pill cyan">S${String(c.season).padStart(2, "0")}E${String(c.episode).padStart(2, "0")}</span>`);
    if (c.uploader) meta.push(`<span class="muted small">上传者 ${esc(c.uploader)}</span>`);
    const detail = rejected ? "" : scoreDetailText(c.score_detail);
    const side = rejected ? "" : `<div class="cand-side">
        ${done ? `<span class="pill green">已下载</span><span class="muted small" style="word-break:break-all;max-width:180px;text-align:right">${esc(basename(done.file_path))}</span>`
          : `<button class="btn btn-primary btn-sm" data-action="manual-download" data-uid="${uid}" ${downloading ? "disabled" : ""}>${downloading ? "下载中…" : "下载"}</button>`}
      </div>`;
    return `<div class="cand ${rejected ? "rejected" : ""}">
      <div class="cand-score"><div class="num score ${cls}">${scoreTxt}</div><div class="cap">${rejected ? "已排除" : "匹配分"}</div></div>
      <div class="cand-main">
        <div class="cand-title">${esc(c.title || "—")}</div>
        ${c.release_name ? `<div class="cand-release">${esc(c.release_name)}</div>` : ""}
        ${names.length ? `<div class="cand-note">其他发布名：${names.map(esc).join(" ｜ ")}</div>` : ""}
        <div class="cand-meta">${meta.join("")}</div>
        ${c.reject_reason ? `<div class="err-text">排除原因：${esc(c.reject_reason)}</div>` : ""}
        ${c.note ? `<div class="cand-note">${esc(c.note)}</div>` : ""}
        ${detail ? `<div class="cand-detail">评分明细：${esc(detail)}</div>` : ""}
      </div>
      ${side}
    </div>`;
  }

  function renderManualResult() {
    const m = state.manual;
    if (m.loading) return `<div class="card"><div class="loading">正在搜索字幕…</div></div>`;
    if (m.error) return `<div class="card"><div class="empty"><div class="big">⚠</div>${esc(m.error)}</div></div>`;
    const r = m.result;
    if (!r) return `<div class="card"><div class="empty"><div class="big">⌕</div><div>输入片名，或在媒体任务中点「搜字幕」</div><div class="small muted" style="margin-top:6px">搜索结果按匹配分排序</div></div></div>`;
    const errs = r.errors || [];
    const cands = r.candidates || [];
    const rej = r.rejected || [];
    const errHtml = errs.length ? `<div class="card card-pad section" style="border-color:#fde68a;background:var(--warn-soft)">
      <div style="font-weight:650;margin-bottom:6px;color:#92400e">${errs.length} 个字幕库请求失败</div>
      ${errs.map((e) => `<div style="font-size:12.5px;color:#92400e;padding:2px 0">• <strong>${esc(e.name)}</strong>：${esc(e.message)}</div>`).join("")}
    </div>` : "";
    return `${errHtml}
      <div class="card card-pad">
        <div class="card-head" style="margin-bottom:10px">
          <h3>搜索结果：${esc(r.media.title || "")}</h3>
          <span class="muted small">共 ${r.total} 条 · 显示 ${cands.length} 条匹配结果</span>
        </div>
        ${cands.length ? `<div class="cand-list">${cands.map((c) => candidateCardHtml(c, false)).join("")}</div>`
          : `<div class="empty"><div class="big">∅</div>未找到匹配字幕<div class="small muted" style="margin-top:6px">试试其他片名，或核对年份和季集</div></div>`}
        ${rej.length ? `<details class="rej-box"><summary>未匹配的字幕（${rej.length}）</summary>
          <div class="cand-list" style="margin-top:8px">${rej.map((c) => candidateCardHtml(c, true)).join("")}</div></details>` : ""}
      </div>`;
  }

  async function doManualSearch(useDetected = false) {
    const m = state.manual;
    if (m.loading) return;
    const langEls = $$(".m-lang");
    const langs = langEls.length
      ? langEls.filter((el) => el.checked).map((el) => el.value)
      : (m.languages || ((state.settingsMeta && state.settingsMeta.settings.languages) || ["zh-Hans", "zh-Hant", "en"]));
    if (!langs.length) { toast("请选择字幕语言", "warn"); return; }
    m.languages = langs;
    const payload = { languages: langs };
    if (m.mediaId) payload.media_id = m.mediaId;
    if (!m.mediaId || !useDetected) {
      const f = m.form;
      if (!f.title.trim() && !f.alt_title.trim()) { toast("请输入片名", "warn"); return; }
      payload.title = f.title.trim() || f.alt_title.trim();
      payload.alt_title = f.alt_title.trim();
      payload.is_tv = !!f.is_tv;
      if (f.year) payload.year = Number(f.year) || undefined;
      if (f.is_tv) {
        if (f.season !== "") payload.season = Number(f.season);
        if (f.episode !== "") payload.episode = Number(f.episode);
      }
    }
    m.loading = true;
    m.error = "";
    m.result = null;
    m.downloaded = {};
    m.downloading = {};
    if (state.view === "manual") {
      const btn = $("#manualSubmitBtn");
      if (btn) { btn.disabled = true; btn.textContent = "搜索中…"; }
      const host = $("#manualResult");
      if (host) host.innerHTML = renderManualResult();
    }
    try {
      const data = await api("POST", "/api/search", payload);
      m.result = data.result;
    } catch (err) {
      m.error = err.message;
    } finally {
      m.loading = false;
      if (state.manual === m && state.view === "manual") {
        const btn = $("#manualSubmitBtn");
        if (btn) { btn.disabled = false; btn.textContent = "搜索字幕"; }
        const host = $("#manualResult");
        if (host) host.innerHTML = renderManualResult();
      }
    }
  }

  async function downloadCandidate(uid) {
    const m = state.manual;
    if (!m.result || m.downloading[uid]) return;
    m.downloading[uid] = true;
    updateCandidateButton(uid, true);
    try {
      const data = await api("POST", "/api/search/download", { search_id: m.result.search_id, uid });
      m.downloaded[uid] = { file_path: data.file_path, language: data.language };
      toast(`已下载：${basename(data.file_path)}（${data.language_label || langLabel(data.language)} · ${data.provider_name || ""}）`, "ok");
      if (m.mediaId) await refreshStats();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      delete m.downloading[uid];
      if (state.view === "manual") {
        const host = $("#manualResult");
        if (host) host.innerHTML = renderManualResult();
      }
    }
  }

  function updateCandidateButton(uid, downloading) {
    const btn = document.querySelector(`[data-action="manual-download"][data-uid="${CSS.escape(uid)}"]`);
    if (btn) {
      btn.disabled = downloading;
      btn.textContent = downloading ? "下载中…" : "下载";
    }
  }

  // ------------------------------------------------------------------
  // 字幕库
  // ------------------------------------------------------------------
  function renderProviders(root) {
    if (!state.providers.items && !state.providers.loading) loadProviders();
    root.innerHTML = `<div id="providerGrid">${state.providers.items ? renderProviderGrid() : `<div class="loading">加载字幕库配置…</div>`}</div>`;
  }

  async function loadProviders() {
    state.providers.loading = true;
    try {
      const data = await api("GET", "/api/providers");
      state.providers.items = data.items || [];
      state.providers.loading = false;
      if (state.view === "providers") {
        const grid = $("#providerGrid");
        if (grid) grid.innerHTML = renderProviderGrid();
      }
    } catch (err) {
      state.providers.loading = false;
      if (state.view === "providers") {
        const grid = $("#providerGrid");
        if (grid) grid.innerHTML = `<div class="empty">加载失败：${esc(err.message)}</div>`;
      }
    }
  }

  function renderProviderGrid() {
    const items = state.providers.items || [];
    return `<div class="provider-grid">${items.map(providerCardHtml).join("")}</div>`;
  }

  function providerCardHtml(p) {
    const cfg = p.config || {};
    const sec = p.secrets_set || {};
    const testRes = state.providers.tests[p.id];
    const missingKey = cfg.enabled && p.required_secret && !sec[p.required_secret];
    const fields = (p.fields || []).map((f) => {
      const isSecret = !!f.secret;
      const val = isSecret ? "" : (cfg[f.key] || "");
      const ph = isSecret && sec[f.key] ? "留空保留原值" : (f.placeholder || "");
      const tag = isSecret ? (sec[f.key] ? `<span class="secret-tag">已设置</span>` : `<span class="muted small">未设置</span>`) : "";
      const input = f.type === "textarea"
        ? `<textarea data-pf="${esc(f.key)}" placeholder="${esc(ph)}" autocomplete="off">${esc(val)}</textarea>`
        : `<input type="${f.type === "password" ? "password" : "text"}" data-pf="${esc(f.key)}" placeholder="${esc(ph)}" value="${esc(val)}" autocomplete="off" spellcheck="false">`;
      return `<label class="field"><span class="lbl">${esc(f.label)} ${tag}</span>${input}</label>`;
    }).join("");
    const u = p.usage || {};
    return `<div class="card provider-card" data-provider="${esc(p.id)}">
      <div class="provider-head">
        <div style="flex:1;min-width:0">
          <div class="pname">${esc(p.name)} <span class="pill ${p.id === "zimuku" ? "amber" : "blue"}">${esc(p.badge || "")}</span></div>
          <div class="muted small" style="margin-top:2px"><a href="${esc(p.homepage)}" target="_blank" rel="noopener">${esc(p.homepage)}</a></div>
        </div>
        <label class="switch" title="启用 / 停用该字幕库">
          <input type="checkbox" data-pf-enabled ${cfg.enabled ? "checked" : ""}>
          <span class="track"></span>
        </label>
      </div>
      <div class="provider-desc">${esc(p.description || "")}${missingKey ? " 填写密钥后参与搜索。" : ""}</div>
      ${p.auth_hint ? `<div class="provider-hint">${esc(p.auth_hint)}</div>` : ""}
      <div class="provider-fields">${fields}</div>
      ${testRes ? `<div class="test-result ${testRes.ok ? "ok" : "err"}">${testRes.ok ? "✓ " : "✗ "}${esc(testRes.message || "")}</div>` : ""}
      <div class="provider-foot">
        <button class="btn btn-primary btn-sm" data-action="provider-save" data-pid="${esc(p.id)}">保存</button>
        <button class="btn btn-sm" data-action="provider-test" data-pid="${esc(p.id)}">测试连接</button>
        ${p.id === "subhd" ? `<button class="btn btn-sm" data-action="provider-subhd-wechat" data-pid="subhd" title="查看微信验证码">微信验证</button>` : ""}
        <span style="flex:1"></span>
        <span class="provider-usage">搜索 ${u.searched || 0} · 下载 ${u.downloaded || 0} · 失败 ${u.failed || 0}</span>
      </div>
    </div>`;
  }

  async function saveProvider(pid) {
    const card = document.querySelector(`[data-provider="${CSS.escape(pid)}"]`);
    if (!card) return;
    const item = (state.providers.items || []).find((x) => x.id === pid);
    const spec = item || {};
    const payload = {};
    payload.enabled = $("[data-pf-enabled]", card).checked;
    (spec.fields || []).forEach((f) => {
      const input = $(`[data-pf="${f.key}"]`, card);
      if (!input) return;
      const v = input.value.trim();
      if (f.secret && !v) return; // 留空保持原值
      payload[f.key] = v;
    });
    const btn = $(`[data-action="provider-save"][data-pid="${CSS.escape(pid)}"]`, card);
    if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
    try {
      const data = await api("POST", `/api/providers/${pid}`, payload);
      const idx = (state.providers.items || []).findIndex((x) => x.id === pid);
      if (idx >= 0 && data.item) state.providers.items[idx] = { ...state.providers.items[idx], ...data.item };
      delete state.providers.tests[pid];
      toast(`${data.item?.name || pid} 已保存`, "ok");
      if (card.isConnected && idx >= 0) card.outerHTML = providerCardHtml(state.providers.items[idx]);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "保存"; }
    }
  }

  async function openSubhdWechat() {
    clearSubhdWechatTimer();
    openModal("SubHD 微信验证", `<div class="loading">正在获取验证码…</div>`, `<button class="btn" data-close="1">关闭</button>`);
    try {
      const data = await api("POST", "/api/providers/subhd/wechat/start");
      if (data.verified) {
        updateModalBody(`<div class="test-result ok" style="display:block;padding:14px 16px;line-height:1.9;font-size:14px">✓ ${esc(data.message || "微信验证已通过")}</div>`);
        updateModalFoot(`<button class="btn" data-close="1">关闭</button><button class="btn btn-primary" data-action="tasks-retry-failed-modal">重试失败任务</button>`);
        return;
      }
      const qr = `${data.qr_url || "/api/providers/subhd/wechat/qr"}?t=${Date.now()}`;
      updateModalBody(`
        <div style="display:flex;gap:20px;flex-wrap:wrap;align-items:flex-start">
          <div style="text-align:center;flex:0 0 168px">
            <img src="${esc(qr)}" alt="SubHD 公众号二维码" style="width:160px;height:160px;border-radius:12px;border:1px solid var(--border,#e5e7eb);display:block;margin:0 auto 6px">
            <div class="muted small">公众号「火星研究社」</div>
          </div>
          <div style="flex:1;min-width:230px;font-size:13.5px;line-height:1.9">
            <div>微信扫码关注「火星研究社」，向公众号发送以下验证码。</div>
            <div style="margin:10px 0;text-align:center"><span class="mono" style="font-size:30px;font-weight:800;letter-spacing:6px;color:#e5484d;background:var(--panel-2,#f5f7fa);padding:6px 14px;border-radius:10px;display:inline-block">${esc(data.code || "")}</span></div>
            <div>验证码约 ${Math.ceil((data.expires_in || 295) / 60)} 分钟有效，发送后自动验证。</div>
            <div id="subhdWechatStatus" class="muted small" style="margin-top:8px">等待验证…</div>
          </div>
        </div>`);
      updateModalFoot(`<button class="btn" data-action="provider-subhd-wechat">刷新验证码</button><button class="btn" data-close="1">关闭</button>`);
      startSubhdWechatPoll();
    } catch (err) {
      updateModalBody(`<div class="empty">${esc(err.message)}</div>`);
      updateModalFoot(`<button class="btn" data-action="provider-subhd-wechat">重试</button><button class="btn" data-close="1">关闭</button>`);
    }
  }

  function startSubhdWechatPoll() {
    clearSubhdWechatTimer();
    let busy = false;
    state.subhdWechatTimer = setInterval(async () => {
      if ($("#modalRoot").hidden || !$("#subhdWechatStatus")) { clearSubhdWechatTimer(); return; }
      if (busy) return;
      busy = true;
      try {
        const st = await api("GET", "/api/providers/subhd/wechat/status");
        const el = $("#subhdWechatStatus");
        if (!el) { clearSubhdWechatTimer(); return; }
        if (st.verified) {
          clearSubhdWechatTimer();
          updateModalBody(`<div class="test-result ok" style="display:block;padding:14px 16px;line-height:1.9;font-size:14px">微信验证已通过，可以重试下载。</div>`);
          updateModalFoot(`<button class="btn" data-close="1">关闭</button><button class="btn btn-primary" data-action="tasks-retry-failed-modal">重试失败任务</button>`);
          toast("SubHD 验证通过", "ok");
          await refreshStats();
        } else {
          el.textContent = "等待验证…";
        }
      } catch (err) {
        const el = $("#subhdWechatStatus");
        if (el) el.textContent = "检测失败：" + err.message;
      } finally { busy = false; }
    }, 3000);
  }

  async function testProvider(pid) {
    const card = document.querySelector(`[data-provider="${CSS.escape(pid)}"]`);
    const btn = card ? $(`[data-action="provider-test"][data-pid="${CSS.escape(pid)}"]`, card) : null;
    if (card?.dataset.dirty) {
      toast("请先保存该字幕库，再测试连接", "warn");
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = "测试中…"; }
    try {
      const data = await api("POST", `/api/providers/${pid}/test`);
      state.providers.tests[pid] = data.result || { ok: false, message: "无返回" };
    } catch (err) {
      state.providers.tests[pid] = { ok: false, message: err.message };
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "测试连接"; }
      if (card?.isConnected && !card.dataset.dirty) {
        const result = state.providers.tests[pid];
        const box = $(".test-result", card) || document.createElement("div");
        box.className = "test-result " + (result.ok ? "ok" : "err");
        box.textContent = result.message;
        $(".provider-foot", card).before(box);
      }
    }
  }

  // ------------------------------------------------------------------
  // 设置
  // ------------------------------------------------------------------
  function newSettingsDraft(cfg) {
    return { ...cfg, tmdb_api_key: "", fnos_password: "", fnos_secret: "", fnos_api_key: "" };
  }

  async function loadSettingsData() {
    state.settingsLoading = true;
    try {
      const data = await api("GET", "/api/settings");
      state.settingsMeta = data;
      state.settingsDraft = newSettingsDraft(data.settings);
      const paths = (state.settingsDraft.media_dirs || []).slice();
      if (state.settingsDraft.manual_dir) paths.push(state.settingsDraft.manual_dir);
      await refreshDirChecks(paths);
    } catch (err) {
      toast("加载设置失败：" + err.message, "err");
    } finally {
      state.settingsLoading = false;
    }
  }

  async function refreshDirChecks(paths) {
    const uniq = Array.from(new Set((paths || []).filter((p) => p && p.startsWith("/"))));
    await Promise.all(uniq.map(async (p) => {
      if (state.dirChecks[p]) return;
      try {
        const data = await api("POST", "/api/fs/check", { path: p });
        state.dirChecks[p] = data.result;
      } catch (err) {
        state.dirChecks[p] = { exists: false, readable: false, writable: false, message: err.message };
      }
    }));
  }

  function renderSettings(root) {
    if (!state.settingsMeta || !state.settingsDraft) {
      root.innerHTML = `<div class="loading">加载设置中…</div>`;
      if (!state.settingsLoading) {
        loadSettingsData().then(() => { if (state.view === "settings" && state.settingsDraft) renderSettings(root); });
      }
      return;
    }
    const meta = state.settingsMeta;
    const d = state.settingsDraft;
    const numItem = (key, title, desc, min, max, step) => `
      <div class="set-item">
        <div class="si-text"><div class="si-title">${title}</div><div class="si-desc">${desc}</div></div>
        <div class="si-ctrl"><input type="number" data-setting="${key}" min="${min}" max="${max}" step="${step || 1}" value="${esc(d[key])}"></div>
      </div>`;
    const switchItem = (key, title, desc) => `
      <div class="set-item">
        <div class="si-text"><div class="si-title">${title}</div><div class="si-desc">${desc}</div></div>
        <div class="si-ctrl" style="width:auto"><label class="switch"><input type="checkbox" data-setting="${key}" ${d[key] ? "checked" : ""}><span class="track"></span></label></div>
      </div>`;
    const langs = meta.valid_languages || Object.keys(LANG_SHORT);
    const dirs = (d.media_dirs || []).map((p) => {
      const c = state.dirChecks[p];
      let tag = `<span class="pill gray">检查中…</span>`;
      if (c) {
        if (!c.exists) tag = `<span class="pill red">${esc(c.message || "目录不可用")}</span>`;
        else if (!c.is_dir) tag = `<span class="pill red">不是目录</span>`;
        else if (!c.readable) tag = `<span class="pill red">无读取权限</span>`;
        else if (!c.writable) tag = `<span class="pill amber">只读（无法写入字幕）</span>`;
        else tag = `<span class="pill green">可读写</span>`;
      }
      return `<div class="dir-item">
        <span class="dpath">${esc(p)}</span>
        <span class="dstate">${tag}</span>
        <button class="btn btn-sm btn-danger" data-action="settings-remove-dir" data-path="${esc(p)}">移除</button>
      </div>`;
    }).join("") || `<div class="muted small" style="padding:6px 0">尚未添加目录</div>`;
    const sharedRoots = meta.fs_roots || [];
    const sharedHtml = `<div class="shared-box">
      <div style="display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap">
        <span><strong>${meta.fs_source === "fallback" ? "本地目录" : "已授权目录"}</strong></span>
        <button class="btn btn-sm" type="button" data-action="settings-refresh-shared">刷新</button>
      </div>
      ${meta.fs_note ? `<div class="muted small" style="margin-top:4px">${esc(meta.fs_note)}</div>` : ""}
      <div class="shared-list">${sharedRoots.length ? sharedRoots.map((p) => `<button type="button" class="shared-chip" data-action="settings-add-dir" data-path="${esc(p)}">＋ ${esc(p)}</button>`).join("") : `<span class="muted small">${meta.fs_note ? "" : "暂未授权任何目录"}</span>`}</div>
    </div>`;
    const mc = d.manual_dir ? state.dirChecks[d.manual_dir] : null;
    let manualTag = "";
    if (d.manual_dir && mc) manualTag = mc.exists && mc.is_dir ? (mc.writable ? `<span class="pill green">可写</span>` : `<span class="pill amber">只读</span>`) : `<span class="pill red">不可用</span>`;

    root.innerHTML = `
      <div class="settings-grid">
        <div class="span2 card card-pad">
          <div class="card-head"><h3>媒体目录</h3><span class="spacer"></span>
            <span class="muted small">支持视频和 .strm，字幕保存在媒体目录</span></div>
          <div class="dir-list" id="settingsDirList">${dirs}</div>
          <div class="dir-add">
            <input type="text" id="newDirInput" placeholder="输入绝对路径，例如 /vol1/1000/Strm" autocomplete="off">
            <button class="btn" type="button" data-action="settings-browse-dir">浏览…</button>
            <button class="btn btn-primary" type="button" data-action="settings-add-dir-input">添加目录</button>
          </div>
          ${sharedHtml}
          <div class="set-help">保存字幕需要读写权限，可在飞牛「应用设置 → 文件夹授权」中修改。</div>
        </div>

        <fieldset class="block">
          <legend>监控与扫描</legend>
          <div class="set-rows">
            ${switchItem("watch_enabled", "实时监控媒体目录", "新文件写入完成后，自动搜索字幕。")}
            ${switchItem("scan_enabled", "定时增量扫描", "检查新增和变更的文件，补回丢失的字幕。")}
            ${switchItem("scan_on_start", "启动时自动扫描", "每次启动时做一次增量扫描。")}
            ${numItem("scan_interval_minutes", "定时扫描间隔（分钟）", "设为 0 关闭定时扫描。", 0, 43200)}
            ${numItem("min_file_size_mb", "最小媒体文件大小（MB）", "跳过较小的视频，.strm 除外。", 0, 100000)}
            ${numItem("stabilize_seconds", "写入等待时间（秒）", "文件大小和修改时间稳定后再处理。", 0, 300)}
            ${numItem("poll_interval_seconds", "轮询间隔（秒）", "实时监控不可用时，按此间隔检查目录。", 5, 3600)}
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>搜索与下载</legend>
          <div class="set-rows">
            <div class="set-item">
              <div class="si-text"><div class="si-title">字幕语言</div><div class="si-desc">按所选语言查找缺失字幕，每次下载一份。</div></div>
            </div>
            <div class="lang-checks" style="padding:2px 0 4px">
              ${langs.map((l) => `<label class="chk"><input type="checkbox" data-lang-check value="${l}" ${(d.languages || []).includes(l) ? "checked" : ""}><span>${esc(langLabel(l))}</span></label>`).join("")}
            </div>
            ${switchItem("prefer_bilingual", "优先双语字幕", "匹配时为双语字幕加分。")}
            <div class="tmdb-settings">
              <div class="lbl">用 TMDB 补全中英文片名（可选）</div>
              <input type="password" aria-label="TMDB 密钥" data-setting="tmdb_api_key" value="${esc(d.tmdb_api_key || "")}" placeholder="${meta.settings.tmdb_api_key ? "已保存，留空不变" : "v3 API Key 或 v4 访问令牌"}" autocomplete="off">
              <input type="text" aria-label="TMDB 接口地址" data-setting="tmdb_api_base" value="${esc(d.tmdb_api_base || "")}" placeholder="https://api.themoviedb.org/3">
              ${meta.settings.tmdb_api_key ? `<label class="chk"><input type="checkbox" data-setting="clearTmdb" ${d.clearTmdb ? "checked" : ""}>保存时清除密钥</label>` : ""}
            </div>
            ${switchItem("smart_search", "高分优先下载", "首选语言、片名和年份或季集匹配时，满 75 分且达到最低分就下载。失败换库。")}
            <details class="provider-order">
              <summary>字幕库搜索顺序</summary>
              <p class="si-desc">自动搜索只查支持所选语言的库。关闭高分优先后查完再选。手动搜索会查所有已配置并启用的库。</p>
              <ol id="providerOrder">${providerOrderRows()}</ol>
            </details>
            ${numItem("auto_threshold", "最低匹配分（0–100）", "低于此分数的字幕需手动下载。", 0, 100)}
            ${numItem("workers", "并发任务数", "遇到限流时可调低。", 1, 6)}
            ${numItem("max_attempts", "最多尝试次数", "包含首次尝试。达到上限后需手动重试。", 1, 8)}
            ${numItem("request_timeout", "请求超时（秒）", "适用于搜索和下载。", 5, 120)}
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>字幕命名与文件</legend>
          <div class="set-rows">
            <div class="set-item">
              <div class="si-text"><div class="si-title">命名方式</div><div class="si-desc">保留语言后缀，方便播放器识别。</div></div>
              <div class="si-ctrl wide">
                <select data-setting="naming">
                  <option value="lang" ${d.naming === "lang" ? "selected" : ""}>片名.语言.扩展名</option>
                  <option value="same" ${d.naming === "same" ? "selected" : ""}>与媒体同名</option>
                  <option value="custom" ${d.naming === "custom" ? "selected" : ""}>自定义模板</option>
                </select>
              </div>
            </div>
            <div class="set-item" id="tplRow" ${d.naming === "custom" ? "" : "hidden"}>
              <div class="si-text"><div class="si-title">自定义模板</div><div class="si-desc">可用 {name} 文件名、{lang} 语言、{provider} 字幕库、{title} 片名。以 .{ext} 结尾。</div></div>
              <div class="si-ctrl wide"><input type="text" data-setting="naming_template" maxlength="120" value="${esc(d.naming_template || "{name}.{lang}.{ext}")}"></div>
            </div>
            ${switchItem("convert_utf8", "字幕转 UTF-8 编码", "减少播放器乱码。")}
            ${switchItem("overwrite_existing", "覆盖同名字幕", "开启后，手动和自动下载都可替换同名字幕。")}
            <div class="set-item">
              <div class="si-text"><div class="si-title">排除关键词</div><div class="si-desc">用逗号或换行分隔，匹配的文件会跳过。</div></div>
            </div>
            <textarea data-setting="exclude_keywords" rows="2" placeholder="sample, trailer, 预告, 花絮">${esc((d.exclude_keywords || []).join(", "))}</textarea>
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>飞牛影视联动</legend>
          <div class="set-rows">
            ${switchItem("fnos_enabled", "下载后刷新媒体库", "字幕保存后，通知飞牛影视刷新所在目录。")}
            <div class="set-item">
              <div class="si-text"><div class="si-title">飞牛影视服务地址</div><div class="si-desc">本机安装可用默认地址。</div></div>
              <div class="si-ctrl wide"><input type="text" data-setting="fnos_base_url" value="${esc(d.fnos_base_url || "")}" placeholder="http://127.0.0.1:8005"></div>
            </div>
            <div class="set-item">
              <div class="si-text"><div class="si-title">影视管理员账号</div><div class="si-desc">使用飞牛影视的管理员账号。</div></div>
              <div class="si-ctrl wide"><input type="text" data-setting="fnos_username" value="${esc(d.fnos_username || "")}" placeholder="飞牛影视管理员用户名" autocomplete="off"></div>
            </div>
            <div class="set-item">
              <div class="si-text"><div class="si-title">影视管理员密码</div><div class="si-desc">密码保存在本机，更改地址后需重新输入。</div></div>
              <div class="si-ctrl wide"><input type="password" data-setting="fnos_password" value="${esc(d.fnos_password || "")}" placeholder="${meta.settings.fnos_password ? "已保存，留空不变" : "飞牛影视管理员密码"}" autocomplete="new-password"></div>
            </div>
            ${meta.settings.fnos_password ? `<label class="chk"><input type="checkbox" data-setting="fnos_clear_password" ${d.fnos_clear_password ? "checked" : ""}>保存时清除密码并停用联动</label>` : ""}
            <details class="provider-order">
              <summary>签名参数（可选）</summary>
              <p class="si-desc">仅在影视服务要求签名时填写。更改服务地址会清除原签名参数。</p>
              ${[["fnos_secret", "Secret"], ["fnos_api_key", "API Key"]].map(([key, label]) => `
                <label class="set-item">
                  <span class="si-title">${label}</span>
                  <span class="si-ctrl wide"><input type="password" data-setting="${key}" maxlength="300"
                    value="${esc(d[key] || "")}" placeholder="${meta.settings[key] ? "已保存，留空不变" : label}" autocomplete="new-password"></span>
                </label>`).join("")}
              ${(meta.settings.fnos_secret || meta.settings.fnos_api_key) ? `<label class="chk"><input type="checkbox" data-setting="fnos_clear_signing" ${d.fnos_clear_signing ? "checked" : ""}>保存时清除签名参数</label>` : ""}
            </details>
            ${numItem("fnos_refresh_debounce_seconds", "合并刷新（秒）", "从首次下载开始计时。设为 0 立即刷新。", 0, 600)}
            <div class="set-item">
              <div class="si-text"><div class="si-desc">测试可查看媒体库和目录，无需保存。</div></div>
              <div class="si-ctrl" style="width:auto"><button class="btn btn-sm" type="button" data-action="settings-fnos-test">测试连接</button></div>
            </div>
            <div id="fnosTestResult" role="status" class="muted small"></div>
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>手动下载目录与其他</legend>
          <div class="set-rows">
            <div class="set-item">
              <div class="si-text"><div class="si-title">手动下载目录</div><div class="si-desc">仅用于按片名下载。从任务下载的字幕与媒体放在一起。</div></div>
            </div>
            <div class="dir-add">
              <input type="text" data-setting="manual_dir" value="${esc(d.manual_dir || "")}" placeholder="/vol1/1000/字幕下载" autocomplete="off">
              <button class="btn" type="button" data-action="settings-browse-manual">浏览…</button>
              ${d.manual_dir ? `<button class="btn btn-sm btn-danger" type="button" data-action="settings-clear-manual">清除</button>` : ""}
              ${manualTag}
            </div>
            ${numItem("log_retention", "日志保留条数", "超过约两倍时自动清理较旧日志", 200, 100000)}
            ${switchItem("auto_check_updates", "自动检查更新", "服务启动时及每 6 小时查询 GitHub 正式版，发现新版本时在应用内提醒。")}
            <div class="set-item">
              <div class="si-text"><div class="si-title">字幕猎手 v${esc(state.stats?.version)}</div>
                <div class="si-desc">NAS 架构 · ${esc(state.stats?.update?.arch || "未知")}</div></div>
              <button class="btn btn-sm" type="button" data-action="check-update"><span class="check-label">检查更新</span></button>
            </div>
            <div class="set-item">
              <div class="si-text"><div class="si-title">数据存储位置</div><div class="si-desc mono" style="word-break:break-all">${esc((state.stats && state.stats.data_dir) || "")}</div></div>
            </div>
          </div>
        </fieldset>
      </div>
      <div class="save-bar">
        <span class="muted small" id="settingsDirtyHint" style="margin-right:auto"></span>
        <button class="btn" type="button" data-action="settings-reset">放弃修改</button>
        <button class="btn btn-primary" type="button" data-action="settings-save">保存设置</button>
      </div>`;
    // 更新媒体目录列表时如仅目录变化，重绘即可
  }

  function providerOrderRows() {
    const names = new Map(state.settingsMeta.provider_order.map((p) => [p.id, p.name]));
    return state.settingsDraft.provider_order.map((pid, i, order) => {
      const label = esc(names.get(pid) || pid);
      const move = (step, text, disabled) => `<button type="button" class="btn btn-sm"
          data-action="move-provider" data-index="${i}" data-step="${step}"
          aria-label="${text}${label}" ${disabled ? "disabled" : ""}>${text}</button>`;
      return `<li><div><span>${label}</span>${move(-1, "上移", !i)}${move(1, "下移", i === order.length - 1)}</div></li>`;
    }).join("");
  }

  function markSettingsChanged() {
    const hint = $("#settingsDirtyHint");
    if (hint) hint.textContent = "有未保存的修改";
  }

  function readSetting(el) {
    const key = el.dataset.setting;
    const d = state.settingsDraft;
    if (el.type === "checkbox") d[key] = el.checked;
    else if (el.type === "number") d[key] = Number(el.value);
    else if (key === "exclude_keywords") d[key] = el.value.split(/[,\n，]+/).map((s) => s.trim()).filter(Boolean);
    else d[key] = el.value;
  }

  function updateSetting(el) {
    if (!state.settingsDraft) return;
    if (el.dataset.langCheck !== undefined) {
      state.settingsDraft.languages = $$("[data-lang-check]:checked").map((x) => x.value);
    } else if (el.dataset.setting !== undefined) {
      readSetting(el);
      const key = el.dataset.setting;
      if (key === "naming") $("#tplRow").hidden = el.value !== "custom";
      if (key.startsWith("fnos_")) {
        const box = $("#fnosTestResult");
        delete box.dataset.testing;
        box.textContent = "";
      }
    } else return;
    markSettingsChanged();
  }

  function readSettingsInputs() {
    $$("[data-setting]").forEach(readSetting);
    state.settingsDraft.languages = $$("[data-lang-check]:checked").map((el) => el.value);
  }

  function settingsPayload(testOnly = false) {
    readSettingsInputs();
    const d = deepCopy(state.settingsDraft);
    const clear = [];
    if (d.fnos_clear_password) {
      if (d.fnos_password) throw new Error("请取消清除密码，或留空密码框");
      clear.push("fnos_password");
    }
    const signing = {};
    for (const key of ["fnos_secret", "fnos_api_key"]) {
      const value = (d[key] || "").trim();
      if (d.fnos_clear_signing && value) throw new Error("请取消清除签名参数，或留空两个输入框");
      if (d.fnos_clear_signing) clear.push(key);
      if (value) signing[key] = value;
      delete d[key];
    }
    delete d.fnos_clear_signing;
    if (testOnly) {
      const { fnos_base_url, fnos_username, fnos_password } = d;
      return { fnos_base_url, fnos_username, fnos_password, ...signing, _clear: clear };
    }
    if (!d.languages.length) throw new Error("请至少选择一种字幕语言");
    if (d.clearTmdb && d.tmdb_api_key.trim()) throw new Error("请取消清除密钥，或留空密钥框");
    if (d.clearTmdb) clear.push("tmdb_api_key");
    delete d.clearTmdb;
    delete d.fnos_clear_password;
    return { ...d, ...signing, _clear: clear };
  }

  async function testFnosConnection() {
    const box = $("#fnosTestResult");
    const btn = $('[data-action="settings-fnos-test"]');
    box.textContent = "正在连接…";
    box.dataset.testing = "1";
    box.style.color = "";
    btn.disabled = true;
    try {
      const { result } = await api("POST", "/api/fnos/test", settingsPayload(true));
      if (!box.dataset.testing) return;
      const libs = result.libraries || [];
      if (!result.ok) throw new Error(result.message || "连接失败");
      box.textContent = [`连接成功，共 ${libs.length} 个媒体库`,
        ...libs.map((lib) => `${lib.name}　${(lib.dirs || []).join("、") || "无目录"}`)].join("\n");
      box.style.color = "var(--green, #16a34a)";
    } catch (err) {
      if (box.dataset.testing) {
        box.textContent = err.message;
        box.style.color = "var(--red, #dc2626)";
      }
    } finally {
      delete box.dataset.testing;
      btn.disabled = false;
    }
  }

  async function saveSettings() {
    const invalid = $("[data-setting]:invalid");
    if (invalid) { invalid.reportValidity(); return; }
    const btn = $('[data-action="settings-save"]');
    if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
    try {
      const data = await api("PUT", "/api/settings", settingsPayload());
      state.settingsDraft = newSettingsDraft(data.settings);
      state.settingsMeta.settings = data.settings;
      state.manual.languages = data.settings.languages.slice();
      state.dirChecks = {};
      if (data.scan && data.scan.started) toast("设置已保存，" + (data.scan.message || "已开始扫描"), "ok");
      else toast("设置已保存", "ok");
      await refreshDirChecks([...data.settings.media_dirs, data.settings.manual_dir]);
      await refreshStats();
      if (state.view === "settings") renderView();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "保存设置"; }
    }
  }

  // 目录浏览模态框
  async function openFolderBrowser(target) {
    state.fs.target = target;
    state.fs.path = "";
    state.fs.error = "";
    openModal("选择文件夹", `<div class="loading">正在读取目录…</div>`, `<button class="btn" data-close="1">取消</button>`);
    await loadFolder("", true);
  }

  async function loadFolder(path, fromStart) {
    state.fs.loading = true;
    state.fs.error = "";
    updateModalBody(`<div class="loading">正在读取目录…</div>`);
    try {
      const data = await api("GET", "/api/fs/list?path=" + encodeURIComponent(path || ""));
      state.fs.path = data.path || "";
      state.fs.data = data;
    } catch (err) {
      state.fs.error = err.message;
      state.fs.data = null;
    } finally {
      state.fs.loading = false;
    }
    if ($("#modalRoot").hidden) return;
    renderFolderModal();
  }

  function renderFolderModal() {
    const fs = state.fs;
    const targetLabel = fs.target === "manual" ? "手动下载目录" : "媒体目录";
    $("#modalTitle").textContent = `选择文件夹（${targetLabel}）`;
    if (fs.error) {
      updateModalBody(`<div class="empty"><div class="big">⚠</div>${esc(fs.error)}</div>`);
      updateModalFoot(`<button class="btn" data-close="1">取消</button>`);
      return;
    }
    const data = fs.data || {};
    const entries = data.entries || [];
    const cur = data.path || "";
    const body = `
      <div class="fs-path">
        <span class="muted">当前：</span><strong>${esc(cur || "选择目录")}</strong>
      </div>
      ${data.note && !cur ? `<div class="shared-box" style="margin:0 0 10px">${esc(data.note)}</div>` : ""}
      <div class="fs-entries">
        ${entries.length ? entries.map((e) => `<button type="button" class="fs-entry" data-action="fs-enter" data-path="${esc(e.path)}">
            <span>📁</span><span class="fname">${esc(e.name)}</span>
            <span class="fmeta">${e.readable ? (e.writable ? "可读写" : "只读") : "无权限"}</span>
          </button>`).join("") : `<div class="muted small" style="padding:14px">${cur ? "没有子目录" : "没有可选目录"}</div>`}
      </div>
      <div class="muted small" style="margin-top:8px">${data.note || cur ? "" : "找不到目录？请检查飞牛的文件夹授权。"}</div>`;
    updateModalBody(body);
    updateModalFoot(`
      ${data.parent !== undefined && cur ? `<button class="btn" data-action="fs-up" data-path="${esc(data.parent || "")}">返回上级</button>` : ""}
      <span style="flex:1"></span>
      <button class="btn" data-close="1">取消</button>
      ${cur ? `<button class="btn btn-primary" data-action="fs-pick" data-path="${esc(cur)}">选择当前目录</button>` : ""}`);
  }

  function pickFolder(path) {
    const target = state.fs.target;
    if (!state.settingsDraft) state.settingsDraft = deepCopy(state.settingsMeta.settings);
    const d = state.settingsDraft;
    if (target === "manual") {
      d.manual_dir = path;
    } else {
      d.media_dirs = d.media_dirs || [];
      if (!d.media_dirs.includes(path)) d.media_dirs.push(path);
      else toast("目录已添加", "warn");
    }
    closeModal();
    refreshDirChecks([path]).then(() => {
      if (state.view === "settings") renderView();
    });
  }

  function addMediaDir(path) {
    path = (path || "").trim();
    if (!path) { toast("请输入目录路径", "warn"); return; }
    if (!path.startsWith("/")) { toast("路径应以 / 开头", "warn"); return; }
    if (path.length > 1) path = path.replace(/\/+$/, "");
    const d = state.settingsDraft;
    d.media_dirs = d.media_dirs || [];
    if (d.media_dirs.includes(path)) { toast("目录已添加", "warn"); return; }
    d.media_dirs.push(path);
    refreshDirChecks([path]).then(() => { if (state.view === "settings") renderView(); });
  }

  // ------------------------------------------------------------------
  // 运行日志
  // ------------------------------------------------------------------
  function renderLogs(root) {
    root.innerHTML = `
      <div class="card card-pad">
        <div class="toolbar">
          <select id="logLevel">
            <option value="all">全部级别</option>
            <option value="info" ${state.logs.level === "info" ? "selected" : ""}>info</option>
            <option value="warn" ${state.logs.level === "warn" ? "selected" : ""}>warn</option>
            <option value="error" ${state.logs.level === "error" ? "selected" : ""}>error</option>
          </select>
          <select id="logCategory">
            ${Object.keys(CAT_LABELS).map((k) => `<option value="${k}" ${state.logs.category === k ? "selected" : ""}>${CAT_LABELS[k]}</option>`).join("")}
          </select>
          <label class="chk"><input type="checkbox" id="logAuto" ${state.logs.auto ? "checked" : ""}><span>自动刷新</span></label>
          <span class="grow"></span>
          <button class="btn" data-action="logs-refresh">刷新</button>
          <button class="btn btn-danger" data-action="logs-clear">清空日志</button>
        </div>
        <div class="log-list" id="logList"><div class="loading">加载日志中…</div></div>
      </div>`;
    loadLogs();
  }

  async function loadLogs(silent) {
    if (state.logs.loading) return;
    state.logs.loading = true;
    try {
      const qs = new URLSearchParams();
      qs.set("limit", "300");
      if (state.logs.level && state.logs.level !== "all") qs.set("level", state.logs.level);
      if (state.logs.category && state.logs.category !== "all") qs.set("category", state.logs.category);
      const data = await api("GET", "/api/logs?" + qs.toString());
      state.logs.items = data.items || [];
      if (state.view === "logs") fillLogList();
    } catch (err) {
      if (state.view === "logs" && !silent) {
        const host = $("#logList");
        if (host) host.innerHTML = `<div class="empty">加载失败：${esc(err.message)}</div>`;
      }
    } finally {
      state.logs.loading = false;
    }
  }

  function fillLogList() {
    const host = $("#logList");
    if (!host) return;
    const items = state.logs.items || [];
    if (!items.length) {
      host.innerHTML = `<div class="empty"><div class="big">▤</div>暂无日志记录</div>`;
      return;
    }
    host.innerHTML = items.map((ev) => `<div class="log-row">
      <span class="ltime">${esc(fmtTime(ev.ts))}</span>
      <span class="lvl ${esc(ev.level)}">${esc(ev.level)}</span>
      <span class="lcat"><span class="pill gray">${esc(CAT_LABELS[ev.category] || ev.category)}</span></span>
      <div class="lmsg">${esc(ev.message)}${ev.detail ? `<div class="ldetail">${esc(ev.detail)}</div>` : ""}</div>
    </div>`).join("");
  }

  // ------------------------------------------------------------------
  // 事件绑定
  // ------------------------------------------------------------------
  function bindEvents() {
    document.addEventListener("click", async (e) => {
      const closer = e.target.closest("[data-close]");
      if (closer) {
        if (state.modalConfirmResolve) resolveConfirm(false);
        else closeModal();
        return;
      }
      if (e.target.id === "menuBtn") { openSidebar(true); return; }
      if (e.target.id === "sidebarClose" || e.target.id === "sidebarMask") { openSidebar(false); return; }
      if (e.target.id === "btnScanInc") { doScan(false); return; }
      if (e.target.id === "btnScanFull") {
        const overwrite = !!state.stats?.settings?.overwrite_existing;
        const warning = overwrite ? "已开启覆盖，同名字幕会被替换。" : "可能更新本应用自动下载的字幕。";
        const ok = await confirmDialog("全量扫描", `重新搜索所有媒体？已忽略的任务会跳过。<br>${warning}`, "开始扫描", overwrite);
        if (ok) doScan(true);
        return;
      }
      const nav = e.target.closest("[data-action='go']");
      if (nav) {
        location.hash = "#" + nav.dataset.view;
        return;
      }
      const el = e.target.closest("[data-action]");
      if (!el) return;
      const action = el.dataset.action;
      const id = el.dataset.id;
      switch (action) {
        case "confirm-yes": resolveConfirm(true); break;
        case "confirm-no": resolveConfirm(false); break;
        case "check-update": checkUpdates(); break;
        case "ignore-update": rememberUpdate(true); closeModal(); break;
        case "download-update": setTimeout(() => { if (state.updateDialog) closeModal(); }, 0); break;
        // 任务
        case "tasks-tab":
          if (state.tasks.status !== (el.dataset.status || "all")) clearTaskSelection();
          state.tasks.status = el.dataset.status || "all";
          state.tasks.page = 1;
          $$("#taskTabs .tab").forEach((t) => t.classList.toggle("active", t.dataset.status === state.tasks.status));
          loadTasks();
          break;
        case "tasks-page":
          if (el.disabled) break;
          state.tasks.page = Math.max(1, Number(el.dataset.page) || 1);
          loadTasks();
          break;
        case "tasks-jump": jumpToTaskPage(); break;
        case "tasks-refresh": loadTasks(); break;
        case "tasks-retry-failed": retryGroup("failed"); break;
        case "tasks-retry-failed-modal": retryGroup("failed", true); break;
        case "tasks-retry-not-found": retryGroup("not_found"); break;
        case "tasks-select-page": setTaskPageSelected(!taskPageAllSelected()); break;
        case "tasks-select-all": toggleTaskSelectAll(); break;
        case "tasks-clear-selection": clearTaskSelection(); syncTaskSelection(); break;
        case "tasks-cancel-selected": cancelSelectedTasks(); break;
        case "tasks-delete-selected": deleteSelectedTasks(); break;
        case "task-detail": openTaskDetail(id); break;
        case "task-retry": retryTask(id, false); break;
        case "task-retry-full":
        case "task-detail-full": retryTask(id, true); break;
        case "task-detail-retry": retryTask(id, false); break;
        case "task-cancel": if (!el.disabled) cancelTask(id); break;
        case "task-ignore": ignoreTask(id, true); break;
        case "task-unignore": ignoreTask(id, false); break;
        case "task-delete": deleteTask(id); break;
        case "task-search": taskToManualSearch(id); break;
        case "task-detail-search": taskToManualSearch(id); break;
        // 手动搜索
        case "manual-clear-media":
          state.manual = { ...state.manual, mediaId: null, mediaLabel: "", mediaFile: "", loading: false };
          state.manual.result = null; state.manual.error = "";
          renderView();
          break;
        case "manual-reset":
          state.manual = { ...state.manual, mediaId: null, mediaLabel: "", mediaFile: "", loading: false };
          state.manual.form = { title: "", alt_title: "", year: "", is_tv: false, season: "", episode: "" };
          state.manual.result = null; state.manual.error = ""; state.manual.downloaded = {};
          renderView();
          break;
        case "manual-download": downloadCandidate(el.dataset.uid); break;
        // 字幕库
        case "provider-save": saveProvider(el.dataset.pid); break;
        case "provider-test": testProvider(el.dataset.pid); break;
        case "provider-subhd-wechat": openSubhdWechat(); break;
        // 设置
        case "settings-remove-dir":
          state.settingsDraft.media_dirs = (state.settingsDraft.media_dirs || []).filter((p) => p !== el.dataset.path);
          renderView();
          break;
        case "settings-add-dir":
          if (state.settingsMeta && state.settingsMeta.settings && state.settingsDraft) addMediaDir(el.dataset.path || "");
          break;
        case "settings-add-dir-input": {
          const input = $("#newDirInput");
          if (input) addMediaDir(input.value);
          break;
        }
        case "settings-browse-dir": openFolderBrowser("media"); break;
        case "settings-browse-manual": openFolderBrowser("manual"); break;
        case "settings-clear-manual":
          readSettingsInputs();
          state.settingsDraft.manual_dir = "";
          renderView();
          break;
        case "move-provider": {
          const list = state.settingsDraft.provider_order;
          const i = Number(el.dataset.index), j = i + Number(el.dataset.step);
          if (j < 0 || j >= list.length) break;
          [list[i], list[j]] = [list[j], list[i]];
          $("#providerOrder").innerHTML = providerOrderRows();
          markSettingsChanged();
          break;
        }
        case "settings-save": saveSettings(); break;
        case "settings-fnos-test": testFnosConnection(); break;
        case "settings-reset":
          state.dirChecks = {};
          await loadSettingsData();
          if (state.view === "settings") renderView();
          break;
        case "settings-refresh-shared":
          try {
            const data = await api("GET", "/api/fs/shared");
            state.settingsMeta.fs_roots = data.paths || [];
            state.settingsMeta.fs_source = data.source || "none";
            state.settingsMeta.fs_note = data.note || "";
            state.dirChecks = {};
            await refreshDirChecks([...state.settingsDraft.media_dirs, state.settingsDraft.manual_dir]);
            toast(`已刷新，共 ${(data.paths || []).length} 个目录`, "ok");
          } catch (err) { toast(err.message, "err"); }
          if (state.view === "settings") renderView();
          break;
        // 目录浏览
        case "fs-enter": {
          const p = el.dataset.path || "";
          const entry = ((state.fs.data && state.fs.data.entries) || []).find((x) => x.path === p);
          if (entry && !entry.readable) { toast("应用没有该目录的读取权限", "warn"); break; }
          loadFolder(p, false);
          break;
        }
        case "fs-up": loadFolder(el.dataset.path || "", false); break;
        case "fs-pick": pickFolder(el.dataset.path || ""); break;
        // 日志
        case "logs-refresh": loadLogs(); break;
        case "logs-clear": {
          const ok = await confirmDialog("清空日志", "清空全部运行日志？此操作无法撤销。", "清空", true);
          if (ok) {
            try { await api("POST", "/api/logs/clear"); toast("日志已清空", "ok"); state.logs.items = []; fillLogList(); }
            catch (err) { toast(err.message, "err"); }
          }
          break;
        }
        default: break;
      }
    });

    document.addEventListener("input", (e) => {
      const t = e.target;
      if (!t || !t.dataset) return;
      const providerCard = t.closest("[data-provider]");
      if (providerCard) {
        providerCard.dataset.dirty = "1";
        $(".test-result", providerCard)?.remove();
        delete state.providers.tests[providerCard.dataset.provider];
        return;
      }
      if (t.id === "taskQuery") {
        clearTimeout(state.timers.taskQuery);
        if (state.tasks.query !== t.value) {
          clearTaskSelection();
          if (state.view === "tasks") syncTaskSelection();
        }
        state.tasks.query = t.value;
        state.timers.taskQuery = setTimeout(() => {
          state.tasks.page = 1;
          loadTasks();
        }, 320);
        return;
      }
      if (t.dataset.mfield) {
        const key = t.dataset.mfield;
        if (key === "is_tv") return;
        state.manual.form[key] = t.value;
        return;
      }
      updateSetting(t);
    });

    document.addEventListener("change", (e) => {
      const t = e.target;
      if (!t) return;
      if (t.id === "taskKind") {
        if (state.tasks.kind !== t.value) clearTaskSelection();
        state.tasks.kind = t.value;
        state.tasks.page = 1;
        loadTasks();
        return;
      }
      if (t.id === "taskSort") { state.tasks.sort = t.value; state.tasks.page = 1; loadTasks(); return; }
      if (t.id === "taskAllCheck") { setTaskPageSelected(!!t.checked); return; }
      if (t.classList && t.classList.contains("task-check")) {
        const tid = String(t.dataset.id);
        const mode = state.tasks.selectAll;
        if (mode) {
          if (t.checked) mode.excluded.delete(tid);
          else mode.excluded.add(tid);
        } else if (t.checked) {
          state.tasks.selected.add(tid);
        } else {
          state.tasks.selected.delete(tid);
        }
        syncTaskSelection();
        return;
      }
      if (t.id === "logLevel") { state.logs.level = t.value; loadLogs(); return; }
      if (t.id === "logCategory") { state.logs.category = t.value; loadLogs(); return; }
      if (t.id === "logAuto") { state.logs.auto = t.checked; return; }
      if (t.dataset.mfield === "is_tv" && state.manual) {
        state.manual.form.is_tv = t.value === "1";
        $$(".manual-tv").forEach((el) => el.classList.toggle("hidden", !state.manual.form.is_tv));
        return;
      }
      updateSetting(t);
    });

    document.addEventListener("submit", (e) => {
      if (e.target && e.target.id === "manualForm") {
        e.preventDefault();
        if (state.manual) {
          readManualFormFromDom();
        }
        doManualSearch();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target && e.target.id === "newDirInput") {
        e.preventDefault();
        addMediaDir(e.target.value);
      }
      if (e.key === "Enter" && e.target && e.target.id === "taskPageInput") {
        e.preventDefault();
        jumpToTaskPage();
        return;
      }
      if (e.key === "Escape" && !$("#modalRoot").hidden) {
        if (state.modalConfirmResolve) resolveConfirm(false);
        else closeModal();
      }
    });
  }

  function readManualFormFromDom() {
    const m = state.manual;
    const q = (sel) => { const el = $(sel); return el ? el.value : ""; };
    m.form.title = q('[data-mfield="title"]');
    m.form.alt_title = q('[data-mfield="alt_title"]');
    m.form.year = q('[data-mfield="year"]');
    const isTvSel = $('[data-mfield="is_tv"]');
    m.form.is_tv = isTvSel ? isTvSel.value === "1" : !!m.form.is_tv;
    m.form.season = q('[data-mfield="season"]');
    m.form.episode = q('[data-mfield="episode"]');
  }

  // ------------------------------------------------------------------
  // 启动
  // ------------------------------------------------------------------
  async function init() {
    bindEvents();
    window.addEventListener("hashchange", onHashChange);
    await loadSettingsData();
    if (state.settingsDraft) state.manual.languages = state.settingsDraft.languages.slice();
    await refreshStats();
    onHashChange();
    setInterval(refreshStats, 4000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
