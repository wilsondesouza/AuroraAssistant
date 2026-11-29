"""
Camada central de áudio da Aurora: volume do sistema, earcons, ducking e Modo Noturno.

Por que este módulo existe
--------------------------
Antes, cada ponto do código falava com o ALSA por conta própria (`speech_output`
subia o `amixer` durante o TTS, `music.py` tocava por `subprocess`). Isso funcionava
enquanto havia um único consumidor de áudio. Com Rotinas, Lembretes, Avisos
Proativos e Modo Cozinha, quatro origens passam a disputar o mesmo alto-falante —
e todas precisam da mesma política: quanto volume, quando baixar a música, o que
silenciar de madrugada, qual som de retorno tocar.

Este módulo é a única autoridade sobre essas decisões.

Backends de ducking (`DUCKING_BACKEND=auto` detecta na inicialização):
  - `pactl`       → volume por *stream*: a música abaixa e o TTS continua no volume
                    normal. É o único backend que faz o ducking "de verdade".
  - `alsasoftvol` → controle ALSA dedicado à música (`AUDIO_MUSIC_CONTROL`, criado
                    num `~/.asoundrc` com o plugin softvol). Equivalente funcional.
  - `pause`       → último recurso: congela a faixa com SIGSTOP e retoma do ponto
                    exato. Não é volume reduzido, mas preserva a UX (não reinicia
                    a música e não briga com a voz).

Nada aqui levanta exceção para o chamador: áudio é periférico. Uma caixa de som
desligada não pode derrubar o assistente.
"""

import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import wave
from array import array
from contextlib import contextmanager
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from refatored import storage
from refatored.config import PROJECT_ROOT, TTS_VOLUME_CONTROL, TTS_VOLUME_CARD
from refatored.local_intents import number_to_words_ptbr
from refatored.music import music_player

from refatored.command_result import SilentOk

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

VOZ_VOLUME_CONTROL = (os.getenv("AUDIO_VOLUME_CONTROL") or TTS_VOLUME_CONTROL).strip()
VOZ_VOLUME_CARD = (os.getenv("AUDIO_VOLUME_CARD") or TTS_VOLUME_CARD or "").strip()
VOLUME_STEP_PCT = max(1, min(50, int(os.getenv("AUDIO_VOLUME_STEP_PCT", "15"))))

# --- Earcons ---------------------------------------------------------------
EARCONS_ENABLED = os.getenv("EARCONS_ENABLED", "true").lower().strip() in (
    "1", "true", "yes", "on"
)
EARCONS_DIR = Path(
    os.getenv("EARCONS_DIR") or (PROJECT_ROOT / "config" / "audio" / "earcons")
)
# Sons de "estou ouvindo/pensando" são os que mais incomodam de madrugada:
# no Modo Noturno eles são pulados; erro e aviso continuam audíveis.
EARCONS_SILENCIADOS_A_NOITE = frozenset({"listening", "thinking"})

# --- Modo Noturno ----------------------------------------------------------
NIGHT_MODE_ENABLED = os.getenv("NIGHT_MODE_ENABLED", "true").lower().strip() in (
    "1", "true", "yes", "on"
)
NIGHT_MODE_START = os.getenv("NIGHT_MODE_START", "22:00").strip()
NIGHT_MODE_END = os.getenv("NIGHT_MODE_END", "07:00").strip()
NIGHT_MODE_VOLUME_PCT = max(0, min(100, int(os.getenv("NIGHT_MODE_VOLUME_PCT", "25"))))
# Teto de volume durante a fala à noite. Sem isso, o boost do TTS (TTS_VOLUME_LEVEL,
# padrão 100) anularia o Modo Noturno e a Aurora gritaria às três da manhã.
NIGHT_MODE_TTS_VOLUME_PCT = max(
    0, min(100, int(os.getenv("NIGHT_MODE_TTS_VOLUME_PCT", "45")))
)

# --- Ducking ---------------------------------------------------------------
DUCKING_ENABLED = os.getenv("DUCKING_ENABLED", "true").lower().strip() in (
    "1", "true", "yes", "on"
)
DUCKING_LEVEL_PCT = max(0, min(100, int(os.getenv("DUCKING_LEVEL_PCT", "20"))))
DUCKING_BACKEND = (os.getenv("DUCKING_BACKEND", "auto") or "auto").lower().strip()
AUDIO_MUSIC_CONTROL = (os.getenv("AUDIO_MUSIC_CONTROL") or "").strip()

