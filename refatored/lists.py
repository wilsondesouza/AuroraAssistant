"""
Listas compartilhadas (compras e tarefas) — voz, SQLite e Telegram.

Fonte da verdade: SQLite (`lists` / `list_items`), no banco de estado.
Espelhamento opcional: entidade `todo` do Home Assistant, quando o usuário registra
a entidade no `DEVICE_REGISTRY` e aponta `AURORA_TODO_DEVICE`.

Por que o SQLite manda:
  - funciona sem HA, sem rede e sem internet (mercado com sinal ruim é o caso real);
  - o espelhamento é assíncrono (thread daemon): uma chamada HTTP ao HA nunca
    atrasa a resposta falada;
  - se o espelhamento falhar, a lista local continua correta — divergência é
    registrada no log, não silenciada.

Normalização de item: minúsculas, sem acento, sem artigo inicial e espaços
colapsados. Isso resolve "Leite" × "leite" × "o leite". Plural **não** é colapsado
("ovo" e "ovos" são itens distintos): preferi previsibilidade a adivinhação, já que
um stemmer ingênuo estraga palavras como "gás" e "pêssego".
"""

import logging
import os
import re
import threading
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from refatored import storage
from refatored.command_result import SpokenError
from refatored.local_intents import number_to_words_ptbr

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

DEFAULT_LIST = (os.getenv("AURORA_DEFAULT_LIST", "compras") or "compras").strip().lower()
MAX_ITEMS_PER_COMMAND = max(1, int(os.getenv("LISTS_MAX_ITEMS_PER_COMMAND", "20")))
MAX_ITEM_CHARS = max(10, int(os.getenv("LISTS_MAX_ITEM_CHARS", "80")))
MAX_ITEMS_SPOKEN = max(3, int(os.getenv("LISTS_MAX_ITEMS_SPOKEN", "10")))

# Espelhamento opcional no HA: nome canônico do registro de dispositivos.
TODO_DEVICE = (os.getenv("AURORA_TODO_DEVICE") or "").strip()
TODO_LIST = (os.getenv("AURORA_TODO_LIST", "compras") or "compras").strip().lower()

_DEFAULT_LISTS: Tuple[Tuple[str, str, str], ...] = (
    ("compras", "compras", "shopping"),
    ("tarefas", "tarefas", "tasks"),
)

# Apelidos falados → slug canônico.
LIST_ALIASES: Dict[str, str] = {
    "compras": "compras",
    "compra": "compras",
    "mercado": "compras",
    "supermercado": "compras",
    "feira": "compras",
    "tarefas": "tarefas",
    "tarefa": "tarefas",
    "afazeres": "tarefas",
    "casa": "tarefas",
    "pendências": "tarefas",
    "pendencias": "tarefas",
}

_ARTIGOS = ("o ", "a ", "os ", "as ", "um ", "uma ", "uns ", "umas ")


# ==========================================
# NORMALIZAÇÃO
# ==========================================

