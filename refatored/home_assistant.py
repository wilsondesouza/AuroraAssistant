import re
import json
import time
import logging
import os
import random
import ssl
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit
from typing import Dict, Any, Optional, Tuple, List

try:
    import requests
except ImportError:
    requests = None

from refatored.command_result import SpokenError
from refatored.config import HA_CA_BUNDLE, HA_URL, HEADERS_HA, HA_TIMEOUT, sanitize_for_log
from refatored.conversation_memory import conversation_memory

logger = logging.getLogger(__name__)

# ==========================================
# REGISTRO DE DISPOSITIVOS E AUTOMAÇÕES
# ==========================================

DEVICE_REGISTRY: Dict[str, Dict[str, Any]] = {
    # Switches / Luzes
    "luz da sala": {
        "entity_id": "switch.sala",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle", "set_brightness"]
    },
    "luz da varanda": {
        "entity_id": "switch.varanda",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    "luz da garagem": {
        "entity_id": "switch.garagem",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    "luz da área": {
        "entity_id": "switch.area_de_servico_switch_1",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    "luz do meu quarto": {
        "entity_id": "switch.meu_quarto_switch_1",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    "luz do banheiro": {
        "entity_id": "switch.banheiro_switch_1",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    "luz do quarto": {
        "entity_id": "switch.quarto_switch_1",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    # TVs (Media Players)
    "tv do quarto": {
        "entity_id": "media_player.tv_samsung",
        "domain": "media_player",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    "tv da sala": {
        "entity_id": "media_player.philco_smart_tv",
        "domain": "media_player",
        "allowed_actions": ["turn_on", "turn_off", "toggle"]
    },
    # Automações Ar-Condicionado
    "ligar ar condicionado": {
        "entity_id": "automation.ligar_ar_condicionado",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "desligar ar condicionado": {
        "entity_id": "automation.desligar_ar_condicionado",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    # Automações Samsung TV (Quarto)
    "youtube no quarto": {
        "entity_id": "automation.samsung_tv_youtube",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "record no quarto": {
        "entity_id": "automation.samsung_tv_record",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "sbt no quarto": {
        "entity_id": "automation.samsung_tv_sbt",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "globo no quarto": {
        "entity_id": "automation.samsung_tv_globo",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "record news no quarto": {
        "entity_id": "automation.samsung_tv_record_news",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "manual do mundo no quarto": {
        "entity_id": "automation.samsung_tv_manual_do_mundo",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "nickelodeon no quarto": {
        "entity_id": "automation.samsung_tv_nickelodeon",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "três palavrinhas no quarto": {
        "entity_id": "automation.samsung_tv_3_palavrinhas",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "pinkfong no quarto": {
        "entity_id": "automation.samsung_tv_pinkfong",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "pocoyo no quarto": {
        "entity_id": "automation.samsung_tv_pocoyo",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "moranguinho no quarto": {
        "entity_id": "automation.samsung_tv_moranguinho",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "caze tv no quarto": {
        "entity_id": "automation.samsung_tv_caze_tv",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "ge tv no quarto": {
        "entity_id": "automation.samsung_tv_ge_tv",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "jovem pan news no quarto": {
        "entity_id": "automation.samsung_tv_jovem_pan_news",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    # Automações Android TV (Sala)
    "youtube na sala": {
        "entity_id": "automation.android_tv_youtube",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "aurora tv na sala": {
        "entity_id": "automation.android_tv_aurora_tv",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "tv live na sala": {
        "entity_id": "automation.android_tv_tv_live",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "stremio na sala": {
        "entity_id": "automation.android_tv_stremio",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
    "smart tube na sala": {
        "entity_id": "automation.android_tv_smart_tube",
        "domain": "automation",
        "allowed_actions": ["trigger"]
    },
}

# Sinônimos e variações naturais comuns
DEVICE_ALIASES: Dict[str, str] = {
    "luz de servico": "luz da área",
    "luz de serviço": "luz da área",
    "luz da area": "luz da área",
    "serviço": "luz da área",
    "servico": "luz da área",
    "area": "luz da área",
    "área": "luz da área",
    "lampada da sala": "luz da sala",
    "lâmpada da sala": "luz da sala",
    "sala": "luz da sala",
    "luz sala": "luz da sala",
    "quarto": "luz do quarto",
    "luz quarto": "luz do quarto",
    "banheiro": "luz do banheiro",
    "meu quarto": "luz do meu quarto",
    "meu": "luz do meu quarto",
    "varanda": "luz da varanda",
    "garagem": "luz da garagem",
    "televisao da sala": "tv da sala",
    "televisão da sala": "tv da sala",
    "televisao do quarto": "tv do quarto",
    "televisão do quarto": "tv do quarto",
    "cazé tv no quarto": "caze tv no quarto",
    "tres palavrinhas no quarto": "três palavrinhas no quarto",
}

# ==========================================
# PARSER LOCAL DETERMINÍSTICO (HA)
# ==========================================

# Regex para comandos de negação (devem ser rejeitados para evitar acionamentos acidentais)
# Cobre os auxiliares mais comuns do português falado: "não PRECISA ligar",
# "não QUERO acender", "não VOU desligar", "não É PRA apagar", "sem ligar", "nunca abrir".
RE_NEGACAO = re.compile(
    r"\bn(?:ã|a)o\s+"
    r"(?:(?:precis\w*|quer\w*|vou|vai|vamos|va|deve\w*|pode\w*|podia|tem|tenho|"
    r"é|e|era|estou|est\w*|consegue|conseguiu|adianta|dá|da|pra|para|mesmo|nem)\s+)*"
    r"(?:ligar|desligar|acender|apagar|ativar|desativar|tocar|abrir|fechar|"
    r"liga|desliga|acende|apaga|ativa|desativa|toca|abre|fecha)\b"
    r"|\b(?:sem|evita|evite|jamais|nunca)\s+"
    r"(?:ligar|desligar|acender|apagar|ativar|desativar|tocar|abrir|fechar)\b",
    re.IGNORECASE,
)

# Regex para DESLIGAR (prioritário sobre ligar, com limites de palavra \b)
RE_DESLIGAR = re.compile(r'\b(desligar(?:\s+a)?|apagar(?:\s+a)?|desativar(?:\s+a)?|desliga(?:\s+a)?|apaga(?:\s+a)?|desativa(?:\s+a)?|fechar(?:\s+a)?|fecha(?:\s+a)?)\b', re.IGNORECASE)

# Regex para LIGAR (com limites de palavra \b)
RE_LIGAR = re.compile(r'\b(ligar(?:\s+a)?|acender(?:\s+a)?|ativar(?:\s+a)?|liga(?:\s+a)?|acende(?:\s+a)?|ativa(?:\s+a)?|abrir(?:\s+a)?|abre(?:\s+a)?)\b', re.IGNORECASE)

# Regex para TOGGLE (alternar)
RE_TOGGLE = re.compile(r'\b(alternar|inverter|mudar o estado)\b', re.IGNORECASE)


def normalize_text(text: str) -> str:
    """Normaliza texto para facilitar correspondência determinística."""
    text = text.lower().strip()
    text = re.sub(r'[^\w\s]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text


_RE_ANAPHORA_PRONOUN = re.compile(
    r"\b(ela|ele|isso|mesma|mesmo|de\s+novo|novamente)\b",
    re.IGNORECASE,
)
_RE_ANAPHORA_PLURAL = re.compile(
    r"^(?:ent[aã]o\s+|agora\s+)?(?:pode\s+)?(?:desligar|apagar|ligar|acender|desliga|apaga|liga|acende)"
    r"\s+(?:elas|eles|todas(?:\s+elas)?|tudo)(?:\s+por\s+favor|\s+pra\s+mim)?$",
    re.IGNORECASE,
)
_RE_PURE_CONTEXTUAL_ACTION = re.compile(
    r"^(?:sim\s+|isso\s+|ent[aã]o\s+|agora\s+|a[ií]\s+)*(?:pode\s+)?"
    r"(?:ligar|desligar|acender|apagar|liga|desliga|acende|apaga|alternar|inverter)"
    r"(?:\s+(?:ela|ele|isso|l[aá]|a[ií]|pra\s+mim|por\s+favor|ent[aã]o|de\s+novo|novamente))*$",
    re.IGNORECASE,
)
_RE_NON_HA_OBJECT = re.compile(
    r"\b(musica|som|faixa|timer|cronometro|alarme|lembrete|memoria|forno|panela|fogao)\b",
    re.IGNORECASE,
)
_RE_NOT_DIRECT_ACTUATION = re.compile(
    r"\b(lembr(?:a|ar|e)|esquec(?:e|er|a)|memoriz|anot(?:a|ar|e)|guard(?:a|ar|e)|"
    r"tenho\s+que|tinha\s+que|preciso\s+(?:ligar|desligar|apagar|acender)|"
    r"que\s+horas|quando\s+eu|se\s+(?:tiver|estiver|fizer|passar)|"
    r"(?:vou|vamos|pretendo|quero)\s+(?:ligar|desligar|apagar|acender))\b",
    re.IGNORECASE,
)
_RE_COMPOUND_SPLIT = re.compile(
    r"\s*(?:,|;|\be\s+tamb[ée]m\b|\be\s+depois\b|\bdepois\b|\be\b)\s*",
    re.IGNORECASE,
)


def _match_target_device(texto: str) -> Optional[str]:
    """Localiza o nome canônico de um dispositivo ou alias no trecho normalizado."""
    todos_dispositivos = sorted(DEVICE_REGISTRY.keys(), key=len, reverse=True)
    for nome in todos_dispositivos:
        if nome in texto:
            return nome

    for alias, canonico in sorted(DEVICE_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", texto):
            return canonico

    return None


def _find_action_end(texto: str) -> Optional[int]:
    """Retorna a posição final do primeiro verbo de ação encontrado."""
    match = None
    for regex in (RE_DESLIGAR, RE_LIGAR, RE_TOGGLE):
        encontrado = regex.search(texto)
        if encontrado and (match is None or encontrado.start() < match.start()):
            match = encontrado
    return match.end() if match else None


def _match_target_device_apos_acao(texto: str) -> Optional[str]:
    """
    Resolve o dispositivo priorizando o trecho POSTERIOR ao verbo de ação, e só então
    a frase inteira. Corrige o caso "a luz da sala está queimada, liga a da varanda",
    em que o parser antigo escolhia o primeiro dispositivo mencionado (a sala).
    """
    action_end = _find_action_end(texto)
    if action_end is not None:
        trecho = texto[action_end:].strip()
        achado = _match_target_device(trecho) if trecho else None
        if achado:
            return achado
    return _match_target_device(texto)


def parse_home_assistant_local(
    mensagem: str,
    last_target: Optional[str] = None,
    inherited_action: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Parser determinístico local para comandos simples do Home Assistant.
    Resolve o bug crítico onde 'desligar' continha 'ligar' e suporta anáfora
    de curto prazo ('agora apaga ela') quando last_target está disponível.
    Retorna dicionário de intenção ou None se não identificado.
    """
    if not mensagem:
        return None

    texto = normalize_text(mensagem)
    if not texto:
        return None

    # 1. Se contiver negação ("não ligar a luz", "não desligar"), rejeita
    if RE_NEGACAO.search(texto):
        logger.warning(f"Comando com negação detectado: '{mensagem}'. Ignorando por segurança.")
        return {"error": "negation_detected"}

    # 1.b. Ignorar frases de lembrete, obrigação futura, pergunta de horário ou condicional
    #      (ex: 'me lembra que tenho que desligar o forno' ou 'se estiver calor liga o ar')
    if _RE_NOT_DIRECT_ACTUATION.search(texto) or mensagem.strip().endswith("?"):
        return None

    # 2. Identificar ação com prioridade para DESLIGAR e com limites de palavra (\b)
    action = None
    if RE_DESLIGAR.search(texto):
        action = "turn_off"
    elif RE_LIGAR.search(texto):
        action = "turn_on"
    elif RE_TOGGLE.search(texto):
        action = "toggle"
    elif inherited_action:
        action = inherited_action

    # Caso especial: ar condicionado ("ligar o ar condicionado" / "desligar o ar condicionado")
    if "ar condicionado" in texto or "ar" in texto.split():
        if action == "turn_off" or "desligar" in texto or "desliga" in texto:
            return {"action": "trigger", "target_name": "desligar ar condicionado", "parameters": {}}
        elif action == "turn_on" or "ligar" in texto or "liga" in texto:
            return {"action": "trigger", "target_name": "ligar ar condicionado", "parameters": {}}

    # 3. Identificar dispositivo ou automação (prioriza o alvo citado após o verbo)
    target_name = _match_target_device_apos_acao(texto)

    # 4. Resolução anafórica contextual ("acende/apaga ela", "pode apagar por favor")
    #    Exige que não haja objeto estranho ('forno', 'música') e que a frase seja uma ação
    #    contextual pura ou contenha pronome anafórico explícito.
    if (
        not target_name
        and last_target
        and last_target in DEVICE_REGISTRY
        and action is not None
        and not _RE_NON_HA_OBJECT.search(texto)
        and _RE_PURE_CONTEXTUAL_ACTION.match(texto)
    ):
        if last_target in ("ligar ar condicionado", "desligar ar condicionado"):
            ar_target = (
                "desligar ar condicionado"
                if action == "turn_off"
                else "ligar ar condicionado"
            )
            return {"action": "trigger", "target_name": ar_target, "parameters": {}}
        target_name = last_target
        logger.info(f"parse_local resolveu referência contextual para '{target_name}'")

    if not target_name:
        logger.debug(f"parse_local: nenhum dispositivo reconhecido em '{mensagem}'")
        return None

    device_info = DEVICE_REGISTRY[target_name]

    # Se for uma automação (ex: TV canais, apps), o comando é disparado com 'trigger'
    if device_info["domain"] == "automation":
        action = "trigger"
    elif not action:
        # Se encontrou o dispositivo mas não encontrou ação clara
        logger.debug(f"parse_local: dispositivo '{target_name}' encontrado, mas sem ação clara")
        return None

    logger.info(f"parse_local sucesso: action={action}, target={target_name}")
    return {
        "action": action,
        "target_name": target_name,
        "parameters": {}
    }


def parse_home_assistant_multi_local(
    mensagem: str,
    last_target: Optional[str] = None,
    last_targets_list: Optional[List[str]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Parser determinístico local com suporte a múltiplos comandos na mesma frase
    (ex: 'apaga a luz da sala e liga o ar condicionado' ou 'apaga a luz da sala e a luz da varanda'),
    além de anáfora plural ('apaga elas') após consultar vários dispositivos ligados.
    Retorna lista de intenções ou None se nenhum comando HA determinístico for detectado.
    """
    if not mensagem:
        return None

    texto_inteiro = normalize_text(mensagem)
    if RE_NEGACAO.search(texto_inteiro):
        logger.warning(f"Comando composto com negação detectado: '{mensagem}'. Ignorando.")
        return [{"error": "negation_detected"}]

    if _RE_NOT_DIRECT_ACTUATION.search(texto_inteiro) or mensagem.strip().endswith("?"):
        return None

    # Anáfora plural ("apaga elas", "desliga todas") após listar dispositivos ligados
    if (
        last_targets_list
        and len(last_targets_list) >= 2
        and _RE_ANAPHORA_PLURAL.match(texto_inteiro)
    ):
        acao_plural = "turn_off" if RE_DESLIGAR.search(texto_inteiro) else "turn_on"
        return [
            {"action": acao_plural, "target_name": alvo, "parameters": {}}
            for alvo in last_targets_list
            if alvo in DEVICE_REGISTRY
        ]

    partes = [p.strip() for p in _RE_COMPOUND_SPLIT.split(mensagem) if p and p.strip()]
    if len(partes) >= 2:
        intencoes: List[Dict[str, Any]] = []
        acao_herdada: Optional[str] = None
        todos_validos = True

        for parte in partes:
            parsed = parse_home_assistant_local(
                parte,
                last_target=None,
                inherited_action=acao_herdada,
            )
            if parsed and "error" not in parsed:
                intencoes.append(parsed)
                if parsed["action"] in ("turn_on", "turn_off", "toggle"):
                    acao_herdada = parsed["action"]
            else:
                todos_validos = False
                break

        if todos_validos and len(intencoes) >= 2:
            # Remover duplicatas exatas consecutivas preservando ordem
            unicas: List[Dict[str, Any]] = []
            vistas = set()
            for item in intencoes:
                chave = (item["action"], item["target_name"])
                if chave not in vistas:
                    vistas.add(chave)
                    unicas.append(item)
            logger.info(f"parse_multi_local detectou {len(unicas)} comandos compostos.")
            return unicas

    unico = parse_home_assistant_local(mensagem, last_target=last_target)
    return [unico] if unico else None


# ==========================================
# EXTRAÇÃO E VALIDAÇÃO DE JSON
# ==========================================

def extrair_json(texto: str) -> Optional[str]:
    """
    Extrai JSON da resposta da LLM de forma balanceada.
    Resolve o bug crítico onde regex cortava o JSON no primeiro '}' em objetos aninhados.
    """
    if not texto:
        return None

    texto = texto.strip()

    # 1. Se estiver encapsulado em bloco de código Markdown ```json ... ```
    md_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', texto, re.IGNORECASE)
    bloco = md_match.group(1).strip() if md_match else texto

    # 2. Tentar decodificar diretamente o bloco limpo
    try:
        json.loads(bloco)
        return bloco
    except Exception:
        pass

    # 3. Parser balanceador de chaves para encontrar o objeto JSON mais externo
    start_idx = bloco.find('{')
    if start_idx == -1:
        return None

    depth = 0
    in_string = False
    escape_next = False

    for i in range(start_idx, len(bloco)):
        char = bloco[i]

        if escape_next:
            escape_next = False
            continue

        if char == '\\':
            escape_next = True
            continue

        if char == '"':
            in_string = not in_string
            continue

        if not in_string:
            if char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    candidato = bloco[start_idx:i + 1].strip()
                    try:
                        json.loads(candidato)
                        return candidato
                    except Exception:
                        pass

    return None


def _validar_item_intencao(item: Any) -> Tuple[bool, Optional[str]]:
    if not isinstance(item, dict):
        return False, "invalid_type_not_dict"

    action = item.get("action")
    target_name = item.get("target_name")
    parameters = item.get("parameters", {})

    if not isinstance(action, str) or not action.strip():
        return False, "missing_or_invalid_action"

    if not isinstance(target_name, str) or not target_name.strip():
        return False, "missing_or_invalid_target_name"

    if not isinstance(parameters, dict):
        return False, "parameters_must_be_dict"

    return True, None


def validar_esquema_intencao(intencao_data: Any) -> Tuple[bool, Optional[str]]:
    """
    Valida rigorosamente o esquema retornado da LLM.
    Aceita objeto único {"action", "target_name", "parameters"} OU lote em passo único
    {"actions": [{"action", "target_name", "parameters"}, ...]}, além de {"error": ...}.
    Garante que não aceitaremos tipos inesperados, listas soltas na raiz ou campos malformados.
    """
    if not isinstance(intencao_data, dict):
        return False, "invalid_type_not_dict"

    if "error" in intencao_data:
        return True, None  # Objeto de erro esperado (ex: unknown_device)

    if "actions" in intencao_data:
        actions_list = intencao_data.get("actions")
        if not isinstance(actions_list, list) or not actions_list:
            return False, "actions_must_be_non_empty_list"
        if len(actions_list) > 8:
            return False, "too_many_actions"
        for item in actions_list:
            ok, motivo = _validar_item_intencao(item)
            if not ok:
                return False, motivo
        return True, None

    return _validar_item_intencao(intencao_data)


# ==========================================
# RESOLUÇÃO SEGURA DE COMANDOS HA
# ==========================================

def resolver_comando(intencao: Dict[str, Any]) -> Dict[str, Any]:
    """
    Valida e resolve a intenção abstrata em comando concreto para a API do HA.
    CORREÇÃO CRÍTICA: Os parâmetros da LLM NUNCA podem sobrescrever o entity_id.
    """
    if not isinstance(intencao, dict):
        return {"error": "invalid_format"}

    if "error" in intencao:
        return intencao

    target_name = (intencao.get("target_name") or "").lower().strip()
    action = (intencao.get("action") or "").lower().strip()
    parameters = intencao.get("parameters", {})

    # Resolver aliases se necessário
    if target_name in DEVICE_ALIASES:
        target_name = DEVICE_ALIASES[target_name]

    # Validar se o alvo existe no registro autorizado
    if target_name not in DEVICE_REGISTRY:
        logger.warning(f"resolver_comando: Dispositivo não encontrado: '{target_name}'")
        return {"error": "unknown_device"}

    device = DEVICE_REGISTRY[target_name]
    entity_id = device["entity_id"]
    domain = device["domain"]
    allowed_actions = device["allowed_actions"]

    # Mapear automações de forma consistente
    if domain == "automation":
        action = "trigger"
        service = "trigger"
    elif action == "set_brightness":
        # No Home Assistant, brilho geralmente usa light.turn_on com brightness_pct
        service = "turn_on"
    else:
        service = action

    # Validar se a ação é permitida para este dispositivo
    if action not in allowed_actions:
        logger.warning(f"resolver_comando: Ação '{action}' não permitida para '{target_name}'. Permitidas: {allowed_actions}")
        return {"error": "action_not_allowed"}

    # CONSTRUÇÃO SEGURA DO PAYLOAD:
    # Whitelist de campos permitidos conforme o domínio. 'entity_id' NUNCA vem do payload da LLM.
    safe_data: Dict[str, Any] = {}

    if action in ("add_item", "remove_item", "update_item") and domain == "todo":
        # Listas do Home Assistant (entidade `todo`): só o texto do item é aceito.
        # Qualquer outra chave vinda da LLM é descartada — o entity_id continua
        # vindo exclusivamente do DEVICE_REGISTRY.
        item = parameters.get("item")
        if isinstance(item, str) and item.strip():
            safe_data["item"] = item.strip()[:200]
    elif action == "set_brightness":
        # Validação do brilho
        if "brightness_pct" in parameters:
            try:
                pct = int(parameters["brightness_pct"])
                safe_data["brightness_pct"] = max(0, min(100, pct))
            except (ValueError, TypeError):
                pass
        elif "brightness" in parameters:
            try:
                b = int(parameters["brightness"])
                safe_data["brightness"] = max(0, min(255, b))
            except (ValueError, TypeError):
                pass

    comando = {
        "domain": domain,
        "service": service,
        "entity_id": entity_id,
        "data": safe_data,
        "target_name": target_name
    }

    logger.debug(f"resolver_comando sucesso: {comando}")
    return comando


# ==========================================
# EXECUÇÃO HTTP NO HOME ASSISTANT
# ==========================================

class HAConfigError(ValueError):
    pass


def _validar_config_ha():
    """
    Valida `HA_URL` e `HA_CA_BUNDLE` uma vez, para REST e WebSocket.

    Antes essa checagem vivia só dentro de `_transport_options` (REST). O WebSocket
    ficava de fora — e era exatamente ali que o certificado self-signed quebrava.
    """
    try:
        uri = urlsplit(HA_URL)
        _ = uri.port  # validar inclusive uma porta explícita inválida
    except ValueError as exc:
        raise HAConfigError("HA_URL inválida.") from exc
    if (uri.scheme not in {'https', 'http'} or not uri.hostname or uri.username is not None
            or uri.password is not None or uri.query or uri.fragment):
        raise HAConfigError('Confira HA_URL: use a base HTTPS do Home Assistant.')
    if uri.scheme == 'http' and (HA_CA_BUNDLE or uri.hostname not in {'localhost', '127.0.0.1', '::1'}):
        raise HAConfigError('Use HTTPS para o Home Assistant. O token não foi enviado.')
    if HA_CA_BUNDLE and not (os.path.isabs(HA_CA_BUNDLE) and os.path.isfile(HA_CA_BUNDLE)
                               and os.access(HA_CA_BUNDLE, os.R_OK)):
        raise HAConfigError('HA_CA_BUNDLE deve apontar para um arquivo PEM absoluto e legível pelo serviço.')
    return uri


def ssl_context_ha() -> Optional[ssl.SSLContext]:
    """
    Contexto TLS do Home Assistant — a **mesma** confiança do REST.

    Existia uma assimetria que só aparecia em produção, com certificado self-signed:
    o `requests` recebia `verify=HA_CA_BUNDLE` e conversava com o HA; o
    `websocket-client` não conhece `verify=` e validava contra a loja do sistema, então
    o WebSocket morria com

        [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
        self-signed certificate in certificate chain

    Devolve `None` quando o HA é `http://` (não há TLS a configurar).
    """
    uri = _validar_config_ha()
    if uri.scheme == 'http':
        return None

    if not HA_CA_BUNDLE:
        # Sem PEM: confiança do sistema (Let's Encrypt, CA interna já instalada etc.).
        return ssl.create_default_context()

    try:
        return ssl.create_default_context(cafile=HA_CA_BUNDLE)
    except (ssl.SSLError, OSError) as exc:
        raise HAConfigError(
            'HA_CA_BUNDLE existe, mas não carregou como PEM ('
            + sanitize_for_log(str(exc))
            + '). Use o certificado da CA que assinou o Home Assistant, não o do servidor.'
        ) from exc


def websocket_sslopt() -> Dict[str, Any]:
    """
    Opções de TLS para `websocket.create_connection` (`sslopt=`).

    O `websocket-client` aceita um `SSLContext` pronto em `sslopt["context"]` — é o que
    garante a mesma verificação de cadeia e de nome (SAN) que o REST faz.
    """
    contexto = ssl_context_ha()
    return {"context": contexto} if contexto is not None else {}


def _transport_options(*, authenticated=True):
    """Escopo HA apenas: nunca alterar confiança de Navidrome, LLM, Web ou TTS."""
    uri = _validar_config_ha()
    options = dict(headers=HEADERS_HA if authenticated else {}, timeout=HA_TIMEOUT,
                   verify=HA_CA_BUNDLE or True, allow_redirects=False)
    if not authenticated:
        options['auth'] = lambda prepared: prepared  # não deixar ~/.netrc injetar Authorization no diagnóstico
    if uri.scheme == 'http':
        # Compatibilidade com o HA local, sem encaminhar HTTP por proxy de ambiente.
        options['proxies'] = {'http': '', 'all': ''}
    return options


def _trust_failure(exc):
    if isinstance(exc, HAConfigError):
        logger.error('Configuração do cliente HA: %s', exc)
        return str(exc)
    logger.error('TLS do HA falhou; confira CA, cadeia e SAN de HA_URL. Detalhe: %s', sanitize_for_log(str(exc)))
    return 'Não consegui validar a conexão TLS com o Home Assistant. Confira a CA e o nome do servidor no Orange Pi.'


# ==========================================
# FRASES DE RESPOSTA DA CASA (com variação)
# ==========================================
#
# Sempre a mesma frase vira ruído: depois da terceira vez o cérebro para de ouvir
# "Comando executado com sucesso" do mesmo jeito que para de ouvir o próprio nome.
# Cada família tem variantes de tamanho e tom parecidos, e nunca repetimos a anterior
# da mesma família — variação de verdade, não sorteio que pode cair duas vezes igual.

_frases_lock = threading.Lock()
_ultima_frase: Dict[str, str] = {}


def frase_variada(chave: str, opcoes: Tuple[str, ...]) -> str:
    """
    Escolhe uma variante de `opcoes` para a família `chave`.

    Evita repetir a última escolhida da mesma família; com uma opção só, devolve ela.
    """
    if not opcoes:
        return ""
    if len(opcoes) == 1:
        return opcoes[0]
    with _frases_lock:
        anterior = _ultima_frase.get(chave)
        candidatas = tuple(f for f in opcoes if f != anterior) or opcoes
        escolhida = random.choice(candidatas)
        _ultima_frase[chave] = escolhida
        return escolhida


FRASES_SUCESSO = (
    "Feito.",
    "Pronto, já executei.",
    "Tá feito.",
    "Comando enviado para a casa.",
    "Ok, feito.",
    "Beleza, já mandei.",
)

FRASES_SUCESSO_LOTE = (
    "Todos os {n} comandos foram executados com sucesso.",
    "Feito: os {n} comandos foram executados.",
    "Pronto, executei os {n} comandos que você pediu.",
    "Tá tudo feito — os {n} comandos foram.",
    "Beleza, os {n} comandos rodaram sem erro.",
)

FRASES_ERRO_HA = {
    "unknown_device": (
        "Não achei esse dispositivo no registro da casa.",
        "Esse dispositivo não está cadastrado aqui.",
        "Não conheço esse aparelho — ele está no registro do Home Assistant?",
        "Hmm, não encontrei esse dispositivo.",
    ),
    "action_not_allowed": (
        "Essa ação não é permitida para esse dispositivo.",
        "Não posso fazer isso com esse aparelho.",
        "Esse comando não vale para esse dispositivo.",
    ),
    "negation_detected": (
        "Deixei de lado: a frase tinha uma negação.",
        "Não executei, porque o pedido veio negado.",
        "Melhor não mexer nisso — entendi como negação.",
    ),
    "invalid_json": (
        "Não consegui entender o pedido.",
        "O comando chegou num formato que eu não sei ler.",
        "Não deu para interpretar esse comando.",
    ),
    "no_response": (
        "O serviço de automação não respondeu.",
        "Ninguém respondeu do lado do Home Assistant.",
        "Fiquei sem resposta do serviço de automação.",
    ),
}

FRASES_FALHA_HA = (
    "O Home Assistant devolveu erro ao executar a ação.",
    "O Home Assistant recusou a ação.",
    "Deu erro do lado do Home Assistant.",
    "A casa respondeu com erro.",
)

FRASES_ERRO_DESCONHECIDO = (
    "Erro ao processar comando.",
    "Deu problema ao preparar esse comando.",
    "Não consegui preparar esse comando.",
)


def executar_comando_ha(comando: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Envia o comando resolvido para a REST API do Home Assistant.
    Retorna (sucesso: bool, mensagem_resposta: str).
    """
    if "error" in comando:
        erro = comando["error"]
        opcoes = FRASES_ERRO_HA.get(erro)
        if opcoes:
            return False, frase_variada(f"erro:{erro}", opcoes)
        return False, frase_variada("erro:desconhecido", FRASES_ERRO_DESCONHECIDO)

    domain = comando["domain"]
    service = comando["service"]
    entity_id = comando["entity_id"]
    data = comando.get("data", {})

    # Garantia final: payload contém rigorosamente o entity_id validado
    payload = {"entity_id": entity_id}
    if data:
        # data já foi higienizada pela whitelist em resolver_comando
        payload.update(data)

    url = f"{HA_URL}/api/services/{domain}/{service}"
    logger.info("Enviando para HA: serviço %s.%s, entidade %s", domain, service, entity_id)

    if requests is None:
        logger.error("Biblioteca 'requests' não instalada.")
        return False, "Biblioteca de requisições HTTP ausente."

    try:
        resp = requests.post(
            url,
            json=payload,
            **_transport_options(),
        )
        logger.debug(f"Resposta HA: HTTP {resp.status_code}")

        if resp.status_code in (200, 201, 204):
            return True, frase_variada("sucesso", FRASES_SUCESSO)
        else:
            logger.error(f"Erro HA: status={resp.status_code}, corpo={sanitize_for_log(resp.text[:300])}")
            return False, frase_variada("falha_http", FRASES_FALHA_HA)
    except (HAConfigError, requests.exceptions.SSLError) as e:
        return False, _trust_failure(e)
    except requests.exceptions.Timeout:
        logger.error("Timeout ao comunicar com Home Assistant.")
        return False, "Tempo de resposta esgotado no Home Assistant."
    except Exception as e:
        logger.error(f"Exceção ao comunicar com Home Assistant: {e}")
        return False, "Falha de conexão com o Home Assistant."


_RE_ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


def chamar_servico_ha(
    domain: str,
    service: str,
    data: Dict[str, Any],
) -> Tuple[bool, str]:
    """
    Chama um serviço do HA com payload livre (TV, ar-condicionado, mídia).

    Diferente de `executar_comando_ha`, aqui o `data` não passou pela whitelist do
    `DEVICE_REGISTRY` — quem chama monta tudo (volume, `fan_mode`, canal...). Em troca,
    o `entity_id` é validado no formato `dominio.objeto` antes de entrar na URL, e o
    domínio/serviço também, para nada de barra/curinga virar caminho de API.

    Devolve `(ok, detalhe)`: o detalhe é a mensagem de erro do HA (útil para dizer
    *por que* não deu, em vez de um "não consegui" genérico).
    """
    dominio = (domain or "").strip().lower()
    servico = (service or "").strip().lower()
    if not re.fullmatch(r"[a-z_]+", dominio) or not re.fullmatch(r"[a-z_]+", servico):
        return False, "serviço inválido"

    payload = dict(data or {})
    entidade = str(payload.get("entity_id") or "").strip()
    if entidade and not _RE_ENTITY_ID.match(entidade):
        return False, "entidade inválida"

    if requests is None:
        return False, "Biblioteca de requisições HTTP ausente."

    url = f"{HA_URL}/api/services/{dominio}/{servico}"
    logger.info("HA: serviço %s.%s (%s)", dominio, servico, entidade or "sem entidade")
    try:
        resp = requests.post(url, json=payload, **_transport_options())
    except (HAConfigError, requests.exceptions.SSLError) as exc:
        logger.warning("Falha de TLS ao chamar %s.%s: %s", dominio, servico, exc)
        return False, "falha de TLS com o Home Assistant"
    except requests.exceptions.Timeout:
        return False, "tempo esgotado no Home Assistant"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Falha de rede ao chamar %s.%s: %s", dominio, servico, exc)
        return False, "falha de conexão com o Home Assistant"

    if resp.status_code in (200, 201, 204):
        return True, ""

    detalhe = ""
    try:
        corpo = resp.json()
        if isinstance(corpo, dict):
            detalhe = str(corpo.get("message") or corpo.get("error") or "")
    except ValueError:
        detalhe = ""
    logger.warning(
        "HA recusou %s.%s (HTTP %s): %s",
        dominio,
        servico,
        resp.status_code,
        sanitize_for_log(detalhe or resp.text[:200]),
    )
    return False, detalhe or f"o Home Assistant respondeu HTTP {resp.status_code}"


def resolver_lista_comandos(intencao_ou_lote: Any) -> List[Dict[str, Any]]:
    """
    Converte uma intenção única, um dicionário {'actions': [...]} ou uma lista de intenções
    em uma lista de comandos resolvidos e validados via DEVICE_REGISTRY.
    """
    if isinstance(intencao_ou_lote, list):
        return [resolver_comando(item) for item in intencao_ou_lote]

    if isinstance(intencao_ou_lote, dict):
        if "actions" in intencao_ou_lote and isinstance(intencao_ou_lote["actions"], list):
            return [resolver_comando(item) for item in intencao_ou_lote["actions"]]
        return [resolver_comando(intencao_ou_lote)]

    return [{"error": "invalid_format"}]


def executar_lote_ha(
    comandos: List[Dict[str, Any]],
) -> Tuple[bool, str, Optional[str]]:
    """
    Executa 1 ou múltiplos comandos validados no Home Assistant em sequência.
    Retorna (sucesso_geral, mensagem_resumo, ultimo_target_acionado).
    """
    if not comandos:
        return False, "Nenhum comando válido para executar.", None

    if len(comandos) == 1:
        ok, msg = executar_comando_ha(comandos[0])
        ultimo = comandos[0].get("target_name") if ok else None
        return ok, msg, ultimo

    sucessos = 0
    erros: List[str] = []
    ultimo_target: Optional[str] = None

    for cmd in comandos:
        ok, msg = executar_comando_ha(cmd)
        if ok:
            sucessos += 1
            if cmd.get("target_name"):
                ultimo_target = cmd["target_name"]
        else:
            erros.append(msg)

    if sucessos == len(comandos):
        return True, frase_variada("sucesso_lote", FRASES_SUCESSO_LOTE).format(n=sucessos), ultimo_target
    if sucessos > 0:
        return (
            True,
            f"Consegui executar {sucessos} de {len(comandos)} comandos, mas um deles falhou.",
            ultimo_target,
        )
    return False, erros[0] if erros else "Não consegui executar os comandos.", None


# ==========================================
# CONSULTA DE ESTADO NO HOME ASSISTANT (GET /api/states)
# ==========================================

_RE_HA_STATE_QUERY_SINGLE = re.compile(
    r"\b(?:est[áa]|t[áa]|ficou|continua)\s+(?:ligad[oa]|desligad[oa]|aces[oa]|apagad[oa])\b|"
    r"\b(?:como\s+(?:est[áa]|t[áa])\s+(?:a|o)\s+(?:luz|tv|televis[ãa]o))\b",
    re.IGNORECASE,
)

_RE_HA_STATE_QUERY_ALL = re.compile(
    r"\b(?:quais\s+(?:s[ãa]o\s+as\s+)?(?:luzes|tvs|coisas)\s+(?:que\s+)?(?:est[ãa]o|t[ãa]o|ficaram)\s+(?:ligad[oa]s|acesas)|"
    r"tem\s+alguma\s+(?:luz|tv|coisa)\s+(?:ligada|acesa)|"
    r"ficou\s+alguma\s+(?:luz|tv|coisa)\s+(?:ligada|acesa)|"
    r"o\s+que\s+(?:est[áa]|t[áa]|ficou)\s+(?:ligado|aceso)(?:\s+em\s+casa)?)\b",
    re.IGNORECASE,
)


def consultar_estado_dispositivo_ha(nome_dispositivo: str) -> str:
    """Consulta o estado atual ('on'/'off'/etc.) de um dispositivo registrado no HA."""
    alvo_norm = normalize_text(nome_dispositivo or "")
    canonico = (
        alvo_norm
        if alvo_norm in DEVICE_REGISTRY
        else DEVICE_ALIASES.get(alvo_norm) or _match_target_device(alvo_norm)
    )
    if not canonico or canonico not in DEVICE_REGISTRY:
        return SpokenError("Olha, não encontrei esse dispositivo no meu cadastro da casa.")

    device = DEVICE_REGISTRY[canonico]
    if device["domain"] == "automation":
        return f"O item {canonico} é uma automação de disparo rápido, então não guarda estado ligado ou desligado."

    if requests is None:
        return SpokenError("A biblioteca de conexão não está disponível para consultar o Home Assistant.")

    entity_id = device["entity_id"]
    url = f"{HA_URL}/api/states/{entity_id}"

    try:
        resp = requests.get(url, **_transport_options())
        if resp.status_code != 200:
            logger.warning(f"Consulta de estado HA retornou HTTP {resp.status_code} para {entity_id}")
            return SpokenError(f"Não consegui conferir o estado de {canonico} no Home Assistant agora.")

        dados = resp.json()
        state = str(dados.get("state", "")).lower()
        eh_luz = canonico.startswith("luz")

        if state in ("on", "playing", "idle", "paused"):
            conversation_memory.record_ha_target(canonico, state="on")
            estado_fala = "acesa" if eh_luz else "ligada"
            verbo_oposto = "apague" if eh_luz else "desligue"
            return (
                f"Dei uma olhada aqui e a {canonico} tá {estado_fala} "
                f"— quer que eu {verbo_oposto}?"
            )
        elif state in ("off", "standby"):
            conversation_memory.record_ha_target(canonico, state="off")
            estado_fala = "apagada" if eh_luz else "desligada"
            verbo_oposto = "acenda" if eh_luz else "ligue"
            return (
                f"Conferi aqui: a {canonico} tá {estado_fala} "
                f"— quer que eu {verbo_oposto}?"
            )
        elif state in ("unavailable", "unknown"):
            conversation_memory.record_ha_target(canonico, state=state)
            return SpokenError(f"Olha, a {canonico} aparece como indisponível ou sem sinal no Home Assistant agora.")
        conversation_memory.record_ha_target(canonico, state=state)
        return f"O estado atual de {canonico} no Home Assistant é {state}."
    except (HAConfigError, requests.exceptions.SSLError) as e:
        return SpokenError(_trust_failure(e))
    except Exception as e:
        logger.error(f"Erro ao consultar estado de {entity_id}: {e}")
        return SpokenError("Tive um probleminha de conexão ao consultar o Home Assistant agora.")


def listar_dispositivos_ligados_ha() -> str:
    """Lista quais interruptores/luzes/TVs registrados no DEVICE_REGISTRY estão ligados."""
    if requests is None:
        return SpokenError("A biblioteca de conexão não está disponível no momento.")

    # Mapear entity_id -> nome amigável apenas para entidades com estado real (não automações)
    mapa_entidades = {
        info["entity_id"]: nome
        for nome, info in DEVICE_REGISTRY.items()
        if info.get("domain") != "automation"
    }

    url = f"{HA_URL}/api/states"
    try:
        resp = requests.get(url, **_transport_options())
        if resp.status_code != 200:
            return SpokenError("Não consegui consultar a lista de estados do Home Assistant agora.")

        estados = resp.json()
        if not isinstance(estados, list):
            return SpokenError("Recebi uma resposta inesperada do Home Assistant.")

        ligados: List[str] = []
        for item in estados:
            if not isinstance(item, dict):
                continue
            eid = item.get("entity_id")
            if eid in mapa_entidades:
                st = str(item.get("state", "")).lower()
                if st in ("on", "playing", "idle", "paused"):
                    ligados.append(mapa_entidades[eid])

        if not ligados:
            return "Dei uma geral aqui e tá tudo desligado em casa no momento."

        conversation_memory.record_ha_targets_list(ligados, state="on")
        if len(ligados) == 1:
            eh_luz = ligados[0].startswith("luz")
            verbo = "apague" if eh_luz else "desligue"
            return f"Olha, no momento só a {ligados[0]} tá ligada — quer que eu {verbo} ela?"
        lista_txt = ", ".join(ligados[:-1]) + f" e {ligados[-1]}"
        return f"Conferi aqui em casa e estão ligadas: {lista_txt} — quer que eu desligue elas?"
    except (HAConfigError, requests.exceptions.SSLError) as e:
        return SpokenError(_trust_failure(e))
    except Exception as e:
        logger.error(f"Erro ao listar estados do Home Assistant: {e}")
        return SpokenError("Não consegui verificar os dispositivos do Home Assistant no momento.")


def parse_ha_state_query_local(mensagem: str) -> Optional[str]:
    """
    Identifica perguntas locais sobre estado da casa ('tem alguma luz acesa?',
    'a luz da garagem tá ligada?') sem acionar dispositivos por engano.
    """
    if not mensagem:
        return None

    if _RE_HA_STATE_QUERY_ALL.search(mensagem):
        return listar_dispositivos_ligados_ha()

    if _RE_HA_STATE_QUERY_SINGLE.search(mensagem):
        texto_norm = normalize_text(mensagem)
        alvo = _match_target_device(texto_norm)
        if alvo:
            return consultar_estado_dispositivo_ha(alvo)

    return None


# ==========================================
# LEITURA CRUA DE ENTIDADES (F4.1 — avisos proativos)
# ==========================================
# `consultar_estado_dispositivo_ha` só conhece o DEVICE_REGISTRY e devolve fala pronta.
# Regra de aviso precisa do contrário: qualquer entity_id (inclusive sensor) e o dado
# cru, para comparar número, estado e instante.

def read_entity_state(entity_id: str) -> Optional[Dict[str, Any]]:
    """
    Estado cru de uma entidade: `{entity_id, state, attributes, last_changed}`.

    Devolve `None` quando não há como responder (sem `requests`, HTTP != 200, JSON
    estranho, URL inválida). Quem chama decide o que fazer com o silêncio — o motor de
    avisos, por exemplo, pula o ciclo em vez de anunciar "não consegui".
    """
    entidade = (entity_id or "").strip()
    if not entidade or "/" in entidade:
        return None
    if requests is None:
        return None

    try:
        resp = requests.get(f"{HA_URL}/api/states/{entidade}", **_transport_options())
    except HAConfigError:
        logger.warning("HA_URL recusada ao consultar %s.", entidade)
        return None
    except Exception as exc:  # noqa: BLE001 — rede: qualquer falha é "não sei"
        logger.debug("Falha ao consultar %s: %s", entidade, sanitize_for_log(str(exc)))
        return None

    if resp.status_code != 200:
        logger.debug("Consulta de %s retornou HTTP %s.", entidade, resp.status_code)
        return None

    try:
        dados = resp.json()
    except ValueError:
        logger.debug("Resposta de %s não é JSON.", entidade)
        return None
    if not isinstance(dados, dict) or "state" not in dados:
        logger.debug("Resposta de %s sem campo state.", entidade)
        return None

    atributos = dados.get("attributes")
    return {
        "entity_id": dados.get("entity_id") or entidade,
        "state": str(dados.get("state", "")),
        "attributes": atributos if isinstance(atributos, dict) else {},
        "last_changed": dados.get("last_changed"),
    }


def fetch_all_states() -> Optional[Dict[str, Dict[str, Any]]]:
    """
    Snapshot de todas as entidades (`/api/states`), indexado por entity_id.

    Serve para o motor de avisos semear o cache no start e para o modo de contingência
    por polling. `None` quando o HA não respondeu.
    """
    if requests is None:
        return None
    try:
        resp = requests.get(f"{HA_URL}/api/states", **_transport_options())
    except HAConfigError:
        logger.warning("HA_URL recusada ao listar estados.")
        return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha ao listar estados do HA: %s", sanitize_for_log(str(exc)))
        return None

    if resp.status_code != 200:
        return None
    try:
        lista = resp.json()
    except ValueError:
        return None
    if not isinstance(lista, list):
        return None

    snapshot: Dict[str, Dict[str, Any]] = {}
    for item in lista:
        if not isinstance(item, dict) or not item.get("entity_id"):
            continue
        atributos = item.get("attributes")
        snapshot[item["entity_id"]] = {
            "entity_id": item["entity_id"],
            "state": str(item.get("state", "")),
            "attributes": atributos if isinstance(atributos, dict) else {},
            "last_changed": item.get("last_changed"),
        }
    return snapshot


def websocket_url() -> Optional[str]:
    """URL do WebSocket do HA derivada de HA_URL (`http`→`ws`, `https`→`wss`)."""
    try:
        uri = urlsplit(HA_URL)
        _ = uri.port
    except ValueError:
        return None
    if not uri.hostname or uri.scheme not in ("http", "https"):
        return None
    esquema = "wss" if uri.scheme == "https" else "ws"
    porta = f":{uri.port}" if uri.port else ""
    return f"{esquema}://{uri.hostname}{porta}/api/websocket"


# ==========================================
# WEBSOCKET COMO TRANSPORTE DE CONSULTA (F4.2 — insights)
# ==========================================
# A F4.1 usa WebSocket só para receber eventos. Estatística de longo prazo, porém, só
# existe como comando do WebSocket (`recorder/statistics_during_period`) — não há rota
# REST equivalente. Daí este pedaço: conectar, autenticar, mandar comando com `id` e
# esperar o `result` daquele `id`.

class HAWebSocketError(Exception):
    """Falha de conexão/auth/comando no WebSocket do HA."""


def ws_connect(timeout: float = 10.0):
    """
    Conexão autenticada com o WebSocket do HA (pronta para receber comandos).

    Devolve o objeto do `websocket-client`; quem chama é dono do `close()`.
    Levanta `HAWebSocketError` com motivo curto — nunca propaga stack de rede para a fala.
    """
    try:
        import websocket  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise HAWebSocketError("websocket-client não instalado") from exc

    from refatored.config import HA_TOKEN

    if not HA_TOKEN:
        raise HAWebSocketError("HA_TOKEN vazio")

    url = websocket_url()
    if not url:
        raise HAWebSocketError("HA_URL sem host utilizável")

    try:
        ws = websocket.create_connection(url, timeout=timeout, sslopt=websocket_sslopt())
    except Exception as exc:  # noqa: BLE001
        raise HAWebSocketError(f"não conectou ({sanitize_for_log(str(exc))})") from exc

    try:
        primeira = json.loads(ws.recv())
        if not isinstance(primeira, dict) or primeira.get("type") != "auth_required":
            raise HAWebSocketError("protocolo inesperado na abertura")
        ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        resposta = json.loads(ws.recv())
        if not isinstance(resposta, dict) or resposta.get("type") != "auth_ok":
            raise HAWebSocketError("token recusado pelo Home Assistant")
        return ws
    except HAWebSocketError:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
        raise HAWebSocketError(f"handshake falhou ({sanitize_for_log(str(exc))})") from exc


def ws_command(ws, payload: Dict[str, Any], *, command_id: int = 1, timeout: float = 20.0) -> Any:
    """
    Envia um comando e devolve o `result` daquele `id`.

    Mensagens de outros tipos (eventos, `pong`) são ignoradas: a conexão de consulta é
    separada da de eventos, mas o HA pode mandar ruído e um `KeyError` aqui viraria
    "não consegui" na cara do usuário sem motivo.
    """
    mensagem = dict(payload)
    mensagem["id"] = command_id
    try:
        ws.send(json.dumps(mensagem))
    except Exception as exc:  # noqa: BLE001
        raise HAWebSocketError(f"falha ao enviar comando ({sanitize_for_log(str(exc))})") from exc

    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        try:
            bruto = ws.recv()
        except Exception as exc:  # noqa: BLE001
            raise HAWebSocketError(f"conexão caiu ({sanitize_for_log(str(exc))})") from exc
        if bruto in (None, "", b""):
            raise HAWebSocketError("conexão encerrada durante a consulta")
        try:
            resposta = json.loads(bruto)
        except (TypeError, ValueError):
            continue
        if not isinstance(resposta, dict) or resposta.get("id") != command_id:
            continue
        if resposta.get("type") != "result":
            continue
        if not resposta.get("success", False):
            erro = resposta.get("error") or {}
            motivo = erro.get("message") if isinstance(erro, dict) else str(erro)
            raise HAWebSocketError(f"o Home Assistant recusou o comando ({motivo or 'sem motivo'})")
        return resposta.get("result")
    raise HAWebSocketError("o Home Assistant não respondeu a tempo")


def history_period(
    entity_id: str,
    start: datetime,
    end: datetime,
    *,
    minimal: bool = True,
) -> Optional[List[Dict[str, Any]]]:
    """
    Histórico de estados de UMA entidade (UTC) via REST.

    Devolve a lista já achatada em `[{state, when}]`, sem atributos — é o que as
    durações e os horários usam. `None` quando não há como saber (rede/HTTP/JSON).
    """
    if requests is None or not entity_id:
        return None

    query = {
        "filter_entity_id": entity_id,
        "end_time": start_utc_iso(end),
    }
    if minimal:
        query["minimal_response"] = ""
        query["no_attributes"] = ""

    try:
        resp = requests.get(
            f"{HA_URL}/api/history/period/{start_utc_iso(start)}",
            params=query,
            **_transport_options(),
        )
    except HAConfigError:
        logger.warning("HA_URL recusada ao pedir histórico de %s.", entity_id)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Falha no histórico de %s: %s", entity_id, sanitize_for_log(str(exc)))
        return None

    if resp.status_code != 200:
        logger.debug("Histórico de %s retornou HTTP %s.", entity_id, resp.status_code)
        return None

    try:
        dados = resp.json()
    except ValueError:
        return None
    if not isinstance(dados, list):
        return None

    # A resposta é uma lista de listas (uma por entidade filtrada).
    amostras: List[Dict[str, Any]] = []
    for bloco in dados:
        if not isinstance(bloco, list):
            continue
        for item in bloco:
            if not isinstance(item, dict) or "state" not in item:
                continue
            quando = item.get("last_changed") or item.get("last_updated")
            if not quando:
                continue
            amostras.append({"state": str(item["state"]), "when": quando})

    amostras.sort(key=lambda a: a["when"])
    return amostras


def start_utc_iso(momento: datetime) -> str:
    """ISO-8601 em UTC, do jeito que a API do HA aceita na URL."""
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
