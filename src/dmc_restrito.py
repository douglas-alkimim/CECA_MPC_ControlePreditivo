"""Entrada para DMC restrito."""

from src.lib.modelo import ModeloNominal
from src.lib.otimizacao import Controlador
from src.lib.preditores import PreditorDMC


def criar(modelo: ModeloNominal) -> Controlador:
    """Cria DMC com programação quadrática para as categorias ativas."""
    return Controlador(PreditorDMC(modelo, 40, 3), restrito=True)
