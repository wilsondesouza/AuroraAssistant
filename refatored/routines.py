"""
Rotinas e cenas por voz (#1) — agrupar ações, falas e briefing num único comando.

Uma rotina é uma lista ordenada de passos em SQLite (`routines` + `routine_steps`),
executada de uma vez quando o usuário diz "bom dia", "vou dormir" ou "executa a
rotina cinema".

Três decisões que moldam o módulo:

1. **O payload guarda nome canônico, nunca `entity_id`.** Cada passo `ha` passa pelo
   `resolver_comando` do `home_assistant`, que só conhece o `DEVICE_REGISTRY`. Se o
   dispositivo sair do registro, a rotina falha naquele passo em vez de mandar
   comando para uma entidade arbitrária.
2. **Um único texto falado no fim.** O roteador fala `message` uma vez; o executor
   junta as frases. Falar passo a passo brigaria com o player, com o streaming do
   TTS e com o `TURN_LOCK`.
3. **Falha parcial não aborta a rotina.** Uma casa não é uma transação: se a luz da
   varanda não respondeu, o café ainda deve ser anunciado. O passo que falhou vira
   uma frase e o resto continua.
"""

import json
import logging
import os
import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from refatored import storage
from refatored.command_result import SpokenError
from refatored.local_intents import format_time_ptbr, get_weather_response
from refatored.local_intents import number_to_words_ptbr

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
ROUTINES_FILE = Path(
    (os.getenv("ROUTINES_FILE") or "").strip()
    or (_PROJECT_ROOT / "config" / "routines.json")
)

MAX_STEPS = max(1, int(os.getenv("ROUTINES_MAX_STEPS", "12")))
MAX_SECONDS = max(1.0, float(os.getenv("ROUTINES_MAX_SECONDS", "30")))
MAX_DELAY_SECONDS = max(0.0, float(os.getenv("ROUTINES_MAX_DELAY_SECONDS", "10")))
MAX_SPEAK_CHARS = max(10, int(os.getenv("ROUTINES_MAX_SPEAK_CHARS", "300")))
BRIEFING_LISTAS = (os.getenv("ROUTINES_BRIEFING_LISTAS", "1") or "1").lower() in (
    "1", "true", "yes", "on",
)

STEP_KINDS = ("ha", "speak", "briefing", "music", "night_mode", "open_check", "delay")
BRIEFING_PARTS = ("hora", "clima", "lembretes", "listas", "tocando")

DEFAULT_BRIEFING = tuple(
    parte.strip().lower()
    for parte in (os.getenv("ROUTINES_DEFAULT_BRIEFING", "hora,clima,lembretes,listas") or "").split(",")
    if parte.strip().lower() in BRIEFING_PARTS
) or ("hora", "lembretes")

_WEEKDAY_LONG = {
    1: "segunda-feira", 2: "terça-feira", 3: "quarta-feira",
    4: "quinta-feira", 5: "sexta-feira", 6: "sábado", 7: "domingo",
}

# Rotinas semeadas: só passos seguros. Nenhuma ação de Home Assistant é chutada —
# o registro de dispositivos é do usuário, e acender uma "luz da sala" que não existe
# só produziria erro na cara dele toda manhã.
SEED_ROUTINES: Dict[str, Dict[str, Any]] = {
    "bom-dia": {
        "name": "Bom dia",
        "steps": [
            {"kind": "briefing", "payload": {"parts": list(DEFAULT_BRIEFING)}},
        ],
    },
    "vou-dormir": {
        "name": "Boa noite",
        "steps": [
            # Sem sensores cadastrados o passo é um no-op registrado (não finge verificar).
            {"kind": "open_check", "payload": {"targets": []}},
            {"kind": "speak", "payload": {"text": "Boa noite! Durma bem."}},
            {"kind": "night_mode", "payload": {"enabled": True}},
        ],
    },
}

# Apelidos falados das rotinas de fábrica. Rotinas criadas pelo usuário casam por
# slug ou nome — não inventamos apelido para elas.
SEED_ALIASES = {
    "bom dia": "bom-dia",
    "dia bom": "bom-dia",
    "vou dormir": "vou-dormir",
    "vamos dormir": "vou-dormir",
    "hora de dormir": "vou-dormir",
    "boa noite": "vou-dormir",
    "boa madrugada": "vou-dormir",
}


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


def slugify(nome: str) -> str:
    """'Bom dia' → 'bom-dia'; 'Modo Cinema!' → 'modo-cinema'."""
    return re.sub(r"[^a-z0-9]+", "-", normalize(nome)).strip("-")


def _clean_name(nome: str) -> str:
    limpo = re.sub(r"\s+", " ", str(nome or "")).strip(" .,;:!?-")
    if not limpo:
        return ""
    # Nome digitado/escrito em caixa alta vira nome falável: "BOM DIA" → "Bom dia".
    if len(limpo) > 3 and limpo.isupper():
        limpo = limpo.lower()
    return limpo[0].upper() + limpo[1:]


# ==========================================
# VALIDAÇÃO DE PASSOS
# ==========================================

