"""Conversões culinárias por voz (F3.3): exatas, aproximadas e recusas honestas.

Sem LLM e sem rede: o que se testa é a aritmética, a concordância da fala e — o mais
importante — a recusa em chutar densidade de ingrediente desconhecido.
"""

import unittest
from unittest.mock import patch

from refatored import conversions as cv
from refatored.command_result import SpokenError


class UnidadesTestCase(unittest.TestCase):
    def test_massa_para_massa(self):
        ok, fala = cv.convert(1500, "gramas", "quilos")
        self.assertTrue(ok)
        self.assertIn("um quilo e meio", fala.lower())

    def test_quilo_para_grama(self):
        ok, fala = cv.convert(2, "quilos", "gramas")
        self.assertTrue(ok)
        self.assertIn("2000 gramas", fala.lower())

    def test_volume_para_volume(self):
        ok, fala = cv.convert(2, "xícaras", "ml")
        self.assertTrue(ok)
        self.assertIn("480 mililitros", fala.lower())

    def test_meia_xicara(self):
        self.assertIn("120 mililitros", cv.convert(0.5, "xícara", "ml")[1].lower())

    def test_genero_do_artigo(self):
        # "um xícara" e "dois xícaras" são os erros clássicos de formatação.
        self.assertIn("uma xícara", cv.convert(1, "xícara", "ml")[1].lower())
        self.assertIn("duas xícaras", cv.convert(2, "xícaras", "ml")[1].lower())
        self.assertIn("um quilo", cv.convert(1, "quilo", "gramas")[1].lower())

    def test_verbo_concorda_com_o_sujeito(self):
        self.assertIn(" dá ", cv.convert(1, "xícara", "ml")[1].lower())
        self.assertIn(" dão ", cv.convert(3, "xícaras", "ml")[1].lower())

    def test_unidade_desconhecida(self):
        ok, fala = cv.convert(2, "pitadas", "gramas")
        self.assertFalse(ok)
        self.assertIn("medidas", fala)


class DensidadeTestCase(unittest.TestCase):
    def test_farinha_em_xicaras(self):
        ok, fala = cv.convert(200, "gramas", "xícaras", "farinha")
        self.assertTrue(ok)
        self.assertIn("mais ou menos", fala.lower())
        self.assertIn("uma xícara e meia", fala.lower())

    def test_acucar_e_mais_denso_que_farinha(self):
        _, farinha = cv.convert(200, "gramas", "xícaras", "farinha")
        _, acucar = cv.convert(200, "gramas", "xícaras", "açúcar")
        self.assertNotEqual(farinha, acucar)

    def test_volume_para_massa(self):
        ok, fala = cv.convert(2, "xícaras", "gramas", "farinha")
        self.assertTrue(ok)
        self.assertIn("254 gramas", fala.lower())

    def test_sem_ingrediente_nao_converte_massa_para_volume(self):
        ok, fala = cv.convert(200, "gramas", "xícaras")
        self.assertFalse(ok)
        self.assertIn("de qual ingrediente", fala)

    def test_ingrediente_desconhecido_nao_e_chutado(self):
        ok, fala = cv.convert(200, "gramas", "xícaras", "granola")
        self.assertFalse(ok)
        self.assertIn("não vou chutar", fala)
        self.assertIsInstance(fala, str)

    def test_ingrediente_com_palavra_a_mais(self):
        ok, fala = cv.convert(200, "gramas", "xícaras", "farinha de trigo refinada")
        self.assertTrue(ok)
        self.assertIn("farinha", fala)

    def test_aproximado_arredonda_para_meio(self):
        # 200 g de açúcar = 235 ml ≈ 0,98 xícara → "uma xícara", não "0,98 xícara".
        self.assertIn("uma xícara", cv.convert(200, "gramas", "xícaras", "açúcar")[1].lower())


class ParserTestCase(unittest.TestCase):
    def test_forma_completa(self):
        fala = cv.parse_conversion_local("quanto é 200 gramas de farinha em xícaras?")
        self.assertIn("xícara", fala.lower())

    def test_gatilho_opcional(self):
        self.assertIsNotNone(cv.parse_conversion_local("duzentos gramas de açúcar em xícaras"))

    def test_ordem_inversa(self):
        fala = cv.parse_conversion_local("quantas xícaras são 250 ml de leite")
        self.assertIn("xícara", fala.lower())

    def test_numero_por_extenso(self):
        self.assertIn("480 mililitros", cv.parse_conversion_local("duas xícaras em mililitros").lower())

    def test_meia(self):
        self.assertIn("120 mililitros", cv.parse_conversion_local("meia xícara em mililitros").lower())

    def test_decimal_com_virgula(self):
        self.assertIsNotNone(cv.parse_conversion_local("converte 1,5 litros em mililitros"))

    def test_acento_do_ingrediente_preservado_na_fala(self):
        fala = cv.parse_conversion_local("quanto é 200 gramas de açúcar em xícaras")
        self.assertIn("açúcar", fala)
        self.assertNotIn("acucar", fala.lower())

    def test_frases_de_outros_dominios(self):
        for frase in (
            "quanto é 2 mais 2",
            "que horas são",
            "coloca leite na lista",
            "quanto tempo falta pro timer",
            "",
        ):
            self.assertIsNone(cv.parse_conversion_local(frase), frase)

    def test_desligado_por_env(self):
        with patch.object(cv, "ENABLED", False):
            self.assertIsNone(cv.parse_conversion_local("quanto é 200 gramas em xícaras"))

    def test_recusa_vira_spokenerror_no_router(self):
        resposta = cv.parse_conversion_local("quanto é 200 gramas de granola em xícaras")
        self.assertIsInstance(resposta, SpokenError)


if __name__ == "__main__":
    unittest.main()
