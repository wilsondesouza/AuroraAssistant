"""Modo Cozinha (F3.3): receitas, sessão, navegação por voz e timers nomeados.

Arquivo de receitas temporário por teste; sessão sempre em RAM. Nada de LLM, nada de
rede: o valor do modo cozinha é justamente não gastar token para dizer "próximo".
"""

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import kitchen as kt
from refatored.command_result import SpokenError

RECEITAS = {
    "recipes": {
        "bolo-de-cenoura": {
            "name": "Bolo de cenoura",
            "servings": 8,
            "ingredients": ["3 cenouras", "3 ovos", "2 xícaras de farinha"],
            "steps": [
                "Bata as cenouras com os ovos.",
                "Misture a farinha.",
                "Asse por quarenta minutos.",
            ],
        },
        "molho-de-tomate": {
            "name": "Molho de tomate",
            "ingredients": ["1 quilo de tomate", "1 cebola"],
            "steps": ["Refogue a cebola.", "Junte o tomate e cozinhe."],
        },
    }
}


class KitchenTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._arquivo_original = kt.RECIPES_FILE
        arquivo = Path(self._tmp.name) / "recipes.json"
        arquivo.write_text(json.dumps(RECEITAS), encoding="utf-8")
        kt.RECIPES_FILE = arquivo
        kt._sessao = None
        self.arquivo = arquivo

    def tearDown(self):
        kt.RECIPES_FILE = self._arquivo_original
        kt._sessao = None
        self._tmp.cleanup()


# ==========================================
# NORMALIZAÇÃO E ARQUIVO
# ==========================================

class NormalizeTestCase(KitchenTestCase):
    def test_normalize(self):
        self.assertEqual(kt.normalize("Bolo de Cenoura!"), "bolo de cenoura!")

    def test_slugify(self):
        self.assertEqual(kt.slugify("Bolo de Cenoura"), "bolo-de-cenoura")

    def test_slugify_vazio(self):
        self.assertEqual(kt.slugify("   "), "")


class LoadRecipesTestCase(KitchenTestCase):
    def test_carrega_receitas(self):
        receitas = kt.load_recipes()
        self.assertEqual(set(receitas), {"bolo-de-cenoura", "molho-de-tomate"})

    def test_arquivo_ausente(self):
        self.assertEqual(kt.load_recipes(Path(self._tmp.name) / "nao.json"), {})

    def test_arquivo_invalido_avisa(self):
        arquivo = Path(self._tmp.name) / "ruim.json"
        arquivo.write_text("{ não é json", encoding="utf-8")
        with self.assertLogs("refatored.kitchen", level="WARNING") as logs:
            self.assertEqual(kt.load_recipes(arquivo), {})
        self.assertIn("inválido", logs.output[0])

    def test_arquivo_sem_mapa(self):
        arquivo = Path(self._tmp.name) / "lista.json"
        arquivo.write_text(json.dumps({"recipes": ["bolo"]}), encoding="utf-8")
        with self.assertLogs("refatored.kitchen", level="WARNING"):
            self.assertEqual(kt.load_recipes(arquivo), {})

    def test_receita_sem_passos_e_ignorada(self):
        arquivo = Path(self._tmp.name) / "vazia.json"
        arquivo.write_text(json.dumps({"recipes": {"x": {"name": "X", "steps": []}}}), encoding="utf-8")
        with self.assertLogs("refatored.kitchen", level="WARNING") as logs:
            self.assertEqual(kt.load_recipes(arquivo), {})
        self.assertIn("sem passos", logs.output[0])

    def test_passo_longo_e_cortado(self):
        arquivo = Path(self._tmp.name) / "longa.json"
        arquivo.write_text(
            json.dumps({"recipes": {"longa": {"name": "Longa", "steps": ["a" * 5000]}}}),
            encoding="utf-8",
        )
        receitas = kt.load_recipes(arquivo)
        self.assertLessEqual(len(receitas["longa"]["steps"][0]), kt.MAX_STEP_CHARS)

    def test_definicao_nao_dict_e_ignorada(self):
        arquivo = Path(self._tmp.name) / "estranha.json"
        arquivo.write_text(json.dumps({"recipes": {"x": "nada"}}), encoding="utf-8")
        self.assertEqual(kt.load_recipes(arquivo), {})


