// 插件页面前端。所有请求都走 AstrBot 注入的 bridge，
// endpoint 用插件内相对路径，会被转发到 /api/plug/astrbot_plugin_quote_tag/<endpoint>。

const bridge = window.AstrBotPluginPage;
if (!bridge || typeof bridge.apiGet !== "function") {
  // AstrBot 没有注入通信桥。以前这里是 undefined，第一次 bridge.ready() 直接抛异常，
  // 页面白屏、控制台一句 TypeError，完全看不出发生了什么。
  document.addEventListener("DOMContentLoaded", () => {
    document.body.innerHTML =
      '<div style="padding:24px;font:14px/1.8 system-ui;color:#333">' +
      '<b>连不上插件接口</b><br>页面的通信桥没有初始化。<br><br>' +
      '<span style="opacity:.7">先看 AstrBot 启动日志里有没有「WebUI 控制台已就绪」这一行。' +
      '没有的话说明当前 AstrBot 版本不支持插件页面，标签配置仍然可以在插件配置面板里改。</span></div>';
  });
  throw new Error("AstrBotPluginPage 未初始化");
}

const TAG_META = {
  quote: {
    name: "引用回复", syntax: "〔引用:3〕", color: "--tag-quote",
    desc: "回复挂在第 3 条消息上，就是 QQ 里那种带原文的引用。整条回复最多一个，且必须写在第一行。",
  },
  sticker: {
    name: "表情包", syntax: "〔表情包:无语〕", color: "--tag-sticker",
    desc: "从下面的表情包库里发一张。名字要在清单里，写别的会被丢掉。",
  },
  face: {
    name: "QQ 小表情", syntax: "〔表情:笑哭〕", color: "--tag-face",
    desc: "在句子里插一个小表情。默认原地换成 emoji 字符，位置不会跑。",
  },
  at: {
    name: "艾特", syntax: "〔艾特:3〕", color: "--tag-at",
    desc: "@ 第 3 条消息的发送者，@ 会被放在正文最前面。",
    warn: "群里容易变成刷屏，开之前想清楚。",
  },
  react: {
    name: "贴表情回应", syntax: "〔贴:3:赞〕", color: "--tag-react",
    desc: "给第 3 条消息贴一个表情回应，不占聊天气泡，很适合当轻量捧场。",
    warn: "只有 QQ 个人号（aiocqhttp）、且协议端支持 set_msg_emoji_like 时才有效。",
  },
  poke: {
    name: "戳一戳", syntax: "〔戳:3〕", color: "--tag-poke",
    desc: "戳一戳第 3 条消息的发送者。",
    warn: "仅 QQ 个人号有效。各协议端动作名不统一，插件会依次尝试 group_poke / send_poke / friend_poke。",
  },
  dice: {
    name: "骰子", syntax: "〔骰子:2d6〕", color: "--tag-dice",
    desc: "掷骰子。会发出 QQ 原生骰子动画，动画点数与播报一致。表达式支持 2d6、d20、20 等格式。AI 只在用户想掷骰子时才用。",
  },
  rps: {
    name: "猜拳", syntax: "〔猜拳〕", color: "--tag-rps",
    desc: "和用户玩石头剪刀布。写 〔猜拳〕 会弹出 QQ 原生猜拳按钮，用户点按钮后插件自动判定；用户打字出拳时用 〔猜拳:石头〕 回应。",
  },
};

const TAG_ORDER = ["quote", "sticker", "face", "at", "react", "poke", "dice", "rps"];

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

let state = { config: {}, stats: {} };
let stickers = [];
let saveTimer = null;
let pendingPatch = {};

// ---------------------------------------------------------------- 请求

function unwrap(r) {
  // 面板转发层有可能包一层 {status, data}，两种都兜住
  if (r && typeof r === "object" && "data" in r && "status" in r) return r.data;
  return r;
}

async function get(endpoint, params) {
  return unwrap(await bridge.apiGet(endpoint, params));
}

async function post(endpoint, body) {
  return unwrap(await bridge.apiPost(endpoint, body));
}

