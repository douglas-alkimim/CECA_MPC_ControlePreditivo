"""Aceitação da API pelo ciclo real, sempre com simulação ou serial injetada."""

import csv
import json

import pytest
from fastapi.testclient import TestClient

from src.lib.comunicacao import Amostra, ErroComunicacao
from src.lib.execucao import LacoControle
from src.web.api import criar_app


def cliente(tmp_path, *, fabrica_serial=None, portas=list, contingencia="seguro"):
    laco = LacoControle(tmp_path, fabrica_serial=fabrica_serial, intervalo_s=0.04, contingencia=contingencia)
    return TestClient(criar_app(laco, portas), base_url="http://127.0.0.1")


def ler_sessao(tmp_path, estado):
    pasta = tmp_path / estado["execucao_id"]
    with (pasta / "telemetria.csv").open(encoding="utf-8", newline="") as arquivo:
        linhas = list(csv.DictReader(arquivo))
    eventos = [json.loads(linha) for linha in (pasta / "eventos.jsonl").read_text(encoding="utf-8").splitlines()]
    config = json.loads((pasta / "config.json").read_text(encoding="utf-8"))
    return config, linhas, eventos


@pytest.mark.parametrize("nome", ["dmc_irrestrito", "dmc_restrito", "gpc_irrestrito", "gpc_restrito"])
def test_simulacao_transicoes_bloqueios_e_registros(tmp_path, nome):
    with cliente(tmp_path) as api:
        assert api.get("/api/portas").json() == {"portas": []}
        assert api.get("/api/estado").json()["origem"] is None
        assert api.post("/api/setpoint", json={"sp_ma": 13}).status_code == 409
        resposta = api.post("/api/conectar", json={"origem": "simulacao"})
        assert resposta.status_code == 200, resposta.text
        ligada = resposta.json()
        primeira = ligada["telemetria"][-1]
        assert ligada["conectado"] and not ligada["atuando"]
        assert primeira["sp_ma"] == primeira["pv_ma"]
        ajuste = api.post("/api/comando", json={"u_v": 7.5}).json()
        amostra_aberta = ajuste["telemetria"][-1]
        assert ajuste["atuando"]
        assert amostra_aberta["pwm"] == 191
        assert amostra_aberta["u_confirmado_v"] == pytest.approx(191 * 10 / 255)
        assert amostra_aberta["u_pedido_v"] == 7.5
        perfil = ligada["perfis"]["dmc"]
        perfil["du"]["maximo"] = 0.4
        assert api.post("/api/perfis/dmc", json=perfil).status_code == 200
        resposta = api.post("/api/modo", json={"modo": "fechada", "controlador": nome})
        assert resposta.status_code == 200, resposta.text
        fechada = resposta.json()
        assert fechada["modo"] == "fechada" and fechada["controlador"] == nome
        assert fechada["telemetria"][-1]["sp_ma"] == fechada["telemetria"][-1]["pv_ma"]
        assert api.post("/api/comando", json={"u_v": 8}).status_code == 409
        assert api.post("/api/perfis/gpc", json=perfil).status_code == 409
        alterada = api.post("/api/setpoint", json={"sp_ma": 13.4}).json()
        assert alterada["telemetria"][-1]["sp_ma"] == 13.4
        assert alterada["telemetria"][-1]["status_solver"] == ("optimal" if nome.endswith("_restrito") else "linear")
        reaberta = api.post("/api/modo", json={"modo": "aberta"}).json()
        final = reaberta["telemetria"][-1]
        anterior = reaberta["telemetria"][-2]
        assert final["pwm"] == anterior["pwm"]
        assert final["sp_ma"] == final["pv_ma"]
        parada = api.post("/api/parar").json()
        assert parada["conectado"] and not parada["atuando"]
        assert parada["telemetria"][-1]["pwm"] == 0
        assert parada["ultimo_evento"]["codigo"] == "parada_confirmada"
        assert api.post("/api/desconectar").json()["conectado"] is False
    config, linhas, eventos = ler_sessao(tmp_path, ligada)
    assert config["execucao_id"] == ligada["execucao_id"] and config["origem"] == "simulacao"
    assert config["perfis"]["dmc"]["du"]["maximo"] == 0.4
    assert linhas[0]["adc_bruto"] and linhas[0]["arduino_ms"] == ""
    assert {"comando_manual_solicitado", "comando_manual_confirmado", "malha_fechada", "parada_confirmada"} <= {
        evento["codigo"] for evento in eventos
    }


class ArduinoInjetado:
    """Dispositivo de teste, sem abrir uma porta do Windows."""

    def __init__(self):
        self.chamadas = []
        self.seq = 0
        self.pwm = 0
        self.falhar_leitura = False
        self.falhar_atuacao = False

    def connect(self):
        self.chamadas.append("handshake")
        return "1"

    def read(self):
        self.chamadas.append("read")
        self.seq += 1
        amostra = Amostra(self.seq, self.seq * 1000, 596, self.pwm, False, 0.85 if self.falhar_leitura else 0.01)
        if self.falhar_leitura:
            raise ErroComunicacao("amostra_vencida", "Amostra antiga injetada.", amostra=amostra)
        return amostra

    def act(self, sequence, pwm):
        assert sequence == self.seq
        self.chamadas.append("act")
        if self.falhar_atuacao:
            raise ErroComunicacao("serial_timeout", "Timeout de confirmação injetado.")
        self.pwm = pwm
        return pwm

    def stop(self):
        self.chamadas.append("stop")
        self.pwm = 0
        return self.pwm

    def close(self):
        self.chamadas.append("close")


