"""Base matemática do DMC e persistência pré-calculada do ganho na pasta ``dmc/``.

No algoritmo DMC para modelos lineares invariantes no tempo, a Matriz Dinâmica ``G``,
a Hessiana ``H_du`` e o ganho analítico ``K_dmc = (G^T Q G + R I)^(-1) G^T Q`` dependem
exclusivamente dos parâmetros da planta (``K``, ``tau``, ``Ts``) e da sintonia
(``N``, ``Nu``, ``Q``, ``R``).

Por isso, na subida do servidor (``garantir_ganho_dmc`` / ``PreditorDMC``):
    - Se ``dmc/ganho_dmc.json`` já existir e corresponder aos parâmetros atuais, ele é
      lido diretamente do disco sem recalcular inversões matriciais;
    - Caso contrário, as matrizes são calculadas e gravadas em ``dmc/ganho_dmc.json``.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Literal, Self

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, model_validator

from src.planta import MODELO_PADRAO, ModeloNominal

Vetor = NDArray[np.float64]

PASTA_DMC_PADRAO: Path = Path(__file__).resolve().parents[1] / "dmc"
ARQUIVO_GANHO_PADRAO: Path = PASTA_DMC_PADRAO / "ganho_dmc.json"

# Parâmetros de sintonia originais usados na planta física real
HORIZONTE_PREDICAO_PADRAO: int = 40
HORIZONTE_CONTROLE_PADRAO: int = 3
PESO_ERRO_PADRAO: float = 1.0
PESO_MOVIMENTO_PADRAO: float = 1.0
ALPHA_REFERENCIA_PADRAO: float = 0.6


class SintoniaDMC(BaseModel):
    """Parâmetros de projeto e sintonia do controlador preditivo DMC.

    Attributes:
        horizonte_predicao: Horizonte de predição N em amostras (padrão: 40).
        horizonte_controle: Horizonte de controle Nu em movimentos (padrão: 3).
        peso_erro: Peso quadrático Q sobre ``(ŷ - w)²`` (padrão: 1,0).
        peso_movimento: Peso quadrático R sobre ``Δu²`` (padrão: 1,0).
        alpha: Fator ``[0, 1)`` do filtro exponencial da referência ``w`` (padrão: 0,6).
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    horizonte_predicao: int = Field(default=HORIZONTE_PREDICAO_PADRAO, ge=1, le=200)
    horizonte_controle: int = Field(default=HORIZONTE_CONTROLE_PADRAO, ge=1, le=50)
    peso_erro: PositiveFloat = Field(default=PESO_ERRO_PADRAO)
    peso_movimento: PositiveFloat = Field(default=PESO_MOVIMENTO_PADRAO)
    alpha: float = Field(default=ALPHA_REFERENCIA_PADRAO, ge=0.0, lt=1.0)

    @model_validator(mode="after")
    def validar_horizontes(self) -> Self:
        """Exige ``Nu <= N``."""
        if self.horizonte_controle > self.horizonte_predicao:
            raise ValueError(
                "O horizonte de controle (Nu) não pode ser maior que o horizonte de predição (N)."
            )
        return self


SINTONIA_PADRAO = SintoniaDMC()


class FalhaControle(RuntimeError):
    """Exceção levantada quando não é possível determinar uma ação válida de controle."""

    def __init__(self, status: str, mensagem: str) -> None:
        super().__init__(mensagem)
        self.status = status


@dataclass(frozen=True)
class ResultadoDMC:
    """Resultado completo calculado pelo controlador DMC no ciclo atual."""

    u_pedido_v: float
    status: str
    folga_ma: float | None
    faixa_v: tuple[float, float] | None
    movimentos_v: tuple[float, ...]
    previsao_ma: tuple[float, ...]


@dataclass(frozen=True)
class MatrizesDMC:
    """Matrizes invariantes do DMC carregadas de ``dmc/ganho_dmc.json`` ou calculadas.

    Attributes:
        dinamica: Matriz Dinâmica ``G`` de dimensão ``(N, Nu)``.
        ganho_completo: Matriz ``K_dmc = (G^T Q G + R I)^(-1) G^T Q`` de dimensão ``(Nu, N)``.
        ganho_primeiro_passo: Primeira linha ``k_dmc`` (``1 x N``) do horizonte móvel.
        hessiana_du: Matriz ``H_du = 2 * (Q G^T G + R I)`` de dimensão ``(Nu, Nu)``.
        origem: ``"carregado"`` quando lido de ``dmc/ganho_dmc.json``, ou ``"calculado"``.
    """

    dinamica: Vetor
    ganho_completo: Vetor
    ganho_primeiro_passo: Vetor
    hessiana_du: Vetor
    origem: Literal["carregado", "calculado"]


def resposta_degrau(modelo: ModeloNominal, passos: NDArray[np.int64]) -> Vetor:
    """Calcula os coeficientes ``s(j) = K * (1 - exp(-j * Ts / tau))`` em mA/V."""
    return modelo.ganho * -np.expm1(-passos * modelo.ts_s / modelo.tau_s)


