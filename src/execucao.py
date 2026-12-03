"""Laço em tempo real, supervisão do loop 4–20 mA e gravação de logs de sessão.

Concentra em um único módulo:
    - ``RegistroSessao``: gravação incremental de ``config.json``, ``telemetria.csv`` e
      ``eventos.jsonl`` em ``logs/<id>/``.
    - ``LacoControle``: thread determinística de aquisição, verificação de integridade
      do sinal 4–20 mA (0,880 a 4,400 V em 220 Ω), execução do DMC Irrestrito ou
      DMC Restrito (com folga ξ) e parada segura em contingências.
"""

import csv
import json
from collections import deque
from concurrent.futures import Future
from dataclasses import asdict
from datetime import UTC, datetime
from logging import getLogger
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal
from uuid import uuid4

from src.dmc_base import (
    ARQUIVO_GANHO_PADRAO,
    SINTONIA_PADRAO,
    FalhaControle,
    SintoniaDMC,
    garantir_ganho_dmc,
)
from src.dmc_irrestrito import ControladorDMCIrrestrito
from src.dmc_restrito import RESTRICOES_PADRAO, ControladorDMCRestrito, PerfilRestricoes
from src.planta import (
    BAUD,
    MODELO_PADRAO,
    PWM_SEGURO,
    Amostra,
    ErroComunicacao,
    Escalas,
    LimitesFisicos,
    ModeloNominal,
    SerialArduino,
    SimuladorPlanta,
    calcular_watchdog_ms,
    supervisionar,
    validar_porta,
)

VERSAO_SOFTWARE: str = "2.1.0"
LOGGER = getLogger(__name__)
TipoControladorDMC = Literal["dmc_irrestrito", "dmc_restrito"]
NOMES_CONTROLADORES: tuple[TipoControladorDMC, ...] = ("dmc_irrestrito", "dmc_restrito")

CAMPOS_TELEMETRIA: tuple[str, ...] = (
    "timestamp_pc",
    "tempo_s",
    "origem",
    "sequencia",
    "amostra_valida",
    "modo",
    "controlador",
    "adc_bruto",
    "tensao_a0_v",
    "pv_ma",
    "sp_ma",
    "u_pedido_v",
    "u_confirmado_v",
    "pwm_lido",
    "pwm",
    "du_aplicado_v",
    "calculo_ms",
    "status_solver",
    "folga_ma",
    "intervencao",
    "watchdog",
)


