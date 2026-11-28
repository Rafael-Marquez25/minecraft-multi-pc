"use strict";

const byId = (id) => document.getElementById(id);
const settingsForm = byId("settings-form");
const addressForm = byId("address-form");
const createUserForm = byId("create-user-form");
const usersList = byId("users-list");
const resetUserForm = byId("reset-user-form");
const resetUserDialog = byId("reset-user-dialog");
const deleteUserForm = byId("delete-user-form");
const deleteUserDialog = byId("delete-user-dialog");
const adminOnly = document.querySelectorAll("[data-admin-only]");
const recoverDialog = byId("recover-dialog");
const recoverForm = byId("recover-form");
const gameState = byId("game-state");
const addressSelect = addressForm.elements.agent;
const gameConsole = byId("game-console");
const consoleOutput = byId("console-output");
const commandForm = byId("console-command");
const commandInput = commandForm.elements.command;
const commandButton = commandForm.querySelector("button");
const pairDetails = byId("device-pair");
const pairForm = byId("pair-form");
const hostMemoryForm = byId("host-memory-form");
const hostMemoryFields = hostMemoryForm.querySelector("fieldset");
const hostMemoryInput = hostMemoryForm.elements.memory_mib;
const resetHostMemory = byId("reset-host-memory");
const startButton = byId("start");
const worldSelect = byId("selected-world");
const worldsList = byId("worlds-list");
const worldDialog = byId("world-dialog");
const worldForm = byId("world-form");

const states = {
  idle: ["Parado", "Inicia la partida en el PC vinculado a este navegador."],
  starting: ["Iniciando", "El anfitrión prepara el mundo y arranca Minecraft."],
  running: ["En marcha", "Conéctate desde Minecraft Java a la dirección VPN que aparece abajo."],
  stopping: ["Deteniendo", "Minecraft está cerrando y guardando la partida en el anfitrión."],
  saving: ["Guardando", "El anfitrión está enviando el mundo al coordinador."],
  offline: ["Sin conexión", "La reserva sigue activa mientras el coordinador espera al anfitrión."],
  interrupted: ["Interrumpido", "Se requiere confirmar la recuperación."],
  failed: ["Error de inicio", "Revisa el error y vuelve a iniciar."],
};

const phases = {
  preparing: "Preparando el anfitrión",
  jar: "Descargando Minecraft de Mojang",
  world: "Descargando la copia del mundo",
  extracting: "Verificando y extrayendo el mundo",
  launching: "Arrancando Minecraft",
  stopping: "Cerrando Minecraft",
  packing: "Preparando la copia del mundo",
  uploading: "Subiendo la copia del mundo",
  verifying: "Verificando y guardando la copia",
  retrying: "Esperando para reintentar la subida",
};
const fallbackPhase = { starting: "preparing", stopping: "stopping", saving: "packing" };
const numbers = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 1 });
const saveDates = new Intl.DateTimeFormat("es-ES", { dateStyle: "short", timeStyle: "short" });
const consoleLimit = 2 * 64 * 1024;

let status = null;
let csrf = "";
let refreshNumber = 0;
let settingsDirty = false;
let addressDirty = false;
let hostMemoryDirty = false;
let signature = null;
let usersSignature = null;
let worldChoicesSignature = null;
let worldsSignature = null;
let terminal = null;

function feedback(id, message = "", error = false) {
  const node = byId(id);
  node.textContent = message;
  node.classList.toggle("error", error);
  if (id === "connection-error") node.hidden = !message;
}

async function request(route, method = "GET", body) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (csrf && method !== "GET") headers["X-CSRF-Token"] = csrf;
  const response = await fetch("/api/v1" + route, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.ok) return response;
  const details = await response.json().catch(() => ({}));
  const error = new Error(details.detail || "El panel no pudo completar esta acción.");
  error.status = response.status;
  throw error;
}

async function api(route, method, body) {
  return (await request(route, method, body)).json();
}

