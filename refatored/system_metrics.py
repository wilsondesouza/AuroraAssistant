"""
Métricas do sistema (CPU, RAM, temperatura e potência) — F4.5.

A Aurora **não coleta nada**: quem mede o Orange Pi é o Smartlume, que grava em
`/opt/shared_databases/sistema.db`. Aqui só lemos o dado mais recente de lá.

Duas tabelas interessam (ver `uploads/db.py` do Smartlume):

- `sistema_info`       — amostras cruas, uma por ciclo, apagadas a cada 10 min;
- `sistema_info_media` — médias de 10 min, guardadas por 30 dias.

O "mais recente" é o `MAX(timestamp)` de `sistema_info`; quando a amostra crua já foi
consumida pela rotina de médias, a resposta sai da média de 10 min (e a fala diz isso,
em vez de fingir que é leitura instantânea).

Leitura **read-only** (`mode=ro`): o Smartlume escreve no mesmo arquivo e um lock
disputado derrubaria a coleta dele — e a nossa.
"""

import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from refatored import storage
from refatored.command_result import SpokenError

logger = logging.getLogger(__name__)

# Caminho de produção no Orange Pi. Fora dele (Windows de teste) o banco não existe e
# a Aurora diz que não conseguiu ler — nunca inventa número.
DEFAULT_DB_PATH = "/opt/shared_databases/sistema.db"

# O Smartlume grava os timestamps em texto, no fuso de Brasília (UTC-3 fixo, sem
# horário de verão desde 2019).
SMARTLUME_TZ = timezone(timedelta(hours=-3))

# Amostra crua mais velha que isso é tratada como "a última que tenho", com aviso.
AMOSTRA_VELHA_MIN = 15


def db_path() -> Path:
    """Caminho do banco do Smartlume (env `AURORA_SYSTEM_DB` no Orange Pi)."""
    return Path(os.getenv("AURORA_SYSTEM_DB", DEFAULT_DB_PATH)).expanduser()


