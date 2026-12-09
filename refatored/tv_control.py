"""
Controle da TV da sala (F4.5) — volume, navegação, teclas e canais.

Usa a integração `androidtv_remote` do Home Assistant, que expõe duas entidades:

- `remote.<tv>`       → `remote.send_command` (teclas: DPAD, VOLUME, dígitos, ENTER);
- `media_player.<tv>` → `media_player.volume_*` e `media_player.play_media`.

Ligar/desligar e abrir apps continuam com as automações que já existem; aqui entra o
que faltava: **volume, navegação e troca de canal**.

Canais: no `androidtv_remote` o `play_media` aceita
`media_content_type: channel` com `media_content_id` **inteiro** — a doc oficial é
explícita ("the channel needs to be the integer number"). Na casa do usuário nenhum
canal de verdade é inteiro: o sinal analógico sempre vem com `.1` (13 → 13.1). Por isso
"canal 13.1" é enviado como `13`, e o `.1` não é jogado fora: aparece na resposta falada
e, quando o `.` não é 1 (13.2, por exemplo), a Aurora avisa que não consegue digitar
ponto — em vez de trocar de canal em silêncio e deixar a pessoa achando que deu certo.

Se o `play_media` de canal não funcionar no firmware da TV (a doc avisa que esse caminho
depende do aparelho), dá para trocar para digitação por teclas com
`AURORA_TV_CANAL_MODO=digitos`.
"""

import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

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
CANAL_MODO_ENV = "AURORA_TV_CANAL_MODO"
LIVE_ENV = "AURORA_TV_LIVE_APP"

PAUSA_ENTRE_TECLAS = 0.35  # segundos entre dígitos — a TV perde tecla se for tudo junto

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
    import unicodedata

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


def _enviar_teclas(remoto: Optional[str], teclas: List[str]) -> Tuple[bool, str]:
    """Manda teclas em sequência; para na primeira falha."""
    if not remoto:
        return False, "não achei o controle da TV no Home Assistant"
    for tecla in teclas:
        ok, detalhe = chamar_servico_ha("remote", "send_command", {"entity_id": remoto, "command": tecla})
        if not ok:
            return False, detalhe or f"a TV recusou a tecla {tecla}"
    return True, ""


def _digitacao_segura(remoto: Optional[str], digitos: str) -> Tuple[bool, str]:
    """
    Digita número + ENTER na TV, uma tecla por chamada.

    Cada dígito é um `send_command` separado: mandar `"13"` de uma vez não existe na
    lista de comandos (os dígitos são teclas individuais).
    """
    teclas = list(digitos) + ["ENTER"]
    for indice, tecla in enumerate(teclas):
        ok, detalhe = _enviar_teclas(remoto, [tecla])
        if not ok:
            return False, detalhe
        if indice < len(teclas) - 1:
            time.sleep(PAUSA_ENTRE_TECLAS)
    return True, ""


# ==========================================
# CANAIS
# ==========================================

def _inteiro_de_canal(texto: str) -> Optional[Tuple[int, Optional[int]]]:
    """
    '13', '13.1', '13,1' ou 'canal treze ponto um' → (13, 1). Sem número, `None`.

    O `.1` não é enfeite: é o canal real da casa. Guardamos a parte decimal para dizer
    a verdade na resposta, mas o HA só recebe o inteiro (é o que o `channel` aceita).
    """
    limpo = _norm(texto)

    achado = re.search(r"\bcanal\s+(\d{1,3})(?:\s*(?:[.,]|ponto)\s*(\d{1,2}))?", limpo)
    if achado is None:
        achado = re.search(r"\b(\d{1,3})(?:\s*(?:[.,]|ponto)\s*(\d{1,2}))?\b", limpo)
    if achado:
        inteiro = int(achado.group(1))
        decimal = achado.group(2)
        return inteiro, int(decimal) if decimal else None

    # "canal treze", "canal treze ponto um"
    falado = re.search(r"\bcanal\s+([a-z\s]+)$", limpo)
    if falado:
        partes = falado.group(1).split("ponto")
        numero = _numero_falado(partes[0])
        if numero is not None:
            decimal = _numero_falado(partes[1]) if len(partes) > 1 else None
            return numero, decimal
    return None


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


