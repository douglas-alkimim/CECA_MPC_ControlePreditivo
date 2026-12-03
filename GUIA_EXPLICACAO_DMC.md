# Guia Didático de Explicação do Código — Controle Preditivo DMC

Roteiro direto para explicar a arquitetura enxuta do projeto ao professor e demonstrar cada conceito na prática.

---

## 1. Mapa Enxuto dos 5 Módulos em `src/`

1. **[planta.py](src/planta.py) — A Planta Física, o Loop `4–20 mA` (`220 Ω`) e o Hardware:**
   - `ModeloNominal`: planta de 1ª ordem $G(s) = \frac{1{,}3688}{56{,}2s + 1}$ discretizada por ZOH ($a = e^{-T_s/\tau}$, $b = K(1-a)$).
   - `Escalas`: converte a contagem do `ADC` (`0–1023`) passando pelo resistor de `220 Ω` (`0,880 V` a `4,400 V` equivalentes a `4,0 mA` a `20,0 mA`) e detecta fio rompido (`< 3,6 mA`) ou curto (`> 20,5 mA`).
   - `SimuladorPlanta` e `SerialArduino`: gêmeo digital limitado a `4–20 mA` e cliente serial de 4 comandos.
2. **[dmc_base.py](src/dmc_base.py) — O Preditor do DMC e o Cache `dmc/ganho_dmc.json`:**
   - Na inicialização (`garantir_ganho_dmc`), verifica se `dmc/ganho_dmc.json` existe e bate com o modelo/sintonia: se sim, carrega do disco sem refazer inversões matriciais; se não, calcula e salva.
   - Calcula a **Resposta Livre `f`** a partir de $y(k)$ e do histórico de $\Delta u$ passados e a **Trajetória de Referência `w`**.
3. **[dmc_irrestrito.py](src/dmc_irrestrito.py) — O Controlador DMC Irrestrito:**
   - Usa diretamente a matriz de ganho pré-calculada $K_{\text{dmc}} = (G^T Q G + R I)^{-1} G^T Q$:
     $$\Delta u = K_{\text{dmc}}\,(w - f), \qquad u(k) = u(k-1) + \Delta u_0$$
4. **[dmc_restrito.py](src/dmc_restrito.py) — O Controlador DMC Restrito com Folga Suave `ξ`:**
   - Resolve o QP convexo diretamente via `scipy.optimize.minimize(..., method="SLSQP")`, impondo limites rígidos no atuador (`u` e `Δu`) e limite suave na saída prevista (`y`):
     $$y_{\min} - \xi \le f + G\Delta u \le y_{\max} + \xi, \qquad \xi \ge 0$$
   - Usa penalidade exata $L_1 + L_2$ ($\rho\,\xi + \rho\,\xi^2$): enquanto der para respeitar $[y_{\min}, y_{\max}]$, o otimizador mantém $\xi = 0$ exato; se a inércia impedir frear em um passo, $\xi > 0$ absorve apenas o excesso mínimo sem travar o controlador.
5. **[execucao.py](src/execucao.py) + [frontend/](src/frontend/) — Ciclo em Tempo Real e Interface Web:**
   - Executa o ciclo determinístico a cada `Ts`, valida o sinal `4–20 mA`, grava `telemetria.csv` / `eventos.jsonl` e publica em tempo real por SSE para o painel com os 2 *toggles*, campo contextual e modais.

---

## 2. Divisão de Responsabilidades Python ↔ Arduino (`arduino/arduino.ino`)

- **No Arduino (`arduino/arduino.ino`):**
  1. **Filtro de média de 16 amostras em `A0`:** elimina ruído elétrico gerado pelo chaveamento PWM da bomba antes de entregar o valor ao Python.
  2. **Checagem elétrica local (`ADC 162..923`):** sinaliza imediatamente se a tensão em `A0` sair da faixa do loop `4–20 mA`.
  3. **Watchdog autônomo adaptável ao `Ts`:** se o PC parar de enviar comandos `U,<pwm>` pelo tempo configurado (`2,5 × Ts`, mínimo `2500 ms`), o Arduino zera o pino `11` (`PWM 0`) sozinho.
- **No Python (`src/`):**
  - Mantém o histórico de $\Delta u$, calcula a predição de 40 passos, resolve a lei linear ou o QP restrito, gerencia os bloqueios de segurança entre modos e exibe os gráficos.

---

## 3. Roteiro Rápido de Demonstração ao Vivo (5 Minutos)

1. **Mostrar o ganho pré-calculado:** Abra `dmc/ganho_dmc.json` para mostrar a Matriz Dinâmica `G` e o vetor de ganho `ganho_primeiro_passo_k0` salvos em disco.
2. **Conectar em Simulação:** No topo do painel, clique em **Conexão → Iniciar simulação** (`7,0 V` / `13,2 mA`, equivalente a `2,90 V` no resistor de `220 Ω`). Em malha aberta, envie `7,2 V`.
3. **Comparar DMC Irrestrito vs. DMC Restrito:**
   - Feche a malha em **DMC Irrestrito** e peça `SP = 16,5 mA`: mostre a variação imediata e livre de `u`.
   - Volte para **Malha Aberta**, alterne o segundo *toggle* para **DMC Restrito** (destaque que esse *toggle* fica bloqueado em malha fechada!) e feche a malha: mostre os degraus respeitando `Δu ≤ 0,5 V/s`, `u ≤ 9,0 V` e a curva pontilhada de predição futura $\hat{y}$.
4. **Demonstrar a Folga Suave `ξ` no Gráfico:** Em malha aberta, abra **Limites** e mude `y_max` para `12,5 mA` (abaixo da PV atual). Ao fechar a malha no **DMC Restrito**, mostre o cartão **Folga suave (`ξ`)** ativando e a curva dourada `y_max + ξ` abrindo acima do limite original `y_max` até que o nível desça para dentro da faixa e `ξ` volte a `0,00 mA`.
5. **Editar Planta/Sintonia e Restaurar:** Em malha aberta, abra **Parâmetros DMC**, altere `K`, `τ` ou `R`, salve e depois clique em **Restaurar padrão da bancada** para retornar aos coeficientes reais da planta física.