def _validate_step(passo: Dict[str, Any]) -> Tuple[bool, Union[Dict[str, Any], str]]:
    """
    Normaliza e valida um passo. Devolve (ok, passo_limpo | mensagem_de_erro).

    Validação de `ha` aqui é de propósito: descobrir que o dispositivo não existe só
    às sete da manhã, quando a rotina roda, é tarde demais.
    """
    if not isinstance(passo, dict):
        return False, "Passo inválido."

    kind = str(passo.get("kind") or "").strip().lower()
    payload = passo.get("payload") or {}
    if kind not in STEP_KINDS:
        return False, f"Tipo de passo desconhecido: {kind or '(vazio)'}."
    if not isinstance(payload, dict):
        return False, "Payload do passo inválido."

    if kind == "ha":
        from refatored.home_assistant import DEVICE_REGISTRY, normalize_text

        alvo = str(payload.get("target") or "").strip()
        acao = str(payload.get("action") or "").strip().lower()
        if not alvo or not acao:
            return False, "Passo de casa precisa de alvo e ação."
        canonico = normalize_text(alvo)
        if canonico not in DEVICE_REGISTRY:
            return False, f"Não conheço '{alvo}' no registro de dispositivos."
        permitidas = DEVICE_REGISTRY[canonico].get("allowed_actions") or []
        if acao not in permitidas:
            return False, f"'{alvo}' não aceita a ação '{acao}'."
        # Só o nome canônico é guardado: nenhum entity_id entra no banco.
        return True, {"kind": "ha", "payload": {"target": canonico, "action": acao}}

    if kind == "speak":
        texto = re.sub(r"\s+", " ", str(payload.get("text") or "")).strip()
        if not texto:
            return False, "Passo de fala precisa de texto."
        texto = texto[0].upper() + texto[1:]
        return True, {"kind": "speak", "payload": {"text": texto[:MAX_SPEAK_CHARS]}}

    if kind == "briefing":
        partes = [str(p).strip().lower() for p in payload.get("parts") or DEFAULT_BRIEFING]
        partes = [p for p in partes if p in BRIEFING_PARTS] or list(DEFAULT_BRIEFING)
        return True, {"kind": "briefing", "payload": {"parts": partes}}

    if kind == "music":
        modo = str(payload.get("mode") or "random").strip().lower()
        if modo not in ("random", "continuous"):
            return False, "Modo de música deve ser 'random' ou 'continuous'."
        return True, {"kind": "music", "payload": {"mode": modo}}

    if kind == "night_mode":
        ligado = payload.get("enabled", True)
        return True, {"kind": "night_mode", "payload": {"enabled": bool(ligado)}}

    if kind == "open_check":
        alvos = payload.get("targets") or []
        if isinstance(alvos, str):
            alvos = [alvos]
        alvos = [str(a).strip() for a in alvos if str(a).strip()][:10]
        return True, {"kind": "open_check", "payload": {"targets": alvos}}

    # delay
    try:
        segundos = float(payload.get("seconds", 0))
    except (TypeError, ValueError):
        return False, "Atraso inválido."
    if segundos <= 0:
        return False, "Atraso precisa ser positivo."
    if segundos > MAX_DELAY_SECONDS:
        logger.warning("Atraso de %.1fs limitado a %.1fs.", segundos, MAX_DELAY_SECONDS)
        segundos = MAX_DELAY_SECONDS
    return True, {"kind": "delay", "payload": {"seconds": segundos}}


# ==========================================
# BANCO DE DADOS
# ==========================================

def ensure_routines() -> bool:
    """Garante schema e rotinas de fábrica (idempotente)."""
    if not storage.ensure_schema():
        return False
    try:
        conn = storage.connect()
        try:
            existentes = {linha["slug"] for linha in conn.execute("SELECT slug FROM routines")}
        finally:
            conn.close()
    except Exception as exc:
        logger.error("Falha ao preparar as rotinas: %s", exc)
        return False

    for slug, definicao in SEED_ROUTINES.items():
        if slug in existentes:
            continue
        if create(slug, definicao["name"], definicao["steps"], source="seed"):
            logger.info("Rotina de fábrica '%s' criada.", slug)
    return True


def get(slug: str) -> Optional[Dict[str, Any]]:
    """Rotina com os passos já carregados."""
    alvo = slugify(slug)
    if not alvo:
        return None
    conn = None
    try:
        conn = storage.connect()
        linha = conn.execute("SELECT * FROM routines WHERE slug = ?", (alvo,)).fetchone()
        if not linha:
            return None
        rotina = dict(linha)
        passos = conn.execute(
            "SELECT position, kind, payload_json FROM routine_steps"
            " WHERE routine_id = ? ORDER BY position",
            (rotina["id"],),
        ).fetchall()
        rotina["steps"] = [
            {
                "position": int(passo["position"]),
                "kind": passo["kind"],
                "payload": json.loads(passo["payload_json"] or "{}"),
            }
            for passo in passos
        ]
        rotina["enabled"] = bool(rotina["enabled"])
        return rotina
    except Exception as exc:
        logger.debug("Falha ao ler a rotina '%s': %s", slug, exc)
        return None
    finally:
        if conn is not None:
            conn.close()


def all_routines(include_disabled: bool = False) -> List[Dict[str, Any]]:
    conn = None
    try:
        conn = storage.connect()
        if include_disabled:
            linhas = conn.execute("SELECT * FROM routines ORDER BY name").fetchall()
        else:
            linhas = conn.execute(
                "SELECT * FROM routines WHERE enabled = 1 ORDER BY name"
            ).fetchall()
        return [dict(linha) for linha in linhas]
    except Exception as exc:
        logger.debug("Falha ao listar rotinas: %s", exc)
        return []
    finally:
        if conn is not None:
            conn.close()


def count() -> int:
    """Quantas rotinas estão ativas (usado pelo /status)."""
    return len(all_routines())


def resolve(termo: str) -> Optional[Dict[str, Any]]:
    """
    Acha a rotina pelo que a pessoa falou: apelido semeado, slug ou nome.

    "bom dia" → bom-dia · "Boa Noite" → vou-dormir · "cinema" → cinema.
    """
    chave = normalize(termo)
    if not chave:
        return None

    slug = SEED_ALIASES.get(chave) or slugify(chave)
    rotina = get(slug)
    if rotina is not None:
        return rotina

    for candidata in all_routines(include_disabled=True):
        if normalize(candidata["name"]) == chave:
            return get(candidata["slug"])
    return None


def _replace_steps(conn, routine_id: int, passos: List[Dict[str, Any]]) -> None:
    conn.execute("DELETE FROM routine_steps WHERE routine_id = ?", (routine_id,))
    for posicao, passo in enumerate(passos):
        conn.execute(
            "INSERT INTO routine_steps (routine_id, position, kind, payload_json)"
            " VALUES (?, ?, ?, ?)",
            (routine_id, posicao, passo["kind"], storage.json_dumps(passo["payload"])),
        )


