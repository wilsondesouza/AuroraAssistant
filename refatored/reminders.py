"""
Lembretes e agenda persistentes com confirmação (#2).

O que muda em relação aos timers (`skills.TimerManager`):
  - **persistem**: um reboot no meio da madrugada não perde o lembrete das oito;
  - **têm hora marcada**, não só uma duração ("amanhã às quinze", "toda segunda");
  - **pedem confirmação**: a Aurora fala, espera o "já dei" e, se ninguém responder,
    reavisa e escala para o Telegram.

Divisão de responsabilidades — deliberada e documentada porque é a dúvida número um:
  - `timers` (memória, `threading.Timer`): "me lembra em quinze minutos de X".
    Curto, volátil, não precisa de confirmação.
  - `reminders` (SQLite + scheduler): "me lembra amanhã às quinze da consulta".
    Tem data/hora no calendário e merece confirmação.

Por isso o parser daqui **ignora durações relativas** ("em 15 minutos"), devolvendo
None para que o timer as pegue: quem chega primeiro no fast-path é este módulo.

Ciclo de vida de um lembrete (`reminders.status`):
  pending  →  awaiting  →  done          (usuário confirmou)
                  │  └──→  snoozed  ──┐  (usuário adiou)
                  └─────→  missed      │  (ninguém respondeu → Telegram)
  qualquer um   →  cancelled            ←┘
"""

import argparse
import logging
import os
import re
import threading
import unicodedata
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Dict, List, Optional, Tuple, Union

from refatored import storage
from refatored.command_result import SpokenError
from refatored.local_intents import number_to_words_ptbr

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

MAX_TITLE_CHARS = max(10, int(os.getenv("REMINDERS_MAX_TITLE_CHARS", "200")))
MAX_ACTIVE = max(1, int(os.getenv("REMINDERS_MAX_ACTIVE", "50")))
MAX_SPOKEN = max(1, int(os.getenv("REMINDERS_MAX_SPOKEN", "5")))
REQUIRE_CONFIRMATION = (os.getenv("REMINDERS_REQUIRE_CONFIRMATION", "1") or "1").lower() in (
    "1", "true", "yes", "on",
)
NOTIFY_TELEGRAM_ON_MISS = (os.getenv("REMINDERS_TELEGRAM_ON_MISS", "1") or "1").lower() in (
    "1", "true", "yes", "on",
)
DEFAULT_SNOOZE_MINUTES = max(1, int(os.getenv("REMINDERS_DEFAULT_SNOOZE_MINUTES", "15")))
MAX_SNOOZE_MINUTES = max(1, int(os.getenv("REMINDERS_MAX_SNOOZE_MINUTES", "720")))
# Janela em que um lembrete disparado continua aceitando "já dei" sem repetir a palavra
# de ativação. Passado isso, um "sim" solto não deve mexer em nada.
AWAIT_WINDOW_MINUTES = max(1, int(os.getenv("REMINDERS_AWAIT_WINDOW_MINUTES", "30")))
# Quanto atraso ainda faz sentido avisar. Um lembrete de remédio que só dispara cinco
# horas depois é ruído, não cuidado.
MAX_LATE_MINUTES = max(0, int(os.getenv("REMINDERS_MAX_LATE_MINUTES", "120")))
# Hora assumida quando a pessoa diz o dia mas não a hora ("me lembra amanhã de X").
DEFAULT_CLOCK_HOUR = max(0, min(23, int(os.getenv("REMINDERS_DEFAULT_HOUR", "9"))))
VOICE_FOLLOWUP = (os.getenv("REMINDERS_VOICE_FOLLOWUP", "1") or "1").lower() in (
    "1", "true", "yes", "on",
)
LISTEN_SECONDS = max(2.0, float(os.getenv("REMINDERS_LISTEN_SECONDS", "6")))

# Reavisos em minutos antes de escalar. "10,20" = reavisa aos 10 e aos 20, depois escala.
RETRY_INTERVALS = tuple(
    int(parte)
    for parte in re.split(r"[,\s]+", os.getenv("REMINDERS_RETRY_INTERVALS", "10,20") or "")
    if parte.strip().isdigit() and int(parte) > 0
) or (10, 20)

ACTIVE_STATUSES = ("pending", "awaiting", "snoozed")

_MONTHS = (
    "janeiro", "fevereiro", "março", "abril", "maio", "junho",
    "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
)

_WEEKDAY_SHORT = {
    "segunda": 1, "terca": 2, "quarta": 3, "quinta": 4,
    "sexta": 5, "sabado": 6, "domingo": 7,
}

_WEEKDAY_LONG = {
    1: "na segunda-feira", 2: "na terça-feira", 3: "na quarta-feira",
    4: "na quinta-feira", 5: "na sexta-feira", 6: "no sábado", 7: "no domingo",
}

_HOUR_WORDS = {
    "uma": 1, "um": 1, "duas": 2, "dois": 2, "tres": 3, "quatro": 4, "cinco": 5,
    "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12,
}

_MINUTE_WORDS = {
    "meia": 30, "quinze": 15, "trinta": 30, "cinco": 5, "dez": 10, "vinte": 20,
    "vinte e cinco": 25, "quarenta": 40, "quarenta e cinco": 45,
}

_listen_thread: Optional[threading.Thread] = None


# ==========================================
# NORMALIZAÇÃO DE TEXTO
# ==========================================

