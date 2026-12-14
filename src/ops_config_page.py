"""Draft-only operations configuration page for the FastAPI admin."""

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
  input, textarea, select { display: block; width: 100%; padding: 6px 8px; border: 1px solid var(--line);
    border-radius: var(--radius); background: var(--panel); color: var(--ink); font: inherit; }
  input[readonly], textarea[readonly] { background: #fafbfc; }
  textarea { resize: vertical; }
  pre, .mono { font: 13px/1.5 ui-monospace, "Cascadia Mono", Consolas, monospace; }
  pre { margin: 8px 0 0; padding: 8px 12px; max-height: 26rem; overflow: auto; white-space: pre-wrap;
    overflow-wrap: anywhere; background: var(--accent-soft); border-radius: var(--radius); }
  #history { padding-left: 22px; }
  #history li { margin: 8px 0; overflow-wrap: anywhere; }
  #history button { margin-left: 8px; }
  @media (max-width: 650px) { .wrap { padding-right: 12px; padding-left: 12px; } .grid { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<header><div class="wrap">
  <div class="top"><h1>运维配置</h1><a class="back" href="/">审批台</a><a class="back" href="/routes">执行路线</a></div>
  <p class="banner"><strong>仅保存本地草稿，不影响线上。</strong> 此页不会发布配置、执行脚本或修改服务器。</p>
</div></header>
<main><div class="wrap">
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
          <p class="hint">这里包含完整环境配置，包括别名、分组和 GVG 拓扑。预览和保存会拒绝不支持的字段。</p>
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
</div></main>
<script>
const $ = (id) => document.getElementById(id);
const apiRoot = "/api/ops-config";
const json = (value) => JSON.stringify(value, null, 2);
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
let canEdit = false, busy = false, dirty = false;
let revision = null, sourceRevision = null, inspected = null;
let environment, catalog, guideDisplay, rawMode = false, regionReaders = [], contractReaders = [];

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

async function load() {
  const data = await api("GET");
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
