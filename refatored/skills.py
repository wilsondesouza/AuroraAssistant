import json
import os
import re
import time
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, List, Callable

from refatored.command_result import SpokenError
from refatored.config import CURRENT_SONG_FILE
from refatored.local_intents import format_time_ptbr, get_weather_response
from refatored.music import music_player
from refatored.home_assistant import (
    DEVICE_REGISTRY,
    resolver_comando,
    executar_comando_ha,
    consultar_estado_dispositivo_ha,
    listar_dispositivos_ligados_ha,
)
from refatored.memory_store import memory_store
from refatored.conversation_memory import conversation_memory
from refatored.speech_output import play_confirmation, falar
from refatored.web_search_client import web_search_client

logger = logging.getLogger(__name__)

# ==============================================================================
# 1. GERENCIADOR DE TIMERS E LEMBRETES FALADOS EM THREAD (BAIXO CONSUMO)
# ==============================================================================

_WORD_NUMBERS_PT: Dict[str, int] = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "três": 3,
    "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9,
    "dez": 10, "onze": 11, "doze": 12, "quinze": 15, "vinte": 20,
    "trinta": 30, "quarenta": 40, "quarenta e cinco": 45, "cinquenta": 50,
}

_RE_TIMER_CANCEL = re.compile(
    r"\b(?:cancela(?:r)?|para(?:r)?|desativa(?:r)?|apaga(?:r)?|remove(?:r)?)\s+"
    r"(?:todos?\s+os\s+|o\s+|os\s+)?(?:timers?|cron[ôo]metros?|alarmes?|lembretes?\s+de\s+tempo)\b",
    re.IGNORECASE,
)

_RE_TIMER_STATUS = re.compile(
    r"\b(?:quanto\s+tempo\s+falta(?:\s+(?:no|pro|para\s+o)\s+(?:timer|cron[ôo]metro|alarme))?|"
    r"tem\s+algum\s+timer(?:\s+ativo|\s+rodando)?|quais\s+timers?\s+(?:est[ãa]o\s+)?ativos)\b",
    re.IGNORECASE,
)

# Timer nomeado: "cancela o timer do molho" precisa vir ANTES do cancelamento geral,
# senão o plural implícito do regex antigo derrubaria todos os timers.
_RE_TIMER_CANCEL_NAMED = re.compile(
    r"\b(?:cancela(?:r)?|para(?:r)?|desativa(?:r)?|apaga(?:r)?|remove(?:r)?)\s+"
    r"(?:o\s+|a\s+)?timer\s+(?P<nome>(?:do|da|de|pro|pra|para\s+o|para\s+a)\s+.+?)"
    r"\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_TIMER_QUANTO_FALTA_NAMED = re.compile(
    r"\b(?:quanto\s+(?:tempo\s+)?falta|quanto\s+falta)\s+"
    r"(?:no|pro|pra|para\s+o|para\s+a|do|da|de)\s+timer\s+"
    r"(?P<nome>(?:do|da|de|pro|pra|para\s+o|para\s+a)\s+.+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_TIMER_CREATE = re.compile(
    r"\b(?:coloca(?:r)?\s+um\s+timer|marca(?:r)?\s+um\s+timer|inicia(?:r)?\s+(?:um\s+)?timer|"
    r"cria(?:r)?\s+(?:um\s+)?timer|define\s+um\s+timer|timer\s+(?:de|do|da|pro|pra)\b|"
    r"cron[ôo]metro\s+de|me\s+avisa(?:r)?\s+(?:daqui\s+a|em)|"
    r"me\s+lembra(?:r)?\s+(?:daqui\s+a|em)|avisa(?:r)?\s+daqui\s+a|"
    # "me lembra de tomar remédio em 2 minutos": o assunto entre o gatilho e a duração.
    r"me\s+lembra(?:r)?\s+de\s+.{0,60}?\b(?:em|daqui\s+a)\s+\d|"
    # "daqui a 5 minutos me avisa": duração antes do gatilho.
    r"(?:daqui\s+a|em)\s+\d.{0,40}?\bme\s+(?:avisa|lembra))\b",
    re.IGNORECASE,
)


