/* EROFS 解析器：环境检测、选择路径、开始解包、日志与进度。 */
const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;

const el = (id) => document.getElementById(id);
const log = el("log");
const statusBar = el("status");
const overlay = el("dropOverlay");

function setStatus(message) {
  statusBar.textContent = message;
}

function appendLog(line) {
  log.textContent += `${line}\n`;
  log.scrollTop = log.scrollHeight;
}

function renderEnv(env) {
  const fsck = env.fsck || "缺少 fsck.erofs";
  const cygwin = env.cygwin || "缺少 cygwin.dll";
  el("runtime").textContent = `运行环境：${fsck} | ${cygwin}`;
}

function renderState(snapshot) {
  el("extractBtn").disabled = Boolean(snapshot.busy);
  if (snapshot.status) setStatus(snapshot.status);
}

async function refreshEnv() {
  try {
    renderEnv(await invoke("erofs_env"));
  } catch (exc) {
    el("runtime").textContent = `运行环境检测失败：${exc}`;
  }
}

async function chooseImage() {
  const path = await invoke("erofs_pick_image");
  if (!path) return;
  el("imageInput").value = path;
  el("outputInput").value = await invoke("erofs_default_output", { image: path });
}

async function chooseOutput() {
  const path = await invoke("erofs_pick_output");
  if (!path) return;
  el("outputInput").value = path;
}

async function extract() {
  const image = el("imageInput").value.trim();
  if (!image) {
    setStatus("请先选择一个 IMG 文件。");
    return;
  }
  let output = el("outputInput").value.trim();
  if (!output) {
    output = await invoke("erofs_default_output", { image });
    el("outputInput").value = output;
  }
  try {
    const snapshot = await invoke("erofs_start", {
      items: [{ image, output }],
    });
    renderState(snapshot);
  } catch (exc) {
    setStatus(String(exc));
    appendLog(String(exc));
  }
}

async function showAbout() {
  try {
    const info = await invoke("about", { appName: "EROFS 解析器" });
    el("aboutName").textContent = info.name;
    el("aboutVersion").textContent = `版本：${info.version}`;
    el("aboutLicense").textContent = info.license;
    el("aboutNotices").textContent = info.notices;
    el("aboutOverlay").classList.add("open");
  } catch (exc) {
    setStatus(String(exc));
  }
}

el("imageBtn").addEventListener("click", chooseImage);
el("outputBtn").addEventListener("click", chooseOutput);
el("extractBtn").addEventListener("click", extract);
el("aboutBtn").addEventListener("click", showAbout);
el("aboutClose").addEventListener("click", () =>
  el("aboutOverlay").classList.remove("open")
);

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") el("aboutOverlay").classList.remove("open");
});

listen("erofs://log", (event) => appendLog(String(event.payload)));
listen("erofs://state", (event) => {
  renderState(event.payload);
});
listen("erofs://clear", () => {
  log.textContent = "";
});
listen("erofs://env", (event) => renderEnv(event.payload));
listen("erofs://drag", (event) => {
  overlay.classList.toggle("active", Boolean(event.payload));
});

refreshEnv();
invoke("erofs_state")
  .then((snapshot) => {
    renderState(snapshot);
  })
  .catch(() => {});
setStatus("就绪：把 IMG 文件或文件夹拖到窗口即可开始解析。");
