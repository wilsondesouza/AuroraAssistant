"""Scheduler persistente: claim atômico, recorrência, misfire, retry e recuperação.

Cada teste usa um banco temporário e chama `tick(now)` com relógio injetado —
nenhum teste dorme, nenhum depende de hora real.
"""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from refatored import scheduler, storage


def _local(ano, mes, dia, hora, minuto=0):
    """Datetime no fuso local configurado (o que o usuário enxerga)."""
    return datetime(ano, mes, dia, hora, minuto, tzinfo=storage.LOCAL_TZ)


class SchedulerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()
        scheduler._handlers.clear()
        scheduler._last_maintenance = 0.0

    def tearDown(self):
        scheduler._handlers.clear()
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    # helpers ----------------------------------------------------------
    def _job(self, job_id):
        return scheduler.get_job(job_id)

    def _add_in(self, seconds, **kwargs):
        """Agenda um job relativo ao 'agora' e devolve o id."""
        agora = scheduler._now_utc() + timedelta(seconds=seconds)
        kwargs.setdefault("kind", "teste")
        return scheduler.add_job(run_at=agora, **kwargs)

    def _tick_em(self, segundos):
        return scheduler.tick(now=scheduler._now_utc() + timedelta(seconds=segundos))


# ============================================================ CRUD
class JobCrudTests(SchedulerTestCase):
    def test_add_job_grava_em_utc(self):
        quando = _local(2026, 12, 1, 8, 30)
        job_id = scheduler.add_job(kind="notify", run_at=quando, label="remédio")
        job = self._job(job_id)
        self.assertEqual(job["run_at_utc"], "2026-12-01T11:30:00Z")
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["attempts"], 0)

    def test_add_job_aceita_iso(self):
        job_id = scheduler.add_job(kind="notify", run_at="2026-12-01T11:30:00Z")
        self.assertEqual(self._job(job_id)["run_at_utc"], "2026-12-01T11:30:00Z")

    def test_payload_roundtrip_com_acentos(self):
        job_id = scheduler.add_job(
            kind="notify",
            run_at=_local(2026, 12, 1, 8, 0),
            payload={"text": "Tomar o remédio da pressão"},
        )
        self.assertIn("pressão", self._job(job_id)["payload_json"])

    def test_kind_obrigatorio(self):
        with self.assertRaises(ValueError):
            scheduler.add_job(kind="  ", run_at=_local(2026, 12, 1, 8, 0))

    def test_misfire_invalido_e_rejeitado(self):
        with self.assertRaises(ValueError):
            scheduler.add_job(kind="x", run_at=_local(2026, 12, 1, 8, 0), misfire="talvez")

    def test_cancelar_job_pendente(self):
        job_id = self._add_in(600)
        self.assertTrue(scheduler.cancel_job(job_id))
        self.assertEqual(self._job(job_id)["status"], "cancelled")
        self.assertFalse(scheduler.cancel_job(job_id))  # já cancelado

    def test_snapshot_mostra_hora_local(self):
        scheduler.add_job(kind="notify", run_at=_local(2026, 12, 1, 8, 30), label="Consulta")
        item = scheduler.snapshot()[0]
        self.assertEqual(item["at"], "01/12 08:30")
        self.assertEqual(item["label"], "Consulta")

    def test_snooze_adia_e_devolve_horario(self):
        job_id = self._add_in(-10)  # já vencido
        novo = scheduler.snooze_job(job_id, 15)
        self.assertIsNotNone(novo)
        self.assertEqual(self._job(job_id)["status"], "pending")
        self.assertEqual(self._job(job_id)["attempts"], 0)
        self.assertEqual(scheduler.tick(), 0)  # deixou de estar vencido

    def test_snooze_de_job_inexistente(self):
        self.assertIsNone(scheduler.snooze_job(9999, 10))


