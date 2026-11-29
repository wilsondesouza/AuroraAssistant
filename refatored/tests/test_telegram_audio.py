"""
Áudio recebido no Telegram (F4.4): transcrição → roteador → resposta em áudio.

Nada aqui faz rede nem decodifica som de verdade: `download_file` e `transcrever` são
substituídos. O que precisa ficar provado é o contrato — áudio entra, áudio sai; o
mesmo roteador do texto atende; e o que não dá para ouvir é dito, não engolido.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from refatored import (
    storage,
    telegram_assistant,
    telegram_audio,
    telegram_bot as tb,
    telegram_voice,
)

CHAT = "111222333"
TOKEN = "123456:AAFAKEtokenPARAtesteNAOusar"


class BaseAudioTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()

        self._originais = {
            "TELEGRAM_ENABLED": tb.TELEGRAM_ENABLED,
            "ALLOWED_CHAT_IDS": tb.ALLOWED_CHAT_IDS,
            "BOT_TOKEN": tb.BOT_TOKEN,
            "audio": tb._audio_handler,
            "texto": tb._text_handler,
        }
        tb.TELEGRAM_ENABLED = True
        tb.BOT_TOKEN = TOKEN
        tb.ALLOWED_CHAT_IDS = frozenset({CHAT})
        tb.register_audio_handler(None)
        tb.register_text_handler(None)

    def tearDown(self):
        for chave, valor in self._originais.items():
            if chave == "audio":
                tb.register_audio_handler(valor)
            elif chave == "texto":
                tb.register_text_handler(valor)
            else:
                setattr(tb, chave, valor)
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    @staticmethod
    def _midia(**extra):
        base = {"file_id": "AW1", "duration": 4, "mime_type": "audio/ogg"}
        base.update(extra)
        return base

    def _mensagem(self, midia=None):
        return {
            "message_id": 5,
            "from": {"id": int(CHAT), "is_bot": False},
            "chat": {"id": int(CHAT)},
            "voice": midia if midia is not None else self._midia(),
        }


# ============================================================ TRANSPORTE
class TransporteTests(BaseAudioTest):
    def test_audio_chega_no_handler_registrado(self):
        handler = Mock()
        tb.register_audio_handler(handler)
        tb.process_update({"update_id": 1, "message": self._mensagem()})
        handler.assert_called_once()
        chat_id, _mensagem, contexto = handler.call_args[0]
        self.assertEqual(chat_id, CHAT)
        self.assertEqual(contexto["media"]["file_id"], "AW1")

    def test_audio_sem_handler_nao_quebra_o_polling(self):
        with patch.object(tb, "send_message") as send:
            tb.process_update({"update_id": 1, "message": self._mensagem()})
        send.assert_not_called()

    def test_erro_no_handler_responde_e_nao_derruba(self):
        tb.register_audio_handler(Mock(side_effect=RuntimeError("boom")))
        with patch.object(tb, "send_message", return_value=True) as send:
            tb.process_update({"update_id": 1, "message": self._mensagem()})
        self.assertIn("áudio", send.call_args[0][1].lower())

    def test_download_usa_getfile_e_arquivo(self):
        sessao = Mock()
        sessao.get.return_value = Mock(status_code=200, content=b"OggS...")
        with patch.object(tb, "_api", return_value={"file_path": "voice/f1.oga",
                                                  "file_size": 7}) as api, patch.object(
            tb, "_get_session", return_value=sessao
        ):
            dados = tb.download_file("AW1")
        api.assert_called_once()
        self.assertEqual(api.call_args[0][0], "getFile")
        self.assertEqual(dados, b"OggS...")
        self.assertIn("voice/f1.oga", sessao.get.call_args[0][0])

    def test_download_recusa_arquivo_grande(self):
        with patch.object(tb, "_api", return_value={"file_path": "a.oga",
                                                   "file_size": 50 * 1024 * 1024}):
            self.assertIsNone(tb.download_file("AW1"))


# ============================================================ FLUXO
class FluxoTests(BaseAudioTest):
    def test_audio_vira_comando_e_resposta_em_audio(self):
        resposta = None
        entregas = []

        def passo(_chat_id, frase):
            entregas.append(frase)
            return "Timer de 10 minutos iniciado."

        from refatored import telegram_router

        with telegram_router._lock_init():
            telegram_router._steps.clear()
            telegram_router._steps.append(("teste", passo))
        try:
            with patch.object(tb, "download_file", return_value=b"OggS"), patch.object(
                telegram_audio, "transcrever", return_value=("marca um timer de 10 minutos", None)
            ), patch.object(telegram_audio, "_deve_responder_em_audio", return_value=True), patch.object(
                telegram_voice, "speak_reply", return_value=True
            ) as voz, patch.object(tb, "send_message") as texto:
                resposta = telegram_audio.handle_audio(
                    CHAT, self._mensagem(), {"chat_id": CHAT, "media": self._midia()}
                )
        finally:
            with telegram_router._lock_init():
                telegram_router._steps.clear()

        self.assertIsNone(resposta)
        self.assertEqual(entregas, ["marca um timer de 10 minutos"])
        self.assertEqual(voz.call_args[0][1], "Timer de 10 minutos iniciado.")
        texto.assert_not_called()

    def test_audio_sem_preferencia_responde_em_texto_quando_pediu(self):
        with patch.object(tb, "download_file", return_value=b"OggS"), patch.object(
            telegram_audio, "transcrever", return_value=("me responde só por texto, por favor", None)
        ), patch.object(telegram_voice, "set_enabled", return_value=True), patch.object(
            telegram_assistant, "entregar"
        ) as entregar, patch.object(
            telegram_assistant.telegram_router, "handle_text", return_value="ok"
        ):
            telegram_audio.handle_audio(
                CHAT, self._mensagem(), {"chat_id": CHAT, "media": self._midia()}
            )
        entregar.assert_called_once_with(CHAT, "ok", pedido="me responde só por texto, por favor")

    def test_transcricao_impossivel_avisa_em_texto(self):
        casos = {
            "sem_recognizer": "SpeechRecognition",
            "sem_ffmpeg": "ffmpeg",
            "vazio": "entender",
            "transcricao": "transcrever",
        }
        for erro, esperado in casos.items():
            with self.subTest(erro=erro):
                with patch.object(tb, "download_file", return_value=b"OggS"), patch.object(
                    telegram_audio, "transcrever", return_value=(None, erro)
                ), patch.object(tb, "send_message", return_value=True) as enviar:
                    telegram_audio.handle_audio(
                        CHAT, self._mensagem(), {"chat_id": CHAT, "media": self._midia()}
                    )
                self.assertIn(esperado, enviar.call_args[0][1])

    def test_audio_longo_demais_pede_por_escrito(self):
        longa = self._midia(duration=telegram_audio.MAX_DURACAO_SEGUNDOS + 5)
        with patch.object(tb, "send_message", return_value=True) as enviar, patch.object(
            telegram_audio, "transcrever"
        ) as transcrever:
            telegram_audio.handle_audio(
                CHAT, self._mensagem(longa), {"chat_id": CHAT, "media": longa}
            )
        transcrever.assert_not_called()
        self.assertIn("longo", enviar.call_args[0][1])

    def test_falha_de_download_avisa(self):
        with patch.object(tb, "download_file", return_value=None), patch.object(
            tb, "send_message", return_value=True
        ) as enviar:
            telegram_audio.handle_audio(
                CHAT, self._mensagem(), {"chat_id": CHAT, "media": self._midia()}
            )
        self.assertIn("baixar", enviar.call_args[0][1])


# ============================================================ MODALIDADE
class ModalidadeTests(BaseAudioTest):
    def test_sem_preferencia_espelha_audio(self):
        self.assertIsNone(telegram_voice.preferencia(CHAT))
        self.assertTrue(telegram_audio._deve_responder_em_audio(CHAT, "que horas são?"))

    def test_voz_ligada_responde_em_audio(self):
        telegram_voice.set_enabled(CHAT, True)
        self.assertTrue(telegram_audio._deve_responder_em_audio(CHAT, "oi"))

    def test_voz_desligada_responde_em_texto(self):
        telegram_voice.set_enabled(CHAT, False)
        self.assertFalse(telegram_audio._deve_responder_em_audio(CHAT, "oi"))

    def test_pedido_de_texto_vence(self):
        telegram_voice.set_enabled(CHAT, True)
        self.assertFalse(
            telegram_audio._deve_responder_em_audio(CHAT, "responde só por texto")
        )


# ============================================================ ENTREGA
class EntregaTests(BaseAudioTest):
    def test_audio_forcado_manda_voz(self):
        with telegram_assistant.responder_em_audio(True), patch.object(
            telegram_voice, "wants_audio", return_value=False
        ), patch.object(telegram_voice, "speak_reply", return_value=True) as voz, patch.object(
            tb, "send_message"
        ) as texto:
            telegram_assistant.entregar(CHAT, "Pronto, cancelei o timer.")
        voz.assert_called_once()
        texto.assert_not_called()

    def test_audio_forcado_cai_para_texto_se_a_voz_falhar(self):
        with telegram_assistant.responder_em_audio(True), patch.object(
            telegram_voice, "wants_audio", return_value=False
        ), patch.object(telegram_voice, "speak_reply", return_value=False), patch.object(
            tb, "send_message", return_value=True
        ) as texto:
            telegram_assistant.entregar(CHAT, "Pronto, cancelei o timer.")
        texto.assert_called_once()

    def test_fora_do_bloco_a_entrega_volta_ao_normal(self):
        telegram_voice.set_enabled(CHAT, False)
        with telegram_assistant.responder_em_audio(True):
            pass
        with patch.object(telegram_voice, "speak_reply") as voz, patch.object(
            tb, "send_message", return_value=True
        ) as texto:
            telegram_assistant.entregar(CHAT, "oi")
        voz.assert_not_called()
        texto.assert_called_once()


# ============================================================ INSTALAÇÃO
class InstalacaoTests(BaseAudioTest):
    def test_install_registra_o_handler(self):
        self.assertTrue(telegram_audio.install())
        self.assertIsNotNone(tb._audio_handler)

    def test_motor_disponivel_informa_o_que_falta(self):
        estado = telegram_audio.motor_disponivel()
        self.assertEqual(set(estado), {"recognizer", "ffmpeg"})

    def test_extensao_pelo_mime(self):
        self.assertEqual(telegram_audio._extensao({"mime_type": "audio/ogg"}), ".oga")
        self.assertEqual(telegram_audio._extensao({"file_name": "recado.mp3"}), ".mp3")
        self.assertEqual(telegram_audio._extensao({}), ".oga")


if __name__ == "__main__":
    unittest.main()
