"""
Abstração única de saída da Aurora: decide *como* e *onde* entregar cada mensagem.

Antes desta camada, cada feature futura (lembretes, avisos proativos, recados,
insights) teria a sua própria regra de "falo ou mando no Telegram?". Com quatro
origens concorrentes, essa duplicação viraria inconsistência — e a Aurora falando
de madrugada sobre uma luz esquecida.

Política de entrega (`channel="auto"`):

| Prioridade | Dia                          | Modo Noturno                          |
| :---       | :---                         | :---                                  |
| `low`      | voz                          | Telegram silencioso, ou suprime       |
| `normal`   | voz + Telegram (se existir)  | **voz suprimida**, Telegram silencioso|
| `critical` | voz + Telegram               | voz **permitida** (vaza a noite)      |

Regras transversais:
  - **Cooldown/dedupe** por `dedupe_key` (ex.: "porta aberta"), para a mesma notícia
    não virar perseguição;
  - **Áudio tem dono único**: falar exige `TURN_LOCK`, o mesmo do loop de voz e do
    canal móvel. Se o lock está ocupado (Aurora escutando/respondendo), o aviso vai
    para o Telegram em vez de falar por cima do usuário;
  - **Outbox persistente**: Telegram fora do ar não perde aviso; a mensagem fica no
    banco e é reenviada com backoff, sobrevivendo a reboot;
  - **Nada levanta exceção**: um aviso de máquina de lavar não pode derrubar a Aurora.
"""

import json
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from refatored import storage
from refatored import telegram_bot
from refatored.audio_manager import is_night_mode, play_earcon
from refatored.speech_output import falar

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

PRIORITIES = ("low", "normal", "critical")
VOICE_LOCK_TIMEOUT = float(os.getenv("NOTIFIER_VOICE_LOCK_TIMEOUT", "5"))
OUTBOX_MAX_ATTEMPTS = max(1, int(os.getenv("OUTBOX_MAX_ATTEMPTS", "5")))
OUTBOX_RETRY_SECONDS = max(10, int(os.getenv("OUTBOX_RETRY_SECONDS", "60")))
OUTBOX_MAX_BACKOFF_SECONDS = max(600, int(os.getenv("OUTBOX_MAX_BACKOFF_SECONDS", "3600")))
_EARCON_WAIT_SECONDS = float(os.getenv("NOTIFIER_EARCON_SECONDS", "1.2"))

# Injetado no boot por `app.py` (evita import circular: domus_bridge importa o roteador).
_turn_lock = None
_lock_guard = threading.RLock()


# ==========================================
# ACOPLAMENTO COM O LOOP DE VOZ
# ==========================================

def set_turn_lock(lock) -> None:
    """Registra o lock global de turno (o mesmo usado pela voz e pelo canal móvel)."""
    global _turn_lock
    with _lock_guard:
        _turn_lock = lock


def _resolve_turn_lock():
    """
    Usa o lock registrado; se não houver, busca o do domus_bridge sob demanda.

    O import é tardio de propósito: `domus_bridge` importa o `intent_router`, e um
    `intent_router` que viesse a importar o `notifier` (Fase 2, fast-path de lembretes)
    criaria um ciclo de importação na subida do processo.
    """
    global _turn_lock
    with _lock_guard:
        if _turn_lock is not None:
            return _turn_lock
        try:
            from refatored.domus_bridge import TURN_LOCK

            _turn_lock = TURN_LOCK
        except Exception:  # pragma: no cover - ambiente sem domus_bridge
            return None
        return _turn_lock


def _speak(texto: str) -> bool:
    """
    Fala com exclusividade de turno.

    Devolve False quando a Aurora está no meio de um turno: sem o lock, o aviso
    entraria no meio de uma resposta ou durante a captura do microfone (o eco da
    própria voz volta como comando).
    """
    lock = _resolve_turn_lock()
    if lock is None:
        falar(texto)
        return True

    if not lock.acquire(timeout=VOICE_LOCK_TIMEOUT):
        logger.info("Turno de voz ocupado; aviso não falado por cima do usuário.")
        return False
    try:
        falar(texto)
        return True
    finally:
        try:
            lock.release()
        except RuntimeError:  # pragma: no cover - lock de outra thread
            pass


