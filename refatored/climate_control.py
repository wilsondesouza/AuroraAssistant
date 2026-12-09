"""
Ar-condicionado do quarto (F4.5) — controle granular de modo, vento e temperatura.

Entidade de produção: `climate.ar_condicionado_quarto` (Hisense 008-301, integração
custom `connectlife-ha`). O que ela **realmente** oferece, lido do estado do HA:

    hvac_modes: off | fan_only | cool | dry
    fan_modes:  low | medium | high
    temperatura: 16–30, passo 1
    supported_features: 393  → sem `preset_mode`

Esse último ponto é a regra de ouro deste módulo: **393 = 1 + 8 + 128 + 256**, ou seja
`TARGET_TEMPERATURE | FAN_MODE | TURN_ON | TURN_OFF`. Não há `PRESET_MODE` (16). Pedir
"modo eco" e mandar `climate.set_preset_mode` faria o HA devolver 400/500 — a Aurora
responde que o aparelho não tem esse modo e executa o resto (vento e temperatura).

As capacidades vêm do próprio HA em tempo de execução: se um dia o `connectlife-ha`
expor `preset_modes`, o eco passa a funcionar sozinho, sem mexer no código.
"""

import logging
import os
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from refatored.command_result import SpokenError
from refatored.home_assistant import chamar_servico_ha, read_entity_state

logger = logging.getLogger(__name__)

ENTITY_ENV = "AURORA_AR_ENTITY"
DEFAULT_ENTITY = "climate.ar_condicionado_quarto"

# Fala da casa → valores da integração. A ordem importa: o primeiro que casar vence.
MAPA_HVAC: Tuple[Tuple[str, str], ...] = (
    (r"\b(desliga|desligar|apaga|apagar|desligado|off|para\s+o\s+ar)\b", "off"),
    (r"\b(aquecer|aquece|esquentar|esquenta|quente|calor|heat)\b", "heat"),
    (r"\b(secar|seca|desumidificar|desumidifica|tirar\s+a\s+umidade|dry)\b", "dry"),
    (r"\b(ventilar|ventila|ventilador|ventinho|so\s+vento|fan\s*only)\b", "fan_only"),
    (r"\b(gelad|gelar|resfriar|refrescar|refrigerar|friozinho|frio|cool)\b", "cool"),
    (r"\b(automatico|automaticamente|auto)\b", "auto"),
)
MAPA_FAN: Tuple[Tuple[str, str], ...] = (
    (r"\b(silencioso|silenciosa|quiet|quieto|minimo)\b", "quiet"),
    (r"\b(baixo|baixa|fraco|fraca|leve|suave|devagar)\b", "low"),
    (r"\b(medio|media|normal|moderado)\b", "medium"),
    (r"\b(alto|alta|forte|maximo|potente|rapido)\b", "high"),
    (r"\b(turbo|boost)\b", "turbo"),
    (r"\b(automatico|auto)\b", "auto"),
)
MAPA_PRESET: Tuple[Tuple[str, str], ...] = (
    (r"\b(eco|economico|economia|economizar|poupar)\b", "eco"),
    (r"\b(conforto|comfort)\b", "comfort"),
    (r"\b(turbo|boost|potencia\s+maxima)\b", "boost"),
    (r"\b(sono|dormir|noturno)\b", "sleep"),
)

NOMES_HVAC = {
    "cool": "resfriar",
    "heat": "aquecer",
    "fan_only": "só ventilar",
    "dry": "secar",
    "auto": "automático",
    "off": "desligado",
}
NOMES_FAN = {"low": "baixo", "medium": "médio", "high": "alto", "quiet": "silencioso", "turbo": "turbo", "auto": "automático"}

