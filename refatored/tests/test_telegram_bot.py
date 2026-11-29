"""Canal remoto: allowlist, processamento de updates, envio e vazamento de token.

Nenhum teste faz rede: `_api`/sessão são substituídos por mocks.
"""

import unittest
from unittest.mock import Mock, patch

from refatored import telegram_bot as tb

TOKEN = "123456:AAFAKEtokenPARAtesteNAOusar"


class BaseTelegramTest(unittest.TestCase):
    def setUp(self):
        tb._command_handlers.clear()
        tb._maintenance_hooks.clear()
        tb.register_text_handler(None)
        tb.register_callback_handler(None)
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
        tb._command_handlers.clear()
        tb._maintenance_hooks.clear()
        tb._offset = 0


# ============================================================ ALLOWLIST
class AllowlistTests(BaseTelegramTest):
    def test_lista_valida_com_espacos_e_separadores(self):
        self.assertEqual(
            tb.parse_allowed_chat_ids(" 123 , -456;789\n1011 "),
            frozenset({"123", "-456", "789", "1011"}),
        )

    def test_entradas_invalidas_sao_descartadas(self):
        with self.assertLogs("refatored.telegram_bot", level="WARNING"):
            resultado = tb.parse_allowed_chat_ids("123, abc, 456.7, , 789")
        self.assertEqual(resultado, frozenset({"123", "789"}))

    def test_lista_vazia(self):
        self.assertEqual(tb.parse_allowed_chat_ids(""), frozenset())
        self.assertEqual(tb.parse_allowed_chat_ids(None), frozenset())

    def test_is_allowed_aceita_int_e_string(self):
        self.assertTrue(tb.is_allowed(111222333))
        self.assertTrue(tb.is_allowed("111222333"))
        self.assertFalse(tb.is_allowed("999999999"))
        self.assertFalse(tb.is_allowed(None))
        self.assertFalse(tb.is_allowed("abc"))

    def test_chat_nao_autorizado_e_mascarado_no_log(self):
        self.assertEqual(tb._mask("111222333"), "***2333")
        self.assertEqual(tb._mask(""), "***")


# ============================================================ INICIALIZAÇÃO
class StartupTests(BaseTelegramTest):
    def test_desabilitado_nao_sobe_thread(self):
        with patch.object(tb, "TELEGRAM_ENABLED", False), patch.object(
            tb, "_ENABLED_FLAG", False
        ):
            self.assertFalse(tb.start())
        self.assertFalse(tb.is_running())

    def test_flag_ligada_sem_token_avisa_e_nao_sobe(self):
        with patch.object(tb, "TELEGRAM_ENABLED", False), patch.object(
            tb, "_ENABLED_FLAG", True
        ), patch.object(tb, "BOT_TOKEN", ""), patch.object(
            tb, "_poll_loop"
        ) as loop:
            with self.assertLogs("refatored.telegram_bot", level="WARNING"):
                self.assertFalse(tb.start())
        loop.assert_not_called()

    def test_allowlist_vazia_impede_subir(self):
        with patch.object(tb, "ALLOWED_CHAT_IDS", frozenset()), patch.object(
            tb, "_poll_loop"
        ) as loop:
            with self.assertLogs("refatored.telegram_bot", level="ERROR"):
                self.assertFalse(tb.start())
        loop.assert_not_called()


