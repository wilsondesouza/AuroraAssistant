"""
F4.4: cada pessoa só enxerga o que é dela.

Três superfícies com a mesma regra, testadas aqui de ponta a ponta:

* **memória** — item salvo num chat privado não aparece na busca (RAG), na listagem
  nem no apagar de outra pessoa, e a voz da casa só vê o que é da casa;
* **timers** — timer pedido por alguém no chat não aparece para os outros e nunca
  toca no alto-falante da casa;
* **anúncio** — o recado para todos chega dizendo quem anunciou, e "cria um aviso" /
  "avisa que…" passam a ativar a feature.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import (
    family_messages as fm,
    identity,
    storage,
    telegram_bot as tb,
    telegram_voice,
)
from refatored.memory_store import MemoryStore, handle_memory_command_local
from refatored.skills import TimerManager

CHAT_ANA = "555"
CHAT_BRUNO = "777"


class BaseChatTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()

    def tearDown(self):
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()


# --------------------------------------------------------------------------- #
# Memória
# --------------------------------------------------------------------------- #
class MemoriaComDonoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.store = MemoryStore(str(Path(self._tmp.name) / "memoria.db"))
        self.store.add_memory("o aniversário da Maria é 12 de março")            # casa
        self.store.add_memory("a festa surpresa é dia 3", owner_chat_id=CHAT_ANA)
        self.store.add_memory("o presente da Ana está no armário",
                              owner_chat_id=CHAT_ANA)
        self.store.add_memory("a senha do cofre é 4321", owner_chat_id=CHAT_BRUNO)

    def tearDown(self):
        self._tmp.cleanup()

    def _conteudos(self, **kwargs):
        return [item["content"] for item in self.store.list_memories(limit=50, **kwargs)]

    def test_voz_da_casa_nao_ve_memoria_privada(self):
        casa = self._conteudos()
        self.assertEqual(casa, ["o aniversário da Maria é 12 de março"])

    def test_dono_ve_a_casa_e_o_proprio(self):
        da_ana = self._conteudos(owner_chat_id=CHAT_ANA)
        self.assertIn("o aniversário da Maria é 12 de março", da_ana)
        self.assertIn("a festa surpresa é dia 3", da_ana)
        self.assertNotIn("a senha do cofre é 4321", da_ana)

    def test_busca_da_llm_respeita_o_dono(self):
        self.assertTrue(self.store.search("senha do cofre", owner_chat_id=CHAT_BRUNO))
        self.assertEqual(self.store.search("senha do cofre"), [])
        self.assertEqual(self.store.search("senha do cofre", owner_chat_id=CHAT_ANA), [])

    def test_busca_lexical_tambem_filtra(self):
        # Query sem correspondência exata força a perna lexical/semântica.
        achados = self.store.search("festa surpresa", owner_chat_id=CHAT_BRUNO)
        self.assertEqual(achados, [])
        self.assertTrue(self.store.search("festa surpresa", owner_chat_id=CHAT_ANA))

    def test_apagar_nao_alcanca_memoria_de_outra_pessoa(self):
        removidos = self.store.delete_matching_detailed("senha do cofre", owner_chat_id=CHAT_ANA)
        self.assertEqual(removidos, [])
        self.assertTrue(self.store.search("senha do cofre", owner_chat_id=CHAT_BRUNO))

    def test_apagar_alcanca_a_propria(self):
        removidos = self.store.delete_matching_detailed("festa surpresa", owner_chat_id=CHAT_ANA)
        self.assertEqual(len(removidos), 1)
        self.assertFalse(self.store.search("festa surpresa", owner_chat_id=CHAT_ANA))

    def test_comando_de_memoria_marca_o_dono_do_turno(self):
        with identity.chat_context(CHAT_ANA):
            resposta = handle_memory_command_local(
                "lembra que o portão novo chega sexta", store=self.store
            )
        self.assertIn("guardei", resposta)
        self.assertEqual(self.store.search("portão novo"), [])          # casa não vê
        self.assertTrue(self.store.search("portão novo", owner_chat_id=CHAT_ANA))

    def test_banco_antigo_ganha_a_coluna_sem_perder_nada(self):
        """Memória salva antes da F4.4 vira memória da casa — não some nem quebra."""
        import sqlite3

        caminho = str(Path(self._tmp.name) / "antigo.db")
        conn = sqlite3.connect(caminho)
        try:
            conn.execute(
                """
                CREATE TABLE memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    content_norm TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'geral',
                    created_at TEXT NOT NULL,
                    embedding_json TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO memories (content, content_norm, category, created_at)"
                " VALUES (?, ?, ?, ?)",
                ("a casa tem dois cachorros", "a casa tem dois cachorros", "geral",
                 "2026-11-01 10:00:00"),
            )
            conn.commit()
        finally:
            conn.close()

        antigo = MemoryStore(caminho)
        achados = antigo.list_memories(limit=10)
        self.assertEqual([item["content"] for item in achados], ["a casa tem dois cachorros"])
        self.assertTrue(antigo.search("cachorros"))