# ============================================================ RECORRÊNCIA
class RecurrenceTests(SchedulerTestCase):
    def test_daily_mantem_o_horario_local(self):
        base = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)  # 08:00 local
        proximo = scheduler.next_occurrence("daily", base)
        self.assertEqual(storage.to_local(proximo).strftime("%d/%m %H:%M"), "28/11 08:00")

    def test_weekly_escolhe_o_proximo_dia_permitido(self):
        # 27/11/2026 é sexta (5). "weekly:1" (segunda) deve cair em 30/11.
        sexta = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
        proximo = scheduler.next_occurrence("weekly:1", sexta)
        self.assertEqual(proximo.date().isoformat(), "2026-11-30")
        self.assertEqual(proximo.isoweekday(), 1)

    def test_weekly_mesmo_dia_da_semana_salta_para_a_semana_seguinte(self):
        sexta = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
        proximo = scheduler.next_occurrence("weekly:5", sexta)
        self.assertEqual(proximo.date().isoformat(), "2026-12-04")

    def test_interval_soma_segundos(self):
        base = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
        self.assertEqual(
            scheduler.next_occurrence("interval:3600", base),
            base + timedelta(hours=1),
        )

    def test_recorrencia_invalida_nao_repete(self):
        base = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)
        with self.assertLogs("refatored.scheduler", level="WARNING"):
            self.assertIsNone(scheduler.next_occurrence("cada lua cheia", base))

    def test_weekly_com_dia_fora_da_faixa_e_rejeitado(self):
        with self.assertLogs("refatored.scheduler", level="WARNING"):
            self.assertIsNone(scheduler.parse_recurrence("weekly:0,9"))

    def test_intervalo_muito_curto_e_elevado(self):
        with self.assertLogs("refatored.scheduler", level="WARNING"):
            self.assertEqual(scheduler.parse_recurrence("interval:1")["seconds"], 30)