_RE_AR = re.compile(
    r"\b(ar|ar\s*-\s*condicionado|ar\s+condicionado|climatizador|clima|split|hisense)\b",
    re.IGNORECASE,
)
# "clima" isolado é perigoso (clima = previsão do tempo); exige aparelho explícito.
_RE_AR_FORTE = re.compile(
    r"\b(ar\s*-\s*condicionado|ar\s+condicionado|climatizador|split|hisense)\b", re.IGNORECASE
)
_RE_PERGUNTA = re.compile(r"\b(qual|quanto|como|esta|está|ta|tá|ligado|ligada|temperatura|mostra)\b", re.IGNORECASE)
_RE_LIGA = re.compile(r"\b(liga|ligar|acende|acender|bota\s+pra\s+funcionar|coloca)\b", re.IGNORECASE)
_RE_GRAUS = re.compile(r"\b(\d{1,2})\s*(?:graus|°|c|º)?\b")

NUMEROS = {
    "dezesseis": 16, "dezasseis": 16, "dezessete": 17, "dezassete": 17, "dezoito": 18,
    "dezenove": 19, "vinte": 20, "trinta": 30, "um": 1, "dois": 2, "tres": 3,
    "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
    "onze": 11, "doze": 12, "treze": 13, "quatorze": 14, "catorze": 14, "quinze": 15,
}


def _norm(texto: str) -> str:
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", (texto or "").lower()) if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"\s+", " ", sem_acento).strip()


def entidade() -> Optional[str]:
    """Entidade do ar: `.env` ou a padrão de produção (`climate.ar_condicionado_quarto`)."""
    return (os.getenv(ENTITY_ENV) or DEFAULT_ENTITY).strip() or None


# ==========================================
# CAPACIDADES E ESTADO
# ==========================================

def capacidades() -> Optional[Dict[str, Any]]:
    """
    O que este ar sabe fazer, segundo o próprio HA.

    `None` = não consegui falar com o HA. Listas vazias significam "o aparelho não tem":
    é isso que impede a Aurora de pedir `preset_mode` a um ar sem presets.
    """
    dados = read_entity_state(entidade())
    if not dados:
        return None
    atributos = dados.get("attributes") or {}
    return {
        "estado": dados.get("state"),
        "hvac_modes": [str(m).lower() for m in (atributos.get("hvac_modes") or [])],
        "fan_modes": [str(m).lower() for m in (atributos.get("fan_modes") or [])],
        "preset_modes": [str(m).lower() for m in (atributos.get("preset_modes") or [])],
        "swing_modes": [str(m).lower() for m in (atributos.get("swing_modes") or [])],
        "hvac_atual": str(dados.get("state") or "").lower(),
        "fan_atual": atributos.get("fan_mode"),
        "preset_atual": atributos.get("preset_mode"),
        "temperatura": atributos.get("temperature"),
        "temperatura_ambiente": atributos.get("current_temperature"),
        "min_temp": atributos.get("min_temp", 16),
        "max_temp": atributos.get("max_temp", 30),
        "passo": atributos.get("target_temp_step", 1),
    }


# ==========================================
# EXECUÇÃO
# ==========================================

def _chamar(servico: str, dados: Dict[str, Any]) -> Tuple[bool, str]:
    return chamar_servico_ha("climate", servico, {"entity_id": entidade(), **dados})


