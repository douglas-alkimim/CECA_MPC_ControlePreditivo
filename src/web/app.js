"use strict";

const $ = (id) => document.getElementById(id);
const controllerNames = {
  dmc_irrestrito: "DMC irrestrito",
  dmc_restrito: "DMC restrito",
  gpc_irrestrito: "GPC irrestrito",
  gpc_restrito: "GPC restrito",
};
const constrainedFamilies = {dmc_restrito: "dmc", gpc_restrito: "gpc"};
const sourceNames = {simulacao: "Simulação", arduino: "Arduino"};
const categories = ["u", "du", "y"];
const decimals = new Intl.NumberFormat("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const axisNumbers = new Intl.NumberFormat("pt-BR", {maximumFractionDigits: 2});

let state;
let stateReceivedAt = 0;
let online = false;
let busy = false;
let stopping = false;
let readingPorts = false;
let modeDraft = false;
let commandDraft = false;
let setpointDraft = false;
const profileDrafts = new Map();
let stream;
let polling;

function setText(id, text) {
  const element = $(id);
  const formatted = text === null || text === undefined ? "—" : String(text);
  if (element.textContent !== formatted) element.textContent = formatted;
}

function number(value, format = decimals) {
  return Number.isFinite(value) ? format.format(value) : "—";
}

function showNotice(id, message) {
  $(id).hidden = !message;
  if (message) setText(id, message);
}

function setConnection(available) {
  online = available;
  if (state) renderState();
  updateControls();
}

function receiveState(next) {
  if (Number.isFinite(next.revisao) && state && next.revisao < state.revisao) return;
  const changedSession = state && next.execucao_id !== state.execucao_id;
  const changedMode = state && next.modo !== state.modo;
  if (changedSession || changedMode) {
    modeDraft = false;
    commandDraft = false;
    setpointDraft = false;
  }
  state = next;
  stateReceivedAt = performance.now();
  setConnection(true);
}

function updateAge() {
  const age = state?.idade_amostra_s;
  const hasAge = Number.isFinite(age);
  const currentAge = hasAge ? number(age + (performance.now() - stateReceivedAt) / 1000) : "—";
  const rows = state?.telemetria ?? [];
  const stale = hasAge && rows.at(-1)?.amostra_valida === false;
  $("sample-age").dataset.state = stale ? "stale" : "current";
  setText("sample-age", hasAge ? `${currentAge} s${stale ? " · inválida" : ""}` : null);
}

function renderState() {
  const rows = state.telemetria ?? [];
  const latest = rows.at(-1);
  $("connection-state").dataset.state = online && state.conectado ? "on" : "off";
  $("connection-state").dataset.acting = String(Boolean(online && state.atuando));
  let connection = "Desconectada";
  if (!online) connection = "Painel sem comunicação";
  else if (state.conectado) connection = state.atuando ? "Conectada · atuando" : "Conectada · em espera";
  setText("connection-state", connection);
  const origin = sourceNames[state.origem];
  setText("data-source", origin && state.porta ? `${origin} · ${state.porta}` : origin);
  setText("mode-state", state.modo === "fechada" ? "Malha fechada" : "Malha aberta");
  setText("controller-state", controllerNames[state.controlador]);
  setText("pv-value", number(latest?.pv_ma));
  setText("command-value", number(latest?.u_confirmado_v));
  setText("pwm-value", `PWM ${latest?.pwm ?? "—"}`);
  setText("adc-value", latest?.adc_bruto);
  setText("sequence-value", latest?.sequencia);
  setText("session-id", state.execucao_id);
  setText("session-path", state.pasta_sessao);
  const event = state.ultimo_evento;
  const severity = (event?.severidade ?? "info").toLowerCase();
  const severityNames = {aviso: "warning", erro: "error", critica: "critical"};
  $("event-strip").dataset.severity = severityNames[severity] ?? severity;
  const initial = state.conectado ? "Aguardando o próximo ciclo." : "Selecione a origem para iniciar.";
  setText("event-message", event?.mensagem ?? initial);
  setText("event-code", event?.codigo);
  $("event-code").hidden = !event?.codigo;
  showNotice("log-error", state.erro_registro);

  if (state.conectado && state.origem) $("source").value = state.origem;
  if (!modeDraft) {
    $("mode").value = state.modo;
    if (controllerNames[state.controlador]) $("controller").value = state.controlador;
  }
  if (!commandDraft) $("manual-command").value = inputNumber(latest?.u_confirmado_v);
  if (!setpointDraft) $("setpoint").value = inputNumber(latest?.sp_ma);
  loadProfile();
  updateAge();
  drawCharts(rows);
}

function inputNumber(value) {
  if (!Number.isFinite(value)) return "";
  return String(Number(value.toFixed(4)));
}

function updateControls() {
  const source = $("source").value;
  const connected = Boolean(state?.conectado);
  const closed = state?.modo === "fechada";
  const available = Boolean(online && state && !busy && !stopping);
  const arduino = source === "arduino";
  const port = $("port-manual").value.trim() || $("port-list").value;
  const selectedClosed = $("mode").value === "fechada";
  $("source").disabled = connected || busy;
  $("arduino-fields").hidden = !arduino;
  $("port-list").disabled = connected || busy;
  $("port-manual").disabled = connected || busy;
  $("refresh-ports").disabled = !online || readingPorts || busy;
  $("connect").disabled = !available || connected || !source || (arduino && !port);
  setText("connect", source === "simulacao" ? "Iniciar simulação" : "Conectar");
  $("disconnect").disabled = !available || !connected;
  $("stop").disabled = !online || !connected || stopping;
  $("mode").disabled = !available || !connected;
  $("controller-field").hidden = !selectedClosed;
  $("controller").disabled = !available || !connected || closed;
  $("apply-mode").disabled = !available || !connected || !modeDraft;
  $("manual-command").disabled = !available || !connected || closed;
  $("apply-command").disabled = $("manual-command").disabled;
  $("setpoint").disabled = !available || !connected || !closed;
  $("apply-setpoint").disabled = $("setpoint").disabled;
  $("profile-fields").disabled = !available || closed;
  setText("profile-status", closed ? "Edição bloqueada em malha fechada." : "Editáveis em malha aberta.");
  $("softness-row").hidden = !$("y-enabled").checked;
  $("penalty-field").hidden = $("output-mode").value !== "folga";
  $("penalty").disabled = $("softness-row").hidden || $("penalty-field").hidden;
}

function loadProfile() {
  const family = $("profile-family").value;
  const profile = profileDrafts.get(family) ?? state?.perfis?.[family];
  if (!profile) return;
  for (const category of categories) {
    const bounds = profile[category];
    $(`${category}-enabled`).checked = bounds.ativo;
    setProfileInput(`${category}-min`, bounds.minimo);
    setProfileInput(`${category}-max`, bounds.maximo);
  }
  $("output-mode").value = profile.y.tipo;
  setProfileInput("penalty", profile.y.penalidade);
}

function setProfileInput(id, value) {
  const field = $(id);
  const next = value ?? "";
  if (field.value !== String(next) && field !== document.activeElement) field.value = next;
}

function readProfile(rawValues = false) {
  const profile = {};
  const getValue = (id) => rawValues ? $(id).value : $(id).valueAsNumber;
  for (const category of categories) {
    profile[category] = {
      ativo: $(`${category}-enabled`).checked,
      minimo: getValue(`${category}-min`),
      maximo: getValue(`${category}-max`),
    };
  }
  profile.y.tipo = $("output-mode").value;
  profile.y.penalidade = getValue("penalty");
  return profile;
}

function svgElement(name, attributes, value) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [attribute, content] of Object.entries(attributes)) element.setAttribute(attribute, content);
  if (value !== undefined) element.textContent = value;
  return element;
}

