/* op-upgrade — M1 只读仪表盘前端（vanilla JS，无构建链） */
"use strict";

let STR = {};
let LANG = "zh";
let CFG = null;          // /api/config 响应
let ENV_SECRETS = [];    // 部署 env 注入的凭据（/api/secrets.env_secrets）
const envTokLabel = () => ENV_SECRETS.length
  ? "env · " + ENV_SECRETS.map((x) => x.id).join(" / ")
  : "no-token";
let STATUS = null;       // /api/status 响应
let LOG_TIMER = null;

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function t(key, args) {
  let s = STR[key] ?? key;
  if (args) for (const k of Object.keys(args)) s = s.replaceAll(`{${k}}`, String(args[k]));
  return s;
}

function stageName(k) {
  return STR["stage." + k] ? t("stage." + k) : k;
}

function evText(e) {
  // 事件结构化翻译：有 ev.<code> 词条按当前语言渲染，否则回退存储的原文
  const key = "ev." + e.code;
  if (STR[key]) {
    return t(key, { device: e.device || "", host: e.host || "", stage: e.stage ? stageName(e.stage) : "",
                    before: e.before || "", after: e.after || "", expected: e.expected || "",
                    free: e.free ?? "", total: e.total ?? "", need: e.need ?? "",
                    desc: e.desc || "", ok: e.ok || "", elapsed: e.elapsed ?? "",
                    text: e.text || "", detail: e.detail || "",
                    sha: e.sha || "", attempt: e.attempt ?? "",
                    url: e.url || "",
                    timeout: e.timeout ?? "", fw_size: e.fw_size ?? "", cfg: e.cfg ?? "",
                    margin: e.margin ?? "", state: e.state || "",
                    sid: e.sid || "", src_id: e.src_id || "", channel: e.channel || "",
                    run_id: e.run_id ?? "", status: e.status || "", conclusion: e.conclusion || "",
                    max: e.max ?? "", delay: e.delay ?? "" });
  }
  return e.msg;
}

function resText(x) {
  // run 结果码翻译：rc.<code> 优先，回退运行时存储的文案
  return STR["rc." + x.code] ? t("rc." + x.code) : (x.text || "");
}

function resLabel(x) {
  const text = resText(x);
  return x.code === 0 ? text : `${x.code} ${text}`;
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  const body = await r.json().catch(() => ({}));
  if (!r.ok) {
    // 结构化错误：err_key 按当前语言渲染，回退中文原文（不再中文直出）
    if (body.err_key && STR["err." + body.err_key]) {
      throw new Error(t("err." + body.err_key, body.err_params || {}));
    }
    throw new Error(body.error || `HTTP ${r.status}`);
  }
  return body;
}

function toast(msg, ms = 2600) {
  const el = $("#toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(el._h);
  el._h = setTimeout(() => { el.hidden = true; }, ms);
}

/* ---------- 主题 / 语言 ---------- */
const media = window.matchMedia("(prefers-color-scheme: dark)");
function applyTheme(mode) {
  const set = (m) => { document.documentElement.dataset.theme = m; };
  if (mode === "light" || mode === "dark") set(mode);
  else set(media.matches ? "dark" : "light");
}
media.addEventListener("change", () => {
  if ((CFG && CFG.theme || "auto") === "auto") applyTheme("auto");
});

function fillSelect(sel, opts, val) {
  sel.innerHTML = opts.map(([v, label]) =>
    `<option value="${esc(v)}"${v === val ? " selected" : ""}>${esc(label)}</option>`).join("");
}

/* ---------- 导航 ---------- */
const TABS = ["overview", "devices", "firmware", "runs", "settings"];

function renderTabs(active) {
  $("#tabs").innerHTML = TABS.map((id) =>
    `<button class="tab${id === active ? " active" : ""}" data-tab="${id}">${esc(t("nav." + id))}</button>`
  ).join("");
  $("#tabs").querySelectorAll(".tab").forEach((b) => {
    b.onclick = () => { location.hash = "#/" + b.dataset.tab; };
  });
}

function currentTab() {
  const h = (location.hash || "").replace("#/", "");
  return TABS.includes(h) ? h : "overview";
}

/* ---------- 总览 ---------- */
function statCard(k, v, cls = "") {
  return `<div class="stat ${cls}"><div class="k">${esc(k)}</div><div class="v">${v}</div></div>`;
}

function snapCell(r) {
  const s = r.snapshots;
  if (r.kind !== "vm") return `<span class="badge mute plain">${esc(t("dev.no_pve"))}</span>`;
  if (!s) return `<span class="muted">${esc(t("common.na"))}</span>`;
  if (s.error) return `<span class="badge err plain">${esc(s.error)}</span>`;
  let html = `<span class="badge ${r.snap_over ? "warn" : "info"} plain">${esc(t("snap.count", { n: s.items.length }))}</span>`;
  if (s.ours) html += ` <span class="badge info plain">${esc(t("snap.ours_n", { n: s.ours }))}</span>`;
  if (r.snap_over) html += ` <span class="badge warn">!</span>`;
  return html;
}

function statusBadge(r) {
  if (!r.online) return `<span class="badge err">${esc(t("common.offline"))}</span>`;
  // 家族错配（系列读取策略未命中）优先于通用探测失败
  if (r.family_ok === false) return `<span class="badge warn">${esc(t("dev.family_bad"))}</span>`;
  if (r.error && r.error !== "no-distrib") return `<span class="badge warn">${esc(t("dev.probe_fail"))}</span>`;
  // 版本状态一眼可辨：当前 ≥ 期望 → 绿；低于 → 琥珀
  if (r.expected && r.build_date) {
    if (r.build_date >= r.expected) {
      return `<span class="badge ok">${esc(r.build_date === r.expected ? t("dev.match") : t("dev.ahead"))}</span>`;
    }
    return `<span class="badge warn">${esc(t("ov.need_upgrade"))}</span>`;
  }
  if (r.need_upgrade) return `<span class="badge warn">${esc(t("dev.mismatch"))}</span>`;
  return `<span class="badge ok">${esc(t("common.online"))}</span>`;
}

function dateColor(r) {
  if (r.family_ok === false) return "var(--warn-color-high)";
  if (!r.expected || !r.build_date) return "";
  return r.build_date >= r.expected ? "var(--success-color-high)" : "var(--warn-color-high)";
}
function dateStyle(r) {
  const c = dateColor(r);
  return c ? ` style="color:${c};font-weight:700"` : "";
}

function matrixRows(rows) {
  return rows.map((r) => `
    <tr class="clickable" data-dev="${esc(r.id)}" data-auto="${r.automated ? 1 : 0}" draggable="true">
      <td><b>${esc(r.name)}</b> ${r.role === "primary" ? `<span class="badge info plain">${esc(t("dev.role.primary"))}</span>` : ""}
          ${r.group ? `<span class="muted"> · ${esc(r.group)}</span>` : ""}</td>
      <td>${statusBadge(r)}</td>
      <td class="mono"${dateStyle(r)}><span class="d-full">${esc(r.build_date || "—")}</span><span class="d-mini">${esc(r.build_date ? r.build_date.slice(5) : "—")}</span></td>
      <td class="mono">${esc(r.expected || "—")}</td>
      <td>${snapCell(r)}</td>
      <td>${r.via ? `<span class="chip">${esc(t("probe." + r.via))}</span>` : `<span class="muted">—</span>`}</td>
    </tr>`).join("");
}

function cronFieldList(field, lo, hi) {
  // 展开5字段 cron 子集（* / a / a-b / */n / a/n / 逗号列表）→ 排序整数数组
  const out = new Set();
  for (const raw of String(field || "").split(",")) {
    let p = raw.trim();
    if (!p) return null;
    let step = 0;
    if (p.includes("/")) {
      const seg = p.split("/");
      step = parseInt(seg[1], 10);
      p = seg[0];
      if (!step || step < 1) return null;
    }
    let a, b;
    if (p === "*") { a = lo; b = hi; }
    else if (p.includes("-")) {
      const seg = p.split("-");
      a = parseInt(seg[0], 10); b = parseInt(seg[1], 10);
    } else {
      a = parseInt(p, 10); b = step > 1 ? hi : a;
    }
    if (Number.isNaN(a) || Number.isNaN(b) || a > b) return null;
    if (a < lo || b > hi) return null;          // 越界值（如 hour=31）→ 整体回退原文
    if (step > 1) { for (let i = a; i <= b; i += step) out.add(i); }
    else { for (let i = a; i <= b; i++) out.add(i); }
  }
  return [...out].sort((x, y) => x - y);
}

function cronHuman(expr) {
  // crond 语言 → 人类可读（总览计划卡）；不支持的形状回退原文
  const f = String(expr || "").trim().split(/\s+/);
  if (f.length !== 5) return "";
  const mins = cronFieldList(f[0], 0, 59);
  const hours = cronFieldList(f[1], 0, 23);
  const doms = cronFieldList(f[2], 1, 31);
  const mons = cronFieldList(f[3], 1, 12);
  let dows = cronFieldList(f[4], 0, 7);
  if (!mins || !hours || !doms || !mons || !dows) return "";
  if (mins.length !== 1 || hours.length !== 1) return "";
  dows = [...new Set(dows.map((d) => d % 7))];
  const pad = (n) => String(n).padStart(2, "0");
  const time = `${pad(hours[0])}:${pad(mins[0])}`;
  const en = (typeof LANG !== "undefined" ? LANG : CFG.lang) === "en";
  const dzh = ["日", "一", "二", "三", "四", "五", "六"];
  const den = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  if (dows.length !== 7) {
    // dow 与 dom/mon 同时限定 = 交集语义（如“31日且周六”），按“每周”翻会失真 → 回退原文
    if (doms.length !== 31 || mons.length !== 12) return "";
    const days = [...dows].sort((a, b) => ((a + 6) % 7) - ((b + 6) % 7))
      .map((d) => (en ? den[d] : dzh[d]));
    return t("cron.weekly", { days: days.join(en ? ", " : "、"), time });
  }
  if (doms.length !== 31 && mons.length !== 12) {
    return t("cron.months_dom", { months: mons.join("/"), dom: doms.join("/"), time });
  }
  if (doms.length !== 31) return t("cron.monthly", { dom: doms.join("/"), time });
  if (mons.length !== 12) return "";
  return t("cron.daily", { time });
}

function fmtNext(iso) {
  if (!iso) return "";
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/);
  if (!m) return iso;
  const y = new Date().getFullYear();
  return parseInt(m[1], 10) === y ? `${m[2]}-${m[3]} ${m[4]}` : `${m[1]}-${m[2]}-${m[3]} ${m[4]}`;
}

function planCard(next) {
  const p = (CFG && CFG.config.plan) || {};
  const cell = (cron, nx) => {
    if (!(cron || "").trim()) return `<span class="muted">—</span>`;
    const h = cronHuman(cron);
    return `${h ? esc(h) + " " : ""}<span class="muted mono">${esc(cron)}</span>` +
      (nx ? ` · <b>${esc(t("ov.next_run"))} ${esc(fmtNext(nx))}</b>` : "");
  };
  const rows = ["publish", "snapshot", "upgrade", "upgrade_primary", "snapshot_clean"]
    .map((k) => `<div class="kv"><span class="k">${stageName(k)}</span><span class="v">${cell(p[k], next && next[k])}</span></div>`).join("");
  const b = (p.build && typeof p.build === "object") ? p.build : {};
  const brows = Object.keys(b).filter((k) => (b[k] || "").trim())
    .map((k) => `<div class="kv"><span class="k">${esc(t("stage.build"))} · ${esc(k)}</span><span class="v">${cell(b[k], next && next.build && next.build[k])}</span></div>`).join("");
  // 排布 = 设计链路顺序：build（编译，按源）→ publish → snapshot → upgrade → snapshot_clean
  return `<div class="card"><h2>${esc(t("ov.plan"))}<span class="sub">cron</span></h2>${brows}${rows}</div>`;
}

function alertsOf(st) {
  const out = [];
  for (const r of st.devices) {
    // 总览告警 = 版本域：快照超额（升级前置）+ 版本读取失败；
    // 在线状态（离线/探测失败）归设备页“在线状态”列，不再重复上总览
    if (r.snap_over) out.push(["warn", r.name, `${t("ov.snap_over")} (${st.keep_max})`]);
    if (r.error === "no-distrib") out.push(["warn", r.name, t("dev.probe_fail") + " · no-distrib"]);
  }
  return out;
}

async function renderOverview() {
  $("#main").innerHTML = `<div class="loading">${esc(t("common.loading"))}</div>`;
  try {
    STATUS = await api("/api/status");  // 进页即取新鲜快照（读缓存文件，无设备探测）
    const st = STATUS, s = st.summary;
    const alerts = alertsOf(st);
    let pl = { next: {} };
    try { pl = await api("/api/plan"); } catch (e) { /* next 缺失不阻塞 */ }
    // 就绪 = 在线 且 已取到版本 且 不需升级——离线/未取到版本绝不算“就绪”（2026-12-25 修：254 离线被误当已最新）
    const ready = st.devices.filter((d) => d.online && d.build_date && !d.need_upgrade).length;
    $("#main").innerHTML = `
      <div class="grid cols-3">
        ${statCard(t("ov.ready"), `${ready}<small> / ${s.total}</small>`,
                   (s.need_upgrade || ready < s.total) ? "warn" : "good")}
        ${statCard(t("ov.need_upgrade"), s.need_upgrade)}
        ${statCard(t("ov.snap_over"), s.snap_over, s.snap_over ? "warn" : "good")}
      </div>
      ${alerts.length ? `
      <div class="card" style="margin-top:16px">
        <h2>${esc(t("ov.alerts"))}</h2>
        ${alerts.map(([lv, who, msg]) =>
            `<div class="alert ${lv}"><span class="who">${esc(who)}</span><span>${esc(msg)}</span></div>`).join("")}
      </div>` : "" /* 无告警整卡隐藏：不空才显示 */}
      <div class="card">
        <h2>${esc(t("ov.title"))}
          <button class="btn sm ghost" id="ov-refresh">${esc(t("common.probe"))}</button>${st.collecting ? ` <span class="badge warn plain">${esc(t("st.collecting", { n: st.collected || 0, m: st.summary.total }))}</span>` : ""}</h2>
        <table><thead><tr>
          <th>${esc(t("dev.name"))}</th>
          <th>${esc(t("dev.firmware"))}</th>
          <th>${esc(t("dev.build_date"))}</th><th>${esc(t("dev.expected"))}</th>
          <th>${esc(t("ov.vstate"))}</th>
        </tr></thead><tbody>${sortDevices(st.devices).map((r) => `
          <tr class="clickable" data-dev="${esc(r.id)}">
            <td><b>${esc(r.name)}</b></td>
            <td>${r.firmware ? `<span class="chip">${esc(r.firmware)}</span>` : `<span class="muted">—</span>`}</td>
            <td class="mono"${dateStyle(r)}><span class="d-full">${esc(r.build_date || "—")}</span><span class="d-mini">${esc(r.build_date ? r.build_date.slice(5) : "—")}</span></td>
            <td class="mono"><span class="d-full">${esc(r.expected || "—")}</span><span class="d-mini">${esc(r.expected ? r.expected.slice(5) : "—")}</span></td>
            <td>${!(r.online && r.build_date && r.expected)
              ? `<span class="badge mute plain" title="${esc(!r.online ? t("common.offline") : t("ov.v_noinfo"))}">—</span>`
              : r.need_upgrade
                ? `<span class="badge warn">${esc(t("ov.v_up"))}</span>`
                : `<span class="badge ok">${esc(t("ov.v_ok"))}</span>`}</td>
          </tr>`).join("")}</tbody></table>
        ${st.devices.length ? "" : `<div class="empty">${esc(t("common.empty"))}</div>`}
      </div>
      ${planCard(pl.next)}`;
    $("#ov-refresh").onclick = () => refreshStatusNow();
    bindRowClicks();
  } catch (e) {
    $("#main").innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
  }
}

