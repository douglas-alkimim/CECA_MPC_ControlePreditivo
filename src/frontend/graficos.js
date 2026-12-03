/**
 * @fileoverview Renderização SVG offline dos gráficos de Controle Preditivo DMC.
 *
 * Desenha sem dependências externas:
 *   1. Gráfico de Nível (mA): PV, SP, horizonte futuro previsto ŷ(k+1..k+N),
 *      limites originais [y_min, y_max] e limites relaxados pela folga [y_min - ξ, y_max + ξ].
 *   2. Gráfico de Atuação (V e V/amostra): sinal confirmado u em degrau,
 *      incrementos aplicados Δu e respectivos limites operacionais ativos.
 *   3. Crosshair interativo e tooltip detalhado sob o cursor.
 */

"use strict";

const NS_SVG = "http://www.w3.org/2000/svg";
const fmt2 = new Intl.NumberFormat("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtAxis = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 2 });

/**
 * Formata um número finito no padrão brasileiro ou retorna travessão.
 * @param {number|null|undefined} valor Valor numérico a formatar.
 * @param {Intl.NumberFormat} [formatador=fmt2] Instância de formatação.
 * @returns {string}
 */
function formatarNumeroGrafico(valor, formatador = fmt2) {
  return Number.isFinite(valor) ? formatador.format(valor) : "—";
}

/**
 * Cria um elemento SVG com atributos e texto opcional.
 * @param {string} tag Nome do elemento SVG.
 * @param {Record<string, string|number>} atributos Mapa de atributos.
 * @param {string} [texto] Conteúdo textual opcional.
 * @returns {SVGElement}
 */
function criarSvg(tag, atributos, texto) {
  const el = document.createElementNS(NS_SVG, tag);
  for (const [chave, valor] of Object.entries(atributos)) {
    el.setAttribute(chave, String(valor));
  }
  if (texto !== undefined) el.textContent = texto;
  return el;
}

/**
 * Calcula o domínio vertical [min, max] com margem visual confortável.
 * @param {number[]} valores Valores observados e limites ativos.
 * @param {[number, number]} padrao Domínio reserva quando não há valores.
 * @param {number} amplitudeMinima Amplitude mínima para evitar zoom excessivo em ruído.
 * @returns {[number, number]}
 */
function calcularDominio(valores, padrao, amplitudeMinima) {
  const validos = valores.filter(Number.isFinite);
  if (!validos.length) return padrao;
  const menor = Math.min(...validos);
  const maior = Math.max(...validos);
  const span = maior - menor;
  const margem = Math.max(span * 0.14, (amplitudeMinima - span) / 2, 0.15);
  return [menor - margem, maior + margem];
}

/**
 * Renderiza ambos os gráficos (Nível e Atuação) a partir do estado atual.
 * @param {object} estado Instantâneo completo publicado pelo servidor.
 */
function desenharGraficosDMC(estado) {
  if (!estado) return;

  const amostras = (estado.telemetria ?? []).filter((linha) => Number.isFinite(linha.tempo_s));
  const previsao = estado.modo === "fechada" ? (estado.previsao_futura ?? []) : [];

  const ultimoTempoAmostra = amostras.at(-1)?.tempo_s ?? 0;
  const ultimoTempoPrevisao = previsao.at(-1)?.tempo_s ?? ultimoTempoAmostra;
  const fimJanela = Math.max(20, ultimoTempoPrevisao);
  const inicioJanela = Math.max(0, ultimoTempoAmostra - 90);
  const visiveis = amostras.filter((linha) => linha.tempo_s >= inicioJanela);

  const controladorAlvo = estado.modo === "fechada"
    ? estado.controlador
    : estado.controlador_selecionado;
  const modoRestritoVisivel = controladorAlvo === "dmc_restrito";
  const restricoes = modoRestritoVisivel ? estado.restricoes : null;

  const yAtivo = Boolean(restricoes?.y?.ativo);
  const uAtivo = Boolean(restricoes?.u?.ativo);
  const duAtivo = Boolean(restricoes?.du?.ativo);

  const yLimites = yAtivo ? [restricoes.y.minimo, restricoes.y.maximo] : [];
  const uLimites = uAtivo ? [restricoes.u.minimo, restricoes.u.maximo] : [];
  const duLimites = duAtivo ? [restricoes.du.minimo, restricoes.du.maximo] : [];

  // Atualiza itens dinâmicos das legendas
  document.getElementById("pred-legend").hidden = previsao.length === 0;
  document.getElementById("y-limit-legend").hidden = !yAtivo;
  document.getElementById("y-slack-legend").hidden = !yAtivo;
  document.getElementById("u-limit-legend").hidden = !uAtivo;
  document.getElementById("du-trace-legend").hidden = !duAtivo;
  document.getElementById("du-limit-legend").hidden = !duAtivo;

  const temNivel = visiveis.some((r) => Number.isFinite(r.pv_ma) || Number.isFinite(r.sp_ma));
  const temComando = visiveis.some((r) => Number.isFinite(r.u_confirmado_v));
  document.getElementById("level-empty").hidden = temNivel;
  document.getElementById("command-empty").hidden = temComando;

  // Coleta valores extremos de nível incluindo predição futura e folga ξ
  const xiMaximoJanela = yAtivo
    ? Math.max(0, ...visiveis.map((r) => Number.isFinite(r.folga_ma) ? r.folga_ma : 0))
    : 0;
  const limitesExpandidosY = yAtivo
    ? [yLimites[0] - xiMaximoJanela, yLimites[1] + xiMaximoJanela]
    : [];

  const valoresNivel = [
    ...visiveis.flatMap((r) => [r.pv_ma, r.sp_ma]),
    ...previsao.map((p) => p.pv_ma),
    ...yLimites,
    ...limitesExpandidosY,
  ];
  const dominioNivel = calcularDominio(valoresNivel, [8, 16], 2.2);

  desenharGraficoNivel(
    document.getElementById("level-chart"),
    visiveis,
    previsao,
    [inicioJanela, fimJanela],
    dominioNivel,
    yAtivo ? yLimites : null
  );

  const dominioU = [
    Math.min(0, ...uLimites),
    Math.max(10, ...uLimites),
  ];
  const valoresDu = [
    ...visiveis.map((r) => r.du_aplicado_v),
    ...duLimites,
  ];
  const spanDuMin = duAtivo ? Math.max(0.3, 1.5 * (duLimites[1] - duLimites[0])) : 0.5;
  const dominioDu = duAtivo ? calcularDominio(valoresDu, [-0.75, 0.75], spanDuMin) : null;

  desenharGraficoAtuacao(
    document.getElementById("command-chart"),
    visiveis,
    [inicioJanela, Math.max(20, ultimoTempoAmostra)],
    dominioU,
    uAtivo ? uLimites : null,
    dominioDu,
    duAtivo ? duLimites : null
  );
}

/**
 * Desenha o gráfico de Nível com PV, SP, predição futura, limites originais e limites ± ξ.
 */
function desenharGraficoNivel(svg, linhas, previsao, tempos, dominio, yLimites) {
  const largura = svg.clientWidth;
  const altura = svg.clientHeight;
  if (!largura || !altura) return;
  svg.setAttribute("viewBox", `0 0 ${largura} ${altura}`);

  const esq = 46;
  const dir = largura - 18;
  const topo = 24;
  const base = altura - 28;
  const spanT = Math.max(1e-6, tempos[1] - tempos[0]);
  const mapX = (t) => esq + ((t - tempos[0]) / spanT) * (dir - esq);
  const mapY = (v) => base - ((v - dominio[0]) / (dominio[1] - dominio[0])) * (base - topo);

  const frag = document.createDocumentFragment();
  const add = (tag, attrs, txt) => {
    const el = criarSvg(tag, attrs, txt);
    frag.append(el);
    return el;
  };

  // Grade e eixos
  desenharGradeBase(add, esq, dir, topo, base, tempos, dominio, "mA", null);

  // Limites originais [y_min, y_max] + Limites relaxados pela folga [y_min - ξ, y_max + ξ]
  const ultima = linhas.at(-1);
  const xiAtual = Number.isFinite(ultima?.folga_ma) ? Math.max(0, ultima.folga_ma) : 0;

  if (yLimites) {
    const [yMin, yMax] = yLimites;
    const yPosMax = mapY(yMax);
    const yPosMin = mapY(yMin);

    // Faixa sombreada nominal entre y_min e y_max
    add("rect", {
      x: esq,
      y: Math.min(yPosMax, yPosMin),
      width: dir - esq,
      height: Math.abs(yPosMin - yPosMax),
      class: "chart-band-y",
    });

    // Se ξ > 0 no instante atual, destaca a faixa extra aberta pela folga
    if (xiAtual > 1e-4) {
      const yPosMaxXi = mapY(yMax + xiAtual);
      const yPosMinXi = mapY(yMin - xiAtual);
      add("rect", {
        x: esq,
        y: Math.min(yPosMaxXi, yPosMax),
        width: dir - esq,
        height: Math.abs(yPosMax - yPosMaxXi),
        class: "chart-band-xi",
      });
      add("rect", {
        x: esq,
        y: Math.min(yPosMin, yPosMinXi),
        width: dir - esq,
        height: Math.abs(yPosMinXi - yPosMin),
        class: "chart-band-xi",
      });
    }

    // Retas horizontais dos limites originais y_min e y_max
    add("line", { x1: esq, y1: yPosMax, x2: dir, y2: yPosMax, class: "chart-limit limit-y", "data-limit": "y-max" });
    add("line", { x1: esq, y1: yPosMin, x2: dir, y2: yPosMin, class: "chart-limit limit-y", "data-limit": "y-min" });

    add("text", { x: esq + 6, y: yPosMax - 5, class: "chart-label" }, `y_max = ${fmt2.format(yMax)} mA`);
    add("text", { x: esq + 6, y: yPosMin + 12, class: "chart-label" }, `y_min = ${fmt2.format(yMin)} mA`);

    // Curvas dinâmicas de y_max + ξ(t) e y_min - ξ(t) ao longo das amostras + horizonte
    const caminhoSupXi = [];
    const caminhoInfXi = [];
    if (linhas.length > 0) {
      linhas.forEach((row, idx) => {
        const xi = Number.isFinite(row.folga_ma) ? Math.max(0, row.folga_ma) : 0;
        const cmd = idx === 0 ? "M" : "L";
        caminhoSupXi.push(`${cmd}${mapX(row.tempo_s)},${mapY(yMax + xi)}`);
        caminhoInfXi.push(`${cmd}${mapX(row.tempo_s)},${mapY(yMin - xi)}`);
      });
      const xFinal = mapX(tempos[1]);
      caminhoSupXi.push(`L${xFinal},${mapY(yMax + xiAtual)}`);
      caminhoInfXi.push(`L${xFinal},${mapY(yMin - xiAtual)}`);
    } else {
      caminhoSupXi.push(`M${esq},${yPosMax} L${dir},${yPosMax}`);
      caminhoInfXi.push(`M${esq},${yPosMin} L${dir},${yPosMin}`);
    }

    add("path", { d: caminhoSupXi.join(" "), class: "chart-limit limit-xi", "data-limit": "y-max-xi" });
    add("path", { d: caminhoInfXi.join(" "), class: "chart-limit limit-xi", "data-limit": "y-min-xi" });

    const textoSupXi = xiAtual > 1e-4
      ? `y_max + ξ = ${fmt2.format(yMax + xiAtual)} mA (ξ=${fmt2.format(xiAtual)})`
      : `y_max + ξ = ${fmt2.format(yMax)} mA (ξ=0)`;
    const textoInfXi = xiAtual > 1e-4
      ? `y_min − ξ = ${fmt2.format(yMin - xiAtual)} mA`
      : `y_min − ξ = ${fmt2.format(yMin)} mA`;

    add("text", {
      x: dir - 6,
      y: mapY(yMax + xiAtual) - 5,
      "text-anchor": "end",
      class: "chart-label",
      fill: "#ffd166",
    }, textoSupXi);
    add("text", {
      x: dir - 6,
      y: mapY(yMin - xiAtual) + 12,
      "text-anchor": "end",
      class: "chart-label",
      fill: "#ffd166",
    }, textoInfXi);
  }

  // Séries medidas: SP e PV
  desenharSerieContinua(add, linhas, "sp_ma", "sp", mapX, mapY, false);
  desenharSerieContinua(add, linhas, "pv_ma", "pv", mapX, mapY, false);

  // Curva de predição futura ŷ(k+1 ... k+N) partindo da última PV válida
  if (previsao.length > 0 && Number.isFinite(ultima?.pv_ma)) {
    const dPred = [`M${mapX(ultima.tempo_s)},${mapY(ultima.pv_ma)}`];
    for (const ponto of previsao) {
      if (Number.isFinite(ponto.pv_ma)) {
        dPred.push(`L${mapX(ponto.tempo_s)},${mapY(ponto.pv_ma)}`);
      }
    }
    add("path", { d: dPred.join(" "), class: "chart-trace pred", "data-series": "previsao_ma" });
  }

  const crosshair = add("line", { x1: 0, y1: topo, x2: 0, y2: base, class: "chart-crosshair", hidden: "true" });
  svg.replaceChildren(frag);

  svg._metaGrafico = {
    linhas,
    esq,
    dir,
    tempos,
    crosshair,
    tooltip: document.getElementById("level-tooltip"),
    formatarTooltip: (amostra) => {
      const partes = [
        `t = ${fmt2.format(amostra.tempo_s)} s`,
        `PV = ${formatarNumeroGrafico(amostra.pv_ma)} mA`,
        `SP = ${formatarNumeroGrafico(amostra.sp_ma)} mA`,
      ];
      if (yLimites) {
        const xi = Number.isFinite(amostra.folga_ma) ? Math.max(0, amostra.folga_ma) : 0;
        partes.push(`Folga ξ = ${fmt2.format(xi)} mA`);
        partes.push(`Faixa y ± ξ: [${fmt2.format(yLimites[0] - xi)}; ${fmt2.format(yLimites[1] + xi)}] mA`);
      }
      return partes;
    },
  };
}

/**
 * Desenha o gráfico de Atuação (comando u em degrau e incremento Δu opcional).
 */
function desenharGraficoAtuacao(svg, linhas, tempos, dominioU, uLimites, dominioDu, duLimites) {
  const largura = svg.clientWidth;
  const altura = svg.clientHeight;
  if (!largura || !altura) return;
  svg.setAttribute("viewBox", `0 0 ${largura} ${altura}`);

  const esq = 46;
  const dir = largura - (dominioDu ? 64 : 18);
  const topo = 24;
  const base = altura - 28;
  const spanT = Math.max(1e-6, tempos[1] - tempos[0]);
  const mapX = (t) => esq + ((t - tempos[0]) / spanT) * (dir - esq);
  const mapYU = (v) => base - ((v - dominioU[0]) / (dominioU[1] - dominioU[0])) * (base - topo);
  const mapYDu = dominioDu
    ? (v) => base - ((v - dominioDu[0]) / (dominioDu[1] - dominioDu[0])) * (base - topo)
    : null;

  const frag = document.createDocumentFragment();
  const add = (tag, attrs, txt) => {
    const el = criarSvg(tag, attrs, txt);
    frag.append(el);
    return el;
  };

  desenharGradeBase(
    add,
    esq,
    dir,
    topo,
    base,
    tempos,
    dominioU,
    "V",
    dominioDu ? { unidade: "V/amostra", dominio: dominioDu } : null
  );

  if (uLimites) {
    for (const [idx, lim] of uLimites.entries()) {
      const py = mapYU(lim);
      add("line", {
        x1: esq,
        y1: py,
        x2: dir,
        y2: py,
        class: "chart-limit limit-u",
        "data-limit": idx === 0 ? "u-min" : "u-max",
      });
    }
  }

  if (duLimites && mapYDu) {
    for (const [idx, lim] of duLimites.entries()) {
      const py = mapYDu(lim);
      add("line", {
        x1: esq,
        y1: py,
        x2: dir,
        y2: py,
        class: "chart-limit limit-du",
        "data-limit": idx === 0 ? "du-min" : "du-max",
      });
    }
  }

  desenharSerieContinua(add, linhas, "u_confirmado_v", "voltage", mapX, mapYU, true);
  if (mapYDu) {
    desenharSerieContinua(add, linhas, "du_aplicado_v", "delta", mapX, mapYDu, false);
  }

  const crosshair = add("line", { x1: 0, y1: topo, x2: 0, y2: base, class: "chart-crosshair", hidden: "true" });
  svg.replaceChildren(frag);

  svg._metaGrafico = {
    linhas,
    esq,
    dir,
    tempos,
    crosshair,
    tooltip: document.getElementById("command-tooltip"),
    formatarTooltip: (amostra) => [
      `t = ${fmt2.format(amostra.tempo_s)} s`,
      `u = ${formatarNumeroGrafico(amostra.u_confirmado_v)} V (PWM ${amostra.pwm ?? "—"})`,
      `Δu = ${formatarNumeroGrafico(amostra.du_aplicado_v)} V/amostra`,
    ],
  };
}

/**
 * Desenha linhas de grade, rótulos numéricos e eixos principais/secundários.
 */
function desenharGradeBase(add, esq, dir, topo, base, tempos, dominio, unidade, secundario) {
  const divisoes = 4;
  add("text", { x: esq, y: 14, class: "chart-label" }, unidade);
  if (secundario) {
    add("text", { x: dir + 6, y: 14, class: "chart-label", "data-axis": "du" }, secundario.unidade);
  }

  for (let i = 0; i <= divisoes; i += 1) {
    const r = i / divisoes;
    const py = base - r * (base - topo);
    add("line", { x1: esq, y1: py, x2: dir, y2: py, class: "chart-gridline" });

    const valorY = dominio[0] + r * (dominio[1] - dominio[0]);
    add("text", { x: esq - 7, y: py + 3.5, "text-anchor": "end", class: "chart-label" }, formatarNumeroGrafico(valorY, fmtAxis));

    if (secundario) {
      const dom2 = secundario.dominio;
      const valorY2 = dom2[0] + r * (dom2[1] - dom2[0]);
      add("text", { x: dir + 6, y: py + 3.5, class: "chart-label" }, formatarNumeroGrafico(valorY2, fmtAxis));
    }

    const tempoTick = tempos[0] + r * (tempos[1] - tempos[0]);
    const px = esq + r * (dir - esq);
    add("line", { x1: px, y1: topo, x2: px, y2: base, class: "chart-gridline" });
    add(
      "text",
      { x: px, y: base + 17, "text-anchor": i === divisoes ? "end" : "middle", class: "chart-label" },
      `${formatarNumeroGrafico(tempoTick, fmtAxis)} s`
    );
  }

  add("line", { x1: esq, y1: base, x2: dir, y2: base, class: "chart-axis" });
  add("line", { x1: esq, y1: topo, x2: esq, y2: base, class: "chart-axis" });
  if (secundario) {
    add("line", { x1: dir, y1: topo, x2: dir, y2: base, class: "chart-axis" });
  }
}

/**
 * Traça uma série temporal contínua ou em degrau (zero-order hold).
 */
function desenharSerieContinua(add, linhas, chave, classeCss, mapX, mapY, emDegrau) {
  let conectado = false;
  let ultimoPonto = null;
  const comandosPath = [];

  for (const linha of linhas) {
    const valor = linha[chave];
    if (!Number.isFinite(valor)) {
      conectado = false;
      continue;
    }
    const px = mapX(linha.tempo_s);
    const py = mapY(valor);
    if (conectado && emDegrau) {
      comandosPath.push(`H${px}V${py}`);
    } else {
      comandosPath.push(`${conectado ? "L" : "M"}${px},${py}`);
    }
    ultimoPonto = [px, py];
    conectado = true;
  }

  if (ultimoPonto) {
    add("path", { d: comandosPath.join(" "), class: `chart-trace ${classeCss}`, "data-series": chave });
    add("circle", { cx: ultimoPonto[0], cy: ultimoPonto[1], r: 3.2, class: `chart-point ${classeCss}` });
  }
}

/**
 * Ativa a inspeção por ponteiro (crosshair + tooltip) em um elemento SVG.
 * @param {SVGElement} svg Elemento do gráfico.
 */
function registrarInteracaoGrafico(svg) {
  svg.addEventListener("pointermove", (ev) => {
    const meta = svg._metaGrafico;
    if (!meta || !meta.linhas.length) return;
    const ret = svg.getBoundingClientRect();
    const posX = ev.clientX - ret.left;
    if (posX < meta.esq || posX > meta.dir) {
      ocultarTooltipGrafico(svg);
      return;
    }

    const proporcao = (posX - meta.esq) / Math.max(1, meta.dir - meta.esq);
    const tempoAlvo = meta.tempos[0] + proporcao * (meta.tempos[1] - meta.tempos[0]);

    let maisProxima = meta.linhas[0];
    let menorDist = Math.abs(maisProxima.tempo_s - tempoAlvo);
    for (const cand of meta.linhas) {
      const dist = Math.abs(cand.tempo_s - tempoAlvo);
      if (dist < menorDist) {
        menorDist = dist;
        maisProxima = cand;
      }
    }

    const xAmostra = meta.esq + ((maisProxima.tempo_s - meta.tempos[0]) / Math.max(1e-6, meta.tempos[1] - meta.tempos[0])) * (meta.dir - meta.esq);
    meta.crosshair.removeAttribute("hidden");
    meta.crosshair.setAttribute("x1", String(xAmostra));
    meta.crosshair.setAttribute("x2", String(xAmostra));

    const linhasTexto = meta.formatarTooltip(maisProxima);
    meta.tooltip.replaceChildren(
      ...linhasTexto.map((txt) => {
        const div = document.createElement("div");
        div.textContent = txt;
        return div;
      })
    );
    meta.tooltip.hidden = false;
  });

  svg.addEventListener("pointerleave", () => ocultarTooltipGrafico(svg));
}

function ocultarTooltipGrafico(svg) {
  const meta = svg._metaGrafico;
  if (!meta) return;
  meta.crosshair.setAttribute("hidden", "true");
  meta.tooltip.hidden = true;
}

window.desenharGraficosDMC = desenharGraficosDMC;
window.registrarInteracaoGrafico = registrarInteracaoGrafico;
