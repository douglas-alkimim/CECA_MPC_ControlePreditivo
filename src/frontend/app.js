/**
 * @fileoverview Controle principal de estado, SSE, toggles e modais do painel DMC.
 *
 * Mantém na tela principal somente os dois toggles operacionais (Malha Aberta/Fechada
 * e DMC Irrestrito/Restrito) e o campo contextual (u em malha aberta, SP em malha
 * fechada), organizando Conexão, Parâmetros DMC/Planta, Limites e Eventos em modais.
 */

"use strict";

const $ = (id) => document.getElementById(id);

// Coeficientes originais calibrados na bancada física (garantia para Restaurar Padrão)
const MODELO_BANCADA_PADRAO = Object.freeze({
  ts_s: 1.0,
  ganho: 1.3688,
  tau_s: 56.2,
  u_eq_v: 7.0,
  y_eq_ma: 13.2,
});

const SINTONIA_BANCADA_PADRAO = Object.freeze({
  horizonte_predicao: 40,
  horizonte_controle: 3,
  peso_erro: 1.0,
  peso_movimento: 1.0,
  alpha: 0.6,
});

const RESTRICOES_BANCADA_PADRAO = Object.freeze({
  u: { ativo: true, minimo: 1.0, maximo: 9.0 },
  du: { ativo: true, minimo: -0.5, maximo: 0.5 },
  y: { ativo: true, minimo: 9.0, maximo: 14.0, penalidade: 1000.0 },
});

const NOMES_CONTROLADORES = {
  dmc_irrestrito: "DMC Irrestrito",
  dmc_restrito: "DMC Restrito",
};

const NOMES_ORIGEM = {
  simulacao: "Simulação",
  arduino: "Arduino",
};