# ==========================================
# REGISTRO (auditoria + cooldown)
# ==========================================

def _log_notification(source: str, priority: str, channel: str, outcome: str,
                      dedupe_key: Optional[str] = None) -> None:
    """Grava o resultado em `notification_log`. Falhar aqui nunca interrompe o aviso."""
    try:
        with storage.transaction() as conn:
            conn.execute(
                "INSERT INTO notification_log"
                " (source, priority, channel, dedupe_key, outcome, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (source, priority, channel, dedupe_key, outcome, storage.utc_now_iso()),
            )
    except Exception as exc:
        logger.debug("Não foi possível registrar a notificação: %s", exc)


def _recently_notified(dedupe_key: str, cooldown_minutes: int) -> bool:
    """Já houve uma notificação com esta chave dentro da janela de cooldown?"""
    if not dedupe_key or cooldown_minutes <= 0:
        return False
    corte = storage.to_utc_iso(
        datetime.now(storage.LOCAL_TZ).astimezone(storage.LOCAL_TZ)
        - timedelta(minutes=cooldown_minutes)
    )
    try:
        conn = storage.connect()
    except Exception as exc:
        logger.debug("Cooldown indisponível (%s); seguindo sem dedupe.", exc)
        return False
    try:
        linha = conn.execute(
            "SELECT 1 FROM notification_log"
            " WHERE dedupe_key = ? AND outcome IN ('sent', 'partial') AND created_at >= ?"
            " LIMIT 1",
            (dedupe_key, corte),
        ).fetchone()
        return linha is not None
    except Exception as exc:
        logger.debug("Falha ao consultar cooldown: %s", exc)
        return False
    finally:
        conn.close()


# ==========================================
# OUTBOX (Telegram fora do ar não perde aviso)
# ==========================================

def _enqueue(chat_id: str, text: str, silent: bool) -> None:
    try:
        with storage.transaction() as conn:
            conn.execute(
                "INSERT INTO outbox (channel, chat_id, payload_json, attempts,"
                " next_try_utc, status, created_at) VALUES (?, ?, ?, 0, ?, 'pending', ?)",
                (
                    "telegram",
                    str(chat_id),
                    storage_json({"text": text, "silent": silent}),
                    storage.utc_now_iso(),
                    storage.utc_now_iso(),
                ),
            )
    except Exception as exc:
        logger.error("Falha ao enfileirar mensagem para o Telegram: %s", exc)


def storage_json(payload: Dict[str, Any]) -> str:
    """Serializa o payload da outbox (mesmo formato dos jobs do scheduler)."""
    return storage.json_dumps(payload)


def _send_telegram(text: str, silent: bool,
                   markup: Optional[Dict[str, Any]] = None,
                   chats: Optional[List[str]] = None) -> bool:
    """
    Envia para todos os chats autorizados; enfileira o que falhar.

    Devolve True se **ao menos um** chat recebeu — o aviso cumpriu o papel de sair
    de casa, mesmo que um contato secundário esteja offline.
    """
    # `chats` manda um aviso para o Telegram de uma pessoa só (lembrete por pessoa,
    # F4.3). Sem ele, o aviso é da casa e vai para todos os chats autorizados.
    destinos = [str(c) for c in chats] if chats else sorted(telegram_bot.ALLOWED_CHAT_IDS)
    if not destinos:
        logger.info("Telegram sem chats autorizados; aviso não enviado.")
        return False

    algum = False
    for chat_id in destinos:
        if telegram_bot.send_message(chat_id, text, silent=silent, reply_markup=markup):
            algum = True
        else:
            _enqueue(chat_id, text, silent)
    return algum


