"""Controlador DMC Restrito enxuto com restrição suave (folga ξ >= 0) via SciPy SLSQP.

Resolve diretamente o problema de Programação Quadrática (QP) convexa:
    min_{Δu, ξ}  sum Q*(ŷ - w)² + sum R*Δu² + ρ*(ξ + ξ²)
    sujeito a:
        Δu_min <= Δu(k+i) <= Δu_max                     (bounds nativos rígidos)
        u_min  <= u(k-1) + sum Δu(k+m) <= u_max         (restrição linear rígida)
        y_min - ξ <= f + G*Δu <= y_max + ξ,   ξ >= 0    (restrição suave / soft)
"""

from collections.abc import Sequence
from math import isfinite
from pathlib import Path
from typing import Self

import numpy as np
from pydantic import BaseModel, ConfigDict, PositiveFloat, model_validator
from scipy.optimize import LinearConstraint, minimize

from src.dmc_base import (
    ARQUIVO_GANHO_PADRAO,
    SINTONIA_PADRAO,
    FalhaControle,
    MatrizesDMC,
    PreditorDMC,
    ResultadoDMC,
    SintoniaDMC,
    Vetor,
)
from src.planta import (
    MODELO_PADRAO,
    Escalas,
    LimitesFisicos,
    ModeloNominal,
    faixa_codigos_pwm,
)

# Limites operacionais padrão calibrados na planta física real (loop 4–20 mA)
U_MIN_PADRAO_V: float = 1.0
U_MAX_PADRAO_V: float = 9.0
DU_MIN_PADRAO_V: float = -0.5
DU_MAX_PADRAO_V: float = 0.5
Y_MIN_PADRAO_MA: float = 9.0
Y_MAX_PADRAO_MA: float = 14.0
PENALIDADE_FOLGA_PADRAO: float = 1000.0


class Faixa(BaseModel):
    """Intervalo operacional ``[minimo, maximo]`` habilitável para uma variável."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    ativo: bool = True
    minimo: float
    maximo: float

    @model_validator(mode="after")
    def validar_ordem(self) -> Self:
        """Exige ``minimo <= maximo``."""
        if self.minimo > self.maximo:
            raise ValueError("O valor mínimo não pode ser maior que o máximo.")
        return self


class FaixaSaidaSoft(Faixa):
    """Restrição suave da corrente prevista ``y`` (mA) com penalidade ``ρ`` sobre ``ξ``."""

    penalidade: PositiveFloat = PENALIDADE_FOLGA_PADRAO


class PerfilRestricoes(BaseModel):
    """Conjunto de restrições operacionais do DMC Restrito."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    u: Faixa = Faixa(minimo=U_MIN_PADRAO_V, maximo=U_MAX_PADRAO_V)
    du: Faixa = Faixa(minimo=DU_MIN_PADRAO_V, maximo=DU_MAX_PADRAO_V)
    y: FaixaSaidaSoft = FaixaSaidaSoft(
        minimo=Y_MIN_PADRAO_MA,
        maximo=Y_MAX_PADRAO_MA,
        penalidade=PENALIDADE_FOLGA_PADRAO,
    )


RESTRICOES_PADRAO = PerfilRestricoes()