def instante_utc() -> str:
    """Retorna o carimbo de tempo atual em ISO 8601 UTC com milissegundos."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class RegistroSessao:
    """Mantém os arquivos de auditoria (CSV, JSONL e config) de uma sessão."""

    def __init__(self, raiz: Path) -> None:
        self.id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
        self.pasta = raiz.resolve() / self.id

    def iniciar(self, config: dict) -> None:
        """Cria a pasta da sessão, salva ``config.json`` e inicializa os registros."""
        self.pasta.mkdir(parents=True, exist_ok=False)
        self.configurar(config)
        (self.pasta / "eventos.jsonl").touch()
        with (self.pasta / "telemetria.csv").open("w", encoding="utf-8", newline="") as arq:
            csv.DictWriter(arq, CAMPOS_TELEMETRIA).writeheader()

    def configurar(self, config: dict) -> None:
        """Grava atomicamente o arquivo ``config.json`` atualizado."""
        temp = self.pasta / "config.tmp"
        temp.write_text(
            json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        temp.replace(self.pasta / "config.json")

    def evento(self, registro: dict) -> None:
        """Adiciona um evento JSON ao arquivo ``eventos.jsonl``."""
        with (self.pasta / "eventos.jsonl").open("a", encoding="utf-8", newline="\n") as arq:
            arq.write(json.dumps(registro, ensure_ascii=False, allow_nan=False) + "\n")

    def telemetria(self, linha: dict) -> None:
        """Adiciona uma amostra ao arquivo ``telemetria.csv``."""
        with (self.pasta / "telemetria.csv").open("a", encoding="utf-8", newline="") as arq:
            csv.DictWriter(arq, CAMPOS_TELEMETRIA).writerow(linha)


class ErroOperacao(RuntimeError):
    """Representa uma ação recusada por estado inválido ou falha física."""

    def __init__(self, codigo: str, mensagem: str, status: int = 409) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.status = status


class LacoControle:
    """Gerencia a sessão ativa, os controladores DMC e o ciclo determinístico."""

    def __init__(
        self,
        logs: Path,
        *,
        escalas: Escalas | None = None,
        contingencia: str = "seguro",
        fabrica_serial=None,
        intervalo_s: float | None = None,
        arquivo_ganho: Path | None = ARQUIVO_GANHO_PADRAO,
    ) -> None:
        if contingencia not in {"seguro", "manter"}:
            raise ValueError("A contingência deve ser 'seguro' ou 'manter'.")

        self.logs = logs
        self.arquivo_ganho = arquivo_ganho
        self.modelo: ModeloNominal = MODELO_PADRAO
        self.sintonia: SintoniaDMC = SINTONIA_PADRAO
        self.restricoes: PerfilRestricoes = RESTRICOES_PADRAO
        self.escalas: Escalas = escalas or Escalas()
        self.limites: LimitesFisicos = LimitesFisicos(pwm_seguro=PWM_SEGURO)
        self.contingencia = contingencia
        self.idade_max_s = 0.75
        self._intervalo_fixo_teste = intervalo_s
        self.intervalo_s = intervalo_s if intervalo_s is not None else self.modelo.ts_s
        self.fabrica_serial = fabrica_serial or SerialArduino

        self._reconstruir_controladores()
        self._trava = Lock()
        self._fim = Event()
        self._thread: Thread | None = None
        self._pedidos: deque[tuple[str, dict, Future]] = deque()
        self._revisao = 0

        self.origem: str | None = None
        self.porta: str | None = None
        self.transporte: SerialArduino | SimuladorPlanta | None = None
        self.versao_protocolo: str | None = None
        self.registro: RegistroSessao | None = None
        self.erro_registro: str | None = None
        self.ultimo_evento: dict | None = None
        self.eventos: deque[dict] = deque(maxlen=80)
        self.sessao_em_andamento = False

        self.modo: Literal["aberta", "fechada"] = "aberta"
        self.controlador_selecionado: TipoControladorDMC = "dmc_irrestrito"
        self.controlador: TipoControladorDMC | None = None
        self.atuando = False
        self.telemetria: deque[dict] = deque(maxlen=300)
        self.previsao_futura: list[dict[str, float]] = []

        self._reiniciar_medicoes()
        self._estado = self._montar_estado()

    def _reconstruir_controladores(self) -> None:
        """Carrega de ``dmc/ganho_dmc.json`` (ou calcula e salva) as matrizes do DMC."""
        matrizes = garantir_ganho_dmc(self.modelo, self.sintonia, self.arquivo_ganho)
        self.origem_ganho = matrizes.origem
        self.controladores = {
            "dmc_irrestrito": ControladorDMCIrrestrito(
                self.modelo, self.sintonia, matrizes=matrizes, arquivo_cache=self.arquivo_ganho
            ),
            "dmc_restrito": ControladorDMCRestrito(
                self.modelo, self.sintonia, matrizes=matrizes, arquivo_cache=self.arquivo_ganho
            ),
        }

    def iniciar(self) -> None:
        """Inicia a thread em segundo plano do ciclo de amostragem."""
        with self._trava:
            if self._thread is not None:
                return
            self._fim.clear()
            self._thread = Thread(target=self._executar, name="controle-dmc", daemon=True)
            self._thread.start()

    def encerrar(self) -> None:
        """Encerra o laço e aguarda parada segura caso haja sessão ativa."""
        with self._trava:
            thread = self._thread
            self._fim.set()
        if thread is not None:
            thread.join()
        with self._trava:
            self._thread = None

    def solicitar(self, operacao: str, **dados) -> Future:
        """Agenda uma operação para a próxima fronteira de ciclo."""
        futuro: Future = Future()
        with self._trava:
            if self._thread is None or self._fim.is_set():
                raise ErroOperacao("laco_indisponivel", "Laço de controle indisponível.", 503)
            if operacao in {"parar", "desconectar"}:
                while self._pedidos:
                    _, _, pendente = self._pedidos.popleft()
                    if not pendente.done():
                        pendente.set_exception(
                            ErroOperacao("pedido_cancelado", "Cancelado por parada prioritária.")
                        )
            elif len(self._pedidos) >= 8:
                raise ErroOperacao("fila_ocupada", "Muitas alterações pendentes.", 503)
            self._pedidos.append((operacao, dados, futuro))
        return futuro

    def estado(self) -> tuple[int, dict]:
        """Retorna a revisão atual e o instantâneo público do estado."""
        with self._trava:
            copia = self._estado.copy()
            copia["revisao"] = self._revisao
            instante = copia.pop("_instante_amostra")
            if instante is not None:
                copia["idade_amostra_s"] = max(0.0, monotonic() - instante)
            return self._revisao, copia

    def _reiniciar_medicoes(self) -> None:
        self.pv: float | None = None
        self.tensao_a0_v: float | None = None
        self.amostras_consecutivas = 0
        self.sp: float | None = None
        self.pwm: int | None = None
        self.instante_amostra: float | None = None
        self.ultimo_watchdog = False
        self.movimentos: deque[float] = deque(maxlen=550)
        self.du_pendente = 0.0
        self.manual_pendente: float | None = None
        self.historico_interrompido = True
        self.previsao_futura = []
        self.folga_ativa = False

    def _executar(self) -> None:
        proximo = monotonic()
        try:
            while not self._fim.wait(max(0.0, proximo - monotonic())):
                self._ciclo()
                proximo += self.intervalo_s
                agora = monotonic()
                if proximo <= agora:
                    saltos = int((agora - proximo) / self.intervalo_s) + 1
                    proximo += saltos * self.intervalo_s
        finally:
            if self.transporte is not None:
                self._desconectar()
            self._publicar()
            with self._trava:
                while self._pedidos:
                    _, _, fut = self._pedidos.popleft()
                    if not fut.done():
                        fut.set_exception(ErroOperacao("laco_encerrado", "Painel encerrado.", 503))

    def _ciclo(self) -> None:
        self.inicio_ciclo = monotonic()
        self.amostra: Amostra | None = None
        self.valida = False
        self.pedido_v = self.du_aplicado = self.calculo_ms = self.folga = None
        self.solver = self.intervencao = self.falha_ciclo = None
        estava_conectado = self.transporte is not None

        with self._trava:
            pedido = self._pedidos.popleft() if self._pedidos else None

        erro: ErroOperacao | None = None
        fechamento: dict | None = None
        op_nome: str | None = None
        if pedido is not None and not pedido[2].set_running_or_notify_cancel():
            pedido = None

        try:
            if pedido is not None:
                op_nome, dados, _ = pedido
                try:
                    if op_nome == "modo" and dados["modo"] == "fechada":
                        self._exigir_conexao()
                        fechamento = dados
                    else:
                        self._alterar(op_nome, dados)
                except ErroOperacao as exc:
                    erro = exc
                    if op_nome not in {"parar", "conectar"} or exc.status < 500:
                        self._evento(exc.codigo, str(exc), "aviso", operacao=op_nome)

            self.modo_ciclo, self.controlador_ciclo = self.modo, self.controlador
            if self.transporte is not None:
                recusa = self._amostrar_e_controlar(fechamento)
                self._registrar_ciclo()
                if recusa is not None:
                    erro = recusa
        except Exception as exc:
            LOGGER.exception("Falha interna no ciclo de controle")
            erro = ErroOperacao("falha_interna", f"Erro interno: {type(exc).__name__}.", 500)
            self._evento(erro.codigo, str(erro), "erro")
            if self.transporte is not None and not self._parada_segura(erro.codigo):
                self._fechar()

        if pedido is not None or estava_conectado or self.transporte is not None:
            self._publicar()

        if pedido is not None:
            _, _, futuro = pedido
            if erro is None and self.falha_ciclo and op_nome in {"conectar", "modo", "comando"}:
                erro = self.falha_ciclo
            if erro is None:
                futuro.set_result(self.estado()[1])
            else:
                futuro.set_exception(erro)

    def _alterar(self, operacao: str, dados: dict) -> None:
        if operacao == "conectar":
            self._conectar(**dados)
        elif operacao == "desconectar":
            self._exigir_conexao()
            self._desconectar()
        elif operacao == "parar":
            self._exigir_conexao()
            if not self._parada_segura("operador"):
                self._fechar()
                raise ErroOperacao("parada_sem_confirmacao", "Parada sem confirmação.", 502)
        elif operacao == "modo":
            self._mudar_modo(**dados)
        elif operacao == "controlador":
            self._exigir_aberta("Abra a malha antes de alternar entre DMC Irrestrito e Restrito.")
            escolhido = dados["controlador"]
            if escolhido not in NOMES_CONTROLADORES:
                raise ErroOperacao("controlador_invalido", "Controlador inválido.", 422)
            self.controlador_selecionado = escolhido
            self._evento("controlador_selecionado", f"Selecionado: {escolhido}.", controlador=escolhido)
        elif operacao == "comando":
            self._exigir_aberta("O comando manual está bloqueado em malha fechada.")
            self._exigir_conexao()
            self.manual_pendente = dados["u_v"]
            self.atuando = True
            self._evento("comando_manual_solicitado", "Comando manual solicitado.", u_pedido_v=self.manual_pendente)
        elif operacao == "setpoint":
            if self.modo != "fechada":
                raise ErroOperacao("sp_bloqueado", "Em malha aberta o SP acompanha a PV.")
            self.sp = dados["sp_ma"]
            self._evento("sp_alterado", "Setpoint atualizado.", sp_ma=self.sp)
        elif operacao == "restricoes":
            self._exigir_aberta("Os limites só podem ser editados em malha aberta.")
            self.restricoes = dados["restricoes"]
            self._evento("restricoes_alteradas", "Limites do DMC Restrito atualizados.")
            self._salvar_config()
        elif operacao == "parametros_dmc":
            self._exigir_aberta("Os parâmetros só podem ser editados em malha aberta.")
            novo_modelo: ModeloNominal = dados.get("modelo") or self.modelo
            nova_sintonia: SintoniaDMC = dados.get("sintonia") or self.sintonia
            mudou_ts = abs(novo_modelo.ts_s - self.modelo.ts_s) > 1e-12
            self.modelo = novo_modelo
            self.sintonia = nova_sintonia
            self._reconstruir_controladores()
            if self._intervalo_fixo_teste is None:
                self.intervalo_s = self.modelo.ts_s
            if mudou_ts:
                self._limpar_historico()
                if self.transporte is not None:
                    self.transporte.configurar_watchdog(calcular_watchdog_ms(self.modelo.ts_s))
            if isinstance(self.transporte, SimuladorPlanta):
                self.transporte.modelo = self.modelo
            self._evento(
                "parametros_dmc_alterados",
                "Parâmetros da planta/sintonia e arquivo dmc/ganho_dmc.json atualizados.",
                modelo=self.modelo.como_dicionario(),
                sintonia=self.sintonia.model_dump(),
            )
            self._salvar_config()

    def _salvar_config(self) -> None:
        if self.transporte is not None and self.registro is not None:
            self._gravar(self.registro.configurar, self._configuracao())

    def _exigir_conexao(self) -> None:
        if self.transporte is None:
            raise ErroOperacao("sem_conexao", "Conecte à Simulação ou ao Arduino primeiro.")

    def _exigir_aberta(self, mensagem: str) -> None:
        if self.modo != "aberta":
            raise ErroOperacao("edicao_bloqueada", mensagem)

    def _conectar(self, origem: str, porta: str | None = None) -> None:
        if self.transporte is not None:
            raise ErroOperacao("troca_exige_desconexao", "Desconecte antes de trocar a conexão.")
        if origem == "arduino":
            porta = validar_porta(porta or "") if porta else None
            if not porta:
                raise ErroOperacao("serial_porta_invalida", "Informe uma porta como COM5.", 422)
        elif origem != "simulacao" or porta is not None:
            raise ErroOperacao("origem_invalida", "Origem inválida.", 422)

        self._reiniciar_medicoes()
        self.telemetria.clear()
        self.eventos.clear()
        self.origem, self.porta = origem, porta
        self.versao_protocolo = self.erro_registro = None
        self.inicio_sessao = monotonic()
        self.registro = RegistroSessao(self.logs)
        self.sessao_em_andamento = True
        self._gravar(self.registro.iniciar, self._configuracao())

        wd_ms = calcular_watchdog_ms(self.modelo.ts_s)
        try:
            if origem == "simulacao":
                self.transporte = SimuladorPlanta(self.modelo, self.escalas)
            else:
                self.transporte = self.fabrica_serial(porta)
            self.versao_protocolo = self.transporte.connect(wd_ms)
        except ErroComunicacao as exc:
            self._comunicacao_evento(exc)
            self._fechar()
            self.sessao_em_andamento = False
            status_http = 422 if exc.codigo == "serial_porta_invalida" else 502
            raise ErroOperacao(exc.codigo, str(exc), status_http) from exc

        self._gravar(self.registro.configurar, self._configuracao())
        msg = "Simulação conectada." if origem == "simulacao" else f"Arduino conectado em {porta}."
        self._evento("conectado", msg, porta=porta, protocolo=self.versao_protocolo, watchdog_ms=wd_ms)

    def _mudar_modo(
        self,
        modo: Literal["aberta", "fechada"],
        controlador: TipoControladorDMC | None = None,
    ) -> None:
        self._exigir_conexao()
        if modo == "aberta":
            self._abrir_malha()
            self._evento("malha_aberta", "Malha aberta. Último PWM mantido.", pwm=self.pwm)
            return
        if self.modo == "fechada":
            raise ErroOperacao("troca_exige_malha_aberta", "Abra a malha antes de trocar o controlador.")

        escolhido = controlador or self.controlador_selecionado
        instancia = self.controladores.get(escolhido)
        if instancia is None:
            raise ErroOperacao("controlador_invalido", "Controlador inválido.", 422)

        idade = monotonic() - self.instante_amostra if self.instante_amostra else float("inf")
        if self.amostras_consecutivas < instancia.minimo_amostras or idade > self.modelo.ts_s + self.idade_max_s:
            raise ErroOperacao(
                "historico_insuficiente",
                "Aguarde pelo menos duas amostras válidas consecutivas do loop 4–20 mA antes de fechar a malha.",
            )

        self.controlador_selecionado = escolhido
        self.controlador = escolhido
        self.sp = self.pv
        self.manual_pendente = None
        self.modo = "fechada"
        self.atuando = True
        self._evento("malha_fechada", "Malha fechada iniciada (SP = PV).", controlador=escolhido, sp_ma=self.sp)

    def _abrir_malha(self) -> None:
        self.modo = "aberta"
        self.controlador = None
        self.sp = self.pv
        self.previsao_futura = []
        self.folga_ativa = False

    def _desconectar(self) -> None:
        confirmou = self._parada_segura("desconexao") if self.atuando else None
        self._fechar()
        self._evento(
            "desconectado",
            "Origem desconectada." if confirmou is not False else "Desconectado sem confirmação de parada.",
            "erro" if confirmou is False else "info",
            parada_confirmada=confirmou,
        )
        self.sessao_em_andamento = False

    def _fechar(self) -> None:
        transporte, self.transporte = self.transporte, None
        self.atuando = False
        self.manual_pendente = None
        self._abrir_malha()
        self._limpar_historico()
        if transporte is not None:
            transporte.close()

    def _parada_segura(self, motivo: str, causa: str | None = None) -> bool:
        self.atuando = False
        self.manual_pendente = None
        self._abrir_malha()
        self._limpar_historico()
        detalhe = f" Motivo: {causa}" if causa else ""
        assert self.transporte is not None
        try:
            self._confirmar(self.transporte.stop())
        except ErroComunicacao as exc:
            self.pwm = self.du_aplicado = None
            self._comunicacao_evento(exc)
            self._evento("parada_sem_confirmacao", "Parada sem confirmação." + detalhe, "erro")
            return False
        self._evento(
            "parada_confirmada",
            f"Parada confirmada em PWM {self.pwm}." + detalhe,
            "aviso" if causa else "info",
            motivo=motivo,
            pwm_confirmado=self.pwm,
        )
        return True

    def _limpar_historico(self) -> None:
        self.amostras_consecutivas = 0
        self.movimentos.clear()
        self.du_pendente = 0.0
        self.historico_interrompido = True
        self.previsao_futura = []

    def _amostrar_e_controlar(self, fechamento: dict | None) -> ErroOperacao | None:
        antes = monotonic()
        recusa: ErroOperacao | None = None
        assert self.transporte is not None
        try:
            self.amostra = self.transporte.read()
            agora = monotonic()
            if agora - antes > self.idade_max_s:
                raise ErroComunicacao("amostra_vencida", "Leitura excedeu o prazo do ciclo.", amostra=self.amostra)

            self._aceitar_amostra(self.amostra, agora)
            if fechamento is not None:
                try:
                    self._mudar_modo(**fechamento)
                    self.modo_ciclo, self.controlador_ciclo = self.modo, self.controlador
                except ErroOperacao as exc:
                    self._evento(exc.codigo, str(exc), "aviso", operacao="modo")
                    recusa = exc
            if self.atuando:
                self._atuar()
        except ErroComunicacao as exc:
            self.valida = False
            self._falha_comunicacao(exc)
        return recusa

    def _aceitar_amostra(self, atual: Amostra, instante: float) -> None:
        self.tensao_a0_v = self.escalas.adc_para_tensao_v(atual.adc)
        corrente_lida_ma = self.escalas.adc_para_ma(atual.adc)
        diag_4_20 = self.escalas.diagnosticar_loop_4_20ma(corrente_lida_ma)
        if atual.falha_sensor_hw or diag_4_20 is not None:
            motivo = (
                f"Sinal abaixo de 4 mA ({corrente_lida_ma:.2f} mA / {self.tensao_a0_v:.3f} V em 220 Ω — verifique fio rompido)."
                if diag_4_20 == "sensor_aberto" or corrente_lida_ma < self.escalas.corrente_min_ma
                else f"Sinal acima de 20 mA ({corrente_lida_ma:.2f} mA / {self.tensao_a0_v:.3f} V em 220 Ω — sobrecarga)."
            )
            raise ErroComunicacao(
                "falha_sensor_4_20ma",
                motivo,
                contexto={"adc": atual.adc, "tensao_a0_v": round(self.tensao_a0_v, 4), "corrente_ma": round(corrente_lida_ma, 3)},
                amostra=atual,
            )

        anterior = self.instante_amostra
        self.valida = True
        self.instante_amostra = instante
        mudou_pwm = self.pwm is not None and atual.pwm != self.pwm

        if (
            mudou_pwm
            or self.historico_interrompido
            or anterior is None
            or instante - anterior > self.modelo.ts_s + self.idade_max_s
        ):
            self._limpar_historico()
            self.amostras_consecutivas = 1
        else:
            self.movimentos.appendleft(self.du_pendente)
            self.amostras_consecutivas += 1

        esperado = self.pwm
        self.pv = corrente_lida_ma
        self.pwm = atual.pwm
        self.historico_interrompido = False
        self.du_pendente = 0.0
        if self.modo == "aberta":
            self.sp = self.pv

        if atual.watchdog and not self.ultimo_watchdog:
            self._evento("watchdog_detectado", "Watchdog do Arduino atuou (PWM 0).", "aviso")
        self.ultimo_watchdog = atual.watchdog

        if self.atuando and (atual.watchdog or mudou_pwm):
            codigo = "watchdog_detectado" if atual.watchdog else "pwm_divergente"
            raise ErroComunicacao(
                codigo,
                "O PWM lido na placa divergiu do último comando confirmado.",
                contexto={"pwm_esperado": esperado, "pwm_lido": atual.pwm},
            )

    def _atuar(self) -> None:
        if self.modo == "aberta":
            if self.manual_pendente is None:
                self.pedido_v = self._u_v()
                assert self.pwm is not None
                self._enviar_pwm(self.pwm)
                return
            self.pedido_v = self.manual_pendente
            self.manual_pendente = None
            acao = supervisionar(self.pedido_v, self.escalas, self.limites)
            self._enviar_acao(acao)
            self._evento("comando_manual_confirmado", "Comando manual confirmado.", pwm_confirmado=self.pwm)
            return

        inicio = monotonic()
        try:
            if self.amostras_consecutivas < 2 or self.pv is None or self.sp is None:
                raise FalhaControle("historico_insuficiente", "Histórico insuficiente para controle.")
            u_atual = self._u_v()
            assert u_atual is not None and self.controlador is not None

            if self.controlador == "dmc_restrito":
                ctrl_res = self.controladores["dmc_restrito"]
                assert isinstance(ctrl_res, ControladorDMCRestrito)
                resultado = ctrl_res.calcular(
                    self.pv, u_atual, self.movimentos, self.sp, self.restricoes,
                    escalas=self.escalas, limites=self.limites,
                )
            else:
                ctrl_irr = self.controladores["dmc_irrestrito"]
                assert isinstance(ctrl_irr, ControladorDMCIrrestrito)
                resultado = ctrl_irr.calcular(
                    self.pv, u_atual, self.movimentos, self.sp,
                    escalas=self.escalas, limites=self.limites,
                )

            self.solver = resultado.status
            self.folga = resultado.folga_ma
            self.pedido_v = resultado.u_pedido_v

            t_base = max(0.0, self.inicio_ciclo - self.inicio_sessao)
            self.previsao_futura = [
                {"tempo_s": t_base + (i + 1) * self.modelo.ts_s, "pv_ma": val}
                for i, val in enumerate(resultado.previsao_ma)
            ]

            usando_folga = (resultado.folga_ma or 0.0) > 1e-5
            if usando_folga != self.folga_ativa:
                self._evento(
                    "folga_ativada" if usando_folga else "folga_zerada",
                    f"Folga suave ξ ativa ({resultado.folga_ma:.2f} mA)." if usando_folga else "Folga ξ retornou a zero.",
                    "aviso" if usando_folga else "info",
                    folga_ma=resultado.folga_ma,
                )
                self.folga_ativa = usando_folga

            acao = supervisionar(self.pedido_v, self.escalas, self.limites, faixa_v=resultado.faixa_v)
        except (FalhaControle, ArithmeticError, ValueError) as exc:
            self.calculo_ms = (monotonic() - inicio) * 1000.0
            self._falha_controle(exc)
            return

        self.calculo_ms = (monotonic() - inicio) * 1000.0
        self._enviar_acao(acao)

    def _enviar_acao(self, acao) -> None:
        self.intervencao = acao.intervencao
        self._enviar_pwm(acao.pwm)
        if self.intervencao == "saturacao_fisica":
            self._evento("saturacao_fisica", "Comando limitado em 0–10 V pela supervisão.", "aviso")

    def _enviar_pwm(self, pwm: int) -> None:
        assert self.instante_amostra is not None and self.transporte is not None
        if monotonic() - self.instante_amostra > self.idade_max_s:
            raise ErroComunicacao("amostra_vencida", "Amostra venceu antes do envio do PWM.")
        self._confirmar(self.transporte.act(pwm))

    def _confirmar(self, pwm: int) -> None:
        anterior = self._u_v()
        self.pwm = pwm
        if anterior is not None:
            atual_v = self._u_v()
            assert atual_v is not None
            aplicado = atual_v - anterior
            self.du_pendente += aplicado
            self.du_aplicado = (self.du_aplicado or 0.0) + aplicado

    def _u_v(self) -> float | None:
        return self.escalas.pwm_para_v(self.pwm) if self.pwm is not None else None

    def _falha_controle(self, exc: Exception) -> None:
        codigo = "falha_qp" if self.controlador == "dmc_restrito" else "falha_controle"
        self.solver = getattr(exc, "status", "erro")
        self.falha_ciclo = ErroOperacao(codigo, str(exc))
        self._evento(codigo, str(exc), "erro", status_solver=self.solver)
        self._abrir_malha()
        self._evento("contingencia", "Contingência de controle acionada.", "aviso", estrategia=self.contingencia)
        if self.contingencia == "manter" and self.pwm is not None:
            self._enviar_pwm(self.pwm)
            self._evento("contingencia_confirmada", f"PWM mantido ({self.pwm}).", "aviso")
        elif not self._parada_segura(codigo, str(exc)):
            self._fechar()
            self.sessao_em_andamento = False

    def _comunicacao_evento(self, exc: ErroComunicacao) -> None:
        self._evento(exc.codigo, str(exc), "erro", **exc.contexto)

    def _falha_comunicacao(self, exc: ErroComunicacao) -> None:
        self.falha_ciclo = ErroOperacao(exc.codigo, str(exc), 502)
        self._comunicacao_evento(exc)
        self._limpar_historico()
        confirmou = None
        if self.atuando:
            self._evento("contingencia", "Parada segura acionada por falha de leitura/comunicação.", "aviso")
            confirmou = self._parada_segura(exc.codigo, str(exc))
        if confirmou is False or exc.codigo.startswith("serial_"):
            self._fechar()
            self._evento("conexao_perdida", f"Conexão encerrada: {exc}", "erro", parada_confirmada=confirmou)
            self.sessao_em_andamento = False

    def _gravar(self, fn, conteudo) -> None:
        try:
            fn(conteudo)
        except OSError as exc:
            self.erro_registro = f"Erro de escrita nos registros: {exc}"

    def _configuracao(self) -> dict:
        assert self.registro is not None
        return {
            "execucao_id": self.registro.id,
            "origem": self.origem,
            "porta": self.porta,
            "software": VERSAO_SOFTWARE,
            "protocolo": self.versao_protocolo,
            "baud": BAUD if self.origem == "arduino" else None,
            "amostragem_s": self.modelo.ts_s,
            "watchdog_ms": calcular_watchdog_ms(self.modelo.ts_s),
            "modelo": self.modelo.como_dicionario(),
            "sintonia_dmc": self.sintonia.model_dump(),
            "restricoes_dmc": self.restricoes.model_dump(),
            "arquivo_ganho_dmc": str(self.arquivo_ganho) if self.arquivo_ganho else None,
            "escalas": self.escalas.como_dicionario(),
            "limites_fisicos": asdict(self.limites),
            "contingencia_controle": self.contingencia,
        }

    def _evento(self, codigo: str, mensagem: str, severidade: str = "info", **contexto) -> None:
        ev = {
            "instante": instante_utc(),
            "severidade": severidade,
            "codigo": codigo,
            "mensagem": mensagem,
            "contexto": contexto,
        }
        self.ultimo_evento = ev
        self.eventos.append(ev)
        if self.sessao_em_andamento and self.registro is not None:
            self._gravar(self.registro.evento, ev)

    def _registrar_ciclo(self) -> None:
        am = self.amostra
        linha = dict.fromkeys(CAMPOS_TELEMETRIA)
        linha.update(
            timestamp_pc=instante_utc(),
            tempo_s=max(0.0, self.inicio_ciclo - self.inicio_sessao),
            origem=self.origem,
            amostra_valida=self.valida,
            modo=self.modo_ciclo,
            controlador=self.controlador_ciclo,
            tensao_a0_v=round(self.tensao_a0_v, 4) if self.tensao_a0_v is not None else None,
            pv_ma=self.pv if self.valida else None,
            sp_ma=self.sp,
            u_pedido_v=self.pedido_v,
            u_confirmado_v=self._u_v(),
            pwm=self.pwm,
            du_aplicado_v=self.du_aplicado,
            calculo_ms=self.calculo_ms,
            status_solver=self.solver,
            folga_ma=self.folga,
            intervencao=self.intervencao,
        )
        if am is not None:
            linha.update(
                sequencia=am.sequencia,
                adc_bruto=am.adc,
                pwm_lido=am.pwm,
                watchdog=am.watchdog,
            )
        self.telemetria.append(linha)
        if self.registro is not None:
            self._gravar(self.registro.telemetria, linha)

    def _montar_estado(self) -> dict:
        return {
            "origem": self.origem,
            "porta": self.porta,
            "conectado": self.transporte is not None,
            "atuando": self.atuando,
            "modo": self.modo,
            "controlador": self.controlador,
            "controlador_selecionado": self.controlador_selecionado,
            "execucao_id": self.registro.id if self.registro else None,
            "pasta_sessao": str(self.registro.pasta) if self.registro else None,
            "erro_registro": self.erro_registro,
            "idade_amostra_s": None,
            "_instante_amostra": self.instante_amostra,
            "ultimo_evento": self.ultimo_evento,
            "eventos": list(self.eventos),
            "modelo": self.modelo.como_dicionario(),
            "modelo_padrao": MODELO_PADRAO.como_dicionario(),
            "sintonia": self.sintonia.model_dump(),
            "sintonia_padrao": SINTONIA_PADRAO.model_dump(),
            "restricoes": self.restricoes.model_dump(),
            "restricoes_padrao": RESTRICOES_PADRAO.model_dump(),
            "ganho_dmc_origem": self.origem_ganho,
            "escalas": self.escalas.como_dicionario(),
            "previsao_futura": list(self.previsao_futura),
            "telemetria": list(self.telemetria),
        }

    def _publicar(self) -> None:
        with self._trava:
            self._estado = self._montar_estado()
            self._revisao += 1