def _conectar() -> Optional[sqlite3.Connection]:
    """Conexão read-only; `None` quando o banco não existe ou não abre."""
    caminho = db_path()
    if not caminho.is_file():
        logger.debug("Banco do Smartlume ausente em %s.", caminho)
        return None
    try:
        conn = sqlite3.connect(f"file:{caminho}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        logger.warning("Banco do Smartlume ilegível (%s): %s", caminho, exc)
        return None


def _quando(bruto: Any) -> Optional[datetime]:
    """Timestamp do Smartlume ('YYYY-MM-DD HH:MM:SS', UTC-3) → datetime do fuso local."""
    texto = str(bruto or "").strip()
    if not texto:
        return None
    for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(texto, formato)
        except ValueError:
            continue
        return naive.replace(tzinfo=SMARTLUME_TZ).astimezone(storage.LOCAL_TZ)
    return None


def _numero(valor: Any) -> Optional[float]:
    """Converte para float ignorando NULL e lixo textual; negativo é ruído de sensor."""
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if numero != numero:  # NaN
        return None
    return max(0.0, numero)


def _linha(conn: sqlite3.Connection, sql: str) -> Optional[sqlite3.Row]:
    try:
        return conn.execute(sql).fetchone()
    except sqlite3.Error as exc:
        logger.debug("Consulta de métricas falhou: %s", exc)
        return None


def atual() -> Optional[Dict[str, Any]]:
    """
    Leitura mais recente do sistema, ou `None` quando não há banco/dado.

    Devolve `{'cpu','ram','temperatura','potencia','quando','muda','fonte'}`. `fonte`
    é `'crua'` (amostra do ciclo) ou `'media'` (média de 10 min); `muda` avisa que o
    número é uma média, para a fala não vender média como leitura instantânea.
    """
    conn = _conectar()
    if conn is None:
        return None
    try:
        crua = _linha(
            conn,
            "SELECT timestamp, cpu, ram, temperatura, potencia FROM sistema_info"
            " ORDER BY timestamp DESC LIMIT 1",
        )
        if crua is not None:
            dados = {
                "cpu": _numero(crua["cpu"]),
                "ram": _numero(crua["ram"]),
                "temperatura": _numero(crua["temperatura"]),
                "potencia": _numero(crua["potencia"]),
                "quando": _quando(crua["timestamp"]),
                "fonte": "crua",
            }
        else:
            media = _linha(
                conn,
                "SELECT timestamp, cpu_media, ram_media, temperatura_media, potencia_media"
                " FROM sistema_info_media ORDER BY timestamp DESC LIMIT 1",
            )
            if media is None:
                return None
            dados = {
                "cpu": _numero(media["cpu_media"]),
                "ram": _numero(media["ram_media"]),
                "temperatura": _numero(media["temperatura_media"]),
                "potencia": _numero(media["potencia_media"]),
                "quando": _quando(media["timestamp"]),
                "fonte": "media",
            }
    finally:
        conn.close()

    if all(dados[chave] is None for chave in ("cpu", "ram", "temperatura", "potencia")):
        return None

    momento = dados["quando"] or storage.now_local()
    dados["muda"] = dados["fonte"] == "media"
    dados["idade_min"] = max(0.0, (storage.now_local() - momento).total_seconds() / 60)
    return dados


# ==========================================
# FALA
# ==========================================

def _pct(valor: Optional[float]) -> Optional[str]:
    return None if valor is None else f"{round(valor)} por cento"


def _graus(valor: Optional[float]) -> Optional[str]:
    return None if valor is None else f"{round(valor)} graus"


def _watts(valor: Optional[float]) -> Optional[str]:
    if valor is None:
        return None
    texto = f"{valor:.1f}".replace(".", ",")
    if texto.endswith(",0"):
        texto = texto[:-2]
    return f"{texto} watts"


def _idade(dados: Dict[str, Any]) -> str:
    """Nota de idade do dado — só aparece quando a amostra não é deste minuto."""
    minutos = dados.get("idade_min") or 0.0
    if dados.get("muda"):
        return "É a média dos últimos dez minutos."
    if minutos <= 2:
        return ""
    if minutos <= AMOSTRA_VELHA_MIN:
        return f"É a última leitura, de {round(minutos)} minutos atrás."
    quando = dados.get("quando")
    if quando:
        if quando.date() == storage.now_local().date():
            return f"Atenção: a última leitura é de hoje às {quando.strftime('%H:%M')}."
        return f"Atenção: a última leitura é de {quando.strftime('%d/%m às %H:%M')}."
    return "Atenção: a última leitura é antiga."


def resumo_falado(dados: Dict[str, Any]) -> str:
    """Resumo completo: CPU, memória, temperatura e consumo."""
    partes = []
    pares = (
        ("O processador está em", _pct(dados.get("cpu"))),
        ("a memória em", _pct(dados.get("ram"))),
        ("a placa em", _graus(dados.get("temperatura"))),
        ("o consumo em", _watts(dados.get("potencia"))),
    )
    for prefixo, valor in pares:
        if valor:
            partes.append(f"{prefixo} {valor}")
    if not partes:
        return "Não consegui ler os dados do sistema agora."

    frase = partes[0] if len(partes) == 1 else ", ".join(partes[:-1]) + " e " + partes[-1]
    complemento = _idade(dados)
    return f"{frase.capitalize()}." + (f" {complemento}" if complemento else "")


def fala_por_metrica(dados: Dict[str, Any], metrica: str) -> str:
    """Fala de uma métrica só ("quanto está o processador?")."""
    nota = _idade(dados)
    if metrica == "cpu":
        fala = f"O processador está em {_pct(dados.get('cpu'))}."
    elif metrica == "ram":
        fala = f"A memória está em {_pct(dados.get('ram'))}."
    elif metrica == "temperatura":
        fala = f"A placa está em {_graus(dados.get('temperatura'))}."
    elif metrica == "potencia":
        fala = f"O consumo está em {_watts(dados.get('potencia'))}."
    else:
        return resumo_falado(dados)
    if not any(dados.get(chave) is not None for chave in ("cpu", "ram", "temperatura", "potencia")):
        return "Não consegui ler os dados do sistema agora."
    return f"{fala} {nota}".strip()


def fala() -> Optional[str]:
    """Leitura mais recente já formatada (usada por `/status`, se um dia couber lá)."""
    dados = atual()
    return resumo_falado(dados) if dados else None


# ==========================================
# PARSER LOCAL (pt-BR falado)
# ==========================================

import re  # noqa: E402 — mantido junto do bloco de parsing, como nos outros módulos

# O assunto precisa ser o **sistema**: "temperatura" sozinha continua sendo clima e
# "consumo" sozinho continua sendo a conta de energia das tomadas (insights).
_RE_SISTEMA = re.compile(
    r"\b(pi|orange\s*pi|servidor|maquininha|maquina|máquina|sistema|computador|"
    r"processador|cpu|placa|memoria|memória|ram|gpu)\b",
    re.IGNORECASE,
)
_RE_PERGUNTA = re.compile(
    r"\b(como|qual|quanto|quanta|quanto|ta|tá|esta|está|estao|estão|mostra|mostrar|"
    r"me\s+diz|status|situacao|situação|desempenho|saude|saúde|carregad[ao]|"
    r"esquentando|quente|usando|uso|consumindo|nivel|nível)\b",
    re.IGNORECASE,
)
_RE_CPU = re.compile(r"\b(cpu|processador|uso\s+de\s+cpu|carga)\b", re.IGNORECASE)
_RE_RAM = re.compile(r"\b(memoria|memória|ram)\b", re.IGNORECASE)
_RE_TEMP = re.compile(r"\b(temperatura|temp|calor|quente|esquentando|esquentou)\b", re.IGNORECASE)
_RE_POT = re.compile(r"\b(potencia|potência|consumo|consumindo|watts?|energia)\b", re.IGNORECASE)

# Pedidos que são de outra coisa e não podem cair aqui.
_RE_OUTRO_ASSUNTO = re.compile(
    r"\b(chover|chuva|previsao|previsão|clima|tempo\s+la\s+fora|la\s+fora|lá\s+fora|"
    r"quarto|sala|cozinha|ar\s+condicionado|tomada|lampada|lâmpada|luz|geladeira)\b",
    re.IGNORECASE,
)


def _metrica_pedida(texto: str) -> str:
    """Qual métrica a frase pede (ou 'tudo' quando ela quer o retrato geral)."""
    if _RE_CPU.search(texto) and not _RE_RAM.search(texto):
        return "cpu"
    if _RE_RAM.search(texto) and not _RE_CPU.search(texto):
        return "ram"
    if _RE_TEMP.search(texto) and not (_RE_CPU.search(texto) or _RE_RAM.search(texto)):
        return "temperatura"
    if _RE_POT.search(texto) and not re.search(r"\btomada|geladeira|energia\s+gasta\b", texto):
        return "potencia"
    return "tudo"


def parse_system_local(mensagem: str) -> Optional[str]:
    """
    Responde CPU/RAM/temperatura/potência do Orange Pi — `None` quando não é o assunto.

    Parser deliberadamente exigente: só casa quando a frase fala do **sistema**
    (pi, servidor, processador, cpu, memória, placa). Sem isso, "como está a
    temperatura?" voltaria a competir com o clima e o ar-condicionado.
    """
    texto = (mensagem or "").strip()
    if not texto or len(texto) > 160:
        return None
    if _RE_OUTRO_ASSUNTO.search(texto):
        return None
    if not _RE_SISTEMA.search(texto):
        return None
    if not _RE_PERGUNTA.search(texto) and not _RE_TEMP.search(texto):
        return None

    dados = atual()
    if dados is None:
        return SpokenError(
            "Não consegui ler os dados do sistema agora. O banco do Smartlume não respondeu."
        )
    return fala_por_metrica(dados, _metrica_pedida(texto))
