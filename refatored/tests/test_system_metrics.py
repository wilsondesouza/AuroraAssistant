"""Métricas do sistema (F4.5): leitura read-only do banco do Smartlume e fala em pt-BR.

Banco SQLite temporário de verdade, criado no teste com o mesmo schema do Smartlume —
nada de mock de `sqlite3`, porque o que pode quebrar é justamente a query e o caminho
`mode=ro`.
"""

import os
import sqlite3
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import storage, system_metrics
from refatored.command_result import SpokenError

SCHEMA_SMARTLUME = """
CREATE TABLE sistema_info (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    cpu REAL, ram REAL, temperatura REAL, potencia REAL
);
CREATE TABLE sistema_info_media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    cpu_media REAL, ram_media REAL, temperatura_media REAL, potencia_media REAL
);
"""


def ts_utc3(momento_local: datetime) -> str:
    """Formato do Smartlume: 'YYYY-MM-DD HH:MM:SS' no fuso de Brasília (UTC-3)."""
    return momento_local.astimezone(system_metrics.SMARTLUME_TZ).strftime("%Y-%m-%d %H:%M:%S")


class SystemMetricsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.db = Path(self._tmp.name) / "sistema.db"
        self._env = patch.dict(os.environ, {"AURORA_SYSTEM_DB": str(self.db)})
        self._env.start()
        self._criar_banco()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _criar_banco(self, cruas=(), medias=()):
        """Recria o banco do zero — cada teste monta o cenário que quer."""
        if self.db.exists():
            self.db.unlink()
        conn = sqlite3.connect(self.db)
        conn.executescript(SCHEMA_SMARTLUME)
        for quando, cpu, ram, temp, pot in cruas:
            conn.execute(
                "INSERT INTO sistema_info (timestamp, cpu, ram, temperatura, potencia)"
                " VALUES (?, ?, ?, ?, ?)",
                (quando, cpu, ram, temp, pot),
            )
        for quando, cpu, ram, temp, pot in medias:
            conn.execute(
                "INSERT INTO sistema_info_media"
                " (timestamp, cpu_media, ram_media, temperatura_media, potencia_media)"
                " VALUES (?, ?, ?, ?, ?)",
                (quando, cpu, ram, temp, pot),
            )
        conn.commit()
        conn.close()

    def _amostra_recente(self, minutos=0):
        return ts_utc3(storage.now_local() - timedelta(minutes=minutos))


# ============================================================ LEITURA
class LeituraTests(SystemMetricsTestCase):
    def test_le_a_amostra_mais_recente(self):
        self._criar_banco(
            cruas=[
                (self._amostra_recente(4), 55.0, 61.0, 52.0, 3.1),
                (self._amostra_recente(0), 12.5, 63.0, 47.5, 3.42),
            ]
        )
        dados = system_metrics.atual()
        self.assertAlmostEqual(dados["cpu"], 12.5)
        self.assertAlmostEqual(dados["ram"], 63.0)
        self.assertAlmostEqual(dados["temperatura"], 47.5)
        self.assertAlmostEqual(dados["potencia"], 3.42)
        self.assertEqual(dados["fonte"], "crua")
        self.assertFalse(dados["muda"])

    def test_sem_amostra_crua_cai_para_a_media(self):
        self._criar_banco(medias=[(self._amostra_recente(6), 30.0, 70.0, 49.0, 2.9)])
        dados = system_metrics.atual()
        self.assertEqual(dados["fonte"], "media")
        self.assertTrue(dados["muda"])
        self.assertAlmostEqual(dados["cpu"], 30.0)

    def test_crua_tem_prioridade_sobre_a_media(self):
        self._criar_banco(
            cruas=[(self._amostra_recente(1), 10.0, 20.0, 40.0, 2.0)],
            medias=[(self._amostra_recente(0), 99.0, 99.0, 99.0, 9.9)],
        )
        self.assertAlmostEqual(system_metrics.atual()["cpu"], 10.0)

    def test_timestamp_utc3_vira_horario_local(self):
        agora = storage.now_local()
        self._criar_banco(cruas=[(ts_utc3(agora), 1.0, 2.0, 3.0, 4.0)])
        quando = system_metrics.atual()["quando"]
        self.assertEqual(quando.utcoffset(), agora.utcoffset())
        self.assertLess(abs((quando - agora).total_seconds()), 2)

    def test_banco_ausente_devolve_none(self):
        self.db.unlink()
        self.assertIsNone(system_metrics.atual())

    def test_banco_sem_tabelas_devolve_none(self):
        outro = Path(self._tmp.name) / "vazio.db"
        sqlite3.connect(outro).close()
        with patch.dict(os.environ, {"AURORA_SYSTEM_DB": str(outro)}):
            self.assertIsNone(system_metrics.atual())

    def test_amostra_toda_nula_devolve_none(self):
        self._criar_banco(cruas=[(self._amostra_recente(0), None, None, None, None)])
        self.assertIsNone(system_metrics.atual())

    def test_campos_parciais_nao_quebram(self):
        self._criar_banco(cruas=[(self._amostra_recente(0), 33.0, None, 45.0, None)])
        dados = system_metrics.atual()
        self.assertAlmostEqual(dados["cpu"], 33.0)
        self.assertIsNone(dados["ram"])

    def test_leitura_nao_bloqueia_o_smartlume(self):
        # `mode=ro`: abrimos, lemos e o dono do banco continua escrevendo.
        self._criar_banco(cruas=[(self._amostra_recente(0), 5.0, 6.0, 7.0, 8.0)])
        self.assertIsNotNone(system_metrics.atual())
        conn = sqlite3.connect(self.db, timeout=2.0)
        conn.execute(
            "INSERT INTO sistema_info (timestamp, cpu, ram, temperatura, potencia)"
            " VALUES (?, 1, 1, 1, 1)",
            (self._amostra_recente(0),),
        )
        conn.commit()
        conn.close()


