"""Recados e anúncios familiares: mapa de moradores, banco, parsers, entrega e Telegram.

Banco temporário real por teste. Telegram, notifier, earcons e HA sempre mockados.
"""

import json
import time
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import family_messages as fm
from refatored import storage
from refatored.command_result import SpokenError

FAMILY_FIXTURE = {
    "members": {
        "joao": {
            "name": "João",
            "article": "o",
            "aliases": ["joão", "joãozinho", "jão"],
            "telegram_chat_id": "111",
            "person_entity": "person.joao",
        },
        "maria": {
            "name": "Maria",
            "article": "a",
            "aliases": ["mariazinha"],
            "telegram_chat_id": "",
            "person_entity": "person.maria",
        },
    }
}


class FamilyTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        self._file_original = fm.FAMILY_FILE
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()
        fm.ensure_messages()

        self.family_file = Path(self._tmp.name) / "family.json"
        self.family_file.write_text(json.dumps(FAMILY_FIXTURE), encoding="utf-8")
        fm.FAMILY_FILE = self.family_file
        fm._cache.update({"stamp": None, "path": None, "members": {}})

    def tearDown(self):
        fm.FAMILY_FILE = self._file_original
        fm._cache.update({"stamp": None, "path": None, "members": {}})
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    def _recado(self, destinatario="joao", texto="a chave do carro está no gancho", **kwargs):
        return fm.create(destinatario, texto, **kwargs)


# ============================================================ MAPA DE MORADORES
class MembersTests(FamilyTestCase):
    def test_carrega_nome_e_aliases(self):
        membros = fm.load_members()
        self.assertEqual(membros["joao"]["name"], "João")
        self.assertIn("jao", membros["joao"]["aliases"])

    def test_resolve_por_apelido_acento_e_caixa(self):
        for termo in ("João", "joao", "JOÃO", "jão", "joãozinho"):
            self.assertEqual(fm.resolve_member(termo)["slug"], "joao", termo)

    def test_resolve_desconhecido(self):
        self.assertIsNone(fm.resolve_member("carlos"))
        self.assertIsNone(fm.resolve_member(""))

    def test_acha_morador_pela_entidade_person(self):
        self.assertEqual(fm.member_by_person_entity("person.joao")["slug"], "joao")
        self.assertIsNone(fm.member_by_person_entity("person.estranho"))
        self.assertIsNone(fm.member_by_person_entity(""))

    def test_arquivo_ausente_nao_quebra(self):
        fm.FAMILY_FILE = Path(self._tmp.name) / "nao_existe.json"
        self.assertEqual(fm.load_members(), {})
        self.assertEqual(fm.display_name("joao"), "Joao")

    def test_arquivo_invalido_nao_quebra(self):
        self.family_file.write_text("{ isso não é json", encoding="utf-8")
        fm._cache.update({"stamp": None, "path": None, "members": {}})
        with self.assertLogs("refatored.family_messages", level="WARNING"):
            self.assertEqual(fm.load_members(), {})

    def test_cache_invalida_quando_o_arquivo_muda(self):
        self.assertEqual(fm.load_members()["joao"]["name"], "João")
        alterado = {"members": {"joao": {"name": "João Pedro"}}}
        time.sleep(0.01)
        self.family_file.write_text(json.dumps(alterado), encoding="utf-8")
        self.assertEqual(fm.load_members()["joao"]["name"], "João Pedro")

    def test_display_name_usa_o_mapa(self):
        self.assertEqual(fm.display_name("joao"), "João")
        self.assertEqual(fm.display_name("carlos"), "Carlos")

    def test_self_identity_sem_configuracao(self):
        with patch.object(fm, "SELF", ""):
            self.assertEqual(fm.self_identity()["name"], fm.DEFAULT_SENDER)

    def test_self_identity_com_morador_configurado(self):
        with patch.object(fm, "SELF", "joao"):
            self.assertEqual(fm.self_identity()["name"], "João")

    def test_self_identity_com_nome_livre(self):
        with patch.object(fm, "SELF", "carlos"):
            self.assertEqual(fm.self_identity()["name"], "Carlos")


