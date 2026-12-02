"""Exercita o protocolo sem abrir nenhuma porta física."""

from collections import deque
from types import SimpleNamespace

import pytest

from src.lib import comunicacao
from src.lib.comunicacao import (
    BAUD,
    ErroComunicacao,
    SerialArduino,
    listar_portas,
    validar_porta,
)

HANDSHAKE = b"I,0,NIVEL,1,A0,11,2500,0,1000\r\n"


class Relogio:
    def __init__(self):
        self.agora = 10.0

    def __call__(self):
        return self.agora


class TransporteRoteirizado:
    def __init__(self, respostas):
        self.respostas = deque(respostas)
        self.enviados = []
        self.fechado = False
        self.opcoes = None
        self.timeout = 0

    def abrir(self, **opcoes):
        self.opcoes = opcoes
        self.timeout = opcoes["timeout"]
        return self

    def write(self, dados):
        self.enviados.append(dados)
        return len(dados)

    def read_until(self, expected, size):
        assert expected == b"\n" and size >= 48 and self.timeout > 0
        resposta = self.respostas.popleft()
        if isinstance(resposta, Exception):
            raise resposta
        return resposta

    def close(self):
        self.fechado = True


def conectar(*respostas, handshake=HANDSHAKE):
    relogio = Relogio()
    transporte = TransporteRoteirizado([handshake, *respostas])
    placa = SerialArduino(" com5 ", abrir_transporte=transporte.abrir, relogio=relogio)
    assert placa.connect() == "1"
    return placa, transporte, relogio


def test_handshake_leitura_atuacao_e_parada():
    placa, transporte, relogio = conectar(
        b"Y,1,2000,594,0,0\r\n", b"OK,1,U,178\r\n", b"OK,1,S,0\r\n",
        b"Y,2,3000,600,0,0\r\n",
    )
    assert transporte.enviados == [b"I,0\n"]
    assert transporte.opcoes == {
        "port": "COM5", "baudrate": BAUD, "timeout": 0.25, "write_timeout": 0.25,
    }
    with pytest.raises(ErroComunicacao, match="sem uma leitura"):
        placa.act(1, 178)
    relogio.agora += 1
    primeira = placa.read()
    assert (primeira.sequence, primeira.arduino_ms, primeira.adc, primeira.pwm) == (1, 2000, 594, 0)
    assert primeira.idade_s == 0 and not primeira.watchdog
    assert placa.act(primeira.sequence, 178) == 178
    with pytest.raises(ErroComunicacao, match="sem uma leitura"):
        placa.act(primeira.sequence, 178)
    assert placa.stop() == 0
    relogio.agora += 1
    assert placa.read().sequence == 2
    placa.close()
    assert transporte.enviados == [b"I,0\n", b"R,1\n", b"U,1,178\n", b"\x18S,1\n", b"R,2\n"]
    assert transporte.fechado


def test_timeout_da_porta_nao_e_reconfigurado_apos_abrir():
    placa, transporte, relogio = conectar(
        b"Y,1,2000,594,0,0\n", b"OK,1,U,178\n", b"Y,2,3000,600,0,0\n",
    )
    relogio.agora += 1
    amostra = placa.read()
    placa.act(amostra.sequence, 178)
    relogio.agora += 1
    placa.read()
    assert transporte.timeout == 0.25


def test_so_a_ultima_leitura_pode_ser_usada_para_atuar():
    placa, transporte, relogio = conectar(
        b"Y,1,2000,600,0,0\n", b"Y,2,3000,601,0,1\n", b"OK,2,U,12\n",
    )
    relogio.agora += 1
    primeira = placa.read()
    relogio.agora += 1
    segunda = placa.read()
    assert segunda.watchdog
    with pytest.raises(ErroComunicacao, match="mesma sequência"):
        placa.act(primeira.sequence, 12)
    with pytest.raises(ErroComunicacao, match="0 a 255"):
        placa.act(segunda.sequence, 256)
    assert placa.act(segunda.sequence, 12) == 12
    assert transporte.enviados == [b"I,0\n", b"R,1\n", b"R,2\n", b"U,2,12\n"]