# Chaves usadas na tabela `settings` (persistem reboot).
_KEY_NIGHT_MANUAL = "night_mode_manual"   # "1" | "0" | ausente (segue a janela)
_KEY_VOLUME_BEFORE_NIGHT = "volume_before_night"

# Aplicado como piso para "fala mais baixo" não virar mudo silencioso.
_VOLUME_MIN_PCT = 5

_volume_lock = threading.RLock()
_duck_lock = threading.RLock()
_duck_depth = 0
_backend_cache: Optional[str] = None
_backend_lock = threading.RLock()


# ==========================================
# EXECUÇÃO DE COMANDOS (ponto único de mock nos testes)
# ==========================================

def _run(command: List[str], timeout: float = 5.0) -> Optional[str]:
    """Executa um comando de áudio e devolve stdout, ou None em qualquer falha."""
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.debug("Falha ao executar %s: %s", command[0], error)
        return None
    if result.returncode != 0:
        logger.debug(
            "%s retornou %s: %s",
            command[0],
            result.returncode,
            (result.stderr or "").strip()[:200],
        )
        return None
    return result.stdout or ""


def _amixer(verb: str, argument: str) -> Optional[str]:
    """Monta e executa um comando amixer no controle/card configurados."""
    mixer = shutil.which("amixer")
    if not mixer:
        logger.debug("amixer indisponível; controle de volume desativado.")
        return None
    command = [mixer]
    if VOZ_VOLUME_CARD:
        command.extend(["-c", VOZ_VOLUME_CARD])
    command.extend([verb, argument])
    return _run(command)


_RE_PERCENT = re.compile(r"\[(\d{1,3})%\]")


def _first_percent(texto: str) -> Optional[int]:
    """Extrai o primeiro percentual de uma saída do amixer/pactl."""
    match = _RE_PERCENT.search(texto or "")
    if not match:
        return None
    return max(0, min(100, int(match.group(1))))


# ==========================================
# VOLUME DO SISTEMA
# ==========================================

def get_volume() -> Optional[int]:
    """Volume atual do controle configurado (0–100), ou None se indisponível."""
    with _volume_lock:
        saida = _amixer("get", VOZ_VOLUME_CONTROL)
    if saida is None:
        return None
    return _first_percent(saida)


def set_volume(level: int, unmute: bool = True) -> bool:
    """
    Define o volume (0–100).

    `unmute=True` porque um volume de 30% com o mixer mudo continua silencioso — e
    o usuário que pediu "volume em trinta" não quer um assistente calado.
    """
    alvo = max(0, min(100, int(level)))
    with _volume_lock:
        saida = _amixer("sset", f"{VOZ_VOLUME_CONTROL} {alvo}%")
        if saida is None:
            return False
        if unmute and alvo > 0:
            _amixer("sset", f"{VOZ_VOLUME_CONTROL} unmute")
    logger.info("Volume do sistema ajustado para %d%%.", alvo)
    return True


def adjust_volume(delta_pct: int) -> Optional[int]:
    """Soma (ou subtrai) um passo ao volume atual e devolve o novo valor."""
    atual = get_volume()
    if atual is None:
        return None
    novo = max(_VOLUME_MIN_PCT, min(100, atual + int(delta_pct)))
    if novo == atual:
        return atual
    if not set_volume(novo):
        return None
    return novo


def tts_volume_ceiling() -> int:
    """
    Teto de volume a usar enquanto a Aurora fala.

    De dia é `TTS_VOLUME_LEVEL` (comportamento histórico: a fala sobressai à música).
    À noite cai para `NIGHT_MODE_TTS_VOLUME_PCT`, senão o Modo Noturno seria anulado
    pelo próprio boost de volume do TTS.
    """
    from refatored.config import TTS_VOLUME_LEVEL  # constante histórica do projeto

    if is_night_mode():
        return min(TTS_VOLUME_LEVEL, NIGHT_MODE_TTS_VOLUME_PCT)
    return TTS_VOLUME_LEVEL


# ==========================================
# MODO NOTURNO
# ==========================================

_RE_HHMM = re.compile(r"^(\d{1,2})(?::(\d{2}))?$")


def _parse_hhmm(texto: str) -> Optional[dtime]:
    """Converte '22:00', '22' ou '7:30' em `datetime.time`; inválido devolve None."""
    match = _RE_HHMM.match((texto or "").strip())
    if not match:
        return None
    hora = int(match.group(1))
    minuto = int(match.group(2) or 0)
    if hora > 23 or minuto > 59:
        return None
    return dtime(hour=hora, minute=minuto)