def garantir_ganho_dmc(
    modelo: ModeloNominal = MODELO_PADRAO,
    sintonia: SintoniaDMC = SINTONIA_PADRAO,
    arquivo_cache: Path | None = ARQUIVO_GANHO_PADRAO,
) -> MatrizesDMC:
    """Verifica se ``dmc/ganho_dmc.json`` existe e é compatível; senão, calcula e salva.

    Args:
        modelo: Parâmetros físicos da planta nominal.
        sintonia: Parâmetros de sintonia do DMC.
        arquivo_cache: Caminho do arquivo JSON na pasta ``dmc/`` (``None`` desativa disco).

    Returns:
        ``MatrizesDMC`` prontas para uso imediato pelos controladores irrestrito e restrito.
    """
    assinatura_modelo = modelo.model_dump()
    assinatura_sintonia = sintonia.model_dump()
    n = sintonia.horizonte_predicao
    nu = sintonia.horizonte_controle

    if arquivo_cache is not None and arquivo_cache.is_file():
        try:
            bruto = json.loads(arquivo_cache.read_text(encoding="utf-8"))
            if (
                bruto.get("modelo") == assinatura_modelo
                and bruto.get("sintonia") == assinatura_sintonia
            ):
                dinamica = np.asarray(bruto["matriz_dinamica_g"], dtype=np.float64)
                ganho_completo = np.asarray(bruto["ganho_completo_k"], dtype=np.float64)
                ganho_passo = np.asarray(bruto["ganho_primeiro_passo_k0"], dtype=np.float64)
                hessiana_du = np.asarray(bruto["hessiana_du"], dtype=np.float64)
                if (
                    dinamica.shape == (n, nu)
                    and ganho_completo.shape == (nu, n)
                    and ganho_passo.shape == (n,)
                    and hessiana_du.shape == (nu, nu)
                ):
                    return MatrizesDMC(
                        dinamica=dinamica,
                        ganho_completo=ganho_completo,
                        ganho_primeiro_passo=ganho_passo,
                        hessiana_du=hessiana_du,
                        origem="carregado",
                    )
        except (OSError, ValueError, KeyError, TypeError):
            pass

    # Calcula do zero G, H_du e K_dmc = (G^T Q G + R I)^(-1) G^T Q
    passos = np.arange(1, n + 1)
    atrasos = passos[:, None] - np.arange(nu)
    dinamica = resposta_degrau(modelo, np.maximum(0, atrasos))

    identidade = np.eye(nu)
    matriz_normal = (
        sintonia.peso_erro * (dinamica.T @ dinamica)
        + sintonia.peso_movimento * identidade
    )
    hessiana_du = 2.0 * matriz_normal
    ganho_completo = np.linalg.solve(matriz_normal, sintonia.peso_erro * dinamica.T)
    ganho_passo = ganho_completo[0].copy()

    if arquivo_cache is not None:
        try:
            arquivo_cache.parent.mkdir(parents=True, exist_ok=True)
            conteudo = {
                "descricao": "Ganho e matrizes invariantes pré-calculados do controlador DMC",
                "modelo": assinatura_modelo,
                "sintonia": assinatura_sintonia,
                "ganho_primeiro_passo_k0": ganho_passo.tolist(),
                "ganho_completo_k": ganho_completo.tolist(),
                "hessiana_du": hessiana_du.tolist(),
                "matriz_dinamica_g": dinamica.tolist(),
            }
            temp = arquivo_cache.with_suffix(".tmp")
            temp.write_text(
                json.dumps(conteudo, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temp.replace(arquivo_cache)
        except OSError:
            pass

    return MatrizesDMC(
        dinamica=dinamica,
        ganho_completo=ganho_completo,
        ganho_primeiro_passo=ganho_passo,
        hessiana_du=hessiana_du,
        origem="calculado",
    )


class PreditorDMC:
    """Preditor por resposta ao degrau apoiado nas matrizes pré-calculadas em ``dmc/``."""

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
        self.npassos = sintonia.horizonte_predicao
        self.nmovimentos = sintonia.horizonte_controle
        self.passos = np.arange(1, self.npassos + 1)

        carregadas = matrizes or garantir_ganho_dmc(modelo, sintonia, arquivo_cache)
        self.matrizes = carregadas
        self.dinamica: Vetor = carregadas.dinamica
        self.ganho_completo: Vetor = carregadas.ganho_completo
        self.ganho_primeiro_passo: Vetor = carregadas.ganho_primeiro_passo
        self.hessiana_du: Vetor = carregadas.hessiana_du
        self._pesos_suavizacao: Vetor = sintonia.alpha ** self.passos

    def validar_dados_ciclo(
        self,
        pv_ma: float,
        u_confirmado_v: float,
        historico_du_v: Sequence[float],
        sp_ma: float,
    ) -> None:
        """Verifica se todas as entradas do ciclo de controle são finitas."""
        if not all(isfinite(v) for v in (pv_ma, u_confirmado_v, sp_ma)) or not np.all(
            np.isfinite(historico_du_v)
        ):
            raise FalhaControle(
                "dados_invalidos",
                "Medição, comando anterior, Setpoint ou histórico contém valor não finito.",
            )

    def resposta_livre(self, pv_ma: float, historico_du_v: Sequence[float]) -> Vetor:
        """Calcula ``f(k+j|k) = y(k) + sum_{i=1}^{M} [s(i+j) - s(i)] * Δu(k-i)``."""
        if len(historico_du_v) == 0:
            return np.full(self.npassos, pv_ma, dtype=np.float64)
        idades = np.arange(1, len(historico_du_v) + 1)
        futuro = resposta_degrau(self.modelo, idades + self.passos[:, None])
        agora = resposta_degrau(self.modelo, idades)
        return pv_ma + (futuro - agora) @ np.asarray(historico_du_v, dtype=np.float64)

    def trajetoria_referencia(self, pv_ma: float, sp_ma: float) -> Vetor:
        """Calcula a trajetória suavizada ``w(k+j) = SP + alpha^j * (y(k) - SP)``."""
        return sp_ma + self._pesos_suavizacao * (pv_ma - sp_ma)

    def gradiente_linear_custo(self, livre_ma: Vetor, referencia_ma: Vetor) -> Vetor:
        """Calcula ``c = 2 * Q * G^T * (f - w)`` para o problema quadrático restrito."""
        return 2.0 * self.sintonia.peso_erro * (self.dinamica.T @ (livre_ma - referencia_ma))
