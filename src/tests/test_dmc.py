"""Testes do ganho pré-calculado em ``dmc/`` e dos controladores DMC Irrestrito e Restrito."""

import numpy as np
import pytest

from src import dmc_irrestrito, dmc_restrito
from src.dmc_base import (
    SINTONIA_PADRAO,
    FalhaControle,
    PreditorDMC,
    SintoniaDMC,
    garantir_ganho_dmc,
)
from src.dmc_restrito import (
    RESTRICOES_PADRAO,
    Faixa,
    FaixaSaidaSoft,
    PerfilRestricoes,
)
from src.planta import (
    MODELO_PADRAO,
    Escalas,
    LimitesFisicos,
    supervisionar,
)

ESCALAS = Escalas()
LIMITES = LimitesFisicos()
FAIXA_INATIVA = Faixa(ativo=False, minimo=0.0, maximo=0.0)
SAIDA_INATIVA = FaixaSaidaSoft(ativo=False, minimo=0.0, maximo=0.0)


def test_padroes_da_bancada_e_cache_persistente_em_dmc(tmp_path) -> None:
    """Verifica criação inicial de dmc/ganho_dmc.json, reuso em disco e atualização."""
    assert (MODELO_PADRAO.ts_s, MODELO_PADRAO.ganho, MODELO_PADRAO.tau_s) == (1.0, 1.3688, 56.2)
    assert (MODELO_PADRAO.u_eq_v, MODELO_PADRAO.y_eq_ma) == (7.0, 13.2)
    assert (SINTONIA_PADRAO.horizonte_predicao, SINTONIA_PADRAO.horizonte_controle) == (40, 3)
    assert RESTRICOES_PADRAO.y.penalidade == 1000.0

    caminho_cache = tmp_path / "dmc" / "ganho_dmc.json"
    assert not caminho_cache.exists()

    gerado = garantir_ganho_dmc(MODELO_PADRAO, SINTONIA_PADRAO, caminho_cache)
    assert gerado.origem == "calculado"
    assert caminho_cache.is_file()

    recarregado = garantir_ganho_dmc(MODELO_PADRAO, SINTONIA_PADRAO, caminho_cache)
    assert recarregado.origem == "carregado"
    assert recarregado.ganho_primeiro_passo == pytest.approx(gerado.ganho_primeiro_passo)

    # Ao mudar sintonia, invalida o cache anterior e grava o novo ganho
    nova_sintonia = SintoniaDMC(horizonte_predicao=20, horizonte_controle=2)
    atualizado = garantir_ganho_dmc(MODELO_PADRAO, nova_sintonia, caminho_cache)
    assert atualizado.origem == "calculado"
    assert atualizado.ganho_completo.shape == (2, 20)


def test_resposta_livre_e_ganho_precalculado_dmc_irrestrito(tmp_path) -> None:
    """Compara o ganho pré-calculado K_dmc com a solução explícita do sistema normal."""
    cache = tmp_path / "dmc" / "ganho_dmc.json"
    ctrl = dmc_irrestrito.criar(MODELO_PADRAO, SINTONIA_PADRAO, arquivo_cache=cache)

    pv_ma, u_ant, hist, sp_ma = 13.2, 7.0, [0.15, -0.05], 14.5
    res = ctrl.calcular(pv_ma, u_ant, hist, sp_ma)

    g = ctrl.dinamica
    livre = ctrl.preditor.resposta_livre(pv_ma, hist)
    ref = ctrl.preditor.trajetoria_referencia(pv_ma, sp_ma)
    du_esperado = np.linalg.solve(g.T @ g + np.eye(3), g.T @ (ref - livre))

    assert res.status == "linear"
    assert res.folga_ma is None
    assert res.movimentos_v == pytest.approx(du_esperado)
    assert res.u_pedido_v == pytest.approx(u_ant + du_esperado[0])