def _in_window(agora: dtime, inicio: dtime, fim: dtime) -> bool:
    """
    Verifica se `agora` está na janela, inclusive quando ela cruza a meia-noite.

    Janela 22:00→07:00 (o caso normal) não pode ser tratada como `inicio <= agora < fim`,
    que nunca seria verdadeira.
    """
    if inicio == fim:
        return False
    if inicio < fim:
        return inicio <= agora < fim
    return agora >= inicio or agora < fim


def _night_window() -> Optional[Tuple[dtime, dtime]]:
    inicio = _parse_hhmm(NIGHT_MODE_START)
    fim = _parse_hhmm(NIGHT_MODE_END)
    if inicio is None or fim is None:
        logger.warning(
            "Janela do Modo Noturno inválida (NIGHT_MODE_START='%s', NIGHT_MODE_END='%s'); "
            "seguindo apenas o acionamento manual.",
            NIGHT_MODE_START,
            NIGHT_MODE_END,
        )
        return None
    return inicio, fim


def is_night_mode(now: Optional[datetime] = None) -> bool:
    """
    Modo Noturno ativo?

    Precedência: acionamento manual (`settings`) > janela de horário configurada.
    O manual fica gravado no banco para sobreviver a um reboot no meio da madrugada.
    """
    manual = storage.get_setting(_KEY_NIGHT_MANUAL)
    if manual == "1":
        return True
    if manual == "0":
        return False
    if not NIGHT_MODE_ENABLED:
        return False

    janela = _night_window()
    if janela is None:
        return False
    agora = (now or storage.now_local()).timetz().replace(tzinfo=None)
    return _in_window(agora, *janela)


def set_night_mode(enabled: bool, apply_volume: bool = True) -> bool:
    """
    Liga/desliga o Modo Noturno de forma explícita e persistente.

    Ao ligar, guarda o volume atual e aplica `NIGHT_MODE_VOLUME_PCT`; ao desligar,
    devolve o volume anterior (se ainda fizer sentido).
    """
    if enabled:
        atual = get_volume()
        if atual is not None and atual > NIGHT_MODE_VOLUME_PCT:
            storage.set_setting(_KEY_VOLUME_BEFORE_NIGHT, str(atual))
        storage.set_setting(_KEY_NIGHT_MANUAL, "1")
        if apply_volume:
            set_volume(NIGHT_MODE_VOLUME_PCT, unmute=False)
        logger.info("Modo Noturno ATIVADO (volume %d%%).", NIGHT_MODE_VOLUME_PCT)
        return True

    storage.set_setting(_KEY_NIGHT_MANUAL, "0")
    if apply_volume:
        anterior = storage.get_setting(_KEY_VOLUME_BEFORE_NIGHT)
        try:
            alvo = int(anterior) if anterior is not None else 70
        except (TypeError, ValueError):
            alvo = 70
        set_volume(alvo)
    logger.info("Modo Noturno DESATIVADO.")
    return True


def clear_night_mode_override(apply_volume: bool = True) -> bool:
    """Volta a seguir a janela de horário (remove a decisão manual)."""
    storage.set_setting(_KEY_NIGHT_MANUAL, "")
    if apply_volume and not is_night_mode():
        set_volume(70)
    return True


def sync_night_mode_volume() -> None:
    """
    Aplica o volume da janela na inicialização e nos cruzamentos de horário.

    Idempotente: só mexe no mixer quando o estado realmente muda. O scheduler chamará
    isto no tick para o Modo Noturno entrar e sair sozinho, sem reiniciar o processo.
    """
    deveria = is_night_mode()
    atual = get_volume()
    if atual is None:
        return
    if deveria and atual > NIGHT_MODE_VOLUME_PCT:
        storage.set_setting(_KEY_VOLUME_BEFORE_NIGHT, str(atual))
        set_volume(NIGHT_MODE_VOLUME_PCT, unmute=False)
    elif not deveria:
        anterior = storage.get_setting(_KEY_VOLUME_BEFORE_NIGHT)
        if anterior is not None and atual <= NIGHT_MODE_VOLUME_PCT:
            try:
                set_volume(int(anterior))
            except (TypeError, ValueError):
                pass
            storage.set_setting(_KEY_VOLUME_BEFORE_NIGHT, "")


# ==========================================
# EARCONS (retorno sonoro imediato, gerado localmente)
# ==========================================