function sortDevices(list) {
  // 排布 = 设计语义：不进入自动化 → 固定置顶；自动化区按拖动序（order 升序，配置读 CFG）
  const cfgOf = (id) => ((CFG && CFG.config.devices) || []).find((x) => x.id === id) || {};
  const ord = (r) => {
    const o = cfgOf(r.id).order;
    return typeof o === "number" ? o : 10 ** 6;
  };
  return [...list].sort((a, b) => {
    const am = !a.automated, bm = !b.automated;
    if (am !== bm) return am ? -1 : 1;                 // 不进入自动化 → 固定置顶（两组）
    if (a.automated) {
      const pa = a.role === "primary" ? 1 : 0;          // 自动组内：核心网关段后置（执行序）
      if (pa !== (b.role === "primary" ? 1 : 0)) return pa - (b.role === "primary" ? 1 : 0);
    }
    if (ord(a) !== ord(b)) return ord(a) - ord(b);     // 组内统一按拖动序（manual 也可排）
    return String(a.name || a.id).localeCompare(String(b.name || b.id));
  });
}

function bindAutoDrag() {
  // 排序：manual 组与自动组**各自组内**互移（组间不可越）；桌面拖拽(☰) + 触摸 ▲▼；
  // 提交全量 DOM 序 {ids}（端点按组内序解释）
  let dragged = null;
  const rows = () => [...document.querySelectorAll("tr[data-dev]")];
  const grp = (el) => (el && el.dataset ? el.dataset.auto : null);
  const commitOrder = async () => {
    const ids = rows().map((x) => x.dataset.dev);
    try {
      await api("/api/devices/order", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      });
      await reloadCFG();
      toast("✓");
    } catch (e) { toast(e.message); }
  };
  const sameGrp = (a, b) => !!a && !!b && grp(a) === grp(b);
  // 越组钳位：指针落到另一组行上 → 插回本组靠指针最近的边缘（绝不溢出）
  const edgeInsert = (d, target) => {
    const all = rows();
    const inG = all.filter((x) => sameGrp(x, d));
    if (!inG.length) return;
    const tIdx = all.indexOf(target), dIdx = all.indexOf(d);
    if (tIdx > dIdx) {
      const last = inG[inG.length - 1];
      d.parentNode.insertBefore(d, last.nextSibling);
    } else {
      d.parentNode.insertBefore(d, inG[0]);
    }
  };
  // 落点自检：manual 必须全部位于 auto 之前
  const groupsIntact = () => {
    let seenAuto = false, ok = true;
    rows().forEach((x) => {
      if (grp(x) === "1") seenAuto = true;
      else if (seenAuto) ok = false;
    });
    return ok;
  };
  // 组间分隔：第一个自动化行加标记（CSS 横线割裂两组）
  rows().forEach((tr) => tr.classList.remove("grp-start"));
  const firstAuto = rows().find((x) => x.dataset.auto === "1");
  if (firstAuto) firstAuto.classList.add("grp-start");
  rows().forEach((tr) => {
    tr.addEventListener("dragstart", (e) => {
      dragged = tr;
      tr.classList.add("dragging");
      if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
    });
    tr.addEventListener("dragover", (e) => {
      if (!dragged || dragged === tr) return;
      e.preventDefault();
      if (sameGrp(tr, dragged)) {
        const rect = tr.getBoundingClientRect();
        tr.parentNode.insertBefore(
          dragged, e.clientY > rect.top + rect.height / 2 ? tr.nextSibling : tr);
      } else {
        edgeInsert(dragged, tr);            // 实时钳回本组，绝不溢出到另一表
      }
    });
    tr.addEventListener("dragend", async () => {
      tr.classList.remove("dragging");
      dragged = null;
      if (!groupsIntact()) {                // 结构破坏 → 立即重绘纠正，不提交错误序
        route();
  startStatusPoll();
  startStatusStream();
        return;
      }
      await commitOrder();
    });
    // ▲▼：仅组内相邻互移，移动即保存
    const move = async (dir) => {
      const ref = dir === "up" ? tr.previousElementSibling : tr.nextElementSibling;
      if (grp(ref) !== grp(tr)) return;
      tr.parentNode.insertBefore(tr, dir === "up" ? ref : ref.nextSibling);
      await commitOrder();
      // 高亮跟随被移动行的对应箭头；blur 消除移动端原位置粘滞高亮
      document.querySelectorAll(".mv-btn.mv-active").forEach((b) =>
        b.classList.remove("mv-active"));
      const hb = tr.querySelector(`[data-mv="${dir}"]`);
      if (hb) {
        hb.classList.add("mv-active");
        setTimeout(() => hb.classList.remove("mv-active"), 700);
      }
    };
    tr.querySelectorAll("[data-mv]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();                 // 不触发整行点击进抽屉
        e.preventDefault();
        btn.blur();
        move(btn.dataset.mv === "up" ? "up" : "dn");
      };
    });
  });
}

function bindRowClicks() {
  document.querySelectorAll("tr[data-dev]").forEach((tr) => {
    tr.onclick = () => openDevice(tr.dataset.dev);
  });
}

/* ---------- 设备详情抽屉 ---------- */
async function openDevice(id) {
  const body = $("#drawer-body");
  $("#drawer-title").textContent = t("dev.detail") + " · " + id;
  body.innerHTML = `<div class="loading">${esc(t("common.loading"))}</div>`;
  $("#drawer").hidden = false;
  $("#drawer-mask").hidden = false;
  try {
    const st = STATUS || await api("/api/status");
    const r = st.devices.find((x) => x.id === id);
    if (!r) throw new Error("not found");
    const snaps = r.kind === "vm" ? await api(`/api/devices/${encodeURIComponent(id)}/snapshots`) : null;
    const entries = (r.entry || []).map((c) => {
      const label = t("probe." + c.type);
      const target = c.type === "pve_agent" ? `${c.host_ref}/${c.vmid}` : `${c.host}:${c.port}`;
      return `<span class="chip" title="${esc(target)}">${esc(label)} · ${esc(target)}</span>`;
    }).join(" ") || `<span class="muted">—</span>`;
    let snapHtml = `<div class="empty">${esc(t("dev.no_pve"))}</div>`;
    if (snaps) {
      if (snaps.error) snapHtml = `<div class="alert err">${esc(snaps.error)}</div>`;
      else if (!snaps.items.length) snapHtml = `<div class="empty">${esc(t("dev.no_snap"))}</div>`;
      else snapHtml = `
        <div style="margin-bottom:8px">
          <span class="badge info plain">${esc(t("snap.count", { n: snaps.items.length }))}</span>
          <span class="badge info plain">${esc(t("snap.ours_n", { n: snaps.ours }))}</span>
          <span class="badge mute plain">${esc(t("snap.theirs_n", { n: snaps.theirs }))}</span>
          <span class="muted" style="font-size:12px">keep_max=${snaps.keep_max}</span>
        </div>
        <table><thead><tr><th>${esc(t("dev.snap_title"))}</th><th>${esc(t("fw.mtime"))}</th><th></th></tr></thead>
        <tbody>${snaps.items.map((s) => `
          <tr><td class="mono">${esc(s.name)}</td>
              <td class="mono">${esc(s.date)} ${esc(s.time)}</td>
              <td>${s.ours ? `<span class="badge info plain">${esc(t("dev.ours"))}</span>`
                           : `<span class="badge mute plain">${esc(t("dev.theirs"))}</span>`}</td></tr>`).join("")}
        </tbody></table>`;
    }
    body.innerHTML = `
      <div class="kv">
        <span class="k">${esc(t("dev.status"))}</span><span class="v">${statusBadge(r)}</span>
        <span class="k">${esc(t("dev.kind"))}</span><span class="v">${esc(t("dev.kind." + r.kind))}</span>
        <span class="k">${esc(t("dev.build_date"))}</span><span class="v mono">${esc(r.build_date || "—")}</span>
        <span class="k">${esc(t("dev.expected"))}</span><span class="v mono">${esc(r.expected || "—")}</span>
        <span class="k">${esc(t("dev.firmware"))}</span><span class="v">${esc(r.firmware || "—")}</span>
        <span class="k">${esc(t("dev.via"))}</span><span class="v">${r.via ? esc(t("probe." + r.via)) : "—"}</span>
        ${r.error ? `<span class="k">${esc(t("common.error"))}</span><span class="v">${esc(r.error)}</span>` : ""}
      </div>
      <h4>${esc(t("dev.entry"))}</h4><div>${entries}</div>
      <h4>${esc(t("dev.snap_title"))}</h4>
      ${r.kind === "vm" && (r.entry || []).some((c) => c.type === "pve_agent") ? `
      <div class="toolbar" style="margin:6px 0 8px">
        <button class="btn sm ghost" id="dv-snap">${esc(t("snap.create"))}</button>
        <button class="btn sm ghost" id="dv-clean-dry">${esc(t("snap.clean_dry"))}</button>
        <button class="btn sm ghost" id="dv-clean">${esc(t("snap.clean_apply"))}</button>
      </div>` : ""}
      ${snapHtml}`;
    const full = (CFG.config.devices || []).find((x) => x.id === id);
    const eb = $("#dv-edit");              // 编辑固定在抽屉右上角（头部）
    eb.hidden = !full;
    if (full) {
      eb.textContent = t("dev.edit");
      eb.onclick = () => openDeviceForm(full);
    }
    const sb = $("#dv-snap");
    if (sb) sb.onclick = () => startRun("snapshot", [id], {});
    const cd = $("#dv-clean-dry");
    if (cd) cd.onclick = () => startRun("snapshot-clean", [id], { dry_run: true });
    const ca = $("#dv-clean");
    if (ca) ca.onclick = () => startRun("snapshot-clean", [id], { apply: true },
      `<div class="mono">${esc(id)}</div>`);
  } catch (e) {
    body.innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
  }
}

function closeDrawer() {
  $("#drawer").hidden = true;
  $("#drawer-mask").hidden = true;
}

/* ---------- 设备列表 Tab（M2：多选批量升级 + 新建/导入） ---------- */
async function renderDevices() {
  $("#main").innerHTML = `<div class="loading">${esc(t("common.loading"))}</div>`;
  try {
    STATUS = await api("/api/status");  // 进页即取新鲜快照（读缓存文件，无设备探测）
    const st = STATUS;
    $("#main").innerHTML = `
      <div class="card">
        <h2>${esc(t("nav.devices"))}${st.collecting ? ` <span class="badge warn plain">${esc(t("st.collecting", { n: st.collected || 0, m: st.summary.total }))}</span>` : ""}
          <span class="toolbar" style="margin:0">
            <button class="btn sm ghost" id="btn-import">${esc(t("dev.import"))}</button>
            <button class="btn sm" id="btn-new">${esc(t("dev.new"))}</button>
          </span></h2>
        <div class="toolbar">
          <button class="btn sm" id="btn-batch-up">${esc(t("dev.batch_upgrade"))}</button>
          <button class="btn sm ghost" id="btn-batch-snap">${esc(t("snap.create"))}</button>
          <span class="muted" id="sel-count">0</span>
        </div>
        <div class="muted" style="font-size:12px;margin-bottom:6px">${esc(t("dev.order_hint"))}</div>
        <table><thead><tr>
          <th></th><th></th>
          <th>${esc(t("dev.name"))}</th><th>${esc(t("dev.kind"))}</th><th>${esc(t("dev.group"))}</th>
          <th>${esc(t("dev.ip"))}</th><th>${esc(t("dev.wan"))}</th>
          <th>${esc(t("dev.status"))}</th>
          <th>${esc(t("dev.build_date"))}</th>
          <th>${esc(t("dev.auto_flag"))}</th>
        </tr></thead><tbody>
        ${sortDevices(st.devices).map((r, i, arr) => {
          const lan = (r.entry || []).find((c) => c.type === "ssh_lan");
          const wan = (r.entry || []).find((c) => c.type === "ssh_wan");
          // 组内移动（move 钳位组边界）：已在组首隐藏▲、组尾隐藏▼——不能移了就不显示
          const upOK = i > 0 && !!arr[i - 1].automated === !!r.automated;
          const dnOK = i < arr.length - 1 && !!arr[i + 1].automated === !!r.automated;
          return `
          <tr class="clickable" data-dev="${esc(r.id)}" data-auto="${r.automated ? 1 : 0}" draggable="true">
            <td><input type="checkbox" class="row-sel" data-id="${esc(r.id)}"></td>
            <td class="sort-cell"><span class="drag-handle" title="${esc(t("dev.order_hint"))}">☰</span>${upOK ? `<button class="mv-btn" data-mv="up" title="${esc(t("dev.move_up"))}">▲</button>` : ""}${dnOK ? `<button class="mv-btn" data-mv="dn" title="${esc(t("dev.move_down"))}">▼</button>` : ""}</td>
            <td><b>${esc(r.name)}</b>${(r.route || "direct") === "sdwan"
              ? ` <span class="badge mute plain" title="${esc(t("dev.route_sdwan"))}">sdwan</span>`
              : ` <span class="badge mute plain" title="${esc(t("dev.route_direct"))}">direct</span>`}${r.role === "primary" ? ` <span class="badge info plain">${esc(t("dev.role.primary"))}</span>` : ""}</td>
            <td>${esc(t("dev.kind." + r.kind))}</td>
            <td>${esc(r.group || "—")}</td>
            <td class="mono">${lan ? esc(lan.host) : "—"}</td>
            <td class="mono">${wan ? esc(wan.host + ":" + wan.port) : "—"}</td>
            <td class="probe-cell" data-probe="${esc(r.id)}" title="${esc(t("dev.tap_probe"))}">${r.online
              ? `<span class="st-dot st-ok" title="${esc(t("common.online"))}"></span><span class="badge ok st-text">${esc(t("common.online"))}</span>`
              : `<span class="st-dot st-err" title="${esc(t("common.offline"))}${r.error ? " · " + esc(r.error) : ""}"></span><span class="badge err st-text">${esc(t("common.offline"))}${r.error ? ` · ${esc(r.error)}` : ""}</span>`}${r.online && r.error ? `<span class="st-dot st-warn" title="${esc(r.error)}"></span>` : ""}</td>
            <td class="mono probe-cell" data-probe="${esc(r.id)}" title="${esc(t("dev.tap_probe"))}"${dateStyle(r)}><span class="d-full"${r.version_stale ? ` title="${esc(t("dev.ver_stale"))}"` : ""}>${esc(r.build_date || "—")}</span><span class="d-mini">${esc(r.build_date ? r.build_date.slice(5) : "—")}</span></td>
            <td>${r.automated ? `<span class="badge info plain">${esc(t("dev.auto"))}</span>` : `<span class="badge mute plain">${esc(t("dev.manual"))}</span>`}</td>
          </tr>`;
        }).join("")}
        </tbody></table>
        ${st.devices.length ? "" : `<div class="empty">${esc(t("common.empty"))}</div>`}
      </div>`;
    bindRowClicks();
    bindAutoDrag();
    // 行内定点刷新（2026-12-25）：点状态格/版本格 → 单台重采（状态+版本一起出）
    document.querySelectorAll("[data-probe]").forEach((el) => {
      el.onclick = async (e) => {
        e.stopPropagation();                     // 不触发整行打开抽屉
        const id = el.dataset.probe;
        if (PROBING.has(id)) return;             // 在途防连点
        PROBING.add(id);
        try {
          const row = await api(`/api/devices/${encodeURIComponent(id)}/refresh`,
                                { method: "POST" });
          if (row && STATUS && Array.isArray(STATUS.devices)) {
            const i = STATUS.devices.findIndex((d) => d.id === row.id);
            if (i >= 0) STATUS.devices[i] = row; else STATUS.devices.push(row);
            route();                             // 即时上屏（SSE 随后补 summary）
          }
        } catch (err) {
          toast(t("err.load", { e: err.message }));
        } finally {
          PROBING.delete(id);
        }
      };
    });
    const upd = () => {
      $("#sel-count").textContent = document.querySelectorAll(".row-sel:checked").length;
    };
    document.querySelectorAll(".row-sel").forEach((cb) => {
      cb.onclick = (e) => { e.stopPropagation(); upd(); };
    });
    upd();
    $("#btn-batch-up").onclick = () => {
      const ids = [...document.querySelectorAll(".row-sel:checked")].map((c) => c.dataset.id);
      if (!ids.length) { toast(t("dev.select_first")); return; }
      startRun("upgrade", ids, {}, `<div class="mono">${ids.map(esc).join("<br>")}</div>`);
    };
    $("#btn-batch-snap").onclick = () => {
      const ids = [...document.querySelectorAll(".row-sel:checked")].map((c) => c.dataset.id);
      if (!ids.length) { toast(t("dev.select_first")); return; }
      // 保护行为：快照非破坏性阶段（无需确认令牌）；manual/isolation/require_confirm
      // 只在升级固件时介入，批量创建快照不受其约束
      startRun("snapshot", ids, {});
    };
    $("#btn-new").onclick = () => openDeviceForm(null);
    $("#btn-import").onclick = () => openImport();
  } catch (e) {
    $("#main").innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
  }
}

