"""Otimização dos movimentos e validação da primeira ação representável."""

from collections.abc import Sequence
from dataclasses import dataclass
from math import ceil, floor, isfinite
from typing import Literal, Self

import numpy as np
from pydantic import BaseModel, ConfigDict, PositiveFloat, model_validator
from scipy.optimize import LinearConstraint, OptimizeResult, linprog, minimize

from src.lib.modelo import Escalas, LimitesFisicos, faixa_codigos
from src.lib.preditores import PreditorCARIMA, PreditorDMC, Vetor

_TOLERANCIA = 1e-7
_TOLERANCIA_DUAL = 1e-6


class Faixa(BaseModel):
    """Intervalo de uma categoria, com extremos na unidade correspondente."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    ativo: bool = True
    minimo: float
    maximo: float

    @model_validator(mode="after")
    def validar_ordem(self) -> Self:
        """Exige extremos em ordem crescente ou iguais."""
        if self.minimo > self.maximo:
            raise ValueError("O mínimo não pode ser maior que o máximo.")
        return self


class FaixaSaida(Faixa):
    """Intervalo de corrente prevista, em mA, com folga opcional."""

    tipo: Literal["rigido", "folga"] = "rigido"
    penalidade: PositiveFloat = 1000.0


class PerfilRestricoes(BaseModel):
    """Categorias selecionáveis do QP, com u em V, Δu em V/amostra e y em mA."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)

    u: Faixa = Faixa(minimo=1.0, maximo=9.0)
    du: Faixa = Faixa(minimo=-0.5, maximo=0.5)
    y: FaixaSaida = FaixaSaida(minimo=9.0, maximo=14.0)


class FalhaControle(RuntimeError):
    """Falha que impede a aplicação de uma ação de controle.

    Attributes:
        status: Código estável do problema para rastreabilidade.
    """

    def __init__(self, status: str, mensagem: str) -> None:
        super().__init__(mensagem)
        self.status = status


@dataclass(frozen=True)
class ResultadoControle:
    """Pedido contínuo e plano validado do controlador.

    Attributes:
        u_pedido_v: Primeiro comando do problema contínuo, em V nominais.
        status: Código de conclusão da solução.
        folga: Folga do plano validado em mA, se configurada.
        faixa_v: Faixa para a supervisão, quando um PWM foi validado.
        movimentos_v: Incrementos do plano validado, em V por amostra.
        previsao_ma: Corrente prevista pelo plano, em mA.
    """

    u_pedido_v: float
    status: str
    folga: float | None
    faixa_v: tuple[float, float] | None
    movimentos_v: tuple[float, ...]
    previsao_ma: tuple[float, ...]


@dataclass(frozen=True)
class _ProblemaQP:
    hessiana: Vetor
    custo_linear: Vetor
    g: Vetor
    h: Vetor

    def viavel(self, x: Vetor) -> bool:
        return bool(
            np.all(np.isfinite(x)) and np.all(self.g @ x <= self.h + _TOLERANCIA)
        )


