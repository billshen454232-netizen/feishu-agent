"""Operations sandbox, capability directory and draft editor for the FastAPI admin."""

OPS_CONFIG_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>运维配置</title>
<style>
  :root {
    --paper: #f3f5f7; --panel: #fff; --ink: #1f2a36; --ink-2: #4b5866; --line: #dfe4e9;
    --accent: #2f5d8a; --accent-soft: #e8eff6; --bad: #b8322a; --warn-soft: #fff4e5; --radius: 6px;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; background: var(--paper); color: var(--ink);
    font: 14px/1.6 "PingFang SC", "Microsoft YaHei", "Hiragino Sans GB", "Noto Sans CJK SC", system-ui, sans-serif; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 0 28px; }
  header { background: var(--panel); border-bottom: 1px solid var(--line); }
  header .wrap { padding-top: 18px; padding-bottom: 16px; }
  .top, .actions { display: flex; gap: 8px 12px; align-items: center; flex-wrap: wrap; }
  h1 { margin: 0; font-size: 20px; }
  h2 { margin: 0 0 8px; font-size: 16px; }
  h3 { margin: 0 0 8px; font-size: 14px; }
  .back, button { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 4px 10px; font: inherit; color: var(--accent); text-decoration: none; }
  button { cursor: pointer; }
  button:disabled { cursor: default; opacity: .65; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.remove { color: var(--bad); justify-self: start; }
  .banner { margin: 12px 0 0; padding: 8px 12px; background: var(--warn-soft); border: 1px solid #f3d6a8;
    border-radius: var(--radius); }
  main { padding: 18px 0 48px; }
  fieldset { margin: 0; padding: 0; border: 0; min-width: 0; }
  .panel, .item { padding: 12px 16px; margin: 12px 0; background: var(--panel);
    border: 1px solid var(--line); border-radius: var(--radius); min-width: 0; }
  .item { margin: 8px 0; }
  summary { font-weight: 600; cursor: pointer; overflow-wrap: anywhere; }
  .hint { margin: 4px 0 8px; color: var(--ink-2); font-size: 13px; }
  .state { margin: 8px 0 0; color: var(--ink-2); white-space: pre-wrap; overflow-wrap: anywhere; }
  .state.error { color: var(--bad); }
  .grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 12px; }
  .wide { grid-column: 1 / -1; }
  label { display: block; margin: 6px 0; }
  label > span { display: block; margin-bottom: 3px; font-weight: 600; }
  input, textarea { display: block; width: 100%; padding: 6px 8px; border: 1px solid var(--line);
    border-radius: var(--radius); background: var(--panel); color: var(--ink); font: inherit; }
  input[readonly], textarea[readonly] { background: #fafbfc; }
  textarea { resize: vertical; }
  pre, .mono { font: 13px/1.5 ui-monospace, "Cascadia Mono", Consolas, monospace; }
  pre { margin: 8px 0 0; padding: 8px 12px; max-height: 26rem; overflow: auto; white-space: pre-wrap;
    overflow-wrap: anywhere; background: var(--accent-soft); border-radius: var(--radius); }
  #history { padding-left: 22px; }
  #history li { margin: 8px 0; overflow-wrap: anywhere; }
  #history button { margin-left: 8px; }
  .workspace { display: grid; gap: 18px; }
  .workspace > .panel { margin: 0; padding: 20px 24px; }
  .workspace > .panel > h2, .advanced > summary { font-size: 18px; }
  .sandbox { border-top: 3px solid var(--accent); }
  .sandbox textarea { min-height: 82px; }
  .sandbox-form { margin-top: 12px; }
  .sandbox-submit { padding: 8px 16px; font-weight: 600; }
  .examples { margin-top: 12px; }
  .examples button { border-radius: 999px; }
  .sim-result { border-top: 1px solid var(--line); margin-top: 16px; padding-top: 16px; }
  .sim-summary { margin: 8px 0; overflow-wrap: anywhere; }
  .checks { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; list-style: none; padding: 0; }
  .checks li { padding: 8px 10px; border: 1px solid var(--line); border-radius: var(--radius); }
  .checks .pass { border-top: 3px solid #40836b; }
  .checks .fail { border-top: 3px solid var(--bad); }
  .checks .skip { border-top: 3px solid #a3adb7; }
  .checks .hint { margin: 3px 0 0; }
  .badge, .token { display: inline-block; padding: 2px 8px; border-radius: var(--radius); font-size: 12px; overflow-wrap: anywhere; }
  .badge { background: #eef2f5; color: #394b5e; }
  .badge.read, .badge.operation { background: #e5f4ec; color: #225b45; }
  .badge.write, .badge.clarify { background: var(--warn-soft); color: #814735; }
  .badge.reject, .badge.error { background: #fbeae8; color: #8c2922; }
  .tokens { display: flex; flex-wrap: wrap; gap: 5px; margin: 6px 0 0; }
  .token { background: #eff2f5; color: #334255; }
  .token.variable { background: var(--accent-soft); color: #234f7a; font-weight: 600; }
  .command { margin: 6px 0; padding: 8px 10px; background: #f3f5f7; border-radius: var(--radius); overflow-wrap: anywhere; }
  .cap-filters { display: flex; align-items: end; flex-wrap: wrap; gap: 6px 12px; margin-top: 8px; }
  .cap-filters label { margin: 0; }
  .cap-search { flex: 1 1 16rem; }
  select { min-height: 36px; background: var(--panel); color: var(--ink); border: 1px solid var(--line);
    border-radius: var(--radius); padding: 5px 8px; font: inherit; }
  .cap-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .cap-card { display: flex; flex-direction: column; align-items: flex-start; min-width: 0;
    border: 1px solid var(--line); border-radius: var(--radius); padding: 12px; overflow-wrap: anywhere; }
  .cap-card h3, .cap-card p { margin: 0; }
  .cap-card .actions { margin: 4px 0 8px; }
  .cap-card ul { margin: 2px 0 6px; padding-left: 20px; }
  .cap-card .tokens { margin: 5px 0 10px; }
  .cap-card button { margin-top: auto; }
  .cap-examples { color: var(--ink-2); padding-top: 8px; }
  .cap-section { margin-top: 14px; }
  .diagnostics { margin-top: 12px; }
  .advanced[open] > summary { margin-bottom: 12px; }
  @media (max-width: 740px) { .checks { grid-template-columns: repeat(auto-fit, minmax(125px, 1fr)); } }
  @media (max-width: 650px) {
    .wrap { padding-right: 12px; padding-left: 12px; }
    .grid, .cap-grid { grid-template-columns: 1fr; }
    .workspace > .panel { padding: 14px; }
  }
  .server-tools { display: grid; grid-template-columns: 1fr 1fr 2fr 1.5fr auto; align-items: end; gap: 10px; }
  .server-tools label { min-width: 0; margin: 0; }
  .server-tools select, .server-tools input, .server-tools button { width: 100%; min-height: 38px; }
  .server-table { max-height: 194px; overflow: auto; margin: 8px 0; border-block: 1px solid var(--line); }
  .server-row { display: grid; grid-template-columns: 175px 1fr; gap: 10px; align-items: baseline; padding: 5px 0; }
  .server-row + .server-row { border-top: 1px solid var(--line); }
  .server-row button { padding: 1px 6px; font-size: 13px; font-variant-numeric: tabular-nums; }
  .server-row button:hover { color: var(--bad); border-color: currentColor; }
  .server-row > div { display: flex; flex-wrap: wrap; gap: 4px; }
  .server-row strong, #server-history, #worker-sync { overflow-wrap: anywhere; }
  #server-filter { max-width: 300px; }
  #server-history .actions { padding: 6px 0; border-bottom: 1px solid var(--line); }
  #server-history span { flex: 1; }
  @media (max-width: 850px) {
    .server-tools { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .server-tools .actions { grid-column: 1 / -1; }
    .server-row { grid-template-columns: 1fr; gap: 4px; }
  }
</style>
</head>
<body>
<header><div class="wrap">
  <div class="top"><h1>运维配置</h1><a class="back" href="/">审批台</a><a class="back" href="/routes">执行路线</a></div>
</div></header>
<main><div class="wrap workspace">
  <section class="panel" aria-labelledby="servers-title">
    <div class="actions"><h2 id="servers-title">服务器快速管理（免重启热更）</h2>
      <strong id="server-version"></strong><button id="server-refresh" type="button">刷新状态</button></div>
    <p class="hint" id="worker-sync">正在读取 Worker 同步状态…</p>
    <fieldset id="server-controls" disabled>
      <form id="server-form" class="server-tools">
        <label><span>区域</span><select id="server-region" required></select></label>
        <label><span>环境</span><select id="server-env" required></select></label>
        <label><span>服号</span><input id="server-ids" required placeholder="逗号或空格分隔多个服号"></label>
        <label><span>备注（可选）</span><input id="server-reason" maxlength="200" placeholder="请勿填写敏感信息"></label>
        <div class="actions"><button class="primary" type="submit" value="add">校验并发布生效</button></div>
      </form>
      <p class="state" id="server-status" role="status"></p>
      <div class="actions"><input type="search" id="server-filter" aria-label="筛选服号" placeholder="搜索区域、环境或服号">
        <button type="submit" form="server-form" value="remove" class="remove">删除输入的服号</button>
        <span class="hint">点击下方服号可单独删除，确认后生效。</span></div>
      <div class="server-table" id="server-list"></div>
      <details><summary>最近发布历史与回滚</summary><div id="server-history"></div></details>
    </fieldset>
  </section>
  <section class="panel sandbox" id="sandbox" aria-labelledby="sandbox-title">
    <h2 id="sandbox-title">在线试跑沙箱<span class="hint">（仅模拟解析，绝不执行）</span></h2>
    <p class="hint" id="sim-help">使用当前生效配置。请按和机器人对话的方式输入需求，勿填写凭据或其他敏感信息。</p>
    <form id="sim-form" class="sandbox-form">
      <label for="sim-text"><span>运维需求</span></label>
      <textarea id="sim-text" rows="3" required aria-describedby="sim-help" placeholder="例如：查询 6001 服基础信息"></textarea>
      <div class="actions examples" id="sim-examples" aria-label="快捷示例"></div>
      <div class="actions examples">
        <button type="submit" class="primary sandbox-submit" id="sim-submit" disabled>模拟解析（不执行）</button>
        <span id="sim-status" class="state" role="status">正在读取试跑状态…</span>
      </div>
    </form>
    <div class="sim-result" id="sim-result" hidden></div>
  </section>
  <section class="panel" aria-labelledby="cap-title">
    <h2 id="cap-title">人话能力目录</h2>
    <div class="cap-filters">
      <label class="cap-search"><span>搜索能力</span><input type="search" id="cap-search" placeholder="中文名、触发示例、脚本名或合同名"></label>
      <label><span>风险</span><select id="cap-risk"><option value="">全部</option><option value="read">只读</option><option value="write">写操作需确认</option></select></label>
    </div>
    <p id="cap-count" class="hint" role="status">正在读取线上能力目录…</p>
    <div id="cap-list"></div>
  </section>
  <details class="panel advanced" id="advanced-config">
  <summary>开发者高级配置与草稿（仅供维护）</summary>
  <p class="banner"><strong>仅保存本地草稿，不影响线上。</strong> 草稿区支持预览、保存和载入历史版本，不会发布配置、执行脚本或修改服务器。</p>
  <p id="status" class="state" role="status" aria-atomic="true">正在读取运维配置…</p>
  <fieldset id="controls" aria-label="运维配置工作区">
    <div class="actions"><p id="revision" hidden></p><button type="button" id="reload">重新读取草稿</button></div>
    <div id="content" hidden>
      <details class="panel"><summary>查看基准配置（只读）</summary><pre id="baseline" tabindex="0"></pre></details>
      <section class="panel" aria-labelledby="environment-title">
        <h2 id="environment-title">区域、环境与服号</h2>
        <p class="hint">服号可用换行、空格或逗号分隔。修改区域或环境标识时，请在高级 JSON 中核对分组、别名及 GVG 引用。</p>
        <div class="actions"><button type="button" id="environment-mode" aria-controls="environment-form environment-raw">查看高级 JSON</button></div>
        <div id="environment-form">
          <div id="regions"></div>
          <button type="button" id="add-region" class="edit-only" hidden>添加区域</button>
        </div>
        <div id="environment-raw" hidden>
          <p class="hint">GVG 用 region 或同路由的 regions 数组登记。海外 DEV 中心 4 共用 hmt、global、kr、vn，可省略 primary_node 并设 nodes 为 []。请勿将中心号填入普通服。</p>
          <label><span>完整环境 JSON</span><textarea id="environment-json" class="mono" rows="16" spellcheck="false" readonly></textarea></label>
        </div>
      </section>
      <section class="panel" aria-labelledby="catalog-title">
        <h2 id="catalog-title">调用注册表</h2>
        <label><span>人工规划指南（不调用 AI）</span><textarea id="guide" rows="8" readonly></textarea></label>
        <label><span>最大规划步骤数</span><input id="max-steps" type="number" min="1" step="1" readonly></label>
        <p class="hint">展开单条合同编辑。参数和重复段使用 JSON 数组，变量规则使用 JSON 对象；未展示的字段会保留。</p>
        <div id="contracts"></div>
        <button type="button" id="add-contract" class="edit-only" hidden>添加合同</button>
      </section>
      <section class="panel edit-only" aria-labelledby="save-title" hidden>
        <h2 id="save-title">预览与保存草稿</h2>
        <label><span>变更原因（保存必选）</span><select id="reason" required></select></label>
        <p class="hint">草稿和历史对后台只读用户可见。请勿在配置或说明中填入账号、凭据或私有连接信息。</p>
        <div class="actions">
          <button type="button" id="preview">预览变更</button><button type="button" class="primary" id="save">保存草稿</button>
        </div>
        <div id="preview-result" hidden><h3>变更预览</h3><pre id="diff" tabindex="0"></pre></div>
      </section>
      <section class="panel" aria-labelledby="history-title">
        <h2 id="history-title">草稿历史</h2>
        <ul id="history"></ul>
        <section id="inspection" aria-labelledby="inspection-title" hidden>
          <h3 id="inspection-title" tabindex="-1"></h3>
          <button type="button" id="load-history" class="edit-only" hidden>载入编辑区</button>
          <p class="hint edit-only" hidden>仅替换本页编辑内容，不改变当前草稿版本。预览后可另存为新草稿。</p>
          <pre id="snapshot" tabindex="0"></pre>
        </section>
      </section>
    </div>
  </fieldset>
  </details>
</div></main>
<script>
const $ = (id) => document.getElementById(id);
const apiRoot = "/api/ops-config";
const json = (value) => JSON.stringify(value, null, 2);
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
let canEdit = false, busy = false, dirty = false;
let revision = null, sourceRevision = null, inspected = null;
let environment, catalog, guideDisplay, rawMode = false, regionReaders = [], contractReaders = [];
let capabilities = null, simulatorEnabled = false, simBusy = false;

function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function button(text, click, className) {
  const el = node("button", text, className);
  el.type = "button";
  el.addEventListener("click", click);
  return el;
}

function fillSimulation(text) {
  if (simBusy) return;
  $("sim-text").value = text;
  $("sim-result").hidden = true;
  if (simulatorEnabled) simulationStatus("");
  $("sim-text").focus({ preventScroll: true });
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
  $("sandbox").scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "start" });
}

function badge(text, style = "") {
  return node("span", text, `badge ${style}`);
}

function renderCapabilities() {
  if (capabilities === null) return;
  const query = $("cap-search").value.trim().toLowerCase();
  const risk = $("cap-risk").value;
  const matches = capabilities.filter((card) => (!risk || card.risk === risk) &&
    [card.title, card.contract_name, card.command_tokens[0].text, ...card.examples]
      .some((text) => text.toLowerCase().includes(query)));
  $("cap-count").textContent = matches.length
    ? `显示 ${matches.length} / ${capabilities.length} 项能力`
    : `没有匹配的能力（共 ${capabilities.length} 项）`;
  const groups = new Map();
  for (const card of matches) {
    if (!groups.has(card.category)) {
      const group = node("section", undefined, "cap-section");
      const grid = node("div", undefined, "cap-grid");
      group.append(node("h3", card.category), grid);
      groups.set(card.category, { group, grid });
    }
    const article = node("article", undefined, "cap-card");
    const tags = node("div", undefined, "actions");
    tags.append(badge(card.risk_label, card.risk), badge(card.scope_label));
    article.append(node("h3", card.title), tags, node("p", card.summary));
    article.append(node("strong", "怎么跟机器人说", "cap-examples"));
    if (card.examples.length) {
      const list = node("ul");
      for (const example of card.examples) list.append(node("li", example));
      article.append(list);
    } else {
      article.append(node("p", "目录未登记自然语言示例。", "hint"));
    }
    const command = node("div", undefined, "tokens");
    command.setAttribute("aria-label", "命令模板");
    for (const token of card.command_tokens) {
      const el = node("code", token.text, token.is_var ? "token variable" : "token");
      el.title = token.label;
      command.append(el);
    }
    const tryButton = button("填入顶部试跑", () => fillSimulation(card.examples[0]));
    tryButton.disabled = !card.examples.length;
    if (tryButton.disabled) tryButton.title = "目录未登记自然语言示例";
    article.append(command, tryButton);
    groups.get(card.category).grid.append(article);
  }
  $("cap-list").replaceChildren(...Array.from(groups.values(), ({ group }) => group));
}

function simulationStatus(message, error = false) {
  $("sim-status").textContent = message;
  $("sim-status").classList.toggle("error", error);
}

function renderSimulation(data) {
  const output = $("sim-result");
  const tags = node("div", undefined, "actions");
  tags.append(badge(data.kind_label, data.kind), badge(data.execution_mode_label));
  if (data.route) tags.append(badge(`目标区域 · ${data.route.label}`));
  const checks = node("ol", undefined, "checks");
  const states = { pass: "通过", fail: "失败", skip: "跳过" };
  for (const check of data.checks) {
    const item = node("li", undefined, check.status);
    item.append(node("strong", `${check.name} · ${states[check.status]}`), node("p", check.detail, "hint"));
    checks.append(item);
  }
  output.replaceChildren(tags, node("p", data.summary, "sim-summary"), checks);
  for (const step of data.steps) {
    const item = node("section", undefined, "item");
    const command = node("p", undefined, "command");
    command.append(node("code", [step.script_name, ...step.args].join(" "), "mono"));
    item.append(node("h3", `${step.index}. ${step.title}`), node("p", step.description, "hint"), command);
    const parameters = node("div", undefined, "tokens");
    for (const param of step.parameters) {
      parameters.append(node("span", `${param.label} · ${param.value}${param.note ? `（${param.note}）` : ""}`,
        param.variable ? "token variable" : "token"));
    }
    item.append(parameters);
    output.append(item);
  }
  const trace = node("details", undefined, "diagnostics");
  trace.append(node("summary", "查看规划与复核轨迹（诊断细节）"), node("pre", json(data.trace)));
  output.append(trace);
  output.hidden = false;
}

function field(parent, label, value, rows = 0, className) {
  const wrapper = node("label", undefined, className);
  const el = node(rows ? "textarea" : "input");
  if (rows) { el.rows = rows; el.className = "mono"; el.spellcheck = false; }
  el.value = value;
  el.readOnly = !canEdit;
  wrapper.append(node("span", label), el);
  parent.append(wrapper);
  return el;
}

function status(message, error = false) {
  $("status").textContent = message;
  $("status").classList.toggle("error", error);
}

function clearPreview() {
  $("preview-result").hidden = true;
  $("diff").textContent = "";
}

function showRevision() {
  if (revision === null) return;
  $("revision").hidden = false;
  $("revision").textContent = `当前草稿：版本 ${revision} · ${canEdit ? "可编辑" : "只读"}`
    + (sourceRevision === null ? "" : ` · 已载入历史版本 ${sourceRevision}`)
    + (dirty ? " · 有未保存修改" : "");
}

function markDirty() {
  if (!canEdit) return;
  dirty = true;
  clearPreview();
  showRevision();
}

function readJSON(text, label, check, type) {
  let value;
  try { value = JSON.parse(text); }
  catch (_) { throw new Error(`${label}不是有效的 JSON。`); }
  if (!check(value)) throw new Error(`${label}必须是${type}。`);
  return value;
}

async function api(method, path = "", payload) {
  const options = { method, cache: "no-store" };
  if (payload !== undefined) {
    options.headers = { "Content-Type": "application/json", "X-Admin-Request": "1" };
    options.body = JSON.stringify(payload);
  }
  const res = await fetch(apiRoot + path, options);
  if (res.ok) return res.json();
  let detail;
  try { detail = (await res.json()).detail; } catch (_) { /* use HTTP status */ }
  const message = Array.isArray(detail) ? detail.map((item) => {
    if (Array.isArray(item?.loc) && typeof item.msg === "string") return `${item.loc.join(".")}：${item.msg}`;
    return typeof item === "string" ? item : json(item);
  }).join("\n") : (typeof detail === "string" ? detail : json(detail));
  const error = new Error(`HTTP ${res.status}${message ? `：${message}` : ""}`);
  error.httpStatus = res.status;
  throw error;
}

async function request(progress, action) {
  if (busy) return;
  busy = true;
  $("controls").disabled = true;
  status(progress);
  try { await action(); }
  catch (err) {
    if (!live) serverStatus(err.message, true);
    status(err.message + (err.httpStatus === 409 ? "\n当前编辑未被覆盖。请先保留未保存内容，再重新读取草稿。" : ""), true);
  } finally {
    busy = false;
    $("controls").disabled = false;
  }
}

function rememberRow(readers, row, read, removeFrom, label, focusTarget) {
  readers.push(read);
  if (!canEdit) return;
  const remove = button(label, () => {
    if (!canEdit || busy || !confirm(`确定${label}？这只会修改编辑区。`)) return;
    readers.splice(readers.indexOf(read), 1);
    row.remove();
    markDirty();
    focusTarget.focus();
  }, "remove");
  removeFrom.append(remove);
}

function addRegion(key = "", original = { name: "", environments: {} }) {
  const row = node("details", undefined, "item");
  const title = node("summary", key ? `区域：${original.name}（${key}）` : "新区域");
  row.append(title);
  const names = node("div", undefined, "grid");
  row.append(names);
  const code = field(names, "区域标识", key);
  const name = field(names, "区域显示名称", original.name);
  const initialCode = code.value, initialName = name.value;
  for (const el of [code, name]) el.addEventListener("input", () => {
    title.textContent = `区域：${name.value || "未命名"}（${code.value || "未填标识"}）`;
  });
  const list = node("div");
  row.append(list);
  const readers = [];
  const actions = node("div", undefined, "actions");
  row.append(actions);
  const add = button("添加环境", () => {
    if (canEdit && !busy) { addEnvironment().focus(); markDirty(); }
  });
  if (canEdit) actions.append(add);
  function addEnvironment(id = "", ids = []) {
    const entry = node("div", undefined, "item grid");
    const envKey = field(entry, "环境标识", id);
    const servers = field(entry, "服号列表", ids.join("\n"), 3);
    const initialKey = envKey.value, initialServers = servers.value;
    rememberRow(readers, entry, () => [envKey.value === initialKey ? id : envKey.value,
      servers.value === initialServers ? ids : servers.value.split(/[\s,，、]+/).filter(Boolean)], entry, "移除环境", add);
    list.append(entry);
    return envKey;
  }
  Object.entries(original.environments).forEach(([id, ids]) => addEnvironment(id, ids));
  rememberRow(regionReaders, row, () => [code.value === initialCode ? key : code.value,
    { ...original, name: name.value === initialName ? original.name : name.value,
      environments: uniqueEntries(readers, `区域「${code.value}」的环境标识`) }], actions, "移除区域", $("add-region"));
  $("regions").append(row);
  return { row, code };
}

function uniqueEntries(readers, label) {
  const keys = new Set(), entries = [];
  for (const read of readers) {
    const [key, value] = read();
    if (!key.trim()) throw new Error(`${label}不能为空。`);
    if (keys.has(key)) throw new Error(`${label}重复：${key}`);
    keys.add(key);
    entries.push([key, value]);
  }
  return Object.fromEntries(entries);
}

function supportsEnvironmentForm(value) {
  return object(value.regions) && Object.values(value.regions).every((region) => object(region)
    && typeof region.name === "string" && object(region.environments)
    && Object.values(region.environments).every(Array.isArray));
}

function currentEnvironment() {
  return rawMode ? readJSON($("environment-json").value, "环境配置", object, "对象")
    : { ...environment, regions: uniqueEntries(regionReaders, "区域标识") };
}

function showEnvironment(useRaw) {
  rawMode = useRaw;
  $("environment-form").hidden = useRaw;
  $("environment-raw").hidden = !useRaw;
  $("environment-mode").textContent = useRaw ? "返回区域表单" : "查看高级 JSON";
  $("environment-json").readOnly = !canEdit;
  $("regions").replaceChildren();
  regionReaders = [];
  if (useRaw) $("environment-json").value = json(environment);
  else Object.entries(environment.regions).forEach(([key, region]) => addRegion(key, region));
}

const contractFields = [
  ["name", "合同名称", 0], ["path", "脚本绝对路径", 0],
  ["args", "参数模板 args（JSON 数组）", 3, Array.isArray, "数组"],
  ["variables", "变量规则 variables（JSON 对象）", 3, object, "对象"],
  ["risk", "风险 risk（read / write）", 0], ["runner", "解释器 runner（bash / python3.7）", 0],
  ["route_scopes", "路由范围 route_scopes（JSON 数组，留空则不设置）", 2, Array.isArray, "数组", true],
  ["backend", "后端 backend（留空使用默认）", 0, null, null, true],
  ["repeat", "重复参数段 repeat（JSON 数组，留空则不设置）", 2, Array.isArray, "数组", true],
];

function addContract(original = { name: "", path: "", args: [], variables: {}, runner: "bash", risk: "" }) {
  const row = node("details", undefined, "item");
  const summary = node("summary", original.name || "新合同");
  const fields = node("div", undefined, "grid");
  row.append(summary, fields);
  const readers = contractFields.map(([key, label, rows, check, type, optional]) => {
    const value = original[key];
    const el = field(fields, label, rows && value !== undefined ? json(value) : (value ?? ""), rows);
    const initial = el.value;
    if (key === "name") el.addEventListener("input", () => { summary.textContent = el.value || "未命名合同"; });
    return (result, i) => {
      if (el.value === initial) return;
      if (optional && !el.value.trim()) delete result[key];
      else result[key] = check ? readJSON(el.value, `第 ${i + 1} 条合同的 ${key}`, check, type) : el.value;
    };
  });
  rememberRow(contractReaders, row, (i) => {
    const result = { ...original };
    readers.forEach((read) => read(result, i));
    return result;
  }, fields, "移除合同", $("add-contract"));
  $("contracts").append(row);
  return row;
}

function showSnapshot(snapshot) {
  environment = snapshot.environment;
  catalog = snapshot.catalog;
  showEnvironment(!supportsEnvironmentForm(environment));
  $("guide").value = catalog.guide;
  guideDisplay = $("guide").value;
  $("max-steps").value = catalog.max_plan_steps;
  for (const id of ["guide", "max-steps"]) $(id).readOnly = !canEdit;
  $("reason").value = "";
  contractReaders = [];
  $("contracts").replaceChildren();
  catalog.contracts.forEach((contract) => addContract(contract));
  clearPreview();
}

function showHistory(entries) {
  const list = $("history");
  list.replaceChildren();
  if (!entries.length) list.append(node("li", "暂无保存记录"));
  for (const entry of entries) {
    const item = node("li", `版本 ${entry.revision} · ${entry.created_at} · ${entry.editor} · ${entry.reason}`);
    const inspect = button("查看快照", () => request("正在读取历史快照…", async () => {
      inspected = null;
      $("inspection").hidden = true;
      inspected = await api("GET", `/revisions/${encodeURIComponent(entry.revision)}`);
      $("inspection-title").textContent = `版本 ${inspected.revision} 快照（只读）`;
      $("snapshot").textContent = json(inspected);
      $("inspection").hidden = false;
      $("inspection-title").focus();
      status(`已读取版本 ${inspected.revision}。`);
    }));
    inspect.setAttribute("aria-label", `查看版本 ${entry.revision} 快照`);
    item.append(inspect);
    list.append(item);
  }
}

let live = null, publishing = false;
function serverStatus(text, error = false) {
  $("server-status").textContent = text;
  $("server-status").classList.toggle("error", error);
}
function serverOptions(id, entries) {
  const select = $(id), previous = select.value;
  select.replaceChildren(...entries.map(([key, name]) => new Option(name, key)));
  if (entries.some(([key]) => key === previous)) select.value = previous;
}
function selectEnvs() {
  const data = live.current_environments;
  const region = data.regions[$("server-region").value];
  serverOptions("server-env", Object.keys(region.environments).map(key => [key, data.environment_labels?.[key] || key]));
}
function serverRows() {
  const data = live.current_environments, list = $("server-list");
  const query = $("server-filter").value.trim().toLowerCase();
  list.replaceChildren();
  for (const [region, item] of Object.entries(data.regions)) {
    for (const [env, ids] of Object.entries(item.environments)) {
      const label = `${item.name} / ${data.environment_labels?.[env] || env}`;
      const matches = `${label} ${region} ${env}`.toLowerCase().includes(query) ? ids : ids.filter(id => id.includes(query));
      if (!matches.length) continue;
      const row = node("div", undefined, "server-row"), members = node("div");
      for (const id of matches) {
        const remove = button(id, () => releaseServers({region, env, action:"remove", server_ids:[id]}));
        remove.title = `删除 ${label} 的 ${id} 服`;
        remove.setAttribute("aria-label", remove.title);
        members.append(remove);
      }
      row.append(node("strong", label), members);
      list.append(row);
    }
  }
  if (!list.childElementCount) list.append(node("p", "没有匹配的服号。", "hint"));
}
function showServers(data) {
  live = data;
  $("server-version").textContent = `生效 v${data.published_revision} · SHA-256 ${data.published_sha256.slice(0,12)}`;
  $("server-version").title = data.published_sha256;
  $("worker-sync").textContent = "Worker 同步  " + (data.workers.map(w =>
    `${w.worker_id} ${w.env_revision == null ? "未上报版本" : `v${w.env_revision} ${w.in_sync ? "已对齐" : "待同步"}`} · ${new Date(w.reported_at).toLocaleString()}`
  ).join("  /  ") || "暂无上报");
  serverOptions("server-region", Object.entries(data.current_environments.regions).map(([key,r]) => [key,r.name]));
  selectEnvs();
  serverRows();
  const history = $("server-history");
  history.replaceChildren();
  for (const entry of data.published_history) {
    const row = node("div", undefined, "actions");
    const date = entry.published_at ? new Date(entry.published_at).toLocaleString() : "";
    row.append(node("span", `v${entry.revision} · ${entry.action} ${entry.reason} · ${entry.published_by} ${date}`));
    if (entry.revision !== data.published_revision) {
      row.append(button(`回滚到 v${entry.revision}`, () => releaseServers({target_revision:entry.revision})));
    }
    history.append(row);
  }
  if (!history.childElementCount) history.append(node("p", "当前使用初始基线，尚无发布记录。"));
  $("server-controls").disabled = publishing;
}
async function releaseServers(change) {
  if (publishing || busy || !live) return;
  const rollback = change.target_revision !== undefined;
  const summary = rollback ? `回滚全部环境到 v${change.target_revision}` :
    `${change.region}/${change.env} ${change.action === "add" ? "新增" : "删除"} ${change.server_ids.join(", ")}`;
  if (!confirm(`当前 v${live.published_revision}，确认${summary}？\n发布后立即生效。`)) return;
  publishing = true;
  $("server-controls").disabled = true;
  serverStatus("正在校验并发布…");
  let saved;
  try {
    saved = await api("POST", rollback ? "/rollback" : "/servers/publish", {
      ...change, reason:$("server-reason").value.trim(), expected_published_revision:live.published_revision,
    });
    $("server-ids").value = $("server-reason").value = "";
    showServers(await api("GET"));
    serverStatus(`v${saved.published_revision} 已生效。可在下方沙箱试跑。`);
  } catch (err) {
    serverStatus((saved ? `v${saved.published_revision} 发布成功，刷新失败。` : "") + err.message, true);
  } finally {
    publishing = false;
    $("server-controls").disabled = false;
  }
}
$("server-region").addEventListener("change", selectEnvs);
$("server-filter").addEventListener("input", serverRows);
$("server-form").addEventListener("submit", event => {
  event.preventDefault();
  const ids = $("server-ids").value.split(/[\s,，]+/).filter(Boolean);
  if (!ids.length || ids.some(id => !/^[0-9]{3,8}$/.test(id))) return serverStatus("请输入 3–8 位数字服号。", true);
  releaseServers({region:$("server-region").value, env:$("server-env").value,
    action:event.submitter?.value || "add", server_ids:ids});
});
$("server-refresh").addEventListener("click", async () => {
  if (publishing || busy) return;
  try { showServers(await api("GET")); serverStatus("状态已刷新。"); }
  catch (err) { serverStatus(err.message, true); }
});

async function load() {
  const data = await api("GET");
  showServers(data);
  simulatorEnabled = data.simulator_enabled === true;
  $("sim-submit").disabled = !simulatorEnabled || simBusy;
  if (!simulatorEnabled) simulationStatus("本管理台尚未启用在线试跑。");
  else if (capabilities === null) simulationStatus("");
  capabilities = data.capabilities ?? [];
  renderCapabilities();
  canEdit = data.can_edit === true;
  const placeholder = node("option", "请选择变更原因");
  placeholder.value = "";
  $("reason").replaceChildren(placeholder);
  for (const [value, label] of Object.entries(data.reason_options)) {
    const option = node("option", label);
    option.value = value;
    $("reason").append(option);
  }
  revision = data.draft.revision;
  sourceRevision = null;
  inspected = null;
  dirty = false;
  document.querySelectorAll(".edit-only").forEach((el) => { el.hidden = !canEdit; });
  $("baseline").textContent = json(data.baseline);
  $("inspection").hidden = true;
  showSnapshot(data.draft);
  showHistory(data.history);
  showRevision();
  $("content").hidden = false;
}

function payload(forSave) {
  const reason = $("reason").value;
  if (forSave && !reason) throw new Error("请选择变更原因后再保存。");
  const max = $("max-steps").valueAsNumber;
  if (!Number.isSafeInteger(max) || max < 1) throw new Error("最大规划步骤数必须是正整数。");
  const guide = $("guide").value;
  return { base_revision: revision, environment: currentEnvironment(), reason,
    catalog: { ...catalog, guide: guide === guideDisplay ? catalog.guide : guide,
      max_plan_steps: max, contracts: contractReaders.map((read, i) => read(i)) } };
}

for (const [label, text] of [
  ["单服信息查询", "查询 6001 服基础信息"],
  ["清档、换剧本、改时间、启动", "清档 5000 服，改为赛季 3、剧本 2003，设置正式开服时间为 2030 年 12 月 1 日 10 点，然后启动 5000 服"],
  ["合服参数示例", "将 5000 服合到 5001 服，赛季 4、剧本 9"],
  ["按区域查询剧本", "查询国服所有剧本为 1000 的服务器"],
]) $("sim-examples").append(button(label, () => fillSimulation(text)));
$("cap-search").addEventListener("input", renderCapabilities);
$("cap-risk").addEventListener("change", renderCapabilities);
$("sim-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!simulatorEnabled || simBusy) return;
  const input = $("sim-text");
  $("sim-result").hidden = true;
  if (!input.value.trim() || Array.from(input.value).length > 1000) {
    simulationStatus("请输入非空运维需求，最多 1000 字符。", true);
    input.focus();
    return;
  }
  simBusy = true;
  input.readOnly = true;
  $("sim-submit").disabled = true;
  simulationStatus("正在模拟解析（含语义复核）…");
  try {
    const data = await api("POST", "/simulate", { text: input.value });
    renderSimulation(data);
    simulationStatus(data.kind_label, data.kind === "error");
  } catch (error) {
    simulationStatus(error.message, true);
  } finally {
    simBusy = false;
    input.readOnly = false;
    $("sim-submit").disabled = !simulatorEnabled;
  }
});

$("controls").addEventListener("input", markDirty);
$("reload").addEventListener("click", () => {
  if (busy || (dirty && !confirm("放弃未保存的编辑，重新读取草稿？"))) return;
  request("正在读取运维配置…", async () => { await load(); status("已读取运维配置。"); });
});
$("environment-mode").addEventListener("click", () => {
  try {
    const next = currentEnvironment();
    if (rawMode && !supportsEnvironmentForm(next)) throw new Error("区域表单需要 regions 对象；每个区域须有 name 和 environments，服号列表须为数组。");
    environment = next;
    showEnvironment(!rawMode);
    status(rawMode ? "已切换到高级 JSON。" : "已切换到区域表单。");
  } catch (err) { status(err.message, true); }
});
$("add-region").addEventListener("click", () => {
  if (!canEdit || busy) return;
  const { row, code } = addRegion();
  row.open = true;
  code.focus();
  markDirty();
});
$("add-contract").addEventListener("click", () => {
  if (!canEdit || busy) return;
  const row = addContract();
  row.open = true;
  row.querySelector("input").focus();
  markDirty();
});
$("load-history").addEventListener("click", () => {
  if (!canEdit || busy || !inspected || (dirty && !confirm("使用此历史快照替换未保存的编辑？"))) return;
  showSnapshot(inspected);
  sourceRevision = inspected.revision;
  markDirty();
  $("revision").scrollIntoView({ block: "nearest" });
  $("environment-mode").focus();
  status(`已将版本 ${sourceRevision} 载入编辑区，尚未保存。`);
});
$("preview").addEventListener("click", () => {
  if (!canEdit || busy) return;
  clearPreview();
  request("正在预览变更…", async () => {
    const { changes } = await api("POST", "/preview", payload(false));
    $("diff").textContent = changes.length ? changes.join("\n") : "没有配置变更。";
    $("preview-result").hidden = false;
    status("已生成预览，未保存草稿。");
  });
});
$("save").addEventListener("click", () => {
  if (!canEdit || busy) return;
  request("正在保存草稿…", async () => {
    const saved = await api("PUT", "/draft", payload(true));
    revision = saved.revision;
    sourceRevision = null;
    dirty = false;
    $("reason").value = "";
    clearPreview();
    showRevision();
    try { await load(); }
    catch (err) {
      status(`已保存草稿版本 ${saved.revision}，不影响线上。刷新历史失败：${err.message}。可点击「重新读取草稿」。`, true);
      return;
    }
    status(`已保存草稿版本 ${saved.revision}，不影响线上。`);
  });
});
request("正在读取运维配置…", async () => { await load(); status("已读取运维配置。"); });
</script>
</body>
</html>
"""
