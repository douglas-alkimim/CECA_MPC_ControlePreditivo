"""Entrada para GPC restrito."""

from src.lib.modelo import ModeloNominal
from src.lib.otimizacao import Controlador
from src.lib.preditores import PreditorCARIMA


def criar(modelo: ModeloNominal) -> Controlador:
    """Cria GPC CARIMA com programação quadrática para as categorias ativas."""
    return Controlador(PreditorCARIMA(modelo, 40, 3), restrito=True)
