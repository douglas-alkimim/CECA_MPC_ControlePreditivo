# Painel de controle preditivo de nível

Aplicação local para supervisionar e controlar uma planta de nível com Arduino Mega 2560. Os quatro controladores são DMC irrestrito, DMC restrito, GPC irrestrito e GPC restrito. Todos usam o mesmo ciclo de aquisição e atuação, o mesmo painel e o mesmo firmware. O simulador permite operar sem placa.

## Instalação no Windows

Use Python 3.11 ou superior de 64 bits. Na raiz do projeto, execute:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe main.py
```

Abra [o painel local](http://127.0.0.1:8000/). Se as dependências já estiverem instaladas no Python selecionado, `python main.py` inicia o mesmo painel. FastAPI e Uvicorn servem a interface, NumPy e SciPy resolvem os problemas numéricos, Pydantic valida a configuração e pySerial lista e comunica com as portas COM.

Para instalar sem internet, prepare as rodas em um computador com a mesma versão de Python e a mesma arquitetura do Windows. Transfira a pasta `wheelhouse` para a máquina de destino. O navegador recebe HTML, CSS, JavaScript e gráficos pelo servidor local e pode funcionar inteiramente offline.

```powershell
python -m pip download -r requirements-dev.txt -d wheelhouse
.venv\Scripts\python.exe -m pip install --no-index --find-links=wheelhouse -r requirements-dev.txt
```

## Operação

1. Selecione **Simulação** ou **Arduino**. Para Arduino, use **Atualizar portas** e selecione a COM, ou informe o identificador manualmente, como `COM5`. Clique em **Conectar** para iniciar a observação. Use **Desconectar** antes de mudar de porta ou origem.
2. Em **malha aberta**, a referência SP acompanha a última PV válida. Ajuste o comando manual e envie para iniciar a atuação. A saída fica no último PWM confirmado entre ajustes. Edite os perfis DMC e GPC separadamente, habilitando as categorias desejadas de comando `u`, incremento `Δu` e saída prevista `y`.
3. Após pelo menos duas leituras válidas e consecutivas, selecione **Malha fechada** e um controlador e aplique o modo. O SP começa na PV da amostra usada na entrada da malha. A partir daí, o SP pode ser editado. O comando manual e os perfis ficam bloqueados até voltar à malha aberta.
4. Ao reabrir a malha, o PWM confirmado é mantido e o SP volta a acompanhar a PV. **Parar** retorna ao PWM seguro e mantém a conexão para observação quando a parada for confirmada. Confira o último evento e o caminho da sessão no painel.

O painel e outras abas do mesmo endereço compartilham o estado do servidor. O laço usa um relógio monotônico, aplica mudanças nas fronteiras de ciclo e publica telemetria por Server-Sent Events. O botão **Parar** descarta alterações ainda enfileiradas antes de solicitar o PWM seguro na próxima fronteira disponível.

## Modelo, escalas e restrições

- O período nominal é 1 s. Para `G(s) = 1,3688 / (56,2 s + 1)`, o polo discreto é `a = exp(-1 / 56,2)` e `b = 1,3688 (1 − a)`. A saída é medida em mA. Lê-se `y(k)` antes de calcular `u(k)`, que afeta `y(k+1)`. Na simulação o equilíbrio nominal é 7 V e 13,2 mA, com PWM e ADC discretos.
- O DMC monta a matriz dinâmica pela resposta ao degrau. O primeiro elemento do histórico é `Δu(k−1)`, obtido da ação confirmada. Lacunas interrompem o histórico. O GPC usa o modelo CARIMA com `C = 1` e `B = [b]`, com um passo entre aplicação do comando e leitura de seu efeito. Ambos usam horizonte de previsão de 40 amostras, horizonte de controle de 3 movimentos, pesos de erro e movimento de 1 e referência suavizada com `alpha = 0,6`.
- Os modos irrestritos resolvem um sistema linear. Os restritos resolvem um QP convexo com as categorias habilitadas. Os perfis iniciais sugerem `u` entre 1 e 9 V, `Δu` entre −0,5 e +0,5 V/amostra e `y` entre 9 e 14 mA. O limite de `y` pode ser rígido ou admitir uma folga não negativa comum ao horizonte, com penalidade quadrática configurável. O QP verifica o status da solução e os resíduos de otimalidade e viabilidade. A primeira ação restrita precisa corresponder a um código PWM viável antes do envio.
- A supervisão comum aplica a faixa física de 0 a 10 V **nominais** e quantiza a saída em códigos PWM de 0 a 255. O valor nominal de um código é `10 × PWM / 255` V. A relação entre esse valor e a tensão ou o comando efetivo do driver depende da bancada.
- A corrente é calculada por `I[mA] = (ADC / 1023) × (Vref / R) × 1000`. Os padrões são 5 V e 220 Ω. O código bruto de A0 é registrado e mostrado no painel.

Estas variáveis são lidas na inicialização. Os valores efetivos ficam no `config.json` da sessão.

| Variável | Padrão | Uso |
| --- | --- | --- |
| `NIVEL_ADC_REF_V` | `5` | Referência do ADC em volts |
| `NIVEL_RESISTOR_OHM` | `220` | Resistor de medição em ohms |
| `NIVEL_CONTINGENCIA` | `seguro` | Em falha do controlador, aplica PWM 0 com `seguro`. Com `manter`, confirma o PWM anterior e passa à malha aberta se houver amostra válida. |

Em falha de comunicação ou amostra vencida durante atuação, o laço interrompe o controle automático e tenta confirmar a parada. Um timeout após o envio do comando deixa o estado da atuação incerto até a confirmação da parada ou a intervenção do watchdog. Em observação, uma falha é registrada e a malha permanece aberta.

## Protocolo do Arduino

O firmware está em `arduino/arduino.ino`. O canal analógico é **A0**, a saída é **PWM 11** e a serial opera a **115200 baud**. Cada quadro ASCII termina em `LF`. As respostas padrão do Arduino usam `CRLF`. As sequências de 16 bits e o contador `millis()` de 32 bits retornam a zero por rollover. O ADC é de 0 a 1023 e o PWM é de 0 a 255.

| Operação | Requisição | Resposta válida |
| --- | --- | --- |
| Handshake de observação | `I,0` | `I,0,NIVEL,1,A0,11,2500,0,<millis>` |
| Leitura | `R,<seq>` | `Y,<seq>,<millis>,<adc>,<pwm>,<watchdog>` |
| Atuação após a leitura | `U,<seq>,<pwm>` | `OK,<seq>,U,<pwm>` |
| Parada | `S,<seq>` | `OK,<seq>,S,0` |
| Rejeição de quadro | — | `ERR,<motivo>` |

Após o handshake, a primeira leitura usa `seq=1`. A atuação aceita a sequência da última leitura uma única vez, por até 750 ms. Para parada, o firmware aceita a última sequência ou a seguinte. O cliente envia o byte ASCII CAN (`0x18`) antes do quadro de parada para limpar uma linha parcial. A leitura e a escrita têm prazo de 250 ms cada no Python, além de uma espera de 2 s no início da conexão física para o reset que pode acompanhar a abertura USB. Uma leitura permite observar o PWM anterior. Um `OK` válido confirma a saída aplicada.

A placa inicia em PWM 0. O watchdog do firmware aplica PWM 0 após **2,5 s** sem atuação válida e sinaliza `watchdog=1` na próxima leitura. O handshake e as leituras não renovam o watchdog. O código seguro precisa ser conferido no driver com a bomba desconectada.

## Registros e testes

Cada conexão iniciada recebe um identificador e uma pasta `logs/<id>/`, inclusive em simulação e em tentativas de conexão com erro. `config.json` contém os parâmetros efetivos. `telemetria.csv` tem uma linha por ciclo de aquisição, incluindo ADC, PWM lido, PWM confirmado, medição, referência, comando pedido, incremento aplicado, tempo de cálculo, status do solver e intervenções. Células vazias representam valores ausentes. `eventos.jsonl` registra alterações, falhas e contingências com códigos estáveis, contexto e horários em UTC. Erros de escrita aparecem no painel.

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q
arduino-cli compile --fqbn arduino:avr:mega:cpu=atmega2560 arduino
```