# Cada earcon é descrito como sequência de notas (frequência Hz, duração ms).
# São sintetizados com a stdlib (`wave`) na primeira execução: nenhum binário
# precisa ser versionado, e qualquer arquivo pode ser substituído pelo usuário.
EARCON_SPECS: Dict[str, List[Tuple[float, int]]] = {
    "listening": [(660.0, 70), (880.0, 90)],          # "te ouvi"
    "thinking": [(520.0, 55)],                         # "já vou"
    "done": [(880.0, 80), (660.0, 110)],               # "feito"
    "error": [(300.0, 110), (0.0, 45), (300.0, 130)],  # "ih, deu ruim"
    "notify": [(784.0, 90), (988.0, 90), (1175.0, 110)],  # "olha aqui"
}

_EARCON_SAMPLE_RATE = 16000
_EARCON_AMPLITUDE = 0.22     # suave: o earcon informa, não assusta
_EARCON_FADE_MS = 8          # evita "clique" no início/fim de cada nota


def earcon_path(name: str, directory: Optional[Path] = None) -> Path:
    """Caminho canônico de um earcon (não garante que exista)."""
    base = Path(directory) if directory is not None else EARCONS_DIR
    return base / f"{name}.wav"


def _render_notes(notes: List[Tuple[float, int]]) -> bytes:
    """Sintetiza a sequência de notas em PCM 16-bit mono com envelope de fade."""
    amostras = array("h")
    total_fade = int(_EARCON_SAMPLE_RATE * _EARCON_FADE_MS / 1000) or 1
    for frequencia, duracao_ms in notes:
        quantidade = int(_EARCON_SAMPLE_RATE * duracao_ms / 1000)
        if frequencia <= 0:  # pausa
            amostras.extend(array("h", bytes(2 * quantidade)))
            continue
        passo = 2.0 * math.pi * frequencia / _EARCON_SAMPLE_RATE
        for i in range(quantidade):
            envoltoria = 1.0
            if i < total_fade:
                envoltoria = i / total_fade
            elif i > quantidade - total_fade:
                envoltoria = max(0.0, (quantidade - i) / total_fade)
            valor = math.sin(passo * i) * _EARCON_AMPLITUDE * envoltoria
            amostras.append(int(valor * 32767))
    return amostras.tobytes()


def ensure_earcons(directory: Optional[Path] = None, force: bool = False) -> List[str]:
    """
    Gera os arquivos de earcon ausentes e devolve os nomes já disponíveis.

    Idempotente e atômico (escreve em `.tmp` e faz `os.replace`): dois processos
    subindo juntos — ou um reboot no meio da escrita — nunca deixam um WAV truncado
    no lugar de um som válido.
    """
    base = Path(directory) if directory is not None else EARCONS_DIR
    disponiveis: List[str] = []
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        logger.warning("Não foi possível criar o diretório de earcons %s: %s", base, error)
        return disponiveis

    for nome, notas in EARCON_SPECS.items():
        destino = earcon_path(nome, base)
        if not force and destino.exists() and destino.stat().st_size > 44:
            disponiveis.append(nome)
            continue
        temporario = destino.with_suffix(".wav.tmp")
        try:
            with wave.open(str(temporario), "wb") as arquivo:
                arquivo.setnchannels(1)
                arquivo.setsampwidth(2)
                arquivo.setframerate(_EARCON_SAMPLE_RATE)
                arquivo.writeframes(_render_notes(notas))
            os.replace(temporario, destino)
            disponiveis.append(nome)
            logger.debug("Earcon gerado: %s", destino)
        except (OSError, wave.Error) as error:
            logger.warning("Falha ao gerar o earcon '%s': %s", nome, error)
            try:
                temporario.unlink(missing_ok=True)
            except OSError:
                pass
    return disponiveis


def play_earcon(name: str, blocking: bool = False) -> bool:
    """
    Toca um earcon local, respeitando `EARCONS_ENABLED` e o Modo Noturno.

    A reprodução reaproveita `speech_output.play_audio_file` de propósito: existe um
    único barramento de áudio no projeto (`_playback_lock`), e o earcon não pode tocar
    por cima do TTS nem do bip de confirmação.
    """
    if not EARCONS_ENABLED:
        return False
    if name not in EARCON_SPECS:
        logger.debug("Earcon desconhecido: %s", name)
        return False
    if name in EARCONS_SILENCIADOS_A_NOITE and is_night_mode():
        logger.debug("Earcon '%s' silenciado pelo Modo Noturno.", name)
        return False

    caminho = earcon_path(name)
    if not caminho.exists():
        ensure_earcons()
    if not caminho.exists():
        return False

    # Import tardio: speech_output importa este módulo (para ducking e teto de volume),
    # então importar no topo criaria ciclo.
    from refatored.speech_output import play_audio_file

    return play_audio_file(str(caminho), blocking=blocking)