@pytest.mark.parametrize("quadro", [
    b"Y,1,2000,594,0,0", b"Y,2,2000,594,0,0\n", b"Y,1,2000,1024,0,0\n",
    b"Y,1,2000,594,256,0\n", b"Y,1,2000,594,0,2\n", b"Y,1,2000,594,0\n",
    b"Y,1,2000,594,0,0,extra\n", b"Y,1,2000,594,0,\xff\n", b"ERR,SEQUENCIA\n",
])
def test_rejeita_quadros_invalidos(quadro):
    placa, transporte, _ = conectar(quadro)
    with pytest.raises(ErroComunicacao) as falha:
        placa.read()
    assert falha.value.codigo == "serial_mensagem_invalida"
    with pytest.raises(ErroComunicacao, match="sem uma leitura"):
        placa.act(1, 178)
    assert transporte.enviados == [b"I,0\n", b"R,1\n"]


@pytest.mark.parametrize("quadro", [b"OK,1,U,177\n", b"OK,3,U,178\n", b"OK,1,S,178\n"])
def test_rejeita_confirmacao_de_atuacao_invalida(quadro):
    placa, _, relogio = conectar(b"Y,1,2000,594,0,0\n", quadro)
    relogio.agora += 1
    amostra = placa.read()
    with pytest.raises(ErroComunicacao) as falha:
        placa.act(amostra.sequence, 178)
    assert falha.value.codigo == "serial_mensagem_invalida"


def test_handshake_invalido_fecha_transporte():
    transporte = TransporteRoteirizado([b"I,0,GPC2,1,A0,11,2500,0,1000\n"])
    placa = SerialArduino("COM5", abrir_transporte=transporte.abrir)
    with pytest.raises(ErroComunicacao) as falha:
        placa.connect()
    assert falha.value.codigo == "serial_handshake_invalido"
    assert transporte.fechado
    assert transporte.enviados == [b"I,0\n"]


def test_falha_de_abertura_aponta_porta_pedida():
    pedidos = []

    def abrir(**opcoes):
        pedidos.append(opcoes["port"])
        raise OSError("acesso negado")

    placa = SerialArduino("COM11", abrir_transporte=abrir)
    with pytest.raises(ErroComunicacao, match="COM11.*acesso negado") as falha:
        placa.connect()
    assert falha.value.codigo == "serial_conexao_falhou"
    assert pedidos == ["COM11"]


def test_timeout_de_atuacao_ainda_permite_parada_com_ack_atrasado():
    placa, transporte, relogio = conectar(
        b"Y,1,2000,594,0,0\n", b"", b"OK,1,U,178\r\n", b"OK,1,S,0\r\n",
    )
    relogio.agora += 1
    amostra = placa.read()
    with pytest.raises(ErroComunicacao) as falha:
        placa.act(amostra.sequence, 178)
    assert falha.value.codigo == "serial_timeout"
    assert placa.stop() == 0
    assert transporte.enviados == [b"I,0\n", b"R,1\n", b"U,1,178\n", b"\x18S,1\n"]


def test_timeout_de_leitura_ainda_permite_parada():
    placa, transporte, _ = conectar(b"", b"Y,1,2000,594,0,0\n", b"OK,1,S,0\n")
    with pytest.raises(ErroComunicacao) as falha:
        placa.read()
    assert falha.value.codigo == "serial_timeout"
    assert placa.stop() == 0
    assert transporte.enviados == [b"I,0\n", b"R,1\n", b"\x18S,1\n"]


def test_timeout_na_escrita_tem_codigo_proprio(monkeypatch):
    placa, transporte, _ = conectar()

    def escrever(dados):
        assert dados == b"R,1\n"
        raise comunicacao.serial.SerialTimeoutException("tempo excedido")

    monkeypatch.setattr(transporte, "write", escrever)
    with pytest.raises(ErroComunicacao, match="Prazo de escrita") as falha:
        placa.read()
    assert falha.value.codigo == "serial_timeout"


