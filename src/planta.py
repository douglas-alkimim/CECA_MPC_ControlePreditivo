"""Modelo físico da planta, loop de corrente 4–20 mA (220 Ω), simulador e serial Arduino.

Reúne em um único módulo toda a interface com a planta de nível:
    1. ``ModeloNominal``: dinâmica de 1ª ordem com retenção de ordem zero (ZOH).
    2. ``Escalas``: conversão elétrica do loop industrial 4–20 mA sobre resistor de
       220 Ω (0,880 V a 4,400 V no pino A0) e diagnóstico de fio rompido/saturação.
    3. ``LimitesFisicos`` e ``supervisionar``: quantização e saturação em 0–10 V (PWM 0–255).
    4. ``SimuladorPlanta``: gêmeo digital local limitado à faixa 4–20 mA.
    5. ``SerialArduino``: cliente serial enxuto com watchdog adaptável ao período Ts.
"""

import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from math import ceil, exp, expm1, floor, isfinite
from typing import Protocol

import serial
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat
from serial.tools import list_ports

# Coeficientes originais calibrados na bancada física (usados como padrão e restauração)
PERIODO_AMOSTRAGEM_PADRAO_S: float = 1.0
GANHO_PLANTA_PADRAO_MA_POR_V: float = 1.3688
CONSTANTE_TEMPO_PADRAO_S: float = 56.2
COMANDO_EQUILIBRIO_PADRAO_V: float = 7.0
SAIDA_EQUILIBRIO_PADRAO_MA: float = 13.2

# Constantes de comunicação e segurança física
BAUD: int = 115200
VERSAO_PROTOCOLO: str = "1"
PWM_SEGURO: int = 0
WATCHDOG_MINIMO_MS: int = 2500
_CANCELAR_LINHA: bytes = b"\x18"
_MAX_QUADRO: int = 80


def calcular_watchdog_ms(ts_s: float) -> int:
    """Calcula um prazo seguro de watchdog compatível com o período de amostragem Ts.

    Args:
        ts_s: Período de amostragem configurado em segundos.

    Returns:
        Prazo em milissegundos (mínimo de 2500 ms ou 2,5 vezes Ts).
    """
    return max(WATCHDOG_MINIMO_MS, round(2.5 * ts_s * 1000.0))


