"""Rotas HTTP e fluxo de atualização do painel local."""

import asyncio
import json
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.lib.comunicacao import listar_portas
from src.lib.execucao import ErroOperacao, LacoControle
from src.lib.modelo import Escalas
from src.lib.otimizacao import PerfilRestricoes

ARQUIVOS_WEB = Path(__file__).resolve().parent
ORIGENS_LOCAIS = {"127.0.0.1", "localhost"}


class DadosOperacao(BaseModel):
    """Validação comum aos comandos recebidos do painel."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Conexao(DadosOperacao):
    """Origem explicitamente selecionada e sua porta, quando aplicável."""

    origem: Literal["simulacao", "arduino"]
    porta: Annotated[str, Field(max_length=40)] | None = None


class Modo(DadosOperacao):
    """Modo solicitado e controlador associado à malha fechada."""

    modo: Literal["aberta", "fechada"]
    controlador: Literal["dmc_irrestrito", "dmc_restrito", "gpc_irrestrito", "gpc_restrito"] | None = None


class Comando(DadosOperacao):
    """Comando manual em volts nominais de 0 a 10 V."""

    u_v: Annotated[float, Field(ge=0, le=10)]


class Setpoint(DadosOperacao):
    """Referência de corrente em mA."""

    sp_ma: Annotated[float, Field(ge=0)]


def criar_app(laco: LacoControle | None = None, portas: Callable | None = None) -> FastAPI:
    """Cria o servidor e vincula as rotas ao mesmo laço de controle.

    Args:
        laco: Laço opcional com transportes ou disparo injetados para testes.
        portas: Função opcional de enumeração COM para testes.

    Returns:
        Aplicação ASGI servida na interface local.
    """
    if laco is None:
        escalas = Escalas(
            adc_ref_v=float(os.environ.get("NIVEL_ADC_REF_V", "5")),
            resistor_ohm=float(os.environ.get("NIVEL_RESISTOR_OHM", "220")),
        )
        laco = LacoControle(
            ARQUIVOS_WEB.parents[1] / "logs", escalas=escalas,
            contingencia=os.environ.get("NIVEL_CONTINGENCIA", "seguro"),
        )
    enumerar = portas if portas is not None else listar_portas

    @asynccontextmanager
    async def ciclo_de_vida(_app):
        laco.iniciar()
        try:
            yield
        finally:
            await asyncio.to_thread(laco.encerrar)

    app = FastAPI(title="Painel de nível", lifespan=ciclo_de_vida, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(ORIGENS_LOCAIS))
    app.mount("/static", StaticFiles(directory=ARQUIVOS_WEB), name="static")

    @app.middleware("http")
    async def aceitar_apenas_origem_local(request, call_next):
        if request.method == "POST" and (origem := request.headers.get("origin")) is not None:
            try:
                url = urlsplit(origem)
                mesma_origem = url.scheme == "http" and url.netloc == request.url.netloc
            except ValueError:
                mesma_origem = False
            if not mesma_origem:
                return JSONResponse({"detail": "Controle disponível somente no painel local."}, status_code=403)
        return await call_next(request)

    async def solicitar(operacao, **dados):
        try:
            return await asyncio.wrap_future(laco.solicitar(operacao, **dados))
        except ErroOperacao as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @app.get("/", include_in_schema=False)
    def painel():
        return FileResponse(ARQUIVOS_WEB / "index.html")

    @app.get("/api/estado")
    def estado():
        return laco.estado()[1]

    @app.get("/api/eventos")
    async def eventos(request: Request):
        async def fluxo():
            anterior = None
            while not await request.is_disconnected():
                revisao, atual = laco.estado()
                if revisao != anterior:
                    anterior = revisao
                    yield f"id: {revisao}\ndata: {json.dumps(atual, ensure_ascii=False, allow_nan=False)}\n\n"
                await asyncio.sleep(0.2)

        return StreamingResponse(fluxo(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.get("/api/portas")
    def atualizar_portas():
        try:
            return {"portas": enumerar()}
        except OSError as exc:
            raise HTTPException(503, f"Não foi possível listar as portas COM: {exc}") from exc

    @app.post("/api/conectar")
    async def conectar(payload: Conexao):
        return await solicitar("conectar", **payload.model_dump())

    @app.post("/api/desconectar")
    async def desconectar():
        return await solicitar("desconectar")

    @app.post("/api/parar")
    async def parar():
        return await solicitar("parar")

    @app.post("/api/modo")
    async def modo(payload: Modo):
        return await solicitar("modo", **payload.model_dump())

    @app.post("/api/comando")
    async def comando(payload: Comando):
        return await solicitar("comando", **payload.model_dump())

    @app.post("/api/setpoint")
    async def setpoint(payload: Setpoint):
        if payload.sp_ma > laco.escalas.adc_para_ma(1023):
            raise HTTPException(422, "Setpoint acima da faixa de medição do ADC.")
        return await solicitar("setpoint", **payload.model_dump())

    @app.post("/api/perfis/{familia}")
    async def perfil(familia: Literal["dmc", "gpc"], payload: PerfilRestricoes):
        return await solicitar("perfil", familia=familia, perfil=payload)

    return app
