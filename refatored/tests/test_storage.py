"""Fundação de persistęncia: schema versionado, transações e fuso horário.

Não abre rede, não toca áudio e não importa Home Assistant/LLM: cada teste
trabalha num banco temporário isolado.
"""

import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from refatored import storage


class StorageTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "state" / "aurora_state.db"

    def tearDown(self):
        self._tmp.cleanup()

    def migrate(self):
        return storage.migrate(self.db_path)


class MigrationTests(StorageTestCase):
    def test_migrate_e_idempotente_e_marca_user_version(self):
        self.assertEqual(self.migrate(), storage.SCHEMA_VERSION)
        self.assertEqual(self.migrate(), storage.SCHEMA_VERSION)

        conn = storage.connect(self.db_path)
        try:
            version = conn.execute("PRAGMA user_version;").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(version, storage.SCHEMA_VERSION)

    def test_todas_as_tabelas_esperadas_existem(self):
        self.migrate()
        conn = storage.connect(self.db_path)
        try:
            tabelas = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
        self.assertEqual(storage.EXPECTED_TABLES - tabelas, set())

    def test_wal_ativo_e_permissoes_restritas(self):
        self.migrate()
        conn = storage.connect(self.db_path)
        try:
            journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(journal.lower(), "wal")
        self.assertEqual(foreign_keys, 1)
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.db_path.parent.stat().st_mode & 0o777, 0o700)

    def test_banco_ilegivel_e_isolado_e_recriado(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path.write_bytes(b"isto nao e um banco sqlite" * 100)

        versao = self.migrate()

        self.assertEqual(versao, storage.SCHEMA_VERSION)
        quarentena = list(self.db_path.parent.glob("aurora_state.db.corrupt-*"))
        self.assertEqual(len(quarentena), 1)
        conn = storage.connect(self.db_path)
        try:
            tabelas = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
        self.assertIn("jobs", tabelas)

    def test_banco_de_versao_futura_nao_e_sobrescrito(self):
        self.migrate()
        conn = storage.connect(self.db_path)
        try:
            conn.execute(f"PRAGMA user_version = {storage.SCHEMA_VERSION + 1};")
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(RuntimeError):
            self.migrate()


class TransactionTests(StorageTestCase):
    def test_commit_persiste(self):
        self.migrate()
        with storage.transaction(self.db_path) as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("modo_noturno", "1", storage.utc_now_iso()),
            )

        with storage.connect(self.db_path) as conn:
            linha = conn.execute(
                "SELECT value FROM settings WHERE key = ?", ("modo_noturno",)
            ).fetchone()
        self.assertEqual(linha["value"], "1")

    def test_excecao_faz_rollback(self):
        self.migrate()
        with self.assertRaises(RuntimeError):
            with storage.transaction(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO lists (slug, name, created_at) VALUES (?, ?, ?)",
                    ("compras", "Compras", storage.utc_now_iso()),
                )
                raise RuntimeError("falha no meio do passo da rotina")

        with storage.connect(self.db_path) as conn:
            total = conn.execute("SELECT COUNT(*) FROM lists").fetchone()[0]
        self.assertEqual(total, 0)

    def test_conexao_externa_nao_e_fechada_pela_transacao(self):
        self.migrate()
        conn = storage.connect(self.db_path)
        try:
            with storage.transaction(conn=conn) as c:
                c.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    ("volume", "40", storage.utc_now_iso()),
                )
            # Se a transação tivesse fechado a conexão, esta consulta falharia.
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0], 1
            )
        finally:
            conn.close()

    def test_foreign_key_impede_passo_de_rotina_orfao(self):
        self.migrate()
        with self.assertRaises(sqlite3.IntegrityError):
            with storage.transaction(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO routine_steps (routine_id, position, kind) VALUES (?, ?, ?)",
                    (999, 1, "speak"),
                )

    def test_indice_unico_evita_item_repetido_na_lista(self):
        self.migrate()
        with storage.transaction(self.db_path) as conn:
            conn.execute(
                "INSERT INTO lists (slug, name, created_at) VALUES (?, ?, ?)",
                ("compras", "Compras", storage.utc_now_iso()),
            )
            conn.execute(
                "INSERT INTO list_items (list_id, item_text, normalized_text, created_at)"
                " VALUES (1, 'Leite', 'leite', ?)",
                (storage.utc_now_iso(),),
            )

        with self.assertRaises(sqlite3.IntegrityError):
            with storage.transaction(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO list_items (list_id, item_text, normalized_text, created_at)"
                    " VALUES (1, 'leite', 'leite', ?)",
                    (storage.utc_now_iso(),),
                )