function bytesText(size) {
  const units = ["B", "KiB", "MiB", "GiB"];
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return numbers.format(size) + " " + units[unit];
}

function renderProgress(data) {
  const phase = data.progress?.phase || fallbackPhase[data.state];
  byId("game-progress").hidden = !phases[phase];
  if (!phase) return;
  const label = byId("progress-label");
  if (label.textContent !== phases[phase]) label.textContent = phases[phase];
  const bar = byId("progress-bar");
  const count = byId("progress-count");
  const { bytes = 0, total } = data.progress || {};
  if (["jar", "world", "uploading"].includes(phase) && total) {
    const percent = Math.min(100, Math.floor(bytes / total * 100));
    bar.value = percent;
    count.textContent = `${percent} % · ${bytesText(bytes)} / ${bytesText(total)}`;
  } else {
    bar.removeAttribute("value");
    count.textContent = bytes && phase !== "verifying" ? bytesText(bytes) : "";
  }
}

function resetConsole(run, open = false) {
  terminal = run ? { run, bytes: new Uint8Array(), start: 0, end: 0, live: true } : null;
  gameConsole.hidden = !run;
  gameConsole.open = open;
  consoleOutput.textContent = "";
  byId("console-older").hidden = true;
  byId("console-latest").hidden = true;
  byId("console-connection").hidden = true;
  commandForm.reset();
  feedback("command-feedback");
}

function atConsoleBottom() {
  return consoleOutput.scrollHeight - consoleOutput.clientHeight - consoleOutput.scrollTop < 8;
}

async function loadConsole(mode = "update") {
  const view = terminal;
  if (!view || view.loading || !gameConsole.open) return;
  if (mode === "update" && (!view.live || (view.loaded && !atConsoleBottom()))) return;
  const position = mode === "older" ? `?before=${view.start}`
    : mode === "update" && view.loaded ? `?after=${view.end}` : "";
  view.loading = true;
  try {
    const response = await request(`/runs/${view.run}/console${position}`);
    const bytes = new Uint8Array(await response.arrayBuffer());
    if (terminal !== view || !gameConsole.open) return;
    byId("console-connection").hidden = true;
    if (mode === "update" && view.loaded && (!bytes.length || !atConsoleBottom())) return;

    view.end = Number(response.headers.get("X-Log-End"));
    if (mode === "update" && view.loaded) {
      let cut = Math.max(0, view.bytes.length + bytes.length - consoleLimit);
      while (cut > 0 && (view.bytes[cut] & 0xc0) === 0x80) cut += 1;
      const retained = view.bytes.subarray(cut);
      view.bytes = new Uint8Array(retained.length + bytes.length);
      view.bytes.set(retained);
      view.bytes.set(bytes, retained.length);
    } else {
      view.bytes = bytes;
    }
    view.start = view.end - view.bytes.length;
    view.live = mode !== "older";
    view.loaded = true;

    consoleOutput.textContent = new TextDecoder().decode(view.bytes, { stream: true })
      || "Aún no hay salida de Minecraft.";
    consoleOutput.scrollTop = consoleOutput.scrollHeight;
    byId("console-older").hidden = view.start === 0;
    byId("console-latest").hidden = view.live;
  } catch {
    if (terminal === view) {
      const message = byId("console-connection");
      message.textContent = "Se interrumpió la lectura del registro. Vuelve a intentar la consulta.";
      message.hidden = false;
    }
  } finally {
    view.loading = false;
  }
}

function commandControls() {
  commandInput.disabled = status?.role !== "admin" || !status.console?.commands;
  commandButton.disabled = commandInput.disabled || Boolean(terminal?.pending || terminal?.sending);
}

