/*
  Firmware enxuto da planta de nível — Arduino Mega 2560 (ATmega2560).
  Entrada analógica: A0 (loop 4–20 mA em resistor de 220 Ω -> 0,880 V a 4,400 V).
  Saída de atuação:  Pino PWM 11 (0 a 255 -> 0 a 10 V nominais no driver).
  Comunicação USB:   115200 baud, quadros ASCII terminados por '\n'.

  Protocolo determinístico (4 comandos):
    I,<wd_ms>  -> OK,NIVEL,1,<wd_ms>                 (identifica e ajusta watchdog)
    R          -> Y,<adc_medio>,<pwm>,<wd>,<falha>   (lê média de 16 amostras de A0)
    U,<pwm>    -> OK,U,<pwm>                         (aplica PWM 0..255 e arma watchdog)
    S          -> OK,S,0                             (parada imediata em PWM 0)

  Byte 0x18 (CAN) descarta qualquer linha parcial antes de um comando prioritário.
*/

#include <Arduino.h>
#include <stdlib.h>
#include <string.h>

const uint8_t PINO_ADC = A0;
const uint8_t PINO_PWM = 11;
const uint8_t PWM_SEGURO = 0;
const uint8_t NUM_AMOSTRAS_MEDIA = 16;

// Limiares elétricos em 10 bits (Vref = 5,0 V, R = 220 Ω):
// 3,6 mA -> 0,792 V -> ADC ~162 (abaixo disso: fio rompido / sensor desligado)
// 20,5 mA -> 4,510 V -> ADC ~923 (acima disso: curto / saturação no loop)
const int ADC_MIN_VALIDO = 162;
const int ADC_MAX_VALIDO = 923;

unsigned long watchdogMs = 2500;
unsigned long ultimaAtuacaoMs = 0;
uint8_t pwmVigente = PWM_SEGURO;
bool watchdogArmado = false;
bool watchdogDisparou = false;

char bufferLinha[40];
uint8_t posLinha = 0;

void aplicarPWM(uint8_t codigo) {
  analogWrite(PINO_PWM, codigo);
  pwmVigente = codigo;
}

void verificarWatchdog() {
  if (watchdogArmado && (millis() - ultimaAtuacaoMs >= watchdogMs)) {
    aplicarPWM(PWM_SEGURO);
    watchdogArmado = false;
    watchdogDisparou = true;
  }
}

int lerAdcFiltrado() {
  // Leitura inicial de descarte para estabilizar o capacitor do conversor A/D
  (void)analogRead(PINO_ADC);
  long soma = 0;
  for (uint8_t i = 0; i < NUM_AMOSTRAS_MEDIA; ++i) {
    soma += analogRead(PINO_ADC);
    delayMicroseconds(150);
  }
  return (int)((soma + (NUM_AMOSTRAS_MEDIA / 2)) / NUM_AMOSTRAS_MEDIA);
}

bool lerInteiroPositivo(const char *txt, unsigned long limite, unsigned long &saida) {
  if (*txt == '\0') return false;
  char *fim = NULL;
  unsigned long val = strtoul(txt, &fim, 10);
  if (*fim != '\0' || val > limite) return false;
  saida = val;
  return true;
}

void processarComando(char *cmd) {
  if (strcmp(cmd, "R") == 0) {
    int adc = lerAdcFiltrado();
    verificarWatchdog();
    uint8_t falhaSensor = (adc < ADC_MIN_VALIDO || adc > ADC_MAX_VALIDO) ? 1 : 0;
    Serial.print(F("Y,"));
    Serial.print(adc);
    Serial.print(',');
    Serial.print(pwmVigente);
    Serial.print(',');
    Serial.print(watchdogDisparou ? 1 : 0);
    Serial.print(',');
    Serial.println(falhaSensor);
    return;
  }

  if (strcmp(cmd, "S") == 0) {
    aplicarPWM(PWM_SEGURO);
    watchdogArmado = false;
    watchdogDisparou = false;
    Serial.println(F("OK,S,0"));
    return;
  }

  if (strncmp(cmd, "I", 1) == 0 && (cmd[1] == '\0' || cmd[1] == ',')) {
    unsigned long novoWd = 2500;
    if (cmd[1] == ',' && !lerInteiroPositivo(cmd + 2, 180000UL, novoWd)) {
      Serial.println(F("ERR,WATCHDOG"));
      return;
    }
    if (novoWd < 1000UL) novoWd = 1000UL;
    watchdogMs = novoWd;
    Serial.print(F("OK,NIVEL,1,"));
    Serial.println(watchdogMs);
    return;
  }

  if (strncmp(cmd, "U,", 2) == 0) {
    unsigned long pwm = 0;
    if (!lerInteiroPositivo(cmd + 2, 255UL, pwm)) {
      Serial.println(F("ERR,PWM"));
      return;
    }
    aplicarPWM((uint8_t)pwm);
    ultimaAtuacaoMs = millis();
    watchdogArmado = true;
    watchdogDisparou = false;
    Serial.print(F("OK,U,"));
    Serial.println(pwmVigente);
    return;
  }

  Serial.println(F("ERR,COMANDO"));
}

void setup() {
  pinMode(PINO_ADC, INPUT);
  pinMode(PINO_PWM, OUTPUT);
  aplicarPWM(PWM_SEGURO);
  Serial.begin(115200);
}

void loop() {
  verificarWatchdog();
  while (Serial.available() > 0) {
    verificarWatchdog();
    char c = (char)Serial.read();
    if (c == '\x18') {
      posLinha = 0;
      continue;
    }
    if (c == '\r') continue;
    if (c == '\n') {
      if (posLinha > 0) {
        bufferLinha[posLinha] = '\0';
        processarComando(bufferLinha);
        posLinha = 0;
      }
      continue;
    }
    if (posLinha < sizeof(bufferLinha) - 1 && c >= ' ' && c <= '~') {
      bufferLinha[posLinha++] = c;
    }
  }
}
