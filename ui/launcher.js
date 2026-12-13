/* 启动器：分类、卡片、导入工具、关于。 */
const { invoke } = window.__TAURI__.core;

const state = {
  category: "全部",
  tools: [],
  detection: null,
  selectedEntry: null,
};

const el = (id) => document.getElementById(id);
const grid = el("grid");
const categories = el("categories");
const statusBar = el("status");

let statusTimer = 0;
const KIND_LABEL = { exe: "可执行文件", python: "Python 工具" };

function setStatus(message, holdMs = 0) {
  statusBar.textContent = message;
  if (statusTimer) {
    clearTimeout(statusTimer);
    statusTimer = 0;
  }
  if (holdMs > 0) {
    statusTimer = window.setTimeout(() => {
      statusBar.textContent = "就绪";
      statusTimer = 0;
    }, holdMs);
  }
}

function openOverlay(node) {
  node.classList.add("open");
}

function closeOverlay(node) {
  node.classList.remove("open");
}

function closeAllOverlays() {
  for (const node of document.querySelectorAll(".overlay.open")) {
    node.classList.remove("open");
  }
}

function askConfirm(title, message, okLabel = "确定") {
  el("confirmTitle").textContent = title;
  el("confirmMessage").textContent = message;
  el("confirmOk").textContent = okLabel;
  const overlay = el("confirmOverlay");
  openOverlay(overlay);
  return new Promise((resolve) => {
    const finish = (value) => {
      overlay.removeEventListener("click", onOverlayClick);
      el("confirmOk").removeEventListener("click", onOk);
      el("confirmCancel").removeEventListener("click", onCancel);
      closeOverlay(overlay);
      resolve(value);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    const onOverlayClick = (event) => {
      if (event.target === overlay) finish(false);
    };
    el("confirmOk").addEventListener("click", onOk);
    el("confirmCancel").addEventListener("click", onCancel);
    overlay.addEventListener("click", onOverlayClick);
  });
}

/* ------------------------------------------------------------------ 渲染 */

function renderCategories(all) {
  categories.replaceChildren();
  for (const name of all) {
    const node = document.createElement("div");
    node.className = "category" + (name === state.category ? " active" : "");
    node.textContent = name;
    node.addEventListener("click", () => {
      if (state.category === name) return;
      state.category = name;
      load(name);
    });
    categories.appendChild(node);
  }
}

function actionButton(label, className, onClick) {
  const button = document.createElement("button");
  button.textContent = label;
  if (className) button.className = className;
  button.addEventListener("click", onClick);
  return button;
}

function renderTools(tools) {
  grid.replaceChildren();
  if (tools.length === 0) {
    const empty = document.createElement("div");
    empty.className = "desc";
    empty.textContent = "这个分类下还没有工具。";
    grid.appendChild(empty);
    return;
  }
  for (const tool of tools) {
    const card = document.createElement("article");
    card.className = "card tool-card";

    const top = document.createElement("div");
    top.className = "card-top";
    const title = document.createElement("h2");
    title.textContent = tool.name;
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = tool.category;
    top.append(title, badge);

    const desc = document.createElement("p");
    desc.className = "desc";
    desc.textContent = tool.description;

    const bottom = document.createElement("div");
    bottom.className = "card-bottom";
    const status = document.createElement("span");
    status.className = "card-status";
    status.textContent = tool.status;
    status.title = tool.status;

    const actions = document.createElement("div");
    actions.className = "card-actions";
    if (tool.imported && tool.removable) {
      actions.appendChild(
        actionButton("移除", "danger", () => removeTool(tool))
      );
    }
    const launch = actionButton("启动", "primary", () => launchTool(tool));
    actions.appendChild(launch);
    bottom.append(status, actions);

    card.append(top, desc, bottom);
    grid.appendChild(card);
  }
}

async function load(category = state.category) {
  try {
    const data = await invoke("catalogue", { category });
    state.tools = data.tools;
    el("pageTitle").textContent = data.pageTitle;
    renderCategories(data.categories);
    renderTools(data.tools);
    setStatus(
      `当前显示「${category}」下的 ${data.tools.length} 个工具。`,
      2500
    );
    return data;
  } catch (exc) {
    setStatus(`读取工具列表失败：${exc}`);
    return null;
  }
}

/* ------------------------------------------------------------------ 启动 */

async function launchTool(tool) {
  if (tool.imported) {
    const message =
      `即将启动导入的工具「${tool.name}」。\n\n` +
      `程序路径（绝对路径）：\n${tool.executable}\n\n` +
      `SHA-256：\n${tool.sha256 || "（未记录）"}\n\n` +
      "这是从外部导入的可执行程序，请确认来源可信。是否启动？";
    const ok = await askConfirm("确认启动导入的工具", message, "启动");
    if (!ok) return;
  }
  try {
    const message = await invoke("launch_tool", { name: tool.name });
    setStatus(String(message), 4000);
  } catch (exc) {
    setStatus(String(exc), 8000);
    await askConfirm("无法启动", String(exc), "知道了");
  }
}

async function removeTool(tool) {
  const ok = await askConfirm(
    "移除导入的工具",
    `确定要移除导入的工具「${tool.name}」吗？\n\n${tool.toolDir}\n\n该目录将被删除。`,
    "移除"
  );
  if (!ok) return;
  try {
    await invoke("remove_tool", { toolDir: tool.toolDir });
    await load();
    setStatus(`已移除「${tool.name}」。`, 5000);
  } catch (exc) {
    await askConfirm("移除失败", String(exc), "知道了");
  }
}

/* ------------------------------------------------------------------ 导入 */

const importOverlay = el("importOverlay");

function resetImport() {
  state.detection = null;
  state.selectedEntry = null;
  el("importSource").value = "";
  el("importCandidates").replaceChildren();
  el("importNote").textContent = "";
  el("importError").textContent = "";
  el("importConfirm").disabled = true;
}

function selectEntry(entry, label) {
  state.selectedEntry = entry;
  for (const node of el("importCandidates").children) {
    node.classList.toggle("selected", node.dataset.entry === entry);
  }
  el("importConfirm").disabled = false;
  el("importError").textContent = "";
  if (label) el("importNote").textContent = label;
}

async function loadSource(path) {
  el("importSource").value = path;
  el("importCandidates").replaceChildren();
  el("importNote").textContent = "";
  el("importError").textContent = "";
  el("importConfirm").disabled = true;
  state.detection = null;
  state.selectedEntry = null;

  let detection;
  try {
    detection = await invoke("detect_source", { path });
  } catch (exc) {
    el("importError").textContent = String(exc);
    return;
  }
  state.detection = detection;
  const list = el("importCandidates");
  for (const candidate of detection.candidates) {
    const item = document.createElement("li");
    item.dataset.entry = candidate.entry;
    item.textContent = `${candidate.entry}（${KIND_LABEL[candidate.kind] || candidate.kind}）`;
    item.addEventListener("click", () => selectEntry(candidate.entry));
    list.appendChild(item);
  }
  if (detection.note) el("importNote").textContent = detection.note;
  if (detection.candidates.length === 1) {
    selectEntry(detection.candidates[0].entry);
  } else {
    el("importNote").textContent =
      `发现 ${detection.candidates.length} 个候选入口，请选择一个再导入。`;
  }
}

async function browse(kind) {
  const path = await invoke(
    kind === "file" ? "pick_import_file" : "pick_import_folder"
  );
  if (path) await loadSource(path);
}

async function performImport() {
  if (!state.detection || !state.selectedEntry) return;
  el("importConfirm").disabled = true;
  try {
    const imported = await invoke("import_tool", {
      source: state.detection.source,
      entry: state.selectedEntry,
    });
    closeOverlay(importOverlay);
    await load();
    setStatus(`已导入「${imported.name}」，入口：${imported.entry}`, 8000);
  } catch (exc) {
    el("importError").textContent = String(exc);
  } finally {
    el("importConfirm").disabled = false;
  }
}

/* ------------------------------------------------------------------ 关于 */

async function showAbout() {
  try {
    const info = await invoke("about", { appName: "effect-tools 工具箱" });
    el("aboutName").textContent = info.name;
    el("aboutVersion").textContent = `版本：${info.version}`;
    el("aboutLicense").textContent = info.license;
    el("aboutNotices").textContent = info.notices;
    openOverlay(el("aboutOverlay"));
  } catch (exc) {
    setStatus(String(exc));
  }
}

/* ------------------------------------------------------------------ 绑定 */

el("importBtn").addEventListener("click", () => {
  resetImport();
  openOverlay(importOverlay);
});
el("importCancel").addEventListener("click", () => closeOverlay(importOverlay));
el("importFileBtn").addEventListener("click", () => browse("file"));
el("importFolderBtn").addEventListener("click", () => browse("folder"));
el("importConfirm").addEventListener("click", performImport);
el("aboutBtn").addEventListener("click", showAbout);
el("aboutClose").addEventListener("click", () => closeOverlay(el("aboutOverlay")));
el("refreshBtn").addEventListener("click", async () => {
  const data = await load();
  if (data) {
    setStatus(
      `已刷新：${data.total} 个工具，其中 ${data.imported} 个是导入的。`,
      4000
    );
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeAllOverlays();
});

load();