let toastTimer = null;
function toast(msg, isErr) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("is-err", !!isErr);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, isErr ? 4200 : 1800);
}

function fail(what, e) {
  const msg = (e && (e.message || e.error)) || String(e || "未知错误");
  toast(`${what}：${msg}`, true);
  console.error(what, e);
}

// ---------------------------------------------------------------- 配置读写

function coerce(el) {
  if (el.type === "checkbox") return el.checked;
  if (el.type === "number") return Number(el.value);
  return el.value;
}

function queueSave(key, value) {
  pendingPatch[key] = value;
  state.config[key] = value;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(flushSave, 400);
}

async function flushSave() {
  const patch = pendingPatch;
  pendingPatch = {};
  if (!Object.keys(patch).length) return;
  try {
    const r = await post("config/save", { config: patch });
    if (r && r.ok === false) throw new Error(r.error || "保存失败");
    if (r && r.rejected && r.rejected.length) {
      toast(`这些项没保存：${r.rejected.join("、")}`, true);
    } else {
      toast("已保存");
    }
    if (r && r.applied) Object.assign(state.config, r.applied);
    await refreshPrompt();
  } catch (e) {
    fail("保存配置", e);
  }
}

function bindFields(root = document) {
  $$("[data-cfg]", root).forEach((el) => {
    const key = el.dataset.cfg;
    const v = state.config[key];
    if (el.type === "checkbox") el.checked = !!v;
    else if (v !== undefined && v !== null) el.value = v;

    const immediate = el.type === "checkbox" || el.tagName === "SELECT";
    el.addEventListener(immediate ? "change" : "input", () => {
      queueSave(key, coerce(el));
      if (key === "sticker_send_mode" || key === "sticker_list_style") renderStickers();
    });
  });
}

// ---------------------------------------------------------------- 标签卡片

function renderTagCards() {
  const box = $("#tag-cards");
  box.innerHTML = "";
  TAG_ORDER.forEach((key) => {
    const meta = TAG_META[key];
    const on = !!state.config[`enable_tag_${key}`];
    const card = document.createElement("div");
    card.className = "tag-card" + (on ? "" : " is-off");
    card.style.setProperty("--card-color", `var(${meta.color})`);
    card.innerHTML = `
      <div class="tag-card-name">${meta.name}</div>
      <label class="switch">
        <input type="checkbox" ${on ? "checked" : ""} aria-label="启用${meta.name}" />
        <span class="switch-track"><span class="switch-knob"></span></span>
      </label>
      <div class="tag-syntax">${meta.syntax}</div>
      <p class="tag-card-desc">${meta.desc}</p>
      ${meta.warn ? `<p class="tag-card-warn">${meta.warn}</p>` : ""}
    `;
    $("input", card).addEventListener("change", (ev) => {
      const val = ev.target.checked;
      card.classList.toggle("is-off", !val);
      queueSave(`enable_tag_${key}`, val);
      renderRuleFields();
    });
    box.appendChild(card);
  });
}

function renderRuleFields() {
  const box = $("#rule-fields");
  box.innerHTML = "";
  const pbox = $("#rule-private-box");
  if (pbox) pbox.hidden = !state.config["enable_tag_quote"];
  TAG_ORDER.forEach((key) => {
    if (!state.config[`enable_tag_${key}`]) return;
    const meta = TAG_META[key];
    const label = document.createElement("label");
    label.className = "field";
    label.innerHTML = `
      <span>规则文案 · ${meta.name}</span>
      <textarea rows="2" data-cfg="rule_${key}"></textarea>
      <em>只影响提示词措辞，识别用的正则是内置的，中英文写法都已兼容。</em>
    `;
    box.appendChild(label);
  });
  if (!box.children.length) {
    box.innerHTML = `<p class="empty">所有标签都关掉了，没有规则文案可改。</p>`;
  }
  bindFields(box);
}

// ---------------------------------------------------------------- 提示词预览

