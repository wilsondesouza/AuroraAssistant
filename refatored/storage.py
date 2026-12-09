"""
Banco de estado persistente da Aurora 2.x (fundação das features 1 a 8).

Escopo deste módulo: conexão, PRAGMAs, migrações versionadas (`PRAGMA user_version`),
transações curtas e conversão de fuso horário. Nenhuma regra de negócio mora aqui —
cada feature (lembretes, listas, rotinas, recados) usa estas primitivas.

Por que um banco separado da Memória da Casa:
  - `MEMORY_DB_PATH` guarda dados pessoais/de saúde em FTS5 e tem ciclo de vida próprio;
  - o estado operacional (jobs, cooldowns, outbox) pode ser recriado ou limpo sem
    tocar em nenhuma memória da família;
  - um único arquivo WAL para todas as features novas evita seis bancos concorrentes
    disputando I/O no cartão SD/eMMC do Orange Pi 3 LTS.

Regras de concorrência (quatro escritores possíveis: loop de voz, scheduler,
WebSocket do HA e bot do Telegram):
  - conexão por operação, nunca compartilhada entre threads;
  - WAL + `busy_timeout` para serializar escritores curtos;
  - `BEGIN IMMEDIATE` nas transações de escrita, para não haver upgrade de lock
    no meio de um `COMMIT` (fonte clássica de `database is locked`);
  - nenhuma transação atravessa chamada de rede (requests, TTS, Home Assistant).

Manual no Orange Pi:
    python -m refatored.storage --selftest
"""

import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, List, Optional

from refatored.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

_STATE_DB_PATH_ENV = (os.getenv("AURORA_STATE_DB_PATH") or "").strip()
STATE_DB_PATH = Path(_STATE_DB_PATH_ENV) if _STATE_DB_PATH_ENV else (
    PROJECT_ROOT / "config" / "state" / "aurora_state.db"
)

# O Home Assistant devolve tudo em UTC; TZ define a borda de apresentação.
LOCAL_TZ_NAME = (
    os.getenv("AURORA_TZ") or os.getenv("TZ") or "America/Sao_Paulo"
).strip()

BUSY_TIMEOUT_MS = max(1000, int(os.getenv("AURORA_DB_BUSY_TIMEOUT_MS", "5000")))

# Incremente ao adicionar um item em MIGRATIONS.
SCHEMA_VERSION = 7

_FALLBACK_OFFSET = timedelta(hours=-3)  # America/Sao_Paulo, sem horário de verão desde 2019


def _resolve_local_tz() -> timezone:
    """
    Resolve o fuso local via zoneinfo.

    Em Armbian mínimo, o pacote `tzdata` pode não estar instalado e `ZoneInfo` levanta
    `ZoneInfoNotFoundError` — nesse caso caímos num offset fixo de Brasília em vez de
    derrubar o processo na importação.
    """
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(LOCAL_TZ_NAME)  # type: ignore[return-value]
    except Exception as exc:  # ZoneInfoNotFoundError, ValueError, ImportError
        logger.warning(
            "Fuso '%s' indisponível (%s); usando offset fixo -03:00. "
            "Instale o pacote tzdata para o horário local exato.",
            LOCAL_TZ_NAME,
            type(exc).__name__,
        )
        return timezone(_FALLBACK_OFFSET)  # type: ignore[return-value]


LOCAL_TZ = _resolve_local_tz()

# ==========================================
# MIGRAÇÕES (posicionais: índice 0 => versão 1)
# ==========================================

