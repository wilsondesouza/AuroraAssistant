"""
Aurora inteira no Telegram (F4.3, opção B).

O texto livre que chega no chat passa pelo **mesmo** `IntentRouter` da voz: hora, clima,
luzes, listas, lembretes, recados, rotinas, cozinha, avisos, insights, timers, memória e
conversa com LLM. Nada é reimplementado aqui — o valor deste módulo é o contrário:
garantir que o turno do Telegram não saia pelo alto-falante da sala (quem escreve está
longe de casa) e devolver a resposta como texto, com áudio opcional.
"""

import contextlib
import logging
import threading
from typing import Optional

from refatored import telegram_bot, telegram_router, telegram_voice

logger = logging.getLogger(__name__)

# Áudio que chegou no chat pede áudio de volta mesmo com `/voz` nunca configurado.
# Fica em thread-local porque o polling atende um chat por vez em cada thread.
_local = threading.local()


@contextlib.contextmanager
def responder_em_audio(ligado: bool = True):
    """Força a resposta em áudio enquanto durar o bloco (áudio → áudio)."""
    anterior = getattr(_local, "forcar_audio", False)
    _local.forcar_audio = bool(ligado)
    try:
        yield
    finally:
        _local.forcar_audio = anterior


def _audio_forcado() -> bool:
    return bool(getattr(_local, "forcar_audio", False))


def entregar(chat_id: str, texto: str, pedido: str = "") -> None:
    """
    Entrega a resposta ao chat na forma que ele escolheu.

    `pedido` é a fala original do usuário, não a resposta: é nela que ele diz "me manda
    em áudio" ou "só por texto". Sem isso, o formato dependeria do texto da Aurora.

    Texto é a garantia de entrega; áudio é o conforto. Se o áudio falhar (TTS fora,
    arquivo grande, Telegram recusando), o texto sai — nunca os dois silêncios.
    """
    frase = (texto or "").strip()
    if not frase:
        return

    fala = (pedido or "").strip() or frase
    em_audio = telegram_voice.wants_audio(chat_id, fala)
    if _audio_forcado() and not telegram_voice.pediu_texto(fala):
        em_audio = True

    if em_audio:
        logger.info("Resposta em áudio (chat %s): %s", chat_id, frase[:500])
        if telegram_voice.speak_reply(chat_id, frase):
            return
        logger.warning("Áudio não saiu; mandando a resposta em texto (chat %s).", chat_id)

    if not telegram_bot.send_message(chat_id, frase):
        logger.warning("Não consegui responder o chat %s.", chat_id)

# Frases que só fazem sentido com o alto-falante não precisam de tratamento especial:
# o roteador devolve o texto e a casa fica em silêncio (ver `intent_router.modo_texto`).


def answer(chat_id: str, texto: str) -> Optional[str]:
    """
    Resposta para uma mensagem livre: manda o texto (e o áudio, quando pedido).

    Devolve sempre None — a entrega acontece aqui, porque a forma (texto ou só áudio)
    depende da configuração do chat.
    Resposta vazia (`SilentOk`, como "para" de parar de falar) não vira mensagem: um
    balão em branco no celular é pior do que o silêncio.
    """
    frase = (texto or "").strip()
    if not frase:
        return None

    resultado: dict = {}
    try:
        from refatored import intent_router as modulo_roteador

        with modulo_roteador.modo_texto():
            resultado = modulo_roteador.intent_router.processar_mensagem(frase)
        resposta = str((resultado or {}).get("message") or "").strip()
    except Exception:
        # A desculpa também passa pela entrega abaixo: erro no roteador não pode
        # deixar o usuário sem resposta nenhuma.
        logger.exception("Falha ao processar a mensagem do Telegram.")
        resposta = "Deu um problema aqui pra entender isso. Tenta de novo em instantes?"
    if not resposta:
        logger.debug("Turno do Telegram sem resposta falada (intent=%s).",
                     (resultado or {}).get("intent"))
        return None

    # A resposta sai daqui, em vez de voltar como string, porque a forma de entrega
    # depende do canal: com áudio ligado o texto é só registro no log.
    entregar(chat_id, resposta, pedido=frase)
    return None


def register() -> bool:
    """
    Instala o passo final da cadeia de texto livre.

    Vem por último de propósito: confirmação de lembrete, `/comandos` e recados
    respondem antes; o que sobra é conversa, e conversa é com o roteador.
    """
    try:
        telegram_router.register_step("assistant", answer)
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar o assistant do Telegram: %s", exc)
        return False