async function refreshPrompt() {
  try {
    const r = await get("prompt/preview");
    const text = (r && r.rule_prompt) || "";
    $("#prompt-preview").textContent = text || "（所有标签都关掉了，这一轮不会注入任何东西。）";
    const n = text.length;
    $("#prompt-len").textContent = n
      ? `${n} 个字符，粗略估 ${Math.ceil(n / 1.6)} token 左右，每轮请求都会带上。`
      : "";
  } catch (e) {
    fail("读取提示词预览", e);
  }
}

// ---------------------------------------------------------------- 表情包

async function loadStickers() {
  try {
    const r = await get("stickers");
    stickers = (r && r.stickers) || [];
    if (r && r.dir) $("#sticker-dir").textContent = r.dir;
    renderStickers();
    loadDuplicates();
  } catch (e) {
    fail("读取表情包库", e);
  }
}

// ---------------------------------------------------------------- 智能去重

let dupGroups = [];
let dupPicks = {};

async function loadDuplicates() {
  try {
    const r = await get("stickers/duplicates");
    dupGroups = (r && r.groups) || [];
    dupPicks = {};
    renderDuplicates();
  } catch (e) {
    // 后端不支持这个接口(旧版)时静默隐藏，不影响其他功能
    $("#dup-box").hidden = true;
  }
}