O comando de compilação requer Arduino CLI e o núcleo `arduino:avr`. Ele compila o sketch sem gravar a placa. Os testes Python globais usam a simulação ou o transporte injetado. O `pytest.ini` delimita a descoberta de testes a `src/tests`.

Na validação desta entrega, passaram 52 testes Python. No Edge, os quatro controladores rodaram em simulação. Foram conferidos os gráficos, os limites ativos, a parada e o compartilhamento da sessão entre duas abas. O sketch compilou para a Mega 2560 com o núcleo Arduino AVR 1.8.8 e ocupou 5.006 bytes de flash e 265 bytes de RAM estática. A validação física fica para a bancada.

## Roteiro de bancada

1. Mantenha a bomba fisicamente desconectada. Com o driver desenergizado, confira a fiação, as referências de terra e a tensão admissível de A0. Prepare uma fonte ou simulador de corrente e um medidor ou osciloscópio para o pino 11.
2. No ambiente de bancada, compile e grave o sketch na Mega 2560 após identificar a porta correta. Feche Arduino IDE, monitor serial ou qualquer outro programa que mantenha a COM aberta. Em **Arduino**, atualize a lista e selecione a COM identificada. Confira o evento de conexão e o PWM inicial 0.
3. Aplique ao circuito de medição uma corrente conhecida dentro da faixa. Compare o ADC bruto e a PV em mA com o instrumento. Por exemplo, com 12 mA e resistor de 220 Ω, espere aproximadamente 2,64 V em A0 e contagem 540 para referência de 5 V. Ajuste `NIVEL_ADC_REF_V` e `NIVEL_RESISTOR_OHM` às grandezas medidas, se necessário.
4. Em malha aberta, envie um comando baixo, como 2 V nominais. Verifique aproximadamente 20% em PWM 11, código 51 confirmado e registro coerente no CSV e no evento. Meça também a resposta do driver com a bomba desconectada. Em seguida, clique em **Parar** e confirme PWM 0 no instrumento e `parada_confirmada` no painel.
5. Para testar o watchdog, aplique novamente um PWM baixo e interrompa a comunicação sem usar **Parar** nem **Desconectar**. Preserve a alimentação da placa durante a interrupção. Observe o pino 11 retornar a PWM 0 em até 2,5 s após o último comando aceito. Com a placa alimentada sem reset, `watchdog=1` pode ser observado por uma nova leitura. Uma reconexão USB que reinicie a placa pode limpar a indicação.
6. Antes de conectar a bomba, valide que o estado seguro é adequado à eletrônica, verifique polaridade e escala efetiva do driver e revise os limites para a planta. Teste cada controlador com limites e setpoints compatíveis com a medição e confirme as transições de modo e o registro de sessão.

Na configuração sugerida, partir de 0 V e exigir simultaneamente `u ≥ 1 V` e `Δu ≤ 0,5 V/amostra` torna o primeiro passo do QP inviável. Com a bomba desconectada, confirme um comando inicial adequado em malha aberta ou ajuste o perfil de bancada antes de fechar a malha restrita.