def flush_outbox(limit: int = 10) -> int:
    """
    Reenvia mensagens pendentes cujo `next_try_utc` já venceu.

    Chamado pelo loop de polling do Telegram (a cada ciclo), sem thread própria.
    Backoff exponencial por tentativa, com teto; sem `requests`/rede, simplesmente
    não há o que fazer e as linhas continuam pendentes.
    """
    agora = storage.utc_now_iso()
    try:
        conn = storage.connect()
    except Exception as exc:
        logger.debug("Outbox indisponível: %s", exc)
        return 0

    try:
        linhas = conn.execute(
            "SELECT id, chat_id, payload_json, attempts FROM outbox"
            " WHERE status = 'pending' AND next_try_utc <= ?"
            " ORDER BY next_try_utc LIMIT ?",
            (agora, int(limit)),
        ).fetchall()
    except Exception as exc:
        logger.debug("Falha ao ler a outbox: %s", exc)
        linhas = []
    finally:
        conn.close()

    enviados = 0

    for linha in linhas:
        try:
            payload = json.loads(linha["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        texto = payload.get("text", "")
        silencioso = bool(payload.get("silent", False))
        tentativas = int(linha["attempts"]) + 1

        if telegram_bot.send_message(linha["chat_id"], texto, silent=silencioso):
            enviados += 1
            _update_outbox(linha["id"], "sent", tentativas, agora)
        elif tentativas >= OUTBOX_MAX_ATTEMPTS:
            _update_outbox(linha["id"], "failed", tentativas, agora)
            logger.warning("Outbox: mensagem %s descartada após %d tentativas.",
                           linha["id"], tentativas)
        else:
            atraso = min(OUTBOX_MAX_BACKOFF_SECONDS, OUTBOX_RETRY_SECONDS * (2 ** (tentativas - 1)))
            proxima = storage.to_utc_iso(
                datetime.now(storage.LOCAL_TZ) + timedelta(seconds=atraso)
            )
            _update_outbox(linha["id"], "pending", tentativas, proxima)

    if enviados:
        logger.info("Outbox: %d mensagem(ns) entregue(s) ao Telegram.", enviados)
    return enviados


def _update_outbox(row_id: int, status: str, attempts: int, next_try: str) -> None:
    try:
        with storage.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET status = ?, attempts = ?, next_try_utc = ? WHERE id = ?",
                (status, attempts, next_try, row_id),
            )
    except Exception as exc:
        logger.debug("Falha ao atualizar a outbox (%s): %s", row_id, exc)


# ==========================================
# POLÍTICA
# ==========================================

def _decide(priority: str, channel: str, night: bool) -> Dict[str, bool]:
    """Resolve o que fazer: falar? enviar? em silêncio?"""
    prioridade = priority if priority in PRIORITIES else "normal"
    canal = (channel or "auto").lower().strip()
    telegram_disponivel = telegram_bot.TELEGRAM_ENABLED and bool(telegram_bot.ALLOWED_CHAT_IDS)

    pede_voz = canal in ("voice", "both", "auto")
    pede_tg = canal in ("telegram", "both", "auto")

    if canal == "auto":
        # Sem Telegram configurado, "auto" é só voz.
        pede_tg = telegram_disponivel
        pede_voz = True

    if canal == "both" and not telegram_disponivel:
        pede_tg = False

    falar_agora = pede_voz
    silencioso = False
    if night:
        if prioridade == "critical":
            passar = True
        elif prioridade == "normal":
            # Cortesia noturna: nada de voz, só o celular em silêncio.
            passar = False
            silencioso = True
        else:  # low
            passar = False
            silencioso = True
        if not passar:
            falar_agora = False

    return {
        "voice": falar_agora,
        "telegram": pede_tg,
        "silent": silencioso,
        "night": night,
    }


def _outcome(*, voz_ok: bool, tg_ok: bool, queria_voz: bool, queria_tg: bool,
             noite: bool) -> str:
    """
    Classifica o resultado comparando o **intencionado** com o **entregue**.

    A distinção importa: à noite, a voz é suprimida *de propósito* (política), então
    um envio bem-sucedido pelo Telegram é `sent` — não `partial`. `partial` significa
    "pedi dois canais e um falhou"; `failed` significa "nada saiu".
    """
    if not queria_voz and not queria_tg:
        return "suppressed_night" if noite else "failed"

    falhou = (queria_voz and not voz_ok) or (queria_tg and not tg_ok)
    entregou = (queria_voz and voz_ok) or (queria_tg and tg_ok)

    if entregou and not falhou:
        return "sent"
    if entregou:
        return "partial"
    return "failed"


def notify(
    text: str,
    *,
    tts_text: Optional[str] = None,
    telegram_text: Optional[str] = None,
    channel: str = "auto",
    priority: str = "normal",
    dedupe_key: Optional[str] = None,
    cooldown_minutes: int = 0,
    source: str = "aurora",
    earcon_when_night: Optional[str] = None,
    telegram_markup: Optional[Dict[str, Any]] = None,
    telegram_chats: Optional[List[str]] = None,
) -> str:
    """
    Entrega uma mensagem pela voz, pelo Telegram, ou por ambos.

    Retorna o desfecho: `sent` | `partial` | `suppressed_night` |
    `suppressed_cooldown` | `failed`. O desfecho é sempre registrado em
    `notification_log`, o que torna a política auditável depois ("por que a Aurora
    não avisou da máquina?").
    """
    texto_voz = (tts_text or text or "").strip()
    texto_tg = (telegram_text or text or "").strip()
    if not texto_voz and not texto_tg:
        return "failed"

    if _recently_notified(dedupe_key or "", cooldown_minutes):
        logger.info("Aviso '%s' suprimido por cooldown (%d min).", dedupe_key, cooldown_minutes)
        _log_notification(source, priority, channel, "suppressed_cooldown", dedupe_key)
        return "suppressed_cooldown"

    noite = is_night_mode()
    decisao = _decide(priority, channel, noite)

    if not decisao["voice"] and not decisao["telegram"]:
        logger.info("Aviso suprimido no Modo Noturno (prioridade %s).", priority)
        _log_notification(source, priority, channel, "suppressed_night", dedupe_key)
        return "suppressed_night"

    voz_ok = False
    tg_ok = False

    if decisao["voice"]:
        if noite and earcon_when_night:
            # Respostas curtas à noite: um som discreto em vez de uma frase inteira.
            if play_earcon(earcon_when_night, blocking=True):
                voz_ok = True
        if not voz_ok:
            try:
                voz_ok = _speak(texto_voz)
            except Exception:
                logger.exception("Falha ao falar a notificação.")
                voz_ok = False

    if decisao["telegram"]:
        try:
            tg_ok = _send_telegram(
                texto_tg,
                silent=decisao["silent"],
                markup=telegram_markup,
                chats=telegram_chats,
            )
        except Exception:
            logger.exception("Falha ao enviar a notificação ao Telegram.")
            tg_ok = False

    desfecho = _outcome(
        voz_ok=voz_ok,
        tg_ok=tg_ok,
        queria_voz=decisao["voice"],
        queria_tg=decisao["telegram"],
        noite=noite,
    )

    _log_notification(source, priority, channel, desfecho, dedupe_key)
    logger.info(
        "Notificação '%s' (%s/%s) → %s (voz=%s, telegram=%s).",
        source, priority, channel, desfecho, voz_ok, tg_ok,
    )
    return desfecho


def describe() -> Dict[str, Any]:
    """Resumo da política para o log de boot."""
    return {
        "telegram_enabled": telegram_bot.TELEGRAM_ENABLED,
        "chats": len(telegram_bot.ALLOWED_CHAT_IDS),
        "night_mode": is_night_mode(),
        "voice_lock_timeout": VOICE_LOCK_TIMEOUT,
    }


def start() -> None:
    """
    Liga o canal remoto e registra o flush da outbox no ciclo de polling.

    Idempotente; se o Telegram estiver desabilitado, não faz nada.
    """
    telegram_bot.add_maintenance_hook(flush_outbox)
    iniciado = telegram_bot.start()
    logger.info("Notifier pronto: %s", describe())
    if not iniciado:
        logger.info("Notifier operando apenas com voz local.")