function renderDuplicates() {
  const box = $("#dup-box");
  const list = $("#dup-list");
  list.innerHTML = "";
  if (!dupGroups.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const total = dupGroups.reduce((n, g) => n + g.items.length, 0);
  const dupCount = total - dupGroups.length;
  $("#dup-summary").textContent = `发现 ${dupGroups.length} 组重复，共 ${dupCount} 张多余图片`;

  dupGroups.forEach((g, gi) => {
    const row = document.createElement("div");
    row.className = "dup-group";
    row.innerHTML = `<div class="dup-group-title">第 ${gi + 1} 组 · ${g.items.length} 份相同内容</div>`;
    const items = document.createElement("div");
    items.className = "dup-items";
    g.items.forEach((it, ii) => {
      const item = document.createElement("label");
      item.className = "dup-item";
      const checked = ii === 0 ? "checked" : "";
      item.innerHTML = `
        <input type="radio" name="dup-${gi}" value="${escapeAttr(it.name)}" ${checked} />
        <span class="dup-thumb">加载中…</span>
        <span class="dup-meta">
          <b>${escapeHtml(it.name)}</b>
          <small>用过 ${it.uses} 次${it.enabled ? "" : " · 已停用"}</small>
        </span>
      `;
      if (!it.missing) loadThumb(it.name, $(".dup-thumb", item));
      item.querySelector("input").addEventListener("change", () => {
        dupPicks[gi] = it.name;
        updateDupApply();
      });
      items.appendChild(item);
    });
    row.appendChild(items);
    list.appendChild(row);
    dupPicks[gi] = g.items[0].name;
  });
  updateDupApply();
}

function updateDupApply() {
  const btn = $("#dup-apply");
  const picks = Object.values(dupPicks);
  if (!picks.length) { btn.hidden = true; return; }
  btn.hidden = false;
  btn.textContent = `删除其余，完成去重（保留 ${picks.length} 张）`;
}

async function resolveDuplicates() {
  const tasks = [];
  dupGroups.forEach((g, gi) => {
    const keep = dupPicks[gi];
    const remove = g.items.map((it) => it.name).filter((n) => n !== keep);
    if (keep && remove.length) tasks.push({ keep, remove });
  });
  if (!tasks.length) { toast("没有需要处理的重复项"); return; }
  let removedTotal = 0;
  try {
    for (const t of tasks) {
      const r = await post("stickers/duplicates/resolve", t);
      if (r && r.ok === false) throw new Error(r.error);
      removedTotal += (r && r.removed_count) || 0;
      if (r && r.stickers) stickers = r.stickers;
    }
    toast(`去重完成，删除了 ${removedTotal} 张重复图片`);
    thumbCache.clear();
    dupGroups = [];
    renderStickers();
    renderDuplicates();
    refreshPrompt();
  } catch (e) {
    fail("去重", e);
  }
}

function renderStickers() {
  const grid = $("#sticker-grid");
  grid.innerHTML = "";
  $("#sticker-empty").hidden = stickers.length > 0;
  stickers.forEach((s) => grid.appendChild(stickerCard(s)));
  $("#stat-stickers").textContent = stickers.filter((s) => s.enabled && !s.missing).length;
}

function stickerCard(s) {
  const el = document.createElement("div");
  el.className = "sticker" + (s.enabled ? "" : " is-off") + (s.missing ? " is-missing" : "");
  el.innerHTML = `
    <div class="sticker-thumb">${s.missing ? "文件不见了" : "加载中…"}</div>
    <div class="sticker-body">
      <input class="sticker-name" value="${escapeAttr(s.name)}" aria-label="名字" />
      <input class="sticker-line" data-k="aliases" value="${escapeAttr((s.aliases || []).join("、"))}"
             placeholder="别名，逗号分隔" aria-label="别名" />
      <input class="sticker-line" data-k="desc" value="${escapeAttr(s.desc || "")}"
             placeholder="什么场合发这张" aria-label="描述" />
      <input class="sticker-line" data-k="emotion" value="${escapeAttr(s.emotion || "")}"
             placeholder="情绪/表达，如 装可怜" aria-label="情绪/表达" />
      <select class="sticker-line" data-k="scope" aria-label="使用范围">
        <option value="owner" ${(s.scope || "owner") === "owner" ? "selected" : ""}>只给主人</option>
        <option value="private" ${s.scope === "private" ? "selected" : ""}>所有私聊</option>
        <option value="group" ${s.scope === "group" ? "selected" : ""}>群聊</option>
        <option value="all" ${s.scope === "all" ? "selected" : ""}>所有场景</option>
      </select>
    </div>
    <div class="sticker-foot">
      <label class="switch" title="启用">
        <input type="checkbox" ${s.enabled ? "checked" : ""} aria-label="启用${escapeAttr(s.name)}" />
        <span class="switch-track"><span class="switch-knob"></span></span>
      </label>
      <span>用过 ${s.uses} 次</span>
      <button class="btn btn-quiet btn-danger" type="button">删除</button>
    </div>
  `;

  if (!s.missing) loadThumb(s.name, $(".sticker-thumb", el));

  const nameInput = $(".sticker-name", el);
  nameInput.addEventListener("change", async () => {
    const next = nameInput.value.trim();
    if (!next || next === s.name) { nameInput.value = s.name; return; }
    await updateSticker(s, { name: next }, () => { nameInput.value = s.name; });
  });

  $$(".sticker-line", el).forEach((input) => {
    input.addEventListener("change", () => {
      const k = input.dataset.k;
      updateSticker(s, { [k]: input.value });
    });
  });

  $(".sticker-foot input", el).addEventListener("change", (ev) => {
    el.classList.toggle("is-off", !ev.target.checked);
    updateSticker(s, { enabled: ev.target.checked });
  });

  $(".btn-danger", el).addEventListener("click", async () => {
    if (!confirm(`删除「${s.name}」？图片文件也会一起删掉。`)) return;
    try {
      await post("stickers/delete", { name: s.name, remove_file: true });
      stickers = stickers.filter((x) => x.name !== s.name);
      renderStickers();
      toast("已删除");
      refreshPrompt();
    } catch (e) {
      fail("删除表情包", e);
    }
  });

  return el;
}

async function updateSticker(s, patch, onFail) {
  try {
    const r = await post("stickers/update", Object.assign({ name: s.name }, patch));
    if (r && r.ok === false) throw new Error(r.error);
    if (patch.name && r && r.name) s.name = r.name;
    if ("aliases" in patch) {
      s.aliases = String(patch.aliases).split(/[,，\s、]+/).filter(Boolean);
    }
    if ("desc" in patch) s.desc = patch.desc;
    if ("emotion" in patch) s.emotion = patch.emotion;
    if ("scope" in patch) s.scope = patch.scope;
    if ("enabled" in patch) s.enabled = patch.enabled;
    toast("已保存");
    renderStickers();
    refreshPrompt();
  } catch (e) {
    if (onFail) onFail();
    fail("保存表情包", e);
  }
}

const thumbCache = new Map();
async function loadThumb(name, box) {
  if (thumbCache.has(name)) {
    box.innerHTML = `<img src="${thumbCache.get(name)}" alt="${escapeAttr(name)}" />`;
    return;
  }
  try {
    const r = await get("stickers/thumb", { name });
    const url = r && r.data_url;
    if (!url) throw new Error("没有预览");
    thumbCache.set(name, url);
    box.innerHTML = `<img src="${url}" alt="${escapeAttr(name)}" />`;
  } catch (e) {
    box.textContent = "没有预览";
  }
}

async function uploadFiles(files) {
  let ok = 0;
  for (const f of files) {
    try {
      const r = await bridge.upload("stickers/upload", f);
      const d = unwrap(r);
      if (d && d.ok === false) throw new Error(d.error);
      ok += (d && d.added ? d.added.length : 1);
    } catch (e) {
      fail(`上传 ${f.name}`, e);
    }
  }
  if (ok) {
    toast(`收录了 ${ok} 张。记得给它们起个好名字和描述。`);
    thumbCache.clear();
    await loadStickers();
    await refreshPrompt();
  }
}

// ---------------------------------------------------------------- 排查

function chip(text, color) {
  const style = color ? ` style="--chip: var(${color})"` : "";
  return `<span class="chip"${style}>${text}</span>`;
}

function resultHtml(res, raw) {
  const chips = [];
  if (res.reply_id) chips.push(chip(`引用 → ${res.reply_id}`, "--tag-quote"));
  (res.stickers || []).forEach((s) => chips.push(chip(`表情包 → ${s.name}`, "--tag-sticker")));
  (res.faces || []).forEach((f) => chips.push(chip(`表情 → ${f.name}`, "--tag-face")));
  (res.ats || []).forEach((a) => chips.push(chip(`@ → ${a}`, "--tag-at")));
  (res.reactions || []).forEach((r) => chips.push(chip(`贴 ${r.name} → ${r.message_id}`, "--tag-react")));
  (res.pokes || []).forEach((p) => chips.push(chip(`戳 → ${p}`, "--tag-poke")));
  (res.misses || []).forEach((m) => {
    chips.push(`<span class="chip chip-miss">${escapeHtml(m.raw)}：${escapeHtml(m.reason)}</span>`);
  });

  const clean = res.text || "";
  return `
    ${raw === undefined ? "" : `
    <div class="result-line"><b>模型写的</b>
      <div class="result-text">${escapeHtml(raw)}</div></div>`}
    <div class="result-line"><b>发出去的</b>
      <div class="result-text${clean ? "" : " is-empty"}">${clean ? escapeHtml(clean) : "（只有标签，没有正文）"}</div></div>
    ${chips.length ? `<div class="chips">${chips.join("")}</div>`
      : `<p class="pane-note">没认出任何标签。</p>`}
  `;
}

async function runPlayground() {
  const text = $("#play-input").value;
  if (!text.trim()) { toast("先写点东西", true); return; }
  try {
    const r = await post("parse/test", { text, umo: $("#play-session").value || null });
    if (r && r.ok === false) throw new Error(r.error);
    const out = $("#play-out");
    out.hidden = false;
    out.innerHTML = resultHtml(r.result) +
      (r.simulated ? `<p class="pane-note">用的是假序号 1–15，只验证标签写法。选一个会话可以用真实消息。</p>` : "");
  } catch (e) {
    fail("试解析", e);
  }
}

async function loadLogs() {
  try {
    const r = await get("logs");
    const logs = (r && r.logs) || [];
    const box = $("#log-list");
    box.innerHTML = "";
    $("#log-empty").hidden = logs.length > 0;
    logs.forEach((it) => {
      const el = document.createElement("div");
      el.className = "log";
      el.innerHTML = `
        <div class="log-head">
          <span>${new Date(it.ts * 1000).toLocaleString()}</span>
          <span class="log-umo">${escapeHtml(it.umo || "")}</span>
        </div>
        ${resultHtml(it.result || {}, it.raw || "")}
      `;
      box.appendChild(el);
    });
    if (r && r.stats) applyStats(r.stats);
  } catch (e) {
    fail("读取解析记录", e);
  }
}

async function loadSessions() {
  try {
    const r = await get("buffers");
    const sel = $("#play-session");
    const cur = sel.value;
    sel.innerHTML = `<option value="">用假序号</option>`;
    ((r && r.buffers) || []).forEach((b) => {
      const o = document.createElement("option");
      o.value = b.umo;
      o.textContent = `${b.umo}（${b.count} 条）`;
      sel.appendChild(o);
    });
    sel.value = cur;
  } catch (e) {
    // 没有会话不算错误，静默即可
  }
}

// ---------------------------------------------------------------- 工具

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}
const escapeAttr = escapeHtml;

