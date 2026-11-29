"""
Áudio recebido no Telegram (F4.4).

Regra da casa: **texto responde texto, áudio responde áudio**.

O caminho é curto de propósito — o áudio não é uma segunda inteligência, é só uma
entrada diferente:

    voice/audio → download → ffmpeg (WAV 16 kHz mono) → transcrição → mesmo roteador

Consequência prática: tudo que já funciona por texto ("põe leite na lista", "que horas
são?", "cancela o timer do molho") funciona por áudio sem código novo, e o `/voz on|off`
continua mandando na forma da resposta:

* `/voz on`  → responde em áudio;
* `/voz off` → responde em texto;
* sem preferência salva → espelha a entrada (áudio → áudio), que é o pedido desta fase.

**Por que o ffmpeg aparece aqui, e não dentro do `speech_recognition`:** o Telegram grava
a nota de voz em Ogg/Opus, e o `speech_recognition` só abre WAV, AIFF e FLAC — quando não
reconhece o arquivo ele *assume que é FLAC* e chama o conversor de FLAC, o que num `.oga`
resulta em:

    ValueError: Audio file could not be read as PCM WAV, AIFF/AIFF-C, or Native FLAC

Ou seja: ter ffmpeg instalado não ajudava em nada, porque ele nunca era chamado para Ogg.
A conversão é feita aqui, explicitamente, com o erro do ffmpeg registrado e visível em
`/audio`. Nenhuma dependência nova de Python: o STT continua sendo o da casa.
"""

from __future__ import annotations

import importlib
import logging
import math
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Áudio de 5 minutos de alguém narrando a feira não é comando: é melhor cortar e pedir
# por escrito do que gastar transcrição e contexto à toa.
MAX_DURACAO_SEGUNDOS = 120
MAX_BYTES = 20 * 1024 * 1024  # teto de download da própria Bot API

# Formato que o STT da casa consome bem (e que o `speech_recognition` sabe abrir).
TAXA_WAV = 16000
CONVERSAO_TIMEOUT = 90

FFMPEG_BIN = (os.getenv("AURORA_FFMPEG") or "ffmpeg").strip()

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

MENSAGENS_ERRO = {
    "sem_recognizer": (
        "Recebi seu áudio, mas ainda não consigo ouvir: falta o pacote "
        "SpeechRecognition no servidor. Enquanto isso, me manda por escrito?"
    ),
    "sem_ffmpeg": (
        "Recebi seu áudio, mas falta o ffmpeg aqui pra abrir o formato do Telegram "
        "(`sudo apt install ffmpeg`). Me manda por escrito que eu resolvo do mesmo jeito."
    ),
    "formato": (
        "Não consegui abrir esse áudio: o ffmpeg recusou o formato. "
        "Manda `/audio` que eu mostro o diagnóstico e o motivo exato."
    ),
    "download": "Não consegui baixar esse áudio. Tenta mandar de novo?",
    "longo": (
        "Esse áudio ficou longo demais pra eu transcrever inteiro. Me conta em "
        "poucas palavras por escrito?"
    ),
    "vazio": "Não consegui entender nada no áudio. Fala de novo, mais perto do microfone?",
    "transcricao": "Não consegui transcrever o áudio agora. Me manda por escrito?",
}

# Último problema, para o `/audio` contar o que aconteceu de verdade.
_ultimo_erro: Dict[str, Any] = {}
_estado_lock = threading.Lock()

_instalado = threading.local()


def _chave(chat_id: Any) -> str:
    return str(chat_id).strip()


def _registrar_erro(codigo: str, detalhe: str = "") -> None:
    with _estado_lock:
        _ultimo_erro.clear()
        _ultimo_erro.update({
            "codigo": codigo,
            "detalhe": (detalhe or "").strip()[:400],
            "quando": datetime.now().strftime("%d/%m %H:%M:%S"),
        })


def _registrar_sucesso() -> None:
    with _estado_lock:
        _ultimo_erro.clear()


def ultimo_erro() -> Dict[str, Any]:
    """Cópia do último erro de áudio (vazio se o último áudio foi transcrito)."""
    with _estado_lock:
        return dict(_ultimo_erro)


# --------------------------------------------------------------------------- #
# ffmpeg
# --------------------------------------------------------------------------- #
def _ffmpeg() -> Optional[str]:
    """Caminho do ffmpeg (PATH ou `AURORA_FFMPEG`), ou None se não existir."""
    caminho = shutil.which(FFMPEG_BIN)
    if caminho:
        return caminho
    candidato = Path(FFMPEG_BIN)
    if candidato.is_file():
        return str(candidato)
    return None


