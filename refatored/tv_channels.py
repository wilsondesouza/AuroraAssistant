"""
Registro de canais da TV (F4.5) — nome amigável ↔ canal virtual.

O usuário não deve precisar falar "canal 13": ele fala "põe na Record" e a Aurora
descobre que Record Rio é **13.1**. O mesmo vale para o subcanal: "RBI" resolve 8.1 e
"Rede Vida Educação" resolve 34.3.

A lista padrão é a de **Rio de Janeiro/RJ** (DTV terrestre), conferida no Portal BSD
(`portalbsd.com.br/terrestres_channels.php?cidade=36`). Para outra cidade, copie
`config/tv_channels.example.json`, ajuste e aponte `AURORA_TV_CHANNELS` para o arquivo —
o JSON, quando existe, **substitui** a lista padrão por inteiro (nada de mescla silenciosa
entre a sua lista e a minha).

O casamento é por apelido normalizado (sem acento, minúsculo). Empate é resolvido pelo
apelido **mais longo**: "record news" ganha de "record", "rio tv câmara" ganha de "câmara".
"""

import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CHANNELS_ENV = "AURORA_TV_CHANNELS"
DEFAULT_CHANNELS_FILE = "config/tv_channels.json"

# (canal, subcanal, nome, apelidos) — DTV do Rio de Janeiro (Portal BSD, consultado em
# 27/11/2026). O nome é o que aparece na fala; os apelidos são o que a pessoa fala.
PADRAO_RIO: Tuple[Tuple[int, int, str, Tuple[str, ...]], ...] = (
    (2, 1, "TV Brasil", ("tv brasil", "brasil")),
    (2, 2, "Canal Gov", ("canal gov", "gov", "governo")),
    (2, 3, "Canal Educação", ("canal educacao", "educacao", "canal da educacao")),
    (2, 4, "Canal Saúde", ("canal saude", "saude", "canal da saude", "fiocruz")),
    (4, 1, "TV Globo", ("globo", "tv globo", "rede globo")),
    (5, 1, "Mais Família", ("mais familia", "familia")),
    (5, 2, "Boas Novas", ("boas novas",)),
    (6, 1, "RedeTV!", ("redetv", "rede tv", "rede tv rj")),
    (7, 1, "Band Rio", ("band", "band rio", "bandeirantes")),
    (8, 1, "RBI TV", ("rbi", "rbi tv")),
    (8, 2, "RBI TV (2)", ("rbi 2", "rbi dois")),
    (9, 1, "CNT Rio", ("cnt", "cnt rio")),
    (9, 2, "CNT Multi", ("cnt multi",)),
    (10, 1, "TV Senado", ("senado", "tv senado")),
    (10, 2, "TV ALERJ", ("alerj", "tv alerj")),
    (10, 3, "Rio TV Câmara", ("rio tv camara", "rio camara")),
    (10, 4, "TV Câmara", ("camara", "tv camara", "camara dos deputados")),
    (11, 1, "SBT Rio", ("sbt", "sbt rio")),
    (12, 1, "NGT Rio", ("ngt", "ngt rio")),
    (12, 2, "NGT Rio (2)", ("ngt 2", "ngt dois")),
    (13, 1, "Record Rio", ("record", "record tv", "record rio")),
    (14, 1, "TV Pai Eterno", ("pai eterno", "tv pai eterno")),
    (15, 1, "TV Escola", ("tv escola", "escola")),
    (16, 1, "TV Evangelizar", ("evangelizar", "tv evangelizar")),
    (18, 1, "RBTV", ("rbtv",)),
    (32, 1, "TV Cultura Rio", ("cultura", "tv cultura", "cultura rio")),
    (34, 1, "Rede Vida", ("rede vida", "vida")),
    (34, 2, "Rede Vida +", ("rede vida mais", "vida mais", "rede vida 2")),
    (34, 3, "Rede Vida Educação", ("rede vida educacao", "vida educacao", "rede vida 3")),
    (44, 1, "TV Canção Nova", ("cancao nova", "tv cancao nova", "cancao")),
    (46, 1, "TV Aparecida", ("aparecida", "tv aparecida")),
    (48, 1, "X-Sports", ("x sports", "xsports", "x sport")),
    (49, 1, "TV Boaventura", ("boaventura", "rit noticias", "tv boaventura")),
    (50, 1, "TV O Dia", ("o dia", "tv o dia")),
    (51, 1, "Rede Brasil", ("rede brasil", "rede brasil de tv")),
    (52, 1, "Record News", ("record news",)),
    (58, 1, "RIT", ("rit", "rit tv")),
)

_CACHE: Dict[str, Any] = {"chave": None, "canais": None}


def _norm(texto: str) -> str:
    """Minúsculas, sem acento, pontuação fora e espaços normalizados."""
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", (texto or "").lower()) if unicodedata.category(c) != "Mn"
    )
    limpo = re.sub(r"[^a-z0-9\s]", " ", sem_acento)
    return re.sub(r"\s+", " ", limpo).strip()


