"""Diagnóstico dos controles da F4.5: nunca quebra e sempre diz o que faltou."""

import io
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from refatored import climate_control, conferir_aparelhos, system_metrics, tv_control


def saida(funcao, *args):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        resultado = funcao(*args)
    return resultado, buffer.getvalue()


class DiagnosticoTestCase(unittest.TestCase):
    def test_metricas_sem_banco(self):
        with patch.dict(os.environ, {"AURORA_SYSTEM_DB": "/caminho/que/nao/existe.db"}):
            ok, texto = saida(conferir_aparelhos.conferir_metricas)
        self.assertFalse(ok)
        self.assertIn("AURORA_SYSTEM_DB", texto)

    def test_metricas_com_amostra(self):
        dados = {"cpu": 12.0, "ram": 60.0, "temperatura": 47.0, "potencia": 3.4,
                 "quando": None, "fonte": "crua", "muda": False, "idade_min": 0.0}
        with patch.object(system_metrics, "db_path", return_value=Path(__file__)), patch.object(
            system_metrics, "atual", return_value=dados
        ):
            ok, texto = saida(conferir_aparelhos.conferir_metricas)
        self.assertTrue(ok)
        self.assertIn("cpu=12.0", texto)

    def test_tv_sem_entidades(self):
        with patch.object(tv_control, "entidades", return_value=(None, None)):
            ok, texto = saida(conferir_aparelhos.conferir_tv)
        self.assertFalse(ok)
        self.assertIn("AURORA_TV_REMOTE", texto)

    def test_tv_com_entidades(self):
        with patch.object(tv_control, "entidades", return_value=("remote.tv_sala", "media_player.tv_sala")), patch.object(
            tv_control, "estado_tv", return_value={"estado": "playing", "volume": 30, "mudo": False, "app": "TV Live"}
        ):
            ok, texto = saida(conferir_aparelhos.conferir_tv)
        self.assertTrue(ok)
        self.assertIn("remote.tv_sala", texto)

    def test_ar_sem_resposta(self):
        with patch.object(climate_control, "capacidades", return_value=None):
            ok, texto = saida(conferir_aparelhos.conferir_ar)
        self.assertFalse(ok)
        self.assertIn("AURORA_AR_ENTITY", texto)

    def test_ar_com_capacidades(self):
        caps = {"hvac_atual": "cool", "hvac_modes": ["off", "cool"], "fan_modes": ["low"],
                "preset_modes": [], "min_temp": 16, "max_temp": 30, "passo": 1,
                "temperatura": 24, "temperatura_ambiente": 28, "fan_atual": "low", "preset_atual": None}
        with patch.object(climate_control, "capacidades", return_value=caps):
            ok, texto = saida(conferir_aparelhos.conferir_ar)
        self.assertTrue(ok)
        self.assertIn("não tem presets", texto)

    def test_main_devolve_codigo_de_erro_quando_falta_tudo(self):
        with patch.object(conferir_aparelhos, "conferir_metricas", return_value=False), patch.object(
            conferir_aparelhos, "conferir_tv", return_value=False
        ), patch.object(conferir_aparelhos, "conferir_ar", return_value=False):
            _, _texto = saida(conferir_aparelhos.main)
        self.assertIn("indisponível", _texto)


if __name__ == "__main__":
    unittest.main()
