"""Planta nominal com as mesmas unidades e confirmação do Arduino."""

from time import monotonic

from .comunicacao import PWM_SEGURO, WATCHDOG_MS, Amostra, ErroComunicacao
from .modelo import Escalas, ModeloNominal


class Simulador:
    """Integra a planta de primeira ordem por leitura, com ADC e PWM discretos.

    Args:
        modelo: Modelo nominal com período em segundos.
        escalas: Conversões de ADC e PWM.
        relogio: Fonte monotônica em segundos, injetável em testes.
    """

    def __init__(self, modelo: ModeloNominal, escalas: Escalas, relogio=monotonic):
        self.modelo = modelo
        self.escalas = escalas
        self.relogio = relogio
        self.pv_ma = modelo.y_eq_ma
        self.pwm = round(modelo.u_eq_v * 255 / escalas.comando_nominal_v)
        self.sequencia = 0
        self.leituras = 0
        self.ultimo_comando = None
        self.watchdog = False
        self.pode_atuar = False

    def connect(self) -> None:
        """Inicia observação da planta sem enviar um comando."""

    def read(self) -> Amostra:
        """Lê y(k) antes que o próximo comando u(k) possa ser aplicado."""
        # A primeira leitura representa a condição inicial. Nas demais, o PWM
        # confirmado após a leitura anterior produz y(k) neste instante.
        if self.leituras:
            self.pv_ma = self.modelo.passo(self.pv_ma, self.escalas.pwm_para_v(self.pwm))
        if self.ultimo_comando is not None and self.relogio() - self.ultimo_comando >= WATCHDOG_MS / 1000:
            self.pwm = PWM_SEGURO
            self.watchdog = True
            self.ultimo_comando = None
        self.sequencia = (self.sequencia + 1) % 65536
        self.leituras += 1
        self.pode_atuar = True
        return Amostra(
            sequence=self.sequencia,
            arduino_ms=None,
            adc=self.escalas.ma_para_adc(self.pv_ma),
            pwm=self.pwm,
            watchdog=self.watchdog,
            idade_s=0.0,
        )

    def act(self, sequence: int, pwm: int) -> int:
        """Aplica e confirma PWM para a última leitura disponível.

        Args:
            sequence: Sequência da amostra lida.
            pwm: Código inteiro entre 0 e 255.

        Returns:
            Código PWM aplicado.
        """
        if not self.pode_atuar or sequence != self.sequencia or not 0 <= pwm <= 255:
            raise ErroComunicacao("serial_mensagem_invalida", "Comando de simulação inválido.")
        self.pwm = pwm
        self.ultimo_comando = self.relogio()
        self.watchdog = False
        self.pode_atuar = False
        return self.pwm

    def stop(self) -> int:
        """Aplica e confirma o PWM de parada da planta simulada."""
        self.pwm = PWM_SEGURO
        self.ultimo_comando = None
        self.watchdog = False
        self.pode_atuar = False
        return self.pwm

    def close(self) -> None:
        """Encerra a disponibilidade de atuação da sessão de simulação."""
        self.pode_atuar = False