async function checkCommand(view) {
  const pending = view.pending;
  if (!pending || pending.checking) return;
  pending.checking = true;
  try {
    const { status: outcome } = await api(`/runs/${view.run}/commands/${pending.id}`);
    if (view !== terminal || outcome === "pending") return;
    const written = outcome === "written";
    feedback("command-feedback", written
      ? (pending.stop ? "Detención solicitada." : "Comando entregado a Java.")
      : "No se pudo confirmar la entrega del comando.", !written);
    view.pending = null;
  } catch (error) {
    if (terminal === view && (error.status === 404 || Date.now() >= pending.deadline)) {
      feedback("command-feedback", "No se pudo confirmar la entrega del comando.", true);
      view.pending = null;
    }
  } finally {
    pending.checking = false;
    if (view === terminal) commandControls();
  }
}

function renderConsole(data) {
  const run = data.console?.run || null;
  if (run !== (terminal?.run || null)) resetConsole(run, data.state === "starting");
  byId("console-title").textContent = run ? "Consola de " + data.console.world : "Consola de Minecraft";
  commandControls();
  if (terminal) {
    loadConsole();
    checkCommand(terminal);
  }
}

function showLogin() {
  settingsDirty = addressDirty = hostMemoryDirty = false;
  status = null;
  resetConsole(null);
  csrf = "";
  byId("dashboard").hidden = true;
  byId("account-bar").hidden = true;
  byId("login-panel").hidden = false;
  byId("loading").hidden = true;
  byId("enrollment-wrap").hidden = true;
  byId("enrollment-code").textContent = "";
  byId("enrollment-manual").checked = false;
  byId("device-enrollment").open = false;
  pairForm.reset();
  pairDetails.open = false;
  feedback("pair-success");
  feedback("pair-feedback");
  feedback("enrollment-feedback");
  hostMemoryForm.reset();
  hostMemoryForm.hidden = true;
  feedback("host-memory-feedback");
  adminOnly.forEach((element) => { element.hidden = true; });
  clearUserManagement();
  clearWorldSelection();
  clearWorldManagement();
  if (recoverDialog.open) recoverDialog.close();
}

function clearUserManagement() {
  createUserForm.reset();
  resetUserForm.reset();
  if (resetUserDialog.open) resetUserDialog.close();
  if (deleteUserDialog.open) deleteUserDialog.close();
  usersList.replaceChildren();
  usersSignature = null;
  feedback("users-feedback");
}

function fillAddress() {
  const host = status.agents.find((entry) => entry.id === addressSelect.value);
  if (!addressDirty) addressForm.elements.address.value = host?.address || "";
  const locked = status.busy && host?.id === status.run?.agent;
  addressForm.elements.address.disabled = locked;
  addressForm.querySelector("button").disabled = locked;
}

function updateStartButton() {
  const paired = status?.agents.find((host) => host.id === status.paired);
  startButton.disabled = !worldSelect.value || hostMemoryFields.disabled || !paired?.online
    || !paired?.address || !paired?.world_options || !status.settings.eula;
}

function clearWorldSelection() {
  worldChoicesSignature = null;
  worldSelect.replaceChildren();
}

function renderWorldSelection(data) {
  const worlds = data.worlds.filter((world) => !world.archived);
  const choices = JSON.stringify(worlds.map(({ id, name }) => [id, name]));
  if (worldChoicesSignature !== choices) {
    const selected = worldSelect.value;
    const prompt = worlds.length ? "Selecciona un mundo" : "No hay mundos disponibles";
    worldSelect.replaceChildren(new Option(prompt, ""), ...worlds.map((world) => new Option(world.name, world.id)));
    if (worlds.some((world) => world.id === selected)) worldSelect.value = selected;
    else if (worlds.length === 1) worldSelect.value = worlds[0].id;
    worldChoicesSignature = choices;
  }
  worldSelect.disabled = !worlds.length;
  byId("world-picker").hidden = data.busy;
  byId("run-world-fact").hidden = !data.run?.world;
  byId("run-world").textContent = data.run?.world.name || "";
  const world = data.busy ? data.run?.world : worlds.find(({ id }) => id === worldSelect.value);
  byId("last-save").textContent = world ? saveText(world) : "—";
  updateStartButton();
}

