"""
Canal remoto oficial da Aurora: bot do Telegram por long polling.

Decisões de arquitetura
-----------------------
- **`requests` puro, sem `python-telegram-bot`.** A biblioteca oficial arrasta
  `httpx` + `anyio` e um modelo de concorrência assíncrono que não conversa com o
  resto do projeto (threads + subprocess). Um único daemon thread com `getUpdates`
  resolve o caso de uso (alertas, lembretes, listas, recados).
- **Allowlist obrigatória.** Só `chat_id`s presentes em `TELEGRAM_ALLOWED_CHAT_IDS`
  recebem dado ou interagem. Qualquer outro é ignorado em silêncio (com log mascarado)
  — inclusive em `callback_query`, que é o caminho mais esquecido: um botão inline
  chega como um update separado, vindo do `from.id`, não do chat da mensagem.
- **Degradação graciosa.** Sem token, sem rede ou com a API fora do ar, a Aurora
  continua falando localmente: este módulo devolve `False` e loga, nunca propaga.
- **Token nunca em log.** A URL da API carrega o token no caminho; qualquer exceção
  de `requests` pode ecoá-la. Toda mensagem de erro passa por `sanitize_for_log` e
  por uma máscara explícita do token.
"""

import logging
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

try:
    import requests
except ImportError:  # pragma: no cover - ambiente sem requests
    requests = None

from refatored.config import sanitize_for_log
from refatored import identity

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
_ENABLED_FLAG = os.getenv("TELEGRAM_ENABLED", "false").lower().strip() in (
    "1", "true", "yes", "on"
)
TELEGRAM_ENABLED = _ENABLED_FLAG and bool(BOT_TOKEN)

ALLOWED_CHAT_IDS: frozenset = frozenset()
_POLL_TIMEOUT_ENV = max(1, min(50, int(os.getenv("TELEGRAM_POLL_TIMEOUT", "25"))))
POLL_TIMEOUT = _POLL_TIMEOUT_ENV
MAX_MSG_CHARS = max(200, min(4000, int(os.getenv("TELEGRAM_MAX_MSG_CHARS", "3800"))))
API_BASE = (os.getenv("TELEGRAM_API_BASE") or "https://api.telegram.org").rstrip("/")
MAX_SEND_ATTEMPTS = max(1, int(os.getenv("TELEGRAM_SEND_ATTEMPTS", "3")))

# Tipos aceitos pelo Telegram no envio de áudio. A extensão que o TTS devolver decide
# o método e o `Content-Type`; o que não está aqui cai em application/octet-stream.
MIME_BY_EXT = {
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}
ERROR_BACKOFF_SECONDS = 5.0

Handler = Callable[[str, str, Dict[str, Any]], Optional[str]]

_command_handlers: Dict[str, Handler] = {}
_text_handler: Optional[Handler] = None
_audio_handler: Optional[Handler] = None
_callback_handler: Optional[Handler] = None
_action_handlers: Dict[str, Handler] = {}
_maintenance_hooks: List[Callable[[], None]] = []

_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_offset = 0
_session = None
_state_lock = threading.RLock()


# ==========================================
# SEGURANÇA: ALLOWLIST
# ==========================================

def parse_allowed_chat_ids(raw: Optional[str]) -> frozenset:
    """
    Interpreta `TELEGRAM_ALLOWED_CHAT_IDS` ("123, -456 ,789").

    Entradas inválidas são descartadas com aviso: é preferível perder um contato do
    que abrir o bot para o primeiro `chat_id` que aparecer no JSON errado.
    """
    if not raw:
        return frozenset()
    permitidos = set()
    for item in re.split(r"[,\s;]+", str(raw).strip()):
        if not item:
            continue
        try:
            permitidos.add(str(int(item)))
        except (TypeError, ValueError):
            logger.warning("TELEGRAM_ALLOWED_CHAT_IDS: entrada ignorada (não numérica): %r", item[:24])
    return frozenset(permitidos)


def _refresh_allowlist() -> None:
    global ALLOWED_CHAT_IDS
    ALLOWED_CHAT_IDS = parse_allowed_chat_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))


_refresh_allowlist()


def is_allowed(chat_id: Any) -> bool:
    """O `chat_id` está na allowlist? Qualquer exceção aqui significa 'não'."""
    try:
        identificador = str(int(chat_id))
    except (TypeError, ValueError):
        return False
    return identificador in ALLOWED_CHAT_IDS


