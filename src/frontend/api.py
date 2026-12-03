"""Servidor HTTP FastAPI e stream SSE do painel supervisório DMC."""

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

from src.dmc_base import SintoniaDMC
from src.dmc_restrito import PerfilRestricoes
from src.execucao import ErroOperacao, LacoControle, TipoControladorDMC
from src.planta import Escalas, ModeloNominal, listar_portas

PASTA_FRONTEND = Path(__file__).resolve().parent
ORIGENS_LOCAIS = {"127.0.0.1", "localhost"}


class DadosRequisicao(BaseModel):
    """Base de validação estrita dos comandos recebidos do painel."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ConexaoPayload(DadosRequisicao):
    """Origem de dados (simulação ou Arduino) e porta COM opcional."""

    origem: Literal["simulacao", "arduino"]
    porta: Annotated[str, Field(max_length=40)] | None = None


class ModoPayload(DadosRequisicao):
    """Abertura ou fechamento da malha de controle."""

    modo: Literal["aberta", "fechada"]
    controlador: TipoControladorDMC | None = None


class ControladorPayload(DadosRequisicao):
    """Seleção entre DMC Irrestrito e DMC Restrito em malha aberta."""

    controlador: TipoControladorDMC


class ComandoManualPayload(DadosRequisicao):
    """Comando manual de tensão nominal (0 a 10 V)."""

    u_v: Annotated[float, Field(ge=0.0, le=10.0)]


class SetpointPayload(DadosRequisicao):
    """Referência de corrente dentro do loop industrial de 4 a 20 mA."""

    sp_ma: float


class ParametrosDMCPayload(DadosRequisicao):
    """Dados físicos da planta e parâmetros de sintonia do DMC."""

    modelo: ModeloNominal
    sintonia: SintoniaDMC


def criar_app(
    laco: LacoControle | None = None,
    portas: Callable[[], list[dict[str, str]]] | None = None,
) -> FastAPI:
    """Cria a aplicação FastAPI vinculada ao laço único de controle."""
    if laco is None:
        escalas = Escalas(
            adc_ref_v=float(os.environ.get("NIVEL_ADC_REF_V", "5")),
            resistor_ohm=float(os.environ.get("NIVEL_RESISTOR_OHM", "220")),
        )
        laco = LacoControle(
            PASTA_FRONTEND.parents[1] / "logs",
            escalas=escalas,
            contingencia=os.environ.get("NIVEL_CONTINGENCIA", "seguro"),
        )
    enumerar_portas = portas if portas is not None else listar_portas

    @asynccontextmanager
    async def ciclo_de_vida(_app: FastAPI):
        laco.iniciar()
        try:
            yield
        finally:
            await asyncio.to_thread(laco.encerrar)

    app = FastAPI(
        title="Painel de Controle Preditivo DMC — Planta de Nível",
        lifespan=ciclo_de_vida,
        docs_url=None,
        redoc_url=None,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(ORIGENS_LOCAIS))
    app.mount("/static", StaticFiles(directory=PASTA_FRONTEND), name="static")

    @app.middleware("http")
    async def aceitar_apenas_origem_local(request: Request, call_next):
        if request.method == "POST" and (origem := request.headers.get("origin")) is not None:
            try:
                url = urlsplit(origem)
                mesma_origem = url.scheme == "http" and url.netloc == request.url.netloc
            except ValueError:
                mesma_origem = False
            if not mesma_origem:
                return JSONResponse(
                    {"detail": "Comandos só são aceitos a partir do painel local."},
                    status_code=403,
                )
        return await call_next(request)

    async def encaminhar(operacao: str, **dados) -> dict:
        try:
            return await asyncio.wrap_future(laco.solicitar(operacao, **dados))
        except ErroOperacao as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.get("/", include_in_schema=False)
    def pagina_inicial() -> FileResponse:
        return FileResponse(PASTA_FRONTEND / "index.html")

    @app.get("/api/estado")
    def obter_estado() -> dict:
        return laco.estado()[1]

    @app.get("/api/eventos")
    async def stream_eventos(request: Request) -> StreamingResponse:
        async def gerador():
            revisao_ant = None
            while not await request.is_disconnected():
                revisao, atual = laco.estado()
                if revisao != revisao_ant:
                    revisao_ant = revisao
                    pacote = json.dumps(atual, ensure_ascii=False, allow_nan=False)
                    yield f"id: {revisao}\ndata: {pacote}\n\n"
                await asyncio.sleep(0.2)

        return StreamingResponse(
            gerador(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/portas")
    def listar_portas_com() -> dict:
        try:
            return {
                "portas": enumerar_portas(),
                "em_container": Path("/.dockerenv").exists(),
            }
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"Falha ao listar portas COM: {exc}") from exc

    @app.post("/api/conectar")
    async def conectar(payload: ConexaoPayload) -> dict:
        return await encaminhar("conectar", **payload.model_dump())

    @app.post("/api/desconectar")
    async def desconectar() -> dict:
        return await encaminhar("desconectar")

    @app.post("/api/parar")
    async def parar() -> dict:
        return await encaminhar("parar")

    @app.post("/api/modo")
    async def alterar_modo(payload: ModoPayload) -> dict:
        return await encaminhar("modo", **payload.model_dump())

    @app.post("/api/controlador")
    async def selecionar_controlador(payload: ControladorPayload) -> dict:
        return await encaminhar("controlador", **payload.model_dump())

    @app.post("/api/comando")
    async def aplicar_comando_manual(payload: ComandoManualPayload) -> dict:
        return await encaminhar("comando", **payload.model_dump())

    @app.post("/api/setpoint")
    async def aplicar_setpoint(payload: SetpointPayload) -> dict:
        i_min = laco.escalas.corrente_min_ma
        i_max = laco.escalas.corrente_max_ma
        if not (i_min <= payload.sp_ma <= i_max):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"O Setpoint deve estar dentro da faixa do sensor de {i_min:.2f} a {i_max:.2f} mA "
                    f"({laco.escalas.tensao_min_a0_v:.3f} a {laco.escalas.tensao_max_a0_v:.3f} V em {laco.escalas.resistor_ohm:.0f} Ω)."
                ),
            )
        return await encaminhar("setpoint", **payload.model_dump())

    @app.post("/api/restricoes")
    async def salvar_restricoes(payload: PerfilRestricoes) -> dict:
        return await encaminhar("restricoes", restricoes=payload)

    @app.post("/api/parametros-dmc")
    async def salvar_parametros_dmc(payload: ParametrosDMCPayload) -> dict:
        return await encaminhar("parametros_dmc", modelo=payload.modelo, sintonia=payload.sintonia)

    @app.get("/api/sessao/{arquivo}")
    def baixar_arquivo_sessao(
        arquivo: Literal["telemetria.csv", "eventos.jsonl", "config.json"],
    ) -> FileResponse:
        _, est = laco.estado()
        pasta = est.get("pasta_sessao")
        if not pasta:
            raise HTTPException(status_code=404, detail="Nenhuma sessão ativa.")
        caminho = Path(pasta) / arquivo
        if not caminho.is_file():
            raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
        return FileResponse(caminho, filename=f"{est['execucao_id']}_{arquivo}")

    return app