function saveText(world) {
  return world.saved_at === null ? "Aún no hay una copia" : saveDates.format(world.saved_at * 1000);
}

function renderHostMemory(previous) {
  const memory = status.host_memory;
  hostMemoryForm.hidden = !memory;
  if (!memory || previous?.paired !== status.paired || previous?.user !== status.user) {
    hostMemoryDirty = false;
    feedback("host-memory-feedback");
  }
  if (!memory) return;
  if (!hostMemoryDirty) hostMemoryInput.value = memory.memory_mib ?? memory.default_mib;
  byId("host-memory-default").textContent = `El valor predeterminado de admin es ${memory.default_mib} MiB.`;
  resetHostMemory.disabled = memory.memory_mib === null && !hostMemoryDirty;
}

function render(data) {
  const previous = status;
  const previousState = status?.state;
  const previousRole = status?.role;
  status = data;
  csrf = data.csrf;
  const admin = data.role === "admin";
  adminOnly.forEach((element) => { element.hidden = !admin; });
  if (!admin && recoverDialog.open) recoverDialog.close();
  if (!admin && previousRole === "admin") {
    clearUserManagement();
    clearWorldManagement();
  }
  if (previous && previous.user !== data.user) clearWorldSelection();
  byId("loading").hidden = true;
  byId("login-panel").hidden = true;
  byId("dashboard").hidden = false;
  byId("account-bar").hidden = false;
  byId("account-name").textContent = data.user;

  const [label, description] = states[data.state];
  if (previousState !== data.state) {
    gameState.className = "state " + data.state;
    gameState.firstElementChild.textContent = label;
    feedback("game-feedback");
  }
  byId("state-help").textContent = data.run?.reason || description;
  renderProgress(data);
  renderConsole(data);
  byId("game-version").textContent = "Java Edition · " + data.settings.version;
  byId("active-host").textContent = data.busy && data.run ? data.run.host : "—";
  byId("endpoint-wrap").hidden = !data.run?.endpoint;
  byId("endpoint").textContent = data.run?.endpoint || "";
  const paired = data.agents.find((host) => host.id === data.paired);
  startButton.hidden = data.busy;
  renderWorldSelection(data);
  byId("stop").hidden = data.state !== "running";
  byId("recover").hidden = !admin || !["offline", "interrupted"].includes(data.state);
  if (!data.busy && !data.run?.reason) {
    if (!worldSelect.value) byId("state-help").textContent = worldSelect.disabled
      ? (admin ? "Crea o restaura un mundo para iniciar." : "El administrador debe habilitar un mundo para iniciar.")
      : "Elige el mundo que quieres iniciar.";
    else if (!paired) byId("state-help").textContent = "Vincula este navegador con un PC para iniciar.";
    else if (!paired.online) byId("state-help").textContent = "Inicia el agente del PC vinculado.";
    else if (!paired.address) byId("state-help").textContent = admin
      ? "Guarda la IPv4 VPN del PC vinculado."
      : "Pide al admin que configure la dirección del PC vinculado.";
    else if (!paired.world_options) byId("state-help").textContent = "Actualiza el agente de este PC para iniciar mundos.";
    else if (!data.settings.eula) byId("state-help").textContent = admin
      ? "Acepta y guarda la EULA en los ajustes."
      : "El admin debe aceptar la EULA de Minecraft antes de que puedas iniciar.";
  }
  byId("device-name").textContent = paired?.name || "Sin vincular";
  byId("device-help").textContent = paired
    ? (paired.online ? "Agente conectado" : "Agente sin conexión") + (paired.address ? " · " + paired.address : "")
    : "Vincula este navegador para ejecutar Minecraft en su PC.";
  pairDetails.classList.toggle("pairing-needed", !paired);
  pairDetails.querySelector("summary").textContent = paired ? "Cambiar vinculación" : "Vincular navegador";
  renderHostMemory(previous);

  if (admin) renderAdministration(data);
}