class FindRecipeTestCase(KitchenTestCase):
    def test_por_slug(self):
        self.assertEqual(kt.find_recipe("bolo-de-cenoura")["name"], "Bolo de cenoura")

    def test_por_nome_completo(self):
        self.assertEqual(kt.find_recipe("bolo de cenoura")["name"], "Bolo de cenoura")

    def test_por_trecho(self):
        self.assertEqual(kt.find_recipe("cenoura")["name"], "Bolo de cenoura")

    def test_por_acento_diferente(self):
        self.assertEqual(kt.find_recipe("molho de tomate")["slug"], "molho-de-tomate")

    def test_nao_encontrada_sem_memoria(self):
        with patch.object(kt, "_from_memory", return_value=None):
            self.assertIsNone(kt.find_recipe("strogonoff"))

    def test_fallback_memoria_da_casa(self):
        receita = {"slug": "memoria-x", "name": "Receita de X", "steps": ["passo"], "ingredients": []}
        with patch.object(kt, "_from_memory", return_value=receita):
            self.assertEqual(kt.find_recipe("x")["slug"], "memoria-x")

    def test_memoria_sem_receita(self):
        with patch("refatored.memory_store.memory_store.search", return_value=["o cachorro late"]):
            self.assertIsNone(kt._from_memory("bolo"))

    def test_memoria_fora_do_ar(self):
        with patch("refatored.memory_store.memory_store.search", side_effect=RuntimeError("db")):
            self.assertIsNone(kt._from_memory("bolo"))


# ==========================================
# SESSÃO
# ==========================================

class SessionTestCase(KitchenTestCase):
    def test_abrir_sessao(self):
        sessao = kt.open_session(kt.find_recipe("bolo de cenoura"))
        self.assertEqual(sessao.index, 0)
        self.assertIn("Passo 1 de 3", sessao.step_message())
        self.assertTrue(kt.active())

    def test_sessao_inexistente(self):
        self.assertFalse(kt.active())
        self.assertIsNone(kt.current())

    def test_fechar_sessao(self):
        kt.open_session(kt.find_recipe("bolo de cenoura"))
        self.assertTrue(kt.close())
        self.assertFalse(kt.active())
        self.assertFalse(kt.close())

    def test_ttl_renovado_a_cada_comando(self):
        sessao = kt.open_session(kt.find_recipe("bolo de cenoura"))
        sessao.last_touch = time.monotonic() - (kt.TTL_MINUTES * 60) + 5
        sessao.touch()
        self.assertTrue(kt.active())

    def test_ttl_expirado_fecha(self):
        sessao = kt.open_session(kt.find_recipe("bolo de cenoura"))
        sessao.last_touch = time.monotonic() - (kt.TTL_MINUTES * 60) - 1
        with self.assertLogs("refatored.kitchen", level="INFO"):
            self.assertFalse(kt.active())
        self.assertIsNone(kt._sessao)

    def test_ingredientes_falados(self):
        sessao = kt.open_session(kt.find_recipe("bolo de cenoura"))
        fala = sessao.ingredients_message()
        self.assertIn("3 cenouras", fala)
        self.assertIn(" e ", fala)

    def test_ingredientes_ausentes(self):
        sessao = kt.open_session({"name": "X", "steps": ["p"], "ingredients": []})
        self.assertIn("sem ingredientes", sessao.ingredients_message())

    def test_ingredientes_da_memoria(self):
        sessao = kt.open_session(
            {"name": "X", "steps": ["p"], "ingredients": [], "source": "memory"}
        )
        self.assertIn("não tem ingredientes separados", sessao.ingredients_message())

    def test_overview(self):
        sessao = kt.open_session(kt.find_recipe("bolo de cenoura"))
        self.assertIn("3 passos", sessao.overview_message())
        self.assertIn("3 ingredientes", sessao.overview_message())


# ==========================================
# VOZ
# ==========================================

class AbrirTestCase(KitchenTestCase):
    def test_vamos_fazer(self):
        fala = kt.parse_kitchen_local("vamos fazer bolo de cenoura")
        self.assertIn("Passo 1 de 3", fala)
        self.assertTrue(kt.active())

    def test_abre_a_receita(self):
        fala = kt.parse_kitchen_local("abre a receita de molho de tomate")
        self.assertIn("Molho de tomate", fala)

    def test_modo_cozinha_com_receita(self):
        self.assertIn("Passo 1", kt.parse_kitchen_local("modo cozinha bolo de cenoura"))

    def test_receita_inexistente(self):
        resposta = kt.parse_kitchen_local("vamos fazer strogonoff")
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("Não tenho a receita", resposta)
        self.assertFalse(kt.active())

    def test_receita_sem_ingredientes_cadastrados(self):
        kt.RECIPES_FILE.write_text(
            json.dumps({"recipes": {"sopa": {"name": "Sopa", "steps": ["Ferva a água."]}}}),
            encoding="utf-8",
        )
        self.assertIn("Passo 1 de 1", kt.parse_kitchen_local("vamos fazer sopa"))

    def test_frase_de_outro_dominio(self):
        for frase in ("que horas são", "toca música", "coloca leite na lista"):
            self.assertIsNone(kt.parse_kitchen_local(frase), frase)

    def test_desligado_por_env(self):
        with patch.object(kt, "ENABLED", False):
            self.assertIsNone(kt.parse_kitchen_local("vamos fazer bolo de cenoura"))

    def test_mensagem_vazia(self):
        self.assertIsNone(kt.parse_kitchen_local("   "))


