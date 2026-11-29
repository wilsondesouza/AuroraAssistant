"""Timers nomeados (F3.3): label, alerta por nome, cancelar e consultar por nome.

Timers usam `threading.Timer` real, então cada teste cancela o que criou — nada de
alarme sobrevivendo ao teste e falando no meio da suíte.
"""

import unittest
from unittest.mock import patch

from refatored import skills


class BaseTimerTest(unittest.TestCase):
    def setUp(self):
        self.mgr = skills.TimerManager(alert_callback=lambda *_: None)
        self.addCleanup(self.mgr.cancel_all)

    def _agendar(self, texto):
        with patch.object(skills, "play_confirmation"), patch.object(skills, "falar"):
            return skills.parse_timer_local(texto, self.mgr)


class ScheduleTestCase(BaseTimerTest):
    def test_label_nomeia_o_timer(self):
        fala = self._agendar("timer do bolo 40 minutos")
        self.assertIn("Timer do bolo", fala)
        self.assertIn("40 minutos", fala)
        self.assertEqual(self.mgr.labels(), ["do bolo"])

    def test_duracao_antes_do_nome(self):
        self._agendar("marca 10 minutos no timer do molho")
        self.assertEqual(self.mgr.labels(), ["do molho"])

    def test_preposicao_final_normalizada(self):
        self._agendar("coloca um timer de 5 minutos pro café")
        self.assertEqual(self.mgr.labels(), ["do café"])

    def test_sem_nome_continua_como_antes(self):
        fala = self._agendar("me lembra em 10 minutos")
        self.assertIn("10 minutos", fala)
        self.assertEqual(self.mgr.labels(), [])

    def test_motivo_livre_continua_sendo_falado(self):
        fala = self._agendar("coloca um timer de 3 minutos para o chá")
        self.assertIn("chá", fala.lower())

    def test_dois_timers_simultaneos(self):
        self._agendar("timer do bolo 40 minutos")
        self._agendar("timer do molho 10 minutos")
        self.assertEqual(sorted(self.mgr.labels()), ["do bolo", "do molho"])
        self.assertEqual(len(self.mgr.snapshot()), 2)

    def test_assunto_entre_o_gatilho_e_a_duracao(self):
        # "me lembra de tomar remédio em 2 minutos" já caiu em memória (guardava o fato e
        # não tocava alarme nenhum): o timer precisa aceitar o assunto no meio.
        fala = self._agendar("me lembra de tomar remédio em 2 minutos")
        self.assertIn("tomar remédio", fala)
        self.assertIn("2 minutos", fala)

    def test_daqui_a_com_assunto(self):
        fala = self._agendar("me lembra de tomar remédio daqui a 2 minutos")
        self.assertIn("tomar remédio", fala)

    def test_duracao_antes_do_gatilho(self):
        fala = self._agendar("daqui a 5 minutos me avisa")
        self.assertIn("5 minutos", fala)

    def test_lembrete_com_hora_continua_sendo_lembrete(self):
        # "amanhã às 9h" não é timer: quem trata é o módulo de lembretes.
        with patch.object(skills, "play_confirmation"), patch.object(skills, "falar"):
            self.assertIsNone(
                skills.parse_timer_local("me lembra de ligar pro dentista amanhã às 9h", self.mgr)
            )

    def test_label_nao_aceita_numero(self):
        # "timer de 40 minutos" não pode virar nome "de 40 minutos".
        self._agendar("timer de 40 minutos")
        self.assertEqual(self.mgr.labels(), [])


