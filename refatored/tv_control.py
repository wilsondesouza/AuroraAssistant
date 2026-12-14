"""
Controle da TV da sala (F4.5) — volume, navegação, teclas e sintonia de canais.

Usa a integração `androidtv_remote` do Home Assistant, que expõe duas entidades:

- `remote.<tv>`       → `remote.send_command` (teclas: DPAD, VOLUME, dígitos, ENTER);
- `media_player.<tv>` → `media_player.volume_*` e `media_player.play_media`.

Ligar/desligar e abrir apps continuam com as automações que já existem; aqui entra o
que faltava: **volume, navegação e sintonia de canal**.

## Por que a sintonia é feita no controle, e não no `play_media`

O `androidtv_remote` **não tem API de canal**. O código da integração
(`components/androidtv_remote/media_player.py`) mostra o que `media_content_type:
channel` faz de verdade:

```python
if media_type == MediaType.CHANNEL:
    if not media_id.isnumeric():
        raise HomeAssistantError(...)          # só aceita inteiro, por isso
    self._channel_set_task = asyncio.create_task(self._send_key_commands(list(media_id)))
```

Ou seja: ele digita os dígitos (0,1 s entre eles) e **não aperta nada no fim** — nem
ENTER. É por isso que um canal inteiro "não existe" no ar: a TV tem 13.1, 13.2, 13.3, e
quem só digita `13` fica no canal virtual sem entrar no subcanal.

A solução desta casa, validada no uso real, é uma **sequência de sintonia**:

```
dígitos do canal  +  N × DPAD_UP     (N = número do subcanal: .1 → 1 seta, .2 → 2, ...)
```

Falar "canal 13" ou "põe na Record" produz a mesma sequência: `1`, `3`, `DPAD_UP`.
Para 8.2 (`RBI TV (2)`): `8`, `DPAD_UP`, `DPAD_UP`.

Tudo sai por `remote.send_command`, um caminho só, com pausa entre as teclas — a TV
perde tecla quando a sequência vai colada. Quem quiser reproduzir o comando duplo pelo
`media_player` (o caminho documentado, mesmo efeito) usa `AURORA_TV_CANAL_MODO=channel`.

**Limite honesto:** o `media_player` do `androidtv_remote` é `assumed_state = True` — ele
não informa em que canal a TV está. A Aurora não pode conferir o resultado; por isso a
sintonia é determinística (número fixo de setas, configurável) e existe o comando de
correção "sobe/desce o subcanal", para o ajuste fino ficar a uma frase de distância.
"""

import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from refatored import tv_channels
from refatored.command_result import SpokenError
from refatored.home_assistant import (
    chamar_servico_ha,
    fetch_all_states,
    read_entity_state,
)

logger = logging.getLogger(__name__)

# Entidades explícitas no `.env` do Orange Pi; sem elas, a descoberta usa os atributos
# da própria integração (`current_activity` no remote, `app_id` no media_player).
REMOTE_ENV = "AURORA_TV_REMOTE"
MEDIA_PLAYER_ENV = "AURORA_TV_MEDIA_PLAYER"
MODO_ENV = "AURORA_TV_CANAL_MODO"
CONFIRMAR_ENV = "AURORA_TV_TECLA_CONFIRMAR"
TECLA_SUBCANAL_ENV = "AURORA_TV_TECLA_SUBCANAL"
SETA_ENV = "AURORA_TV_SETA_SUBCANAL"  # nome antigo, ainda aceito
PASSOS_ENV = "AURORA_TV_PASSOS_SUBCANAL"
RECEITA_ENV = "AURORA_TV_SINTONIA"  # arquivo com a receita calibrada
RECEITA_PADRAO = "config/tv_sintonia.json"
LIVE_ENV = "AURORA_TV_LIVE_APP"
AVISO_APP_ENV = "AURORA_TV_AVISAR_APP"

PAUSA_ENTRE_TECLAS = 0.35  # dígitos
PAUSA_ENTRE_SETAS = 0.25  # setas do subcanal

# Apps em que o número do canal não entra: a TV está em streaming, não no TV Live.
RE_APP_STREAMING = re.compile(
    r"(netflix|youtube|prime\s*video|disney|globoplay|spotify|hbo|max|paramount|"
    r"deezer|plex|kodi|twitch|crunchyroll|apple\s*tv)",
    re.IGNORECASE,
)