class Controlador:
    """Política comum aos preditores DMC e GPC.

    Args:
        preditor: Preditor com canais de PV em mA e movimentos em V.
        restrito: Indica se as categorias configuradas são usadas no QP.
        peso_erro: Peso positivo do erro de previsão ao quadrado.
        peso_movimento: Peso positivo do incremento ao quadrado.
        alpha: Coeficiente de suavização da referência, entre zero e um.
    """

    minimo_amostras = 2

    def __init__(
        self,
        preditor: PreditorDMC | PreditorCARIMA,
        *,
        restrito: bool,
        peso_erro: float = 1.0,
        peso_movimento: float = 1.0,
        alpha: float = 0.6,
    ) -> None:
        if not all(isfinite(peso) and peso > 0 for peso in (peso_erro, peso_movimento)):
            raise ValueError("Os pesos do controlador devem ser finitos e positivos.")
        if not 0 <= alpha < 1:
            raise ValueError("O coeficiente de suavização deve estar em [0, 1).")
        self.preditor = preditor
        self.restrito = restrito
        self.peso_erro = peso_erro
        self.peso_movimento = peso_movimento
        self.alpha = alpha
        self.dinamica = preditor.dinamica
        self.npassos, self.nmovimentos = self.dinamica.shape
        self._identidade = np.eye(self.nmovimentos)
        self._acumulacao = np.tril(np.ones_like(self._identidade))
        self._hessiana = 2 * (
            peso_erro * (self.dinamica.T @ self.dinamica)
            + peso_movimento * self._identidade
        )
        self._suavizacao = alpha**preditor.passos

    def calcular(
        self,
        pv_ma: float,
        pv_anterior_ma: float,
        u_confirmado_v: float,
        historico_du_v: Sequence[float],
        sp_ma: float,
        perfil: PerfilRestricoes | None = None,
        *,
        escalas: Escalas | None = None,
        limites: LimitesFisicos | None = None,
    ) -> ResultadoControle:
        """Calcula a ação após medir y(k) e antes de aplicar u(k).

        Args:
            pv_ma: PV da amostra atual, em mA.
            pv_anterior_ma: PV da amostra anterior, em mA.
            u_confirmado_v: Comando vigente u(k−1), em V nominais.
            historico_du_v: Movimentos confirmados, começando em Δu(k−1).
            sp_ma: Referência atual em mA.
            perfil: Restrições do controlador restrito.
            escalas: Escalas da porta de atuação para validar o primeiro código.
            limites: Envelope físico para validar o primeiro código.

        Raises:
            FalhaControle: Se não for possível validar uma ação do controlador.
        """
        dados = (pv_ma, pv_anterior_ma, u_confirmado_v, sp_ma)
        if not all(isfinite(valor) for valor in dados) or not np.all(
            np.isfinite(historico_du_v)
        ):
            raise FalhaControle(
                "dados_invalidos", "Medição, referência ou histórico não finito."
            )
        livre = self.preditor.livre(pv_ma, pv_anterior_ma, historico_du_v)
        referencia = sp_ma + self._suavizacao * (pv_ma - sp_ma)
        custo_linear = 2 * self.peso_erro * (self.dinamica.T @ (livre - referencia))
        if not np.all(np.isfinite(livre)) or not np.all(np.isfinite(custo_linear)):
            raise FalhaControle(
                "dados_invalidos", "Previsão ou custo de controle não finito."
            )

        faixa_v = None
        folga = None
        if self.restrito:
            perfil = perfil if perfil is not None else PerfilRestricoes()
            problema = self._montar_qp(livre, custo_linear, u_confirmado_v, perfil)
            plano = _resolver_qp(problema)
            pedido = u_confirmado_v + float(plano[0])
            if escalas is not None and limites is not None:
                plano, valor_pwm = self._validar_pwm(
                    problema,
                    plano,
                    livre,
                    pedido,
                    u_confirmado_v,
                    perfil,
                    escalas,
                    limites,
                )
                faixa_v = (valor_pwm, valor_pwm)
            if plano.size > self.nmovimentos:
                folga = max(0.0, float(plano[-1]))
            status = "optimal"
        else:
            try:
                plano = np.linalg.solve(self._hessiana, -custo_linear)
            except np.linalg.LinAlgError as exc:
                raise FalhaControle(
                    "sistema_linear", "Falha no sistema linear do controlador."
                ) from exc
            pedido = u_confirmado_v + float(plano[0])
            status = "linear"

        movimentos = plano[: self.nmovimentos]
        previsao = livre + self.dinamica @ movimentos
        if not isfinite(pedido) or not np.all(np.isfinite(previsao)):
            raise FalhaControle(
                "resultado_invalido", "Pedido de atuação ou previsão não finito."
            )
        return ResultadoControle(
            pedido,
            status,
            folga,
            faixa_v,
            tuple(map(float, movimentos)),
            tuple(map(float, previsao)),
        )

    def _montar_qp(
        self, livre: Vetor, custo_linear: Vetor, u_v: float, perfil: PerfilRestricoes
    ) -> _ProblemaQP:
        linhas = []
        tetos = []
        folga_ativa = perfil.y.ativo and perfil.y.tipo == "folga"
        hessiana = self._hessiana
        nvariaveis = self.nmovimentos + int(folga_ativa)

        # Gx <= h: pares de linhas para os limites superiores e inferiores.
        # u(k+i) = u(k−1) + a soma de Δu(k) até Δu(k+i), dada por tril(1).
        for faixa, matriz, deslocamento in (
            (perfil.du, self._identidade, np.zeros(self.nmovimentos)),
            (perfil.u, self._acumulacao, np.full(self.nmovimentos, u_v)),
            (perfil.y, self.dinamica, livre),
        ):
            if not faixa.ativo:
                continue
            matriz_dupla = np.vstack((matriz, -matriz))
            if folga_ativa:
                # A folga comum diminui ambos os lados esquerdos de y.
                coeficiente = -1.0 if faixa is perfil.y else 0.0
                matriz_dupla = np.column_stack(
                    (matriz_dupla, np.full(matriz_dupla.shape[0], coeficiente))
                )
            linhas.append(matriz_dupla)
            tetos.append(
                np.concatenate(
                    (faixa.maximo - deslocamento, deslocamento - faixa.minimo)
                )
            )

        if folga_ativa:
            hessiana = np.zeros((nvariaveis, nvariaveis))
            hessiana[:-1, :-1] = self._hessiana
            hessiana[-1, -1] = 2 * perfil.y.penalidade
            custo_linear = np.append(custo_linear, 0.0)
            nao_negatividade = np.zeros((1, nvariaveis))
            nao_negatividade[0, -1] = -1
            linhas.append(nao_negatividade)
            tetos.append(np.zeros(1))
        g = np.vstack(linhas) if linhas else np.empty((0, nvariaveis))
        h = np.concatenate(tetos) if tetos else np.empty(0)
        return _ProblemaQP(hessiana, custo_linear, g, h)

    def _validar_pwm(
        self,
        problema: _ProblemaQP,
        plano: Vetor,
        livre: Vetor,
        pedido_v: float,
        u_v: float,
        perfil: PerfilRestricoes,
        escalas: Escalas,
        limites: LimitesFisicos,
    ) -> tuple[Vetor, float]:
        try:
            minimo, maximo = faixa_codigos(escalas, limites)
        except ValueError as exc:
            raise FalhaControle("pwm_inviavel", str(exc)) from exc
        continuo = np.clip(pedido_v / escalas.comando_nominal_v * 255, minimo, maximo)
        codigos = sorted(
            {floor(continuo), ceil(continuo)},
            key=lambda pwm: (abs(pwm - continuo), pwm % 2),
        )
        falha_solver = None
        # A projeção do conjunto viável na primeira ação é um intervalo.
        # Basta testar o código físico mais próximo de cada lado do ótimo.
        for codigo in codigos:
            valor_pwm = escalas.pwm_para_v(codigo)
            primeiro = valor_pwm - u_v
            if (
                perfil.du.ativo
                and not perfil.du.minimo - _TOLERANCIA
                <= primeiro
                <= perfil.du.maximo + _TOLERANCIA
            ):
                continue
            if (
                perfil.u.ativo
                and not perfil.u.minimo - _TOLERANCIA
                <= valor_pwm
                <= perfil.u.maximo + _TOLERANCIA
            ):
                continue

            ajustado = plano.copy()
            ajustado[0] = primeiro
            if ajustado.size > self.nmovimentos:
                previsao = livre + self.dinamica @ ajustado[: self.nmovimentos]
                ajustado[-1] = max(
                    0.0,
                    float(
                        max(
                            perfil.y.minimo - previsao.min(),
                            previsao.max() - perfil.y.maximo,
                        )
                    ),
                )
            if problema.viavel(ajustado):
                return ajustado, valor_pwm

            # Se arredondar deslocar a previsão além do limite rígido,
            # verifique todos os passos novamente com o primeiro PWM fixo.
            try:
                return _resolver_qp(problema, primeiro), valor_pwm
            except FalhaControle as exc:
                if exc.status != "primal_infeasible":
                    falha_solver = exc
        if falha_solver is not None:
            raise falha_solver
        raise FalhaControle(
            "pwm_inviavel",
            "Nenhum código PWM físico satisfaz as restrições ativas na previsão.",
        )


