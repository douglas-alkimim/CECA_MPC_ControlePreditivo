"""Inicializa o painel de nível na interface local."""

import uvicorn

from src.web.api import criar_app

if __name__ == "__main__":
    uvicorn.run(criar_app(), host="127.0.0.1", port=10000, workers=1)