# Teclas do `remote.send_command`, exatamente como a doc nomeia.
TECLAS_NAVEGACAO = {
    "cima": "DPAD_UP",
    "sobe": "DPAD_UP",
    "desce": "DPAD_DOWN",
    "baixo": "DPAD_DOWN",
    "esquerda": "DPAD_LEFT",
    "direita": "DPAD_RIGHT",
    "ok": "DPAD_CENTER",
    "confirma": "DPAD_CENTER",
    "confirmar": "DPAD_CENTER",
    "seleciona": "DPAD_CENTER",
    "volta": "BACK",
    "retorna": "BACK",
    "home": "HOME",
    "inicio": "HOME",
    "menu": "MENU",
    "guia": "GUIDE",
    "info": "INFO",
    "sair": "EXPLORER",
}
TECLAS_MIDIA = {
    "play": "MEDIA_PLAY",
    "pausa": "MEDIA_PAUSE",
    "pause": "MEDIA_PAUSE",
    "play pausa": "MEDIA_PLAY_PAUSE",
    "proximo": "MEDIA_NEXT",
    "anterior": "MEDIA_PREVIOUS",
    "avanca": "MEDIA_FAST_FORWARD",
    "retrocede": "MEDIA_REWIND",
}

# Números falados → inteiro (o reconhecimento costuma devolver dígito, mas nem sempre).
NUMEROS_FALADOS = {
    "zero": 0, "um": 1, "dois": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6,
    "sete": 7, "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12, "treze": 13,
    "quatorze": 14, "catorze": 14, "quinze": 15, "dezesseis": 16, "dezasseis": 16,
    "dezessete": 17, "dezoito": 18, "dezenove": 19, "vinte": 20, "trinta": 30,
    "quarenta": 40, "cinquenta": 50, "sessenta": 60, "setenta": 70, "oitenta": 80,
    "noventa": 90, "cem": 100,
}

_RE_TV = re.compile(r"\b(tv|televisao|televisão|televisor|telezinho)\b", re.IGNORECASE)


def _norm(texto: str) -> str:
    """Minúsculas, sem acento e com espaços normalizados (comparação de fala)."""
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", (texto or "").lower()) if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"\s+", " ", sem_acento).strip()


# ==========================================
# ENTIDADES
# ==========================================

def _por_atributo(states: Dict[str, Dict[str, Any]], dominio: str, atributo: str) -> Optional[str]:
    """Entidade cujo estado traz o atributo da integração (sinal mais confiável)."""
    candidatos = [
        entidade
        for entidade, dados in (states or {}).items()
        if entidade.startswith(f"{dominio}.")
        and atributo in (dados.get("attributes") or {})
    ]
    if not candidatos:
        return None
    # Preferência pela sala, depois pela ordem alfabética (estável entre execuções).
    candidatos.sort(key=lambda e: (0 if "sala" in e else 1, e))
    return candidatos[0]


def _por_nome(states: Dict[str, Dict[str, Any]], dominio: str) -> Optional[str]:
    candidatos = []
    for entidade, dados in (states or {}).items():
        if not entidade.startswith(f"{dominio}."):
            continue
        apelido = _norm(str((dados.get("attributes") or {}).get("friendly_name", "")))
        if "tv" in entidade or "televis" in apelido or "sala" in entidade:
            candidatos.append(entidade)
    candidatos.sort(key=lambda e: (0 if "sala" in e else 1, e))
    return candidatos[0] if candidatos else None


def entidades() -> Tuple[Optional[str], Optional[str]]:
    """
    `(remote, media_player)` da TV da sala.

    Ordem: `.env` (explícito) → atributo da integração → nome/apelido. Devolve
    `(None, None)` quando não acha nada, e quem chamou explica em vez de adivinhar.
    """
    remoto = (os.getenv(REMOTE_ENV) or "").strip() or None
    player = (os.getenv(MEDIA_PLAYER_ENV) or "").strip() or None
    if remoto and player:
        return remoto, player

    states = fetch_all_states() or {}
    remoto = remoto or _por_atributo(states, "remote", "current_activity") or _por_nome(states, "remote")
    player = player or _por_atributo(states, "media_player", "app_id") or _por_nome(states, "media_player")
    return remoto, player


def _enviar_teclas(remoto: Optional[str], teclas: List[str], pausa: float = PAUSA_ENTRE_TECLAS) -> Tuple[bool, str]:
    """Manda teclas em sequência (com pausa entre elas); para na primeira falha."""
    if not remoto:
        return False, "não achei o controle da TV no Home Assistant"
    for indice, tecla in enumerate(teclas):
        ok, detalhe = chamar_servico_ha("remote", "send_command", {"entity_id": remoto, "command": tecla})
        if not ok:
            return False, detalhe or f"a TV recusou a tecla {tecla}"
        if indice < len(teclas) - 1 and pausa > 0:
            time.sleep(pausa)
    return True, ""


# ==========================================
# SINTONIA DE CANAL
# ==========================================