def _format_duration_ptbr(seconds: int) -> str:
    """Converte segundos em expressão falada natural em português."""
    seconds = max(1, int(seconds))
    horas, resto = divmod(seconds, 3600)
    minutos, segs = divmod(resto, 60)

    partes: List[str] = []
    if horas:
        partes.append(f"{horas} {'hora' if horas == 1 else 'horas'}")
    if minutos:
        if horas and minutos == 30 and segs == 0:
            return f"{horas} {'hora' if horas == 1 else 'horas'} e meia"
        partes.append(f"{minutos} {'minuto' if minutos == 1 else 'minutos'}")
    if segs and not horas:
        partes.append(f"{segs} {'segundo' if segs == 1 else 'segundos'}")

    if not partes:
        return "alguns segundos"
    if len(partes) == 1:
        return partes[0]
    return ", ".join(partes[:-1]) + f" e {partes[-1]}"


def _extract_duration_and_reason(texto: str) -> Optional[tuple[int, str]]:
    """Extrai duração em segundos e motivo opcional de uma frase em pt-BR."""
    low = texto.lower().strip()

    # Caso especial: "meia hora"
    if re.search(r"\bmeia\s+hora\b", low):
        total_sec = 1800
    elif re.search(r"\b(?:1|uma)\s+hora\s+e\s+meia\b", low):
        total_sec = 5400
    else:
        # Substituir números por extenso simples antes de unidades de tempo
        normalizado = low
        for palavra, valor in sorted(_WORD_NUMBERS_PT.items(), key=lambda kv: len(kv[0]), reverse=True):
            normalizado = re.sub(
                rf"\b{re.escape(palavra)}\b(?=\s*(?:horas?|minutos?|min|segundos?|seg)\b)",
                str(valor),
                normalizado,
            )

        total_sec = 0
        for m in re.finditer(
            r"(\d+)\s*(horas?|h|minutos?|min|segundos?|seg|s)\b",
            normalizado,
            flags=re.IGNORECASE,
        ):
            qtd = int(m.group(1))
            unidade = m.group(2).lower()
            if unidade.startswith("h"):
                total_sec += qtd * 3600
            elif unidade.startswith("m"):
                total_sec += qtd * 60
            else:
                total_sec += qtd

    if total_sec <= 0:
        return None

    # Extrair motivo opcional após "pra / para / de / sobre"
    motivo = ""
    m_reason = re.search(
        r"(?:horas?|minutos?|min|segundos?|seg|meia\s+hora|hora\s+e\s+meia)\s+"
        r"(?:pra|para|pro|de|sobre)\s+(.+)$",
        texto.strip(),
        flags=re.IGNORECASE,
    )
    if m_reason:
        motivo = m_reason.group(1).strip().rstrip(".!?")
    else:
        # "me lembra de tomar remédio em 2 minutos": o assunto vem antes da duração.
        antes = re.search(
            r"me\s+lembra(?:r)?\s+de\s+(.+?)\s+(?:em|daqui\s+a)\s+\d",
            texto.strip(),
            flags=re.IGNORECASE,
        )
        if antes:
            motivo = antes.group(1).strip().rstrip(".!?")

    return total_sec, motivo


_RE_TIMER_LABEL = re.compile(
    r"\btimer\s+(?P<label>(?:do|da|de|dos|das|pro|pra|para\s+o|para\s+a)\s+[a-zà-ú][a-zà-ú0-9 ]*?)"
    r"(?=\s*$|\s+(?:de\s+)?\d|\s+(?:meia|um|uma|dois|duas|tr\êes|tres|quatro|cinco|seis|"
    r"sete|oito|nove|dez|quinze|vinte|trinta|quarenta|cinquenta)\b)",
    re.IGNORECASE,
)

