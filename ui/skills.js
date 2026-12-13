/* SKILL 管理器：来源/搜索/卡片墙/详情/安装。 */
const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;

const el = (id) => document.getElementById(id);

let snapshot = { sources: [], cards: [], busy: false, status: "" };
let query = "";
let sourceFilter = "";
let detailCard = null;
let logLines = 0;

const KIND_LABEL = { remote: "远端仓库", local: "本地目录" };

/* ------------------------------------------------------------------ 渲染 */

function versionLabel(card) {
  const version = (card.version || "").trim();
  if (!version) return "未标注版本";
  if (/^[0-9a-f]{7,40}$/i.test(version)) return `commit ${version}`;
  return /^v/i.test(version) ? version : `v${version}`;
}

function setStatus(message) {
  el("status").textContent = message;
}

function renderSources() {
  const row = el("sources");
  row.replaceChildren();
  const sources = snapshot.sources || [];
  if (sources.length === 0) {
    const hint = document.createElement("span");
    hint.className = "sources-empty";
    hint.textContent = "还没有来源：点右上角「添加远端来源」或「添加本地目录」。";
    row.appendChild(hint);
    return;
  }
  for (const source of sources) {
    const chip = document.createElement("span");
    chip.className = "source-chip";
    const name = document.createElement("strong");
    name.textContent = source.name;
    const kind = document.createElement("span");
    kind.textContent = KIND_LABEL[source.kind] || source.kind;
    const count = document.createElement("span");
    count.textContent = `${snapshot.cards.filter((card) => card.sourceId === source.id).length} 个技能`;
    const remove = document.createElement("button");
    remove.textContent = "移除";
    remove.className = "danger";
    remove.addEventListener("click", () => removeSource(source));
    chip.append(name, kind, count, remove);
    chip.title = source.url;
    row.appendChild(chip);
  }
}

function renderFilter() {
  const select = el("sourceFilter");
  const previous = sourceFilter;
  select.replaceChildren();
  const all = document.createElement("option");
  all.value = "";
  all.textContent = "全部来源";
  select.appendChild(all);
  for (const source of snapshot.sources || []) {
    const option = document.createElement("option");
    option.value = source.id;
    option.textContent = source.name;
    select.appendChild(option);
  }
  const exists = Array.from(select.options).some((option) => option.value === previous);
  sourceFilter = exists ? previous : "";
  select.value = sourceFilter;
}

function matches(card) {
  if (sourceFilter && card.sourceId !== sourceFilter) return false;
  const text = query.trim().toLowerCase();
  if (!text) return true;
  return [card.name, card.description, card.summary, card.version, ...(card.tags || [])]
    .join(" ")
    .toLowerCase()
    .includes(text);
}

function chip(text, className) {
  const node = document.createElement("span");
  node.className = className;
  node.textContent = text;
  return node;
}

function renderCards() {
  const grid = el("grid");
  grid.replaceChildren();
  const visible = snapshot.cards.filter(matches);
  el("count").textContent = `${visible.length} / ${snapshot.cards.length}`;
  if (snapshot.cards.length === 0) {
    const hint = document.createElement("div");
    hint.className = "empty-hint";
    hint.textContent =
      "还没有技能。添加远端仓库（git 地址）或本地目录后，会扫描里面的 SKILL.md 生成卡片。";
    grid.appendChild(hint);
    return;
  }
  if (visible.length === 0) {
    const hint = document.createElement("div");
    hint.className = "empty-hint";
    hint.textContent = "没有匹配的技能，换个关键词试试。";
    grid.appendChild(hint);
    return;
  }
  for (const card of visible) {
    const article = document.createElement("article");
    article.className = "card skill-card";

    const top = document.createElement("div");
    top.className = "card-top";
    const title = document.createElement("h2");
    title.textContent = card.name;
    const version = chip(versionLabel(card), "badge version-badge");
    top.append(title, version);

    const meta = document.createElement("div");
    meta.className = "skill-meta";
    meta.appendChild(chip(card.sourceName, "tag"));
    if (card.license) meta.appendChild(chip(card.license, "tag"));
    if (card.installed) meta.appendChild(chip("已安装", "badge installed-badge"));
    if (!card.specOk) {
      const warning = chip("规范不完整", "badge spec-badge");
      warning.title = "缺少 name/description，或 name 不符合 ^[a-z0-9]+(-[a-z0-9]+)*$";
      meta.appendChild(warning);
    }
    article.append(top, meta);

    const desc = document.createElement("p");
    desc.className = "desc";
    desc.textContent = card.summary || "（没有描述）";
    desc.title = card.description || "";
    article.appendChild(desc);

    if (card.tags && card.tags.length > 0) {
      const tags = document.createElement("div");
      tags.className = "detail-files";
      for (const tag of card.tags.slice(0, 6)) tags.appendChild(chip(tag, "tag"));
      article.appendChild(tags);
    }

    const path = document.createElement("div");
    path.className = "skill-meta";
    path.textContent = `${card.relPath === "." ? "根目录" : card.relPath} · ${card.fileCount} 个文件`;
    article.appendChild(path);

    const bottom = document.createElement("div");
    bottom.className = "card-bottom";
    const actions = document.createElement("div");
    actions.className = "card-actions";
    const detail = document.createElement("button");
    detail.textContent = "详情";
    detail.addEventListener("click", () => openDetail(card));
    const install = document.createElement("button");
    install.className = "primary";
    install.textContent = card.installed ? "重新安装" : "安装";
    install.addEventListener("click", () => installSkill(card));
    actions.append(detail, install);
    bottom.appendChild(actions);
    article.appendChild(bottom);

    grid.appendChild(article);
  }
}