MIGRATION_1 = """
-- ---------------------------------------------------------------- infraestrutura
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,            -- reminder | routine | timer | proactive
    ref_id          INTEGER,                  -- id na tabela de domínio (reminders.id, ...)
    label           TEXT NOT NULL DEFAULT '',
    payload_json    TEXT NOT NULL DEFAULT '{}',
    run_at_utc      TEXT NOT NULL,
    recurrence      TEXT,                     -- daily | weekly:1,3,5 | interval:3600 | NULL
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 3,
    last_error      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_jobs_due ON jobs(status, run_at_utc);

-- ---------------------------------------------------------------- #2 lembretes
CREATE TABLE IF NOT EXISTS reminders (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                  INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    title                   TEXT NOT NULL,
    trigger_at_utc          TEXT NOT NULL,
    recurrence_rule         TEXT,
    status                  TEXT NOT NULL DEFAULT 'pending',
    requires_confirmation   INTEGER NOT NULL DEFAULT 1,
    retry_count             INTEGER NOT NULL DEFAULT 0,
    last_retry_at_utc       TEXT,
    notify_telegram_on_miss INTEGER NOT NULL DEFAULT 1,
    memory_note_ref         INTEGER,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_reminders_status ON reminders(status, trigger_at_utc);

-- ---------------------------------------------------------------- #1 rotinas
CREATE TABLE IF NOT EXISTS routines (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS routine_steps (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    routine_id   INTEGER NOT NULL REFERENCES routines(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    kind         TEXT NOT NULL,               -- ha | speak | music | night_mode | delay | briefing
    payload_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (routine_id, position)
);

-- ---------------------------------------------------------------- #5 listas
CREATE TABLE IF NOT EXISTS lists (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    slug            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'shopping',
    ha_todo_entity  TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS list_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id         INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    item_text       TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    quantity        TEXT,
    checked         INTEGER NOT NULL DEFAULT 0,
    added_by        TEXT,
    source          TEXT NOT NULL DEFAULT 'voice',
    created_at      TEXT NOT NULL,
    checked_at      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_list_items_norm
    ON list_items(list_id, normalized_text) WHERE checked = 0;

-- ---------------------------------------------------------------- #6 recados
CREATE TABLE IF NOT EXISTS family_messages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    sender              TEXT NOT NULL DEFAULT 'alguém',
    recipient           TEXT NOT NULL,
    content             TEXT NOT NULL,
    delivery_channel    TEXT NOT NULL DEFAULT 'voice',
    status              TEXT NOT NULL DEFAULT 'pending',
    created_at          TEXT NOT NULL,
    delivered_at        TEXT,
    telegram_message_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_family_messages_target
    ON family_messages(recipient, status);

-- ---------------------------------------------------------------- #3 proatividade
CREATE TABLE IF NOT EXISTS proactive_state (
    rule_id         TEXT NOT NULL,
    entity_id       TEXT NOT NULL,
    last_fired_utc  TEXT,
    fire_count      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (rule_id, entity_id)
);

CREATE TABLE IF NOT EXISTS notification_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    priority    TEXT NOT NULL DEFAULT 'normal',
    channel     TEXT NOT NULL,
    dedupe_key  TEXT,
    outcome     TEXT NOT NULL,                -- sent | suppressed_night | suppressed_cooldown | failed
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_notification_log_dedupe
    ON notification_log(dedupe_key, created_at);

-- ---------------------------------------------------------------- canal remoto
CREATE TABLE IF NOT EXISTS outbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    channel      TEXT NOT NULL DEFAULT 'telegram',
    chat_id      TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    next_try_utc TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending', -- pending | sent | failed
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_outbox_due ON outbox(status, next_try_utc);

-- ---------------------------------------------------------------- #8 insights (Fase 4)
CREATE TABLE IF NOT EXISTS insights_cache (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
"""

MIGRATION_2 = """
-- Política de atraso: o que fazer quando o Pi estava desligado na hora marcada.
--   run  -> executa mesmo atrasado (lembrete de remédio continua valendo)
--   skip -> descarta a ocorrência perdida (rotina "bom dia" às 15h não faz sentido)
ALTER TABLE jobs ADD COLUMN misfire TEXT NOT NULL DEFAULT 'run';
-- Quando o job rodou pela última vez (auditoria e cálculo de recorrência).
ALTER TABLE jobs ADD COLUMN last_run_utc TEXT;
"""