def _resolver_qp(problema: _ProblemaQP, primeiro: float | None = None) -> Vetor:
    dados = (problema.hessiana, problema.custo_linear, problema.g, problema.h)
    if not all(np.all(np.isfinite(dado)) for dado in dados):
        raise FalhaControle(
            "dados_invalidos", "Pesos ou restrições geraram um QP não finito."
        )
    escala = max(
        1.0, np.max(np.abs(problema.hessiana)), np.max(np.abs(problema.custo_linear))
    )
    hessiana = problema.hessiana / escala
    custo_linear = problema.custo_linear / escala
    g, h = problema.g, problema.h
    restricoes = []
    if h.size:
        restricoes.append(LinearConstraint(g, -np.inf, h))
    a = b = None
    try:
        inicial = np.linalg.solve(problema.hessiana, -problema.custo_linear)
    except np.linalg.LinAlgError as exc:
        raise FalhaControle(
            "solver_error", "Falha numérica ao inicializar o QP."
        ) from exc
    if primeiro is not None:
        inicial[0] = primeiro
        a = np.zeros((1, custo_linear.size))
        a[0, 0], b = 1.0, np.array([primeiro])
        restricoes.append(LinearConstraint(a, b, b))

    def objetivo(x: Vetor) -> float:
        return float(x @ (0.5 * hessiana @ x + custo_linear))

    def gradiente(x: Vetor) -> Vetor:
        return hessiana @ x + custo_linear

    def resolver(x: Vetor) -> OptimizeResult:
        return minimize(
            objetivo,
            x,
            jac=gradiente,
            constraints=restricoes,
            method="SLSQP",
            options={"ftol": 1e-13, "maxiter": 100},
        )

    try:
        solucao = resolver(inicial)
        if not solucao.success:
            # Um LP com custo zero certifica inviabilidade ou fornece outro
            # ponto inicial viável para a otimização quadrática.
            viabilidade = linprog(
                np.zeros_like(custo_linear),
                A_ub=g if h.size else None,
                b_ub=h if h.size else None,
                A_eq=a,
                b_eq=b,
                bounds=(None, None),
                method="highs",
            )
            if viabilidade.status == 2:
                raise FalhaControle(
                    "primal_infeasible", "QP inviável com as restrições ativas."
                )
            if viabilidade.success:
                solucao = resolver(viabilidade.x)
    except (ValueError, ArithmeticError) as exc:
        raise FalhaControle("solver_error", "Falha numérica ao resolver o QP.") from exc

    if not solucao.success:
        raise FalhaControle(
            "solver_error",
            f"O solver não confirmou uma solução ótima para o QP (status {solucao.status}).",
        )

    x = solucao.x
    n_igualdades = int(a is not None)
    multiplicadores = np.asarray(solucao.multipliers)
    if (
        multiplicadores.shape != (h.size + n_igualdades,)
        or not isfinite(solucao.fun)
        or not problema.viavel(x)
    ):
        raise FalhaControle(
            "residuos_invalidos", "A solução do QP tem resíduos primais incompatíveis."
        )

    # O SLSQP informa primeiro os multiplicadores de igualdade. Para
    # Gx <= h, a condição de estacionariedade soma Gᵀλ, com λ >= 0.
    lambda_inequacoes = multiplicadores[n_igualdades:]
    estacionariedade = gradiente(x) + g.T @ lambda_inequacoes
    if a is not None:
        if abs(x[0] - primeiro) > _TOLERANCIA:
            raise FalhaControle(
                "residuos_invalidos", "A ação fixa do QP violou a igualdade."
            )
        estacionariedade -= a.T @ multiplicadores[:n_igualdades]
    if (
        not np.all(np.isfinite(multiplicadores))
        or not np.all(np.isfinite(estacionariedade))
        or np.any(lambda_inequacoes < -_TOLERANCIA_DUAL)
        or np.max(np.abs(estacionariedade)) > _TOLERANCIA_DUAL
        or np.any(np.abs(lambda_inequacoes * (h - g @ x)) > _TOLERANCIA_DUAL)
    ):
        raise FalhaControle(
            "residuos_invalidos", "A solução do QP tem resíduos duais incompatíveis."
        )
    return x