function activeLimit(profile, category) {
  const bounds = profile?.[category];
  return bounds?.ativo ? [bounds.minimo, bounds.maximo] : [];
}

function numericDomain(rows, keys, limits, fallback, minimumSpan) {
  const observed = rows.flatMap((row) => keys.map((key) => row[key])).filter(Number.isFinite);
  const values = [...observed, ...limits];
  if (!values.length) return fallback;
  const low = Math.min(...values);
  const high = Math.max(...values);
  const margin = Math.max((high - low) * 0.12, (minimumSpan - (high - low)) / 2);
  return [low - margin, high + margin];
}

function drawCharts(rows = state?.telemetria ?? []) {
  const samples = rows.filter((sample) => Number.isFinite(sample.tempo_s));
  const endTime = Math.max(15, samples.at(-1)?.tempo_s ?? 0);
  const startTime = Math.max(0, endTime - 90);
  const visible = samples.filter((sample) => sample.tempo_s >= startTime);
  const family = state?.modo === "fechada" ? constrainedFamilies[state.controlador] : null;
  const profile = state?.perfis?.[family];
  const yLimits = activeLimit(profile, "y");
  const uLimits = activeLimit(profile, "u");
  const deltaLimits = activeLimit(profile, "du");
  $("y-legend").hidden = !yLimits.length;
  $("u-legend").hidden = !uLimits.length;
  $("du-legend").hidden = !deltaLimits.length;
  $("du-limit-legend").hidden = !deltaLimits.length;
  $("level-empty").hidden = visible.some((row) => Number.isFinite(row.pv_ma) || Number.isFinite(row.sp_ma));
  $("command-empty").hidden = visible.some((row) => Number.isFinite(row.u_confirmado_v));

  const levelDomain = numericDomain(visible, ["pv_ma", "sp_ma"], yLimits, [8, 16], 2);
  const deltaSpan = deltaLimits.length ? Math.max(0.2, 1.5 * (deltaLimits[1] - deltaLimits[0])) : 0;
  const deltaDomain = deltaLimits.length ? numericDomain(visible, ["du_aplicado_v"], deltaLimits, [-0.75, 0.75], deltaSpan) : null;
  const times = [startTime, endTime];
  drawPlot($("level-chart"), visible, times, {
    unit: "mA", domain: levelDomain,
    lines: [{key: "pv_ma", css: "pv"}, {key: "sp_ma", css: "sp"}],
    limits: [{category: "y", values: yLimits}],
  });
  const commandPlot = {
    unit: "V", domain: [Math.min(0, ...uLimits), Math.max(10, ...uLimits)],
    lines: [{key: "u_confirmado_v", css: "voltage", step: true}],
    limits: [{category: "u", values: uLimits}],
  };
  if (deltaDomain) {
    commandPlot.secondary = {unit: "V/amostra", domain: deltaDomain};
    commandPlot.lines.push({key: "du_aplicado_v", css: "delta", secondary: true});
    commandPlot.limits.push({category: "du", values: deltaLimits, secondary: true});
  }
  $("command-chart").setAttribute("aria-label", deltaDomain
    ? "Histórico do comando aplicado em volts e do incremento em volts por amostra"
    : "Histórico do comando aplicado em volts nominais");
  drawPlot($("command-chart"), visible, times, commandPlot);
}