def create(
    slug: str,
    name: str,
    steps: List[Dict[str, Any]],
    enabled: bool = True,
    source: str = "voice",
    replace: bool = True,
) -> Optional[str]:
    """
    Cria (ou atualiza) a rotina. Devolve o slug, ou None em falha.

    `replace=True` regrava os passos de uma rotina existente — é o que o arquivo de
    configuração quer a cada boot. A criação por voz usa `replace=False` para não
    apagar o que já existe sem o usuário saber.
    """
    if not storage.ensure_schema():
        return None

    alvo = slugify(slug or name)
    nome = _clean_name(name or slug)
    if not alvo or not nome:
        return None

    if not steps:
        logger.warning("Rotina '%s' sem passos; ignorada.", alvo)
        return None
    if len(steps) > MAX_STEPS:
        logger.warning("Rotina '%s' tem %d passos; limite é %d.", alvo, len(steps), MAX_STEPS)
        return None

    limpos: List[Dict[str, Any]] = []
    for bruto in steps:
        ok, resultado = _validate_step(bruto)
        if not ok:
            logger.warning("Passo descartado na rotina '%s': %s", alvo, resultado)
            return None
        limpos.append(resultado)  # type: ignore[arg-type]

    agora = storage.utc_now_iso()
    try:
        with storage.transaction() as conn:
            existente = conn.execute(
                "SELECT id FROM routines WHERE slug = ?", (alvo,)
            ).fetchone()
            if existente and not replace:
                logger.info("Rotina '%s' já existe; nada alterado.", alvo)
                return alvo
            if existente:
                conn.execute(
                    "UPDATE routines SET name=?, enabled=?, updated_at=? WHERE id=?",
                    (nome, 1 if enabled else 0, agora, existente["id"]),
                )
                routine_id = int(existente["id"])
            else:
                cursor = conn.execute(
                    "INSERT INTO routines (slug, name, enabled, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (alvo, nome, 1 if enabled else 0, agora, agora),
                )
                routine_id = int(cursor.lastrowid)
            _replace_steps(conn, routine_id, limpos)
    except Exception as exc:
        logger.error("Falha ao gravar a rotina '%s': %s", alvo, exc)
        return None

    logger.info(
        "Rotina '%s' (%s) com %d passo(s) gravada [%s].", alvo, nome, len(limpos), source
    )
    return alvo


def add_steps(slug: str, steps: List[Dict[str, Any]]) -> Tuple[bool, str]:
    """Anexa passos ao fim de uma rotina existente."""
    rotina = get(slug)
    if rotina is None:
        return False, "Não achei essa rotina."
    if not steps:
        return False, "Não entendi nenhum passo nessa frase."
    if len(rotina["steps"]) + len(steps) > MAX_STEPS:
        return False, f"A rotina já tem {len(rotina['steps'])} passos; o limite é {MAX_STEPS}."

    limpos: List[Dict[str, Any]] = []
    for bruto in steps:
        ok, resultado = _validate_step(bruto)
        if not ok:
            return False, str(resultado)
        limpos.append(resultado)  # type: ignore[arg-type]

    try:
        with storage.transaction() as conn:
            proxima = len(rotina["steps"])
            for indice, passo in enumerate(limpos):
                conn.execute(
                    "INSERT INTO routine_steps (routine_id, position, kind, payload_json)"
                    " VALUES (?, ?, ?, ?)",
                    (rotina["id"], proxima + indice, passo["kind"], storage.json_dumps(passo["payload"])),
                )
            conn.execute(
                "UPDATE routines SET updated_at=? WHERE id=?",
                (storage.utc_now_iso(), rotina["id"]),
            )
    except Exception as exc:
        logger.error("Falha ao anexar passos na rotina '%s': %s", slug, exc)
        return False, "Não consegui guardar os passos novos."
    return True, f"Pronto, a rotina {rotina['name']} tem agora {len(rotina['steps']) + len(limpos)} passos."


def remove_last_step(slug: str) -> Tuple[bool, str]:
    rotina = get(slug)
    if rotina is None:
        return False, "Não achei essa rotina."
    if not rotina["steps"]:
        return False, f"A rotina {rotina['name']} está sem passos."
    ultimo = rotina["steps"][-1]
    try:
        with storage.transaction() as conn:
            conn.execute(
                "DELETE FROM routine_steps WHERE routine_id = ? AND position = ?",
                (rotina["id"], ultimo["position"]),
            )
    except Exception as exc:
        logger.error("Falha ao remover passo da rotina '%s': %s", slug, exc)
        return False, "Não consegui remover o passo."
    return True, f"Tirei o último passo da rotina {rotina['name']}."


def delete(slug: str) -> bool:
    alvo = slugify(slug)
    try:
        with storage.transaction() as conn:
            removed = conn.execute("DELETE FROM routines WHERE slug = ?", (alvo,)).rowcount
    except Exception as exc:
        logger.error("Falha ao apagar a rotina '%s': %s", alvo, exc)
        return False
    if removed:
        logger.info("Rotina '%s' apagada.", alvo)
    return removed > 0


def set_enabled(slug: str, enabled: bool) -> bool:
    alvo = slugify(slug)
    try:
        with storage.transaction() as conn:
            alterado = conn.execute(
                "UPDATE routines SET enabled=?, updated_at=? WHERE slug=?",
                (1 if enabled else 0, storage.utc_now_iso(), alvo),
            ).rowcount
    except Exception as exc:
        logger.error("Falha ao alterar a rotina '%s': %s", alvo, exc)
        return False
    return alterado > 0


# ==========================================
# ARQUIVO DE CONFIGURAÇÃO
# ==========================================

