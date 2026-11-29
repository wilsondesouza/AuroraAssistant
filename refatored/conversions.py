"""Conversões culinárias por voz — determinísticas, sem LLM (#4 Modo Cozinha).

Duas honestidades guiam este módulo:

1. **Massa ↔ volume depende do ingrediente.** Duzentos gramas de farinha não são
   duzentos mililitros de farinha. Por isso existe uma tabela de densidade explícita
   (`DENSITIES`) e a resposta sempre diz "mais ou menos".
2. **O que não está na tabela não é chutado.** Ingrediente desconhecido recebe uma
   negativa clara em vez de um número inventado — errar a farinha de um bolo é pior do
   que admitir que não sei.

Conversões dentro do mesmo domínio (g↔kg, ml↔xícaras) são exatas e não pedem densidade.
"""

import os
import re
import logging
import unicodedata
from typing import Dict, Optional, Tuple, Union

from refatored.command_result import SpokenError
from refatored.local_intents import number_to_words_ptbr

logger = logging.getLogger(__name__)

ENABLED = (os.getenv("CONVERSIONS_ENABLED", "1") or "1").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# ---------------------------------------------------------------- unidades
# Massa: fator para gramas.
MASS_UNITS: Dict[str, Tuple[float, str, str, str]] = {
    # chave: (fator para a base, singular falado, plural falado, artigo)
    "mg": (0.001, "miligrama", "miligramas", "um"),
    "miligrama": (0.001, "miligrama", "miligramas", "um"),
    "miligramas": (0.001, "miligrama", "miligramas", "um"),
    "g": (1.0, "grama", "gramas", "um"),
    "grama": (1.0, "grama", "gramas", "um"),
    "gramas": (1.0, "grama", "gramas", "um"),
    "kg": (1000.0, "quilo", "quilos", "um"),
    "quilo": (1000.0, "quilo", "quilos", "um"),
    "quilos": (1000.0, "quilo", "quilos", "um"),
    "quilograma": (1000.0, "quilo", "quilos", "um"),
    "quilogramas": (1000.0, "quilo", "quilos", "um"),
}

# Volume: fator para mililitros. Medidas caseiras são arredondadas de propósito.
VOLUME_UNITS: Dict[str, Tuple[float, str, str, str]] = {
    "ml": (1.0, "mililitro", "mililitros", "um"),
    "mililitro": (1.0, "mililitro", "mililitros", "um"),
    "mililitros": (1.0, "mililitro", "mililitros", "um"),
    "l": (1000.0, "litro", "litros", "um"),
    "litro": (1000.0, "litro", "litros", "um"),
    "litros": (1000.0, "litro", "litros", "um"),
    "xicara": (240.0, "xícara", "xícaras", "uma"),
    "xicaras": (240.0, "xícara", "xícaras", "uma"),
    "copo": (200.0, "copo", "copos", "um"),
    "copos": (200.0, "copo", "copos", "um"),
    "colher de sopa": (15.0, "colher de sopa", "colheres de sopa", "uma"),
    "colheres de sopa": (15.0, "colher de sopa", "colheres de sopa", "uma"),
    "colher de cha": (5.0, "colher de chá", "colheres de chá", "uma"),
    "colheres de cha": (5.0, "colher de chá", "colheres de chá", "uma"),
}

# Densidade aparente em g/ml (aproximações usuais de cozinha, não física de precisão).
DENSITIES: Dict[str, float] = {
    "agua": 1.00,
    "leite": 1.03,
    "farinha": 0.53,
    "farinha de trigo": 0.53,
    "farinha de rosca": 0.45,
    "acucar": 0.85,
    "acucar refinado": 0.85,
    "arroz": 0.90,
    "arroz cru": 0.90,
    "manteiga": 0.96,
    "oleo": 0.92,
    "sal": 1.20,
    "aveia": 0.41,
    "chocolate em po": 0.55,
    "maisena": 0.60,
    "amido de milho": 0.60,
    "cafe": 0.40,
    "mel": 1.42,
}

