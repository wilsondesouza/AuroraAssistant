"""Roteador de texto livre do Telegram (F4.3): cadeia de passos e API de registro."""

import unittest
from unittest.mock import patch

from refatored import telegram_bot, telegram_router


class RouterTestCase(unittest.TestCase):
    def setUp(self):
        # A cadeia é global; cada teste começa com o quadro limpo.
        with telegram_router._lock_init():
            telegram_router._steps.clear()

    def tearDown(self):
        with telegram_router._lock_init():
            telegram_router._steps.clear()
        telegram_bot.register_text_handler(None)


class ChainTests(RouterTestCase):
    def test_primeiro_passo_que_responde_vence(self):
        chamadas = []

        def primeiro(chat_id, texto):
            chamadas.append("primeiro")
            return None

        def segundo(chat_id, texto):
            chamadas.append("segundo")
            return f"eco: {texto}"

        def terceiro(chat_id, texto):
            chamadas.append("terceiro")
            return "não deveria chegar aqui"

        telegram_router.register_step("um", primeiro)
        telegram_router.register_step("dois", segundo)
        telegram_router.register_step("tres", terceiro)

        self.assertEqual(telegram_router.handle_text("123", "oi"), "eco: oi")
        self.assertEqual(chamadas, ["primeiro", "segundo"])

    def test_passo_que_quebra_nao_derruba_a_cadeia(self):
        def quebrado(chat_id, texto):
            raise RuntimeError("boom")

        telegram_router.register_step("quebrado", quebrado)
        telegram_router.register_step("bom", lambda chat_id, texto: "aqui tudo bem")

        with self.assertLogs("refatored.telegram_router", level="ERROR"):
            self.assertEqual(telegram_router.handle_text("123", "oi"), "aqui tudo bem")

    def test_resposta_vazia_cai_para_o_proximo(self):
        telegram_router.register_step("vazio", lambda chat_id, texto: "   ")
        telegram_router.register_step("bom", lambda chat_id, texto: "ok")
        self.assertEqual(telegram_router.handle_text("123", "oi"), "ok")

    def test_texto_vazio_nao_chama_ninguem(self):
        chamou = []
        telegram_router.register_step("espiao", lambda c, t: chamou.append(t) or "x")
        self.assertIsNone(telegram_router.handle_text("123", "   "))
        self.assertEqual(chamou, [])

    def test_sem_passos_devolve_none(self):
        self.assertIsNone(telegram_router.handle_text("123", "bom dia"))

    def test_registro_por_nome_e_idempotente(self):
        telegram_router.register_step("mesmo", lambda c, t: "primeira")
        telegram_router.register_step("mesmo", lambda c, t: "segunda")
        self.assertEqual(telegram_router.steps(), ["mesmo"])
        self.assertEqual(telegram_router.handle_text("1", "x"), "segunda")

    def test_nome_vazio_e_recusado(self):
        with self.assertRaises(ValueError):
            telegram_router.register_step("  ", lambda c, t: "x")
        with self.assertRaises(ValueError):
            telegram_router.register_step("nome", "não é função")


class InstallTests(RouterTestCase):
    def test_install_registra_o_handler_de_texto(self):
        telegram_router.register_step("eco", lambda c, t: f"eco: {t}")
        self.assertTrue(telegram_router.install())
        self.assertIs(telegram_bot._text_handler, telegram_router.handle_text)
        self.assertEqual(telegram_bot._text_handler("123", "oi"), "eco: oi")


if __name__ == "__main__":
    unittest.main()
