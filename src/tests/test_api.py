"""Testes de integração da API, cache ``dmc/``, loop 4–20 mA e laço em tempo real."""

import csv
import json

import pytest
from fastapi.testclient import TestClient

from src.execucao import LacoControle
from src.frontend.api import criar_app
from src.planta import Amostra, ErroComunicacao


def criar_cliente(tmp_path, *, fabrica_serial=None, portas=list, contingencia="seguro"):
    laco = LacoControle(
        tmp_path / "logs",
        fabrica_serial=fabrica_serial,
        intervalo_s=0.04,
        contingencia=contingencia,
        arquivo_ganho=tmp_path / "dmc" / "ganho_dmc.json",
    )
    return TestClient(criar_app(laco, portas), base_url="http://127.0.0.1")


def ler_sessao(tmp_path, estado: dict):
    pasta = tmp_path / "logs" / estado["execucao_id"]
    with (pasta / "telemetria.csv").open(encoding="utf-8", newline="") as arq:
        linhas = list(csv.DictReader(arq))
    eventos = [
        json.loads(ln)
        for ln in (pasta / "eventos.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    config = json.loads((pasta / "config.json").read_text(encoding="utf-8"))
    return config, linhas, eventos


@pytest.mark.parametrize("nome", ["dmc_irrestrito", "dmc_restrito"])
def test_fluxo_completo_simulacao_cache_dmc_e_faixa_4_20ma(tmp_path, nome: str) -> None:
    with criar_cliente(tmp_path) as api:
        assert (tmp_path / "dmc" / "ganho_dmc.json").is_file()
        assert api.get("/").status_code == 200
        api.post("/api/controlador", json={"controlador": nome})

        ligada = api.post("/api/conectar", json={"origem": "simulacao"}).json()
        assert ligada["conectado"] and not ligada["atuando"]

        ajuste = api.post("/api/comando", json={"u_v": 7.5}).json()
        assert ajuste["telemetria"][-1]["pwm"] == 191
        assert float(ajuste["telemetria"][-1]["tensao_a0_v"]) > 0.88

        fechada = api.post("/api/modo", json={"modo": "fechada"}).json()
        assert fechada["modo"] == "fechada" and fechada["controlador"] == nome
        assert len(fechada["previsao_futura"]) == 40

        # Rejeita Setpoint fora da faixa do sensor 4–20 mA (ex.: 2 mA ou 22 mA)
        assert api.post("/api/setpoint", json={"sp_ma": 2.0}).status_code == 422
        assert api.post("/api/setpoint", json={"sp_ma": 22.0}).status_code == 422

        # Aceita Setpoint válido em 4–20 mA
        alterada = api.post("/api/setpoint", json={"sp_ma": 13.5}).json()
        assert alterada["telemetria"][-1]["sp_ma"] == 13.5

        # Bloqueia edições em malha fechada
        assert api.post("/api/controlador", json={"controlador": "dmc_irrestrito"}).status_code == 409
        assert api.post("/api/comando", json={"u_v": 6.0}).status_code == 409

        api.post("/api/modo", json={"modo": "aberta"})
        parada = api.post("/api/parar").json()
        assert parada["telemetria"][-1]["pwm"] == 0
        api.post("/api/desconectar")

    config, linhas, _ = ler_sessao(tmp_path, ligada)
    assert config["escalas"]["tensao_min_a0_v"] == 0.88
    assert config["escalas"]["tensao_max_a0_v"] == 4.4
    assert float(linhas[0]["tensao_a0_v"]) > 0.88


def test_edicao_ts_atualiza_watchdog_e_restaurar_padrao(tmp_path) -> None:
    chamadas_wd: list[int] = []

    class ArduinoDub:
        def connect(self, wd_ms: int = 2500) -> str:
            chamadas_wd.append(wd_ms)
            return "1"

        def configurar_watchdog(self, wd_ms: int) -> None:
            chamadas_wd.append(wd_ms)

        def read(self) -> Amostra:
            return Amostra(sequencia=1, adc=594, pwm=0, watchdog=False, falha_sensor_hw=False)

        def act(self, pwm: int) -> int:
            return pwm

        def stop(self) -> int:
            return 0

        def close(self) -> None:
            return None

    with criar_cliente(tmp_path, fabrica_serial=lambda _porta: ArduinoDub()) as api:
        est0 = api.post("/api/conectar", json={"origem": "arduino", "porta": "COM5"}).json()
        assert chamadas_wd == [2500]

        # Altera Ts para 3,0 s -> watchdog adapta automaticamente para 7500 ms!
        novo = {
            "modelo": {"ts_s": 3.0, "ganho": 1.5, "tau_s": 50.0, "u_eq_v": 7.0, "y_eq_ma": 13.2},
            "sintonia": {"horizonte_predicao": 30, "horizonte_controle": 3, "peso_erro": 1.0, "peso_movimento": 1.0, "alpha": 0.6},
        }
        r_novo = api.post("/api/parametros-dmc", json=novo).json()
        assert r_novo["modelo"]["ts_s"] == 3.0
        assert chamadas_wd[-1] == 7500

        # Restaura padrão original da bancada
        padrao = {
            "modelo": {k: est0["modelo_padrao"][k] for k in ("ts_s", "ganho", "tau_s", "u_eq_v", "y_eq_ma")},
            "sintonia": est0["sintonia_padrao"],
        }
        r_pad = api.post("/api/parametros-dmc", json=padrao).json()
        assert (r_pad["modelo"]["ganho"], r_pad["modelo"]["tau_s"]) == (1.3688, 56.2)
        assert chamadas_wd[-1] == 2500


def test_fio_rompido_abaixo_de_4ma_aciona_parada_segura(tmp_path) -> None:
    class ArduinoFioSolto:
        def __init__(self) -> None:
            self.seq = 0
            self.pwm = 0
            self.romper_fio = False
            self.parou = False

        def connect(self, _wd_ms: int = 2500) -> str:
            return "1"

        def configurar_watchdog(self, _wd_ms: int) -> None:
            return None

        def read(self) -> Amostra:
            self.seq += 1
            adc = 10 if self.romper_fio else 594  # ADC 10 -> ~0,22 mA (< 3,6 mA: fio rompido!)
            return Amostra(self.seq, adc, self.pwm, False, self.romper_fio)

        def act(self, pwm: int) -> int:
            self.pwm = pwm
            return pwm

        def stop(self) -> int:
            self.parou = True
            self.pwm = 0
            return 0

        def close(self) -> None:
            return None

    ard = ArduinoFioSolto()
    with criar_cliente(tmp_path, fabrica_serial=lambda _p: ard) as api:
        api.post("/api/conectar", json={"origem": "arduino", "porta": "COM6"})
        api.post("/api/comando", json={"u_v": 7.0})
        assert api.post("/api/modo", json={"modo": "fechada", "controlador": "dmc_restrito"}).status_code == 200

        # Rompe o fio do loop 4–20 mA durante operação!
        ard.romper_fio = True
        resp = api.post("/api/setpoint", json={"sp_ma": 14.0})
        # O ciclo detecta falha_sensor_4_20ma, abre a malha e zera o PWM por segurança!
        est = api.get("/api/estado").json()
        if resp.status_code == 200:
            # Aguarda mais um ciclo rápido para processar a amostra rompida
            api.post("/api/comando", json={"u_v": 5.0})
            est = api.get("/api/estado").json()

        assert ard.parou
        assert est["modo"] == "aberta" and not est["atuando"]
        assert any(ev["codigo"] == "falha_sensor_4_20ma" for ev in est["eventos"])


def test_bloqueia_origem_externa(tmp_path) -> None:
    with criar_cliente(tmp_path) as api:
        assert api.post("/api/parar", headers={"Origin": "https://externo.invalid"}).status_code == 403
        res_err = ErroComunicacao("serial_timeout", "Falha")
        assert res_err.codigo == "serial_timeout"
