"""Ponto de entrada do painel DMC: verifica/gera ``dmc/ganho_dmc.json`` e sobe o servidor."""

import os

import uvicorn

from src.dmc_base import ARQUIVO_GANHO_PADRAO, garantir_ganho_dmc
from src.frontend.api import criar_app


def iniciar_servidor() -> None:
    """Garante o arquivo de ganho pré-calculado em ``dmc/`` e inicia o Uvicorn."""
    matrizes = garantir_ganho_dmc(arquivo_cache=ARQUIVO_GANHO_PADRAO)
    acao = "carregado de" if matrizes.origem == "carregado" else "calculado e salvo em"
    print(f"[DMC] Ganho pré-calculado {acao}: {ARQUIVO_GANHO_PADRAO}")

    host = os.environ.get("NIVEL_HOST", "127.0.0.1")
    porta = int(os.environ.get("NIVEL_PORTA", "10000"))
    uvicorn.run(criar_app(), host=host, port=porta, workers=1)


if __name__ == "__main__":
    iniciar_servidor()
