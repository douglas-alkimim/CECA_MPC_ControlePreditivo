"""Modelo nominal, conversões do Arduino e supervisão de atuação."""

from dataclasses import dataclass
from math import ceil, exp, expm1, floor, isfinite


@dataclass(frozen=True)
class ModeloNominal:
    """Planta de nível de primeira ordem, amostrada com retenção de ordem zero.

    Attributes:
        ts_s: Período de amostragem em segundos.
        ganho: Ganho estático em mA/V de comando nominal.
        tau_s: Constante de tempo em segundos.
        u_eq_v: Comando de equilíbrio em V nominais.
        y_eq_ma: Corrente de equilíbrio em mA.
    """

    ts_s: float = 1.0
    ganho: float = 1.3688
    tau_s: float = 56.2
    u_eq_v: float = 7.0
    y_eq_ma: float = 13.2

    def __post_init__(self) -> None:
        if not all(isfinite(value) for value in vars(self).values()):
            raise ValueError("O modelo requer parâmetros finitos.")
        if min(self.ts_s, self.ganho, self.tau_s) <= 0:
            raise ValueError("Período, ganho e constante de tempo devem ser positivos.")

    @property
    def a(self) -> float:
        """Retorna o polo discreto adimensional."""
        return exp(-self.ts_s / self.tau_s)

    @property
    def b(self) -> float:
        """Retorna o coeficiente de entrada discreto em mA/V."""
        return self.ganho * -expm1(-self.ts_s / self.tau_s)

    def passo(self, y_ma: float, u_v: float) -> float:
        """Avança da leitura y(k) em mA até y(k+1) sob u(k) em V."""
        return (
            self.y_eq_ma + self.a * (y_ma - self.y_eq_ma) + self.b * (u_v - self.u_eq_v)
        )


@dataclass(frozen=True)
class Escalas:
    """Escalas do ADC de 10 bits e do PWM de 8 bits.

    Attributes:
        adc_ref_v: Referência do ADC em volts.
        resistor_ohm: Resistência de medição em ohms.
        comando_nominal_v: Fundo da escala nominal de comando em volts.
    """

    adc_ref_v: float = 5.0
    resistor_ohm: float = 220.0
    comando_nominal_v: float = 10.0

    def __post_init__(self) -> None:
        if not all(isfinite(value) and value > 0 for value in vars(self).values()):
            raise ValueError("As escalas devem ser finitas e positivas.")

    def adc_para_ma(self, adc: int) -> float:
        """Converte o código ADC bruto de 0 a 1023 para mA."""
        if not 0 <= adc <= 1023:
            raise ValueError("Código ADC fora de 0–1023.")
        return (adc / 1023) * (1000 * self.adc_ref_v / self.resistor_ohm)

    def ma_para_adc(self, ma: float) -> int:
        """Quantiza a corrente em mA no ADC simulado, com saturação."""
        if not isfinite(ma):
            raise ValueError("A corrente simulada deve ser finita.")
        return round(min(1023, max(0, ma / self.adc_para_ma(1023) * 1023)))

    def pwm_para_v(self, pwm: int) -> float:
        """Converte o código PWM de 0 a 255 para volts nominais."""
        if not 0 <= pwm <= 255:
            raise ValueError("Código PWM fora de 0–255.")
        return (pwm / 255) * self.comando_nominal_v


@dataclass(frozen=True)
class LimitesFisicos:
    """Envelope comum de atuação e código PWM da parada segura.

    Attributes:
        u_min_v: Menor comando normal em V nominais.
        u_max_v: Maior comando normal em V nominais.
        pwm_seguro: Código PWM para a contingência de parada.
    """

    u_min_v: float = 0.0
    u_max_v: float = 10.0
    pwm_seguro: int = 0

    def __post_init__(self) -> None:
        if not (
            isfinite(self.u_min_v)
            and isfinite(self.u_max_v)
            and 0 <= self.u_min_v <= self.u_max_v
        ):
            raise ValueError("Faixa física inválida para o comando.")
        if type(self.pwm_seguro) is not int or not 0 <= self.pwm_seguro <= 255:
            raise ValueError("O código PWM seguro deve ser inteiro entre 0 e 255.")


@dataclass(frozen=True)
class Atuacao:
    """Código selecionado pela supervisão e seu valor na escala nominal.

    Attributes:
        pwm: Código de saída selecionado.
        u_v: Comando nominal em V associado ao PWM.
        intervencao: Motivo estável da intervenção ou None.
    """

    pwm: int
    u_v: float
    intervencao: str | None


def faixa_codigos(
    escalas: Escalas,
    limites: LimitesFisicos,
    faixa_v: tuple[float, float] | None = None,
) -> tuple[int, int]:
    """Converte a interseção de faixas em um intervalo de códigos PWM.

    Args:
        escalas: Escalas nominais.
        limites: Envelope físico de atuação normal.
        faixa_v: Faixa adicional admissível de comando em V.

    Raises:
        ValueError: Se a interseção não contiver nenhum código PWM.
    """
    minimo = limites.u_min_v
    maximo = min(limites.u_max_v, escalas.comando_nominal_v)
    if faixa_v is not None:
        minimo = max(minimo, faixa_v[0])
        maximo = min(maximo, faixa_v[1])
    fator = 255 / escalas.comando_nominal_v
    # A tolerância compensa apenas o erro de volta V → PWM de um extremo exato.
    primeiro = ceil(minimo * fator - 1e-10)
    ultimo = floor(maximo * fator + 1e-10)
    if primeiro > ultimo:
        raise ValueError("A faixa admissível não contém um código PWM representável.")
    return primeiro, ultimo


def supervisionar(
    u_pedido_v: float,
    escalas: Escalas,
    limites: LimitesFisicos,
    *,
    faixa_v: tuple[float, float] | None = None,
) -> Atuacao:
    """Seleciona o código PWM admissível mais próximo do comando pedido.

    Args:
        u_pedido_v: Comando contínuo pedido em V nominais.
        escalas: Escalas do Arduino.
        limites: Envelope físico.
        faixa_v: Faixa de comando em V certificada pelo otimizador, se aplicável.

    Raises:
        ValueError: Se o pedido não for finito ou não houver um código admissível.
    """
    if not isfinite(u_pedido_v):
        raise ValueError("O comando pedido deve ser finito.")
    piso_fisico, teto_fisico = faixa_codigos(escalas, limites)
    piso, teto = faixa_codigos(escalas, limites, faixa_v)
    u_limitado_v = min(
        min(limites.u_max_v, escalas.comando_nominal_v),
        max(limites.u_min_v, u_pedido_v),
    )
    codigo_proximo = round(u_limitado_v / escalas.comando_nominal_v * 255)
    codigo_fisico = min(teto_fisico, max(piso_fisico, codigo_proximo))
    codigo = min(teto, max(piso, codigo_fisico))
    u_v = escalas.pwm_para_v(codigo)
    intervencao = None
    if u_limitado_v != u_pedido_v or codigo_fisico != codigo_proximo:
        intervencao = "saturacao_fisica"
    elif codigo != codigo_fisico:
        intervencao = "restricoes_pwm"
    elif abs(u_v - u_pedido_v) > 1e-10:
        intervencao = "quantizacao_pwm"
    return Atuacao(codigo, u_v, intervencao)
