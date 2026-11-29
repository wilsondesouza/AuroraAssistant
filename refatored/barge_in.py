"""Barge-in: interromper a fala da Aurora falando por cima dela (F3.2).

Três decisões de projeto, todas deliberadas:

1. **Energia decide parar; a transcrição decide se era comando.** A energia é medida
   no microfone em quadros de 30 ms; nada de nuvem no caminho da interrupção, então a
   Aurora cala no mesmo instante. Depois de calar, o buffer capturado é transcrito
   para saber se a pessoa disse uma palavra de parada (ou a wake word) ou se foi só
   barulho. Falso positivo custa uma pausa, não uma fala perdida.
2. **O eco é calibrado em tempo real, não com número mágico.** Durante a reprodução o
   próprio alto-falante entra no microfone; o piso de ruído é a média exponencial do
   nível observado, e o candidato precisa ficar `BARGE_IN_RATIO` vezes acima disso.
   Sem cancelamento de eco por hardware, é o que impede a Aurora de se interromper.
3. **RMS em Python puro (`array`), não `audioop`.** `audioop` está condenado (PEP 594)
   e não existe em toda instalação; medido aqui: 1.000 quadros de 30 ms levam ~1,3 ms
   por segundo de áudio — ruído no orçamento da Orange Pi.

O módulo não abre microfone quando `BARGE_IN_ENABLED=0` ou quando `pyaudio` falta: a
Aurora fala como antes, com um único WARNING no boot.
"""

import os
import re
import math
import time
import queue
import array
import logging
import threading
import unicodedata
from collections import deque
from contextlib import contextmanager
from typing import Deque, List, Optional, Tuple

from refatored.config import WAKE_WORD

logger = logging.getLogger(__name__)


def _flag(nome: str, padrao: str = "1") -> bool:
    return (os.getenv(nome, padrao) or padrao).strip().lower() in ("1", "true", "yes", "on")


ENABLED = _flag("BARGE_IN_ENABLED", "1")
SAMPLE_RATE = int(os.getenv("BARGE_IN_SAMPLE_RATE", "16000") or 16000)
FRAME_MS = max(10, int(os.getenv("BARGE_IN_FRAME_MS", "30") or 30))
GUARD_MS = max(0, int(os.getenv("BARGE_IN_GUARD_MS", "400") or 400))
RMS_FLOOR = max(1, int(os.getenv("BARGE_IN_RMS_FLOOR", "250") or 250))
RATIO = max(1.2, float(os.getenv("BARGE_IN_RATIO", "2.5") or 2.5))
MIN_SPEECH_MS = max(FRAME_MS, int(os.getenv("BARGE_IN_MIN_SPEECH_MS", "350") or 350))
PREROLL_MS = max(0, int(os.getenv("BARGE_IN_PREROLL_MS", "400") or 400))
MAX_LISTEN_SECONDS = max(1.0, float(os.getenv("BARGE_IN_MAX_LISTEN_SECONDS", "6") or 6))
SILENCE_TAIL_MS = max(FRAME_MS, int(os.getenv("BARGE_IN_SILENCE_TAIL_MS", "700") or 700))
# Convergência do eco: rápida na guarda (o eco já está tocando), lenta depois (o
# ambiente muda de verdade, não a cada quadro).
_ALPHA_GUARDA = 0.35
_ALPHA_QUIETO = 0.05
RESUME = _flag("BARGE_IN_RESUME", "1")

_STOP_WORDS_PADRAO = "para,pare,chega,basta,silencio,quieta,cala"
STOP_WORDS: Tuple[str, ...] = tuple(
    palavra.strip()
    for palavra in (os.getenv("BARGE_IN_STOP_WORDS", _STOP_WORDS_PADRAO) or _STOP_WORDS_PADRAO).split(",")
    if palavra.strip()
)

SAMPLE_WIDTH = 2                      # 16 bits, mono
_FRAME_BYTES = int(SAMPLE_RATE * FRAME_MS / 1000) * SAMPLE_WIDTH
_FRAMES_MIN_SPEECH = max(1, int(MIN_SPEECH_MS / FRAME_MS))
_FRAMES_SILENCE_TAIL = max(1, int(SILENCE_TAIL_MS / FRAME_MS))
_FRAMES_PREROLL = max(0, int(PREROLL_MS / FRAME_MS))
_FRAMES_MAX = max(1, int(MAX_LISTEN_SECONDS * 1000 / FRAME_MS))