def test_resposta_de_leitura_atrasada_tem_prazo_verificado(monkeypatch):
    placa, transporte, relogio = conectar()

    def responder(expected, size):
        relogio.agora += 0.3
        return b"Y,1,1100,594,0,0\n"

    monkeypatch.setattr(transporte, "read_until", responder)
    with pytest.raises(ErroComunicacao, match="chegou após o prazo") as falha:
        placa.read()
    assert falha.value.codigo == "serial_timeout"
    assert "594" in falha.value.contexto["quadro"]


def test_parada_imediata_sem_medicao_e_confirmacao_obrigatoria():
    placa, transporte, _ = conectar(b"OK,1,S,1\n")
    with pytest.raises(ErroComunicacao, match="difere do solicitado") as falha:
        placa.stop()
    assert falha.value.codigo == "serial_mensagem_invalida"
    assert transporte.enviados == [b"I,0\n", b"\x18S,1\n"]


def test_amostra_antiga_preserva_os_dados_e_bloqueia_atuacao():
    placa, transporte, relogio = conectar(b"Y,1,1100,594,34,1\n", b"OK,1,S,0\n")
    relogio.agora += 1
    with pytest.raises(ErroComunicacao) as falha:
        placa.read()
    erro = falha.value
    assert erro.codigo == "amostra_vencida" and erro.amostra is not None
    assert (erro.amostra.adc, erro.amostra.pwm, erro.amostra.watchdog) == (594, 34, True)
    assert erro.amostra.idade_s == pytest.approx(0.9)
    with pytest.raises(ErroComunicacao, match="sem uma leitura"):
        placa.act(1, 178)
    assert placa.stop() == 0
    assert transporte.enviados == [b"I,0\n", b"R,1\n", b"\x18S,1\n"]


def test_amostra_tambem_pode_vencer_entre_leitura_e_atuacao():
    placa, transporte, relogio = conectar(b"Y,1,2000,594,0,0\n")
    relogio.agora += 1
    amostra = placa.read()
    relogio.agora += 0.8
    with pytest.raises(ErroComunicacao) as falha:
        placa.act(amostra.sequence, 178)
    assert falha.value.codigo == "amostra_vencida"
    assert transporte.enviados == [b"I,0\n", b"R,1\n"]


def test_millis_ciclico():
    placa, _, relogio = conectar(
        b"Y,1,704,594,0,0\n", handshake=b"I,0,NIVEL,1,A0,11,2500,0,4294967000\n",
    )
    relogio.agora += 1
    assert placa.read().arduino_ms == 704


def test_transporte_perdido():
    placa, _, _ = conectar(OSError("dispositivo removido"))
    with pytest.raises(ErroComunicacao, match="dispositivo removido") as falha:
        placa.read()
    assert falha.value.codigo == "serial_desconectada"


def test_validacao_de_porta_informada_manualmente():
    assert validar_porta(" com3 ") == "COM3"
    for porta in ("", "COM0", "COM 5", "/dev/tty0", "COM5/arquivo"):
        with pytest.raises(ErroComunicacao) as falha:
            validar_porta(porta)
        assert falha.value.codigo == "serial_porta_invalida"


def test_enumeracao_exibe_identificador_descricao_e_lista_vazia(monkeypatch):
    portas = [
        SimpleNamespace(device="COM10", description="Arduino Mega"),
        SimpleNamespace(device="COM5", description=None),
        SimpleNamespace(device="/dev/tty0", description=None),
    ]
    monkeypatch.setattr(comunicacao.list_ports, "comports", lambda: portas)
    assert listar_portas() == [
        {"porta": "COM5", "descricao": ""}, {"porta": "COM10", "descricao": "Arduino Mega"},
    ]
    portas.clear()
    assert listar_portas() == []
