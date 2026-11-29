"""Memória da casa: apagar um ou vários itens, com fala honesta do que saiu."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from refatored.memory_store import MemoryStore, handle_memory_command_local, _forget_targets


class BaseMemoriaTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.store = MemoryStore(str(Path(self._tmp.name) / "memoria.db"))
        for fato in (
            "o aniversário da Maria é 12 de março",
            "o telefone do eletricista é 21 99999-0000",
            "o bolo preferido do Junior é de chocolate e morango",
            "a senha do wifi é casa2024",
            "o remédio do coração tem que tomar às 8",
        ):
            self.store.add_memory(fato)

    def tearDown(self):
        self._tmp.cleanup()

    def _fatos(self):
        return [item["content"] for item in self.store.list_memories(limit=20)]


class AlvosTests(unittest.TestCase):
    def test_frase_sem_separador_e_um_alvo_so(self):
        self.assertEqual(_forget_targets("a senha do wifi"), ["a senha do wifi"])

    def test_ponto_e_virgula_e_virgula_separam(self):
        self.assertEqual(
            _forget_targets("a senha do wifi; o remédio do coração"),
            ["a senha do wifi", "o remédio do coração"],
        )

    def test_e_seguido_de_artigo_separa(self):
        self.assertEqual(
            _forget_targets("o aniversário da Maria e o telefone do eletricista"),
            ["o aniversário da Maria", "o telefone do eletricista"],
        )

    def test_e_no_meio_do_fato_nao_separa(self):
        # "de chocolate e morango" é um fato só: o "e" não vem seguido de artigo.
        self.assertEqual(
            _forget_targets("o bolo é de chocolate e morango"),
            ["o bolo é de chocolate e morango"],
        )

    def test_texto_vazio_nao_gera_alvo(self):
        self.assertEqual(_forget_targets(""), [])
        self.assertEqual(_forget_targets("  . "), [])


class EsquecerTests(BaseMemoriaTest):
    def test_apaga_um_item_e_diz_qual_foi(self):
        fala = handle_memory_command_local("esquece a senha do wifi", store=self.store)
        self.assertIn("apaguei", fala.lower())
        self.assertIn("senha do wifi", fala)
        self.assertNotIn("a senha do wifi é casa2024", self._fatos())

    def test_apaga_varios_itens_da_mesma_frase(self):
        fala = handle_memory_command_local(
            "esquece o aniversário da Maria e o telefone do eletricista", store=self.store
        )
        self.assertIn("2 informações", fala)
        restantes = self._fatos()
        self.assertFalse(any("aniversário" in f for f in restantes))
        self.assertFalse(any("eletricista" in f for f in restantes))

    def test_apaga_tres_itens_com_ponto_e_virgula(self):
        fala = handle_memory_command_local(
            "apaga da memória o aniversário da Maria; a senha do wifi e o remédio do coração",
            store=self.store,
        )
        self.assertIn("3 informações", fala)
        self.assertEqual(len(self._fatos()), 2)  # sobram eletricista e o bolo

    def test_mistura_achado_e_nao_achado(self):
        fala = handle_memory_command_local(
            "esquece o telefone do encanador e o remédio do coração", store=self.store
        )
        self.assertIn("não achei nada sobre", fala)
        self.assertIn("encanador", fala)
        self.assertFalse(any("remédio do coração" in f for f in self._fatos()))
        # O fato que continuou existindo não foi apagado por engano.
        self.assertTrue(any("eletricista" in f for f in self._fatos()))

    def test_nada_achado_avisa_sem_mentir(self):
        fala = handle_memory_command_local("esquece o telefone do encanador", store=self.store)
        self.assertIn("não achei nenhuma memória", fala)
        self.assertEqual(len(self._fatos()), 5)

    def test_fato_com_e_continua_sendo_um_item(self):
        fala = handle_memory_command_local("esquece o bolo preferido do Junior", store=self.store)
        self.assertIn("apaguei", fala.lower())
        self.assertFalse(any("bolo" in f for f in self._fatos()))

    def test_delete_matching_continua_devolvendo_contagem(self):
        self.assertEqual(self.store.delete_matching("senha do wifi"), 1)
        self.assertEqual(self.store.delete_matching("senha do wifi"), 0)

    def test_delete_detalhado_devolve_o_conteudo(self):
        removidos = self.store.delete_matching_detailed("senha do wifi")
        self.assertEqual(len(removidos), 1)
        self.assertIn("casa2024", removidos[0])


if __name__ == "__main__":
    unittest.main()