def _strip_accents(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def normalize(texto: str) -> str:
    """Minúsculas, sem acento, espaços colapsados. Usado para casar, nunca para exibir."""
    limpo = _strip_accents(str(texto or "")).lower()
    return re.sub(r"\s+", " ", limpo).strip()


def _clean_title(texto: str) -> str:
    """Tira conectores e pontuação das pontas do que sobrou do comando."""
    titulo = re.sub(r"\s+", " ", texto or "").strip(" .,;:!?-")
    for _ in range(2):  # "e de dar o remédio" → "dar o remédio"
        titulo = re.sub(
            r"^(?:e\s+)?(?:de|da|do|das|dos|que|pra|para|sobre|em|a|o|as|os|me|mim)\s+",
            "",
            titulo,
            flags=re.IGNORECASE,
        )
    titulo = re.sub(r"\s+(?:de|da|do|que|pra|para)$", "", titulo, flags=re.IGNORECASE)
    titulo = re.sub(r"\s+", " ", titulo).strip(" .,;:!?-")
    return titulo[:MAX_TITLE_CHARS]


# ==========================================
# PARSER DE DATA E HORA (determinístico, pt-BR)
# ==========================================

_RE_TRIGGER = re.compile(
    # `(?:te)?` é o "lembrete" de "lembrete de tomar remédio": sem isso sobrava "te de".
    r"\b(?:me\s+)?lembr(?:a|ar|e)(?:te)?(?:-me)?(?:\s+pra\s+mim|\s+a[íi])?"
    r"|cri(?:a|ar|e)\s+(?:um\s+)?lembrete"
    r"|agend(?:a|ar|e)\s+(?:um\s+)?(?:lembrete|aviso)"
    r"|faz(?:er)?\s+um\s+lembrete",
    re.IGNORECASE,
)

_RE_RECUR_DAILY = re.compile(
    r"\b(?:todo\s+dia|todos\s+os\s+dias|diariamente|toda\s+manh[ãa]|toda\s+tarde|"
    r"toda\s+noite|todas\s+as\s+manh[ãa]s|todas\s+as\s+noites)\b",
    re.IGNORECASE,
)

_RE_RECUR_WEEKDAY = re.compile(
    r"\b(?:toda|todas\s+as|todo)\s+(?:as\s+)?"
    r"(?P<dia>segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)(?:-feira)?s?\b",
    re.IGNORECASE,
)

_RE_RECUR_RANGE = re.compile(
    r"\bde\s+(?P<ini>segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)(?:-feira)?"
    r"\s+a\s+(?P<fim>segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)(?:-feira)?\b",
    re.IGNORECASE,
)

_RE_DATE = re.compile(
    r"\b(?:depois\s+de\s+amanh[ãa]"
    r"|amanh[ãa]|hoje"
    r"|(?:pr[óo]xima\s+|nessa\s+|nesta\s+)?(?P<dia>segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)(?:-feira)?"
    r"|dia\s+(?P<num>\d{1,2})"
    r"|daqui\s+a\s+(?P<dias>\d{1,3})\s+dias?"
    r"|em\s+(?P<dias2>\d{1,3})\s+dias?)\b",
    re.IGNORECASE,
)

_RE_MEIODIA = re.compile(r"\b(?:ao\s+)?meio[\s-]?dia\b", re.IGNORECASE)
_RE_MEIANOITE = re.compile(r"\b(?:à\s+)?meia[\s-]noite\b", re.IGNORECASE)

_PERIODO = r"da\s+manh[ãa]|de\s+manh[ãa]|da\s+tarde|da\s+noite|da\s+madrugada"

# Só palavras que **são** hora. Sem esta restrição, "as crianças" e "a conta" eram
# lidos como horário e desapareciam do título do lembrete.
_HORA_PALAVRA = r"uma|duas|dois|tr[êe]s|quatro|cinco|seis|sete|oito|nove|dez|onze|doze"

# Alternativa 1: "às <hora>" (com ou sem unidade). Alternativa 2: "<h>h" / "<h>:<mm>".
# A ordem `2[0-3]|[01]?\d` é obrigatória: com `[01]?\d` primeiro, "às 20" virava 2.
_RE_CLOCK = re.compile(
    # "às"/"as"/"pelas" — o "s" é obrigatório: sem ele, "daqui a 3 dias" virava 3h.
    r"\b(?:[àa]s|pelas)\s+"
    r"(?P<h1>2[0-3]|[01]?\d|" + _HORA_PALAVRA + r")(?!\d)"
    r"(?:\s*[:h]\s*(?P<m4>[0-5]\d))?"
    r"(?:\s*(?:horas?|hs?))?"
    r"(?:\s*e\s*(?P<m1>\d{1,2}|meia|quinze|trinta|cinco|dez|vinte)(?!\d))?"
    r"(?:\s*(?P<p1>" + _PERIODO + r"))?"
    r"|"
    r"(?<![\d:])(?P<h2>2[0-3]|[01]?\d)(?!\d)\s*"
    r"(?::\s*(?P<m2>[0-5]\d)|h(?:oras)?\s*(?:(?P<m3>[0-5][0-9]))?)"
    r"(?:\s*(?P<p2>" + _PERIODO + r"))?",
    re.IGNORECASE,
)

# "daqui a N dias" / "em N dias": data sem hora explícita.
_RE_RELATIVE_DAYS = re.compile(
    r"\b(?:daqui\s+a|em)\s+(?:\d{1,3}|um|dois|tr[êe]s|quatro|cinco|seis|sete)\s+dias?\b",
    re.IGNORECASE,
)

# Duração relativa: pertence ao timer, não ao lembrete.
_RE_RELATIVE = re.compile(
    r"\b(?:daqui\s+a|em|dentro\s+de)\s+(?:\d{1,3}|uma|duas|meia|quinze|trinta)\s*"
    r"(?:segundos?|seg|minutos?|min|horas?|h)\b",
    re.IGNORECASE,
)


def _periodo_horas(periodo: str, hora: int) -> int:
    """Ajusta 8 → 20 quando a pessoa diz "oito da noite"."""
    p = normalize(periodo)
    if not p:
        return hora
    if "manha" in p:
        return 0 if hora == 12 else hora
    if "tarde" in p or "noite" in p:
        return hora + 12 if hora < 12 else hora
    if "madrugada" in p:
        return hora
    return hora


def _parse_clock(texto: str) -> Optional[Tuple[int, int]]:
    """Extrai a hora do dia (0–23, 0–59) de um texto. None se não houver hora."""
    if not texto:
        return None

    if _RE_MEIODIA.search(texto):
        return 12, 0
    if _RE_MEIANOITE.search(texto):
        return 0, 0

    for match in _RE_CLOCK.finditer(texto):
        bruto = match.group("h1") or match.group("h2")
        if not bruto:
            continue
        if bruto.isdigit():
            hora = int(bruto)
        else:
            chave = normalize(bruto)
            if chave not in _HOUR_WORDS:
                continue  # "às compras" não é hora
            hora = _HOUR_WORDS[chave]

        if not 0 <= hora <= 23:
            continue

        minuto = 0
        for grupo in ("m4", "m1", "m2", "m3"):
            valor = match.group(grupo)
            if not valor:
                continue
            if valor.isdigit():
                minuto = int(valor)
            else:
                minuto = _MINUTE_WORDS.get(normalize(valor), 0)
            break

        if not 0 <= minuto <= 59:
            continue

        periodo = match.group("p1") or match.group("p2") or ""
        hora = _periodo_horas(periodo, hora)
        if 0 <= hora <= 23:
            return hora, minuto

    return None


def _parse_recurrence(texto: str) -> Optional[str]:
    """
    Traduz "todo dia", "toda segunda", "de segunda a sexta" na regra do scheduler.

    Devolve `daily` | `weekly:1,3` | None.
    """
    if not texto:
        return None

    if _RE_RECUR_RANGE.search(texto):
        ini = _WEEKDAY_SHORT[normalize(_RE_RECUR_RANGE.search(texto).group("ini")).split("-")[0]]
        fim = _WEEKDAY_SHORT[normalize(_RE_RECUR_RANGE.search(texto).group("fim")).split("-")[0]]
        dias = list(range(ini, fim + 1)) if ini <= fim else list(range(ini, 8)) + list(range(1, fim + 1))
        return "weekly:" + ",".join(str(d) for d in dias)

    match_dia = _RE_RECUR_WEEKDAY.search(texto)
    if match_dia:
        dia = _WEEKDAY_SHORT[normalize(match_dia.group("dia")).split("-")[0]]
        return f"weekly:{dia}"

    if _RE_RECUR_DAILY.search(texto):
        return "daily"

    return None


def _parse_date(texto: str, hoje: date) -> Optional[Tuple[date, bool, str]]:
    """
    Devolve (data, explícita?, tipo). `tipo` é 'fixa' (dia certo) ou 'semana' (dia da semana).

    Sem expressão de data, devolve None — quem chama decide se rola para amanhã.
    """
    if not texto:
        return None

    alvo = normalize(texto)

    if "depois de amanha" in alvo:
        return hoje + timedelta(days=2), True, "fixa"
    if re.search(r"\bamanha\b", alvo):
        return hoje + timedelta(days=1), True, "fixa"
    if re.search(r"\bhoje\b", alvo):
        return hoje, True, "fixa"

    match = _RE_DATE.search(texto)
    if not match:
        return None

    if match.group("dia"):
        dia_semana = _WEEKDAY_SHORT[normalize(match.group("dia")).split("-")[0]]
        salto = (dia_semana - hoje.isoweekday()) % 7
        return hoje + timedelta(days=salto), True, "semana"

    if match.group("num"):
        dia_mes = int(match.group("num"))
        if not 1 <= dia_mes <= 31:
            return None
        try:
            candidato = hoje.replace(day=dia_mes)
        except ValueError:
            return None
        if candidato < hoje:
            # "dia 5" dito no dia 20 é o mês que vem.
            mes = hoje.month % 12 + 1
            ano = hoje.year + (1 if hoje.month == 12 else 0)
            try:
                candidato = date(ano, mes, dia_mes)
            except ValueError:
                return None
        return candidato, True, "fixa"

    dias = match.group("dias") or match.group("dias2")
    if dias:
        salto = int(dias)
        if salto > 366:
            return None
        return hoje + timedelta(days=salto), True, "fixa"

    return None


def parse_when(
    texto: str,
    agora: Optional[datetime] = None,
) -> Union[Dict[str, Any], SpokenError, None]:
    """
    Resolve "amanhã às quinze", "toda segunda às oito", "dia 5 ao meio-dia".

    Devolve `{"when": datetime local, "recurrence": str|None, "implicit": bool}`,
    `SpokenError` quando o pedido é impossível e **None** quando não há hora no texto
    (aí o comando não é um lembrete, ou é um timer relativo).
    """
    if not texto or not texto.strip():
        return None

    relativo = _RE_RELATIVE.search(texto)
    clock = _parse_clock(texto)
    data_info = _parse_date(texto, (agora or storage.now_local()).date())
    recorrencia = _parse_recurrence(texto)

    # "me lembra em quinze minutos de X": é timer (curto, volátil), não lembrete.
    if relativo and not data_info:
        return None

    hora_implicita = False
    if clock is None:
        # "daqui a três dias" sem hora: não há outro lugar para essa frase ir, e um
        # horário padrão anunciado na confirmação é melhor do que ignorar o pedido.
        if data_info is None or not _RE_RELATIVE_DAYS.search(texto):
            return None
        clock = (DEFAULT_CLOCK_HOUR, 0)
        hora_implicita = True

    hora, minuto = clock
    base = (agora or storage.now_local()).astimezone(storage.LOCAL_TZ)

    if data_info is not None:
        dia, _explicita, tipo = data_info
    else:
        dia, tipo = base.date(), "fixa"

    quando = datetime.combine(dia, dt_time(hour=hora, minute=minuto), tzinfo=storage.LOCAL_TZ)

    if recorrencia:
        quando = _primeira_ocorrencia(quando, recorrencia, base)
    elif quando <= base - timedelta(seconds=60):
        if tipo == "semana":
            quando += timedelta(days=7)
        elif data_info is None:
            # "às oito" dito às nove da noite: o que faz sentido é amanhã às oito.
            quando += timedelta(days=1)
        else:
            return SpokenError(
                f"Esse horário já passou: {_quando_extenso(quando, base)}. "
                "Me diz outro horário?"
            )

    return {
        "when": quando,
        "recurrence": recorrencia,
        "implicit": data_info is None,
        "implicit_clock": hora_implicita,
    }


def _primeira_ocorrencia(quando: datetime, recorrencia: str, agora: datetime) -> datetime:
    """Primeira vez em que um lembrete recorrente deve tocar."""
    if not recorrencia.startswith("weekly:"):
        while quando <= agora:
            quando += timedelta(days=1)
        return quando

    dias = {int(d) for d in recorrencia.split(":", 1)[1].split(",") if d.isdigit()}
    for salto in range(0, 8):
        candidato = quando + timedelta(days=salto)
        if candidato.isoweekday() in dias and candidato > agora:
            return candidato
    return quando + timedelta(days=7)


# ==========================================
# INTERPRETAÇÃO DO PEDIDO
# ==========================================

# ==========================================
# LEMBRETE POR PESSOA (F4.3)
# ==========================================
#
# O destinatário sai do `config/family.json` — nunca de um nome inventado. A frase
# "cria um lembrete para o Junior tomar creatina às 17h" só vira lembrete do Junior
# se "junior" estiver cadastrado; "lembrete para tomar remédio" segue sendo da casa.

_RE_ASSIGNEE = re.compile(
    r"\b(?:para|pro|pra|ao|do|da)\s+(?:(?:o|a|os|as)\s+)?"
    r"(?P<nome>[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'-]{1,19}(?:\s+[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'-]{1,19})?)",
    re.IGNORECASE,
)


# "pra mim" só vira destinatário quando quem fala está cadastrado: sem identidade (voz
# da casa), "mim" não é ninguém e a frase segue como lembrete da casa.
_PRONOMES_DE_QUEM_FALA = frozenset({"mim", "eu", "me", "mim mesmo"})


def _candidatos_de_nome(texto: str):
    """
    Gera (membro, palavras_usadas) para cada nome reconhecido depois da preposição.

    Tenta duas palavras antes de uma ("vó Chico" antes de "vó") e trata "pra mim"
    como a pessoa do chat atual.
    """
    try:
        from refatored import family_messages, identity
    except Exception:  # pragma: no cover - família é opcional
        return

    for match in _RE_ASSIGNEE.finditer(texto):
        palavras = normalize(match.group("nome")).split()
        for tamanho in (2, 1):
            if len(palavras) < tamanho:
                continue
            candidato = " ".join(palavras[:tamanho])
            if candidato in _PRONOMES_DE_QUEM_FALA:
                pessoa = identity.current_person()
                if pessoa:
                    yield pessoa, tamanho
                continue
            membro = family_messages.resolve_member(candidato)
            if membro:
                yield membro, len(normalize(membro.get("name") or candidato).split())


def find_assignee(texto: str) -> Optional[Dict[str, Any]]:
    """
    Morador cadastrado logo depois de "para/pro/pra/do/da" — ou "mim" com identidade.

    Devolve None quando nenhum nome conhecido aparece: é o que mantém "para tomar
    remédio" e "lembrete para amanhã" intactos.
    """
    if not texto:
        return None
    for membro, _tamanho in _candidatos_de_nome(texto):
        return membro
    return None


def _split_assignee(texto: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    Separa o destinatário do resto da frase.

    Devolve (frase sem o destinatário, morador ou None). A remoção acontece só quando
    um morador é reconhecido, então o assunto do lembrete não perde pedaço por engano.
    """
    membro = find_assignee(texto)
    if membro is None:
        return texto, None

    alvo = normalize(membro["name"])
    for match in _RE_ASSIGNEE.finditer(texto):
        inicio = match.start("nome")
        palavras_no_texto = texto[inicio:].split()
        candidata = normalize(match.group("nome"))
        # Quantas palavras saem da frase: as do nome do morador, ou só o pronome.
        if candidata.split()[:1] and candidata.split()[0] in _PRONOMES_DE_QUEM_FALA:
            tamanho = 1
        elif candidata == alvo or candidata.startswith(alvo + " "):
            tamanho = len(alvo.split())
        else:
            continue
        # O grupo "nome" pode ter capturado uma palavra a mais ("Junior tomar"); o que
        # sai da frase são apenas as palavras do morador, senão o assunto do lembrete
        # perde o verbo ("tomar creatina" virava só "creatina").
        fim = inicio + len(" ".join(palavras_no_texto[:tamanho]))
        resto = (texto[: match.start()] + " " + texto[fim:]).strip()
        return re.sub(r"\s+", " ", resto), membro
    return texto, None


def _pode_confirmar(chat_id: Any, lembrete: Dict[str, Any]) -> bool:
    """
    O chat pode concluir este lembrete?

    Sim quando é o destinatário, o dono, ou quando o lembrete não tem dono nem
    destinatário (item da casa — aí qualquer chat autorizado resolve).
    """
    alvo = str(chat_id or "").strip()
    dono = _dono(lembrete)
    destinatario = _assignee_chat(lembrete)
    if not dono and not destinatario:
        return True
    return alvo in (dono, destinatario)


def _dono_do_turno() -> Optional[str]:
    """Chat do Telegram que originou este turno (None na voz da casa)."""
    try:
        from refatored import identity

        return identity.current_chat()
    except Exception:  # pragma: no cover
        return None


def _dono(lembrete: Dict[str, Any]) -> str:
    return str(lembrete.get("owner_chat_id") or "").strip()


def _assignee_article(lembrete: Dict[str, Any]) -> str:
    artigo = str(lembrete.get("assignee_article") or "").strip().lower()
    return artigo if artigo in ("o", "a") else "o"


def _assignee_label(lembrete: Dict[str, Any]) -> str:
    """' do Junior' / ' da Maria'; vazio quando o lembrete é da casa."""
    nome = str(lembrete.get("assignee_name") or "").strip()
    if not nome:
        return ""
    return f" d{_assignee_article(lembrete)} {nome}"


def _assignee_chat(lembrete: Dict[str, Any]) -> str:
    return str(lembrete.get("assignee_chat_id") or "").strip()


def _destinos_telegram(lembrete: Dict[str, Any]) -> Optional[List[str]]:
    """
    Para onde o aviso vai quando o lembrete tem dono.

    Preferência: o destinatário (quem tem que fazer). Sem destinatário, o dono.
    Sem nenhum dos dois, None → a casa (todos os chats autorizados), como antes.
    """
    alvo = _assignee_chat(lembrete) or _dono(lembrete)
    return [alvo] if alvo else None


def _extract_title(texto: str, remove_trigger: bool) -> str:
    """Remove do comando tudo o que é data/hora para sobrar o assunto do lembrete."""
    resto = texto
    if remove_trigger:
        resto = _RE_TRIGGER.sub(" ", resto)
    resto = _RE_RECUR_RANGE.sub(" ", resto)
    resto = _RE_RECUR_WEEKDAY.sub(" ", resto)
    resto = _RE_RECUR_DAILY.sub(" ", resto)
    resto = _RE_MEIODIA.sub(" ", resto)
    resto = _RE_MEIANOITE.sub(" ", resto)
    resto = _RE_DATE.sub(" ", resto)
    resto = _RE_CLOCK.sub(" ", resto)
    return _clean_title(resto)


def parse_reminder_request(
    texto: str,
    agora: Optional[datetime] = None,
    require_trigger: bool = True,
) -> Union[Dict[str, Any], SpokenError, None]:
    """
    Interpreta o pedido completo: quando + assunto + recorrência.

    `require_trigger=False` serve ao Telegram (`/lembrete amanhã às 8 remédio`), onde
    o verbo está no próprio comando.
    """
    if not texto or not texto.strip():
        return None

    limpo, membro = _split_assignee(texto.strip())
    if require_trigger and not _RE_TRIGGER.search(limpo):
        return None

    quando = parse_when(limpo, agora)
    if quando is None:
        return None
    if isinstance(quando, SpokenError):
        return quando

    titulo = _extract_title(limpo, remove_trigger=require_trigger)
    if len(titulo) < 2:
        return SpokenError(
            "Combinado o horário, mas não entendi de que você quer ser lembrado."
        )

    return {
        "title": titulo,
        "when": quando["when"],
        "recurrence": quando["recurrence"],
        "implicit": quando["implicit"],
        "implicit_clock": bool(quando.get("implicit_clock")),
        "assignee": membro,
    }


# ==========================================
# BANCO DE DADOS
# ==========================================

def ensure_reminders() -> bool:
    return storage.ensure_schema()


def get(reminder_id: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = storage.connect()
        linha = conn.execute(
            "SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)
        ).fetchone()
        return dict(linha) if linha else None
    except Exception as exc:
        logger.debug("Falha ao ler o lembrete %s: %s", reminder_id, exc)
        return None
    finally:
        if conn is not None:
            conn.close()


def _escopo_lembretes(owner: Any) -> tuple:
    """
    Cláusula SQL do escopo de lembretes (F4.4).

    `owner=None`/vazio é a casa: só o que não tem dono. Com chat: casa + os daquele chat.
    Um lembrete criado no celular de alguém não aparece para outra pessoa nem para a voz.
    """
    dono = str(owner).strip() if owner is not None else ""
    if dono:
        return " AND (owner_chat_id IS NULL OR owner_chat_id = '' OR owner_chat_id = ?)", [dono]
    return " AND (owner_chat_id IS NULL OR owner_chat_id = '')", []


def active(limit: int = 50, owner: Any = None) -> List[Dict[str, Any]]:
    """
    Lembretes vivos, do mais próximo para o mais distante — **no escopo de quem olha**.

    `owner=None` é o escopo da casa: só o que não tem dono. Um lembrete criado no chat
    de alguém (`owner_chat_id`) não aparece aqui nem na voz, nem para outra pessoa.
    `owner="<chat>"` devolve os da casa **mais** os daquele chat.
    """
    consulta = (
        "SELECT * FROM reminders WHERE status IN ('pending','awaiting','snoozed')"
    )
    escopo, parametros = _escopo_lembretes(owner)
    consulta += escopo + " ORDER BY trigger_at_utc LIMIT ?"
    parametros.append(int(limit))

    conn = None
    try:
        conn = storage.connect()
        linhas = conn.execute(consulta, parametros).fetchall()
        return [dict(linha) for linha in linhas]
    except Exception as exc:
        logger.debug("Falha ao listar lembretes: %s", exc)
        return []
    finally:
        if conn is not None:
            conn.close()


def all_active(limit: int = 200) -> List[Dict[str, Any]]:
    """
    Todos os lembretes vivos, sem escopo — diagnóstico, boot e contagem global.

    Não use isto para responder a alguém: a fala do usuário passa por `active()`, que
    respeita o dono.
    """
    conn = None
    try:
        conn = storage.connect()
        linhas = conn.execute(
            "SELECT * FROM reminders WHERE status IN ('pending','awaiting','snoozed')"
            " ORDER BY trigger_at_utc LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(linha) for linha in linhas]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha ao listar todos os lembretes: %s", exc)
        return []
    finally:
        if conn is not None:
            conn.close()


def count_active(owner: Optional[str] = None) -> int:
    """
    Quantos lembretes ativos **essa pessoa enxerga**.

    `owner=None` (voz da casa) conta só os da casa; com chat, conta casa + os daquele
    chat — o mesmo escopo de `active()` e das listagens, para o `/status` não dizer 3
    quando a pessoa vê 1.
    """
    conn = None
    try:
        conn = storage.connect()
        where, parametros = _escopo_lembretes(owner)
        linha = conn.execute(
            "SELECT COUNT(*) AS total FROM reminders"
            " WHERE status IN ('pending','awaiting','snoozed')" + where,
            parametros,
        ).fetchone()
        return int(linha["total"]) if linha else 0
    except Exception as exc:
        logger.debug("Falha ao contar lembretes: %s", exc)
        return 0
    finally:
        if conn is not None:
            conn.close()


def awaiting(window_minutes: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    Lembrete disparado e ainda sem resposta, dentro da janela de confirmação.

    É a âncora do "já dei" falado sem repetir a palavra de ativação.
    """
    janela = AWAIT_WINDOW_MINUTES if window_minutes is None else int(window_minutes)
    corte = storage.to_utc_iso(storage.now_local() - timedelta(minutes=janela))
    conn = None
    try:
        conn = storage.connect()
        linha = conn.execute(
            "SELECT * FROM reminders WHERE status = 'awaiting' AND updated_at >= ?"
            " ORDER BY updated_at DESC LIMIT 1",
            (corte,),
        ).fetchone()
        return dict(linha) if linha else None
    except Exception as exc:
        logger.debug("Falha ao buscar lembrete aguardando confirmação: %s", exc)
        return None
    finally:
        if conn is not None:
            conn.close()


# Ordinais aceitos por voz: depois de ouvir a lista, "cancela o segundo" tem que funcionar.
_ORDINAIS = {
    "primeiro": 1, "primeira": 1, "segundo": 2, "segunda": 2, "terceiro": 3, "terceira": 3,
    "quarto": 4, "quarta": 4, "quinto": 5, "quinta": 5, "ultimo": -1, "ultima": -1,
}


def by_position(posicao: int, owner: Any = None) -> Optional[Dict[str, Any]]:
    """Lembrete ativo na posição N da lista falada (1 = o mais próximo)."""
    ativos = active(owner=owner)
    if not ativos:
        return None
    if posicao == -1:
        return ativos[-1]
    if 1 <= posicao <= len(ativos):
        return ativos[posicao - 1]
    return None


def recently_finished(termo: str, horas: int = 24, owner: Any = None,
                      ) -> Optional[Dict[str, Any]]:
    """
    Lembrete que **já saiu da lista de ativos** (concluído, cancelado ou perdido).

    Existe para não mentir: "cancela o lembrete de tomar creatina" depois de ele tocar
    respondia "não achei nenhum", como se o lembrete nunca tivesse existido.
    """
    alvo = normalize(termo)
    if not alvo:
        return None
    desde = storage.to_utc_iso(storage.now_local() - timedelta(hours=max(1, horas)))
    conn = None
    try:
        conn = storage.connect()
        consulta = (
            "SELECT * FROM reminders WHERE status IN ('done','cancelled','missed')"
            " AND COALESCE(updated_at, created_at) >= ?"
        )
        escopo, parametros = _escopo_lembretes(owner)
        parametros.insert(0, desde)
        consulta += escopo + " ORDER BY COALESCE(updated_at, created_at) DESC LIMIT 50"
        linhas = conn.execute(consulta, parametros).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha ao buscar lembretes finalizados: %s", exc)
        return None
    finally:
        if conn is not None:
            conn.close()

    candidatos = [dict(linha) for linha in linhas]
    for lembrete in candidatos:
        if alvo in normalize(lembrete["title"]) or normalize(lembrete["title"]) in alvo:
            return lembrete
    termos = [palavra for palavra in alvo.split() if len(palavra) >= 4]
    if termos:
        for lembrete in candidatos:
            titulo = normalize(lembrete["title"])
            if all(termo in titulo for termo in termos):
                return lembrete
    return None


def _frase_do_estado(lembrete: Dict[str, Any]) -> str:
    """Explica por que não há o que cancelar, em vez de dizer que não existe."""
    titulo = lembrete["title"]
    try:
        quando = _quando_extenso(storage.to_local(lembrete["trigger_at_utc"]), storage.now_local())
    except Exception:  # noqa: BLE001
        quando = "num horário que eu não consegui ler"
    estado = lembrete.get("status")
    if estado == "done":
        return f"O lembrete de {titulo} ({quando}) já foi concluído; não há o que cancelar."
    if estado == "cancelled":
        return f"O lembrete de {titulo} ({quando}) já estava cancelado."
    return f"O lembrete de {titulo} ({quando}) passou sem confirmação; não está mais na lista."


def by_title(termo: str, owner: Any = None) -> Optional[Dict[str, Any]]:
    """Acha um lembrete ativo pelo assunto ("o do remédio"), no escopo de quem olha."""
    alvo = normalize(termo)
    if not alvo:
        return None
    candidatos = active(limit=MAX_ACTIVE, owner=owner)
    for lembrete in candidatos:  # já vêm do mais próximo para o mais longe
        titulo = normalize(lembrete["title"])
        if alvo in titulo or titulo in alvo:
            return lembrete
    # Segunda passada: todos os termos úteis do pedido precisam estar no título.
    # Com "qualquer palavra" (OU), "tomar creatina" casava com "tomar água" e cancelava
    # o lembrete errado — pior do que não achar.
    termos = [palavra for palavra in alvo.split() if len(palavra) >= 4]
    if termos:
        for lembrete in candidatos:
            titulo = normalize(lembrete["title"])
            if all(termo in titulo for termo in termos):
                return lembrete
    return None


def _memory_hint(title: str) -> Optional[str]:
    """
    Enriquecimento opcional com a Memória da Casa ("fica na caixa azul").

    Feito na criação, não no disparo: a memória disponível agora é a mesma que o
    usuário tinha em mente quando pediu o lembrete, e o disparo fica sem I/O extra.
    """
    try:
        from refatored.memory_store import memory_store

        achados = memory_store.search(title, top_k=1, owner_chat_id=_dono_do_turno())
    except Exception:
        return None
    if not achados:
        return None
    nota = " ".join(str(achados[0]).split())[:160]
    return nota or None


def create(
    title: str,
    when: Union[datetime, str],
    recurrence: Optional[str] = None,
    requires_confirmation: Optional[bool] = None,
    notify_telegram_on_miss: Optional[bool] = None,
    source: str = "voice",
    with_memory: bool = True,
    assignee: Optional[Dict[str, Any]] = None,
    owner_chat_id: Optional[str] = None,
) -> Optional[int]:
    """
    Cria o lembrete e o job que o dispara. Devolve o id, ou None em falha de banco.

    O job é criado **depois** da linha em `reminders` porque o handler precisa do id;
    se o job falhar, o lembrete fica `pending` sem disparo e o log grita — prefiro
    isso a um job órfão apontando para um id inexistente.
    """
    if not storage.ensure_schema():
        return None

    titulo = _clean_title(title)
    if len(titulo) < 2:
        return None

    if count_active() >= MAX_ACTIVE:
        logger.warning("Limite de %d lembretes ativos atingido; criação recusada.", MAX_ACTIVE)
        return None

    quando_utc = storage.to_utc_iso(storage.parse_iso_utc(when))
    agora = storage.utc_now_iso()
    confirmacao = REQUIRE_CONFIRMATION if requires_confirmation is None else bool(requires_confirmation)
    escalar = NOTIFY_TELEGRAM_ON_MISS if notify_telegram_on_miss is None else bool(notify_telegram_on_miss)

    # Destinatário copiado agora: se o family.json mudar amanhã, este lembrete continua
    # apontando para quem foi cadastrado no dia em que foi criado.
    membro = assignee if isinstance(assignee, dict) and assignee.get("slug") else None

    # Dono = quem pediu. Vem explícito ou do contexto do turno (chat do Telegram);
    # sem chat (voz da casa, CLI, rotina), o lembrete é da casa e visível a todos.
    dono = str(owner_chat_id).strip() if owner_chat_id else _dono_do_turno()

    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO reminders (title, trigger_at_utc, recurrence_rule, status,"
                " requires_confirmation, retry_count, notify_telegram_on_miss,"
                " created_at, updated_at, assignee_slug, assignee_name, assignee_article,"
                " assignee_chat_id, owner_chat_id, series_anchor_utc)"
                " VALUES (?, ?, ?, 'pending', ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    titulo,
                    quando_utc,
                    recurrence,
                    1 if confirmacao else 0,
                    1 if escalar else 0,
                    agora,
                    agora,
                    (membro or {}).get("slug"),
                    (membro or {}).get("name"),
                    (membro or {}).get("article"),
                    (membro or {}).get("telegram_chat_id") or None,
                    dono or None,
                    # Âncora imutável: o horário pedido hoje é a referência de todas as
                    # ocorrências futuras. Confirmar atrasado muda só `trigger_at_utc`.
                    quando_utc,
                ),
            )
            reminder_id = int(cursor.lastrowid)
    except Exception as exc:
        logger.error("Falha ao criar o lembrete '%s': %s", titulo, exc)
        return None

    from refatored import scheduler  # import tardio: o scheduler também nos importa

    payload: Dict[str, Any] = {"reminder_id": reminder_id}
    if with_memory:
        dica = _memory_hint(titulo)
        if dica:
            payload["note_hint"] = dica

    job_id = scheduler.add_job(
        kind="reminder",
        run_at=quando_utc,
        label=titulo,
        payload=payload,
        recurrence=recurrence,
        ref_id=reminder_id,
        misfire="run",
    )
    if job_id is None:
        logger.error(
            "Lembrete #%s criado sem job (scheduler indisponível); ele não vai tocar.", reminder_id
        )
        return reminder_id

    _update(reminder_id, job_id=job_id)
    logger.info(
        "Lembrete #%s ('%s') para %s (%s) [%s].",
        reminder_id,
        titulo,
        storage.to_local(quando_utc).strftime("%d/%m %H:%M"),
        recurrence or "uma vez",
        source,
    )
    return reminder_id


def _update(reminder_id: int, **campos: Any) -> bool:
    if not campos:
        return False
    colunas = ", ".join(f"{nome} = ?" for nome in campos)
    valores = list(campos.values()) + [storage.utc_now_iso(), int(reminder_id)]
    try:
        with storage.transaction() as conn:
            conn.execute(
                f"UPDATE reminders SET {colunas}, updated_at = ? WHERE id = ?",
                valores,
            )
        return True
    except Exception as exc:
        logger.error("Falha ao atualizar o lembrete %s: %s", reminder_id, exc)
        return False


def _set_status(reminder_id: int, status: str, **campos: Any) -> bool:
    return _update(reminder_id, status=status, **campos)


# ==========================================
# CONFIRMAÇÃO, ADIAMENTO E CANCELAMENTO
# ==========================================

def confirm(reminder_id: int) -> Optional[str]:
    """Marca o lembrete como resolvido e devolve a fala de retorno."""
    lembrete = get(reminder_id)
    if lembrete is None:
        return None

    if lembrete["status"] not in ACTIVE_STATUSES:
        return f"O lembrete de {lembrete['title']} já estava resolvido."

    _cancel_jobs(lembrete)
    _cancel_retries(int(reminder_id))
    if lembrete.get("recurrence_rule"):
        # Série recorrente não morre ao confirmar uma ocorrência: só a próxima toca.
        _reschedule_next(lembrete)
    else:
        _set_status(reminder_id, "done")
    return f"Que bom! Marquei {lembrete['title']} como resolvido."


def snooze(reminder_id: int, minutes: Optional[int] = None) -> Optional[str]:
    """Adia o lembrete e devolve "Combinado, te lembro às dez e vinte"."""
    lembrete = get(reminder_id)
    if lembrete is None:
        return None
    if lembrete["status"] not in ACTIVE_STATUSES:
        return f"O lembrete de {lembrete['title']} não está ativo."

    minutos = DEFAULT_SNOOZE_MINUTES if minutes is None else int(minutes)
    minutos = max(1, min(MAX_SNOOZE_MINUTES, minutos))
    novo = storage.now_local() + timedelta(minutes=minutos)

    _cancel_jobs(lembrete, keep_recurring=bool(lembrete.get("recurrence_rule")))
    _cancel_retries(int(reminder_id))
    _set_status(reminder_id, "snoozed", trigger_at_utc=storage.to_utc_iso(novo))

    from refatored import scheduler

    job_id = scheduler.add_job(
        kind="reminder",
        run_at=novo,
        label=lembrete["title"],
        payload={"reminder_id": int(reminder_id), "snoozed": True},
        ref_id=int(reminder_id),
        misfire="run",
        max_attempts=1,
    )
    _update(reminder_id, job_id=job_id)
    logger.info("Lembrete #%s adiado por %d min (para %s).", reminder_id, minutos, novo.strftime("%H:%M"))
    return f"Combinado, te lembro de {lembrete['title']} às {_hora_extenso(novo.hour, novo.minute)}."


def cancel(reminder_id: int) -> Optional[str]:
    lembrete = get(reminder_id)
    if lembrete is None:
        return None
    if lembrete["status"] not in ACTIVE_STATUSES:
        return f"O lembrete de {lembrete['title']} já não estava ativo."
    _cancel_jobs(lembrete)
    _cancel_retries(int(reminder_id))
    _set_status(reminder_id, "cancelled")
    logger.info("Lembrete #%s ('%s') cancelado.", reminder_id, lembrete["title"])
    return f"Pronto, cancelei o lembrete de {lembrete['title']}."


def _cancel_retries(reminder_id: int) -> int:
    """
    Cancela reavisos pendentes do lembrete.

    Sem isso, confirmar o lembrete deixava um job de reaviso na fila: ele não falaria
    (o handler checa o status), mas ocuparia a agenda e apareceria no `/status`.
    """
    from refatored import scheduler

    conn = None
    try:
        conn = storage.connect()
        linhas = conn.execute(
            "SELECT id FROM jobs WHERE kind='reminder_retry' AND ref_id=?"
            " AND status IN ('pending','running','snoozed')",
            (int(reminder_id),),
        ).fetchall()
    except Exception as exc:
        logger.debug("Falha ao procurar reavisos do lembrete %s: %s", reminder_id, exc)
        return 0
    finally:
        if conn is not None:
            conn.close()

    cancelados = sum(1 for linha in linhas if scheduler.cancel_job(int(linha["id"])))
    if cancelados:
        logger.debug("%d reaviso(s) cancelado(s) do lembrete #%s.", cancelados, reminder_id)
    return cancelados


def _cancel_jobs(lembrete: Dict[str, Any], keep_recurring: bool = False) -> None:
    from refatored import scheduler

    job_id = lembrete.get("job_id")
    if not job_id:
        return
    if keep_recurring and lembrete.get("recurrence_rule"):
        return  # a série continua; só esta ocorrência foi adiada
    scheduler.cancel_job(int(job_id))


def _ancora_da_serie(lembrete: Dict[str, Any]) -> datetime:
    """
    Horário de referência da série: o **original**, nunca o instante da confirmação.

    `series_anchor_utc` nasceu na migração 7; em séries antigas (coluna nula) a âncora
    é a ocorrência atualmente agendada — o melhor que existe sem inventar histórico.
    """
    bruto = lembrete.get("series_anchor_utc") or lembrete.get("trigger_at_utc")
    try:
        return storage.parse_iso_utc(bruto)
    except (TypeError, ValueError):
        return storage.now_local()


def _proxima_da_serie(lembrete: Dict[str, Any]) -> Optional[datetime]:
    """Próxima ocorrência da série, ancorada no horário original (não em 'agora')."""
    from refatored import scheduler

    return scheduler.next_occurrence_anchored(
        lembrete.get("recurrence_rule"),
        _ancora_da_serie(lembrete),
        now=storage.now_local(),
    )


def _reschedule_next(lembrete: Dict[str, Any]) -> None:
    """Reagenda a próxima ocorrência de uma série confirmada."""
    from refatored import scheduler

    proximo = _proxima_da_serie(lembrete)
    if proximo is None:
        _set_status(int(lembrete["id"]), "done")
        return
    job_id = scheduler.add_job(
        kind="reminder",
        run_at=proximo,
        label=lembrete["title"],
        payload={"reminder_id": int(lembrete["id"])},
        recurrence=lembrete.get("recurrence_rule"),
        ref_id=int(lembrete["id"]),
        misfire="run",
    )
    _update(
        int(lembrete["id"]),
        job_id=job_id,
        status="pending",
        retry_count=0,
        trigger_at_utc=storage.to_utc_iso(proximo),
    )


# ==========================================
# EXECUÇÃO (handlers do scheduler)
# ==========================================

def _parentese_nota(payload: Dict[str, Any]) -> str:
    nota = str(payload.get("note_hint") or "").strip()
    if not nota:
        return ""
    return f" Só lembrando que {nota.rstrip('.')}."


def _speech_on_due(lembrete: Dict[str, Any], payload: Dict[str, Any]) -> str:
    titulo = lembrete["title"]
    nota = _parentese_nota(payload)
    dono = str(lembrete.get("assignee_name") or "").strip()
    # Com destinatário, a casa também precisa saber de quem é: a voz sai no mesmo
    # alto-falante para todos.
    abertura = f"Oi, {dono}." if dono else "Oi,"
    if _starts_with_verb(titulo):
        corpo = f"tá na hora de {titulo}."
    else:
        corpo = f"lembrete: {titulo}."
    if dono:
        corpo = corpo[0].upper() + corpo[1:]
    return f"{abertura} {corpo}{nota} {'Já deu?' if _starts_with_verb(titulo) else 'Já resolveu?'}"


def _starts_with_verb(titulo: str) -> bool:
    primeira = normalize(titulo).split(" ")[0] if titulo else ""
    verbos = (
        "dar", "tomar", "buscar", "ligar", "pagar", "ir", "pegar", "comprar",
        "fazer", "levar", "regar", "colocar", "retirar", "trocar", "levar",
        "mandar", "enviar", "passar", "pegar", "acordar", "sair", "checar",
        "verificar", "responder", "avisar", "cancelar", "renovar",
    )
    return primeira in verbos


def _telegram_due_text(lembrete: Dict[str, Any], payload: Dict[str, Any]) -> str:
    quando = storage.to_local(lembrete["trigger_at_utc"]).strftime("%d/%m às %H:%M")
    dono = str(lembrete.get("assignee_name") or "").strip()
    cabecalho = (
        f"⏰ *Lembrete d{_assignee_article(lembrete)} {dono}* — {quando}"
        if dono
        else f"⏰ *Lembrete* — {quando}"
    )
    linhas = [cabecalho, lembrete["title"]]
    nota = str(payload.get("note_hint") or "").strip()
    if nota:
        linhas.append(f"_{nota}_")
    # Os botões vêm no próprio disparo (`_reminder_buttons` via `telegram_markup`):
    # antes eles só apareciam na escalada, ou seja, depois de dois reavisos ignorados.
    linhas.append("Toca em ✅ Já fiz, ou me responde aqui quando resolver.")
    return "\n".join(linhas)


def _reminder_buttons(reminder_id: int) -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Já fiz", "callback_data": f"rem:done:{reminder_id}"},
                {"text": f"⏰ {DEFAULT_SNOOZE_MINUTES} min", "callback_data": f"rem:snooze:{reminder_id}"},
            ]
        ]
    }


