/*
  Painel de controle preditivo de nível, Arduino Mega 2560.
  Um canal de leitura A0 e um canal de saída PWM 11, USB serial a 115200 baud.

  ASCII, quadros com LF (a saída Serial.println usa CRLF):
    I,0          -> I,0,NIVEL,1,A0,11,2500,0,millis
    R,seq        -> Y,seq,millis,adc,pwm,watchdog
    U,seq,pwm    -> OK,seq,U,pwm
    S,seq        -> OK,seq,S,0
  ERR,motivo rejeita um quadro. CAN (0x18) cancela uma linha parcial.
  R aceita a próxima sequência uint16 em ordem. U exige a última leitura válida,
  por até 750 ms, e a consome. S aceita a última sequência ou a próxima para
  funcionar também se uma solicitação de leitura se perder. I sincroniza a
  sessão e não altera a saída.

  watchdog=1 indica que passaram 2,5 s desde a última atuação válida e o
  firmware aplicou o código seguro 0. A adequação de PWM 0 ao driver deve
  ser verificada na bancada com a bomba desconectada.
*/

#include <Arduino.h>
#include <stdint.h>
#include <string.h>

const uint8_t PINO_ADC = A0;
const uint8_t PINO_PWM = 11;
const uint8_t PWM_SEGURO = 0;
const unsigned long WATCHDOG_MS = 2500;
const unsigned long LEITURA_VALIDA_MS = 750;
const unsigned long QUADRO_VALIDO_MS = 250;

char linha[48];
uint8_t tamanho = 0;
bool rejeitarLinha = false;
unsigned long inicioLinha = 0;

bool sessao = false;
bool leituraDisponivel = false;
uint16_t sequencia = 0;
unsigned long instanteLeitura = 0;
uint8_t pwmVigente = PWM_SEGURO;
unsigned long ultimaAtuacao = 0;
bool watchdogArmado = false;
bool watchdogDisparado = false;

void aplicarPWM(uint8_t pwm) {
  analogWrite(PINO_PWM, pwm);
  pwmVigente = pwm;
}

void verificarWatchdog() {
  // A subtração unsigned continua válida na virada de millis().
  if (watchdogArmado && millis() - ultimaAtuacao >= WATCHDOG_MS) {
    aplicarPWM(PWM_SEGURO);
    watchdogArmado = false;
    watchdogDisparado = true;
    leituraDisponivel = false;
  }
}

void erro(const __FlashStringHelper *motivo) {
  Serial.print(F("ERR,"));
  Serial.println(motivo);
}

bool inteiro(const char *texto, unsigned long maximo, unsigned long &valor) {
  if (*texto == '\0') {
    return false;
  }
  valor = 0;
  for (; *texto; ++texto) {
    if (*texto < '0' || *texto > '9') {
      return false;
    }
    unsigned long digito = *texto - '0';
    if (valor > maximo / 10 || (valor == maximo / 10 && digito > maximo % 10)) {
      return false;
    }
    valor = valor * 10 + digito;
  }
  return true;
}

void confirmar(char comando) {
  Serial.print(F("OK,"));
  Serial.print(sequencia);
  Serial.print(',');
  Serial.print(comando);
  Serial.print(',');
  Serial.println(pwmVigente);
}

void identificar() {
  sessao = true;
  sequencia = 0;
  leituraDisponivel = false;
  Serial.print(F("I,0,NIVEL,1,A0,"));
  Serial.print(PINO_PWM);
  Serial.print(',');
  Serial.print(WATCHDOG_MS);
  Serial.print(',');
  Serial.print(PWM_SEGURO);
  Serial.print(',');
  Serial.println(millis());
}

void medir(uint16_t novaSequencia) {
  // O ADC amostra com o PWM anterior. Só o U desta leitura pode mudá-lo.
  int adcBruto = analogRead(PINO_ADC);
  unsigned long amostradoEm = millis();
  verificarWatchdog();
  sequencia = novaSequencia;
  instanteLeitura = amostradoEm;
  leituraDisponivel = true;
  Serial.print(F("Y,"));
  Serial.print(sequencia);
  Serial.print(',');
  Serial.print(instanteLeitura);
  Serial.print(',');
  Serial.print(adcBruto);
  Serial.print(',');
  Serial.print(pwmVigente);
  Serial.print(',');
  Serial.println(watchdogDisparado ? 1 : 0);
}