function userAction(label, account, operation) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.setAttribute("aria-label", `${label} de ${account.name}`);
  const dialog = byId(`${operation}-user-dialog`);
  const form = dialog.querySelector("form");
  button.addEventListener("click", () => {
    if (form.dataset.busy) return;
    form.dataset.account = account.id;
    byId(`${operation}-user-name`).textContent = account.name;
    feedback(`${operation}-user-feedback`);
    dialog.showModal();
  });
  return button;
}

function renderUsers(users) {
  const newSignature = JSON.stringify(users);
  if (usersSignature === newSignature) return;
  usersSignature = newSignature;
  byId("no-users").hidden = Boolean(users.length);
  usersList.hidden = !users.length;
  usersList.replaceChildren(...users.map((account) => {
    const item = document.createElement("li");
    const name = document.createElement("bdi");
    const actions = document.createElement("div");
    name.className = "user-name";
    name.textContent = account.name;
    actions.className = "actions";
    actions.append(
      userAction("Restablecer contraseña", account, "reset"),
      userAction("Eliminar cuenta", account, "delete"),
    );
    item.append(name, actions);
    return item;
  }));
}

function clearWorldManagement() {
  if (worldDialog.open) worldDialog.close();
  worldForm.reset();
  worldsList.replaceChildren();
  worldsSignature = null;
  feedback("worlds-feedback");
}

function lockWorldEditor(world) {
  const active = Boolean(world && status.busy && status.run?.world.id === world.id);
  byId("world-fields").disabled = active;
  byId("save-world").disabled = active;
  byId("world-active-help").hidden = !active;
  const locked = Boolean(world?.generation_locked);
  const structures = worldForm.elements.generate_structures;
  structures.disabled = locked;
  if (locked) structures.checked = world.options.generate_structures;
  byId("world-structures-help").textContent = locked
    ? "Fijada desde el primer arranque." : "Se fija en el primer arranque.";
}

function openWorldEditor(world) {
  const fields = worldForm.elements;
  worldForm.reset();
  worldForm.dataset.world = world?.id || "";
  byId("world-dialog-title").textContent = world ? "Editar mundo" : "Crear mundo";
  byId("save-world").textContent = world ? "Guardar mundo" : "Crear mundo";
  fields.seed.readOnly = Boolean(world);
  const preserve = fields.pvp.querySelector('[value="preserve"]');
  preserve.hidden = world?.options.pvp !== null;
  if (world) {
    fields.name.value = world.name;
    fields.seed.value = world.options.seed;
    fields.gamemode.value = world.options.gamemode;
    fields.difficulty.value = world.options.difficulty;
    fields.max_players.value = world.options.max_players;
    fields.hardcore.checked = world.options.hardcore;
    fields.generate_structures.checked = world.options.generate_structures;
    fields.pvp.value = world.options.pvp === null ? "preserve" : String(world.options.pvp);
  }
  lockWorldEditor(world);
  feedback("world-feedback");
  worldDialog.showModal();
}

function renderWorldManagement(data) {
  if (worldDialog.open) lockWorldEditor(data.worlds.find(({ id }) => id === worldForm.dataset.world));
  const active = data.busy ? data.run?.world.id : null;
  const signature = JSON.stringify([active, data.worlds]);
  if (worldsSignature === signature) return;
  worldsSignature = signature;
  byId("no-worlds").hidden = Boolean(data.worlds.length);
  worldsList.hidden = !data.worlds.length;
  worldsList.replaceChildren(...data.worlds.map((world) => {
    const item = document.createElement("li");
    const details = document.createElement("div");
    const name = document.createElement("bdi");
    name.className = "user-name";
    name.textContent = world.name;
    const copy = document.createElement("p");
    copy.className = "muted";
    const state = world.archived ? "Archivado · " : active === world.id ? "En uso · " : "";
    copy.textContent = state + saveText(world);
    details.append(name, copy);
    const controls = document.createElement("div");
    controls.className = "actions";
    const edit = document.createElement("button");
    const archive = document.createElement("button");
    edit.type = archive.type = "button";
    edit.textContent = "Editar";
    archive.textContent = world.archived ? "Restaurar" : "Archivar";
    edit.setAttribute("aria-label", "Editar " + world.name);
    archive.setAttribute("aria-label", archive.textContent + " " + world.name);
    edit.disabled = archive.disabled = active === world.id;
    edit.addEventListener("click", () => openWorldEditor(world));
    action(archive, "click", "worlds-feedback", async () => {
      await api("/worlds/" + world.id, "PATCH", { archived: !world.archived });
      await refresh();
      if (status?.role === "admin") {
        feedback("worlds-feedback", world.archived ? "Mundo restaurado." : "Mundo archivado.");
      }
    });
    controls.append(edit, archive);
    item.append(details, controls);
    return item;
  }));
}

