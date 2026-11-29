"""
Áudio recebido no Telegram (F4.4).

Regra da casa: **texto responde texto, áudio responde áudio**.

O caminho é curto de propósito — o áudio não é uma segunda inteligência, é só uma
entrada diferente:

    voice/audio → download → transcrição → mesmo roteador do texto → entrega

Consequência prática: tudo que já funciona por texto ("põe leite na lista", "que horas
são?", "cancela o timer do molho") funciona por áudio sem código novo, e o `/voz on|off`
continua mandando na forma da resposta:

* `/voz on`  → responde em áudio;
* `/voz off` → responde em texto;
* sem preferência salva → espelha a entrada (áudio → áudio), que é o pedido desta fase.

Dependências de sistema: `ffmpeg` (obrigatório para decodificar o `.oga`/Opus que o
Telegram grava) e o pacote Python `SpeechRecognition`. Sem eles o recurso se anuncia
indisponível em vez de fingir que ouviu.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Áudio de 5 minutos de alguém narrando a feira não é comando: é melhor cortar e pedir
# por escrito do que gastar transcrição e contexto à toa.
MAX_DURACAO_SEGUNDOS = 120
MAX_BYTES = 20 * 1024 * 1024  # teto de download da própria Bot API

EXTENSOES_TELEGRAM = {
    "audio/ogg": ".oga",
    "audio/opus": ".oga",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
}

_instalado = threading.local()

MENSAGENS_ERRO = {
    "sem_recognizer": (
        "Recebi seu áudio, mas ainda não consigo ouvir: falta o pacote "
        "SpeechRecognition no servidor. Enquanto isso, me manda por escrito?"
    ),
    "sem_ffmpeg": (
        "Recebi seu áudio, mas falta o ffmpeg aqui pra decodificar o formato do "
        "Telegram. Me manda por escrito que eu resolvo do mesmo jeito."
    ),
    "download": "Não consegui baixar esse áudio. Tenta mandar de novo?",
    "longo": (
        "Esse áudio ficou longo demais pra eu transcrever inteiro. Me conta em "
        "poucas palavras por escrito?"
    ),
    "vazio": "Não consegui entender nada no áudio. Fala de novo, mais perto do microfone?",
    "transcricao": "Não consegui transcrever o áudio agora. Me manda por escrito?",
}


def _chave(chat_id: Any) -> str:
    return str(chat_id).strip()


# --------------------------------------------------------------------------- #
# Transcrição
# --------------------------------------------------------------------------- #
def motor_disponivel() -> Dict[str, Any]:
    """Diz o que existe no servidor, para o `/status` e para o log de boot."""
    try:  # pragma: no cover - depende do ambiente
        import importlib

        importlib.import_module("speech_recognition")
        tem_recognizer = True
    except Exception:
        tem_recognizer = False
    return {
        "recognizer": tem_recognizer,
        "ffmpeg": shutil.which("ffmpeg") is not None,
    }


def _extensao(midia: Dict[str, Any]) -> str:
    mime = str((midia or {}).get("mime_type") or "").strip().lower()
    if mime in EXTENSOES_TELEGRAM:
        return EXTENSOES_TELEGRAM[mime]
    nome = str((midia or {}).get("file_name") or "").strip().lower()
    _, ext = os.path.splitext(nome)
    if ext in (".oga", ".ogg", ".mp3", ".m4a", ".wav", ".flac"):
        return ext
    return ".oga"  # voz do Telegram é Opus em contêiner Ogg


def transcrever(
    audio: bytes, extensao: str = ".oga", idioma: str = "pt-BR"
) -> Tuple[Optional[str], Optional[str]]:
    """
    Transcreve bytes de áudio. Devolve `(texto, erro)` — um dos dois é None.

    Erros são códigos de `MENSAGENS_ERRO`, não exceções: quem chamou precisa responder
    ao usuário, e um áudio ilegível não pode derrubar o polling.
    """
    if not audio:
        return None, "vazio"

    try:
        import speech_recognition as sr
    except Exception:
        logger.info("SpeechRecognition ausente: áudio do Telegram continua sem transcrição.")
        return None, "sem_recognizer"

    if extensao in (".oga", ".ogg", ".opus") and shutil.which("ffmpeg") is None:
        logger.warning("ffmpeg ausente: não consigo abrir o Opus do Telegram.")
        return None, "sem_ffmpeg"

    caminho = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=extensao) as arquivo:
            arquivo.write(audio)
            caminho = arquivo.name

        reconhecedor = sr.Recognizer()
        with sr.AudioFile(caminho) as fonte:
            dados = reconhecedor.record(fonte)
        texto = reconhecedor.recognize_google(dados, language=idioma)
    except sr.UnknownValueError:
        return None, "vazio"
    except sr.RequestError as exc:
        logger.warning("Serviço de transcrição recusou o pedido (%s).", exc)
        return None, "transcricao"
    except Exception as exc:
        logger.warning("Falha ao transcrever áudio (%s).", exc)
        return None, "transcricao"
    finally:
        if caminho:
            try:
                os.unlink(caminho)
            except OSError:
                pass

    limpo = " ".join(str(texto or "").split()).strip()
    if not limpo:
        return None, "vazio"
    logger.info("Áudio transcrito (%d bytes): %s", len(audio), limpo[:120])
    return limpo, None


# --------------------------------------------------------------------------- #
# Fluxo do chat
# --------------------------------------------------------------------------- #
def _responder_texto(chat_id: str, texto: str) -> None:
    try:
        from refatored import telegram_bot

        telegram_bot.send_message(chat_id, texto)
    except Exception:  # pragma: no cover
        logger.exception("Não consegui responder o chat %s.", chat_id)


def _deve_responder_em_audio(chat_id: str, texto: str) -> bool:
    """
    Áudio entra, áudio sai — a menos que o chat tenha escolhido o contrário.

    `/voz on` manda em áudio; `/voz off` mandado explicitamente pede texto; sem escolha
    salva, espelha a entrada (era exatamente o pedido: áudio → áudio).
    """
    try:
        from refatored import telegram_voice

        preferencia = telegram_voice.preferencia(chat_id)
    except Exception:  # pragma: no cover
        preferencia = None

    try:
        from refatored import telegram_voice

        # Pedido explícito na própria fala vence até o `/voz on`.
        if telegram_voice.pediu_texto(texto):
            return False
    except Exception:  # pragma: no cover
        pass

    if preferencia is not None:
        return bool(preferencia)
    # Sem `/voz` salvo: espelha a entrada (áudio → áudio), que é a regra desta fase.
    return True


def handle_audio(chat_id: str, _mensagem: Dict[str, Any],
                 _contexto: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """
    Handler registrado em `telegram_bot.register_audio_handler`.

    Devolve sempre None: a entrega acontece aqui, porque a forma (texto ou áudio)
    depende do que o chat escolheu.
    """
    from refatored import telegram_bot

    contexto = _contexto or {}
    midia = contexto.get("media") or _mensagem.get("voice") or _mensagem.get("audio") or {}
    if not isinstance(midia, dict):
        return None

    duracao = midia.get("duration")
    if isinstance(duracao, (int, float)) and duracao > MAX_DURACAO_SEGUNDOS:
        logger.info("Áudio de %.0fs acima do limite (%ss); respondendo em texto.",
                    duracao, MAX_DURACAO_SEGUNDOS)
        _responder_texto(chat_id, MENSAGENS_ERRO["longo"])
        return None

    file_id = midia.get("file_id")
    if not file_id:
        return None

    audio = telegram_bot.download_file(str(file_id), max_bytes=MAX_BYTES)
    if not audio:
        _responder_texto(chat_id, MENSAGENS_ERRO["download"])
        return None

    texto, erro = transcrever(audio, extensao=_extensao(midia))
    if erro or not texto:
        _responder_texto(chat_id, MENSAGENS_ERRO.get(erro or "transcricao",
                                                      MENSAGENS_ERRO["transcricao"]))
        return None

    _despachar(chat_id, texto)
    return None


def _despachar(chat_id: str, texto: str) -> None:
    """Manda a transcrição pelo mesmo caminho do texto digitado."""
    from refatored import telegram_assistant, telegram_router

    em_audio = _deve_responder_em_audio(chat_id, texto)
    with telegram_assistant.responder_em_audio(em_audio):
        resposta = telegram_router.handle_text(chat_id, texto)
        if isinstance(resposta, str) and resposta.strip():
            # Passo sem entrega própria (confirmação de lembrete, lista, recado): quem
            # formata é o passo, mas a boca é daqui — e continua sendo áudio, porque a
            # entrega acontece dentro do bloco que força o formato.
            telegram_assistant.entregar(chat_id, resposta, pedido=texto)


def install() -> bool:
    """Liga o handler de áudio no transporte. Idempotente."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_audio_handler(handle_audio)
        estado = motor_disponivel()
        if not estado["recognizer"] or not estado["ffmpeg"]:
            logger.info(
                "Áudio do Telegram registrado, mas incompleto (recognizer=%s, ffmpeg=%s).",
                estado["recognizer"], estado["ffmpeg"],
            )
        else:
            logger.debug("Handler de áudio do Telegram instalado.")
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("Não consegui instalar o handler de áudio: %s", exc)
        return False
