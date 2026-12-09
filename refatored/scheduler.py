"""
Motor de agendamento persistente da Aurora (jobs em SQLite, thread única).

Por que não `threading.Timer` (o que o projeto usava para timers):
  - vive na RAM: um reboot do Orange Pi no meio da madrugada perde o lembrete do
    remédio das oito;
  - não sobrevive a `systemctl restart`;
  - não tem registro de "o que ficou para trás".

Modelo adotado:
  - **uma thread** com `tick` de 1s (custo desprezível no H6) consultando a tabela
    `jobs`; nada de N threads dormindo;
  - **claim atômico** (`UPDATE ... WHERE status='pending'`) antes de executar, para
    que dois ticks — ou um restart no exato momento do disparo — nunca rodem o mesmo
    job duas vezes;
  - **recorrência** (`daily`, `weekly:1,3,5`, `interval:3600`) calculada em horário
    local e persistida de volta em UTC;
  - **política de atraso** (`misfire`): `run` executa o que venceu mesmo atrasado,
    `skip` descarta a ocorrência perdida mas **preserva a próxima**;
  - **retry** com backoff quando o handler falha, até `max_attempts`.

O módulo não conhece regra de negócio: quem diz o que fazer é o handler registrado
por `kind` (`notify`, `reminder`, `routine`, ...).
"""

import argparse
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from refatored import storage

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURAÇÃO (constantes de módulo, patcháveis em teste)
# ==========================================

TICK_SECONDS = max(0.2, float(os.getenv("SCHEDULER_TICK_SECONDS", "1.0")))
MISFIRE_GRACE_MINUTES = max(0, int(os.getenv("SCHEDULER_MISFIRE_GRACE_MINUTES", "2")))
RETRY_BASE_SECONDS = max(5, int(os.getenv("SCHEDULER_RETRY_BASE_SECONDS", "60")))
MAX_ATTEMPTS_DEFAULT = max(1, int(os.getenv("SCHEDULER_MAX_ATTEMPTS", "3")))
BATCH_LIMIT = max(1, int(os.getenv("SCHEDULER_BATCH_LIMIT", "20")))
MAINTENANCE_SECONDS = max(30, int(os.getenv("SCHEDULER_MAINTENANCE_SECONDS", "60")))
RETENTION_DAYS = max(1, int(os.getenv("SCHEDULER_RETENTION_DAYS", "30")))

JOB_STATUSES = ("pending", "running", "done", "cancelled", "failed", "snoozed")

_handler_lock = threading.RLock()
_handlers: Dict[str, Callable[[Dict[str, Any]], Any]] = {}

_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_last_maintenance = 0.0


# ==========================================
# HANDLERS
# ==========================================

def register_handler(kind: str, handler: Callable[[Dict[str, Any]], Any]) -> None:
    """Associa um `kind` de job a uma função `handler(contexto) -> bool|None`."""
    nome = (kind or "").strip().lower()
    if not nome:
        raise ValueError("kind vazio.")
    if not callable(handler):
        raise ValueError("handler não é chamável.")
    with _handler_lock:
        _handlers[nome] = handler
    logger.debug("Handler registrado para jobs do tipo '%s'.", nome)


def registered_kinds() -> List[str]:
    with _handler_lock:
        return sorted(_handlers)


def _handler_for(kind: str) -> Optional[Callable[[Dict[str, Any]], Any]]:
    with _handler_lock:
        handler = _handlers.get((kind or "").lower())
    if handler is not None:
        return handler
    # `notify` é o handler embutido: qualquer feature pode agendar um aviso simples
    # sem depender de importação circular na subida do processo.
    if (kind or "").lower() == "notify":
        return _handler_notify
    return None


