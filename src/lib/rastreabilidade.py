"""Persistência incremental dos registros de uma execução."""

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

CAMPOS_TELEMETRIA = (
    "timestamp_pc", "tempo_s", "origem", "sequencia", "arduino_ms",
    "idade_amostra_s", "amostra_valida", "modo", "controlador", "adc_bruto",
    "pv_ma", "sp_ma", "u_pedido_v", "u_confirmado_v", "pwm_lido", "pwm", "du_aplicado_v",
    "calculo_ms", "status_solver", "folga_ma", "intervencao", "watchdog",
)


def instante_utc() -> str:
    """Retorna o horário do PC em formato ISO 8601 com fuso UTC."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RegistroSessao:
    """Mantém os caminhos e arquivos associados a uma execução.

    Args:
        raiz: Diretório pai das sessões.
    """

    def __init__(self, raiz: Path):
        self.id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
        self.pasta = raiz.resolve() / self.id

    def iniciar(self, config: dict) -> None:
        """Cria a pasta, a configuração e os dois registros incrementais.

        Args:
            config: Configuração inicial serializável em JSON.
        """
        self.pasta.mkdir(parents=True, exist_ok=False)
        self.configurar(config)
        (self.pasta / "eventos.jsonl").touch()
        with (self.pasta / "telemetria.csv").open("w", encoding="utf-8", newline="") as arquivo:
            csv.DictWriter(arquivo, CAMPOS_TELEMETRIA).writeheader()

    def configurar(self, config: dict) -> None:
        """Substitui a configuração efetiva após uma mudança de sessão.

        Args:
            config: Configuração serializável em JSON.
        """
        temporario = self.pasta / "config.tmp"
        temporario.write_text(
            json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
        temporario.replace(self.pasta / "config.json")

    def evento(self, evento: dict) -> None:
        """Acrescenta e descarrega um evento JSON no arquivo da sessão.

        Args:
            evento: Registro com instante, severidade, código, mensagem e contexto.
        """
        with (self.pasta / "eventos.jsonl").open("a", encoding="utf-8", newline="\n") as arquivo:
            arquivo.write(json.dumps(evento, ensure_ascii=False, allow_nan=False) + "\n")

    def telemetria(self, linha: dict) -> None:
        """Acrescenta uma linha de ciclo. Campos ausentes ficam vazios no CSV.

        Args:
            linha: Amostra e resultado do ciclo.
        """
        with (self.pasta / "telemetria.csv").open("a", encoding="utf-8", newline="") as arquivo:
            csv.DictWriter(arquivo, CAMPOS_TELEMETRIA).writerow(linha)