function drawPlot(svg, rows, times, options) {
  const width = svg.clientWidth;
  const height = svg.clientHeight;
  if (!width || !height) return;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const left = 43;
  const right = width - (options.secondary ? 65 : 15);
  const top = 23;
  const bottom = height - 29;
  const spanX = times[1] - times[0];
  const x = (time) => left + (time - times[0]) * (right - left) / spanX;
  const y = (value, domain) => bottom - (value - domain[0]) * (bottom - top) / (domain[1] - domain[0]);
  const fragment = document.createDocumentFragment();
  const add = (name, attrs, value) => fragment.append(svgElement(name, attrs, value));
  const line = (x1, y1, x2, y2, css, extra = {}) => add("line", {x1, y1, x2, y2, class: css, ...extra});
  const label = (x, y, value, anchor = "start", attrs = {}) => add("text", {x, y, class: "chart-label", "text-anchor": anchor, ...attrs}, value);

  const divisions = 4;
  label(left, 14, options.unit);
  if (options.secondary) label(right + 6, 14, options.secondary.unit, "start", {"data-axis": "du"});
  for (let index = 0; index <= divisions; index += 1) {
    const ratio = index / divisions;
    const currentY = bottom - ratio * (bottom - top);
    line(left, currentY, right, currentY, "chart-gridline");
    const value = options.domain[0] + ratio * (options.domain[1] - options.domain[0]);
    label(left - 7, currentY + 3.5, number(value, axisNumbers), "end");
    if (options.secondary) {
      const domain = options.secondary.domain;
      const tick = domain[0] + ratio * (domain[1] - domain[0]);
      label(right + 6, currentY + 3.5, number(tick, axisNumbers));
    }
    const currentTime = times[0] + ratio * spanX;
    const currentX = x(currentTime);
    line(currentX, top, currentX, bottom, "chart-gridline");
    label(currentX, bottom + 17, `${number(currentTime, axisNumbers)} s`, index === divisions ? "end" : "middle");
  }
  line(left, bottom, right, bottom, "chart-axis");
  line(left, top, left, bottom, "chart-axis");
  if (options.secondary) line(right, top, right, bottom, "chart-axis");

  for (const limit of options.limits) {
    const domain = limit.secondary ? options.secondary.domain : options.domain;
    for (const [index, value] of limit.values.entries()) {
      const position = y(value, domain);
      line(left, position, right, position, `chart-limit limit-${limit.category}`, {
        "data-limit": `${limit.category}-${index === 0 ? "min" : "max"}`,
        "data-value": value,
      });
    }
  }

  for (const trace of options.lines) {
    const domain = trace.secondary ? options.secondary.domain : options.domain;
    let connected = false;
    let lastPoint;
    const path = [];
    for (const row of rows) {
      const value = row[trace.key];
      if (!Number.isFinite(value)) {
        connected = false;
        continue;
      }
      const point = [x(row.tempo_s), y(value, domain)];
      if (connected && trace.step) path.push(`H${point[0]}V${point[1]}`);
      else path.push(`${connected ? "L" : "M"}${point[0]},${point[1]}`);
      lastPoint = point;
      connected = true;
    }
    if (lastPoint) {
      add("path", {d: path.join(" "), class: `chart-trace ${trace.css}`, "data-series": trace.key});
      add("circle", {cx: lastPoint[0], cy: lastPoint[1], r: 3, class: `chart-point ${trace.css}`});
    }
  }
  svg.replaceChildren(fragment);
}

