"""Laço único de aquisição, decisão, supervisão e confirmação de nível."""

from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, replace
from logging import getLogger
from math import isfinite
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

from src import dmc_irrestrito, dmc_restrito, gpc_irrestrito, gpc_restrito

from .comunicacao import (
    BAUD,
    PWM_SEGURO,
    WATCHDOG_MS,
    Amostra,
    ErroComunicacao,
    SerialArduino,
    validar_porta,
)
from .modelo import Escalas, LimitesFisicos, ModeloNominal, supervisionar
from .otimizacao import FalhaControle, PerfilRestricoes
from .rastreabilidade import CAMPOS_TELEMETRIA, RegistroSessao, instante_utc
from .simulacao import Simulador

VERSAO = "1.0.0"
LOGGER = getLogger(__name__)
CONTROLADORES = {
    "dmc_irrestrito": dmc_irrestrito.criar,
    "dmc_restrito": dmc_restrito.criar,
    "gpc_irrestrito": gpc_irrestrito.criar,
    "gpc_restrito": gpc_restrito.criar,
}


class ErroOperacao(RuntimeError):
    """Representa uma operação recusada pelo estado ou pela comunicação."""

    def __init__(self, codigo: str, mensagem: str, status: int = 409):
        super().__init__(mensagem)
        self.codigo = codigo
        self.status = status