class SettingsTests(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.migrate()
        # get_setting/set_setting operam no banco padrão do módulo.
        self._original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = self.db_path

    def tearDown(self):
        storage.STATE_DB_PATH = self._original
        super().tearDown()

    def test_roundtrip_e_upsert(self):
        self.assertIsNone(storage.get_setting("modo_noturno"))
        self.assertEqual(storage.get_setting("modo_noturno", "0"), "0")

        self.assertTrue(storage.set_setting("modo_noturno", "1"))
        self.assertEqual(storage.get_setting("modo_noturno"), "1")

        self.assertTrue(storage.set_setting("modo_noturno", "0"))
        self.assertEqual(storage.get_setting("modo_noturno"), "0")

        with storage.connect(self.db_path) as conn:
            total = conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
        self.assertEqual(total, 1)

    def test_chave_vazia_nao_grava(self):
        self.assertIsNone(storage.get_setting(""))
        self.assertFalse(storage.set_setting("", "x"))


class TimeTests(unittest.TestCase):
    def test_utc_now_termina_em_z_e_nao_tem_microssegundos(self):
        agora = storage.utc_now_iso()
        self.assertTrue(agora.endswith("Z"))
        self.assertNotIn(".", agora)

    def test_conversao_local_para_utc_e_de_volta(self):
        # 8h em São Paulo = 11h UTC (sem horário de verão desde 2019).
        local = datetime(2026, 11, 27, 8, 0)
        texto = storage.from_local(local)
        self.assertEqual(texto, "2026-11-27T11:00:00Z")

        devolta = storage.to_local(texto)
        self.assertEqual((devolta.hour, devolta.minute), (8, 0))

    def test_dois_formatos_de_fuso_do_home_assistant(self):
        com_z = storage.to_local("2026-11-27T11:00:00Z")
        com_offset = storage.to_local("2026-11-27T11:00:00+00:00")
        self.assertEqual(com_z, com_offset)

    def test_iso_sem_fuso_e_tratado_como_utc(self):
        self.assertEqual(
            storage.parse_iso_utc("2026-11-27T11:00:00"),
            datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc),
        )

    def test_datetime_naive_em_to_utc_iso_e_interpretado_como_local(self):
        self.assertEqual(
            storage.to_utc_iso(datetime(2026, 11, 27, 8, 0)),
            storage.to_utc_iso(
                datetime(2026, 11, 27, 8, 0, tzinfo=storage.LOCAL_TZ)
            ),
        )

    def test_data_invalida_levanta_valueerror(self):
        with self.assertRaises(ValueError):
            storage.parse_iso_utc("")
        with self.assertRaises(ValueError):
            storage.parse_iso_utc("ontem às oito")

    def test_instante_utc_roundtrip_preserva_momento(self):
        momento = datetime.now(timezone.utc).replace(microsecond=0)
        self.assertEqual(storage.parse_iso_utc(storage.to_utc_iso(momento)), momento)

    def test_virada_de_dia_utc_para_local(self):
        # 01:00 UTC do dia 28 ainda é 22:00 do dia 27 em São Paulo: é exatamente o
        # tipo de erro que faz um lembrete "de amanhã" aparecer no dia errado.
        local = storage.to_local("2026-11-28T01:00:00Z")
        self.assertEqual((local.year, local.month, local.day), (2026, 11, 27))
        self.assertEqual(local.hour, 22)


if __name__ == "__main__":
    unittest.main()