void processarLinha() {
  char *campos[3] = {linha, NULL, NULL};
  uint8_t numeroCampos = 1;
  for (char *c = linha; *c; ++c) {
    if (*c == ',') {
      if (numeroCampos == 3) {
        erro(F("CAMPOS"));
        return;
      }
      *c = '\0';
      campos[numeroCampos++] = c + 1;
    }
  }
  unsigned long valorSequencia;
  if (numeroCampos < 2 || !inteiro(campos[1], UINT16_MAX, valorSequencia)) {
    erro(F("SEQUENCIA"));
    return;
  }
  uint16_t recebida = (uint16_t)valorSequencia;
  if (strcmp(campos[0], "I") == 0 && numeroCampos == 2 && recebida == 0) {
    identificar();
    return;
  }
  if (!sessao) {
    erro(F("HANDSHAKE"));
    return;
  }
  uint16_t proxima = (uint16_t)(sequencia + 1);
  if (strcmp(campos[0], "R") == 0 && numeroCampos == 2) {
    if (recebida != proxima) {
      erro(F("SEQUENCIA"));
      return;
    }
    medir(recebida);
  } else if (strcmp(campos[0], "U") == 0 && numeroCampos == 3) {
    unsigned long pwm;
    if (!inteiro(campos[2], UINT8_MAX, pwm)) {
      erro(F("PWM"));
      return;
    }
    if (!leituraDisponivel || recebida != sequencia) {
      erro(F("SEQUENCIA"));
      return;
    }
    leituraDisponivel = false;
    if (millis() - instanteLeitura >= LEITURA_VALIDA_MS) {
      erro(F("LEITURA_VENCIDA"));
      return;
    }
    aplicarPWM((uint8_t)pwm);
    ultimaAtuacao = millis();
    watchdogArmado = true;
    watchdogDisparado = false;
    confirmar('U');
  } else if (strcmp(campos[0], "S") == 0 && numeroCampos == 2) {
    if (recebida != sequencia && recebida != proxima) {
      erro(F("SEQUENCIA"));
      return;
    }
    sequencia = recebida;
    aplicarPWM(PWM_SEGURO);
    watchdogArmado = false;
    watchdogDisparado = false;
    leituraDisponivel = false;
    confirmar('S');
  } else {
    erro(F("COMANDO"));
  }
}

void receberByte(char c) {
  if (c == '\x18') {
    tamanho = 0;
    rejeitarLinha = false;
    return;
  }
  if (c == '\n') {
    if (rejeitarLinha) {
      erro(F("QUADRO_INVALIDO"));
    } else if (tamanho > 0) {
      if (linha[tamanho - 1] == '\r') {
        --tamanho;
      }
      linha[tamanho] = '\0';
      processarLinha();
    }
    tamanho = 0;
    rejeitarLinha = false;
    return;
  }
  if (rejeitarLinha) {
    return;
  }
  if (tamanho == 0) {
    inicioLinha = millis();
  }
  if (tamanho >= sizeof(linha) - 1 || (c != '\r' && (c < ' ' || c > '~'))) {
    rejeitarLinha = true;
    return;
  }
  linha[tamanho++] = c;
}

void setup() {
  pinMode(PINO_ADC, INPUT);
  pinMode(PINO_PWM, OUTPUT);
  aplicarPWM(PWM_SEGURO);
  Serial.begin(115200);
}

void loop() {
  verificarWatchdog();
  // O parser trabalha byte a byte para nunca esperar por uma linha incompleta.
  while (Serial.available() > 0) {
    verificarWatchdog();
    if (tamanho > 0 && millis() - inicioLinha >= QUADRO_VALIDO_MS) {
      rejeitarLinha = true;
    }
    receberByte((char)Serial.read());
  }
}
