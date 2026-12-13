/* 提醒工具：添加/完成/重开/删除，托盘与到期事件由 Rust 侧负责。 */
const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;

const el = (id) => document.getElementById(id);
const list = el("list");
const statusBar = el("status");

let reminders = [];
let selectedId = null;
let statusTimer = 0;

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

function pad(value, width = 2) {
  return String(value).padStart(width, "0");
}

function toLocalInput(date) {
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}

function selection() {
  return reminders.find((item) => item.id === selectedId) || null;
}

function render() {
  list.replaceChildren();
  if (reminders.length === 0) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "暂无提醒";
    list.appendChild(empty);
    return;
  }
  for (const reminder of reminders) {
    const item = document.createElement("li");
    item.classList.toggle("selected", reminder.id === selectedId);
    item.classList.toggle("done", reminder.triggered);
    item.textContent = reminder.label;
    item.title = reminder.label;
    item.addEventListener("click", () => {
      selectedId = reminder.id;
      render();
    });
    list.appendChild(item);
  }
}

async function reload(selectId) {
  reminders = await invoke("reminders_list");
  if (selectId !== undefined) selectedId = selectId;
  if (selectedId && !selection()) selectedId = null;
  render();
}

async function addReminder() {
  const content = el("contentInput").value.trim();
  const dueAt = el("timeInput").value;
  if (!content) {
    setStatus("请先填写提醒内容。", 4000);
    el("contentInput").focus();
    return;
  }
  if (!dueAt) {
    setStatus("请先选择提醒时间。", 4000);
    return;
  }
  try {
    reminders = await invoke("reminder_add", { dueAt, content });
    el("contentInput").value = "";
    selectedId = null;
    render();
    setStatus(`已添加提醒：${dueAt.replace("T", " ")} - ${content}`, 5000);
  } catch (exc) {
    setStatus(String(exc), 6000);
  }
}

async function setTriggered(triggered) {
  const current = selection();
  if (!current) {
    setStatus("请先在列表里选择一条提醒。", 4000);
    return;
  }
  reminders = await invoke("reminder_set_triggered", {
    id: current.id,
    triggered,
  });
  render();
  setStatus(triggered ? "已标记为完成。" : "已重新启用。", 3000);
}

async function deleteSelected() {
  const current = selection();
  if (!current) {
    setStatus("请先在列表里选择一条提醒。", 4000);
    return;
  }
  if (!window.confirm(`确定删除「${current.content}」？`)) return;
  reminders = await invoke("reminder_delete", { id: current.id });
  selectedId = null;
  render();
  setStatus("已删除。", 3000);
}

function showToast(text) {
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.textContent = `提醒到期：${text}`;
  document.body.appendChild(toast);
  window.setTimeout(() => toast.remove(), 6000);
}

async function showAbout() {
  const info = await invoke("about", { appName: "提醒工具" });
  el("aboutName").textContent = info.name;
  el("aboutVersion").textContent = `版本：${info.version}`;
  el("aboutLicense").textContent = info.license;
  el("aboutNotices").textContent = info.notices;
  el("aboutOverlay").classList.add("open");
}

el("addBtn").addEventListener("click", addReminder);
el("contentInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") addReminder();
});
el("doneBtn").addEventListener("click", () => setTriggered(true));
el("reopenBtn").addEventListener("click", () => setTriggered(false));
el("deleteBtn").addEventListener("click", deleteSelected);
el("stopBtn").addEventListener("click", async () => {
  await invoke("reminder_stop_alerting");
  setStatus("已停止闪烁。", 3000);
});
el("hideBtn").addEventListener("click", () => invoke("reminder_hide"));
el("exitBtn").addEventListener("click", () => invoke("reminder_quit"));
el("aboutBtn").addEventListener("click", showAbout);
el("aboutClose").addEventListener("click", () =>
  el("aboutOverlay").classList.remove("open")
);

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") el("aboutOverlay").classList.remove("open");
});

listen("reminder://changed", () => {
  reload();
});
listen("reminder://due", (event) => {
  const payload = event.payload || {};
  const text = (payload.contents || []).join("；") || payload.first || "";
  if (text) showToast(text);
  reload();
});

el("timeInput").value = toLocalInput(new Date(Date.now() + 5 * 60 * 1000));
reload();