class NavegacaoTestCase(KitchenTestCase):
    def setUp(self):
        super().setUp()
        kt.parse_kitchen_local("vamos fazer bolo de cenoura")

    def test_proximo(self):
        self.assertIn("Passo 2 de 3", kt.parse_kitchen_local("próximo"))
        self.assertIn("Passo 3 de 3", kt.parse_kitchen_local("próximo passo"))

    def test_proximo_no_ultimo(self):
        kt.parse_kitchen_local("próximo")
        kt.parse_kitchen_local("próximo")
        fala = kt.parse_kitchen_local("próximo")
        self.assertIn("último passo", fala)
        self.assertEqual(kt.current().index, 2)

    def test_repete(self):
        kt.parse_kitchen_local("próximo")
        fala = kt.parse_kitchen_local("repete")
        self.assertIn("Passo 2 de 3", fala)

    def test_volta(self):
        kt.parse_kitchen_local("próximo")
        self.assertIn("Passo 1 de 3", kt.parse_kitchen_local("volta"))

    def test_volta_no_primeiro(self):
        fala = kt.parse_kitchen_local("volta")
        self.assertIn("já é o primeiro passo", fala)
        self.assertEqual(kt.current().index, 0)

    def test_ingredientes(self):
        fala = kt.parse_kitchen_local("quais são os ingredientes")
        self.assertIn("Ingredientes de Bolo de cenoura", fala)

    def test_ingredientes_com_interrogacao(self):
        fala = kt.parse_kitchen_local("quais são os ingredientes?")
        self.assertIn("Ingredientes", fala)

    def test_onde_estou(self):
        kt.parse_kitchen_local("próximo")
        self.assertIn("Passo 2 de 3", kt.parse_kitchen_local("onde eu estou"))

    def test_quantos_passos(self):
        fala = kt.parse_kitchen_local("quantos passos")
        self.assertIn("3 passos", fala)

    def test_sair(self):
        self.assertIn("saí do modo cozinha", kt.parse_kitchen_local("sair do modo cozinha"))
        self.assertFalse(kt.active())

    def test_sair_sem_sessao(self):
        kt.close()
        self.assertIn("Não estava com nenhuma receita aberta", kt.parse_kitchen_local("sair do modo cozinha"))

    def test_comandos_sem_sessao_nao_disparam(self):
        kt.close()
        for frase in ("próximo", "repete", "volta", "ingredientes", "onde eu estou"):
            self.assertIsNone(kt.parse_kitchen_local(frase), frase)

    def test_proxima_musica_nao_e_do_cozinha(self):
        """Com sessão aberta, 'próxima música' continua sendo do player."""
        self.assertIsNone(kt.parse_kitchen_local("próxima música"))
        self.assertIsNone(kt.parse_kitchen_local("próxima faixa"))

    def test_ttl_expirado_encerra_ao_falar(self):
        kt._sessao.last_touch = time.monotonic() - (kt.TTL_MINUTES * 60) - 1
        with self.assertLogs("refatored.kitchen", level="INFO"):
            self.assertIsNone(kt.parse_kitchen_local("próximo"))

    def test_status_mostra_sessao(self):
        info = kt.status()
        self.assertEqual(info["open"], "Bolo de cenoura")
        self.assertIn("step", info)


class StartTestCase(KitchenTestCase):
    def test_start_com_receitas(self):
        with self.assertLogs("refatored.kitchen", level="INFO") as logs:
            self.assertTrue(kt.start())
        self.assertIn("receita", logs.output[0])

    def test_start_sem_receitas(self):
        kt.RECIPES_FILE = Path(self._tmp.name) / "vazio.json"
        with self.assertLogs("refatored.kitchen", level="INFO") as logs:
            self.assertTrue(kt.start())
        self.assertIn("sem receitas", logs.output[0])

    def test_start_desligado(self):
        with patch.object(kt, "ENABLED", False), self.assertLogs(
            "refatored.kitchen", level="INFO"
        ) as logs:
            self.assertFalse(kt.start())
        self.assertIn("desligado", logs.output[0])


if __name__ == "__main__":
    unittest.main()