def _extensao(midia: Dict[str, Any]) -> str:
    mime = str((midia or {}).get("mime_type") or "").strip().lower()
    if mime in EXTENSOES_TELEGRAM:
        return EXTENSOES_TELEGRAM[mime]
    nome = str((midia or {}).get("file_name") or "").strip().lower()
    _, ext = os.path.splitext(nome)
    if ext in (".oga", ".ogg", ".mp3", ".m4a", ".wav", ".flac"):
        return ext
    return ".oga"  # voz do Telegram é Opus em contêiner Ogg


def converter_para_wav(origem: str, destino: Optional[str] = None) -> Tuple[Optional[str], str]:
    """
    Converte qualquer áudio para WAV 16 kHz mono (PCM 16 bits).

    Devolve `(caminho_wav, "")` ou `(None, motivo)` — o motivo vai para o log e para o
    `/audio`, porque "não deu" sem o erro do ffmpeg não ajuda ninguém.
    """
    ff = _ffmpeg()
    if ff is None:
        return None, f"ffmpeg não encontrado (procurei '{FFMPEG_BIN}' no PATH)"

    saida = destino or f"{origem}.wav"
    comando = [
        ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-i", origem,
        "-vn",                       # sem capa/arte embutida
        "-ac", "1",                  # mono
        "-ar", str(TAXA_WAV),        # 16 kHz: o que o STT espera
        "-acodec", "pcm_s16le",
        "-f", "wav",
        saida,
    ]
    try:
        processo = subprocess.run(
            comando, capture_output=True, text=True, timeout=CONVERSAO_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        return None, f"ffmpeg passou de {CONVERSAO_TIMEOUT}s convertendo o áudio"
    except OSError as exc:
        return None, f"não consegui executar o ffmpeg: {exc}"

    if processo.returncode != 0:
        detalhe = _ultima_linha(processo.stderr or processo.stdout)
        return None, detalhe or f"ffmpeg saiu com código {processo.returncode}"

    arquivo = Path(saida)
    if not arquivo.exists() or arquivo.stat().st_size <= 44:  # 44 = cabeçalho WAV vazio
        return None, "o ffmpeg não gerou áudio (arquivo vazio)"
    return saida, ""


def _ultima_linha(texto: str) -> str:
    linhas = [linha.strip() for linha in (texto or "").splitlines() if linha.strip()]
    return linhas[-1][:300] if linhas else ""


# --------------------------------------------------------------------------- #
# Transcrição
# --------------------------------------------------------------------------- #
def _stt_disponivel() -> bool:
    try:
        importlib.import_module("speech_recognition")
        return True
    except Exception:
        return False


def motor_disponivel() -> Dict[str, Any]:
    """Diz o que existe no servidor, para o `/status`, `/audio` e o log de boot."""
    return {"recognizer": _stt_disponivel(), "ffmpeg": _ffmpeg() is not None}


def _transcrever_wav(caminho_wav: str) -> Tuple[Optional[str], Optional[str]]:
    """Transcreve um WAV já convertido, usando o **mesmo** STT da casa."""
    try:
        import speech_recognition as sr
    except Exception:
        return None, "sem_recognizer"

    try:
        from refatored.speech_input import speech_input

        texto = speech_input.transcrever_arquivo(caminho_wav)
    except sr.UnknownValueError:
        return None, "vazio"
    except sr.RequestError as exc:
        logger.warning("Serviço de transcrição recusou o pedido: %s", exc)
        _registrar_erro("transcricao", str(exc))
        return None, "transcricao"
    except Exception as exc:
        logger.warning("Falha ao transcrever o áudio: %s", exc)
        _registrar_erro("transcricao", str(exc))
        return None, "transcricao"

    limpo = " ".join(str(texto or "").split()).strip()
    if not limpo:
        return None, "vazio"
    return limpo, None


def transcrever(
    audio: bytes, extensao: str = ".oga", idioma: str = "pt-BR"
) -> Tuple[Optional[str], Optional[str]]:
    """
    Transcreve bytes de áudio. Devolve `(texto, erro)` — um dos dois é None.

    Erros são códigos de `MENSAGENS_ERRO`, não exceções: quem chamou precisa responder
    ao usuário, e um áudio ilegível não pode derrubar o polling.
    """
    if not audio:
        _registrar_erro("vazio", "nenhum byte recebido")
        return None, "vazio"

    if not _stt_disponivel():
        logger.info("SpeechRecognition ausente: áudio do Telegram fica sem transcrição.")
        _registrar_erro("sem_recognizer", "pacote SpeechRecognition não instalado")
        return None, "sem_recognizer"

    if _ffmpeg() is None:
        logger.warning("ffmpeg ausente: não consigo abrir o Ogg/Opus do Telegram.")
        _registrar_erro("sem_ffmpeg", "ffmpeg não está no PATH")
        return None, "sem_ffmpeg"

    pasta = tempfile.mkdtemp(prefix="aurora-tg-audio-")
    origem = os.path.join(pasta, f"entrada{extensao}")
    try:
        with open(origem, "wb") as arquivo:
            arquivo.write(audio)

        inicio = time.monotonic()
        caminho_wav, motivo = converter_para_wav(origem)
        if caminho_wav is None:
            logger.warning("ffmpeg não converteu o áudio (%s).", motivo)
            _registrar_erro("formato", motivo)
            return None, "formato"
        logger.debug("Áudio convertido para WAV em %.0f ms.", (time.monotonic() - inicio) * 1000)

        texto, erro = _transcrever_wav(caminho_wav)
        if erro or not texto:
            if erro == "vazio":
                _registrar_erro("vazio", "o STT não entendeu nenhuma palavra")
            return None, erro or "transcricao"

        _registrar_sucesso()
        return texto, None
    finally:
        shutil.rmtree(pasta, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Diário do recurso (`/audio`)
# --------------------------------------------------------------------------- #
def _versao_ffmpeg(ff: str) -> str:
    try:
        saida = subprocess.run(
            [ff, "-hide_banner", "-version"], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception:
        return "desconhecida"
    primeira = (saida or "").strip().splitlines()
    if not primeira:
        return "desconhecida"
    # "ffmpeg version n9.0.2 Copyright (c) …" → só a versão, o resto é ruído no balão.
    return primeira[0].split(" Copyright")[0][:60]


def _suporta(ff: str, tipo: str, alvo: str) -> bool:
    """`tipo` é "decoders" ou "encoders"; `alvo` casa por substring (ex.: "opus")."""
    try:
        saida = subprocess.run(
            [ff, "-hide_banner", f"-{tipo}"], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception:
        return False
    # As linhas da lista têm o formato "  V..... opus   Opus (decoder)": o nome está no
    # segundo campo. Casar por substring acharia "libopus" no lugar errado.
    alvo = alvo.lower()
    for linha in (saida or "").splitlines():
        campos = linha.split()
        if len(campos) >= 2 and campos[1].lower() == alvo:
            return True
    return False


def _wav_de_teste(caminho: str, segundos: float = 0.4, taxa: int = 16000) -> None:
    """Gera um WAV curto (senoide) para provar que o caminho de conversão funciona."""
    total = int(taxa * segundos)
    with wave.open(caminho, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(taxa)
        quadros = bytearray()
        for i in range(total):
            amostra = int(12000 * math.sin(2 * math.pi * 440 * i / taxa))
            quadros += struct.pack("<h", amostra)
        wav.writeframes(bytes(quadros))


def autoteste_conversao() -> Tuple[bool, str]:
    """
    Prova o caminho do Telegram sem depender de um áudio real:

        senoide WAV → Ogg/Opus (como o Telegram grava) → WAV 16 kHz (o que o STT lê)
    """
    ff = _ffmpeg()
    if ff is None:
        return False, f"ffmpeg não encontrado (procurei '{FFMPEG_BIN}')"

    pasta = tempfile.mkdtemp(prefix="aurora-audio-diag-")
    try:
        origem = os.path.join(pasta, "teste.wav")
        ogg = os.path.join(pasta, "teste.oga")
        _wav_de_teste(origem)

        processo = subprocess.run(
            [ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", origem,
             "-c:a", "libopus", "-b:a", "24k", "-f", "ogg", ogg],
            capture_output=True, text=True, timeout=CONVERSAO_TIMEOUT, check=False,
        )
        if processo.returncode != 0 or not Path(ogg).exists():
            detalhe = _ultima_linha(processo.stderr) or "ffmpeg sem codificador libopus"
            return False, f"não consegui gerar o Ogg/Opus de teste: {detalhe}"

        wav, motivo = converter_para_wav(ogg)
        if wav is None:
            return False, f"não consegui abrir o Ogg/Opus de teste: {motivo}"
        return True, "conversão de teste ok"
    except subprocess.TimeoutExpired:
        return False, "o ffmpeg travou no teste de conversão"
    except Exception as exc:  # pragma: no cover - defensivo
        return False, f"teste de conversão falhou: {exc}"
    finally:
        shutil.rmtree(pasta, ignore_errors=True)


def diagnostico() -> str:
    """Texto do `/audio`: tudo o que decide se um áudio pode ser transcrito."""
    ff = _ffmpeg()
    linhas = ["🎧 *Áudio recebido — diagnóstico*"]

    if ff:
        linhas.append(f"ffmpeg: `{ff}`")
        linhas.append(f"versão: {_versao_ffmpeg(ff)}")
        opus_decode = _suporta(ff, "decoders", "opus")
        linhas.append(
            "opus (ler o .oga do Telegram): " + ("sim" if opus_decode else "*não*")
        )
        ok, detalhe = autoteste_conversao()
        linhas.append("conversão de teste: " + ("ok" if ok else f"*falhou* — {detalhe}"))
    else:
        linhas.append(f"ffmpeg: *não encontrado* (procurei '{FFMPEG_BIN}')")
        linhas.append("→ `sudo apt install ffmpeg` e reinicie a Aurora")

    if _stt_disponivel():
        try:
            versao = importlib.metadata.version("SpeechRecognition")
        except Exception:  # pragma: no cover
            versao = "instalado"
        backend = "?"
        try:
            from refatored.speech_input import speech_input

            speech_input.ensure_ready()
            backend = speech_input._backend or "?"
        except Exception:
            backend = "indisponível"
        linhas.append(f"SpeechRecognition: {versao}")
        aviso = " (nuvem — o áudio sai da rede local)" if backend == "google" else ""
        linhas.append(f"transcrição: {backend}{aviso}")
    else:
        linhas.append("SpeechRecognition: *não instalado*")

    erro = ultimo_erro()
    if erro:
        linhas.append("")
        linhas.append(f"⚠️ último erro ({erro.get('quando')}): {erro.get('codigo')}")
        if erro.get("detalhe"):
            linhas.append(f"`{erro['detalhe'][:300]}`")
    else:
        linhas.append("")
        linhas.append("último áudio: nenhum problema registrado.")

    linhas.append("")
    linhas.append("_Teste real: mande um áudio de 3 segundos dizendo \"que horas são\"._")
    return "\n".join(linhas)


def _cmd_audio(_chat_id: str, _argumentos: str, _contexto: Dict[str, Any]) -> str:
    """/audio — o que falta (se falta algo) para a Aurora ouvir seus áudios."""
    try:
        return diagnostico()
    except Exception as exc:  # pragma: no cover - defensivo
        logger.exception("Falha no diagnóstico de áudio.")
        return f"Não consegui montar o diagnóstico de áudio: {exc}"


def register_telegram_commands() -> bool:
    """Registra `/audio` (idempotente)."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_command("audio", _cmd_audio)
        logger.debug("Comando /audio registrado no Telegram.")
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("Não consegui registrar o /audio: %s", exc)
        return False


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
        # Pedido explícito na própria fala vence até o `/voz on`.
        if telegram_voice.pediu_texto(texto):
            return False
    except Exception:  # pragma: no cover
        preferencia = None

    if preferencia is not None:
        return bool(preferencia)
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
        _registrar_erro("download", f"getFile falhou para {file_id}")
        _responder_texto(chat_id, MENSAGENS_ERRO["download"])
        return None

    texto, erro = transcrever(audio, extensao=_extensao(midia))
    if erro or not texto:
        _responder_texto(chat_id, MENSAGENS_ERRO.get(erro or "transcricao",
                                                      MENSAGENS_ERRO["transcricao"]))
        return None

    # LGPD: o texto transcrito não vai para o log sem AURORA_LOG_TRANSCRIPTS=true.
    try:
        from refatored.config import redact_transcript

        logger.info("Áudio recebido transcrito: '%s'", redact_transcript(texto, max_chars=160))
    except Exception:  # pragma: no cover
        logger.debug("Áudio recebido transcrito (%d caracteres).", len(texto))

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
    """Liga o handler de áudio e o `/audio` no transporte. Idempotente."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_audio_handler(handle_audio)
        register_telegram_commands()

        estado = motor_disponivel()
        if not estado["ffmpeg"]:
            logger.warning(
                "Áudio do Telegram: ffmpeg não encontrado — notas de voz não serão "
                "transcritas até instalar (sudo apt install ffmpeg). Use /audio no chat."
            )
        elif not estado["recognizer"]:
            logger.warning(
                "Áudio do Telegram: SpeechRecognition não instalado no venv — "
                "notas de voz não serão transcritas. Use /audio no chat."
            )
        else:
            logger.debug("Handler de áudio do Telegram instalado.")
        return True
    except Exception as exc:  # pragma: no cover
        logger.warning("Não consegui instalar o handler de áudio: %s", exc)
        return False
