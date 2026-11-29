"""Política de entrega do notifier: prioridade × Modo Noturno × canal.

Cada teste roda contra um banco de estado temporário real (SQLite), para exercitar
de verdade cooldown, auditoria e outbox — sem rede e sem áudio.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from refatored import notifier, storage
from refatored import telegram_bot as tb


class NotifierTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()

        self._tg = {
            "ENABLED": tb.TELEGRAM_ENABLED,
            "CHATS": tb.ALLOWED_CHAT_IDS,
        }
        tb.TELEGRAM_ENABLED = True
        tb.ALLOWED_CHAT_IDS = frozenset({"111"})

        notifier.set_turn_lock(None)

    def tearDown(self):
        tb.TELEGRAM_ENABLED = self._tg["ENABLED"]
        tb.ALLOWED_CHAT_IDS = self._tg["CHATS"]
        storage.STATE_DB_PATH = self._db_original
        notifier.set_turn_lock(None)
        self._tmp.cleanup()

    # helpers -----------------------------------------------------------
    def _notify(self, noite=False, voice=True, telegram=True, **kwargs):
        falar_mock = Mock()
        send_mock = Mock(return_value=telegram)
        with patch.object(notifier, "is_night_mode", return_value=noite), patch.object(
            notifier, "falar", falar_mock
        ), patch.object(notifier, "_send_telegram", send_mock), patch.object(
            notifier, "play_earcon", return_value=False
        ):
            desfecho = notifier.notify(**kwargs)
        return desfecho, falar_mock, send_mock

    def _log(self):
        conn = storage.connect()
        try:
            return conn.execute(
                "SELECT source, priority, channel, outcome, dedupe_key FROM notification_log"
                " ORDER BY id"
            ).fetchall()
        finally:
            conn.close()


# ============================================================ POLÍTICA
class DecideTests(NotifierTestCase):
    def _decide(self, priority, channel, night):
        with patch.object(tb, "TELEGRAM_ENABLED", True), patch.object(
            tb, "ALLOWED_CHAT_IDS", frozenset({"111"})
        ):
            return notifier._decide(priority, channel, night)

    def test_dia_prioridade_normal_vai_para_voz_e_telegram(self):
        decisao = self._decide("normal", "auto", False)
        self.assertTrue(decisao["voice"])
        self.assertTrue(decisao["telegram"])
        self.assertFalse(decisao["silent"])

    def test_noite_prioridade_normal_silencia_a_voz(self):
        decisao = self._decide("normal", "auto", True)
        self.assertFalse(decisao["voice"])
        self.assertTrue(decisao["telegram"])
        self.assertTrue(decisao["silent"])

    def test_noite_prioridade_critica_ainda_fala(self):
        decisao = self._decide("critical", "auto", True)
        self.assertTrue(decisao["voice"])

    def test_noite_prioridade_baixa_nao_fala(self):
        decisao = self._decide("low", "auto", True)
        self.assertFalse(decisao["voice"])

    def test_prioridade_invalida_cai_para_normal(self):
        self.assertEqual(
            self._decide("urgentíssimo", "auto", False),
            self._decide("normal", "auto", False),
        )

    def test_auto_sem_telegram_configurado_e_so_voz(self):
        with patch.object(tb, "TELEGRAM_ENABLED", False):
            decisao = notifier._decide("normal", "auto", False)
        self.assertTrue(decisao["voice"])
        self.assertFalse(decisao["telegram"])

    def test_canal_explicito_telegram_nao_fala(self):
        decisao = self._decide("normal", "telegram", False)
        self.assertFalse(decisao["voice"])
        self.assertTrue(decisao["telegram"])

    def test_both_sem_telegram_disponivel_nao_inventa_canal(self):
        with patch.object(tb, "TELEGRAM_ENABLED", False):
            decisao = notifier._decide("normal", "both", False)
        self.assertTrue(decisao["voice"])
        self.assertFalse(decisao["telegram"])


# ============================================================ ENTREGA
class DeliveryTests(NotifierTestCase):
    def test_dia_fala_e_envia(self):
        desfecho, falar, send = self._notify(
            text="A máquina terminou.", source="proactive:maquina"
        )
        self.assertEqual(desfecho, "sent")
        falar.assert_called_once_with("A máquina terminou.")
        send.assert_called_once()

    def test_noite_normal_nao_fala_mas_envia_em_silencio(self):
        desfecho, falar, send = self._notify(
            noite=True, text="A luz da sala ficou acesa.", priority="normal"
        )
        self.assertEqual(desfecho, "sent")
        falar.assert_not_called()
        self.assertTrue(send.call_args.kwargs["silent"])  # sem som de notificação

    def test_noite_critico_fala(self):
        desfecho, falar, _send = self._notify(
            noite=True, text="Tem fumaça na cozinha!", priority="critical"
        )
        self.assertEqual(desfecho, "sent")
        falar.assert_called_once()

    def test_noite_sem_telegram_configurado_suprime(self):
        """Sem canal remoto disponível, o aviso não crítico da madrugada não sai."""
        with patch.object(tb, "TELEGRAM_ENABLED", False), patch.object(
            notifier, "is_night_mode", return_value=True
        ), patch.object(notifier, "falar") as falar:
            desfecho = notifier.notify("Aviso bobo", priority="low")
        self.assertEqual(desfecho, "suppressed_night")
        falar.assert_not_called()

    def test_noite_com_telegram_que_falha_e_failed_nao_suprimido(self):
        desfecho, falar, _send = self._notify(
            noite=True, text="Aviso", priority="low", telegram=False
        )
        self.assertEqual(desfecho, "failed")
        falar.assert_not_called()

    def test_tts_e_telegram_podem_ter_textos_diferentes(self):
        desfecho, falar, send = self._notify(
            text="curto",
            tts_text="A versão falada, mais acolhedora.",
            telegram_text="📋 Versão de tela, com lista.",
        )
        self.assertEqual(desfecho, "sent")
        falar.assert_called_once_with("A versão falada, mais acolhedora.")
        self.assertEqual(send.call_args[0][0], "📋 Versão de tela, com lista.")

    def test_mensagem_vazia_nao_entrega(self):
        desfecho, falar, send = self._notify(text="")
        self.assertEqual(desfecho, "failed")
        falar.assert_not_called()
        send.assert_not_called()

    def test_voz_ocupada_cai_para_o_telegram(self):
        lock = Mock()
        lock.acquire.return_value = False
        notifier.set_turn_lock(lock)
        desfecho, falar, send = self._notify(text="Aviso")
        self.assertEqual(desfecho, "partial")
        falar.assert_not_called()
        send.assert_called_once()
        lock.release.assert_not_called()

    def test_voz_liberada_devolve_o_lock(self):
        lock = Mock()
        lock.acquire.return_value = True
        notifier.set_turn_lock(lock)
        self._notify(text="Aviso")
        lock.release.assert_called_once()

    def test_earcon_substitui_a_fala_a_noite(self):
        with patch.object(notifier, "is_night_mode", return_value=True), patch.object(
            notifier, "falar"
        ) as falar, patch.object(notifier, "_send_telegram", return_value=True), patch.object(
            notifier, "play_earcon", return_value=True
        ) as earcon:
            desfecho = notifier.notify(
                "Aviso", priority="critical", earcon_when_night="notify"
            )
        self.assertEqual(desfecho, "sent")
        earcon.assert_called_once_with("notify", blocking=True)
        falar.assert_not_called()


# ============================================================ COOLDOWN / AUDITORIA
class CooldownTests(NotifierTestCase):
    def test_mesma_chave_dentro_da_janela_e_suprimida(self):
        primeiro, falar1, _ = self._notify(
            text="Porta da frente aberta.", dedupe_key="porta_frente", cooldown_minutes=30
        )
        self.assertEqual(primeiro, "sent")

        segundo, falar2, send2 = self._notify(
            text="Porta da frente aberta.", dedupe_key="porta_frente", cooldown_minutes=30
        )
        self.assertEqual(segundo, "suppressed_cooldown")
        falar1.assert_called_once()
        falar2.assert_not_called()
        send2.assert_not_called()

    def test_chaves_diferentes_nao_se_bloqueiam(self):
        self._notify(text="A", dedupe_key="porta", cooldown_minutes=30)
        desfecho, _falar, _send = self._notify(
            text="B", dedupe_key="janela", cooldown_minutes=30
        )
        self.assertEqual(desfecho, "sent")

    def test_cooldown_zero_desativa_dedupe(self):
        self._notify(text="A", dedupe_key="porta", cooldown_minutes=0)
        desfecho, _falar, _send = self._notify(
            text="A", dedupe_key="porta", cooldown_minutes=0
        )
        self.assertEqual(desfecho, "sent")

    def test_suprimido_por_cooldown_fica_registrado(self):
        self._notify(text="A", dedupe_key="x", cooldown_minutes=10)
        self._notify(text="A", dedupe_key="x", cooldown_minutes=10)
        desfechos = [linha["outcome"] for linha in self._log()]
        self.assertEqual(desfechos, ["sent", "suppressed_cooldown"])

    def test_falha_total_tambem_e_auditada(self):
        desfecho, falar, _send = self._notify(
            text="Aviso", voice=True, telegram=False, channel="telegram"
        )
        self.assertIn(desfecho, ("failed", "sent"))
        self.assertEqual(len(self._log()), 1)

    def test_registro_inclui_origem_e_prioridade(self):
        self._notify(text="Aviso", source="proactive:chuva", priority="critical")
        linha = self._log()[0]
        self.assertEqual(linha["source"], "proactive:chuva")
        self.assertEqual(linha["priority"], "critical")


# ============================================================ OUTBOX
class OutboxTests(NotifierTestCase):
    def _outbox(self, status=None):
        conn = storage.connect()
        try:
            consulta = "SELECT id, status, attempts, payload_json FROM outbox"
            if status:
                consulta += f" WHERE status = '{status}'"
            return conn.execute(consulta).fetchall()
        finally:
            conn.close()

    def test_falha_de_envio_enfileira_para_nova_tentativa(self):
        with patch.object(notifier, "is_night_mode", return_value=False), patch.object(
            notifier, "falar"
        ), patch.object(tb, "send_message", return_value=False):
            notifier.notify("Aviso importante", channel="telegram")

        linhas = self._outbox("pending")
        self.assertEqual(len(linhas), 1)
        self.assertEqual(linhas[0]["attempts"], 0)

    def test_flush_entrega_e_marca_como_enviada(self):
        with patch.object(tb, "send_message", return_value=False):
            notifier._enqueue("111", "lembrete do remédio", silent=True)

        with patch.object(tb, "send_message", return_value=True):
            self.assertEqual(notifier.flush_outbox(), 1)

        linhas = self._outbox("sent")
        self.assertEqual(len(linhas), 1)
        self.assertEqual(linhas[0]["attempts"], 1)

    def test_flush_falho_mantem_pendente_com_backoff(self):
        notifier._enqueue("111", "recado", silent=False)
        with patch.object(tb, "send_message", return_value=False):
            notifier.flush_outbox()

        linhas = self._outbox("pending")
        self.assertEqual(len(linhas), 1)
        self.assertEqual(linhas[0]["attempts"], 1)

    def test_flush_descarta_apos_o_limite_de_tentativas(self):
        notifier._enqueue("111", "recado", silent=False)
        with patch.object(tb, "send_message", return_value=False), patch.object(
            notifier, "OUTBOX_MAX_ATTEMPTS", 1
        ):
            with self.assertLogs("refatored.notifier", level="WARNING"):
                notifier.flush_outbox()

        self.assertEqual(len(self._outbox("failed")), 1)
        self.assertEqual(len(self._outbox("pending")), 0)

    def test_flush_nao_reenvia_antes_da_hora(self):
        notifier._enqueue("111", "recado", silent=False)
        futuro = storage.to_utc_iso(
            storage.now_local().replace(year=storage.now_local().year + 1)
        )
        with storage.transaction() as conn:
            conn.execute("UPDATE outbox SET next_try_utc = ?", (futuro,))

        with patch.object(tb, "send_message") as send:
            self.assertEqual(notifier.flush_outbox(), 0)
        send.assert_not_called()

    def test_payload_corrompido_nao_derruba_o_flush(self):
        with storage.transaction() as conn:
            conn.execute(
                "INSERT INTO outbox (channel, chat_id, payload_json, attempts,"
                " next_try_utc, status, created_at) VALUES"
                " ('telegram', '111', 'isto nao e json', 0, ?, 'pending', ?)",
                (storage.utc_now_iso(), storage.utc_now_iso()),
            )
        with patch.object(tb, "send_message", return_value=True):
            self.assertEqual(notifier.flush_outbox(), 1)


# ============================================================ START
class StartTests(NotifierTestCase):
    def test_start_registra_flush_e_liga_o_canal(self):
        with patch.object(tb, "add_maintenance_hook") as hook, patch.object(
            tb, "start", return_value=True
        ) as start:
            notifier.start()
        hook.assert_called_once_with(notifier.flush_outbox)
        start.assert_called_once()

    def test_start_sem_telegram_nao_quebra(self):
        with patch.object(tb, "add_maintenance_hook"), patch.object(
            tb, "start", return_value=False
        ):
            notifier.start()  # não deve levantar exceção


if __name__ == "__main__":
    unittest.main()