const fmtDecimal = new Intl.NumberFormat("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmt4 = new Intl.NumberFormat("pt-BR", { minimumFractionDigits: 4, maximumFractionDigits: 4 });

let estado = null;
let recebidoEmMs = 0;
let online = false;
let ocupado = false;
let parando = false;
let lendoPortas = false;
let rascunhoComando = false;
let rascunhoSetpoint = false;
let rascunhoDmcEditado = false;
let rascunhoLimitesEditado = false;
let ultimoEventoNotificado = null;
let streamSse = null;
let timerPolling = undefined;

/**
 * Atualiza o texto de um elemento DOM caso tenha mudado.
 * @param {string} id Identificador do elemento.
 * @param {string|number|null|undefined} valor Novo texto.
 */
function definirTexto(id, valor) {
  const el = $(id);
  if (!el) return;
  const texto = valor === null || valor === undefined || valor === "" ? "—" : String(valor);
  if (el.textContent !== texto) el.textContent = texto;
}

/**
 * Formata um número finito com duas casas decimais ou retorna travessão.
 * @param {number|null|undefined} valor Número avaliado.
 * @returns {string}
 */
function num(valor) {
  return Number.isFinite(valor) ? fmtDecimal.format(valor) : "—";
}

/**
 * Exibe uma notificação flutuante (toast) no canto inferior direito.
 * @param {string} mensagem Texto informativo para o operador.
 * @param {"info"|"warning"|"error"} [tipo="info"] Severidade visual.
 */
function exibirToast(mensagem, tipo = "info") {
  const container = $("toast-container");
  const item = document.createElement("div");
  item.className = "toast";
  item.dataset.type = tipo;

  const span = document.createElement("span");
  span.textContent = mensagem;
  const fechar = document.createElement("button");
  fechar.type = "button";
  fechar.setAttribute("aria-label", "Fechar notificação");
  fechar.textContent = "✕";
  fechar.addEventListener("click", () => item.remove());

  item.append(span, fechar);
  container.append(item);
  setTimeout(() => item.remove(), tipo === "error" ? 6500 : 4000);
}

/**
 * Abre um modal HTML5 <dialog>.
 * @param {string} idModal ID do elemento dialog.
 */
function abrirModal(idModal) {
  const modal = $(idModal);
  if (modal && !modal.open) modal.showModal();
}

/**
 * Fecha um modal HTML5 <dialog>.
 * @param {HTMLDialogElement} modal Elemento dialog.
 */
function fecharModal(modal) {
  if (modal && modal.open) modal.close();
}

/**
 * Incorpora um novo instantâneo vindo do servidor (GET ou SSE).
 * @param {object} proximo Dicionário de estado recebido da API.
 */
function receberEstado(proximo) {
  if (Number.isFinite(proximo.revisao) && estado && proximo.revisao < estado.revisao) {
    return;
  }
  const trocouSessao = estado && proximo.execucao_id !== estado.execucao_id;
  const trocouModo = estado && proximo.modo !== estado.modo;
  if (trocouSessao || trocouModo) {
    rascunhoComando = false;
    rascunhoSetpoint = false;
  }

  estado = proximo;
  recebidoEmMs = performance.now();
  online = true;
  $("offline-banner").hidden = true;

  // Notifica eventos relevantes de erro ou alerta em tempo real
  const ev = estado.ultimo_evento;
  if (ev && ev.instante !== ultimoEventoNotificado) {
    if (ultimoEventoNotificado !== null && (ev.severidade === "erro" || ev.severidade === "aviso")) {
      exibirToast(ev.mensagem, ev.severidade === "erro" ? "error" : "warning");
    }
    ultimoEventoNotificado = ev.instante;
  }

  renderizarEstado();
  atualizarControles();
}

/**
 * Atualiza todos os textos, indicadores, folga ξ, formulários e gráficos.
 */
function renderizarEstado() {
  if (!estado) return;
  const amostras = estado.telemetria ?? [];
  const ultima = amostras.at(-1);

  // 1. Estado operacional dominante no cabeçalho fixo
  let opState = "disconnected";
  let textoChip = "Desconectada";
  if (!online) {
    opState = "error";
    textoChip = "Sem comunicação";
  } else if (estado.conectado) {
    if (estado.ultimo_evento?.severidade === "erro") {
      opState = "error";
      textoChip = "Alerta / Falha";
    } else if (estado.atuando) {
      opState = "acting";
      textoChip = estado.modo === "fechada" ? "Atuando · Malha Fechada" : "Atuando · Manual";
    } else {
      opState = "waiting";
      textoChip = "Conectada · Em espera";
    }
  }
  $("topbar").dataset.opState = opState;
  $("state-chip").dataset.state = opState;
  definirTexto("state-chip-text", textoChip);

  const nomeOrigem = NOMES_ORIGEM[estado.origem];
  const subtituloOrigem = estado.conectado
    ? (estado.porta ? `${nomeOrigem} (${estado.porta})` : nomeOrigem)
    : "Planta de nível · desconectada";
  definirTexto("header-source", subtituloOrigem);

  const uConfTxt = Number.isFinite(ultima?.u_confirmado_v) ? `${num(ultima.u_confirmado_v)} V` : "— V";
  definirTexto("header-confirmed", `${uConfTxt} · PWM ${ultima?.pwm ?? "—"}`);

  // 2. Cartões de indicadores em tempo real + Folga ξ
  definirTexto("metric-pv", num(ultima?.pv_ma));
  definirTexto("metric-sp", num(ultima?.sp_ma));
  if (Number.isFinite(ultima?.sp_ma) && Number.isFinite(ultima?.pv_ma)) {
    const erro = ultima.sp_ma - ultima.pv_ma;
    definirTexto("metric-error", `Erro (SP − PV): ${erro >= 0 ? "+" : ""}${num(erro)} mA`);
  } else {
    definirTexto("metric-error", "Erro (SP − PV): —");
  }

  definirTexto("metric-u", num(ultima?.u_confirmado_v));
  const duTxt = Number.isFinite(ultima?.du_aplicado_v)
    ? `${ultima.du_aplicado_v >= 0 ? "+" : ""}${num(ultima.du_aplicado_v)} V`
    : "—";
  definirTexto("metric-pwm", `PWM ${ultima?.pwm ?? "—"} · Δu ${duTxt}`);

  // Cartão específico da variável de folga ξ
  const ctrlAlvo = estado.modo === "fechada" ? estado.controlador : estado.controlador_selecionado;
  const ehRestrito = ctrlAlvo === "dmc_restrito";
  const yRestritoAtivo = Boolean(ehRestrito && estado.restricoes?.y?.ativo);
  const xiValor = Number.isFinite(ultima?.folga_ma) ? Math.max(0, ultima.folga_ma) : 0;

  if (!ehRestrito) {
    $("slack-card").dataset.active = "false";
    definirTexto("metric-xi", "—");
    definirTexto("metric-xi-bounds", "Modo irrestrito selecionado");
  } else if (!yRestritoAtivo) {
    $("slack-card").dataset.active = "false";
    definirTexto("metric-xi", "0,00");
    definirTexto("metric-xi-bounds", "Limite de y desativado no modal");
  } else {
    const expandindo = estado.modo === "fechada" && xiValor > 1e-4;
    $("slack-card").dataset.active = String(expandindo);
    definirTexto("metric-xi", estado.modo === "fechada" ? num(xiValor) : "0,00");
    const yMin = estado.restricoes.y.minimo;
    const yMax = estado.restricoes.y.maximo;
    const xiExibido = estado.modo === "fechada" ? xiValor : 0;
    definirTexto(
      "metric-xi-bounds",
      `Faixa y ± ξ: [${num(yMin - xiExibido)}; ${num(yMax + xiExibido)}] mA`
    );
  }

  // Otimizador / Sintonia ativa
  const mapaSolver = {
    linear: "Linear (Irrestrito)",
    optimal: "QP Ótimo (Restrito)",
  };
  const textoSolver = estado.modo === "fechada"
    ? (mapaSolver[ultima?.status_solver] ?? ultima?.status_solver ?? "Calculando…")
    : "Malha Aberta";
  definirTexto("metric-solver", textoSolver);
  const sint = estado.sintonia ?? SINTONIA_BANCADA_PADRAO;
  const tempoMs = Number.isFinite(ultima?.calculo_ms) ? `${num(ultima.calculo_ms)} ms` : "—";
  definirTexto("metric-calc", `Cálculo: ${tempoMs} · N=${sint.horizonte_predicao}, Nu=${sint.horizonte_controle}`);

  // Faixa física do transmissor 4–20 mA (0,880 a 4,400 V em 220 Ω)
  const iMin = estado.escalas?.corrente_min_ma ?? 4.0;
  const iMax = estado.escalas?.corrente_max_ma ?? 20.0;
  const vMinA0 = estado.escalas?.tensao_min_a0_v ?? 0.88;
  const vMaxA0 = estado.escalas?.tensao_max_a0_v ?? 4.40;
  $("setpoint-input").min = String(iMin);
  $("setpoint-input").max = String(iMax);
  definirTexto(
    "sp-range-hint",
    `${num(iMin)} a ${num(iMax)} mA (${num(vMinA0)} a ${num(vMaxA0)} V)`
  );

  // Preenche campo contextual quando o usuário não está digitando
  if (!rascunhoComando && $("manual-input") !== document.activeElement) {
    $("manual-input").value = Number.isFinite(ultima?.u_confirmado_v)
      ? String(Number(ultima.u_confirmado_v.toFixed(3)))
      : "";
  }
  if (!rascunhoSetpoint && $("setpoint-input") !== document.activeElement) {
    $("setpoint-input").value = Number.isFinite(ultima?.sp_ma)
      ? String(Number(ultima.sp_ma.toFixed(3)))
      : "";
  }

  // Faixa inferior do último evento e histórico no modal
  const ev = estado.ultimo_evento;
  const mapaSev = { aviso: "warning", erro: "error" };
  $("event-strip").dataset.severity = mapaSev[ev?.severidade] ?? "info";
  definirTexto(
    "event-message",
    ev?.mensagem ?? (estado.conectado ? "Aguardando próxima amostra." : "Abra «Conexão» no topo para iniciar.")
  );
  definirTexto("event-code", ev?.codigo);
  $("event-code").hidden = !ev?.codigo;

  $("log-error").hidden = !estado.erro_registro;
  if (estado.erro_registro) definirTexto("log-error", estado.erro_registro);

  // Modal de conexão e sessão
  definirTexto("modal-conn-status", estado.conectado ? `Conectada (${subtituloOrigem})` : "Desconectada");
  definirTexto(
    "modal-conn-proto",
    estado.origem === "arduino" ? `Protocolo v${estado.ultimo_evento?.contexto?.protocolo ?? "1"} · 115200 baud` : "Simulador local ZOH"
  );
  definirTexto("session-id", estado.execucao_id);
  definirTexto("session-path", estado.pasta_sessao);
  const tensaoTxt = Number.isFinite(ultima?.tensao_a0_v) ? ` · ${num(ultima.tensao_a0_v)} V em 220 Ω` : "";
  definirTexto(
    "session-adc-seq",
    ultima ? `ADC ${ultima.adc_bruto ?? "—"}${tensaoTxt} · Seq ${ultima.sequencia ?? "—"}` : "—"
  );

  renderizarListaEventos();
  sincronizarFormularioDmc();
  sincronizarFormularioLimites();
  atualizarIdadeAmostra();
  window.desenharGraficosDMC(estado);
}

/**
 * Sincroniza o estado habilitado/ativo dos toggles, campo contextual e modais.
 */
function atualizarControles() {
  const conectado = Boolean(estado?.conectado);
  const fechada = estado?.modo === "fechada";
  const disponivel = Boolean(online && estado && !ocupado && !parando);

  // Toggles de Malha Aberta / Malha Fechada
  $("toggle-open-loop").classList.toggle("active", !fechada);
  $("toggle-open-loop").setAttribute("aria-pressed", String(!fechada));
  $("toggle-closed-loop").classList.toggle("active", fechada);
  $("toggle-closed-loop").setAttribute("aria-pressed", String(fechada));
  $("toggle-open-loop").disabled = !disponivel || !conectado || !fechada;
  $("toggle-closed-loop").disabled = !disponivel || !conectado || fechada;

  // Toggle de DMC Irrestrito / DMC Restrito (TRAVADO quando em malha fechada!)
  const ctrl = fechada ? estado?.controlador : (estado?.controlador_selecionado ?? "dmc_irrestrito");
  const ehRestrito = ctrl === "dmc_restrito";
  $("toggle-dmc-unconstrained").classList.toggle("active", !ehRestrito);
  $("toggle-dmc-unconstrained").setAttribute("aria-pressed", String(!ehRestrito));
  $("toggle-dmc-constrained").classList.toggle("active", ehRestrito);
  $("toggle-dmc-constrained").setAttribute("aria-pressed", String(ehRestrito));

  $("toggle-dmc-unconstrained").disabled = !disponivel || fechada;
  $("toggle-dmc-constrained").disabled = !disponivel || fechada;
  $("dmc-lock-hint").dataset.locked = String(fechada);
  definirTexto(
    "dmc-lock-hint",
    fechada ? "Bloqueado com a malha fechada" : "Editável em malha aberta"
  );

  // Campo contextual único: Comando u em malha aberta OU Setpoint SP em malha fechada
  $("manual-form").hidden = fechada;
  $("setpoint-form").hidden = !fechada;
  $("manual-input").disabled = !disponivel || !conectado || fechada;
  $("manual-submit").disabled = $("manual-input").disabled;
  $("setpoint-input").disabled = !disponivel || !conectado || !fechada;
  $("setpoint-submit").disabled = $("setpoint-input").disabled;

  // Botão de Parada de Emergência
  $("stop-button").disabled = !online || !conectado || parando;

  // Controles do Modal de Conexão
  const origemModal = $("conn-source").value;
  const ehArduino = origemModal === "arduino";
  $("arduino-port-box").hidden = !ehArduino;
  $("conn-source").disabled = conectado || ocupado;
  $("conn-port-select").disabled = conectado || ocupado;
  const usarManual = $("conn-port-select").value === "__manual__";
  $("manual-port-field").hidden = !usarManual;
  $("conn-port").disabled = conectado || ocupado || !usarManual;
  $("refresh-ports").disabled = !online || conectado || lendoPortas || ocupado;
  const portaEscolhida = obterPortaArduinoSelecionada();
  $("btn-connect").disabled = !disponivel || conectado || (ehArduino && !portaEscolhida);
  definirTexto(
    "btn-connect",
    ocupado && !conectado
      ? "Conectando…"
      : (ehArduino ? "Conectar ao Arduino" : "Iniciar simulação")
  );
  $("btn-disconnect").disabled = !disponivel || !conectado;

  // Bloqueio de edição nos modais de Parâmetros DMC e Limites quando em malha fechada
  const bloquearEdicao = !disponivel || fechada;
  $("dmc-tuning-fieldset").disabled = bloquearEdicao;
  $("plant-model-fieldset").disabled = bloquearEdicao;
  $("btn-restore-dmc").disabled = bloquearEdicao;
  $("btn-save-dmc").disabled = bloquearEdicao;
  definirTexto(
    "dmc-modal-lock-msg",
    fechada
      ? "Edição bloqueada enquanto a malha estiver fechada. Abra a malha para alterar."
      : "Editáveis em malha aberta. «Restaurar padrão» recupera os coeficientes originais da bancada."
  );

  $("limits-fieldset").disabled = bloquearEdicao;
  $("btn-restore-limits").disabled = bloquearEdicao;
  $("btn-save-limits").disabled = bloquearEdicao;
  definirTexto(
    "limits-modal-lock-msg",
    fechada
      ? "Edição bloqueada em malha fechada. Abra a malha para alterar os limites."
      : "Limites rígidos no atuador (u, Δu) e restrição suave única com folga ξ ≥ 0 na saída (y)."
  );

  // Links de download de sessão
  const temSessao = Boolean(estado?.execucao_id);
  for (const idLink of ["dl-csv", "dl-jsonl", "dl-config"]) {
    $(idLink).style.pointerEvents = temSessao ? "auto" : "none";
    $(idLink).style.opacity = temSessao ? "1" : "0.5";
  }
}

/**
 * Atualiza periodicamente o contador de idade da amostra em segundos.
 */
function atualizarIdadeAmostra() {
  const idadeBase = estado?.idade_amostra_s;
  if (!Number.isFinite(idadeBase)) {
    definirTexto("metric-age", "Amostra: —");
    return;
  }
  const idadeAtual = idadeBase + (performance.now() - recebidoEmMs) / 1000;
  const invalida = estado?.telemetria?.at(-1)?.amostra_valida === false;
  definirTexto(
    "metric-age",
    `Amostra: ${num(idadeAtual)} s${invalida ? " · vencida" : ""}`
  );
}

/**
 * Preenche os campos do Modal de Parâmetros DMC e Planta (se não houver edição pendente).
 */
function sincronizarFormularioDmc() {
  if (rascunhoDmcEditado || !estado) return;
  const sint = estado.sintonia ?? SINTONIA_BANCADA_PADRAO;
  const mod = estado.modelo ?? MODELO_BANCADA_PADRAO;

  $("param-n").value = String(sint.horizonte_predicao);
  $("param-nu").value = String(sint.horizonte_controle);
  $("param-q").value = String(sint.peso_erro);
  $("param-r").value = String(sint.peso_movimento);
  $("param-alpha").value = String(sint.alpha);

  $("plant-k").value = String(mod.ganho);
  $("plant-tau").value = String(mod.tau_s);
  $("plant-ts").value = String(mod.ts_s);
  $("plant-ueq").value = String(mod.u_eq_v);
  $("plant-yeq").value = String(mod.y_eq_ma);
  atualizarPreviaDiscreta();
}

/**
 * Calcula ao vivo os coeficientes discretos ZOH a e b exibidos no modal da planta.
 */
function atualizarPreviaDiscreta() {
  const k = $("plant-k").valueAsNumber;
  const tau = $("plant-tau").valueAsNumber;
  const ts = $("plant-ts").valueAsNumber;
  const preview = $("discrete-preview");
  if (!Number.isFinite(k) || !Number.isFinite(tau) || !Number.isFinite(ts) || tau <= 0 || ts <= 0) {
    preview.textContent = "Discretização ZOH: informe K, τ e Ts positivos.";
    return;
  }
  const a = Math.exp(-ts / tau);
  const b = k * (1 - a);
  preview.innerHTML = `Discretização ZOH resultante: <code>a = ${fmt4.format(a)}</code> · <code>b = ${fmt4.format(b)} mA/V</code>`;
}

/**
 * Preenche os campos do Modal de Limites do DMC Restrito.
 */
function sincronizarFormularioLimites() {
  if (rascunhoLimitesEditado || !estado) return;
  const r = estado.restricoes ?? RESTRICOES_BANCADA_PADRAO;
  $("lim-u-active").checked = r.u.ativo;
  $("lim-u-min").value = String(r.u.minimo);
  $("lim-u-max").value = String(r.u.maximo);

  $("lim-du-active").checked = r.du.ativo;
  $("lim-du-min").value = String(r.du.minimo);
  $("lim-du-max").value = String(r.du.maximo);

  $("lim-y-active").checked = r.y.ativo;
  $("lim-y-min").value = String(r.y.minimo);
  $("lim-y-max").value = String(r.y.maximo);
  $("lim-y-penalty").value = String(r.y.penalidade);
}

/**
 * Renderiza a lista cronológica reversa de eventos no Modal de Eventos.
 */
function renderizarListaEventos() {
  const todos = estado?.eventos ?? [];
  const alertas = todos.filter((e) => e.severidade === "aviso" || e.severidade === "erro");
  $("events-badge").hidden = alertas.length === 0;
  definirTexto("events-badge", alertas.length);

  const filtro = $("events-filter").value;
  const exibidos = (filtro === "alertas" ? alertas : todos).slice().reverse();
  const ul = $("events-list");

  if (!exibidos.length) {
    const vazio = document.createElement("li");
    vazio.textContent = "Nenhum evento registrado para o filtro selecionado.";
    ul.replaceChildren(vazio);
    return;
  }

  ul.replaceChildren(
    ...exibidos.map((ev) => {
      const li = document.createElement("li");
      li.dataset.sev = ev.severidade;
      const meta = document.createElement("div");
      meta.className = "event-meta";
      const horario = ev.instante ? new Date(ev.instante).toLocaleTimeString("pt-BR") : "";
      meta.innerHTML = `<span>${horario}</span><span>${ev.codigo}</span>`;
      const texto = document.createElement("div");
      texto.textContent = ev.mensagem;
      li.append(meta, texto);
      return li;
    })
  );
}

/**
 * Executa uma chamada HTTP JSON ao backend local tratando mensagens de validação.
 * @param {string} url Caminho da rota.
 * @param {RequestInit} [opcoes] Configurações fetch.
 * @returns {Promise<any>}
 */
async function requisitarJson(url, opcoes) {
  const resposta = await fetch(url, { cache: "no-store", ...opcoes });
  const dados = await resposta.json();
  if (resposta.ok) return dados;
  if (typeof dados.detail === "string") throw new Error(dados.detail);
  if (Array.isArray(dados.detail)) {
    const msg = dados.detail
      .map(({ loc, msg: m }) => `${loc?.slice(1).join(".")}: ${m}`)
      .join(" | ");
    throw new Error(msg);
  }
  throw new Error(`Erro HTTP ${resposta.status}.`);
}

/**
 * Envia comando POST sincronizado com o ciclo de controle.
 * @param {string} rota Subcaminho sob /api/.
 * @param {object} [payload] Corpo JSON opcional.
 * @param {() => void} [aoSuceder] Callback executado quando aceito.
 * @returns {Promise<boolean>}
 */
async function enviarPost(rota, payload, aoSuceder) {
  const ehParada = rota === "parar";
  if (parando || (!ehParada && ocupado)) return false;
  if (ehParada) parando = true;
  else ocupado = true;
  atualizarControles();

  try {
    const opcoes = { method: "POST" };
    if (payload !== undefined) {
      opcoes.headers = { "Content-Type": "application/json" };
      opcoes.body = JSON.stringify(payload);
    }
    const proximo = await requisitarJson(`/api/${rota}`, opcoes);
    aoSuceder?.();
    receberEstado(proximo);
    return true;
  } catch (erro) {
    exibirToast(erro.message, "error");
    await carregarEstadoInicial();
    return false;
  } finally {
    if (ehParada) parando = false;
    else ocupado = false;
    atualizarControles();
  }
}

function obterPortaArduinoSelecionada() {
  const sel = $("conn-port-select").value;
  if (sel === "__manual__") return $("conn-port").value.trim().toUpperCase();
  return sel.trim().toUpperCase();
}

/**
 * Atualiza a lista de portas seriais COM disponíveis no Windows.
 */
async function atualizarPortasCom() {
  if (lendoPortas) return;
  lendoPortas = true;
  atualizarControles();
  try {
    const { portas, em_container: emContainer } = await requisitarJson("/api/portas");
    const select = $("conn-port-select");
    const salva = localStorage.getItem("dmc_ultima_porta") ?? "";
    const opcoes = portas.map(({ porta, descricao }) => {
      const rotulo = descricao ? `${porta} — ${descricao}` : porta;
      return new Option(rotulo, porta);
    });
    opcoes.push(new Option("Digitar outra porta manualmente…", "__manual__"));
    select.replaceChildren(...opcoes);

    // Prioriza Arduino Mega detectado, depois última porta salva válida, depois 1ª porta
    const portaArduino = portas.find((p) => /arduino/i.test(p.descricao))?.porta;
    const portaSalvaPresente = portas.find((p) => p.porta === salva)?.porta;
    if (portaArduino) {
      select.value = portaArduino;
    } else if (portaSalvaPresente) {
      select.value = portaSalvaPresente;
    } else if (portas.length > 0) {
      select.value = portas[0].porta;
    } else {
      select.value = "__manual__";
    }

    if (emContainer && portas.length === 0) {
      definirTexto(
        "ports-detected-hint",
        "Atenção: o servidor está rodando dentro do Docker (Linux), que no Windows não enxerga portas USB COMx. Pare o contêiner e rode «python main.py» diretamente no Windows."
      );
    } else {
      definirTexto(
        "ports-detected-hint",
        portas.length
          ? `${portas.length} porta(s) detectada(s) e pronta(s) para conexão.`
          : "Nenhum dispositivo USB serial detectado no Windows. Verifique o cabo ou informe a porta."
      );
    }
  } catch (erro) {
    exibirToast(erro.message, "error");
  } finally {
    lendoPortas = false;
    atualizarControles();
  }
}

async function carregarEstadoInicial() {
  try {
    receberEstado(await requisitarJson("/api/estado"));
  } catch {
    online = false;
    $("offline-banner").hidden = false;
    if (estado) renderizarEstado();
    atualizarControles();
  }
}

function iniciarStreamEventos() {
  if (!("EventSource" in window)) {
    iniciarPollingFallback();
    return;
  }
  streamSse = new EventSource("/api/eventos");
  streamSse.onmessage = (ev) => {
    try {
      receberEstado(JSON.parse(ev.data));
      clearTimeout(timerPolling);
      timerPolling = undefined;
    } catch {
      iniciarPollingFallback();
    }
  };
  streamSse.onerror = iniciarPollingFallback;
}

function iniciarPollingFallback() {
  if (timerPolling !== undefined) return;
  const ciclo = async () => {
    await carregarEstadoInicial();
    if (timerPolling !== undefined) timerPolling = setTimeout(ciclo, 1200);
  };
  timerPolling = setTimeout(ciclo, 0);
}

/* ==================== EVENTOS DE INTERFACE ==================== */

// Abertura e fechamento genérico dos modais
$("open-connection-modal").addEventListener("click", () => {
  if ($("conn-source").value === "arduino") atualizarPortasCom();
  abrirModal("modal-connection");
});
$("open-dmc-modal").addEventListener("click", () => {
  $("dmc-form-error").hidden = true;
  sincronizarFormularioDmc();
  abrirModal("modal-dmc");
});
$("open-limits-modal").addEventListener("click", () => {
  $("limits-form-error").hidden = true;
  sincronizarFormularioLimites();
  abrirModal("modal-limits");
});
$("open-events-modal").addEventListener("click", () => {
  renderizarListaEventos();
  abrirModal("modal-events");
});

document.querySelectorAll("[data-close-modal]").forEach((btn) => {
  btn.addEventListener("click", () => fecharModal(btn.closest("dialog")));
});
document.querySelectorAll("dialog.modal").forEach((dlg) => {
  dlg.addEventListener("click", (ev) => {
    if (ev.target === dlg) fecharModal(dlg);
  });
});

// Parada de Emergência
$("stop-button").addEventListener("click", () => {
  enviarPost("parar", undefined, () => exibirToast("Parada segura confirmada (PWM 0).", "warning"));
});

// Toggle 1: Malha Aberta <-> Malha Fechada (com confirmação ao fechar)
$("toggle-open-loop").addEventListener("click", () => {
  if (estado?.modo !== "fechada") return;
  enviarPost("modo", { modo: "aberta" }, () => exibirToast("Malha aberta ativada."));
});

$("toggle-closed-loop").addEventListener("click", () => {
  if (!estado?.conectado || estado.modo === "fechada") return;
  const ctrl = estado.controlador_selecionado ?? "dmc_irrestrito";
  const ultima = estado.telemetria?.at(-1);
  definirTexto("confirm-ctrl", NOMES_CONTROLADORES[ctrl]);
  definirTexto("confirm-sp", `${num(ultima?.pv_ma)} mA`);
  definirTexto("confirm-u", `${num(ultima?.u_confirmado_v)} V (PWM ${ultima?.pwm ?? "—"})`);

  if (ctrl === "dmc_restrito") {
    const r = estado.restricoes ?? RESTRICOES_BANCADA_PADRAO;
    const partes = [];
    if (r.u.ativo) partes.push(`u [${num(r.u.minimo)}; ${num(r.u.maximo)}] V`);
    if (r.du.ativo) partes.push(`Δu [${num(r.du.minimo)}; ${num(r.du.maximo)}] V/s`);
    if (r.y.ativo) partes.push(`y [${num(r.y.minimo)}; ${num(r.y.maximo)}] mA (soft ρ=${r.y.penalidade})`);
    definirTexto("confirm-limits", partes.join(" · ") || "Nenhuma restrição ativa");
  } else {
    definirTexto("confirm-limits", "Sem restrições no otimizador (apenas 0–10 V físico)");
  }
  abrirModal("modal-confirm-close");
});

$("btn-confirm-close-loop").addEventListener("click", async () => {
  const ctrl = estado?.controlador_selecionado ?? "dmc_irrestrito";
  fecharModal($("modal-confirm-close"));
  await enviarPost("modo", { modo: "fechada", controlador: ctrl }, () => {
    exibirToast(`Malha fechada iniciada com ${NOMES_CONTROLADORES[ctrl]}.`);
  });
});

// Toggle 2: DMC Irrestrito <-> DMC Restrito (permitido apenas em malha aberta)
$("toggle-dmc-unconstrained").addEventListener("click", () => {
  if (estado?.modo === "fechada" || estado?.controlador_selecionado === "dmc_irrestrito") return;
  enviarPost("controlador", { controlador: "dmc_irrestrito" });
});

$("toggle-dmc-constrained").addEventListener("click", () => {
  if (estado?.modo === "fechada" || estado?.controlador_selecionado === "dmc_restrito") return;
  enviarPost("controlador", { controlador: "dmc_restrito" });
});

// Campo contextual: Comando Manual (malha aberta) e Setpoint (malha fechada)
$("manual-input").addEventListener("input", () => { rascunhoComando = true; });
$("manual-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const u = $("manual-input").valueAsNumber;
  if (!Number.isFinite(u) || u < 0 || u > 10) {
    exibirToast("Informe um comando manual entre 0,00 e 10,00 V.", "error");
    return;
  }
  enviarPost("comando", { u_v: u }, () => {
    rascunhoComando = false;
    exibirToast(`Comando manual ${num(u)} V enviado.`);
  });
});