/* ---------- 固件 Tab ---------- */
function fwRootOf(key) {
  const st = (CFG && CFG.config && CFG.config.settings) || {};
  if (key === "src_dir") return (st.temp_root || "").replace(/\/+$/, "");
  if (key === "archive_to") return (st.archive_root || "").replace(/\/+$/, "");
  return "";
}
function fwRelPath(full, root) {
  if (root && full && full.startsWith(root + "/")) return full.slice(root.length + 1);
  return full || "";
}
function fwComposePath(val, root) {
  const v = (val || "").trim();
  if (!root) return v;
  if (!v) return "";                              // 空 = 清除
  if (v === root || v.startsWith(root + "/")) return v;   // 粘贴了完整路径 → 幂等
  // 连接符对用户透明：主路径尾与相对路径首的 "/"——都写→去重，都不写→补齐，恰好一个
  const r = root.replace(/\/+$/, "");
  const sub = v.replace(/^\/+/, "");
  if (!sub) return "";
  return r + "/" + sub;
}

function fwPathsHtml(s, ed) {
  const pathRow = (key, label, ph, slot) => {
    const root = fwRootOf(key);
    const showRoot = (key === "src_dir" || key === "archive_to");
    return `
    <div class="cc-row"><span class="k">${esc(label)}</span>
      ${showRoot ? (root
        ? `<span class="pathroot mono" title="${esc(root)}">${esc(root)}/</span>`
        : `<span class="pathroot mono">${esc(t("fw.root_missing"))}</span>`) : ""}
      <input class="ctl mono" data-p="${key}" data-fw="${esc(s.id)}"
        value="${esc(fwRelPath(ed.paths[key] || "", root))}" placeholder="${esc(ph)}">
      <button class="btn sm ghost" data-pv="${slot}" data-fw="${esc(s.id)}">${esc(t("fw.view_versions"))}</button></div>`;
  };
  const rootHint = `<div class="muted" style="font-size:12px;margin-bottom:4px">${esc(t("fw.root_hint"))}
    <button class="btn sm ghost" data-gosettings style="margin-left:6px">${esc(t("fw.root_go"))}</button></div>`;
  return rootHint + `
    ${pathRow("src_dir", t("fw.path_src"), t("fw.hint_sub"), "src")}
    ${pathRow("archive_to", t("fw.path_archive"), t("fw.hint_arch"), "archive")}
    ${pathRow("publish_to", t("fw.path_output"), t("fw.hint_out"), "output")}
    <div class="cc-row"><span class="k">${esc(t("fw.date_file"))}</span>
      <input class="ctl mono" data-p="date_file" data-fw="${esc(s.id)}"
        value="${esc(ed.paths.date_file || "")}" placeholder="${esc(t("fw.hint_out"))}"></div>
    <div class="preview" id="prev-${esc(s.id)}"></div>`;
}

async function renderFirmware() {
  $("#main").innerHTML = `<div class="loading">${esc(t("common.loading"))}</div>`;
  try {
    const st = STATUS || await api("/api/status");
    const srcs = st.firmware || [];
    let tokens = [];
    try {
      tokens = ((await api("/api/secrets")).secrets || []).filter((x) => x.kind === "token");
    } catch (e) { /* 可无凭据 */ }
    const htmlFw = `<div class="toolbar">
      <button class="btn sm" id="pub-run">${esc(t("fw.publish"))}</button>
      <button class="btn sm ghost" id="pub-dry">${esc(t("fw.publish_dry"))}</button>
      <span class="muted" style="font-size:12.5px">${esc(t("fw.publish_hint"))}</span></div>`
      + srcs.map((s) => {
      const missing = !s.file.exists;
      const ed = fwEdit(s);
      const hasLocal = (s.fetch || []).some((c) => c.type === "local_publish");
      const refs = (s.referenced_by || []).map((id) => `<span class="chip">${esc(id)}</span>`).join("")
        || `<span class="badge mute plain">${esc(t("fw.unused"))}</span>`;
      return `
      <div class="card">
        <h2><span>${esc(s.name)}<span class="sub mono"> · ${esc(s.id)}</span></span></h2>
        <div class="kv">
          <span class="k">${esc(t("fw.artifact"))}</span><span class="v mono">${esc(s.artifact || "—")}</span>
          <span class="k">${esc(t("fw.current"))}</span>
          <span class="v mono">${s.current ? esc(s.current) : `<span class="muted">${esc(t("common.na"))}</span>`}
            ${s.via ? `<span class="badge ${s.via.idx > 1 ? "warn" : "info"} plain"${s.chain_error ? ` title="${esc(s.chain_error)}"` : ""}>${esc(t("fw.via"))} ${["①","②","③","④","⑤"][s.via.idx - 1] || s.via.idx}·${esc(s.via.type)}</span>` : ""}
            ${s.chain_error ? `<span class="badge err plain" title="${esc(s.chain_error)}">${esc(t("fw.chain_fail"))}</span>` : ""}</span>
          <span class="k">${esc(t("fw.size"))}</span>
          <span class="v mono">${s.file.size > 0
            ? `${(s.file.size / 1048576).toFixed(1)} MB${s.file.mtime ? ` · <span class="muted">${esc(s.file.mtime)}</span>` : ""}`
            : (s.chain_error
              ? `<span class="badge err plain">${esc(t("fw.missing"))}</span>`
              : `<span class="muted">${esc(t("common.na"))}</span>`)}</span>
          <span class="k">${esc(t("fw.fetch"))}</span><span class="v" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">${(s.fetch || []).map((f) => {
            let extra = "";
            if (f.type === "http_mirror" && (f.url || f.base_url)) extra = " · " + (f.url || f.base_url);
            if (f.type === "github_release" && f.repo) extra = " · " + f.repo + " " + (f.tag_glob || "");
            return `<span class="chip">${esc(f.type)}${esc(extra)}</span>`;
          }).join("") || `<span class="muted">—</span>`}
            <button class="btn sm ghost" data-openchain="${esc(s.id)}" style="margin-left:auto">${esc(t("fw.chain_edit"))}</button></span>
          <span class="k">${esc(t("nav.devices"))}</span><span class="v">${refs}</span>
        </div>
        <div class="fsec"><div class="fsec-h muted" style="font-size:11px">${esc(t("fw.build"))}</div>
          ${s.build
            ? `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;width:100%">
                 <span class="chip">${esc(s.build.repo || "")}</span><span class="chip">${esc(s.build.workflow || "")}</span>
                 <span class="muted" id="bstat-${esc(s.id)}">…</span>
                 <span style="margin-left:auto;display:flex;gap:8px">
                   <button class="btn sm" data-buildtrig="${esc(s.id)}">${esc(t("fw.build_go"))}</button>
                   <button class="btn sm ghost" data-buildcfg="${esc(s.id)}">${esc(t("fw.build_cfg"))}</button>
                 </span>
               </div>`
            : `<div style="display:flex;align-items:center;gap:8px;width:100%">
                 <span class="muted">${esc(t("common.na"))}</span>
                 <button class="btn sm ghost" data-buildcfg="${esc(s.id)}" style="margin-left:auto">${esc(t("fw.build_cfg"))}</button>
               </div>`}
        </div>
        <div class="fsec"><div class="fsec-h muted" style="font-size:11px">${esc(t("fw.version"))}</div>
          <div class="cc-row"><span class="k">field</span>
            <input class="ctl mono" id="vf-${esc(s.id)}" placeholder="DISTRIB_RELEASE / DISTRIB_REVISION"
              value="${esc(ed.vf)}"></div>
          <div class="cc-row"><span class="k">patterns</span>
            <textarea class="ctl mono" id="vp-${esc(s.id)}" rows="2"
              placeholder="${esc(t("fw.ph_pattern"))}">${esc(ed.vp)}</textarea></div>
          <div class="cc-row"><span class="k">family</span>
            <input class="ctl mono" id="vfm-${esc(s.id)}" placeholder="${esc(t("fw.ph_family"))}"
              value="${esc(ed.vfam)}"></div>
          <div class="toolbar" style="margin-top:8px;margin-bottom:0;justify-content:flex-end">
            <button class="btn sm" data-save="${esc(s.id)}">${esc(t("fw.save_settings"))}</button>
            <button class="btn sm ghost" data-discard="${esc(s.id)}">${esc(t("fw.discard"))}</button>
          </div>
        </div>
      </div>`;
    }).join("") || `<div class="empty">${esc(t("fw.no_sources"))}</div>`;
    $("#main").innerHTML = `<div class="fw-page">${htmlFw}</div>`;
    $("#pub-run").onclick = () => startRun("publish", [], {},
      `<div>${esc(t("fw.publish_hint"))}</div>`);
    $("#pub-dry").onclick = () => startRun("publish", [], { dry_run: true });
    srcs.forEach((s) => {
      const ed = fwEdit(s);
      [["vf", "vf"], ["vp", "vp"], ["vfm", "vfam"]].forEach(([elId, key]) => {
        const el = document.getElementById(elId + "-" + s.id);
        if (el) el.oninput = () => { ed[key] = el.value; };
      });
      const chainBtn = document.querySelector(`[data-openchain="${s.id}"]`);
      if (chainBtn) chainBtn.onclick = () => openFetchChain(s.id);
      const discBtn = document.querySelector(`[data-discard="${s.id}"]`);
      if (discBtn) discBtn.onclick = () => {
        // 只回滚「版本读取」三个输入（fetch/路径的编辑态归各自抽屉管）
        ed.vf = (s.version || {}).field || "";
        ed.vp = ((s.version || {}).patterns || []).join("\n");
        ed.vfam = (s.version || {}).family_regex || "";
        renderFirmware();
      };
      const saveBtn = document.querySelector(`[data-save="${s.id}"]`);
      if (saveBtn) saveBtn.onclick = async () => {
        const vf = document.getElementById("vf-" + s.id).value.trim();
        let version = null;
        if (vf) {
          version = { field: vf };
          const pats = document.getElementById("vp-" + s.id).value.split("\n")
            .map((x) => x.trim()).filter(Boolean);
          if (pats.length) version.patterns = pats;
          const fr = document.getElementById("vfm-" + s.id).value.trim();
          if (fr) { version.family_regex = fr; version.family_field = "DISTRIB_DESCRIPTION"; }
        }
        const body = { version };   // 获取链与路径均在抽屉内独立保存
        try {
          await api(`/api/firmware/${encodeURIComponent(s.id)}`, {
            method: "PUT", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          toast("✓");
          refreshDevices([], true);
          route();
        } catch (e) { toast(t("err.load", { e: e.message })); }
      };
    });
    document.querySelectorAll("[data-buildcfg]").forEach((b) => {
      b.onclick = () => openBuildCfg(b.dataset.buildcfg);
    });
    document.querySelectorAll("[data-buildtrig]").forEach((b) => {
      b.onclick = async () => {
        const ok = await confirmModal({
          title: t("fw.build_go"),
          body: `<div class="mono">${esc(b.dataset.buildtrig)}</div>`,
        });
        if (!ok) return;
        try {
          const res = await api(`/api/firmware/${encodeURIComponent(b.dataset.buildtrig)}/build/trigger`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ confirm: true }),
          });
          if (res && res.retrying) {
            toast(t("fw.build_retrying", { delay: res.retry_after_s, max: res.attempts }));
          } else {
            toast("✓");
          }
        } catch (e) { toast(t("err.load", { e: e.message })); }
      };
    });
    srcs.filter((s) => s.build).forEach(async (s) => {
      try {
        const st = await api(`/api/firmware/${encodeURIComponent(s.id)}/build/status`);
        const el = document.getElementById("bstat-" + s.id);
        if (el) {
          el.innerHTML = (st.pending ? `<span class="badge warn">new</span> ` : "") +
            esc((st.latest || "").slice(0, 70));
        }
      } catch (e) { /* status best-effort */ }
    });
  } catch (e) {
    $("#main").innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
  }
}

/* ---------- 运行 Tab（M2：当前任务 SSE + 历史 + 详情） ---------- */
let RUN_ES = null;
let RUN_VIEW = 0, CLOUD_TIMER = null;

function leaveRunView() {
  ++RUN_VIEW;
  clearTimeout(CLOUD_TIMER);
  CLOUD_TIMER = null;
  closeRunES();
}

function cloudRunUrl(value) {
  try {
    const u = new URL(value);
    if (u.origin === "https://github.com" && !u.username && !u.password &&
        /^\/[\w.-]+\/[\w.-]+\/actions\/runs\/\d+\/?$/.test(u.pathname)) return u.origin + u.pathname;
  } catch { /* 无有效运行链接时只显示编号 */ }
  return "";
}

