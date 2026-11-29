"""Modo Cozinha: receita guiada por voz, mãos ocupadas (#4).

Três decisões de projeto:

1. **Receita vem de arquivo, depois da Memória da Casa — nunca da LLM.** Um bolo com
   "200 g de sal" inventado é pior do que "não tenho essa receita salva". O arquivo
   manda (`config/recipes.json`); a Memória da Casa cobre receitas que o usuário já
   anotou por voz.
2. **Navegação é 100% local e stateful.** "próximo", "repete", "volta" casam só com
   sessão ativa, então não roubam "próxima música" do player nem viram conversa.
   Zero token por passo — é o ponto do feature.
3. **Uma sessão por aparelho, com TTL longo (2 h).** Cozinhar demora; a janela de
   conversa de 3 minutos não serve. A sessão vive em RAM e morre no restart, igual
   aos timers — sem estado fantasma no banco.
"""

import os
import re
import json
import time
import logging
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from refatored.command_result import SpokenError

logger = logging.getLogger(__name__)


def _flag(nome: str, padrao: str = "1") -> bool:
    return (os.getenv(nome, padrao) or padrao).strip().lower() in ("1", "true", "yes", "on")


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
RECIPES_FILE = Path(
    (os.getenv("KITCHEN_RECIPES_FILE") or "").strip()
    or (_PROJECT_ROOT / "config" / "recipes.json")
)

ENABLED = _flag("KITCHEN_ENABLED", "1")
TTL_MINUTES = max(1, int(os.getenv("KITCHEN_TTL_MINUTES", "120") or 120))
MAX_STEP_CHARS = max(80, int(os.getenv("KITCHEN_MAX_STEP_CHARS", "600") or 600))
MAX_RECIPE_STEPS = 40
MAX_INGREDIENTS = 40


# ==========================================
# TEXTO
# ==========================================