def _handler_reminder(contexto: Dict[str, Any]) -> bool:
    """Handler do job `kind='reminder'`: fala, pede confirmação e arma o reaviso."""
    from refatored.notifier import notify

    payload = contexto.get("payload") or {}
    reminder_id = int(payload.get("reminder_id") or contexto.get("ref_id") or 0)
    lembrete = get(reminder_id)
    if lembrete is None:
        logger.warning("Job #%s aponta para lembrete inexistente (%s).", contexto.get("id"), reminder_id)
        return True

    if lembrete["status"] in ("cancelled", "done") and not lembrete.get("recurrence_rule"):
        logger.info("Lembrete #%s já estava %s; nada a avisar.", reminder_id, lembrete["status"])
        return True

    atraso = float(contexto.get("late_minutes") or 0)
    if atraso > MAX_LATE_MINUTES:
        _handle_too_late(lembrete, atraso)
        return True

    # Adiado e ainda dentro do prazo: quem toca é o job do adiamento, não a série.
    if lembrete["status"] == "snoozed":
        quando = storage.parse_iso_utc(lembrete["trigger_at_utc"])
        if quando > storage.now_local() + timedelta(seconds=30):
            logger.debug("Lembrete #%s está adiado; ignorando a ocorrência da série.", reminder_id)
            return True

    fala = _speech_on_due(lembrete, payload)
    # Lembrete com dono não fala na casa: quem criou no próprio celular não quer o
    # assunto no alto-falante da sala. Vai só para o Telegram de quem deve receber.
    dono = _dono(lembrete)
    desfecho = notify(
        fala,
        telegram_text=_telegram_due_text(lembrete, payload),
        channel="telegram" if dono else "auto",
        priority="normal",
        source=f"reminder:{reminder_id}",
        telegram_markup=_reminder_buttons(reminder_id),
        telegram_chats=_destinos_telegram(lembrete),
    )
    logger.info("Lembrete #%s disparado (desfecho=%s).", reminder_id, desfecho)

    if lembrete["requires_confirmation"]:
        _set_status(
            reminder_id,
            "awaiting",
            retry_count=0,
            last_retry_at_utc=storage.utc_now_iso(),
        )
        _schedule_retry(lembrete, attempt=0)
        _open_voice_followup(reminder_id)
    else:
        _finish_without_confirmation(lembrete)

    return True