function renderAdministration(data) {
  renderUsers(data.users);
  renderWorldManagement(data);
  if (!settingsDirty) {
    for (const [name, value] of Object.entries(data.settings)) {
      const input = settingsForm.elements.namedItem(name);
      if (input.type === "checkbox") input.checked = value;
      else input.value = value;
    }
  }
  byId("settings-fields").disabled = data.busy;
  byId("settings-help").hidden = !data.busy;
  byId("network-range").textContent = "Red de pruebas " + data.network;
  addressForm.hidden = !data.agents.length;
  byId("no-agents").hidden = Boolean(data.agents.length);
  const newSignature = JSON.stringify(data.agents.map(({ id, name }) => [id, name]));
  if (signature !== newSignature) {
    const selected = addressSelect.value || data.paired;
    addressSelect.replaceChildren(...data.agents.map((host) => new Option(host.name, host.id)));
    if (data.agents.some((host) => host.id === selected)) addressSelect.value = selected;
    signature = newSignature;
  }
  fillAddress();
}

async function refresh() {
  const number = ++refreshNumber;
  const message = byId("connection-error");
  try {
    const data = await api("/status");
    if (number !== refreshNumber) return;
    render(data);
    message.hidden = true;
  } catch (error) {
    if (number !== refreshNumber) return;
    if (error.status === 401) {
      showLogin();
      message.hidden = true;
    } else {
      byId("loading").hidden = true;
      message.textContent = "No se pudo consultar el coordinador. El panel volverá a intentarlo.";
      message.hidden = false;
    }
  }
}

function action(node, eventName, messageId, callback) {
  node.addEventListener(eventName, async (event) => {
    event.preventDefault();
    if (node.dataset.busy) return;
    node.dataset.busy = "true";
    node.setAttribute("aria-busy", "true");
    feedback(messageId);
    try {
      await callback(event);
    } catch (error) {
      feedback(messageId, error.message, true);
    } finally {
      delete node.dataset.busy;
      node.removeAttribute("aria-busy");
    }
  });
}

action(byId("login-form"), "submit", "login-error", async () => {
  const form = byId("login-form");
  await api("/login", "POST", {
    name: form.elements.name.value,
    password: form.elements.password.value,
  });
  form.reset();
  await refresh();
});

action(byId("logout"), "click", "connection-error", async () => {
  await api("/logout", "POST");
  refreshNumber += 1;
  showLogin();
});

action(startButton, "click", "game-feedback", async () => {
  await api("/start", "POST", { world_id: worldSelect.value });
  await refresh();
});
worldSelect.addEventListener("change", () => render(status));

action(byId("stop"), "click", "game-feedback", async () => {
  await api("/runs/" + status.run.id + "/stop", "POST");
  await refresh();
});

