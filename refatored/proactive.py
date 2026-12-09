"""Avisos proativos por eventos da casa (#3, F4.1).

Quatro decisões de projeto:

1. **WebSocket do Home Assistant é o transporte, REST é a contingência.** Assinar
   `state_changed` dá reação imediata a mudança de estado, como a especificação pede.
   Mas evento só chega quando algo *muda*: "a porta está aberta há 10 minutos" não gera
   evento nenhum durante esses 10 minutos. Por isso o motor tem duas pernas — os eventos
   atualizam o cache e marcam desde quando a condição vale; um tique periódico
   (`PROACTIVE_POLL_SECONDS`) verifica o tempo decorrido e dispara. Um depende do outro.
2. **A política anti-chateação é do `notifier`, não daqui.** Cooldown por `dedupe_key`,
   Modo Noturno (normal vira celular silencioso, crítica passa) e log auditável em
   `notification_log` já existem e são testados. Este módulo só decide *se* avisar.
3. **Regra que não dá para avaliar não avisa.** HA fora do ar, `entity_id` errado, valor
   não numérico: o ciclo é pulado e o `since` **não** é zerado — perder o sensor não pode
   significar "a porta fechou". Um WARNING a cada `PROACTIVE_HA_WARN_SECONDS` evita
   inundar o log.
4. **Nenhuma regra vem semeada.** Como nas rotinas, não invento
   `binary_sensor.porta_sala`: o arquivo é do usuário e o "testa o aviso" existe para
   validar a leitura antes de confiar na regra.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from refatored import home_assistant, notifier, storage
from refatored.command_result import SpokenError
from refatored.config import HA_TOKEN, HA_URL, sanitize_for_log
from refatored.kitchen import normalize, slugify

try:  # dependência opcional: sem ela o motor cai para polling REST
    import websocket  # type: ignore
except Exception:  # noqa: BLE001 — ausência do pacote é cenário previsto
    websocket = None

logger = logging.getLogger(__name__)


def _flag(nome: str, padrao: str = "1") -> bool:
    return (os.getenv(nome, padrao) or padrao).strip().lower() in ("1", "true", "yes", "on")


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
RULES_FILE = Path(
    (os.getenv("PROACTIVE_RULES_FILE") or "").strip()
    or (_PROJECT_ROOT / "config" / "proactive_rules.json")
)

ENABLED = _flag("PROACTIVE_ENABLED", "1")
POLL_SECONDS = max(30, int(os.getenv("PROACTIVE_POLL_SECONDS", "60") or 60))
ENTITY_CACHE_SECONDS = max(0, int(os.getenv("PROACTIVE_ENTITY_CACHE_SECONDS", "20") or 20))
HA_WARN_SECONDS = max(60, int(os.getenv("PROACTIVE_HA_WARN_SECONDS", "600") or 600))
MAX_RULES = max(1, int(os.getenv("PROACTIVE_MAX_RULES", "50") or 50))
DEFAULT_COOLDOWN_MINUTES = max(0, int(os.getenv("PROACTIVE_DEFAULT_COOLDOWN_MINUTES", "30") or 30))

PRIORITIES = getattr(notifier, "PRIORITIES", ("low", "normal", "critical"))
CHANNELS = ("auto", "voice", "telegram", "both")
CONDITION_TYPES = ("state", "above", "below")

# Estado do motor (RAM): cache de entidades, thread, saúde da conexão.
_lock = threading.RLock()
_estado: Dict[str, Any] = {
    "thread": None,
    "stop": None,
    "ws_thread": None,
    "transport": "off",
    "connected": False,
    "last_tick": None,
    "last_error": None,
    "warned_at": None,  # None = nunca avisou (0.0 mentiria logo após o boot)
    "events": 0,
}


# ==========================================
# REGRAS (ARQUIVO)
# ==========================================

def _rules_file(path: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else RULES_FILE


def _normalizar_regra(slug: str, bruta: Any) -> Optional[Dict[str, Any]]:
    """Valida e normaliza uma regra. Devolve `None` (com WARNING) se não der para usar."""
    if not isinstance(bruta, dict):
        logger.warning("Aviso '%s' ignorado: definição não é um objeto.", slug)
        return None

    entity_id = str(bruta.get("entity_id") or "").strip()
    if not entity_id:
        logger.warning("Aviso '%s' ignorado: falta 'entity_id'.", slug)
        return None

    mensagem = str(bruta.get("message") or "").strip()
    if not mensagem:
        logger.warning("Aviso '%s' ignorado: falta 'message' (o que falar).", slug)
        return None

    condicao = bruta.get("condition")
    if not isinstance(condicao, dict):
        logger.warning("Aviso '%s' ignorado: falta 'condition'.", slug)
        return None

    tipo = normalize(str(condicao.get("type") or "state")) or "state"
    if tipo not in CONDITION_TYPES:
        logger.warning("Aviso '%s' ignorado: tipo de condição '%s' desconhecido.", slug, tipo)
        return None

    normalizada: Dict[str, Any] = {
        "slug": slug,
        "name": str(bruta.get("name") or slug.replace("-", " ")).strip(),
        "entity_id": entity_id,
        "message": mensagem,
        "type": tipo,
        "for_minutes": 0.0,
        "value": None,
        "is": None,
        "after_above": None,
        "after_below": None,
        "enabled": bool(bruta.get("enabled", True)),
        "priority": str(bruta.get("priority") or "normal").strip().lower(),
        "channel": str(bruta.get("channel") or "auto").strip().lower(),
        "cooldown_minutes": DEFAULT_COOLDOWN_MINUTES,
        "earcon_when_night": bruta.get("earcon_when_night") or None,
    }

    try:
        normalizada["for_minutes"] = max(0.0, float(condicao.get("for_minutes", 0) or 0))
    except (TypeError, ValueError):
        logger.warning("Aviso '%s' ignorado: 'for_minutes' não é número.", slug)
        return None

    if normalizada["for_minutes"] > 7 * 24 * 60:
        logger.warning("Aviso '%s' ignorado: 'for_minutes' maior que uma semana.", slug)
        return None

    if tipo == "state":
        alvo = condicao.get("is")
        if alvo is None:
            logger.warning("Aviso '%s' ignorado: condição 'state' precisa de 'is'.", slug)
            return None
        normalizada["is"] = str(alvo).strip()
    else:
        try:
            normalizada["value"] = float(condicao.get("value"))
        except (TypeError, ValueError):
            logger.warning("Aviso '%s' ignorado: condição '%s' precisa de 'value' numérico.", slug, tipo)
            return None
        for chave in ("after_above", "after_below"):
            if condicao.get(chave) is None:
                continue
            try:
                normalizada[chave] = float(condicao[chave])
            except (TypeError, ValueError):
                logger.warning("Aviso '%s' ignorado: '%s' não é número.", slug, chave)
                return None

    if normalizada["priority"] not in PRIORITIES:
        logger.warning(
            "Aviso '%s': prioridade '%s' desconhecida, usando 'normal'.",
            slug,
            normalizada["priority"],
        )
        normalizada["priority"] = "normal"
    if normalizada["channel"] not in CHANNELS:
        logger.warning(
            "Aviso '%s': canal '%s' desconhecido, usando 'auto'.", slug, normalizada["channel"]
        )
        normalizada["channel"] = "auto"

    try:
        normalizada["cooldown_minutes"] = max(
            0, int(bruta.get("cooldown_minutes", DEFAULT_COOLDOWN_MINUTES) or 0)
        )
    except (TypeError, ValueError):
        normalizada["cooldown_minutes"] = DEFAULT_COOLDOWN_MINUTES

    if normalizada["earcon_when_night"] is not None:
        normalizada["earcon_when_night"] = str(normalizada["earcon_when_night"]).strip() or None

    return normalizada


def load_rules(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Lê e valida o arquivo de regras. Arquivo ausente é estado normal, não erro."""
    arquivo = _rules_file(path)
    try:
        if not arquivo.is_file():
            logger.info("Sem arquivo de avisos proativos em %s.", arquivo)
            return {}
        bruto = json.loads(arquivo.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        logger.warning("Arquivo de avisos inválido (%s); nenhum aviso ativo.", exc)
        return {}
    except OSError as exc:
        logger.warning("Não consegui ler %s: %s", arquivo, exc)
        return {}

    if not isinstance(bruto, dict):
        logger.warning("Arquivo de avisos deve ser um objeto com a chave 'rules'.")
        return {}
    mapa = bruto.get("rules")
    if mapa is None:
        mapa = bruto  # tolera o formato sem envelope
    if not isinstance(mapa, dict):
        logger.warning("Chave 'rules' deve ser um objeto de regras.")
        return {}

    regras: Dict[str, Dict[str, Any]] = {}
    for chave, valor in list(mapa.items())[:MAX_RULES]:
        slug = slugify(str(chave)) or str(chave)
        normalizada = _normalizar_regra(slug, valor)
        if normalizada is None:
            continue
        regras[slug] = normalizada

    if len(mapa) > MAX_RULES:
        logger.warning(
            "Arquivo de avisos tem %d regras; só as %d primeiras valem.", len(mapa), MAX_RULES
        )
    return regras


_rules_cache: Dict[str, Any] = {"path": None, "mtime": None, "rules": {}}
_rules_lock = threading.RLock()


def rules(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """Regras com cache por mtime: editar o arquivo vale sem reiniciar."""
    arquivo = _rules_file()
    with _rules_lock:
        try:
            mtime = arquivo.stat().st_mtime
        except OSError:
            mtime = None
        if (
            not force
            and _rules_cache["path"] == str(arquivo)
            and _rules_cache["mtime"] == mtime
        ):
            return dict(_rules_cache["rules"])
        carregadas = load_rules(arquivo)
        _rules_cache.update(path=str(arquivo), mtime=mtime, rules=carregadas)
        return dict(carregadas)


def find_rule(nome: str, mapa: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[str]:
    """Acha o slug de uma regra por nome falado ('a máquina', 'porta da sala')."""
    candidato = normalize(nome or "")
    if not candidato:
        return None
    regras = mapa if mapa is not None else rules()
    if not regras:
        return None

    for slug in regras:
        if candidato == slug or candidato == normalize(slug):
            return slug

    tokens = {t for t in candidato.split() if len(t) > 2}
    melhor: Optional[str] = None
    melhor_score = 0
    empate = False
    for slug, regra in regras.items():
        alvo = normalize(f"{slug} {regra['name']} {regra['entity_id']}")
        alvo_tokens = set(alvo.split())
        score = len(tokens & alvo_tokens)
        if score > melhor_score:
            melhor, melhor_score, empate = slug, score, False
        elif score == melhor_score and score > 0:
            empate = True
    if melhor and not empate:
        return melhor
    return None


# ==========================================
# ESTADO PERSISTIDO (schema v3)
# ==========================================

def _estado_vazio() -> Dict[str, Any]:
    return {
        "since": None,
        "saw_above": False,
        "saw_below": False,
        "last_fired": None,
        "fire_count": 0,
        "enabled_override": None,
        "error": None,
    }


def _load_state(slug: str, entity_id: str) -> Dict[str, Any]:
    estado = _estado_vazio()
    if not storage.ensure_schema():
        return estado
    try:
        with storage.connect() as conn:
            linha = conn.execute(
                "SELECT since_utc, saw_above, saw_below, last_fired_utc, fire_count,"
                " enabled_override, last_error FROM proactive_state"
                " WHERE rule_id = ? AND entity_id = ?",
                (slug, entity_id),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 — banco é apoio, não bloqueia aviso
        logger.debug("Falha ao ler estado do aviso '%s': %s", slug, exc)
        return estado
    if linha is None:
        return estado

    def _ts(valor):
        if not valor:
            return None
        try:
            return storage.parse_iso_utc(valor).timestamp()
        except Exception:  # noqa: BLE001
            return None

    estado.update(
        since=_ts(linha["since_utc"]),
        saw_above=bool(linha["saw_above"]),
        saw_below=bool(linha["saw_below"]),
        last_fired=_ts(linha["last_fired_utc"]),
        fire_count=int(linha["fire_count"] or 0),
        enabled_override=(
            None if linha["enabled_override"] is None else bool(linha["enabled_override"])
        ),
        error=linha["last_error"],
    )
    return estado


def _save_state(slug: str, entity_id: str, estado: Dict[str, Any]) -> bool:
    if not storage.ensure_schema():
        return False
    def marca(ts: Optional[float]) -> Optional[str]:
        if not ts:
            return None
        return storage.to_utc_iso(datetime.fromtimestamp(ts, timezone.utc))
    try:
        with storage.connect() as conn:
            conn.execute(
                "INSERT INTO proactive_state (rule_id, entity_id, since_utc, saw_above,"
                " saw_below, last_fired_utc, fire_count, enabled_override, last_error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(rule_id, entity_id) DO UPDATE SET"
                "  since_utc = excluded.since_utc, saw_above = excluded.saw_above,"
                "  saw_below = excluded.saw_below, last_fired_utc = excluded.last_fired_utc,"
                "  fire_count = excluded.fire_count,"
                "  enabled_override = excluded.enabled_override,"
                "  last_error = excluded.last_error",
                (
                    slug,
                    entity_id,
                    marca(estado.get("since")),
                    int(bool(estado.get("saw_above"))),
                    int(bool(estado.get("saw_below"))),
                    marca(estado.get("last_fired")),
                    int(estado.get("fire_count") or 0),
                    None
                    if estado.get("enabled_override") is None
                    else int(bool(estado["enabled_override"])),
                    estado.get("error"),
                ),
            )
            conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Não consegui gravar o estado do aviso '%s': %s", slug, exc)
        return False


def set_enabled(slug: str, ligado: bool) -> bool:
    """Liga/desliga pelo usuário. O override sobrevive ao arquivo e ao reboot."""
    regras = rules()
    regra = regras.get(slug)
    if regra is None:
        return False
    estado = _load_state(slug, regra["entity_id"])
    estado["enabled_override"] = bool(ligado)
    if not ligado:
        estado["since"] = None
        estado["saw_above"] = False
        estado["saw_below"] = False
    return _save_state(slug, regra["entity_id"], estado)


def _efetivamente_ligada(slug: str, regra: Dict[str, Any]) -> bool:
    estado = _load_state(slug, regra["entity_id"])
    if estado["enabled_override"] is None:
        return bool(regra.get("enabled", True))
    return bool(estado["enabled_override"])


# ==========================================
# LEITURA DE ESTADO (CACHE)
# ==========================================

_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.RLock()


def _cache_put(snapshot: Dict[str, Any], *, now: Optional[float] = None) -> None:
    entity_id = snapshot.get("entity_id")
    if not entity_id:
        return
    with _cache_lock:
        _cache[entity_id] = (now if now is not None else time.monotonic(), snapshot)


def _cache_get(entity_id: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    with _cache_lock:
        item = _cache.get(entity_id)
    if not item:
        return None
    marca, snapshot = item
    if ENTITY_CACHE_SECONDS and (now if now is not None else time.monotonic()) - marca > ENTITY_CACHE_SECONDS:
        return None
    return snapshot


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def entity_snapshot(entity_id: str, *, force: bool = False) -> Optional[Dict[str, Any]]:
    """Estado da entidade: cache primeiro, REST depois. `None` = não sei agora."""
    if not force:
        em_cache = _cache_get(entity_id)
        if em_cache is not None:
            return em_cache
    snapshot = home_assistant.read_entity_state(entity_id)
    if snapshot is not None:
        _cache_put(snapshot)
    return snapshot


# ==========================================
# AVALIAÇÃO DAS CONDIÇÕES
# ==========================================

def _numero(valor: Any) -> Optional[float]:
    try:
        return float(str(valor).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def condicao_vale(regra: Dict[str, Any], snapshot: Dict[str, Any], estado: Dict[str, Any]) -> bool:
    """
    Condição instantânea (sem tempo). Pode anotar `saw_above`/`saw_below` no `estado`.

    `after_above`/`after_below` são a memória que separa "a máquina terminou" de "a
    máquina nunca ligou": só avaliam se o aparelho passou pelo patamar antes.
    """
    atual = snapshot.get("state")

    if regra["type"] == "state":
        return normalize(str(atual)) == normalize(regra["is"] or "")

    valor = _numero(atual)
    if valor is None:
        return False

    if regra["type"] == "above":
        if regra["after_below"] is not None and valor < regra["after_below"]:
            estado["saw_below"] = True
        ok = valor > regra["value"]
        if ok and regra["after_below"] is not None and not estado["saw_below"]:
            return False
        return ok

    # below
    if regra["after_above"] is not None and valor > regra["after_above"]:
        estado["saw_above"] = True
    ok = valor < regra["value"]
    if ok and regra["after_above"] is not None and not estado["saw_above"]:
        return False
    return ok


def _bloqueio_de_histerese(regra: Dict[str, Any], snapshot: Dict[str, Any]) -> Optional[str]:
    """
    A condição numérica vale agora, mas falta o patamar que a precede?

    É o caso clássico: `sensor.potencia_lavanderia` em 0,4 W casa com "abaixo de 5", mas
    se ele nunca passou de 50 W a máquina sequer ligou. Sem isso, o "testa o aviso"
    diria só "não dispararia", que é verdade e não explica nada.
    """
    if regra["type"] == "state":
        return None
    valor = _numero(snapshot.get("state"))
    if valor is None:
        return None

    if regra["type"] == "below" and regra["after_above"] is not None and valor < regra["value"]:
        return "after_above"
    if regra["type"] == "above" and regra["after_below"] is not None and valor > regra["value"]:
        return "after_below"
    return None


def _cooldown_restante(estado: Dict[str, Any], regra: Dict[str, Any], agora: float) -> float:
    if not estado["last_fired"] or not regra["cooldown_minutes"]:
        return 0.0
    restante = regra["cooldown_minutes"] * 60 - (agora - estado["last_fired"])
    return max(0.0, restante)


def evaluate_rule(
    slug: str,
    *,
    now: Optional[float] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    mapa: Optional[Dict[str, Dict[str, Any]]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Avalia uma regra e, se for o caso, avisa.

    Devolve o detalhe da decisão — é isso que "testa o aviso da porta" fala em voz e o
    que o log registra ("por que a Aurora avisou / não avisou?").
    `dry_run=True` não grava, não avisa e não muda nada: só responde o que aconteceria.
    """
    mapa = mapa if mapa is not None else rules()
    regra = mapa.get(slug)
    if regra is None:
        return {"slug": slug, "ok": False, "reason": "regra_desconhecida"}

    estado = _load_state(slug, regra["entity_id"])
    ligada = (
        bool(regra.get("enabled", True))
        if estado["enabled_override"] is None
        else bool(estado["enabled_override"])
    )
    if not ligada:
        return {"slug": slug, "ok": True, "reason": "desligada", "rule": regra}

    tiro = snapshot if snapshot is not None else entity_snapshot(regra["entity_id"])
    agora = now if now is not None else time.time()

    if tiro is None:
        _marcar_erro(slug, regra, "sem leitura do Home Assistant", dry_run)
        return {
            "slug": slug,
            "ok": False,
            "reason": "sem_estado",
            "entity_id": regra["entity_id"],
            "rule": regra,
        }

    antes_above, antes_below = estado["saw_above"], estado["saw_below"]
    casou_agora = condicao_vale(regra, tiro, estado)

    if not casou_agora:
        zerou = estado["since"] is not None
        estado["since"] = None
        if not dry_run and (zerou or antes_above != estado["saw_above"] or antes_below != estado["saw_below"]):
            _save_state(slug, regra["entity_id"], estado)
        resultado = {
            "slug": slug,
            "ok": True,
            "reason": "condicao_falsa",
            "state": tiro.get("state"),
            "entity_id": regra["entity_id"],
            "rule": regra,
        }
        bloqueio = _bloqueio_de_histerese(regra, tiro)
        if bloqueio:
            resultado["blocked_by"] = bloqueio
        return resultado

    desde = estado["since"] if estado["since"] is not None else agora
    exigido = regra["for_minutes"] * 60
    decorrido = max(0.0, agora - desde)

    if decorrido < exigido:
        if not dry_run:
            if estado["since"] is None:
                estado["since"] = desde
            _save_state(slug, regra["entity_id"], estado)
        return {
            "slug": slug,
            "ok": True,
            "reason": "aguardando",
            "state": tiro.get("state"),
            "entity_id": regra["entity_id"],
            "elapsed_minutes": decorrido / 60,
            "waiting_minutes": (exigido - decorrido) / 60,
            "rule": regra,
        }

    restante = _cooldown_restante(estado, regra, agora)
    if restante > 0:
        if not dry_run and estado["since"] is None:
            estado["since"] = desde
            _save_state(slug, regra["entity_id"], estado)
        return {
            "slug": slug,
            "ok": True,
            "reason": "cooldown",
            "state": tiro.get("state"),
            "entity_id": regra["entity_id"],
            "cooldown_minutes": round(restante / 60, 1),
            "rule": regra,
        }

    if dry_run:
        return {
            "slug": slug,
            "ok": True,
            "reason": "dispararia",
            "state": tiro.get("state"),
            "entity_id": regra["entity_id"],
            "elapsed_minutes": decorrido / 60,
            "rule": regra,
        }

    desfecho = notifier.notify(
        regra["message"],
        channel=regra["channel"],
        priority=regra["priority"],
        dedupe_key=f"proactive:{slug}",
        cooldown_minutes=regra["cooldown_minutes"],
        source=f"proactive:{slug}",
        earcon_when_night=regra["earcon_when_night"],
    )

    estado["since"] = desde
    estado["last_fired"] = agora
    estado["fire_count"] = int(estado["fire_count"] or 0) + 1
    estado["error"] = None
    if regra["after_above"] is not None:
        estado["saw_above"] = False
    if regra["after_below"] is not None:
        estado["saw_below"] = False
    _save_state(slug, regra["entity_id"], estado)

    logger.info("Aviso '%s' disparado (%s).", slug, desfecho)
    return {
        "slug": slug,
        "ok": True,
        "reason": "disparado",
        "outcome": desfecho,
        "state": tiro.get("state"),
        "entity_id": regra["entity_id"],
        "rule": regra,
    }


def _marcar_erro(slug: str, regra: Dict[str, Any], motivo: str, dry_run: bool) -> None:
    agora = time.monotonic()
    with _lock:
        # `None` no lugar de 0.0: `time.monotonic()` começa pequeno em máquina recém-ligada,
        # e com 0.0 o primeiríssimo WARNING ficaria engolido por até HA_WARN_SECONDS.
        ultimo = _estado.get("warned_at")
        if ultimo is None or agora - ultimo >= HA_WARN_SECONDS:
            _estado["warned_at"] = agora
            logger.warning(
                "Aviso '%s' sem leitura de %s (%s); ciclos pulados.",
                slug,
                regra["entity_id"],
                motivo,
            )
        else:
            logger.debug("Aviso '%s' sem leitura de %s.", slug, regra["entity_id"])
    if not dry_run:
        estado = _load_state(slug, regra["entity_id"])
        if estado["error"] != motivo:
            estado["error"] = motivo
            _save_state(slug, regra["entity_id"], estado)


def ingest_state(
    entity_id: str, snapshot: Dict[str, Any], *, now: Optional[float] = None
) -> List[Dict[str, Any]]:
    """
    Aplica um `state_changed` (ou uma leitura REST): atualiza o cache e reavalia as
    regras daquela entidade. Devolve os detalhes das que olharam para ela.
    """
    if not entity_id or not isinstance(snapshot, dict):
        return []
    snapshot = dict(snapshot)
    snapshot.setdefault("entity_id", entity_id)
    _cache_put(snapshot)

    mapa = rules()
    alvo = [slug for slug, regra in mapa.items() if regra["entity_id"] == entity_id]
    if not alvo:
        return []

    with _lock:
        _estado["events"] = int(_estado.get("events") or 0) + 1
    resultados = []
    for slug in alvo:
        try:
            resultados.append(evaluate_rule(slug, now=now, snapshot=snapshot, mapa=mapa))
        except Exception:  # noqa: BLE001 — uma regra não derruba o ciclo
            logger.exception("Erro ao avaliar o aviso '%s'.", slug)
    return resultados


def tick(now: Optional[float] = None) -> Dict[str, Any]:
    """
    Varredura periódica: é ela que detecta tempo decorrido sem evento nenhum.

    Com WebSocket ligado, só reavalia as regras que já estão com `since` marcado (as
    demais dependem de evento para começar a contar); sem WebSocket, relê tudo por REST.
    """
    if not ENABLED:
        return {"ok": False, "reason": "desligado"}

    mapa = rules()
    if not mapa:
        return {"ok": True, "evaluated": 0, "fired": 0}

    com_ws = _estado.get("transport") == "websocket" and _estado.get("connected")
    avaliadas = 0
    disparados = 0
    for slug, regra in mapa.items():
        estado = _load_state(slug, regra["entity_id"])
        ligada = (
            bool(regra.get("enabled", True))
            if estado["enabled_override"] is None
            else bool(estado["enabled_override"])
        )
        if not ligada:
            continue
        if com_ws and estado["since"] is None:
            continue
        try:
            resultado = evaluate_rule(slug, now=now, mapa=mapa)
        except Exception:  # noqa: BLE001
            logger.exception("Erro ao avaliar o aviso '%s' no ciclo.", slug)
            continue
        avaliadas += 1
        if resultado.get("reason") == "disparado":
            disparados += 1

    with _lock:
        _estado["last_tick"] = time.time()
    return {"ok": True, "evaluated": avaliadas, "fired": disparados}


# ==========================================
# TRANSPORTE: WEBSOCKET (+ contingência REST)
# ==========================================

class _ErroWebSocket(Exception):
    pass


def _mensagem_estado(mensagem: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Traduz um `state_changed` do HA em `(entity_id, snapshot)`. Ignora o resto."""
    if not isinstance(mensagem, dict) or mensagem.get("type") != "event":
        return None
    evento = mensagem.get("event") or {}
    if evento.get("event_type") != "state_changed":
        return None
    dados = evento.get("data") or {}
    entity_id = dados.get("entity_id")
    novo = dados.get("new_state")
    if not entity_id or not isinstance(novo, dict):
        return None
    atributos = novo.get("attributes")
    return entity_id, {
        "entity_id": entity_id,
        "state": str(novo.get("state", "")),
        "attributes": atributos if isinstance(atributos, dict) else {},
        "last_changed": novo.get("last_changed"),
    }


def _handshake(ws) -> None:
    """Auth + subscribe no protocolo do HA. Qualquer desvio vira `_ErroWebSocket`."""
    primeira = json.loads(ws.recv())
    if not isinstance(primeira, dict) or primeira.get("type") != "auth_required":
        raise _ErroWebSocket(f"esperava auth_required, veio {str(primeira)[:60]}")
    if not HA_TOKEN:
        raise _ErroWebSocket("HA_TOKEN vazio")

    ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
    resposta = json.loads(ws.recv())
    tipo = (resposta or {}).get("type")
    if tipo != "auth_ok":
        raise _ErroWebSocket(f"autenticação recusada ({tipo or 'sem tipo'})")

    ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
    confirmacao = json.loads(ws.recv())
    if not isinstance(confirmacao, dict) or confirmacao.get("success") is not True:
        raise _ErroWebSocket("assinatura de state_changed recusada")


def _consumir(ws, *, stop: Optional[threading.Event] = None) -> int:
    """Loop de eventos até a conexão cair ou o motor parar. Devolve quantos aplicou."""
    aplicados = 0
    while not (stop is not None and stop.is_set()):
        bruto = ws.recv()
        if bruto in (None, "", b""):
            raise _ErroWebSocket("conexão encerrada pelo servidor")
        try:
            mensagem = json.loads(bruto)
        except (TypeError, ValueError):
            logger.debug("Mensagem não-JSON no WebSocket do HA; ignorada.")
            continue
        traduzido = _mensagem_estado(mensagem)
        if traduzido is None:
            continue
        entity_id, snapshot = traduzido
        ingest_state(entity_id, snapshot)
        aplicados += 1
    return aplicados


def _monitoradas() -> set:
    return {regra["entity_id"] for regra in rules().values()}


def _semear_cache() -> int:
    """Snapshot inicial por REST: sem ele, 'há 10 minutos' começaria a contar do boot."""
    alvos = _monitoradas()
    if not alvos:
        return 0
    completos = home_assistant.fetch_all_states()
    if completos is not None:
        for entity_id, snapshot in completos.items():
            if entity_id in alvos:
                _cache_put(snapshot)
        return len([e for e in alvos if e in completos])

    semeados = 0
    for entity_id in alvos:
        snapshot = home_assistant.read_entity_state(entity_id)
        if snapshot is not None:
            _cache_put(snapshot)
            semeados += 1
    return semeados


def _dica_de_conexao(motivo: str) -> str:
    """
    Traduz os erros de conexão que já apareceram em casa para o próximo passo.

    Reconectar em silêncio é o comportamento certo; reconectar para sempre sem dizer o
    que conferir é o que faz a pessoa achar que a Aurora quebrou.
    """
    texto = (motivo or "").lower()
    if "certificate_verify_failed" in texto or "certificate verify failed" in texto:
        return (
            "TLS: o Home Assistant usa certificado próprio (self-signed). Aponte "
            "HA_CA_BUNDLE para o PEM da CA que assinou o HA (caminho absoluto, legível "
            "pelo serviço) e reinicie. Diagnóstico: python3 -m refatored.verificar_tls_ha"
        )
    if "hostname mismatch" in texto or "doesn't match" in texto or "not valid for" in texto:
        return (
            "TLS: o nome em HA_URL não está no certificado (SAN). Use o mesmo nome "
            "que está no certificado — IP fixo costuma não estar."
        )
    if "certificate has expired" in texto or "expired" in texto:
        return "TLS: certificado do HA expirado. Renove e reinicie o Home Assistant."
    if "connection refused" in texto or "errno 111" in texto:
        return "O HA recusou a conexão: confira a porta e se o Home Assistant está no ar."
    if "10061" in texto or "actively refused" in texto:
        return "O HA recusou a conexão: confira a porta e se o Home Assistant está no ar."
    return ""


def _loop_websocket(stop: threading.Event) -> None:
    espera = 5
    while not stop.is_set():
        try:
            _semear_cache()
            url = home_assistant.websocket_url()
            if not url:
                raise _ErroWebSocket("HA_URL sem host/porta utilizáveis")
            # O `websocket-client` não conhece o `verify=` do requests: sem o contexto do
            # HA ele validaria contra a loja do sistema e um certificado self-signed
            # derrubaria o WebSocket com CERTIFICATE_VERIFY_FAILED — mesmo com o REST ok.
            ws = websocket.create_connection(
                url, timeout=75, sslopt=home_assistant.websocket_sslopt()
            )
            try:
                _handshake(ws)
                with _lock:
                    _estado["connected"] = True
                    _estado["last_error"] = None
                logger.info("WebSocket do Home Assistant conectado (%s).", url)
                espera = 5
                _consumir(ws, stop=stop)
            finally:
                with _lock:
                    _estado["connected"] = False
                try:
                    ws.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001 — reconexão é o caminho normal
            motivo = sanitize_for_log(str(exc)) if "sanitize_for_log" in globals() else str(exc)[:200]
            dica = _dica_de_conexao(motivo)
            with _lock:
                _estado["connected"] = False
                _estado["last_error"] = motivo
                _estado["last_hint"] = dica
            if dica:
                logger.warning("WebSocket do HA caiu (%s); reconecto em %ds. %s",
                               motivo, espera, dica)
            else:
                logger.warning("WebSocket do HA caiu (%s); reconecto em %ds.", motivo, espera)
        stop.wait(espera)
        espera = min(60, espera * 2)


def _loop_tick(stop: threading.Event) -> None:
    """Tique periódico: tempo decorrido, e a relê por REST quando não há WebSocket."""
    while not stop.is_set():
        try:
            if not (_estado.get("transport") == "websocket" and _estado.get("connected")):
                # Contingência: sem eventos, cada ciclo relê as entidades monitoradas.
                for entity_id in _monitoradas():
                    snapshot = home_assistant.read_entity_state(entity_id)
                    if snapshot is not None:
                        ingest_state(entity_id, snapshot)
            tick()
        except Exception:  # noqa: BLE001
            logger.exception("Erro no ciclo dos avisos proativos.")
        stop.wait(POLL_SECONDS)


def start() -> bool:
    """Sobe o motor (idempotente). Devolve se ficou ativo."""
    with _lock:
        if _estado["thread"] is not None and _estado["thread"].is_alive():
            return True

    if not ENABLED:
        logger.info("Avisos proativos desligados (PROACTIVE_ENABLED=0).")
        return False

    carregadas = rules(force=True)
    if not carregadas:
        logger.info("Avisos proativos ativos, mas sem regras em %s.", RULES_FILE)
    elif not (HA_URL and HA_TOKEN):
        logger.warning("Avisos proativos: HA_URL/HA_TOKEN ausentes; nada será lido.")
        return False

    stop = threading.Event()
    usar_ws = websocket is not None and bool(HA_URL and HA_TOKEN)

    with _lock:
        _estado["stop"] = stop
        _estado["transport"] = "websocket" if websocket is not None else "polling"
        _estado["connected"] = False

    tique = threading.Thread(target=_loop_tick, args=(stop,), name="aurora-proactive-tick", daemon=True)
    tique.start()

    ws_thread = None
    if usar_ws:
        ws_thread = threading.Thread(
            target=_loop_websocket, args=(stop,), name="aurora-proactive-ws", daemon=True
        )
        ws_thread.start()
    else:
        logger.warning(
            "websocket-client indisponível: avisos proativos em contingência por polling"
            " de %ds (instale 'websocket-client' para reação imediata).",
            POLL_SECONDS,
        )

    with _lock:
        _estado["thread"] = tique
        _estado["ws_thread"] = ws_thread

    logger.info(
        "Avisos proativos ativos: %d regra(s), varredura de %ds, transporte %s.",
        len(carregadas),
        POLL_SECONDS,
        _estado["transport"],
    )
    return True


def stop() -> bool:
    with _lock:
        stop_event = _estado.get("stop")
        thread = _estado.get("thread")
        _estado["thread"] = None
        _estado["ws_thread"] = None
        _estado["connected"] = False
        _estado["transport"] = "off"
    if stop_event is None:
        return False
    stop_event.set()
    if thread is not None:
        thread.join(timeout=2)
    return True


def status() -> Dict[str, Any]:
    mapa = rules()
    ligadas = 0
    for slug, regra in mapa.items():
        estado = _load_state(slug, regra["entity_id"])
        ligada = (
            bool(regra.get("enabled", True))
            if estado["enabled_override"] is None
            else bool(estado["enabled_override"])
        )
        if ligada:
            ligadas += 1
    with _lock:
        thread = _estado.get("thread")
        return {
            "enabled": ENABLED,
            "running": bool(thread is not None and thread.is_alive()),
            "transport": _estado.get("transport", "off"),
            "connected": bool(_estado.get("connected")),
            "ws_available": websocket is not None,
            "rules": len(mapa),
            "rules_enabled": ligadas,
            "last_tick": _estado.get("last_tick"),
            "last_error": _estado.get("last_error"),
            "last_hint": _estado.get("last_hint"),
            "events": int(_estado.get("events") or 0),
            "rules_file": str(RULES_FILE),
        }


def status_line() -> str:
    """Uma linha para o `/status` (voz e Telegram)."""
    info = status()
    if not info["enabled"]:
        return "Avisos proativos: desligados"
    resumo = f"{info['rules_enabled']} ligado(s) de {info['rules']}"
    if not info["running"]:
        linha = f"Avisos proativos: {resumo}, motor parado"
    else:
        conexao = "conectado" if info["connected"] else "sem conexão"
        linha = f"Avisos proativos: {resumo}, {info['transport']} {conexao}"

    if not info["connected"] and info.get("last_hint"):
        # Sem isso o /status diria só "sem conexão" e a causa ficaria só no journal.
        linha += f" ({info['last_hint']})"
    return linha


# ==========================================
# VOZ
# ==========================================

_RE_AVISO = re.compile(r"\b(avisos?|alertas?)\b")
_RE_LISTA = re.compile(
    r"\b(quais|que|lista|listar|mostra|mostrar|meus|minhas|tenho|quais sao|quais estao)\b"
)
_RE_TESTE = re.compile(r"\b(testa|testar|teste|verifica|verificar|conferir|confere|checa)\b")
_RE_DESLIGA = re.compile(r"\b(desliga|desativar|desativa|desabilita|para|pausa|silencia|cancela)\b")
_RE_LIGA = re.compile(r"\b(liga|ligar|ativa|ativar|reativa|religa|retoma|volta)\b")


def _nome_da_regra(texto: str) -> str:
    """Recorta o alvo depois de 'aviso/alerta' e tira a preposição ('do', 'da')."""
    norm = normalize(texto)
    achado = re.search(r"\b(?:avisos?|alertas?)\b(.*)$", norm)
    if not achado:
        return ""
    resto = achado.group(1).strip()
    resto = re.sub(r"^(?:de|do|da|dos|das|para|pra|pro|sobre|no|na)\b", "", resto).strip()
    resto = re.sub(r"\b(?:esta|estao|ligados?|ativos?|desligados?|agora|por favor)\b", " ", resto)
    return re.sub(r"\s+", " ", resto).strip(" .?!")


def _descrever(regra: Dict[str, Any], ligada: bool) -> str:
    estado = "ligado" if ligada else "desligado"
    if regra["type"] == "state":
        condicao = f"quando estiver em {regra['is']}"
    else:
        lado = "acima de" if regra["type"] == "above" else "abaixo de"
        condicao = f"quando ficar {lado} {_numero_falado(regra['value'])}"
    if regra["for_minutes"]:
        condicao += f" por {_numero_falado(regra['for_minutes'])} minuto(s)"
    return f"{regra['name']}: {estado}, avisa {condicao}"


def _numero_falado(valor: Optional[float]) -> str:
    if valor is None:
        return "?"
    if float(valor).is_integer():
        return str(int(valor))
    return f"{valor:g}".replace(".", ",")


def list_rules_message() -> str:
    mapa = rules()
    if not mapa:
        return (
            "Não tenho nenhum aviso proativo configurado. Eles ficam no arquivo de avisos,"
            " em config."
        )
    partes = []
    ligadas = 0
    for slug, regra in mapa.items():
        estado = _load_state(slug, regra["entity_id"])
        ligada = (
            bool(regra.get("enabled", True))
            if estado["enabled_override"] is None
            else bool(estado["enabled_override"])
        )
        ligadas += 1 if ligada else 0
        partes.append(_descrever(regra, ligada))

    quantos = "1 aviso configurado" if len(partes) == 1 else f"{len(partes)} avisos configurados"
    corpo = "; ".join(partes[:4])
    if len(partes) > 4:
        corpo += f"; e mais {len(partes) - 4}"
    return f"Tenho {quantos}, {ligadas} ligado(s). {corpo}. Diga 'testa o aviso de ...' para conferir a leitura."


def test_rule_message(slug: str) -> str:
    regra = rules().get(slug)
    if regra is None:
        return "Não achei esse aviso."
    resultado = evaluate_rule(slug, dry_run=True)
    motivo = resultado.get("reason")
    nome = regra["name"]

    if motivo == "regra_desconhecida":
        return "Não achei esse aviso."
    if motivo == "desligada":
        return f"O aviso {nome} está desligado; não avisaria nada."
    if motivo == "sem_estado":
        return (
            f"Não consegui ler {regra['entity_id']} agora. Confira se o Home Assistant está "
            f"no ar e se o entity_id do aviso {nome} existe."
        )

    lido = resultado.get("state", "?")
    if motivo == "condicao_falsa":
        if resultado.get("blocked_by") == "after_above":
            return (
                f"O aviso {nome} não dispararia: {regra['entity_id']} está em {lido}, mas ainda não "
                f"passou de {_numero_falado(regra['after_above'])} nesta leitura — o aparelho não "
                "ligou, então não há o que ter terminado."
            )
        if resultado.get("blocked_by") == "after_below":
            return (
                f"O aviso {nome} não dispararia: {regra['entity_id']} está em {lido}, mas ainda não "
                f"ficou abaixo de {_numero_falado(regra['after_below'])} antes."
            )
        return f"O aviso {nome} está configurado e não dispararia agora: {regra['entity_id']} está em {lido}."
    if motivo == "aguardando":
        faltam = _numero_falado(round(resultado.get("waiting_minutes", 0), 1))
        return (
            f"O aviso {nome} está quase: {regra['entity_id']} está em {lido} e a condição já vale "
            f"há {_numero_falado(round(resultado.get('elapsed_minutes', 0), 1))} minutos; "
            f"faltam {faltam}."
        )
    if motivo == "cooldown":
        return (
            f"O aviso {nome} dispararia, mas está em espera por mais "
            f"{_numero_falado(resultado.get('cooldown_minutes', 0))} minutos."
        )
    if motivo == "dispararia":
        return f"O aviso {nome} dispararia agora: {regra['entity_id']} está em {lido}."
    return f"Não consegui testar o aviso {nome} agora."


def _acionar(texto: str, ligar: bool) -> str:
    alvo = _nome_da_regra(texto)
    if not alvo:
        return (
            "De qual aviso você está falando? Diga 'desliga o aviso da porta', por exemplo."
        )
    slug = find_rule(alvo)
    if slug is None:
        return SpokenError(f"Não achei um aviso para '{alvo}'.")
    set_enabled(slug, ligar)
    nome = rules()[slug]["name"]
    if ligar:
        return f"Pronto, liguei o aviso {nome}."
    return f"Pronto, desliguei o aviso {nome}. Ele não vai mais avisar até você ligar de novo."


def parse_proactive_local(mensagem: str) -> Optional[str]:
    """
    Comandos de voz dos avisos. Devolve fala, `SpokenError` ou `None` (não é meu).

    Só casa quando a frase fala em "aviso"/"alerta": "desliga a luz da sala" continua
    sendo do Home Assistant, e "cancela os timers" continua sendo dos timers.
    """
    if not mensagem or not mensagem.strip():
        return None
    if not ENABLED:
        return None
    if not _RE_AVISO.search(normalize(mensagem)):
        return None

    norm = normalize(mensagem)

    if _RE_TESTE.search(norm):
        alvo = _nome_da_regra(mensagem)
        if not alvo:
            return "Qual aviso você quer testar? Diga 'testa o aviso da porta'."
        slug = find_rule(alvo)
        if slug is None:
            return SpokenError(f"Não achei um aviso para '{alvo}'.")
        return test_rule_message(slug)

    if _RE_DESLIGA.search(norm) and not _RE_LISTA.search(norm):
        return _acionar(mensagem, ligar=False)

    if _RE_LIGA.search(norm) and not _RE_LISTA.search(norm):
        return _acionar(mensagem, ligar=True)

    if _RE_LISTA.search(norm) or not _nome_da_regra(mensagem):
        return list_rules_message()

    return None


# ==========================================
# TELEGRAM
# ==========================================

def register_telegram_commands() -> None:
    """`/avisos` e variantes. Idempotente (o registro do bot sobrescreve)."""
    from refatored import telegram_bot

    def _alternar(alvo: str, *, ligar: bool) -> str:
        if not alvo:
            return f"Diga /avisos {'on' if ligar else 'off'} <nome do aviso>."
        slug = find_rule(alvo)
        if slug is None:
            return f"Não achei o aviso '{alvo}'. Veja a lista em /avisos."
        set_enabled(slug, ligar)
        nome = rules()[slug]["name"]
        return f"Aviso {nome} {'ligado' if ligar else 'desligado'}."

    def _avisos(_chat_id: str, args: str, _ctx: dict) -> str:
        partes = (args or "").strip().split(maxsplit=1)
        if not partes:
            return list_rules_message()

        acao = partes[0].lower()
        alvo = partes[1] if len(partes) > 1 else ""

        if acao in ("on", "ligar", "liga"):
            return _alternar(alvo, ligar=True)
        if acao in ("off", "desligar", "desliga"):
            return _alternar(alvo, ligar=False)
        if acao in ("testar", "teste", "test", "status"):
            if not alvo:
                return "Diga /avisos testar <nome do aviso>."
            slug = find_rule(alvo)
            if slug is None:
                return f"Não achei o aviso '{alvo}'. Veja a lista em /avisos."
            return test_rule_message(slug)
        return (
            "Use /avisos para listar, /avisos on <regra>, /avisos off <regra> "
            "ou /avisos testar <regra>."
        )

    telegram_bot.register_command("avisos", _avisos)


# ==========================================
# AUTOTESTE / CLI
# ==========================================

def _selftest() -> int:
    import tempfile

    global RULES_FILE
    arquivo_original = RULES_FILE
    tmp = Path(tempfile.mkdtemp(prefix="aurora-proactive-"))
    arquivo = tmp / "proactive_rules.json"
    arquivo.write_text(
        json.dumps(
            {
                "rules": {
                    "porta-aberta": {
                        "name": "porta da sala",
                        "entity_id": "binary_sensor.porta_sala",
                        "condition": {"type": "state", "is": "on", "for_minutes": 10},
                        "message": "A porta da sala está aberta há mais de dez minutos.",
                    },
                    "maquina-terminou": {
                        "name": "máquina de lavar",
                        "entity_id": "sensor.potencia_lavanderia",
                        "condition": {
                            "type": "below",
                            "value": 5,
                            "for_minutes": 3,
                            "after_above": 50,
                        },
                        "message": "A máquina de lavar terminou.",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    RULES_FILE = arquivo
    guardado = {"slug": None, "estado": _estado_vazio()}
    original_load = globals()["_load_state"]

    def _load_falso(slug, entity_id):  # estado canned para demonstrar a sustentação
        return dict(guardado["estado"]) if slug == guardado["slug"] else original_load(slug, entity_id)

    globals()["_load_state"] = _load_falso
    try:
        mapa = rules(force=True)
        print(f"regras: {', '.join(sorted(mapa))}")
        agora = time.time()
        porta_on = {"entity_id": "binary_sensor.porta_sala", "state": "on", "attributes": {}}
        porta_off = {"entity_id": "binary_sensor.porta_sala", "state": "off", "attributes": {}}

        # Sustentação: condição recém-verdadeira aguarda; 12 minutos depois, dispara.
        guardado.update(slug="porta-aberta", estado=_estado_vazio())
        print("porta abriu agora   ->", evaluate_rule("porta-aberta", now=agora, snapshot=porta_on, dry_run=True)["reason"])
        guardado["estado"]["since"] = agora - 12 * 60
        print("porta há 12 min     ->", evaluate_rule("porta-aberta", now=agora, snapshot=porta_on, dry_run=True)["reason"])
        print("porta fechou        ->", evaluate_rule("porta-aberta", now=agora, snapshot=porta_off, dry_run=True)["reason"])

        # Histerese: "terminou" só vale se a máquina chegou a puxar corrente antes.
        lavanderia = mapa["maquina-terminou"]
        alto = {"entity_id": "sensor.potencia_lavanderia", "state": "1200", "attributes": {}}
        baixo = {"entity_id": "sensor.potencia_lavanderia", "state": "1", "attributes": {}}
        sem_pico = _estado_vazio()
        condicao_vale(lavanderia, alto, sem_pico)
        print("viu o pico?         ->", sem_pico["saw_above"])
        guardado.update(slug="maquina-terminou", estado={**sem_pico, "since": agora - 5 * 60})
        print("terminou (com pico) ->", evaluate_rule("maquina-terminou", now=agora, snapshot=baixo, dry_run=True)["reason"])
        guardado["estado"]["saw_above"] = False
        print("terminou (sem pico) ->", evaluate_rule("maquina-terminou", now=agora, snapshot=baixo, dry_run=True)["reason"])

        print("frase obrigatória   ->", parse_proactive_local("desliga a luz da sala") is None)
        print("status ->", {k: status()[k] for k in ("enabled", "transport", "rules", "ws_available")})
    finally:
        globals()["_load_state"] = original_load
        RULES_FILE = arquivo_original
        rules(force=True)

    print("selftest ok")
    return 0


def _cli() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Avisos proativos da Aurora (#3).")
    parser.add_argument("--selftest", action="store_true", help="autoteste das regras")
    parser.add_argument("--list", action="store_true", help="lista as regras e o estado")
    parser.add_argument("--test", metavar="REGRA", help="avalia uma regra agora (sem avisar)")
    parser.add_argument("--say", metavar="FRASE", help="interpreta uma frase de voz")
    args = parser.parse_args()

    if args.selftest:
        return _selftest()
    if args.list:
        print(list_rules_message())
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if args.test:
        print(test_rule_message(args.test))
        return 0
    if args.say:
        print(parse_proactive_local(args.say))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