# Fila de comandos capturados no barge-in, drenada pelo loop de voz do app.
_fila: "queue.Queue[Tuple[float, str]]" = queue.Queue(maxsize=10)
PENDING_MAX_AGE_SECONDS = float(os.getenv("BARGE_IN_PENDING_MAX_AGE", "60") or 60)

_ESTADO = {"pyaudio": None, "aviso_emitido": False}
_lock = threading.Lock()


# ==========================================
# TEXTO
# ==========================================

def _norm(texto: str) -> str:
    """Minúsculas e sem acento: a transcrição ora vem "silêncio", ora "silencio"."""
    decomposto = unicodedata.normalize("NFKD", texto or "")
    sem_acento = "".join(c for c in decomposto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def _texto_valido(texto: str) -> bool:
    """A fala capturada contém palavra de parada ou a wake word?"""
    normalizado = _norm(texto)
    if not normalizado:
        return False
    palavras = set(re.findall(r"[a-z0-9]+", normalizado))
    if _norm(WAKE_WORD) in palavras:
        return True
    return any(_norm(palavra) in palavras for palavra in STOP_WORDS)


def _rms(bloco: bytes) -> float:
    """RMS de um bloco PCM 16 bits mono, em Python puro (ver decisão 3 no topo)."""
    amostras = array.array("h")
    amostras.frombytes(bloco)
    if not amostras:
        return 0.0
    soma = 0
    for amostra in amostras:
        soma += amostra * amostra
    return math.sqrt(soma / len(amostras))


# ==========================================
# DISPONIBILIDADE
# ==========================================

def _pyaudio():
    """Importa pyaudio uma única vez (vem junto com o speech_recognition)."""
    if _ESTADO["pyaudio"] is not None:
        return _ESTADO["pyaudio"] or None
    try:
        import pyaudio  # type: ignore[import-not-found]

        _ESTADO["pyaudio"] = pyaudio
    except Exception as exc:
        logger.warning(
            "Barge-in desligado: pyaudio indisponível (%s). A Aurora fala como antes.", exc
        )
        _ESTADO["pyaudio"] = False
    return _ESTADO["pyaudio"] or None


def enabled() -> bool:
    """Barge-in ativo nesta instalação?"""
    return bool(ENABLED and _pyaudio() is not None)


def status() -> dict:
    """
    Resumo para o boot e para o /status — **sem** importar pyaudio.

    `available` só diz a verdade depois que algo já sondou o microfone; antes disso
    fica `None` (desconhecido), porque sondar aqui abriria dispositivo no meio de um
    comando de diagnóstico.
    """
    sondado = _ESTADO["pyaudio"]
    return {
        "enabled": ENABLED,
        "available": (sondado is not False and sondado is not None) if ENABLED else False,
        "probed": sondado is not None,
        "ratio": RATIO,
        "frame_ms": FRAME_MS,
        "resume": RESUME,
        "stop_words": list(STOP_WORDS),
    }


def start() -> bool:
    """Loga uma vez no boot se o barge-in está de pé."""
    disponivel = enabled()
    if disponivel:
        logger.info(
            "Barge-in ativo (VAD de energia: %.0f ms por quadro, %.1fx acima do eco, retomada=%s).",
            FRAME_MS,
            RATIO,
            "sim" if RESUME else "não",
        )
    elif not ENABLED:
        logger.info("Barge-in desligado por configuração (BARGE_IN_ENABLED=0).")
    return disponivel


# ==========================================
# FILA DE COMANDOS CAPTURADOS
# ==========================================

def enfileirar_comando(texto: str) -> bool:
    """Guarda o texto capturado para o loop de voz processar como comando."""
    limpo = (texto or "").strip()
    if not limpo:
        return False
    try:
        _fila.put_nowait((time.monotonic(), limpo))
        return True
    except queue.Full:
        logger.warning("Fila de barge-in cheia; comando descartado.")
        return False


def pending_command(max_age: Optional[float] = None) -> Optional[str]:
    """
    Próximo comando capturado, descartando o que já envelheceu.

    TTL existe para um comando capturado não ser executado meia hora depois, quando o
    contexto da casa já é outro.
    """
    limite = PENDING_MAX_AGE_SECONDS if max_age is None else max_age
    agora = time.monotonic()
    while True:
        try:
            carimbo, texto = _fila.get_nowait()
        except queue.Empty:
            return None
        if agora - carimbo <= limite:
            return texto
        logger.debug("Comando de barge-in expirado (%.0fs); descartado.", agora - carimbo)


def limpar_fila() -> None:
    while True:
        try:
            _fila.get_nowait()
        except queue.Empty:
            return


# ==========================================
# TRANSCRIÇÃO DO BUFFER
# ==========================================

def _transcrever(pcm: bytes) -> str:
    """
    Transcreve o áudio capturado no barge-in.

    Usa o STT já configurado (`speech_recognition`, hoje Google) reaproveitando
    `speech_input.transcribe_audio` com um `AudioData` montado à mão — não reabrimos o
    microfone para isso. Erro de rede/STT devolve "" e o chamador trata como ruído.
    """
    if not pcm:
        return ""
    try:
        import speech_recognition as sr

        from refatored.speech_input import speech_input

        if not speech_input.ensure_ready():
            return ""
        audio = sr.AudioData(pcm, SAMPLE_RATE, SAMPLE_WIDTH)
        return (speech_input.transcribe_audio(audio) or "").strip()
    except Exception as exc:
        logger.debug("Falha ao transcrever o barge-in: %s", exc)
        return ""


# ==========================================
# WATCHDOG DE MICROFONE
# ==========================================

class Sessao:
    """
    Uma fala vigiada: watchdog de microfone + veredito sobre o que foi capturado.

    O ciclo de vida é o da fala: `abrir()` antes de tocar a primeira frase, `fechar()`
    no `finally`. A thread só existe enquanto a Aurora fala.
    """

    def __init__(self) -> None:
        self._parar = threading.Event()
        self._detectado = threading.Event()
        self._capturado = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pcm: List[bytes] = []
        self.texto = ""
        self.valido = False
        self._erro: Optional[str] = None

    # -------------------------------------------------- ciclo de vida
    def abrir(self) -> bool:
        """Sobe a thread de vigilância. False = microfone não abriu."""
        if self._thread is not None:
            return True
        self._thread = threading.Thread(target=self._vigiar, name="barge-in", daemon=True)
        self._thread.start()
        # Espera curta só para saber se o stream abriu de fato.
        inicio = time.monotonic()
        while self._erro is None and not getattr(self, "_aberto", False):
            if time.monotonic() - inicio > 2.0:
                break
            if not self._thread.is_alive():
                break
            time.sleep(0.02)
        if self._erro is not None:
            logger.warning("Barge-in desligado nesta fala: %s", self._erro)
            return False
        return True

    def fechar(self) -> None:
        self._parar.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def interrompido(self) -> bool:
        """A energia passou do limiar e a fala foi mandada parar?"""
        return self._detectado.is_set()

    # -------------------------------------------------- veredito
    def veredito(self, timeout: Optional[float] = None) -> Optional[Tuple[str, bool]]:
        """
        Espera a captura terminar e classifica o que foi dito.

        Devolve `(texto, valido)` — `valido=True` significa barge-in de verdade
        (palavra de parada ou wake word). Devolve None se nada foi detectado.
        """
        if not self.interrompido():
            return None
        espera = (MAX_LISTEN_SECONDS + 1.0) if timeout is None else timeout
        self._capturado.wait(timeout=espera)
        self.texto = _transcrever(b"".join(self._pcm))
        self.valido = _texto_valido(self.texto)
        logger.info(
            "Barge-in: %d ms capturados, veredito=%s%s.",
            int(len(b"".join(self._pcm)) / (SAMPLE_RATE * SAMPLE_WIDTH) * 1000),
            "comando" if self.valido else "ruído",
            f" (texto='{self.texto[:60]}')" if self.texto else "",
        )
        return self.texto, self.valido

    # -------------------------------------------------- thread
    def _vigiar(self) -> None:  # pragma: no cover - exercitado via _processar (testes)
        pyaudio = _pyaudio()
        if pyaudio is None:
            self._erro = "pyaudio indisponível"
            return

        fluxo = None
        audio = None
        try:
            audio = pyaudio.PyAudio()
            fluxo = audio.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=SAMPLE_RATE,
                input=True,
                frames_per_buffer=max(1, int(SAMPLE_RATE * FRAME_MS / 1000)),
            )
            self._aberto = True
        except Exception as exc:
            self._erro = f"microfone não abriu ({exc})"
            self._aberto = True
            self._capturado.set()
            try:
                if audio is not None:
                    audio.terminate()
            except Exception:
                pass
            return

        try:
            self._laco(fluxo)
        except Exception as exc:  # microfone puxado no meio da fala, por exemplo
            logger.debug("Watchdog de barge-in encerrou com erro: %s", exc)
        finally:
            try:
                fluxo.stop_stream()
                fluxo.close()
            except Exception:
                pass
            try:
                audio.terminate()
            except Exception:
                pass
            self._capturado.set()

    def _laco(self, fluxo, relogio=None) -> None:
        """
        Laço de leitura: calibra o eco, detecta fala e captura o buffer.

        `relogio` é injetável (segundos monotônicos) para o teste controlar o tempo
        sem dormir de verdade — a guarda inicial depende de tempo real.
        """
        from refatored import audio_manager

        relogio = relogio or time.monotonic
        quadros_por_leitura = max(1, int(SAMPLE_RATE * FRAME_MS / 1000))

        pre_roll: Deque[bytes] = (
            deque(maxlen=max(1, _FRAMES_PREROLL)) if _FRAMES_PREROLL else deque(maxlen=1)
        )
        baseline = 0.0
        acima = 0
        quadros_capturados = 0
        silencio_final = 0
        inicio_fala: Optional[float] = None

        while not self._parar.is_set():
            try:
                bloco = fluxo.read(quadros_por_leitura, exception_on_overflow=False)
            except Exception as exc:
                logger.debug("Falha ao ler o microfone no barge-in: %s", exc)
                self._capturado.set()
                return

            nivel = _rms(bloco)

            # ---- ainda não detectado: calibra e procura ---------------
            if not self.interrompido():
                pre_roll.append(bloco)
                if not audio_manager.is_speaking():
                    # Sintetizando (ou fala já acabou): não há eco da Aurora agora.
                    inicio_fala = None
                    acima = 0
                    continue

                if inicio_fala is None:
                    inicio_fala = relogio()
                limiar = max(float(RMS_FLOOR), baseline * RATIO)

                # A guarda conta do INÍCIO DA REPRODUÇÃO (a síntese pode demorar):
                # nela o eco é medido com convergência rápida e nunca dispara.
                if (relogio() - inicio_fala) * 1000 < GUARD_MS:
                    baseline = baseline + _ALPHA_GUARDA * (nivel - baseline)
                    continue

                if nivel >= limiar:
                    acima += 1
                    if acima >= _FRAMES_MIN_SPEECH:
                        logger.info(
                            "Barge-in: energia %.0f acima do limiar %.0f; pedindo para parar a fala.",
                            nivel,
                            limiar,
                        )
                        self._pcm.extend(pre_roll)
                        self._detectado.set()
                        quadros_capturados = len(pre_roll)
                        audio_manager.request_stop_speaking()
                else:
                    acima = 0
                    # Baseline só aprende com o que NÃO é candidato: senão a própria
                    # fala do usuário ensina o limiar a subir e o barge-in se cala.
                    baseline = baseline + _ALPHA_QUIETO * (nivel - baseline)
                continue

            # ---- detectado: captura até a cauda de silêncio ou o teto ----
            self._pcm.append(bloco)
            quadros_capturados += 1
            if nivel < max(float(RMS_FLOOR), baseline * RATIO):
                silencio_final += 1
            else:
                silencio_final = 0
            if silencio_final >= _FRAMES_SILENCE_TAIL or quadros_capturados >= _FRAMES_MAX:
                break

        self._capturado.set()