# Teclas que fazem sentido como "próximo/anterior canal" — a lista branca é explícita
# porque valor errado aqui já causou um mistério de uma tarde inteira: `CHANNEL_UP` era
# trocado por `DPAD_UP` em silêncio e o teste do usuário não testava o que ele pediu.
TECLAS_SUBCANAL_VALIDAS = (
    "CHANNEL_UP",
    "CHANNEL_DOWN",
    "DPAD_UP",
    "DPAD_DOWN",
    "MEDIA_NEXT",
    "MEDIA_PREVIOUS",
)
CONFIRMAR_VALIDAS = ("DPAD_CENTER", "ENTER", "NONE")

_avisos_receita: set = set()


def _arquivo_receita() -> Path:
    """Arquivo da receita calibrada (`AURORA_TV_SINTONIA` ou `config/tv_sintonia.json`)."""
    bruto = (os.getenv(RECEITA_ENV) or "").strip()
    if bruto:
        return Path(bruto).expanduser()
    return Path(__file__).resolve().parent.parent / RECEITA_PADRAO


def _ler_receita() -> Dict[str, Any]:
    """Receita salva pela calibração (JSON). Ausente ou ilegível = receita vazia."""
    arquivo = _arquivo_receita()
    if not arquivo.exists():
        return {}
    try:
        dados = json.loads(arquivo.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Receita de sintonia ilegível (%s): %s", arquivo, exc)
        return {}
    return dados if isinstance(dados, dict) else {}


def receita() -> Dict[str, Any]:
    """
    Receita em uso, na ordem: `.env` → arquivo calibrado → padrão.

    Cada TV precisa de uma combinação diferente de "confirmar o número digitado" e
    "andar um subcanal". Como o `androidtv_remote` não informa em que canal a TV está
    (`assumed_state`), essa receita é o que substitui a leitura de estado.
    """
    salva = _ler_receita()

    confirmar = (
        os.getenv(CONFIRMAR_ENV)
        or salva.get("tecla_confirmar")
        or "DPAD_CENTER"
    )
    confirmar = str(confirmar).strip().upper()
    if confirmar not in CONFIRMAR_VALIDAS:
        if "confirmar" not in _avisos_receita:
            _avisos_receita.add("confirmar")
            logger.warning(
                "AURORA_TV_TECLA_CONFIRMAR='%s' não existe; use %s. Continuo com DPAD_CENTER.",
                confirmar,
                " ou ".join(CONFIRMAR_VALIDAS),
            )
        confirmar = "DPAD_CENTER"

    # `AURORA_TV_TECLA_SUBCANAL` é o nome novo; o antigo `AURORA_TV_SETA_SUBCANAL` segue
    # valendo para não quebrar `.env` já escrito.
    subcanal = (
        os.getenv(TECLA_SUBCANAL_ENV)
        or os.getenv(SETA_ENV)
        or salva.get("tecla_subcanal")
        or "CHANNEL_UP"
    )
    subcanal = str(subcanal).strip().upper()
    if subcanal not in TECLAS_SUBCANAL_VALIDAS:
        if "subcanal" not in _avisos_receita:
            _avisos_receita.add("subcanal")
            logger.warning(
                "Tecla de subcanal '%s' não existe; use uma de %s. Continuo com CHANNEL_UP.",
                subcanal,
                ", ".join(TECLAS_SUBCANAL_VALIDAS),
            )
        subcanal = "CHANNEL_UP"

    # Padrão `sub`: confirmar o número deixa a TV no canal virtual e **cada** toque entra
    # um subcanal — então `13.1` precisa de um toque. Foi o comportamento medido na TV da
    # casa: "13 e depois DPAD_UP" mostra 13.1. Se a sua TV já cair no .1 ao confirmar,
    # `AURORA_TV_PASSOS_SUBCANAL=auto` (ou a calibração) resolve.
    passos = os.getenv(PASSOS_ENV) or salva.get("passos") or "sub"
    passos = str(passos).strip().lower()

    return {
        "confirmar": confirmar,
        "subcanal": subcanal,
        "passos": passos,
        "pausa_digitos": PAUSA_ENTRE_TECLAS,
        "pausa_teclas": PAUSA_ENTRE_SETAS,
        "arquivo": str(_arquivo_receita()),
        "calibrada": bool(salva),
    }


def passos_subcanal(sub: int, configuracao: Optional[str] = None) -> int:
    """
    Quantas teclas de subcanal enviar depois de confirmar o número.

    - `sub` (**padrão**): confirmar o número para no canal virtual, então cada subcanal
      custa um toque — `.1` = 1 tecla, `.2` = 2, `.3` = 3, `.4` = 4;
    - `auto`: para TV em que confirmar já entra no `.1` — `.1` = 0 teclas, `.2` = 1...
    - um número: fixo.
    """
    regra = (configuracao if configuracao is not None else receita()["passos"]).strip().lower()
    if regra in ("auto", "subcanal1"):
        return max(0, min(9, int(sub) - 1))
    if regra.isdigit():
        return max(0, min(9, int(regra)))
    # "sub" e qualquer valor desconhecido caem na regra padrão (um toque por subcanal).
    return max(0, min(9, int(sub)))


def _app_atual() -> str:
    """Nome do app em primeiro plano, se o HA souber (só para o aviso de streaming)."""
    dados = estado_tv()
    return str(dados.get("app") or "")


def _abrir_live() -> Tuple[bool, str]:
    """
    Abre o app de TV ao vivo antes de digitar, quando `AURORA_TV_LIVE_APP` está definido.

    Sem essa variável, a Aurora confia nas automações da casa (ou no app que já estiver
    aberto) e só avisa quando reconhece um app de streaming na frente.
    """
    app = (os.getenv(LIVE_ENV) or "").strip()
    if not app:
        return True, ""
    _, player = entidades()
    if not player:
        return False, "não achei o player da TV para abrir o app de TV ao vivo"
    return chamar_servico_ha(
        "media_player",
        "play_media",
        {"entity_id": player, "media_content_id": app, "media_content_type": "app"},
    )


def sintonizar(canal: int, sub: int = 1, nome: Optional[str] = None) -> Tuple[bool, str]:
    """
    Sintoniza `canal.sub` e devolve `(ok, fala)`.

    Sequência (`AURORA_TV_CANAL_MODO=sintonizar`, o padrão):

        dígitos do canal  +  tecla de confirmar  +  N teclas de subcanal

    A **confirmação é obrigatória**: digitar `13` no TV Live só mostra o número numa
    faixa na tela; sem confirmar, a próxima tecla descarta o número e o controle passa a
    andar a partir do canal que já estava sintonizado. Era exatamente esse o sintoma de
    "apareceu 13 e depois 34.1 / 4 e depois 34.2 / 11 e depois 34.3": o número nunca
    entrava e cada seta só avançava um canal na lista, sempre a partir do 34.

    Modos: `channel` faz o caminho documentado (`play_media` com o inteiro, que digita
    **sem** confirmar) e depois as teclas de subcanal — se o HA recusar, cai para a
    digitação com confirmação; `digitos` digita, confirma e não mexe no subcanal.
    """
    canal = int(canal)
    sub = max(1, int(sub or 1))
    remoto, player = entidades()
    modo = _norm(os.getenv(MODO_ENV) or "sintonizar")
    cfg = receita()
    passos = passos_subcanal(sub, cfg["passos"])

    # Dígitos + confirmação: sempre juntos. Separá-los é o bug que gerou o 34.1/34.2/34.3.
    teclas_digitacao = list(str(canal))
    if cfg["confirmar"] != "NONE":
        teclas_digitacao.append(cfg["confirmar"])

    abriu, detalhe_live = _abrir_live()
    if not abriu:
        logger.info("Não abri o app de TV ao vivo (%s); sigo com a sintonia.", detalhe_live)

    if modo == "channel" and player:
        ok, detalhe = chamar_servico_ha(
            "media_player",
            "play_media",
            {
                "entity_id": player,
                "media_content_id": canal,
                "media_content_type": "channel",
            },
        )
        if not ok:
            logger.info("play_media de canal falhou (%s); digitando pelo controle.", detalhe)
            ok, detalhe = _enviar_teclas(remoto, teclas_digitacao)
            if not ok:
                return False, detalhe
    else:
        ok, detalhe = _enviar_teclas(remoto, teclas_digitacao)
        if not ok:
            return False, detalhe

    logger.info(
        "Sintonizando %d.%d (%s) em %d passo(s): %s",
        canal,
        sub,
        modo,
        passos,
        " ".join(teclas_digitacao + [cfg["subcanal"]] * passos) if modo != "digitos" else " ".join(teclas_digitacao),
    )
    if modo != "digitos" and passos:
        # Respiro depois da confirmação: a TV precisa sintonizar antes de aceitar a tecla
        # que entra no subcanal.
        time.sleep(cfg["pausa_digitos"])
        ok, detalhe = _enviar_teclas(remoto, [cfg["subcanal"]] * passos, pausa=cfg["pausa_teclas"])
        if not ok:
            return False, detalhe

    fala = f"Coloquei no canal {canal}.{sub}"
    fala += f", {nome}." if nome else "."
    aviso = _aviso_app()
    return True, fala + (f" {aviso}" if aviso else "")


def _aviso_app() -> str:
    """
    Aviso curto quando a TV está num app de streaming.

    O `media_player` do `androidtv_remote` não informa o canal, mas informa o app — e é
    isso que costuma explicar "o número não entrou". Se `AURORA_TV_LIVE_APP` está
    configurado, a Aurora já abriu o app certo e não há o que avisar.
    """
    if (os.getenv(LIVE_ENV) or "").strip():
        return ""
    if _norm(os.getenv(AVISO_APP_ENV) or "1") in ("0", "nao", "não", "off", "false"):
        return ""
    app = _app_atual()
    if app and RE_APP_STREAMING.search(app):
        return f"(a TV estava no {app}: se o canal não entrar, saia do app e peça de novo.)"
    return ""


def mover_subcanal(direcao: int) -> Tuple[bool, str]:
    """Uma tecla para o lado pedido — correção fina quando a sintonia cai no vizinho."""
    remoto, _ = entidades()
    base = receita()["subcanal"]
    if direcao < 0:
        base = {
            "CHANNEL_UP": "CHANNEL_DOWN",
            "CHANNEL_DOWN": "CHANNEL_UP",
            "DPAD_UP": "DPAD_DOWN",
            "DPAD_DOWN": "DPAD_UP",
            "MEDIA_NEXT": "MEDIA_PREVIOUS",
            "MEDIA_PREVIOUS": "MEDIA_NEXT",
        }.get(base, base)
    ok, detalhe = _enviar_teclas(remoto, [base])
    if not ok:
        return False, detalhe
    lado = "próximo" if base in ("CHANNEL_UP", "DPAD_UP", "MEDIA_NEXT") else "anterior"
    return True, f"Fui para o subcanal {lado}."


# ==========================================
# VOLUME
# ==========================================

def _volume_absoluto(player: Optional[str], nivel: int) -> Tuple[bool, str]:
    """`volume_set` espera 0.0–1.0; a pessoa fala 0–100."""
    if not player:
        return False, "não achei o player da TV no Home Assistant"
    nivel = max(0, min(100, nivel))
    ok, detalhe = chamar_servico_ha(
        "media_player", "volume_set", {"entity_id": player, "volume_level": round(nivel / 100, 2)}
    )
    return (True, f"Volume da TV em {nivel} por cento.") if ok else (False, detalhe)


def _volume_mute(player: Optional[str], mudo: bool) -> Tuple[bool, str]:
    if not player:
        return False, "não achei o player da TV no Home Assistant"
    ok, detalhe = chamar_servico_ha(
        "media_player", "volume_mute", {"entity_id": player, "is_volume_muted": bool(mudo)}
    )
    if not ok:
        return False, detalhe
    return True, ("Silenciei a TV." if mudo else "Tirei o mudo da TV.")


def aumentar_volume(passos: int = 1) -> Tuple[bool, str]:
    _, player = entidades()
    if not player:
        return False, "não achei o player da TV no Home Assistant"
    for _ in range(max(1, passos)):
        ok, detalhe = chamar_servico_ha("media_player", "volume_up", {"entity_id": player})
        if not ok:
            return False, detalhe
    return True, "Aumentei o volume da TV."


def abaixar_volume(passos: int = 1) -> Tuple[bool, str]:
    _, player = entidades()
    if not player:
        return False, "não achei o player da TV no Home Assistant"
    for _ in range(max(1, passos)):
        ok, detalhe = chamar_servico_ha("media_player", "volume_down", {"entity_id": player})
        if not ok:
            return False, detalhe
    return True, "Abaixei o volume da TV."


def enviar_tecla(tecla: str) -> Tuple[bool, str]:
    remoto, _ = entidades()
    ok, detalhe = _enviar_teclas(remoto, [tecla])
    return (True, "") if ok else (False, detalhe)


def estado_tv() -> Dict[str, Any]:
    """Volume, mudo e app ativo — usado pelas respostas e pelo `conferir_aparelhos`."""
    _, player = entidades()
    dados = read_entity_state(player) if player else None
    if not dados:
        return {}
    atributos = dados.get("attributes") or {}
    nivel = atributos.get("volume_level")
    return {
        "estado": dados.get("state"),
        "volume": round(float(nivel) * 100) if isinstance(nivel, (int, float)) else None,
        "mudo": atributos.get("is_volume_muted"),
        "app": atributos.get("app_name") or atributos.get("app_id"),
        "entidade": player,
    }


# ==========================================
# PARSER LOCAL (pt-BR falado)
# ==========================================

_RE_SOBE = re.compile(
    r"\b(aumenta|aumente|aumentar|sobe|suba|subir|mais|avanca|avance)\b", re.IGNORECASE
)
_RE_DESCE = re.compile(
    r"\b(abaixa|abaixe|abaixar|baixa|baixe|baixar|desce|desca|descer|diminui|diminua|"
    r"diminuir|reduz|reduza|reduzir|menos)\b",
    re.IGNORECASE,
)
_RE_MUDO = re.compile(
    r"\b(mutar|muta|silencia|silenciar|tira\s+o\s+som|sem\s+som|mudo|desmuta|desmutar)\b",
    re.IGNORECASE,
)
_RE_VOLUME = re.compile(r"\b(volume|som)\b", re.IGNORECASE)
_RE_CANAL = re.compile(r"\b(canal|canais)\b", re.IGNORECASE)
_RE_SUBCANAL = re.compile(r"\b(subcanal|sub\s*canal)\b", re.IGNORECASE)
_RE_PROXIMO_CANAL = re.compile(r"\b(canal\s+(proximo|seguinte|de\s+cima)|proximo\s+canal)\b", re.IGNORECASE)
_RE_CANAL_ANTERIOR = re.compile(r"\b(canal\s+(anterior|de\s+baixo)|canal\s+pra\s+tras|volta\s+o\s+canal)\b", re.IGNORECASE)
_RE_IMPERATIVO = re.compile(
    r"\b(poe|poem|ponha|coloca|coloque|colocar|muda|mude|mudar|troca|troque|trocar|"
    r"bota|bote|botar|liga|ligue|ligar|vai|va|ir|sintoniza|sintonize|sintonizar|"
    r"deixa|deixe|abre|abra|passa|passe|quero\s+ver)\b",
    re.IGNORECASE,
)
_RE_TECLA = re.compile(
    r"\b(aperta|aperte|clica|clicar|pressiona|apertar|manda|tecla|abre|abrir|vai|vá)\s+"
    r"(?:(?:o|a|no|na|pra|para)\s+)*"
    r"(ok|confirmar?|voltar?|cima|baixo|desce|sobe|esquerda|direita|home|inicio|menu|guia|info)\b",
    re.IGNORECASE,
)
_RE_MIDIA = re.compile(r"\b(play|pausa|pause|play\s*pausa|continua\s+a\s+tv)\b", re.IGNORECASE)


def _passos(texto: str) -> int:
    """'aumenta três vezes' / 'sobe 5' → quantos passos."""
    numeral = re.search(r"\b(\d{1,2})\s*(?:vezes|passos|pontos|de\s+volume)?\b", _norm(texto))
    if numeral:
        return max(1, min(10, int(numeral.group(1))))
    falado = _numero_falado(_norm(texto).replace("da tv", "").replace("volume", ""))
    return max(1, min(10, falado)) if falado else 1


def _pede_tv(texto: str) -> bool:
    """A frase fala da TV? Sem isso, 'aumenta o volume' continua sendo o som da casa."""
    normalizado = _norm(texto)
    if _RE_TV.search(normalizado):
        return True
    # "canal" só existe na TV; navegação e mídia também só fazem sentido nela.
    return bool(
        _RE_CANAL.search(normalizado)
        or _RE_SUBCANAL.search(normalizado)
        or _RE_PROXIMO_CANAL.search(normalizado)
        or _RE_CANAL_ANTERIOR.search(normalizado)
        or _RE_TECLA.search(normalizado)
    )


def _numero_falado(texto: str) -> Optional[int]:
    """Soma palavras-número: 'vinte e um' → 21, 'treze' → 13."""
    total = 0
    achou = False
    for palavra in _norm(texto).split():
        if palavra in ("e", "ponto"):
            continue
        valor = NUMEROS_FALADOS.get(palavra)
        if valor is None:
            continue
        total += valor
        achou = True
    return total if achou else None


def _canal_numerico(texto: str) -> Optional[Tuple[int, int]]:
    """
    '13', '13.1', '13,1' ou 'canal treze ponto um' → (13, 1). Sem número, `None`.
    """
    limpo = _norm(texto)

    achado = re.search(r"\bcanal\s+(\d{1,3})(?:\s*(?:[.,]|ponto)\s*(\d{1,2}))?", limpo)
    if achado is None:
        achado = re.search(r"\b(\d{1,3})(?:\s*(?:[.,]|ponto)\s*(\d{1,2}))?\b", limpo)
    if achado:
        inteiro = int(achado.group(1))
        decimal = achado.group(2)
        return inteiro, int(decimal) if decimal else 1

    # "canal treze", "canal treze ponto um"
    falado = re.search(r"\bcanal\s+([a-z\s]+)$", limpo)
    if falado:
        partes = falado.group(1).split("ponto")
        numero = _numero_falado(partes[0])
        if numero is not None:
            decimal = _numero_falado(partes[1]) if len(partes) > 1 else None
            return numero, decimal or 1
    return None


def _canal_por_nome(texto: str) -> Optional[Dict[str, Any]]:
    """Registro (`Record Rio` etc.) se a frase cita um canal conhecido com verbo de troca."""
    normalizado = _norm(texto)
    if not _RE_IMPERATIVO.search(normalizado) and not _RE_CANAL.search(normalizado):
        return None
    return tv_channels.resolver(normalizado)


def parse_tv_local(mensagem: str):
    """
    Comandos da TV da sala — devolve a fala, ou `None` quando o assunto é outro.

    Tudo o que a frase pede é enviado; o texto de volta diz o que **de fato** foi feito.
    """
    texto = (mensagem or "").strip()
    if not texto or len(texto) > 160:
        return None
    normalizado = _norm(texto)
    if not _pede_tv(normalizado):
        # "põe na Record" não diz "TV", mas diz o nome de um canal: é da TV.
        if not (_canal_por_nome(normalizado) or _RE_IMPERATIVO.search(normalizado) and _RE_CANAL.search(normalizado)):
            return None

    # 0) Correção fina do subcanal ("sobe o subcanal", "desce o subcanal").
    if _RE_SUBCANAL.search(normalizado):
        if _RE_SOBE.search(normalizado) or _RE_PROXIMO_CANAL.search(normalizado):
            ok, fala = mover_subcanal(+1)
            return fala if ok else SpokenError(f"Não consegui mudar o subcanal: {fala}.")
        if _RE_DESCE.search(normalizado):
            ok, fala = mover_subcanal(-1)
            return fala if ok else SpokenError(f"Não consegui mudar o subcanal: {fala}.")

    # 1) Canal por número — o mais específico ("muda o canal 13.2").
    if _RE_CANAL.search(normalizado):
        numerico = _canal_numerico(normalizado)
        if numerico:
            canal, sub = numerico
            nome = (tv_channels.por_numero(canal, sub) or {}).get("nome")
            ok, fala = sintonizar(canal, sub, nome)
            return fala if ok else SpokenError(f"Não consegui trocar de canal: {fala}.")

    # 1b) Canal por nome ("põe na Record", "coloca na Rede Vida Educação").
    entrada = _canal_por_nome(normalizado)
    if entrada:
        ok, fala = sintonizar(entrada["canal"], entrada["sub"], entrada["nome"])
        return fala if ok else SpokenError(f"Não consegui trocar de canal: {fala}.")

    # 1c) "muda pro canal do esporte": nome que o registro não conhece — melhor dizer
    # que não sei do que trocar de canal em silêncio e deixar a pessoa no canal errado.
    if _RE_CANAL.search(normalizado) and re.search(r"\bcanal\s+(?:d[oa]|de)\s+\w", normalizado):
        return SpokenError(
            "Não achei esse canal no registro. Fale o número (por exemplo, canal 13.1) ou "
            "acrescente o apelido em config/tv_channels.json."
        )

    # 1d) "muda de canal" sem dizer qual é o próximo canal da lista.
    if re.search(r"\b(muda|mude|troca|troque|passa|passe)\s+(?:de\s+|o\s+)?canal\b", normalizado):
        ok, detalhe = enviar_tecla("CHANNEL_UP")
        return "Próximo canal." if ok else SpokenError(f"Não consegui trocar de canal: {detalhe}.")

    if _RE_PROXIMO_CANAL.search(normalizado) or re.search(r"\bcanal\s+(acima|pra\s+cima|mais)\b", normalizado):
        ok, detalhe = enviar_tecla("CHANNEL_UP")
        return "Próximo canal." if ok else SpokenError(f"Não consegui trocar de canal: {detalhe}.")

    if _RE_CANAL_ANTERIOR.search(normalizado) or re.search(r"\bcanal\s+(abaixo|pra\s+baixo)\b", normalizado):
        ok, detalhe = enviar_tecla("CHANNEL_DOWN")
        return "Canal anterior." if ok else SpokenError(f"Não consegui trocar de canal: {detalhe}.")

    # 2) Volume da TV (ou mudo/silêncio, que não precisam da palavra "volume").
    sem_mudo = re.search(r"\b(tira\s+o\s+mudo|desmuta|desmutar|volta\s+o\s+som|com\s+som)\b", normalizado)
    if _RE_VOLUME.search(normalizado) or _RE_MUDO.search(normalizado):
        _, player = entidades()
        if _RE_MUDO.search(normalizado):
            ok, fala = _volume_mute(player, mudo=not bool(sem_mudo))
            return fala if ok else SpokenError(f"Não consegui mexer no som da TV: {fala}.")

        # "sobe/abaixa ... em 3" são **passos**, não volume absoluto de 3%.
        if _RE_SOBE.search(normalizado):
            ok, fala = aumentar_volume(_passos(texto))
            return fala if ok else SpokenError(f"Não consegui aumentar o volume da TV: {fala}.")
        if _RE_DESCE.search(normalizado):
            ok, fala = abaixar_volume(_passos(texto))
            return fala if ok else SpokenError(f"Não consegui abaixar o volume da TV: {fala}.")

        absoluto = re.search(r"\b(?:volume|som)\s+(?:da\s+tv\s+)?(?:em|para|a|no)\s+(\d{1,3})\b", normalizado)
        if absoluto:
            ok, fala = _volume_absoluto(player, int(absoluto.group(1)))
            return fala if ok else SpokenError(f"Não consegui mudar o volume da TV: {fala}.")

        # "qual o volume da tv?" → estado
        if re.search(r"\b(qual|quanto|como)\b", normalizado):
            dados = estado_tv()
            if dados.get("volume") is None:
                return SpokenError("Não consegui ler o volume da TV agora.")
            if dados.get("mudo"):
                return "A TV está no mudo."
            return f"O volume da TV está em {dados['volume']} por cento."

    # 3) Teclas de navegação explícitas.
    tecla = _RE_TECLA.search(normalizado)
    if tecla:
        nome = _norm(tecla.group(2))
        if nome == "confirmar":
            nome = "confirma"
        if nome == "voltar":
            nome = "volta"
        if nome == "inicio":
            nome = "home"
        tecla_ha = TECLAS_NAVEGACAO.get(nome)
        if tecla_ha:
            ok, detalhe = enviar_tecla(tecla_ha)
            return _confirmacao_tecla(nome) if ok else SpokenError(
                f"Não consegui mandar a tecla na TV: {detalhe}."
            )

    # 3b) "volta na tv" / "retorna" — a tecla BACK, sem verbo de tecla antes.
    if _RE_TV.search(normalizado) and re.search(r"\b(volta|voltar|retorna|retornar)\b", normalizado):
        ok, detalhe = enviar_tecla("BACK")
        return "Voltei." if ok else SpokenError(f"Não consegui voltar na TV: {detalhe}.")

    # 4) Direção solta com "na tv": "vai pra direita na tv".
    if _RE_TV.search(normalizado):
        direcao = re.search(r"\b(pra\s+|para\s+)?(cima|baixo|esquerda|direita)\b", normalizado)
        if direcao and re.search(r"\b(vai|vá|move|mover|navega|anda|passa)\b", normalizado):
            ok, detalhe = enviar_tecla(TECLAS_NAVEGACAO[_norm(direcao.group(2))])
            return "Pronto." if ok else SpokenError(f"Não consegui navegar na TV: {detalhe}.")

    # 5) Play/pausa — só com "TV" na frase: "pausa a música" é do player de música.
    midia = _RE_MIDIA.search(normalizado)
    if midia and _RE_TV.search(normalizado):
        nome = _norm(midia.group(1)).replace("  ", " ")
        if nome in ("continua a tv", "play"):
            ok, detalhe = enviar_tecla("MEDIA_PLAY")
            fala = "Dei play na TV."
        else:
            ok, detalhe = enviar_tecla(TECLAS_MIDIA.get(nome, "MEDIA_PLAY_PAUSE"))
            fala = "Pausei a TV."
        return fala if ok else SpokenError(f"Não consegui controlar a reprodução da TV: {detalhe}.")

    return None


def _confirmacao_tecla(nome: str) -> str:
    frases = {
        "cima": "Subi.",
        "sobe": "Subi.",
        "desce": "Desci.",
        "baixo": "Desci.",
        "esquerda": "Fui para a esquerda.",
        "direita": "Fui para a direita.",
        "ok": "Confirmei.",
        "confirma": "Confirmei.",
        "seleciona": "Selecionei.",
        "volta": "Voltei.",
        "menu": "Abri o menu.",
        "home": "Fui para o início da TV.",
        "guia": "Abri o guia de programação.",
        "info": "Mostrei as informações do canal.",
        "sair": "Saí do app.",
    }
    return frases.get(nome, "Pronto.")


def _para_log_tv() -> str:
    """Linha curta de diagnóstico (usada por `conferir_aparelhos`)."""
    remoto, player = entidades()
    return f"remote={remoto or '?'} media_player={player or '?'}"