def test_com_porta_manual_normalizada_e_falha_de_conexao(tmp_path):
    acessos = []

    def fabrica(porta, **_):
        acessos.append(porta)
        raise ErroComunicacao("serial_conexao_falhou", "Porta ausente ou ocupada: " + porta)

    with cliente(tmp_path, fabrica_serial=fabrica, portas=lambda: [{"porta": "COM4", "descricao": "USB"}]) as api:
        assert api.get("/api/portas").json()["portas"][0]["porta"] == "COM4"
        assert api.post("/api/conectar", json={"origem": "arduino", "porta": "ttyUSB0"}).status_code == 422
        assert not acessos
        erro = api.post("/api/conectar", json={"origem": "arduino", "porta": " com19 "})
        assert erro.status_code == 502 and "COM19" in erro.json()["detail"]
        assert acessos == ["COM19"]
        estado = api.get("/api/estado").json()
        assert not estado["conectado"] and estado["origem"] == "arduino"
        assert estado["ultimo_evento"]["codigo"] == "serial_conexao_falhou"
        config, _, eventos = ler_sessao(tmp_path, estado)
        assert config["porta"] == "COM19" and config["baud"] == 115200
        assert eventos[-1]["codigo"] == "serial_conexao_falhou"
        simulacao = api.post("/api/conectar", json={"origem": "simulacao"}).json()
        assert simulacao["conectado"] and simulacao["execucao_id"] != estado["execucao_id"]


def test_com_injetada_observa_antes_de_atuar_e_preserva_amostra_vencida(tmp_path):
    arduino = ArduinoInjetado()
    with cliente(tmp_path, fabrica_serial=lambda porta, **_: arduino) as api:
        ligada = api.post("/api/conectar", json={"origem": "arduino", "porta": "COM6"}).json()
        assert arduino.chamadas[:2] == ["handshake", "read"]
        bloqueada = api.post("/api/conectar", json={"origem": "arduino", "porta": "COM7"})
        assert bloqueada.status_code == 409
        assert "act" not in arduino.chamadas
        assert api.post("/api/comando", json={"u_v": 6}).status_code == 200
        arduino.falhar_leitura = True
        resposta = api.post("/api/modo", json={"modo": "fechada", "controlador": "dmc_restrito"})
        assert resposta.status_code == 502
        estado = api.get("/api/estado").json()
        ultima = estado["telemetria"][-1]
        assert estado["modo"] == "aberta" and not estado["atuando"]
        assert not ultima["amostra_valida"] and ultima["idade_amostra_s"] == 0.85
        assert ultima["adc_bruto"] == 596 and ultima["pv_ma"] is None
        assert "stop" in arduino.chamadas
        arduino.falhar_leitura = False
        falta = api.post("/api/modo", json={"modo": "fechada", "controlador": "gpc_irrestrito"})
        assert falta.status_code == 409 and "duas amostras" in falta.json()["detail"]
    _, _, eventos = ler_sessao(tmp_path, ligada)
    assert {"amostra_vencida", "historico_insuficiente", "parada_confirmada"} <= {e["codigo"] for e in eventos}


def test_ack_perdido_interrompe_atuacao_e_confirma_parada(tmp_path):
    arduino = ArduinoInjetado()
    with cliente(tmp_path, fabrica_serial=lambda porta, **_: arduino) as api:
        ligada = api.post("/api/conectar", json={"origem": "arduino", "porta": "COM4"}).json()
        arduino.falhar_atuacao = True
        resposta = api.post("/api/comando", json={"u_v": 7})
        assert resposta.status_code == 502
        assert arduino.chamadas[-3:] == ["act", "stop", "close"]
        estado = api.get("/api/estado").json()
        assert not estado["conectado"] and not estado["atuando"]
        assert estado["telemetria"][-1]["u_pedido_v"] == 7
        assert estado["telemetria"][-1]["pwm"] == 0
        assert estado["ultimo_evento"]["contexto"]["parada_confirmada"]
    _, _, eventos = ler_sessao(tmp_path, ligada)
    assert "comando_manual_confirmado" not in {e["codigo"] for e in eventos}


@pytest.mark.parametrize("contingencia,pwm", [("seguro", 0), ("manter", 178)])
def test_qp_inviavel_usa_contingencia_e_registra_status(tmp_path, contingencia, pwm):
    with cliente(tmp_path, contingencia=contingencia) as api:
        ligada = api.post("/api/conectar", json={"origem": "simulacao"}).json()
        perfil = ligada["perfis"]["dmc"]
        perfil["y"].update(minimo=0, maximo=1)
        assert api.post("/api/perfis/dmc", json=perfil).status_code == 200
        falha = api.post("/api/modo", json={"modo": "fechada", "controlador": "dmc_restrito"})
        assert falha.status_code == 409
        estado = api.get("/api/estado").json()
        falhou = estado["telemetria"][-1]
        assert estado["modo"] == "aberta" and falhou["controlador"] == "dmc_restrito"
        assert falhou["status_solver"] and falhou["status_solver"] != "optimal"
        assert falhou["pwm"] == pwm
        assert estado["ultimo_evento"]["codigo"] in {"parada_confirmada", "contingencia_confirmada"}


def test_origem_externa_nao_pode_disparar_comando(tmp_path):
    with cliente(tmp_path) as api:
        assert api.post("/api/parar", headers={"Origin": "https://externo.invalid"}).status_code == 403


def test_erro_de_gravacao_aparece_no_painel(tmp_path):
    indisponivel = tmp_path / "bloqueio"
    indisponivel.write_text("Arquivo no lugar do diretório.", encoding="utf-8")
    with cliente(indisponivel) as api:
        resultado = api.post("/api/conectar", json={"origem": "simulacao"}).json()
        assert resultado["conectado"] and "Erro de escrita" in resultado["erro_registro"]