# ============================================================ CRIAÇÃO
class CreateTests(FamilyTestCase):
    def test_grava_recado(self):
        registro = self._recado()
        self.assertIsNotNone(registro["id"])
        self.assertEqual(registro["recipient"], "João")
        self.assertEqual(registro["content"], "A chave do carro está no gancho")
        self.assertEqual(registro["status"], "pending")
        self.assertEqual(fm.count_pending(), 1)

    def test_remetente_padrao(self):
        registro = self._recado()
        self.assertEqual(registro["sender"], fm.DEFAULT_SENDER)

    def test_remetente_configurado(self):
        with patch.object(fm, "SELF", "maria"):
            registro = self._recado()
        self.assertEqual(registro["sender"], "Maria")

    def test_remetente_explicito(self):
        registro = self._recado(sender="maria")
        self.assertEqual(registro["sender"], "Maria")

    def test_conteudo_capitalizado_e_sem_pontas(self):
        registro = self._recado(texto="  ...o bolo está no forno!!  ")
        self.assertEqual(registro["content"], "O bolo está no forno")

    def test_conteudo_vazio_recusado(self):
        self.assertIsNone(self._recado(texto="   "))
        self.assertEqual(fm.count_pending(), 0)

    def test_conteudo_truncado(self):
        registro = self._recado(texto="x" * (fm.MAX_CONTENT_CHARS + 100))
        self.assertLessEqual(len(registro["content"]), fm.MAX_CONTENT_CHARS)

    def test_destinatario_sem_mapa_usa_o_nome_falado(self):
        registro = self._recado(destinatario="carlos")
        self.assertEqual(registro["recipient"], "Carlos")
        self.assertIsNone(registro["member"])

    def test_limite_de_pendentes_por_pessoa(self):
        with patch.object(fm, "MAX_PENDING", 2):
            self.assertIsNotNone(self._recado())
            self.assertIsNotNone(self._recado())
            self.assertIsNone(self._recado())
        self.assertEqual(fm.count_pending(), 2)

    def test_cria_sem_banco_devolve_none(self):
        with patch.object(fm.storage, "ensure_schema", return_value=False):
            self.assertIsNone(self._recado())


class ForwardTests(FamilyTestCase):
    def test_encaminha_quando_pedido_e_ha_chat(self):
        with patch("refatored.telegram_bot.send_message", return_value=True) as send:
            registro = self._recado(forward=True)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], "111")
        self.assertTrue(registro["forwarded"])
        self.assertEqual(fm.get(registro["id"])["status"], "delivered")
        self.assertEqual(fm.get(registro["id"])["delivery_channel"], "telegram")

    def test_nao_encaminha_sem_chat_mapeado(self):
        with patch("refatored.telegram_bot.send_message") as send:
            registro = self._recado(destinatario="maria", forward=True)
        send.assert_not_called()
        self.assertFalse(registro["forwarded"])
        self.assertEqual(registro["status"], "pending")

    def test_falha_no_telegram_mantem_pendente(self):
        with patch("refatored.telegram_bot.send_message", return_value=False):
            with self.assertLogs("refatored.family_messages", level="WARNING"):
                registro = self._recado(forward=True)
        self.assertFalse(registro["forwarded"])
        self.assertEqual(fm.count_pending(), 1)

    def test_excecao_no_telegram_nao_perde_o_recado(self):
        with patch("refatored.telegram_bot.send_message", side_effect=RuntimeError("boom")):
            with self.assertLogs("refatored.family_messages", level="ERROR"):
                registro = self._recado(forward=True)
        self.assertEqual(fm.count_pending(), 1)
        self.assertIsNotNone(registro)

    def test_padrao_de_fabrica_encaminha(self):
        # F4.4: sem variável no .env, recado endereçado já sai como mensagem.
        self.assertTrue(fm.FORWARD_DEFAULT)

    def test_padrao_nao_encaminha(self):
        with patch.object(fm, "FORWARD_DEFAULT", False), patch(
            "refatored.telegram_bot.send_message"
        ) as send:
            self._recado()
        send.assert_not_called()

    def test_padrao_encaminha_quando_configurado(self):
        with patch.object(fm, "FORWARD_DEFAULT", True), patch(
            "refatored.telegram_bot.send_message", return_value=True
        ) as send:
            self._recado()
        send.assert_called_once()