# ==========================================
# DUCKING (a música abaixa quando a Aurora fala)
# ==========================================

def _pactl() -> Optional[str]:
    return shutil.which("pactl")


def _pactl_music_sink_input() -> Optional[str]:
    """
    Localiza o índice do sink-input da música no PulseAudio/PipeWire.

    O ducking por stream exige mexer só no fluxo do player: baixar o volume do sink
    inteiro afetaria a voz da Aurora tanto quanto a música, que é exatamente o
    problema que este backend resolve.
    """
    saida = _run([_pactl() or "pactl", "list", "sink-inputs"], timeout=3.0)
    if not saida:
        return None

    indice_atual: Optional[str] = None
    binarios_player = ("mpg123", "ffplay", "vlc", "ffmpeg", "mpv")
    for linha in saida.splitlines():
        limpa = linha.strip()
        if limpa.startswith("Sink Input #"):
            indice_atual = limpa.split("#", 1)[1].strip()
        elif "application.process.binary" in limpa and indice_atual:
            valor = limpa.split("=", 1)[-1].strip().strip('"').lower()
            if any(player in valor for player in binarios_player):
                return indice_atual
    return None


def _music_control_exists() -> bool:
    """Confere se o controle ALSA dedicado à música foi criado no sistema."""
    if not AUDIO_MUSIC_CONTROL:
        return False
    return _amixer("get", AUDIO_MUSIC_CONTROL) is not None


def detect_backend() -> str:
    """
    Resolve o backend de ducking efetivo.

    `auto` tenta, nesta ordem: `pactl` (volume por stream) → `alsasoftvol` (controle
    dedicado) → `pause` (congela a faixa). O resultado é logado uma vez, para que uma
    degradação silenciosa — "o ducking está pausando em vez de abaixar" — seja
    auditável nos logs em vez de virar mistério.
    """
    global _backend_cache
    with _backend_lock:
        if _backend_cache is not None:
            return _backend_cache

        escolhido = DUCKING_BACKEND
        if escolhido in ("pactl", "alsasoftvol", "pause"):
            if escolhido == "pactl" and not _pactl():
                logger.warning(
                    "DUCKING_BACKEND=pactl, mas o comando pactl não existe; usando 'pause'."
                )
                escolhido = "pause"
            elif escolhido == "alsasoftvol" and not _music_control_exists():
                logger.warning(
                    "DUCKING_BACKEND=alsasoftvol, mas o controle '%s' não existe; usando 'pause'.",
                    AUDIO_MUSIC_CONTROL or "(AUDIO_MUSIC_CONTROL vazio)",
                )
                escolhido = "pause"
        else:
            if _pactl():
                escolhido = "pactl"
            elif _music_control_exists():
                escolhido = "alsasoftvol"
            else:
                escolhido = "pause"

        logger.info("Backend de ducking: %s", escolhido)
        _backend_cache = escolhido
        return escolhido


def _reset_backend_cache() -> None:
    """Invalida a detecção (usado em teste e após troca de configuração)."""
    global _backend_cache
    with _backend_lock:
        _backend_cache = None


def duck(factor: Optional[float] = None) -> bool:
    """
    Abaixa a música. Aninhável: chamar duas vezes exige dois `unduck()`.

    O contador é necessário porque o fluxo real empilha contextos — earcon de
    "ouvindo" + TTS da resposta + confirmação — e um `unduck()` prematuro devolveria
    a música ao volume cheio no meio da fala.

    Contrato: quando devolve False, nada foi alterado **e o contador volta a zero**.
    Sem isso, um `duck()` que não encontra a música deixaria o contador em 1 e todos
    os `unduck()` seguintes seriam consumidos por um ducking que nunca aconteceu.
    """
    global _duck_depth
    if not DUCKING_ENABLED:
        return False

    with _duck_lock:
        _duck_depth += 1
        if _duck_depth > 1:
            return True

        try:
            if not music_player.is_playing:
                _duck_depth = 0
                return False

            alvo = (
                DUCKING_LEVEL_PCT
                if factor is None
                else int(max(0.0, min(1.0, factor)) * 100)
            )
            backend = detect_backend()

            if backend == "pactl":
                indice = _pactl_music_sink_input()
                if indice is None:
                    logger.debug("Sink-input da música não encontrado; volume preservado.")
                    _duck_depth = 0
                    return False
                ok = _run(
                    [_pactl() or "pactl", "set-sink-input-volume", indice, f"{alvo}%"]
                ) is not None
            elif backend == "alsasoftvol":
                ok = _amixer("sset", f"{AUDIO_MUSIC_CONTROL} {alvo}%") is not None
            else:
                # Backend "pause": congela e retoma na posição exata.
                ok = music_player.suspend()

            if not ok:
                _duck_depth = 0
            return ok
        except Exception as error:  # áudio é periférico: nunca propaga
            logger.warning("Falha no ducking da música: %s", error)
            _duck_depth = 0
            return False