def _finish_without_confirmation(lembrete: Dict[str, Any]) -> None:
    """Sem confirmação: a ocorrência terminou aqui. Série continua, avulso fecha."""
    if lembrete.get("recurrence_rule"):
        proximo = _proxima_da_serie(lembrete)
        campos: Dict[str, Any] = {"status": "pending", "retry_count": 0}
        if proximo is not None:
            campos["trigger_at_utc"] = storage.to_utc_iso(proximo)
        _update(int(lembrete["id"]), **campos)
    else:
        _set_status(int(lembrete["id"]), "done")


def _handle_too_late(lembrete: Dict[str, Any], atraso: float) -> None:
    """
    Atraso grande: avisar agora seria susto, não cuidado.

    Um lembrete avulso perdido vira `missed` (fica registrado no banco); uma série
    apenas espera a próxima ocorrência, que o próprio scheduler já reagendou.
    """
    logger.warning(
        "Lembrete #%s ('%s') atrasado em %.0f min (limite %d); aviso suprimido.",
        lembrete["id"], lembrete["title"], atraso, MAX_LATE_MINUTES,
    )
    if not lembrete.get("recurrence_rule"):
        _set_status(int(lembrete["id"]), "missed", last_retry_at_utc=storage.utc_now_iso())


def _schedule_retry(lembrete: Dict[str, Any], attempt: int) -> None:
    """
    Agenda o reaviso de número `attempt`.

    `attempt == len(RETRY_INTERVALS)` é o job **terminal**: ele não reavisa, escala
    para o Telegram. Antes essa condição era recusada aqui e a escalada nunca
    acontecia — o lembrete ficava `awaiting` para sempre.
    """
    from refatored import scheduler

    if attempt > len(RETRY_INTERVALS):
        return
    minutos = RETRY_INTERVALS[min(attempt, len(RETRY_INTERVALS) - 1)]
    scheduler.add_job(
        kind="reminder_retry",
        run_at=storage.now_local() + timedelta(minutes=minutos),
        label=f"reaviso: {lembrete['title']}",
        payload={"reminder_id": int(lembrete["id"]), "attempt": attempt},
        ref_id=int(lembrete["id"]),
        max_attempts=1,
    )