def aplicar(
    *,
    ligar: bool = False,
    desligar: bool = False,
    hvac_mode: Optional[str] = None,
    fan_mode: Optional[str] = None,
    preset_mode: Optional[str] = None,
    temperatura: Optional[float] = None,
) -> str:
    """
    Executa o pedido dentro do que o aparelho suporta e conta o que aconteceu.

    Cada passo é enviado só se fizer sentido e se o aparelho aceitar; o que não existe é
    **recusado com todas as letras**, não engolido em silêncio.
    """
    caps = capacidades()
    if caps is None:
        return SpokenError("Não consegui falar com o ar-condicionado agora.")

    feitos: List[str] = []
    recusados: List[str] = []

    if desligar:
        ok, detalhe = _chamar("turn_off", {})
        if not ok:
            return SpokenError(f"Não consegui desligar o ar: {detalhe}.")
        return "Desliguei o ar."

    alvo_hvac = hvac_mode
    if ligar and not alvo_hvac and not (fan_mode or preset_mode or temperatura):
        ok, detalhe = _chamar("turn_on", {})
        if not ok:
            return SpokenError(f"Não consegui ligar o ar: {detalhe}.")
        return "Liguei o ar."

    if alvo_hvac and alvo_hvac != "off":
        if caps["hvac_modes"] and alvo_hvac not in caps["hvac_modes"]:
            disponiveis = ", ".join(NOMES_HVAC.get(m, m) for m in caps["hvac_modes"] if m != "off")
            recusados.append(f"o modo {NOMES_HVAC.get(alvo_hvac, alvo_hvac)} não existe (tenho {disponiveis})")
            alvo_hvac = "cool" if "cool" in caps["hvac_modes"] else None
        if alvo_hvac:
            ok, detalhe = _chamar("set_hvac_mode", {"hvac_mode": alvo_hvac})
            if not ok:
                return SpokenError(f"Não consegui mudar o modo do ar: {detalhe}.")
            feitos.append(f"no modo {NOMES_HVAC.get(alvo_hvac, alvo_hvac)}")

    if fan_mode:
        if caps["fan_modes"] and fan_mode not in caps["fan_modes"]:
            opcoes = ", ".join(NOMES_FAN.get(m, m) for m in caps["fan_modes"])
            recusados.append(f"o vento {NOMES_FAN.get(fan_mode, fan_mode)} não existe (tenho {opcoes})")
        else:
            ok, detalhe = _chamar("set_fan_mode", {"fan_mode": fan_mode})
            if not ok:
                return SpokenError(f"Não consegui mudar o vento do ar: {detalhe}.")
            feitos.append(f"com vento {NOMES_FAN.get(fan_mode, fan_mode)}")

    if preset_mode:
        if not caps["preset_modes"]:
            # Caso real do Hisense 008-301: `supported_features` 393, sem PRESET_MODE.
            recusados.append(f"o ar do quarto não tem modo {preset_mode}")
        elif preset_mode not in caps["preset_modes"]:
            opcoes = ", ".join(caps["preset_modes"])
            recusados.append(f"o modo {preset_mode} não existe (tenho {opcoes})")
        else:
            ok, detalhe = _chamar("set_preset_mode", {"preset_mode": preset_mode})
            if not ok:
                return SpokenError(f"Não consegui mudar o modo do ar: {detalhe}.")
            feitos.append(f"no modo {preset_mode}")

    if temperatura is not None:
        minima = float(caps["min_temp"])
        maxima = float(caps["max_temp"])
        if temperatura < minima or temperatura > maxima:
            recusados.append(f"o ar só vai de {minima:.0f} a {maxima:.0f} graus")
            temperatura = min(max(temperatura, minima), maxima)
        ok, detalhe = _chamar("set_temperature", {"temperature": temperatura})
        if not ok:
            return SpokenError(f"Não consegui ajustar a temperatura do ar: {detalhe}.")
        feitos.append(f"em {temperatura:.0f} graus")

    if not feitos and not recusados:
        return _fala_estado(caps)

    frase = "Ajustei o ar" + (" " + ", ".join(feitos) if feitos else "") + "."
    if recusados:
        frase += " Mas " + "; ".join(recusados) + "."
    return frase


def _fala_estado(caps: Dict[str, Any]) -> str:
    """Retrato do ar agora — resposta de "como está o ar?"."""
    estado = caps.get("hvac_atual") or "off"
    if estado in ("off", "desconhecido", ""):
        return "O ar está desligado."
    partes = [f"O ar está ligado no modo {NOMES_HVAC.get(estado, estado)}"]
    if caps.get("fan_atual"):
        partes.append(f"com vento {NOMES_FAN.get(str(caps['fan_atual']).lower(), caps['fan_atual'])}")
    if caps.get("preset_atual"):
        partes.append(f"no modo {caps['preset_atual']}")
    if isinstance(caps.get("temperatura"), (int, float)):
        partes.append(f"em {float(caps['temperatura']):.0f} graus")
    frase = " ".join(partes) + "."
    ambiente = caps.get("temperatura_ambiente")
    if isinstance(ambiente, (int, float)):
        frase += f" O quarto está em {float(ambiente):.0f} graus."
    return frase


