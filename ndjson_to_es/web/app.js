const $ = (id) => document.getElementById(id);
let busy = false;
let lastLogged = "";
let filesUploading = false;
let settingsSaveTimer = null;
let settingsInitialized = false;
let appConnectionLost = false;

function settingsPayload() {
  return {
	es_url: $("es-url").value.trim(),
	index: $("index-name").value.trim(),
	auth_mode: $("auth-mode").value,
	verify_tls: $("verify-tls").checked,
	batch_size: Number($("batch-size").value),
	kibana_url: $("kibana-url").value.trim(),
	data_view_pattern: $("data-view-pattern").value.trim()
  };
}
function operationPayload() {
  return {...settingsPayload(), username: $("auth-username")?.value || "", password: $("auth-password")?.value || "", api_key: $("auth-api-key")?.value || ""};
}
async function request(path, options = {}) {
  const response = await fetch(path, {credentials: "same-origin", ...options});
  const type = response.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await response.json() : {};
  if (!response.ok) throw new Error(data.error || `Ошибка HTTP ${response.status}`);
  return data;
}
async function post(path, payload) {
  return request(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
}
function toast(message, type = "") {
  const node = document.createElement("div");
  node.className = `toast ${type}`;
  node.textContent = message;
  $("toast-stack").append(node);
  window.setTimeout(() => node.remove(), 5000);
}
function addLog(message, type = "") {
  if (!message || message === lastLogged) return;
  lastLogged = message;
  const feed = $("activity-feed");
  feed.querySelector(".empty-log")?.remove();
  const row = document.createElement("div");
  row.className = `log-item ${type}`;
  const dot = document.createElement("span");
  dot.className = "log-dot";
  const text = document.createElement("span");
  const time = document.createElement("span");
  time.className = "log-time";
  time.textContent = new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});
  text.append(time, document.createTextNode(message));
  row.append(dot, text);
  feed.prepend(row);
  while (feed.children.length > 50) feed.lastElementChild.remove();
}
function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} МБ`;
  return `${(bytes / 1024 ** 3).toFixed(2)} ГБ`;
}
function drawFiles(files) {
  const list = $("file-list");
  list.replaceChildren();
  for (const file of files) {
	const row = document.createElement("div");
	row.className = "file-row";
	const type = document.createElement("span");
	type.className = "file-type";
	type.textContent = "NDJ";
	const meta = document.createElement("span");
	meta.className = "file-meta";
	const name = document.createElement("span");
	name.className = "file-name";
	name.textContent = file.name;
	const size = document.createElement("span");
	size.className = "file-size";
	size.textContent = formatSize(file.size);
	meta.append(name, size);
	const state = document.createElement("span");
	state.className = `file-state ${file.complete ? "" : "pending"}`;
	state.textContent = file.complete ? "Готов" : "Передача…";
	row.append(type, meta, state);
	list.append(row);
  }
  $("file-count").textContent = `${files.length} ${files.length === 1 ? "файл" : files.length >= 2 && files.length <= 4 ? "файла" : "файлов"}`;
  $("remove-files-button").disabled = files.length === 0 || busy || filesUploading;
  $("upload-button").disabled = !files.length || busy || filesUploading || files.some((file) => !file.complete);
}
function setBusy(value, label, cancellable = false) {
  busy = value;
  $("check-button").disabled = value;
  $("upload-button").disabled = value || filesUploading;
  $("create-view-button").disabled = value;
  $("create-dashboard-button").disabled = value;
  $("browse-button").disabled = value || filesUploading;
  $("remove-files-button").disabled = value || filesUploading || $("file-list").children.length === 0;
  $("cancel-button").disabled = !value || !cancellable;
  $("status-badge").classList.toggle("active", value);
  if (label) $("status-text").textContent = label;
}
function paintState(state) {
  if (!settingsInitialized) {
	const s = state.settings;
	$("es-url").value = s.es_url || "http://localhost:9200";
	$("index-name").value = s.index || "";
	$("auth-mode").value = s.auth_mode || "none";
	$("verify-tls").checked = s.verify_tls !== false;
	$("batch-size").value = s.batch_size || 200;
	$("kibana-url").value = s.kibana_url || "http://localhost:5601";
	$("data-view-pattern").value = s.data_view_pattern || "";
	settingsInitialized = true;
  }
  drawFiles(state.files);
  $("success-count").textContent = state.success;
  $("error-count").textContent = state.errors;
  const percent = state.bytes_total ? Math.min(100, Math.round(state.bytes_done * 100 / state.bytes_total)) : 0;
  $("progress-percent").textContent = `${percent}%`;
  $("overall-progress").style.width = `${percent}%`;
  $("current-file").textContent = state.current_file ? `Обрабатывается: ${state.current_file}` : (state.status || "Ожидает запуска");
  const links = $("dashboard-links");
  if (Array.isArray(state.dashboard_links)) {
    const existing = new Set([...links.querySelectorAll("a")].map((link) => link.href));
    for (const dashboard of state.dashboard_links) {
      if (existing.has(dashboard.url)) continue;
      const link = document.createElement("a");
      link.className = "dashboard-link";
      link.href = dashboard.url;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = `Открыть: ${dashboard.title} ↗`;
      links.append(link);
    }
  }
  const report = state.report_available;
  $("open-report").classList.toggle("disabled", !report);
  $("download-report").classList.toggle("disabled", !report);
  $("status-text").textContent = state.status || "Готово";
  $("status-badge").classList.toggle("active", state.busy);
  $("status-badge").classList.toggle("done", !state.busy && state.success > 0);
  $("cancel-button").disabled = !state.can_cancel;
  if (state.last_message) addLog(state.last_message, /ошибк|отклон|не удалось/i.test(state.last_message) ? "error" : "");
  if (!state.busy && busy) {
	setBusy(false, state.status);
	const secret = $("auth-password") || $("auth-api-key");
	if (secret) secret.value = "";
  }
}
async function refreshState() {
  try {
    paintState(await request("/api/state"));
    appConnectionLost = false;
  } catch (error) {
    if (!appConnectionLost) toast(`Соединение с приложением потеряно: ${error.message}`, "error");
    appConnectionLost = true;
  }
}
async function saveSettings() {
  await post("/api/settings", settingsPayload());
}
function scheduleSettingsSave() {
  window.clearTimeout(settingsSaveTimer);
  settingsSaveTimer = window.setTimeout(async () => {
    try {
      await saveSettings();
    } catch (error) {
      toast(`Не удалось сохранить настройки: ${error.message}`, "error");
    }
  }, 700);
}
async function runOperation(path, label) {
  try {
	await saveSettings();
	const result = await post(path, operationPayload());
	setBusy(true, label, path === "/api/import");
	addLog(`${label} запущена`);
	return result;
  } catch (error) {
	toast(error.message, "error");
	addLog(error.message, "error");
	const secret = $("auth-password") || $("auth-api-key");
	if (secret) secret.value = "";
	return null;
  }
}
function showAuthFields() {
  const container = $("auth-fields");
  container.replaceChildren();
  const mode = $("auth-mode").value;
  const definitions = mode === "basic" ? [["Логин", "auth-username", "text"], ["Пароль", "auth-password", "password"]] : mode === "api_key" ? [["API key", "auth-api-key", "password"]] : [];
  for (const [label, id, type] of definitions) {
	const wrapper = document.createElement("label");
	wrapper.className = "field";
	const title = document.createElement("span");
	title.textContent = label;
	const inputWrap = document.createElement("div");
	inputWrap.className = "input-wrap";
	const input = document.createElement("input");
	input.id = id;
	input.type = type;
	input.autocomplete = type === "password" ? "new-password" : "username";
	input.placeholder = type === "password" ? "Будет использовано только в этой сессии" : label;
	inputWrap.append(input);
	wrapper.append(title, inputWrap);
	container.append(wrapper);
  }
}
async function transferFile(file) {
  const started = await post("/api/files/start", {name: file.name});
  const chunkSize = 1024 * 1024;
  let offset = 0;
  while (offset < file.size) {
	const chunk = await file.slice(offset, Math.min(offset + chunkSize, file.size)).arrayBuffer();
	const response = await fetch(`/api/files/${started.id}/chunk`, {
	  method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/octet-stream", "X-File-Offset": String(offset)}, body: chunk
	});
	const payload = await response.json();
	if (!response.ok) throw new Error(payload.error || `Не удалось передать ${file.name}`);
	offset += chunk.byteLength;
	const percent = Math.floor(offset * 100 / file.size);
	$("upload-progress-fill").style.width = `${percent}%`;
	$("upload-progress-value").textContent = `${percent}%`;
	$("upload-progress-text").textContent = `${file.name} · ${formatSize(offset)} / ${formatSize(file.size)}`;
  }
  await post(`/api/files/${started.id}/finish`, {});
}
async function addFiles(fileList) {
  const selected = [...fileList];
  if (!selected.length) return;
  filesUploading = true;
  $("upload-progress-wrap").classList.remove("hidden");
  $("browse-button").disabled = true;
  try {
	for (const file of selected) {
	  if (!file.name.toLowerCase().endsWith(".ndjson")) throw new Error(`${file.name}: выберите файл с расширением .ndjson`);
	  if (file.size === 0) throw new Error(`${file.name}: файл пуст`);
	  await transferFile(file);
	  addLog(`Добавлен файл ${file.name} (${formatSize(file.size)})`);
	}
	toast(`Готово: добавлено файлов — ${selected.length}`, "success");
  } catch (error) {
	toast(error.message, "error");
	addLog(error.message, "error");
  } finally {
	filesUploading = false;
	$("file-input").value = "";
	$("upload-progress-wrap").classList.add("hidden");
	$("upload-progress-fill").style.width = "0%";
	$("browse-button").disabled = false;
	await refreshState();
  }
}
$("auth-mode").addEventListener("change", () => { showAuthFields(); scheduleSettingsSave(); });
for (const id of ["es-url", "index-name", "verify-tls", "batch-size", "kibana-url", "data-view-pattern"]) {
  $(id).addEventListener("input", scheduleSettingsSave);
  $(id).addEventListener("change", scheduleSettingsSave);
}
$("browse-button").addEventListener("click", (event) => { event.stopPropagation(); $("file-input").click(); });
$("drop-zone").addEventListener("click", (event) => { if (event.target.id !== "browse-button") $("file-input").click(); });
$("drop-zone").addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") $("file-input").click(); });
$("file-input").addEventListener("change", (event) => addFiles(event.target.files));
$("drop-zone").addEventListener("dragover", (event) => { event.preventDefault(); $("drop-zone").classList.add("drag-over"); });
$("drop-zone").addEventListener("dragleave", () => $("drop-zone").classList.remove("drag-over"));
$("drop-zone").addEventListener("drop", (event) => { event.preventDefault(); $("drop-zone").classList.remove("drag-over"); addFiles(event.dataTransfer.files); });
$("check-button").addEventListener("click", () => runOperation("/api/check", "Проверка подключения"));
$("upload-button").addEventListener("click", () => {
  if (!$("file-list").children.length) {
	toast("Добавьте хотя бы один NDJSON-файл.", "error");
	return;
  }
  runOperation("/api/import", "Импорт");
});
$("create-view-button").addEventListener("click", () => runOperation("/api/dataview", "Создание Data View"));
$("create-dashboard-button").addEventListener("click", () => runOperation("/api/dashboards", "Создание двух дашбордов"));
$("cancel-button").addEventListener("click", async () => {
  try { await post("/api/cancel", {}); $("cancel-button").disabled = true; toast("Запрос на отмену отправлен"); }
  catch (error) { toast(error.message, "error"); }
});
$("remove-files-button").addEventListener("click", async () => {
  try { await post("/api/files/remove", {}); await refreshState(); }
  catch (error) { toast(error.message, "error"); }
});
$("clear-log").addEventListener("click", () => { $("activity-feed").innerHTML = '<div class="empty-log"><span>✦</span><p>Здесь появятся события импорта</p></div>'; lastLogged = ""; });
showAuthFields();
refreshState();
window.setInterval(refreshState, 700);