function cloudBuildRow(r) {
  const status = r.conclusion || r.status || "pending";
  const label = STR["cloud.state." + status] || status;
  const color = status === "success" ? "ok" : ["failure", "timed_out", "dispatch_failed"].includes(status) ? "err" :
    ["cancelled", "action_required", "stale"].includes(status) ? "warn" : "info";
  const url = cloudRunUrl(r.url);
  const run = r.run_id ? `#${esc(r.run_id)}` : "GitHub";
  const time = (ts) => esc(typeof ts === "string" ? ts.replace("T", " ") : ts ?? "—");
  return `<div class="cloud-run"><div><strong>${esc(r.src_id)}</strong>
    <span class="badge info">${esc(t("cloud.type"))}</span> <span class="badge ${color}">${esc(label)}</span></div>
    <div>${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${run} ↗</a>` : (r.run_id ? run : "—")}</div>
    <div><small class="muted">${esc(t("cloud.started"))}: ${time(r.started_at)}</small></div>
    <div><small class="muted">${esc(t("cloud.checked"))}: ${time(r.last_checked_at)}</small></div></div>`;
}

// 固定可见行数：按当前渲染出的行高算出 N 行高度，内容超出时在区域内滚动。
// 同组面板共用这个高度，保证左右卡片等高。
function fitScrollRows(box, selector, rowsShown, peers = []) {
  if (!box) return;
  const rows = Array.from(box.children).filter((el) => el.matches(selector)).slice(0, rowsShown);
  const targets = [box, ...peers].filter(Boolean);
  if (!rows.length) {
    targets.forEach((el) => { el.style.height = ""; el.style.maxHeight = ""; el.style.overflowY = ""; });
    return;
  }
  const height = rows.reduce((sum, el) => sum + el.offsetHeight, 0);
  targets.forEach((el) => {
    el.style.height = `${height}px`;
    el.style.maxHeight = "none";
    el.style.overflowY = "auto";
  });
}

function mountCloudView(view, refreshActivity) {
  const current = () => view === RUN_VIEW && currentTab() === "runs";
  const btn = $("#cloud-check"), notice = $("#cloud-notice");
  let sequence = 0, posting = false, checking = false;
  const busy = () => {
    btn.disabled = posting || checking;
    btn.textContent = t(btn.disabled ? "cloud.checking" : "cloud.check");
  };
  async function refresh() {
    clearTimeout(CLOUD_TIMER);
    const seq = ++sequence;
    try {
      const data = await api("/api/cloud-builds"); // 仅本地缓存；显式点击才联网检测
      if (!current() || seq !== sequence) return;
      checking = !!data.checking;
      const active = data.active || [], history = data.history || [];
      $("#cloud-active").hidden = !active.length;
      $("#cloud-active-list").innerHTML = active.map(cloudBuildRow).join("");
      $("#cloud-history").innerHTML = history.map(cloudBuildRow).join("") || `<div class="empty">${esc(t("run.empty"))}</div>`;
      fitScrollRows($("#cloud-history"), ".cloud-run", 3, [$("#build-activity")]);
      notice.textContent = "";
      if (!checking) refreshActivity();
    } catch (e) {
      if (!current() || seq !== sequence) return;
      checking = false;
      notice.textContent = t("err.load", { e: e.message });
    } finally {
      if (current() && seq === sequence) {
        busy();
        CLOUD_TIMER = setTimeout(refresh, checking ? 10000 : 60000);
      }
    }
  }
  btn.onclick = async () => {
    if (posting || checking) return;
    posting = true; busy();
    try {
      await api("/api/cloud-builds/check", { method: "POST" });
      refreshActivity();
      if (current()) await refresh();
    } catch (e) {
      if (current()) notice.textContent = t("err.load", { e: e.message });
    } finally {
      posting = false;
      if (current()) busy();
    }
  };
  refresh();
}

function runStatusBadge(st) {
  const m = { queued: "info", running: "info", success: "ok", failed: "err", canceled: "warn" };
  return `<span class="badge ${m[st] || "mute"}">${esc(st)}</span>`;
}

function closeRunES() { if (RUN_ES) { RUN_ES.close(); RUN_ES = null; } }

function evLine(e) {
  return `<div class="logline"><span class="ts">${esc((e.ts || "").slice(11, 19))}</span>
    <span class="lv ${esc(e.level)}">${esc(e.level)}</span>
    <span class="src">${esc(e.source || "")}</span>
    <span class="msg">${esc(evText(e))}</span></div>`;
}

async function renderRuns() {
  leaveRunView();
  const view = RUN_VIEW;
    $("#main").innerHTML = `
      <div class="card">
        <h2>${esc(t("run.active"))}<span class="sub" id="active-sub"></span>
          <span class="toolbar"><button class="btn sm ghost" id="cloud-check">${esc(t("cloud.check"))}</button></span></h2>
        <div id="active-body"><div class="empty">${esc(t("run.no_active"))}</div></div>
      </div>
      <div class="card" id="cloud-active" hidden><h2>${esc(t("cloud.active"))}</h2><div id="cloud-active-list"></div></div>
      <div class="grid cols-2">
        <div class="card">
          <h2>${esc(t("run.history"))}</h2>
          <div id="run-list">${esc(t("common.loading"))}</div>
        </div>
        <div class="card">
          <h2>${esc(t("run.detail"))}</h2>
          <div id="run-detail"><div class="empty">${esc(t("common.empty"))}</div></div>
        </div>
      </div>
      <div class="grid cols-2">
        <div class="card"><h2>${esc(t("cloud.history"))}</h2>
          <div class="muted" role="status" id="cloud-notice"></div><div id="cloud-history">${esc(t("common.loading"))}</div></div>
        <div class="card"><h2>${esc(t("run.build_activity"))}</h2>
          <div id="build-activity"></div></div>
      </div>`;
    const activity = $("#build-activity");
    const refreshActivity = () => api("/api/logs?source=build&source=scheduler&source=watcher&limit=100").then(data => {
      if (view === RUN_VIEW) activity.innerHTML = (data.events || []).map(evLine).join("") || esc(t("common.empty"));
    }).catch(e => { if (view === RUN_VIEW) activity.textContent = t("err.load", { e: e.message }); });
    mountCloudView(view, refreshActivity);
    refreshActivity();
  try {
    const data = await api("/api/runs?limit=100");
    if (view !== RUN_VIEW) return;
    const active = data.active, runs = data.runs || [];
    $("#run-list").innerHTML = runs.length ? runs.map((r) => {
      const ok = r.summary?.ok || 0, fail = r.summary?.failed || 0;
      return `<div class="logline" data-run="${esc(r.id)}" style="cursor:pointer">
        <span class="ts">${esc((r.created_at || "").replace("T", " ").slice(5, 19))}</span>
        <span class="src">${esc(stageName(r.stage))}</span>
        <span class="msg">✓${esc(ok)} ✗${esc(fail)}</span>${runStatusBadge(r.status)}</div>`;
    }).join("") : `<div class="empty">${esc(t("run.empty"))}</div>`;
    fitScrollRows($("#run-list"), ".logline", 25, [$("#run-detail")]);
    document.querySelectorAll("[data-run]").forEach((el) => {
      el.onclick = () => loadRunDetail(el.dataset.run);
    });
    if (active) mountActive(active);
    else if (runs.length) loadRunDetail(runs[0].id);
  } catch (e) {
    if (view === RUN_VIEW) $("#run-list").textContent = $("#active-body").textContent = t("err.load", { e: e.message });
  }
}

function mountActive(run) {
  $("#active-sub").textContent = `${stageName(run.stage)} · ${run.id}`;
  $("#active-body").innerHTML = `
    <div class="toolbar" style="margin-bottom:8px">
      ${runStatusBadge(run.status)}
      <span class="muted">${esc(run.name || "")}</span>
      <button class="btn sm ghost" id="btn-stop">${esc(t("run.stop"))}</button>
    </div>
    <div id="live-log" style="max-height:280px;overflow:auto"></div>`;
  $("#btn-stop").onclick = async () => {
    await api(`/api/runs/${run.id}/stop`, { method: "POST" });
    toast("✓");
  };
  const box = $("#live-log");
  const append = (e) => {
    box.insertAdjacentHTML("beforeend", evLine(e));
    box.scrollTop = box.scrollHeight;
  };
  (run.events || []).forEach(append);
  const es = new EventSource(`/api/runs/${run.id}/events`);
  RUN_ES = es;
  es.onmessage = (m) => {
    const e = JSON.parse(m.data);
    if (e.type === "end") {
      const view = RUN_VIEW;
      es.close(); RUN_ES = null;
      setTimeout(() => { if (view === RUN_VIEW && currentTab() === "runs") renderRuns(); }, 400);
    }
    else {
      // 刷机前后：只重采本 run 的 targets（publish 类 → 只刷固件区）
      if (e.code === "run_start" || e.code === "run_end") {
        if (run.stage === "publish") refreshDevices([], true);
        else refreshDevices(run.targets || []);
      }
      append(e);
    }
  };
}

async function loadRunDetail(id) {
  try {
    const r = await api(`/api/runs/${encodeURIComponent(id)}`);
    const res = (r.results || []).map((x) => `<tr>
      <td>${esc(x.id)}</td>
      <td><span class="badge ${x.code === 0 ? "ok" : ((x.code === 5 || x.code === 6) ? "warn" : "err")}">${esc(resLabel(x))}</span></td>
      <td class="mono">${esc(x.msg || "")}${x.delete && x.delete.length
        ? `<div class="muted">${x.delete.map(esc).join("<br>")}</div>` : ""}</td>
      <td class="muted">${x.duration_s != null ? x.duration_s + "s" : ""}</td>
      <td class="mono">${esc(x.snapshot || "")}</td></tr>`).join("");
    $("#run-detail").innerHTML = `
      <div class="kv" style="margin-bottom:6px">
        <span class="k">id</span><span class="v mono">${esc(r.id)}</span>
        <span class="k">${esc(t("run.stage"))}</span><span class="v">${esc(stageName(r.stage))}</span>
        <span class="k">status</span><span class="v">${runStatusBadge(r.status)}</span>
        <span class="k">${esc(t("run.duration"))}</span><span class="v">${esc((r.summary && r.summary.duration_s) || 0)}s</span>
      </div>
      <h4>${esc(t("run.results"))}</h4>
      ${res ? `<table><tbody>${res}</tbody></table>` : `<div class="muted">—</div>`}
      <h4>${esc(t("runs.title"))}</h4>
      <div id="run-events">${(r.events || []).map(evLine).join("") ||
        `<div class="empty">${esc(t("runs.no_events"))}</div>`}</div>`;
    // 详情区自动滚到底（学执行面板）：跑完后直接看到等待上线/结果等尾部事件，
    // 不再因视口截断而遗漏尾部事件
    const rd = document.getElementById("run-detail");
    if (rd) rd.scrollTop = rd.scrollHeight;
  } catch (e) {
    toast(t("err.load", { e: e.message }));
  }
}

/* ---------- 设置 Tab ---------- */
async function renderSettings() {
  const c = CFG.config;
  const p = c.plan || {};
  let nt = { settings: {}, env: { channel: "none" }, env_fields: { email: {}, dingtalk: {} } };
  try { nt = await api("/api/notify"); } catch (e) { /* notify 不可用不阻塞 */ }
  let pl = { plan: p, next: {} };
  try { pl = await api("/api/plan"); } catch (e) { /* plan 不可用不阻塞 */ }
  const st = nt.settings, ef = nt.env_fields || {};
  const dis = (v) => v ? "disabled" : "";
  // 通知 env 事实（供模板静态渲染锁/徽标/选中态——DockerKeeper 式：一次算清，不靠运行时逐个去锁）
  const envCh = (nt.env.channel && nt.env.channel !== "none") ? nt.env.channel : null;
  const chNow = envCh || st.channel || "none";
  $("#main").innerHTML = `
    <div class="grid cols-set">
      <div class="set-col">
      <div class="card">
        <h2>${esc(t("set.repo_root"))}</h2>
        <div class="kv" style="grid-template-columns:120px 1fr">
          <span class="k">${esc(t("set.temp_root"))}</span><span class="v">
            <input class="ctl mono" id="set-troot" style="width:100%"
              value="${esc((c.settings || {}).temp_root || "")}" placeholder="/path/to/temp-repo"></span>
          <span class="k">${esc(t("set.archive_root"))}</span><span class="v">
            <input class="ctl mono" id="set-tarch" style="width:100%"
              value="${esc((c.settings || {}).archive_root || "")}" placeholder="/path/to/archive-repo"></span>
        </div>
        <div class="toolbar" style="margin-top:10px">
          <button class="btn" onclick="saveSettings({temp_root: document.getElementById('set-troot').value.trim(), archive_root: document.getElementById('set-tarch').value.trim()})">${esc(t("dev.save"))}</button>
          <span class="muted" style="font-size:12px">${esc(t("set.repo_hint"))}</span>
        </div>
      </div>

      <div class="card">
        <h2>${esc(t("set.plan"))}<span class="sub">cron</span></h2>
        <div class="kv" style="grid-template-columns:120px 1fr">
        ${(CFG.config.firmware_sources || []).map((f) => `
          <span class="k">${esc(t("stage.build"))} · ${esc(f.name || f.id)}</span>
          <span class="v" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <input class="ctl" id="plb-${esc(f.id)}" style="min-width:140px"
              value="${esc(((pl.plan || {}).build || {})[f.id] || "")}" placeholder="off">
            <span class="muted" style="font-size:12px" id="plbn-${esc(f.id)}">${esc((((pl.next || {}).build) || {})[f.id] || "")}</span>
          </span>`).join("")}
        ${["publish", "snapshot", "upgrade", "snapshot_clean"].map((k) => `
          <span class="k">${stageName(k)}</span>
          <span class="v" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <input class="ctl" id="pl-${k}" style="min-width:140px"
              value="${esc(pl.plan[k] || "")}" placeholder="off">
            <span class="muted" style="font-size:12px" id="pln-${k}">${esc(pl.next[k] || "")}</span>
          </span>`).join("")}
        </div>
        <div class="toolbar" style="margin-top:10px">
          <button class="btn" id="pl-save">${esc(t("dev.save"))}</button>
          <span class="muted" style="font-size:12px">${esc(t("plan.hint"))}</span>
        </div>
      </div>
      <div class="card">
        <h2>${esc(t("set.waits"))}<span class="sub">${esc(t("wait.auto"))}</span></h2>
        ${[["vm", "dev.kind.vm", 120, 300], ["bare", "dev.kind.bare", 240, 600]].map(([g, lk, ds, dr]) => `
          <div class="kv" style="grid-template-columns:96px 1fr">
            <span class="k">${esc(t(lk))}</span>
            <span class="v" style="display:flex;flex-direction:column;gap:6px;align-items:flex-start">
              <span style="display:flex;gap:8px;align-items:center">
                <label class="muted" style="font-size:12px">${esc(t("wait.shutdown"))}</label>
                <input class="ctl" id="wt-${g}-shutdown" type="number" style="min-width:86px"
                  value="${esc(String(((((c.settings || {}).waits || {})[g] || {}).shutdown) || ds))}">
              </span>
              <span style="display:flex;gap:8px;align-items:center">
                <label class="muted" style="font-size:12px">${esc(t("wait.reboot"))}</label>
                <input class="ctl" id="wt-${g}-reboot" type="number" style="min-width:86px"
                  value="${esc(String(((((c.settings || {}).waits || {})[g] || {}).reboot) || dr))}">
              </span>
            </span>
          </div>`).join("")}
        <div class="kv" style="grid-template-columns:96px 1fr">
          <span class="k">${esc(t("dev.role.primary"))}</span>
          <span class="v" style="display:flex;flex-direction:column;gap:6px;align-items:flex-start">
            <span style="display:flex;gap:8px;align-items:center">
              <label class="muted" style="font-size:12px">${esc(t("dev.w_settle_ok"))}</label>
              <input class="ctl" id="wt-settle-ok" type="number" style="min-width:86px"
                value="${esc(String((((c.settings || {}).waits || {}).settle || {}).ok || 60))}">
            </span>
            <span style="display:flex;gap:8px;align-items:center">
              <label class="muted" style="font-size:12px">${esc(t("dev.w_settle_fail"))}</label>
              <input class="ctl" id="wt-settle-fail" type="number" style="min-width:86px"
                value="${esc(String((((c.settings || {}).waits || {}).settle || {}).fail || 120))}">
            </span>
          </span>
        </div>
        <div class="toolbar" style="margin-top:10px">
          <button class="btn" onclick="saveSettings({waits: {vm: {shutdown: Number(document.getElementById('wt-vm-shutdown').value), reboot: Number(document.getElementById('wt-vm-reboot').value)}, bare: {shutdown: Number(document.getElementById('wt-bare-shutdown').value), reboot: Number(document.getElementById('wt-bare-reboot').value)}, settle: {ok: Number(document.getElementById('wt-settle-ok').value), fail: Number(document.getElementById('wt-settle-fail').value)}}})">${esc(t("dev.save"))}</button>
          <span class="muted" style="font-size:12px">${esc(t("wait.hint"))}</span>
        </div>
      </div>
      </div><!-- /set-col：仓库根+计划 叠占左1/3 -->
      <div class="card">
        <h2>${esc(t("set.notify"))}</h2>
        <div class="type-pick">
          ${[["none", "nt.c.none", "nt.desc.none"],
             ["email", "nt.c.email", "nt.desc.email"],
             ["dingtalk", "nt.c.dingtalk", "nt.desc.dingtalk"]].map(([v, tk, dk]) => `
            <label class="type-opt${envCh === v ? " env-choice" : ""}">
              <input type="radio" name="nt-channel" value="${v}"${chNow === v ? " checked" : ""}>
              <div class="type-box"><b>${esc(t(tk))}</b><p>${esc(t(dk))}</p></div></label>`).join("")}
        </div>
        <div class="env-badge" id="nt-chEnv"${envCh ? "" : " hidden"}>${envCh ? esc(t("nt.env_chosen", { c: t("nt.c." + envCh) })) : ""}</div>
        <div class="kv" style="grid-template-columns:96px 1fr;margin-top:10px">
          <span class="k">${esc(t("nt.mode"))}</span><span class="v">
            <select class="ctl" id="nt-mode"${nt.env.mode ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_MODE" })) + '"' : ""}>
            ${["fail_only", "always"].map((v) =>
              `<option value="${v}"${(nt.env.mode || st.mode) === v ? " selected" : ""}>${v}</option>`).join("")}
          </select>${nt.env.mode ? `<span class="badge warn plain" style="margin-left:6px">env</span>` : ""}</span>
          <span class="k">${esc(t("nt.lang"))}</span><span class="v">
            <select class="ctl" id="nt-lang"${nt.env.notify_lang ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_LANG" })) + '"' : ""}>
            ${["zh-CN", "en-US"].map((v) =>
              `<option value="${v}"${(nt.env.notify_lang || st.notify_lang || "zh-CN") === v ? " selected" : ""}>${v}</option>`).join("")}
          </select>${nt.env.notify_lang ? `<span class="badge warn plain" style="margin-left:6px">env</span>` : ""}</span>
        </div>
        <div class="type-fields" id="nt-emailFields"${chNow === "email" ? "" : " hidden"}>
          ${nt.env.email ? `<div class="env-badge" style="margin-top:0">${esc(t("nt.env_managed"))}</div>` : ""}
          <label class="field${ef.email.host ? " env-locked" : ""}"><span>${esc(t("nt.f.host"))}</span>
            <input class="ctl" id="nt-host" autocomplete="off"${ef.email.host ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_EMAIL_HOST" })) + '"' : ""}
              value="${esc(ef.email.host || st.email.host || "")}"></label>
          <label class="field${ef.email.port ? " env-locked" : ""}"><span>${esc(t("nt.f.port"))}</span>
            <input class="ctl" id="nt-port" type="number" placeholder="465"${ef.email.port ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_EMAIL_PORT" })) + '"' : ""}
              value="${esc(ef.email.port || st.email.port || "465")}"></label>
          <label class="field${ef.email.user ? " env-locked" : ""}"><span>${esc(t("nt.f.user"))}</span>
            <input class="ctl" id="nt-user" autocomplete="off"${ef.email.user ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_EMAIL_USER" })) + '"' : ""}
              value="${esc(ef.email.user || st.email.user || "")}"></label>
          <label class="field${ef.email.from ? " env-locked" : ""}"><span>${esc(t("nt.f.from"))}</span>
            <input class="ctl" id="nt-from" autocomplete="off"${ef.email.from ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_EMAIL_FROM" })) + '"' : ""}
              value="${esc(ef.email.from || st.email.from || "")}"></label>
          <label class="field${ef.email.to ? " env-locked" : ""}"><span>${esc(t("nt.f.to"))}</span>
            <input class="ctl" id="nt-to" placeholder="to@a, b"${ef.email.to ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_EMAIL_TO" })) + '"' : ""}
              value="${esc(ef.email.to || st.email.to || "")}"></label>
          <label class="field${ef.email.password_set ? " env-locked" : ""}"><span>${esc(t("nt.f.pw"))}</span>
            <input class="ctl" id="nt-pw" type="password"${ef.email.password_set ? ` disabled placeholder="${esc(t("nt.env_set"))}" title="${esc(t("nt.env_var", { v: "NOTIFY_EMAIL_PASSWORD" }))}"` : ` placeholder="${st.email_password_set ? esc(t("nt.pw_set")) : "password"}"`}></label>
          <div class="toolbar" style="margin:4px 0 0">
            <button class="btn sm ghost" id="nt-temail">${esc(t("nt.test_email"))}</button>
          </div>
        </div>
        <div class="type-fields" id="nt-dingFields"${chNow === "dingtalk" ? "" : " hidden"}>
          ${nt.env.dingtalk ? `<div class="env-badge" style="margin-top:0">${esc(t("nt.env_managed"))}</div>` : ""}
          <label class="field${ef.dingtalk.webhook ? " env-locked" : ""}"><span>${esc(t("nt.f.webhook"))}</span>
            <input class="ctl" id="nt-ding" autocomplete="off"
              placeholder="https://oapi.dingtalk.com/robot/send?access_token=…"${ef.dingtalk.webhook ? ' disabled title="' + esc(t("nt.env_var", { v: "NOTIFY_DINGTALK_WEBHOOK" })) + '"' : ""}
              value="${esc(ef.dingtalk.webhook || st.dingtalk.webhook || "")}"></label>
          <label class="field${ef.dingtalk.secret_set ? " env-locked" : ""}"><span>${esc(t("nt.f.secret"))}</span>
            <input class="ctl" id="nt-dsec" type="password"${ef.dingtalk.secret_set ? ` disabled placeholder="${esc(t("nt.env_set"))}" title="${esc(t("nt.env_var", { v: "NOTIFY_DINGTALK_SECRET" }))}"` : ` placeholder="${st.dingtalk.secret_set ? esc(t("nt.pw_set")) : t("nt.f.secret")}"`}></label>
          <div class="toolbar" style="margin:4px 0 0">
            <button class="btn sm ghost" id="nt-tding">${esc(t("nt.test_ding"))}</button>
          </div>
        </div>
        <div class="toolbar" style="margin-top:14px">
          <button class="btn" id="nt-save">${esc(t("dev.save"))}</button>
        </div>
      </div>
      <div class="card">
        <h2>${esc(t("sec.title"))}</h2>
        <div class="cc-row" style="margin-bottom:4px"><span class="k">${esc(t("sec.default"))}</span>
          <select class="ctl" id="sec-default"></select></div>
        <div class="muted" style="font-size:12px;margin-bottom:8px">${esc(t("sec.default_hint"))}</div>
        <div class="toolbar">
          <select class="ctl" id="sec-kind">
            ${["ssh_key", "password", "token"].map((k) =>
              `<option value="${k}">${esc(t("sec.kind." + k))}</option>`).join("")}
          </select>
          <input class="ctl" id="sec-label" placeholder="${esc(t("sec.label"))}" style="min-width:130px">
          <span id="sec-value-wrap" style="flex:1;min-width:200px">
            <input class="ctl" id="sec-value" type="password"
              placeholder="${esc(t("sec.value"))}" style="width:100%">
          </span>
          <button class="btn sm" id="sec-add">${esc(t("sec.add"))}</button>
          <button class="btn sm ghost" id="sec-editcancel" hidden>${esc(t("dev.cancel"))}</button>
          <button class="btn sm ghost" id="sec-upload">${esc(t("sec.upload"))}</button>
          <input type="file" id="sec-file" multiple hidden>
        </div>
        <div id="sec-list"><div class="muted">${esc(t("common.loading"))}</div></div>
        <div class="muted" style="font-size:12px;margin-top:6px">${esc(t("sec.hint"))}</div>
      </div>
    </div>`;
  // 值输入随类型切换：ssh_key = 多行粘贴框，其余 = 密码框
  const renderSecValue = (kind) => {
    const wrap = $("#sec-value-wrap");
    wrap.innerHTML = kind === "ssh_key"
      ? `<textarea class="ctl" id="sec-value" rows="3" style="width:100%"
           placeholder="${esc(t("sec.paste_key"))}"></textarea>`
      : `<input class="ctl" id="sec-value" type="password"
           placeholder="${esc(t("sec.value"))}" style="width:100%">`;
    // 上传密钥文件仅 SSH 私钥类型有意义（上传固定入库为 ssh_key）
    const up = $("#sec-upload");
    if (up) up.hidden = kind !== "ssh_key";
  };
  $("#sec-kind").onchange = (e) => renderSecValue(e.target.value);
  renderSecValue($("#sec-kind").value || "ssh_key");   // 初始态对齐（默认 ssh_key = 粘贴框+上传可见）
  $("#sec-upload").onclick = () => $("#sec-file").click();
  $("#sec-file").onchange = async () => {
    const files = [...$("#sec-file").files];
    for (const f of files) {
      try {
        const text = await f.text();
        await api("/api/secrets", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind: "ssh_key", label: f.name, value: text }),
        });
      } catch (e) {
        toast(`${f.name}: ${t("err.load", { e: e.message })}`);
      }
    }
    $("#sec-file").value = "";
    toast("✓"); loadSec();
  };
  let secEditId = null;          // 非空 = 编辑模式（PUT 而非 POST）
  const resetEditState = () => {
    secEditId = null;
    $("#sec-add").textContent = t("sec.add");
    $("#sec-editcancel").hidden = true;
    $("#sec-value").placeholder = t("sec.value");
    $("#sec-label").value = "";
    $("#sec-value").value = "";
  };
  const loadSec = async () => {
    try {
      const res = await api("/api/secrets");
      const list = res.secrets || [];
      ENV_SECRETS = res.env_secrets || [];
      // 挂载密钥探测：目录不存在/为空 → 空列表（DESIGN 约定）
      const mnt = res.mounted_keys || [];
      // 默认密钥选择器：所选即各处“跟随默认”的解析目标（settings.default_key）
      const dsel = $("#sec-default");
      if (dsel) {
        const cur = (CFG.config.settings || {}).default_key || "";
        const opts = [];
        mnt.forEach((m) => opts.push([m.path, `${t("sec.mounted")} · ${m.path}`]));
        list.filter((x) => x.kind === "ssh_key").forEach((x) =>
          opts.push(["secret:" + x.id, x.label]));
        if (cur && !opts.some((o) => o[0] === cur)) opts.push([cur, cur]);
        if (!opts.length) opts.push([cur || "", cur || "—"]);
        dsel.innerHTML = opts.map(([v, lab]) =>
          `<option value="${esc(v)}"${v === cur ? " selected" : ""}>${esc(lab)}</option>`).join("");
        dsel.onchange = () => saveSettings({ default_key: dsel.value });
      }
      const vaultRows = list.map((s) => `
        <div class="logline">
          <span class="badge info plain">${esc(t("sec.kind." + s.kind))}</span>
          <span class="msg"><b>${esc(s.label)}</b> <span class="muted mono">${esc(s.id)}</span></span>
          <button class="btn sm ghost" data-secedit="${esc(s.id)}">${esc(t("sec.edit"))}</button>
          <button class="btn sm ghost" data-sec="${esc(s.id)}">${esc(t("sec.del"))}</button>
        </div>`);
      // 统一列表：挂载与 env 的只读条目同列表展示、来源打徽标（同通知的 env 语义）——无编辑/删除按钮
      // 单徽标：类型为主（与添加区同名），来源作为后缀并入同一徽标（env / 挂载）——不另起彩色徽标
      const fixedRows = mnt.map((m) => `
        <div class="logline">
          <span class="badge info plain mnt-src">${esc(t("sec.kind.ssh_key"))}</span>
          <span class="msg mono"><b>${esc(m.path)}</b></span>
        </div>`).concat(ENV_SECRETS.map((e) => `
        <div class="logline" title="${esc(t("sec.env_ro"))}">
          <span class="badge info plain env-src">${esc(t("sec.kind." + e.kind))}</span>
          <span class="msg"><b>${esc(e.label)}</b></span>
        </div>`));
      const allRows = [...vaultRows, ...fixedRows];
      $("#sec-list").innerHTML = allRows.length ? allRows.join("")
        : `<div class="empty">${esc(t("sec.empty"))}</div>`;
      document.querySelectorAll("[data-secedit]").forEach((b) => {
        b.onclick = () => {
          const rec = list.find((x) => x.id === b.dataset.secedit);
          if (!rec) return;
          secEditId = rec.id;
          $("#sec-kind").value = rec.kind;
          renderSecValue(rec.kind);
          $("#sec-label").value = rec.label;
          $("#sec-value").value = "";
          $("#sec-value").placeholder = t("sec.keep_value");
          $("#sec-add").textContent = t("dev.save");
          $("#sec-editcancel").hidden = false;
          $("#sec-label").focus();
        };
      });
      document.querySelectorAll("[data-sec]").forEach((b) => {
        b.onclick = async () => {
          const ok = await confirmModal({ title: t("sec.del"), body: `<div class="mono">${esc(b.dataset.sec)}</div>` });
          if (!ok) return;
          try {
            await api(`/api/secrets/${encodeURIComponent(b.dataset.sec)}`, { method: "DELETE" });
            toast("✓"); loadSec();
          } catch (e) { toast(t("err.load", { e: e.message })); }
        };
      });
    } catch (e) {
      $("#sec-list").innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
    }
  };
  $("#sec-add").onclick = async () => {
    try {
      const payload = {
        kind: $("#sec-kind").value,
        label: $("#sec-label").value,
        value: $("#sec-value").value,
      };
      if (secEditId) {
        // 编辑：value 留空 = 保持原值（服务端 update_meta）
        await api(`/api/secrets/${encodeURIComponent(secEditId)}`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      } else {
        await api("/api/secrets", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      }
      resetEditState();
      toast("✓"); loadSec();
    } catch (e) { toast(t("err.load", { e: e.message })); }
  };
  $("#sec-editcancel").onclick = () => resetEditState();
  // ---- 通知：env 锁/徽标/选中态全部静态渲染进模板（DockerKeeper 式），
  //      此处仅保留“切渠道显示哪块”与保存/测试 ----
  const nv = (id, orig) => { const el = $(id); return el && el.disabled ? (orig || "") : el.value; };
  document.querySelectorAll('input[name="nt-channel"]').forEach((r) => {
    r.onchange = () => {
      $("#nt-emailFields").hidden = r.value !== "email";
      $("#nt-dingFields").hidden = r.value !== "dingtalk";
    };
  });
  $("#nt-save").onclick = async () => {
    try {
      const sec = $("#nt-dsec").value;
      const chEl = document.querySelector('input[name="nt-channel"]:checked');
      await api("/api/notify", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          channel: chEl ? chEl.value : "none",
          mode: nv("nt-mode", st.mode),            // env 锁定(disabled)时保留原存储值，不把 env 落库
          notify_lang: nv("nt-lang", st.notify_lang),
          email: {
            host: nv("nt-host", st.email.host), port: nv("nt-port", st.email.port),
            user: nv("nt-user", st.email.user), from: nv("nt-from", st.email.from),
            to: nv("nt-to", st.email.to),
            password: $("#nt-pw").value,
          },
          dingtalk: {
            webhook: nv("nt-ding", st.dingtalk.webhook),
            ...(sec ? { secret: sec } : {}),
          },
        }),
      });
      toast("✓"); route();
    } catch (e) { toast(t("err.load", { e: e.message })); }
  };
  $("#nt-temail").onclick = () => notifyTest("email");
  $("#nt-tding").onclick = () => notifyTest("dingtalk");
  $("#pl-save").onclick = async () => {
    try {
      const body = {};
      ["publish", "snapshot", "upgrade", "snapshot_clean"].forEach((k) => {
        body[k] = $("#pl-" + k).value.trim();
      });
      body.build = {};
      (CFG.config.firmware_sources || []).forEach((f) => {
        const el = $("#plb-" + f.id);
        if (el) body.build[f.id] = el.value.trim();
      });
      const r = await api("/api/plan", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      await reloadCFG();
      toast("✓");
      ["publish", "snapshot", "upgrade", "snapshot_clean"].forEach((k) => {
        const el = $("#pln-" + k);
        if (el) el.textContent = r.next[k] || "";
      });
      const nb = (r.next || {}).build || {};
      (CFG.config.firmware_sources || []).forEach((f) => {
        const el = $("#plbn-" + f.id);
        if (el) el.textContent = nb[f.id] || "";
      });
    } catch (e) { toast(t("err.load", { e: e.message })); }
  };
  loadSec();
}

async function saveSettings(patch) {
  try {
    await api("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    CFG = await api("/api/config");
    STR = (await api(`/api/i18n?lang=${CFG.lang}`)).strings;
    applyTheme(CFG.theme);
    renderChrome();
    route();
    toast("✓");
  } catch (e) {
    toast(t("err.load", { e: e.message }));
  }
}

/* ---------- 运行触发（confirm 令牌流） ---------- */
const DESTRUCTIVE = ["upgrade", "publish", "snapshot-clean"];

function confirmModal(opts) {
  return new Promise((resolve) => {
    const mask = $("#modal-mask"), m = $("#confirm-modal");
    $("#cfm-title").textContent = opts.title || t("cfm.title");
    $("#cfm-body").innerHTML = opts.body || "";
    $("#cfm-cancel").textContent = t("dev.cancel");
    $("#cfm-ok").textContent = t("cfm.exec");
    mask.hidden = false; m.hidden = false;
    const close = (v) => {
      mask.hidden = true; m.hidden = true;
      $("#cfm-ok").onclick = null; $("#cfm-cancel").onclick = null; mask.onclick = null;
      resolve(v);
    };
    $("#cfm-ok").onclick = () => close(true);
    $("#cfm-cancel").onclick = () => close(false);
    mask.onclick = () => close(false);
  });
}

async function notifyTest(target) {
  try {
    const r = await api("/api/notify/test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target }),
    });
    toast(`✓ ${target}` + (r.env_override && r.env_override !== "none"
      ? `（env: ${r.env_override}）` : ""));
  } catch (e) {
    toast(t("err.load", { e: e.message }));
  }
}

async function startRun(stage, targets, opts, descHtml) {
  try {
    // require_confirm 设备点名升级 → 确认横幅显著标出（DESIGN §0 安全策略）
    if (stage === "upgrade" && Array.isArray(targets) && targets.length) {
      const flagged = ((STATUS && STATUS.devices) || []).filter(
        (d) => targets.includes(d.id) && (d.flags || []).includes("require_confirm"));
      if (flagged.length) {
        descHtml = `<div class="alert err"><b>require_confirm</b>: ${
          flagged.map((d) => esc(d.name || d.id)).join("、")}</div>` + (descHtml || "");
      }
    }
    let token = "";
    if (DESTRUCTIVE.includes(stage) && !(opts && opts.dry_run)) {
      const p = await api("/api/runs/prepare", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stage, targets }),
      });
      token = p.token;
      const ok = await confirmModal({
        title: `${t("cfm.title")} · ${stageName(stage)}`,
        body: `<div class="alert err">${esc(t("cfm.destructive"))}</div>${descHtml || ""}`,
      });
      if (!ok) return;
    }
    await api("/api/runs", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stage, targets, opts: opts || {}, confirm_token: token, name: stage }),
    });
    closeDrawer();
    location.hash = "#/runs";
  } catch (e) {
    toast(t("err.load", { e: e.message }));
  }
}

/* ---------- 设备表单（新建/编辑，含通道编辑器） ---------- */
const CHANNEL_TYPES = ["ssh_lan", "ssh_wan", "pve_agent", "pve_console"];
let chState = [];

function newChannel(type) {
  if (type === "pve_agent" || type === "pve_console") {
    const hosts = CFG.config.pve_hosts || [];
    return { type, host_ref: hosts[0] ? hosts[0].id : "", vmid: "" };
  }
  return { type, host: "", port: 22 };
}

function renderChannels() {
  const list = $("#ch-list");
  if (!list) return;
  const used = chState.map((c) => c.type);
  list.innerHTML = chState.map((c, i) => {
    const typeOpts = CHANNEL_TYPES.map((ty) =>
      `<option value="${ty}"${c.type === ty ? " selected" : ""}${
        used.includes(ty) && c.type !== ty ? " disabled" : ""}>${esc(t("probe." + ty))}</option>`).join("");
    let fields = "";
    if (c.type === "ssh_lan" || c.type === "ssh_wan") {
      fields = `<input class="ctl" data-f="host" placeholder="host" value="${esc(c.host || "")}">
                <input class="ctl" data-f="port" placeholder="22" style="max-width:80px" value="${esc(c.port || 22)}">`;
    } else {
      const pveSel = (CFG.config.pve_hosts || []).map((h) =>
        `<option value="${esc(h.id)}"${c.host_ref === h.id ? " selected" : ""}>${esc(h.id)}</option>`).join("")
        || `<option value="">—</option>`;
      fields = `<select class="ctl" data-f="host_ref">${pveSel}</select>
                <input class="ctl" data-f="vmid" placeholder="vmid" style="max-width:110px" value="${esc(c.vmid || "")}">`;
    }
    return `<div class="ch-row" data-i="${i}">
      <select class="ctl" data-f="type">${typeOpts}</select>${fields}
      <button class="btn sm ghost" data-a="up" title="${esc(t("dev.move_up"))}">↑</button>
      <button class="btn sm ghost" data-a="down" title="${esc(t("dev.move_down"))}">↓</button>
      <button class="btn sm ghost" data-a="del" title="${esc(t("dev.del_channel"))}">✕</button>
    </div>`;
  }).join("") || `<div class="muted" style="font-size:13px;margin-bottom:6px">${esc(t("common.empty"))}</div>`;

  list.querySelectorAll(".ch-row").forEach((row) => {
    const i = +row.dataset.i;
    row.querySelector('[data-f="type"]').onchange = (e) => {
      const base = newChannel(e.target.value);
      const old = chState[i];
      if (base.host !== undefined) { base.host = old.host || ""; base.port = old.port || 22; }
      if (base.host_ref !== undefined) {
        base.host_ref = old.host_ref || base.host_ref;
        base.vmid = old.vmid || "";
      }
      chState[i] = base;
      renderChannels();
    };
    row.querySelectorAll("[data-f]").forEach((el) => {
      if (el.dataset.f === "type") return;
      const f = el.dataset.f;
      el.oninput = el.onchange = () => { chState[i][f] = el.value; };
    });
    row.querySelector('[data-a="up"]').onclick = () => {
      if (i > 0) { [chState[i - 1], chState[i]] = [chState[i], chState[i - 1]]; renderChannels(); }
    };
    row.querySelector('[data-a="down"]').onclick = () => {
      if (i < chState.length - 1) { [chState[i + 1], chState[i]] = [chState[i], chState[i + 1]]; renderChannels(); }
    };
    row.querySelector('[data-a="del"]').onclick = () => { chState.splice(i, 1); renderChannels(); };
  });
}

async function openDeviceForm(dev) {
  const creating = !dev;
  let secList = [], mounted = [];
  try {
    const sr = await api("/api/secrets");
    secList = (sr.secrets || []).filter((s) => s.kind === "ssh_key");
    mounted = sr.mounted_keys || [];
  } catch (e) { /* 凭据库不可用不阻塞表单 */ }
  const d = dev ? JSON.parse(JSON.stringify(dev)) : {
    id: "", name: "", kind: "vm", role: "normal", group: "",
    automated: true, flags: [], entry: [], firmware: "",
    verify: { strategy: "build_date", parse: "distrib" }, wait: {},
  };
  chState = JSON.parse(JSON.stringify(d.entry || []));
  $("#drawer").hidden = false;
  $("#drawer-mask").hidden = false;
  $("#drawer-title").textContent = creating ? t("dev.new") : `${t("dev.edit")} · ${d.id}`;
  const fwOpts = [`<option value="">—</option>`].concat(
    (CFG.config.firmware_sources || []).map((s) =>
      `<option value="${esc(s.id)}"${d.firmware === s.id ? " selected" : ""}>${esc(s.name || s.id)}</option>`)).join("");
  $("#drawer-body").innerHTML = `
    <div class="kv" style="grid-template-columns:96px 1fr">
      <span class="k">id</span><span class="v">${creating
        ? `<input class="ctl" id="f-id" placeholder="lower-case-id">`
        : `<span class="mono">${esc(d.id)}</span>`}</span>
      <span class="k">${esc(t("dev.name"))}</span><span class="v"><input class="ctl" id="f-name" value="${esc(d.name || "")}"></span>
      <span class="k">${esc(t("dev.kind"))}</span><span class="v"><select class="ctl" id="f-kind">
        <option value="vm"${d.kind === "vm" ? " selected" : ""}>${esc(t("dev.kind.vm"))}</option>
        <option value="bare"${d.kind === "bare" ? " selected" : ""}>${esc(t("dev.kind.bare"))}</option></select></span>
      <span class="k">${esc(t("dev.route"))}</span><span class="v"><select class="ctl" id="f-route">
        <option value="direct"${(d.route || "direct") === "direct" ? " selected" : ""}>${esc(t("dev.route_direct"))}</option>
        <option value="sdwan"${d.route === "sdwan" ? " selected" : ""}>${esc(t("dev.route_sdwan"))}</option></select></span>
      <span class="k">${esc(t("dev.role"))}</span><span class="v"><select class="ctl" id="f-role">
        <option value="normal"${d.role !== "primary" ? " selected" : ""}>${esc(t("dev.role.normal"))}</option>
        <option value="primary"${d.role === "primary" ? " selected" : ""}>${esc(t("dev.role.primary"))}</option></select></span>
      <span class="k">${esc(t("dev.group"))}</span><span class="v"><input class="ctl" id="f-group" value="${esc(d.group || "")}"></span>
      <span class="k">${esc(t("dev.firmware"))}</span><span class="v"><select class="ctl" id="f-fw">${fwOpts}</select></span>
      <span class="k">${esc(t("dev.ssh_key"))}</span><span class="v"><select class="ctl" id="f-key">
        <option value="">${esc(t("dev.key_follow"))}</option>
        ${mounted.map((m) => `<option value="${esc(m.path)}"${
          d.key_ref === m.path ? " selected" : ""}>${esc(t("sec.mounted"))} · ${esc(m.path)}</option>`).join("")}
        ${secList.map((s) => `<option value="secret:${esc(s.id)}"${
          d.key_ref === "secret:" + s.id ? " selected" : ""}>${esc(s.label)}</option>`).join("")}
        ${d.key_ref && !String(d.key_ref).startsWith("secret:")
          && !mounted.some((m) => m.path === d.key_ref)
          ? `<option value="${esc(d.key_ref)}" selected>${esc(d.key_ref)}</option>` : ""}
      </select></span>
      <span class="k">${esc(t("dev.auto_flag"))}</span><span class="v"><label style="font-size:13.5px">
        <input type="checkbox" id="f-auto"${d.automated !== false ? " checked" : ""}> ${esc(t("dev.auto_flag"))}</label></span>
      <span class="k">${esc(t("dev.flags"))}</span><span class="v" style="font-size:13.5px">
        <label><input type="checkbox" class="f-flag" value="require_confirm"${(d.flags || []).includes("require_confirm") ? " checked" : ""}> require_confirm</label>
        <label style="margin-left:10px"><input type="checkbox" class="f-flag" value="isolation"${(d.flags || []).includes("isolation") ? " checked" : ""}> isolation</label></span>
      <span class="k">${esc(t("dev.hooks"))}</span><span class="v">
        <textarea class="ctl" id="f-hooks" rows="2" style="width:100%"
          placeholder="${esc(t("dev.hooks_hint"))}">${esc(((d.hooks || {}).pre_upgrade || []).join("\n"))}</textarea></span>
      <span class="k">${esc(t("dev.verify_s"))}</span><span class="v"><select class="ctl" id="f-vstrategy">
        <option value="build_date"${(d.verify || {}).strategy !== "sha256" ? " selected" : ""}>build_date (DISTRIB)</option>
        <option value="sha256"${(d.verify || {}).strategy === "sha256" ? " selected" : ""}>sha256</option>
      </select></span>
    </div>
    <h4>${esc(t("dev.entry"))}</h4>
    <div id="ch-list"></div>
    <button class="btn sm ghost" id="ch-add">${esc(t("dev.add_channel"))}</button>
    <div class="toolbar" style="margin-top:18px">
      <button class="btn" id="f-save">${esc(t("dev.save"))}</button>
      <button class="btn ghost" id="f-cancel">${esc(t("dev.cancel"))}</button>
      ${creating ? "" : `<button class="btn ghost" id="f-del" style="color:var(--error-color-high)">${esc(t("dev.delete"))}</button>`}
    </div>`;
  renderChannels();
  $("#f-kind").onchange = () => {
    if ($("#f-kind").value === "bare") chState = chState.filter((c) => !c.type.startsWith("pve"));
    renderChannels();
  };
  // role 联动默认（DESIGN：核心网关默认“手动 + 需确认”，普通默认“进自动化 + 无需确认”）
  $("#f-role").onchange = () => {
    if ($("#f-role").value === "primary") {
      $("#f-auto").checked = false;
      document.querySelector('.f-flag[value="require_confirm"]').checked = true;
    } else {
      $("#f-auto").checked = true;
      document.querySelector('.f-flag[value="require_confirm"]').checked = false;
    }
  };
  $("#ch-add").onclick = () => {
    const next = CHANNEL_TYPES.find((x) => !chState.map((c) => c.type).includes(x));
    if (!next) { toast(t("dev.no_more_channel")); return; }
    chState.push(newChannel(next));
    renderChannels();
  };
  $("#f-cancel").onclick = () => {
    if (creating) closeDrawer();
    else openDevice(d.id);
  };
  $("#f-save").onclick = async () => {
    const p = JSON.parse(JSON.stringify(d));
    if (creating) p.id = ($("#f-id").value || "").trim();
    p.name = ($("#f-name").value || "").trim();
    p.kind = $("#f-kind").value;
    p.route = $("#f-route").value;
    p.role = $("#f-role").value;
    p.group = ($("#f-group").value || "").trim();
    p.firmware = $("#f-fw").value;
    p.automated = $("#f-auto").checked;
    p.flags = [...document.querySelectorAll(".f-flag:checked")].map((x) => x.value);
    p.entry = chState.map((c) => {
      const o = { ...c };
      if (o.port) o.port = parseInt(o.port, 10) || 22;
      return o;
    });
    p.verify = p.verify || { strategy: "build_date", parse: "distrib" };
    p.verify.strategy = $("#f-vstrategy").value;
    const hookLines = $("#f-hooks").value.split("\n").map((s) => s.trim()).filter(Boolean);
    p.hooks = { ...(p.hooks || {}), pre_upgrade: hookLines };
    const kref = $("#f-key").value;
    if (kref) p.key_ref = kref; else delete p.key_ref;
    try {
      if (creating) {
        await api("/api/devices", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(p),
        });
        closeDrawer();
      } else {
        await api(`/api/devices/${encodeURIComponent(d.id)}`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(p),
        });
        openDevice(d.id);
      }
      toast("✓");
      await reloadCFG();
      refreshDevices([d.id]);
      if (creating) route();
    } catch (e) {
      toast(t("err.load", { e: e.message }));
    }
  };
  if (!creating) {
    $("#f-del").onclick = async () => {
      const ok = await confirmModal({
        title: t("dev.delete"),
        body: `<div class="mono">${esc(d.id)}</div>`,
      });
      if (!ok) return;
      try {
        await api(`/api/devices/${encodeURIComponent(d.id)}?confirm=1`, { method: "DELETE" });
        toast("✓");
        await reloadCFG();
        refreshDevices([d.id]);
        closeDrawer();
        route();
      } catch (e) {
        toast(t("err.load", { e: e.message }));
      }
    };
  }
}

/* ---------- PVE 批量导入 ---------- */
async function openImport() {
  // 支持零起步：没有 PVE 也能先在弹窗内新增，再加载虚机导入（不再要求先建设备绕行）
  const rebuild = () => {
    const hosts = CFG.config.pve_hosts || [];
    $("#imp-host").innerHTML = hosts.length
      ? hosts.map((h) => `<option value="${esc(h.id)}">${esc(h.id)} · ${esc(h.host)}</option>`).join("")
      : `<option value="">—</option>`;
    $("#imp-host").disabled = !hosts.length;
  };
  $("#imp-title").textContent = t("imp.title");
  rebuild();
  $("#imp-list").innerHTML = `<div class="muted" style="padding:8px">${esc(t("imp.pick"))}</div>`;
  // 凭据下拉：跟随默认 + 挂载 key + 凭据库 ssh key（与设备表单同源）
  let mounted = [], secList = [];
  try {
    const kr = await api("/api/secrets");
    mounted = kr.mounted_keys || [];
    secList = (kr.secrets || []).filter((x) => x.kind === "ssh_key");
  } catch (e) { /* 可无凭据 */ }
  let impEditOrigId = null;      // 编辑态：所编辑的原 id（保存时带 orig_id → 改名而非新建）
  const resetPveForm = () => {
    impEditOrigId = null;
    $("#imp-newname").value = "";
    $("#imp-newhost").value = "";
    $("#imp-newport").value = "22";
    $("#imp-newkey").value = "";
    $("#imp-addpve").textContent = t("imp.add_pve");
    $("#imp-delpve").hidden = true;
  };
  resetPveForm();
  $("#imp-newname").placeholder = t("imp.name_ph");
  $("#imp-newhost").placeholder = t("imp.host_ph");
  $("#imp-newname").value = "";
  $("#imp-newhost").value = "";
  $("#imp-newport").value = "22";
  $("#imp-newkey").innerHTML = `<option value="">${esc(t("dev.key_follow"))}</option>` +
    mounted.map((m) => `<option value="${esc(m.path)}">${esc(t("sec.mounted"))} · ${esc(m.path)}</option>`).join("") +
    secList.map((x) => `<option value="secret:${esc(x.id)}">${esc(x.label)}</option>`).join("");
  $("#imp-firmware").innerHTML = `<option value="">${esc(t("imp.firmware_none"))}</option>` +
    (CFG.config.firmware_sources || []).map((f) =>
      `<option value="${esc(f.id)}">${esc(f.name || f.id)}</option>`).join("");
  $("#imp-addpve").textContent = t("imp.add_pve");
  $("#imp-editpve").textContent = t("imp.edit_pve");
  // 编辑：把所选 PVE 回填表单（保存=按同 id 更新，POST 幂等 upsert）
  $("#imp-editpve").onclick = () => {
    const hid = $("#imp-host").value;
    const rec = (CFG.config.pve_hosts || []).find((h) => h.id === hid);
    if (!rec) { toast(t("imp.pick")); return; }
    impEditOrigId = rec.id;
    $("#imp-addpve").textContent = t("imp.update_pve");   // 编辑态：保存语义 = 更新
    $("#imp-delpve").textContent = t("imp.del_pve");
    $("#imp-delpve").hidden = false;
    $("#imp-newname").value = rec.id || "";
    $("#imp-newhost").value = rec.host || "";
    $("#imp-newport").value = String(rec.port || 22);
    $("#imp-newkey").value = rec.key_ref || "";
    $("#imp-newhost").focus();
    toast("✎ " + rec.id);
  };
  $("#imp-addpve").onclick = async () => {
    const host = $("#imp-newhost").value.trim();
    if (!host) { toast(t("imp.host_ph")); return; }
    const body = { host, port: $("#imp-newport").value.trim() || 22 };
    if (impEditOrigId) body.orig_id = impEditOrigId;
    const nm = $("#imp-newname").value.trim();
    if (nm) body.id = nm;
    const kr = $("#imp-newkey").value;
    if (kr) body.key_ref = kr;
    try {
      const rec = await api("/api/pve", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      toast((rec.created === false ? "↻ " : "✓ ") + rec.id);   // 已存在=更新而非新建
      CFG = await api("/api/config");
      rebuild();
      $("#imp-host").value = rec.id;
      resetPveForm();
      // 改名/改地址后：引用该 PVE 的设备 entry 芯片读 STATUS → 定点重采受影响设备
      const affected = (CFG.config.devices || []).filter((d) =>
        (d.entry || []).some((c) => c.host_ref === rec.id)).map((d) => d.id);
      if (affected.length) refreshDevices(affected);
      // 不自动加载虚机：只有手动点「加载虚机」才访问 PVE
    } catch (e) { toast(e.message); }
  };
  $("#imp-load").textContent = t("imp.load");
  $("#imp-ok").textContent = t("dev.save");
  $("#imp-cancel").textContent = t("dev.cancel");
  $("#modal-mask").hidden = false;
  $("#import-modal").hidden = false;
  const close = () => {
    $("#modal-mask").hidden = true;
    $("#import-modal").hidden = true;
    $("#modal-mask").onclick = null;
  };
  $("#imp-cancel").onclick = close;
  $("#modal-mask").onclick = close;
  $("#imp-delpve").onclick = async () => {
    const hid = impEditOrigId;
    if (!hid) return;
    const ok = await confirmModal({ title: t("imp.del_pve"),
                                    body: `<div class="mono">${esc(hid)}</div>` });
    if (!ok) return;
    try {
      await api(`/api/pve/${encodeURIComponent(hid)}?confirm=1`, { method: "DELETE" });
      toast("✓");
      CFG = await api("/api/config");
      rebuild();
      resetPveForm();
      const first = (CFG.config.pve_hosts || [])[0];
      $("#imp-host").value = first ? first.id : "";
    } catch (e) { toast(e.message); }   // 设备引用中 →409 信息直达
  };
  $("#imp-load").onclick = async () => {
    const hid = $("#imp-host").value;
    if (!hid) { toast(t("imp.pick")); return; }
    $("#imp-list").innerHTML = `<div class="muted" style="padding:8px">${esc(t("common.loading"))}</div>`;
    try {
      const res = await api(`/api/pve/${encodeURIComponent(hid)}/vms`);
      const vms = res.vms || [];
      $("#imp-list").innerHTML = vms.length ? vms.map((v) => v.imported ? `
        <label class="imp-item" style="opacity:.55" title="${esc(t("imp.added_hint"))}">
        <span class="badge mute plain">✓ ${esc(t("imp.added"))}</span>
        <span class="vmid">${esc(v.vmid)}</span><span>${esc(v.name)}</span>
        <span class="muted">${esc(v.status)}</span></label>` : `
        <label class="imp-item"><input type="checkbox" class="imp-vm" value="${esc(v.vmid)}">
        <span class="vmid">${esc(v.vmid)}</span><span>${esc(v.name)}</span>
        <span class="muted">${esc(v.status)}</span></label>`).join("")
        : `<div class="empty">${esc(t("common.empty"))}</div>`;
    } catch (e) {
      $("#imp-list").innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
    }
  };
  $("#imp-ok").onclick = async () => {
    const vmids = [...document.querySelectorAll(".imp-vm:checked")].map((x) => x.value);
    if (!vmids.length) { toast(t("imp.none_sel")); return; }
    try {
      const res = await api("/api/devices/import", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host_id: $("#imp-host").value, vmids,
                               firmware: $("#imp-firmware").value }),
      });
      toast(t("imp.done", { a: res.created.length, b: res.skipped.length }));
      close();
      await reloadCFG();
      refreshDevices((res.created || []).map((x) => (typeof x === "string" ? x : x && x.id)).filter(Boolean));
      route();
    } catch (e) {
      toast(t("err.load", { e: e.message }));
    }
  };
}

/* ---------- 固件获取渠道编辑（M3） ---------- */
const fwEdits = {};   // srcId → {state:[渠道], paths:{四路径}, vf/vp/vfam}（卡内编辑态）
function fwEdit(s) {
  if (!fwEdits[s.id]) fwEdits[s.id] = {
    state: JSON.parse(JSON.stringify(
      s.fetch && s.fetch.length ? s.fetch : [{ type: "local_publish" }])),
    paths: { src_dir: s.src_dir || "", archive_to: s.archive_to || "",
             publish_to: s.publish_to || "", date_file: s.date_file || "" },
    vf: (s.version || {}).field || "",
    vp: ((s.version || {}).patterns || []).join("\n"),
    vfam: (s.version || {}).family_regex || "",
  };
  return fwEdits[s.id];
}

function newFetchChannel(type) {
  if (type === "http_mirror") return { type, url: "", date_file: "", deliver: "device" };
  if (type === "github_release") {
    return { type, repo: "", tag_glob: "", asset: "", deliver: "engine", token_ref: "" };
  }
  return { type: "local_publish" };
}

function renderFwPreview(d) {
  if (d.error) return `<div class="muted">${esc(d.error)}</div>`;
  const ts = (v) => esc((v || "").replace("T", " ").slice(0, 19));
  const shaBadge = (v) => v === true ? `<span class="badge ok plain">sha ✓</span>`
    : v === false ? `<span class="badge err plain">sha ✗</span>`
    : `<span class="muted">sha —</span>`;
  if (d.slot === "output") {
    const f = d.file || {};
    return `<div class="prev-list">
      <div class="prev-row">${f.exists
        ? `<span class="mono">${(f.size / 1048576).toFixed(1)} MB</span><span class="muted">${ts(f.mtime)}</span>`
        : `<span class="badge err plain">${esc(t("fw.missing"))}</span>`}
        <span>${shaBadge(d.sha)}</span></div>
      <div class="prev-row"><span>${esc(t("fw.date_file"))}</span>
        <span class="mono">${d.current ? esc(d.current) : `<span class="muted">—</span>`}</span></div>
    </div>`;
  }
  if (!d.items || !d.items.length) return `<div class="muted">${esc(t("fw.prev_none"))}</div>`;
  const rows = d.items.map((it) => {
    let right = "";
    if (d.slot === "src") {
      right = `${it.artifact_exists
        ? `${(it.artifact_size / 1048576).toFixed(1)} MB`
        : `<span class="badge err plain">${esc(t("fw.missing"))}</span>`}
        · sums ${it.sums ? "✓" : "—"}
        ${it.newest ? ` · <span class="chip">${esc(t("fw.prev_newest"))}</span>` : ""}
        ${it.sha === true ? ` · <span class="badge ok plain">sha ✓</span>`
          : it.sha === false ? ` · <span class="badge err plain">sha ✗</span>` : ""}`;
    }
    return `<div class="prev-row"><span class="mono">${esc(it.name)}</span>
      <span class="muted">${ts(it.mtime)}</span><span>${right}</span></div>`;
  }).join("");
  return `<div class="prev-list">${rows}</div>`;
}

async function openFetchChain(srcId) {
  // 获取链独立编辑抽屉：卡片只留摘要+按钮；保存仅提交 fetch
  STATUS = await api("/api/status");  // 进页即取新鲜快照（读缓存文件，无设备探测）
  const src = (STATUS.firmware || []).find((x) => x.id === srcId);
  if (!src) { toast("not found"); return; }
  fwEdit(src);
  let tokens = [];
  try {
    const kr = await api("/api/secrets");
    tokens = (kr.secrets || []).filter((x) => x.kind === "token");
    ENV_SECRETS = kr.env_secrets || [];
  } catch (e) { /* 可无凭据 */ }
  $("#drawer").hidden = false;
  $("#drawer-mask").hidden = false;
  $("#drawer-title").textContent = `${t("fw.fetch_of")} · ${srcId}`;
  $("#drawer-body").innerHTML = `
    <div id="fw-list-${esc(srcId)}"></div>
    <div class="toolbar" style="margin-top:8px">
      <button class="btn sm ghost" data-add="local_publish" data-fw="${esc(srcId)}">${esc(t("fw.add_local"))}</button>
      <button class="btn sm ghost" data-add="http_mirror" data-fw="${esc(srcId)}">${esc(t("fw.add_http"))}</button>
      <button class="btn sm ghost" data-add="github_release" data-fw="${esc(srcId)}">${esc(t("fw.add_github"))}</button>
    </div>
    <div class="toolbar" style="margin-top:16px;justify-content:flex-end">
      <button class="btn" id="fc-save">${esc(t("dev.save"))}</button>
      <button class="btn ghost" id="fc-cancel">${esc(t("fw.discard"))}</button>
    </div>`;
  renderFwRows(srcId, tokens);
  document.querySelectorAll(`[data-add][data-fw="${srcId}"]`).forEach((b) => {
    b.onclick = () => {
      const ed = fwEdits[srcId];
      const ty = b.dataset.add;
      if (ty === "local_publish" && ed.state.some((c) => c.type === "local_publish")) {
        toast(t("fw.exists_hint")); return;
      }
      ed.state.push(newFetchChannel(ty));
      renderFwRows(srcId, tokens);
    };
  });
  $("#fc-cancel").onclick = () => {
    delete fwEdits[srcId];
    closeDrawer();
    renderFirmware();
  };
  $("#fc-save").onclick = async () => {
    const ed = fwEdits[srcId];
    try {
      await api(`/api/firmware/${encodeURIComponent(srcId)}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ fetch: ed.state, ...ed.paths }),
      });
      toast("✓");
      await reloadCFG();
      delete fwEdits[srcId];
      closeDrawer();
      refreshDevices([], true);
      renderFirmware();
    } catch (e) { toast(t("err.load", { e: e.message })); }
  };
}