$("setpoint-input").addEventListener("input", () => { rascunhoSetpoint = true; });
$("setpoint-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const sp = $("setpoint-input").valueAsNumber;
  const minSp = estado?.escalas?.corrente_min_ma ?? 4.0;
  const maxSp = estado?.escalas?.corrente_max_ma ?? 20.0;
  if (!Number.isFinite(sp) || sp < minSp || sp > maxSp) {
    exibirToast(`Informe um Setpoint na faixa do sensor: ${num(minSp)} a ${num(maxSp)} mA.`, "error");
    return;
  }
  enviarPost("setpoint", { sp_ma: sp }, () => {
    rascunhoSetpoint = false;
    exibirToast(`Setpoint atualizado para ${num(sp)} mA.`);
  });
});

// Modal 1: Conexão
const ultimaPortaSalva = localStorage.getItem("dmc_ultima_porta");
if (ultimaPortaSalva) $("conn-port").value = ultimaPortaSalva;

$("conn-source").addEventListener("change", () => {
  if ($("conn-source").value === "arduino") atualizarPortasCom();
  atualizarControles();
});
$("conn-port-select").addEventListener("change", atualizarControles);
$("conn-port").addEventListener("input", atualizarControles);
$("refresh-ports").addEventListener("click", atualizarPortasCom);