def _handler_notify(contexto: Dict[str, Any]) -> bool:
    """Handler embutido: manda o texto do job pelo `notifier`."""
    from refatored.notifier import notify  # import tardio: evita ciclo na subida

    dados = contexto.get("payload") or {}
    texto = str(dados.get("text", contexto.get("label", "")) or "")
    if not texto:
        logger.warning("Job %s do tipo notify sem texto.", contexto.get("id"))
        return False
    desfecho = notify(
        texto,
        tts_text=dados.get("tts_text"),
        telegram_text=dados.get("telegram_text"),
        channel=dados.get("channel", "auto"),
        priority=dados.get("priority", "normal"),
        dedupe_key=dados.get("dedupe_key"),
        cooldown_minutes=int(dados.get("cooldown_minutes", 0) or 0),
        source=f"scheduler:{contexto.get('kind')}:{contexto.get('id')}",
    )
    return desfecho in ("sent", "partial", "suppressed_night", "suppressed_cooldown")


# ==========================================
# TEMPO E RECORRÊNCIA
# ==========================================

def _now_utc() -> datetime:
    return storage.parse_iso_utc(storage.utc_now_iso())


def _as_utc_iso(value: Any) -> str:
    """Aceita datetime (naive = local) ou string; devolve o padrão UTC do banco."""
    if isinstance(value, datetime):
        return storage.to_utc_iso(value)
    return storage.to_utc_iso(storage.parse_iso_utc(value).astimezone(storage.LOCAL_TZ))


