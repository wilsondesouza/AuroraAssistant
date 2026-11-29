"""
Roteador de texto livre do Telegram (F4.3).

Um único handler de texto no `telegram_bot` — caso contrário a última feature a
registrar roubaria as mensagens das outras. Cada módulo registra um **passo** com
nome; o roteador tenta na ordem de registro e para no primeiro que responder.

Regra de ouro: um passo devolve `None` quando não reconhece a frase. Texto vazio,
exceção ou resposta vazia também caem para o próximo passo, então um passo quebrado
degrada a conversa, não a derruba.
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

Step = Callable[[str, str], Optional[str]]

_steps: List[Tuple[str, Step]] = []
_lock = None


def _lock_init():
    global _lock
    if _lock is None:
        import threading

        _lock = threading.RLock()
    return _lock


def register_step(name: str, func: Step) -> None:
    """
    Registra (ou substitui) um passo. Idempotente pelo nome: subir o app duas vezes
    no mesmo processo não duplica a cadeia.
    """
    if not callable(func):
        raise ValueError("passo do roteador não é chamável")
    nome = (name or "").strip().lower()
    if not nome:
        raise ValueError("passo sem nome")
    with _lock_init():
        for indice, (existente, _) in enumerate(_steps):
            if existente == nome:
                _steps[indice] = (nome, func)
                return
        _steps.append((nome, func))


def steps() -> List[str]:
    """Nomes dos passos instalados, na ordem em que serão tentados."""
    with _lock_init():
        return [nome for nome, _ in _steps]


def handle_text(chat_id: str, texto: str,
                _contexto: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Passa a frase pelos passos e devolve a primeira resposta não vazia."""
    frase = (texto or "").strip()
    if not frase:
        return None

    with _lock_init():
        cadeia = list(_steps)

    for nome, passo in cadeia:
        try:
            resposta = passo(str(chat_id), frase)
        except Exception:
            logger.exception("Passo '%s' falhou no texto livre; seguindo para o próximo.", nome)
            continue
        if isinstance(resposta, str) and resposta.strip():
            logger.debug("Texto livre resolvido pelo passo '%s'.", nome)
            return resposta
    return None


def install() -> bool:
    """Liga o roteador no `telegram_bot`. Só um handler de texto, sempre este."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_text_handler(handle_text)
        logger.debug("Roteador de texto livre instalado (%d passos).", len(steps()))
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível instalar o roteador de texto: %s", exc)
        return False