# ============================================================ ENVIO
class SendTests(BaseTelegramTest):
    def test_nao_envia_para_chat_fora_da_allowlist(self):
        with patch.object(tb, "_api") as api:
            self.assertFalse(tb.send_message("999", "oi"))
        api.assert_not_called()

    def test_envio_simples(self):
        with patch.object(tb, "_api", return_value={"message_id": 1}) as api:
            self.assertTrue(tb.send_message("111222333", "Oi, tudo bem?"))
        payload = api.call_args[0][1]
        self.assertEqual(payload["chat_id"], "111222333")
        self.assertEqual(payload["text"], "Oi, tudo bem?")
        self.assertFalse(payload["disable_notification"])

    def test_envio_silencioso(self):
        with patch.object(tb, "_api", return_value={}) as api:
            tb.send_message("111222333", "aviso", silent=True)
        self.assertTrue(api.call_args[0][1]["disable_notification"])

    def test_mensagem_longa_e_dividida(self):
        texto = "\n".join(f"item {i} da lista de compras" for i in range(400))
        with patch.object(tb, "_api", return_value={}) as api:
            self.assertTrue(tb.send_message("111222333", texto))
        self.assertGreater(api.call_count, 1)
        for chamada in api.call_args_list:
            self.assertLessEqual(len(chamada[0][1]["text"]), tb.MAX_MSG_CHARS)

    def test_botao_vai_apenas_na_ultima_parte(self):
        texto = "x" * (tb.MAX_MSG_CHARS + 50)
        markup = {"inline_keyboard": [[{"text": "Sim", "callback_data": "sim"}]]}
        with patch.object(tb, "_api", return_value={}) as api:
            tb.send_message("111222333", texto, reply_markup=markup)
        self.assertEqual(api.call_count, 2)
        self.assertNotIn("reply_markup", api.call_args_list[0][0][1])
        self.assertEqual(api.call_args_list[-1][0][1]["reply_markup"], markup)

    def test_texto_vazio_nao_envia(self):
        with patch.object(tb, "_api") as api:
            self.assertFalse(tb.send_message("111222333", "   "))
        api.assert_not_called()

    def test_split_respeita_quebra_de_linha(self):
        linhas = ["a" * 40 for _ in range(10)]
        partes = tb._split_message("\n".join(linhas), limit=100)
        self.assertTrue(all(len(p) <= 100 for p in partes))
        self.assertEqual("\n".join(partes).replace("\n", ""), "".join(linhas))

    def test_split_de_palavra_unica_gigante_nao_trava(self):
        partes = tb._split_message("z" * 250, limit=100)
        self.assertEqual(sum(len(p) for p in partes), 250)
        self.assertTrue(all(len(p) <= 100 for p in partes))


# ============================================================ SEGREDOS
class SecretLeakTests(BaseTelegramTest):
    def test_excecao_de_rede_nao_vaza_o_token_no_log(self):
        sessao = Mock()
        sessao.post.side_effect = RuntimeError(f"falha em https://api.telegram.org/bot{TOKEN}/sendMessage")
        with patch.object(tb, "_get_session", return_value=sessao), patch.object(
            tb.time, "sleep"
        ), self.assertLogs("refatored.telegram_bot", level="WARNING") as logs:
            self.assertFalse(tb.send_message("111222333", "oi"))
        texto = "\n".join(logs.output)
        self.assertNotIn(TOKEN, texto)
        self.assertIn("***", texto)


