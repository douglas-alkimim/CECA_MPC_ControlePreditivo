# Controle Preditivo DMC — Planta de Nível

Aplicação supervisória e de controle em tempo real para uma bancada física de nível com **Arduino Mega 2560** (ou **Simulador discreto local**), implementando de forma enxuta e didática os controladores **DMC Irrestrito** (com ganho pré-calculado em `dmc/ganho_dmc.json`) e **DMC Restrito** (com restrição suave e variável de folga `ξ`).

Para um roteiro passo a passo de como explicar cada arquivo e equação ao professor, consulte [GUIA_EXPLICACAO_DMC.md](GUIA_EXPLICACAO_DMC.md).

---

## Como Executar

### Opção 1 — Direto com Python (recomendado para bancada física `COMx`)

```powershell
python -m pip install -r requirements.txt
python main.py
```

### Opção 2 — Com Docker (modo Simulação pronto para uso)

```powershell
docker build -t controle-preditivo-dmc .
docker run --rm -p 127.0.0.1:10000:10000 -v "${PWD}/logs:/app/logs" controle-preditivo-dmc
```

Abra o painel local em http://127.0.0.1:10000/. Na inicialização, o servidor verifica se `dmc/ganho_dmc.json` já existe: se existir, carrega o ganho diretamente do disco; caso contrário, calcula e salva automaticamente.

---

## Arquitetura Enxuta do Projeto

```text
Controle Preditivo/
├── main.py                      # Verifica/gera dmc/ganho_dmc.json e sobe o servidor (porta 10000)
├── Dockerfile                   # Imagem Docker enxuta (Python 3.13-slim)
├── GUIA_EXPLICACAO_DMC.md       # Guia didático conectando equações do DMC ao código
├── dmc/
│   └── ganho_dmc.json           # Ganho K_dmc, Matriz Dinâmica G e Hessiana pré-calculados
├── arduino/
│   └── arduino.ino              # Firmware enxuto (~130 linhas): média de 16x em A0 + watchdog dinâmico
└── src/
    ├── dmc_base.py              # SintoniaDMC, PreditorDMC e leitura/gravação de dmc/ganho_dmc.json
    ├── dmc_irrestrito.py        # Controlador DMC Irrestrito (aplica direto Δu = K_dmc · (w - f))
    ├── dmc_restrito.py          # Controlador DMC Restrito (QP enxuto via SciPy SLSQP com folga ξ)
    ├── planta.py                # ModeloNominal, Escalas 4–20 mA (220 Ω), Simulador e Serial Arduino
    ├── execucao.py              # Laço em tempo real, supervisão do loop 4–20 mA e gravação de logs
    ├── frontend/                # Interface web offline (api.py, index.html, styles.css, app.js, graficos.js)
    └── tests/                   # Suíte enxuta de testes (test_dmc.py, test_planta.py, test_api.py)
```

---

## Instrumentação `4–20 mA` em `220 Ω` e Parâmetros Padrão da Bancada

O transmissor de nível da planta envia uma corrente industrial de **`4,00 mA` a `20,00 mA`** sobre um resistor de **`220 Ω`** ligado à entrada `A0` do Arduino (`V_ref = 5,0 V`):

- **Faixa operacional válida:** `4,00 mA` (`0,880 V`, `ADC ≈ 180`) até `20,00 mA` (`4,400 V`, `ADC ≈ 900`).
- **Proteção contra fio rompido (*Live Zero*):** leituras abaixo de `3,60 mA` (`< 0,792 V`) ou acima de `20,50 mA` (`> 4,510 V`) disparam diagnóstico `falha_sensor_4_20ma` e parada segura (`PWM 0`), evitando que um cabo solto faça o controlador acionar a bomba no máximo.

| Categoria | Parâmetro | Valor Padrão | Unidade / Significado |
| --- | --- | --- | --- |
| **Planta** | `ganho` (`K`) / `tau_s` (`τ`) | `1,3688 mA/V` / `56,2 s` | $G(s) = \frac{1{,}3688}{56{,}2s + 1}$ |
| **Planta** | `ts_s` (`Ts`) | `1,0 s` | Período nominal de amostragem |
| **Planta** | `u_eq_v` / `y_eq_ma` | `7,0 V` / `13,2 mA` | Ponto nominal de equilíbrio (`PWM 178`, `ADC 594`, `2,90 V`) |
| **Sintonia DMC** | `N` / `Nu` | `40` / `3` | Horizontes de predição e de controle |
| **Sintonia DMC** | `Q` / `R` / `α` | `1,0` / `1,0` / `0,6` | Pesos quadráticos e filtro de referência |
| **DMC Restrito** | `u` / `Δu` | `1–9 V` / `±0,5 V/s` | Restrições rígidas de amplitude e variação |
| **DMC Restrito** | `y` + `penalidade` (`ρ`) | `9–14 mA` (`ρ = 1000`) | Restrição suave com folga `ξ ≥ 0` |

---

## Protocolo Enxuto do Arduino Mega 2560

Opera a `115200 baud` (`A0` com média de 16 leituras para filtragem de ruído PWM e saída no pino `11`):

| Comando PC → Arduino | Resposta Arduino → PC | Função |
| --- | --- | --- |
| `I,<wd_ms>` | `OK,NIVEL,1,<wd_ms>` | Identifica a placa e ajusta o prazo de *watchdog* (ex.: `2500` ms) |
| `R` | `Y,<adc>,<pwm>,<wd>,<falha>` | Retorna ADC filtrado (`0–1023`), PWM atual, flag de *watchdog* e flag `4–20 mA` |
| `U,<pwm>` | `OK,U,<pwm>` | Aplica `PWM 0–255` no pino 11 e renova o *watchdog* |
| `S` | `OK,S,0` | Parada prioritária imediata em `PWM 0` |
