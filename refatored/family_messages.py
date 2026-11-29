"""
Recados e anúncios familiares (#6) — voz, SQLite e Telegram.

Duas coisas diferentes vivem aqui, e a diferença é o coração do módulo:

  - **recado**: assíncrono e endereçado. "Deixa um recado pro João: a chave do carro
    está no gancho." Fica guardado até o João pedir ("tem recado pra mim?") ou até a
    detecção de presença avisar que ele chegou. Não é falado na hora — seria o mesmo
    que gritar, que é justamente o que a feature quer substituir.
  - **anúncio**: imediato e para todos. "Anuncia que o jantar está pronto." Toca um
    earcon e fala na hora, com destaque.

Identidade: **não há biometria de voz** (decisão da especificação). Quem fala é o que
estiver em `FAMILY_SELF` (o morador daquele aparelho) ou "alguém". É por isso que o
"tem recado pra mim?" sem `FAMILY_SELF` entrega *todos* os pendentes, dizendo de quem
é cada um, em vez de fingir que sabe quem está ali.

Destinatários: `config/family.json` mapeia apelidos → nome, `telegram_chat_id` e
`person_entity` do Home Assistant. JSON puro (stdlib) de propósito: é o único formato
de configuração do projeto que não exige dependência nova.

Segurança: o envio de Telegram usa `telegram_bot.send_message`, que **recusa** chat
fora de `TELEGRAM_ALLOWED_CHAT_IDS`. Um recado para alguém não autorizado continua
guardado localmente e o log registra o motivo — nunca há bypass da allowlist.
"""

import json
import logging
import os
import re
import threading
import unicodedata
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from refatored import storage
from refatored.command_result import SpokenError
from refatored.local_intents import number_to_words_ptbr

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
FAMILY_FILE = Path(
    (os.getenv("FAMILY_FILE") or "").strip()
    or (_PROJECT_ROOT / "config" / "family.json")
)

# Quem está falando neste aparelho (sem biometria). Vazio = "alguém".
SELF = (os.getenv("FAMILY_SELF") or "").strip()

# Encaminhar automaticamente para o Telegram de quem tem chat mapeado.
# Padrão desligado: recado é para ser ouvido em casa, não para apitar no celular.
FORWARD_DEFAULT = (os.getenv("FAMILY_FORWARD_TO_TELEGRAM", "0") or "0").lower() in (
    "1", "true", "yes", "on",
)

MAX_CONTENT_CHARS = max(10, int(os.getenv("FAMILY_MAX_CONTENT_CHARS", "500")))
MAX_SPOKEN = max(1, int(os.getenv("FAMILY_MAX_SPOKEN", "5")))
MAX_PENDING = max(1, int(os.getenv("FAMILY_MAX_PENDING_PER_PERSON", "20")))
RETENTION_DAYS = max(1, int(os.getenv("FAMILY_RETENTION_DAYS", "30")))
ANNOUNCE_EARCON = (os.getenv("FAMILY_ANNOUNCE_EARCON", "notify") or "notify").strip()

DEFAULT_SENDER = "alguém"

_cache_lock = threading.RLock()
_cache: Dict[str, Any] = {"stamp": None, "members": {}}


# ==========================================
# NORMALIZAÇÃO
# ==========================================