# --------------------------------------------------------------------------- #
# Timers
# --------------------------------------------------------------------------- #
class TimersComDonoTests(unittest.TestCase):
    def setUp(self):
        self.disparos = []
        self.manager = TimerManager(alert_callback=lambda m, l="": self.disparos.append((m, l)))

    def test_timer_do_chat_nao_aparece_para_os_outros(self):
        self.manager.schedule(60, "tirar o bolo", "do bolo", owner_chat_id=CHAT_ANA)
        self.assertIsNotNone(self.manager.find("do bolo", owner=CHAT_ANA))
        self.assertIsNone(self.manager.find("do bolo", owner=CHAT_BRUNO))
        self.assertIsNone(self.manager.find("do bolo"))
        self.assertEqual(self.manager.labels(owner=CHAT_BRUNO), [])

    def test_lista_da_casa_so_mostra_timer_da_casa(self):
        self.manager.schedule(60, "regar as plantas", "das plantas")
        self.assertEqual(self.manager.labels(), ["das plantas"])
        self.manager.schedule(60, "tirar o bolo", "do bolo", owner_chat_id=CHAT_ANA)
        self.assertEqual(self.manager.labels(), ["das plantas"])
        self.assertIn("do bolo", self.manager.labels(owner=CHAT_ANA))

    def test_outra_pessoa_nao_cancela_o_timer_alheio(self):
        self.manager.schedule(60, "tirar o bolo", "do bolo", owner_chat_id=CHAT_ANA)
        self.assertEqual(self.manager.cancel("do bolo", owner=CHAT_BRUNO), 0)
        self.assertEqual(self.manager.cancel_all(owner=CHAT_BRUNO), 0)
        self.assertIsNotNone(self.manager.find("do bolo", owner=CHAT_ANA))

    def test_status_respeita_quem_pergunta(self):
        self.manager.schedule(60, "tirar o bolo", "do bolo", owner_chat_id=CHAT_ANA)
        self.assertIn("nenhum timer", self.manager.status_message(owner=CHAT_BRUNO))
        self.assertIn("bolo", self.manager.status_message(owner=CHAT_ANA))

    def test_timer_privado_nao_toca_na_casa(self):
        enviados = []
        self.manager.schedule(1, "tirar o bolo", "do bolo", owner_chat_id=CHAT_ANA)
        with patch("refatored.telegram_voice.wants_audio", return_value=False), \
             patch("refatored.notifier.notify",
                   side_effect=lambda *a, **k: enviados.append((a, k)) or "sent"), \
             patch.object(self.manager, "_alert_callback",
                          side_effect=lambda m, l="": self.disparos.append((m, l))):
            self.manager._fire(1)
        self.assertEqual(self.disparos, [])                     # alto-falante mudo
        self.assertEqual(len(enviados), 1)
        self.assertEqual(enviados[0][1]["telegram_chats"], [CHAT_ANA])
        self.assertIn("bolo", enviados[0][0][0])

    def test_timer_da_casa_continua_falando(self):
        self.manager.schedule(1, "regar as plantas", None)
        self.manager._fire(1)
        self.assertEqual(len(self.disparos), 1)