_RE_TIMER_LABEL_FINAL = re.compile(
    r"\btimer\b.*\b(?P<label>(?:pro|pra|para\s+o|para\s+a|do|da)\s+[a-zà-ú][a-zà-ú0-9 ]*?)"
    r"\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_UNIDADE_TEMPO = re.compile(r"\b(?:horas?|minutos?|min|segundos?|seg)\b", re.IGNORECASE)


def _extract_timer_label(texto: str) -> str:
    """
    Extrai o nome do timer falado, com a preposição: "do bolo", "da air fryer".

    Ordem importa: primeiro o nome **depois** de "timer" (a forma mais comum), depois
    no fim da frase ("40 minutos pro bolo").
    """
    for padrao in (_RE_TIMER_LABEL, _RE_TIMER_LABEL_FINAL):
        match = padrao.search(texto)
        if not match:
            continue
        candidato = re.sub(r"\s+", " ", match.group("label")).strip().rstrip(".!?")
        # "pro café" vira "do café": a fala depois ("Timer do café", "Terminou o timer
        # do café") fica natural sem repetir a preposição falada.
        candidato = re.sub(
            r"^(?:pro|para\s+o)\s+", "do ", candidato, flags=re.IGNORECASE
        )
        candidato = re.sub(
            r"^(?:pra|para\s+a)\s+", "da ", candidato, flags=re.IGNORECASE
        )
        if not candidato or re.search(r"\d", candidato):
            continue
        if _RE_UNIDADE_TEMPO.search(candidato):
            continue
        return candidato
    return ""


def _default_timer_alert(motivo: str, label: str = "") -> None:
    """
    Alerta sonoro padrão ao disparar um timer:
    Toca o bip de confirmação + fala o aviso em voz alta (com boost ALSA automático).

    Com `label` ("do molho") a frase fica natural: "Terminou o timer do molho!" — sem
    o label, o motivo livre continua sendo encaixado como antes.
    """
    play_confirmation(blocking=True)
    if label:
        falar(f"Terminou o timer {label}!")
    elif motivo:
        falar(f"Olha só, já deu o tempo que você pediu pra {motivo}!")
    else:
        falar("Atenção! O tempo do seu timer acabou!")




def _texto_alerta_timer(motivo: str, label: str) -> str:
    if label:
        return f"⏰ Terminou o timer {label}!"
    if motivo:
        return f"⏰ Já deu o tempo que você pediu pra {motivo}."
    return "⏰ O tempo do seu timer acabou!"


def _alertar_timer_no_chat(chat_id: str, motivo: str, label: str) -> bool:
    """
    Avisa o dono do timer no Telegram — em áudio se o chat estiver com `/voz on`.

    Falha de áudio cai para texto; falha de Telegram vai para o log. O timer já
    terminou, então nada aqui pode levantar exceção para a thread do `Timer`.
    """
    texto = _texto_alerta_timer(motivo, label)
    try:
        from refatored import telegram_voice

        if telegram_voice.wants_audio(chat_id, texto) and telegram_voice.speak_reply(chat_id, texto):
            return True
    except Exception:
        logger.debug("Áudio do timer indisponível; seguindo com texto.", exc_info=True)

    try:
        from refatored.notifier import notify

        desfecho = notify(
            texto,
            telegram_text=texto,
            channel="telegram",
            priority="normal",
            source="timer",
            telegram_chats=[str(chat_id)],
        )
        return desfecho not in ("failed",)
    except Exception:
        logger.exception("Não consegui avisar o timer no chat %s.", chat_id)
        return False


def _dono_do_turno():
    """Chat de quem está falando (None na voz da casa)."""
    try:
        from refatored import identity

        return identity.current_chat()
    except Exception:  # pragma: no cover
        return None

class TimerManager:
    """Controlador thread-safe de timers e lembretes rápidos em memória."""

    def __init__(self, alert_callback: Optional[Callable[[str], None]] = None):
        self._lock = threading.RLock()
        self._timers: Dict[int, Dict[str, Any]] = {}
        self._next_id = 1
        self._alert_callback = alert_callback or _default_timer_alert

    def schedule(self, seconds: int, reason: str = "", label: str = "",
                 owner_chat_id: Optional[str] = None) -> tuple[int, str]:
        """
        Agenda um timer. `label` é o nome curto falado ("do molho"); `reason` é o
        motivo livre ("tirar o bolo do forno"). Sem label, o motivo vira label.

        `owner_chat_id` (F4.4): timer pedido por uma pessoa no Telegram nasce privado —
        avisa só no chat dela e não aparece na lista de outra pessoa.
        """
        duracao = max(1, min(86400, int(seconds)))
        motivo_limpo = (reason or "").strip()
        rotulo = (label or "").strip()
        if not rotulo and motivo_limpo:
            # Compatível com o comportamento antigo: o motivo sempre pôde ser chamado
            # pelo nome no alerta e na listagem.
            rotulo = ""

        with self._lock:
            tid = self._next_id
            self._next_id += 1
            deadline = time.monotonic() + duracao
            timer_obj = threading.Timer(duracao, self._fire, args=(tid,))
            timer_obj.daemon = True
            self._timers[tid] = {
                "id": tid,
                "reason": motivo_limpo,
                "label": rotulo,
                "deadline": deadline,
                "duration": duracao,
                "timer": timer_obj,
                "owner_chat_id": str(owner_chat_id).strip() if owner_chat_id else _dono_do_turno(),
            }
            timer_obj.start()

        dur_txt = _format_duration_ptbr(duracao)
        logger.info(
            f"Timer #{tid} agendado para {duracao}s (label='{rotulo}', motivo='{motivo_limpo}')"
        )
        if rotulo:
            msg = f"Combinado! Timer {rotulo} marcado pra {dur_txt}."
        elif motivo_limpo:
            msg = f"Combinado! Marquei {dur_txt} aqui pra te avisar de {motivo_limpo}."
        else:
            msg = f"Combinado! Timer de {dur_txt} iniciado."
        return tid, msg

    def _fire(self, timer_id: int) -> None:
        motivo = ""
        dono = ""
        with self._lock:
            entry = self._timers.pop(timer_id, None)
            if entry is None:
                return
            motivo = entry.get("reason", "")
            rotulo = entry.get("label", "")
            dono = str(entry.get("owner_chat_id") or "").strip()

        logger.info(f"Disparando Timer #{timer_id} (label='{rotulo}', motivo='{motivo}')!")

        if dono:
            # Timer privado não toca no alto-falante da casa: o aviso vai para quem pediu.
            try:
                _alertar_timer_no_chat(dono, motivo, rotulo)
            except Exception as e:
                logger.error(f"Erro ao avisar o timer #{timer_id} no chat: {e}")
            return

        try:
            self._alert_callback(motivo, rotulo)
        except Exception as e:
            logger.error(f"Erro ao reproduzir alerta do timer #{timer_id}: {e}")

    def _normalizar_nome(self, texto: str) -> str:
        """Compara nomes sem acento/caixa e sem a preposição inicial ("do bolo" == "bolo")."""
        from refatored.kitchen import normalize  # função pura, sem efeito colateral

        limpo = normalize(texto)
        return re.sub(r"^(?:do|da|de|dos|das|pro|pra|para o|para a)\s+", "", limpo)

    @staticmethod
    def _visivel(entry: Dict[str, Any], owner: Optional[str]) -> bool:
        """Timer sem dono é da casa; com dono, só o dono vê."""
        dono = str(entry.get("owner_chat_id") or "").strip()
        if not dono:
            return True
        alvo = str(owner or "").strip()
        return bool(alvo) and alvo == dono

    def find(self, nome: str, owner: Optional[str] = None,
             ) -> Optional[Dict[str, Any]]:
        """Timer cujo label casa com o nome falado (contém, sem acento)."""
        alvo = self._normalizar_nome(nome)
        if not alvo:
            return None
        with self._lock:
            ativos = [e for e in self._timers.values() if self._visivel(e, owner)]
        for entry in ativos:
            rotulo = entry.get("label") or ""
            if not rotulo:
                continue
            if self._normalizar_nome(rotulo) == alvo or alvo in self._normalizar_nome(rotulo):
                return dict(entry)
        return None

    def remaining(self, nome: str, owner: Optional[str] = None) -> Optional[int]:
        """Segundos restantes do timer com esse nome (None se não existe)."""
        entry = self.find(nome, owner=owner)
        if entry is None:
            return None
        return max(0, int(round(entry["deadline"] - time.monotonic())))

    def cancel(self, nome: str, owner: Optional[str] = None) -> int:
        """
        Cancela o timer com esse nome. Devolve 0 se não existe.

        Nome no singular cancela **um** timer de propósito: derrubar todos os timers da
        receita porque a pessoa disse "cancela o do molho" seria o oposto do pedido.
        """
        entry = self.find(nome, owner=owner)
        if entry is None:
            return 0
        with self._lock:
            removido = self._timers.pop(int(entry["id"]), None)
        if removido is None:
            return 0
        try:
            removido["timer"].cancel()
        except Exception:
            pass
        logger.info("Timer #%s (%s) cancelado por nome.", entry["id"], entry.get("label"))
        return 1

    def labels(self, owner: Optional[str] = None) -> List[str]:
        """Nomes dos timers visíveis (para listar sem despejar ids)."""
        with self._lock:
            return [
                entry["label"]
                for entry in self._timers.values()
                if entry.get("label") and self._visivel(entry, owner)
            ]

    def cancel_all(self, owner: Optional[str] = None) -> int:
        with self._lock:
            ativos = [e for e in self._timers.values() if self._visivel(e, owner)]
            for entry in ativos:
                self._timers.pop(int(entry["id"]), None)
        for entry in ativos:
            try:
                entry["timer"].cancel()
            except Exception:
                pass
        return len(ativos)

    def snapshot(self, owner: Optional[str] = None) -> List[Dict[str, Any]]:
        """Traduz os prazos monotônicos do controlador vivo, sem reagendar alarmes."""
        with self._lock:
            now = time.monotonic()
            utc = datetime.now(timezone.utc)
            visiveis = [t for t in self._timers.values() if self._visivel(t, owner)]
            return [
                {"id": item["id"],
                 "label": item.get("label") or item["reason"] or f"Timer #{item['id']}",
                 "ends_at": (utc + timedelta(seconds=max(0, item["deadline"] - now))).isoformat()}
                for item in sorted(visiveis, key=lambda t: t["deadline"])
            ]

    def status_message(self, owner: Optional[str] = None) -> str:
        now = time.monotonic()
        with self._lock:
            ativos = [e for e in self._timers.values() if self._visivel(e, owner)]

        if not ativos:
            return "Não tem nenhum timer rodando no momento."

        descricoes: List[str] = []
        for entry in ativos:
            restante = max(1, int(round(entry["deadline"] - now)))
            tempo_txt = _format_duration_ptbr(restante)
            if entry.get("label"):
                descricoes.append(f"{tempo_txt} pro timer {entry['label']}")
            elif entry["reason"]:
                descricoes.append(f"{tempo_txt} pra {entry['reason']}")
            else:
                descricoes.append(tempo_txt)

        if len(descricoes) == 1:
            return f"Faltam {descricoes[0]}."
        return "Timers ativos: faltam " + "; e ".join(descricoes) + "."


# Instância global singleton de timers
timer_manager = TimerManager()


def parse_timer_local(
    mensagem: str,
    manager: Optional[TimerManager] = None,
) -> Optional[str]:
    """Trata criação, consulta e cancelamento de timers diretamente no Fast-Path local."""
    if not mensagem:
        return None

    mgr = manager or timer_manager
    escopo = _dono_do_turno()

    # Nomeado antes de geral: "cancela o timer do molho" não pode apagar o do bolo.
    match_cancel_nome = _RE_TIMER_CANCEL_NAMED.search(mensagem)
    if match_cancel_nome:
        nome = match_cancel_nome.group("nome").strip()
        if mgr.cancel(nome, owner=escopo):
            return f"Pronto, cancelei o timer {nome}."
        return f"Não achei nenhum timer {nome} rodando."

    match_falta_nome = _RE_TIMER_QUANTO_FALTA_NAMED.search(mensagem)
    if match_falta_nome:
        nome = match_falta_nome.group("nome").strip()
        restante = mgr.remaining(nome, owner=escopo)
        if restante is None:
            return f"Não achei nenhum timer {nome} rodando."
        return f"Faltam {_format_duration_ptbr(restante)} pro timer {nome}."

    if _RE_TIMER_CANCEL.search(mensagem):
        qtd = mgr.cancel_all(owner=escopo)
        if qtd == 0:
            return "Não havia nenhum timer ativo pra cancelar."
        if qtd == 1:
            return "Prontinho, cancelei o timer."
        return f"Pronto, cancelei os {qtd} timers ativos."

    if _RE_TIMER_STATUS.search(mensagem):
        return mgr.status_message(owner=escopo)

    if _RE_TIMER_CREATE.search(mensagem):
        extraido = _extract_duration_and_reason(mensagem)
        if extraido:
            segundos, motivo = extraido
            rotulo = _extract_timer_label(mensagem)
            if rotulo:
                # Nome e motivo ao mesmo tempo confundiriam a fala: o nome manda.
                _, resposta = mgr.schedule(segundos, label=rotulo)
            else:
                _, resposta = mgr.schedule(segundos, motivo)
            return resposta

    return None


# ==============================================================================
# 2. CONSULTA DE MÚSICA ATUAL (NAVIDROME / CURRENT_SONG.JSON)
# ==============================================================================

_RE_MUSIC_QUERY = re.compile(
    r"\b(?:que\s+m[úu]sica\s+(?:est[áa]|t[áa])\s+tocando|"
    r"qual\s+(?:[ée]\s+)?(?:o\s+nome\s+dessa|a)\s+m[úu]sica|"
    r"quem\s+(?:est[áa]|t[áa])\s+cantando|"
    r"qual\s+faixa\s+(?:est[áa]|t[áa])\s+tocando)\b",
    re.IGNORECASE,
)


def get_current_song_response() -> str:
    """Lê o estado atual do player e o arquivo current_song.json de forma segura."""
    if not music_player.is_playing and not os.path.exists(CURRENT_SONG_FILE):
        return "No momento não tem nenhuma música tocando por aqui."

    info: Dict[str, Any] = {}
    if os.path.exists(CURRENT_SONG_FILE):
        try:
            with open(CURRENT_SONG_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    info = loaded
        except Exception as e:
            logger.debug(f"Erro ao ler {CURRENT_SONG_FILE}: {e}")

    title = info.get("title")
    artist = info.get("artist")
    album = info.get("album")

    if not music_player.is_playing and not title:
        return "Olha, agora não tem nenhuma música tocando."

    if title and artist and artist.lower() != "desconhecido":
        if album and album.lower() != "desconhecido":
            return f"Olha só, agora tá tocando {title}, de {artist}, do álbum {album}."
        return f"Agora tá tocando {title}, na voz de {artist}."
    if title:
        return f"Agora tá tocando a faixa {title}."
    return "Tem música rolando no player, mas ela está sem título cadastrado."


def parse_music_query_local(mensagem: str) -> Optional[str]:
    """Identifica perguntas sobre a música atual no Fast-Path local."""
    if not mensagem:
        return None
    if _RE_MUSIC_QUERY.search(mensagem):
        return get_current_song_response()
    return None


# ==============================================================================
# 3. REGISTRO DE TOOLS (OPENAI FUNCTION CALLING) PARA ROTEAMENTO HÍBRIDO DA LLM
# ==============================================================================

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "consultar_clima",
            "description": "Obtém temperatura, sensação térmica, umidade e condição atual do tempo na cidade.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "consultar_hora_atual",
            "description": "Retorna o horário atual exato em português.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "consultar_musica_atual",
            "description": "Informa qual música e artista estão tocando agora no player local.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "controlar_musica",
            "description": "Inicia, para, avança ou coloca o player de música local em modo contínuo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "acao": {
                        "type": "string",
                        "enum": ["play", "stop", "next", "continuous"],
                        "description": "Ação desejada no player de música.",
                    }
                },
                "required": ["acao"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "consultar_estado_casa",
            "description": "Verifica se uma luz/TV específica está ligada ou lista todos os dispositivos ligados na casa.",
            "parameters": {
                "type": "object",
                "properties": {
                    "nome_dispositivo": {
                        "type": "string",
                        "description": "Nome do dispositivo (ex: 'luz da sala') ou 'todos' para listar o que está ligado.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "controlar_dispositivo_casa",
            "description": (
                "Aciona um dispositivo ou automação residencial autorizado. "
                f"Nomes válidos: {', '.join(DEVICE_REGISTRY.keys())}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "acao": {
                        "type": "string",
                        "enum": ["turn_on", "turn_off", "toggle", "set_brightness", "trigger"],
                    },
                    "nome_dispositivo": {
                        "type": "string",
                        "description": "Nome exato do dispositivo na lista autorizada.",
                    },
                    "brilho_pct": {
                        "type": "integer",
                        "description": "Percentual de brilho de 0 a 100 (apenas para set_brightness).",
                    },
                },
                "required": ["acao", "nome_dispositivo"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agendar_timer",
            "description": "Agenda um timer ou lembrete falado daqui a X segundos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "segundos": {
                        "type": "integer",
                        "description": "Duração em segundos até disparar o alerta.",
                    },
                    "motivo": {
                        "type": "string",
                        "description": "Descrição curta do motivo do lembrete (ex: 'desligar o forno').",
                    },
                },
                "required": ["segundos"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "salvar_memoria_casa",
            "description": "Guarda permanentemente uma informação, nota, horário de remédio, senha ou recado da família.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fato": {
                        "type": "string",
                        "description": "Informação clara para lembrar futuramente.",
                    },
                    "categoria": {
                        "type": "string",
                        "description": "Categoria opcional (ex: 'saude', 'casa', 'wifi', 'geral').",
                    },
                },
                "required": ["fato"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buscar_memoria_casa",
            "description": "Pesquisa informações pessoais ou notas da casa guardadas anteriormente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "consulta": {
                        "type": "string",
                        "description": "Termos ou pergunta para buscar na memória da casa.",
                    }
                },
                "required": ["consulta"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pesquisar_na_web",
            "description": (
                "Pesquisa informações atuais ou em tempo real na internet: placares e resultados "
                "de jogos de futebol, notícias recentes, cotações (dólar, bitcoin), eventos atuais, "
                "feriados, estreias ou fatos sobre os quais não haja certeza. Inclua mês/ano atual "
                "na consulta ao buscar acontecimentos recentes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "consulta": {
                        "type": "string",
                        "description": "Consulta objetiva em português para o buscador web (ex: 'resultado último jogo seleção brasileira novembro 2026').",
                    }
                },
                "required": ["consulta"],
            },
        },
    },
]