MIGRATION_3 = """
-- Fase 4 — avisos proativos (#3). A tabela nasceu na v1 como esqueleto; a F4.1 dá
-- sentido às colunas que faltavam.
--   since_utc         -> desde quando a condição da regra vale (sustentação de N min)
--   saw_above/below   -> a entidade já passou por aquele patamar? (separa "terminou"
--                        de "nunca ligou" na histerese de `after_above`)
--   enabled_override  -> liga/desliga por voz sobrevive ao arquivo e ao reboot
ALTER TABLE proactive_state ADD COLUMN since_utc TEXT;
ALTER TABLE proactive_state ADD COLUMN saw_above INTEGER NOT NULL DEFAULT 0;
ALTER TABLE proactive_state ADD COLUMN saw_below INTEGER NOT NULL DEFAULT 0;
ALTER TABLE proactive_state ADD COLUMN enabled_override INTEGER;
ALTER TABLE proactive_state ADD COLUMN last_error TEXT;
"""

MIGRATION_4 = """
-- F4.3 — lembrete por pessoa. O destinatário é copiado do `config/family.json` no
-- momento da criação: se o cadastro mudar depois, o lembrete antigo continua
-- apontando para quem foi avisado quando foi criado.
--   assignee_slug    -> chave do morador no family.json ("junior")
--   assignee_name    -> nome falado ("Junior"), para a casa saber de quem é
--   assignee_article -> "o"/"a", para concordar "do Junior" / "da Maria"
--   assignee_chat_id -> Telegram do morador; NULL/vazio = avisa só em casa
ALTER TABLE reminders ADD COLUMN assignee_slug TEXT;
ALTER TABLE reminders ADD COLUMN assignee_name TEXT;
ALTER TABLE reminders ADD COLUMN assignee_article TEXT;
ALTER TABLE reminders ADD COLUMN assignee_chat_id TEXT;
"""

MIGRATION_5 = """
-- F4.4 — identidade: quem criou, pelo chat do Telegram.
--   owner_chat_id -> chat de quem pediu (NULL = item da casa, visível a todos).
-- Diferente de `assignee_chat_id`: o dono **vê e conclui**, o destinatário **recebe**.
-- Quem cria do próprio celular fica com os dois preenchidos ao mesmo tempo.
ALTER TABLE reminders ADD COLUMN owner_chat_id TEXT;
"""

MIGRATION_6 = """
-- F4.4 — recados também passam a saber de quem são.
--   owner_chat_id -> chat de quem criou (NULL = criado pela voz/CLI, é da casa).
-- A visibilidade é a de "duas pontas": quem manda e quem recebe veem; o resto da casa
-- só com `/recados todos`.
ALTER TABLE family_messages ADD COLUMN owner_chat_id TEXT;
CREATE INDEX IF NOT EXISTS ix_family_messages_owner ON family_messages(owner_chat_id);
"""

MIGRATION_7 = """
-- F4.5 — âncora da série recorrente.
--   series_anchor_utc -> horário ORIGINAL do lembrete na série (13h, por exemplo).
-- A confirmação atrasada e o adiamento mexem em `trigger_at_utc`; sem uma âncora, o
-- "13h todos os dias" virava "14h todos os dias" quando a pessoa confirmava às 14h.
ALTER TABLE reminders ADD COLUMN series_anchor_utc TEXT;
"""

MIGRATIONS: List[str] = [
    MIGRATION_1,
    MIGRATION_2,
    MIGRATION_3,
    MIGRATION_4,
    MIGRATION_5,
    MIGRATION_6,
    MIGRATION_7,
]

# Tabelas que o selftest confere (falha cedo se uma migração estiver incompleta).
EXPECTED_TABLES = frozenset(
    {
        "settings",
        "jobs",
        "reminders",
        "routines",
        "routine_steps",
        "lists",
        "list_items",
        "family_messages",
        "proactive_state",
        "notification_log",
        "outbox",
        "insights_cache",
    }
)


# ==========================================
# CONEXÃO
# ==========================================

def _harden(path: Path, mode: int) -> None:
    """Restringe permissões (dados de rotina da casa: 700 no diretório, 600 no arquivo)."""
    try:
        os.chmod(path, mode)
    except OSError:
        logger.debug("Não foi possível ajustar permissões de %s", path)