def unduck() -> bool:
    """Restaura a música ao estado anterior (idempotente e seguro em falhas)."""
    global _duck_depth
    with _duck_lock:
        if _duck_depth == 0:
            return False
        _duck_depth -= 1
        if _duck_depth > 0:
            return True

        if not DUCKING_ENABLED:
            return False

        backend = detect_backend()
        if backend == "pactl":
            indice = _pactl_music_sink_input()
            if indice is None:
                return False
            return _run([_pactl() or "pactl", "set-sink-input-volume", indice, "100%"]) is not None
        if backend == "alsasoftvol":
            return _amixer("sset", f"{AUDIO_MUSIC_CONTROL} 100%") is not None
        return music_player.resume()


@contextmanager
def ducked(factor: Optional[float] = None) -> Iterator[None]:
    """
    Contexto de ducking à prova de exceção.

    `falar()` pode falhar (TTS fora do ar, arquivo corrompido). Sem o `finally`, a
    música ficaria eternamente em 20% — ou pausada — até o próximo comando.
    """
    ativo = duck(factor)
    try:
        yield
    finally:
        if ativo:
            unduck()
        # `duck()` devolvendo False já zera o contador: nada a desfazer aqui.


def ducking_status() -> Dict[str, object]:
    """Estado de ducking, para log de inicialização e diagnóstico por voz."""
    return {
        "enabled": DUCKING_ENABLED,
        "backend": detect_backend() if DUCKING_ENABLED else "disabled",
        "level_pct": DUCKING_LEVEL_PCT,
        "depth": _duck_depth,
        "music_playing": music_player.is_playing,
    }


# ==========================================
# BARGE-IN (fundação — implementação completa na Fase 3)
# ==========================================

_stop_speaking_requested = threading.Event()
_speaking_active = threading.Event()


def set_speaking_active(ativo: bool) -> None:
    """
    Marca que o TTS está com o alto-falante ocupado.

    `speech_output` avisa aqui (e não o contrário): este módulo é importado por ele,
    então quem sabe se há fala em andamento é quem toca o áudio.
    """
    if ativo:
        _speaking_active.set()
    else:
        _speaking_active.clear()


def is_speaking() -> bool:
    """Há fala da Aurora saindo agora? (usado pelo barge-in e pelo /status)"""
    return _speaking_active.is_set()


def request_stop_speaking() -> None:
    """
    Sinaliza que a fala corrente deve ser interrompida.

    Hoje a reprodução do TTS é um `subprocess.run` bloqueante (não interrompível);
    a Fase 3 troca por `Popen` + este evento. Deixar o ponto de extensão pronto evita
    reescrever os chamadores depois.
    """
    _stop_speaking_requested.set()


def stop_requested() -> bool:
    """A fala corrente foi marcada para interrupção?"""
    return _stop_speaking_requested.is_set()


def clear_stop_request() -> None:
    _stop_speaking_requested.clear()


def stop_speaking() -> bool:
    """
    Interrompe a fala da Aurora. Retorna True se havia fala tocando.

    O evento sozinho não para nada: quem para é o laço de reprodução em
    `speech_output`, que checa `stop_requested()` a cada 50 ms (F3.2).
    """
    ativo = is_speaking()
    request_stop_speaking()
    if ativo:
        logger.info("Interrupção de fala pedida em cima de uma fala em andamento.")
    else:
        logger.debug("Pedido de interrupção registrado; nada estava sendo falado.")
    return ativo


# ==========================================
# COMANDOS DE VOZ (fast-path determinístico)
# ==========================================