gameConsole.addEventListener("toggle", () => loadConsole());
byId("console-older").addEventListener("click", () => loadConsole("older"));
byId("console-latest").addEventListener("click", () => loadConsole("latest"));
commandForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const view = terminal;
  const command = commandInput.value.trim();
  if (!view || commandButton.disabled || !command) return;
  view.sending = true;
  commandControls();
  feedback("command-feedback", "Enviando comando…");
  try {
    const { id } = await api(`/runs/${view.run}/commands`, "POST", { command });
    if (view !== terminal) return;
    if (commandInput.value.trim() === command) commandForm.reset();
    const normalized = command.replace(/^\/\s*/, "");
    const stop = ["stop", "minecraft:stop"].includes(normalized);
    view.pending = { id, stop, deadline: Date.now() + 35000 };
    checkCommand(view);
  } catch (error) {
    if (view === terminal) {
      const message = error.status && error.status < 500 ? error.message : "No se pudo confirmar el envío del comando.";
      feedback("command-feedback", message, true);
    }
  } finally {
    view.sending = false;
    if (view === terminal) commandControls();
  }
});

let recoveryRun = null;
byId("recover").addEventListener("click", () => {
  recoveryRun = status.run.id;
  recoverForm.reset();
  feedback("recover-feedback");
  byId("recover-title").textContent = "Recuperar " + status.run.world.name;
  byId("recover-copy").textContent = status.run.world.saved_at
    ? "Al volver a iniciar este mundo se usará su última copia. Se pueden perder los cambios posteriores."
    : "Este mundo todavía no tiene una copia central. Se generará de nuevo en el próximo arranque.";
  recoverDialog.showModal();
});
byId("cancel-recover").addEventListener("click", () => recoverDialog.close());
action(recoverForm, "submit", "recover-feedback", async () => {
  await api("/runs/" + recoveryRun + "/recover", "POST", { confirmed: recoverForm.elements.confirmed.checked });
  recoverDialog.close();
  await refresh();
  feedback("game-feedback", "Reserva liberada. Ya puedes iniciar desde otro PC.");
});

action(pairForm, "submit", "pair-feedback", async () => {
  feedback("pair-success");
  try {
    await api("/pair", "POST", { code: pairForm.elements.code.value.trim() });
  } catch (error) {
    if (error.status === 400) error.message += " Genera otro código en este PC y vuelve a intentarlo.";
    throw error;
  }
  pairForm.reset();
  pairDetails.open = false;
  await refresh();
  if (status?.role === "admin") {
    addressDirty = false;
    addressSelect.value = status.paired;
    fillAddress();
  }
  if (status) feedback("pair-success", "Navegador vinculado.");
});

hostMemoryInput.addEventListener("input", () => {
  hostMemoryDirty = true;
  resetHostMemory.disabled = false;
  feedback("host-memory-feedback");
});

action(hostMemoryForm, "submit", "host-memory-feedback", async (event) => {
  const agent = status.paired;
  const session = csrf;
  const memoryMib = event.submitter === resetHostMemory ? null : hostMemoryInput.valueAsNumber;
  hostMemoryFields.disabled = true;
  updateStartButton();
  try {
    await api(`/agents/${agent}/memory`, "PUT", { memory_mib: memoryMib });
    if (csrf !== session || status?.paired !== agent) return;
    hostMemoryDirty = false;
    await refresh();
    if (csrf === session && status?.paired === agent) {
      feedback("host-memory-feedback", memoryMib === null
        ? "Se usará la RAM predeterminada en el próximo arranque."
        : "RAM guardada para el próximo arranque.");
    }
  } finally {
    hostMemoryFields.disabled = false;
    updateStartButton();
  }
});

action(byId("enrollment"), "click", "enrollment-feedback", async () => {
  const automaticAddress = !byId("enrollment-manual").checked;
  const { code } = await api("/enrollment-code", "POST", { automatic_address: automaticAddress });
  byId("enrollment-code").textContent = code;
  byId("enrollment-wrap").hidden = false;
  feedback("enrollment-feedback", automaticAddress
    ? "Pega el código en el PC anfitrión para registrar su IPv4 VPN."
    : "Después del registro, guarda la IPv4 del PC en «Red de los anfitriones».");
});