def _mask(chat_id: Any) -> str:
    """Mascara o identificador para log (mantém apenas o fim, o suficiente para suporte)."""
    texto = str(chat_id or "")
    if len(texto) <= 5:
        return "***"
    return f"***{texto[-4:]}"


# ==========================================
# CAMADA HTTP
# ==========================================

def _sanitize_error(exc: BaseException) -> str:
    """Mensagem de erro sem token (a URL da API inclui o token no caminho)."""
    texto = sanitize_for_log(str(exc))
    if BOT_TOKEN:
        texto = texto.replace(BOT_TOKEN, "***")
    return texto[:300]


def _get_session():
    global _session
    if _session is None and requests is not None:
        _session = requests.Session()
    return _session


def _api(method: str, payload: Optional[Dict[str, Any]] = None,
         timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """
    Chama um método da Bot API e devolve o `result`, ou None em qualquer falha.

    Não usa `raise_for_status`: a API do Telegram devolve 4xx com JSON explicativo
    (`description`), e perder essa mensagem tornaria o diagnóstico no Pi adivinhação.
    """
    if not TELEGRAM_ENABLED or not BOT_TOKEN:
        logger.debug("Telegram desabilitado; chamada a %s ignorada.", method)
        return None
    sessao = _get_session()
    if sessao is None:
        logger.warning("Biblioteca 'requests' indisponível; Telegram desativado.")
        return None

    url = f"{API_BASE}/bot{BOT_TOKEN}/{method}"
    espera = 1.0
    for tentativa in range(1, MAX_SEND_ATTEMPTS + 1):
        try:
            resposta = sessao.post(url, json=payload or {}, timeout=timeout or 15)
        except Exception as exc:  # requests.RequestException e variações de SSL/proxy
            logger.warning("Telegram %s falhou (%s), tentativa %d/%d",
                           method, _sanitize_error(exc), tentativa, MAX_SEND_ATTEMPTS)
            if tentativa == MAX_SEND_ATTEMPTS:
                return None
            time.sleep(espera)
            espera = min(8.0, espera * 2)
            continue

        try:
            corpo = resposta.json()
        except ValueError:
            logger.warning("Telegram %s devolveu corpo não-JSON (HTTP %s).", method, resposta.status_code)
            return None

        if resposta.status_code == 200 and corpo.get("ok"):
            return corpo.get("result")

        if resposta.status_code == 429:
            espera_api = corpo.get("parameters", {}).get("retry_after", espera)
            try:
                pausa = max(1.0, min(30.0, float(espera_api)))
            except (TypeError, ValueError):
                pausa = espera
            logger.warning("Telegram %s: rate limit; aguardando %.0fs.", method, pausa)
            if tentativa == MAX_SEND_ATTEMPTS:
                return None
            time.sleep(pausa)
            continue

        logger.warning(
            "Telegram %s rejeitado (HTTP %s): %s",
            method,
            resposta.status_code,
            sanitize_for_log(str(corpo.get("description", "")))[:200],
        )
        return None

    return None


# ==========================================
# ENVIO
# ==========================================

def _split_message(text: str, limit: Optional[int] = None) -> List[str]:
    """
    Divide mensagens longas respeitando o limite da API.

    Corta preferencialmente em quebra de linha, depois em espaço, para uma lista de
    compras não terminar com "leite em pó integral desnat" na virada.
    """
    limite = limit or MAX_MSG_CHARS
    texto = (text or "").strip()
    if not texto:
        return []
    if len(texto) <= limite:
        return [texto]

    partes: List[str] = []
    restante = texto
    while len(restante) > limite:
        janela = restante[:limite]
        corte = janela.rfind("\n")
        if corte < limite // 2:
            corte = janela.rfind(" ")
        if corte < limite // 2:
            corte = limite
        partes.append(restante[:corte].rstrip())
        restante = restante[corte:].lstrip("\n ")
    if restante:
        partes.append(restante)
    return partes


def send_message(
    chat_id: Any,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
    silent: bool = False,
) -> bool:
    """
    Envia texto (dividindo se necessário). Devolve True só se todas as partes foram.

    `silent=True` usa `disable_notification`: um alerta noturno não deve acordar a
    casa com o som de notificação do celular, mas continua no histórico.
    """
    if not is_allowed(chat_id):
        logger.warning("Envio bloqueado: chat %s não está na allowlist.", _mask(chat_id))
        return False

    partes = _split_message(text)
    if not partes:
        return False

    for indice, parte in enumerate(partes):
        payload: Dict[str, Any] = {
            "chat_id": str(chat_id),
            "text": parte,
            "disable_notification": bool(silent),
        }
        # Botões só fazem sentido na última parte de uma mensagem dividida.
        if reply_markup and indice == len(partes) - 1:
            payload["reply_markup"] = reply_markup
        if _api("sendMessage", payload) is None:
            return False
    return True


def _api_multipart(method: str, campos: Dict[str, Any], arquivo: str,
                   conteudo: bytes, mime: str,
                   timeout: float = 60.0) -> Optional[Dict[str, Any]]:
    """
    Chama um método que exige `multipart/form-data` (sendVoice/sendAudio).

    `_api` só manda JSON, então este caminho é separado de propósito: misturar os dois
    num único helper deixaria o envio de texto mais frágil sem ganho nenhum. Sem
    biblioteca nova — `requests` já é dependência do projeto.
    """
    if not TELEGRAM_ENABLED or not BOT_TOKEN:
        logger.debug("Telegram desabilitado; chamada a %s ignorada.", method)
        return None
    sessao = _get_session()
    if sessao is None:
        logger.warning("Biblioteca 'requests' indisponível; envio de áudio ignorado.")
        return None

    url = f"{API_BASE}/bot{BOT_TOKEN}/{method}"
    try:
        resposta = sessao.post(
            url,
            data={chave: str(valor) for chave, valor in campos.items()},
            files={"voice" if method == "sendVoice" else "audio": (arquivo, conteudo, mime)},
            timeout=timeout,
        )
    except Exception as exc:
        logger.warning("Telegram %s falhou (%s).", method, _sanitize_error(exc))
        return None

    try:
        corpo = resposta.json()
    except ValueError:
        logger.warning("Telegram %s devolveu corpo não-JSON (HTTP %s).", method, resposta.status_code)
        return None

    if resposta.status_code == 200 and corpo.get("ok"):
        return corpo.get("result")

    logger.warning(
        "Telegram %s rejeitado (HTTP %s): %s",
        method,
        resposta.status_code,
        sanitize_for_log(str(corpo.get("description", "")))[:200],
    )
    return None


def send_voice(
    chat_id: Any,
    audio: bytes,
    ext: str = ".ogg",
    caption: str = "",
    as_audio: bool = False,
) -> bool:
    """
    Envia áudio sintetizado. `as_audio=True` usa `sendAudio` (arquivo), senão `sendVoice`.

    O Telegram só mostra o balão de voz nativo para OGG/OPUS; MP3 vai como áudio, que
    toca normalmente no celular. A escolha é por extensão, então um TTS que devolva MP3
    continua funcionando em vez de virar erro.
    """
    if not is_allowed(chat_id):
        logger.warning("Envio bloqueado: chat %s não está na allowlist.", _mask(chat_id))
        return False

    if not audio:
        return False

    extensao = (ext or ".ogg").strip()
    if not extensao.startswith("."):
        extensao = "." + extensao
    mime = MIME_BY_EXT.get(extensao.lower(), "application/octet-stream")
    nativo = extensao.lower() in (".ogg", ".oga", ".opus")
    metodo = "sendVoice" if (nativo and not as_audio) else "sendAudio"

    campos: Dict[str, Any] = {"chat_id": str(chat_id)}
    if caption:
        campos["caption"] = caption[:1024]

    return _api_multipart(metodo, campos, f"aurora{extensao}", audio, mime) is not None


def download_file(file_id: str, max_bytes: float = 20 * 1024 * 1024) -> Optional[bytes]:
    """
    Baixa um arquivo da Bot API (`getFile` + download do `file_path`).

    É o caminho dos áudios que chegam pelo chat (F4.4). Limite de 20 MB porque é o teto
    da própria API para download por bot; acima disso nem tentamos.
    """
    if not TELEGRAM_ENABLED or not BOT_TOKEN or not file_id:
        return None
    if not is_allowed_any():  # pragma: no cover - defensivo, o update já passou pela allowlist
        return None

    dados = _api("getFile", {"file_id": str(file_id)}, timeout=20)
    if not dados or not dados.get("file_path"):
        logger.warning("getFile não devolveu caminho para o arquivo pedido.")
        return None

    tamanho = dados.get("file_size")
    if isinstance(tamanho, int) and tamanho > max_bytes:
        logger.warning("Arquivo do Telegram grande demais (%d bytes); ignorado.", tamanho)
        return None

    sessao = _get_session()
    if sessao is None:
        return None

    url = f"{API_BASE}/file/bot{BOT_TOKEN}/{dados['file_path']}"
    try:
        resposta = sessao.get(url, timeout=60)
    except Exception as exc:
        logger.warning("Download do arquivo falhou (%s).", _sanitize_error(exc))
        return None

    if resposta.status_code != 200 or not resposta.content:
        logger.warning("Download do arquivo recusado (HTTP %s).", resposta.status_code)
        return None
    return resposta.content


def is_allowed_any() -> bool:
    """Existe pelo menos um chat autorizado? (usado por rotinas internas de download)"""
    return bool(ALLOWED_CHAT_IDS)


def answer_callback(callback_id: str, text: str = "") -> bool:
    """Fecha o "carregando" do botão inline (senão o app do usuário gira por 60s)."""
    if not callback_id:
        return False
    payload: Dict[str, Any] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:200]
    return _api("answerCallbackQuery", payload, timeout=10) is not None