function applyStats(stats) {
  $("#stat-parsed").textContent = stats.parsed ?? 0;
  $("#stat-miss").textContent = stats.miss ?? 0;
}

function setupTabs() {
  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      $$(".tab").forEach((t) => t.classList.toggle("is-active", t === tab));
      $$(".panel").forEach((p) => {
        p.classList.toggle("is-active", p.dataset.panel === tab.dataset.tab);
      });
      if (tab.dataset.tab === "prompt") refreshPrompt();
      if (tab.dataset.tab === "debug") { loadLogs(); loadSessions(); }
      if (tab.dataset.tab === "stickers") loadStickers();
    });
  });
}

// ---------------------------------------------------------------- 启动

async function boot() {
  await bridge.ready();
  document.documentElement.lang = bridge.getLocale ? bridge.getLocale() : "zh-CN";

  const r = await get("state");
  state.config = (r && r.config) || {};
  applyStats((r && r.stats) || {});
  $("#stat-sessions").textContent = (r && r.sessions) ?? 0;
  if (r && r.sticker_dir) $("#sticker-dir").textContent = r.sticker_dir;

  const master = $("#master");
  master.checked = !!state.config.enable_plugin;
  master.addEventListener("change", () => queueSave("enable_plugin", master.checked));

  bindFields();
  renderTagCards();
  renderRuleFields();
  setupTabs();
  await Promise.all([loadStickers(), refreshPrompt()]);

  $("#upload").addEventListener("change", (ev) => {
    const files = Array.from(ev.target.files || []);
    ev.target.value = "";
    if (files.length) uploadFiles(files);
  });
  $("#rescan").addEventListener("click", async () => {
    try {
      const res = await post("stickers/sync", {});
      stickers = (res && res.stickers) || stickers;
      renderStickers();
      loadDuplicates();
      toast(`扫描完成：新增 ${res.added || 0} 个，文件缺失 ${res.missing || 0} 个`);
      refreshPrompt();
    } catch (e) {
      fail("扫描目录", e);
    }
  });
  $("#curate").addEventListener("click", async () => {
    const keep = Math.max(1, parseInt($("#curate-keep").value || "50", 10));
    if (!confirm(`按情绪分组保留约 ${keep} 个，其余只禁用、不删除图片。继续？`)) return;
    try {
      const res = await post("stickers/curate", { keep });
      stickers = (res && res.stickers) || stickers;
      renderStickers();
      toast(`已保留 ${res.kept || 0} 个，禁用 ${res.disabled || 0} 个`);
      refreshPrompt();
    } catch (e) {
      fail("按推荐保留", e);
    }
  });
  $("#dup-apply").addEventListener("click", resolveDuplicates);
  $("#play-run").addEventListener("click", runPlayground);
  $("#play-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) runPlayground();
  });
  $("#refresh-logs").addEventListener("click", loadLogs);

  if (bridge.onContext) bridge.onContext(() => refreshPrompt());

  $("#boot").hidden = true;
  $("#app").hidden = false;
}

boot().catch((e) => {
  $("#boot").textContent = "连不上插件后端：" + ((e && e.message) || e) +
    "。确认插件已启用，然后重载插件再刷新这个页面。";
});