def parse_recurrence(recurrence: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Interpreta a especificação de recorrência.

    Formatos: `daily` · `weekly:1,3,5` (1=segunda … 7=domingo) · `interval:3600` (s).
    Especificação inválida devolve None com aviso: um job que não repete é melhor do
    que um assistente que insiste na mesma rotina a cada segundo.
    """
    if not recurrence:
        return None
    texto = str(recurrence).strip().lower()

    if texto in ("daily", "diario", "diário", "todo dia", "diariamente"):
        return {"kind": "daily"}

    if texto.startswith("weekly"):
        _, _, dias = texto.partition(":")
        try:
            conjunto = sorted({int(d) for d in dias.replace(" ", "").split(",") if d})
        except ValueError:
            conjunto = []
        if not conjunto or any(not 1 <= d <= 7 for d in conjunto):
            logger.warning("Recorrência semanal inválida: %r", recurrence)
            return None
        return {"kind": "weekly", "weekdays": conjunto}

    if texto.startswith("interval"):
        _, _, segundos = texto.partition(":")
        try:
            valor = int(float(segundos))
        except (TypeError, ValueError):
            logger.warning("Recorrência por intervalo inválida: %r", recurrence)
            return None
        if valor < 30:
            logger.warning("Intervalo de recorrência muito curto (%ss); usando 30s.", valor)
            valor = 30
        return {"kind": "interval", "seconds": valor}

    logger.warning("Recorrência desconhecida: %r (o job rodará uma única vez).", recurrence)
    return None


def next_occurrence(recurrence: Optional[str], after: datetime) -> Optional[datetime]:
    """
    Próxima ocorrência estritamente posterior a `after`.

    O cálculo é feito em horário **local** (o mesmo horário do dia, todo dia) e
    devolvido em UTC, que é o que o banco guarda.
    """
    spec = parse_recurrence(recurrence)
    if spec is None:
        return None

    local = after.astimezone(storage.LOCAL_TZ)

    if spec["kind"] == "interval":
        return after + timedelta(seconds=spec["seconds"])

    if spec["kind"] == "daily":
        return (local + timedelta(days=1)).astimezone(timezone.utc)

    # weekly: procura o próximo dia da semana permitido (ISO 1..7)
    for salto in range(1, 8):
        candidato = local + timedelta(days=salto)
        if candidato.isoweekday() in spec["weekdays"]:
            return candidato.astimezone(timezone.utc)
    return None


MAX_CATCHUP = 400  # 400 saltos cobrem mais de um ano de série diária


def next_occurrence_anchored(
    recurrence: Optional[str],
    anchor: datetime,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """
    Próxima ocorrência **mantendo o horário da âncora**, já depois de `now`.

    `next_occurrence(rule, after)` só sabe "depois deste instante". Quando quem chama
    passa `agora`, um job diário das 13h que rodou 14h passa a rodar 14h para sempre —
    e num lembrete de remédio controlado isso é grave. Aqui a referência é o horário
    original; o `now` serve só para pular ocorrências perdidas (sem rajada de avisos).
    """
    spec = parse_recurrence(recurrence)
    if spec is None:
        return None

    limite = now or _now_utc()
    if limite.tzinfo is None:
        limite = limite.replace(tzinfo=timezone.utc)

    if spec["kind"] == "interval":
        # Intervalo curto com âncora antiga exigiria milhares de saltos; a grade do
        # intervalo é contínua, então "a partir de agora" é a resposta certa.
        return next_occurrence(recurrence, limite)

    proximo = next_occurrence(recurrence, anchor)
    if proximo is None:
        return None

    saltos = 0
    while proximo is not None and proximo <= limite and saltos < MAX_CATCHUP:
        proximo = next_occurrence(recurrence, proximo)
        saltos += 1
    return proximo


# ==========================================
# CRUD DE JOBS
# ==========================================

def add_job(
    *,
    kind: str,
    run_at: Any,
    label: str = "",
    payload: Optional[Dict[str, Any]] = None,
    recurrence: Optional[str] = None,
    ref_id: Optional[int] = None,
    misfire: str = "run",
    max_attempts: int = MAX_ATTEMPTS_DEFAULT,
) -> Optional[int]:
    """
    Cria um job e devolve o id (None se o banco estiver indisponível).

    `misfire='skip'` para execuções sensíveis a horário (rotinas), `'run'` para o
    que continua válido atrasado (lembretes, avisos).
    """
    if not (kind or "").strip():
        raise ValueError("kind obrigatório.")
    politica = (misfire or "run").lower().strip()
    if politica not in ("run", "skip"):
        raise ValueError("misfire deve ser 'run' ou 'skip'.")

    agora = storage.utc_now_iso()
    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO jobs (kind, ref_id, label, payload_json, run_at_utc,"
                " recurrence, status, attempts, max_attempts, misfire, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)",
                (
                    kind.strip().lower(),
                    ref_id,
                    (label or "").strip()[:200],
                    storage.json_dumps(payload or {}),
                    _as_utc_iso(run_at),
                    recurrence,
                    max(1, int(max_attempts)),
                    politica,
                    agora,
                    agora,
                ),
            )
            job_id = cursor.lastrowid
    except Exception as exc:
        logger.error("Falha ao criar job '%s': %s", kind, exc)
        return None

    logger.info(
        "Job #%s (%s) agendado para %s (%s).",
        job_id,
        kind,
        storage.to_local(_as_utc_iso(run_at)).strftime("%d/%m %H:%M"),
        recurrence or "uma vez",
    )
    return job_id


def cancel_job(job_id: int) -> bool:
    """Cancela um job pendente. Jobs já executados não são afetados."""
    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status='cancelled', updated_at=?"
                " WHERE id=? AND status IN ('pending','snoozed','running')",
                (storage.utc_now_iso(), int(job_id)),
            )
            cancelado = cursor.rowcount > 0
    except Exception as exc:
        logger.error("Falha ao cancelar o job %s: %s", job_id, exc)
        return False
    if cancelado:
        logger.info("Job #%s cancelado.", job_id)
    return cancelado


def snooze_job(job_id: int, minutes: int) -> Optional[str]:
    """
    Adia um job em N minutos e devolve o novo horário local por extenso.

    Usado pelo fluxo "me lembra em quinze minutos" dos lembretes (Fase 2): o job
    continua sendo o mesmo, só muda a hora.
    """
    minutos = max(1, int(minutes))
    novo = _now_utc() + timedelta(minutes=minutos)
    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET run_at_utc=?, status='pending', attempts=0, updated_at=?"
                " WHERE id=? AND status IN ('pending','running','snoozed')",
                (storage.to_utc_iso(novo), storage.utc_now_iso(), int(job_id)),
            )
            if cursor.rowcount == 0:
                return None
    except Exception as exc:
        logger.error("Falha ao adiar o job %s: %s", job_id, exc)
        return None
    return storage.to_local(storage.to_utc_iso(novo)).strftime("%H:%M")


def get_job(job_id: int) -> Optional[Dict[str, Any]]:
    conn = storage.connect()
    try:
        linha = conn.execute("SELECT * FROM jobs WHERE id=?", (int(job_id),)).fetchone()
        return dict(linha) if linha else None
    finally:
        conn.close()


def pending_jobs(limit: int = 50) -> List[Dict[str, Any]]:
    """Jobs ainda vivos, ordenados por hora (para `/status` e diagnóstico)."""
    conn = storage.connect()
    try:
        linhas = conn.execute(
            "SELECT id, kind, label, run_at_utc, recurrence, status FROM jobs"
            " WHERE status IN ('pending','snoozed') ORDER BY run_at_utc LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(linha) for linha in linhas]
    except Exception as exc:
        logger.debug("Falha ao listar jobs: %s", exc)
        return []
    finally:
        conn.close()


def snapshot() -> List[Dict[str, Any]]:
    """Versão pronta para exibição: horário já convertido para o fuso local."""
    resultado = []
    for job in pending_jobs():
        try:
            quando = storage.to_local(job["run_at_utc"]).strftime("%d/%m %H:%M")
        except ValueError:
            quando = "?"
        resultado.append(
            {
                "id": job["id"],
                "kind": job["kind"],
                "label": job["label"] or f"Job #{job['id']}",
                "at": quando,
                "recurrence": job["recurrence"],
            }
        )
    return resultado


# ==========================================
# EXECUÇÃO
# ==========================================

def _claim(job_id: int) -> bool:
    """
    Reserva o job para esta execução.

    O `WHERE status='pending'` é o coração da idempotência: se outro tick (ou outra
    instância do processo) já pegou o job, `rowcount` é 0 e ele não roda de novo.
    """
    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=?"
                " WHERE id=? AND status='pending'",
                (storage.utc_now_iso(), job_id),
            )
            return cursor.rowcount > 0
    except Exception as exc:
        logger.error("Falha ao reservar o job %s: %s", job_id, exc)
        return False


def _finish_success(job: Dict[str, Any], executed_at: datetime) -> None:
    # A base é o horário **agendado** do job, não o momento em que ele rodou: um job das
    # 13h que rodou 14h (Pi ocupado, relógio atrasado) continua sendo das 13h.
    base = executed_at
    try:
        agendado = job.get("run_at_utc")
        if agendado:
            base = datetime.fromisoformat(str(agendado).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        base = executed_at
    # `now=executed_at`: só ocorrências perdidas até este instante são puladas —
    # o limite é determinístico (nada de relógio real aqui).
    proximo = next_occurrence_anchored(job.get("recurrence"), base, now=executed_at)
    agora = storage.utc_now_iso()
    try:
        with storage.transaction() as conn:
            if proximo is not None:
                conn.execute(
                    "UPDATE jobs SET status='pending', run_at_utc=?, attempts=0,"
                    " last_run_utc=?, last_error=NULL, updated_at=? WHERE id=?",
                    (storage.to_utc_iso(proximo), storage.to_utc_iso(executed_at), agora, job["id"]),
                )
                logger.info(
                    "Job #%s reagendado para %s.",
                    job["id"],
                    storage.to_local(storage.to_utc_iso(proximo)).strftime("%d/%m %H:%M"),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status='done', last_run_utc=?, updated_at=? WHERE id=?",
                    (storage.to_utc_iso(executed_at), agora, job["id"]),
                )
    except Exception as exc:
        logger.error("Falha ao finalizar o job %s: %s", job["id"], exc)


def _finish_failure(job: Dict[str, Any], erro: str) -> None:
    tentativas = int(job.get("attempts", 0))
    maximo = int(job.get("max_attempts", MAX_ATTEMPTS_DEFAULT))
    agora = storage.utc_now_iso()

    if tentativas >= maximo:
        logger.error(
            "Job #%s (%s) FALHOU definitivamente após %d tentativa(s): %s",
            job["id"], job.get("kind"), tentativas, erro,
        )
        try:
            with storage.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET status='failed', last_error=?, updated_at=? WHERE id=?",
                    (erro[:500], agora, job["id"]),
                )
        except Exception as exc:
            logger.error("Falha ao marcar o job %s como falho: %s", job["id"], exc)
        return

    espera = RETRY_BASE_SECONDS * tentativas
    proximo = _now_utc() + timedelta(seconds=espera)
    logger.warning(
        "Job #%s falhou (%s); nova tentativa em %ds (tentativa %d/%d).",
        job["id"], erro, espera, tentativas, maximo,
    )
    try:
        with storage.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status='pending', run_at_utc=?, last_error=?, updated_at=?"
                " WHERE id=?",
                (storage.to_utc_iso(proximo), erro[:500], agora, job["id"]),
            )
    except Exception as exc:
        logger.error("Falha ao reagendar o job %s: %s", job["id"], exc)


def _skip_missed(job: Dict[str, Any], agora: datetime, atraso_min: float) -> None:
    """
    Descarta a ocorrência perdida **sem matar a série**.

    Uma rotina "bom dia" que venceu às 7h não deve rodar às 15h — mas também não pode
    desaparecer do dia seguinte.
    """
    proximo = next_occurrence(job.get("recurrence"), agora)
    logger.warning(
        "Job #%s (%s) perdido há %.0f min; ocorrência descartada (misfire=skip).",
        job["id"], job.get("kind"), atraso_min,
    )
    try:
        with storage.transaction() as conn:
            if proximo is not None:
                conn.execute(
                    "UPDATE jobs SET status='pending', run_at_utc=?, attempts=0, updated_at=?"
                    " WHERE id=?",
                    (storage.to_utc_iso(proximo), storage.utc_now_iso(), job["id"]),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status='cancelled', updated_at=? WHERE id=?",
                    (storage.utc_now_iso(), job["id"]),
                )
    except Exception as exc:
        logger.error("Falha ao descartar o job %s: %s", job["id"], exc)


def _execute(job: Dict[str, Any], agora: datetime) -> None:
    """Roda o handler de um job já reservado e decide o destino dele."""
    import json

    try:
        payload = json.loads(job.get("payload_json") or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except (TypeError, ValueError):
        logger.warning("Job #%s tem payload inválido; seguindo vazio.", job["id"])
        payload = {}

    atraso_min = (agora - storage.parse_iso_utc(job["run_at_utc"])).total_seconds() / 60.0

    if atraso_min > MISFIRE_GRACE_MINUTES and (job.get("misfire") or "run") == "skip":
        _skip_missed(job, agora, atraso_min)
        return

    handler = _handler_for(job.get("kind", ""))
    if handler is None:
        _finish_failure(job, f"nenhum handler registrado para '{job.get('kind')}'")
        return

    contexto = {
        "id": job["id"],
        "kind": job.get("kind"),
        "label": job.get("label") or "",
        "payload": payload,
        "ref_id": job.get("ref_id"),
        "run_at_utc": job.get("run_at_utc"),
        "run_at_local": storage.to_local(job["run_at_utc"]),
        "late_minutes": round(max(0.0, atraso_min), 1),
    }

    try:
        resultado = handler(contexto)
    except Exception as exc:
        logger.exception("Handler do job #%s levantou exceção.", job["id"])
        _finish_failure(job, f"{type(exc).__name__}: {exc}")
        return

    if resultado is False:
        _finish_failure(job, "handler devolveu False")
        return
    _finish_success(job, agora)


def tick(now: Optional[datetime] = None) -> int:
    """
    Executa os jobs vencidos. Devolve quantos foram processados.

    Recebe `now` para testes determinísticos; em produção usa o relógio do sistema.
    """
    agora = now.astimezone(timezone.utc) if now else _now_utc()
    if agora.tzinfo is None:
        agora = agora.replace(tzinfo=timezone.utc)
    limite_iso = storage.to_utc_iso(agora)

    conn = storage.connect()
    try:
        vencidos = conn.execute(
            "SELECT * FROM jobs WHERE status='pending' AND run_at_utc <= ?"
            " ORDER BY run_at_utc LIMIT ?",
            (limite_iso, BATCH_LIMIT),
        ).fetchall()
    except Exception as exc:
        logger.error("Falha ao consultar jobs vencidos: %s", exc)
        return 0
    finally:
        conn.close()

    processados = 0
    for linha in vencidos:
        job = dict(linha)
        if not _claim(job["id"]):
            continue  # outra instância/tick já pegou
        job["attempts"] = int(job.get("attempts", 0)) + 1
        _execute(job, agora)
        processados += 1
    return processados


# ==========================================
# MANUTENÇÃO E RECUPERAÇÃO
# ==========================================

def recover_stale_running() -> int:
    """
    Devolve à fila jobs presos em 'running' por um desligamento abrupto.

    Sem isso, um `poweroff` no exato instante do disparo deixaria o lembrete órfão
    para sempre (`status='running'` não é consultado de novo).
    """
    try:
        with storage.transaction() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status='pending', updated_at=? WHERE status='running'",
                (storage.utc_now_iso(),),
            )
            recuperados = cursor.rowcount
    except Exception as exc:
        logger.debug("Falha ao recuperar jobs presos: %s", exc)
        return 0
    if recuperados:
        logger.warning("%d job(s) presos em 'running' voltaram para a fila.", recuperados)
    return recuperados


def _maintenance(now: Optional[datetime] = None) -> None:
    """
    Tarefas periódicas baratas: Modo Noturno por horário e limpeza de histórico.

    O Modo Noturno precisa entrar e sair sozinho às 22h e às 7h, sem reiniciar o
    processo — é o `audio_manager` quem aplica, o scheduler só chama no compasso.
    """
    global _last_maintenance
    agora_mono = time.monotonic()
    if agora_mono - _last_maintenance < MAINTENANCE_SECONDS:
        return
    _last_maintenance = agora_mono

    try:
        from refatored import audio_manager

        audio_manager.sync_night_mode_volume()
    except Exception:
        logger.debug("Sincronização do Modo Noturno falhou (áudio indisponível?).", exc_info=True)

    _prune_history()


def _prune_history() -> None:
    """
    Apaga histórico antigo para poupar o cartão SD.

    `notification_log` (auditoria) e `outbox` já entregue envelhecem; jobs concluídos
    ficam por `RETENTION_DAYS` para eventual auditoria.
    """
    corte = storage.to_utc_iso(_now_utc() - timedelta(days=RETENTION_DAYS))
    try:
        with storage.transaction() as conn:
            removidos = conn.execute(
                "DELETE FROM notification_log WHERE created_at < ?", (corte,)
            ).rowcount
            removidos += conn.execute(
                "DELETE FROM outbox WHERE status='sent' AND created_at < ?", (corte,)
            ).rowcount
            removidos += conn.execute(
                "DELETE FROM jobs WHERE status IN ('done','cancelled') AND updated_at < ?",
                (corte,),
            ).rowcount
    except Exception as exc:
        logger.debug("Limpeza de histórico falhou: %s", exc)
        return
    if removidos:
        logger.info("Limpeza: %d registro(s) antigos removidos.", removidos)


# ==========================================
# CICLO DE VIDA
# ==========================================

def _ensure_feature_handlers() -> None:
    """
    Importa os módulos donos de `kind` para registrar os handlers deles.

    Sem isso, `python -m refatored.scheduler --tick` (ou um boot que esqueça o
    `reminders.start()`) trataria um lembrete como "nenhum handler registrado" e o
    marcaria como falho. Import tardio de propósito: não há ciclo na subida.
    """
    for modulo in ("reminders",):
        try:
            __import__(f"refatored.{modulo}")
        except Exception:
            logger.debug("Módulo 'refatored.%s' indisponível para handlers.", modulo, exc_info=True)


def _loop() -> None:
    logger.info("Scheduler iniciado (tick de %.1fs).", TICK_SECONDS)
    while not _stop_event.is_set():
        try:
            tick()
        except Exception:
            logger.exception("Erro no tick do scheduler.")
        try:
            _maintenance()
        except Exception:
            logger.exception("Erro na manutenção do scheduler.")
        _stop_event.wait(TICK_SECONDS)
    logger.info("Scheduler encerrado.")


def start() -> bool:
    """Sobe o motor em thread daemon, recuperando jobs órfãos. Idempotente."""
    global _thread
    if not storage.ensure_schema():
        logger.error("Scheduler não iniciou: banco de estado indisponível.")
        return False
    _ensure_feature_handlers()
    recover_stale_running()

    with _handler_lock:
        if _thread is not None and _thread.is_alive():
            return True
        _stop_event.clear()
        _thread = threading.Thread(target=_loop, name="aurora-scheduler", daemon=True)
        _thread.start()

    pendentes = pending_jobs()
    if pendentes:
        proximo = pendentes[0]
        logger.info(
            "%d job(s) agendados; próximo: #%s (%s) às %s.",
            len(pendentes),
            proximo["id"],
            proximo["label"] or proximo["kind"],
            storage.to_local(proximo["run_at_utc"]).strftime("%d/%m %H:%M"),
        )
    return True


def stop(timeout: float = 5.0) -> None:
    """Encerra a thread do scheduler."""
    global _thread
    _stop_event.set()
    thread = _thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning("Scheduler não encerrou em %.0fs; seguindo o shutdown.", timeout)
    _thread = None


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()


def describe() -> Dict[str, Any]:
    return {
        "running": is_running(),
        "tick_seconds": TICK_SECONDS,
        "misfire_grace_minutes": MISFIRE_GRACE_MINUTES,
        "pending": len(pending_jobs()),
        "handlers": registered_kinds(),
    }


# ==========================================
# CLI (validação manual no Orange Pi)
# ==========================================

def _parse_when(texto: str) -> datetime:
    """Aceita '30' (segundos), '45s', '10m', '2h' ou ISO-8601."""
    bruto = (texto or "").strip().lower()
    if not bruto:
        raise ValueError("informe quando (ex.: 90, 10m, 2h)")
    unidade = bruto[-1]
    if unidade in ("s", "m", "h"):
        valor = float(bruto[:-1])
        segundos = valor * {"s": 1, "m": 60, "h": 3600}[unidade]
        return _now_utc() + timedelta(seconds=segundos)
    if bruto.isdigit():
        return _now_utc() + timedelta(seconds=int(bruto))
    return storage.parse_iso_utc(bruto)


def _cli(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scheduler", description="Jobs persistentes da Aurora"
    )
    parser.add_argument("--list", action="store_true", help="lista jobs pendentes")
    parser.add_argument("--add", metavar="TEXTO", help="agenda um aviso com este texto")
    parser.add_argument("--in", dest="quando", default="60", help="quando: 30, 10m, 2h, ISO")
    parser.add_argument("--repeat", metavar="REGRA", help="daily | weekly:1,3 | interval:3600")
    parser.add_argument("--cancel", type=int, metavar="ID", help="cancela um job")
    parser.add_argument("--tick", action="store_true", help="executa um tick e sai")
    args = parser.parse_args(argv)

    # A CLI roda fora do app: sem isto, um banco novo responde "no such table: jobs" e o
    # usuário vê um erro no log seguido de "job None agendado".
    if not storage.ensure_schema():
        print("Banco de estado indisponível: não consegui criar/abrir o schema.")
        return 1

    if args.add:
        job_id = add_job(
            kind="notify",
            run_at=_parse_when(args.quando),
            label=args.add[:80],
            payload={"text": args.add},
            recurrence=args.repeat,
        )
        if not job_id:
            print("Não consegui agendar o job (veja o log).")
            return 1
        print(
            f"job {job_id} agendado para "
            f"{storage.to_local(storage.to_utc_iso(_parse_when(args.quando)))}"
        )
        return 0

    if args.cancel:
        print("cancelado" if cancel_job(args.cancel) else "job não encontrado/ já executado")
        return 0

    if args.tick:
        _ensure_feature_handlers()
        print(f"executados: {tick()}")
        return 0

    jobs = snapshot()
    if not jobs:
        print("nenhum job pendente")
        return 0
    for job in jobs:
        repeticao = f" [{job['recurrence']}]" if job["recurrence"] else ""
        print(f"#{job['id']:<4} {job['at']}  {job['kind']:<10} {job['label']}{repeticao}")
    return 0


if __name__ == "__main__":
    from refatored.config import setup_logging

    setup_logging(level=logging.INFO)
    raise SystemExit(_cli())