$("btn-connect").addEventListener("click", async () => {
  const origem = $("conn-source").value;
  const payload = { origem };
  if (origem === "arduino") {
    payload.porta = obterPortaArduinoSelecionada();
    localStorage.setItem("dmc_ultima_porta", payload.porta);
  }
  const ok = await enviarPost("conectar", payload, () => {
    exibirToast(origem === "simulacao" ? "Simulação iniciada." : `Conectado em ${payload.porta}.`);
  });
  if (ok) fecharModal($("modal-connection"));
});

$("btn-disconnect").addEventListener("click", async () => {
  await enviarPost("desconectar", undefined, () => exibirToast("Conexão encerrada."));
});

// Modal 2: Parâmetros DMC + Dados da Planta (ambos editáveis + Restaurar Padrão)
$("dmc-params-form").addEventListener("input", () => {
  rascunhoDmcEditado = true;
  $("dmc-form-error").hidden = true;
  atualizarPreviaDiscreta();
});

function lerPayloadParametrosDmc() {
  const sintonia = {
    horizonte_predicao: Math.trunc($("param-n").valueAsNumber),
    horizonte_controle: Math.trunc($("param-nu").valueAsNumber),
    peso_erro: $("param-q").valueAsNumber,
    peso_movimento: $("param-r").valueAsNumber,
    alpha: $("param-alpha").valueAsNumber,
  };
  const modelo = {
    ganho: $("plant-k").valueAsNumber,
    tau_s: $("plant-tau").valueAsNumber,
    ts_s: $("plant-ts").valueAsNumber,
    u_eq_v: $("plant-ueq").valueAsNumber,
    y_eq_ma: $("plant-yeq").valueAsNumber,
  };
  if (sintonia.horizonte_controle > sintonia.horizonte_predicao) {
    throw new Error("O horizonte de controle Nu não pode ser maior que o horizonte de predição N.");
  }
  if (!(sintonia.alpha >= 0 && sintonia.alpha < 1)) {
    throw new Error("O fator α deve estar entre 0 e 0,999.");
  }
  if ([modelo.ganho, modelo.tau_s, modelo.ts_s].some((v) => !Number.isFinite(v) || v <= 0)) {
    throw new Error("Ganho K, constante τ e período Ts devem ser positivos.");
  }
  return { modelo, sintonia };
}

