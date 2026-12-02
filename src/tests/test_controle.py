"""Verificações numéricas do modelo, preditores e atuador nominal."""

import numpy as np
import pytest

from src import dmc_irrestrito, dmc_restrito, gpc_irrestrito, gpc_restrito
from src.lib.modelo import Escalas, LimitesFisicos, ModeloNominal, supervisionar
from src.lib.otimizacao import (
    Controlador,
    Faixa,
    FaixaSaida,
    FalhaControle,
    PerfilRestricoes,
)
from src.lib.preditores import PreditorCARIMA, PreditorDMC

MODELO = ModeloNominal()
ESCALAS = Escalas()
LIMITES = LimitesFisicos()
INATIVA = Faixa(ativo=False, minimo=0.0, maximo=0.0)
SAIDA_INATIVA = FaixaSaida(ativo=False, minimo=0.0, maximo=0.0)


def test_discretizacao_e_atraso_de_uma_amostra():
    a = np.exp(-1 / 56.2)
    assert MODELO.a == pytest.approx(a)
    assert MODELO.b == pytest.approx(1.3688 * (1 - a))
    assert MODELO.passo(13.2, 7.0) == pytest.approx(13.2)
    assert MODELO.passo(13.2, 8.0) == pytest.approx(13.2 + MODELO.b)


def test_resposta_livre_dmc_incorpora_movimento_no_indice_zero():
    preditor = PreditorDMC(MODELO, npassos=5, nmovimentos=3)
    du_anterior = 1.1
    pv_atual = MODELO.passo(13.2, 7.0 + du_anterior)
    esperado = []
    pv = pv_atual
    for _ in range(5):
        pv = MODELO.passo(pv, 7.0 + du_anterior)
        esperado.append(pv)
    assert preditor.livre(pv_atual, 13.2, [du_anterior, 0.0]) == pytest.approx(esperado)
    assert preditor.livre(pv_atual, 13.2, [0.0, du_anterior])[0] < esperado[0]
    assert preditor.dinamica[0] == pytest.approx([MODELO.b, 0.0, 0.0])


def test_previsao_carima_coincide_com_recorrencia():
    preditor = PreditorCARIMA(MODELO, npassos=8, nmovimentos=3)
    movimentos = np.array([0.4, -0.17, 0.08])
    pv, anterior = 13.0, 12.96
    esperado = []
    for incremento in [*movimentos, *([0.0] * 5)]:
        proxima = pv + MODELO.a * (pv - anterior) + MODELO.b * incremento
        anterior, pv = pv, proxima
        esperado.append(pv)
    livre = preditor.livre(13.0, 12.96, [3.0, 2.0])
    assert preditor.b == pytest.approx([MODELO.b])
    assert livre + preditor.dinamica @ movimentos == pytest.approx(esperado)


@pytest.mark.parametrize(
    "irrestrito,restrito",
    [
        (dmc_irrestrito, dmc_restrito),
        (gpc_irrestrito, gpc_restrito),
    ],
)
@pytest.mark.parametrize(
    "perfil",
    [
        PerfilRestricoes(u=INATIVA, du=INATIVA, y=SAIDA_INATIVA),
        PerfilRestricoes(
            u=Faixa(minimo=-20.0, maximo=20.0),
            du=Faixa(minimo=-20.0, maximo=20.0),
            y=FaixaSaida(minimo=-20.0, maximo=40.0),
        ),
    ],
)
def test_qp_equivale_a_solucao_linear_com_limites_inativos(
    irrestrito, restrito, perfil
):
    argumentos = (13.41, 13.42, 7.1, [-0.2, 0.1], 13.8)
    solucao_linear = irrestrito.criar(MODELO).calcular(*argumentos)
    solucao_qp = restrito.criar(MODELO).calcular(*argumentos, perfil)
    assert solucao_linear.status == "linear"
    assert solucao_qp.status == "optimal"
    assert solucao_qp.movimentos_v == pytest.approx(
        solucao_linear.movimentos_v, abs=1e-7
    )


@pytest.mark.parametrize("restrito", [dmc_restrito, gpc_restrito])
def test_atuam_limites_de_comando_incremento_e_saida(restrito):
    controlador = restrito.criar(MODELO)
    perfil = PerfilRestricoes(
        u=Faixa(minimo=1.0, maximo=7.6),
        du=Faixa(minimo=-0.4, maximo=0.4),
        y=FaixaSaida(minimo=9.0, maximo=13.55),
    )
    resultado = controlador.calcular(13.2, 13.2, 7.0, [0.0], 20.0, perfil)
    assert max(resultado.movimentos_v) == pytest.approx(0.4)
    assert max(7.0 + np.cumsum(resultado.movimentos_v)) <= 7.6 + 1e-7
    assert min(resultado.movimentos_v) >= -0.4 - 1e-7
    assert min(resultado.previsao_ma) >= 9.0 - 1e-7
    assert max(resultado.previsao_ma) == pytest.approx(13.55, abs=1e-7)