def caminho() -> Path:
    """Arquivo do registro: `AURORA_TV_CHANNELS` ou `config/tv_channels.json`."""
    bruto = (os.getenv(CHANNELS_ENV) or "").strip()
    if bruto:
        return Path(bruto).expanduser()
    base = Path(__file__).resolve().parent.parent
    return base / DEFAULT_CHANNELS_FILE


def _do_json(arquivo: Path) -> Optional[List[Dict[str, Any]]]:
    try:
        dados = json.loads(arquivo.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Registro de canais ilegível (%s): %s", arquivo, exc)
        return None

    bruto = dados.get("canais") if isinstance(dados, dict) else dados
    if not isinstance(bruto, list):
        logger.warning("Registro de canais sem lista 'canais': %s", arquivo)
        return None

    canais: List[Dict[str, Any]] = []
    for item in bruto:
        if not isinstance(item, dict):
            continue
        try:
            canal = int(item["canal"])
            sub = int(item.get("sub", 1))
        except (KeyError, TypeError, ValueError):
            logger.warning("Canal inválido no registro (precisa de 'canal' inteiro): %r", item)
            continue
        if canal <= 0 or sub <= 0:
            continue
        nome = str(item.get("nome") or f"Canal {canal}.{sub}").strip()
        apelidos = item.get("aliases") or []
        if isinstance(apelidos, str):
            apelidos = [apelidos]
        canais.append(
            {
                "canal": canal,
                "sub": sub,
                "nome": nome,
                "aliases": [str(a) for a in apelidos if str(a).strip()],
            }
        )
    return canais or None


def padrao() -> List[Dict[str, Any]]:
    """Lista embutida (Rio de Janeiro) no mesmo formato do JSON."""
    return [
        {"canal": canal, "sub": sub, "nome": nome, "aliases": list(apelidos)}
        for canal, sub, nome, apelidos in PADRAO_RIO
    ]


def canais() -> List[Dict[str, Any]]:
    """
    Registro em uso: JSON se existir, senão o padrão do Rio.

    O cache é invalidado pelo `mtime` do arquivo, então editar o JSON não exige
    reiniciar a Aurora.
    """
    arquivo = caminho()
    try:
        chave = (str(arquivo), arquivo.stat().st_mtime)
    except OSError:
        chave = (str(arquivo), None)

    if _CACHE["chave"] == chave and _CACHE["canais"] is not None:
        return _CACHE["canais"]

    carregados = _do_json(arquivo) if chave[1] is not None else None
    if carregados is None:
        if chave[1] is not None:
            logger.info("Registro de canais em %s não serve; usando o padrão do Rio.", arquivo)
        carregados = padrao()

    _CACHE.update({"chave": chave, "canais": carregados})
    return carregados


def recarregar() -> None:
    """Esquece o cache (usado nos testes e por `conferir_aparelhos`)."""
    _CACHE.update({"chave": None, "canais": None})


def resolver(texto: str) -> Optional[Dict[str, Any]]:
    """
    Nome falado → canal do registro.

    Estratégia: compara o texto inteiro e, depois, procura o apelido mais longo contido
    na frase. "quero ver record news" cai em 52.1 (Record News), não em 13.1 (Record).
    """
    alvo = _norm(texto)
    if not alvo:
        return None

    # 1) o texto é exatamente o nome ou um apelido ("record", "canal da saude")
    for entrada in canais():
        nomes = [_norm(entrada["nome"])] + [_norm(a) for a in entrada["aliases"]]
        if alvo in nomes:
            return entrada

    # 2) apelido contido na frase, do mais longo para o mais curto
    candidatos: List[Tuple[int, Dict[str, Any]]] = []
    for entrada in canais():
        for apelido in [_norm(entrada["nome"])] + [_norm(a) for a in entrada["aliases"]]:
            if apelido and re.search(rf"\b{re.escape(apelido)}\b", alvo):
                candidatos.append((len(apelido), entrada))
    if not candidatos:
        return None
    candidatos.sort(key=lambda par: par[0], reverse=True)
    return candidatos[0][1]


def por_numero(canal: int, sub: int = 1) -> Optional[Dict[str, Any]]:
    """Nome do registro para um canal numérico ("canal 13.1" → Record Rio), se conhecido."""
    for entrada in canais():
        if entrada["canal"] == int(canal) and entrada["sub"] == int(sub):
            return entrada
    return None


def descricao(entrada: Dict[str, Any]) -> str:
    """'Record Rio' — nome para a fala; sem nome, o número."""
    return str(entrada.get("nome") or f"canal {entrada['canal']}.{entrada['sub']}")


def numero(entrada: Dict[str, Any]) -> str:
    """'13.1' — como a pessoa fala o canal."""
    return f"{entrada['canal']}.{entrada['sub']}"


def para_json() -> str:
    """Conteúdo do registro padrão em JSON (usado para gerar o arquivo de exemplo)."""
    dados = {
        "cidade": "Rio de Janeiro - RJ",
        "fonte": "https://portalbsd.com.br/terrestres_channels.php?cidade=36",
        "observacao": (
            "Copie para config/tv_channels.json para editar. 'canal' é o número virtual "
            "inteiro (o que a TV digita); 'sub' é o .1/.2/.3/.4."
        ),
        "canais": padrao(),
    }
    return json.dumps(dados, ensure_ascii=False, indent=2) + "\n"