async function request(url, options) {
  const response = await fetch(url, {cache: "no-store", ...options});
  const data = await response.json();
  if (response.ok) return data;
  if (typeof data.detail === "string") throw new Error(data.detail);
  if (Array.isArray(data.detail)) {
    const detail = data.detail.map(({loc, msg}) => `${loc?.slice(1).join(".")} — ${msg}`).join("; ");
    throw new Error(detail);
  }
  throw new Error(`O painel recebeu o código HTTP ${response.status}.`);
}

async function post(path, payload, succeeded) {
  const isStop = path === "parar";
  if (stopping || (!isStop && busy)) return;
  if (isStop) stopping = true;
  else busy = true;
  showNotice("action-message", null);
  updateControls();
  try {
    const options = {method: "POST"};
    if (payload !== undefined) {
      options.headers = {"Content-Type": "application/json"};
      options.body = JSON.stringify(payload);
    }
    const next = await request(`/api/${path}`, options);
    succeeded?.();
    receiveState(next);
  } catch (error) {
    if (isStop || !stopping) showNotice("action-message", error.message);
    await loadState();
  } finally {
    if (isStop) stopping = false;
    else busy = false;
    updateControls();
  }
}

async function refreshPorts() {
  if (readingPorts) return;
  readingPorts = true;
  updateControls();
  try {
    const {portas} = await request("/api/portas");
    const select = $("port-list");
    const currentPort = select.value;
    const placeholder = portas.length ? "Selecione ou informe a porta" : "Nenhuma porta encontrada";
    const options = [new Option(placeholder, "")];
    for (const {porta, descricao} of portas) {
      options.push(new Option(descricao ? `${porta} · ${descricao}` : porta, porta));
    }
    const connectedPort = state?.conectado ? state.porta : null;
    if (connectedPort && !portas.some(({porta}) => porta === connectedPort)) {
      options.push(new Option(connectedPort, connectedPort));
    }
    select.replaceChildren(...options);
    select.value = connectedPort ?? currentPort;
    if (select.selectedIndex < 0) select.selectedIndex = 0;
    showNotice("action-message", null);
  } catch (error) {
    showNotice("action-message", error.message);
  } finally {
    readingPorts = false;
    updateControls();
  }
}

