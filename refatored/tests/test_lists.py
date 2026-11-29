"""Listas compartilhadas: normalização, dedupe, voz, Telegram e espelhamento HA.

Banco temporário real por teste; rede, HA e Telegram sempre mockados.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import lists, storage
from refatored.command_result import SpokenError


class ListsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()
        lists.ensure_lists()

    def tearDown(self):
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    def _itens(self, slug="compras"):
        return [item["item_text"] for item in lists.items(slug)]


# ============================================================ NORMALIZAÇÃO
class NormalizationTests(ListsTestCase):
    def test_acento_caixa_e_espaco_sao_equivalentes(self):
        self.assertEqual(lists.normalize_item("  O  Café  "), "cafe")
        self.assertEqual(lists.normalize_item("CAFÉ"), "cafe")
        self.assertEqual(lists.normalize_item("o café"), "cafe")

    def test_artigos_iniciais_sao_removidos(self):
        for forma in ("o leite", "a farinha", "uns ovos", "umas bananas"):
            self.assertFalse(lists.normalize_item(forma).split()[0] in lists._ARTIGOS)

    def test_apelidos_de_lista(self):
        self.assertEqual(lists.resolve_list("mercado"), "compras")
        self.assertEqual(lists.resolve_list("supermercado"), "compras")
        self.assertEqual(lists.resolve_list("afazeres"), "tarefas")
        self.assertEqual(lists.resolve_list(""), lists.DEFAULT_LIST)
        self.assertEqual(lists.resolve_list("inexistente"), lists.DEFAULT_LIST)

    def test_split_de_itens(self):
        self.assertEqual(
            lists.split_items("leite, pão e café"), ["leite", "pão", "café"]
        )
        self.assertEqual(lists.split_items("o leite"), ["leite"])
        self.assertEqual(lists.split_items(""), [])
        self.assertEqual(lists.split_items("leite; pão/pasta"), ["leite", "pão", "pasta"])

    def test_split_remove_duplicata_dentro_do_mesmo_comando(self):
        self.assertEqual(lists.split_items("leite e leite"), ["leite"])

    def test_split_respeita_limite_de_itens(self):
        muitos = ", ".join(f"item {i}" for i in range(50))
        self.assertEqual(len(lists.split_items(muitos)), lists.MAX_ITEMS_PER_COMMAND)

    def test_item_gigante_e_truncado(self):
        itens = lists.split_items("x" * 500)
        self.assertLessEqual(len(itens[0]), lists.MAX_ITEM_CHARS)


# ============================================================ OPERAÇÕES
class OperationsTests(ListsTestCase):
    def test_adicionar_e_listar(self):
        adicionados, repetidos = lists.add_items("compras", ["leite", "pão"])
        self.assertEqual(adicionados, ["leite", "pão"])
        self.assertEqual(repetidos, [])
        self.assertEqual(self._itens(), ["leite", "pão"])

    def test_duplicata_por_caixa_acento_e_artigo(self):
        lists.add_items("compras", ["Café"])
        adicionados, repetidos = lists.add_items("compras", ["o cafe"])
        self.assertEqual(adicionados, [])
        self.assertEqual(repetidos, ["Café"])

    def test_indice_unico_do_banco_protege_contra_corrida(self):
        lists.add_items("compras", ["leite"])
        with storage.transaction() as conn:
            lista_id = conn.execute("SELECT id FROM lists WHERE slug='compras'").fetchone()["id"]
            with self.assertRaises(Exception):
                conn.execute(
                    "INSERT INTO list_items (list_id, item_text, normalized_text, created_at)"
                    " VALUES (?, 'leite', 'leite', ?)",
                    (lista_id, storage.utc_now_iso()),
                )

    def test_item_marcado_permite_recompra(self):
        lists.add_items("compras", ["leite"])
        lists.check_items("compras", "leite")
        adicionados, repetidos = lists.add_items("compras", ["leite"])
        self.assertEqual(adicionados, ["leite"])
        self.assertEqual(repetidos, [])

    def test_remover_por_termo_parcial(self):
        lists.add_items("compras", ["leite integral", "pão"])
        removidos = lists.remove_items("compras", "leite")
        self.assertEqual(removidos, ["leite integral"])
        self.assertEqual(self._itens(), ["pão"])

    def test_remover_termo_inexistente(self):
        self.assertEqual(lists.remove_items("compras", "caviar"), [])

    def test_marcar_como_comprado(self):
        lists.add_items("compras", ["leite", "pão"])
        marcados = lists.check_items("compras", "leite")
        self.assertEqual(marcados, ["leite"])
        self.assertEqual(self._itens(), ["pão"])
        self.assertEqual(len(lists.items("compras", include_checked=True)), 2)

    def test_limpar_lista(self):
        lists.add_items("compras", ["leite", "pão"])
        self.assertEqual(lists.clear_list("compras"), 2)
        self.assertEqual(self._itens(), [])

    def test_listas_sao_independentes(self):
        lists.add_items("compras", ["leite"])
        lists.add_items("tarefas", ["consertar a torneira"])
        self.assertEqual(self._itens("compras"), ["leite"])
        self.assertEqual(self._itens("tarefas"), ["consertar a torneira"])

    def test_contagem(self):
        self.assertEqual(lists.count("compras"), 0)
        lists.add_items("compras", ["a", "b", "c"])
        self.assertEqual(lists.count("compras"), 3)

    def test_nome_de_lista_desconhecido_cai_na_padrao(self):
        """Fallback documentado: "lista de geladeira" vai para a lista padrão, e a
        resposta falada sempre diz em qual lista o item entrou."""
        adicionados, repetidos = lists.add_items("geladeira", ["x"])
        self.assertEqual(adicionados, ["x"])
        self.assertEqual(self._itens("compras"), ["x"])


# ============================================================ FORMATAÇÃO
class FormattingTests(ListsTestCase):
    def test_fala_de_lista_vazia(self):
        self.assertEqual(lists.speak_list("compras"), "A lista de compras está vazia.")

    def test_fala_com_um_item(self):
        lists.add_items("compras", ["leite"])
        self.assertEqual(
            lists.speak_list("compras"), "Na lista de compras tem um item: leite."
        )

    def test_fala_com_varios_itens_usa_numero_por_extenso(self):
        lists.add_items("compras", ["leite", "pão", "café"])
        frase = lists.speak_list("compras")
        self.assertIn("três itens", frase)
        self.assertIn("leite, pão e café", frase)
        self.assertNotIn("3", frase)

    def test_fala_resume_lista_longa(self):
        lists.add_items("compras", [f"item {i}" for i in range(15)])
        frase = lists.speak_list("compras")
        self.assertIn("quinze itens", frase)
        self.assertIn("e mais cinco", frase)

    def test_telegram_usa_caixas_e_marcados(self):
        lists.add_items("compras", ["leite", "pão"])
        lists.check_items("compras", "leite")
        texto = lists.format_for_telegram("compras")
        self.assertIn("🛒", texto)
        self.assertIn("☑ leite", texto)
        self.assertIn("☐ pão", texto)

    def test_telegram_lista_vazia(self):
        self.assertEqual(lists.format_for_telegram("tarefas"), "Lista de tarefas vazia.")

    def test_telegram_de_todas_as_listas(self):
        texto = lists.format_all_for_telegram()
        self.assertIn("compras", texto)
        self.assertIn("tarefas", texto)


# ============================================================ COMANDOS DE VOZ
class VoiceCommandTests(ListsTestCase):
    def test_adicionar_varios_itens(self):
        resposta = lists.parse_lists_local("coloca leite, pão e café na lista de compras")
        self.assertIn("três itens", resposta)
        self.assertEqual(self._itens(), ["leite", "pão", "café"])

    def test_adicionar_em_lista_de_tarefas(self):
        resposta = lists.parse_lists_local("adiciona consertar a torneira na lista de tarefas")
        self.assertIn("tarefas", resposta)
        self.assertEqual(self._itens("tarefas"), ["consertar a torneira"])

    def test_adicionar_com_nome_composto(self):
        lists.parse_lists_local("coloca sabão em pó na lista do mercado")
        self.assertEqual(self._itens(), ["sabão em pó"])

    def test_ler_lista(self):
        lists.add_items("compras", ["leite"])
        self.assertIn("leite", lists.parse_lists_local("o que tem na lista de compras?"))

    def test_ler_lista_generica(self):
        lists.add_items("compras", ["leite"])
        self.assertIn("leite", lists.parse_lists_local("lê a lista"))

    def test_remover_item(self):
        lists.add_items("compras", ["leite", "pão"])
        resposta = lists.parse_lists_local("tira o pão da lista")
        self.assertIn("pão", resposta)
        self.assertEqual(self._itens(), ["leite"])

    def test_remover_item_inexistente_avisa(self):
        resposta = lists.parse_lists_local("tira a caviar da lista")
        self.assertIn("Não achei", resposta)

    def test_limpar_lista(self):
        lists.add_items("compras", ["leite", "pão"])
        resposta = lists.parse_lists_local("limpa a lista de compras")
        self.assertIn("dois itens", resposta)
        self.assertEqual(self._itens(), [])

    def test_limpar_lista_ja_vazia(self):
        self.assertIn("já estava vazia", lists.parse_lists_local("zera a lista"))

    def test_contar_itens(self):
        lists.add_items("compras", ["leite", "pão"])
        self.assertIn("dois itens", lists.parse_lists_local("quantos itens tem na lista?"))

    def test_marcar_como_comprado_por_voz(self):
        lists.add_items("compras", ["leite"])
        resposta = lists.parse_lists_local("já comprei o leite")
        self.assertIn("leite", resposta)
        self.assertEqual(self._itens(), [])

    def test_duplicata_avisa_sem_adicionar_de_novo(self):
        lists.add_items("compras", ["leite"])
        resposta = lists.parse_lists_local("coloca leite na lista")
        self.assertIn("já está na lista", resposta)
        self.assertEqual(len(self._itens()), 1)

    # ---- Telegram -----------------------------------------------------------------
    def test_enviar_sem_telegram_configurado_devolve_erro_falado(self):
        with patch("refatored.telegram_bot.TELEGRAM_ENABLED", False):
            resposta = lists.parse_lists_local("manda a lista no telegram")
        self.assertIsInstance(resposta, SpokenError)

    def test_enviar_com_telegram(self):
        lists.add_items("compras", ["leite"])
        with patch("refatored.telegram_bot.TELEGRAM_ENABLED", True), patch(
            "refatored.telegram_bot.ALLOWED_CHAT_IDS", frozenset({"111"})
        ), patch("refatored.telegram_bot.send_message", return_value=True) as send:
            resposta = lists.parse_lists_local("manda a lista no telegram")
        self.assertIn("Mandei a lista", resposta)
        self.assertIn("leite", send.call_args[0][1])

    def test_falha_de_envio_nao_mente(self):
        with patch("refatored.telegram_bot.TELEGRAM_ENABLED", True), patch(
            "refatored.telegram_bot.ALLOWED_CHAT_IDS", frozenset({"111"})
        ), patch("refatored.telegram_bot.send_message", return_value=False):
            resposta = lists.parse_lists_local("manda a lista no telegram")
        self.assertIsInstance(resposta, SpokenError)

    # ---- não sequestrar outros domínios ------------------------------------------
    def test_nao_sequestra_musica_nem_casa(self):
        for frase in (
            "toca uma música",
            "acende a luz da sala",
            "desliga a tv do quarto",
            "que horas são",
            "anota que o gás acabou",   # Memória da Casa, não lista
        ):
            self.assertIsNone(lists.parse_lists_local(frase), frase)

    def test_mensagem_vazia(self):
        self.assertIsNone(lists.parse_lists_local(""))
        self.assertIsNone(lists.parse_lists_local("   "))


# ============================================================ TELEGRAM /lista
class TelegramCommandTests(ListsTestCase):
    def _cmd(self, args):
        return lists._cmd_lista("111", args, {})

    def test_uma_lista(self):
        lists.add_items("compras", ["leite"])
        texto = self._cmd("compras")
        self.assertIn("leite", texto)

    def test_todas_as_listas_sem_argumento(self):
        texto = self._cmd("")
        self.assertIn("compras", texto)
        self.assertIn("tarefas", texto)

    def test_adicionar_pelo_telegram(self):
        texto = self._cmd("add leite, pão")
        self.assertIn("Adicionei", texto)
        self.assertEqual(self._itens(), ["leite", "pão"])

    def test_adicionar_sem_itens_explica_o_formato(self):
        self.assertIn("/lista add", self._cmd("add"))

    def test_adicionar_repetido_avisa(self):
        lists.add_items("compras", ["leite"])
        self.assertIn("já estão", self._cmd("add leite"))

    def test_remover_pelo_telegram(self):
        lists.add_items("compras", ["leite", "pão"])
        texto = self._cmd("remover leite")
        self.assertIn("Tirei", texto)
        self.assertEqual(self._itens(), ["pão"])

    def test_limpar_pelo_telegram(self):
        lists.add_items("compras", ["leite"])
        self.assertIn("limpa", self._cmd("limpar compras").lower())

    def test_registro_do_comando_e_idempotente(self):
        from refatored import telegram_bot

        lists.register_telegram_commands()
        lists.register_telegram_commands()
        self.assertIn("lista", telegram_bot._command_handlers)


# ============================================================ ESPELHAMENTO HA
class HomeAssistantMirrorTests(ListsTestCase):
    def test_desativado_sem_configuracao(self):
        with patch.object(lists, "TODO_DEVICE", ""):
            self.assertFalse(lists._todo_device_is_valid())
        with patch.object(lists, "TODO_DEVICE", ""), patch(
            "refatored.home_assistant.executar_comando_ha"
        ) as executar:
            lists.add_items("compras", ["leite"])
        executar.assert_not_called()

    def test_entidade_fora_do_registro_e_recusada(self):
        with patch.object(lists, "TODO_DEVICE", "lista da cozinha"), patch(
            "refatored.home_assistant.DEVICE_REGISTRY", {}
        ):
            with self.assertLogs("refatored.lists", level="WARNING"):
                self.assertFalse(lists._todo_device_is_valid())

    def test_entidade_de_outro_dominio_e_recusada(self):
        registro = {"lista": {"entity_id": "switch.lista", "domain": "switch",
                              "allowed_actions": ["add_item"]}}
        with patch.object(lists, "TODO_DEVICE", "lista"), patch(
            "refatored.home_assistant.DEVICE_REGISTRY", registro
        ):
            with self.assertLogs("refatored.lists", level="WARNING"):
                self.assertFalse(lists._todo_device_is_valid())

    def test_entidade_todo_valida_espelha_em_thread(self):
        registro = {
            "lista de compras ha": {
                "entity_id": "todo.compras",
                "domain": "todo",
                "allowed_actions": ["add_item", "remove_item", "update_item"],
            }
        }
        with patch.object(lists, "TODO_DEVICE", "lista de compras ha"), patch(
            "refatored.home_assistant.DEVICE_REGISTRY", registro
        ), patch(
            "refatored.home_assistant.executar_comando_ha", return_value=(True, "ok")
        ) as executar, patch("refatored.lists.threading.Thread") as thread:
            lists.add_items("compras", ["leite"])
        # O trabalho foi delegado a uma thread (não bloqueia a resposta falada).
        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs.get("daemon"))

    def test_espelhamento_nao_acontece_para_lista_de_tarefas(self):
        with patch.object(lists, "TODO_LIST", "compras"), patch.object(
            lists, "TODO_DEVICE", "x"
        ), patch.object(lists, "_mirror_todo") as mirror:
            lists.add_items("tarefas", ["consertar a torneira"])
        mirror.assert_not_called()

    def test_resolver_comando_envia_o_item_para_dominio_todo(self):
        """A whitelist de data do HA precisa aceitar `item` em serviços todo.*"""
        from refatored import home_assistant

        registro = {
            "lista de compras ha": {
                "entity_id": "todo.compras",
                "domain": "todo",
                "allowed_actions": ["add_item"],
            }
        }
        with patch.object(home_assistant, "DEVICE_REGISTRY", registro):
            comando = home_assistant.resolver_comando(
                {"target_name": "lista de compras ha", "action": "add_item",
                 "parameters": {"item": "leite", "entity_id": "switch.hack"}}
            )
        self.assertEqual(comando["entity_id"], "todo.compras")
        self.assertEqual(comando["data"], {"item": "leite"})  # entity_id injetado é descartado


if __name__ == "__main__":
    unittest.main()