_RE_VOLUME_UP = re.compile(
    r"\b(?:aumenta(?:r)?|sobe|subir|aumente|levanta(?:r)?)\s+(?:mais\s+)?(?:o\s+|a\s+)?"
    r"(?:volume|som)\b|\bfala(?:r)?\s+(?:mais\s+)?alto\b|\bfala(?:r)?\s+mais\s+alto\b",
    re.IGNORECASE,
)
_RE_VOLUME_DOWN = re.compile(
    r"\b(?:abaixa(?:r)?|baixa(?:r)?|diminui(?:r)?|reduz(?:ir|a)?|abaixe|diminua)"
    r"\s+(?:mais\s+)?(?:o\s+|a\s+)?(?:volume|som)\b"
    r"|\bfala(?:r)?\s+(?:mais\s+)?baixo\b|\bfala(?:r)?\s+mais\s+baixo\b",
    re.IGNORECASE,
)
_RE_VOLUME_SET = re.compile(
    r"\b(?:volume|som)\s+(?:em|para|a|no)\s+(\d{1,3})\s*%?\b",
    re.IGNORECASE,
)
_RE_VOLUME_SET_WORDS = re.compile(
    r"\b(?:volume|som)\s+(?:em|para|a|no)\s+"
    r"(cinquenta|quarenta|sessenta|setenta|oitenta|noventa|trinta|vinte|cem|"
    r"dez|cinco|quinze|vinte\s+e\s+cinco|quarenta\s+e\s+cinco)\b",
    re.IGNORECASE,
)
# Parada de fala: casa a FRASE INTEIRA (fullmatch), nunca por busca — "para o timer"
# e "para a música" são de outros domínios e não podem virar pedido de silêncio.
_RE_STOP_SPEAKING = re.compile(
    r"(?:para|pare|chega|basta|sil[eê]ncio|quieta|fica\s+quieta|cala\s+(?:a\s+)?boca)"
    r"(?:\s+de\s+falar|\s+com\s+isso)?",
    re.IGNORECASE,
)

_RE_NEGATION = re.compile(r"\bn[ãa]o\s+(?:\w+\s+){0,2}(?:aumenta|abaixa|baixa|diminui|sobe|muda)\w*", re.IGNORECASE)

_RE_NIGHT_ON = re.compile(
    r"\b(?:ativa(?:r)?|liga(?:r)?|entra(?:r)?\s+no|aciona(?:r)?|coloca(?:r)?)\s+"
    r"(?:o\s+)?modo\s+noturno\b|\bmodo\s+noturno\s+(?:ligado|ativado)\b",
    re.IGNORECASE,
)
_RE_NIGHT_OFF = re.compile(
    r"\b(?:desativa(?:r)?|desliga(?:r)?|sai(?:r)?\s+d[oe]|tira(?:r)?)\s+"
    r"(?:o\s+)?modo\s+noturno\b|\bmodo\s+noturno\s+(?:desligado|desativado)\b",
    re.IGNORECASE,
)
_RE_NIGHT_QUERY = re.compile(
    r"\bmodo\s+noturno\b|\b(?:t[áa]|est[áa])\s+(?:de\s+)?modo\s+noturno\b", re.IGNORECASE
)

_VOLUME_WORDS = {
    "cinco": 5, "dez": 10, "quinze": 15, "vinte": 20, "vinte e cinco": 25, "trinta": 30,
    "quarenta": 40, "quarenta e cinco": 45, "cinquenta": 50, "sessenta": 60,
    "setenta": 70, "oitenta": 80, "noventa": 90, "cem": 100,
}


_DEZENAS_EXTENSO = {
    60: "sessenta",
    70: "setenta",
    80: "oitenta",
    90: "noventa",
}