async function loadState() {
  try {
    receiveState(await request("/api/estado"));
  } catch {
    setConnection(false);
    setText("connection-state", "Painel sem comunicação");
  }
}

function startStream() {
  if (!("EventSource" in window)) {
    beginPolling();
    return;
  }
  stream = new EventSource("/api/eventos");
  stream.onmessage = (event) => {
    try {
      receiveState(JSON.parse(event.data));
      clearTimeout(polling);
      polling = undefined;
    } catch {
      beginPolling();
    }
  };
  stream.onerror = beginPolling;
}

function beginPolling() {
  if (polling !== undefined) return;
  const pull = async () => {
    await loadState();
    if (polling !== undefined) polling = setTimeout(pull, 1200);
  };
  polling = setTimeout(pull, 0);
}

$("source").addEventListener("change", () => {
  showNotice("action-message", null);
  if ($("source").value === "arduino") refreshPorts();
  updateControls();
});
$("port-list").addEventListener("change", () => {
  if ($("port-list").value) $("port-manual").value = "";
  updateControls();
});
$("port-manual").addEventListener("input", updateControls);
$("refresh-ports").addEventListener("click", refreshPorts);
$("connect").addEventListener("click", () => {
  const origem = $("source").value;
  const payload = {origem};
  if (origem === "arduino") payload.porta = $("port-manual").value.trim() || $("port-list").value;
  post("conectar", payload);
});
$("disconnect").addEventListener("click", () => post("desconectar"));
$("stop").addEventListener("click", () => post("parar"));
$("mode").addEventListener("change", () => {
  modeDraft = $("mode").value !== state.modo;
  updateControls();
});
$("apply-mode").addEventListener("click", () => {
  const modo = $("mode").value;
  const payload = {modo};
  if (modo === "fechada") payload.controlador = $("controller").value;
  post("modo", payload, () => { modeDraft = false; });
});
$("manual-command").min = 0;
$("manual-command").max = 10;
$("manual-command").addEventListener("input", () => { commandDraft = true; });
$("manual-form").addEventListener("submit", (event) => {
  event.preventDefault();
  post("comando", {u_v: $("manual-command").valueAsNumber}, () => { commandDraft = false; });
});
$("setpoint").addEventListener("input", () => { setpointDraft = true; });
$("setpoint-form").addEventListener("submit", (event) => {
  event.preventDefault();
  post("setpoint", {sp_ma: $("setpoint").valueAsNumber}, () => { setpointDraft = false; });
});
$("profile-family").addEventListener("change", () => {
  loadProfile();
  updateControls();
});
$("profile-form").addEventListener("input", () => {
  profileDrafts.set($("profile-family").value, readProfile(true));
  updateControls();
});
$("profile-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const family = $("profile-family").value;
  post(`perfis/${family}`, readProfile(), () => profileDrafts.delete(family));
});

new ResizeObserver(() => drawCharts()).observe($("level-chart"));
new ResizeObserver(() => drawCharts()).observe($("command-chart"));
setInterval(updateAge, 250);
updateControls();
loadState();
startStream();