def get_me() -> Optional[Dict[str, Any]]:
    """Verifica o token e devolve os dados do bot (usado no selftest)."""
    return _api("getMe", timeout=10)


# ==========================================
# HANDLERS
# ==========================================

def register_command(command: str, handler: Handler) -> None:
    """Registra `/comando`. O handler recebe (chat_id, texto_com_args, contexto)."""
    nome = (command or "").strip().lstrip("/").lower()
    if not nome:
        raise ValueError("Nome de comando vazio.")
    _command_handlers[nome] = handler


def register_text_handler(handler: Optional[Handler]) -> None:
    """Handler para texto livre (ex.: "adiciona leite" direto do mercado)."""
    global _text_handler
    _text_handler = handler


def register_audio_handler(handler: Optional[Handler]) -> None:
    """
    Handler para áudio/voz recebidos no chat (F4.4).

    Recebe `(chat_id, mensagem_dict, contexto)`; o download e a transcrição são
    responsabilidade de quem registra, para o transporte continuar burro.
    """
    global _audio_handler
    _audio_handler = handler


def register_callback_handler(handler: Optional[Handler]) -> None:
    """Handler para botões inline (`data` no terceiro argumento do contexto)."""
    global _callback_handler
    _callback_handler = handler


def register_action_handler(prefix: str, handler: Handler) -> None:
    """
    Registra um handler para botões cujo `data` comece com `<prefixo>:`.

    O Telegram só tem **um** handler de callback por bot; sem isso, a segunda feature
    a querer botões (lembretes, depois avisos proativos) silenciosamente roubaria os
    botões da primeira. Cada feature registra o seu prefixo e o roteamento fica aqui.
    """
    nome = (prefix or "").strip().lower().strip(":")
    if not nome:
        raise ValueError("prefixo de ação vazio.")
    if not callable(handler):
        raise ValueError("handler não é chamável.")
    _action_handlers[nome] = handler
    logger.debug("Handler de ação '%s' registrado.", nome)


