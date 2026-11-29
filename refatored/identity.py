"""
Identidade de quem está falando com a Aurora (F4.4).

O canal de voz é a casa: não há pessoa identificada. O Telegram, sim: cada conversa
privada é de alguém, e o `config/family.json` já mapeia morador → `telegram_chat_id`.

Daqui sai uma noção só de identidade, usada por lembretes, timers, memória e anúncios:

* `current_chat()` — o chat do turno atual (None quando o turno é da voz da casa).
* `current_person()` — o morador dono desse chat, ou None.
* `chat_context(chat_id)` — contexto que marca o turno (thread-local, como o
  `intent_router.modo_texto()`): o turno de voz roda noutra thread e segue sem dono.

Escopo de visibilidade é o que essas funções alimentam: item com dono só aparece e só é
concluído no chat do dono; item sem dono é da casa e aparece em todo lugar.
"""

import logging
import threading
from contextlib import contextmanager
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_estado = threading.local()


def _normalizar(chat_id: Any) -> Optional[str]:
    """Chat do Telegram é numérico; normalizamos para string sem espaços."""
    if chat_id is None:
        return None
    texto = str(chat_id).strip()
    if not texto:
        return None
    try:
        return str(int(texto))
    except (TypeError, ValueError):
        return texto


def current_chat() -> Optional[str]:
    """Chat do turno atual, ou None (voz da casa, CLI, job do scheduler)."""
    return getattr(_estado, "chat", None)


@contextmanager
def chat_context(chat_id: Any):
    """
    Marca o turno como sendo de um chat. Restaura o anterior ao sair, para um turno
    aninhado não vazar identidade para quem chamou.
    """
    anterior = getattr(_estado, "chat", None)
    _estado.chat = _normalizar(chat_id)
    try:
        yield _estado.chat
    finally:
        _estado.chat = anterior


def person_for_chat(chat_id: Any) -> Optional[Dict[str, Any]]:
    """Morador cadastrado dono daquele chat (`telegram_chat_id`), se existir."""
    alvo = _normalizar(chat_id)
    if not alvo:
        return None
    try:
        from refatored import family_messages

        return family_messages.member_by_chat(alvo)
    except Exception:  # pragma: no cover - família é opcional
        logger.debug("Não consegui resolver o morador do chat.", exc_info=True)
        return None


def current_person() -> Optional[Dict[str, Any]]:
    return person_for_chat(current_chat())


def current_name() -> str:
    """Nome falado de quem está falando ("Ana"), ou "" quando não se sabe."""
    pessoa = current_person()
    return str(pessoa.get("name") or "").strip() if pessoa else ""


def owner_scope(chat_id: Any = None) -> Optional[str]:
    """
    Chave de dono para consultas: o chat informado ou, sem ele, o do turno atual.

    Devolve None para "sem dono" — é o que a voz da casa usa, e é o que faz um item
    privado não aparecer para quem não é o dono.
    """
    return _normalizar(chat_id) if chat_id is not None else current_chat()


def is_owner(chat_id: Any, owner_chat_id: Any) -> bool:
    """O chat é dono do item? Item sem dono é de todos (casa)."""
    dono = _normalizar(owner_chat_id)
    if not dono:
        return True
    return _normalizar(chat_id) == dono