# --------------------------------------------------------------------------- #
# Áudio -> áudio (preferência de voz)
# --------------------------------------------------------------------------- #
class ModalidadeTests(BaseChatTest):
    def test_chat_sem_voz_salva_espelha_a_entrada(self):
        self.assertIsNone(telegram_voice.preferencia(CHAT_ANA))
        self.assertTrue(telegram_voice.pediu_texto("") is False)

    def test_voz_on_e_voz_off_sao_explicitos(self):
        telegram_voice.set_enabled(CHAT_ANA, True)
        self.assertTrue(telegram_voice.preferencia(CHAT_ANA))
        telegram_voice.set_enabled(CHAT_ANA, False)
        self.assertIs(telegram_voice.preferencia(CHAT_ANA), False)

    def test_pedido_de_texto_na_frase_ganha_da_configuracao(self):
        telegram_voice.set_enabled(CHAT_ANA, True)
        self.assertFalse(telegram_voice.wants_audio(CHAT_ANA, "me responde só por texto"))


# --------------------------------------------------------------------------- #
# Anúncio
# --------------------------------------------------------------------------- #
class AnuncioTests(BaseChatTest):
    def setUp(self):
        super().setUp()
        self.family_file = Path(self._tmp.name) / "family.json"
        self.family_file.write_text(
            '{"members": {"Ana": {"telegram_chat_id": "555"},'
            ' "Bruno": {"telegram_chat_id": "777"}}}',
            encoding="utf-8",
        )
        self._family_original = fm.FAMILY_FILE
        fm.FAMILY_FILE = self.family_file

        self._originais = {
            "TELEGRAM_ENABLED": tb.TELEGRAM_ENABLED,
            "ALLOWED_CHAT_IDS": tb.ALLOWED_CHAT_IDS,
            "BOT_TOKEN": tb.BOT_TOKEN,
        }
        tb.TELEGRAM_ENABLED = True
        tb.BOT_TOKEN = "123456:AAFAKEtokenPARAtesteNAOusar"
        tb.ALLOWED_CHAT_IDS = frozenset({CHAT_ANA, CHAT_BRUNO})

    def tearDown(self):
        fm.FAMILY_FILE = self._family_original
        for chave, valor in self._originais.items():
            setattr(tb, chave, valor)
        super().tearDown()

    def test_anuncio_chega_dizendo_quem_criou(self):
        enviados = []
        with patch.object(tb, "send_message",
                          side_effect=lambda c, t, **k: enviados.append((c, t)) or True):
            with identity.chat_context(CHAT_BRUNO):
                fm.announce("o jantar está pronto", sender="telegram:777")
        self.assertEqual(len(enviados), 2)                       # broadcast para a casa
        for _chat, texto in enviados:
            self.assertIn("Anúncio", texto)
            self.assertIn("por Bruno", texto)

    def test_anuncio_da_voz_da_casa_nao_inventa_autor(self):
        enviados = []
        with patch.object(tb, "send_message",
                          side_effect=lambda c, t, **k: enviados.append((c, t)) or True):
            fm.announce("o almoço está na mesa")
        self.assertTrue(enviados)
        for _chat, texto in enviados:
            self.assertNotIn("por ", texto)

    def test_palavras_de_ativacao_do_anuncio(self):
        frases = [
            "avisa que o jantar está pronto",
            "avisa todo mundo que a água acabou",
            "dá um aviso que o portão ficou aberto",
            "faz um aviso: chegou visita",
            "cria um aviso que o gás acabou",
            "quero criar um aviso que a luz caiu",
            "manda um comunicado que a luz vai cair",
            "comunicado: reunião às oito",
            "anuncia pra casa que o almoço está na mesa",
            "preciso avisar todo mundo que o carro chegou",
            "anuncia que chegou pizza",
        ]
        for frase in frases:
            with self.subTest(frase=frase):
                with patch.object(fm, "announce", side_effect=lambda t, **k: f"ok:{t}") as an:
                    fm.parse_family_local(frase)
                self.assertTrue(an.called, f"não virou anúncio: {frase}")

    def test_nao_rouba_frases_de_recado_nem_de_lembrete(self):
        casos = [
            "deixa um recado pro joao: chegou encomenda",
            "avisa o João que a conta chegou",
            "me avisa às 18h de tomar remédio",
            "ativa o aviso da porta",
        ]
        for frase in casos:
            with self.subTest(frase=frase):
                with patch.object(fm, "announce",
                                  side_effect=AssertionError("virou anúncio")) as an:
                    fm.parse_family_local(frase)
                self.assertFalse(an.called, f"não podia ser anúncio: {frase}")


if __name__ == "__main__":
    unittest.main()
