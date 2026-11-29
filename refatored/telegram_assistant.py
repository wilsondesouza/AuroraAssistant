"""
Aurora inteira no Telegram (F4.3, opção B).

O texto livre que chega no chat passa pelo **mesmo** `IntentRouter` da voz: hora, clima,
luzes, listas, lembretes, recados, rotinas, cozinha, avisos, insights, timers, memória e
conversa com LLM. Nada é reimplementado aqui — o valor deste módulo é o contrário:
garantir que o turno do Telegram não saia pelo alto-falante da sala (quem escreve está
longe de casa) e devolver a resposta como texto, com áudio opcional.
"""

import logging
from typing import Optional

from refatored import telegram_bot, telegram_router, telegram_voice

logger = logging.getLogger(__name__)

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
    em_audio = telegram_voice.wants_audio(chat_id, frase)

    if em_audio:
        logger.info("Resposta em áudio (chat %s): %s", chat_id, resposta[:500])
        if telegram_voice.speak_reply(chat_id, resposta):
            return None
        # Áudio fora do ar, TTS sem cota, arquivo grande: o usuário não pode ficar sem
        # resposta, então cai para o texto — que já está no log de qualquer forma.
        logger.warning("Áudio não saiu; mandando a resposta em texto (chat %s).", chat_id)

    if not telegram_bot.send_message(chat_id, resposta):
        logger.warning("Não consegui responder o chat %s.", chat_id)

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
