"""Testes do loop 4–20 mA em 220 Ω, simulador discreto e protocolo serial enxuto."""

from collections import deque
from types import SimpleNamespace

import pytest

from src import planta
from src.planta import (
    MODELO_PADRAO,
    ErroComunicacao,
    Escalas,
    SerialArduino,
    SimuladorPlanta,
    calcular_watchdog_ms,
    listar_portas,
    validar_porta,
)


class TransporteFalso:
    def __init__(self, respostas) -> None:
        self.respostas = deque(respostas)
        self.enviados: list[bytes] = []
        self.fechado = False

    def abrir(self, **_opcoes):
        return self

    def write(self, data: bytes) -> int:
        self.enviados.append(data)
        return len(data)

    def read_until(self, expected: bytes, size: int) -> bytes:
        assert expected == b"\n" and size >= 40
        item = self.respostas.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def reset_input_buffer(self) -> None:
        return None

    def close(self) -> None:
        self.fechado = True


def test_conversao_4_20ma_em_220_ohms_e_diagnostico_fio_rompido() -> None:
    """Confere 4 mA -> 0,880 V e 20 mA -> 4,400 V em 220 Ω e detecção de fio solto."""
    esc = Escalas(adc_ref_v=5.0, resistor_ohm=220.0)
    assert esc.tensao_min_a0_v == pytest.approx(0.880)
    assert esc.tensao_max_a0_v == pytest.approx(4.400)

    adc_4ma = esc.ma_para_adc(4.0)
    adc_20ma = esc.ma_para_adc(20.0)
    assert adc_4ma == 180
    assert adc_20ma == 900
    assert esc.adc_para_tensao_v(adc_4ma) == pytest.approx(0.880, abs=0.005)
    assert esc.adc_para_tensao_v(adc_20ma) == pytest.approx(4.400, abs=0.005)

    assert esc.diagnosticar_loop_4_20ma(0.0) == "sensor_aberto"
    assert esc.diagnosticar_loop_4_20ma(3.5) == "sensor_aberto"
    assert esc.diagnosticar_loop_4_20ma(4.0) is None
    assert esc.diagnosticar_loop_4_20ma(13.2) is None
    assert esc.diagnosticar_loop_4_20ma(20.0) is None
    assert esc.diagnosticar_loop_4_20ma(21.0) == "sensor_saturado"


def test_simulador_respeita_limites_fisicos_do_transmissor_4_20ma() -> None:
    esc = Escalas()
    relogio = [0.0]
    sim = SimuladorPlanta(MODELO_PADRAO, esc, relogio=lambda: relogio[0])
    sim.connect(2500)
    sim.act(0)  # Comando 0 V por muitos passos não pode derrubar a saída abaixo de 4 mA
    for _ in range(400):
        amostra = sim.read()
    assert esc.adc_para_ma(amostra.adc) >= 3.98

    # Testa disparo de watchdog dinâmico
    relogio[0] = 10.0
    sim.act(180)
    relogio[0] = 13.0
    pos_wd = sim.read()
    assert pos_wd.watchdog and pos_wd.pwm == 0


def test_watchdog_dinamico_acompanha_ts() -> None:
    assert calcular_watchdog_ms(1.0) == 2500
    assert calcular_watchdog_ms(3.0) == 7500


def test_protocolo_serial_enxuto_4_comandos() -> None:
    transporte = TransporteFalso(
        [
            b"OK,NIVEL,1,2500\r\n",
            b"Y,594,0,0,0\r\n",
            b"OK,U,178\r\n",
            b"OK,NIVEL,1,7500\r\n",
            b"OK,S,0\r\n",
        ]
    )
    serial_ard = SerialArduino(" com5 ", abrir_transporte=transporte.abrir)
    assert serial_ard.connect(2500) == "1"
    amostra = serial_ard.read()
    assert (amostra.sequencia, amostra.adc, amostra.pwm, amostra.watchdog, amostra.falha_sensor_hw) == (
        1,
        594,
        0,
        False,
        False,
    )
    assert serial_ard.act(178) == 178
    serial_ard.configurar_watchdog(7500)
    assert serial_ard.stop() == 0
    serial_ard.close()

    assert transporte.enviados == [
        b"I,2500\n",
        b"R\n",
        b"U,178\n",
        b"I,7500\n",
        b"\x18S\n",
    ]
    assert transporte.fechado


def test_erros_de_protocolo_timeout_e_portas(monkeypatch) -> None:
    for porta_ruim in ("", "COM0", "/dev/ttyACM0", "COM 3"):
        with pytest.raises(ErroComunicacao) as exc:
            validar_porta(porta_ruim)
        assert exc.value.codigo == "serial_porta_invalida"
    assert validar_porta(" com8 ") == "COM8"

    t_invalido = TransporteFalso([b"ERR,COMANDO\n"])
    placa = SerialArduino("COM4", abrir_transporte=t_invalido.abrir)
    with pytest.raises(ErroComunicacao) as exc_hs:
        placa.connect()
    assert exc_hs.value.codigo == "serial_handshake_invalido"

    t_timeout = TransporteFalso([b"OK,NIVEL,1,2500\n", b""])
    placa2 = SerialArduino("COM4", abrir_transporte=t_timeout.abrir)
    placa2.connect()
    with pytest.raises(ErroComunicacao) as exc_to:
        placa2.read()
    assert exc_to.value.codigo == "serial_timeout"

    portas_win = [
        SimpleNamespace(device="COM12", description="Arduino Mega 2560"),
        SimpleNamespace(device="COM3", description=None),
    ]
    monkeypatch.setattr(planta.list_ports, "comports", lambda: portas_win)
    assert listar_portas() == [
        {"porta": "COM3", "descricao": ""},
        {"porta": "COM12", "descricao": "Arduino Mega 2560"},
    ]