$("btn-restore-dmc").addEventListener("click", async () => {
  const modPadrao = estado?.modelo_padrao ?? MODELO_BANCADA_PADRAO;
  const sintPadrao = estado?.sintonia_padrao ?? SINTONIA_BANCADA_PADRAO;
  const payload = {
    modelo: {
      ts_s: modPadrao.ts_s,
      ganho: modPadrao.ganho,
      tau_s: modPadrao.tau_s,
      u_eq_v: modPadrao.u_eq_v,
      y_eq_ma: modPadrao.y_eq_ma,
    },
    sintonia: { ...sintPadrao },
  };
  rascunhoDmcEditado = false;
  await enviarPost("parametros-dmc", payload, () => {
    sincronizarFormularioDmc();
    exibirToast("Parâmetros originais da planta e do DMC restaurados.");
  });
});

$("dmc-params-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const payload = lerPayloadParametrosDmc();
    const ok = await enviarPost("parametros-dmc", payload, () => {
      rascunhoDmcEditado = false;
      exibirToast("Parâmetros da planta e do DMC salvos.");
    });
    if (ok) fecharModal($("modal-dmc"));
  } catch (erro) {
    definirTexto("dmc-form-error", erro.message);
    $("dmc-form-error").hidden = false;
  }
});

// Modal 3: Limites do DMC Restrito (exclusivamente soft em y com ξ)
$("limits-form").addEventListener("input", () => {
  rascunhoLimitesEditado = true;
  $("limits-form-error").hidden = true;
});