function renderFwRows(srcId, tokens) {
  const list = document.getElementById("fw-list-" + srcId);
  if (!list) return;
  const ed = fwEdits[srcId];
  if (!ed) return;
  let fwState = ed.state;   // let：删除至空时重建数组并回写 ed.state
  const pathsHtml = fwPathsHtml({ id: srcId }, ed);   // fwPathsHtml 仅依赖 s.id
  const hasLocal = fwState.some((c) => c.type === "local_publish");
  list.innerHTML = fwState.map((c, i) => {
    const typeOpts = ["local_publish", "http_mirror", "github_release"].map((ty) =>
      `<option value="${ty}"${c.type === ty ? " selected" : ""}>${ty}</option>`).join("");
    let body = "";
    if (c.type === "local_publish") {
      body = pathsHtml;   // 路径管理跟随本地渠道卡
    } else if (c.type === "http_mirror") {
      body = `<div class="cc-grid">
          <div class="cc-row"><span class="k">${esc(t("fw.url_fw"))}</span>
            <input class="ctl mono" data-f="url" placeholder="https://site/path/file.img.gz"
              value="${esc(c.url || "")}"></div>
          <div class="cc-row"><span class="k">${esc(t("fw.url_ver"))}</span>
            <input class="ctl mono" data-f="date_file" placeholder="https://site/path/build_date.txt"
              value="${esc(c.date_file || "")}"></div>
          <div class="cc-row"><span class="k">deliver</span>
            <select class="ctl" data-f="deliver"
              title="${esc(t("fw.hint_deliver"))}">
              <option value="device"${c.deliver !== "engine" ? " selected" : ""}>deliver=device</option>
              <option value="engine"${c.deliver === "engine" ? " selected" : ""}>deliver=engine</option>
            </select></div>
        </div>`;
    } else {
      const tokOpts = [`<option value="">${esc(envTokLabel())}</option>`].concat((tokens || []).map((sg) =>
        `<option value="secret:${esc(sg.id)}"${c.token_ref === "secret:" + sg.id ? " selected" : ""}>${esc(sg.label)}</option>`)).join("");
      body = `<div class="cc-grid">
          <div class="cc-row"><span class="k">repo</span>
            <input class="ctl mono" data-f="repo" placeholder="owner/repo"
              value="${esc(c.repo || "")}"></div>
          <div class="cc-row"><span class="k">tag_glob</span>
            <input class="ctl mono" data-f="tag_glob" placeholder="OP_x86_Official_R*"
              value="${esc(c.tag_glob || "")}"></div>
          <div class="cc-row"><span class="k">asset</span>
            <input class="ctl mono" data-f="asset" placeholder="${esc(t("fw.ph_asset"))}"
              value="${esc(c.asset || "")}"></div>
          <div class="cc-row"><span class="k">deliver</span>
            <select class="ctl" data-f="deliver">
              <option value="engine"${c.deliver !== "device" ? " selected" : ""}>deliver=engine</option>
              <option value="device"${c.deliver === "device" ? " selected" : ""}>deliver=device</option>
            </select></div>
          <div class="cc-row"><span class="k">token</span>
            <select class="ctl" data-f="token_ref">${tokOpts}</select></div>
        </div>`;
    }
    const summary = c.type === "http_mirror" ? (c.url || c.base_url || "")
      : c.type === "github_release" ? ((c.repo || "") + " " + (c.tag_glob || ""))
      : "";
    return `<div class="ch-card" data-i="${i}">
      <div class="ch-card-h">
        <span class="ch-no">${i + 1}</span>
        <select class="ctl" data-f="type">${typeOpts}</select>
        <span class="muted mono" style="flex:1;min-width:0;overflow:hidden;
          text-overflow:ellipsis;white-space:nowrap;font-size:12px">${esc(summary)}</span>
        <button class="btn sm ghost" data-a="up" title="${esc(t("dev.move_up"))}">↑</button>
        <button class="btn sm ghost" data-a="down" title="${esc(t("dev.move_down"))}">↓</button>
        <button class="btn sm ghost" data-a="del" title="${esc(t("dev.del_channel"))}">✕</button>
      </div>
      <div class="ch-card-b">${body}</div>
    </div>`;
  }).join("") + (hasLocal ? "" : `
    <div class="fsec"><div class="fsec-h muted" style="font-size:11px">${esc(t("fw.paths"))}<span class="muted"> · ${esc(t("fw.paths_no_local"))}</span></div>${pathsHtml}</div>`);
  list.querySelectorAll(".ch-card").forEach((card) => {
    const i = +card.dataset.i;
    card.querySelector('[data-f="type"]').onchange = (e) => {
      const ty = e.target.value;
      if (ty === "local_publish" &&
          fwState.some((c, j) => j !== i && c.type === "local_publish")) {
        e.target.value = fwState[i].type;
        toast(t("fw.exists_hint"));
        return;
      }
      fwState[i] = newFetchChannel(ty);
      renderFwRows(srcId, tokens);
    };
    card.querySelectorAll("[data-f]").forEach((el) => {
      if (el.dataset.f === "type") return;
      const f = el.dataset.f;
      el.oninput = el.onchange = () => { fwState[i][f] = el.value; };
    });
    card.querySelector('[data-a="up"]').onclick = () => {
      if (i > 0) { [fwState[i - 1], fwState[i]] = [fwState[i], fwState[i - 1]]; renderFwRows(srcId, tokens); }
    };
    card.querySelector('[data-a="down"]').onclick = () => {
      if (i < fwState.length - 1) { [fwState[i + 1], fwState[i]] = [fwState[i], fwState[i + 1]]; renderFwRows(srcId, tokens); }
    };
    card.querySelector('[data-a="del"]').onclick = () => {
      if (fwState.length <= 1) { fwState = [newFetchChannel("local_publish")]; ed.state = fwState; }
      else fwState.splice(i, 1);
      renderFwRows(srcId, tokens);
    };
  });
  // 路径绑定（本地卡内 或 无本地兜底区，均在列表作用域内）
  list.querySelectorAll("[data-p]").forEach((el) => {
    el.oninput = () => { ed.paths[el.dataset.p] = fwComposePath(el.value, fwRootOf(el.dataset.p)); };
  });
  list.querySelectorAll("[data-pv]").forEach((b) => {
    b.onclick = async () => {
      const slot = b.dataset.pv;
      const box = document.getElementById("prev-" + srcId);
      if (!box) return;
      if (box.dataset.slot === slot && box.innerHTML) {
        box.innerHTML = ""; box.dataset.slot = ""; return;
      }
      box.dataset.slot = slot;
      box.innerHTML = `<span class="muted">${esc(t("common.loading"))}</span>`;
      try {
        const d = await api(`/api/firmware/${encodeURIComponent(srcId)}/preview?slot=${slot}`);
        box.innerHTML = renderFwPreview(d);
      } catch (e) {
        box.innerHTML = `<span class="badge err plain">${esc(e.message)}</span>`;
      }
    };
  });
  list.querySelectorAll("[data-gosettings]").forEach((b) => {
    b.onclick = () => { location.hash = "#/settings"; };
  });
}

