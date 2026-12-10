import unittest
from unittest.mock import patch, MagicMock
from refatored.command_result import SpokenError
from refatored.intent_router import IntentRouter

class TestIntentRouter(unittest.TestCase):

    def setUp(self):
        self.router = IntentRouter()

    @patch("refatored.intent_router.falar")
    @patch("refatored.intent_router.play_confirmation")
    def test_rota_rapida_hora(self, mock_play_conf, mock_falar):
        res = self.router.processar_mensagem("que horas são")
        self.assertEqual(res.get("intent"), "time")
        self.assertTrue(res.get("success"))
        mock_play_conf.assert_called_once()
        mock_falar.assert_called_once()

    @patch("refatored.intent_router.executar_comando_ha")
    @patch("refatored.intent_router.play_confirmation")
    def test_rota_rapida_home_assistant(self, mock_play_conf, mock_ha_exec):
        mock_ha_exec.return_value = (True, "Comando executado.")
        res = self.router.processar_mensagem("desligar a luz da sala")

        self.assertEqual(res.get("intent"), "home_assistant_local")
        self.assertTrue(res.get("success"))
        mock_ha_exec.assert_called_once()
        mock_play_conf.assert_called_once()

    @patch("refatored.intent_router.music_player.stop")
    @patch("refatored.intent_router.play_confirmation")
    def test_rota_rapida_musica(self, mock_play_conf, mock_music_stop):
        mock_music_stop.return_value = "Música parada."
        res = self.router.processar_mensagem("parar a música")

        self.assertEqual(res.get("intent"), "music")
        self.assertEqual(res.get("action"), "stop")
        self.assertTrue(res.get("success"))
        mock_music_stop.assert_called_once()
        mock_play_conf.assert_called_once()

    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_fallback_conversa_llm(self, mock_falar, mock_chamar_modelo):
        # Primeiro mock: classificador retorna "conversation"
        # Segundo mock: modelo de conversa retorna a resposta do assistente
        mock_chamar_modelo.side_effect = [
            "conversation",
            "O céu é azul devido ao espalhamento Rayleigh da luz solar."
        ]

        res = self.router.processar_mensagem("Por que o céu é azul?")
        self.assertEqual(res.get("intent"), "conversation")
        self.assertTrue(res.get("success"))
        mock_falar.assert_called_once_with("O céu é azul devido ao espalhamento Rayleigh da luz solar.")

    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    @patch("refatored.intent_router.play_error")
    def test_fallback_classificador_indisponivel(self, mock_play_err, mock_falar, mock_chamar_modelo):
        # Simula indisponibilidade de rede no classificador
        mock_chamar_modelo.return_value = None

        res = self.router.processar_mensagem("comando complexo desconhecido")
        self.assertEqual(res.get("intent"), "classifier_unavailable")
        self.assertFalse(res.get("success"))
        mock_play_err.assert_called_once()
        mock_falar.assert_called_once()


    # ------------------------------------------------------------------
    # Conforto sonoro (F1.2): fast-path de volume/Modo Noturno
    # ------------------------------------------------------------------

    @patch("refatored.intent_router.handle_audio_command_local", return_value="Aumentei, tá em sessenta e cinco por cento.")
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    @patch("refatored.intent_router.play_confirmation")
    def test_rota_rapida_volume_sem_chamar_llm(
        self, mock_play_conf, mock_falar, mock_chamar_modelo, _mock_audio
    ):
        res = self.router.processar_mensagem("aumenta o volume")

        self.assertEqual(res.get("intent"), "audio_control")
        self.assertTrue(res.get("success"))
        self.assertFalse(res.get("expect_followup"))
        mock_falar.assert_called_once_with("Aumentei, tá em sessenta e cinco por cento.")
        mock_chamar_modelo.assert_not_called()

    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.executar_comando_ha")
    @patch("refatored.intent_router.play_confirmation")
    def test_volume_nao_sequestra_comando_da_casa(
        self, mock_play_conf, mock_ha_exec, mock_chamar_modelo
    ):
        """Falar de volume não pode desviar um comando de luz da casa para o mixer."""
        mock_ha_exec.return_value = (True, "Comando executado.")
        res = self.router.processar_mensagem("apaga a luz da sala")

        self.assertEqual(res.get("intent"), "home_assistant_local")
        mock_ha_exec.assert_called_once()
        mock_chamar_modelo.assert_not_called()

    @patch("refatored.intent_router.handle_audio_command_local", return_value=None)
    @patch("refatored.intent_router.executar_comando_ha")
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.play_confirmation")
    def test_abaixa_a_luz_nao_e_comando_de_volume(
        self, mock_play_conf, mock_chamar_modelo, mock_ha_exec, _mock_audio
    ):
        """'abaixa a luz' contém 'abaixa', mas é da casa: o parser de volume exige
        a palavra volume/som. Como o parser local do HA não conhece 'abaixa', a
        frase segue para a LLM (sem virar mudança de mixer)."""
        mock_chamar_modelo.return_value = "conversation"
        with patch.object(self.router, "_processar_conversa_llm") as conversa:
            conversa.return_value = {"intent": "conversation", "success": True,
                                     "message": "ok", "expect_followup": False}
            res = self.router.processar_mensagem("abaixa a luz da sala")
        conversa.assert_called_once()

        self.assertEqual(res.get("intent"), "conversation")
        mock_ha_exec.assert_not_called()

    @patch("refatored.intent_router.play_confirmation")
    def test_modo_noturno_por_voz(self, mock_play_conf):
        with patch("refatored.audio_manager.set_night_mode") as set_night, patch(
            "refatored.audio_manager.get_volume", return_value=80
        ), patch("refatored.audio_manager.set_volume", return_value=True), patch(
            "refatored.audio_manager.is_night_mode", return_value=False
        ), patch("refatored.storage.set_setting", return_value=True):
            res = self.router.processar_mensagem("ativa o modo noturno")

        self.assertEqual(res.get("intent"), "audio_control")
        set_night.assert_called_once_with(True)
        self.assertIn("Modo noturno ativado", res.get("message"))

    # ------------------------------------------------------------------
    # Rotinas e cenas (F3.1): fast-path 1.2d, antes dos lembretes
    # ------------------------------------------------------------------

    @patch("refatored.intent_router.parse_routines_local", return_value="Bom dia! Tudo certo.")
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_rotina_executa_sem_chamar_llm(self, mock_falar, mock_chamar_modelo, _mock_rotina):
        res = self.router.processar_mensagem("bom dia")

        self.assertEqual(res.get("intent"), "routine")
        self.assertTrue(res.get("success"))
        self.assertFalse(res.get("expect_followup"))
        mock_falar.assert_called_once_with("Bom dia! Tudo certo.")
        mock_chamar_modelo.assert_not_called()

    @patch(
        "refatored.intent_router.parse_routines_local",
        return_value=SpokenError("A rotina Cinema está desativada."),
    )
    @patch("refatored.intent_router.falar")
    def test_rotina_com_falha_vira_success_false(self, mock_falar, _mock_rotina):
        res = self.router.processar_mensagem("executa a rotina cinema")

        self.assertEqual(res.get("intent"), "routine")
        self.assertFalse(res.get("success"))
        mock_falar.assert_called_once_with("A rotina Cinema está desativada.")

    @patch("refatored.intent_router.parse_routines_local", return_value=None)
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.falar")
    def test_rotina_nao_sequestra_outros_fast_paths(
        self, mock_falar, mock_play_conf, _mock_rotina
    ):
        res = self.router.processar_mensagem("que horas são")

        self.assertEqual(res.get("intent"), "time")
        self.assertTrue(res.get("success"))

    @patch("refatored.intent_router.parse_routines_local", return_value=None)
    @patch("refatored.intent_router.parse_reminders_local", return_value="Anotado.")
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_rotina_antes_dos_lembretes(
        self, mock_falar, mock_chamar_modelo, mock_play_conf, _mock_lembrete, _mock_rotina
    ):
        """Rotina é checada primeiro: 'todo dia às sete roda a rotina X' não é lembrete."""
        res = self.router.processar_mensagem("todo dia às sete roda a rotina bom dia")

        self.assertEqual(res.get("intent"), "reminder")
        mock_chamar_modelo.assert_not_called()

    # ------------------------------------------------------------------
    # Modo cozinha e conversões (F3.3): fast-path 1.2a, o primeiro de todos
    # ------------------------------------------------------------------

    @patch("refatored.intent_router.parse_kitchen_local", return_value="Passo 1 de 3: bata tudo.")
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_modo_cozinha_sem_chamar_llm(self, mock_falar, mock_chamar_modelo, _mock_cozinha):
        res = self.router.processar_mensagem("próximo")

        self.assertEqual(res.get("intent"), "kitchen")
        self.assertTrue(res.get("success"))
        mock_falar.assert_called_once_with("Passo 1 de 3: bata tudo.")
        mock_chamar_modelo.assert_not_called()

    @patch(
        "refatored.intent_router.parse_kitchen_local",
        return_value=SpokenError("Não tenho a receita de strogonoff salva."),
    )
    @patch("refatored.intent_router.falar")
    def test_receita_inexistente_vira_success_false(self, mock_falar, _mock_cozinha):
        res = self.router.processar_mensagem("vamos fazer strogonoff")

        self.assertEqual(res.get("intent"), "kitchen")
        self.assertFalse(res.get("success"))

    @patch("refatored.intent_router.parse_conversion_local", return_value="Dão 480 mililitros.")
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.falar")
    def test_conversao_culinaria(self, mock_falar, _mock_cozinha, _mock_conversao):
        res = self.router.processar_mensagem("duas xícaras em mililitros")

        self.assertEqual(res.get("intent"), "conversion")
        self.assertTrue(res.get("success"))
        mock_falar.assert_called_once_with("Dão 480 mililitros.")

    @patch("refatored.intent_router.parse_kitchen_local", return_value="Passo 2 de 3.")
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.falar")
    def test_cozinha_vem_antes_dos_outros_fast_paths(
        self, mock_falar, mock_play_conf, _mock_cozinha
    ):
        """'repete' e 'volta' são stateful: não podem cair em outro parser."""
        res = self.router.processar_mensagem("repete")

        self.assertEqual(res.get("intent"), "kitchen")
        mock_falar.assert_called_once_with("Passo 2 de 3.")

    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.falar")
    def test_cozinha_nao_sequestra_hora(
        self, mock_falar, mock_play_conf, _mock_cozinha, _mock_conversao
    ):
        res = self.router.processar_mensagem("que horas são")

        self.assertEqual(res.get("intent"), "time")

    # ------------------------------------------------------------------
    # Avisos proativos (F4.1): fast-path 1.2b
    # ------------------------------------------------------------------

    @patch("refatored.intent_router.parse_proactive_local", return_value="Aviso porta da sala: ligado.")
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_avisos_sem_chamar_llm(
        self, mock_falar, mock_chamar_modelo, _c, _k, _p
    ):
        res = self.router.processar_mensagem("quais avisos estão ligados")

        self.assertEqual(res.get("intent"), "proactive")
        self.assertTrue(res.get("success"))
        mock_falar.assert_called_once_with("Aviso porta da sala: ligado.")
        mock_chamar_modelo.assert_not_called()

    @patch(
        "refatored.intent_router.parse_proactive_local",
        return_value=SpokenError("Não achei um aviso para 'geladeira'."),
    )
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.falar")
    def test_aviso_inexistente_vira_success_false(self, mock_falar, _k, _c, _p):
        res = self.router.processar_mensagem("testa o aviso da geladeira")

        self.assertEqual(res.get("intent"), "proactive")
        self.assertFalse(res.get("success"))

    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.falar")
    def test_avisos_nao_sequestram_hora(self, mock_falar, mock_play_conf, _k, _c, _p):
        res = self.router.processar_mensagem("que horas são")

        self.assertEqual(res.get("intent"), "time")

    # ------------------------------------------------------------------
    # Insights da casa (F4.2): fast-path 1.2c
    # ------------------------------------------------------------------

    @patch("refatored.intent_router.parse_insights_local", return_value="Hoje o consumo de casa foi de 4,2 kWh.")
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_insights_sem_chamar_llm(self, mock_falar, mock_chamar_modelo, _k, _c, _p, _i):
        res = self.router.processar_mensagem("quanto gastei de energia hoje")

        self.assertEqual(res.get("intent"), "insights")
        self.assertTrue(res.get("success"))
        mock_falar.assert_called_once_with("Hoje o consumo de casa foi de 4,2 kWh.")
        mock_chamar_modelo.assert_not_called()

    @patch(
        "refatored.intent_router.parse_insights_local",
        return_value=SpokenError("O Home Assistant não tem estatística para esse sensor."),
    )
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.falar")
    def test_insight_sem_dado_vira_success_false(self, mock_falar, _k, _c, _p, _i):
        res = self.router.processar_mensagem("quanto gastei de energia hoje")

        self.assertEqual(res.get("intent"), "insights")
        self.assertFalse(res.get("success"))

    @patch("refatored.intent_router.parse_insights_local", return_value=None)
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.falar")
    def test_insights_nao_sequestram_hora(self, mock_falar, mock_play_conf, _k, _c, _p, _i):
        res = self.router.processar_mensagem("que horas são")

        self.assertEqual(res.get("intent"), "time")