# Tool calling em turnos que recebem conteúdo da internet (não confiável).
# Política: nenhuma ferramenta com EFEITO FÍSICO ou de persistência é oferecida junto
# com texto de terceiros — evita a "tríade letal" (entrada não confiável + tools + sem
# confirmação humana). Consulta continua liberada.
_ACOES_SEM_EFEITO = {
    "consultar_clima",
    "consultar_hora_atual",
    "consultar_musica_atual",
    "consultar_estado_casa",
    "buscar_memoria_casa",
    "pesquisar_na_web",
}

TOOLS_SPEC_WEB_SAFE: List[Dict[str, Any]] = [
    tool for tool in TOOLS_SPEC
    if tool["function"]["name"] in _ACOES_SEM_EFEITO
]


def execute_tool_call(
    tool_name: str,
    raw_arguments: Any,
    allowed: Optional[set] = None,
) -> str:
    """
    Executa de forma segura uma ferramenta solicitada pela LLM e retorna string de resultado.
    Todas as chamadas residenciais passam obrigatoriamente pela whitelist do DEVICE_REGISTRY.

    `allowed` (defesa em profundidade): se informado, apenas os nomes de ferramenta
    listados podem ser executados. Isso é necessário porque o nome da ferramenta chega
    no payload do modelo — restringir somente o schema oferecido NÃO impede um modelo
    (ou um payload manipulado) de emitir o nome de uma ferramenta que não foi oferecida.
    """
    if allowed is not None and tool_name not in allowed:
        logger.warning(
            "Tool call BLOQUEADA: '%s' não foi oferecida neste turno (permitidas: %s).",
            tool_name, sorted(allowed),
        )
        return SpokenError(
            f"Ferramenta '{tool_name}' não está disponível neste contexto. "
            "Responda ao usuário sem executar ações."
        )

    if isinstance(raw_arguments, str):
        try:
            args = json.loads(raw_arguments) if raw_arguments.strip() else {}
        except Exception:
            args = {}
    elif isinstance(raw_arguments, dict):
        args = raw_arguments
    else:
        args = {}

    logger.info(f"Executando Tool Call da LLM: {tool_name}({args})")

    try:
        if tool_name == "consultar_clima":
            return get_weather_response("previsão do tempo") or SpokenError("Clima indisponível.")

        elif tool_name == "consultar_hora_atual":
            return format_time_ptbr(datetime.now())

        elif tool_name == "consultar_musica_atual":
            return get_current_song_response()

        elif tool_name == "controlar_musica":
            acao = str(args.get("acao", "play")).lower().strip()
            if acao == "stop":
                return music_player.stop()
            elif acao == "next":
                ok, msg = music_player.next_music()
                return msg if ok else SpokenError(msg)
            elif acao == "continuous":
                ok, msg = music_player.start_continuous_play()
                return msg if ok else SpokenError(msg)
            else:
                ok, msg = music_player.play_random_music()
                return msg if ok else SpokenError(msg)

        elif tool_name == "consultar_estado_casa":
            alvo = str(args.get("nome_dispositivo", "")).strip()
            if not alvo or alvo.lower() in ("todos", "todas", "casa", "tudo"):
                return listar_dispositivos_ligados_ha()
            return consultar_estado_dispositivo_ha(alvo)

        elif tool_name == "controlar_dispositivo_casa":
            acao = str(args.get("acao", "")).strip()
            alvo = str(args.get("nome_dispositivo", "")).strip()
            params: Dict[str, Any] = {}
            if "brilho_pct" in args and args["brilho_pct"] is not None:
                params["brightness_pct"] = args["brilho_pct"]

            comando = resolver_comando(
                {"action": acao, "target_name": alvo, "parameters": params}
            )
            ok, msg = executar_comando_ha(comando)
            if ok and comando.get("target_name"):
                conversation_memory.record_ha_target(comando["target_name"])
            return f"Sucesso: {msg}" if ok else SpokenError(f"Falha: {msg}")

        elif tool_name == "agendar_timer":
            segundos = int(args.get("segundos", 60))
            motivo = str(args.get("motivo", "")).strip()
            _, msg = timer_manager.schedule(segundos, motivo)
            return msg

        elif tool_name == "salvar_memoria_casa":
            fato = str(args.get("fato", "")).strip()
            cat = str(args.get("categoria", "geral")).strip() or "geral"
            if not fato:
                return SpokenError("Nenhum fato informado para salvar.")
            memory_store.add_memory(fato, category=cat)
            return f"Memória salva com sucesso: {fato}"

        elif tool_name == "buscar_memoria_casa":
            consulta = str(args.get("consulta", "")).strip()
            achados = memory_store.search(
                consulta, owner_chat_id=_dono_do_turno()
            )
            if not achados:
                return "Nenhuma memória encontrada sobre esse assunto."
            return "Memórias encontradas: " + " | ".join(achados)

        elif tool_name == "pesquisar_na_web":
            consulta = str(args.get("consulta", "")).strip()[:300]
            if not consulta:
                return SpokenError("Consulta de busca vazia.")
            return web_search_client.buscar_contexto_formatado(consulta)

        return SpokenError(f"Ferramenta '{tool_name}' não reconhecida.")
    except Exception as e:
        logger.error(f"Erro ao executar tool '{tool_name}': {e}")
        return SpokenError(f"Erro ao executar ferramenta {tool_name}.")