/* ---------- 编译配置（M3） ---------- */
async function openBuildCfg(srcId) {
  STATUS = await api("/api/status");  // 进页即取新鲜快照（读缓存文件，无设备探测）
  const src = (STATUS.firmware || []).find((s) => s.id === srcId);
  if (!src) { toast("not found"); return; }
  const b = JSON.parse(JSON.stringify(src.build || {
    repo: "", workflow: "", ref: "main", inputs: {},
    done_action: "notify", watch: true, token_ref: "",
  }));
  let tokens = [];
  try {
    const kr = await api("/api/secrets");
    tokens = (kr.secrets || []).filter((x) => x.kind === "token");
    ENV_SECRETS = kr.env_secrets || [];
  } catch (e) { /* 可无凭据 */ }
  const lb = b.last_build || {};
  $("#drawer").hidden = false;
  $("#drawer-mask").hidden = false;
  $("#drawer-title").textContent = `${t("fw.build_cfg")} · ${srcId}`;
  $("#drawer-body").innerHTML = `
    <div class="kv" style="grid-template-columns:96px 1fr">
      <span class="k">repo</span><span class="v"><input class="ctl" id="b-repo" placeholder="owner/repo" value="${esc(b.repo || "")}"></span>
      <span class="k">workflow</span><span class="v"><input class="ctl" id="b-wf" placeholder="build-xxx.yml" value="${esc(b.workflow || "")}"></span>
      <span class="k">ref</span><span class="v"><input class="ctl" id="b-ref" value="${esc(b.ref || "main")}"></span>
      <span class="k">inputs</span><span class="v"><textarea class="ctl" id="b-inputs" rows="2" style="width:100%" placeholder='{"config":"..."}'>${esc(JSON.stringify(b.inputs || {}))}</textarea></span>
      <span class="k">last_build</span><span class="v">
        <input class="ctl" id="b-lburl" placeholder="https://raw…/last_build.txt" style="width:100%" value="${esc(lb.url || "")}">
        <input class="ctl" id="b-lbkey" placeholder="KEY（如 x86_Official）" style="width:100%;margin-top:4px" value="${esc(lb.key || "")}"></span>
      <span class="k">done_action</span><span class="v"><select class="ctl" id="b-action">
        <option value="notify"${b.done_action !== "publish" && b.done_action !== "off" ? " selected" : ""}>notify</option>
        <option value="publish"${b.done_action === "publish" ? " selected" : ""}>publish（自动接发布）</option>
        <option value="off"${b.done_action === "off" ? " selected" : ""}>off（仅记录）</option></select>
        <label style="margin-left:10px;font-size:13px"><input type="checkbox" id="b-watch"${b.watch !== false ? " checked" : ""}> watcher</label></span>
      <span class="k">token</span><span class="v"><select class="ctl" id="b-token">
        <option value="">${esc(envTokLabel())}</option>
        ${tokens.map((s) => `<option value="secret:${esc(s.id)}"${b.token_ref === "secret:" + s.id ? " selected" : ""}>${esc(s.label)}</option>`).join("")}
      </select></span>
    </div>
    <div class="toolbar" style="margin-top:16px;justify-content:flex-end">
      <button class="btn" id="b-save">${esc(t("dev.save"))}</button>
      <button class="btn ghost" id="b-cancel">${esc(t("fw.discard"))}</button>
      ${src.build ? `<button class="btn ghost" id="b-clear" style="color:var(--error-color-high)">清除</button>` : ""}
    </div>`;
  $("#b-cancel").onclick = () => { closeDrawer(); renderFirmware(); };
  $("#b-save").onclick = async () => {
    let inputs = {};
    try { inputs = JSON.parse($("#b-inputs").value || "{}"); }
    catch (e) { toast("inputs 非法 JSON"); return; }
    const payload = {
      build: {
        repo: $("#b-repo").value.trim(),
        workflow: $("#b-wf").value.trim(),
        ref: $("#b-ref").value.trim() || "main",
        inputs,
        done_action: $("#b-action").value,
        watch: $("#b-watch").checked,
        token_ref: $("#b-token").value,
      },
    };
    const lbu = $("#b-lburl").value.trim(), lbk = $("#b-lbkey").value.trim();
    if (lbu && lbk) payload.build.last_build = { url: lbu, key: lbk };
    try {
      await api(`/api/firmware/${encodeURIComponent(srcId)}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast("✓");
      await reloadCFG();
      refreshDevices([], true);
      closeDrawer();
      route();
    } catch (e) { toast(t("err.load", { e: e.message })); }
  };
  const clearBtn = $("#b-clear");
  if (clearBtn) {
    clearBtn.onclick = async () => {
      const ok = await confirmModal({ title: "清除 build", body: `<div class="mono">${esc(srcId)}</div>` });
      if (!ok) return;
      try {
        await api(`/api/firmware/${encodeURIComponent(srcId)}`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ build: null }),
        });
        toast("✓");
        refreshDevices([], true);
        closeDrawer();
        route();
      } catch (e) { toast(t("err.load", { e: e.message })); }
    };
  }
}

/* ---------- 外壳 ---------- */
const LANG_ORDER = ["auto", "zh", "en"];
const THEME_ORDER = ["auto", "light", "dark"];
const LANG_ICON = { auto: "\ud83c\udf10", zh: "\u4e2d", en: "EN" };
const THEME_ICON = { auto: `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="8" cy="8" r="6.6" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M8 1.4A6.6 6.6 0 0 0 8 14.6Z" fill="currentColor"/></svg>`, light: "\u2600", dark: "\u263e" };  // 自动 = 半黑半白圆（学 DockerKeeper）
const LANG_NAME = () => ({ auto: t("common.auto"), zh: "\u4e2d\u6587", en: "English" });

function renderChrome() {
  $("#brand-desc").textContent = t("app.title").replace("op-upgrade · ", "");
  const vv = CFG.version || "?";
  // 版本单源 = VERSION 文件（X.Y.Z，构建自动 +0.0.1 满十进位）→ 统一带 v 前缀
  $("#ver-badge").textContent = /^[0-9]/.test(vv) ? "v" + vv : vv;
  $("#btn-refresh").textContent = t("common.refresh");
  // 右上角图标按钮（学 DockerKeeper：单图标点击循环，不用下拉）
  const lb = $("#langBtn"), tb = $("#themeBtn");
  if (lb) { lb.innerHTML = LANG_ICON[CFG.lang] || LANG_ICON.auto;
            lb.title = t("common.language") + ": " + (LANG_NAME()[CFG.lang] || LANG_NAME().auto); }
  if (tb) { tb.innerHTML = THEME_ICON[CFG.theme] || THEME_ICON.auto;
            tb.title = t("common.theme") + ": " + t("common." + (CFG.theme || "auto")); }
}

function markLastCollected() {
  // 顶栏小标：上次采集时刻（页面永远展示“何时的数据”，而非假装实时）
  const f = document.getElementById("lastcol-flag");
  if (!f) return;
  if (STATUS && STATUS.generated_at) {
    f.hidden = false;
    f.textContent = t("st.last", { t: (STATUS.generated_at || "").slice(5, 16).replace("T", " ") });
  } else {
    f.hidden = true;
  }
}

function refreshDevices(ids, withFirmware = false) {
  // 关键时刻只重采“变化的机器”（新增/编辑/删除/导入/刷机 targets），
  // 固件类保存只刷固件区——绝不一个动就全量
  api("/api/status/refresh", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ devices: ids, firmware: withFirmware }),
  }).then((d) => {
    STATUS = d;
    if (["overview", "devices", "firmware"].includes(currentTab())) route();
    else markLastCollected();
  }).catch(() => { /* 采集失败保留旧显示 */ });
}

function refreshStatusNow() {
  // 关键时刻强制重采：添加/编辑设备、导入、保存配置、运行开始/结束（刷机前后）
  // 后台执行不阻塞 UI；完成后回到状态类页面重绘
  api("/api/status?refresh=1").then((d) => {
    STATUS = d;
    if (["overview", "devices", "firmware"].includes(currentTab())) route();
    else markLastCollected();
  }).catch(() => { /* 采集失败保留旧显示 */ });
}

let STATUS_POLL = null;
let STATUS_ES = null;
const PROBING = new Set();   // 单设备定点刷新在途防连点
function startStatusStream() {
  // 状态 SSE 流：先快照再行级补丁——出一台上屏一台（慢/重试/离线不阻塞大局）；
  // 400ms 防抖重绘；EventSource 断线自动重连并以快照补齐
  if (STATUS_ES) return;
  try {
    const es = new EventSource("/api/status/events");
    STATUS_ES = es;
    let timer = null;
    const schedule = () => {
      if (timer) return;
      timer = setTimeout(() => {
        timer = null;
        const tab = currentTab();
        if (tab === "overview" || tab === "devices") route();
      }, 400);
    };
    es.onmessage = (m) => {
      let e;
      try { e = JSON.parse(m.data); } catch (err) { return; }
      if (e.type === "snapshot" || e.type === "done" || e.type === "light") {
        if (e.data) STATUS = e.data;
        schedule();
      } else if (e.type === "row") {
        if (!STATUS || !Array.isArray(STATUS.devices)) return;
        const i = STATUS.devices.findIndex((d) => d.id === e.row.id);
        if (i >= 0) STATUS.devices[i] = e.row; else STATUS.devices.push(e.row);
        if (e.summary) STATUS.summary = e.summary;
        STATUS.collecting = true;
        STATUS.collected = e.collected;
        schedule();
      }
    };
    es.onerror = () => { /* 自动重连；快照补齐 */ };
  } catch (err) { /* 流不可用时保留20s轮询兜底 */ }
}
function startStatusPoll() {
  // 全局轻量轮询：后台重采（run 收尾钩子等）完成后，任何页面 ≤20s 自动感知——
  // 只比对 generated_at（服务端本地缓存读，零设备探测）
  if (STATUS_POLL) return;
  STATUS_POLL = setInterval(async () => {
    if (document.hidden) return;
    try {
      const fresh = await api("/api/status");
      if (fresh && STATUS && (fresh.generated_at !== STATUS.generated_at
            || fresh.expected_at !== STATUS.expected_at)) {
        STATUS = fresh;
        const tab = currentTab();
        if (tab === "overview" || tab === "devices") await route();
      } else if (fresh && !STATUS) {
        STATUS = fresh;
      }
    } catch (e) { /* 轮询失败静默 */ }
  }, 20000);
}

async function route() {
  const tab = currentTab();
  if (tab !== "runs") leaveRunView();
  renderTabs(tab);
  if (tab === "overview") await renderOverview();
  else if (tab === "devices") await renderDevices();
  else if (tab === "firmware") await renderFirmware();
  else if (tab === "runs") await renderRuns();
  else if (tab === "settings") await renderSettings();
  markLastCollected();
}

async function reloadCFG() {
  // 配置态( CFG )与探测态( STATUS )是两份数据：一切写配置的动作后必须重载 CFG，
  // 否则新建/修改项仅在当前页面生命周期内不可见（F5 才补上），表现为“编辑空、刷新才显示”
  try { CFG = await api("/api/config"); } catch (e) { /* 保旧值，不阻断 */ }
}

async function boot() {
  try {
    CFG = await api("/api/config");
    STR = (await api(`/api/i18n?lang=${CFG.lang}`)).strings;
    LANG = (await api(`/api/i18n?lang=${CFG.lang}`)).lang;
    applyTheme(CFG.theme);
    renderChrome();
    $("#btn-refresh").onclick = async () => {
      const b = $("#btn-refresh");
      b.disabled = true; b.textContent = t("common.refreshing");
      try { STATUS = await api("/api/status?refresh=1"); await route(); }
      catch (e) { toast(t("err.load", { e: e.message })); }
      b.disabled = false; b.textContent = t("common.refresh");
    };
    $("#langBtn").onclick = () => {
      const cur = CFG.lang || "auto";
      saveSettings({ lang: LANG_ORDER[(Math.max(0, LANG_ORDER.indexOf(cur)) + 1) % LANG_ORDER.length] });
    };
    $("#themeBtn").onclick = () => {
      const cur = CFG.theme || "auto";
      saveSettings({ theme: THEME_ORDER[(Math.max(0, THEME_ORDER.indexOf(cur)) + 1) % THEME_ORDER.length] });
    };
    $("#drawer-close").onclick = closeDrawer;
    $("#drawer-mask").onclick = closeDrawer;
    window.addEventListener("hashchange", route);
    await route();
  } catch (e) {
    $("#main").innerHTML = `<div class="empty">${esc(t("err.load", { e: e.message }))}</div>`;
  }
}

boot();