def _strip_accents(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def normalize(texto: str) -> str:
    """Minúsculas, sem acento e com espaço único (chave de comparação)."""
    return re.sub(r"\s+", " ", _strip_accents(texto).strip().lower())


def slugify(texto: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", normalize(texto)).strip("-")


# ==========================================
# BANCO DE RECEITAS (arquivo → Memória da Casa)
# ==========================================

def load_recipes(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """
    Lê `config/recipes.json`. Arquivo ausente é normal; inválido gera WARNING e o
    módulo segue vazio — receita mal escrita não pode derrubar a Aurora.
    """
    alvo = Path(path) if path is not None else RECIPES_FILE
    if not alvo.exists():
        logger.debug("Sem arquivo de receitas em %s.", alvo)
        return {}

    try:
        dados = json.loads(alvo.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Arquivo de receitas inválido em %s: %s", alvo, exc)
        return {}

    receitas = dados.get("recipes", dados) if isinstance(dados, dict) else {}
    if not isinstance(receitas, dict):
        logger.warning("Arquivo de receitas sem o mapa 'recipes': %s", alvo)
        return {}

    limpas: Dict[str, Dict[str, Any]] = {}
    for slug, definicao in receitas.items():
        if not isinstance(definicao, dict):
            continue
        chave = slugify(slug) or slugify(str(definicao.get("name") or ""))
        if not chave:
            continue
        ingredientes = [
            re.sub(r"\s+", " ", str(item)).strip()
            for item in (definicao.get("ingredients") or [])
            if str(item).strip()
        ]
        passos = [
            re.sub(r"\s+", " ", str(item)).strip()[:MAX_STEP_CHARS]
            for item in (definicao.get("steps") or [])
            if str(item).strip()
        ]
        if not passos:
            logger.warning("Receita '%s' sem passos; ignorada.", chave)
            continue
        limpas[chave] = {
            "slug": chave,
            "name": str(definicao.get("name") or slug).strip(),
            "ingredients": ingredientes[:MAX_INGREDIENTS],
            "steps": passos[:MAX_RECIPE_STEPS],
            "servings": definicao.get("servings"),
        }
    return limpas


def _from_memory(termo: str) -> Optional[Dict[str, Any]]:
    """
    Fallback: receita anotada na Memória da Casa.

    A memória devolve texto livre, não JSON — então a receita é usada como **um
    passo** ("a receita que você salvou diz ...") em vez de fingir uma estrutura que
    não existe.
    """
    try:
        from refatored.memory_store import memory_store

        achados = memory_store.search(
            f"receita {termo}", top_k=3, owner_chat_id=_dono_do_turno()
        ) or []
    except Exception as exc:
        logger.debug("Memória da Casa indisponível para receitas: %s", exc)
        return None

    for achado in achados:
        if "receita" in normalize(achado):
            logger.info("Receita '%s' encontrada na Memória da Casa.", termo)
            return {
                "slug": f"memoria-{slugify(termo)}",
                "name": f"Receita de {termo}",
                "ingredients": [],
                "steps": [str(achado).strip()[:MAX_STEP_CHARS]],
                "servings": None,
                "source": "memory",
            }
    return None


def find_recipe(termo: str, recipes: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """
    Acha a receita por slug, nome ou trecho do nome — e, por último, na Memória.

    "bolo de cenoura", "cenoura" e "bolo-de-cenoura" chegam na mesma receita.
    """
    chave = normalize(termo)
    if not chave:
        return None

    disponiveis = recipes if recipes is not None else load_recipes()
    if chave in disponiveis:
        return disponiveis[chave]

    alvo = slugify(termo)
    if alvo in disponiveis:
        return disponiveis[alvo]

    for slug, receita in disponiveis.items():
        nome = normalize(receita.get("name") or "")
        if chave == nome or chave in nome or nome in chave or alvo in slug:
            return receita

    return _from_memory(termo)


# ==========================================
# SESSÃO
# ==========================================

class KitchenSession:
    """Receita aberta, passo atual e prazo de validade (TTL renovado a cada comando)."""

    def __init__(self, recipe: Dict[str, Any], ttl_minutes: Optional[int] = None) -> None:
        self.recipe = recipe
        self.index = 0
        self.opened_at = datetime.now()
        self.last_touch = time.monotonic()
        self.ttl_seconds = (ttl_minutes or TTL_MINUTES) * 60
        self.turnos = 0

    # -------------------------------------------------- estado
    @property
    def title(self) -> str:
        return str(self.recipe.get("name") or self.recipe.get("slug") or "a receita")

    @property
    def steps(self) -> List[str]:
        return list(self.recipe.get("steps") or [])

    @property
    def ingredients(self) -> List[str]:
        return list(self.recipe.get("ingredients") or [])

    def expired(self) -> bool:
        return (time.monotonic() - self.last_touch) > self.ttl_seconds

    def touch(self) -> None:
        self.last_touch = time.monotonic()
        self.turnos += 1

    def total_steps(self) -> int:
        return len(self.steps)

    def current_step(self) -> str:
        passos = self.steps
        if not passos:
            return ""
        return passos[max(0, min(self.index, len(passos) - 1))]

    # -------------------------------------------------- texto falado
    def step_message(self) -> str:
        passos = self.steps
        if not passos:
            return f"A receita {self.title} está sem passos."
        numero = self.index + 1
        return f"Passo {numero} de {len(passos)}: {self.current_step()}"

    def ingredients_message(self) -> str:
        itens = self.ingredients
        if not itens:
            if self.recipe.get("source") == "memory":
                return "A receita que você salvou na memória não tem ingredientes separados."
            return f"A receita {self.title} está sem ingredientes cadastrados."
        if len(itens) == 1:
            return f"Ingredientes de {self.title}: {itens[0]}."
        corpo = "; ".join(itens[:-1]) + f" e {itens[-1]}"
        return f"Ingredientes de {self.title}: {corpo}."

    def overview_message(self) -> str:
        total = self.total_steps()
        if total == 1:
            return f"{self.title} tem um passo só. Quer que eu leia?"
        return (
            f"{self.title}: {total} passos"
            + (f" e {len(self.ingredients)} ingredientes" if self.ingredients else "")
            + ". Diga próximo, repete ou ingredientes."
        )


_sessao: Optional[KitchenSession] = None


def active() -> bool:
    """Existe uma receita aberta e ainda válida?"""
    if _sessao is None:
        return False
    if _sessao.expired():
        logger.info("Sessão de cozinha expirou após %d minuto(s).", TTL_MINUTES)
        close()
        return False
    return True


def current() -> Optional[KitchenSession]:
    return _sessao if active() else None


def open_session(recipe: Dict[str, Any], ttl_minutes: Optional[int] = None) -> KitchenSession:
    """Abre (ou substitui) a sessão de cozinha."""
    global _sessao
    _sessao = KitchenSession(recipe, ttl_minutes=ttl_minutes)
    logger.info(
        "Modo cozinha aberto: '%s' (%d passos).", _sessao.title, _sessao.total_steps()
    )
    return _sessao


def close() -> bool:
    """Encerra a sessão. True se havia algo aberto."""
    global _sessao
    havia = _sessao is not None
    _sessao = None
    if havia:
        logger.info("Modo cozinha encerrado.")
    return havia


# ==========================================
# VOZ (fast-path)
# ==========================================

_RE_ABRIR = re.compile(
    r"^(?:aurora[,\s]+)?(?:vamos\s+(?:fazer|preparar|cozinhar)|bora\s+(?:fazer|preparar)|"
    r"abre|abrir|começa(?:r)?|inicia(?:r)?|entra(?:r)?\s+no\s+modo\s+cozinha|modo\s+cozinha)"
    r"\s+(?:a\s+|o\s+)?(?:receita\s+)?(?:de\s+|do\s+|da\s+)?(?P<receita>[a-zà-ú0-9 ]+?)"
    r"(?:\s+comigo)?\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_SAIR = re.compile(
    r"^(?:aurora[,\s]+)?(?:sai(?:r)?|sair\s+do\s+modo\s+cozinha|encerra(?:r)?|fecha(?:r)?|"
    r"para(?:r)?\s+o\s+modo\s+cozinha|chega\s+de\s+receita|acabou\s+a\s+receita)"
    r"\s*(?:do\s+modo\s+cozinha|a\s+receita|da\s+receita)?\s*[.!?]*$",
    re.IGNORECASE,
)

# "próximo" é do player de música quando vem com música/faixa/canção: o lookahead
# negativo é o que impede o modo cozinha de roubar o comando do player.
_RE_PROXIMO = re.compile(
    r"^(?:aurora[,\s]+)?(?:pr[óo]xim[oa]|avan[çc]a(?:r)?|continua(?:r)?|segue|seguir)"
    r"(?:\s+(?:passo|etapa))?(?!\s+(?:m[úu]sica|faixa|can[çc][ãa]o))\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_REPETE = re.compile(
    r"^(?:aurora[,\s]+)?(?:repete|repetir|de\s+novo|outra\s+vez|como\s+[ée]\s+que\s+[ée]|"
    r"repete\s+o\s+passo|le(?:ia)?\s+de\s+novo)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_VOLTA = re.compile(
    r"^(?:aurora[,\s]+)?(?:volta(?:r)?|anterior|volta\s+um\s+passo|passo\s+anterior)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_INGREDIENTES = re.compile(
    r"^(?:aurora[,\s]+)?(?:quais\s+(?:s[ãa]o\s+)?os\s+ingredientes|os\s+ingredientes|"
    r"ingredientes|o\s+que\s+vai\s+na\s+receita|quais\s+os\s+ingredientes)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_ONDE = re.compile(
    r"^(?:aurora[,\s]+)?(?:onde\s+(?:eu\s+)?(?:estou|parei|t[ôo])|em\s+que\s+passo\s+(?:eu\s+)?"
    r"estou|que\s+passo\s+[ée]\s+esse|em\s+que\s+p[ée]\s+eu\s+estou)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_QUANTOS_PASSOS = re.compile(
    r"^(?:aurora[,\s]+)?(?:quantos\s+passos|quais\s+os\s+passos|quais\s+s[ãa]o\s+os\s+passos|"
    r"o\s+que\s+falta|quanto\s+falta\s+pra\s+receita)\s*[.!?]*$",
    re.IGNORECASE,
)


def _limpar_receita(nome: str) -> str:
    """Tira o que a pessoa fala em volta do nome ("uma receita de bolo de cenoura")."""
    limpo = re.sub(r"^(?:uma|um|a|o)\s+", "", normalize(nome))
    limpo = re.sub(r"^(?:receita|bolo|doce|prato)\s+de\s+", "", limpo) if limpo.startswith(
        ("receita de", "doce de", "prato de")
    ) else limpo
    return re.sub(r"\s+", " ", limpo).strip()


def _abrir(termo: str) -> Union[str, SpokenError]:
    receita = find_recipe(termo)
    if receita is None:
        return SpokenError(
            f"Não tenho a receita de {termo.strip()} salva. "
            "Ela pode ficar no config/recipes.json ou anotada na memória da casa."
        )
    sessao = open_session(receita)
    return f"{sessao.overview_message()} {sessao.step_message()}"




def _dono_do_turno():
    """Chat de quem está falando (None na voz da casa)."""
    try:
        from refatored import identity

        return identity.current_chat()
    except Exception:  # pragma: no cover
        return None

def parse_kitchen_local(mensagem: str) -> Union[str, SpokenError, None]:
    """
    Comandos do modo cozinha no fast-path local.

    Devolve a fala, `SpokenError` quando a intenção existe mas falhou, e None quando a
    frase não é deste domínio (vai seguir para os outros parsers).
    """
    if not ENABLED or not mensagem:
        return None

    texto = mensagem.strip()
    if not texto or texto.endswith("?"):
        # "quais são os ingredientes?" é comando, não pergunta de conversa.
        if texto.endswith("?") and active() and _RE_INGREDIENTES.match(texto):
            sessao = current()
            if sessao is not None:
                sessao.touch()
                return sessao.ingredients_message()
        if texto.endswith("?"):
            return None

    sessao = current()

    if _RE_SAIR.match(texto):
        if close():
            return "Beleza, saí do modo cozinha. Bom apetite!"
        return "Não estava com nenhuma receita aberta."

    if _RE_ABRIR.match(texto):
        match_abrir = _RE_ABRIR.match(texto)
        termo = _limpar_receita(match_abrir.group("receita") if match_abrir else "")
        if not termo:
            return None
        return _abrir(termo)

    if sessao is None:
        return None

    if _RE_PROXIMO.match(texto):
        sessao.touch()
        if sessao.index + 1 >= sessao.total_steps():
            return f"Esse era o último passo de {sessao.title}. Quer sair do modo cozinha?"
        sessao.index += 1
        return sessao.step_message()

    if _RE_REPETE.match(texto):
        sessao.touch()
        return sessao.step_message()

    if _RE_VOLTA.match(texto):
        sessao.touch()
        if sessao.index == 0:
            return f"Esse já é o primeiro passo de {sessao.title}. {sessao.step_message()}"
        sessao.index -= 1
        return sessao.step_message()

    if _RE_INGREDIENTES.match(texto):
        sessao.touch()
        return sessao.ingredients_message()

    if _RE_ONDE.match(texto):
        sessao.touch()
        return sessao.step_message()

    if _RE_QUANTOS_PASSOS.match(texto):
        sessao.touch()
        return (
            f"{sessao.title} tem {sessao.total_steps()} passos. "
            f"Faltam {max(0, sessao.total_steps() - sessao.index - 1)} depois deste."
            if sessao.total_steps() > 1
            else f"{sessao.title} tem um passo só."
        )

    return None


# ==========================================
# DIAGNÓSTICO
# ==========================================

def status() -> Dict[str, Any]:
    """Resumo para /status e para o selftest (não abre sessão)."""
    receitas = load_recipes()
    sessao = current()
    return {
        "enabled": ENABLED,
        "recipes": len(receitas),
        "file": str(RECIPES_FILE),
        "open": sessao.title if sessao else None,
        "step": (sessao.index + 1) if sessao else None,
        "ttl_minutes": TTL_MINUTES,
    }


def start() -> bool:
    """Loga no boot quantas receitas estão disponíveis."""
    if not ENABLED:
        logger.info("Modo cozinha desligado por configuração (KITCHEN_ENABLED=0).")
        return False
    receitas = load_recipes()
    if receitas:
        logger.info(
            "Modo cozinha pronto: %d receita(s) em %s.", len(receitas), RECIPES_FILE.name
        )
    else:
        logger.info(
            "Modo cozinha sem receitas em %s (o arquivo é opcional; a Memória da Casa "
            "cobre o que já foi anotado).",
            RECIPES_FILE.name,
        )
    return True


def _selftest() -> int:
    info = status()
    print(f"modo cozinha: {'ativo' if info['enabled'] else 'desligado'}")
    print(f"arquivo: {info['file']} ({info['recipes']} receita(s))")
    print(f"TTL da sessão: {info['ttl_minutes']} min · passo máx: {MAX_STEP_CHARS} chars")
    receitas = load_recipes()
    for slug, receita in receitas.items():
        print(f"  {slug:<20} {receita['name']} — {len(receita['steps'])} passos")
    if info["open"]:
        print(f"sessão aberta: {info['open']} (passo {info['step']})")
    print("selftest ok")
    return 0


def _cli(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="kitchen", description="Modo cozinha")
    parser.add_argument("--selftest", action="store_true", help="lista receitas e ajustes")
    parser.add_argument("--open", metavar="RECEITA", help="abre a receita e mostra o passo 1")
    parser.add_argument("--say", metavar="FRASE", help="interpreta a frase sem sessão nova")
    args = parser.parse_args(argv)

    if args.open:
        resposta = _abrir(args.open)
        print(resposta)
        return 0

    if args.say:
        resposta = parse_kitchen_local(args.say)
        print(resposta if resposta is not None else "não reconheci um comando de cozinha")
        return 0

    return _selftest()


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(_cli())