def _handler_for_action(data: str) -> Optional[Handler]:
    prefixo, _, _resto = str(data or "").partition(":")
    return _action_handlers.get(prefixo.strip().lower())


def add_maintenance_hook(hook: Callable[[], None]) -> None:
    """
    Tarefa curta executada a cada ciclo de polling (ex.: `notifier.flush_outbox`).

    Evita uma segunda thread só para a outbox e mantém o módulo sem conhecer o
    `notifier` (que importa este, e não o contrário).
    """
    if hook not in _maintenance_hooks:
        _maintenance_hooks.append(hook)


def _extract_command(text: str) -> Optional[str]:
    """Normaliza `/lista@AuroraBot leite` → ('lista', 'leite')."""
    trecho = (text or "").strip()
    if not trecho.startswith("/"):
        return None
    primeiro, _, resto = trecho.partition(" ")
    comando = primeiro[1:].split("@", 1)[0].lower()
    return comando, resto.strip()


def _reply(chat_id: Any, texto: Optional[str]) -> None:
    if not texto:
        return
    if not send_message(chat_id, texto):
        logger.warning("Não foi possível responder ao chat %s.", _mask(chat_id))


# ==========================================
# PROCESSAMENTO DE UPDATES (função pura, testável)
# ==========================================

def process_update(update: Dict[str, Any]) -> None:
    """
    Trata um update da Bot API.

    Separado do loop justamente para ser testável sem rede: toda a política de
    segurança (allowlist, bot, chat ausente) vive aqui.
    """
    if not isinstance(update, dict):
        return

    mensagem = update.get("message") or update.get("edited_message")
    if isinstance(mensagem, dict):
        _process_message(mensagem)
        return

    consulta = update.get("callback_query")
    if isinstance(consulta, dict):
        _process_callback(consulta)


