"""Insights da casa: energia, histórico e auditoria (#8, F4.2).

Quatro decisões de projeto:

1. **Nenhum número nasce em LLM.** Somatórios, diferenças, durações e conversões de fuso
   são Python puro (requisito explícito da spec). A LLM, quando ligada, recebe a frase
   pronta e só reescreve — e o texto dela é **verificado**: se algum número do template
   sumir, a frase do template volta. Número inventado em "gastei 40 kWh" é pior do que
   frase robótica.
2. **Consumo vem da estatística de longo prazo do `recorder`** (D-B=B), não de delta
   manual sobre histórico bruto: o HA já agrega `change` por hora e converte unidade
   (`units={"energy": "kWh"}`), incluindo reset de medidor. O que eu não delego é a
   **soma e o recorte de período** — isso é aritmética minha, auditável.
3. **Duração e horário usam histórico REST**, porque estatística não guarda "ficou
   ligado": `on/off` só existe em `/api/history/period`. Primeiro uso dessa rota no
   projeto.
4. **Comparação com ontem é no mesmo horário.** Comparar dia inteiro com dia em curso
   sempre responde "hoje está 90% menor" — verdadeiro e inútil.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from refatored import home_assistant, storage
from refatored.command_result import SpokenError
from refatored.kitchen import normalize
from refatored.storage import LOCAL_TZ, now_local, parse_iso_utc

logger = logging.getLogger(__name__)


def _flag(nome: str, padrao: str = "1") -> bool:
    return (os.getenv(nome, padrao) or padrao).strip().lower() in ("1", "true", "yes", "on")


def _int_env(nome: str, padrao: int, minimo: int = 1) -> int:
    try:
        return max(minimo, int(os.getenv(nome, str(padrao)) or padrao))
    except (TypeError, ValueError):
        return padrao


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_FILE = Path(
    (os.getenv("INSIGHTS_REGISTRY_FILE") or "").strip()
    or (_PROJECT_ROOT / "config" / "home_insights.json")
)

ENABLED = _flag("INSIGHTS_ENABLED", "1")
MAX_DAYS = _int_env("INSIGHTS_MAX_DAYS", 7)
CACHE_ENERGY_MIN = _int_env("INSIGHTS_ENERGY_CACHE_MINUTES", 10, 0)
CACHE_DURATION_MIN = _int_env("INSIGHTS_DURATION_CACHE_MINUTES", 30, 0)
CACHE_POWER_MIN = _int_env("INSIGHTS_POWER_CACHE_MINUTES", 1, 0)
LLM_PHRASING = _flag("INSIGHTS_LLM_PHRASING", "0")

DEFAULT_HIGH_POWER_WATTS = 500

# Estados que contam como "ligado" ao medir duração. Inclui os modos de climate.
ON_STATES = frozenset(
    {"on", "heat", "cool", "heat_cool", "auto", "dry", "fan_only", "playing", "open"}
)
OFF_STATES = frozenset({"off", "closed", "standby", "unavailable", "unknown", "idle", "paused"})

SENSOR_KINDS = ("energy", "power", "door", "on_off", "temperature")

# Nome do bloco no arquivo para cada tipo de sensor. O arquivo é escrito por gente, então
# aceitamos tanto "energy_sensors" quanto "energy".
_BLOCOS = {
    "energy": "energy_sensors",
    "power": "power_sensors",
    "door": "door_sensors",
    "on_off": "on_off_entities",
    "temperature": "temperature_sensors",
}

_lock = threading.RLock()
_ultima: Dict[str, Any] = {"tipo": None, "quando": 0.0, "detalhe": {}}
_CONTEXTO_TTL = 120.0


# ==========================================
# REGISTRO DE SENSORES (ARQUIVO)
# ==========================================

def _registro_vazio() -> Dict[str, Any]:
    return {tipo: {} for tipo in SENSOR_KINDS} | {"high_power_watts": DEFAULT_HIGH_POWER_WATTS}


def load_registry(path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Lê `config/home_insights.json`. Ausente é estado normal: sem registro, a Aurora
    diz que não tem sensores cadastrados em vez de sair caçando `sensor.*`.
    """
    arquivo = Path(path) if path is not None else REGISTRY_FILE
    registro = _registro_vazio()

    try:
        if not arquivo.is_file():
            logger.info("Sem registro de sensores em %s.", arquivo)
            return registro
        bruto = json.loads(arquivo.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        logger.warning("Registro de sensores inválido (%s); nenhum sensor carregado.", exc)
        return registro
    except OSError as exc:
        logger.warning("Não consegui ler %s: %s", arquivo, exc)
        return registro

    if not isinstance(bruto, dict):
        logger.warning("Registro de sensores deve ser um objeto JSON.")
        return registro

    for tipo in SENSOR_KINDS:
        bloco = bruto.get(_BLOCOS[tipo])
        if bloco is None:
            bloco = bruto.get(tipo)
        if bloco is None:
            continue
        if not isinstance(bloco, dict):
            logger.warning("Bloco '%s' do registro deve ser um objeto nome → entity_id.", tipo)
            continue
        for nome, entity_id in bloco.items():
            entity = str(entity_id or "").strip()
            if not entity:
                logger.warning("Sensor '%s' (%s) ignorado: entity_id vazio.", nome, tipo)
                continue
            if "/" in entity or " " in entity:
                logger.warning("Sensor '%s' (%s) ignorado: entity_id '%s' inválido.", nome, tipo, entity)
                continue
            registro[tipo][str(nome).strip()] = entity

    try:
        registro["high_power_watts"] = max(
            1.0, float(bruto.get("high_power_watts", DEFAULT_HIGH_POWER_WATTS))
        )
    except (TypeError, ValueError):
        logger.warning("'high_power_watts' inválido; usando %s W.", DEFAULT_HIGH_POWER_WATTS)
    return registro


_registry_cache: Dict[str, Any] = {"path": None, "mtime": None, "registry": {}}


def registry(force: bool = False) -> Dict[str, Any]:
    arquivo = REGISTRY_FILE
    with _lock:
        try:
            mtime = Path(arquivo).stat().st_mtime
        except OSError:
            mtime = None
        if (
            not force
            and _registry_cache["path"] == str(arquivo)
            and _registry_cache["mtime"] == mtime
        ):
            return _registry_cache["registry"]
        carregado = load_registry(arquivo)
        _registry_cache.update(path=str(arquivo), mtime=mtime, registry=carregado)
        return carregado


def _entity_for(tipo: str, alvo: str) -> Optional[str]:
    """Resolve 'ar-condicionado' → entity_id dentro do tipo pedido."""
    sensores = registry().get(tipo) or {}
    if not sensores:
        return None
    candidato = normalize(alvo or "")
    if not candidato:
        return None
    for nome, entity in sensores.items():
        if candidato == normalize(nome) or candidato == normalize(entity):
            return entity
    tokens = {t for t in candidato.split() if len(t) > 2}
    if not tokens:
        return None
    melhor, score_melhor, empate = None, 0, False
    for nome, entity in sensores.items():
        alvo_norm = set(normalize(f"{nome} {entity.split('.')[-1]}").split())
        score = len(tokens & alvo_norm)
        if score > score_melhor:
            melhor, score_melhor, empate = entity, score, False
        elif score == score_melhor and score > 0:
            empate = True
    return melhor if melhor and not empate else None


def _nomes_do_tipo(tipo: str) -> List[str]:
    return list((registry().get(tipo) or {}).keys())


# ==========================================
# CACHE
# ==========================================

def _cache_get(chave: str) -> Optional[Any]:
    if not storage.ensure_schema():
        return None
    try:
        with storage.connect() as conn:
            linha = conn.execute(
                "SELECT value_json, computed_at FROM insights_cache WHERE key = ?", (chave,)
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 — cache é otimização, nunca requisito
        logger.debug("Falha ao ler cache de insights: %s", exc)
        return None
    if linha is None:
        return None
    return {"valor": linha["value_json"], "quando": linha["computed_at"]}


def _cache_put(chave: str, valor: Any) -> None:
    if not storage.ensure_schema():
        return
    try:
        with storage.connect() as conn:
            conn.execute(
                "INSERT INTO insights_cache (key, value_json, computed_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,"
                " computed_at = excluded.computed_at",
                (chave, json.dumps(valor, default=str), storage.utc_now_iso()),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha ao gravar cache de insights: %s", exc)


def _cache_valido(linha: Dict[str, Any], ttl_min: int) -> bool:
    if not linha or ttl_min <= 0:
        return False
    try:
        quando = parse_iso_utc(linha["quando"])
    except Exception:  # noqa: BLE001
        return False
    return (datetime.now(timezone.utc) - quando).total_seconds() < ttl_min * 60


def clear_cache() -> int:
    if not storage.ensure_schema():
        return 0
    try:
        with storage.connect() as conn:
            apagadas = conn.execute("DELETE FROM insights_cache").rowcount
            conn.commit()
        return int(apagadas or 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha ao limpar cache de insights: %s", exc)
        return 0


# ==========================================
# PERÍODOS (FUSO LOCAL)
# ==========================================

def hoje() -> Tuple[datetime, datetime]:
    agora = now_local()
    inicio = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    return inicio, agora


def ontem() -> Tuple[datetime, datetime]:
    inicio_hoje, _ = hoje()
    inicio = inicio_hoje - timedelta(days=1)
    return inicio, inicio_hoje


def mesmo_horario_ontem() -> Tuple[datetime, datetime]:
    """Recorte de ontem com a mesma duração do dia de hoje até agora."""
    inicio_hoje, agora = hoje()
    duracao = agora - inicio_hoje
    inicio = inicio_hoje - timedelta(days=1)
    return inicio, inicio + duracao


def _offset_em_horas_inteiras() -> bool:
    deslocamento = LOCAL_TZ.utcoffset(datetime.now(timezone.utc))
    if deslocamento is None:
        return True
    segundos = deslocamento.total_seconds()
    return segundos % 3600 == 0


# ==========================================
# ESTATÍSTICA (ENERGIA)
# ==========================================

def statistics(
    entity_ids: List[str],
    inicio: datetime,
    fim: datetime,
    *,
    period: str = "hour",
    types: Tuple[str, ...] = ("change",),
    units: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """
    `recorder/statistics_during_period` via WebSocket. `None` = não deu para saber.

    Estatística de longo prazo exige token de administrador e sensor com `state_class`
    (`total`/`total_increasing`) — sensor sem estatística devolve mapa vazio, e isso é
    tratado como "não sei", nunca como consumo zero.
    """
    if not entity_ids:
        return None
    try:
        ws = home_assistant.ws_connect()
    except home_assistant.HAWebSocketError as exc:
        logger.warning("Estatística indisponível: %s", exc)
        return None

    payload: Dict[str, Any] = {
        "type": "recorder/statistics_during_period",
        "start_time": home_assistant.start_utc_iso(inicio),
        "end_time": home_assistant.start_utc_iso(fim),
        "statistic_ids": list(entity_ids),
        "period": period,
        "types": list(types),
    }
    if units:
        payload["units"] = units

    try:
        resultado = home_assistant.ws_command(ws, payload)
    except home_assistant.HAWebSocketError as exc:
        logger.warning("Consulta de estatística falhou: %s", exc)
        return None
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass

    if not isinstance(resultado, dict):
        logger.warning("Estatística devolveu formato inesperado.")
        return None
    return resultado


def _inicio_bucket(item: Dict[str, Any]) -> Optional[datetime]:
    """`start` vem em milissegundos desde a época (API atual do HA)."""
    valor = item.get("start")
    if valor is None:
        return None
    try:
        if isinstance(valor, (int, float)):
            return datetime.fromtimestamp(float(valor) / 1000.0, tz=timezone.utc)
        return parse_iso_utc(str(valor))
    except Exception:  # noqa: BLE001
        return None


def soma_consumo(
    buckets: List[Dict[str, Any]],
    inicio: datetime,
    fim: datetime,
) -> Dict[str, Any]:
    """
    Soma o `change` dos buckets que caem dentro do período local.

    Bucket que começa antes do início do período é **descartado**: ele cobre tempo de
    antes da meia-noite e inflaria o total. Só faz sentido porque `period="hour"` e o
    fuso local tem deslocamento de hora inteira — com meia hora de deslocamento, o
    recorte seria aproximado, e a função marca `exato=False` nesse caso.
    """
    total = 0.0
    usados = 0
    lidos = 0
    for item in buckets or []:
        if not isinstance(item, dict):
            continue
        quando_utc = _inicio_bucket(item)
        if quando_utc is None:
            continue
        quando = quando_utc.astimezone(LOCAL_TZ)
        if quando < inicio or quando >= fim:
            continue
        lidos += 1
        valor = item.get("change")
        try:
            total += float(valor)
            usados += 1
        except (TypeError, ValueError):
            continue
    return {
        "kwh": round(total, 3),
        "buckets": lidos,
        "usados": usados,
        "exato": _offset_em_horas_inteiras(),
    }


def consumo_energia(
    alvo: str, inicio: datetime, fim: datetime
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Consumo (kWh) do período. Devolve `(dados, erro_falado)` — um dos dois é `None`.
    """
    entity = _entity_for("energy", alvo)
    if entity is None:
        nomes = _nomes_do_tipo("energy")
        if not nomes:
            return None, (
                "Não tenho nenhum sensor de energia cadastrado. Ele fica no registro de "
                "sensores, em config."
            )
        return None, f"Não achei um sensor de energia para '{alvo}'. Tenho: {', '.join(nomes)}."

    chave = f"energia:{entity}:{inicio.isoformat()}:{fim.isoformat()}"
    em_cache = _cache_get(chave)
    if _cache_valido(em_cache, CACHE_ENERGY_MIN):
        try:
            guardado = json.loads(em_cache["valor"])
        except (TypeError, ValueError):
            guardado = None
        if isinstance(guardado, dict) and "kwh" in guardado:
            return guardado, None

    dados = statistics([entity], inicio, fim, units={"energy": "kWh"})
    if dados is None:
        return None, "Não consegui falar com o Home Assistant para pegar a energia agora."

    buckets = dados.get(entity)
    if not buckets:
        return None, (
            f"O Home Assistant não tem estatística de longo prazo para {entity}. Isso "
            "acontece quando o sensor não declara state_class de total ou a estatística "
            "está desligada no recorder."
        )

    soma = soma_consumo(buckets, inicio, fim)
    resultado = {"entity_id": entity, "alvo": alvo, "inicio": inicio.isoformat(),
                 "fim": fim.isoformat(), **soma}
    _cache_put(chave, resultado)
    return resultado, None


# ==========================================
# HISTÓRICO (DURAÇÃO E HORÁRIOS)
# ==========================================

def _amostras(alvo_e_entity: Tuple[str, str], inicio: datetime, fim: datetime):
    alvo, entity = alvo_e_entity
    amostras = home_assistant.history_period(entity, inicio, fim)
    if amostras is None:
        return None, f"Não consegui ler o histórico de {entity} agora."
    return amostras, None


def _parse_amostra(amostra: Dict[str, Any]) -> Optional[Tuple[datetime, str]]:
    try:
        quando = parse_iso_utc(amostra.get("when"))
    except Exception:  # noqa: BLE001
        return None
    estado = normalize(str(amostra.get("state", "")))
    return quando, estado


def duracao_ligado(
    alvo: str, inicio: datetime, fim: datetime
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Quanto tempo a entidade ficou ligada dentro do período (segundos).

    O estado de uma amostra vale até a amostra seguinte; o último vale até o fim do
    período. Faixas são recortadas nas bordas — nada de contar tempo de antes do período.
    """
    entity = _entity_for("on_off", alvo) or _entity_for("door", alvo) or _entity_for("power", alvo)
    if entity is None:
        nomes = _nomes_do_tipo("on_off") + _nomes_do_tipo("door")
        if not nomes:
            return None, "Não tenho nenhum aparelho cadastrado para medir tempo ligado."
        return None, f"Não achei '{alvo}' para medir tempo ligado. Tenho: {', '.join(nomes)}."

    chave = f"duracao:{entity}:{inicio.isoformat()}:{fim.isoformat()}"
    em_cache = _cache_get(chave)
    if _cache_valido(em_cache, CACHE_DURATION_MIN):
        try:
            guardado = json.loads(em_cache["valor"])
        except (TypeError, ValueError):
            guardado = None
        if isinstance(guardado, dict) and "segundos" in guardado:
            return guardado, None

    amostras, erro = _amostras((alvo, entity), inicio, fim)
    if erro:
        return None, erro
    if not amostras:
        return None, f"Não tenho nenhum registro de {entity} nesse período."

    pontos = [p for p in (_parse_amostra(a) for a in amostras) if p is not None]
    if not pontos:
        return None, f"O histórico de {entity} veio sem horário utilizável."

    total = 0.0
    coberto = 0.0
    ligado = False
    cursor: Optional[datetime] = None
    for quando_utc, estado in pontos:
        quando = quando_utc.astimezone(inicio.tzinfo or LOCAL_TZ)
        if quando > fim:
            break
        if quando < inicio:
            ligado = estado in ON_STATES
            cursor = inicio
            continue
        if cursor is not None:
            trecho = max(0.0, (quando - cursor).total_seconds())
            coberto += trecho
            if ligado:
                total += trecho
        ligado = estado in ON_STATES
        cursor = quando
    if cursor is not None:
        trecho = max(0.0, (fim - cursor).total_seconds())
        coberto += trecho
        if ligado:
            total += trecho

    periodo = max(1.0, (fim - inicio).total_seconds())
    resultado = {
        "entity_id": entity,
        "alvo": alvo,
        "segundos": round(total),
        "cobertura": round(min(1.0, coberto / periodo), 2),
    }
    _cache_put(chave, resultado)
    return resultado, None


def transicoes_para_ligado(
    alvo: str, inicio: datetime, fim: datetime
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Horários (locais) em que a entidade passou a 'ligado/aberto' no período."""
    entity = _entity_for("door", alvo) or _entity_for("on_off", alvo)
    if entity is None:
        nomes = _nomes_do_tipo("door")
        if not nomes:
            return None, (
                "Não tenho nenhuma porta ou sensor de abertura cadastrado. Eles ficam no "
                "registro de sensores, em config."
            )
        return None, f"Não achei '{alvo}' nas portas cadastradas. Tenho: {', '.join(nomes)}."

    amostras, erro = _amostras((alvo, entity), inicio, fim)
    if erro:
        return None, erro
    if amostras is None:
        return None, f"Não consegui ler o histórico de {entity} agora."

    pontos = [p for p in (_parse_amostra(a) for a in amostras) if p is not None]
    if not pontos:
        return None, f"O histórico de {entity} veio sem horário utilizável."

    horarios: List[datetime] = []
    anterior: Optional[str] = None
    for quando_utc, estado in pontos:
        quando = quando_utc.astimezone(LOCAL_TZ)
        if quando < inicio:
            anterior = estado
            continue
        if quando >= fim:
            break
        if estado in ON_STATES and anterior not in ON_STATES:
            horarios.append(quando)
        anterior = estado

    return {"entity_id": entity, "alvo": alvo, "horarios": horarios, "aberturas": len(horarios)}, None


def potencia_agora() -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """Sensores de potência acima do limiar configurado, agora."""
    sensores = registry().get("power") or {}
    if not sensores:
        return None, (
            "Não tenho nenhum sensor de potência cadastrado. Eles ficam no registro de "
            "sensores, em config."
        )

    em_cache = _cache_get("potencia:agora")
    if _cache_valido(em_cache, CACHE_POWER_MIN):
        try:
            guardado = json.loads(em_cache["valor"])
        except (TypeError, ValueError):
            guardado = None
        if isinstance(guardado, list):
            return guardado, None

    estados = home_assistant.fetch_all_states()
    if estados is None:
        return None, "Não consegui consultar os sensores de potência agora."

    limiar = float(registry().get("high_power_watts") or DEFAULT_HIGH_POWER_WATTS)
    altos: List[Dict[str, Any]] = []
    for nome, entity in sensores.items():
        snapshot = estados.get(entity)
        if not snapshot:
            continue
        valor = _numero(snapshot.get("state"))
        if valor is None:
            continue
        unidade = str((snapshot.get("attributes") or {}).get("unit_of_measurement") or "W").lower()
        watts = valor * 1000 if unidade == "kw" else valor
        if watts > limiar:
            altos.append({"nome": nome, "entity_id": entity, "watts": round(watts)})

    altos.sort(key=lambda item: item["watts"], reverse=True)
    _cache_put("potencia:agora", altos)
    return altos, None


def _numero(valor: Any) -> Optional[float]:
    try:
        return float(str(valor).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


# ==========================================
# FRASES (TEMPLATES)
# ==========================================

def falar_kwh(valor: float) -> str:
    texto = f"{valor:.1f}".replace(".", ",")
    if texto.endswith(",0"):
        texto = f"{int(round(valor))}"
    return f"{texto} kWh"


def falar_horario(momento: datetime) -> str:
    return f"{momento.hour}h{momento.minute:02d}"


def falar_duracao(segundos: float) -> str:
    total_min = int(round(segundos / 60))
    horas, minutos = divmod(total_min, 60)
    if horas and minutos:
        return f"{horas} hora{'s' if horas > 1 else ''} e {minutos} minuto{'s' if minutos > 1 else ''}"
    if horas:
        return f"{horas} hora{'s' if horas > 1 else ''}"
    if minutos:
        return f"{minutos} minuto{'s' if minutos > 1 else ''}"
    return "menos de um minuto"


def _periodo_falado(inicio: datetime, fim: datetime) -> str:
    inicio_hoje, _ = hoje()
    if inicio.date() == inicio_hoje.date():
        return "hoje"
    if inicio.date() == (inicio_hoje - timedelta(days=1)).date():
        return "ontem"
    return f"de {inicio.day}/{inicio.month}"


def _de(alvo: str) -> str:
    """'consumo de casa' / 'consumo de ar-condicionado' — evita artigo chutado."""
    return f"de {alvo}" if alvo else "da casa"


def frase_energia(alvo: str, inicio: datetime, fim: datetime, dados: Dict[str, Any]) -> str:
    quando = _periodo_falado(inicio, fim)
    consumo = falar_kwh(dados["kwh"])
    if dados["kwh"] <= 0:
        return f"{quando.capitalize()} não registrei consumo {_de(alvo)}: {consumo}."
    if not dados.get("exato", True):
        return (
            f"{quando.capitalize()} o consumo {_de(alvo)} foi de mais ou menos {consumo}, "
            "com base nas leituras que tenho."
        )
    return f"{quando.capitalize()} o consumo {_de(alvo)} foi de {consumo}."


def frase_comparacao(
    alvo: str, hoje_dados: Dict[str, Any], ontem_dados: Dict[str, Any]
) -> str:
    atual = hoje_dados["kwh"]
    anterior = ontem_dados["kwh"]
    agora_txt = falar_kwh(atual)
    antes_txt = falar_kwh(anterior)
    if anterior <= 0 and atual <= 0:
        return f"Nem hoje nem ontem no mesmo horário registrei consumo {_de(alvo)}."
    if anterior <= 0:
        return (
            f"Hoje o consumo {_de(alvo)} está em {agora_txt}; ontem, nesse horário, não havia "
            "registro."
        )
    variacao = (atual - anterior) / anterior * 100
    if abs(variacao) < 1:
        return f"Praticamente igual a ontem: {agora_txt} agora contra {antes_txt} ontem."
    sentido = "acima" if variacao > 0 else "abaixo"
    pct = f"{abs(variacao):.0f}"
    return (
        f"Hoje o consumo {_de(alvo)} está {pct}% {sentido} de ontem no mesmo horário: "
        f"{agora_txt} contra {antes_txt}."
    )


def frase_potencia(altos: List[Dict[str, Any]]) -> str:
    limiar = int(registry().get("high_power_watts") or DEFAULT_HIGH_POWER_WATTS)
    if not altos:
        return f"Agora não tem nada acima de {limiar} watts."
    primeiro = altos[0]
    texto = (
        f"Tem: {primeiro['nome']} está puxando "
        f"{primeiro['watts']:,} watts".replace(",", ".")
    )
    if len(altos) > 1:
        outros = ", ".join(item["nome"] for item in altos[1:])
        texto += f". Também acima do limiar: {outros}"
    return texto + f". O limiar é de {limiar:,} watts.".replace(",", ".")


def frase_transicoes(alvo: str, inicio: datetime, dados: Dict[str, Any]) -> str:
    quando = _periodo_falado(inicio, inicio + timedelta(minutes=1))
    horarios = dados["horarios"]
    if not horarios:
        return f"{quando.capitalize()} {alvo} não abriu nenhuma vez."
    if len(horarios) == 1:
        return f"{quando.capitalize()} {alvo} abriu uma vez, às {falar_horario(horarios[0])}."
    lista = ", ".join(falar_horario(h) for h in horarios[:-1])
    ultimo = falar_horario(horarios[-1])
    return (
        f"{quando.capitalize()} {alvo} abriu {len(horarios)} vezes: {lista} e {ultimo}. "
        f"A última foi às {ultimo}."
    )


def frase_duracao(alvo: str, inicio: datetime, dados: Dict[str, Any]) -> str:
    quando = _periodo_falado(inicio, inicio + timedelta(minutes=1))
    if dados["segundos"] <= 0:
        return f"{quando.capitalize()} {alvo} não ficou ligado."
    texto = f"{quando.capitalize()} {alvo} ficou ligado {falar_duracao(dados['segundos'])}"
    if dados.get("cobertura", 1.0) < 0.9:
        texto += ", com base nas leituras que tenho"
    return texto + "."


# ==========================================
# LLM OPCIONAL (SÓ REESCREVE)
# ==========================================

_RE_NUMERO = re.compile(r"\d+(?:[.,]\d+)?")


def _numeros(texto: str) -> set:
    return {m.group(0).replace(".", ",") for m in _RE_NUMERO.finditer(texto or "")}


def redigir(frase: str) -> str:
    """
    Reescreve a frase com a LLM **sem perder número**. Se `INSIGHTS_LLM_PHRASING` estiver
    desligado, ou se qualquer número do template desaparecer, devolve o template.

    O guard é o ponto: a LLM existe aqui para soar natural, não para calcular.
    """
    if not LLM_PHRASING or not (frase or "").strip():
        return frase

    try:
        from refatored.intent_router import chamar_modelo  # import tardio: evita ciclo
    except Exception:  # noqa: BLE001
        logger.debug("Redação por LLM indisponível; usando o template.")
        return frase

    instrucao = (
        "Reescreva a frase a seguir em português do Brasil, falada, curta e natural. "
        "REGRAS: mantenha TODOS os números exatamente como estão (não arredonde, não "
        "calcule, não acrescente número novo); não invente informação; no máximo duas "
        "frases; responda apenas a frase reescrita."
    )
    try:
        resposta = chamar_modelo("flash", instrucao, frase, timeout=8)
    except Exception as exc:  # noqa: BLE001
        logger.debug("LLM não redigiu a frase (%s); usando o template.", exc)
        return frase

    if not isinstance(resposta, str) or not resposta.strip():
        return frase
    texto = resposta.strip().replace("\n", " ")
    if len(texto) > len(frase) * 2 + 60:
        logger.debug("LLM devolveu texto longo demais; usando o template.")
        return frase
    faltando = _numeros(frase) - _numeros(texto)
    if faltando:
        logger.warning(
            "Redação descartada: números ausentes (%s). Usando o template.", sorted(faltando)
        )
        return frase
    return texto


# ==========================================
# PARSER LOCAL
# ==========================================

_RE_ENERGIA = re.compile(r"\b(energia|kwh|quilowatt|consumo|consumiu|gastei|gastou|gastando)\b")
_RE_POTENCIA = re.compile(r"\b(potencia|watts?|gastando muito|puxando)\b")
_RE_ABERTURA = re.compile(r"\b(que horas|quando|a que horas)\b.*\b(abriu|abre|fechou|fecha|passou)\b")
_RE_TEMPO_LIGADO = re.compile(
    r"\b(quanto tempo|quantas horas|por quanto tempo)\b.*\b(ligad\w*|ligou|ficou|abert\w*|usou|rodou)"
    r"|\b(ligad\w*|ligou|ficou|usou|rodou)\b.*\b(quanto tempo|quantas horas)\b"
)
_RE_HOJE = re.compile(r"\bhoje\b")
_RE_ONTEM = re.compile(r"\bontem\b")
# Cuidado com `\b` depois de radical: "\bcomparad\b" não casa "comparado".
_RE_COMPARACAO = re.compile(
    r"\bcompar\w*\b|\bcontra\b|\bdiferenc\w*\b|\ba mais\b|\ba menos\b"
)
_RUIDO_ALVO = frozenset(
    {
        "comparado", "comparada", "comparacao", "comparar", "contra", "hoje", "ontem",
        "agora", "consumo", "energia", "gastando", "gastei", "gastou", "consumiu", "total",
        "aparelho", "algum", "alguma", "tem", "que", "esta", "estao", "diferenca", "mais",
        "menos", "de", "do", "da", "dos", "das", "o", "a", "os", "as", "no", "na", "em",
        "e", "por", "para", "pra", "meu", "minha",
    }
)

_RE_ALVO = re.compile(
    r"\b(?:o|a|do|da|de|pelo|pela|no|na)\s+([a-z0-9 ]{3,40}?)(?:\s+(?:hoje|ontem|agora|ficou|esta|consumiu|gastou|abriu|ligado|ligou)\b|$)"
)


def _alvo_da_frase(texto: str, tipo_padrao: str) -> str:
    """Extrai o que foi pedido: nome do sensor conhecido ou o recorte de 'do <alvo>'."""
    norm = normalize(texto)
    candidatos = set()
    for tipo in SENSOR_KINDS:
        for nome in registry().get(tipo) or {}:
            candidatos.add(normalize(nome))
    for nome in sorted(candidatos, key=len, reverse=True):
        if nome and nome in norm:
            return nome
    achado = _RE_ALVO.search(norm)
    if achado:
        recorte = " ".join(
            palavra for palavra in achado.group(1).split() if palavra not in _RUIDO_ALVO
        ).strip()
        if recorte:
            return recorte
    return tipo_padrao


def _marcar_contexto(tipo: str, detalhe: Dict[str, Any]) -> None:
    with _lock:
        _ultima.update(tipo=tipo, quando=time.monotonic(), detalhe=detalhe)


def _contexto(tipo: str) -> Optional[Dict[str, Any]]:
    with _lock:
        if _ultima.get("tipo") != tipo:
            return None
        if time.monotonic() - float(_ultima.get("quando") or 0) > _CONTEXTO_TTL:
            return None
        return dict(_ultima.get("detalhe") or {})


def parse_insights_local(mensagem: str) -> Optional[str]:
    """
    Responde perguntas de energia/histórico. `None` = não é comigo.

    Reconhece também as continuações curtas ("e ontem?", "e hoje?"), que só valem se a
    última pergunta foi de energia — fora de contexto, "e ontem?" não é nada.
    """
    if not mensagem or not mensagem.strip() or not ENABLED:
        return None

    norm = normalize(mensagem)

    # Continuação curta ancorada na pergunta anterior.
    curta = re.fullmatch(r"(?:e |e o |e a )?(?:ontem|hoje)\??", norm.strip())
    if curta:
        contexto = _contexto("energia")
        if not contexto:
            return None
        alvo = contexto.get("alvo") or "casa"
        inicio, fim = (ontem() if "ontem" in norm else hoje())
        return _responder_energia(alvo, inicio, fim)

    if _RE_POTENCIA.search(norm) and re.search(r"\b(agora|neste momento|no momento)\b", norm):
        altos, erro = potencia_agora()
        if erro:
            return SpokenError(erro)
        return redigir(frase_potencia(altos))

    if _RE_ABERTURA.search(norm):
        alvo = _alvo_da_frase(mensagem, "porta")
        inicio, fim = (ontem() if _RE_ONTEM.search(norm) else hoje())
        dados, erro = transicoes_para_ligado(alvo, inicio, fim)
        if erro:
            return SpokenError(erro)
        return redigir(frase_transicoes(alvo, inicio, dados))

    if _RE_TEMPO_LIGADO.search(norm):
        alvo = _alvo_da_frase(mensagem, "")
        inicio, fim = (ontem() if _RE_ONTEM.search(norm) else hoje())
        dados, erro = duracao_ligado(alvo, inicio, fim)
        if erro:
            return SpokenError(erro)
        return redigir(frase_duracao(alvo, inicio, dados))

    if _RE_ENERGIA.search(norm):
        alvo = _alvo_da_frase(mensagem, "casa")
        if _RE_COMPARACAO.search(norm) or (_RE_HOJE.search(norm) and _RE_ONTEM.search(norm)):
            ontem_dados, erro = consumo_energia(alvo, *mesmo_horario_ontem())
            if erro:
                return SpokenError(erro)
            hoje_dados, erro = consumo_energia(alvo, *hoje())
            if erro:
                return SpokenError(erro)
            _marcar_contexto("energia", {"alvo": alvo})
            return redigir(frase_comparacao(alvo, hoje_dados, ontem_dados))
        inicio, fim = (ontem() if _RE_ONTEM.search(norm) else hoje())
        return _responder_energia(alvo, inicio, fim)

    return None


def _responder_energia(alvo: str, inicio: datetime, fim: datetime) -> str:
    dados, erro = consumo_energia(alvo, inicio, fim)
    if erro:
        return SpokenError(erro)
    _marcar_contexto("energia", {"alvo": alvo})
    return redigir(frase_energia(alvo, inicio, fim, dados))


# ==========================================
# STATUS / CICLO DE VIDA
# ==========================================

def status() -> Dict[str, Any]:
    registro = registry()
    return {
        "enabled": ENABLED,
        "llm_phrasing": LLM_PHRASING,
        "energy": len(registro.get("energy") or {}),
        "power": len(registro.get("power") or {}),
        "door": len(registro.get("door") or {}),
        "on_off": len(registro.get("on_off") or {}),
        "high_power_watts": registro.get("high_power_watts"),
        "registry_file": str(REGISTRY_FILE),
        "total": sum(len(registro.get(t) or {}) for t in SENSOR_KINDS),
    }


def status_line() -> str:
    info = status()
    if not info["enabled"]:
        return "Insights: desligados"
    if not info["total"]:
        return "Insights: nenhum sensor cadastrado"
    return (
        f"Insights: {info['energy']} energia, {info['power']} potência, "
        f"{info['door']} porta(s), {info['on_off']} liga/desliga"
        + (" · frase por LLM" if info["llm_phrasing"] else "")
    )


def start() -> bool:
    if not ENABLED:
        logger.info("Insights desligados (INSIGHTS_ENABLED=0).")
        return False
    info = status()
    if not info["total"]:
        logger.info("Insights ativos, mas sem sensores em %s.", REGISTRY_FILE)
    else:
        logger.info(
            "Insights ativos: %d sensor(es) (%s).",
            info["total"],
            ", ".join(
                f"{info[k]} {rotulo}"
                for k, rotulo in (
                    ("energy", "energia"),
                    ("power", "potência"),
                    ("door", "porta"),
                    ("on_off", "liga/desliga"),
                )
                if info[k]
            ),
        )
    return True


# ==========================================
# TELEGRAM
# ==========================================

def register_telegram_commands() -> None:
    """`/insights <pergunta>` reaproveita exatamente o mesmo parser da voz."""
    from refatored import telegram_bot

    def _insights(_chat_id: str, args: str, _ctx: dict) -> str:
        pergunta = (args or "").strip()
        if not pergunta:
            return (
                "Pergunte, por exemplo:\\n"
                "/insights quanto gastei de energia hoje\\n"
                "/insights como está o consumo comparado a ontem\\n"
                "/insights tem algum aparelho gastando muito agora\\n"
                "/insights quanto tempo o ar-condicionado ficou ligado ontem\\n"
                "/insights que horas a porta da frente abriu hoje"
            )
        resposta = parse_insights_local(pergunta)
        if resposta is None:
            return "Não entendi a pergunta. Tente uma das formas do /insights sem argumento."
        return str(resposta)

    telegram_bot.register_command("insights", _insights)


# ==========================================
# AUTOTESTE / CLI
# ==========================================

def _selftest() -> int:
    print("sensores:", {k: v for k, v in status().items() if k in ("energy", "power", "door", "on_off")})

    # Aritmética pura: soma de buckets, recorte e reset de medidor.
    inicio = datetime(2026, 11, 27, 0, 0, tzinfo=LOCAL_TZ)
    buckets = [
        {"start": int((inicio - timedelta(hours=1)).timestamp() * 1000), "change": 99.0},  # antes
        {"start": int(inicio.timestamp() * 1000), "change": 0.5},
        {"start": int((inicio + timedelta(hours=1)).timestamp() * 1000), "change": 0.75},
        {"start": int((inicio + timedelta(hours=2)).timestamp() * 1000), "change": None},
    ]
    print("soma:", soma_consumo(buckets, inicio, inicio + timedelta(hours=3)))

    print("kWh:", falar_kwh(4.2), "|", falar_kwh(10.0))
    print("duração:", falar_duracao(5 * 3600 + 20 * 60), "|", falar_duracao(59), "|", falar_duracao(20))
    print("horário:", falar_horario(datetime(2026, 11, 27, 7, 5, tzinfo=LOCAL_TZ)))

    print("comparação:", frase_comparacao("casa", {"kwh": 3.1}, {"kwh": 3.5}))
    print("comparação (ontem zero):", frase_comparacao("casa", {"kwh": 1.0}, {"kwh": 0.0}))
    print("energia hoje:", frase_energia("casa", *hoje(), {"kwh": 4.2, "exato": True}))
    print("energia ontem:", frase_energia("ar-condicionado", ontem()[0], ontem()[1], {"kwh": 9.8, "exato": True}))
    print("duração frase:", frase_duracao("ar-condicionado", ontem()[0], {"segundos": 5 * 3600 + 20 * 60, "cobertura": 1.0}))
    print("transições:", frase_transicoes("porta da frente", hoje()[0], {"horarios": [
        datetime(2026, 11, 27, 7, 12, tzinfo=LOCAL_TZ),
        datetime(2026, 11, 27, 15, 40, tzinfo=LOCAL_TZ),
    ]}))
    print("potência:", frase_potencia([{"nome": "ar-condicionado", "watts": 1240}]))
    print("guard de números:", _numeros("consumiu 4,2 kWh contra 3,5"), "->", _numeros("gastou 4,2 kWh e 3,5"))
    print("guard pega perda:", _numeros("consumiu 4,2 kWh") - _numeros("gastou bastante"))
    print("parsers alheios:", [parse_insights_local(f) for f in (
        "toca música", "que horas são", "quanto é 200 gramas de farinha em xícaras",
        "quais avisos estão ligados", "coloca leite na lista",
    )])
    print("selftest ok")
    return 0


def _cli() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Insights da casa (#8).")
    parser.add_argument("--selftest", action="store_true", help="autoteste da aritmética e das frases")
    parser.add_argument("--status", action="store_true", help="sensores cadastrados")
    parser.add_argument("--say", metavar="FRASE", help="interpreta uma pergunta")
    args = parser.parse_args()

    if args.selftest:
        return _selftest()
    if args.status:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if args.say:
        print(parse_insights_local(args.say))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