class ModeloNominal(BaseModel):
    """Planta de nível de primeira ordem discretizada por retenção de ordem zero (ZOH).

    Equação contínua: ``G(s) = ganho / (tau_s * s + 1)`` [mA/V].
    Equação discreta: ``y(k+1) = y_eq + a * (y(k) - y_eq) + b * (u(k) - u_eq)``.

    Attributes:
        ts_s: Período de amostragem em segundos (padrão: 1,0 s).
        ganho: Ganho estático K em mA/V (padrão: 1,3688 mA/V).
        tau_s: Constante de tempo tau em segundos (padrão: 56,2 s).
        u_eq_v: Comando de equilíbrio em volts nominais (padrão: 7,0 V).
        y_eq_ma: Corrente de equilíbrio no loop 4–20 mA (padrão: 13,2 mA).
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    ts_s: PositiveFloat = Field(default=PERIODO_AMOSTRAGEM_PADRAO_S, le=60.0)
    ganho: PositiveFloat = Field(default=GANHO_PLANTA_PADRAO_MA_POR_V)
    tau_s: PositiveFloat = Field(default=CONSTANTE_TEMPO_PADRAO_S)
    u_eq_v: float = Field(default=COMANDO_EQUILIBRIO_PADRAO_V, ge=0.0, le=10.0)
    y_eq_ma: float = Field(default=SAIDA_EQUILIBRIO_PADRAO_MA, ge=4.0, le=20.0)

    @property
    def a(self) -> float:
        """Retorna o polo discreto adimensional ``exp(-Ts / tau)``."""
        return exp(-self.ts_s / self.tau_s)

    @property
    def b(self) -> float:
        """Retorna o ganho discreto de um passo ``K * (1 - exp(-Ts / tau))`` em mA/V."""
        return self.ganho * -expm1(-self.ts_s / self.tau_s)

    def passo(self, y_ma: float, u_v: float) -> float:
        """Avança o estado da planta de ``y(k)`` para ``y(k+1)`` sob ``u(k)``.

        Args:
            y_ma: Corrente medida ``y(k)`` em mA.
            u_v: Tensão aplicada ``u(k)`` em V.

        Returns:
            Corrente no instante seguinte ``y(k+1)`` em mA.
        """
        return (
            self.y_eq_ma
            + self.a * (y_ma - self.y_eq_ma)
            + self.b * (u_v - self.u_eq_v)
        )

    def como_dicionario(self) -> dict[str, float]:
        """Exporta os parâmetros contínuos junto aos coeficientes discretos ``a`` e ``b``."""
        return {**self.model_dump(), "a": self.a, "b": self.b}


MODELO_PADRAO = ModeloNominal()


@dataclass(frozen=True)
class Escalas:
    """Escalas elétricas do loop de corrente 4–20 mA em 220 Ω e saída PWM 0–10 V.

    Com ``resistor_ohm = 220 Ω`` e ``adc_ref_v = 5,0 V``:
        - ``4,00 mA``  -> ``0,880 V`` em A0 (ADC ≈ 180)
        - ``20,00 mA`` -> ``4,400 V`` em A0 (ADC ≈ 900)
        - Abaixo de ``3,60 mA`` (< 0,792 V): cabo rompido / sensor desligado (live zero).
        - Acima de ``20,50 mA`` (> 4,510 V): sobrecarga / curto no loop de corrente.

    Attributes:
        adc_ref_v: Tensão de referência do ADC do Arduino em volts (padrão: 5,0 V).
        resistor_ohm: Resistor shunt de leitura em ohms (padrão: 220,0 Ω).
        comando_nominal_v: Fundo de escala nominal do comando PWM em volts (10,0 V).
        corrente_min_ma: Piso nominal do transmissor industrial (4,0 mA).
        corrente_max_ma: Teto nominal do transmissor industrial (20,0 mA).
        alarme_baixo_ma: Limiar inferior de diagnóstico de fio rompido (3,6 mA).
        alarme_alto_ma: Limiar superior de diagnóstico de saturação/curto (20,5 mA).
    """

    adc_ref_v: float = 5.0
    resistor_ohm: float = 220.0
    comando_nominal_v: float = 10.0
    corrente_min_ma: float = 4.0
    corrente_max_ma: float = 20.0
    alarme_baixo_ma: float = 3.6
    alarme_alto_ma: float = 20.5

    def __post_init__(self) -> None:
        if not all(isfinite(v) and v > 0 for v in vars(self).values()):
            raise ValueError("Todas as escalas elétricas devem ser finitas e positivas.")
        if not (self.alarme_baixo_ma <= self.corrente_min_ma < self.corrente_max_ma <= self.alarme_alto_ma):
            raise ValueError("Limiares do loop 4–20 mA em ordem inválida.")

    @property
    def fundo_escala_adc_ma(self) -> float:
        """Corrente correspondente à leitura máxima do ADC (1023) em mA."""
        return 1000.0 * self.adc_ref_v / self.resistor_ohm

    @property
    def tensao_min_a0_v(self) -> float:
        """Tensão no pino A0 para 4,0 mA (0,880 V com 220 Ω)."""
        return (self.corrente_min_ma / 1000.0) * self.resistor_ohm

    @property
    def tensao_max_a0_v(self) -> float:
        """Tensão no pino A0 para 20,0 mA (4,400 V com 220 Ω)."""
        return (self.corrente_max_ma / 1000.0) * self.resistor_ohm

    def adc_para_tensao_v(self, adc: int) -> float:
        """Converte a contagem bruta do ADC (0 a 1023) para volts no pino A0."""
        if not 0 <= adc <= 1023:
            raise ValueError("Código ADC fora da faixa de 0 a 1023.")
        return (adc / 1023.0) * self.adc_ref_v

    def adc_para_ma(self, adc: int) -> float:
        """Converte a contagem bruta do ADC (0 a 1023) para corrente em mA."""
        return self.adc_para_tensao_v(adc) * 1000.0 / self.resistor_ohm

    def ma_para_adc(self, corrente_ma: float) -> int:
        """Converte corrente em mA para contagem inteira de 10 bits do ADC."""
        if not isfinite(corrente_ma):
            raise ValueError("A corrente deve ser finita.")
        proporcao = corrente_ma / self.fundo_escala_adc_ma
        return round(min(1023.0, max(0.0, proporcao * 1023.0)))

    def pwm_para_v(self, pwm: int) -> float:
        """Converte código PWM (0 a 255) para volts nominais (0 a 10 V)."""
        if not 0 <= pwm <= 255:
            raise ValueError("Código PWM fora da faixa de 0 a 255.")
        return (pwm / 255.0) * self.comando_nominal_v

    def diagnosticar_loop_4_20ma(self, corrente_ma: float) -> str | None:
        """Verifica se a corrente lida respeita a integridade elétrica do loop 4–20 mA.

        Args:
            corrente_ma: Corrente calculada a partir da leitura de A0 em mA.

        Returns:
            ``"sensor_aberto"`` se abaixo do zero vivo (< 3,6 mA), ``"sensor_saturado"``
            se acima do limite elétrico (> 20,5 mA) ou ``None`` se íntegra.
        """
        if corrente_ma < self.alarme_baixo_ma:
            return "sensor_aberto"
        if corrente_ma > self.alarme_alto_ma:
            return "sensor_saturado"
        return None

    def como_dicionario(self) -> dict[str, float]:
        """Exporta as escalas e as tensões nominais de 4–20 mA em JSON."""
        return {
            **asdict(self),
            "tensao_min_a0_v": round(self.tensao_min_a0_v, 4),
            "tensao_max_a0_v": round(self.tensao_max_a0_v, 4),
            "fundo_escala_adc_ma": round(self.fundo_escala_adc_ma, 4),
        }


@dataclass(frozen=True)
class LimitesFisicos:
    """Envelope físico absoluto do hardware de atuação (0 a 10 V / PWM 0 a 255)."""

    u_min_v: float = 0.0
    u_max_v: float = 10.0
    pwm_seguro: int = PWM_SEGURO


@dataclass(frozen=True)
class Atuacao:
    """Código PWM selecionado pela supervisão física e sua tensão correspondente."""

    pwm: int
    u_v: float
    intervencao: str | None


def faixa_codigos_pwm(
    escalas: Escalas,
    limites: LimitesFisicos,
    faixa_v: tuple[float, float] | None = None,
) -> tuple[int, int]:
    """Converte uma janela de tensão admissível em códigos inteiros de PWM (0–255)."""
    minimo = limites.u_min_v
    maximo = min(limites.u_max_v, escalas.comando_nominal_v)
    if faixa_v is not None:
        minimo = max(minimo, faixa_v[0])
        maximo = min(maximo, faixa_v[1])
    fator = 255.0 / escalas.comando_nominal_v
    primeiro = ceil(minimo * fator - 1e-10)
    ultimo = floor(maximo * fator + 1e-10)
    if primeiro > ultimo:
        raise ValueError("A faixa admissível não contém nenhum código inteiro de PWM.")
    return primeiro, ultimo


def supervisionar(
    u_pedido_v: float,
    escalas: Escalas,
    limites: LimitesFisicos,
    *,
    faixa_v: tuple[float, float] | None = None,
) -> Atuacao:
    """Quantiza e satura o comando contínuo em um código PWM válido de 0 a 255."""
    if not isfinite(u_pedido_v):
        raise ValueError("O comando pedido deve ser finito.")
    piso_fisico, teto_fisico = faixa_codigos_pwm(escalas, limites)
    piso, teto = faixa_codigos_pwm(escalas, limites, faixa_v)

    teto_v = min(limites.u_max_v, escalas.comando_nominal_v)
    u_limitado_v = min(teto_v, max(limites.u_min_v, u_pedido_v))
    codigo_proximo = round(u_limitado_v / escalas.comando_nominal_v * 255.0)
    codigo_fisico = min(teto_fisico, max(piso_fisico, codigo_proximo))
    codigo = min(teto, max(piso, codigo_fisico))
    u_efetivo_v = escalas.pwm_para_v(codigo)

    intervencao = None
    if u_limitado_v != u_pedido_v or codigo_fisico != codigo_proximo:
        intervencao = "saturacao_fisica"
    elif codigo != codigo_fisico:
        intervencao = "restricoes_pwm"
    elif abs(u_efetivo_v - u_pedido_v) > 1e-10:
        intervencao = "quantizacao_pwm"
    return Atuacao(pwm=codigo, u_v=u_efetivo_v, intervencao=intervencao)


@dataclass(frozen=True)
class Amostra:
    """Leitura instantânea adquirida do Arduino ou do simulador.

    Attributes:
        sequencia: Contador local da amostra na sessão.
        adc: Contagem de 0 a 1023 medida (já filtrada no Arduino).
        pwm: Código PWM de 0 a 255 vigente na placa no momento da leitura.
        watchdog: Indica se o watchdog de segurança da placa desarmou a saída.
        falha_sensor_hw: Flag reportada pelo Arduino se A0 saiu da janela elétrica.
    """

    sequencia: int
    adc: int
    pwm: int
    watchdog: bool
    falha_sensor_hw: bool = False


class ErroComunicacao(RuntimeError):
    """Falha de transporte serial, protocolo ou integridade do sinal 4–20 mA."""

    def __init__(
        self,
        codigo: str,
        mensagem: str,
        *,
        contexto: dict | None = None,
        amostra: Amostra | None = None,
    ) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.contexto = contexto or {}
        self.amostra = amostra


class SimuladorPlanta:
    """Simulador discreto da bancada respeitando a faixa física do sensor 4–20 mA."""

    def __init__(
        self,
        modelo: ModeloNominal,
        escalas: Escalas,
        relogio: Callable[[], float] = time.monotonic,
    ) -> None:
        self.modelo = modelo
        self.escalas = escalas
        self.relogio = relogio
        self.pv_ma: float = min(
            escalas.corrente_max_ma,
            max(escalas.corrente_min_ma, modelo.y_eq_ma),
        )
        self.pwm: int = round(
            min(255.0, max(0.0, modelo.u_eq_v * 255.0 / escalas.comando_nominal_v))
        )
        self.sequencia: int = 0
        self.leituras: int = 0
        self.ultimo_comando: float | None = None
        self.watchdog: bool = False

    def connect(self, watchdog_ms: int = WATCHDOG_MINIMO_MS) -> str:
        """Inicia a sessão simulada."""
        self._watchdog_s = max(WATCHDOG_MINIMO_MS, watchdog_ms) / 1000.0
        return VERSAO_PROTOCOLO

    def configurar_watchdog(self, watchdog_ms: int) -> None:
        """Atualiza o prazo do watchdog simulado após mudança de Ts."""
        self._watchdog_s = max(WATCHDOG_MINIMO_MS, watchdog_ms) / 1000.0

    def read(self) -> Amostra:
        """Avança um passo discreto limitado ao transmissor 4–20 mA e retorna a amostra."""
        if self.leituras > 0:
            proximo_y = self.modelo.passo(self.pv_ma, self.escalas.pwm_para_v(self.pwm))
            self.pv_ma = min(
                self.escalas.corrente_max_ma,
                max(self.escalas.corrente_min_ma, proximo_y),
            )
        prazo_wd = getattr(self, "_watchdog_s", calcular_watchdog_ms(self.modelo.ts_s) / 1000.0)
        if self.ultimo_comando is not None and self.relogio() - self.ultimo_comando >= prazo_wd:
            self.pwm = PWM_SEGURO
            self.watchdog = True
            self.ultimo_comando = None

        self.sequencia += 1
        self.leituras += 1
        return Amostra(
            sequencia=self.sequencia,
            adc=self.escalas.ma_para_adc(self.pv_ma),
            pwm=self.pwm,
            watchdog=self.watchdog,
            falha_sensor_hw=False,
        )

    def act(self, pwm: int) -> int:
        """Aplica o código PWM (0–255) na planta simulada."""
        if not 0 <= pwm <= 255:
            raise ErroComunicacao("serial_mensagem_invalida", "Código PWM fora de 0–255.")
        self.pwm = pwm
        self.ultimo_comando = self.relogio()
        self.watchdog = False
        return self.pwm

    def stop(self) -> int:
        """Aplica imediatamente PWM seguro (0) na planta simulada."""
        self.pwm = PWM_SEGURO
        self.ultimo_comando = None
        self.watchdog = False
        return self.pwm

    def close(self) -> None:
        """Encerra a sessão simulada."""


class TransporteSerial(Protocol):
    """Contrato mínimo de porta serial (permite injeção de dublê em testes)."""

    def write(self, data: bytes) -> int: ...
    def read_until(self, expected: bytes, size: int) -> bytes: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


def validar_porta(porta: str) -> str:
    """Valida e normaliza um identificador de porta serial ``COMx`` no Windows."""
    normalizada = porta.strip().upper() if isinstance(porta, str) else ""
    if re.fullmatch(r"COM[1-9][0-9]{0,9}", normalizada) is None:
        raise ErroComunicacao("serial_porta_invalida", "Informe uma porta válida, como COM5.")
    return normalizada


def listar_portas() -> list[dict[str, str]]:
    """Lista as portas ``COMx`` disponíveis no Windows em ordem numérica."""
    portas = [
        {"porta": info.device.upper(), "descricao": info.description or ""}
        for info in list_ports.comports()
        if re.fullmatch(r"COM[1-9][0-9]{0,9}", info.device, flags=re.IGNORECASE)
    ]
    return sorted(portas, key=lambda item: int(item["porta"][3:]))


def _inteiro_campo(texto: str, maximo: int, nome: str) -> int:
    if not texto or not texto.isascii() or not texto.isdecimal() or int(texto) > maximo:
        raise ErroComunicacao(
            "serial_mensagem_invalida",
            f"Resposta do Arduino com {nome} inválido ({texto!r}).",
        )
    return int(texto)


class SerialArduino:
    """Cliente serial enxuto para o protocolo determinístico de 4 comandos do Arduino.

    Protocolo ASCII (115200 baud):
        - ``I,<wd_ms>`` -> ``OK,NIVEL,1,<wd_ms>`` (identifica e ajusta o watchdog)
        - ``R``         -> ``Y,<adc>,<pwm>,<watchdog>,<falha_sensor>``
        - ``U,<pwm>``   -> ``OK,U,<pwm>``
        - ``\\x18S``     -> ``OK,S,0``
    """

    def __init__(
        self,
        porta: str,
        *,
        abrir_transporte: Callable[..., TransporteSerial] | None = None,
        timeout_s: float = 0.30,
    ) -> None:
        self.porta = validar_porta(porta)
        self._abrir_transporte = abrir_transporte
        self._timeout_s = timeout_s
        self._transporte: TransporteSerial | None = None
        self._sequencia = 0

    def connect(self, watchdog_ms: int = WATCHDOG_MINIMO_MS) -> str:
        """Abre a porta COM, aguarda o boot USB da placa e configura o watchdog."""
        if self._transporte is not None:
            raise ErroComunicacao("serial_ja_conectada", "A porta serial já está aberta.")
        try:
            construtor = self._abrir_transporte or serial.Serial
            self._transporte = construtor(
                port=self.porta,
                baudrate=BAUD,
                timeout=self._timeout_s,
                write_timeout=self._timeout_s,
            )
            if self._abrir_transporte is None:
                time.sleep(2.0)
                self._transporte.reset_input_buffer()
        except (OSError, ValueError) as exc:
            self.close()
            raise ErroComunicacao(
                "serial_conexao_falhou",
                f"Não foi possível abrir {self.porta}: {exc}",
                contexto={"porta": self.porta},
            ) from exc

        self._sequencia = 0
        try:
            self.configurar_watchdog(watchdog_ms)
        except ErroComunicacao as exc:
            self.close()
            raise ErroComunicacao(
                "serial_handshake_invalido",
                f"Handshake inválido em {self.porta}: {exc}",
                contexto={"porta": self.porta, "causa": exc.codigo},
            ) from exc
        return VERSAO_PROTOCOLO

    def configurar_watchdog(self, watchdog_ms: int) -> None:
        """Envia ``I,<wd_ms>`` para sincronizar o prazo de segurança do firmware."""
        wd = max(WATCHDOG_MINIMO_MS, int(watchdog_ms))
        campos = self._transacao(f"I,{wd}")
        if campos != ["OK", "NIVEL", VERSAO_PROTOCOLO, str(wd)]:
            raise ErroComunicacao(
                "serial_mensagem_invalida",
                "Resposta de identificação incompatível com o firmware de nível.",
                contexto={"quadro": campos},
            )

    def read(self) -> Amostra:
        """Solicita ``R`` e decodifica o ADC já filtrado por média de 16 leituras."""
        campos = self._transacao("R")
        if len(campos) != 5 or campos[0] != "Y":
            raise ErroComunicacao(
                "serial_mensagem_invalida",
                "Quadro de medição inválido recebido do Arduino.",
                contexto={"quadro": campos},
            )
        self._sequencia += 1
        return Amostra(
            sequencia=self._sequencia,
            adc=_inteiro_campo(campos[1], 1023, "ADC"),
            pwm=_inteiro_campo(campos[2], 255, "PWM"),
            watchdog=bool(_inteiro_campo(campos[3], 1, "watchdog")),
            falha_sensor_hw=bool(_inteiro_campo(campos[4], 1, "falha_sensor")),
        )

    def act(self, pwm: int) -> int:
        """Envia ``U,<pwm>`` e confirma o código efetivamente aplicado no pino 11."""
        if type(pwm) is not int or not 0 <= pwm <= 255:
            raise ErroComunicacao("serial_mensagem_invalida", "O PWM deve ser inteiro de 0 a 255.")
        campos = self._transacao(f"U,{pwm}")
        if len(campos) != 3 or campos[:2] != ["OK", "U"]:
            raise ErroComunicacao("serial_mensagem_invalida", "Confirmação de atuação inválida.")
        confirmado = _inteiro_campo(campos[2], 255, "PWM confirmado")
        if confirmado != pwm:
            raise ErroComunicacao(
                "serial_mensagem_invalida",
                f"PWM confirmado ({confirmado}) difere do solicitado ({pwm}).",
            )
        return confirmado

    def stop(self) -> int:
        """Envia parada prioritária ``\\x18S`` para zerar imediatamente o PWM."""
        campos = self._transacao("S", prefixo=_CANCELAR_LINHA)
        if campos != ["OK", "S", str(PWM_SEGURO)]:
            raise ErroComunicacao(
                "serial_mensagem_invalida",
                "O Arduino não confirmou o retorno ao PWM seguro.",
                contexto={"quadro": campos},
            )
        return PWM_SEGURO

    def close(self) -> None:
        """Libera a porta serial caso esteja aberta."""
        transporte, self._transporte = self._transporte, None
        if transporte is not None:
            try:
                transporte.close()
            except OSError:
                pass

    def _transacao(self, linha: str, *, prefixo: bytes = b"") -> list[str]:
        if self._transporte is None:
            raise ErroComunicacao("serial_desconectada", "A porta serial está fechada.")
        quadro_tx = prefixo + f"{linha}\n".encode("ascii")
        try:
            if self._transporte.write(quadro_tx) != len(quadro_tx):
                raise ErroComunicacao("serial_mensagem_invalida", "Escrita serial incompleta.")
            quadro_rx = self._transporte.read_until(b"\n", size=_MAX_QUADRO)
        except (serial.SerialTimeoutException, TimeoutError) as exc:
            raise ErroComunicacao("serial_timeout", "Prazo de comunicação serial excedido.") from exc
        except OSError as exc:
            raise ErroComunicacao("serial_desconectada", f"Falha na porta serial: {exc}") from exc

        if not quadro_rx:
            raise ErroComunicacao("serial_timeout", "O Arduino não respondeu dentro do prazo.")
        if not quadro_rx.endswith(b"\n"):
            raise ErroComunicacao("serial_mensagem_invalida", "Quadro serial truncado.")
        try:
            texto = quadro_rx[:-1].removesuffix(b"\r").decode("ascii")
        except UnicodeError as exc:
            raise ErroComunicacao("serial_mensagem_invalida", "Bytes inválidos na serial.") from exc
        if texto.startswith("ERR,"):
            raise ErroComunicacao("serial_mensagem_invalida", f"Comando recusado pela placa ({texto}).")
        return texto.split(",")