# ============================================================ EXECUÇÃO
class TickTests(SchedulerTestCase):
    def test_job_vencido_executa_uma_vez_e_vira_done(self):
        handler = Mock(return_value=None)
        scheduler.register_handler("teste", handler)
        job_id = self._add_in(-1)

        self.assertEqual(scheduler.tick(), 1)
        handler.assert_called_once()
        self.assertEqual(self._job(job_id)["status"], "done")
        self.assertEqual(scheduler.tick(), 0)  # não roda de novo

    def test_job_futuro_nao_executa(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        self._add_in(600)
        self.assertEqual(scheduler.tick(), 0)
        handler.assert_not_called()

    def test_contexto_do_handler_tem_payload_e_hora_local(self):
        capturado = {}
        scheduler.register_handler("teste", lambda ctx: capturado.update(ctx))
        scheduler.add_job(
            kind="teste",
            run_at=_local(2026, 11, 27, 8, 0),
            label="tomar remédio",
            payload={"text": "remédio"},
            ref_id=42,
        )
        scheduler.tick(now=_local(2026, 11, 27, 8, 0))
        self.assertEqual(capturado["payload"], {"text": "remédio"})
        self.assertEqual(capturado["label"], "tomar remédio")
        self.assertEqual(capturado["ref_id"], 42)
        self.assertEqual(capturado["run_at_local"].strftime("%H:%M"), "08:00")
        self.assertEqual(capturado["late_minutes"], 0.0)

    def test_claim_impede_execucao_dupla(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        self._add_in(-1)
        # Simula outro processo que pegou o job entre o SELECT e o UPDATE.
        with patch.object(scheduler, "_claim", return_value=False):
            self.assertEqual(scheduler.tick(), 0)
        handler.assert_not_called()

    def test_handler_que_devolve_false_vira_retry(self):
        scheduler.register_handler("teste", lambda ctx: False)
        job_id = self._add_in(-1)
        scheduler.tick()
        job = self._job(job_id)
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["attempts"], 1)
        self.assertIn("False", job["last_error"])

    def test_excecao_do_handler_vira_retry_com_backoff(self):
        def explode(_ctx):
            raise RuntimeError("HA fora do ar")

        scheduler.register_handler("teste", explode)
        job_id = self._add_in(-1)
        with self.assertLogs("refatored.scheduler", level="ERROR"):
            scheduler.tick()
        job = self._job(job_id)
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["attempts"], 1)
        self.assertIn("HA fora do ar", job["last_error"])

    def test_falha_definitiva_apos_max_attempts(self):
        scheduler.register_handler("teste", Mock(side_effect=RuntimeError("sempre falha")))
        job_id = self._add_in(-1, max_attempts=2)
        for _ in range(2):
            with storage.transaction() as conn:  # força o vencimento de novo
                conn.execute("UPDATE jobs SET run_at_utc=? WHERE id=?",
                             (storage.utc_now_iso(), job_id))
            with self.assertLogs("refatored.scheduler", level="ERROR"):
                scheduler.tick()
        self.assertEqual(self._job(job_id)["status"], "failed")

    def test_kind_sem_handler_falha_sem_derrubar_o_tick(self):
        bom = Mock()
        scheduler.register_handler("teste", bom)
        self._add_in(-1, kind="inexistente", max_attempts=1)
        self._add_in(-1)
        with self.assertLogs("refatored.scheduler", level="ERROR"):
            self.assertEqual(scheduler.tick(), 2)
        bom.assert_called_once()

    def test_payload_corrompido_nao_quebra(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        job_id = self._add_in(-1)
        with storage.transaction() as conn:
            conn.execute("UPDATE jobs SET payload_json='{{{' WHERE id=?", (job_id,))
        with self.assertLogs("refatored.scheduler", level="WARNING"):
            scheduler.tick()
        self.assertEqual(handler.call_args[0][0]["payload"], {})

    def test_recorrencia_sobrevive_a_execucao(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        job_id = self._add_in(-1, recurrence="daily")
        scheduler.tick()
        job = self._job(job_id)
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["attempts"], 0)
        self.assertIsNotNone(job["last_run_utc"])
        self.assertGreater(job["run_at_utc"], job["last_run_utc"])


# ============================================================ MISFIRE
class MisfireTests(SchedulerTestCase):
    def test_atraso_pequeno_executa_normalmente(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        self._add_in(-60)  # 1 min de atraso, dentro da tolerância (2 min)
        scheduler.tick()
        handler.assert_called_once()
        atraso = handler.call_args[0][0]["late_minutes"]
        self.assertLessEqual(atraso, scheduler.MISFIRE_GRACE_MINUTES)
        self.assertGreater(atraso, 0.5)

    def test_misfire_run_executa_atrasado_e_informa_o_atraso(self):
        capturado = {}
        scheduler.register_handler("teste", lambda ctx: capturado.update(ctx))
        job_id = scheduler.add_job(
            kind="teste",
            run_at=scheduler._now_utc() - timedelta(minutes=120),
            misfire="run",
        )
        scheduler.tick()
        self.assertGreater(capturado["late_minutes"], 100)
        self.assertEqual(self._job(job_id)["status"], "done")

    def test_misfire_skip_descarta_a_ocorrencia_mas_preserva_a_serie(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        job_id = scheduler.add_job(
            kind="teste",
            run_at=scheduler._now_utc() - timedelta(hours=8),
            recurrence="daily",
            misfire="skip",
        )
        with self.assertLogs("refatored.scheduler", level="WARNING"):
            scheduler.tick()

        handler.assert_not_called()
        job = self._job(job_id)
        self.assertEqual(job["status"], "pending")
        self.assertIsNotNone(job["run_at_utc"])

    def test_misfire_skip_sem_recorrencia_cancela(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        job_id = scheduler.add_job(
            kind="teste",
            run_at=scheduler._now_utc() - timedelta(hours=3),
            misfire="skip",
        )
        scheduler.tick()
        handler.assert_not_called()
        self.assertEqual(self._job(job_id)["status"], "cancelled")


# ============================================================ RECUPERAÇÃO E MANUTENÇÃO
class RecoveryTests(SchedulerTestCase):
    def test_job_preso_em_running_volta_para_a_fila(self):
        job_id = self._add_in(-1)
        scheduler._claim(job_id)  # simula crash depois do claim
        self.assertEqual(self._job(job_id)["status"], "running")

        self.assertEqual(scheduler.recover_stale_running(), 1)
        self.assertEqual(self._job(job_id)["status"], "pending")

    def test_reboot_com_job_vencido_executa_na_subida(self):
        handler = Mock()
        scheduler.register_handler("teste", handler)
        scheduler.add_job(
            kind="teste",
            run_at=scheduler._now_utc() - timedelta(minutes=1),
            payload={"text": "tomar remédio"},
        )
        with patch.object(scheduler, "start"), patch.object(
            scheduler, "recover_stale_running", return_value=0
        ):
            pass
        self.assertEqual(scheduler.tick(), 1)
        handler.assert_called_once()

    def test_prune_remove_historico_antigo(self):
        scheduler.register_handler("teste", Mock())
        self._add_in(-1)
        scheduler.tick()
        with storage.transaction() as conn:
            conn.execute("UPDATE jobs SET updated_at='2020-01-01T00:00:00Z' WHERE status='done'")
            conn.execute(
                "INSERT INTO notification_log (source, priority, channel, outcome, created_at)"
                " VALUES ('antigo','normal','voice','sent','2020-01-01T00:00:00Z')"
            )
        scheduler._prune_history()
        conn = storage.connect()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notification_log").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        finally:
            conn.close()

    def test_manutencao_sincroniza_modo_noturno(self):
        scheduler._last_maintenance = 0.0
        with patch("refatored.audio_manager.sync_night_mode_volume") as sync, patch.object(
            scheduler, "_prune_history"
        ):
            scheduler._maintenance()
        sync.assert_called_once()

    def test_manutencao_respeita_o_intervalo(self):
        scheduler._last_maintenance = 0.0
        with patch("refatored.audio_manager.sync_night_mode_volume") as sync, patch.object(
            scheduler, "_prune_history"
        ):
            scheduler._maintenance()
            scheduler._maintenance()
        self.assertEqual(sync.call_count, 1)


# ============================================================ LIFECYCLE
class LifecycleTests(SchedulerTestCase):
    def test_start_e_stop_sem_banco_quebrado(self):
        with patch.object(scheduler, "tick") as tick, patch.object(
            scheduler, "_maintenance"
        ), patch.object(scheduler, "TICK_SECONDS", 0.05):
            self.assertTrue(scheduler.start())
            self.assertTrue(scheduler.is_running())
            import time as _time

            _time.sleep(0.12)
            scheduler.stop(timeout=2)
        self.assertFalse(scheduler.is_running())
        self.assertGreaterEqual(tick.call_count, 1)

    def test_start_falha_se_banco_indisponivel(self):
        with patch.object(storage, "ensure_schema", return_value=False):
            self.assertFalse(scheduler.start())

    def test_handler_notify_embutido_chama_o_notifier(self):
        job_id = scheduler.add_job(
            kind="notify",
            run_at=scheduler._now_utc() - timedelta(seconds=5),
            label="aviso",
            payload={"text": "A máquina terminou.", "priority": "normal"},
        )
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        notify.assert_called_once()
        self.assertEqual(notify.call_args[0][0], "A máquina terminou.")
        self.assertEqual(self._job(job_id)["status"], "done")

    def test_handler_notify_sem_texto_falha_sem_retry_infinito(self):
        job_id = scheduler.add_job(
            kind="notify",
            run_at=scheduler._now_utc() - timedelta(seconds=5),
            payload={},
            max_attempts=1,
        )
        with self.assertLogs("refatored.scheduler", level="WARNING") as logs:
            scheduler.tick()
        self.assertEqual(self._job(job_id)["status"], "failed")
        texto = "\n".join(logs.output)
        self.assertIn("sem texto", texto)
        self.assertIn("FALHOU definitivamente", texto)


# ============================================================ CLI
class CliTests(SchedulerTestCase):
    def test_parse_when_aceita_unidades(self):
        for entrada in ("30", "45s", "10m", "2h"):
            alvo = scheduler._parse_when(entrada)
            self.assertGreater(alvo, scheduler._now_utc() - timedelta(seconds=1))

    def test_parse_when_vazio_levanta(self):
        with self.assertRaises(ValueError):
            scheduler._parse_when("")

    def test_cli_add_list_cancel(self):
        self.assertEqual(scheduler._cli(["--add", "teste de CLI", "--in", "10m"]), 0)
        jobs = scheduler.snapshot()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(scheduler._cli(["--cancel", str(jobs[0]["id"])]), 0)
        self.assertEqual(scheduler.snapshot(), [])


if __name__ == "__main__":
    unittest.main()


# ============================================================ F4.5: ÂNCORA
class RecorrenciaAncoradaTests(SchedulerTestCase):
    """`next_occurrence_anchored`: a hora original manda, não o instante da execução."""

    def test_diaria_confirmada_atrasada_volta_para_a_hora_original(self):
        ancora = _local(2026, 11, 27, 13, 0).astimezone(timezone.utc)
        agora = _local(2026, 11, 27, 14, 5)
        proximo = scheduler.next_occurrence_anchored("daily", ancora, now=agora)
        self.assertEqual(storage.to_local(proximo), _local(2026, 11, 28, 13, 0))

    def test_pula_ocorrencias_perdidas_sem_rajada(self):
        ancora = _local(2026, 11, 20, 13, 0).astimezone(timezone.utc)
        agora = _local(2026, 11, 27, 14, 5)
        proximo = scheduler.next_occurrence_anchored("daily", ancora, now=agora)
        self.assertEqual(storage.to_local(proximo), _local(2026, 11, 28, 13, 0))

    def test_sem_limite_o_proximo_e_o_dia_seguinte(self):
        ancora = _local(2026, 11, 27, 13, 0).astimezone(timezone.utc)
        proximo = scheduler.next_occurrence("daily", ancora)
        self.assertEqual(storage.to_local(proximo), _local(2026, 11, 28, 13, 0))

    def test_sem_recorrencia_devolve_none(self):
        self.assertIsNone(scheduler.next_occurrence_anchored(None, _local(2026, 11, 27, 13, 0)))

    def test_intervalo_curto_nao_entra_em_laco_infinito(self):
        # Grade de intervalo é contínua: a base volta a ser "agora", não a âncora antiga.
        ancora = _local(2026, 11, 1, 0, 0).astimezone(timezone.utc)
        agora = _local(2026, 11, 27, 14, 0)
        proximo = scheduler.next_occurrence_anchored("interval:60", ancora, now=agora)
        self.assertEqual(storage.to_local(proximo), _local(2026, 11, 27, 14, 1))

    def test_finish_success_usa_o_horario_agendado(self):
        job_id = scheduler.add_job(
            kind="demo",
            run_at=_local(2026, 11, 27, 13, 0),
            recurrence="daily",
            misfire="run",
        )
        job = scheduler.get_job(job_id)
        scheduler._finish_success(job, executed_at=_local(2026, 11, 27, 14, 5))

        reagendado = storage.to_local(scheduler.get_job(job_id)["run_at_utc"])
        self.assertEqual(reagendado, _local(2026, 11, 28, 13, 0))

    def test_tick_de_serie_atrasada_mantem_a_hora(self):
        job_id = scheduler.add_job(
            kind="demo", run_at=_local(2026, 11, 27, 13, 0), recurrence="daily", misfire="run"
        )
        scheduler.register_handler("demo", lambda job: None)
        scheduler.tick(now=_local(2026, 11, 27, 14, 5))

        reagendado = storage.to_local(scheduler.get_job(job_id)["run_at_utc"])
        self.assertEqual(reagendado, _local(2026, 11, 28, 13, 0))