_WORD_NUMBERS: Dict[str, float] = {
    "um": 1, "uma": 1, "meio": 0.5, "meia": 0.5,
    "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5,
    "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
    "onze": 11, "doze": 12, "quinze": 15, "vinte": 20,
    "trinta": 30, "quarenta": 40, "cinquenta": 50,
    "cem": 100, "cento": 100, "duzentos": 200, "duzentas": 200,
    "trezentos": 300, "trezentas": 300, "quatrocentos": 400, "quinhentos": 500,
    "quinhentas": 500, "seiscentos": 600,
}


def _norm(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto or "")
    sem_acento = "".join(c for c in decomposto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def _unidades_regex() -> str:
    """Todas as unidades, das mais longas para as mais curtas (para o regex preferir 'colher de sopa')."""
    chaves = list(MASS_UNITS) + list(VOLUME_UNITS)
    chaves.sort(key=len, reverse=True)
    return "|".join(re.escape(chave) for chave in chaves)


_UNIDADES = _unidades_regex()

_GATILHO = (
    r"(?:quanto(?:s|as)?\s+(?:e|sao|da|deu|fica|vale)?|"
    r"converte(?:r)?|transforma(?:r)?|passa(?:r)?)\s+"
)

# "quanto é 200 gramas de farinha em xícaras" — o gatilho é opcional porque
# "duzentos gramas de açúcar em xícaras" é uma frase completa e igualmente natural.
_RE_CONVERSAO = re.compile(
    r"^(?:aurora[,\s]+)?(?:" + _GATILHO + r")?"
    r"(?P<qtd>\d+(?:[.,]\d+)?|(?:" + "|".join(_WORD_NUMBERS) + r"))\s*"
    r"(?P<origem>" + _UNIDADES + r")\s*"
    r"(?:de\s+(?P<ingrediente>[a-z ]+?))?\s*"
    r"(?:em|para|pra|no|na)\s+(?P<destino>" + _UNIDADES + r")$",
    re.IGNORECASE,
)

# "quantas xícaras são 250 ml de leite" — ordem inversa, também comum.
_RE_CONVERSAO_INVERSA = re.compile(
    r"^(?:aurora[,\s]+)?quant(?:as|os)\s+(?P<destino>" + _UNIDADES + r")\s+"
    r"(?:sao|dao|tem|da|de)\s+"
    r"(?P<qtd>\d+(?:[.,]\d+)?|(?:" + "|".join(_WORD_NUMBERS) + r"))\s*"
    r"(?P<origem>" + _UNIDADES + r")\s*"
    r"(?:de\s+(?P<ingrediente>[a-z ]+?))?$",
    re.IGNORECASE,
)


def _parse_quantity(bruto: str) -> Optional[float]:
    """'200' · '1,5' · 'meia' → número."""
    limpo = _norm(bruto)
    if limpo in _WORD_NUMBERS:
        return float(_WORD_NUMBERS[limpo])
    try:
        return float(limpo.replace(",", "."))
    except ValueError:
        return None


def _achar_unidade(chave: str) -> Optional[Tuple[str, float, str, str, str]]:
    """Devolve (dominio, fator, singular, plural, artigo) ou None."""
    normalizada = _norm(chave)
    if normalizada in MASS_UNITS:
        fator, singular, plural, artigo = MASS_UNITS[normalizada]
        return "massa", fator, singular, plural, artigo
    if normalizada in VOLUME_UNITS:
        fator, singular, plural, artigo = VOLUME_UNITS[normalizada]
        return "volume", fator, singular, plural, artigo
    return None


def _achar_densidade(ingrediente: Optional[str]) -> Optional[Tuple[str, float]]:
    """Densidade em g/ml do ingrediente, tolerando palavras a mais ("farinha de trigo")."""
    if not ingrediente:
        return None
    normalizado = _norm(ingrediente)
    if normalizado in DENSITIES:
        return normalizado, DENSITIES[normalizado]
    # "farinha de trigo refinada" → tenta o maior prefixo conhecido
    candidatos = sorted(DENSITIES, key=len, reverse=True)
    for chave in candidatos:
        if normalizado.startswith(chave):
            return chave, DENSITIES[chave]
    return None


def _numeral(n: int, artigo: str = "um") -> str:
    """Número falado com o gênero da unidade: 'uma xícara', 'dois quilos', 'duas xícaras'."""
    if n == 1:
        return artigo
    if n == 2:
        return "duas" if artigo == "uma" else "dois"
    return number_to_words_ptbr(n) if n <= 59 else str(n)


def _formatar_quantidade(valor: float) -> str:
    """Número solto: inteiro pequeno por extenso, resto com vírgula."""
    if valor <= 0:
        return "zero"
    inteiro = int(round(valor))
    if abs(valor - inteiro) < 0.05:
        return _numeral(inteiro)
    return f"{valor:.1f}".replace(".", ",")


def formatar_com_unidade(valor: float, singular: str, plural: str, artigo: str = "um") -> str:
    """
    "uma xícara", "duas xícaras", "uma xícara e meia", "2,1 xícaras".

    Gênero e plural vêm da tabela: "um xícara" e "dois xícaras" são os erros que
    aparecem quando se formata número sem olhar a unidade.
    """
    base = int(valor)
    if abs(valor - (base + 0.5)) < 0.08:
        if base == 0:
            return f"meia {singular}" if artigo == "uma" else f"meio {singular}"
        return f"{_numeral(base, artigo)} {singular if base == 1 else plural} e meia" if artigo == "uma"             else f"{_numeral(base, artigo)} {singular if base == 1 else plural} e meio"
    if abs(valor - base) < 0.05:
        return f"{_numeral(base, artigo)} {singular if base == 1 else plural}"
    return f"{valor:.1f}".replace(".", ",") + f" {plural}"


def _ajustar_aproximado(valor: float, dominio: str) -> float:
    """
    Arredonda o resultado aproximado para o que faz sentido falar.

    Conversão massa↔volume é estimativa: dizer "0,98 xícara" é precisão falsa, então
    arredonda para meia xícara; gramas com valor alto arredondam para inteiro.
    """
    if dominio == "massa" and valor >= 10:
        return float(round(valor))
    return round(valor * 2) / 2


def _ingrediente_original(texto: str) -> Optional[str]:
    """
    Recupera o ingrediente do texto ORIGINAL (com acento).

    A busca do parser é feita sobre o texto sem acento ("acucar"), mas a Aurora não
    pode falar "acucar": a resposta usa este recorte para devolver "açúcar".
    """
    padrao = re.search(r"\bde\s+(?P<ing>[A-Za-zÀ-ÿ ]+?)\s+(?:em|para|pra|no|na)\s+", texto, re.I)
    if padrao:
        return padrao.group("ing").strip()
    padrao = re.search(r"\bde\s+(?P<ing>[A-Za-zÀ-ÿ ]+?)\s*[.!?]*$", texto, re.I)
    if padrao:
        return padrao.group("ing").strip()
    return None


def convert(
    quantidade: float, origem: str, destino: str, ingrediente: Optional[str] = None
) -> Tuple[bool, str]:
    # `ok=False` acompanha sempre um `SpokenError` (subclasse de str): o roteador usa o
    # tipo para marcar success=False sem inferir nada do texto.
    """
    Converte e devolve (ok, fala).

    `ok=False` significa "não sei converter" — e a fala explica o motivo sem inventar
    número.
    """
    unidade_origem = _achar_unidade(origem)
    unidade_destino = _achar_unidade(destino)
    if unidade_origem is None or unidade_destino is None:
        return False, SpokenError("Não conheço uma dessas medidas.")

    dominio_origem, fator_origem, sing_origem, plur_origem, art_origem = unidade_origem
    dominio_destino, fator_destino, sing_destino, plur_destino, art_destino = unidade_destino
    quantidade_falada = formatar_com_unidade(quantidade, sing_origem, plur_origem, art_origem)

    # Mesmo domínio: exato, sem densidade no meio.
    if dominio_origem == dominio_destino:
        valor = quantidade * fator_origem / fator_destino
        # Sujeito de até uma unidade pede verbo no singular: "meia xícara dá oito colheres".
        verbo = "dá" if quantidade < 1.9 else "dão"
        return True, (
            f"{quantidade_falada.capitalize()} {verbo} "
            f"{formatar_com_unidade(valor, sing_destino, plur_destino, art_destino)}."
        )

    # Domínios diferentes: só com densidade do ingrediente.
    densidade = _achar_densidade(ingrediente)
    if densidade is None:
        nome_dito = (ingrediente or "").strip()
        if not nome_dito:
            return False, SpokenError(
                f"{quantidade_falada.capitalize()} só viram outra medida se eu souber "
                "de qual ingrediente é: massa e volume dependem disso."
            )
        return False, SpokenError(
            f"Não sei a densidade de {nome_dito}, então não vou chutar. "
            f"{quantidade_falada.capitalize()} continuam sendo {quantidade_falada}."
        )

    nome_ingrediente, fator_ingrediente = densidade
    if dominio_origem == "massa":
        valor = quantidade * fator_origem / fator_ingrediente / fator_destino
    else:
        valor = quantidade * fator_origem * fator_ingrediente / fator_destino
    valor = _ajustar_aproximado(valor, dominio_destino)

    referencia = "de água" if nome_ingrediente == "agua" else f"de {(ingrediente or '').strip()}"
    return True, (
        f"{quantidade_falada.capitalize()} {referencia} dão mais ou menos "
        f"{formatar_com_unidade(valor, sing_destino, plur_destino, art_destino)}."
    )


def parse_conversion_local(mensagem: str) -> Union[str, SpokenError, None]:
    """
    Fast-path de conversões: "quanto é 200 gramas de farinha em xícaras?".

    Devolve a fala, `SpokenError` quando a intenção existe mas não sei converter, e
    None quando a frase não é deste domínio.
    """
    if not ENABLED or not mensagem:
        return None

    texto = _norm(mensagem.rstrip(" .!?"))
    if not texto:
        return None

    match = _RE_CONVERSAO.match(texto) or _RE_CONVERSAO_INVERSA.match(texto)
    if not match:
        return None

    quantidade = _parse_quantity(match.group("qtd"))
    if quantidade is None:
        return None

    # O ingrediente para a FALA vem do texto original (com acento); o da busca já é
    # sem acento por construção.
    ingrediente_falado = _ingrediente_original(mensagem) or match.group("ingrediente")
    ok, fala = convert(
        quantidade,
        match.group("origem"),
        match.group("destino"),
        ingrediente_falado,
    )
    if ok:
        logger.info("Conversão culinária resolvida localmente.")
    return fala


def _selftest() -> int:
    print("Conversões culinárias (aproximadas para massa↔volume):")
    casos = [
        (200, "gramas", "xícaras", "farinha"),
        (200, "gramas", "xícaras", "açúcar"),
        (1000, "gramas", "quilos", None),
        (1, "xícara", "mililitros", None),
        (500, "ml", "xícaras", None),
        (200, "gramas", "xícaras", "granola"),
    ]
    for qtd, origem, destino, ingrediente in casos:
        _, fala = convert(qtd, origem, destino, ingrediente)
        print(f"  {qtd} {origem}" + (f" de {ingrediente}" if ingrediente else "") + f" → {fala}")
    print("selftest ok")
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(_selftest())