function copy(button, source, messageId) {
  action(byId(button), "click", messageId, async () => {
    await navigator.clipboard.writeText(byId(source).textContent);
    feedback(messageId, "Copiado al portapapeles.");
  });
}
copy("copy-endpoint", "endpoint", "game-feedback");
copy("copy-enrollment", "enrollment-code", "enrollment-feedback");

function confirmedPassword(form) {
  const { password, confirmation } = form.elements;
  if (password.value !== confirmation.value) throw new Error("Las contraseñas no coinciden.");
  return password.value;
}

action(createUserForm, "submit", "users-feedback", async () => {
  const name = createUserForm.elements.username.value.trim();
  if (!name) throw new Error("Introduce un nombre de usuario.");
  const account = await api("/accounts", "POST", { name, password: confirmedPassword(createUserForm) });
  createUserForm.reset();
  await refresh();
  if (status?.role === "admin") feedback("users-feedback", `Cuenta ${account.name} creada.`);
});

byId("cancel-reset-user").addEventListener("click", () => resetUserDialog.close());
byId("cancel-delete-user").addEventListener("click", () => deleteUserDialog.close());
resetUserDialog.addEventListener("close", () => resetUserForm.reset());

action(resetUserForm, "submit", "reset-user-feedback", async () => {
  await api(`/accounts/${resetUserForm.dataset.account}/password`, "PUT", {
    password: confirmedPassword(resetUserForm),
  });
  resetUserForm.reset();
  resetUserDialog.close();
  if (status?.role === "admin") feedback("users-feedback", "Contraseña actualizada.");
});

action(deleteUserForm, "submit", "delete-user-feedback", async () => {
  const name = byId("delete-user-name").textContent;
  await api(`/accounts/${deleteUserForm.dataset.account}`, "DELETE");
  deleteUserDialog.close();
  await refresh();
  if (status?.role === "admin") {
    feedback("users-feedback", `Cuenta ${name} eliminada.`);
    createUserForm.elements.username.focus();
  }
});

byId("new-world").addEventListener("click", () => openWorldEditor());
byId("cancel-world").addEventListener("click", () => worldDialog.close());
action(worldForm, "submit", "world-feedback", async () => {
  const fields = worldForm.elements;
  const id = worldForm.dataset.world;
  const options = {
    name: fields.name.value.trim(),
    difficulty: fields.difficulty.value,
    max_players: fields.max_players.valueAsNumber,
    gamemode: fields.gamemode.value,
    hardcore: fields.hardcore.checked,
  };
  if (fields.pvp.value !== "preserve") options.pvp = fields.pvp.value === "true";
  if (!fields.generate_structures.disabled) options.generate_structures = fields.generate_structures.checked;
  if (!id) options.seed = fields.seed.value;
  await api(id ? "/worlds/" + id : "/worlds", id ? "PATCH" : "POST", options);
  worldDialog.close();
  await refresh();
  if (status?.role === "admin") feedback("worlds-feedback", id ? "Mundo actualizado." : "Mundo creado.");
});

settingsForm.addEventListener("input", () => { settingsDirty = true; });
action(settingsForm, "submit", "settings-feedback", async () => {
  const input = settingsForm.elements;
  await api("/settings", "PUT", {
    version: input.version.value,
    memory_mib: input.memory_mib.valueAsNumber,
    port: input.port.valueAsNumber,
    eula: input.eula.checked,
  });
  settingsDirty = false;
  await refresh();
  feedback("settings-feedback", "Ajustes guardados.");
});

addressSelect.addEventListener("change", () => {
  addressDirty = false;
  fillAddress();
  feedback("network-feedback");
});
addressForm.elements.address.addEventListener("input", () => { addressDirty = true; });
action(addressForm, "submit", "network-feedback", async () => {
  await api("/agents/" + addressSelect.value + "/address", "PUT", {
    address: addressForm.elements.address.value.trim(),
  });
  addressDirty = false;
  await refresh();
  feedback("network-feedback", "Dirección guardada.");
});

refresh();
setInterval(refresh, 2500);
