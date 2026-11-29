"""
Resposta em áudio no Telegram (F4.3, opção B).

Política: **texto sempre**, áudio quando pedido. Duas formas de pedir:

* `/voz on` — passa a mandar áudio em toda resposta daquele chat (gravado em
  `settings`, sobrevive ao restart e é por chat: quem liga no celular do trabalho não
  liga no da cozinha).
* "manda em áudio", "responde por voz" na própria mensagem — vale só para a resposta
  daquele pedido.

Síntese reaproveita o `tts_client` do projeto (mesmos provedores e fallbacks da voz da
casa). Qualquer falha — TTS fora do ar, áudio grande demais, Telegram recusando — volta
`False` em silêncio: o texto já foi respondido, então o usuário nunca fica sem resposta.
"""

import logging
import re
from typing import Any, Dict, Optional

from refatored import storage, telegram_bot

logger = logging.getLogger(__name__)

SETTING_PREFIX = "telegram_voice"

# O Telegram recusa áudio acima de 50 MB; ficamos bem abaixo disso porque sintetizar
# uma resposta gigante só para receber erro é desperdício de cota de TTS.
MAX_AUDIO_BYTES = 20 * 1024 * 1024

# Pedido explícito de áudio na própria mensagem.
_RE_PEDIDO_AUDIO = re.compile(
    r"\b(?:manda|mande|envia|envie|responde|responda|fala|fale|grava|grave)\b"
    r"[^.?!]{0,25}?\b(?:em\s+[áa]udio|por\s+[áa]udio|com\s+[áa]udio|em\s+voz|"
    r"por\s+voz|falando|num\s+[áa]udio)\b"
    r"|\b(?:em|por)\s+[áa]udio\b",
    re.IGNORECASE,
)

_RE_PEDIDO_SO_TEXTO = re.compile(
    r"\b(?:s[óo]\s+(?:por\s+)?texto|sem\s+[áa]udio|n[ãa]o\s+precisa\s+de\s+[áa]udio)\b",
    re.IGNORECASE,
)


def _chave(chat_id: Any) -> str:
    return f"{SETTING_PREFIX}:{str(chat_id).strip()}"


def is_enabled(chat_id: Any) -> bool:
    """O chat está com áudio ligado por `/voz on`?"""
    valor = (storage.get_setting(_chave(chat_id), "off") or "off").strip().lower()
    return valor in ("on", "1", "true", "ligado", "sim")


def set_enabled(chat_id: Any, ligado: bool) -> bool:
    return storage.set_setting(_chave(chat_id), "on" if ligado else "off")


def preferencia(chat_id: Any) -> Optional[bool]:
    """
    A escolha salva do chat: True (`/voz on`), False (`/voz off`) ou None (nunca disse).

    O `None` existe pela F4.4: quando ninguém escolheu nada, quem chega por áudio
    merece resposta em áudio — sem confundir com um `/voz off` consciente.
    """
    valor = storage.get_setting(_chave(chat_id), None)
    if valor is None:
        return None
    return str(valor).strip().lower() in ("on", "1", "true", "ligado", "sim")


def pediu_texto(texto: str) -> bool:
    """A própria frase pede resposta escrita? ("manda só por texto")"""
    return bool(_RE_PEDIDO_SO_TEXTO.search(texto or ""))


def wants_audio(chat_id: Any, texto: str) -> bool:
    """
    Decide se esta resposta deve ir em áudio.

    Pedido explícito na mensagem vence a configuração nos dois sentidos: "manda em
    áudio" liga mesmo com `/voz off`, e "só por texto" cala mesmo com `/voz on`.
    """
    frase = texto or ""
    if pediu_texto(frase):
        return False
    if _RE_PEDIDO_AUDIO.search(frase):
        return True
    return is_enabled(chat_id)


def synthesize(texto: str) -> Optional[tuple]:
    """Bytes de áudio + extensão, ou None quando o TTS não coopera."""
    limpo = (texto or "").strip()
    if not limpo:
        return None
    try:
        from refatored.tts_client import tts_client

        resultado = tts_client.sintetizar(limpo)
    except Exception:
        logger.exception("Falha ao sintetizar a resposta em áudio.")
        return None
    if not resultado:
        return None
    audio, ext = resultado[0], resultado[1]
    if not audio:
        return None
    if len(audio) > MAX_AUDIO_BYTES:
        logger.warning("Áudio de %d bytes acima do limite; mandando só o texto.", len(audio))
        return None
    return audio, ext or ".mp3"


def speak_reply(chat_id: Any, texto: str) -> bool:
    """
    Manda a resposta como áudio. Devolve True só quando o Telegram confirmou.

    Chamado **depois** do texto: o texto é a garantia de entrega, o áudio é o conforto.
    """
    if not telegram_bot.TELEGRAM_ENABLED:
        return False
    sintetizado = synthesize(texto)
    if sintetizado is None:
        return False
    audio, ext = sintetizado
    enviado = telegram_bot.send_voice(chat_id, audio, ext=ext)
    if enviado:
        logger.info("Resposta em áudio enviada (chat %s, %d bytes).", chat_id, len(audio))
    return enviado


def _cmd_voz(chat_id: str, argumentos: str, _contexto: Dict[str, Any]) -> str:
    """`/voz`, `/voz on`, `/voz off` — por chat, gravado no banco."""
    pedido = (argumentos or "").strip().lower()
    if pedido in ("on", "ligar", "liga", "1", "sim"):
        set_enabled(chat_id, True)
        return "Pronto: a partir de agora eu respondo em texto e em áudio por aqui."
    if pedido in ("off", "desligar", "desliga", "0", "não", "nao"):
        set_enabled(chat_id, False)
        return "Áudio desligado neste chat. Continuo respondendo por texto."
    estado = "ligado" if is_enabled(chat_id) else "desligado"
    return (
        f"Áudio está {estado} neste chat.\n"
        "/voz on — texto + áudio em toda resposta\n"
        "/voz off — só texto\n"
        "Dá para pedir uma vez só: \"manda em áudio\"."
    )


def register_telegram_commands() -> bool:
    """Registra `/voz` (idempotente)."""
    try:
        telegram_bot.register_command("voz", _cmd_voz)
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar /voz: %s", exc)
        return False