function render() {
  renderSources();
  renderFilter();
  renderCards();
  setStatus(snapshot.status || "就绪");
}

/* ------------------------------------------------------------------ 数据 */

async function load() {
  try {
    snapshot = await invoke("skills_snapshot");
    render();
  } catch (exc) {
    setStatus(`读取技能列表失败：${exc}`);
  }
}

async function refresh() {
  try {
    await invoke("skills_refresh");
    // 事件可能比监听器注册更早，刷新完成也早于 invoke 返回（后端是独立线程）；
    // 这里轮询到 busy=false，保证界面最终一定会显示结果。
    for (let attempt = 0; attempt < 120; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 400));
      const next = await invoke("skills_snapshot");
      snapshot = next;
      render();
      if (!next.busy) break;
    }
  } catch (exc) {
    setStatus(String(exc));
  }
}

async function removeSource(source) {
  const ok = await askConfirm(
    "移除来源",
    `确定移除「${source.name}」吗？\n\n${
      source.kind === "local" ? "本地目录不会被删除，只是不再扫描。" : "本地的克隆目录会被删除。"
    }`,
    "移除"
  );
  if (!ok) return;
  try {
    snapshot = await invoke("skills_remove_source", { id: source.id });
    render();
  } catch (exc) {
    setStatus(String(exc));
  }
}

async function installSkill(card) {
  const ok = await askConfirm(
    "安装到本地技能目录",
    `将把「${card.name}」复制到本机技能目录（默认 %USERPROFILE%\\.claude\\skills，可用 EFFECT_TOOLS_SKILLS_DIR 覆盖）。\n\n同名目录会被整体替换。是否继续？`,
    "安装"
  );
  if (!ok) return;
  try {
    const destination = await invoke("skills_install", { path: card.absPath });
    setStatus(`已安装到 ${destination}`);
    await load();
  } catch (exc) {
    setStatus(String(exc));
    await askConfirm("安装失败", String(exc), "知道了");
  }
}

/* ------------------------------------------------------------------ 详情 */

async function openDetail(card) {
  detailCard = card;
  try {
    const detail = await invoke("skills_detail", { path: card.absPath });
    el("detailTitle").textContent = detail.name;
    const meta = el("detailMeta");
    meta.replaceChildren();
    const rows = [
      ["版本", detail.version || versionLabel(card)],
      ["许可", detail.license || "—"],
      ["来源", card.sourceName],
      ["路径", detail.path],
      ["文件", `${detail.files.length} 个`],
    ];
    if (detail.allowedTools) rows.push(["工具", detail.allowedTools]);
    for (const [label, value] of rows) {
      const line = document.createElement("div");
      line.textContent = `${label}：${value}`;
      meta.appendChild(line);
    }
    for (const [key, value] of Object.entries(detail.metadata || {})) {
      const line = document.createElement("div");
      line.textContent = `${key}：${value}`;
      meta.appendChild(line);
    }
    el("detailDescription").textContent = detail.description || "（没有描述）";
    const tags = el("detailTags");
    tags.replaceChildren();
    for (const tag of detail.tags || []) tags.appendChild(chip(tag, "tag"));
    const problems = el("detailProblems");
    problems.textContent = (detail.specProblems || []).join("\n");
    const files = el("detailFiles");
    files.replaceChildren();
    for (const file of detail.files.slice(0, 60)) files.appendChild(chip(file, "tag"));
    el("detailContent").textContent = detail.content;
    el("detailOverlay").classList.add("open");
  } catch (exc) {
    setStatus(String(exc));
  }
}