def _handler_reminder_retry(contexto: Dict[str, Any]) -> bool:
    """Reaviso após N minutos sem resposta; no fim da fila, escala para o Telegram."""
    from refatored.notifier import notify

    payload = contexto.get("payload") or {}
    reminder_id = int(payload.get("reminder_id") or 0)
    attempt = int(payload.get("attempt") or 0)
    lembrete = get(reminder_id)
    if lembrete is None:
        return True
    if lembrete["status"] != "awaiting":
        logger.debug("Lembrete #%s saiu de 'awaiting'; reaviso %d descartado.", reminder_id, attempt)
        return True
    if not lembrete["requires_confirmation"]:
        return True

    if attempt >= len(RETRY_INTERVALS):
        _escalate(lembrete)
        return True

    fala = f"Oi, voltando no lembrete: {lembrete['title']}. Já deu?"
    desfecho = notify(
        fala,
        telegram_text=f"🔔 Ainda esperando: *{lembrete['title']}*. Já deu?",
        channel="telegram" if _dono(lembrete) else "auto",
        priority="normal",
        source=f"reminder-retry:{reminder_id}",
        telegram_chats=_destinos_telegram(lembrete),
    )
    logger.info("Reaviso %d do lembrete #%s (desfecho=%s).", attempt, reminder_id, desfecho)
    _update(
        reminder_id,
        retry_count=attempt,
        last_retry_at_utc=storage.utc_now_iso(),
    )
    _schedule_retry(lembrete, attempt + 1)
    if attempt == 0:
        _open_voice_followup(reminder_id)
    return True