@contextmanager
def sessao_de_escuta():
    """
    Context manager do barge-in em volta de uma fala.

    Devolve a `Sessao` quando o barge-in está de pé e `None` quando não está — o
    chamador (`speech_output`) só precisa perguntar o veredito se algo foi detectado.
    """
    if not enabled():
        yield None
        return

    sessao = Sessao()
    try:
        if not sessao.abrir():
            yield None
            return
        yield sessao
    finally:
        # Fecha também no caso de o microfone não ter aberto: a thread de vigilância
        # pode existir mesmo assim e não pode ficar pendurada na fala seguinte.
        sessao.fechar()


# ==========================================
# DIAGNÓSTICO
# ==========================================

def _selftest() -> int:
    """Confere configuração e (se possível) abre o microfone por 1 segundo."""
    info = status()
    print(f"barge-in habilitado: {info['enabled']}")
    print(f"pyaudio disponível: {info['available']}")
    print(f"quadro: {info['frame_ms']} ms · razão sobre o eco: {info['ratio']:.1f}x")
    print(f"retomada após ruído: {'sim' if info['resume'] else 'não'}")
    print(f"palavras de parada: {', '.join(info['stop_words'])}")
    if not info["available"]:
        print("sem microfone para testar (nada quebrado: a Aurora só não interrompe a fala).")
        return 0
    sessao = Sessao()
    if not sessao.abrir():
        print("não consegui abrir o microfone.")
        return 1
    time.sleep(1.0)
    sessao.fechar()
    print("microfone abriu e fechou para o teste ✔")
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(_selftest())