class LacoControle:
    """Gerencia uma única sessão ativa e serve instantâneos seguros a leitores.

    Args:
        logs: Pasta que receberá as sessões.
        escalas: Referência do ADC, resistor e escala do comando.
        contingencia: `seguro` ou `manter` em falhas do controlador.
        fabrica_serial: Construtor de adaptador para a COM escolhida.
        intervalo_s: Sobrescreve o relógio de disparo exclusivamente em testes.
    """

    def __init__(
        self, logs: Path, *, escalas=None, contingencia="seguro", fabrica_serial=None,
        intervalo_s=None,
    ):
        if contingencia not in {"seguro", "manter"}:
            raise ValueError("A contingência deve ser 'seguro' ou 'manter'.")
        self.logs = logs
        self.modelo = ModeloNominal()
        self.escalas = escalas or Escalas()
        self.limites = LimitesFisicos(pwm_seguro=PWM_SEGURO)
        self.contingencia = contingencia
        self.idade_max_s = 0.75
        self.intervalo_s = intervalo_s if intervalo_s is not None else self.modelo.ts_s
        self.fabrica_serial = fabrica_serial or SerialArduino
        self.controladores = {nome: criar(self.modelo) for nome, criar in CONTROLADORES.items()}
        self.perfis = {nome: PerfilRestricoes() for nome in ("dmc", "gpc")}
        self._trava = Lock()
        self._fim = Event()
        self._thread = None
        self._pedidos = deque()
        self._revisao = 0
        self.origem = self.porta = self.transporte = self.versao_protocolo = None
        self.registro = self.erro_registro = self.ultimo_evento = None
        self.sessao_em_andamento = False
        self.modo = "aberta"
        self.controlador = None
        self.atuando = False
        self.telemetria = deque(maxlen=300)
        self._reiniciar_medicoes()
        self._estado = self._montar_estado()

    def iniciar(self) -> None:
        """Inicia o único proprietário dos transportes e do estado mutável."""
        with self._trava:
            if self._thread is not None:
                return
            self._fim.clear()
            self._thread = Thread(target=self._executar, name="controle-nivel", daemon=True)
            self._thread.start()

    def encerrar(self) -> None:
        """Finaliza o laço e aguarda a tentativa de parada da sessão ativa."""
        with self._trava:
            thread = self._thread
            self._fim.set()
        if thread is not None:
            thread.join()
        with self._trava:
            self._thread = None

    def solicitar(self, operacao: str, **dados) -> Future:
        """Coloca uma operação na fronteira de ciclo e retorna seu resultado futuro.

        Args:
            operacao: Ação solicitada pela API.
            **dados: Parâmetros validados da operação.

        Returns:
            Futuro que resolve com o estado após o ciclo.
        """
        futuro = Future()
        with self._trava:
            if self._thread is None or self._fim.is_set():
                raise ErroOperacao("laco_indisponivel", "O laço de controle está indisponível.", 503)
            if operacao in {"parar", "desconectar"}:
                while self._pedidos:
                    _, _, pendente = self._pedidos.popleft()
                    if not pendente.done():
                        pendente.set_exception(ErroOperacao("pedido_cancelado", "Pedido cancelado por parada ou desconexão."))
            elif len(self._pedidos) >= 8:
                raise ErroOperacao("fila_ocupada", "Há muitas alterações aguardando o próximo ciclo.", 503)
            self._pedidos.append((operacao, dados, futuro))
        return futuro

    def estado(self) -> tuple[int, dict]:
        """Retorna a revisão e uma cópia superficial do instantâneo publicado."""
        with self._trava:
            estado = self._estado.copy()
            estado["revisao"] = self._revisao
            instante = estado.pop("_instante_amostra")
            if instante is not None:
                estado["idade_amostra_s"] = max(0.0, monotonic() - instante)
            return self._revisao, estado

    def _reiniciar_medicoes(self):
        self.pv = self.pv_anterior = self.sp = self.pwm = self.instante_amostra = None
        self.ultimo_watchdog = False
        self.movimentos = deque(maxlen=550)
        self.du_pendente = 0.0
        self.manual_pendente = None
        self.historico_interrompido = True

    def _executar(self):
        proximo = monotonic()
        try:
            while not self._fim.wait(max(0.0, proximo - monotonic())):
                self._ciclo()
                proximo += self.intervalo_s
                agora = monotonic()
                if proximo <= agora:
                    saltados = int((agora - proximo) / self.intervalo_s) + 1
                    proximo += saltados * self.intervalo_s
        finally:
            if self.transporte is not None:
                self._desconectar()
            self._publicar()
            with self._trava:
                while self._pedidos:
                    _, _, futuro = self._pedidos.popleft()
                    if not futuro.done():
                        futuro.set_exception(ErroOperacao("laco_encerrado", "O painel foi encerrado.", 503))

    def _ciclo(self):
        self.inicio_ciclo = monotonic()
        self.amostra = None
        self.valida = False
        self.pedido_v = self.du_aplicado = self.calculo_ms = None
        self.solver = self.folga = self.intervencao = self.falha_ciclo = None
        estava_conectado = self.transporte is not None
        with self._trava:
            pedido = self._pedidos.popleft() if self._pedidos else None
        erro = None
        fechamento = None
        if pedido is not None and not pedido[2].set_running_or_notify_cancel():
            pedido = None
        try:
            if pedido is not None:
                operacao, dados, futuro = pedido
                try:
                    if operacao == "modo" and dados["modo"] == "fechada":
                        self._exigir_conexao()
                        fechamento = dados
                    else:
                        self._alterar(operacao, dados)
                except ErroOperacao as exc:
                    erro = exc
                    if operacao not in {"parar", "conectar"} or exc.status < 500:
                        self._evento(exc.codigo, str(exc), "aviso", operacao=operacao)
            self.modo_ciclo, self.controlador_ciclo = self.modo, self.controlador
            if self.transporte is not None:
                recusa = self._amostrar_e_controlar(fechamento)
                self._registrar_ciclo()
                if recusa is not None:
                    erro = recusa
        except Exception as exc:
            LOGGER.exception("Falha interna no laço de controle")
            erro = ErroOperacao("falha_interna", f"Falha interna do laço: {type(exc).__name__}.", 500)
            self._evento(erro.codigo, str(erro), "erro")
            if self.transporte is not None and not self._parada_segura(erro.codigo):
                self._fechar()
        if pedido is not None or estava_conectado or self.transporte is not None:
            self._publicar()
        if pedido is not None:
            if erro is None and self.falha_ciclo and operacao in {"conectar", "modo", "comando"}:
                erro = self.falha_ciclo
            if erro is None:
                futuro.set_result(self.estado()[1])
            else:
                futuro.set_exception(erro)

    def _alterar(self, operacao, dados):
        if operacao == "conectar":
            self._conectar(**dados)
        elif operacao == "desconectar":
            self._exigir_conexao()
            self._desconectar()
        elif operacao == "parar":
            self._exigir_conexao()
            if not self._parada_segura("operador"):
                self._fechar()
                raise ErroOperacao("parada_sem_confirmacao", "Parada sem confirmação. Verifique o estado do dispositivo.", 502)
        elif operacao == "modo":
            self._mudar_modo(**dados)
        elif operacao == "comando":
            self._exigir_aberta("O comando manual está bloqueado em malha fechada.")
            self._exigir_conexao()
            self.manual_pendente = dados["u_v"]
            self.atuando = True
            self._evento("comando_manual_solicitado", "Comando manual solicitado.", u_pedido_v=self.manual_pendente)
        elif operacao == "setpoint":
            if self.modo != "fechada":
                raise ErroOperacao("sp_bloqueado", "Em malha aberta o SP acompanha a PV válida.")
            self.sp = dados["sp_ma"]
            self._evento("sp_alterado", "Setpoint atualizado.", sp_ma=self.sp)
        elif operacao == "perfil":
            self._exigir_aberta("Os perfis de restrições estão bloqueados em malha fechada.")
            familia, perfil = dados["familia"], dados["perfil"]
            self.perfis[familia] = perfil
            self._evento("perfil_alterado", f"Perfil {familia.upper()} atualizado.", familia=familia, perfil=perfil.model_dump())
            if self.transporte is not None:
                self._gravar(self.registro.configurar, self._configuracao())

    def _exigir_conexao(self):
        if self.transporte is None:
            raise ErroOperacao("sem_conexao", "Selecione uma origem e conecte primeiro.")

    def _exigir_aberta(self, mensagem):
        if self.modo != "aberta":
            raise ErroOperacao("edicao_bloqueada", mensagem)

    def _conectar(self, origem, porta=None):
        if self.transporte is not None:
            raise ErroOperacao("troca_exige_desconexao", "Desconecte a origem atual antes de trocar a conexão.")
        if origem == "arduino":
            try:
                porta = validar_porta(porta or "")
            except (ValueError, ErroComunicacao) as exc:
                raise ErroOperacao("serial_porta_invalida", str(exc), 422) from exc
        elif origem != "simulacao" or porta is not None:
            raise ErroOperacao("origem_invalida", "Selecione simulação ou uma porta COM do Arduino.", 422)
        self._reiniciar_medicoes()
        self.telemetria.clear()
        self.origem, self.porta = origem, porta
        self.versao_protocolo = self.erro_registro = None
        self.inicio_sessao = monotonic()
        self.registro = RegistroSessao(self.logs)
        self.sessao_em_andamento = True
        self._gravar(self.registro.iniciar, self._configuracao())
        self._evento("conexao_solicitada", "Conexão solicitada em modo de observação.", origem=origem, porta=porta)
        try:
            if origem == "simulacao":
                self.transporte = Simulador(self.modelo, self.escalas)
            else:
                self.transporte = self.fabrica_serial(porta, idade_max_s=self.idade_max_s)
            self.versao_protocolo = self.transporte.connect()
        except ErroComunicacao as exc:
            self._comunicacao_evento(exc)
            self._fechar()
            self.sessao_em_andamento = False
            raise ErroOperacao(exc.codigo, str(exc), 502) from exc
        self._gravar(self.registro.configurar, self._configuracao())
        mensagem = "Simulação conectada." if origem == "simulacao" else f"Arduino conectado em {porta}."
        self._evento("conectado", mensagem, porta=porta, protocolo=self.versao_protocolo, atuando=False)

    def _mudar_modo(self, modo, controlador=None):
        self._exigir_conexao()
        if modo == "aberta":
            self._abrir_malha()
            self._evento("malha_aberta", "Malha aberta. O último comando confirmado é mantido.", pwm=self.pwm)
            return
        if self.modo == "fechada":
            raise ErroOperacao("troca_exige_malha_aberta", "Abra a malha antes de trocar o controlador.")
        configurado = self.controladores.get(controlador)
        if configurado is None:
            raise ErroOperacao("controlador_invalido", "Selecione um dos quatro controladores.", 422)
        idade = monotonic() - self.instante_amostra if self.instante_amostra is not None else float("inf")
        if 1 + len(self.movimentos) < configurado.minimo_amostras or idade > self.modelo.ts_s + self.idade_max_s:
            raise ErroOperacao("historico_insuficiente", "Aguarde duas amostras válidas e consecutivas antes de fechar a malha.")
        self.sp = self.pv
        self.manual_pendente = None
        self.controlador = controlador
        self.modo = "fechada"
        self.atuando = True
        self._evento("malha_fechada", "Controle automático iniciado com SP igual à última PV válida.",
                     controlador=controlador, sp_ma=self.sp, pwm=self.pwm)

    def _abrir_malha(self):
        self.modo = "aberta"
        self.controlador = None
        self.sp = self.pv

    def _desconectar(self):
        confirmou = None
        if self.atuando:
            confirmou = self._parada_segura("desconexao")
        self._fechar()
        mensagem = "Origem desconectada."
        if confirmou is False:
            mensagem = "Origem desconectada sem confirmação da parada. Verifique o estado do dispositivo."
        self._evento("desconectado", mensagem, "erro" if confirmou is False else "info",
                     origem=self.origem, porta=self.porta, parada_confirmada=confirmou)
        self.sessao_em_andamento = False

    def _fechar(self):
        transporte, self.transporte = self.transporte, None
        self.atuando = False
        self.manual_pendente = None
        self._abrir_malha()
        self._limpar_historico()
        if transporte is not None:
            try:
                transporte.close()
            except ErroComunicacao as exc:
                self._comunicacao_evento(exc)

    def _parada_segura(self, motivo, causa=None):
        self.atuando = False
        self.manual_pendente = None
        self._abrir_malha()
        self._limpar_historico()
        esperado = self.limites.pwm_seguro
        detalhe = f" Motivo: {causa}" if causa else ""
        self._evento("parada_solicitada", f"Parada solicitada (PWM {esperado}).", motivo=motivo, pwm_solicitado=esperado)
        try:
            self._confirmar(self.transporte.stop())
        except ErroComunicacao as exc:
            self.pwm = self.du_aplicado = None
            self._comunicacao_evento(exc)
            self._evento("parada_sem_confirmacao", "Parada sem confirmação. Verifique o dispositivo." + detalhe,
                         "erro", motivo=motivo, pwm_solicitado=esperado, causa=exc.codigo)
            return False
        self._evento("parada_confirmada", f"Parada confirmada em PWM {self.pwm}." + detalhe,
                     "aviso" if causa else "info", motivo=motivo, pwm_confirmado=self.pwm)
        return True

    def _limpar_historico(self):
        self.pv_anterior = None
        self.movimentos.clear()
        self.du_pendente = 0.0
        self.historico_interrompido = True

    def _amostrar_e_controlar(self, fechamento):
        antes = monotonic()
        recusa = None
        try:
            self.amostra = self.transporte.read()
            agora = monotonic()
            atual = self.amostra
            # O relógio do adaptador estima a idade na recepção. O PC acumula
            # o tempo local gasto após receber a amostra.
            instante_amostra = agora - atual.idade_s
            if atual.idade_s > self.idade_max_s or agora - antes > self.idade_max_s:
                vencida = replace(atual, idade_s=max(atual.idade_s, agora - antes))
                raise ErroComunicacao("amostra_vencida", "A amostra excedeu o prazo de execução.", amostra=vencida)
            self._aceitar_amostra(atual, instante_amostra)
            if fechamento is not None:
                try:
                    self._mudar_modo(**fechamento)
                    self.modo_ciclo, self.controlador_ciclo = self.modo, self.controlador
                except ErroOperacao as exc:
                    self._evento(exc.codigo, str(exc), "aviso", operacao="modo")
                    recusa = exc
            if self.atuando:
                self._atuar(atual)
        except ErroComunicacao as exc:
            if exc.codigo == "amostra_vencida":
                self.valida = False
                self.amostra = exc.amostra or self.amostra
                if self.amostra is not None and "idade_s" in exc.contexto:
                    self.amostra = replace(self.amostra, idade_s=max(self.amostra.idade_s, exc.contexto["idade_s"]))
            self._falha_comunicacao(exc)
        return recusa

    def _aceitar_amostra(self, atual: Amostra, instante):
        anterior = self.instante_amostra
        self.valida = True
        self.instante_amostra = instante
        mudou_pwm = self.pwm is not None and atual.pwm != self.pwm
        if mudou_pwm or self.historico_interrompido or anterior is None or instante - anterior > self.modelo.ts_s + self.idade_max_s:
            self._limpar_historico()
        else:
            # O índice zero é Δu(k−1), confirmado após a leitura anterior.
            self.movimentos.appendleft(self.du_pendente)
            self.pv_anterior = self.pv
        esperado = self.pwm
        self.pv = self.escalas.adc_para_ma(atual.adc)
        self.pwm = atual.pwm
        self.historico_interrompido = False
        self.du_pendente = 0.0
        if self.modo == "aberta":
            self.sp = self.pv
        if atual.watchdog and not self.ultimo_watchdog:
            self._evento("watchdog_detectado", "Watchdog do Arduino ou do simulador detectado.", "aviso",
                         pwm_lido=atual.pwm, sequencia=atual.sequence)
        self.ultimo_watchdog = atual.watchdog
        if self.atuando and (atual.watchdog or mudou_pwm):
            codigo = "watchdog_detectado" if atual.watchdog else "pwm_divergente"
            raise ErroComunicacao(codigo, "A atuação anterior deixou de ser confirmada pela leitura.",
                                  contexto={"pwm_esperado": esperado, "pwm_lido": atual.pwm})

    def _atuar(self, atual):
        # A decisão calculada com y(k) é enviada só depois da leitura de k.
        # O PWM do ACK, e não o valor contínuo pedido, define u(k).
        if self.modo == "aberta":
            if self.manual_pendente is None:
                self.pedido_v = self._u_v()
                self._enviar_pwm(atual, self.pwm)
                return
            self.pedido_v = self.manual_pendente
            self.manual_pendente = None
            acao = supervisionar(self.pedido_v, self.escalas, self.limites)
            self._enviar_acao(atual, acao)
            self._evento("comando_manual_confirmado", "Comando manual confirmado.",
                         u_pedido_v=self.pedido_v, pwm_confirmado=self.pwm, u_confirmado_v=self._u_v())
            return
        inicio = monotonic()
        try:
            if self.pv_anterior is None:
                raise FalhaControle("historico_insuficiente", "Histórico interrompido durante o controle.")
            controlador = self.controladores[self.controlador]
            familia, tipo = self.controlador.split("_")
            perfil = self.perfis[familia] if tipo == "restrito" else None
            resultado = controlador.calcular(
                self.pv, self.pv_anterior, self._u_v(), self.movimentos, self.sp, perfil,
                escalas=self.escalas, limites=self.limites,
            )
            self.solver = resultado.status
            self.folga = resultado.folga
            self.pedido_v = resultado.u_pedido_v
            if not isfinite(self.pedido_v):
                raise ValueError("Comando calculado não finito.")
            acao = supervisionar(self.pedido_v, self.escalas, self.limites, faixa_v=resultado.faixa_v)
        except (FalhaControle, ArithmeticError, ValueError) as exc:
            self.calculo_ms = (monotonic() - inicio) * 1000
            self._falha_controle(exc, atual)
            return
        self.calculo_ms = (monotonic() - inicio) * 1000
        self._enviar_acao(atual, acao)

    def _enviar_acao(self, atual, acao):
        self.intervencao = acao.intervencao
        self._enviar_pwm(atual, acao.pwm)
        if self.intervencao == "saturacao_fisica":
            self._evento("saturacao_fisica", "Supervisão física limitou o comando.", "aviso",
                         u_pedido_v=self.pedido_v, pwm_confirmado=self.pwm, u_confirmado_v=self._u_v())

    def _enviar_pwm(self, atual, pwm):
        idade = monotonic() - self.instante_amostra
        if idade > self.idade_max_s:
            self.valida = False
            raise ErroComunicacao("amostra_vencida", "A amostra venceu antes da atuação.",
                                  amostra=atual, contexto={"idade_s": idade})
        self._confirmar(self.transporte.act(atual.sequence, pwm))

    def _confirmar(self, pwm):
        anterior = self._u_v()
        self.pwm = pwm
        if anterior is not None:
            aplicado = self._u_v() - anterior
            self.du_pendente += aplicado
            self.du_aplicado = (self.du_aplicado or 0.0) + aplicado

    def _u_v(self):
        return self.escalas.pwm_para_v(self.pwm) if self.pwm is not None else None

    def _falha_controle(self, exc, atual):
        codigo = "falha_qp" if self.controlador.endswith("_restrito") else "falha_controle"
        self.solver = getattr(exc, "status", "erro")
        self.falha_ciclo = ErroOperacao(codigo, str(exc))
        self._evento(codigo, str(exc), "erro", status_solver=self.solver, controlador=self.controlador)
        self._abrir_malha()
        self._evento("contingencia", "Contingência de controle acionada.", "aviso", estrategia=self.contingencia, causa=codigo)
        if self.contingencia == "manter" and self.pwm is not None:
            self._enviar_pwm(atual, self.pwm)
            self._evento("contingencia_confirmada", f"Comando anterior confirmado em malha aberta. Motivo: {exc}",
                         "aviso", pwm_confirmado=self.pwm)
        elif not self._parada_segura(codigo, str(exc)):
            self._fechar()
            self.sessao_em_andamento = False

    def _comunicacao_evento(self, exc):
        self._evento(exc.codigo, str(exc), "erro", **exc.contexto)

    def _falha_comunicacao(self, exc):
        self.falha_ciclo = ErroOperacao(exc.codigo, str(exc), 502)
        self._comunicacao_evento(exc)
        self._limpar_historico()
        confirmou = None
        if self.atuando:
            self._evento("contingencia", "Falha na aquisição ou atuação. Contingência de parada acionada.",
                         "aviso", estrategia="seguro", causa=exc.codigo)
            confirmou = self._parada_segura(exc.codigo, str(exc))
        if confirmou is False or exc.codigo.startswith("serial_"):
            self._fechar()
            self._evento("conexao_perdida", f"Conexão encerrada. Motivo: {exc}",
                         "erro", causa=exc.codigo, motivo=str(exc), parada_confirmada=confirmou)
            self.sessao_em_andamento = False

    def _gravar(self, gravar, registro):
        try:
            gravar(registro)
        except OSError as exc:
            self.erro_registro = f"Erro de escrita dos registros: {exc}"

    def _configuracao(self):
        return {
            "execucao_id": self.registro.id, "origem": self.origem, "porta": self.porta,
            "software": VERSAO, "protocolo": self.versao_protocolo,
            "baud": BAUD if self.origem == "arduino" else None,
            "amostragem_s": self.modelo.ts_s, "idade_max_s": self.idade_max_s,
            "watchdog_ms": WATCHDOG_MS, "modelo": {**asdict(self.modelo), "a": self.modelo.a, "b": self.modelo.b},
            "escalas": asdict(self.escalas), "limites_fisicos": asdict(self.limites),
            "contingencia_controle": self.contingencia, "contingencia_comunicacao": "seguro",
            "perfis": {nome: perfil.model_dump() for nome, perfil in self.perfis.items()},
            "controladores": {nome: {campo: getattr(controle, campo) for campo in (
                "npassos", "nmovimentos", "peso_erro", "peso_movimento", "alpha",
            )} for nome, controle in self.controladores.items()},
        }

    def _evento(self, codigo, mensagem, severidade="info", **contexto):
        evento = {"instante": instante_utc(), "severidade": severidade, "codigo": codigo,
                  "mensagem": mensagem, "contexto": contexto}
        self.ultimo_evento = evento
        if self.sessao_em_andamento:
            self._gravar(self.registro.evento, evento)

    def _registrar_ciclo(self):
        amostra = self.amostra
        linha = dict.fromkeys(CAMPOS_TELEMETRIA)
        linha.update(
            timestamp_pc=instante_utc(), tempo_s=max(0.0, self.inicio_ciclo - self.inicio_sessao),
            origem=self.origem, amostra_valida=self.valida, modo=self.modo_ciclo, controlador=self.controlador_ciclo,
            pv_ma=self.pv if self.valida else None, sp_ma=self.sp,
            u_pedido_v=self.pedido_v, u_confirmado_v=self._u_v(), pwm=self.pwm,
            du_aplicado_v=self.du_aplicado, calculo_ms=self.calculo_ms, status_solver=self.solver,
            folga_ma=self.folga, intervencao=self.intervencao,
        )
        if amostra is not None:
            linha.update(sequencia=amostra.sequence, arduino_ms=amostra.arduino_ms,
                         idade_amostra_s=amostra.idade_s, adc_bruto=amostra.adc,
                         pwm_lido=amostra.pwm, watchdog=amostra.watchdog)
        self.telemetria.append(linha)
        self._gravar(self.registro.telemetria, linha)

    def _montar_estado(self):
        return {
            "origem": self.origem, "porta": self.porta, "conectado": self.transporte is not None,
            "atuando": self.atuando, "modo": self.modo, "controlador": self.controlador,
            "execucao_id": self.registro.id if self.registro else None,
            "pasta_sessao": str(self.registro.pasta) if self.registro else None,
            "erro_registro": self.erro_registro, "idade_amostra_s": None,
            "_instante_amostra": self.instante_amostra, "ultimo_evento": self.ultimo_evento,
            "perfis": {nome: perfil.model_dump() for nome, perfil in self.perfis.items()},
            "telemetria": list(self.telemetria),
        }

    def _publicar(self):
        with self._trava:
            self._estado = self._montar_estado()
            self._revisao += 1