def _escalate(lembrete: Dict[str, Any]) -> None:
    """
    Último recurso: avisa quem está fora de casa.

    Com Telegram configurado, a escalada é **só** por lá (a casa já ouviu duas
    vezes; insistir na voz vira perseguição). Sem Telegram, fala como prioridade
    crítica, que atravessa o Modo Noturno.
    """
    from refatored.notifier import notify
    from refatored import telegram_bot

    reminder_id = int(lembrete["id"])
    dono_chat = _assignee_chat(lembrete) or _dono(lembrete)
    destinos = [dono_chat] if dono_chat else sorted(telegram_bot.ALLOWED_CHAT_IDS)
    enviado = False
    if lembrete["notify_telegram_on_miss"] and telegram_bot.TELEGRAM_ENABLED and destinos:
        dono_nome = str(lembrete.get("assignee_name") or "").strip()
        titulo = f"{lembrete['title']}{_assignee_label(lembrete)}" if dono_nome else lembrete["title"]
        texto = f"⚠️ *Sem confirmação*\n{titulo}\nAvisa aqui quando resolver."
        enviado = any(
            telegram_bot.send_message(chat, texto, reply_markup=_reminder_buttons(reminder_id))
            for chat in destinos
        )

    if not enviado:
        notify(
            f"Oi, ainda não tive resposta sobre o lembrete: {lembrete['title']}. "
            "Se já resolveu, me avisa.",
            channel="voice",
            priority="critical",
            source=f"reminder-escalate:{reminder_id}",
        )

    _cancel_retries(reminder_id)
    _set_status(reminder_id, "missed", last_retry_at_utc=storage.utc_now_iso())
    logger.warning(
        "Lembrete #%s ('%s') escalado após %d reaviso(s).",
        reminder_id, lembrete["title"], len(RETRY_INTERVALS),
    )


# ==========================================
# ESCUTA CONTÍNUA APÓS O AVISO
# ==========================================

def _open_voice_followup(reminder_id: int) -> None:
    """
    Abre o microfone por alguns segundos para ouvir o "já dei" sem palavra de ativação.

    Roda em thread daemon e só entra se o `TURN_LOCK` estiver livre — a mesma regra do
    turno móvel. Se o `REMINDERS_VOICE_FOLLOWUP=0`, o usuário confirma dizendo
    "Aurora, já dei".
    """
    global _listen_thread

    if not VOICE_FOLLOWUP:
        return
    if _listen_thread is not None and _listen_thread.is_alive():
        logger.debug("Escuta de confirmação já em andamento; ignorando pedido novo.")
        return

    def _run() -> None:
        try:
            from refatored.domus_bridge import TURN_LOCK
            from refatored.speech_input import speech_input

            if not getattr(speech_input, "_initialized", False):
                return  # modo CLI ou voz desligada: não há microfone para abrir
            if not TURN_LOCK.acquire(blocking=False):
                logger.debug("TURN_LOCK ocupado; confirmação fica por voz com palavra de ativação.")
                return
            try:
                from refatored.speech_output import play_confirmation

                play_confirmation(blocking=True)
                resposta = speech_input.escutar_comando(timeout=LISTEN_SECONDS)
                if not resposta:
                    return
                from refatored.intent_router import intent_router

                intent_router.processar_mensagem(resposta, is_followup=True)
            finally:
                TURN_LOCK.release()
        except Exception:
            logger.debug("Falha na escuta de confirmação do lembrete.", exc_info=True)

    _listen_thread = threading.Thread(
        target=_run, name="aurora-reminder-listen", daemon=True
    )
    _listen_thread.start()


# ==========================================
# FORMATAÇÃO FALADA
# ==========================================

def _hora_extenso(hora: int, minuto: int) -> str:
    """'oito da manhã', 'três e meia da tarde', 'meio-dia'."""
    if hora == 12 and minuto == 0:
        return "meio-dia"
    if hora == 0 and minuto == 0:
        return "meia-noite"

    if 0 <= hora < 5:
        periodo = "da madrugada"
    elif 5 <= hora < 12:
        periodo = "da manhã"
    elif 12 <= hora < 18:
        periodo = "da tarde"
    else:
        periodo = "da noite"

    h12 = hora % 12 or 12
    palavra = "uma" if h12 == 1 else ("duas" if h12 == 2 else number_to_words_ptbr(h12))

    if minuto == 0:
        return f"{palavra} {periodo}"
    if minuto == 30:
        return f"{palavra} e meia {periodo}"
    return f"{palavra} e {number_to_words_ptbr(minuto)} {periodo}"


def _quando_extenso(quando: datetime, agora: Optional[datetime] = None) -> str:
    """'hoje às três da tarde', 'amanhã às oito da manhã', 'na quinta-feira às dez'."""
    base = (agora or storage.now_local()).astimezone(storage.LOCAL_TZ)
    local = quando.astimezone(storage.LOCAL_TZ)
    hora = _hora_extenso(local.hour, local.minute)
    delta = (local.date() - base.date()).days

    # "às meio-dia" não existe em português; o artigo muda a preposição.
    conector = "à" if hora == "meia-noite" else ("ao" if hora == "meio-dia" else "às")
    if delta == 0:
        return f"hoje {conector} {hora}"
    if delta == 1:
        return f"amanhã {conector} {hora}"
    if delta == 2:
        return f"depois de amanhã {conector} {hora}"
    if 3 <= delta <= 6:
        return f"{_WEEKDAY_LONG[local.isoweekday()]} {conector} {hora}"
    dia = number_to_words_ptbr(local.day) if local.day <= 59 else str(local.day)
    return f"no dia {dia} de {_MONTHS[local.month - 1]} {conector} {hora}"


def _juntar(itens: List[str]) -> str:
    if not itens:
        return ""
    if len(itens) == 1:
        return itens[0]
    return ", ".join(itens[:-1]) + " e " + itens[-1]


def quando_extenso(quando: datetime, agora: Optional[datetime] = None) -> str:
    """Versão pública de `_quando_extenso` para o briefing e as rotinas (F3.1)."""
    return _quando_extenso(quando, agora)


def speak_confirmation(pedido: Dict[str, Any], agora: Optional[datetime] = None) -> str:
    """Fala de criação: hora por extenso e o que vai repetir, sem markdown."""
    quando = _quando_extenso(pedido["when"], agora)
    titulo = pedido["title"]
    membro = pedido.get("assignee") or {}
    if membro.get("name"):
        artigo = "a" if str(membro.get("article")) == "a" else "o"
        frase = f"Combinado! Vou lembrar {artigo} {membro['name']} de {titulo} {quando}."
        if membro.get("telegram_chat_id"):
            frase += f" Aviso aqui em casa e mando no Telegram d{artigo} {membro['name']}."
        else:
            frase += (
                f" {membro['name']} não tem Telegram cadastrado, então o aviso é aqui em casa."
            )
    else:
        frase = f"Combinado! Vou te lembrar de {titulo} {quando}."
    if pedido.get("implicit_clock"):
        frase += " Como você não disse a hora, deixei de manhã."
    if pedido.get("recurrence") == "daily":
        frase += " E todo dia nesse mesmo horário."
    elif str(pedido.get("recurrence") or "").startswith("weekly:"):
        frase += " E nos mesmos dias da semana."
    return frase


def speak_list(lembretes: Optional[List[Dict[str, Any]]] = None,
               owner: Any = None) -> str:
    """Lista até MAX_SPOKEN lembretes ativos, com hora por extenso."""
    itens = active(owner=owner) if lembretes is None else lembretes
    if not itens:
        return "Você não tem nenhum lembrete ativo agora."

    agora = storage.now_local()
    mostrados = itens[:MAX_SPOKEN]
    descricoes = []
    for lembrete in mostrados:
        try:
            quando = _quando_extenso(storage.to_local(lembrete["trigger_at_utc"]), agora)
        except ValueError:
            quando = "num horário que eu não consegui ler"
        descricoes.append(f"{lembrete['title']}{_assignee_label(lembrete)}, {quando}")

    if len(itens) == 1:
        return f"Você tem um lembrete: {descricoes[0]}."
    if len(itens) > len(mostrados):
        restantes = len(itens) - len(mostrados)
        return (
            f"Você tem {number_to_words_ptbr(len(itens)) if len(itens) <= 59 else len(itens)} "
            f"lembretes. Os próximos são: {_juntar(descricoes)}. "
            f"E tem mais {restantes}."
        )
    return (
        f"Você tem {number_to_words_ptbr(len(itens)) if len(itens) <= 59 else len(itens)} "
        f"lembretes: {_juntar(descricoes)}."
    )


def format_for_telegram(owner: Any = None) -> str:
    itens = active(owner=owner)
    if not itens:
        return "⏰ Nenhum lembrete ativo."
    linhas = [f"⏰ *Lembretes* ({len(itens)})"]
    for lembrete in itens[:20]:
        quando = storage.to_local(lembrete["trigger_at_utc"]).strftime("%d/%m %H:%M")
        marca = "⏳" if lembrete["status"] == "awaiting" else "•"
        repeticao = " 🔁" if lembrete.get("recurrence_rule") else ""
        linhas.append(
            f"{marca} `#{lembrete['id']}` {quando} — {lembrete['title']}"
            f"{_assignee_label(lembrete)}{repeticao}"
        )
    linhas.append("")
    linhas.append("/lembrete feito 3 · /lembrete adiar 3 15 · /lembrete apagar 3")
    return "\n".join(linhas)


# ==========================================
# COMANDOS DE VOZ (fast-path determinístico)
# ==========================================

_RE_AFFIRM = re.compile(
    r"^(?:j[áa](?:\s+(?:dei|fiz|tomei|usei|resolvi|terminei|pronto|ok|beleza))?"
    r"|sim(?:\s+j[áa])?|ok|okay|beleza|feito|pronto|tomei|dei|fiz|resolvi|terminei"
    r"|j[áa]\s+resolvi|pode\s+cancelar|pode\s+marcar)\b",
    re.IGNORECASE,
)

_RE_DENY = re.compile(
    r"^(?:ainda\s+n[ãa]o|n[ãa]o(?:\s+(?:ainda|dei|fiz|tomei))?|falta|esqueci|"
    r"calma|pera[íi]|espera|depois)\b",
    re.IGNORECASE,
)