def connect(db_path: Optional[Path | str] = None) -> sqlite3.Connection:
    """
    Abre uma conexão nova, já com os PRAGMAs corretos.

    Uma conexão por operação: objetos `sqlite3.Connection` não são thread-safe por
    padrão, e compartilhá-los entre o loop de voz, o scheduler e o bot do Telegram
    produz `ProgrammingError`. O scheduler, que é uma thread única e de longa duração,
    mantém a sua conexão própria por toda a vida.
    """
    path = Path(db_path) if db_path is not None else STATE_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    _harden(path.parent, 0o700)

    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    try:
        # journal_mode devolve o modo efetivo; deve ser executado fora de transação.
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA temp_store=MEMORY;")
    except sqlite3.OperationalError:
        conn.close()
        raise

    _harden(path, 0o600)
    return conn


@contextmanager
def transaction(
    db_path: Optional[Path | str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Iterator[sqlite3.Connection]:
    """
    Transação de escrita curta.

    Usa `BEGIN IMMEDIATE` de propósito: reserva o lock de escrita já no início. Com
    `BEGIN` (deferred), dois escritores podem ler em paralelo e um deles falhar no
    `COMMIT` com `database is locked` — o cenário exato de scheduler + Telegram ao
    mesmo tempo.

    Se `conn` for informado, a conexão pertence a quem chamou (não é fechada aqui).
    """
    owns_connection = conn is None
    connection = conn if conn is not None else connect(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except BaseException:
        try:
            connection.rollback()
        except sqlite3.Error:  # transação já encerrada por erro de disco, etc.
            logger.debug("Rollback ignorado: transação já encerrada.")
        raise
    finally:
        if owns_connection:
            connection.close()


# ==========================================
# MIGRAÇÕES
# ==========================================

def _quarantine(path: Path) -> Optional[Path]:
    """Move um banco ilegível para fora do caminho e devolve o destino."""
    if not path.exists():
        return None
    destination = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
    try:
        os.replace(path, destination)
    except OSError as exc:
        logger.error("Não foi possível isolar o banco corrompido %s: %s", path, exc)
        return None
    logger.error("Banco de estado ilegível isolado em %s; um novo será criado.", destination)
    return destination


def _apply(path: Path) -> int:
    conn = connect(path)
    try:
        current = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                f"Banco em versão {current}, mais novo que o código ({SCHEMA_VERSION}). "
                "Atualize a Aurora antes de rodar com este banco."
            )
        for target in range(current + 1, SCHEMA_VERSION + 1):
            script = MIGRATIONS[target - 1]
            conn.executescript(script)
            # executescript faz COMMIT implícito; user_version entra em seguida.
            conn.execute(f"PRAGMA user_version = {target};")
            conn.commit()
            logger.info("Migração de schema aplicada: v%d.", target)
        if current != SCHEMA_VERSION:
            logger.info("Banco de estado pronto em %s (schema v%d).", path, SCHEMA_VERSION)
        return SCHEMA_VERSION
    finally:
        conn.close()


_schema_ready = False
_schema_lock = threading.RLock()


def ensure_schema() -> bool:
    """
    Garante o schema uma única vez por processo, e devolve se o banco está utilizável.

    Chamado por `get_setting`/`set_setting`: o Modo Noturno precisa ler a configuração
    na subida do processo (antes de qualquer `migrate()` explícito no `app.py`) e não
    pode depender da ordem de inicialização dos módulos.
    """
    global _schema_ready
    if _schema_ready:
        return True
    with _schema_lock:
        if _schema_ready:
            return True
        try:
            migrate()
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            logger.error("Não foi possível preparar o banco de estado: %s", exc)
            return False
        _schema_ready = True
        return True


def migrate(db_path: Optional[Path | str] = None) -> int:
    """
    Garante o schema na versão corrente e retorna a versão.

    Idempotente: chamar em todo start é barato (um `PRAGMA user_version`). Banco
    corrompido é isolado (`*.corrupt-<ts>`) e recriado — perder jobs é ruim, mas
    impedir a Aurora de subir é pior.
    """
    path = Path(db_path) if db_path is not None else STATE_DB_PATH
    try:
        return _apply(path)
    except sqlite3.DatabaseError as exc:
        logger.error("Banco de estado ilegível (%s): %s", type(exc).__name__, exc)
        if _quarantine(path) is None and path.exists():
            raise
        return _apply(path)


# ==========================================
# TEMPO: UTC no banco, local na borda de apresentação
# ==========================================

def utc_now_iso() -> str:
    """Instante atual em UTC ISO-8601 com sufixo Z (formato gravado no banco)."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def to_utc_iso(value: datetime) -> str:
    """Normaliza um datetime (naive = local) para o padrão UTC do banco."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TZ)
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_iso_utc(value: "str | datetime") -> datetime:
    """
    Converte o que está no banco (ou na API do HA) num datetime *aware* em UTC.

    Aceita `...Z`, `...+00:00`, ISO sem fuso (assume UTC, como o Home Assistant faz)
    e datetime já pronto.
    """
    if isinstance(value, datetime):
        moment = value
        if moment.tzinfo is None:
            return moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    text = str(value).strip()
    if not text:
        raise ValueError("data/hora vazia")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def to_local(value: "str | datetime") -> datetime:
    """UTC (banco/API) → datetime no fuso local configurado."""
    return parse_iso_utc(value).astimezone(LOCAL_TZ)


def from_local(value: datetime) -> str:
    """datetime local (ou naive interpretado como local) → string UTC do banco."""
    return to_utc_iso(value)


def now_local() -> datetime:
    """Agora, no fuso local."""
    return datetime.now(timezone.utc).astimezone(LOCAL_TZ)


# ==========================================
# JSON (payloads de jobs, outbox, regras)
# ==========================================

def json_dumps(payload: Any) -> str:
    """Serializa payload em JSON UTF-8 legível (acentos preservados no banco)."""
    import json

    return json.dumps(payload, ensure_ascii=False)


# ==========================================
# SETTINGS (chave/valor: modo noturno, volume, sessões)
# ==========================================

def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    """Lê um valor de `settings`; ausência ou banco fora do ar devolvem `default`."""
    if not key:
        return default
    if not ensure_schema():
        return default
    try:
        conn = connect()
    except sqlite3.Error as exc:
        logger.warning("Leitura de configuração '%s' indisponível: %s", key, exc)
        return default
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default
    except sqlite3.Error as exc:
        logger.warning("Falha ao ler configuração '%s': %s", key, exc)
        return default
    finally:
        conn.close()


def set_setting(key: str, value: str) -> bool:
    """Grava/atualiza um valor em `settings`. Nunca levanta exceção para o chamador."""
    if not key:
        return False
    if not ensure_schema():
        return False
    try:
        with transaction() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                               updated_at = excluded.updated_at
                """,
                (key, str(value), utc_now_iso()),
            )
        return True
    except sqlite3.Error as exc:
        logger.error("Falha ao gravar configuração '%s': %s", key, exc)
        return False


# ==========================================
# DIAGNÓSTICO MANUAL
# ==========================================

def _selftest() -> int:
    version = migrate()
    conn = connect()
    try:
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()

    missing = EXPECTED_TABLES - tables
    print(f"banco        : {STATE_DB_PATH}")
    print(f"schema       : v{version} (esperado v{SCHEMA_VERSION})")
    print(f"journal_mode : {journal}")
    print(f"foreign_keys : {'on' if fk else 'off'}")
    print(f"fuso local   : {LOCAL_TZ_NAME} ({now_local().isoformat(timespec='seconds')})")
    print(f"tabelas      : {len(tables & EXPECTED_TABLES)}/{len(EXPECTED_TABLES)} esperadas")
    if missing:
        print(f"FALTANDO     : {', '.join(sorted(missing))}")
        return 1
    print("selftest ok")
    return 0


if __name__ == "__main__":
    import sys

    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    sys.exit(_selftest())
