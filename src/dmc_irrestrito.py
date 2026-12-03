"""Controlador DMC Irrestrito utilizando diretamente o ganho pré-calculado ``K_dmc``.

Como ``K_dmc = (G^T Q G + R I)^(-1) G^T Q`` já está salvo/carregado de ``dmc/ganho_dmc.json``,
a lei de controle em cada ciclo resume-se a um produto matricial direto em NumPy:

    Δu = K_dmc * (w - f)
    u(k) = u(k-1) + Δu[0]
"""

from collections.abc import Sequence
from math import isfinite
from pathlib import Path

import numpy as np

from src.dmc_base import (
    ARQUIVO_GANHO_PADRAO,
    SINTONIA_PADRAO,
    FalhaControle,
    MatrizesDMC,
    PreditorDMC,
    ResultadoDMC,
    SintoniaDMC,
    Vetor,
)
from src.planta import MODELO_PADRAO, Escalas, LimitesFisicos, ModeloNominal


class ControladorDMCIrrestrito:
    """Controlador preditivo DMC sem restrições apoiado no ganho offline ``K_dmc``."""

    minimo_amostras: int = 2

    def __init__(
        self,
        modelo: ModeloNominal = MODELO_PADRAO,
        sintonia: SintoniaDMC = SINTONIA_PADRAO,
        *,
        matrizes: MatrizesDMC | None = None,
        arquivo_cache: Path | None = ARQUIVO_GANHO_PADRAO,
    ) -> None:
        self.modelo = modelo
        self.sintonia = sintonia
        self.preditor = PreditorDMC(
            modelo, sintonia, matrizes=matrizes, arquivo_cache=arquivo_cache
        )
        self.dinamica: Vetor = self.preditor.dinamica
        self.ganho_completo: Vetor = self.preditor.ganho_completo
        self.ganho_primeiro_passo: Vetor = self.preditor.ganho_primeiro_passo
        self.npassos = sintonia.horizonte_predicao
        self.nmovimentos = sintonia.horizonte_controle

    def calcular(
        self,
        pv_ma: float,
        u_confirmado_v: float,
        historico_du_v: Sequence[float],
        sp_ma: float,
        *,
        escalas: Escalas | None = None,
        limites: LimitesFisicos | None = None,
    ) -> ResultadoDMC:
        """Aplica o ganho pré-calculado ``K_dmc`` sobre o erro futuro ``(w - f)``."""
        del escalas, limites
        self.preditor.validar_dados_ciclo(pv_ma, u_confirmado_v, historico_du_v, sp_ma)

        livre_ma = self.preditor.resposta_livre(pv_ma, historico_du_v)
        referencia_ma = self.preditor.trajetoria_referencia(pv_ma, sp_ma)
        erro_futuro_ma = referencia_ma - livre_ma

        movimentos_v = self.ganho_completo @ erro_futuro_ma
        u_pedido_v = u_confirmado_v + float(movimentos_v[0])
        previsao_ma = livre_ma + self.dinamica @ movimentos_v

        if not isfinite(u_pedido_v) or not np.all(np.isfinite(previsao_ma)):
            raise FalhaControle("resultado_invalido", "Ação ou previsão não finita.")

        return ResultadoDMC(
            u_pedido_v=u_pedido_v,
            status="linear",
            folga_ma=None,
            faixa_v=None,
            movimentos_v=tuple(map(float, movimentos_v)),
            previsao_ma=tuple(map(float, previsao_ma)),
        )


def criar(
    modelo: ModeloNominal = MODELO_PADRAO,
    sintonia: SintoniaDMC = SINTONIA_PADRAO,
    *,
    arquivo_cache: Path | None = ARQUIVO_GANHO_PADRAO,
) -> ControladorDMCIrrestrito:
    """Cria uma instância de ``ControladorDMCIrrestrito``."""
    return ControladorDMCIrrestrito(
        modelo=modelo, sintonia=sintonia, arquivo_cache=arquivo_cache
    )