_RE_SNOOZE_REPLY = re.compile(
    # "me lembra em 10 minutos" · "adia meia hora" · "daqui a um quarto de hora"
    r"\b(?:me\s+lembra|me\s+lembre|lembra|adi(?:a|ar|e)|empurra(?:r)?|deixa(?:r)?)\b"
    r"[^?]*?\b(?:em|daqui\s+a|por|mais)?\s*"
    r"(?P<n>\d{1,3}|uma|duas|meia|quinze|trinta)\s*"
    r"(?P<u>minutos?|min|horas?|h)\b"
    r"|\bdaqui\s+a\s+(?P<n2>\d{1,3}|meia|quinze|trinta)\s*(?P<u2>minutos?|min|horas?|h)\b",
    re.IGNORECASE,
)

_RE_CANCEL_ALL = re.compile(
    r"\b(?:cancela(?:r)?|apaga(?:r)?|remove(?:r)?|desativa(?:r)?|zera(?:r)?)\s+"
    r"(?:todos\s+os\s+|tudo\s+os\s+)?(?:meus\s+)?lembretes\b",
    re.IGNORECASE,
)

_RE_CANCEL_ONE = re.compile(
    r"\b(?:cancela(?:r)?|esquece(?:r)?|apaga(?:r)?|remove(?:r)?|desativa(?:r)?)\s+"
    r"(?:o\s+|a\s+|os\s+|as\s+|meu\s+|minha\s+)?"
    r"(?:(?P<ordinal>primeiro|primeira|segundo|segunda|terceiro|terceira|quarto|quarta|"
    r"quinto|quinta|ultimo|\u00faltimo|ultima|\u00faltima)\s+)?lembrete\s+"
    r"(?:de\s+|do\s+|da\s+|sobre\s+|que\s+)?(?P<alvo>.+?)\s*[.!?]*$",
    re.IGNORECASE,
)

# "cancela o segundo lembrete" (ordinal antes da palavra, sem alvo depois).
_RE_CANCEL_ORDINAL = re.compile(
    r"\b(?:cancela(?:r)?|apaga(?:r)?|remove(?:r)?|esquece(?:r)?)\s+"
    r"(?:o\s+|a\s+)?(?P<ordinal>primeiro|primeira|segundo|segunda|terceiro|terceira|"
    r"quarto|quarta|quinto|quinta|ultimo|\u00faltimo|ultima|\u00faltima)\s+lembrete\b",
    re.IGNORECASE,
)

_RE_LIST = re.compile(
    r"\b(?:quais\s+(?:s[ãa]o\s+)?(?:os\s+|meus\s+)?lembretes|"
    r"meus\s+lembretes|tenho\s+algum\s+lembrete|"
    r"o\s+que\s+eu\s+tenho\s+(?:pra|para|de)\s+(?:hoje|amanh[ãa]|essa\s+semana)|"
    r"minha\s+agenda|o\s+que\s+tem\s+na\s+(?:minha\s+)?agenda|"
    r"lembretes\s+(?:de\s+hoje|de\s+amanh[ãa]|do\s+dia))\b",
    re.IGNORECASE,
)

_RE_LIST_TODAY = re.compile(r"\b(?:hoje|agora)\b", re.IGNORECASE)
_RE_LIST_TOMORROW = re.compile(r"\bamanh[ãa]\b", re.IGNORECASE)


def _parse_snooze_minutes(texto: str) -> Optional[int]:
    match = _RE_SNOOZE_REPLY.search(texto or "")
    if not match:
        return None
    bruto = (match.group("n") or match.group("n2") or "").strip().lower()
    unidade = normalize(match.group("u") or match.group("u2") or "")
    if not bruto:
        return None
    if bruto.isdigit():
        quantidade = int(bruto)
    else:
        quantidade = _HOUR_WORDS.get(normalize(bruto)) or _MINUTE_WORDS.get(normalize(bruto)) or 0
    if quantidade <= 0:
        return None
    minutos = quantidade * 60 if unidade.startswith("h") else quantidade
    return max(1, min(MAX_SNOOZE_MINUTES, minutos))


def _short_reply(texto: str, max_words: int = 6) -> bool:
    return len(re.findall(r"\w+", texto or "")) <= max_words


def _handle_awaiting_reply(texto: str) -> Optional[str]:
    """
    Trata o "já dei" / "ainda não" / "me lembra em quinze minutos" do lembrete pendente.

    Só age quando existe um lembrete `awaiting` recente **e** a frase é curta: um "sim"
    solto no meio de uma conversa não pode mexer no banco.
    """
    lembrete = awaiting()
    if lembrete is None:
        return None

    minutos = _parse_snooze_minutes(texto)
    if minutos is not None and _short_reply(texto, max_words=10):
        return snooze(int(lembrete["id"]), minutos)

    if not _short_reply(texto):
        return None

    if _RE_AFFIRM.search(texto):
        return confirm(int(lembrete["id"]))

    if _RE_DENY.search(texto):
        _cancel_retries(int(lembrete["id"]))  # evita dois reavisos empilhados
        _schedule_retry(lembrete, attempt=0)
        _update(
            int(lembrete["id"]),
            last_retry_at_utc=storage.utc_now_iso(),
            retry_count=int(lembrete.get("retry_count") or 0),
        )
        return (
            f"Sem problema. Vou voltar a te lembrar de {lembrete['title']} "
            f"daqui a {RETRY_INTERVALS[0]} minutos."
        )

    return None


def parse_reminders_local(mensagem: str) -> Union[str, SpokenError, None]:
    """
    Comandos de lembrete no fast-path local.

    Ordem interna importa: confirmação → cancelamento → listagem → criação. Um "já
    dei" precisa ser resolvido antes que qualquer regex de criação olhe a frase.
    """
    if not mensagem:
        return None
    texto = mensagem.strip()
    if not texto:
        return None

    # Escopo do que pode ser visto/cancelado: o chat do turno, ou a casa quando o
    # turno veio da voz (None = só itens sem dono).
    escopo = _dono_do_turno()

    resposta = _handle_awaiting_reply(texto)
    if resposta:
        return resposta

    if _RE_CANCEL_ALL.search(texto):
        ativos = active(owner=escopo)
        if not ativos:
            return "Não tem nenhum lembrete ativo pra cancelar."
        cancelados = sum(1 for lembrete in ativos if cancel(int(lembrete["id"])))
        if cancelados == 1:
            return "Pronto, cancelei o seu lembrete."
        return f"Pronto, cancelei os {cancelados} lembretes ativos."

    match_ordinal = _RE_CANCEL_ORDINAL.search(texto)
    if match_ordinal:
        posicao = _ORDINAIS.get(normalize(match_ordinal.group("ordinal")))
        escolhido = by_position(posicao, owner=escopo) if posicao else None
        if escolhido is not None:
            return cancel(int(escolhido["id"]))
        return SpokenError(
            f"Não tenho um lembrete ativo nessa posição. Tenho {len(active(owner=escopo))} ativo(s);"
            " diga o assunto ou 'primeiro'."
        )

    match_cancel = _RE_CANCEL_ONE.search(texto)
    if match_cancel:
        alvo = match_cancel.group("alvo")
        alvo_norm = normalize(alvo)
        ordinal = match_cancel.groupdict().get("ordinal")
        if re.match(r"^(?:todos?|tudo)$", alvo_norm):
            return parse_reminders_local("cancela todos os lembretes")

        # Posição na lista ("cancela o primeiro", "cancela o lembrete 2").
        posicao = _ORDINAIS.get(normalize(ordinal)) if ordinal else None
        if posicao is None:
            posicao = _ORDINAIS.get(alvo_norm)
        if posicao is None and alvo_norm.isdigit():
            posicao = int(alvo_norm)
        if posicao is not None:
            por_posicao = by_position(posicao, owner=escopo) if posicao != 0 else None
            if por_posicao is not None:
                return cancel(int(por_posicao["id"]))
            if alvo_norm.isdigit():
                direto = get(int(alvo_norm))  # número pode ser o id, não a posição
                if direto is not None and direto.get("status") in ("pending", "awaiting", "snoozed"):
                    return cancel(int(direto["id"]))
            return SpokenError(
                f"Não tenho um lembrete ativo nessa posição. Tenho {len(active(owner=escopo))} ativo(s);"
                " diga o assunto ou 'primeiro'."
            )

        lembrete = by_title(alvo, owner=escopo)
        if lembrete is None:
            finalizado = recently_finished(alvo, owner=escopo)
            if finalizado is not None:
                return _frase_do_estado(finalizado)
            return f"Não achei nenhum lembrete de {alvo}."
        return cancel(int(lembrete["id"]))

    if _RE_LIST.search(texto):
        if _RE_LIST_TODAY.search(texto):
            return _speak_day(0, owner=escopo)
        if _RE_LIST_TOMORROW.search(texto):
            return _speak_day(1, owner=escopo)
        return speak_list(owner=escopo)

    pedido = parse_reminder_request(texto)
    if pedido is None:
        return None
    if isinstance(pedido, SpokenError):
        return pedido

    reminder_id = create(
        pedido["title"],
        pedido["when"],
        pedido["recurrence"],
        assignee=pedido.get("assignee"),
    )
    if reminder_id is None:
        return SpokenError(
            "Não consegui guardar esse lembrete agora. Tenta de novo daqui a pouco."
        )
    return speak_confirmation(pedido)


def spoken_agenda(delta_dias: int = 0, limit: Optional[int] = None,
                  owner: Any = None) -> Optional[str]:
    """
    Frase curta com os lembretes de um dia — None quando não há nenhum.

    Pública porque o briefing das rotinas (F3.1) precisa exatamente disso e não deve
    reimplementar a formatação por extenso nem o filtro de fuso.
    """
    base = storage.now_local().date() + timedelta(days=delta_dias)
    do_dia = [
        lembrete
        for lembrete in active(owner=owner)
        if storage.to_local(lembrete["trigger_at_utc"]).date() == base
    ]
    if not do_dia:
        return None

    rotulo = "hoje" if delta_dias == 0 else ("amanhã" if delta_dias == 1 else "nesse dia")
    mostrados = do_dia[: limit or MAX_SPOKEN]
    descricoes = []
    for lembrete in mostrados:
        local = storage.to_local(lembrete["trigger_at_utc"])
        descricoes.append(
            f"{lembrete['title']}{_assignee_label(lembrete)}"
            f" às {_hora_extenso(local.hour, local.minute)}"
        )

    if len(do_dia) == 1:
        return f"Você tem um lembrete {rotulo}: {descricoes[0]}."
    contagem = number_to_words_ptbr(len(do_dia)) if len(do_dia) <= 59 else str(len(do_dia))
    return f"Você tem {contagem} lembretes {rotulo}: {_juntar(descricoes)}."


