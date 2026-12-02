"""Protocolo serial de um canal para o Arduino Mega 2560."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from math import isfinite
from typing import Protocol

import serial
from serial.tools import list_ports

BAUD = 115200
VERSAO_PROTOCOLO = "1"
PWM_SEGURO = 0
WATCHDOG_MS = 2500
_MAX_SEQ = 65535
_MILLIS_MOD = 2**32
_MAX_QUADRO = 96
_CANCELAR_LINHA = b"\x18"


@dataclass(frozen=True)
class Amostra:
    """Medição bruta, estado da atuação e idade estimada em segundos."""

    sequence: int
    arduino_ms: int | None
    adc: int
    pwm: int
    watchdog: bool
    idade_s: float


class ErroComunicacao(RuntimeError):
    """Falha de transporte ou protocolo com código estável para os eventos.

    Args:
        codigo: Identificador do motivo.
        mensagem: Descrição para o operador.
        contexto: Detalhes adicionais que podem ser gravados em JSON.
        amostra: Medição bruta, se o quadro era legível mas a análise falhou.
    """

    def __init__(
        self, codigo: str, mensagem: str, *,
        contexto: dict | None = None, amostra: Amostra | None = None,
    ) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.contexto = contexto or {}
        self.amostra = amostra


class _Transporte(Protocol):
    def write(self, data: bytes) -> int: ...
    def read_until(self, expected: bytes, size: int) -> bytes: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


def validar_porta(porta: str) -> str:
    """Normaliza um identificador de porta COM do Windows.

    Args:
        porta: Identificador manual ou selecionado na lista, como COM5.

    Returns:
        Identificador COM em maiúsculas, sem espaços externos.

    Raises:
        ErroComunicacao: Se o identificador não representar uma porta COM.
    """
    normalizada = porta.strip().upper() if isinstance(porta, str) else ""
    if re.fullmatch(r"COM[1-9][0-9]{0,9}", normalizada) is None:
        raise ErroComunicacao("serial_porta_invalida", "Informe uma porta como COM5.")
    return normalizada


def listar_portas() -> list[dict[str, str]]:
    """Enumera os identificadores COM e as descrições publicadas pelo Windows.

    Returns:
        Lista de dicionários com as chaves porta e descricao.
    """
    portas = []
    for info in list_ports.comports():
        if re.fullmatch(r"COM[1-9][0-9]{0,9}", info.device, flags=re.IGNORECASE):
            portas.append({"porta": info.device.upper(), "descricao": info.description or ""})
    return sorted(portas, key=lambda item: int(item["porta"][3:]))


def _inteiro(texto: str, maximo: int, campo: str) -> int:
    if not texto or not texto.isascii() or not texto.isdecimal() or int(texto) > maximo:
        raise ErroComunicacao(
            "serial_mensagem_invalida",
            f"O Arduino informou {campo} fora do formato ou da faixa.",
            contexto={"campo": campo, "valor": texto},
        )
    return int(texto)


class SerialArduino:
    """Cliente síncrono para uso pelo único proprietário do laço de controle.

    Args:
        porta: Identificador COM da placa.
        abrir_transporte: Fábrica opcional que aceita os argumentos de serial.Serial.
        relogio: Relógio monotônico do PC em segundos.
        idade_max_s: Idade máxima aceita para uma medição, em segundos.
        timeout_s: Prazo de cada operação serial de leitura ou escrita, em segundos.
    """

    def __init__(
        self, porta: str, *,
        abrir_transporte: Callable[..., _Transporte] | None = None,
        relogio: Callable[[], float] = time.monotonic,
        idade_max_s: float = 0.75,
        timeout_s: float = 0.25,
    ) -> None:
        if any(not isfinite(valor) or valor <= 0 for valor in (idade_max_s, timeout_s)):
            raise ValueError("Os prazos da comunicação devem ser finitos e positivos.")
        self.porta = validar_porta(porta)
        self._abrir_transporte = abrir_transporte
        self._relogio = relogio
        self._idade_max_s = idade_max_s
        self._timeout_s = timeout_s
        self._transporte: _Transporte | None = None
        self._seq = 0
        self._leitura_pedida = False
        self._leitura_disponivel: Amostra | None = None
        self._pendencia: tuple[str, int, tuple[int, ...]] | None = None
        self._ultimo_ms = 0
        self._ultimo_pc = 0.0
        self._mediu = False

    def connect(self) -> str:
        """Abre a porta escolhida e verifica a identidade da placa.

        Returns:
            Versão de protocolo confirmada no handshake.

        Raises:
            ErroComunicacao: Se a porta não abrir ou a placa não responder conforme esperado.
        """
        if self._transporte is not None:
            raise ErroComunicacao("serial_ja_conectada", "Desconecte antes de abrir a porta.")
        try:
            abrir = self._abrir_transporte or serial.Serial
            self._transporte = abrir(
                port=self.porta, baudrate=BAUD, timeout=self._timeout_s,
                write_timeout=self._timeout_s,
            )
            if self._abrir_transporte is None:
                time.sleep(2)  # A abertura USB pode reiniciar a Mega.
                self._transporte.reset_input_buffer()
        except (OSError, ValueError) as exc:
            self._fechar_apos_erro()
            raise ErroComunicacao(
                "serial_conexao_falhou", f"Não foi possível abrir {self.porta}: {exc}",
                contexto={"porta": self.porta},
            ) from exc

        self._seq = 0
        self._leitura_pedida = False
        self._leitura_disponivel = None
        self._pendencia = None
        self._mediu = False
        try:
            campos = self._transacao("I", self._seq)
            identidade = ["I", "0", "NIVEL", VERSAO_PROTOCOLO, "A0", "11",
                          str(WATCHDOG_MS), str(PWM_SEGURO)]
            if len(campos) != 9 or campos[:8] != identidade:
                raise self._quadro_invalido("Handshake incompatível com o sketch de nível.", campos)
            self._ultimo_ms = _inteiro(campos[8], _MILLIS_MOD - 1, "millis")
            self._ultimo_pc = self._relogio()
        except ErroComunicacao as exc:
            self._fechar_apos_erro()
            raise ErroComunicacao(
                "serial_handshake_invalido", f"Handshake inválido em {self.porta}: {exc}",
                contexto={**exc.contexto, "causa": exc.codigo, "porta": self.porta},
            ) from exc
        return VERSAO_PROTOCOLO

    def read(self) -> Amostra:
        """Solicita uma leitura e autoriza um comando para a sequência atual.

        Returns:
            ADC bruto, PWM vigente, timestamp e estado do watchdog.

        Raises:
            ErroComunicacao: Se a resposta falhar ou se a medição estiver vencida.
        """
        inicio = self._relogio()
        self._seq = (self._seq + 1) & _MAX_SEQ
        self._leitura_pedida = True
        self._leitura_disponivel = None
        campos = self._transacao("R", self._seq)
        recebida = self._relogio()
        amostra = self._decodificar_amostra(campos)
        assert amostra.arduino_ms is not None
        # O millis do Arduino e o relógio do PC têm origens distintas.
        # Comparar intervalos desconta essa diferença e trata o rollover do millis.
        intervalo_pc_s = recebida - self._ultimo_pc
        intervalo_arduino_s = ((amostra.arduino_ms - self._ultimo_ms) % _MILLIS_MOD) / 1000
        idade = max(0.0, recebida - inicio, intervalo_pc_s - intervalo_arduino_s)
        amostra = replace(amostra, idade_s=idade)
        timestamp_incoerente = (
            intervalo_arduino_s > intervalo_pc_s + self._idade_max_s
            or (self._mediu and intervalo_arduino_s == 0)
        )
        if timestamp_incoerente or idade > self._idade_max_s:
            raise ErroComunicacao(
                "amostra_vencida",
                "Amostra vencida ou timestamp do Arduino incoerente com o relógio do PC.",
                contexto={"sequencia": self._seq, "arduino_ms": amostra.arduino_ms,
                          "idade_s": idade},
                amostra=amostra,
            )
        self._ultimo_ms = amostra.arduino_ms
        self._ultimo_pc = recebida
        self._mediu = True
        self._leitura_disponivel = amostra
        return amostra

    def act(self, sequence: int, pwm: int) -> int:
        """Envia o PWM após a leitura e verifica a sequência e o PWM confirmado.

        Args:
            sequence: Sequência da última leitura aceita, ainda sem atuação.
            pwm: Código inteiro de 0 a 255.

        Returns:
            PWM confirmado pelo Arduino.

        Raises:
            ErroComunicacao: Se a requisição ou a confirmação forem inválidas.
        """
        amostra = self._leitura_disponivel
        if type(sequence) is not int or amostra is None or sequence != amostra.sequence:
            raise ErroComunicacao(
                "serial_mensagem_invalida", "Atuação sem uma leitura atual da mesma sequência.",
                contexto={"sequencia": sequence},
            )
        if type(pwm) is not int or not 0 <= pwm <= 255:
            raise ErroComunicacao("serial_mensagem_invalida", "O PWM deve ser um inteiro de 0 a 255.")
        # O Arduino pode aplicar U antes de a confirmação chegar. Não reenvie U
        # se houver dúvida sobre o resultado; a parada tem sua própria confirmação.
        self._leitura_disponivel = None
        idade = amostra.idade_s + max(0.0, self._relogio() - self._ultimo_pc)
        if idade >= self._idade_max_s:
            raise ErroComunicacao(
                "amostra_vencida", "A amostra venceu antes da atuação.",
                contexto={"sequencia": sequence, "idade_s": idade},
                amostra=replace(amostra, idade_s=idade),
            )
        campos = self._transacao("U", sequence, pwm)
        return self._confirmar(campos, "U", pwm)

    def stop(self) -> int:
        """Solicita o PWM seguro, mesmo após uma resposta de atuação perdida.

        Returns:
            PWM seguro confirmado pelo Arduino.

        Raises:
            ErroComunicacao: Se a parada não for confirmada.
        """
        if not self._leitura_pedida:
            self._seq = (self._seq + 1) & _MAX_SEQ
            self._leitura_pedida = True
        self._leitura_disponivel = None
        pendencia, self._pendencia = self._pendencia, None
        self._enviar("S", self._seq, prefixo=_CANCELAR_LINHA)
        prazo = self._relogio() + self._timeout_s
        campos = self._receber(prazo)
        if pendencia and self._resposta_atrasada(campos, pendencia):
            campos = self._receber(prazo)
        self._validar_sequencia(campos, self._seq)
        return self._confirmar(campos, "S", PWM_SEGURO)

    def close(self) -> None:
        """Libera a porta serial. A confirmação de parada usa stop()."""
        transporte, self._transporte = self._transporte, None
        self._leitura_disponivel = None
        if transporte is not None:
            try:
                transporte.close()
            except OSError as exc:
                raise ErroComunicacao(
                    "serial_desconectada", f"Falha ao fechar {self.porta}: {exc}"
                ) from exc

    def _fechar_apos_erro(self) -> None:
        try:
            self.close()
        except ErroComunicacao:
            pass

    def _obter_transporte(self) -> _Transporte:
        if self._transporte is None:
            raise ErroComunicacao("serial_desconectada", "A porta serial está fechada.")
        return self._transporte

    def _enviar(self, comando: str, sequencia: int, *dados: int, prefixo: bytes = b"") -> None:
        transporte = self._obter_transporte()
        mensagem = ",".join(map(str, (comando, sequencia, *dados))) + "\n"
        quadro = prefixo + mensagem.encode("ascii")
        try:
            enviados = transporte.write(quadro)
        except (serial.SerialTimeoutException, TimeoutError) as exc:
            raise ErroComunicacao("serial_timeout", "Prazo de escrita serial excedido.") from exc
        except OSError as exc:
            raise ErroComunicacao("serial_desconectada", f"Falha na escrita serial: {exc}") from exc
        if enviados != len(quadro):
            raise ErroComunicacao(
                "serial_mensagem_invalida", "Quadro enviado parcialmente.",
                contexto={"comando": comando, "sequencia": sequencia,
                          "bytes_enviados": enviados, "bytes_esperados": len(quadro)},
            )

    def _receber(self, prazo: float) -> list[str]:
        transporte = self._obter_transporte()
        restante = prazo - self._relogio()
        if restante <= 0:
            raise ErroComunicacao("serial_timeout", "O Arduino não respondeu no prazo.")
        # O timeout fixo foi definido na abertura. Alterá-lo aqui reconfiguraria
        # a porta no Windows e injetaria um byte espúrio que invalida o próximo quadro.
        try:
            quadro = transporte.read_until(b"\n", size=_MAX_QUADRO)
        except (serial.SerialTimeoutException, TimeoutError) as exc:
            raise ErroComunicacao("serial_timeout", "Prazo de leitura serial excedido.") from exc
        except OSError as exc:
            raise ErroComunicacao("serial_desconectada", f"Falha na leitura serial: {exc}") from exc
        if not quadro:
            raise ErroComunicacao("serial_timeout", "O Arduino não respondeu no prazo.")
        if not quadro.endswith(b"\n") or len(quadro) >= _MAX_QUADRO:
            raise ErroComunicacao(
                "serial_mensagem_invalida", "Quadro serial incompleto ou longo demais.",
                contexto={"quadro": repr(quadro)},
            )
        if self._relogio() > prazo:
            raise ErroComunicacao(
                "serial_timeout", "A resposta do Arduino chegou após o prazo.",
                contexto={"quadro": repr(quadro)},
            )
        try:
            return quadro[:-1].removesuffix(b"\r").decode("ascii").split(",")
        except UnicodeError as exc:
            raise ErroComunicacao(
                "serial_mensagem_invalida", "A resposta serial não contém somente ASCII.",
                contexto={"quadro": repr(quadro)},
            ) from exc

    def _transacao(self, comando: str, sequencia: int, *dados: int) -> list[str]:
        self._pendencia = (comando, sequencia, dados)
        self._enviar(comando, sequencia, *dados)
        campos = self._receber(self._relogio() + self._timeout_s)
        self._validar_sequencia(campos, sequencia)
        self._pendencia = None
        return campos

    def _validar_sequencia(self, campos: list[str], sequencia: int) -> None:
        if campos[0] == "ERR" and len(campos) == 2 and re.fullmatch(r"[A-Z_]+", campos[1]):
            if campos[1] == "LEITURA_VENCIDA":
                raise ErroComunicacao(
                    "amostra_vencida", "O Arduino rejeitou a atuação após o prazo da leitura.",
                    contexto={"sequencia": sequencia, "quadro": campos},
                )
            raise self._quadro_invalido(f"O Arduino rejeitou o comando ({campos[1]}).", campos)
        if len(campos) < 2 or _inteiro(campos[1], _MAX_SEQ, "sequência") != sequencia:
            raise self._quadro_invalido(
                f"Sequência inesperada na resposta do Arduino. Esperada {sequencia}.", campos
            )

    def _decodificar_amostra(self, campos: list[str]) -> Amostra:
        if len(campos) != 6 or campos[0] != "Y":
            raise self._quadro_invalido("Quadro de medição inválido.", campos)
        return Amostra(
            sequence=_inteiro(campos[1], _MAX_SEQ, "sequência"),
            arduino_ms=_inteiro(campos[2], _MILLIS_MOD - 1, "millis"),
            adc=_inteiro(campos[3], 1023, "ADC"),
            pwm=_inteiro(campos[4], 255, "PWM"),
            watchdog=bool(_inteiro(campos[5], 1, "watchdog")),
            idade_s=0.0,
        )

    def _confirmar(self, campos: list[str], comando: str, esperado: int) -> int:
        if len(campos) != 4 or campos[0] != "OK" or campos[2] != comando:
            raise self._quadro_invalido("Confirmação do Arduino inválida.", campos)
        confirmado = _inteiro(campos[3], 255, "PWM confirmado")
        if confirmado != esperado:
            raise self._quadro_invalido(
                f"PWM confirmado ({confirmado}) difere do solicitado ({esperado}).", campos
            )
        return confirmado

    def _resposta_atrasada(self, campos: list[str], pendencia: tuple[str, int, tuple[int, ...]]) -> bool:
        comando, sequencia, dados = pendencia
        if len(campos) < 2 or campos[1] != str(sequencia):
            return False
        if comando == "R" and campos[0] == "Y":
            self._decodificar_amostra(campos)
            return True
        if comando == "U" and len(campos) == 4 and campos[0] == "OK" and campos[2] == "U":
            self._confirmar(campos, "U", dados[0])
            return True
        return False

    @staticmethod
    def _quadro_invalido(mensagem: str, campos: list[str]) -> ErroComunicacao:
        return ErroComunicacao("serial_mensagem_invalida", mensagem, contexto={"quadro": campos})