# ==========================================
# PARSER LOCAL (pt-BR falado)
# ==========================================

def _hvac_pedido(texto: str) -> Optional[str]:
    for padrao, valor in MAPA_HVAC:
        if re.search(padrao, texto):
            return valor
    return None


def _fan_pedido(texto: str) -> Optional[str]:
    for padrao, valor in MAPA_FAN:
        if re.search(padrao, texto):
            return valor
    return None


def _preset_pedido(texto: str) -> Optional[str]:
    for padrao, valor in MAPA_PRESET:
        if re.search(padrao, texto):
            return valor
    return None


def _temperatura_pedida(texto: str) -> Optional[int]:
    """'24', '24 graus', 'vinte e quatro graus' → 24 (faixa 10–35)."""
    numero = _RE_GRAUS.search(texto)
    if numero:
        valor = int(numero.group(1))
        if 10 <= valor <= 35:
            return valor

    achado = re.search(r"\b(vinte\s+e\s+\w+|trinta|dezesse\w+|dezoito|dezenove|dez|onze|doze|treze|quatorze|catorze|quinze)\b", texto)
    if not achado:
        return None
    palavras = achado.group(1).split()
    total = 0
    for palavra in palavras:
        if palavra == "e":
            continue
        valor = NUMEROS.get(palavra)
        if valor is None:
            return None
        total += valor
    return total if 10 <= total <= 35 else None


def parse_climate_local(mensagem: str):
    """
    Controla o ar-condicionado do quarto — `None` quando a frase não é sobre ele.

    Exemplo de escopo máximo: "liga o ar no baixo, no modo eco e em 24 graus" →
    `set_hvac_mode` (resfriar por padrão), `set_fan_mode: low`, `set_preset_mode: eco`
    (recusado com explicação, porque este aparelho não tem presets) e
    `set_temperature: 24`.
    """
    texto = (mensagem or "").strip()
    if not texto or len(texto) > 160:
        return None

    normalizado = _norm(texto)
    if not _RE_AR.search(normalizado):
        return None
    # "clima"/"temperatura" sozinhos são previsão do tempo: exigem o aparelho nomeado.
    if not _RE_AR_FORTE.search(normalizado) and not re.search(r"\bo\s+ar\b|\bno\s+ar\b|\bdo\s+ar\b", normalizado):
        return None
    # Ar-condicionado do carro, do escritório... não é o nosso.
    if re.search(r"\b(carro|carro|escritorio|trabalho|onibus|aviao)\b", normalizado):
        return None

    desligar = bool(re.search(r"\b(desliga|desligar|apaga|apagar)\s+(o\s+)?ar\b", normalizado))
    hvac = _hvac_pedido(normalizado)
    fan = _fan_pedido(normalizado)
    preset = _preset_pedido(normalizado)
    temperatura = _temperatura_pedida(normalizado)
    ligar = bool(_RE_LIGA.search(normalizado)) or bool(re.search(r"\bliga\s+(o\s+)?ar\b", normalizado))

    if desligar or hvac == "off":
        return aplicar(desligar=True)

    tem_pedido = bool(ligar or fan or preset or temperatura is not None or (hvac and hvac != "off"))
    if not tem_pedido:
        # Pergunta sobre o estado ("como está o ar?") em vez de comando.
        caps = capacidades()
        if caps is None:
            return SpokenError("Não consegui falar com o ar-condicionado agora.")
        return _fala_estado(caps)

    # Ligar sem modo explícito no pedido de ajuste: o modo continua o que estiver, mas
    # "liga o ar" pede resfriar (é o uso real da casa).
    if ligar and not hvac:
        hvac = "cool"
    if hvac in ("heat", "auto") and not ligar and not fan and not preset and temperatura is None:
        pass

    return aplicar(
        ligar=ligar,
        hvac_mode=hvac,
        fan_mode=fan,
        preset_mode=preset,
        temperatura=temperatura,
    )
