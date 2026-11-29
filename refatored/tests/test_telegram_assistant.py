"""Aurora inteira no Telegram (F4.3): áudio, /voz e roteamento de texto livre."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from refatored import (
    intent_router as modulo_router,
    storage,
    telegram_assistant,
    telegram_bot as tb,
    telegram_router,
    telegram_voice,
)

TOKEN = "123456:AAFAKEtokenPARAtesteNAOusar"


class BaseVozTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()
        with telegram_router._lock_init():
            telegram_router._steps.clear()

        self._originais = {
            "TELEGRAM_ENABLED": tb.TELEGRAM_ENABLED,
            "ALLOWED_CHAT_IDS": tb.ALLOWED_CHAT_IDS,
            "BOT_TOKEN": tb.BOT_TOKEN,
        }
        tb.TELEGRAM_ENABLED = True
        tb.BOT_TOKEN = TOKEN
        tb.ALLOWED_CHAT_IDS = frozenset({"111222333"})

    def tearDown(self):
        for chave, valor in self._originais.items():
            setattr(tb, chave, valor)
        with telegram_router._lock_init():
            telegram_router._steps.clear()
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()


# ============================================================ ENVIO DE ÁUDIO
class SendVoiceTests(BaseVozTest):
    def _sessao(self, status=200, corpo=None):
        sessao = Mock()
        resposta = Mock()
        resposta.status_code = status
        resposta.json.return_value = corpo or {"ok": True, "result": {"message_id": 1}}
        sessao.post.return_value = resposta
        return sessao

    def test_ogg_vai_como_voice_nativo(self):
        sessao = self._sessao()
        with patch.object(tb, "_get_session", return_value=sessao):
            self.assertTrue(tb.send_voice("111222333", b"OggS....", ext=".ogg"))
        metodo = sessao.post.call_args.args[0]
        self.assertTrue(metodo.endswith("/sendVoice"))
        arquivos = sessao.post.call_args.kwargs["files"]
        self.assertIn("voice", arquivos)
        self.assertEqual(arquivos["voice"][2], "audio/ogg")
        self.assertEqual(sessao.post.call_args.kwargs["data"]["chat_id"], "111222333")

    def test_mp3_vai_como_audio(self):
        sessao = self._sessao()
        with patch.object(tb, "_get_session", return_value=sessao):
            self.assertTrue(tb.send_voice("111222333", b"ID3....", ext="mp3"))
        metodo = sessao.post.call_args.args[0]
        self.assertTrue(metodo.endswith("/sendAudio"))
        self.assertIn("audio", sessao.post.call_args.kwargs["files"])
        self.assertEqual(sessao.post.call_args.kwargs["files"]["audio"][2], "audio/mpeg")

    def test_extensao_desconhecida_nao_quebra(self):
        sessao = self._sessao()
        with patch.object(tb, "_get_session", return_value=sessao):
            self.assertTrue(tb.send_voice("111222333", b"?!", ext=".xyz"))
        self.assertEqual(
            sessao.post.call_args.kwargs["files"]["audio"][2], "application/octet-stream"
        )

    def test_chat_fora_da_allowlist_nao_envia(self):
        sessao = self._sessao()
        with patch.object(tb, "_get_session", return_value=sessao), self.assertLogs(
            "refatored.telegram_bot", level="WARNING"
        ):
            self.assertFalse(tb.send_voice("999", b"OggS"))
        sessao.post.assert_not_called()

    def test_audio_vazio_nao_chama_a_api(self):
        sessao = self._sessao()
        with patch.object(tb, "_get_session", return_value=sessao):
            self.assertFalse(tb.send_voice("111222333", b"", ext=".ogg"))
        sessao.post.assert_not_called()

    def test_rejeicao_da_api_devolve_false(self):
        sessao = self._sessao(status=400, corpo={"ok": False, "description": "VOICE_TOO_LONG"})
        with patch.object(tb, "_get_session", return_value=sessao), self.assertLogs(
            "refatored.telegram_bot", level="WARNING"
        ) as logs:
            self.assertFalse(tb.send_voice("111222333", b"OggS", ext=".ogg"))
        self.assertIn("VOICE_TOO_LONG", "\n".join(logs.output))


# ============================================================ POLÍTICA DE ÁUDIO
class VoicePolicyTests(BaseVozTest):
    def test_padrao_e_somente_texto(self):
        self.assertFalse(telegram_voice.is_enabled("111222333"))
        self.assertFalse(telegram_voice.wants_audio("111222333", "que horas são?"))

    def test_voz_on_persiste_no_banco(self):
        self.assertTrue(telegram_voice.set_enabled("111222333", True))
        self.assertTrue(telegram_voice.is_enabled("111222333"))
        # Outro chat não herda a escolha.
        self.assertFalse(telegram_voice.is_enabled("444"))

    def test_pedido_explicito_vence_o_padrao(self):
        self.assertTrue(telegram_voice.wants_audio("111222333", "me manda em áudio"))
        self.assertTrue(telegram_voice.wants_audio("111222333", "responde por voz"))
        self.assertTrue(telegram_voice.wants_audio("111222333", "fala num áudio"))

    def test_pedido_de_silencio_vence_o_voz_on(self):
        telegram_voice.set_enabled("111222333", True)
        self.assertFalse(telegram_voice.wants_audio("111222333", "responde só por texto"))
        self.assertFalse(telegram_voice.wants_audio("111222333", "sem áudio agora"))

    def test_comando_voz_liga_e_desliga(self):
        resposta = telegram_voice._cmd_voz("111222333", "on", {})
        self.assertIn("texto e em áudio", resposta)
        self.assertTrue(telegram_voice.is_enabled("111222333"))

        resposta = telegram_voice._cmd_voz("111222333", "off", {})
        self.assertIn("Áudio desligado", resposta)
        self.assertFalse(telegram_voice.is_enabled("111222333"))

    def test_comando_voz_sem_argumento_mostra_estado(self):
        resposta = telegram_voice._cmd_voz("111222333", "", {})
        self.assertIn("desligado", resposta)
        self.assertIn("/voz on", resposta)

    def test_comando_voz_fica_registrado(self):
        tb._command_handlers.clear()
        telegram_voice.register_telegram_commands()
        self.assertIn("voz", tb._command_handlers)


class SpeakReplyTests(BaseVozTest):
    def test_sintetiza_e_envia(self):
        with patch.object(telegram_voice, "synthesize", return_value=(b"OggS", ".ogg")), patch.object(
            tb, "send_voice", return_value=True
        ) as envio:
            self.assertTrue(telegram_voice.speak_reply("111222333", "bom dia"))
        self.assertEqual(envio.call_args.kwargs.get("ext"), ".ogg")

    def test_tts_fora_do_ar_nao_derruba_o_texto(self):
        with patch.object(telegram_voice, "synthesize", return_value=None), patch.object(
            tb, "send_voice"
        ) as envio:
            self.assertFalse(telegram_voice.speak_reply("111222333", "bom dia"))
        envio.assert_not_called()

    def test_audio_gigante_e_descartado(self):
        with patch("refatored.tts_client.tts_client.sintetizar",
                   return_value=(b"x" * (telegram_voice.MAX_AUDIO_BYTES + 1), ".mp3", "google")):
            with self.assertLogs("refatored.telegram_voice", level="WARNING"):
                self.assertIsNone(telegram_voice.synthesize("texto longo"))

    def test_sintetizar_devolve_bytes_e_extensao(self):
        with patch("refatored.tts_client.tts_client.sintetizar",
                   return_value=(b"ID3", ".mp3", "openrouter")):
            self.assertEqual(telegram_voice.synthesize("oi"), (b"ID3", ".mp3"))


# ============================================================ TEXTO LIVRE
class AssistantTextTests(BaseVozTest):
    def test_casa_fica_em_silencio_num_turno_de_texto(self):
        falas = []
        with patch.object(modulo_router, "falar", side_effect=lambda t: falas.append(t)), patch.object(
            modulo_router, "play_confirmation", side_effect=lambda *a, **k: falas.append("bipe")
        ), patch.object(tb, "send_message") as envio:
            self.assertIsNone(telegram_assistant.answer("111222333", "que horas são?"))
        self.assertEqual(falas, [])
        self.assertTrue(envio.call_args.args[1].startswith("Agora são"))

    def test_voz_da_casa_continua_falando_fora_do_modo_texto(self):
        falas = []
        with patch.object(modulo_router, "falar", side_effect=lambda t: falas.append(t)), patch.object(
            modulo_router, "play_confirmation", side_effect=lambda *a, **k: falas.append("bipe")
        ):
            modulo_router.intent_router.processar_mensagem("que horas são?")
        self.assertTrue(falas)

    def test_conversa_em_stream_volta_como_texto(self):
        # Regressão: no modo texto o streaming não tem áudio, mas precisa devolver o
        # texto — sem isso a conversa virava "não consegui responder agora".
        falas = []
        with patch.dict("os.environ", {"LLM_STREAM_TTS": "true", "LLM_ENABLE_TOOLS": "false"}), \
             patch("refatored.intent_router.classificar_mensagem_llm", return_value="conversation"), \
             patch.object(
                 modulo_router.llm_client,
                 "chamar_stream_frases",
                 side_effect=lambda **kw: iter(["Uma.", "Duas."]),
             ), \
             patch.object(modulo_router, "falar", side_effect=lambda t: falas.append(t)), \
             patch("refatored.speech_output.tts_manager.falar_em_stream") as audio:
            with modulo_router.modo_texto():
                resultado = modulo_router.intent_router.processar_mensagem(
                    "conta uma história de girassóis"
                )
        self.assertEqual(resultado["message"], "Uma. Duas.")
        self.assertEqual(falas, [])
        audio.assert_not_called()

    def test_resposta_vazia_nao_vira_mensagem(self):
        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "audio_control", "message": "", "success": True},
        ):
            self.assertIsNone(telegram_assistant.answer("111222333", "para"))

    def test_falha_no_roteador_devolve_desculpa_em_texto(self):
        with patch.object(
            modulo_router.intent_router, "processar_mensagem", side_effect=RuntimeError("boom")
        ):
            with self.assertLogs("refatored.telegram_assistant", level="ERROR"), patch.object(
                tb, "send_message"
            ) as envio:
                self.assertIsNone(telegram_assistant.answer("111222333", "acende a luz"))
        self.assertIn("problema", envio.call_args.args[1])

    def test_mensagem_vazia_nao_chama_o_roteador(self):
        with patch.object(modulo_router.intent_router, "processar_mensagem") as proc:
            self.assertIsNone(telegram_assistant.answer("111222333", "   "))
        proc.assert_not_called()

    def test_audio_ligado_manda_so_audio(self):
        # Com áudio ligado o texto não vai para o chat: fica só no log.
        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "time", "message": "São cinco da tarde.", "success": True},
        ), patch.object(telegram_voice, "speak_reply", return_value=True) as audio, patch.object(
            tb, "send_message"
        ) as envio, self.assertLogs("refatored.telegram_assistant", level="INFO") as logs:
            resposta = telegram_assistant.answer("111222333", "que horas são? me manda em áudio")
        self.assertIsNone(resposta)
        audio.assert_called_once_with("111222333", "São cinco da tarde.")
        envio.assert_not_called()
        self.assertIn("São cinco da tarde.", "\n".join(logs.output))

    def test_audio_que_falha_cai_para_texto(self):
        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "time", "message": "São cinco da tarde.", "success": True},
        ), patch.object(telegram_voice, "speak_reply", return_value=False), patch.object(
            tb, "send_message"
        ) as envio, self.assertLogs("refatored.telegram_assistant", level="WARNING"):
            telegram_assistant.answer("111222333", "que horas são? me manda em áudio")
        self.assertEqual(envio.call_args.args[1], "São cinco da tarde.")

    def test_sem_pedido_nao_manda_audio(self):
        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "time", "message": "São cinco.", "success": True},
        ), patch.object(telegram_voice, "speak_reply") as audio, patch.object(tb, "send_message"):
            telegram_assistant.answer("111222333", "que horas são?")
        audio.assert_not_called()


# ============================================================ ORDEM DA CADEIA
class ChainOrderTests(BaseVozTest):
    def test_assistant_e_o_ultimo_passo(self):
        from refatored import reminders

        reminders.register_telegram_commands()
        telegram_assistant.register()
        self.assertEqual(telegram_router.steps(), ["lembrete-confirmacao", "assistant"])

    def test_confirmacao_de_lembrete_responde_antes_da_conversa(self):
        from refatored import reminders

        reminders.register_telegram_commands()
        telegram_assistant.register()
        telegram_router.install()

        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "chat", "message": "Conversa livre.", "success": True},
        ) as proc, patch.object(tb, "send_message") as envio:
            resposta = telegram_router.handle_text("111222333", "já tomei")
        # Sem lembrete esperando, o passo de confirmação devolve None e a conversa assume.
        proc.assert_called_once()
        self.assertEqual(envio.call_args.args[1], "Conversa livre.")
        self.assertIsNone(resposta)

    def test_mensagem_livre_chega_ao_roteador_instalado(self):
        telegram_assistant.register()
        telegram_router.install()
        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "time", "message": "São cinco da tarde.", "success": True},
        ), patch.object(tb, "send_message") as envio:
            self.assertIsNone(telegram_router.handle_text("111222333", "que horas são?"))
        self.assertEqual(envio.call_args.args[1], "São cinco da tarde.")


# ============================================================ ATUALIZAÇÃO REAL
class UpdateFlowTests(BaseVozTest):
    def test_update_de_texto_responde_pelo_chat(self):
        telegram_assistant.register()
        telegram_router.install()
        update = {
            "update_id": 5,
            "message": {
                "message_id": 11,
                "from": {"id": 111222333, "is_bot": False},
                "chat": {"id": 111222333},
                "text": "que horas são?",
            },
        }
        with patch.object(
            modulo_router.intent_router,
            "processar_mensagem",
            return_value={"intent": "time", "message": "São cinco da tarde.", "success": True},
        ), patch.object(tb, "send_message") as resposta:
            tb.process_update(update)
        self.assertEqual(resposta.call_count, 1)
        self.assertEqual(resposta.call_args.args[1], "São cinco da tarde.")


if __name__ == "__main__":
    unittest.main()