class ControladorDMCRestrito:
    """Controlador preditivo DMC Restrito enxuto apoiado em ``scipy.optimize.minimize``."""

    minimo_amostras: int = 2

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
        self.preditor = PreditorDMC(
            modelo, sintonia, matrizes=matrizes, arquivo_cache=arquivo_cache
        )
        self.dinamica: Vetor = self.preditor.dinamica
        self.npassos = sintonia.horizonte_predicao
        self.nmovimentos = sintonia.horizonte_controle
        self._acumulacao: Vetor = np.tril(np.ones((self.nmovimentos, self.nmovimentos)))
        self._hessiana_du: Vetor = self.preditor.hessiana_du

    def calcular(
        self,
        pv_ma: float,
        u_confirmado_v: float,
        historico_du_v: Sequence[float],
        sp_ma: float,
        perfil: PerfilRestricoes = RESTRICOES_PADRAO,
        *,
        escalas: Escalas | None = None,
        limites: LimitesFisicos | None = None,
    ) -> ResultadoDMC:
        """Resolve o QP do DMC Restrito e retorna o comando ótimo e a folga ``ξ``."""
        self.preditor.validar_dados_ciclo(pv_ma, u_confirmado_v, historico_du_v, sp_ma)

        # 1. Verifica viabilidade imediata da interseção rígida [u_min, u_max] e Δu no passo k
        u_piso, u_teto = self._janela_primeiro_comando(u_confirmado_v, perfil, limites)
        if u_piso > u_teto + 1e-9:
            raise FalhaControle(
                "primal_infeasible",
                "Limites rígidos de u e Δu são mutuamente incompatíveis a partir do comando atual.",
            )
        pwm_piso = pwm_teto = None
        if escalas is not None and limites is not None:
            try:
                pwm_piso, pwm_teto = faixa_codigos_pwm(escalas, limites, (u_piso, u_teto))
            except ValueError as exc:
                raise FalhaControle("pwm_inviavel", str(exc)) from exc

        # 2. Monta e resolve o QP convexo diretamente via SciPy SLSQP
        livre_ma = self.preditor.resposta_livre(pv_ma, historico_du_v)
        referencia_ma = self.preditor.trajetoria_referencia(pv_ma, sp_ma)
        custo_linear_du = self.preditor.gradiente_linear_custo(livre_ma, referencia_ma)

        plano = self._resolver_qp_slsqp(
            livre_ma=livre_ma,
            referencia_ma=referencia_ma,
            custo_linear_du=custo_linear_du,
            u_anterior_v=u_confirmado_v,
            perfil=perfil,
        )

        movimentos_v = plano[: self.nmovimentos].copy()
        u_pedido_v = u_confirmado_v + float(movimentos_v[0])
        faixa_v: tuple[float, float] | None = None

        # 3. Quantiza diretamente na faixa inteira de PWM admissível (sem reexecutar o QP)
        if escalas is not None and pwm_piso is not None and pwm_teto is not None:
            codigo = int(
                np.clip(
                    round(u_pedido_v / escalas.comando_nominal_v * 255.0),
                    pwm_piso,
                    pwm_teto,
                )
            )
            tensao_pwm = escalas.pwm_para_v(codigo)
            faixa_v = (tensao_pwm, tensao_pwm)
            movimentos_v[0] = tensao_pwm - u_confirmado_v

        previsao_ma = livre_ma + self.dinamica @ movimentos_v
        if perfil.y.ativo:
            violacao = max(
                0.0,
                float(perfil.y.minimo - previsao_ma.min()),
                float(previsao_ma.max() - perfil.y.maximo),
            )
            folga_solver = float(plano[-1]) if plano.size > self.nmovimentos else 0.0
            folga_ma: float | None = max(0.0, violacao, folga_solver if faixa_v is None else violacao)
        else:
            folga_ma = None

        if not isfinite(u_pedido_v) or not np.all(np.isfinite(previsao_ma)):
            raise FalhaControle("resultado_invalido", "Solução do QP não finita.")

        return ResultadoDMC(
            u_pedido_v=u_pedido_v,
            status="optimal",
            folga_ma=folga_ma,
            faixa_v=faixa_v,
            movimentos_v=tuple(map(float, movimentos_v)),
            previsao_ma=tuple(map(float, previsao_ma)),
        )

    @staticmethod
    def _janela_primeiro_comando(
        u_anterior_v: float,
        perfil: PerfilRestricoes,
        limites: LimitesFisicos | None,
    ) -> tuple[float, float]:
        """Retorna a interseção de tensão admissível para o primeiro passo ``u(k)``."""
        piso = limites.u_min_v if limites is not None else -np.inf
        teto = limites.u_max_v if limites is not None else np.inf
        if perfil.u.ativo:
            piso = max(piso, perfil.u.minimo)
            teto = min(teto, perfil.u.maximo)
        if perfil.du.ativo:
            piso = max(piso, u_anterior_v + perfil.du.minimo)
            teto = min(teto, u_anterior_v + perfil.du.maximo)
        return float(piso), float(teto)

    def _resolver_qp_slsqp(
        self,
        *,
        livre_ma: Vetor,
        referencia_ma: Vetor,
        custo_linear_du: Vetor,
        u_anterior_v: float,
        perfil: PerfilRestricoes,
    ) -> Vetor:
        """Resolve o QP convexo de dimensão ``Nu`` (ou ``Nu + 1`` com ``ξ``) no SciPy."""
        usar_folga = perfil.y.ativo
        n_var = self.nmovimentos + int(usar_folga)

        hessiana = np.zeros((n_var, n_var))
        hessiana[: self.nmovimentos, : self.nmovimentos] = self._hessiana_du
        custo_linear = custo_linear_du
        if usar_folga:
            hessiana[-1, -1] = 2.0 * perfil.y.penalidade
            custo_linear = np.append(custo_linear_du, float(perfil.y.penalidade))

        escala = max(1.0, float(np.max(np.abs(hessiana))), float(np.max(np.abs(custo_linear))))
        h_norm = hessiana / escala
        c_norm = custo_linear / escala

        limites_du = (
            (perfil.du.minimo, perfil.du.maximo) if perfil.du.ativo else (None, None)
        )
        bounds = [limites_du] * self.nmovimentos + ([(0.0, None)] if usar_folga else [])

        restricoes: list[LinearConstraint] = []
        if perfil.u.ativo:
            mat_u = (
                np.column_stack((self._acumulacao, np.zeros(self.nmovimentos)))
                if usar_folga
                else self._acumulacao
            )
            restricoes.append(
                LinearConstraint(
                    mat_u,
                    perfil.u.minimo - u_anterior_v,
                    perfil.u.maximo - u_anterior_v,
                )
            )
        if usar_folga:
            col_xi = np.full(2 * self.npassos, -1.0)
            mat_y = np.column_stack((np.vstack((self.dinamica, -self.dinamica)), col_xi))
            teto_y = np.concatenate((perfil.y.maximo - livre_ma, livre_ma - perfil.y.minimo))
            restricoes.append(LinearConstraint(mat_y, -np.inf, teto_y))

        # Ponto inicial aquecido a partir do ganho pré-calculado K_dmc
        du0 = self.preditor.ganho_completo @ (referencia_ma - livre_ma)
        if perfil.du.ativo:
            du0 = np.clip(du0, perfil.du.minimo, perfil.du.maximo)
        if usar_folga:
            y0 = livre_ma + self.dinamica @ du0
            xi0 = max(0.0, float(perfil.y.minimo - y0.min()), float(y0.max() - perfil.y.maximo))
            x0 = np.append(du0, xi0)
        else:
            x0 = du0

        sol = minimize(
            lambda x: float(x @ (0.5 * h_norm @ x + c_norm)),
            x0,
            jac=lambda x: h_norm @ x + c_norm,
            bounds=bounds,
            constraints=restricoes,
            method="SLSQP",
            options={"ftol": 1e-12, "maxiter": 100},
        )
        if not sol.success:
            raise FalhaControle(
                "primal_infeasible",
                "Não existe sequência viável para os limites rígidos configurados.",
            )
        # Confirma viabilidade primal em u (caso extremo de horizonte multi-passo inviável)
        if perfil.u.ativo:
            u_acum = u_anterior_v + self._acumulacao @ sol.x[: self.nmovimentos]
            if np.any(u_acum < perfil.u.minimo - 1e-5) or np.any(u_acum > perfil.u.maximo + 1e-5):
                raise FalhaControle("primal_infeasible", "Limites de u violados no horizonte.")
        return sol.x


def criar(
    modelo: ModeloNominal = MODELO_PADRAO,
    sintonia: SintoniaDMC = SINTONIA_PADRAO,
    *,
    arquivo_cache: Path | None = ARQUIVO_GANHO_PADRAO,
) -> ControladorDMCRestrito:
    """Cria uma instância de ``ControladorDMCRestrito``."""
    return ControladorDMCRestrito(
        modelo=modelo, sintonia=sintonia, arquivo_cache=arquivo_cache
    )
