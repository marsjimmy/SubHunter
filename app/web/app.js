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
    ignored: { label: "已忽略", cls: "gray" },
  };
  const VIEW_TITLES = {
    dashboard: ["总览", "自动搜索 · 实时监控 · 增量下载"],
    tasks: ["媒体任务", "每个媒体文件的历史记录、状态与匹配结果"],
    manual: ["手动搜索", "跨字幕库搜索候选字幕并手动下载"],
    providers: ["字幕库", "配置各字幕库的账号、API Key / Token 或 Cookie"],
    settings: ["设置", "媒体目录、监控、扫描调度与字幕命名"],
    logs: ["运行日志", "扫描、监控、搜索与下载的详细记录"],
  };
  const CAT_LABELS = {
    all: "全部", system: "系统", scan: "扫描", watch: "监控", search: "搜索", download: "下载",
    provider: "字幕库", task: "任务", worker: "后台",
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
      data: null, loading: false, error: "",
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
      throw new Error("无法连接 SubHunter 服务：" + err.message);
    }
    let data = null;
    try { data = await resp.json(); } catch (err) { /* 非 JSON 响应 */ }
    if (!resp.ok || (data && data.ok === false)) {
      const msg = (data && (data.error || data.message)) || `请求失败（HTTP ${resp.status}）`;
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
    $("#modalRoot").hidden = true;
    $("#modalBody").innerHTML = "";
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
      if (st && (st.scan.running || st.counts.pending > 0) && !state.tasks.loading) {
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
    if (v) v.textContent = `v${st.version || "1.0.5"} · fnOS 原生应用`;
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
    if (scan) scan.innerHTML = renderScanBanner();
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
    if (scan.running) {
      const mode = scan.mode === "full" ? "全量" : "增量";
      return `<div class="card scan-banner running">
        <div class="scan-ico">⟳</div>
        <div>
          <div class="scan-title">正在${mode}扫描媒体目录…</div>
          <div class="scan-meta">已发现 ${scan.scanned || 0} 个媒体文件 · 新增 ${scan.added || 0} · 更新 ${scan.updated || 0} · 重新排队 ${scan.requeued || 0} · 已运行 ${scan.elapsed || 0} 秒</div>
        </div>
      </div>`;
    }
    const last = st.last_scan || scan || {};
    const msg = scan.message || last.message || "尚未执行扫描";
    const ts = last.ts || scan.finished_at;
    return `<div class="card scan-banner">
      <div class="scan-ico">✓</div>
      <div>
        <div class="scan-title">${esc(msg)}</div>
        <div class="scan-meta">${ts ? "上次扫描：" + fmtTime(ts) : "尚未扫描"} · 当前队列 ${st.queue_size || 0} · 并发工作线程 ${st.workers || 0}</div>
      </div>
    </div>`;
  }

  function renderMonitorBody() {
    const st = state.stats;
    if (!st) return "";
    const cfg = st.settings || {};
    const w = st.watcher || {};
    const sc = st.scan || {};
    let watchText;
    if (!cfg.watch_enabled) watchText = "已关闭";
    else if (!w.enabled) watchText = "已关闭";
    else if (w.available) watchText = `<span class="pill green">inotify</span> 运行中，监听 ${w.watched_dirs || 0} 个目录，累计事件 ${w.events || 0}`;
    else watchText = `<span class="pill amber">轮询兜底</span> 每分钟级兜底扫描`;
    const interval = Number(cfg.scan_interval_minutes || 0);
    let schedText = "已关闭";
    if (cfg.scan_enabled && interval > 0) {
      schedText = `每 ${interval} 分钟`;
      if (st.next_scan_at) schedText += ` · 下次约 ${fmtTime(st.next_scan_at)}`;
    } else if (cfg.scan_enabled) {
      schedText = "仅手动 / 实时监控触发";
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
        <dt>字幕命名</dt><dd>${esc((st.languages || []).map(langLabel).join(" / ") || "—")} · 自动阈值 ${cfg.auto_threshold ?? "—"}</dd>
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
        <div class="card stat-card gray"><span class="label">媒体总数</span><span class="val" id="stat-total">${c.all || 0}</span><span class="sub">数据库已记录</span></div>
        <div class="card stat-card green"><span class="label">已下载</span><span class="val" id="stat-downloaded">${c.downloaded || 0}</span><span class="sub" id="statToday">今日自动下载 ${st.downloaded_today || 0} 条</span></div>
        <div class="card stat-card blue"><span class="label">待处理</span><span class="val" id="stat-pending">${c.pending || 0}</span><span class="sub">等待搜索/下载</span></div>
        <div class="card stat-card amber"><span class="label">未找到</span><span class="val" id="stat-notfound">${c.not_found || 0}</span><span class="sub">增量扫描不会重复搜</span></div>
        <div class="card stat-card gray"><span class="label">已跳过</span><span class="val" id="stat-skipped">${c.skipped || 0}</span><span class="sub">已有字幕/规则跳过</span></div>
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
            <div class="card-head"><h3>最近下载的字幕</h3><span class="spacer"></span>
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
      <div class="card-head" style="margin-bottom:8px"><h3>三步开始自动下载字幕</h3></div>
      <ol style="margin:0;padding-left:20px;line-height:2;font-size:13.5px;color:var(--text-2)">
        <li>到 <a href="#settings" data-action="go" data-view="settings">设置</a> 添加飞牛 NAS 上的媒体目录（含 <code>.strm</code> 目录），支持目录浏览与飞牛授权目录自动发现。</li>
        <li>到 <a href="#providers" data-action="go" data-view="providers">字幕库</a> 检查已启用的来源；Subf2m / SubtitleCat 免登录可直接用，OpenSubtitles / SubDL / ASSRT 填入免费申请的 Key / Token，SubHD 可填账号密码或 Cookie。</li>
        <li>点击右上角「增量扫描」，之后新文件会被实时监控自动发现、定时任务增量巡检；已下载/未找到的记录不会重复搜索，除非手动「全量扫描」。</li>
      </ol>
    </div>`;
  }

  async function loadRecentSubs() {
    const el = $("#recentSubs");
    if (!el) return;
    try {
      const data = await api("GET", "/api/subtitles?limit=8");
      const items = data.items || [];
      if (!items.length) { el.innerHTML = `<div class="muted small" style="padding:8px 0">还没有下载记录</div>`; return; }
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

  function renderTasksShell(root, keepData) {
    const counts = (state.tasks.data && state.tasks.data.counts) || (state.stats && state.stats.counts) || {};
    const tabs = [
      ["all", "全部"], ["pending", "待处理"], ["downloaded", "已下载"], ["not_found", "未找到"],
      ["failed", "失败"], ["skipped", "已跳过"], ["ignored", "已忽略"],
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
          <input type="search" id="taskQuery" class="grow" placeholder="搜索片名、文件名、发布名、错误信息…" value="${esc(state.tasks.query)}">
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
          <button class="btn" data-action="tasks-retry-failed" title="把所有搜索/下载失败的任务重新加入处理队列">重试失败${(counts.failed || 0) ? `（${counts.failed}）` : ""}</button>
          <button class="btn" data-action="tasks-retry-not-found" title="把所有「未找到」任务重新加入队列，按升级后的多标题/别名规则重新搜索">重试未找到${(counts.not_found || 0) ? `（${counts.not_found}）` : ""}</button>
        </div>
        <div id="tasksTable"><div class="loading">加载任务列表中…</div></div>
        <div id="tasksPager"></div>
      </div>`;
    if (keepData && state.tasks.data) {
      fillTasksTable();
    } else {
      loadTasks();
    }
  }

  async function loadTasks(silent) {
    if (state.tasks.loading) return;
    state.tasks.loading = true;
    if (!silent) {
      const host = $("#tasksTable");
      if (host) host.innerHTML = `<div class="loading">加载任务列表中…</div>`;
    }
    try {
      const data = await api("GET", "/api/tasks?" + tasksQueryString());
      state.tasks.data = data;
      state.tasks.error = "";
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
        <div class="small" style="margin-top:6px">${state.tasks.query || state.tasks.status !== "all" ? "试试切换筛选条件" : "到「设置」添加媒体目录后点击右上角「增量扫描」"}</div>
      </div>`;
    } else {
      host.innerHTML = `<div class="table-wrap"><table class="tbl responsive">
        <thead><tr>
          <th>媒体</th><th>状态</th><th>匹配分</th><th>字幕库</th><th>字幕文件 / 说明</th><th>操作</th>
        </tr></thead>
        <tbody>${items.map(taskRowHtml).join("")}</tbody>
      </table></div>`;
    }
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
        </div>
      </div>`;
    }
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
      subCell = `<span class="muted small">正在搜索字幕库…</span>`;
    } else if (r.status === "pending") {
      subCell = `<span class="muted small">排队等待处理</span>`;
    } else if (r.error) {
      subCell = `<div class="err-text">${esc(r.error.slice(0, 150))}</div>`;
    } else {
      subCell = `<span class="muted small">—</span>`;
    }
    const ignoreBtn = r.status === "ignored"
      ? `<button class="btn btn-sm" data-action="task-unignore" data-id="${r.id}">恢复</button>`
      : `<button class="btn btn-sm" data-action="task-ignore" data-id="${r.id}">忽略</button>`;
    return `<tr>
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
          <button class="btn btn-sm" data-action="task-search" data-id="${r.id}">搜候选</button>
          <button class="btn btn-sm btn-primary" data-action="task-retry" data-id="${r.id}">重试</button>
          ${ignoreBtn}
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
            ${m.strm_url ? `<dt>STRM 地址</dt><dd class="mono" style="font-size:12px">${esc(m.strm_url)}</dd>` : ""}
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
        <button class="btn" data-action="task-detail-search" data-id="${m.id}">手动搜候选</button>
        <button class="btn" data-action="task-detail-full" data-id="${m.id}">全量重搜</button>
        <button class="btn btn-primary" data-action="task-detail-retry" data-id="${m.id}">重新搜索并下载</button>`;
      if ($("#modalRoot").hidden) return;
      updateModalBody(body);
      updateModalFoot(foot);
    } catch (err) {
      updateModalBody(`<div class="empty">加载失败：${esc(err.message)}</div>`);
    }
  }

  async function retryTask(id, full) {
    try {
      await api("POST", `/api/tasks/${id}/retry`, { full: !!full });
      toast(full ? "已加入全量重搜队列" : "已加入重试队列", "ok");
      closeModal();
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
      else if (state.view === "dashboard") loadRecentLogs();
    } catch (err) { toast(err.message, "err"); }
  }

  async function retryAllFailed(skipConfirm) {
    if (!skipConfirm) {
      const failed = Number((state.tasks.data && state.tasks.data.counts && state.tasks.data.counts.failed)
        || (state.stats && state.stats.counts && state.stats.counts.failed) || 0);
      if (!failed) { toast("当前没有失败的任务", "info"); return; }
      const ok = await confirmDialog(
        "全部重试失败任务",
        `将把 <b>${failed}</b> 个搜索/下载失败的任务重新加入队列并重新搜索、下载字幕。<br><br>已下载的字幕记录不受影响；媒体文件已被删除的任务会自动跳过。确定要继续吗？`,
        "全部重试",
        false
      );
      if (!ok) return;
    }
    try {
      const data = await api("POST", "/api/tasks/retry-failed");
      closeModal();
      if (data.retried > 0) {
        toast(`已重新排队 ${data.retried} 个失败任务` + (data.skipped ? `，${data.skipped} 个文件已不存在已跳过` : ""), "ok");
      } else {
        toast(data.skipped ? `失败任务对应的媒体文件已不存在（${data.skipped} 个）` : "当前没有失败的任务", "info");
      }
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
      else if (state.view === "dashboard") loadRecentLogs();
    } catch (err) { toast(err.message, "err"); }
  }

  async function retryAllNotFound(skipConfirm) {
    if (!skipConfirm) {
      const cnt = Number((state.tasks.data && state.tasks.data.counts && state.tasks.data.counts.not_found)
        || (state.stats && state.stats.counts && state.stats.counts.not_found) || 0);
      if (!cnt) { toast("当前没有未找到的任务", "info"); return; }
      const ok = await confirmDialog(
        "重试未找到任务",
        `将把 <b>${cnt}</b> 个「未找到」任务重新加入队列，按多标题/别名搜索规则重新搜索并下载字幕。<br><br>已下载、已跳过和失败任务不受影响；媒体文件已被删除的任务会自动跳过。确定要继续吗？`,
        "全部重试",
        false
      );
      if (!ok) return;
    }
    try {
      const data = await api("POST", "/api/tasks/retry-not-found");
      closeModal();
      if (data.retried > 0) {
        toast(`已重新排队 ${data.retried} 个未找到任务` + (data.skipped ? `，${data.skipped} 个文件已不存在已跳过` : ""), "ok");
      } else {
        toast(data.skipped ? `未找到任务对应的媒体文件已不存在（${data.skipped} 个）` : "当前没有未找到的任务", "info");
      }
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
      else if (state.view === "dashboard") loadRecentLogs();
    } catch (err) { toast(err.message, "err"); }
  }

  async function ignoreTask(id, ignore) {
    try {
      await api("POST", `/api/tasks/${id}/${ignore ? "ignore" : "unignore"}`);
      toast(ignore ? "已忽略该媒体" : "已恢复该任务", "ok");
      await refreshStats();
      if (state.view === "tasks") loadTasks(true);
    } catch (err) { toast(err.message, "err"); }
  }

  async function deleteTask(id) {
    const ok = await confirmDialog("删除记录", "仅从数据库删除这条媒体任务记录（不会删除媒体文件和已下载的字幕文件）。确定继续吗？", "删除", true);
    if (!ok) return;
    try {
      await api("DELETE", `/api/tasks/${id}`);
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
    doManualSearch();
  }

  // ------------------------------------------------------------------
  // 手动搜索
  // ------------------------------------------------------------------
  function renderManual(root) {
    const m = state.manual;
    const meta = state.settingsMeta;
    const allLangs = ["zh-Hans", "zh-Bi", "zh-Hant", "en", "ja", "ko"];
    const selected = m.languages || ((meta && meta.settings && meta.settings.languages) || ["zh-Hans", "zh-Hant", "en"]);
    m.languages = selected;
    const locked = !!m.mediaId;
    const f = m.form;
    const banner = locked ? `<div class="shared-box" style="margin:0 0 12px;display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap">
        <div><strong>针对媒体任务搜索：</strong>${esc(m.mediaLabel)} <span class="muted small">${esc(m.mediaFile || "")}</span></div>
        <button class="btn btn-sm" type="button" data-action="manual-clear-media">切换为按片名搜索</button>
      </div>` : "";
    root.innerHTML = `
      <div class="card search-form section">
        <form id="manualForm" autocomplete="off">
          ${banner}
          <div class="form-row">
            <label class="field"><span class="lbl">片名 *</span>
              <input type="text" data-mfield="title" placeholder="例如：The Wandering Earth II / 流浪地球2" value="${esc(f.title)}" ${locked ? "disabled" : ""}></label>
            <label class="field"><span class="lbl">备用片名 / 英文名（可选）</span>
              <input type="text" data-mfield="alt_title" placeholder="中文文件名搭配英文片名可显著提高命中率" value="${esc(f.alt_title)}" ${locked ? "disabled" : ""}></label>
            <label class="field"><span class="lbl">年份（可选）</span>
              <input type="number" data-mfield="year" min="1900" max="2100" placeholder="2023" value="${esc(f.year)}" ${locked ? "disabled" : ""}></label>
            <label class="field"><span class="lbl">类型</span>
              <select data-mfield="is_tv" ${locked ? "disabled" : ""}>
                <option value="0" ${!f.is_tv ? "selected" : ""}>电影</option>
                <option value="1" ${f.is_tv ? "selected" : ""}>剧集</option>
              </select></label>
            <label class="field manual-tv ${f.is_tv ? "" : "hidden"}"><span class="lbl">季（季数）</span>
              <input type="number" data-mfield="season" min="0" max="99" placeholder="1" value="${esc(f.season)}" ${locked ? "disabled" : ""}></label>
            <label class="field manual-tv ${f.is_tv ? "" : "hidden"}"><span class="lbl">集（集数）</span>
              <input type="number" data-mfield="episode" min="0" max="9999" placeholder="1" value="${esc(f.episode)}" ${locked ? "disabled" : ""}></label>
          </div>
          <div style="margin-top:13px">
            <div class="lbl" style="font-size:12.5px;color:var(--text-2);font-weight:600;margin-bottom:6px">搜索语言</div>
            <div class="lang-checks">
              ${allLangs.map((l) => `<label class="chk"><input type="checkbox" class="m-lang" value="${l}" ${selected.includes(l) ? "checked" : ""}><span>${esc(langLabel(l))}</span></label>`).join("")}
            </div>
          </div>
          <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">
            <button class="btn btn-primary" type="submit" id="manualSubmitBtn">${m.loading ? "搜索中…" : "搜索字幕"}</button>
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
      language: "语言", bilingual: "双语", popularity: "热度",
    };
    const parts = [];
    Object.keys(detail).forEach((k) => {
      if (k === "raw") return;
      const v = detail[k];
      if (typeof v === "number") parts.push(`${labelMap[k] || k} ${v}`);
      else if (typeof v === "string" || typeof v === "boolean") parts.push(`${labelMap[k] || k} ${v}`);
    });
    return parts.join(" · ");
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
          : `<button class="btn btn-primary btn-sm" data-action="manual-download" data-uid="${uid}" ${downloading ? "disabled" : ""}>${downloading ? "下载中…" : "下载此字幕"}</button>`}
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
    if (m.loading) return `<div class="card"><div class="loading">正在并发搜索已启用的字幕库，请稍候…</div></div>`;
    if (m.error) return `<div class="card"><div class="empty"><div class="big">⚠</div>${esc(m.error)}</div></div>`;
    const r = m.result;
    if (!r) return `<div class="card"><div class="empty"><div class="big">⌕</div><div>输入片名开始搜索，或从「媒体任务」点击「搜候选」</div><div class="small muted" style="margin-top:6px">搜索会聚合所有已启用的字幕库，并按片名、年份、季集、语言、制作组、分辨率等规则打分</div></div></div>`;
    const errs = r.errors || [];
    const cands = r.candidates || [];
    const rej = r.rejected || [];
    const errHtml = errs.length ? `<div class="card card-pad section" style="border-color:#fde68a;background:var(--warn-soft)">
      <div style="font-weight:650;margin-bottom:6px;color:#92400e">${errs.length} 个字幕库本次请求失败（不影响其他来源）</div>
      ${errs.map((e) => `<div style="font-size:12.5px;color:#92400e;padding:2px 0">• <strong>${esc(e.name)}</strong>：${esc(e.message)}</div>`).join("")}
    </div>` : "";
    return `${errHtml}
      <div class="card card-pad">
        <div class="card-head" style="margin-bottom:10px">
          <h3>搜索结果：${esc(r.media.title || "")}</h3>
          <span class="muted small">收集到 ${r.total} 条原始候选 · 符合规则 ${cands.length} 条 · 自动下载阈值 ${r.threshold}</span>
        </div>
        ${cands.length ? `<div class="cand-list">${cands.map((c) => candidateCardHtml(c, false)).join("")}</div>`
          : `<div class="empty"><div class="big">∅</div>没有通过匹配规则的候选字幕${errs.length ? "（部分字幕库请求失败，见上方提示）" : ""}<div class="small muted" style="margin-top:6px">可以尝试补充英文片名、年份或切换剧集类型后再次搜索</div></div>`}
        ${rej.length ? `<details class="rej-box"><summary>查看被规则排除的候选（${rej.length} 条，仅供排查）</summary>
          <div class="cand-list" style="margin-top:8px">${rej.map((c) => candidateCardHtml(c, true)).join("")}</div></details>` : ""}
      </div>`;
  }

  async function doManualSearch() {
    const m = state.manual;
    if (m.loading) return;
    const langEls = $$(".m-lang");
    const langs = langEls.length
      ? langEls.filter((el) => el.checked).map((el) => el.value)
      : (m.languages || ((state.settingsMeta && state.settingsMeta.settings.languages) || ["zh-Hans", "zh-Hant", "en"]));
    if (!langs.length) { toast("请至少选择一种搜索语言", "warn"); return; }
    m.languages = langs;
    const payload = { languages: langs };
    if (m.mediaId) {
      payload.media_id = m.mediaId;
    } else {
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
      if (state.view === "manual") {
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
      btn.textContent = downloading ? "下载中…" : "下载此字幕";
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
    return `<div class="provider-grid">${items.map(providerCardHtml).join("")}</div>
      <div class="card card-pad" style="margin-top:14px;background:var(--panel-2)">
        <div class="muted small" style="line-height:1.9">
          <strong>说明：</strong>所有字幕库均按各自官网的免费方式接入，不需要付费订阅。<br>
          • <strong>Subf2m / SubtitleCat</strong>：免登录可直接使用；<br>
          • <strong>SubHD</strong>：支持邮箱密码自动登录或粘贴浏览器 Cookie；新版下载接口要求微信公众号验证时，请点击 SubHD 卡片上的「微信验证」按钮，把页面生成的 6 位数字发送到公众号「火星研究社」（仅扫码关注不够），程序会自动检测解锁并保存会话 Cookie（30 天有效）；<br>
          • <strong>OpenSubtitles</strong>：必须填写官网免费申请的 API Key，填写用户名密码可自动登录并计入每日额度；<br>
          • <strong>SubDL / ASSRT</strong>：填写账号面板里免费的 API Key / Token；<br>
          • <strong>字幕库（Zimuku）</strong>：实验性来源，站点有 WAF 验证且域名易变化，默认关闭，建议填写可用域名与浏览器 Cookie。
        </div>
      </div>`;
  }

  function providerCardHtml(p) {
    const cfg = p.config || {};
    const sec = p.secrets_set || {};
    const testRes = state.providers.tests[p.id];
    const fields = (p.fields || []).map((f) => {
      const isSecret = !!f.secret;
      const val = isSecret ? "" : (cfg[f.key] || "");
      const ph = isSecret && sec[f.key] ? "已设置，留空保持不变（如需修改请重新输入）" : (f.placeholder || "");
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
      <div class="provider-desc">${esc(p.description || "")}</div>
      <div class="provider-hint">💡 ${esc(p.auth_hint || "")}</div>
      <div class="provider-fields">${fields}</div>
      ${testRes ? `<div class="test-result ${testRes.ok ? "ok" : "err"}">${testRes.ok ? "✓ " : "✗ "}${esc(testRes.message || "")}</div>` : ""}
      <div class="provider-foot">
        <button class="btn btn-primary btn-sm" data-action="provider-save" data-pid="${esc(p.id)}">保存</button>
        <button class="btn btn-sm" data-action="provider-test" data-pid="${esc(p.id)}">测试连接</button>
        ${p.id === "subhd" ? `<button class="btn btn-sm" data-action="provider-subhd-wechat" data-pid="subhd" title="获取微信验证数字并检测解锁状态">微信验证</button>` : ""}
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
      let v = f.type === "textarea" ? input.value.trim() : input.value.trim();
      if (f.secret && !v) return; // 留空保持原值
      payload[f.key] = v;
    });
    const btn = $(`[data-action="provider-save"][data-pid="${CSS.escape(pid)}"]`, card);
    if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
    try {
      const data = await api("POST", `/api/providers/${pid}`, payload);
      const idx = (state.providers.items || []).findIndex((x) => x.id === pid);
      if (idx >= 0 && data.item) state.providers.items[idx] = { ...state.providers.items[idx], ...data.item };
      toast(`已保存 ${data.item ? data.item.name : pid} 配置`, "ok");
      const grid = $("#providerGrid");
      if (grid) grid.innerHTML = renderProviderGrid();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "保存"; }
    }
  }

  async function openSubhdWechat() {
    clearSubhdWechatTimer();
    openModal("SubHD 微信验证", `<div class="loading">获取验证数字中…</div>`, `<button class="btn" data-close="1">关闭</button>`);
    try {
      const data = await api("POST", "/api/providers/subhd/wechat/start");
      if (data.verified) {
        updateModalBody(`<div class="test-result ok" style="display:block;padding:14px 16px;line-height:1.9;font-size:14px">✓ ${esc(data.message || "当前会话已完成微信验证，30 天内无需再次验证")}</div>`);
        updateModalFoot(`<button class="btn" data-close="1">关闭</button><button class="btn btn-primary" data-action="tasks-retry-failed-modal">重试全部失败任务</button>`);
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
            <div>1. 微信扫码关注公众号「火星研究社」（已关注可跳过）。</div>
            <div>2. 在公众号里发送下方 6 位数字：</div>
            <div style="margin:10px 0;text-align:center"><span class="mono" style="font-size:30px;font-weight:800;letter-spacing:6px;color:#e5484d;background:var(--panel-2,#f5f7fa);padding:6px 14px;border-radius:10px;display:inline-block">${esc(data.code || "")}</span></div>
            <div>3. <strong>只扫码关注不够</strong>，必须把这个数字发送到公众号；本应用会自动检测并解锁（数字约 5 分钟内有效）。</div>
            <div id="subhdWechatStatus" class="muted small" style="margin-top:8px">等待发送数字…（每 3 秒自动检测）</div>
          </div>
        </div>`);
      updateModalFoot(`<button class="btn" data-action="provider-subhd-wechat">刷新数字</button><button class="btn" data-close="1">关闭</button>`);
      startSubhdWechatPoll();
    } catch (err) {
      updateModalBody(`<div class="empty">获取失败：${esc(err.message)}</div>`);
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
          updateModalBody(`<div class="test-result ok" style="display:block;padding:14px 16px;line-height:1.9;font-size:14px">✓ <strong>微信验证成功！</strong><br>本应用已解锁 SubHD 下载（30 天内无需再次验证）。现在可以点击下方「重试全部失败任务」重新下载之前失败的字幕。</div>`);
          updateModalFoot(`<button class="btn" data-close="1">关闭</button><button class="btn btn-primary" data-action="tasks-retry-failed-modal">重试全部失败任务</button>`);
          toast("SubHD 微信验证成功", "ok");
          await refreshStats();
        } else {
          el.textContent = "尚未检测到发送记录，请在公众号发送上面的数字…";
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
    if (btn) { btn.disabled = true; btn.textContent = "测试中…"; }
    try {
      const data = await api("POST", `/api/providers/${pid}/test`);
      state.providers.tests[pid] = data.result || { ok: false, message: "无返回" };
    } catch (err) {
      state.providers.tests[pid] = { ok: false, message: err.message };
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "测试连接"; }
      const grid = $("#providerGrid");
      if (grid && state.view === "providers") grid.innerHTML = renderProviderGrid();
    }
  }

  // ------------------------------------------------------------------
  // 设置
  // ------------------------------------------------------------------
  async function loadSettingsData() {
    state.settingsLoading = true;
    try {
      const data = await api("GET", "/api/settings");
      state.settingsMeta = data;
      state.settingsDraft = deepCopy(data.settings);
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
    const langs = ["zh-Hans", "zh-Bi", "zh-Hant", "en", "ja", "ko"];
    const dirs = (d.media_dirs || []).map((p) => {
      const c = state.dirChecks[p];
      let tag = `<span class="pill gray">检查中…</span>`;
      if (c) {
        if (!c.exists) tag = `<span class="pill red">不存在</span>`;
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
    }).join("") || `<div class="muted small" style="padding:6px 0">还没有添加媒体目录</div>`;
    const sharedRoots = meta.fs_roots || [];
    const sharedHtml = `<div class="shared-box">
      <div style="display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap">
        <span><strong>飞牛已授权目录</strong> <span class="muted small">来源：${esc(meta.fs_source || "—")}</span></span>
        <button class="btn btn-sm" type="button" data-action="settings-refresh-shared">刷新</button>
      </div>
      ${meta.fs_note ? `<div class="muted small" style="margin-top:4px">${esc(meta.fs_note)}</div>` : ""}
      <div class="shared-list">${sharedRoots.length ? sharedRoots.map((p) => `<button type="button" class="shared-chip" data-action="settings-add-dir" data-path="${esc(p)}">＋ ${esc(p)}</button>`).join("") : `<span class="muted small">未发现授权目录，可在下方手动输入路径或使用「浏览…」</span>`}</div>
    </div>`;
    const mc = d.manual_dir ? state.dirChecks[d.manual_dir] : null;
    let manualTag = "";
    if (d.manual_dir && mc) manualTag = mc.exists && mc.is_dir ? (mc.writable ? `<span class="pill green">可写</span>` : `<span class="pill amber">只读</span>`) : `<span class="pill red">不可用</span>`;

    root.innerHTML = `
      <div class="settings-grid">
        <div class="span2 card card-pad">
          <div class="card-head"><h3>媒体目录</h3><span class="spacer"></span>
            <span class="muted small">支持普通视频文件与 .strm 文件；字幕会写入媒体同目录</span></div>
          <div class="dir-list" id="settingsDirList">${dirs}</div>
          <div class="dir-add">
            <input type="text" id="newDirInput" placeholder="输入绝对路径，例如 /vol1/1000/Strm" autocomplete="off">
            <button class="btn" type="button" data-action="settings-browse-dir">浏览…</button>
            <button class="btn btn-primary" type="button" data-action="settings-add-dir-input">添加目录</button>
          </div>
          ${sharedHtml}
          <div class="set-help">若目录显示「无读取权限」，请在 NAS SSH 执行：<code>sudo setfacl -R -m u:subhunter:rX /你的/媒体目录</code>（写入字幕需要 rwX）。</div>
        </div>

        <fieldset class="block">
          <legend>监控与扫描</legend>
          <div class="set-rows">
            ${switchItem("watch_enabled", "实时监控媒体目录", "使用 inotify 监听新增/移入的视频与 .strm 文件，文件写入完成后自动搜索字幕")}
            ${switchItem("scan_enabled", "启用定时增量扫描", "定时巡检媒体目录：只处理新文件、变化文件与丢失字幕的任务")}
            ${switchItem("scan_on_start", "启动时自动扫描", "应用启动后立即执行一次增量扫描")}
            ${numItem("scan_interval_minutes", "定时扫描间隔（分钟）", "0 表示关闭定时巡检；默认 360 分钟（6 小时）", 0, 43200)}
            ${numItem("min_file_size_mb", "最小媒体文件大小（MB）", "小于该体积的视频文件视为样片/预告而跳过；.strm 不受此限制", 0, 100000)}
            ${numItem("stabilize_seconds", "新文件稳定等待（秒）", "实时监控发现文件后等待其大小和修改时间不再变化再处理，避免处理正在复制的文件", 0, 300)}
            ${numItem("poll_interval_seconds", "轮询兜底间隔（秒）", "inotify 不可用时按此间隔执行增量扫描；可用时作为低频安全巡检", 5, 3600)}
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>搜索与下载</legend>
          <div class="set-rows">
            <div class="set-item">
              <div class="si-text"><div class="si-title">偏好语言（按顺序优先）</div><div class="si-desc">会自动补全缺失的语言，例如已有英文但缺中文时只搜索中文</div></div>
            </div>
            <div class="lang-checks" style="padding:2px 0 4px">
              ${langs.map((l) => `<label class="chk"><input type="checkbox" data-lang-check value="${l}" ${(d.languages || []).includes(l) ? "checked" : ""}><span>${esc(langLabel(l))}</span></label>`).join("")}
            </div>
            ${switchItem("prefer_bilingual", "优先双语字幕", "简英/繁英等双语字幕在评分时获得额外加分")}
            <div class="set-item">
              <div class="si-text"><div class="si-title">TMDB 自动补全中英文片名（可选）</div><div class="si-desc">填写免费申请的 TMDB API Key 后：当文件名/NFO/目录只有单一语言标题时，自动查询并补全中英文别名再搜索。不填则完全关闭；Key 可填 v3 API Key 或 v4 Read Access Token，API 地址可改为国内反代</div></div>
              <div class="si-ctrl wide" style="display:flex;gap:8px;flex-wrap:wrap">
                <input type="password" data-setting="tmdb_api_key" value="${esc(d.tmdb_api_key || "")}" placeholder="TMDB API Key（留空关闭）" autocomplete="off" style="flex:1;min-width:220px">
                <input type="text" data-setting="tmdb_api_base" value="${esc(d.tmdb_api_base || "https://api.themoviedb.org/3")}" placeholder="https://api.themoviedb.org/3" autocomplete="off" style="flex:1;min-width:220px">
              </div>
            </div>
            ${numItem("auto_threshold", "自动下载阈值（0-100）", "最高匹配分达到阈值才自动下载；调低更容易命中，调高更精确（默认 50）", 0, 100)}
            ${numItem("workers", "并发任务数", "同时处理的任务数量（1-6），过高可能触发字幕站限流", 1, 6)}
            ${numItem("max_attempts", "失败自动重试上限", "定时扫描对失败任务最多重试的次数；超过后不再自动重试，可手动重试或全量扫描", 1, 8)}
            ${numItem("request_timeout", "单次网络请求超时（秒）", "请求字幕库和下载字幕的超时时间", 5, 120)}
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>字幕命名与文件</legend>
          <div class="set-rows">
            <div class="set-item">
              <div class="si-text"><div class="si-title">命名方式</div><div class="si-desc">写入媒体同目录，播放器/刮削器按语言自动加载</div></div>
              <div class="si-ctrl wide">
                <select data-setting="naming">
                  <option value="lang" ${d.naming === "lang" ? "selected" : ""}>片名.语言.srt（推荐）</option>
                  <option value="same" ${d.naming === "same" ? "selected" : ""}>与媒体同名 .srt</option>
                  <option value="custom" ${d.naming === "custom" ? "selected" : ""}>自定义模板</option>
                </select>
              </div>
            </div>
            <div class="set-item" id="tplRow" ${d.naming === "custom" ? "" : "hidden"}>
              <div class="si-text"><div class="si-title">自定义模板</div><div class="si-desc">可用变量：{name} 媒体名、{lang} 语言代码、{ext} 后缀、{provider} 字幕库、{title} 片名</div></div>
              <div class="si-ctrl wide"><input type="text" data-setting="naming_template" value="${esc(d.naming_template || "{name}.{lang}.{ext}")}"></div>
            </div>
            ${switchItem("convert_utf8", "字幕转 UTF-8 编码", "把 GBK / Big5 / UTF-16 等编码统一转为 UTF-8，避免播放器乱码")}
            ${switchItem("overwrite_existing", "覆盖已存在的同名字幕", "关闭时保护已有字幕文件；开启后自动下载会覆盖同路径文件")}
            <div class="set-item">
              <div class="si-text"><div class="si-title">排除关键词</div><div class="si-desc">文件名包含这些关键词时跳过（英文用逗号或换行分隔），默认排除 sample / trailer / 预告 / 花絮 等</div></div>
            </div>
            <textarea data-setting="exclude_keywords" rows="2" placeholder="sample, trailer, 预告, 花絮">${esc((d.exclude_keywords || []).join(", "))}</textarea>
          </div>
        </fieldset>

        <fieldset class="block">
          <legend>手动下载目录与其他</legend>
          <div class="set-rows">
            <div class="set-item">
              <div class="si-text"><div class="si-title">手动下载目录</div><div class="si-desc">「手动搜索」按片名下载时字幕保存到这里（从媒体任务发起的搜索则写入媒体同目录）</div></div>
            </div>
            <div class="dir-add">
              <input type="text" data-setting="manual_dir" value="${esc(d.manual_dir || "")}" placeholder="/vol1/1000/字幕下载" autocomplete="off">
              <button class="btn" type="button" data-action="settings-browse-manual">浏览…</button>
              ${d.manual_dir ? `<button class="btn btn-sm btn-danger" type="button" data-action="settings-clear-manual">清除</button>` : ""}
              ${manualTag}
            </div>
            ${numItem("log_retention", "日志保留条数", "超过约两倍时自动清理较旧日志", 200, 100000)}
            <div class="set-item">
              <div class="si-text"><div class="si-title">数据存储位置</div><div class="si-desc mono" style="word-break:break-all">${esc((state.stats && state.stats.data_dir) || "")}</div></div>
            </div>
          </div>
        </fieldset>
      </div>
      <div class="save-bar">
        <span class="muted small" id="settingsDirtyHint" style="margin-right:auto">修改后请点击右侧保存</span>
        <button class="btn" type="button" data-action="settings-reset">放弃修改</button>
        <button class="btn btn-primary" type="button" data-action="settings-save">保存设置</button>
      </div>`;
    // 更新媒体目录列表时如仅目录变化，重绘即可
  }

  function readSettingsInputs() {
    const d = state.settingsDraft;
    if (!d) return;
    $$("[data-setting]").forEach((el) => {
      const key = el.dataset.setting;
      if (el.type === "checkbox") d[key] = el.checked;
      else if (el.type === "number") d[key] = el.value === "" ? 0 : Number(el.value);
      else if (key === "exclude_keywords") d[key] = el.value.split(/[,\n，]+/).map((s) => s.trim()).filter(Boolean);
      else d[key] = el.value;
    });
    d.languages = $$("[data-lang-check]:checked").map((el) => el.value);
  }

  async function saveSettings() {
    readSettingsInputs();
    const d = deepCopy(state.settingsDraft);
    const btn = $('[data-action="settings-save"]');
    if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
    try {
      const data = await api("PUT", "/api/settings", d);
      state.settingsDraft = deepCopy(data.settings);
      state.dirChecks = {};
      if (data.scan && data.scan.started) toast("设置已保存，" + (data.scan.message || "已触发扫描"), "ok");
      else toast("设置已保存", "ok");
      await loadSettingsData();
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
        <span class="muted">当前：</span><strong>${esc(cur || "请选择根目录 / 飞牛已授权目录")}</strong>
      </div>
      ${data.note && !cur ? `<div class="shared-box" style="margin:0 0 10px">${esc(data.note)}</div>` : ""}
      <div class="fs-entries">
        ${entries.length ? entries.map((e) => `<button type="button" class="fs-entry" data-action="fs-enter" data-path="${esc(e.path)}">
            <span>📁</span><span class="fname">${esc(e.name)}</span>
            <span class="fmeta">${e.readable ? (e.writable ? "可读写" : "只读") : "无权限"} · 点击进入</span>
          </button>`).join("") : `<div class="muted small" style="padding:14px">此目录下没有子文件夹</div>`}
      </div>
      <div class="muted small" style="margin-top:8px">提示：只能浏览飞牛已授权给「字幕猎手」的共享文件夹；若目标目录未出现，请到飞牛「应用中心 → 字幕猎手 → 文件夹授权」添加。</div>`;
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
      else toast("该目录已在媒体目录列表中", "warn");
    }
    closeModal();
    refreshDirChecks([path]).then(() => {
      if (state.view === "settings") renderView();
    });
  }

  function addMediaDir(path) {
    path = (path || "").trim();
    if (!path) { toast("请输入目录路径", "warn"); return; }
    if (!path.startsWith("/")) { toast("请输入以 / 开头的绝对路径", "warn"); return; }
    if (path.length > 1) path = path.replace(/\/+$/, "");
    const d = state.settingsDraft;
    d.media_dirs = d.media_dirs || [];
    if (d.media_dirs.includes(path)) { toast("该目录已添加", "warn"); return; }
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
        const ok = await confirmDialog("全量扫描", "全量扫描会<b>重新搜索并下载</b>数据库中全部媒体（包括已下载过和之前未找到的），且会覆盖本软件此前下载的同名字幕。<br><br>确定要继续吗？", "开始全量扫描", false);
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
        // 任务
        case "tasks-tab":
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
        case "tasks-refresh": loadTasks(); break;
        case "tasks-retry-failed": retryAllFailed(false); break;
        case "tasks-retry-failed-modal": retryAllFailed(true); break;
        case "tasks-retry-not-found": retryAllNotFound(false); break;
        case "task-detail": openTaskDetail(id); break;
        case "task-retry": retryTask(id, false); break;
        case "task-retry-full":
        case "task-detail-full": retryTask(id, true); break;
        case "task-detail-retry": retryTask(id, false); break;
        case "task-ignore": ignoreTask(id, true); break;
        case "task-unignore": ignoreTask(id, false); break;
        case "task-delete": deleteTask(id); break;
        case "task-search": taskToManualSearch(id); break;
        case "task-detail-search": taskToManualSearch(id); break;
        // 手动搜索
        case "manual-clear-media":
          state.manual.mediaId = null; state.manual.mediaLabel = ""; state.manual.mediaFile = "";
          state.manual.result = null; state.manual.error = "";
          renderView();
          break;
        case "manual-reset":
          state.manual.mediaId = null; state.manual.mediaLabel = ""; state.manual.mediaFile = "";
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
        case "settings-save": saveSettings(); break;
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
            toast(`已刷新：发现 ${(data.paths || []).length} 个授权目录`, "ok");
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
          const ok = await confirmDialog("清空日志", "确定清空全部运行日志吗？", "清空", true);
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
      if (t.id === "taskQuery") {
        clearTimeout(state.timers.taskQuery);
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
      if (t.dataset.setting !== undefined && state.settingsDraft) {
        const key = t.dataset.setting;
        if (t.type === "checkbox") state.settingsDraft[key] = t.checked;
        else if (t.type === "number") state.settingsDraft[key] = t.value === "" ? 0 : Number(t.value);
        else if (key === "exclude_keywords") state.settingsDraft[key] = t.value.split(/[,\n，]+/).map((s) => s.trim()).filter(Boolean);
        else state.settingsDraft[key] = t.value;
        const hint = $("#settingsDirtyHint");
        if (hint) hint.textContent = "有未保存的修改，请点击「保存设置」";
        return;
      }
      if (t.type === "checkbox" && t.dataset.langCheck !== undefined && state.settingsDraft) {
        state.settingsDraft.languages = $$("[data-lang-check]:checked").map((el) => el.value);
        const hint = $("#settingsDirtyHint");
        if (hint) hint.textContent = "有未保存的修改，请点击「保存设置」";
      }
    });

    document.addEventListener("change", (e) => {
      const t = e.target;
      if (!t) return;
      if (t.id === "taskKind") { state.tasks.kind = t.value; state.tasks.page = 1; loadTasks(); return; }
      if (t.id === "taskSort") { state.tasks.sort = t.value; state.tasks.page = 1; loadTasks(); return; }
      if (t.id === "logLevel") { state.logs.level = t.value; loadLogs(); return; }
      if (t.id === "logCategory") { state.logs.category = t.value; loadLogs(); return; }
      if (t.id === "logAuto") { state.logs.auto = t.checked; return; }
      if (t.dataset.mfield === "is_tv" && state.manual) {
        state.manual.form.is_tv = t.value === "1";
        $$(".manual-tv").forEach((el) => el.classList.toggle("hidden", !state.manual.form.is_tv));
        return;
      }
      if (t.dataset.setting !== undefined && state.settingsDraft) {
        const key = t.dataset.setting;
        if (t.type === "checkbox") state.settingsDraft[key] = t.checked;
        else if (t.type === "number") state.settingsDraft[key] = t.value === "" ? 0 : Number(t.value);
        else if (key === "exclude_keywords") state.settingsDraft[key] = t.value.split(/[,\n，]+/).map((s) => s.trim()).filter(Boolean);
        else state.settingsDraft[key] = t.value;
        if (key === "naming") {
          const row = $("#tplRow");
          if (row) row.hidden = t.value !== "custom";
        }
        const hint = $("#settingsDirtyHint");
        if (hint) hint.textContent = "有未保存的修改，请点击「保存设置」";
        return;
      }
      if (t.type === "checkbox" && t.dataset.langCheck !== undefined && state.settingsDraft) {
        state.settingsDraft.languages = $$("[data-lang-check]:checked").map((el) => el.value);
      }
    });

    document.addEventListener("submit", (e) => {
      if (e.target && e.target.id === "manualForm") {
        e.preventDefault();
        if (state.manual && !state.manual.mediaId) {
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
    // 预先加载设置元数据（手动搜索的语言选项依赖它）
    try {
      const data = await api("GET", "/api/settings");
      state.settingsMeta = data;
      if (!state.settingsDraft) state.settingsDraft = deepCopy(data.settings);
      if (!state.manual.languages) state.manual.languages = (data.settings.languages || ["zh-Hans", "zh-Hant", "en"]).slice();
    } catch (err) { /* 离线时由轮询提示 */ }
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