def test_resposta_livre_coincide_com_evolucao_da_planta() -> None:
    preditor = PreditorDMC(
        MODELO_PADRAO, SintoniaDMC(horizonte_predicao=5, horizonte_controle=3), arquivo_cache=None
    )
    du_ant = 1.1
    pv_atual = MODELO_PADRAO.passo(13.2, 7.0 + du_ant)
    esperado = []
    pv = pv_atual
    for _ in range(5):
        pv = MODELO_PADRAO.passo(pv, 7.0 + du_ant)
        esperado.append(pv)
    assert preditor.resposta_livre(pv_atual, [du_ant, 0.0]) == pytest.approx(esperado)


def test_dmc_restrito_equivale_ao_irrestrito_sem_limites_ativos() -> None:
    args = (13.41, 7.1, [-0.2, 0.1], 13.8)
    perfil = PerfilRestricoes(u=FAIXA_INATIVA, du=FAIXA_INATIVA, y=SAIDA_INATIVA)
    irr = dmc_irrestrito.criar(MODELO_PADRAO, arquivo_cache=None).calcular(*args)
    res = dmc_restrito.criar(MODELO_PADRAO, arquivo_cache=None).calcular(*args, perfil)
    assert res.status == "optimal"
    assert res.movimentos_v == pytest.approx(irr.movimentos_v, abs=1e-5)


def test_dmc_restrito_respeita_u_du_e_folga_suave_xi() -> None:
    ctrl = dmc_restrito.criar(MODELO_PADRAO, arquivo_cache=None)
    # Caso 1: faixa de y viável -> ξ permanece exatamente zero
    perfil_viavel = PerfilRestricoes(
        u=Faixa(minimo=1.0, maximo=7.6),
        du=Faixa(minimo=-0.4, maximo=0.4),
        y=FaixaSaidaSoft(minimo=9.0, maximo=13.55, penalidade=5000.0),
    )
    r1 = ctrl.calcular(13.2, 7.0, [0.0], 18.0, perfil_viavel)
    assert max(r1.movimentos_v) == pytest.approx(0.4, abs=1e-4)
    assert max(7.0 + np.cumsum(r1.movimentos_v)) <= 7.6 + 1e-5
    assert r1.folga_ma == pytest.approx(0.0, abs=1e-5)

    # Caso 2: PV já inicia fora da faixa [9, 10] mA -> ξ > 0 absorve o excesso sem falhar
    perfil_violado = PerfilRestricoes(y=FaixaSaidaSoft(minimo=9.0, maximo=10.0, penalidade=1000.0))
    r2 = ctrl.calcular(13.2, 7.0, [0.0], 10.0, perfil_violado, escalas=ESCALAS, limites=LIMITES)
    assert r2.status == "optimal"
    assert r2.folga_ma is not None and r2.folga_ma > 3.0
    assert r2.movimentos_v[0] == pytest.approx(-0.5, abs=0.05)


def test_inviabilidade_entre_u_e_du_e_pwm_inviavel() -> None:
    ctrl = dmc_restrito.criar(MODELO_PADRAO, arquivo_cache=None)
    incompativel = PerfilRestricoes(
        u=Faixa(minimo=5.0, maximo=5.0),
        du=Faixa(minimo=0.4, maximo=0.5),
        y=SAIDA_INATIVA,
    )
    with pytest.raises(FalhaControle) as exc:
        ctrl.calcular(13.2, 0.0, [0.0], 13.0, incompativel)
    assert exc.value.status == "primal_infeasible"

    sem_pwm = PerfilRestricoes(u=Faixa(minimo=1.0, maximo=1.01), du=FAIXA_INATIVA, y=SAIDA_INATIVA)
    with pytest.raises(FalhaControle) as exc_pwm:
        ctrl.calcular(13.2, 7.0, [0.0], 10.0, sem_pwm, escalas=ESCALAS, limites=LIMITES)
    assert exc_pwm.value.status == "pwm_inviavel"


def test_supervisao_fisica_satura_irrestrito() -> None:
    irr = dmc_irrestrito.criar(MODELO_PADRAO, arquivo_cache=None).calcular(12.0, 7.0, [0.0], 20.0)
    atuacao = supervisionar(irr.u_pedido_v + 15.0, ESCALAS, LIMITES)
    assert (atuacao.pwm, atuacao.u_v, atuacao.intervencao) == (255, 10.0, "saturacao_fisica")
