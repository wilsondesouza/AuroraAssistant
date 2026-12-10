"""Lembretes persistentes: parser pt-BR, banco, handlers do scheduler, voz e Telegram.

Banco temporário real por teste. Rede, Telegram, notifier e microfone sempre mockados:
nenhum teste pode falar, enviar mensagem ou abrir o microfone da máquina de CI.
"""

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import notifier, reminders, scheduler, storage
from refatored.command_result import SpokenError


def agora_fixo(dia=27, hora=9, minuto=0):
    """Sexta-feira, 27/11/2026, 09:00 no fuso local."""
    return datetime(2026, 11, dia, hora, minuto, tzinfo=storage.LOCAL_TZ)


class RemindersTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()
        reminders.ensure_reminders()
        # Isolamento: nada de memória da casa, microfone ou thread de escuta.
        self._patches = [
            patch.object(reminders, "_memory_hint", return_value=None),
            patch.object(reminders, "VOICE_FOLLOWUP", False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    def _criar(self, titulo="dar o remédio", minutos=5, **kwargs):
        return reminders.create(titulo, storage.now_local() + timedelta(minutes=minutos), **kwargs)


# ============================================================ HORA
class ClockParsingTests(unittest.TestCase):
    def test_hora_em_digito(self):
        self.assertEqual(reminders._parse_clock("às 8 de dar o remédio"), (8, 0))
        self.assertEqual(reminders._parse_clock("às 18 de ligar"), (18, 0))

    def test_hora_vinte_nao_vira_dois(self):
        # Regressão: "às 20" era lido como 2h porque [01]?\d casava primeiro.
        self.assertEqual(reminders._parse_clock("às 20 de tomar o remédio"), (20, 0))
        self.assertEqual(reminders._parse_clock("às 23 de dormir"), (23, 0))

    def test_hora_com_minutos(self):
        self.assertEqual(reminders._parse_clock("às 15:30 da reunião"), (15, 30))
        self.assertEqual(reminders._parse_clock("às 15h30 da reunião"), (15, 30))
        self.assertEqual(reminders._parse_clock("reunião às 08:05"), (8, 5))

    def test_hora_com_unidade_h(self):
        self.assertEqual(reminders._parse_clock("consulta 15h"), (15, 0))
        self.assertEqual(reminders._parse_clock("às 15 horas da consulta"), (15, 0))

    def test_hora_por_extenso_com_periodo(self):
        self.assertEqual(reminders._parse_clock("às oito da noite"), (20, 0))
        self.assertEqual(reminders._parse_clock("às três da tarde"), (15, 0))
        self.assertEqual(reminders._parse_clock("às sete da manhã"), (7, 0))
        self.assertEqual(reminders._parse_clock("às duas da madrugada"), (2, 0))

    def test_hora_por_extenso_com_meia(self):
        self.assertEqual(reminders._parse_clock("às duas e meia da tarde"), (14, 30))
        self.assertEqual(reminders._parse_clock("às nove e quinze"), (9, 15))

    def test_meio_dia_e_meia_noite(self):
        self.assertEqual(reminders._parse_clock("ao meio-dia de almoçar"), (12, 0))
        self.assertEqual(reminders._parse_clock("à meia-noite de dormir"), (0, 0))

    def test_frase_sem_hora_nao_tem_horario(self):
        self.assertIsNone(reminders._parse_clock("me lembra de comprar pão"))
        self.assertIsNone(reminders._parse_clock(""))

    def test_numero_sem_marcador_nao_e_hora(self):
        # "2 caixas de leite" não pode virar duas da manhã.
        self.assertIsNone(reminders._parse_clock("me lembra amanhã de comprar 2 caixas de leite"))

    def test_artigo_as_nao_e_hora(self):
        # Regressão: "as crianças" era consumido como horário e sumia do título.
        self.assertIsNone(reminders._parse_clock("de buscar as crianças"))
        self.assertEqual(reminders._parse_clock("às 3 da tarde de buscar as crianças"), (15, 0))

    def test_daqui_a_dias_nao_e_hora(self):
        self.assertIsNone(reminders._parse_clock("daqui a 3 dias de trocar a água"))


# ============================================================ DATA
class DateParsingTests(unittest.TestCase):
    def setUp(self):
        self.agora = agora_fixo()

    def test_hoje(self):
        resultado = reminders.parse_when("hoje às 18", agora=self.agora)
        self.assertEqual(resultado["when"].date(), self.agora.date())
        self.assertEqual(resultado["when"].hour, 18)

    def test_amanha(self):
        resultado = reminders.parse_when("amanhã às 15", agora=self.agora)
        self.assertEqual(resultado["when"].date(), self.agora.date() + timedelta(days=1))

    def test_depois_de_amanha(self):
        resultado = reminders.parse_when("depois de amanhã ao meio-dia", agora=self.agora)
        self.assertEqual(resultado["when"].date(), self.agora.date() + timedelta(days=2))

    def test_dia_da_semana_proximo(self):
        # 27/11/2026 é sexta; "segunda" é 30/11.
        resultado = reminders.parse_when("segunda às 10", agora=self.agora)
        self.assertEqual(resultado["when"].date(), self.agora.date() + timedelta(days=3))
        self.assertEqual(resultado["when"].isoweekday(), 1)

    def test_dia_da_semana_hoje_com_hora_passada_vai_para_a_semana_seguinte(self):
        sexta_cedo = agora_fixo(hora=9)
        resultado = reminders.parse_when("sexta às 8", agora=sexta_cedo)
        self.assertEqual(resultado["when"].date(), sexta_cedo.date() + timedelta(days=7))

    def test_dia_do_mes_ja_passado_rola_para_o_mes_seguinte(self):
        resultado = reminders.parse_when("dia 5 ao meio-dia", agora=self.agora)
        self.assertEqual(resultado["when"].month, 12)
        self.assertEqual(resultado["when"].day, 5)

    def test_daqui_a_dias(self):
        resultado = reminders.parse_when("daqui a 3 dias às 10", agora=self.agora)
        self.assertEqual(resultado["when"].date(), self.agora.date() + timedelta(days=3))

    def test_sem_data_e_hora_passada_rola_para_amanha(self):
        noite = agora_fixo(hora=21)
        resultado = reminders.parse_when("às 8", agora=noite)
        self.assertEqual(resultado["when"].date(), noite.date() + timedelta(days=1))
        self.assertTrue(resultado["implicit"])

    def test_hoje_com_hora_passada_e_erro_falado(self):
        resultado = reminders.parse_when("hoje às 8", agora=self.agora)
        self.assertIsInstance(resultado, SpokenError)
        self.assertTrue(str(resultado).endswith("?"))
        self.assertIn("já passou", str(resultado))

    def test_dia_invalido_nao_vira_data(self):
        # "dia 45" não existe: a data é ignorada e sobra a hora implícita de hoje.
        resultado = reminders.parse_when("dia 45 às 10", agora=self.agora)
        self.assertTrue(resultado["implicit"])

    def test_fuso_local_e_preservado(self):
        resultado = reminders.parse_when("amanhã às 15", agora=self.agora)
        self.assertEqual(resultado["when"].tzinfo, storage.LOCAL_TZ)


# ============================================================ RECORRÊNCIA
class RecurrenceTests(unittest.TestCase):
    def setUp(self):
        self.agora = agora_fixo()

    def test_todo_dia(self):
        for frase in ("todo dia às 8", "todos os dias às 8", "diariamente às 8", "toda manhã às 8"):
            self.assertEqual(reminders._parse_recurrence(frase), "daily", frase)

    def test_dia_da_semana(self):
        self.assertEqual(reminders._parse_recurrence("toda segunda às 9"), "weekly:1")
        self.assertEqual(reminders._parse_recurrence("todas as sextas às 18"), "weekly:5")

    def test_intervalo_de_dias(self):
        self.assertEqual(reminders._parse_recurrence("de segunda a sexta às 7"), "weekly:1,2,3,4,5")
        self.assertEqual(reminders._parse_recurrence("de sábado a domingo às 9"), "weekly:6,7")

    def test_intervalo_que_atravessa_a_semana(self):
        self.assertEqual(reminders._parse_recurrence("de sexta a segunda às 9"), "weekly:5,6,7,1")

    def test_sem_recorrencia(self):
        self.assertIsNone(reminders._parse_recurrence("amanhã às 15"))

    def test_recorrente_com_hora_ja_passada_comeca_amanha(self):
        noite = agora_fixo(hora=22)
        resultado = reminders.parse_when("todo dia às 8", agora=noite)
        self.assertEqual(resultado["recurrence"], "daily")
        self.assertEqual(resultado["when"].date(), noite.date() + timedelta(days=1))

    def test_recorrente_semanal_escolhe_o_proximo_dia_certo(self):
        # sexta 27/11 + "toda quarta" → 02/12
        resultado = reminders.parse_when("toda quarta às 9", agora=self.agora)
        self.assertEqual(resultado["when"].isoweekday(), 3)
        self.assertGreater(resultado["when"], self.agora)


# ============================================================ TÍTULO
class TitleTests(unittest.TestCase):
    def setUp(self):
        self.agora = agora_fixo()

    def _pedido(self, frase):
        return reminders.parse_reminder_request(frase, agora=self.agora)

    def test_titulo_capitalizado_eh_normalizado(self):
        self.assertEqual(
            self._pedido("me lembra amanhã às 15 horas da consulta do dentista")["title"],
            "consulta do dentista",
        )

    def test_titulo_com_verbo(self):
        self.assertEqual(
            self._pedido("me lembra todo dia às 8 horas de dar o remédio")["title"],
            "dar o remédio",
        )

    def test_titulo_preserva_artigos_internos(self):
        self.assertEqual(
            self._pedido("me lembra segunda às 10 da manhã de pagar a conta de luz")["title"],
            "pagar a conta de luz",
        )

    def test_titulo_sem_conector_que(self):
        self.assertEqual(
            self._pedido("me lembra amanhã às 15 que é aniversário da Ana")["title"],
            "é aniversário da Ana",
        )

    def test_titulo_vazio_pede_explicacao(self):
        resultado = self._pedido("me lembra amanhã às 15")
        self.assertIsInstance(resultado, SpokenError)

    def test_titulo_e_truncado(self):
        frase = "me lembra amanhã às 15 de " + ("comprar pão " * 40)
        titulo = self._pedido(frase)["title"]
        self.assertLessEqual(len(titulo), reminders.MAX_TITLE_CHARS)


# ============================================================ FRONTEIRA COM TIMER E MEMÓRIA
class ParseBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.agora = agora_fixo()

    def test_duracao_relativa_pertence_ao_timer(self):
        for frase in (
            "me lembra em 15 minutos de tirar o bolo",
            "me lembra daqui a meia hora de tirar o bolo",
            "me lembra em 2 horas de tirar o bolo",
        ):
            self.assertIsNone(reminders.parse_reminder_request(frase, agora=self.agora), frase)

    def test_lembrar_fato_sem_hora_pertence_a_memoria(self):
        self.assertIsNone(
            reminders.parse_reminder_request("me lembra que o gás fica no armário", agora=self.agora)
        )

    def test_frase_sem_verbo_de_lembrete_nao_e_lembrete(self):
        self.assertIsNone(
            reminders.parse_reminder_request("amanhã às 15 eu tenho dentista", agora=self.agora)
        )

    def test_telegram_pode_omitir_o_verbo(self):
        pedido = reminders.parse_reminder_request(
            "amanhã às 15 dentista", agora=self.agora, require_trigger=False
        )
        self.assertEqual(pedido["title"], "dentista")

    def test_hora_implicita_so_para_daqui_a_dias(self):
        pedido = reminders.parse_reminder_request(
            "me lembra daqui a 3 dias de trocar a água", agora=self.agora
        )
        self.assertTrue(pedido["implicit_clock"])
        self.assertEqual(pedido["when"].hour, reminders.DEFAULT_CLOCK_HOUR)

    def test_sem_hora_e_sem_dias_nao_inventa_horario(self):
        self.assertIsNone(
            reminders.parse_reminder_request("me lembra amanhã de levar o bolo", agora=self.agora)
        )


# ============================================================ BANCO
class StorageTests(RemindersTestCase):
    def test_create_grava_lembrete_e_job(self):
        reminder_id = self._criar()
        self.assertIsNotNone(reminder_id)
        lembrete = reminders.get(reminder_id)
        self.assertEqual(lembrete["status"], "pending")
        self.assertEqual(lembrete["title"], "dar o remédio")
        self.assertTrue(lembrete["trigger_at_utc"].endswith("Z"))
        jobs = scheduler.snapshot()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["kind"], "reminder")

    def test_create_persiste_recorrencia(self):
        reminder_id = reminders.create(
            "dar o remédio", storage.now_local() + timedelta(minutes=1), recurrence="daily"
        )
        self.assertEqual(reminders.get(reminder_id)["recurrence_rule"], "daily")
        self.assertEqual(scheduler.snapshot()[0]["recurrence"], "daily")

    def test_create_respeita_limite_de_ativos(self):
        with patch.object(reminders, "MAX_ACTIVE", 2):
            self.assertIsNotNone(self._criar("um"))
            self.assertIsNotNone(self._criar("dois"))
            self.assertIsNone(self._criar("três"))
        self.assertEqual(reminders.count_active(), 2)

    def test_create_sem_scheduler_devolve_id_e_avisa(self):
        with patch("refatored.scheduler.add_job", return_value=None):
            with self.assertLogs("refatored.reminders", level="ERROR"):
                reminder_id = reminders.create("sem job", storage.now_local())
        self.assertIsNotNone(reminder_id)
        self.assertIsNone(reminders.get(reminder_id)["job_id"])

    def test_create_trunca_titulo_curto_demais(self):
        self.assertIsNone(reminders.create("a", storage.now_local()))

    def test_active_ordena_por_horario(self):
        tarde = reminders.create("depois", storage.now_local() + timedelta(hours=5))
        cedo = reminders.create("antes", storage.now_local() + timedelta(minutes=5))
        self.assertEqual([l["id"] for l in reminders.active()], [cedo, tarde])

    def test_count_ignora_resolvidos(self):
        primeiro = self._criar("um")
        self._criar("dois")
        reminders.confirm(primeiro)
        self.assertEqual(reminders.count_active(), 1)

    def test_get_inexistente(self):
        self.assertIsNone(reminders.get(9999))

    def test_by_title_encontra_por_palavra(self):
        reminder_id = self._criar("dar o remédio da pressão")
        self.assertEqual(reminders.by_title("remédio")["id"], reminder_id)
        self.assertIsNone(reminders.by_title("dentista"))

    def test_confirm_marca_done_e_cancela_o_job(self):
        reminder_id = self._criar()
        fala = reminders.confirm(reminder_id)
        self.assertIn("resolvido", fala)
        self.assertEqual(reminders.get(reminder_id)["status"], "done")
        self.assertEqual(scheduler.snapshot(), [])

    def test_confirmar_limpa_o_reaviso_pendente(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        self.assertIn("reminder_retry", [job["kind"] for job in scheduler.snapshot()])
        reminders.confirm(reminder_id)
        self.assertEqual(scheduler.snapshot(), [])

    def test_adiar_limpa_o_reaviso_antigo(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        reminders.snooze(reminder_id, 20)
        kinds = [job["kind"] for job in scheduler.snapshot()]
        self.assertEqual(kinds, ["reminder"])

    def test_cancelar_limpa_o_reaviso(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        reminders.cancel(reminder_id)
        self.assertEqual(scheduler.snapshot(), [])

    def test_confirm_de_serie_mantem_a_serie(self):
        reminder_id = reminders.create(
            "remédio", storage.now_local() - timedelta(seconds=1), recurrence="daily"
        )
        reminders.confirm(reminder_id)
        lembrete = reminders.get(reminder_id)
        self.assertEqual(lembrete["status"], "pending")
        self.assertGreater(storage.parse_iso_utc(lembrete["trigger_at_utc"]), storage.now_local())
        self.assertEqual(len(scheduler.snapshot()), 1)

    def test_cancel(self):
        reminder_id = self._criar()
        self.assertIn("cancelei", reminders.cancel(reminder_id))
        self.assertEqual(reminders.get(reminder_id)["status"], "cancelled")
        self.assertEqual(reminders.count_active(), 0)

    def test_cancel_de_inexistente(self):
        self.assertIsNone(reminders.cancel(4242))

    def test_snooze_cria_novo_job_no_futuro(self):
        reminder_id = self._criar(minutos=1)
        fala = reminders.snooze(reminder_id, 15)
        self.assertIn("te lembro", fala)
        lembrete = reminders.get(reminder_id)
        self.assertEqual(lembrete["status"], "snoozed")
        disparo = storage.parse_iso_utc(lembrete["trigger_at_utc"])
        self.assertGreater(disparo, storage.now_local() + timedelta(minutes=10))
        self.assertEqual(len(scheduler.snapshot()), 1)

    def test_snooze_respeita_limite_maximo(self):
        reminder_id = self._criar()
        reminders.snooze(reminder_id, 10_000)
        lembrete = reminders.get(reminder_id)
        limite = storage.now_local() + timedelta(minutes=reminders.MAX_SNOOZE_MINUTES + 1)
        self.assertLessEqual(storage.parse_iso_utc(lembrete["trigger_at_utc"]), limite)

    def test_snooze_de_lembrete_resolvido_nao_ressuscita(self):
        reminder_id = self._criar()
        reminders.confirm(reminder_id)
        self.assertIn("não está ativo", reminders.snooze(reminder_id, 10))
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_horario_utc_no_banco_e_local_na_fala(self):
        quando = storage.now_local().replace(microsecond=0) + timedelta(hours=2)
        reminder_id = reminders.create("remédio", quando)
        lembrete = reminders.get(reminder_id)
        self.assertTrue(lembrete["trigger_at_utc"].endswith("Z"))
        self.assertEqual(storage.to_local(lembrete["trigger_at_utc"]), quando)


# ============================================================ HANDLERS
class DueHandlerTests(RemindersTestCase):
    def _disparar(self, reminder_id):
        return scheduler.tick()

    def test_mensagem_do_telegram_nao_promete_botoes(self):
        reminder_id = self._criar("dar o remédio", minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        texto_tg = notify.call_args.kwargs["telegram_text"]
        self.assertIn("dar o remédio", texto_tg)
        self.assertNotIn("Toque", texto_tg)

    def test_disparo_pede_confirmacao(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            self.assertEqual(self._disparar(reminder_id), 1)
        fala = notify.call_args.args[0]
        self.assertIn("tá na hora de dar o remédio", fala)
        self.assertTrue(fala.endswith("?"))
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")
        kinds = [job["kind"] for job in scheduler.snapshot()]
        self.assertIn("reminder_retry", kinds)

    def test_titulo_sem_verbo_usa_modelo_neutro(self):
        self._criar("consulta do dentista", minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        self.assertIn("Oi, lembrete: consulta do dentista.", notify.call_args.args[0])

    def test_disparo_inclui_nota_da_memoria(self):
        reminders.create("dar o remédio", storage.now_local() - timedelta(seconds=1))
        reminder_id = reminders.active()[0]["id"]
        with storage.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET payload_json=? WHERE ref_id=?",
                (storage.json_dumps({"reminder_id": reminder_id, "note_hint": "fica na caixa azul"}), reminder_id),
            )
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        self.assertIn("caixa azul", notify.call_args.args[0])

    def test_sem_confirmacao_fecha_o_avulso(self):
        reminder_id = reminders.create(
            "ligar pro pai",
            storage.now_local() - timedelta(seconds=1),
            requires_confirmation=False,
        )
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        self.assertEqual(reminders.get(reminder_id)["status"], "done")
        self.assertEqual(scheduler.snapshot(), [])

    def test_serie_sem_confirmacao_continua(self):
        reminder_id = reminders.create(
            "remédio",
            storage.now_local() - timedelta(seconds=1),
            recurrence="daily",
            requires_confirmation=False,
        )
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        lembrete = reminders.get(reminder_id)
        self.assertEqual(lembrete["status"], "pending")
        self.assertGreater(storage.parse_iso_utc(lembrete["trigger_at_utc"]), storage.now_local())

    def test_atraso_grande_nao_avisa(self):
        reminder_id = reminders.create(
            "remédio",
            storage.now_local() - timedelta(minutes=reminders.MAX_LATE_MINUTES + 30),
        )
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        notify.assert_not_called()
        self.assertEqual(reminders.get(reminder_id)["status"], "missed")

    def test_lembrete_cancelado_nao_fala(self):
        reminder_id = self._criar(minutos=-1)
        reminders.cancel(reminder_id)
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        notify.assert_not_called()

    def test_job_apontando_para_lembrete_inexistente_nao_quebra(self):
        contexto = {"id": 99, "kind": "reminder", "payload": {"reminder_id": 12345}, "late_minutes": 0}
        self.assertTrue(reminders._handler_reminder(contexto))

    def test_adiado_nao_e_antecipado_pela_serie(self):
        reminder_id = reminders.create(
            "remédio", storage.now_local() - timedelta(seconds=1), recurrence="daily"
        )
        reminders.snooze(reminder_id, 30)
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick()
        notify.assert_not_called()


class RetryHandlerTests(RemindersTestCase):
    def _awaiting(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        return reminder_id

    def test_reaviso_fala_e_agenda_o_proximo(self):
        reminder_id = self._awaiting()
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick(now=datetime.now(storage.LOCAL_TZ) + timedelta(minutes=11))
        self.assertIn("voltando no lembrete", notify.call_args.args[0])
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")
        kinds = [job["kind"] for job in scheduler.snapshot()]
        self.assertEqual(kinds.count("reminder_retry"), 1)

    def test_confirmado_antes_do_reaviso_nao_fala(self):
        reminder_id = self._awaiting()
        reminders.confirm(reminder_id)
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            scheduler.tick(now=datetime.now(storage.LOCAL_TZ) + timedelta(minutes=11))
        notify.assert_not_called()

    def test_fim_da_fila_escala_para_o_telegram(self):
        reminder_id = self._awaiting()
        with patch("refatored.telegram_bot.TELEGRAM_ENABLED", True), patch(
            "refatored.telegram_bot.ALLOWED_CHAT_IDS", frozenset({"42"})
        ), patch("refatored.telegram_bot.send_message", return_value=True) as send:
            reminders._escalate(reminders.get(reminder_id))
        send.assert_called_once()
        markup = send.call_args.kwargs["reply_markup"]
        botoes = markup["inline_keyboard"][0]
        self.assertEqual(
            [b["callback_data"] for b in botoes],
            [f"rem:done:{reminder_id}", f"rem:snooze:{reminder_id}"],
        )
        self.assertEqual(reminders.get(reminder_id)["status"], "missed")

    def test_cadeia_completa_termina_em_escalada(self):
        # Intervalos zerados para não dormir no teste: o encadeamento é o mesmo.
        reminder_id = self._criar(minutos=-1)
        with patch.object(reminders, "RETRY_INTERVALS", (0, 0)), patch(
            "refatored.notifier.notify", return_value="sent"
        ) as notify, patch("refatored.telegram_bot.TELEGRAM_ENABLED", True), patch(
            "refatored.telegram_bot.ALLOWED_CHAT_IDS", frozenset({"42"})
        ), patch("refatored.telegram_bot.send_message", return_value=True) as send:
            for _ in range(4):
                scheduler.tick()
        # Disparo + dois reavisos na voz, e a escalada sai só pelo Telegram.
        self.assertEqual(notify.call_count, 3)
        send.assert_called_once()
        self.assertEqual(reminders.get(reminder_id)["status"], "missed")
        self.assertEqual(scheduler.snapshot(), [])

    def test_escalada_sem_telegram_fala_como_critico(self):
        reminder_id = self._awaiting()
        with patch("refatored.telegram_bot.TELEGRAM_ENABLED", False), patch(
            "refatored.notifier.notify", return_value="sent"
        ) as notify:
            reminders._escalate(reminders.get(reminder_id))
        self.assertEqual(notify.call_args.kwargs["priority"], "critical")
        self.assertEqual(notify.call_args.kwargs["channel"], "voice")

    def test_escalada_respeita_flag_de_telegram(self):
        reminder_id = reminders.create(
            "remédio",
            storage.now_local() - timedelta(seconds=1),
            notify_telegram_on_miss=False,
        )
        with patch("refatored.notifier.notify", return_value="sent"), patch(
            "refatored.telegram_bot.TELEGRAM_ENABLED", True
        ), patch("refatored.telegram_bot.ALLOWED_CHAT_IDS", frozenset({"42"})), patch(
            "refatored.telegram_bot.send_message"
        ) as send:
            reminders._escalate(reminders.get(reminder_id))
        send.assert_not_called()


# ============================================================ VOZ
class DispatchTests(RemindersTestCase):
    """O primeiro disparo leva botões — antes eles só apareciam na escalada."""

    def test_disparo_leva_botoes_de_concluir_e_adiar(self):
        from unittest.mock import patch as _patch

        reminder_id = self._criar("tomar creatina", minutos=1)
        with _patch.object(notifier, "notify", return_value="sent") as envio:
            reminders._handler_reminder({"id": 1, "payload": {"reminder_id": reminder_id}})

        markup = envio.call_args.kwargs.get("telegram_markup")
        self.assertIsNotNone(markup)
        dados = [botao["callback_data"] for linha in markup["inline_keyboard"] for botao in linha]
        self.assertIn(f"rem:done:{reminder_id}", dados)
        self.assertIn(f"rem:snooze:{reminder_id}", dados)
        self.assertIn("Já fiz", envio.call_args.kwargs["telegram_text"])

    def test_texto_do_disparo_nao_promete_botao_que_nao_existe(self):
        reminder_id = self._criar("tomar creatina", minutos=1)
        lembrete = reminders.get(reminder_id)
        texto = reminders._telegram_due_text(lembrete, {})
        self.assertIn("✅ Já fiz", texto)


class ReplyFromTelegramTests(RemindersTestCase):
    """Texto livre no Telegram conclui/adia o lembrete pendente."""

    def _em_espera(self):
        reminder_id = self._criar("tomar creatina", minutos=1)
        with patch.object(notifier, "notify", return_value="sent"):
            reminders._handler_reminder({"id": 1, "payload": {"reminder_id": reminder_id}})
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")
        return reminder_id

    def test_ja_tomei_conclui(self):
        reminder_id = self._em_espera()
        resposta = reminders.confirm_from_text("123", "já tomei")
        self.assertIn("resolvido", resposta)
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_ainda_nao_reagenda(self):
        reminder_id = self._em_espera()
        resposta = reminders.confirm_from_text("123", "ainda não")
        self.assertIn("lembrar", resposta)
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")

    def test_quinze_minutos_adia(self):
        reminder_id = self._em_espera()
        resposta = reminders.confirm_from_text("123", "me lembra em 15 minutos")
        self.assertTrue(resposta)
        self.assertEqual(reminders.get(reminder_id)["status"], "snoozed")

    def test_sem_lembrete_esperando_nao_responde(self):
        self.assertIsNone(reminders.confirm_from_text("123", "já tomei"))

    def test_conversa_normal_nao_mexe_no_banco(self):
        reminder_id = self._em_espera()
        self.assertIsNone(reminders.confirm_from_text("123", "o que tem pra hoje?"))
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")

    def test_passo_registrado_no_roteador(self):
        from refatored import telegram_router

        with telegram_router._lock_init():
            telegram_router._steps.clear()
        try:
            reminders.register_telegram_commands()
            self.assertIn("lembrete-confirmacao", telegram_router.steps())
        finally:
            with telegram_router._lock_init():
                telegram_router._steps.clear()


class PersonReminderTests(RemindersTestCase):
    """F4.3 — lembrete por pessoa, com o destinatário vindo do config/family.json."""

    def setUp(self):
        super().setUp()
        from refatored import family_messages

        self._family = family_messages
        self._family_file_original = family_messages.FAMILY_FILE
        caminho = Path(self._tmp.name) / "family.json"
        caminho.write_text(
            json.dumps(
                {
                    "members": {
                        "junior": {
                            "name": "Junior",
                            "article": "o",
                            "aliases": ["junior", "júnior"],
                            "telegram_chat_id": "555",
                            "person_entity": "person.junior",
                        },
                        "maria": {
                            "name": "Maria",
                            "article": "a",
                            "aliases": ["maria"],
                            "telegram_chat_id": "",
                            "person_entity": "person.maria",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        family_messages.FAMILY_FILE = caminho
        with family_messages._cache_lock:
            family_messages._cache.update({"stamp": None, "path": None, "members": {}})

    def tearDown(self):
        with self._family._cache_lock:
            self._family._cache.update({"stamp": None, "path": None, "members": {}})
        self._family.FAMILY_FILE = self._family_file_original
        super().tearDown()

    def _criar_para(self, frase):
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            fala = reminders.parse_reminders_local(frase)
        return fala, reminders.active()

    def test_frase_de_criacao_guarda_o_destinatario(self):
        fala, ativos = self._criar_para(
            "cria um lembrete para o Junior tomar creatina todos os dias às 17h"
        )
        self.assertIn("Vou lembrar o Junior de tomar creatina", fala)
        self.assertIn("Telegram do Junior", fala)
        lembrete = ativos[0]
        self.assertEqual(lembrete["assignee_slug"], "junior")
        self.assertEqual(lembrete["assignee_name"], "Junior")
        self.assertEqual(lembrete["assignee_article"], "o")
        self.assertEqual(lembrete["assignee_chat_id"], "555")
        self.assertEqual(lembrete["recurrence_rule"], "daily")

    def test_assunto_nao_perde_o_verbo(self):
        # O nome capturado podia engolir a palavra seguinte: "tomar creatina" virava
        # "creatina". O que sai da frase são só as palavras do morador.
        _fala, ativos = self._criar_para("cria um lembrete para o Junior tomar creatina às 17h")
        self.assertEqual(ativos[0]["title"], "tomar creatina")

    def test_moradora_sem_telegram_avisa_em_casa(self):
        fala, ativos = self._criar_para("cria um lembrete pra Maria ligar pro dentista hoje às 17h")
        self.assertIn("Vou lembrar a Maria de ligar pro dentista", fala)
        self.assertIn("não tem Telegram cadastrado", fala)
        self.assertIsNone(ativos[0]["assignee_chat_id"])
        self.assertEqual(ativos[0]["title"], "ligar pro dentista")

    def test_lembrete_da_casa_nao_vira_de_ninguem(self):
        _fala, ativos = self._criar_para("cria um lembrete para tomar remédio às 20h")
        self.assertIsNone(ativos[0]["assignee_name"])
        self.assertEqual(ativos[0]["title"], "tomar remédio")

    def test_nome_desconhecido_nao_rouba_a_frase(self):
        # "Ciclano" não está no cadastro: o lembrete segue sendo da casa.
        _fala, ativos = self._criar_para("cria um lembrete para o Ciclano tomar creatina às 17h")
        self.assertIsNone(ativos[0]["assignee_name"])

    def test_disparo_vai_para_o_chat_do_dono(self):
        _fala, ativos = self._criar_para("cria um lembrete para o Junior tomar creatina às 17h")
        reminder_id = ativos[0]["id"]
        with patch.object(notifier, "notify", return_value="sent") as envio:
            reminders._handler_reminder({"id": 7, "payload": {"reminder_id": reminder_id}})
        self.assertEqual(envio.call_args.kwargs.get("telegram_chats"), ["555"])
        self.assertIn("Oi, Junior.", envio.call_args.args[0])
        self.assertIn("Lembrete do Junior", envio.call_args.kwargs["telegram_text"])

    def test_disparo_da_casa_nao_limita_destinos(self):
        reminder_id = self._criar("tomar água", minutos=1)
        with patch.object(notifier, "notify", return_value="sent") as envio:
            reminders._handler_reminder({"id": 8, "payload": {"reminder_id": reminder_id}})
        self.assertIsNone(envio.call_args.kwargs.get("telegram_chats"))

    def test_outro_chat_nao_conclui_pelo_texto(self):
        _fala, ativos = self._criar_para("cria um lembrete para o Junior tomar creatina às 17h")
        reminder_id = ativos[0]["id"]
        with patch.object(notifier, "notify", return_value="sent"):
            reminders._handler_reminder({"id": 7, "payload": {"reminder_id": reminder_id}})
        self.assertIsNone(reminders.confirm_from_text("999", "já tomei"))
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")
        self.assertIn("resolvido", reminders.confirm_from_text("555", "já tomei"))
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_outro_chat_nao_usa_o_botao(self):
        _fala, ativos = self._criar_para("cria um lembrete para o Junior tomar creatina às 17h")
        reminder_id = ativos[0]["id"]
        resposta = reminders.handle_callback("999", f"rem:done:{reminder_id}", {})
        self.assertIn("quem conclui é o chat", resposta)
        self.assertEqual(reminders.get(reminder_id)["status"], "pending")
        self.assertIn("resolvido", reminders.handle_callback("555", f"rem:done:{reminder_id}", {}))

    def test_lista_mostra_de_quem_e(self):
        self._criar_para("cria um lembrete para o Junior tomar creatina às 17h")
        self.assertIn("tomar creatina do Junior", reminders.speak_list())
        self.assertIn("tomar creatina do Junior", reminders.format_for_telegram())


class VoiceCommandTests(RemindersTestCase):
    def test_criar_por_voz(self):
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            fala = reminders.parse_reminders_local(
                "me lembra amanhã às 15 horas da consulta do dentista"
            )
        self.assertIn("Combinado", fala)
        self.assertIn("amanhã às três da tarde", fala)
        self.assertEqual(reminders.count_active(), 1)
        self.assertEqual(reminders.active()[0]["title"], "consulta do dentista")

    def test_criar_recorrente_por_voz_avisa_a_repeticao(self):
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            fala = reminders.parse_reminders_local("me lembra todo dia às 8 de dar o remédio")
        self.assertIn("todo dia nesse mesmo horário", fala)
        self.assertEqual(reminders.active()[0]["recurrence_rule"], "daily")

    def test_criar_com_dia_semana_por_voz(self):
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            fala = reminders.parse_reminders_local("me lembra de segunda a sexta às 7 de acordar o João")
        self.assertIn("nos mesmos dias da semana", fala)
        self.assertEqual(reminders.active()[0]["recurrence_rule"], "weekly:1,2,3,4,5")

    def test_horario_passado_responde_pergunta(self):
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            fala = reminders.parse_reminders_local("me lembra hoje às 8 de dar o remédio")
        self.assertIsInstance(fala, SpokenError)
        self.assertEqual(reminders.count_active(), 0)

    def test_listar_lembretes(self):
        self._criar("dar o remédio", minutos=30)
        fala = reminders.parse_reminders_local("quais são os meus lembretes?")
        self.assertIn("dar o remédio", fala)
        self.assertEqual(fala.count("?"), 0)

    def test_listar_sem_lembretes(self):
        self.assertIn("nenhum lembrete ativo", reminders.parse_reminders_local("meus lembretes"))

    def test_listar_o_que_tem_pra_hoje(self):
        # Relógio fixo: com o relógio real, "agora + 60 min" cai no dia seguinte quando o
        # teste roda perto da meia-noite, e o teste acusava falta de lembrete para hoje.
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            self._criar("remédio da manhã", minutos=60)
            fala = reminders.parse_reminders_local("o que eu tenho pra hoje?")
        self.assertIn("remédio da manhã", fala)

    def test_cancelar_por_ordinal(self):
        self._criar("primeiro", minutos=30)
        self._criar("segundo", minutos=60)
        fala = reminders.parse_reminders_local("cancela o segundo lembrete")
        self.assertIn("cancelei", fala)
        ativos = [x["title"] for x in reminders.active()]
        self.assertEqual(ativos, ["primeiro"])

    def test_cancelar_por_posicao_invalida(self):
        self._criar("único", minutos=30)
        fala = reminders.parse_reminders_local("cancela o lembrete 9")
        self.assertIsInstance(fala, SpokenError)
        self.assertIn("posição", fala)

    def test_cancelar_lembrete_ja_concluido_explica(self):
        # O usuário cria, recebe o aviso, confirma e depois tenta apagar: antes a Aurora
        # dizia "não achei nenhum lembrete", como se ele nunca tivesse existido.
        reminder_id = self._criar("tomar creatina", minutos=1)
        reminders._set_status(reminder_id, "done")
        fala = reminders.parse_reminders_local("apaga o lembrete de tomar creatina")
        self.assertIn("já foi concluído", fala)
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_cancelar_nao_casa_pela_palavra_generica(self):
        # "tomar creatina" contra "tomar água": casar por uma palavra só cancelava o
        # lembrete errado — pior do que não achar.
        agua = self._criar("tomar água", minutos=30)
        self._criar("tomar creatina", minutos=60)
        fala = reminders.parse_reminders_local("apaga o lembrete de tomar creatina")
        self.assertIn("cancelei", fala)
        self.assertEqual(reminders.get(agua)["status"], "pending")

    def test_cancelar_por_assunto(self):
        reminder_id = self._criar("dar o remédio da pressão")
        fala = reminders.parse_reminders_local("cancela o lembrete do remédio")
        self.assertIn("cancelei", fala)
        self.assertEqual(reminders.get(reminder_id)["status"], "cancelled")

    def test_cancelar_assunto_desconhecido(self):
        self._criar("dar o remédio")
        fala = reminders.parse_reminders_local("cancela o lembrete do dentista")
        self.assertIn("Não achei", fala)
        self.assertEqual(reminders.count_active(), 1)

    def test_cancelar_todos(self):
        self._criar("um")
        self._criar("dois")
        fala = reminders.parse_reminders_local("cancela todos os lembretes")
        self.assertIn("2 lembretes", fala)
        self.assertEqual(reminders.count_active(), 0)

    def test_falha_de_banco_vira_erro_falado(self):
        with patch.object(reminders, "create", return_value=None), patch.object(
            reminders.storage, "now_local", return_value=agora_fixo()
        ):
            fala = reminders.parse_reminders_local("me lembra amanhã às 15 da consulta")
        self.assertIsInstance(fala, SpokenError)

    def test_frase_de_outro_dominio_nao_e_lembrete(self):
        self.assertIsNone(reminders.parse_reminders_local("coloca leite na lista"))
        self.assertIsNone(reminders.parse_reminders_local(""))
        self.assertIsNone(reminders.parse_reminders_local("que horas são?"))


class ConfirmationReplyTests(RemindersTestCase):
    def _aguardando(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")
        return reminder_id

    def test_ja_dei_confirma(self):
        reminder_id = self._aguardando()
        self.assertIn("resolvido", reminders.parse_reminders_local("já dei"))
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_sim_confirma(self):
        reminder_id = self._aguardando()
        reminders.parse_reminders_local("sim")
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_ainda_nao_mantem_e_reagenda(self):
        reminder_id = self._aguardando()
        fala = reminders.parse_reminders_local("ainda não")
        self.assertIn("voltar a te lembrar", fala)
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")
        self.assertIn("reminder_retry", [job["kind"] for job in scheduler.snapshot()])

    def test_adiar_por_voz(self):
        reminder_id = self._aguardando()
        fala = reminders.parse_reminders_local("me lembra em 10 minutos")
        self.assertIn("te lembro", fala)
        self.assertEqual(reminders.get(reminder_id)["status"], "snoozed")

    def test_adiar_por_voz_com_hora(self):
        reminder_id = self._aguardando()
        reminders.parse_reminders_local("adia meia hora")
        lembrete = reminders.get(reminder_id)
        self.assertEqual(lembrete["status"], "snoozed")
        alvo = storage.parse_iso_utc(lembrete["trigger_at_utc"])
        self.assertGreater(alvo, storage.now_local() + timedelta(minutes=25))

    def test_sim_sem_lembrete_pendente_nao_faz_nada(self):
        reminder_id = self._criar(minutos=30)
        self.assertIsNone(reminders.parse_reminders_local("sim"))
        self.assertEqual(reminders.get(reminder_id)["status"], "pending")

    def test_confirmacao_fora_da_janela_e_ignorada(self):
        reminder_id = self._aguardando()
        antigo = storage.to_utc_iso(storage.now_local() - timedelta(minutes=reminders.AWAIT_WINDOW_MINUTES + 5))
        with storage.transaction() as conn:
            conn.execute("UPDATE reminders SET updated_at=? WHERE id=?", (antigo, reminder_id))
        self.assertIsNone(reminders.parse_reminders_local("já dei"))
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")

    def test_frase_longa_nao_e_tratada_como_confirmacao(self):
        reminder_id = self._aguardando()
        self.assertIsNone(
            reminders.parse_reminders_local("sim mas antes disso eu queria saber do clima de amanhã")
        )
        self.assertEqual(reminders.get(reminder_id)["status"], "awaiting")


# ============================================================ FALA
class SpeechTests(unittest.TestCase):
    def test_hora_por_extenso(self):
        self.assertEqual(reminders._hora_extenso(8, 0), "oito da manhã")
        self.assertEqual(reminders._hora_extenso(15, 30), "três e meia da tarde")
        self.assertEqual(reminders._hora_extenso(22, 15), "dez e quinze da noite")
        self.assertEqual(reminders._hora_extenso(12, 0), "meio-dia")
        self.assertEqual(reminders._hora_extenso(0, 0), "meia-noite")

    def test_quando_por_extenso(self):
        agora = agora_fixo()
        self.assertEqual(reminders._quando_extenso(agora.replace(hour=15, minute=0), agora), "hoje às três da tarde")
        self.assertEqual(
            reminders._quando_extenso(agora + timedelta(days=1), agora), "amanhã às nove da manhã"
        )
        self.assertEqual(
            reminders._quando_extenso(agora + timedelta(days=2), agora), "depois de amanhã às nove da manhã"
        )
        self.assertIn("na segunda-feira", reminders._quando_extenso(agora + timedelta(days=3), agora))
        self.assertIn("de dezembro", reminders._quando_extenso(agora + timedelta(days=10), agora))

    def test_meio_dia_usa_preposicao_certa(self):
        agora = agora_fixo()
        self.assertEqual(reminders._quando_extenso(agora.replace(hour=12, minute=0), agora), "hoje ao meio-dia")
        self.assertEqual(
            reminders._quando_extenso((agora + timedelta(days=1)).replace(hour=0, minute=0), agora),
            "amanhã à meia-noite",
        )


class SpeakListTests(RemindersTestCase):
    def test_lista_vazia(self):
        self.assertIn("nenhum lembrete ativo", reminders.speak_list())

    def test_um_lembrete(self):
        self._criar("dar o remédio", minutos=60)
        fala = reminders.speak_list()
        self.assertIn("um lembrete", fala)
        self.assertIn("dar o remédio", fala)

    def test_varios_lembretes(self):
        self._criar("remédio", minutos=60)
        self._criar("consulta", minutos=120)
        fala = reminders.speak_list()
        self.assertIn("dois lembretes", fala)
        self.assertIn("remédio", fala)
        self.assertIn("consulta", fala)

    def test_resume_quando_passa_do_limite(self):
        for indice in range(reminders.MAX_SPOKEN + 2):
            self._criar(f"tarefa {indice}", minutos=60 + indice)
        fala = reminders.speak_list()
        self.assertIn("E tem mais", fala)

    def test_telegram_lista_com_ids(self):
        reminder_id = self._criar("dar o remédio")
        texto = reminders.format_for_telegram()
        self.assertIn(f"#{reminder_id}", texto)
        self.assertIn("/lembrete feito", texto)

    def test_confirmacao_falada_inclui_hora_e_repeticao(self):
        pedido = {
            "title": "dar o remédio",
            "when": agora_fixo(hora=15),
            "recurrence": "daily",
            "implicit_clock": False,
        }
        fala = reminders.speak_confirmation(pedido, agora_fixo())
        self.assertIn("hoje às três da tarde", fala)
        self.assertIn("todo dia", fala)
        self.assertNotIn("*", fala)
        self.assertNotIn("15", fala)  # números por extenso


# ============================================================ TELEGRAM
class TelegramTests(RemindersTestCase):
    def test_criar_pelo_comando(self):
        with patch.object(reminders.storage, "now_local", return_value=agora_fixo()):
            resposta = reminders._cmd_lembrete("42", "amanhã às 15 dentista", {})
        self.assertIn("Lembrete criado", resposta)
        # Criado pelo chat 42 → privado do chat 42 (não aparece na voz da casa).
        self.assertEqual(reminders.active(owner="42")[0]["title"], "dentista")
        self.assertEqual(reminders.active(), [])

    def test_listar_pelo_comando(self):
        self._criar("dar o remédio")
        self.assertIn("Lembretes", reminders._cmd_lembrete("42", "", {}))

    def test_feito_por_id(self):
        reminder_id = self._criar()
        self.assertIn("resolvido", reminders._cmd_lembrete("42", f"feito {reminder_id}", {}))
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_feito_por_assunto(self):
        reminder_id = self._criar("dar o remédio")
        reminders._cmd_lembrete("42", "feito remédio", {})
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_adiar_por_id_com_minutos(self):
        reminder_id = self._criar()
        resposta = reminders._cmd_lembrete("42", f"adiar {reminder_id} 5", {})
        self.assertIn("te lembro", resposta)
        self.assertEqual(reminders.get(reminder_id)["status"], "snoozed")

    def test_apagar_por_id(self):
        reminder_id = self._criar()
        reminders._cmd_lembrete("42", f"apagar {reminder_id}", {})
        self.assertEqual(reminders.get(reminder_id)["status"], "cancelled")

    def test_alvo_inexistente(self):
        self.assertIn("Não achei", reminders._cmd_lembrete("42", "feito 999", {}))

    def test_comando_sem_horario_explica_o_formato(self):
        self.assertIn("Não entendi o horário", reminders._cmd_lembrete("42", "comprar pão", {}))

    def test_callback_done(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        self.assertIn("resolvido", reminders.handle_callback("42", f"rem:done:{reminder_id}", {}))
        self.assertEqual(reminders.get(reminder_id)["status"], "done")

    def test_callback_snooze(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"):
            scheduler.tick()
        reminders.handle_callback("42", f"rem:snooze:{reminder_id}:30", {})
        self.assertEqual(reminders.get(reminder_id)["status"], "snoozed")

    def test_callback_de_outro_prefixo_e_ignorado(self):
        self.assertIsNone(reminders.handle_callback("42", "pro:luz:1", {}))
        self.assertIsNone(reminders.handle_callback("42", "rem:done", {}))
        self.assertIsNone(reminders.handle_callback("42", "rem:done:abc", {}))

    def test_prefixo_registrado_no_telegram(self):
        from refatored import telegram_bot

        reminders.register_telegram_commands()
        self.assertIs(telegram_bot._handler_for_action("rem:done:7"), reminders.handle_callback)
        self.assertIsNone(telegram_bot._handler_for_action("outro:x:1"))


# ============================================================ CICLO DE VIDA
class LifecycleTests(RemindersTestCase):
    def test_start_registra_handlers_do_scheduler(self):
        reminders.start()
        self.assertIn("reminder", scheduler.registered_kinds())
        self.assertIn("reminder_retry", scheduler.registered_kinds())

    def test_start_avisa_sem_banco(self):
        with patch.object(reminders.storage, "ensure_schema", return_value=False):
            self.assertFalse(reminders.start())

    def test_escuta_de_confirmacao_nao_abre_sem_microfone(self):
        with patch.object(reminders, "VOICE_FOLLOWUP", True), patch(
            "refatored.speech_input.speech_input"
        ) as entrada:
            entrada._initialized = False
            reminders._open_voice_followup(1)
            reminders._listen_thread.join(timeout=2) if reminders._listen_thread else None
            entrada.escutar_comando.assert_not_called()

    def test_escuta_de_confirmacao_respeita_desligamento(self):
        with patch("refatored.speech_output.play_confirmation") as bip:
            reminders._open_voice_followup(1)  # VOICE_FOLLOWUP=False no setUp
        bip.assert_not_called()

    def test_lembrete_com_confirmacao_reabre_escuta(self):
        reminder_id = self._criar(minutos=-1)
        with patch("refatored.notifier.notify", return_value="sent"), patch.object(
            reminders, "_open_voice_followup"
        ) as escuta:
            scheduler.tick()
        escuta.assert_called_once_with(reminder_id)

    def test_lembrete_sem_o_me_nao_repete_o_te(self):
        # "lembrete de tomar remédio" gerava título "te de tomar remédio": o regex do
        # gatilho casava "lembre" e deixava o "te" para trás.
        fala = reminders.parse_reminders_local("lembrete de tomar remédio às 18h")
        self.assertIn("tomar remédio", fala)
        self.assertNotIn("te de", fala)

    def test_lembrete_do_assunto(self):
        fala = reminders.parse_reminders_local("lembrete do dentista amanhã às 9h")
        self.assertIn("dentista", fala)
        self.assertNotIn("de dentista", fala.lower().replace("lembrar de dentista", ""))


if __name__ == "__main__":
    unittest.main()


# ============================================================ F4.5: ÂNCORA DA SÉRIE
class AncoraDaSerieTests(RemindersTestCase):
    """
    Reclamação do uso real: lembrete das 13h confirmado às 14h passava a tocar 14h.

    A hora da série é imutável — vale para remédio controlado. Só `snooze` (pedido
    explícito) mexe no horário, e mesmo ele não move as ocorrências seguintes.
    """

    def _serie_13h(self, **kwargs):
        return reminders.create(
            "tomar o remédio da pressão",
            datetime(2026, 11, 27, 13, 0, tzinfo=storage.LOCAL_TZ),
            recurrence="daily",
            **kwargs,
        )

    def test_confirmacao_atrasada_preserva_o_horario(self):
        reminder_id = self._serie_13h()
        atrasado = datetime(2026, 11, 27, 14, 5, tzinfo=storage.LOCAL_TZ)

        with patch.object(storage, "now_local", return_value=atrasado):
            reminders.confirm(reminder_id)

        lembrete = reminders.get(reminder_id)
        proximo = storage.to_local(lembrete["trigger_at_utc"])
        self.assertEqual(proximo.date(), datetime(2026, 11, 28).date())
        self.assertEqual((proximo.hour, proximo.minute), (13, 0))

    def test_confirmacao_muito_atrasada_continua_as_13h(self):
        reminder_id = self._serie_13h()
        atrasado = datetime(2026, 11, 27, 22, 40, tzinfo=storage.LOCAL_TZ)

        with patch.object(storage, "now_local", return_value=atrasado):
            reminders.confirm(reminder_id)

        proximo = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
        self.assertEqual((proximo.day, proximo.hour), (28, 13))

    def test_serie_de_varios_dias_pula_para_o_proximo_dia_na_hora_certa(self):
        # Criada dia 20, nunca confirmada; hoje é dia 27 e a pessoa confirma 14h.
        reminder_id = reminders.create(
            "remédio",
            datetime(2026, 11, 20, 13, 0, tzinfo=storage.LOCAL_TZ),
            recurrence="daily",
        )
        atrasado = datetime(2026, 11, 27, 14, 5, tzinfo=storage.LOCAL_TZ)

        with patch.object(storage, "now_local", return_value=atrasado):
            reminders.confirm(reminder_id)

        proximo = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
        self.assertEqual(proximo, datetime(2026, 11, 28, 13, 0, tzinfo=storage.LOCAL_TZ))

    def test_adiar_nao_move_a_hora_da_serie(self):
        reminder_id = self._serie_13h()
        atrasado = datetime(2026, 11, 27, 14, 5, tzinfo=storage.LOCAL_TZ)

        with patch.object(storage, "now_local", return_value=atrasado):
            reminders.snooze(reminder_id, 20)
            adiado = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
            self.assertEqual((adiado.hour, adiado.minute), (14, 25))
            # A ocorrência adiada é resolvida; a seguinte volta para as 13h.
            reminders.confirm(reminder_id)

        proximo = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
        self.assertEqual(proximo, datetime(2026, 11, 28, 13, 0, tzinfo=storage.LOCAL_TZ))

    def test_sem_confirmacao_tambem_preserva_o_horario(self):
        reminder_id = self._serie_13h(requires_confirmation=False)
        atrasado = datetime(2026, 11, 27, 14, 5, tzinfo=storage.LOCAL_TZ)

        with patch.object(storage, "now_local", return_value=atrasado):
            with patch("refatored.notifier.notify", return_value="sent"):
                scheduler.tick()

        proximo = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
        self.assertEqual((proximo.hour, proximo.minute), (13, 0))

    def test_serie_sem_ancora_usa_a_ocorrencia_agendada(self):
        # Série criada antes da migração 7: a âncora volta a ser o horário agendado.
        reminder_id = self._serie_13h()
        with storage.transaction() as conn:
            conn.execute("UPDATE reminders SET series_anchor_utc=NULL WHERE id=?", (reminder_id,))

        atrasado = datetime(2026, 11, 27, 14, 5, tzinfo=storage.LOCAL_TZ)
        with patch.object(storage, "now_local", return_value=atrasado):
            reminders.confirm(reminder_id)

        proximo = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
        self.assertEqual((proximo.day, proximo.hour), (28, 13))

    def test_create_grava_a_ancora_igual_ao_disparo(self):
        reminder_id = self._serie_13h()
        lembrete = reminders.get(reminder_id)
        self.assertEqual(lembrete["series_anchor_utc"], lembrete["trigger_at_utc"])

    def test_serie_semanal_mantem_dia_e_hora(self):
        # 27/11/2026 é sexta; a série semanal tem de voltar na sexta às 13h.
        reminder_id = reminders.create(
            "trocar o curativo",
            datetime(2026, 11, 27, 13, 0, tzinfo=storage.LOCAL_TZ),
            recurrence="weekly:5",
        )
        atrasado = datetime(2026, 11, 27, 15, 30, tzinfo=storage.LOCAL_TZ)

        with patch.object(storage, "now_local", return_value=atrasado):
            reminders.confirm(reminder_id)

        proximo = storage.to_local(reminders.get(reminder_id)["trigger_at_utc"])
        self.assertEqual(proximo, datetime(2026, 12, 4, 13, 0, tzinfo=storage.LOCAL_TZ))