def trocar_canal(inteiro: int, decimal: Optional[int] = None) -> Tuple[bool, str]:
    """
    Troca para o canal `inteiro` (o `.1` da casa) e devolve (ok, fala parcial).

    Dois caminhos:
      1. `media_player.play_media` com `media_content_type: channel` (o documentado);
      2. digitação por teclas + ENTER (`AURORA_TV_CANAL_MODO=digitos`, ou fallback).
    """
    remoto, player = entidades()
    modo = _norm(os.getenv(CANAL_MODO_ENV) or "channel")
    aviso = ""
    if decimal not in (None, 1):
        aviso = (
            f" Só consegui mandar o {inteiro}: ponto não é tecla, então se a TV abrir no "
            f"{inteiro}.1 eu não tenho como escolher o {inteiro}.{decimal}."
        )

    if modo != "digitos" and player:
        ok, detalhe = chamar_servico_ha(
            "media_player",
            "play_media",
            {
                "entity_id": player,
                "media_content_id": inteiro,
                "media_content_type": "channel",
            },
        )
        if ok:
            return True, f"Canal {inteiro}.{decimal or 1} na TV.{aviso}"
        logger.info("play_media de canal falhou (%s); tentando digitação.", detalhe)
        aviso = " (o canal direto não foi aceito, digitei na TV)"

    ok, detalhe = _digitacao_segura(remoto, str(inteiro))
    if ok:
        return True, f"Canal {inteiro}.{decimal or 1} na TV.{aviso}"
    return False, detalhe or "não consegui trocar de canal"


# ==========================================
# COMANDOS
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
    """Volume, mudo e app ativo — usado pelas respostas de confirmação e pelo `/status`."""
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

_RE_SOBE = re.compile(r"\b(aumenta|aumentar|sobe|subir|aumente|mais)\b", re.IGNORECASE)
_RE_DESCE = re.compile(r"\b(abaixa|abaixar|baixa|baixar|diminui|diminuir|reduz|reduzir|menos)\b", re.IGNORECASE)
_RE_MUDO = re.compile(
    r"\b(mutar|muta|silencia|silenciar|tira\s+o\s+som|sem\s+som|mudo|desmuta|desmutar)\b",
    re.IGNORECASE,
)
_RE_VOLUME = re.compile(r"\b(volume|som)\b", re.IGNORECASE)
_RE_CANAL = re.compile(r"\b(canal|canais)\b", re.IGNORECASE)
_RE_PROXIMO_CANAL = re.compile(r"\b(canal\s+(proximo|seguinte|de\s+cima)|proximo\s+canal)\b", re.IGNORECASE)
_RE_CANAL_ANTERIOR = re.compile(r"\b(canal\s+(anterior|de\s+baixo)|canal\s+pra\s+tras|volta\s+o\s+canal)\b", re.IGNORECASE)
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
    # "canal" só existe na TV; navegação e midia também só fazem sentido nela.
    return bool(
        _RE_CANAL.search(normalizado)
        or _RE_PROXIMO_CANAL.search(normalizado)
        or _RE_CANAL_ANTERIOR.search(normalizado)
        or _RE_TECLA.search(normalizado)
    )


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
        return None

    # 1) Canal por número — o caso mais específico, precisa vir primeiro ("muda o canal 13").
    if _RE_CANAL.search(normalizado) and not (
        _RE_PROXIMO_CANAL.search(normalizado) or _RE_CANAL_ANTERIOR.search(normalizado)
    ):
        canal = _inteiro_de_canal(normalizado)
        if canal:
            ok, fala = trocar_canal(*canal)
            return fala if ok else SpokenError(f"Não consegui trocar de canal: {fala}.")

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


def canal_falado(inteiro: int, decimal: Optional[int] = None) -> str:
    """'13.1' — só para reuso em mensagens e testes."""
    return f"{inteiro}.{decimal or 1}"


def _para_log_tv() -> str:
    """Linha curta de diagnóstico (usada por `verificar_tls_ha` e pelo `/status`)."""
    remoto, player = entidades()
    return f"remote={remoto or '?'} media_player={player or '?'}"