function lerPayloadLimites() {
  const payload = {
    u: {
      ativo: $("lim-u-active").checked,
      minimo: $("lim-u-min").valueAsNumber,
      maximo: $("lim-u-max").valueAsNumber,
    },
    du: {
      ativo: $("lim-du-active").checked,
      minimo: $("lim-du-min").valueAsNumber,
      maximo: $("lim-du-max").valueAsNumber,
    },
    y: {
      ativo: $("lim-y-active").checked,
      minimo: $("lim-y-min").valueAsNumber,
      maximo: $("lim-y-max").valueAsNumber,
      penalidade: $("lim-y-penalty").valueAsNumber,
    },
  };
  for (const [nome, faixa] of [["u", payload.u], ["Δu", payload.du], ["y", payload.y]]) {
    if (!Number.isFinite(faixa.minimo) || !Number.isFinite(faixa.maximo) || faixa.minimo > faixa.maximo) {
      throw new Error(`Em ${nome}, o limite mínimo não pode exceder o máximo.`);
    }
  }
  if (!Number.isFinite(payload.y.penalidade) || payload.y.penalidade <= 0) {
    throw new Error("A penalidade ρ da folga ξ deve ser maior que zero.");
  }
  return payload;
}

$("btn-restore-limits").addEventListener("click", async () => {
  const padrao = estado?.restricoes_padrao ?? RESTRICOES_BANCADA_PADRAO;
  rascunhoLimitesEditado = false;
  await enviarPost("restricoes", padrao, () => {
    sincronizarFormularioLimites();
    exibirToast("Limites padrão do DMC Restrito restaurados.");
  });
});

$("limits-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const payload = lerPayloadLimites();
    const ok = await enviarPost("restricoes", payload, () => {
      rascunhoLimitesEditado = false;
      exibirToast("Limites do DMC Restrito salvos.");
    });
    if (ok) fecharModal($("modal-limits"));
  } catch (erro) {
    definirTexto("limits-form-error", erro.message);
    $("limits-form-error").hidden = false;
  }
});

// Filtro do Modal de Eventos
$("events-filter").addEventListener("change", renderizarListaEventos);

// Inicialização dos gráficos SVG, redimensionamento e stream SSE
window.registrarInteracaoGrafico($("level-chart"));
window.registrarInteracaoGrafico($("command-chart"));
new ResizeObserver(() => { if (estado) window.desenharGraficosDMC(estado); }).observe($("level-chart"));
new ResizeObserver(() => { if (estado) window.desenharGraficosDMC(estado); }).observe($("command-chart"));

setInterval(atualizarIdadeAmostra, 250);
atualizarControles();
carregarEstadoInicial();
iniciarStreamEventos();