def _process_message(mensagem: Dict[str, Any]) -> None:
    chat = mensagem.get("chat") or {}
    chat_id = chat.get("id")
    autor = mensagem.get("from") or {}

    if autor.get("is_bot"):
        logger.debug("Mensagem de bot ignorada (chat %s).", _mask(chat_id))
        return

    if not is_allowed(chat_id):
        logger.warning("Mensagem IGNORADA de chat não autorizado: %s", _mask(chat_id))
        return

    texto = mensagem.get("text")
    if not isinstance(texto, str) or not texto.strip():
        midia = mensagem.get("voice") or mensagem.get("audio")
        if isinstance(midia, dict) and _audio_handler is not None:
            contexto_audio = {"update": mensagem, "chat_id": chat_id, "media": midia}
            try:
                with identity.chat_context(chat_id):
                    _audio_handler(str(chat_id), mensagem, contexto_audio)
            except Exception:
                logger.exception("Erro no handler de áudio (chat %s).", _mask(chat_id))
                _reply(chat_id, "Não consegui ouvir esse áudio. Tenta de novo?")
            return
        logger.debug("Update sem texto nem áudio (chat %s); ignorado.", _mask(chat_id))
        return

    comando = _extract_command(texto)
    contexto = {"update": mensagem, "chat_id": chat_id, "text": texto}

    # Identidade do turno (F4.4): daqui para baixo qualquer módulo sabe de quem é o
    # chat — é o que dá dono a lembretes, timers e memórias criados pelo celular.
    with identity.chat_context(chat_id):
        _dispatch_text(chat_id, texto, comando, contexto)


def _dispatch_text(chat_id: Any, texto: str, comando, contexto: Dict[str, Any]) -> None:
    if comando:
        nome, argumentos = comando
        handler = _command_handlers.get(nome)
        if handler is None:
            _reply(chat_id, "Não conheço esse comando ainda.")
            return
        try:
            _reply(chat_id, handler(str(chat_id), argumentos, contexto))
        except Exception:
            logger.exception("Erro no comando /%s (chat %s).", nome, _mask(chat_id))
            _reply(chat_id, "Deu ruim aqui do meu lado. Tenta de novo em instantes.")
        return

    if _text_handler is not None:
        try:
            _reply(chat_id, _text_handler(str(chat_id), texto.strip(), contexto))
        except Exception:
            logger.exception("Erro no handler de texto livre (chat %s).", _mask(chat_id))
            _reply(chat_id, "Deu ruim aqui do meu lado. Tenta de novo em instantes.")


def _process_callback(consulta: Dict[str, Any]) -> None:
    autor = consulta.get("from") or {}
    mensagem = consulta.get("message") or {}
    chat_id = (mensagem.get("chat") or {}).get("id") or autor.get("id")

    if autor.get("is_bot"):
        return
    if not is_allowed(chat_id):
        # Não responder: um botão clicado por estranho não deve revelar que o bot existe.
        logger.warning("Callback IGNORADO de chat não autorizado: %s", _mask(chat_id))
        return

    dados = str(consulta.get("data") or "")
    handler = _handler_for_action(dados) or _callback_handler
    if handler is None:
        answer_callback(str(consulta.get("id", "")), "")
        return

    contexto = {"update": consulta, "chat_id": chat_id, "message_id": mensagem.get("message_id")}
    try:
        with identity.chat_context(chat_id):
            resposta = handler(str(chat_id), dados, contexto)
    except Exception:
        logger.exception("Erro no callback '%s' (chat %s).", str(dados)[:40], _mask(chat_id))
        resposta = None
    answer_callback(str(consulta.get("id", "")), "")
    _reply(chat_id, resposta)