def test_saida_rigida_inviavel_e_folga_penalizada():
    controlador = dmc_restrito.criar(MODELO)
    perfil = PerfilRestricoes(y=FaixaSaida(minimo=9.0, maximo=10.0))
    argumentos = (13.2, 13.2, 7.0, [0.0], 13.0)
    with pytest.raises(FalhaControle) as erro:
        controlador.calcular(*argumentos, perfil)
    assert erro.value.status == "primal_infeasible"

    perfil = PerfilRestricoes(
        y=FaixaSaida(minimo=9.0, maximo=10.0, tipo="folga", penalidade=900.0)
    )
    resultado = controlador.calcular(
        *argumentos, perfil, escalas=ESCALAS, limites=LIMITES
    )
    assert resultado.folga == pytest.approx(max(resultado.previsao_ma) - 10.0, abs=1e-7)
    assert resultado.folga > 3.0


def test_supervisao_satura_solucao_irrestrita_sem_limitar_otimizador():
    resultado = gpc_irrestrito.criar(MODELO).calcular(12.0, 12.0, 7.0, [0.0], 80.0)
    assert resultado.u_pedido_v > 10.0
    atuacao = supervisionar(resultado.u_pedido_v, ESCALAS, LIMITES)
    assert (atuacao.pwm, atuacao.u_v, atuacao.intervencao) == (
        255,
        10.0,
        "saturacao_fisica",
    )
    restricao_fisica = LimitesFisicos(u_min_v=1.0, u_max_v=9.0)
    assert supervisionar(9.0, ESCALAS, restricao_fisica).pwm == 229
    assert supervisionar(1.0, ESCALAS, restricao_fisica).pwm == 26
    assert ESCALAS.adc_para_ma(1023) == pytest.approx(1000 * 5 / 220)


def test_quantiza_respeitando_saida_rigida():
    controlador = Controlador(PreditorDMC(MODELO, 1, 1), restrito=True)
    maximo = 13.2 + MODELO.b * 0.08
    perfil = PerfilRestricoes(
        u=INATIVA, du=INATIVA, y=FaixaSaida(minimo=9.0, maximo=maximo)
    )
    resultado = controlador.calcular(
        13.2, 13.2, 7.0, [0.0], 40.0, perfil, escalas=ESCALAS, limites=LIMITES
    )
    assert resultado.u_pedido_v == pytest.approx(7.08, abs=1e-7)
    assert supervisionar(resultado.u_pedido_v, ESCALAS, LIMITES).pwm == 181
    codigo_validado = supervisionar(
        resultado.u_pedido_v, ESCALAS, LIMITES, faixa_v=resultado.faixa_v
    )
    assert codigo_validado.pwm == 180
    assert codigo_validado.intervencao == "restricoes_pwm"
    assert max(resultado.previsao_ma) <= maximo


def test_qp_viavel_no_continuo_mas_sem_pwm_representavel():
    controlador = dmc_restrito.criar(MODELO)
    perfil = PerfilRestricoes(
        u=Faixa(minimo=1.0, maximo=1.01), du=INATIVA, y=SAIDA_INATIVA
    )
    argumentos = (13.2, 13.2, 7.0, [0.0], 10.0, perfil)
    resultado = controlador.calcular(*argumentos)
    assert 1.0 - 1e-7 <= resultado.u_pedido_v <= 1.01 + 1e-7
    with pytest.raises(FalhaControle) as erro:
        controlador.calcular(*argumentos, escalas=ESCALAS, limites=LIMITES)
    assert erro.value.status == "pwm_inviavel"


def test_recalcula_movimentos_futuros_ao_fixar_primeiro_pwm():
    controlador = dmc_restrito.criar(MODELO)
    perfil = PerfilRestricoes(y=FaixaSaida(minimo=9.0, maximo=13.3))
    anterior = ESCALAS.pwm_para_v(178)
    argumentos = (13.2, 13.2, anterior, [0.0], 13.3, perfil)
    continuo = controlador.calcular(*argumentos)
    quantizado = controlador.calcular(*argumentos, escalas=ESCALAS, limites=LIMITES)
    pwm = supervisionar(continuo.u_pedido_v, ESCALAS, LIMITES)
    assert pwm.pwm == 180
    deslocamento = pwm.u_v - continuo.u_pedido_v
    previsao_com_primeiro_arredondado = (
        continuo.previsao_ma + controlador.dinamica[:, 0] * deslocamento
    )
    assert max(previsao_com_primeiro_arredondado) > 13.30001
    assert quantizado.faixa_v == (pwm.u_v, pwm.u_v)
    assert max(quantizado.previsao_ma) <= 13.3 + 1e-7