/* --------------------------------------------------------------- 添加来源 */

async function addRemoteSource() {
  const url = el("addUrl").value.trim();
  if (!url) {
    el("addError").textContent = "远端地址不能为空。";
    return;
  }
  el("addError").textContent = "";
  el("addConfirm").disabled = true;
  try {
    snapshot = await invoke("skills_add_source", {
      name: el("addName").value.trim(),
      url,
      branch: el("addBranch").value.trim(),
      subdir: el("addSubdir").value.trim(),
    });
    el("addOverlay").classList.remove("open");
    el("addName").value = "";
    el("addUrl").value = "";
    el("addBranch").value = "";
    el("addSubdir").value = "";
    logLines = 0;
    el("log").textContent = "";
    el("logBox").open = true;
    render();
  } catch (exc) {
    el("addError").textContent = String(exc);
  } finally {
    el("addConfirm").disabled = false;
  }
}

async function addLocalSource() {
  const path = await invoke("skills_pick_local_folder");
  if (!path) return;
  try {
    snapshot = await invoke("skills_add_local", { name: "", path });
    render();
  } catch (exc) {
    setStatus(String(exc));
  }
}

/* --------------------------------------------------------------- 通用弹层 */

function askConfirm(title, message, okLabel = "确定") {
  el("confirmTitle").textContent = title;
  el("confirmMessage").textContent = message;
  el("confirmOk").textContent = okLabel;
  const overlay = el("confirmOverlay");
  overlay.classList.add("open");
  return new Promise((resolve) => {
    const finish = (value) => {
      overlay.removeEventListener("click", onOverlay);
      el("confirmOk").removeEventListener("click", onOk);
      el("confirmCancel").removeEventListener("click", onCancel);
      overlay.classList.remove("open");
      resolve(value);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    const onOverlay = (event) => {
      if (event.target === overlay) finish(false);
    };
    el("confirmOk").addEventListener("click", onOk);
    el("confirmCancel").addEventListener("click", onCancel);
    overlay.addEventListener("click", onOverlay);
  });
}

async function showAbout() {
  const info = await invoke("about", { appName: "SKILL 管理器" });
  el("aboutName").textContent = info.name;
  el("aboutVersion").textContent = `版本：${info.version}`;
  el("aboutLicense").textContent = info.license;
  el("aboutNotices").textContent = info.notices;
  el("aboutOverlay").classList.add("open");
}

/* ------------------------------------------------------------------ 绑定 */

el("addBtn").addEventListener("click", () => {
  el("addError").textContent = "";
  el("addOverlay").classList.add("open");
  el("addUrl").focus();
});
el("addCancel").addEventListener("click", () => el("addOverlay").classList.remove("open"));
el("addConfirm").addEventListener("click", addRemoteSource);
el("addLocalBtn").addEventListener("click", addLocalSource);
el("refreshBtn").addEventListener("click", refresh);
el("aboutBtn").addEventListener("click", showAbout);
el("aboutClose").addEventListener("click", () => el("aboutOverlay").classList.remove("open"));
el("detailClose").addEventListener("click", () => el("detailOverlay").classList.remove("open"));
el("detailOpen").addEventListener("click", () => {
  if (detailCard) invoke("skills_open_folder", { path: detailCard.absPath }).catch((exc) => setStatus(String(exc)));
});
el("detailInstall").addEventListener("click", () => {
  el("detailOverlay").classList.remove("open");
  if (detailCard) installSkill(detailCard);
});
el("searchInput").addEventListener("input", () => {
  query = el("searchInput").value;
  renderCards();
});
el("sourceFilter").addEventListener("change", () => {
  sourceFilter = el("sourceFilter").value;
  renderCards();
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    for (const node of document.querySelectorAll(".overlay.open")) node.classList.remove("open");
  }
});

// 事件只是锦上添花：刷新进度以轮询 skills_snapshot 为准，所以监听失败也不能挡住渲染。
Promise.allSettled([
  listen("skills://state", (event) => {
    snapshot = event.payload;
    if (snapshot.busy) el("logBox").open = true;
    render();
  }),
  listen("skills://log", (event) => {
    logLines += 1;
    el("log").textContent += `${event.payload}\n`;
    el("log").scrollTop = el("log").scrollHeight;
  }),
]);

load().then(() => {
  // 页面加载完再刷新：这样日志与状态事件一定有人接，也不会在窗口还没建好时发事件。
  if (snapshot.sources && snapshot.sources.length > 0) refresh();
});