def sync_from_file(path: Optional[Path] = None) -> int:
    """
    Importa `config/routines.json`. O arquivo **manda**: a cada boot, as rotinas
    declaradas nele têm nome, estado e passos reaplicados.

    Arquivo ausente é normal (instalação nova). Arquivo inválido gera WARNING e o
    bot continua — uma rotina mal escrita não pode impedir a Aurora de subir.
    """
    alvo = Path(path) if path is not None else ROUTINES_FILE
    if not alvo.exists():
        logger.debug("Sem arquivo de rotinas em %s.", alvo)
        return 0

    try:
        dados = json.loads(alvo.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Arquivo de rotinas inválido em %s: %s", alvo, exc)
        return 0

    rotinas = dados.get("routines", dados) if isinstance(dados, dict) else {}
    if not isinstance(rotinas, dict):
        logger.warning("Arquivo de rotinas sem o mapa 'routines': %s", alvo)
        return 0

    importadas = 0
    for slug, definicao in rotinas.items():
        if not isinstance(definicao, dict):
            continue
        ok = create(
            slug,
            definicao.get("name") or slug,
            definicao.get("steps") or [],
            enabled=bool(definicao.get("enabled", True)),
            source="file",
            replace=True,
        )
        if ok:
            importadas += 1
    if importadas:
        logger.info("%d rotina(s) importada(s) de %s.", importadas, alvo.name)
    return importadas


# ==========================================
# BRIEFING (determinístico, zero LLM)
# ==========================================

def _frase_hora(agora: datetime) -> str:
    """'Agora são oito e meia da manhã de sexta-feira.'"""
    base = format_time_ptbr(agora)
    if base.endswith("."):
        base = base[:-1]
    return f"{base} de {_WEEKDAY_LONG[agora.isoweekday()]}."


def _frase_clima() -> Optional[str]:
    """
    Clima do briefing. Sem `OPENWEATHER_KEY` ou sem rede, a peça **desaparece**:
    um briefing de manhã não pode virar erro na cara do usuário.
    """
    try:
        resposta = get_weather_response("como está o tempo")
    except Exception:
        logger.debug("Clima indisponível no briefing.", exc_info=True)
        return None
    if not resposta or isinstance(resposta, SpokenError):
        return None
    return str(resposta)


def _frase_lembretes() -> Optional[str]:
    try:
        from refatored import reminders

        return reminders.spoken_agenda(0)
    except Exception:
        logger.debug("Lembretes indisponíveis no briefing.", exc_info=True)
        return None


def _frase_listas() -> Optional[str]:
    if not BRIEFING_LISTAS:
        return None
    try:
        from refatored import lists

        partes: List[str] = []
        for slug in ("compras", "tarefas"):
            total = lists.count(slug)
            if total == 0:
                continue
            contagem = number_to_words_ptbr(total) if total <= 59 else str(total)
            partes.append(
                f"a lista de {slug} está com {contagem} {'item' if total == 1 else 'itens'}"
            )
        if not partes:
            return None
        return "Por aqui, " + " e ".join(partes) + "."
    except Exception:
        logger.debug("Listas indisponíveis no briefing.", exc_info=True)
        return None


def _frase_tocando() -> Optional[str]:
    try:
        from refatored.music import music_player

        if not music_player.is_playing:
            return None
        from refatored.skills import get_current_song_response

        return get_current_song_response()
    except Exception:
        logger.debug("Estado da música indisponível no briefing.", exc_info=True)
        return None


def build_briefing(
    parts: Optional[List[str]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Monta o briefing na ordem fixa, sem LLM e sem markdown."""
    pedidas = [str(p).strip().lower() for p in (parts or DEFAULT_BRIEFING)]
    agora = now or datetime.now().astimezone()

    fabricas = {
        "hora": lambda: _frase_hora(agora),
        "clima": _frase_clima,
        "lembretes": _frase_lembretes,
        "listas": _frase_listas,
        "tocando": _frase_tocando,
    }

    frases: List[str] = []
    for parte in ("hora", "clima", "lembretes", "listas", "tocando"):
        if parte not in pedidas:
            continue
        try:
            frase = fabricas[parte]()
        except Exception:
            logger.debug("Peça '%s' do briefing falhou.", parte, exc_info=True)
            continue
        if frase:
            frases.append(str(frase).strip())

    return " ".join(frases)


# ==========================================
# EXECUÇÃO
# ==========================================

def _executar_ha(payload: Dict[str, Any]) -> Tuple[bool, str]:
    from refatored.home_assistant import executar_comando_ha, resolver_comando

    comando = resolver_comando(
        {
            "action": payload.get("action"),
            "target_name": payload.get("target"),
            "parameters": {},
        }
    )
    if "error" in comando:
        logger.warning(
            "Rotina: passo de casa recusado (%s) para '%s'.",
            comando["error"], payload.get("target"),
        )
        return False, f"Não consegui mexer em {payload.get('target')}."

    ok, mensagem = executar_comando_ha(comando)
    if ok:
        return True, ""
    return False, f"Deu problema em {payload.get('target')}: {mensagem}"


def _executar_musica(payload: Dict[str, Any]) -> Tuple[bool, str]:
    from refatored.music import music_player

    modo = payload.get("mode", "random")
    try:
        ok, _mensagem = (
            music_player.start_continuous_play() if modo == "continuous" else music_player.play_random_music()
        )
    except Exception:
        logger.exception("Rotina: falha ao iniciar música.")
        return False, "Não consegui colocar música."
    if ok:
        return True, ""
    return False, "Não consegui colocar música."


def _executar_modo_noturno(payload: Dict[str, Any]) -> Tuple[bool, str]:
    from refatored.audio_manager import set_night_mode

    ligado = bool(payload.get("enabled", True))
    try:
        ok = set_night_mode(ligado)
    except Exception:
        logger.exception("Rotina: falha ao mudar o Modo Noturno.")
        return False, "Não consegui mexer no modo noturno."
    return (True, "") if ok else (False, "Não consegui mexer no modo noturno.")


def _executar_open_check(payload: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Verifica portas/janelas abertas. Alvo fora do registro é pulado, não inventado.

    A frase assume substantivo feminino ("a porta", "a janela") — é o que essas
    entidades são na prática; está documentado no arquivo de exemplo.
    """
    from refatored.home_assistant import consultar_estado_dispositivo_ha

    alvos = payload.get("targets") or []
    if not alvos:
        logger.debug("Passo open_check sem alvos cadastrados; nada a verificar.")
        return True, ""

    abertos: List[str] = []
    for alvo in alvos:
        try:
            estado = consultar_estado_dispositivo_ha(alvo)
        except Exception:
            logger.debug("Falha ao consultar o estado de '%s'.", alvo, exc_info=True)
            continue
        if isinstance(estado, SpokenError):
            logger.info("open_check: '%s' não está no registro; pulando.", alvo)
            continue
        if normalize(str(estado)).startswith(("on", "open", "abert", "detected")):
            abertos.append(str(alvo))

    if not abertos:
        return True, ""
    if len(abertos) == 1:
        return True, f"Olha, a {abertos[0]} ainda está aberta."
    return True, f"Olha, tem coisa aberta: a {', a '.join(abertos)}."


def _executar_passo(
    passo: Dict[str, Any], now: Optional[datetime] = None
) -> Tuple[bool, str]:
    kind = passo.get("kind")
    payload = passo.get("payload") or {}

    if kind == "ha":
        return _executar_ha(payload)
    if kind == "speak":
        return True, str(payload.get("text") or "")
    if kind == "briefing":
        return True, build_briefing(payload.get("parts"), now)
    if kind == "music":
        return _executar_musica(payload)
    if kind == "night_mode":
        return _executar_modo_noturno(payload)
    if kind == "open_check":
        return _executar_open_check(payload)
    if kind == "delay":
        pausa = min(float(payload.get("seconds", 0)), MAX_DELAY_SECONDS)
        if pausa > 0:
            time.sleep(pausa)
        return True, ""

    logger.warning("Passo de tipo desconhecido na rotina: %r", kind)
    return False, ""


def run(slug: str, now: Optional[datetime] = None) -> Tuple[bool, str]:
    """
    Executa a rotina e devolve `(sucesso, texto_falado)`.

    O texto é a única fala do turno — o roteador fala isso uma vez.
    """
    rotina = get(slug)
    if rotina is None:
        return False, "Não achei essa rotina."
    if not rotina["enabled"]:
        return False, f"A rotina {rotina['name']} está desativada."

    if not rotina["steps"]:
        return False, f"A rotina {rotina['name']} está sem passos."

    inicio = time.monotonic()
    frases: List[str] = []
    houve_falha = False

    for passo in rotina["steps"]:
        if time.monotonic() - inicio > MAX_SECONDS:
            logger.warning(
                "Rotina '%s' estourou o orçamento de %.0fs; passos restantes pulados.",
                slug, MAX_SECONDS,
            )
            frases.append("Parei aqui porque demorou demais.")
            houve_falha = True
            break
        try:
            ok, frase = _executar_passo(passo, now)
        except Exception:
            logger.exception("Passo '%s' da rotina '%s' levantou exceção.", passo.get("kind"), slug)
            ok, frase = False, ""
        if not ok:
            houve_falha = True
        if frase:
            frases.append(frase.strip())

    texto = " ".join(frase for frase in frases if frase).strip()
    if not texto:
        texto = f"Rotina {rotina['name']} concluída."
    if houve_falha:
        texto = f"Terminei com um problema. {texto}"

    logger.info(
        "Rotina '%s' executada em %.1fs (%d passo(s), falha=%s).",
        slug, time.monotonic() - inicio, len(rotina["steps"]), houve_falha,
    )
    return not houve_falha, texto


def describe(rotina: Dict[str, Any]) -> str:
    """Resumo curto dos passos, para listar rotinas sem despejar JSON."""
    tipos: List[str] = []
    for passo in rotina.get("steps") or []:
        kind = passo.get("kind")
        payload = passo.get("payload") or {}
        if kind == "ha":
            tipos.append(f"{payload.get('target')}")
        elif kind == "speak":
            tipos.append("fala")
        elif kind == "briefing":
            tipos.append("briefing")
        elif kind == "music":
            tipos.append("música")
        elif kind == "night_mode":
            tipos.append("modo noturno")
        elif kind == "open_check":
            tipos.append("checagem de portas")
        elif kind == "delay":
            tipos.append("pausa")
    resumo = ", ".join(tipos) if tipos else "sem passos"
    if not rotina.get("enabled", True):
        resumo += " (desativada)"
    return resumo


# ==========================================
# COMANDOS DE VOZ (fast-path determinístico)
# ==========================================

_RE_GREETING = re.compile(
    r"^\s*(?:aurora[,\s]+)?(?P<saudacao>bom\s+dia|boa\s+tarde|boa\s+noite|boa\s+madrugada|"
    r"vou\s+dormir|vamos\s+dormir|hora\s+de\s+dormir)(?:[,\s]+aurora)?\s*[.!]*$",
    re.IGNORECASE,
)

_RE_RUN = re.compile(
    r"\b(?:executa(?:r)?|ativa(?:r)?|roda(?:r)?|inicia(?:r)?|chama(?:r)?|faz(?:er)?)\s+"
    r"(?:a\s+|o\s+|no\s+)?(?:rotina|modo|cena)\s+(?P<nome>[^,.;!?]+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_LIST = re.compile(
    r"\b(?:quais|que)\s+(?:s[ãa]o\s+)?(?:as\s+|minhas\s+)?rotinas\b|"
    r"\bminhas\s+rotinas\b|\blista(?:r)?\s+(?:as\s+|minhas\s+)?rotinas\b|"
    r"\btem\s+(?:alguma\s+)?rotina\b",
    re.IGNORECASE,
)

_RE_CREATE = re.compile(
    r"\bcri(?:a|ar|e)\s+(?:uma\s+|a\s+)?(?:nova\s+)?rotina"
    r"(?:\s+(?:chamada|de\s+nome|com\s+o\s+nome|com\s+nome))?\s+"
    r"(?P<nome>[^,;]+?)(?:\s+que\s+(?P<passos>.+)|\s*[:,]\s*(?P<passos2>.+))?$",
    re.IGNORECASE,
)

# "na rotina cinema também liga a luz do banheiro" — o passo vem direto, sem verbo
# de "adicionar": é assim que se fala.
_VERBO_PASSO = (
    r"(?:adiciona(?:r)?|acrescenta(?:r)?|inclui(?:r)?|p[õo]e|coloca(?:r)?|"
    r"liga(?:r)?|desliga(?:r)?|acende(?:r)?|apaga(?:r)?|abre|fecha(?:r)?|"
    r"toca(?:r)?|fala(?:r)?|diz(?:er)?|avisa(?:r)?)"
)

_RE_APPEND = re.compile(
    r"\b(?:na|nessa|nessa\s+mesma)\s+rotina\s+(?P<nome>[^,;]+?)\s+"
    r"(?:tamb[ée]m\s+|tambei\s+)?(?P<passos>" + _VERBO_PASSO + r"\b.+)$"
    r"|\b(?:adiciona(?:r)?|acrescenta(?:r)?|inclui(?:r)?|p[õo]e|coloca(?:r)?)\s+(?:na|nessa)\s+"
    r"rotina\s+(?P<nome2>[^,;]+?)\s+(?P<passos2>.+)$",
    re.IGNORECASE,
)

_RE_DELETE = re.compile(
    r"\b(?:apaga(?:r)?|deleta(?:r)?|remove(?:r)?|exclui(?:r)?)\s+(?:a\s+|o\s+)?rotina\s+"
    r"(?P<nome>[^,;.!?]+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_LAST_STEP = re.compile(
    r"\b(?:tira(?:r)?|remove(?:r)?|apaga(?:r)?)\s+o\s+[úu]ltimo\s+passo\s+"
    r"(?:da|de)\s+rotina\s+(?P<nome>[^,;.!?]+?)\s*[.!?]*$",
    re.IGNORECASE,
)

# "ativa a rotina cinema" é EXECUTAR (é assim que se fala de cena). Ligar/desligar a
# rotina como cadastro só com verbo inequívoco: "desativa", "reativa", "habilita".
_RE_ENABLE = re.compile(
    r"\b(?P<acao>desativa(?:r)?|desliga(?:r)?|reativa(?:r)?|habilita(?:r)?|ativa(?:r)?\s+de\s+novo)\s+"
    r"(?:a\s+|o\s+)?rotina\s+(?P<nome>[^,;.!?]+?)\s*[.!?]*$",
    re.IGNORECASE,
)

_RE_SCHEDULE = re.compile(
    r"\b(?:todo\s+dia|todos\s+os\s+dias|de\s+segunda\s+a\s+sexta|"
    r"toda(?:s)?\s+(?:segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)(?:-feira)?s?)\b"
    r".*?\b(?:roda(?:r)?|executa(?:r)?|ativa(?:r)?)\b.*?\brotina\s+(?P<nome>[^,;.!?]+?)\s*[.!?]*$",
    re.IGNORECASE,
)

# Trechos de fala e música dentro da frase de criação.
_RE_SPEAK_PART = re.compile(
    r"\b(?:fala(?:r)?|diz(?:er)?|avisa(?:r)?)\s+(?:que\s+|:)?(?P<texto>.+)$",
    re.IGNORECASE,
)
_RE_MUSIC_PART = re.compile(
    r"\b(?:toca(?:r)?|coloca(?:r)?|p[õo]e|inicia(?:r)?)\s+(?:uma\s+)?m[úu]sica\b(?P<modo>\s+cont[íi]nua)?",
    re.IGNORECASE,
)


def steps_from_phrase(texto: str) -> List[Dict[str, Any]]:
    """
    Traduz uma frase falada em passos de rotina.

    A ordem é de propósito: **ações primeiro, música depois, fala por último** — é
    como as pessoas descrevem ("apaga a luz, liga a tv e fala que chegou").
    """
    if not texto or not texto.strip():
        return []

    restante = texto.strip()
    passos: List[Dict[str, Any]] = []

    fala = _RE_SPEAK_PART.search(restante)
    texto_fala = ""
    if fala:
        texto_fala = fala.group("texto").strip(" .,;:")
        restante = restante[: fala.start()].strip(" ,;e")
        # "fala que chegou e apaga a luz" — a fala não engole a ação que vem depois:
        # um "e <verbo de casa>" no meio do texto volta a ser passo.
        separado = re.split(
            r"\s+e\s+(?=(?:liga|desliga|apaga|acende|abre|fecha)\b)", texto_fala, maxsplit=1
        )
        if len(separado) == 2:
            texto_fala, resto_acao = separado[0].strip(" .,;:"), separado[1]
            restante = f"{restante} e {resto_acao}".strip(" ,;e")

    musica = _RE_MUSIC_PART.search(restante)
    modo_musica: Optional[str] = None
    if musica:
        modo_musica = "continuous" if normalize(musica.group("modo") or "") else "random"
        restante = restante[: musica.start()].strip(" ,;e")

    if restante:
        from refatored.home_assistant import parse_home_assistant_multi_local

        try:
            intencoes = parse_home_assistant_multi_local(restante) or []
        except Exception:
            logger.debug("Falha ao interpretar ações da rotina.", exc_info=True)
            intencoes = []
        for intencao in intencoes:
            if not isinstance(intencao, dict) or "error" in intencao:
                continue
            alvo = intencao.get("action") or intencao.get("target_name")
            if not alvo:
                continue
            passos.append(
                {
                    "kind": "ha",
                    "payload": {"target": intencao.get("target_name"), "action": intencao.get("action")},
                }
            )

    if modo_musica:
        passos.append({"kind": "music", "payload": {"mode": modo_musica}})
    if texto_fala:
        passos.append({"kind": "speak", "payload": {"text": texto_fala}})
    return passos


def _formatar_lista() -> str:
    rotinas = all_routines(include_disabled=True)
    if not rotinas:
        return "Você ainda não tem nenhuma rotina."
    descricoes = [
        f"{rotina['name']}: {describe(get(rotina['slug']) or rotina)}" for rotina in rotinas
    ]
    if len(descricoes) == 1:
        return f"Você tem uma rotina. {descricoes[0]}."
    return f"Você tem {len(descricoes)} rotinas. " + ". ".join(descricoes) + "."


def _handle_schedule(texto: str) -> Union[str, SpokenError]:
    """'todo dia às sete roda a rotina bom dia' → job recorrente no scheduler."""
    from refatored import reminders, scheduler

    match = _RE_SCHEDULE.search(texto)
    if not match:
        return SpokenError("Não entendi o horário da rotina.")
    rotina = resolve(match.group("nome"))
    if rotina is None:
        return SpokenError("Não achei essa rotina.")

    quando = reminders.parse_when(texto)
    if quando is None or isinstance(quando, SpokenError):
        return quando if isinstance(quando, SpokenError) else SpokenError("Não entendi o horário da rotina.")

    job_id = scheduler.add_job(
        kind="routine",
        run_at=quando["when"],
        label=rotina["name"],
        payload={"slug": rotina["slug"]},
        recurrence=quando["recurrence"],
        misfire="skip",
    )
    if job_id is None:
        return SpokenError("Não consegui agendar a rotina agora.")

    repeticao = " e todo dia nesse horário" if quando["recurrence"] == "daily" else ""
    return (
        f"Combinado! Vou rodar a rotina {rotina['name']} "
        f"{reminders.quando_extenso(quando['when'])}{repeticao}."
    )


def _handle_create(texto: str) -> Union[str, SpokenError]:
    match = _RE_CREATE.search(texto)
    if not match:
        return SpokenError("Cria uma rotina chamada o quê?")

    nome = _clean_name(match.group("nome"))
    if not nome or normalize(nome) in ("nova", "rotina"):
        return SpokenError("Cria uma rotina chamada o quê?")

    corpo = match.group("passos") or match.group("passos2") or ""
    passos = steps_from_phrase(corpo)
    if not passos:
        return SpokenError(
            f"Beleza, a rotina {nome}. Mas o que ela deve fazer? "
            "Diz assim: cria uma rotina chamada cinema que apaga a luz da sala e liga a tv."
        )

    if resolve(nome) is not None:
        return SpokenError(
            f"Já existe uma rotina chamada {nome}. "
            f"Fala assim pra anexar um passo: na rotina {nome} também liga a luz da sala."
        )

    slug = create(nome, nome, passos, source="voice", replace=False)
    if slug is None:
        return SpokenError(
            f"Não consegui criar a rotina {nome}. Confere se os dispositivos estão no registro."
        )
    rotina = get(slug) or {"slug": slug, "name": nome}
    plural = "passo" if len(passos) == 1 else "passos"
    return f"Criei a rotina {nome} com {len(passos)} {plural}: {describe(rotina)}."


def _executar_ou_ensaiar(rotina: Dict[str, Any], executar: bool) -> Union[str, SpokenError]:
    """Executa a rotina (ou só descreve, no ensaio da CLI)."""
    if not executar:
        return f"[ensaio] eu executaria a rotina {rotina['name']}: {describe(rotina)}."
    ok, fala = run(rotina["slug"])
    return fala if ok else SpokenError(fala)


def parse_routines_local(
    mensagem: str, executar: bool = True
) -> Union[str, SpokenError, None]:
    """
    Comandos de rotina no fast-path local.

    Devolve a fala da Aurora, `SpokenError` quando a intenção existe mas falhou, e
    None quando a frase não é deste domínio. `executar=False` serve ao `--say` da
    CLI: interpreta e mostra o que aconteceria, sem mexer na casa.
    """
    if not mensagem:
        return None
    texto = mensagem.strip()
    if not texto:
        return None

    # Pergunta não executa rotina: "bom dia, tudo bem?" é conversa.
    if texto.endswith("?"):
        if _RE_LIST.search(texto):
            return _formatar_lista()
        return None

    saudacao = _RE_GREETING.match(texto)
    if saudacao:
        rotina = resolve(saudacao.group("saudacao"))
        if rotina is None:
            return None
        return _executar_ou_ensaiar(rotina, executar)

    if _RE_SCHEDULE.search(texto):
        return _handle_schedule(texto)

    if _RE_CREATE.search(texto):
        return _handle_create(texto)

    match_append = _RE_APPEND.search(texto)
    if match_append:
        dados = match_append.groupdict()
        rotina = resolve(dados.get("nome") or dados.get("nome2") or "")
        if rotina is None:
            return SpokenError("Não achei essa rotina.")
        passos = steps_from_phrase(dados.get("passos") or dados.get("passos2") or "")
        ok, resposta = add_steps(rotina["slug"], passos)
        return resposta if ok else SpokenError(resposta)

    match_last = _RE_LAST_STEP.search(texto)
    if match_last:
        rotina = resolve(match_last.group("nome"))
        if rotina is None:
            return SpokenError("Não achei essa rotina.")
        ok, resposta = remove_last_step(rotina["slug"])
        return resposta if ok else SpokenError(resposta)

    match_enable = _RE_ENABLE.search(texto)
    if match_enable:
        rotina = resolve(match_enable.group("nome"))
        if rotina is None:
            return SpokenError("Não achei essa rotina.")
        acao = normalize(match_enable.group("acao"))
        ativar = acao.startswith(("reativa", "habilita")) or "de novo" in acao
        set_enabled(rotina["slug"], ativar)
        return (
            f"Pronto, a rotina {rotina['name']} está ativa."
            if ativar
            else f"Pronto, desativei a rotina {rotina['name']}."
        )

    match_delete = _RE_DELETE.search(texto)
    if match_delete:
        rotina = resolve(match_delete.group("nome"))
        if rotina is None:
            return SpokenError("Não achei essa rotina.")
        if delete(rotina["slug"]):
            return f"Apaguei a rotina {rotina['name']}."
        return SpokenError("Não consegui apagar a rotina.")

    match_run = _RE_RUN.search(texto)
    if match_run:
        rotina = resolve(match_run.group("nome"))
        if rotina is None:
            return SpokenError(f"Não achei nenhuma rotina chamada {match_run.group('nome')}.")
        return _executar_ou_ensaiar(rotina, executar)

    if _RE_LIST.search(texto):
        return _formatar_lista()

    return None


# ==========================================
# AGENDAMENTO (handler do scheduler)
# ==========================================

def _handler_routine(contexto: Dict[str, Any]) -> bool:
    """Handler do job `kind='routine'`: executa e fala."""
    from refatored.notifier import notify

    payload = contexto.get("payload") or {}
    slug = str(payload.get("slug") or "").strip()
    if not slug:
        logger.warning("Job #%s de rotina sem slug.", contexto.get("id"))
        return False

    ok, texto = run(slug)
    desfecho = notify(
        texto,
        channel="auto",
        priority="normal",
        source=f"routine:{slug}",
    )
    logger.info("Rotina agendada '%s' executada (%s, desfecho=%s).", slug, ok, desfecho)
    return desfecho not in ("failed",)


def register_handlers() -> None:
    try:
        from refatored import scheduler

        scheduler.register_handler("routine", _handler_routine)
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar o handler de rotina: %s", exc)


register_handlers()


# ==========================================
# TELEGRAM
# ==========================================

def _cmd_rotina(chat_id: str, argumentos: str, _contexto: Dict[str, Any]) -> str:
    """
    `/rotinas` · `/rotina bom dia` · `/rotina add cinema: apaga a luz da sala, liga a tv`
    · `/rotina apagar cinema` · `/rotina off boa noite`
    """
    texto = (argumentos or "").strip()
    if not texto:
        rotinas = all_routines(include_disabled=True)
        if not rotinas:
            return "🧩 Nenhuma rotina cadastrada."
        linhas = [f"🧩 *Rotinas* ({len(rotinas)})"]
        for rotina in rotinas:
            marca = "▶️" if rotina["enabled"] else "⏸"
            linhas.append(f"{marca} `/{rotina['slug']}` — {describe(get(rotina['slug']) or rotina)}")
        linhas.append("")
        linhas.append("/rotina <nome> · /rotina add <nome>: <ações> · /rotina apagar <nome>")
        return "\n".join(linhas)

    partes = texto.split(None, 1)
    primeiro = normalize(partes[0])
    resto = texto.split(None, 1)[1] if len(partes) > 1 else ""

    if primeiro in ("add", "criar", "cria", "novo"):
        dividido = re.split(r"\s*[:,-]\s*", resto, maxsplit=1)
        if len(dividido) < 2:
            return "Manda assim: /rotina add cinema: apaga a luz da sala, liga a tv"
        nome, corpo = dividido[0].strip(), dividido[1].strip()
        passos = steps_from_phrase(corpo)
        if not passos:
            return "Não entendi nenhuma ação nessa rotina."
        slug = create(nome, nome, passos, source=f"telegram:{chat_id}", replace=False)
        if slug is None:
            return "Não consegui criar a rotina (confere os dispositivos no registro)."
        plural = "passo" if len(passos) == 1 else "passos"
        return f"✅ Rotina *{nome}* criada com {len(passos)} {plural}."

    if primeiro in ("apagar", "apaga", "remover", "remove"):
        rotina = resolve(resto)
        if rotina is None:
            return "Não achei essa rotina."
        return f"🗑️ Rotina {rotina['name']} apagada." if delete(rotina["slug"]) else "Não consegui apagar."

    if primeiro in ("off", "desativar", "desativa"):
        rotina = resolve(resto)
        if rotina is None:
            return "Não achei essa rotina."
        set_enabled(rotina["slug"], False)
        return f"⏸ Rotina {rotina['name']} desativada."

    if primeiro in ("on", "ativar", "ativa"):
        rotina = resolve(resto)
        if rotina is None:
            return "Não achei essa rotina."
        set_enabled(rotina["slug"], True)
        return f"▶️ Rotina {rotina['name']} ativa."

    rotina = resolve(texto)
    if rotina is None:
        return f"Não achei nenhuma rotina chamada {texto}."
    ok, fala = run(rotina["slug"])
    return f"{'▶️' if ok else '⚠️'} {fala}"


def register_telegram_commands() -> None:
    """Registra `/rotinas` e `/rotina` (idempotente)."""
    try:
        from refatored import telegram_bot

        telegram_bot.register_command("rotinas", _cmd_rotina)
        telegram_bot.register_command("rotina", _cmd_rotina)
        logger.debug("Comandos /rotina(s) registrados no Telegram.")
    except Exception as exc:  # pragma: no cover
        logger.warning("Não foi possível registrar os comandos de rotina: %s", exc)


# ==========================================
# CICLO DE VIDA
# ==========================================

def start() -> bool:
    """Semeia, importa o arquivo, registra handlers e comandos."""
    if not storage.ensure_schema():
        logger.error("Rotinas indisponíveis: banco de estado não subiu.")
        return False
    ensure_routines()
    sync_from_file()
    register_handlers()
    register_telegram_commands()

    rotinas = all_routines()
    if rotinas:
        logger.info("Rotinas disponíveis: %s.", ", ".join(r["slug"] for r in rotinas))
    return True


# ==========================================
# DIAGNÓSTICO E CLI
# ==========================================

def _selftest() -> int:
    ensure_routines()
    rotinas = all_routines(include_disabled=True)
    print(f"rotinas: {len(rotinas)}")
    for rotina in rotinas:
        detalhe = get(rotina["slug"]) or rotina
        estado = "ativa" if rotina["enabled"] else "desativada"
        print(f"  /{rotina['slug']:<14} {estado:<11} {describe(detalhe)}")
    print(f"briefing padrão: {', '.join(DEFAULT_BRIEFING)}")
    print(f"limites: {MAX_STEPS} passos · {MAX_SECONDS:.0f}s por execução")
    print("selftest ok")
    return 0


def _cli(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="routines", description="Rotinas e cenas")
    parser.add_argument("--selftest", action="store_true", help="lista as rotinas")
    parser.add_argument("--run", metavar="SLUG", help="executa a rotina (fala de verdade)")
    parser.add_argument("--say", metavar="FRASE", help="interpreta a frase sem executar")
    parser.add_argument("--briefing", action="store_true", help="monta o briefing e imprime")
    args = parser.parse_args(argv)

    if args.run:
        ok, texto = run(args.run)
        print(f"[{'ok' if ok else 'falha'}] {texto}")
        return 0 if ok else 1

    if args.say:
        resposta = parse_routines_local(args.say, executar=False)
        print(resposta if resposta is not None else "não reconheci uma rotina nessa frase")
        return 0

    if args.briefing:
        print(build_briefing())
        return 0

    return _selftest()


if __name__ == "__main__":
    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    raise SystemExit(_cli())