# ============================================================ F4.5: TV, AR E MÉTRICAS
class ControlesNovosTests(unittest.TestCase):
    """Os três controles novos entram no fast path — sem LLM e sem parser genérico de HA."""

    def setUp(self):
        self.router = IntentRouter()

    @patch("refatored.intent_router.parse_tv_local", return_value="Canal 13.1 na TV.")
    @patch("refatored.intent_router.parse_climate_local", return_value=None)
    @patch("refatored.intent_router.parse_system_local", return_value=None)
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_tv_responde_sem_llm(self, mock_falar, mock_llm, _k, _c, _p, _s, _ar, _tv):
        resultado = self.router.processar_mensagem("muda pro canal 13")

        self.assertEqual(resultado.get("intent"), "tv_control")
        self.assertTrue(resultado.get("success"))
        mock_falar.assert_called_once_with("Canal 13.1 na TV.")
        mock_llm.assert_not_called()

    @patch("refatored.intent_router.parse_tv_local", return_value=None)
    @patch("refatored.intent_router.parse_climate_local", return_value=SpokenError("não tem eco"))
    @patch("refatored.intent_router.parse_system_local", return_value=None)
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.falar")
    def test_ar_com_erro_vira_success_false(self, _falar, _k, _c, _p, _s, _ar, _tv):
        resultado = self.router.processar_mensagem("liga o ar no eco")

        self.assertEqual(resultado.get("intent"), "climate_control")
        self.assertFalse(resultado.get("success"))
        self.assertIn("eco", resultado.get("message"))

    @patch("refatored.intent_router.parse_tv_local", return_value=None)
    @patch("refatored.intent_router.parse_climate_local", return_value=None)
    @patch("refatored.intent_router.parse_system_local", return_value="O processador está em 12 por cento.")
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.chamar_modelo")
    @patch("refatored.intent_router.falar")
    def test_metricas_do_sistema_sem_llm(self, _falar, mock_llm, _k, _c, _p, _s, _ar, _tv):
        resultado = self.router.processar_mensagem("como está o pi?")

        self.assertEqual(resultado.get("intent"), "system_metrics")
        self.assertTrue(resultado.get("success"))
        mock_llm.assert_not_called()

    @patch("refatored.intent_router.parse_tv_local", return_value=None)
    @patch("refatored.intent_router.parse_climate_local", return_value=None)
    @patch("refatored.intent_router.parse_system_local", return_value=None)
    @patch("refatored.intent_router.parse_proactive_local", return_value=None)
    @patch("refatored.intent_router.parse_conversion_local", return_value=None)
    @patch("refatored.intent_router.parse_kitchen_local", return_value=None)
    @patch("refatored.intent_router.executar_comando_ha", return_value=(True, "ok"))
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.falar")
    def test_luz_continua_no_parser_de_ha(self, _falar, _conf, _ha, _k, _c, _p, _s, _ar, _tv):
        resultado = self.router.processar_mensagem("liga a luz da sala")

        self.assertEqual(resultado.get("intent"), "home_assistant_local")


if __name__ == "__main__":
    unittest.main()

