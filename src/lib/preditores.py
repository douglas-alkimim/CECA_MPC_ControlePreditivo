"""Preditores DMC e CARIMA para a planta nominal de nível."""

from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray

from src.lib.modelo import ModeloNominal

Vetor = NDArray[np.float64]


def resposta_degrau(modelo: ModeloNominal, passos: NDArray[np.int64]) -> Vetor:
    """Retorna s(j) em mA/V para um degrau unitário com s(0) = 0."""
    return modelo.ganho * -np.expm1(-passos * modelo.ts_s / modelo.tau_s)


class PreditorDMC:
    """Preditor por resposta ao degrau.

    Args:
        modelo: Planta nominal.
        npassos: Horizonte de previsão em amostras.
        nmovimentos: Horizonte de controle em amostras.
    """

    def __init__(self, modelo: ModeloNominal, npassos: int, nmovimentos: int) -> None:
        self.modelo = modelo
        self.passos = np.arange(1, npassos + 1)
        # Linha 0 prevê y(k+1) e coluna 0 representa Δu(k).
        atrasos = self.passos[:, None] - np.arange(nmovimentos)
        self.dinamica = resposta_degrau(modelo, np.maximum(0, atrasos))

    def livre(
        self, pv_ma: float, pv_anterior_ma: float, historico_du_v: Sequence[float]
    ) -> Vetor:
        """Prevê a PV em mA com os movimentos futuros zerados.

        Args:
            pv_ma: Medição atual y(k) em mA.
            pv_anterior_ma: Medição y(k−1) em mA, usada somente no CARIMA.
            historico_du_v: Δu(k−1), Δu(k−2), … em V por amostra.
        """
        # O primeiro movimento já contribuiu com s(1) em y(k). Em y(k+h)
        # ele contribui com s(1+h). Portanto o índice Python 0 usa j=1.
        idades = np.arange(1, len(historico_du_v) + 1)
        futuro = resposta_degrau(self.modelo, idades + self.passos[:, None])
        agora = resposta_degrau(self.modelo, idades)
        return pv_ma + (futuro - agora) @ historico_du_v


class PreditorCARIMA:
    """Preditor GPC CARIMA com C = 1 e B = [b].

    Args:
        modelo: Planta nominal.
        npassos: Horizonte de previsão em amostras.
        nmovimentos: Horizonte de controle em amostras.
    """

    def __init__(self, modelo: ModeloNominal, npassos: int, nmovimentos: int) -> None:
        self.a = modelo.a
        self.b = np.array([modelo.b])  # A recorrência já usa o atraso unitário.
        self.passos = np.arange(1, npassos + 1)
        self.dinamica = np.zeros((npassos, nmovimentos))
        ganho = np.zeros(nmovimentos)
        for indice in range(npassos):
            # Δy(k+h) = a Δy(k+h−1) + b Δu(k+h−1).
            ganho = self.a * ganho
            if indice < nmovimentos:
                ganho[indice] += self.b[0]
            anterior = self.dinamica[indice - 1] if indice else 0
            self.dinamica[indice] = anterior + ganho

    def livre(
        self, pv_ma: float, pv_anterior_ma: float, historico_du_v: Sequence[float]
    ) -> Vetor:
        """Prevê a PV em mA com os movimentos futuros zerados.

        Args:
            pv_ma: Medição atual y(k) em mA.
            pv_anterior_ma: Medição y(k−1) em mA.
            historico_du_v: Δu(k−1), Δu(k−2), … em V por amostra. B=[b]
                deixa o efeito dessa sequência incorporado nas duas medições.
        """
        incrementos = self.a**self.passos * (pv_ma - pv_anterior_ma)
        return pv_ma + np.cumsum(incrementos)