def _strip_accents(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def normalize_item(texto: str) -> str:
    """
    Forma canônica usada para detectar item repetido.

    "  O  Leite  Integral " → "leite integral"
    """
    limpo = _strip_accents(str(texto or "")).lower().strip()
    limpo = re.sub(r"\s+", " ", limpo)
    for artigo in _ARTIGOS:
        if limpo.startswith(artigo):
            limpo = limpo[len(artigo):]
            break
    return limpo.strip(" .,!?;:")


def resolve_list(termo: Optional[str]) -> str:
    """Traduz o que o usuário falou ("mercado") para o slug da lista ("compras")."""
    if not termo:
        return DEFAULT_LIST
    chave = normalize_item(termo)
    return LIST_ALIASES.get(chave, chave if chave in _known_slugs() else DEFAULT_LIST)


def _known_slugs() -> List[str]:
    conn = None
    try:
        conn = storage.connect()
        return [linha["slug"] for linha in conn.execute("SELECT slug FROM lists")]
    except Exception as exc:
        logger.debug("Não foi possível listar as listas: %s", exc)
        return [slug for slug, _nome, _tipo in _DEFAULT_LISTS]
    finally:
        if conn is not None:
            conn.close()


def ensure_lists() -> Dict[str, int]:
    """Garante a existência das listas padrão e devolve slug → id."""
    if not storage.ensure_schema():
        return {}
    agora = storage.utc_now_iso()
    ids: Dict[str, int] = {}
    try:
        with storage.transaction() as conn:
            for slug, nome, tipo in _DEFAULT_LISTS:
                conn.execute(
                    "INSERT INTO lists (slug, name, kind, created_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(slug) DO NOTHING",
                    (slug, nome, tipo, agora),
                )
            for linha in conn.execute("SELECT id, slug FROM lists"):
                ids[linha["slug"]] = linha["id"]
    except Exception as exc:
        logger.error("Falha ao preparar as listas: %s", exc)
    return ids


def _list_id(conn, slug: str) -> Optional[int]:
    linha = conn.execute("SELECT id FROM lists WHERE slug = ?", (slug,)).fetchone()
    return linha["id"] if linha else None


# ==========================================
# OPERAÇÕES
# ==========================================

def split_items(texto: str) -> List[str]:
    """
    Quebra "leite, pão e café" em três itens.

    O "e" é tratado como separador, que é como as pessoas falam de fato; itens cujo
    nome contenha " e " (raro na lista de compras) podem ser adicionados um a um.
    """
    bruto = str(texto or "").strip().rstrip(".!?")
    if not bruto:
        return []
    bruto = re.sub(r"\s+e\s+", ",", bruto, flags=re.IGNORECASE)
    candidatos = re.split(r"[,;/]+", bruto)

    itens: List[str] = []
    vistos = set()
    for candidato in candidatos:
        item = candidato.strip()
        if not item:
            continue
        item = re.sub(r"^(?:o|a|os|as|um|uma|uns|umas)\s+", "", item, flags=re.IGNORECASE)
        item = item[:MAX_ITEM_CHARS].strip()
        chave = normalize_item(item)
        if len(chave) < 2 or chave in vistos:
            continue
        vistos.add(chave)
        itens.append(item)
        if len(itens) >= MAX_ITEMS_PER_COMMAND:
            logger.info("Comando de lista limitado a %d itens.", MAX_ITEMS_PER_COMMAND)
            break
    return itens


def add_items(
    list_slug: str,
    items: List[str],
    added_by: Optional[str] = None,
    source: str = "voice",
) -> Tuple[List[str], List[str]]:
    """
    Adiciona itens e devolve `(adicionados, repetidos)`.

    Repetido = já existe um item **não marcado** com a mesma forma normalizada. O
    índice único parcial do schema garante isso também no banco, então dois comandos
    simultâneos não criam duplicata.
    """
    ensure_lists()
    slug = resolve_list(list_slug)
    adicionados: List[str] = []
    repetidos: List[str] = []
    agora = storage.utc_now_iso()

    try:
        with storage.transaction() as conn:
            lista_id = _list_id(conn, slug)
            if lista_id is None:
                logger.error("Lista '%s' não existe.", slug)
                return [], []

            for item in items:
                normalizado = normalize_item(item)
                if not normalizado:
                    continue
                existente = conn.execute(
                    "SELECT item_text FROM list_items"
                    " WHERE list_id = ? AND normalized_text = ? AND checked = 0",
                    (lista_id, normalizado),
                ).fetchone()
                if existente:
                    repetidos.append(existente["item_text"])
                    continue
                try:
                    conn.execute(
                        "INSERT INTO list_items (list_id, item_text, normalized_text,"
                        " checked, added_by, source, created_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
                        (lista_id, item, normalizado, added_by, source, agora),
                    )
                except Exception as exc:
                    # Corrida perdida contra outro escritor: conta como repetido.
                    logger.debug("Item '%s' não inserido (%s); tratando como repetido.", item, exc)
                    repetidos.append(item)
                    continue
                adicionados.append(item)
    except Exception as exc:
        logger.error("Falha ao adicionar itens em '%s': %s", slug, exc)
        return [], []

    if adicionados and slug == TODO_LIST:
        _mirror_todo("add_item", adicionados)
    return adicionados, repetidos


def items(list_slug: str, include_checked: bool = False) -> List[Dict[str, Any]]:
    """Itens da lista, na ordem em que foram adicionados."""
    ensure_lists()
    slug = resolve_list(list_slug)
    conn = storage.connect()
    try:
        lista_id = _list_id(conn, slug)
        if lista_id is None:
            return []
        consulta = (
            "SELECT id, item_text, normalized_text, quantity, checked, created_at"
            " FROM list_items WHERE list_id = ?"
        )
        if not include_checked:
            consulta += " AND checked = 0"
        consulta += " ORDER BY id"
        return [dict(linha) for linha in conn.execute(consulta, (lista_id,))]
    except Exception as exc:
        logger.error("Falha ao ler a lista '%s': %s", slug, exc)
        return []
    finally:
        conn.close()


def _match_items(conn, lista_id: int, termo: str) -> List[Any]:
    """Casa por conteúdo normalizado: exato, depois 'contém' (bidirecional)."""
    alvo = normalize_item(termo)
    if not alvo:
        return []
    linhas = conn.execute(
        "SELECT id, item_text, normalized_text FROM list_items"
        " WHERE list_id = ? AND checked = 0",
        (lista_id,),
    ).fetchall()
    exatos = [l for l in linhas if l["normalized_text"] == alvo]
    if exatos:
        return exatos
    return [
        l
        for l in linhas
        if alvo in l["normalized_text"] or l["normalized_text"] in alvo
    ]


def remove_items(list_slug: str, termo: str) -> List[str]:
    """Remove itens que casam com o termo. Devolve o texto dos removidos."""
    ensure_lists()
    slug = resolve_list(list_slug)
    removidos: List[str] = []
    try:
        with storage.transaction() as conn:
            lista_id = _list_id(conn, slug)
            if lista_id is None:
                return []
            for linha in _match_items(conn, lista_id, termo):
                conn.execute("DELETE FROM list_items WHERE id = ?", (linha["id"],))
                removidos.append(linha["item_text"])
    except Exception as exc:
        logger.error("Falha ao remover '%s' de '%s': %s", termo, slug, exc)
        return []
    if removidos and slug == TODO_LIST:
        _mirror_todo("remove_item", removidos)
    return removidos


def check_items(list_slug: str, termo: str) -> List[str]:
    """Marca como comprado/feito ("já peguei o leite"), sem apagar o histórico."""
    ensure_lists()
    slug = resolve_list(list_slug)
    marcados: List[str] = []
    agora = storage.utc_now_iso()
    try:
        with storage.transaction() as conn:
            lista_id = _list_id(conn, slug)
            if lista_id is None:
                return []
            for linha in _match_items(conn, lista_id, termo):
                conn.execute(
                    "UPDATE list_items SET checked = 1, checked_at = ? WHERE id = ?",
                    (agora, linha["id"]),
                )
                marcados.append(linha["item_text"])
    except Exception as exc:
        logger.error("Falha ao marcar '%s' em '%s': %s", termo, slug, exc)
        return []
    if marcados and slug == TODO_LIST:
        _mirror_todo("update_item", marcados)
    return marcados


def clear_list(list_slug: str) -> int:
    """Esvazia a lista (todos os itens, inclusive os já marcados)."""
    ensure_lists()
    slug = resolve_list(list_slug)
    try:
        with storage.transaction() as conn:
            lista_id = _list_id(conn, slug)
            if lista_id is None:
                return 0
            total = conn.execute(
                "DELETE FROM list_items WHERE list_id = ?", (lista_id,)
            ).rowcount
    except Exception as exc:
        logger.error("Falha ao limpar a lista '%s': %s", slug, exc)
        return 0
    logger.info("Lista '%s' limpa (%d item(ns)).", slug, total)
    return total


def count(list_slug: str) -> int:
    return len(items(list_slug))


# ==========================================
# ESPELHAMENTO OPCIONAL NO HOME ASSISTANT
# ==========================================

def _todo_device_is_valid() -> bool:
    """O dispositivo espelho existe no registro e aceita a ação?"""
    if not TODO_DEVICE:
        return False
    try:
        from refatored.home_assistant import DEVICE_REGISTRY
    except Exception:  # pragma: no cover
        return False
    entrada = DEVICE_REGISTRY.get(TODO_DEVICE.lower().strip())
    if not entrada or entrada.get("domain") != "todo":
        logger.warning(
            "AURORA_TODO_DEVICE='%s' não é uma entidade 'todo' do DEVICE_REGISTRY; "
            "espelhamento desativado.",
            TODO_DEVICE,
        )
        return False
    return "add_item" in entrada.get("allowed_actions", [])


def _mirror_todo(action: str, textos: List[str]) -> None:
    """
    Espelha no HA em thread daemon: uma lista não espera a rede para responder.

    Toda ação passa por `resolver_comando`, portanto pelo `DEVICE_REGISTRY` — a
    regra inviolável do projeto vale também para as listas.
    """
    if not _todo_device_is_valid():
        return

    def _worker() -> None:
        from refatored.home_assistant import executar_comando_ha, resolver_comando

        for texto in textos:
            comando = resolver_comando(
                {
                    "target_name": TODO_DEVICE.lower().strip(),
                    "action": action,
                    "parameters": {"item": texto},
                }
            )
            if comando.get("error"):
                logger.warning("Espelhamento recusado para '%s': %s", texto, comando["error"])
                continue
            ok, mensagem = executar_comando_ha(comando)
            if not ok:
                logger.warning("Espelhamento de '%s' falhou: %s", texto, mensagem)

    threading.Thread(target=_worker, name="aurora-todo-sync", daemon=True).start()


# ==========================================
# FORMATAÇÃO (voz e tela)
# ==========================================

def _contagem_extenso(total: int) -> str:
    return "um" if total == 1 else number_to_words_ptbr(total)


def _juntar(itens: List[str]) -> str:
    if not itens:
        return ""
    if len(itens) == 1:
        return itens[0]
    return ", ".join(itens[:-1]) + f" e {itens[-1]}"


def speak_list(list_slug: str) -> str:
    """Resposta falada da lista (sem markdown, números por extenso)."""
    slug = resolve_list(list_slug)
    pendentes = items(slug)
    if not pendentes:
        return f"A lista de {slug} está vazia."
    textos = [item["item_text"] for item in pendentes]
    if len(textos) > MAX_ITEMS_SPOKEN:
        mostrados = textos[:MAX_ITEMS_SPOKEN]
        restantes = len(textos) - MAX_ITEMS_SPOKEN
        return (
            f"Na lista de {slug} tem {_contagem_extenso(len(textos))} itens. "
            f"Os primeiros são: {_juntar(mostrados)}, e mais {_contagem_extenso(restantes)}."
        )
    if len(textos) == 1:
        return f"Na lista de {slug} tem um item: {textos[0]}."
    return (
        f"Na lista de {slug} tem {_contagem_extenso(len(textos))} itens: "
        f"{_juntar(textos)}."
    )


def format_for_telegram(list_slug: str) -> str:
    """Formatação de tela: aqui emojis e caixas são bem-vindos."""
    slug = resolve_list(list_slug)
    pendentes = items(slug, include_checked=True)
    if not pendentes:
        return f"Lista de {slug} vazia."

    icone = "🛒" if slug == "compras" else "✅"
    linhas = [f"{icone} *Lista de {slug}* ({len(pendentes)})"]
    for item in pendentes:
        marca = "☑" if item["checked"] else "☐"
        linhas.append(f"{marca} {item['item_text']}")
    return "\n".join(linhas)


def format_all_for_telegram() -> str:
    blocos = [format_for_telegram(slug) for slug in ("compras", "tarefas")]
    return "\n\n".join(blocos)


# ==========================================
# COMANDOS DE VOZ (fast-path determinístico)
# ==========================================

# "anota" fica de fora de propósito: é verbo da Memória da Casa, que roda antes no
# fast-path. Incluí-lo aqui criaria um comando que nunca chega nesta função.
ADICIONAR = r"(?:coloca(?:r)?|adiciona(?:r)?|acrescenta(?:r)?|p[õo]e|bota(?:r)?|inclui(?:r)?|joga(?:r)?)"
TIRAR = r"(?:tira(?:r)?|retira(?:r)?|remove(?:r)?|apaga(?:r)?|risca(?:r)?)"
LIMPAR = r"(?:limpa(?:r)?|zera(?:r)?|esvazia(?:r)?|esvaziar)"

_RE_ADD = re.compile(
    rf"\b{ADICIONAR}\s+(?P<itens>.+?)\s+(?:na|no|nas|nos|pra|para\s+a|para\s+o)\s+"
    r"lista(?:\s+(?:de|do|da)\s+(?P<lista>[\wçãéêíóôúâ]+))?" r"(?:\s+de\s+(?P<lista2>[\wçãéêíóôúâ]+))?",
    re.IGNORECASE,
)

_RE_READ = re.compile(
    r"\b(?:o\s+que\s+tem|o\s+que\s+h[áa]|quais\s+s[ãa]o\s+os\s+itens|me\s+fala|me\s+diz|"
    r"l[êe](?:ia)?|mostra(?:r)?|lista(?:r)?)\b[^?]*\blista\b"
    r"|\blista\s+(?:de\s+compras|de\s+tarefas)\b[^?]*\?",
    re.IGNORECASE,
)

_RE_SEND = re.compile(
    r"\b(?:manda(?:r)?|envia(?:r)?|joga(?:r)?|mande|envie)\b[^?]*\blista\b"
    r"[^?]*\b(?:telegram|celular|zap|whatsapp)\b",
    re.IGNORECASE,
)

_RE_COUNT = re.compile(
    r"\bquantos?\s+(?:itens?|coisas?)\b[^?]*\blista\b", re.IGNORECASE
)

_RE_CLEAR = re.compile(
    rf"\b{LIMPAR}\s+(?:tudo\s+)?(?:a\s+)?lista(?:\s+(?:de|do|da)\s+(?P<lista>[\wçãéêíóôúâ]+))?",
    re.IGNORECASE,
)

_RE_REMOVE = re.compile(
    rf"\b{TIRAR}\s+(?P<itens>.+?)\s+"
    r"(?:da|do|de)\s+lista(?:\s+(?:de|do|da)\s+(?P<lista>[\wçãéêíóôúâ]+))?",
    re.IGNORECASE,
)

_RE_CHECK = re.compile(
    r"\bj[áa]\s+(?:peguei|comprei|paguei|fiz|tenho)\s+(?P<itens>.+?)"
    r"(?:\s+(?:na|da)\s+lista(?:\s+(?:de|do|da)\s+(?P<lista>[\wçãéêíóôúâ]+))?)?\s*[.!]?$"
    r"|\bmarca(?:r)?\s+(?P<itens2>.+?)\s+como\s+(?:comprado|feito|pronto)",
    re.IGNORECASE,
)

_RE_LISTA_CITADA = re.compile(
    r"\blista\s+(?:de|do|da)\s+(?P<lista>[\wçãéêíóôúâ]+)", re.IGNORECASE
)


def _lista_do_match(match: re.Match) -> str:
    dados = match.groupdict()
    citada = dados.get("lista") or dados.get("lista2")
    if not citada:
        encontrada = _RE_LISTA_CITADA.search(match.group(0))
        citada = encontrada.group("lista") if encontrada else None
    return resolve_list(citada)


def _resposta_adicao(adicionados: List[str], repetidos: List[str], slug: str) -> str:
    if not adicionados and not repetidos:
        return "Hum, não entendi o que eu devo colocar na lista."
    if not adicionados:
        if len(repetidos) == 1:
            return f"O {repetidos[0]} já está na lista de {slug}."
        return f"Esses itens já estavam todos na lista de {slug}."
    frase = (
        f"Coloquei {_juntar(adicionados)} na lista de {slug}."
        if len(adicionados) == 1
        else f"Coloquei {_contagem_extenso(len(adicionados))} itens na lista de {slug}: "
        f"{_juntar(adicionados)}."
    )
    if repetidos:
        frase += f" O {repetidos[0]} já estava lá." if len(repetidos) == 1 else " Alguns já estavam lá."
    return frase


def parse_lists_local(mensagem: str) -> Optional[str]:
    """
    Trata comandos de lista no fast-path local.

    Devolve a fala da Aurora, ou None se a mensagem não for deste domínio. Erros de
    configuração (Telegram desligado) retornam `SpokenError`, para o roteador marcar
    `success=False` e não mentir para o usuário.
    """
    if not mensagem:
        return None
    texto = mensagem.strip()
    if not texto:
        return None

    # Enviar para o Telegram
    if _RE_SEND.search(texto):
        slug = _lista_do_match(_RE_SEND.search(texto))
        return _enviar_para_telegram(slug, texto)

    # Contagem (antes da leitura, que casaria com "lista de compras?")
    match_count = _RE_COUNT.search(texto)
    if match_count:
        slug = _lista_do_match(match_count)
        total = count(slug)
        if total == 0:
            return f"A lista de {slug} está vazia."
        return f"Tem {_contagem_extenso(total)} itens na lista de {slug}."

    # Limpar
    match_clear = _RE_CLEAR.search(texto)
    if match_clear:
        slug = _lista_do_match(match_clear)
        total = clear_list(slug)
        if total == 0:
            return f"A lista de {slug} já estava vazia."
        return f"Limpei a lista de {slug}. Tirei {_contagem_extenso(total)} itens."

    # Marcar como comprado/feito
    match_check = _RE_CHECK.search(texto)
    if match_check:
        dados = match_check.groupdict()
        slug = _lista_do_match(match_check)
        alvos = split_items(dados.get("itens") or dados.get("itens2") or "")
        marcados: List[str] = []
        for alvo in alvos:
            marcados.extend(check_items(slug, alvo))
        if not marcados:
            return f"Não achei {_juntar(alvos) or 'esse item'} na lista de {slug}."
        return f"Pronto, marquei {_juntar(marcados)} como resolvido."

    # Remover
    match_remove = _RE_REMOVE.search(texto)
    if match_remove:
        slug = _lista_do_match(match_remove)
        alvos = split_items(match_remove.group("itens"))
        removidos: List[str] = []
        for alvo in alvos:
            removidos.extend(remove_items(slug, alvo))
        if not removidos:
            return f"Não achei {_juntar(alvos) or 'esse item'} na lista de {slug}."
        return f"Tirei {_juntar(removidos)} da lista de {slug}."

    # Adicionar
    match_add = _RE_ADD.search(texto)
    if match_add:
        slug = _lista_do_match(match_add)
        itens = split_items(match_add.group("itens"))
        adicionados, repetidos = add_items(slug, itens)
        return _resposta_adicao(adicionados, repetidos, slug)

    # Ler
    if _RE_READ.search(texto):
        slug = _lista_do_match(_RE_READ.search(texto))
        return speak_list(slug)

    return None


def _enviar_para_telegram(slug: str, texto: str) -> Any:
    """Envia a lista pelo canal remoto; falha explícita se o canal não existe."""
    from refatored import telegram_bot

    corpo = format_for_telegram(slug)
    destinos = sorted(telegram_bot.ALLOWED_CHAT_IDS)
    if not telegram_bot.TELEGRAM_ENABLED or not destinos:
        return SpokenError(
            "Ainda não tenho o Telegram configurado, então não consigo mandar a lista."
        )

    enviados = sum(1 for chat in destinos if telegram_bot.send_message(chat, corpo))
    if not enviados:
        return SpokenError("Não consegui mandar a lista no Telegram agora.")
    return f"Mandei a lista de {slug} no seu Telegram."


def handle_list_command(mensagem: str) -> Optional[str]:
    """Alias mantido para leitura no roteador (mesmo nome dos outros domínios)."""
    return parse_lists_local(mensagem)


# ==========================================
# COMANDOS DO TELEGRAM
# ==========================================

def _cmd_lista(chat_id: str, argumentos: str, _contexto: Dict[str, Any]) -> str:
    """
    `/lista` (todas) · `/lista compras` · `/lista add leite, pão` · `/lista limpar compras`
    """
    texto = (argumentos or "").strip()
    if not texto:
        return format_all_for_telegram()

    partes = texto.split(None, 1)
    primeiro = normalize_item(partes[0])
    resto = partes[1] if len(partes) > 1 else ""

    if primeiro in ("add", "adicionar", "adiciona", "+"):
        itens = split_items(resto)
        if not itens:
            return "Manda assim: /lista add leite, pão, café"
        adicionados, repetidos = add_items(
            DEFAULT_LIST, itens, added_by=f"telegram:{chat_id}", source="telegram"
        )
        if not adicionados:
            return "Esses itens já estão na lista."
        return f"✅ Adicionei: {_juntar(adicionados)}."

    if primeiro in ("limpar", "limpa", "zerar"):
        alvo = resolve_list(resto)
        total = clear_list(alvo)
        return f"🧹 Lista de {alvo} limpa ({total} item(ns))."

    if primeiro in ("tirar", "tira", "remove", "remover", "-"):
        # Aceita "/lista remover leite" e "/lista remover leite da tarefas"
        slug = DEFAULT_LIST
        alvo = resto
        com_lista = re.search(r"^(?P<item>.+?)\s+(?:da|do|de)\s+(?P<lista>\w+)$", resto, re.I)
        if com_lista:
            alvo = com_lista.group("item")
            slug = resolve_list(com_lista.group("lista"))
        removidos = remove_items(slug, alvo)
        if not removidos:
            return "Não achei esse item na lista."
        return f"🗑️ Tirei: {_juntar(removidos)}."

    return format_for_telegram(resolve_list(primeiro))


def register_telegram_commands() -> None:
    """Registra `/lista` no canal remoto (idempotente)."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_command("lista", _cmd_lista)
        logger.debug("Comando /lista registrado no Telegram.")
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar /lista: %s", exc)


# ==========================================
# DIAGNÓSTICO
# ==========================================

def _selftest() -> int:
    ensure_lists()
    for slug in ("compras", "tarefas"):
        pendentes = items(slug)
        print(f"{slug:<10} {len(pendentes)} item(ns) pendente(s)")
        for item in pendentes:
            print(f"  ☐ {item['item_text']}")
    print(f"espelhamento HA: {'ativo → ' + TODO_DEVICE if _todo_device_is_valid() else 'desativado'}")
    print("selftest ok")
    return 0


if __name__ == "__main__":
    import sys

    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    if "--add" in sys.argv:
        indice = sys.argv.index("--add")
        textos = sys.argv[indice + 1:]
        adicionados, repetidos = add_items(DEFAULT_LIST, split_items(" ".join(textos)))
        print(f"adicionados: {adicionados} | repetidos: {repetidos}")
    raise SystemExit(_selftest())