# ==========================================
# LOOP DE POLLING
# ==========================================

def _poll_once(timeout: Optional[int] = None) -> int:
    """Busca e processa um lote de updates. Devolve quantos foram tratados."""
    global _offset
    resultado = _api(
        "getUpdates",
        {
            "offset": _offset,
            "timeout": timeout if timeout is not None else POLL_TIMEOUT,
            "allowed_updates": ["message", "edited_message", "callback_query"],
        },
        timeout=(timeout if timeout is not None else POLL_TIMEOUT) + 15,
    )
    if resultado is None:
        return 0

    tratados = 0
    for update in resultado:
        if not isinstance(update, dict):
            continue
        update_id = update.get("update_id")
        if isinstance(update_id, int):
            _offset = max(_offset, update_id + 1)
        process_update(update)
        tratados += 1
    return tratados


def _run_maintenance() -> None:
    for hook in list(_maintenance_hooks):
        try:
            hook()
        except Exception:
            logger.exception("Falha em tarefa de manutenção do canal remoto.")


def _poll_loop() -> None:
    logger.info("Bot do Telegram iniciado (long polling, %ss).", POLL_TIMEOUT)
    espera = ERROR_BACKOFF_SECONDS
    while not _stop_event.is_set():
        try:
            _poll_once()
            espera = ERROR_BACKOFF_SECONDS
        except Exception:
            logger.exception("Erro inesperado no loop do Telegram; tentando de novo em %.0fs.", espera)
            _stop_event.wait(espera)
            espera = min(60.0, espera * 2)
            continue
        finally:
            _run_maintenance()


def start() -> bool:
    """
    Sobe o polling em thread daemon. Idempotente.

    Retorna False (sem exceção) quando o canal está desabilitado — a Aurora local
    não depende dele para funcionar.
    """
    global _thread
    if not TELEGRAM_ENABLED:
        if _ENABLED_FLAG and not BOT_TOKEN:
            logger.warning("TELEGRAM_ENABLED=true sem TELEGRAM_BOT_TOKEN; canal remoto desligado.")
        else:
            logger.info("Canal remoto (Telegram) desabilitado.")
        return False

    _refresh_allowlist()
    if not ALLOWED_CHAT_IDS:
        logger.error(
            "TELEGRAM_ALLOWED_CHAT_IDS está vazio: o bot não aceitaria nenhum comando. "
            "Canal remoto desligado por segurança."
        )
        return False

    with _state_lock:
        if _thread is not None and _thread.is_alive():
            return True
        _stop_event.clear()
        _thread = threading.Thread(target=_poll_loop, name="aurora-telegram", daemon=True)
        _thread.start()
    logger.info("Canal remoto pronto: %d chat(s) autorizado(s).", len(ALLOWED_CHAT_IDS))
    return True


def stop(timeout: float = 5.0) -> None:
    """Encerra o polling (o `getUpdates` corrente termina sozinho no timeout)."""
    global _thread
    _stop_event.set()
    thread = _thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning("Thread do Telegram não encerrou em %.0fs; seguindo o shutdown.", timeout)
    _thread = None
    logger.info("Bot do Telegram encerrado.")


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()


def describe() -> Dict[str, Any]:
    """Resumo para o log de boot."""
    return {
        "enabled": TELEGRAM_ENABLED,
        "running": is_running(),
        "allowed_chats": len(ALLOWED_CHAT_IDS),
        "poll_timeout": POLL_TIMEOUT,
    }


def _selftest() -> int:
    """python -m refatored.telegram_bot --selftest (verifica token e allowlist, sem enviar)."""
    print(f"habilitado        : {TELEGRAM_ENABLED} (flag={_ENABLED_FLAG}, token={'sim' if BOT_TOKEN else 'AUSENTE'})")
    print(f"chats autorizados : {sorted(ALLOWED_CHAT_IDS) or 'NENHUM'}")
    print(f"poll timeout      : {POLL_TIMEOUT}s")
    if not TELEGRAM_ENABLED:
        print("selftest: canal desabilitado; nada a validar.")
        return 0
    dados = get_me()
    if dados is None:
        print("selftest FALHOU: getMe não respondeu (token/rede/config).")
        return 1
    print(f"bot               : @{dados.get('username')} ({dados.get('first_name')})")
    print("selftest ok")
    return 0


if __name__ == "__main__":
    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    raise SystemExit(_selftest())