# ============================================================ RECADOS POR PESSOA (F4.4)
class RecadosPorPessoaTests(FamilyTestCase):
    """Opção A: cada um vê os seus (recebidos e enviados); a casa só com `/recados todos`."""

    def setUp(self):
        super().setUp()
        # Maria ganha um chat próprio neste cenário (o fixture a deixa sem celular).
        from refatored import identity

        self.identity = identity
        self.familia = {
            "members": {
                "joao": {
                    "name": "João", "article": "o", "aliases": ["joão"],
                    "telegram_chat_id": "111", "person_entity": "person.joao",
                },
                "maria": {
                    "name": "Maria", "article": "a", "aliases": ["maria"],
                    "telegram_chat_id": "222", "person_entity": "person.maria",
                },
            }
        }
        self.family_file.write_text(json.dumps(self.familia), encoding="utf-8")
        fm._cache.update({"stamp": None, "path": None, "members": {}})

        from refatored import telegram_bot as tb

        self.tb = tb
        self._originais_tb = {
            "TELEGRAM_ENABLED": tb.TELEGRAM_ENABLED,
            "ALLOWED_CHAT_IDS": tb.ALLOWED_CHAT_IDS,
            "BOT_TOKEN": tb.BOT_TOKEN,
        }
        tb.TELEGRAM_ENABLED = True
        tb.BOT_TOKEN = "123456:AAFAKEtokenPARAtesteNAOusar"
        tb.ALLOWED_CHAT_IDS = frozenset({"111", "222"})
        tb._command_handlers.clear()
        fm.register_telegram_commands()

    def tearDown(self):
        for chave, valor in self._originais_tb.items():
            setattr(self.tb, chave, valor)
        self.tb._command_handlers.clear()
        super().tearDown()

    def _recado_da_maria_para_joao(self):
        """Maria escreve no chat dela; a entrega no chat do João é o que se observa."""
        enviados = []

        def send(chat_id, texto, **_):
            enviados.append((str(chat_id), texto))
            return True

        with patch.object(self.tb, "send_message", side_effect=send):
            with self.identity.chat_context("222"):
                fala = fm.parse_family_local("deixa um recado pro João: lembra de tomar água")
        return fala, enviados

    # ---------------------------------------------------------------- entrega
    def test_recado_enderecado_chega_como_mensagem_so_para_o_destinatario(self):
        fala, enviados = self._recado_da_maria_para_joao()
        self.assertIn("mandei no Telegram", fala)
        self.assertEqual([chat for chat, _ in enviados], ["111"])
        texto = enviados[0][1]
        self.assertIn("Recado de Maria", texto)
        self.assertIn("Lembra de tomar água", texto)

    def test_recado_entregue_sai_da_caixa_de_pendentes(self):
        self._recado_da_maria_para_joao()
        self.assertEqual(fm.pending("joao"), [])
        self.assertEqual(fm.recebidos("maria"), [])

    def test_recado_sem_chat_mapeado_continua_esperando(self):
        with patch.object(self.tb, "send_message", return_value=True) as send:
            with self.identity.chat_context("222"):
                fala = fm.parse_family_local("deixa um recado pra Ana: chegou encomenda")
        self.assertIn("esperando aqui", fala)
        send.assert_not_called()

    # ---------------------------------------------------------------- dono
    def test_recado_do_telegram_guarda_o_chat_de_quem_criou(self):
        self._recado_da_maria_para_joao()
        registro = fm.get(1)
        self.assertEqual(registro["owner_chat_id"], "222")
        self.assertEqual(registro["sender"], "Maria")

    def test_recado_da_voz_continua_sem_dono(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.parse_family_local("deixa um recado pro João: a chave está no gancho")
        registro = fm.get(1)
        self.assertIsNone(registro["owner_chat_id"])

    # ---------------------------------------------------------------- listagem
    def _cmd(self, chat, args=""):
        with patch.object(self.tb, "send_message", return_value=True):
            with self.identity.chat_context(chat):
                return self.tb._command_handlers["recados"](chat, args, {})

    def test_caixa_do_joao_mostra_o_dele(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        texto = self._cmd("111")
        self.assertIn("Recados pra você", texto)
        self.assertIn("O bolo está no forno", texto)

    def test_caixa_da_maria_mostra_o_que_ela_mandou(self):
        self._recado_da_maria_para_joao()
        texto = self._cmd("222")
        self.assertIn("Que você mandou", texto)
        self.assertIn("Lembra de tomar água", texto)
        self.assertIn("entregue", texto)
        self.assertNotIn("Recados pra você", texto)

    def test_terceiro_nao_ve_recado_alheio(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        texto = self._cmd("222")   # Maria é a autora: vê porque mandou
        self.assertIn("O bolo está no forno", texto)

        fm._cache.update({"stamp": None, "path": None, "members": {}})
        familia = {"members": {
            "joao": {"name": "João", "telegram_chat_id": "111"},
            "maria": {"name": "Maria", "telegram_chat_id": "222"},
            "ana": {"name": "Ana", "telegram_chat_id": "333"},
        }, }
        self.family_file.write_text(json.dumps(familia), encoding="utf-8")
        fm._cache.update({"stamp": None, "path": None, "members": {}})
        self.tb.ALLOWED_CHAT_IDS = frozenset({"111", "222", "333"})
        texto_ana = self._cmd("333")
        self.assertNotIn("O bolo está no forno", texto_ana)

    def test_recados_todos_mostra_a_casa(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        texto = self._cmd("222", "todos")
        self.assertIn("visão da casa", texto)
        self.assertIn("O bolo está no forno", texto)

    def test_nao_da_pra_pedir_recado_de_outra_pessoa_pelo_nome(self):
        texto = self._cmd("222", "pro joao")
        self.assertIn("não são meus pra mostrar", texto)

    def test_pedir_o_proprio_nome_funciona(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("maria", "chegou encomenda", sender="João", forward=False)
        self.assertIn("Chegou encomenda", self._cmd("222", "pro maria"))

    # ---------------------------------------------------------------- ações
    def test_autor_nao_conclui_recado_do_outro(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        texto = self._cmd("222", "feito 1")
        self.assertIn("quem recebeu", texto)
        self.assertEqual(fm.get(1)["status"], "pending")

    def test_destinatario_conclui(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        self.assertIn("marcado como entregue", self._cmd("111", "feito 1"))
        self.assertEqual(fm.get(1)["status"], "delivered")

    def test_terceiro_nao_acha_o_id(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        self.assertIn("Não achei", self._cmd("222", "feito 9"))

    def test_contagem_do_status_e_por_pessoa(self):
        with patch.object(self.tb, "send_message", return_value=True):
            fm.create("joao", "o bolo está no forno", sender="Maria", forward=False)
        self.assertEqual(fm.count_pending(owner="111"), 1)
        self.assertEqual(fm.count_pending(owner="222"), 0)
        self.assertEqual(fm.count_pending(), 1)   # casa/CLI vê tudo


# ============================================================ PARSER DE CRIAÇÃO
class CreateParserTests(FamilyTestCase):
    def _criar(self, frase):
        with patch("refatored.telegram_bot.send_message", return_value=True):
            return fm.parse_family_local(frase)

    def test_forma_com_recado_pro(self):
        # F4.4: João tem chat mapeado → o recado sai como mensagem na hora.
        fala = self._criar("deixa um recado pro João: a chave está no gancho")
        self.assertIn("mandei no Telegram", fala)
        self.assertEqual(fm.pending(), [])

    def test_recado_para_quem_nao_tem_chat_fica_pendente(self):
        fala = self._criar("deixa um recado pra Maria: o almoço tá no forno")
        self.assertIn("esperando aqui", fala)
        self.assertEqual(fm.pending()[0]["recipient"], "Maria")

    def test_forma_dizendo_que(self):
        self._criar("deixa um recado pra Maria dizendo que o almoço tá no forno")
        self.assertEqual(fm.pending()[0]["content"], "O almoço tá no forno")

    def test_forma_curta_recado_pro(self):
        self._criar("recado pro joao: o cachorro já comeu")
        conn = storage.connect()
        try:
            linha = conn.execute(
                "SELECT * FROM family_messages ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(linha["recipient"], "João")
        self.assertEqual(linha["content"], "O cachorro já comeu")

    def test_forma_avisa_a_pessoa_que(self):
        self._criar("avisa a Maria que o pacote chegou")
        self.assertEqual(fm.pending()[0]["content"], "O pacote chegou")

    def test_pede_telegram_e_limpa_o_conteudo(self):
        with patch("refatored.telegram_bot.send_message", return_value=True) as send:
            fala = fm.parse_family_local("deixa um recado pro João no telegram que a conta foi paga")
        send.assert_called_once()
        self.assertIn("mandei no Telegram", fala)
        self.assertEqual(fm.pending(), [])  # entregue na hora

    def test_pede_telegram_que_falha_avisa_na_fala(self):
        with patch("refatored.telegram_bot.send_message", return_value=False):
            fala = fm.parse_family_local("deixa um recado pro João pelo zap que a conta foi paga")
        self.assertIn("não consegui mandar no Telegram", fala)
        self.assertEqual(fm.count_pending(), 1)

    def test_recado_sem_conteudo_pede_explicacao(self):
        fala = fm.parse_family_local("deixa um recado pro João")
        self.assertIsInstance(fala, SpokenError)

    def test_destinatario_desconhecido_ainda_funciona(self):
        self._criar("deixa um recado pro Carlos que o portão ficou aberto")
        self.assertEqual(fm.pending()[0]["recipient"], "Carlos")

    def test_lista_continua_sendo_lista(self):
        self.assertIsNone(fm.parse_family_local("coloca leite na lista"))

    def test_memoria_sem_recado_nao_e_sequestrada(self):
        self.assertIsNone(fm.parse_family_local("anota que o gás fica no armário"))
        self.assertIsNone(fm.parse_family_local("me lembra que o gás fica no armário"))

    def test_frase_vazia(self):
        self.assertIsNone(fm.parse_family_local(""))
        self.assertIsNone(fm.parse_family_local("   "))


# ============================================================ ENTREGA
class DeliveryTests(FamilyTestCase):
    def test_sem_recados(self):
        fala, entregues = fm.deliver()
        self.assertIn("nenhum recado", fala)
        self.assertEqual(entregues, [])

    def test_um_recado_com_remetente(self):
        self._recado(sender="maria")
        fala, entregues = fm.deliver()
        self.assertEqual(len(entregues), 1)
        self.assertIn("Tem um recado pra João, da Maria", fala)
        self.assertIn("chave do carro está no gancho", fala)

    def test_remetente_generico_nao_e_dito(self):
        self._recado()
        fala, _ = fm.deliver()
        self.assertIn("Tem um recado pra João: A chave", fala)
        self.assertNotIn("alguém", fala)

    def test_varios_recados_narrados(self):
        self._recado(texto="a chave está no gancho")
        self._recado(destinatario="maria", texto="o almoço tá no forno")
        fala, entregues = fm.deliver()
        self.assertEqual(len(entregues), 2)
        self.assertIn("Tem dois recados", fala)
        self.assertIn("O primeiro é", fala)
        self.assertIn("O segundo é", fala)

    def test_respeita_limite_de_fala(self):
        with patch.object(fm, "MAX_SPOKEN", 2):
            for indice in range(4):
                self._recado(texto=f"recado numero {indice}")
            fala, entregues = fm.deliver()
        self.assertEqual(len(entregues), 2)
        self.assertIn("E tem mais esperando", fala)

    def test_entrega_marca_como_lido(self):
        self._recado()
        fm.deliver()
        self.assertEqual(fm.count_pending(), 0)
        registro = fm.get(1)
        self.assertEqual(registro["status"], "delivered")
        self.assertEqual(registro["delivery_channel"], "voice")
        self.assertIsNotNone(registro["delivered_at"])

    def test_segunda_entrega_nao_repete(self):
        self._recado()
        fm.deliver()
        fala, entregues = fm.deliver()
        self.assertEqual(entregues, [])
        self.assertIn("nenhum recado", fala)

    def test_entrega_filtrada_por_destinatario(self):
        self._recado(destinatario="joao")
        self._recado(destinatario="maria", texto="o bolo está no forno")
        fala, entregues = fm.deliver(recipient="joao")
        self.assertEqual(len(entregues), 1)
        self.assertIn("chave do carro", fala)
        self.assertNotIn("bolo", fala)
        self.assertEqual(fm.count_pending("maria"), 1)

    def test_entrega_filtrada_sem_recados(self):
        fala, _ = fm.deliver(recipient="maria")
        self.assertIn("pra Maria", fala)

    def test_pergunta_entrega_tudo_quando_nao_se_sabe_quem_fala(self):
        with patch.object(fm, "SELF", ""):
            self._recado(destinatario="joao")
            self._recado(destinatario="maria", texto="o bolo está no forno")
            fala = fm.parse_family_local("tem recado pra mim?")
        self.assertIn("pra João", fala)
        self.assertIn("pra Maria", fala)
        self.assertEqual(fm.count_pending(), 0)

    def test_pergunta_filtra_quando_o_morador_esta_configurado(self):
        self._recado(destinatario="joao")
        self._recado(destinatario="maria", texto="o bolo está no forno")
        with patch.object(fm, "SELF", "joao"):
            fala = fm.parse_family_local("tem recado pra mim?")
        self.assertIn("chave do carro", fala)
        self.assertNotIn("bolo", fala)
        self.assertEqual(fm.count_pending("maria"), 1)

    def test_pergunta_com_nome_explicito(self):
        self._recado(destinatario="maria", texto="o bolo está no forno")
        fala = fm.parse_family_local("tem recado pra Maria?")
        self.assertIn("bolo", fala)


# ============================================================ CANCELAMENTO
class CancelTests(FamilyTestCase):
    def test_cancelar_por_pessoa(self):
        self._recado(destinatario="joao")
        self._recado(destinatario="maria", texto="o bolo está no forno")
        fala = fm.parse_family_local("apaga o recado pro João")
        self.assertIn("Apaguei o recado", fala)
        self.assertEqual(fm.count_pending("joao"), 0)
        self.assertEqual(fm.count_pending("maria"), 1)

    def test_cancelar_todos(self):
        self._recado()
        self._recado(destinatario="maria", texto="o bolo")
        fala = fm.parse_family_local("apaga todos os recados")
        self.assertIn("2 recados", fala)
        self.assertEqual(fm.count_pending(), 0)

    def test_cancelar_sem_recados(self):
        self.assertIn("Não tem nenhum recado", fm.parse_family_local("apaga os recados"))
        self.assertIn("Não tem nenhum recado", fm.parse_family_local("apaga o recado pro João"))

    def test_cancel_de_ja_entregue(self):
        self._recado()
        fm.deliver()
        self.assertIsNone(fm.cancel(1))

    def test_marcar_entregue_duas_vezes(self):
        self._recado()
        self.assertTrue(fm.mark_delivered(1))
        self.assertFalse(fm.mark_delivered(1))


# ============================================================ ANÚNCIO
class AnnounceTests(FamilyTestCase):
    def test_anuncia_e_fala(self):
        with patch("refatored.notifier.notify", return_value="sent") as notify, patch(
            "refatored.audio_manager.play_earcon", return_value=True
        ) as earcon:
            fala = fm.announce("o jantar está pronto")
        self.assertEqual(fala, "Anunciei.")
        self.assertEqual(notify.call_args.args[0], "O jantar está pronto")
        earcon.assert_called_once_with(fm.ANNOUNCE_EARCON, blocking=True)

    def test_anuncio_nao_grava_recado(self):
        with patch("refatored.notifier.notify", return_value="sent"), patch(
            "refatored.audio_manager.play_earcon", return_value=True
        ):
            fm.announce("o jantar está pronto")
        self.assertEqual(fm.count_pending(), 0)

    def test_anuncio_vazio(self):
        self.assertIsInstance(fm.announce("  "), SpokenError)

    def test_anuncio_suprimido_vira_erro_falado(self):
        with patch("refatored.notifier.notify", return_value="suppressed_night"), patch(
            "refatored.audio_manager.play_earcon", return_value=False
        ):
            self.assertIsInstance(fm.announce("o jantar está pronto"), SpokenError)

    def test_anuncio_com_aurora_na_frente(self):
        with patch("refatored.notifier.notify", return_value="sent") as notify, patch(
            "refatored.audio_manager.play_earcon", return_value=True
        ):
            fm.parse_family_local("aurora, anuncia que a reunião começou")
        self.assertEqual(notify.call_args.args[0], "A reunião começou")

    def test_avisa_todo_mundo_tambem_e_anuncio(self):
        with patch("refatored.notifier.notify", return_value="sent") as notify, patch(
            "refatored.audio_manager.play_earcon", return_value=True
        ):
            fala = fm.parse_family_local("avisa todo mundo que a reunião começou")
        self.assertEqual(fala, "Anunciei.")
        notify.assert_called_once()

    def test_anuncio_manda_no_telegram(self):
        with patch("refatored.notifier.notify", return_value="sent") as notify, patch(
            "refatored.audio_manager.play_earcon", return_value=True
        ):
            fm.announce("o jantar está pronto")
        self.assertIn("📣", notify.call_args.kwargs["telegram_text"])


# ============================================================ PRESENÇA
class PresenceTests(FamilyTestCase):
    def test_entrega_na_chegada(self):
        self._recado(destinatario="joao")
        with patch("refatored.notifier.notify", return_value="sent") as notify:
            fala = fm.deliver_for_presence("person.joao")
        self.assertIn("chave do carro", fala)
        notify.assert_called_once()
        self.assertEqual(fm.count_pending(), 0)

    def test_sem_recado_nao_fala(self):
        with patch("refatored.notifier.notify") as notify:
            self.assertIsNone(fm.deliver_for_presence("person.joao"))
        notify.assert_not_called()

    def test_saida_de_casa_nao_entrega(self):
        self._recado()
        with patch("refatored.notifier.notify") as notify:
            self.assertIsNone(fm.deliver_for_presence("person.joao", state="not_home"))
        notify.assert_not_called()
        self.assertEqual(fm.count_pending(), 1)

    def test_entidade_desconhecida(self):
        self._recado()
        with patch("refatored.notifier.notify") as notify:
            self.assertIsNone(fm.deliver_for_presence("person.estranho"))
        notify.assert_not_called()

    def test_falha_ao_falar_nao_cancela_o_recado(self):
        self._recado()
        with patch("refatored.notifier.notify", side_effect=RuntimeError("sem áudio")):
            with self.assertLogs("refatored.family_messages", level="ERROR"):
                fm.deliver_for_presence("person.joao")
        # A fala falhou, mas o recado foi marcado como entregue: quem chamou decide repetir.
        self.assertEqual(fm.count_pending(), 0)


# ============================================================ TELEGRAM
class TelegramTests(FamilyTestCase):
    def test_lista_vazia(self):
        self.assertIn("Nenhum recado pendente", fm._cmd_recado("42", "", {}))

    def test_lista_com_itens(self):
        self._recado()
        texto = fm._cmd_recado("42", "", {})
        self.assertIn("#1", texto)
        self.assertIn("João", texto)
        self.assertIn("/recado feito", texto)

    def test_lista_filtrada_por_pessoa(self):
        self._recado(destinatario="maria", texto="o bolo está no forno")
        self.assertIn("bolo", fm._cmd_recado("42", "pro maria", {}))

    def test_criar_pelo_comando(self):
        with patch("refatored.telegram_bot.send_message", return_value=True):
            resposta = fm._cmd_recado("42", "joão: a chave está no gancho", {})
        self.assertIn("✅", resposta)
        registro = fm.get(1)
        self.assertEqual(registro["content"], "A chave está no gancho")
        self.assertEqual(registro["status"], "delivered")

    def test_criar_com_destinatario_desconhecido(self):
        with patch("refatored.telegram_bot.send_message", return_value=True):
            resposta = fm._cmd_recado("42", "carlos: o portão ficou aberto", {})
        self.assertIn("Carlos", resposta)

    def test_comando_sem_dois_pontos_explica(self):
        self.assertIn("Manda assim", fm._cmd_recado("42", "a chave está no gancho", {}))

    def test_marcar_entregue(self):
        self._recado()
        self.assertIn("marcado como entregue", fm._cmd_recado("42", "feito 1", {}))
        self.assertEqual(fm.count_pending(), 0)

    def test_apagar(self):
        self._recado()
        self.assertIn("apagado", fm._cmd_recado("42", "apagar 1", {}))
        self.assertEqual(fm.count_pending(), 0)

    def test_alvo_inexistente(self):
        self.assertIn("Não achei", fm._cmd_recado("42", "feito 99", {}))

    def test_anuncia_pelo_telegram(self):
        with patch("refatored.notifier.notify", return_value="sent"), patch(
            "refatored.audio_manager.play_earcon", return_value=True
        ) as earcon:
            resposta = fm._cmd_anuncia("42", "o jantar está pronto", {})
        self.assertIn("Anúncio feito", resposta)
        earcon.assert_called_once()

    def test_anuncia_sem_texto(self):
        self.assertIn("Manda assim", fm._cmd_anuncia("42", "", {}))

    def test_comandos_registrados(self):
        from refatored import telegram_bot

        fm.register_telegram_commands()
        self.assertIn("recados", telegram_bot._command_handlers)
        self.assertIn("recado", telegram_bot._command_handlers)
        self.assertIn("anuncia", telegram_bot._command_handlers)


# ============================================================ MANUTENÇÃO
class LifecycleTests(FamilyTestCase):
    def test_start_sem_banco(self):
        with patch.object(fm.storage, "ensure_schema", return_value=False):
            self.assertFalse(fm.start())

    def test_start_avisa_recados_pendentes(self):
        self._recado()
        with self.assertLogs("refatored.family_messages", level="INFO") as logs:
            self.assertTrue(fm.start())
        self.assertTrue(any("esperando entrega" in linha for linha in logs.output))

    def test_prune_apaga_entregues_antigos(self):
        self._recado()
        fm.deliver()
        antigo = storage.to_utc_iso(storage.now_local() - timedelta(days=fm.RETENTION_DAYS + 5))
        with storage.transaction() as conn:
            conn.execute("UPDATE family_messages SET created_at=? WHERE id=1", (antigo,))
        self.assertEqual(fm.prune(), 1)

    def test_prune_preserva_pendentes(self):
        self._recado()
        antigo = storage.to_utc_iso(storage.now_local() - timedelta(days=fm.RETENTION_DAYS + 5))
        with storage.transaction() as conn:
            conn.execute("UPDATE family_messages SET created_at=? WHERE id=1", (antigo,))
        self.assertEqual(fm.prune(), 0)
        self.assertEqual(fm.count_pending(), 1)


if __name__ == "__main__":
    unittest.main()