def _numero_extenso(pct: int) -> str:
    """
    Escreve 0–100 por extenso.

    `number_to_words_ptbr` do projeto cobre apenas 0–59 (foi feita para minutos e
    horas), e o volume vai até cem — "Aumentei, tá em 65 por cento" seria justamente
    o tipo de número em algarismo que a regra de prosódia proíbe.
    """
    valor = max(0, min(100, int(pct)))
    if valor <= 59:
        return number_to_words_ptbr(valor)
    if valor == 100:
        return "cem"
    dezena = (valor // 10) * 10
    unidade = valor % 10
    base = _DEZENAS_EXTENSO.get(dezena)
    if base is None:
        return str(valor)
    return base if unidade == 0 else f"{base} e {number_to_words_ptbr(unidade)}"


def _por_extenso(pct: int) -> str:
    return f"{_numero_extenso(pct)} por cento"


def handle_audio_command_local(mensagem: str) -> Optional[str]:
    """
    Trata volume e Modo Noturno no fast-path local (sem gastar LLM).

    Devolve a fala da Aurora, ou None se a mensagem não for deste domínio. Segue a
    convenção do projeto (`handle_memory_command_local`): a string devolvida já é a
    resposta pronúncia, sem markdown e com números por extenso.
    """
    if not mensagem:
        return None

    texto = mensagem.strip()
    if not texto or texto.endswith("?"):
        # Pergunta pura sobre modo noturno ainda é respondível; perguntas sobre
        # volume ("qual o volume?") seguem para a conversa com contexto.
        if _RE_NIGHT_QUERY.search(texto) and texto.endswith("?"):
            return _resposta_status_noturno()
        return None

    if _RE_STOP_SPEAKING.fullmatch(texto.rstrip(" .!?,")):
        parou = stop_speaking()
        if parou:
            logger.info("Fala interrompida por comando de voz.")
        play_earcon("done")
        # Silêncio é a resposta: falar "parei" depois do pedido seria contrariá-lo.
        return SilentOk("")

    if _RE_NEGATION.search(texto):
        logger.info("Comando de áudio negado; ignorando por segurança: '%s'", texto)
        return None

    if _RE_NIGHT_OFF.search(texto):
        set_night_mode(False)
        return "Pronto, desliguei o modo noturno. Já voltei ao volume normal."

    if _RE_NIGHT_ON.search(texto):
        set_night_mode(True)
        return "Modo noturno ativado. Daqui pra frente eu falo baixinho e seguro os avisos."

    if _RE_NIGHT_QUERY.search(texto):
        return _resposta_status_noturno()

    alvo: Optional[int] = None
    match_num = _RE_VOLUME_SET.search(texto)
    if match_num:
        alvo = max(0, min(100, int(match_num.group(1))))
    else:
        match_palavra = _RE_VOLUME_SET_WORDS.search(texto)
        if match_palavra:
            alvo = _VOLUME_WORDS.get(match_palavra.group(1).lower())

    if alvo is not None:
        if not set_volume(alvo):
            return "Olha, não consegui mexer no volume agora."
        if alvo == 0:
            return "Silêncio total, então. É só me chamar quando quiser som de novo."
        return f"Pronto, volume em {_por_extenso(alvo)}."

    if _RE_VOLUME_DOWN.search(texto):
        novo = adjust_volume(-VOLUME_STEP_PCT)
        if novo is None:
            return "Olha, não consegui mexer no volume agora."
        if novo <= _VOLUME_MIN_PCT:
            return "Já estou quase no mínimo, viu?"
        return f"Baixei, tá em {_por_extenso(novo)}."

    if _RE_VOLUME_UP.search(texto):
        novo = adjust_volume(VOLUME_STEP_PCT)
        if novo is None:
            return "Olha, não consegui mexer no volume agora."
        if novo >= 100:
            return "Já estou no volume máximo."
        return f"Aumentei, tá em {_por_extenso(novo)}."

    return None


def _resposta_status_noturno() -> str:
    if is_night_mode():
        return "Sim, o modo noturno está ativo. Estou falando baixinho e segurando os avisos."
    return "Não, o modo noturno está desligado agora."


# ==========================================
# INICIALIZAÇÃO
# ==========================================

def initialize() -> Dict[str, object]:
    """
    Prepara a camada de áudio na subida do processo.

    Garante os earcons, aplica o volume do Modo Noturno se for o caso e registra o
    backend de ducking — assim o log de boot já responde "por que a música pausou
    em vez de abaixar?".
    """
    gerados = ensure_earcons()
    sync_night_mode_volume()
    estado = {
        "earcons": len(gerados),
        "volume": get_volume(),
        "night_mode": is_night_mode(),
        "ducking": ducking_status(),
    }
    logger.info(
        "Áudio pronto: %s earcons, volume %s%%, modo noturno %s, ducking %s.",
        estado["earcons"],
        estado["volume"] if estado["volume"] is not None else "?",
        "ligado" if estado["night_mode"] else "desligado",
        estado["ducking"]["backend"],  # type: ignore[index]
    )
    return estado


def _selftest() -> int:
    """Diagnóstico manual no Orange Pi: python -m refatored.audio_manager --selftest"""
    print(f"controle de volume : {VOZ_VOLUME_CONTROL} (card={VOZ_VOLUME_CARD or 'padrão'})")
    print(f"amixer             : {shutil.which('amixer') or 'AUSENTE'}")
    print(f"pactl              : {shutil.which('pactl') or 'ausente'}")
    print(f"volume atual       : {get_volume()}")
    print(f"modo noturno       : {is_night_mode()} (janela {NIGHT_MODE_START}→{NIGHT_MODE_END})")
    print(f"ducking            : {ducking_status()}")
    print(f"earcons            : {ensure_earcons()} em {EARCONS_DIR}")

    if "--play" in sys.argv:
        for nome in EARCON_SPECS:
            print(f"tocando earcon: {nome}")
            play_earcon(nome, blocking=True)
            time.sleep(0.2)
    return 0


if __name__ == "__main__":
    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    raise SystemExit(_selftest())