class AlertaTestCase(BaseTimerTest):
    def test_alerta_com_label(self):
        with patch.object(skills, "play_confirmation"), patch.object(skills, "falar") as falar:
            skills._default_timer_alert("", "do molho")
        falar.assert_called_once_with("Terminou o timer do molho!")

    def test_alerta_com_motivo(self):
        with patch.object(skills, "play_confirmation"), patch.object(skills, "falar") as falar:
            skills._default_timer_alert("tirar o bolo do forno")
        self.assertIn("tirar o bolo do forno", falar.call_args[0][0])

    def test_alerta_sem_nada(self):
        with patch.object(skills, "play_confirmation"), patch.object(skills, "falar") as falar:
            skills._default_timer_alert("")
        self.assertIn("timer acabou", falar.call_args[0][0].lower())

    def test_disparo_entrega_label_ao_callback(self):
        recebidos = []
        mgr = skills.TimerManager(alert_callback=lambda motivo, label: recebidos.append((motivo, label)))
        self.addCleanup(mgr.cancel_all)
        tid, _ = mgr.schedule(3600, label="do bolo")
        entry = mgr._timers[tid]
        try:
            mgr._fire(tid)
        except Exception:
            pass
        self.assertEqual(recebidos, [("", "do bolo")])
        self.assertNotIn(tid, mgr._timers)
        del entry


class CancelarTestCase(BaseTimerTest):
    def test_cancelar_por_nome(self):
        self._agendar("timer do bolo 40 minutos")
        self._agendar("timer do molho 10 minutos")
        fala = self._agendar("cancela o timer do molho")
        self.assertIn("cancelei o timer do molho", fala)
        self.assertEqual(self.mgr.labels(), ["do bolo"])

    def test_cancelar_nome_inexistente(self):
        self._agendar("timer do bolo 40 minutos")
        fala = self._agendar("cancela o timer do feijão")
        self.assertIn("Não achei", fala)
        self.assertEqual(self.mgr.labels(), ["do bolo"])

    def test_cancelar_todos(self):
        self._agendar("timer do bolo 40 minutos")
        self._agendar("timer do molho 10 minutos")
        fala = self._agendar("cancela os timers")
        self.assertIn("2 timers", fala)
        self.assertEqual(self.mgr.labels(), [])

    def test_cancelar_todos_sem_timer(self):
        self.assertIn("Não havia nenhum timer", self._agendar("cancela os timers"))

    def test_cancel_nome_aceita_sem_preposicao(self):
        self._agendar("timer do bolo 40 minutos")
        self.assertEqual(self.mgr.cancel("bolo"), 1)
        self.assertEqual(self.mgr.labels(), [])


class ConsultarTestCase(BaseTimerTest):
    def test_quanto_falta_por_nome(self):
        self._agendar("timer do molho 10 minutos")
        fala = self._agendar("quanto falta pro timer do molho")
        self.assertIn("Faltam", fala)
        self.assertIn("10 minutos", fala)

    def test_quanto_falta_nome_inexistente(self):
        self.assertIn("Não achei", self._agendar("quanto falta pro timer do bolo"))

    def test_quanto_falta_geral(self):
        # Um timer só: a fala usa o singular ("Faltam 40 minutos pro timer do bolo").
        self._agendar("timer do bolo 40 minutos")
        self.assertIn("faltam", self._agendar("quanto tempo falta").lower())

    def test_quanto_falta_geral_com_varios(self):
        self._agendar("timer do bolo 40 minutos")
        self._agendar("timer do molho 10 minutos")
        self.assertIn("timers ativos", self._agendar("quanto tempo falta").lower())

    def test_status_mostra_nome(self):
        self._agendar("timer do bolo 40 minutos")
        self.assertIn("pro timer do bolo", self.mgr.status_message())

    def test_remaining(self):
        self._agendar("timer do bolo 40 minutos")
        self.assertIsNotNone(self.mgr.remaining("bolo"))
        self.assertIsNone(self.mgr.remaining("molho"))

    def test_snapshot_usa_label(self):
        self._agendar("timer do bolo 40 minutos")
        self.assertEqual(self.mgr.snapshot()[0]["label"], "do bolo")

    def test_find_com_acento(self):
        self._agendar("timer do café 5 minutos")
        self.assertIsNotNone(self.mgr.find("cafe"))


if __name__ == "__main__":
    unittest.main()
