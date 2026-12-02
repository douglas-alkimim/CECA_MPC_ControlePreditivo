"""Entrada para DMC irrestrito."""

from src.lib.modelo import ModeloNominal
from src.lib.otimizacao import Controlador
from src.lib.preditores import PreditorDMC


def criar(modelo: ModeloNominal) -> Controlador:
    """Cria DMC com solução linear e sem restrições no otimizador."""
    return Controlador(PreditorDMC(modelo, 40, 3), restrito=False)
