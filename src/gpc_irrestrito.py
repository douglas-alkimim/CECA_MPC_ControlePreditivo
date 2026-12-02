"""Entrada para GPC irrestrito."""

from src.lib.modelo import ModeloNominal
from src.lib.otimizacao import Controlador
from src.lib.preditores import PreditorCARIMA


def criar(modelo: ModeloNominal) -> Controlador:
    """Cria GPC CARIMA com solução linear e sem restrições no otimizador."""
    return Controlador(PreditorCARIMA(modelo, 40, 3), restrito=False)