# ============================================================ FALA
class FalaTests(SystemMetricsTestCase):
    def setUp(self):
        super().setUp()
        self._criar_banco(cruas=[(self._amostra_recente(0), 12.4, 63.2, 47.9, 3.42)])

    def test_resumo_tem_as_quatro_metricas(self):
        fala = system_metrics.fala()
        self.assertIn("12 por cento", fala)
        self.assertIn("63 por cento", fala)
        self.assertIn("48 graus", fala)
        self.assertIn("3,4 watts", fala)
        self.assertNotIn("Atenção", fala)

    def test_amostra_velha_avisa_a_hora(self):
        self._criar_banco(cruas=[(self._amostra_recente(90), 1.0, 2.0, 3.0, 4.0)])
        self.assertIn("Atenção", system_metrics.fala())

    def test_media_avisa_que_e_media(self):
        self._criar_banco(medias=[(self._amostra_recente(3), 20.0, 40.0, 50.0, 3.0)])
        self.assertIn("média dos últimos dez minutos", system_metrics.fala())

    def test_metrica_isolada(self):
        dados = system_metrics.atual()
        self.assertEqual(system_metrics.fala_por_metrica(dados, "cpu"), "O processador está em 12 por cento.")
        self.assertIn("48 graus", system_metrics.fala_por_metrica(dados, "temperatura"))
        self.assertIn("63 por cento", system_metrics.fala_por_metrica(dados, "ram"))


# ============================================================ PARSER
class ParserTests(SystemMetricsTestCase):
    def setUp(self):
        super().setUp()
        self._criar_banco(cruas=[(self._amostra_recente(0), 12.4, 63.2, 47.9, 3.42)])

    def test_pergunta_geral_responde_tudo(self):
        fala = system_metrics.parse_system_local("Aurora, como está o pi?")
        self.assertIn("processador", fala)
        self.assertIn("watts", fala)

    def test_pergunta_de_cpu(self):
        self.assertIn("processador", system_metrics.parse_system_local("quanto está o processador?"))
        self.assertIn("processador", system_metrics.parse_system_local("qual o uso de cpu"))

    def test_pergunta_de_memoria(self):
        self.assertIn("memória", system_metrics.parse_system_local("como está a memória ram do servidor"))

    def test_pergunta_de_temperatura_do_pi(self):
        fala = system_metrics.parse_system_local("qual a temperatura do orange pi")
        self.assertIn("48 graus", fala)

    def test_pergunta_de_consumo(self):
        fala = system_metrics.parse_system_local("quanto o pi está consumindo agora")
        self.assertIn("3,4 watts", fala)

    def test_frases_de_outro_assunto_nao_casam(self):
        for frase in (
            "como está a temperatura lá fora?",
            "vai chover hoje?",
            "qual a temperatura do quarto",
            "aumenta o volume",
            "liga a luz da sala",
            "quanto gastei de energia hoje",
            "quanto tempo a geladeira ficou ligada",
            "quais os recados da família",
        ):
            with self.subTest(frase=frase):
                self.assertIsNone(system_metrics.parse_system_local(frase))

    def test_sem_banco_avisa_em_vez_de_inventar(self):
        self.db.unlink()
        resposta = system_metrics.parse_system_local("como está o pi?")
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("Smartlume", str(resposta))


# ============================================================ ROTEADOR
class RoteadorTests(SystemMetricsTestCase):
    def setUp(self):
        super().setUp()
        self._criar_banco(cruas=[(self._amostra_recente(0), 12.4, 63.2, 47.9, 3.42)])
        from refatored.intent_router import IntentRouter

        self.router = IntentRouter()

    @patch("refatored.intent_router.falar")
    @patch("refatored.intent_router.chamar_modelo")
    def test_metricas_respondem_sem_llm(self, mock_llm, mock_falar):
        resultado = self.router.processar_mensagem("como está o pi?")
        self.assertEqual(resultado.get("intent"), "system_metrics")
        self.assertTrue(resultado.get("success"))
        self.assertIn("processador", resultado.get("message"))
        mock_llm.assert_not_called()
        mock_falar.assert_called_once()

    @patch("refatored.intent_router.falar")
    @patch("refatored.intent_router.chamar_modelo")
    def test_nao_sequestra_o_clima(self, mock_llm, _falar):
        resultado = self.router.processar_mensagem("vai chover hoje?")
        self.assertNotEqual(resultado.get("intent"), "system_metrics")


if __name__ == "__main__":
    unittest.main()