def _speak_day(delta_dias: int, owner: Any = None) -> str:
    """'O que eu tenho pra hoje' → só o que cai naquele dia."""
    frase = spoken_agenda(delta_dias, owner=owner)
    if frase:
        return frase
    return f"Você não tem nenhum lembrete pra {'hoje' if delta_dias == 0 else 'amanhã'}."


# ==========================================
# TELEGRAM
# ==========================================

def handle_callback(chat_id: str, data: str, _contexto: Dict[str, Any]) -> Optional[str]:
    """
    Botões inline: `rem:done:<id>` e `rem:snooze:<id>[:<min>]`.

    Devolve None para prefixo desconhecido — quem chamou decide o que fazer. A
    allowlist do chat já foi validada pelo `telegram_bot` antes daqui.
    """
    partes = str(data or "").split(":")
    if len(partes) < 3 or partes[0] != "rem":
        return None
    acao, bruto = partes[1], partes[2]
    try:
        reminder_id = int(bruto)
    except (TypeError, ValueError):
        return None

    # Botão de lembrete de outra pessoa: o botão abre para todos os chats autorizados
    # (a escalada manda para o dono, mas a mensagem original pode ter ido para a casa).
    lembrete = get(reminder_id)
    if lembrete and not _pode_confirmar(chat_id, lembrete):
        return (
            "Esse lembrete é de outra pessoa; quem conclui é o chat dela."
        )

    if acao == "done":
        return confirm(reminder_id)
    if acao == "snooze":
        minutos = None
        if len(partes) > 3 and partes[3].isdigit():
            minutos = int(partes[3])
        return snooze(reminder_id, minutos)
    return None


def confirm_from_text(chat_id: str, texto: str) -> Optional[str]:
    """
    Passo do roteador de texto livre: "já tomei" / "ainda não" / "15 min" no chat.

    Antes desta função, responder ao lembrete no Telegram não fazia nada — a
    confirmação por frase só existia no caminho de voz. O botão ✅ resolve, mas
    ninguém deveria precisar descobrir isso.
    """
    pendente = awaiting()
    if pendente is None:
        return None
    # Quem confirma: o destinatário (quem tinha que fazer) ou o dono (quem criou).
    # Um "já fiz" solto de outro chat não pode mexer no lembrete dos outros.
    if not (_pode_confirmar(chat_id, pendente)):
        logger.debug("Resposta ignorada: lembrete #%s é de outro chat.", pendente["id"])
        return None
    return _handle_awaiting_reply(texto)


def _cmd_lembrete(chat_id: str, argumentos: str, _contexto: Dict[str, Any]) -> str:
    """
    `/lembretes` (lista) · `/lembrete feito 3` · `/lembrete adiar 3 15` ·
    `/lembrete apagar 3` · `/lembrete amanhã às 15 dentista` (cria)
    """
    texto = (argumentos or "").strip()
    escopo = str(chat_id or "").strip()
    if not texto:
        return format_for_telegram(owner=escopo)

    partes = texto.split(None, 2)
    primeiro = normalize(partes[0])
    resto = texto.split(None, 1)[1] if len(partes) > 1 else ""

    if primeiro in ("feito", "ok", "resolve", "resolvido", "done"):
        alvo = _resolve_target(resto, owner=escopo)
        if alvo is None:
            return "Não achei esse lembrete. Manda /lembretes pra ver os ids."
        return confirm(int(alvo["id"])) or "Não achei esse lembrete."

    if primeiro in ("adiar", "adia", "depois", "snooze"):
        partes_adiar = resto.split(None, 1)
        alvo = _resolve_target(partes_adiar[0] if partes_adiar else "", owner=escopo)
        if alvo is None:
            return "Não achei esse lembrete. Manda /lembretes pra ver os ids."
        minutos = None
        if len(partes_adiar) > 1 and partes_adiar[1].strip().isdigit():
            minutos = int(partes_adiar[1].strip())
        return snooze(int(alvo["id"]), minutos) or "Não consegui adiar."

    if primeiro in ("apagar", "apaga", "cancelar", "cancela", "remover", "remove"):
        alvo = _resolve_target(resto, owner=escopo)
        if alvo is None:
            return "Não achei esse lembrete. Manda /lembretes pra ver os ids."
        return cancel(int(alvo["id"])) or "Não consegui cancelar."

    if primeiro in ("add", "criar", "cria", "novo", "novo:"):
        texto = resto

    pedido = parse_reminder_request(texto, require_trigger=False)
    if pedido is None:
        return (
            "Não entendi o horário. Tenta assim: /lembrete amanhã às 15 dentista\n"
            "Ou pra ver os ativos: /lembretes"
        )
    if isinstance(pedido, SpokenError):
        return str(pedido)

    if create(
        pedido["title"],
        pedido["when"],
        pedido["recurrence"],
        source=f"telegram:{chat_id}",
        assignee=pedido.get("assignee") or _remetente_como_assignee(chat_id),
        owner_chat_id=escopo,
    ) is None:
        return "Não consegui guardar esse lembrete agora."

    quando = storage.to_local(pedido["when"]).strftime("%d/%m às %H:%M")
    repeticao = " 🔁" if pedido["recurrence"] else ""
    return f"✅ Lembrete criado para {quando}{repeticao}: {pedido['title']}"


def _resolve_target(texto: str, owner: Any = None) -> Optional[Dict[str, Any]]:
    """
    Aceita id (`3`) ou assunto (`remédio`) como alvo de um comando do Telegram.

    Id de lembrete de outra pessoa **não** é devolvido: o comando responde "não achei",
    que é melhor do que confirmar que o id existe.
    """
    limpo = (texto or "").strip()
    if not limpo:
        return None
    if limpo.isdigit():
        direto = get(int(limpo))
        if direto is not None:
            if _visivel_para(direto, owner):
                return direto
            return None
        return by_position(int(limpo), owner=owner)
    posicao = _ORDINAIS.get(normalize(limpo))
    if posicao is not None:
        return by_position(posicao, owner=owner)
    return by_title(limpo, owner=owner)


def _remetente_como_assignee(chat_id: Any) -> Optional[Dict[str, Any]]:
    """
    Quem escreve no próprio chat é o destinatário do lembrete, mesmo sem dizer o nome.

    Faz "/lembrete amanhã às 8 tomar remédio" enviado pela Ana virar lembrete da Ana.
    """
    try:
        from refatored import identity

        pessoa = identity.person_for_chat(chat_id)
    except Exception:  # pragma: no cover
        return None
    return pessoa if pessoa and pessoa.get("slug") else None


def _visivel_para(lembrete: Dict[str, Any], owner: Any) -> bool:
    """Item sem dono é de todos; com dono, só o dono (ou o pedido da casa) vê."""
    dono = _dono(lembrete)
    if not dono:
        return True
    alvo = str(owner or "").strip()
    return bool(alvo) and alvo == dono


def register_telegram_commands() -> None:
    """Registra `/lembretes`, `/lembrete` e os botões inline (idempotente)."""
    try:
        from refatored import telegram_bot, telegram_router

        telegram_bot.register_command("lembretes", _cmd_lembrete)
        telegram_bot.register_command("lembrete", _cmd_lembrete)
        telegram_bot.register_action_handler("rem", handle_callback)

        # Primeiro na fila: uma resposta curta a um lembrete pendente ("já tomei")
        # não pode ser interpretada como pedido novo de lembrete.
        telegram_router.register_step("lembrete-confirmacao", confirm_from_text)
        logger.debug("Comandos /lembrete(s) e botões registrados no Telegram.")
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar os comandos de lembrete: %s", exc)


# ==========================================
# CICLO DE VIDA
# ==========================================

def register_handlers() -> None:
    """Liga os `kind` de job deste módulo ao scheduler (idempotente)."""
    try:
        from refatored import scheduler

        scheduler.register_handler("reminder", _handler_reminder)
        scheduler.register_handler("reminder_retry", _handler_reminder_retry)
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar os handlers de lembrete: %s", exc)


def start() -> bool:
    """Prepara banco, handlers do scheduler e canais. Chamado no boot do app."""
    if not storage.ensure_schema():
        logger.error("Lembretes indisponíveis: banco de estado não subiu.")
        return False
    register_handlers()
    register_telegram_commands()

    pendentes = all_active()
    if pendentes:
        proximo = pendentes[0]
        logger.info(
            "%d lembrete(s) ativo(s); próximo: '%s' em %s.",
            len(pendentes),
            proximo["title"],
            storage.to_local(proximo["trigger_at_utc"]).strftime("%d/%m %H:%M"),
        )
    return True


register_handlers()


# ==========================================
# DIAGNÓSTICO E CLI
# ==========================================

def _selftest() -> int:
    ensure_reminders()
    itens = all_active()
    print(f"lembretes ativos: {len(itens)}")
    for lembrete in itens:
        quando = storage.to_local(lembrete["trigger_at_utc"]).strftime("%d/%m %H:%M")
        repeticao = f" [{lembrete['recurrence_rule']}]" if lembrete.get("recurrence_rule") else ""
        print(
            f"  #{lembrete['id']:<4} {quando}  {lembrete['status']:<9} "
            f"{lembrete['title']}{repeticao}"
        )
    print(f"reavisos: {RETRY_INTERVALS} min · janela de confirmação: {AWAIT_WINDOW_MINUTES} min")
    print("selftest ok")
    return 0


def _cli(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="reminders", description="Lembretes persistentes")
    parser.add_argument("--selftest", action="store_true", help="mostra os lembretes ativos")
    parser.add_argument("--parse", metavar="FRASE", help="só interpreta a frase (não grava)")
    parser.add_argument("--add", metavar="FRASE", help="cria um lembrete a partir da frase")
    parser.add_argument("--cancel", type=int, metavar="ID", help="cancela um lembrete")
    args = parser.parse_args(argv)

    if args.parse or args.add:
        frase = args.parse or args.add
        pedido = parse_reminder_request(frase, require_trigger=False)
        if pedido is None:
            print("não reconheci um horário nessa frase")
            return 1
        if isinstance(pedido, SpokenError):
            print(f"erro: {pedido}")
            return 1
        print(f"título: {pedido['title']}")
        print(f"quando: {_quando_extenso(pedido['when'])}")
        print(f"repetição: {pedido['recurrence'] or 'uma vez'}")
        if args.add:
            reminder_id = create(
                pedido["title"],
                pedido["when"],
                pedido["recurrence"],
                source="cli",
                assignee=pedido.get("assignee"),
            )
            print(f"criado: #{reminder_id}" if reminder_id else "falha ao criar")
        return 0

    if args.cancel:
        print(cancel(args.cancel) or "lembrete não encontrado")
        return 0

    return _selftest()


if __name__ == "__main__":
    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    raise SystemExit(_cli())