# ============================================================ UPDATES
class UpdateProcessingTests(BaseTelegramTest):
    def _mensagem(self, texto="oi", chat_id=111222333, is_bot=False):
        return {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "from": {"id": chat_id, "is_bot": is_bot},
                "chat": {"id": chat_id},
                "text": texto,
            },
        }

    def test_mensagem_autorizada_chama_text_handler(self):
        handler = Mock(return_value="resposta")
        tb.register_text_handler(handler)
        with patch.object(tb, "send_message", return_value=True) as send:
            tb.process_update(self._mensagem("coloca leite na lista"))
        handler.assert_called_once()
        self.assertEqual(send.call_args[0][1], "resposta")

    def test_mensagem_nao_autorizada_e_ignorada(self):
        handler = Mock()
        tb.register_text_handler(handler)
        with patch.object(tb, "send_message") as send:
            with self.assertLogs("refatored.telegram_bot", level="WARNING") as logs:
                tb.process_update(self._mensagem("desliga a luz", chat_id=999))
        handler.assert_not_called()
        send.assert_not_called()
        self.assertNotIn("desliga a luz", "\n".join(logs.output))  # conteúdo não vaza no log

    def test_mensagem_de_bot_e_ignorada(self):
        handler = Mock()
        tb.register_text_handler(handler)
        with patch.object(tb, "send_message"):
            tb.process_update(self._mensagem("oi", is_bot=True))
        handler.assert_not_called()

    def test_comando_registrado_com_argumentos(self):
        handler = Mock(return_value="lista enviada")
        tb.register_command("lista", handler)
        with patch.object(tb, "send_message", return_value=True) as send:
            tb.process_update(self._mensagem("/lista compras"))
        self.assertEqual(handler.call_args[0][1], "compras")
        self.assertEqual(send.call_args[0][1], "lista enviada")

    def test_comando_com_sufixo_do_bot(self):
        handler = Mock(return_value="ok")
        tb.register_command("lista", handler)
        with patch.object(tb, "send_message"):
            tb.process_update(self._mensagem("/lista@AuroraBot"))
        handler.assert_called_once()

    def test_comando_desconhecido_responde_educadamente(self):
        with patch.object(tb, "send_message", return_value=True) as send:
            tb.process_update(self._mensagem("/inexistente"))
        self.assertIn("Não conheço", send.call_args[0][1])

    def test_excecao_no_handler_nao_derruba_o_loop(self):
        handler = Mock(side_effect=RuntimeError("banco fora"))
        tb.register_text_handler(handler)
        with patch.object(tb, "send_message", return_value=True) as send:
            with self.assertLogs("refatored.telegram_bot", level="ERROR"):
                tb.process_update(self._mensagem("oi"))
        self.assertIn("Deu ruim", send.call_args[0][1])

    def test_update_sem_texto_e_ignorado(self):
        handler = Mock()
        tb.register_text_handler(handler)
        update = self._mensagem()
        update["message"].pop("text")
        with patch.object(tb, "send_message"):
            tb.process_update(update)
        handler.assert_not_called()

    # ---- botões inline: o caminho mais esquecido da allowlist ----
    def _callback(self, chat_id=111222333, data="apagar_luz", is_bot=False):
        return {
            "update_id": 2,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": chat_id, "is_bot": is_bot},
                "message": {"message_id": 11, "chat": {"id": chat_id}},
                "data": data,
            },
        }

    def test_callback_autorizado_responde_e_fecha_o_botao(self):
        handler = Mock(return_value="Apaguei a luz da sala.")
        tb.register_callback_handler(handler)
        with patch.object(tb, "answer_callback", return_value=True) as answer, patch.object(
            tb, "send_message", return_value=True
        ) as send:
            tb.process_update(self._callback())
        handler.assert_called_once()
        answer.assert_called_once()
        self.assertIn("Apaguei", send.call_args[0][1])

    def test_callback_de_chat_nao_autorizado_nao_faz_nada(self):
        handler = Mock(return_value="Apaguei a luz da sala.")
        tb.register_callback_handler(handler)
        with patch.object(tb, "answer_callback") as answer, patch.object(
            tb, "send_message"
        ) as send:
            with self.assertLogs("refatored.telegram_bot", level="WARNING"):
                tb.process_update(self._callback(chat_id=999))
        handler.assert_not_called()
        send.assert_not_called()
        answer.assert_not_called()


# ============================================================ POLLING
class PollingTests(BaseTelegramTest):
    def test_offset_avanca_e_updates_sao_processados(self):
        updates = [
            {"update_id": 10, "message": {"chat": {"id": 111222333}, "from": {"id": 111222333}, "text": "a"}},
            {"update_id": 11, "message": {"chat": {"id": 111222333}, "from": {"id": 111222333}, "text": "b"}},
        ]
        with patch.object(tb, "_api", return_value=updates) as api, patch.object(
            tb, "process_update"
        ) as process:
            self.assertEqual(tb._poll_once(timeout=1), 2)
        process.assert_called()
        # o offset enviado é o anterior (0); a confirmação só avança depois de processar
        self.assertEqual(api.call_args[0][1]["offset"], 0)
        self.assertEqual(tb._offset, 12)

    def test_falha_da_api_nao_avanca_offset(self):
        tb._offset = 5
        with patch.object(tb, "_api", return_value=None):
            self.assertEqual(tb._poll_once(timeout=1), 0)
        self.assertEqual(tb._offset, 5)

    def test_hooks_de_manutencao_isolam_falhas(self):
        bom = Mock()
        ruim = Mock(side_effect=RuntimeError("outbox quebrada"))
        tb.add_maintenance_hook(bom)
        tb.add_maintenance_hook(ruim)
        with self.assertLogs("refatored.telegram_bot", level="ERROR"):
            tb._run_maintenance()
        bom.assert_called_once()

    def test_registro_do_mesmo_hook_duas_vezes_nao_duplica(self):
        hook = Mock()
        tb.add_maintenance_hook(hook)
        tb.add_maintenance_hook(hook)
        self.assertEqual(tb._maintenance_hooks.count(hook), 1)


if __name__ == "__main__":
    unittest.main()