def _strip_accents(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def normalize(texto: str) -> str:
    """Minúsculas, sem acento, espaços colapsados. Casar, nunca exibir."""
    limpo = _strip_accents(str(texto or "")).lower()
    return re.sub(r"\s+", " ", limpo).strip()


def _clean_content(texto: str) -> str:
    """Limpa o conteúdo do recado: pontas, espaços repetidos e tamanho."""
    limpo = re.sub(r"\s+", " ", str(texto or "")).strip(" .,;:!?-")
    if not limpo:
        return ""
    limpo = limpo[0].upper() + limpo[1:]
    return limpo[:MAX_CONTENT_CHARS]


# ==========================================
# DESTINATÁRIOS (config/family.json)
# ==========================================

def _file_stamp(path: Path) -> Optional[Tuple[float, int]]:
    try:
        info = path.stat()
        return (info.st_mtime, info.st_size)
    except OSError:
        return None


def load_members(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """
    Lê o mapa de moradores, com cache invalidado por mtime.

    Arquivo ausente ou inválido **não derruba** nada: devolve mapa vazio e loga uma
    vez. O recado continua funcionando sem mapeamento — só não tem Telegram/presença.
    """
    alvo = Path(path) if path is not None else FAMILY_FILE
    stamp = _file_stamp(alvo)

    with _cache_lock:
        if _cache["stamp"] == stamp and _cache.get("path") == str(alvo):
            return _cache["members"]

        membros: Dict[str, Dict[str, Any]] = {}
        if stamp is None:
            logger.debug("Mapa de moradores ausente (%s); seguindo sem mapeamento.", alvo)
        else:
            try:
                dados = json.loads(alvo.read_text(encoding="utf-8"))
                brutos = dados.get("members", dados) if isinstance(dados, dict) else {}
                for chave, valor in (brutos or {}).items():
                    if not isinstance(valor, dict):
                        continue
                    slug = normalize(chave) or normalize(valor.get("name", ""))
                    if not slug:
                        continue
                    artigo = normalize(valor.get("article") or "o")
                    membros[slug] = {
                        "slug": slug,
                        "name": str(valor.get("name") or chave),
                        "aliases": [normalize(a) for a in valor.get("aliases") or [] if a],
                        "telegram_chat_id": str(valor.get("telegram_chat_id") or "").strip(),
                        "person_entity": str(valor.get("person_entity") or "").strip(),
                        # "o"/"a" só para concordar "do João" / "da Maria". Sem cadastro,
                        # cai em "de", que serve para os dois gêneros.
                        "article": artigo if artigo in ("o", "a") else "o",
                    }
            except (OSError, ValueError) as exc:
                logger.warning("Mapa de moradores inválido em %s: %s", alvo, exc)

        _cache.update({"stamp": stamp, "path": str(alvo), "members": membros})
        return membros


def member_by_chat(chat_id: Any) -> Optional[Dict[str, Any]]:
    """
    Morador dono de um chat do Telegram (F4.4).

    É o mapa inverso de `telegram_chat_id`: o que permite a Aurora saber que quem
    escreveu "cria um lembrete pra mim" é a Ana. Chat não cadastrado devolve None —
    nunca inventamos uma pessoa.
    """
    alvo = str(chat_id or "").strip()
    if not alvo:
        return None

    for membro in load_members().values():
        if str(membro.get("telegram_chat_id") or "").strip() == alvo:
            return membro
    return None


def resolve_member(termo: str, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Traduz "joão", "joao" e apelidos para o morador configurado."""
    alvo = normalize(termo)
    if not alvo:
        return None
    for membro in load_members(path).values():
        if alvo == membro["slug"] or alvo == normalize(membro["name"]):
            return membro
        if alvo in membro["aliases"]:
            return membro
    return None


def member_by_person_entity(entity_id: str) -> Optional[Dict[str, Any]]:
    """Acha o morador a partir de `person.joao` (usado pelo gatilho de presença)."""
    alvo = str(entity_id or "").strip().lower()
    if not alvo:
        return None
    for membro in load_members().values():
        if membro["person_entity"].lower() == alvo:
            return membro
    return None


def display_name(termo: Optional[str]) -> str:
    """Nome para exibir/falar: o do config quando existe, o falado quando não."""
    if not termo:
        return ""
    membro = resolve_member(termo)
    if membro:
        return membro["name"]
    return str(termo).strip().title()


def self_identity() -> Dict[str, Any]:
    """Quem está falando: morador do `FAMILY_SELF`, ou um nome genérico."""
    if not SELF:
        return {"slug": "", "name": DEFAULT_SENDER}
    membro = resolve_member(SELF)
    if membro:
        return membro
    return {"slug": normalize(SELF), "name": str(SELF).strip().title()}


# ==========================================
# BANCO DE DADOS
# ==========================================

def ensure_messages() -> bool:
    return storage.ensure_schema()


def create(
    recipient: str,
    content: str,
    sender: Optional[str] = None,
    forward: Optional[bool] = None,
    source: str = "voice",
) -> Optional[Dict[str, Any]]:
    """
    Guarda o recado e devolve o registro criado (com o morador resolvido).

    `forward=None` decide pelo que o morador tem mapeado + `FAMILY_FORWARD_TO_TELEGRAM`.
    Só marca `delivered` quando o Telegram **confirmou** o envio; se falhar, o recado
    continua pendente para ser ouvido em casa.
    """
    if not storage.ensure_schema():
        return None

    corpo = _clean_content(content)
    if not corpo:
        logger.warning("Recado descartado: conteúdo vazio.")
        return None

    membro = resolve_member(recipient)
    destino = membro["name"] if membro else display_name(recipient)
    if not destino:
        return None

    if count_pending(destino) >= MAX_PENDING:
        logger.warning("Limite de %d recados pendentes para %s atingido.", MAX_PENDING, destino)
        return None

    quem = self_identity() if sender is None else {"name": display_name(sender) or DEFAULT_SENDER}

    canal = "voice"
    agora = storage.utc_now_iso()

    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO family_messages (sender, recipient, content, delivery_channel,"
                " status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
                (quem["name"], destino, corpo, canal, agora),
            )
            message_id = int(cursor.lastrowid)
    except Exception as exc:
        logger.error("Falha ao guardar o recado para %s: %s", destino, exc)
        return None

    registro = {
        "id": message_id,
        "sender": quem["name"],
        "recipient": destino,
        "content": corpo,
        "member": membro,
        "status": "pending",
        "forwarded": False,
        "source": source,
    }
    logger.info("Recado #%s de %s para %s guardado.", message_id, quem["name"], destino)

    quer_telegram = FORWARD_DEFAULT if forward is None else bool(forward)
    if quer_telegram and membro and membro["telegram_chat_id"]:
        registro["forwarded"] = _forward_to_telegram(registro)
    elif forward:
        logger.warning(
            "Recado #%s pedido para o Telegram, mas %s não tem chat mapeado em %s.",
            message_id, destino, FAMILY_FILE,
        )
    return registro


def _forward_to_telegram(registro: Dict[str, Any]) -> bool:
    """Envia o recado ao chat do morador. Falha aqui **não** cancela o recado local."""
    from refatored import telegram_bot

    membro = registro.get("member") or {}
    chat_id = membro.get("telegram_chat_id")
    if not chat_id:
        return False

    texto = (
        f"📬 *Recado de {registro['sender']}*\n{registro['content']}\n\n"
        f"_Guardado pela Aurora às {storage.now_local().strftime('%d/%m %H:%M')}._"
    )
    try:
        enviado = telegram_bot.send_message(chat_id, texto)
    except Exception:
        logger.exception("Falha ao encaminhar o recado #%s ao Telegram.", registro["id"])
        enviado = False

    if not enviado:
        logger.warning(
            "Recado #%s continua pendente: não consegui enviar ao Telegram "
            "(o chat está em TELEGRAM_ALLOWED_CHAT_IDS?).",
            registro["id"],
        )
        return False

    mark_delivered(int(registro["id"]), channel="telegram")
    registro["status"] = "delivered"
    return True


def get(message_id: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = storage.connect()
        linha = conn.execute(
            "SELECT * FROM family_messages WHERE id = ?", (int(message_id),)
        ).fetchone()
        return dict(linha) if linha else None
    except Exception as exc:
        logger.debug("Falha ao ler o recado %s: %s", message_id, exc)
        return None
    finally:
        if conn is not None:
            conn.close()


def pending(recipient: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """Recados ainda não entregues, do mais antigo para o mais novo."""
    conn = None
    try:
        conn = storage.connect()
        if recipient:
            nome = display_name(recipient)
            linhas = conn.execute(
                "SELECT * FROM family_messages WHERE status = 'pending' AND recipient = ?"
                " ORDER BY created_at LIMIT ?",
                (nome, int(limit)),
            ).fetchall()
        else:
            linhas = conn.execute(
                "SELECT * FROM family_messages WHERE status = 'pending'"
                " ORDER BY created_at LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(linha) for linha in linhas]
    except Exception as exc:
        logger.debug("Falha ao listar recados: %s", exc)
        return []
    finally:
        if conn is not None:
            conn.close()


def count_pending(recipient: Optional[str] = None) -> int:
    conn = None
    try:
        conn = storage.connect()
        if recipient:
            linha = conn.execute(
                "SELECT COUNT(*) AS total FROM family_messages"
                " WHERE status = 'pending' AND recipient = ?",
                (display_name(recipient),),
            ).fetchone()
        else:
            linha = conn.execute(
                "SELECT COUNT(*) AS total FROM family_messages WHERE status = 'pending'"
            ).fetchone()
        return int(linha["total"]) if linha else 0
    except Exception as exc:
        logger.debug("Falha ao contar recados: %s", exc)
        return 0
    finally:
        if conn is not None:
            conn.close()


def mark_delivered(message_id: int, channel: str = "voice") -> bool:
    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "UPDATE family_messages SET status='delivered', delivery_channel=?, delivered_at=?"
                " WHERE id=? AND status='pending'",
                (channel, storage.utc_now_iso(), int(message_id)),
            )
            return cursor.rowcount > 0
    except Exception as exc:
        logger.error("Falha ao marcar o recado %s como entregue: %s", message_id, exc)
        return False


def cancel(message_id: int) -> Optional[Dict[str, Any]]:
    registro = get(message_id)
    if registro is None or registro["status"] != "pending":
        return None
    try:
        with storage.transaction() as conn:
            conn.execute(
                "UPDATE family_messages SET status='cancelled' WHERE id=? AND status='pending'",
                (int(message_id),),
            )
    except Exception as exc:
        logger.error("Falha ao cancelar o recado %s: %s", message_id, exc)
        return None
    logger.info("Recado #%s (%s → %s) cancelado.", message_id, registro["sender"], registro["recipient"])
    return registro


def cancel_pending(recipient: Optional[str] = None) -> int:
    """Cancela os recados pendentes (de uma pessoa, ou todos) e devolve quantos saíram."""
    alvos = pending(recipient)
    return sum(1 for registro in alvos if cancel(int(registro["id"])))


def prune(days: Optional[int] = None) -> int:
    """Apaga recados já entregues/cancelados depois de `days` dias (poupa o cartão SD)."""
    corte = storage.to_utc_iso(storage.now_local() - timedelta(days=days or RETENTION_DAYS))
    try:
        with storage.transaction() as conn:
            removidos = conn.execute(
                "DELETE FROM family_messages WHERE status IN ('delivered','cancelled')"
                " AND created_at < ?",
                (corte,),
            ).rowcount
    except Exception as exc:
        logger.debug("Limpeza de recados falhou: %s", exc)
        return 0
    if removidos:
        logger.info("Limpeza: %d recado(s) antigo(s) removidos.", removidos)
    return removidos


# ==========================================
# ENTREGA
# ==========================================

def _juntar(itens: List[str]) -> str:
    if not itens:
        return ""
    if len(itens) == 1:
        return itens[0]
    return ", ".join(itens[:-1]) + " e " + itens[-1]


def _descrever(registro: Dict[str, Any], com_destino: bool) -> str:
    """
    "pra João, do Pedro: a chave está no gancho".

    "pra" de propósito: em carioca oral vale para os dois gêneros, e o projeto não
    tem (nem quer ter) um cadastro de gênero por morador. Quando o remetente é o
    genérico ("alguém"), ele simplesmente não é dito — "do alguém" não existe.
    """
    corpo = registro["content"].rstrip(".")
    pedacos: List[str] = ["pra você"]
    if com_destino:
        pedacos = [f"pra {registro['recipient']}"]

    remetente = registro["sender"]
    if normalize(remetente) != normalize(DEFAULT_SENDER):
        membro = resolve_member(remetente)
        artigo = membro.get("article") if membro else None
        preposicao = {"o": "do", "a": "da"}.get(artigo, "de")
        pedacos.append(f"{preposicao} {remetente}")
    return f"{', '.join(pedacos)}: {corpo}"


def _contagem(total: int) -> str:
    return number_to_words_ptbr(total) if total <= 59 else str(total)


def _narrado(descricoes: List[str]) -> str:
    """Encadeia as descrições como uma pessoa contaria, não como uma lista."""
    if len(descricoes) == 1:
        return descricoes[0]
    if len(descricoes) == 2:
        return f"O primeiro é {descricoes[0]}. O segundo é {descricoes[1]}"
    return f"O primeiro é {descricoes[0]}. O segundo é {descricoes[1]}. Depois tem {_juntar(descricoes[2:])}"


def speak_pending(
    recipient: Optional[str] = None,
    registros: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Monta a fala de entrega e devolve (texto, recados incluídos).

    Quem chama decide se fala agora (`parse_family_local`) ou se guarda para a
    detecção de presença (`deliver_for_presence`) — por isso a função é pura.
    """
    alvos = pending(recipient) if registros is None else registros
    if not alvos:
        if recipient:
            return f"Não tem nenhum recado esperando pra {display_name(recipient)}.", []
        return "Não tem nenhum recado esperando por você.", []

    # Sem destinatário definido não dá para saber de quem é "pra mim": fala de quem é.
    com_destino = not recipient
    mostrados = alvos[:MAX_SPOKEN]
    descricoes = [_descrever(registro, com_destino) for registro in mostrados]

    if len(alvos) == 1:
        texto = f"Tem um recado {descricoes[0]}."
    elif len(mostrados) < len(alvos):
        texto = (
            f"Tem {_contagem(len(alvos))} recados. {_narrado(descricoes)}. "
            "E tem mais esperando."
        )
    else:
        texto = f"Tem {_contagem(len(alvos))} recados. {_narrado(descricoes)}."
    return texto, mostrados


def deliver(
    recipient: Optional[str] = None,
    registros: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Entrega por voz (marca como lido) e devolve a fala pronta."""
    texto, entregues = speak_pending(recipient, registros)
    for registro in entregues:
        mark_delivered(int(registro["id"]), channel="voice")
    return texto, entregues


def deliver_for_presence(entity_id: str, state: str = "home") -> Optional[str]:
    """
    Gatilho de presença (a Fase 4 chama isto quando um `person.*` volta para casa).

    Fala só se a pessoa tiver recado — nada de "bem-vindo" não pedido. Devolve o
    texto falado, ou None quando não havia nada a entregar.
    """
    if normalize(state) not in ("home", "casa", "em casa"):
        return None
    membro = member_by_person_entity(entity_id)
    if membro is None:
        return None

    texto, entregues = deliver(recipient=membro["slug"])
    if not entregues:
        return None

    try:
        from refatored.notifier import notify

        despacho = notify(
            texto,
            channel="voice",
            priority="normal",
            source=f"family-presence:{membro['slug']}",
        )
        logger.info(
            "Recado(s) de %s entregues por presença (%d, desfecho=%s).",
            membro["name"], len(entregues), despacho,
        )
    except Exception:
        logger.exception("Falha ao falar os recados de %s na chegada.", membro["name"])
    return texto


# ==========================================
# ANÚNCIO (BROADCAST)
# ==========================================

def announce(text: str, sender: Optional[str] = None, channel: str = "auto",
             creator_name: Optional[str] = None) -> Union[str, SpokenError]:
    """
    Anúncio imediato para a casa: earcon de destaque + fala.

    Não é recado: nada é guardado, nada fica pendente. Respeita o Modo Noturno do
    `notifier` (prioridade `normal`): um "jantar está pronto" não acorda a casa.
    Retorna a fala de confirmação para quem chamou.
    """
    corpo = _clean_content(text)
    if not corpo:
        return SpokenError("Anúncio de quê? Não entendi o que eu devo falar.")

    quem = self_identity() if sender is None else {"name": display_name(sender) or DEFAULT_SENDER}

    # Quem anunciou: vem explícito (comando do Telegram) ou do turno atual. É o que faz
    # o anúncio chegar nos celulares dizendo de quem foi a ideia.
    autor = str(creator_name or "").strip()
    if not autor:
        try:
            from refatored import identity

            autor = identity.current_name()
        except Exception:  # pragma: no cover
            autor = ""
    if not autor:
        autor = str(quem.get("name") or "").strip()
    if autor == DEFAULT_SENDER:
        autor = ""

    try:
        from refatored.audio_manager import play_earcon

        play_earcon(ANNOUNCE_EARCON, blocking=True)
    except Exception:
        logger.debug("Earcon de anúncio indisponível; seguindo com a voz.", exc_info=True)

    try:
        from refatored.notifier import notify

        texto_telegram = f"📣 *Anúncio* — {corpo}"
        if autor:
            # O anúncio é broadcast: quem recebe precisa saber quem falou.
            texto_telegram += f"\n_por {autor}_"
            corpo_falado = f"{corpo}. Anúncio de {autor}."
        else:
            corpo_falado = corpo

        desfecho = notify(
            corpo_falado,
            telegram_text=texto_telegram,
            channel=channel,
            priority="normal",
            source="family-announce",
        )
    except Exception:
        logger.exception("Falha ao anunciar.")
        return SpokenError("Não consegui fazer o anúncio agora.")

    logger.info(
        "Anúncio de %s: '%s' (%s).", autor or quem["name"], corpo[:60], desfecho
    )
    if desfecho in ("failed", "suppressed_night"):
        return SpokenError(
            "Não consegui falar o anúncio agora. Se for urgente, posso mandar no Telegram."
        )
    return "Anunciei."


# ==========================================
# FORMATAÇÃO PARA TELA
# ==========================================

def format_for_telegram(recipient: Optional[str] = None) -> str:
    registros = pending(recipient)
    if not registros:
        if recipient:
            return f"📬 Nenhum recado pendente pro {display_name(recipient)}."
        return "📬 Nenhum recado pendente."

    titulo = f"📬 *Recados* ({len(registros)})"
    if recipient:
        titulo = f"📬 *Recados pro {display_name(recipient)}* ({len(registros)})"

    linhas = [titulo]
    for registro in registros[:20]:
        quando = storage.to_local(registro["created_at"]).strftime("%d/%m %H:%M")
        linhas.append(
            f"`#{registro['id']}` *{registro['recipient']}* · de {registro['sender']} · {quando}\n"
            f"{registro['content']}"
        )
    linhas.append("")
    linhas.append("/recado feito 3 · /recados · /recado <quem>: <texto>")
    return "\n".join(linhas)


# ==========================================
# COMANDOS DE VOZ (fast-path determinístico)
# ==========================================

_NOME = r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'-]*"

# "deixa um recado pro João: ..." · "recado pra Maria dizendo que ..."
# O separador antes do conteúdo é obrigatório (":" ou "que"/"dizendo que"). Sem ele,
# "deixa um recado pro João" virava destinatário "Joã" + conteúdo "o".
_SEPARADOR = r"(?:\s*[,:]\s*(?:que\s+)?|\s+(?:dizendo|falando|avisando)\s+que\s+|\s+que\s+)"

_RE_CREATE = re.compile(
    r"\b(?:deixa(?:r)?|deixar|guard(?:a|ar|e)|grav(?:a|ar|e)|registr(?:a|ar|e)|manda(?:r)?)"
    r"(?:\s+(?:um|o))?\s+recado\s+"
    rf"(?:pro|pra|para\s+o|para\s+a|para|ao|à)\s+(?P<dest>{_NOME})"
    r"(?P<hint>\s+(?:no|pelo|por|via)\s+(?:telegram|telegrama|celular|zap|whatsapp))?"
    + _SEPARADOR +
    r"(?P<texto>.+)$"
    r"|\brecado\s+(?:pro|pra|para\s+o|para\s+a|para|ao|à)\s+(?P<dest2>" + _NOME + r")"
    r"\s*[,:]\s*(?P<texto2>.+)$"
    r"|\bavisa(?:r)?\s+(?:o|a|pro|pra)\s+(?P<dest3>" + _NOME + r")\s+que\s+(?P<texto3>.+)$",
    re.IGNORECASE,
)

# "tem recado pra mim?" · "tem algum recado pro João?" · "quais recados pendentes?"
_RE_ASK = re.compile(
    r"\b(?:tem|h[áa])\s+(?:algum\s+|alguma\s+)?recados?\s+"
    r"(?:pra\s+mim|pro\s+(?P<quem>" + _NOME + r")|pra\s+(?P<quem2>" + _NOME + r")|"
    r"para\s+mim|(?:do|da)\s+(?P<quem3>" + _NOME + r"))"
    r"|\bquais\s+(?:s[ãa]o\s+)?(?:os\s+)?recados\s+(?:pendentes|esperando|na\s+fila)?"
    r"|\brecados\s+pendentes\b"
    r"|\bme\s+entrega\s+(?:os\s+)?recados?\b"
    r"|\btem\s+recado\b",
    re.IGNORECASE,
)

_RE_CANCEL_ONE = re.compile(
    r"\b(?:apaga(?:r)?|cancela(?:r)?|remov(?:e|er)|descarta(?:r)?)\s+"
    r"(?:o\s+|a\s+|os\s+|as\s+|todos\s+os\s+)?recados?\s+"
    r"(?:pro|pra|para\s+o|para\s+a|para|do|da|de)\s+(?P<alvo>" + _NOME + r")\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_CANCEL_ALL = re.compile(
    r"\b(?:apaga(?:r)?|cancela(?:r)?|limpa(?:r)?|zera(?:r)?|descarta(?:r)?)\s+"
    r"(?:todos\s+)?(?:os\s+)?recados?\b",
    re.IGNORECASE,
)

# Anúncio = falar para a casa inteira, sem guardar nada.
# A lista de gatilhos cresceu na F4.4 porque só "anuncia" funcionava: quem pedia "cria um
# aviso" ou "avisa que o jantar está pronto" caía na conversa livre.
#
# Cuidados que mantêm isso seguro:
#   * "me avisa…" e "nos avisa…" NÃO entram: são pedido de lembrete, e o parser de
#     lembretes vem antes de qualquer coisa.
#   * "avisa o João que…" também não entra: nome de morador ali é recado, não anúncio.
#   * "ativa/desliga o aviso da porta" é dos avisos proativos, que rodam antes.
_RE_ANNOUNCE_RECEPTOR = (
    r"(?:\s+(?:pra|para|pro|a|ao)\s+(?:casa|fam[íi]lia|todo\s+mundo|todos|geral|"
    r"pessoal|galera))?"
)

_RE_ANNOUNCE = re.compile(
    r"^\s*(?:aurora[,\s]+)?(?:quero\s+|queria\s+|preciso\s+|gostaria\s+de\s+)?(?:"
    r"anuncia(?:r|ndo)?|anuncie|"
    r"manda(?:r)?\s+um\s+an[úu]ncio|faz(?:er)?\s+um\s+an[úu]ncio|"
    r"manda(?:r)?\s+um\s+aviso|d[áa]\s+um\s+aviso|faz(?:er)?\s+um\s+aviso|"
    r"cria(?:r)?\s+um\s+aviso|cria(?:r)?\s+um\s+an[úu]ncio|cria(?:r)?\s+um\s+comunicado|"
    r"manda(?:r)?\s+(?:um\s+)?comunicado|faz(?:er)?\s+(?:um\s+)?comunicado|"
    r"comunica(?:r|do)?|"
    r"avisa(?:r)?\s+(?:que\b|:)|"
    r"avisa(?:r)?\s+(?:todo\s+mundo|a\s+casa|geral|todos|a\s+fam[íi]lia|"
    r"o\s+pessoal|a\s+galera)|"
    r"chama(?:r)?\s+(?:todo\s+mundo|a\s+casa|o\s+pessoal)|"
    r"fala(?:r)?\s+(?:pra|para)\s+(?:todo\s+mundo|a\s+casa)"
    r")" + _RE_ANNOUNCE_RECEPTOR + r"\s*(?:que\s+|:)?\s*(?P<texto>.+)$",
    re.IGNORECASE,
)

# "…e manda no telegram" / "pelo zap" — pedido explícito de encaminhar.
# "deixa um recado pro João" (sem dizer o quê): merece pergunta, não silêncio.
_RE_CREATE_WITHOUT_TEXT = re.compile(
    r"\brecado\s+(?:pro|pra|para\s+o|para\s+a|para|ao|à)\s+" + _NOME + r"\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_FORWARD_HINT = re.compile(
    r"\b(?:no|pelo|por|via)\s+(?:telegram|telegrama|celular|zap|whatsapp)\b",
    re.IGNORECASE,
)


def _quem_sou_eu(texto: str) -> Optional[str]:
    """Destinatário do "tem recado pra mim?": o morador deste aparelho, se houver."""
    return SELF or None


def _handle_create(texto: str) -> Union[str, SpokenError]:
    match = _RE_CREATE.search(texto)
    if not match:
        return SpokenError("Não entendi pra quem é o recado.")

    dados = match.groupdict()
    destino = dados.get("dest") or dados.get("dest2") or dados.get("dest3") or ""
    corpo = dados.get("texto") or dados.get("texto2") or dados.get("texto3") or ""

    forcado = bool(dados.get("hint")) or bool(_RE_FORWARD_HINT.search(corpo))
    if forcado:
        corpo = _RE_FORWARD_HINT.sub(" ", corpo)
    # "…pro João no telegram que a conta foi paga" → sobrava "que a conta foi paga".
    corpo = re.sub(r"^(?:que|dizendo\s+que|falando\s+que|avisando\s+que)\s+", "", corpo.strip(), flags=re.IGNORECASE)
    corpo = re.sub(r"\s+", " ", corpo).strip(" .,;:")
    if not corpo:
        return SpokenError("Recado de quê? Não entendi o que eu devo guardar.")

    nome = display_name(destino)
    if FORWARD_DEFAULT or forcado:
        registro = create(destino, corpo, forward=forcado or None)
    else:
        registro = create(destino, corpo, forward=False)

    if registro is None:
        return SpokenError(f"Não consegui guardar o recado pra {nome} agora.")

    if registro.get("forwarded"):
        return f"Guardei o recado pra {nome} e já mandei no Telegram."
    if forcado:
        return (
            f"Guardei o recado pra {nome}, mas não consegui mandar no Telegram. "
            "Ele fica esperando aqui."
        )
    return f"Deixei o recado pra {nome}. Ele fica esperando aqui."


def _handle_ask(texto: str) -> str:
    match = _RE_ASK.search(texto)
    destino = None
    if match:
        dados = match.groupdict()
        citado = dados.get("quem") or dados.get("quem2") or dados.get("quem3")
        if citado and normalize(citado) not in ("mim", "eu", "mim mesmo"):
            destino = citado
        elif "mim" in texto.lower():
            destino = _quem_sou_eu(texto)

    fala, entregues = deliver(recipient=destino)
    if entregues:
        logger.info("%d recado(s) entregues por voz.", len(entregues))
    return fala


def parse_family_local(mensagem: str) -> Union[str, SpokenError, None]:
    """
    Comandos de recado e anúncio no fast-path local.

    Devolve a fala da Aurora, `SpokenError` quando a intenção existe mas falhou, e
    None quando a frase não é deste domínio (segue para memória, listas, LLM).
    """
    if not mensagem:
        return None
    texto = mensagem.strip()
    if not texto:
        return None

    # Anúncio antes de tudo: "avisa todo mundo que..." também casaria com "avisa X que".
    match_anuncio = _RE_ANNOUNCE.search(texto)
    if match_anuncio:
        return announce(match_anuncio.group("texto"))

    # Recado novo precisa ser checado antes do cancelamento: "deixa um recado pro
    # João" contém "recado pro João", que o cancelamento poderia reivindicar.
    if _RE_CREATE.search(texto):
        return _handle_create(texto)

    if _RE_CANCEL_ONE.search(texto):
        alvo = _RE_CANCEL_ONE.search(texto).group("alvo")
        nome = display_name(alvo)
        total = cancel_pending(alvo)
        if total == 0:
            return f"Não tem nenhum recado pendente pra {nome}."
        if total == 1:
            return f"Apaguei o recado que estava esperando pra {nome}."
        return f"Apaguei os {total} recados que estavam esperando pra {nome}."

    if _RE_CANCEL_ALL.search(texto):
        total = cancel_pending()
        if total == 0:
            return "Não tem nenhum recado pendente pra apagar."
        if total == 1:
            return "Apaguei o recado pendente."
        return f"Apaguei os {total} recados pendentes."

    if _RE_ASK.search(texto):
        return _handle_ask(texto)

    # Depois de cancelar e de perguntar: "apaga o recado pro João" e "tem recado pra
    # João?" terminam igual a um recado vazio, mas são outra intenção.
    if _RE_CREATE_WITHOUT_TEXT.search(texto):
        return SpokenError("Recado de quê? Me diz o que eu devo falar pra essa pessoa.")

    return None


# ==========================================
# TELEGRAM
# ==========================================

def _cmd_recado(chat_id: str, argumentos: str, _contexto: Dict[str, Any]) -> str:
    """
    `/recados` · `/recado joão: a chave está no gancho` · `/recado feito 3` ·
    `/recado apagar 3` · `/recado pro joão`
    """
    texto = (argumentos or "").strip()
    if not texto:
        return format_for_telegram()

    partes = texto.split(None, 1)
    primeiro = normalize(partes[0])
    resto = partes[1] if len(partes) > 1 else ""

    if primeiro in ("feito", "ok", "entregue", "lido", "done"):
        alvo = _resolve_message(resto)
        if alvo is None:
            return "Não achei esse recado. Manda /recados pra ver os ids."
        return (
            f"✅ Recado #{alvo['id']} marcado como entregue."
            if mark_delivered(int(alvo["id"]), channel="telegram")
            else "Esse recado já não estava pendente."
        )

    if primeiro in ("apagar", "apaga", "cancelar", "cancela", "remover", "remove"):
        alvo = _resolve_message(resto)
        if alvo is None:
            return "Não achei esse recado. Manda /recados pra ver os ids."
        return (
            f"🗑️ Recado #{alvo['id']} apagado."
            if cancel(int(alvo["id"]))
            else "Esse recado já não estava pendente."
        )

    if primeiro in ("pro", "pra", "para"):
        return format_for_telegram(resto)

    # "/recado joão: a chave está no gancho" (ou "joão, a chave…")
    partes_criar = re.split(r"\s*[:,-]\s*", texto, maxsplit=1)
    if len(partes_criar) < 2:
        return (
            "Manda assim: /recado joão: a chave do carro está no gancho\n"
            "Pra ver os pendentes: /recados"
        )
    destino, corpo = partes_criar[0].strip(), partes_criar[1].strip()
    if normalize(destino) in ("pro", "pra", "para"):
        destino, _, corpo = partes_criar[1].partition(":")

    registro = create(destino, corpo, forward=True, source=f"telegram:{chat_id}")
    if registro is None:
        return f"Não consegui guardar o recado pro {display_name(destino)}."
    if registro.get("forwarded"):
        return f"✅ Recado guardado e enviado pro {registro['recipient']}."
    return f"✅ Recado guardado pra {registro['recipient']}. Ele fica esperando aqui."


def _resolve_message(texto: str) -> Optional[Dict[str, Any]]:
    """Aceita id (`3`) ou destinatário (`joão`) como alvo."""
    limpo = (texto or "").strip()
    if not limpo:
        return None
    if limpo.isdigit():
        return get(int(limpo))
    alvos = pending(limpo)
    return alvos[0] if alvos else None


def _cmd_anuncia(chat_id: str, argumentos: str, _contexto: Dict[str, Any]) -> str:
    """/anuncia o jantar está pronto — fala na casa a partir do celular."""
    texto = (argumentos or "").strip()
    if not texto:
        return "Manda assim: /anuncia o jantar está pronto"
    pessoa = None
    try:
        from refatored import identity

        pessoa = identity.person_for_chat(chat_id)
    except Exception:  # pragma: no cover
        pessoa = None
    resultado = announce(
        texto,
        sender=f"telegram:{chat_id}",
        creator_name=(pessoa or {}).get("name"),
    )
    if isinstance(resultado, SpokenError):
        return f"Não consegui anunciar: {resultado}"
    return "📣 Anúncio feito na casa."


def register_telegram_commands() -> None:
    """Registra `/recados`, `/recado` e `/anuncia` (idempotente)."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_command("recados", _cmd_recado)
        telegram_bot.register_command("recado", _cmd_recado)
        telegram_bot.register_command("anuncia", _cmd_anuncia)
        telegram_bot.register_command("anuncio", _cmd_anuncia)
        logger.debug("Comandos /recado(s) e /anuncia registrados no Telegram.")
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar os comandos de recado: %s", exc)


# ==========================================
# CICLO DE VIDA
# ==========================================

def start() -> bool:
    """Prepara o banco, registra comandos e avisa quantos recados esperam."""
    if not storage.ensure_schema():
        logger.error("Recados indisponíveis: banco de estado não subiu.")
        return False
    register_telegram_commands()

    membros = load_members()
    if membros:
        logger.info(
            "Mapa de moradores carregado: %s.", ", ".join(sorted(m["name"] for m in membros.values())
        ))
    else:
        logger.info(
            "Sem mapa de moradores (%s): recados funcionam, mas sem Telegram/presença.", FAMILY_FILE
        )

    pendentes = count_pending()
    if pendentes:
        logger.info("%d recado(s) esperando entrega.", pendentes)
    return True


# ==========================================
# DIAGNÓSTICO E CLI
# ==========================================

def _selftest() -> int:
    ensure_messages()
    membros = load_members()
    print(f"mapa de moradores: {FAMILY_FILE} ({len(membros)} morador(es))")
    for membro in membros.values():
        telegram = membro["telegram_chat_id"] or "—"
        persona = membro["person_entity"] or "—"
        print(f"  {membro['name']:<12} telegram={telegram:<14} ha={persona}")
    if not membros:
        print("  (crie config/family.json para mapear nomes, chat e presença)")

    print(f"quem fala neste aparelho: {self_identity()['name']}")
    pendentes = pending()
    print(f"recados pendentes: {len(pendentes)}")
    for registro in pendentes:
        quando = storage.to_local(registro["created_at"]).strftime("%d/%m %H:%M")
        print(f"  #{registro['id']:<4} {quando}  {registro['sender']} → {registro['recipient']}: {registro['content'][:60]}")
    print(f"envio automático ao Telegram: {'ligado' if FORWARD_DEFAULT else 'desligado'}")
    print("selftest ok")
    return 0


def _cli(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="family", description="Recados e anúncios familiares")
    parser.add_argument("--selftest", action="store_true", help="mostra o mapa e os pendentes")
    parser.add_argument("--add", metavar="FRASE", help="cria a partir de uma frase falada")
    parser.add_argument("--announce", metavar="TEXTO", help="faz um anúncio imediato")
    parser.add_argument("--pending", action="store_true", help="lista pendentes para o Telegram")
    args = parser.parse_args(argv)

    if args.add:
        resultado = parse_family_local(args.add)
        print(resultado if resultado else "não reconheci um recado nessa frase")
        return 0 if resultado else 1

    if args.announce:
        resultado = announce(args.announce)
        print(resultado)
        return 0

    if args.pending:
        print(format_for_telegram())
        return 0

    return _selftest()


if __name__ == "__main__":
    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    raise SystemExit(_cli())
