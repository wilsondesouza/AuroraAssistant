"""Calibração da sintonia da TV (`python3 -m refatored.calibrar_tv`).

O programa é interativo e mexe na TV de verdade — então os testes cobrem o que pode dar
errado sem ninguém olhando a tela: sequência enviada, aborto sem salvar, e a receita
gravada no arquivo que o `tv_control` lê depois.
"""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import calibrar_tv, tv_control


def rodar(entradas, argv=None):
    """Roda o `main` com respostas roteirizadas e devolve (código, texto, teclas)."""
    teclas = []

    def fake_chamar(_dominio, _servico, dados):
        teclas.append(dados.get("command"))
        return True, ""

    respostas = iter(entradas)
    buffer = io.StringIO()
    with patch.object(calibrar_tv.tv_control, "chamar_servico_ha", side_effect=fake_chamar), patch.object(
        calibrar_tv.tv_control, "estado_tv", return_value={"app": "TV ao vivo"}
    ), patch.object(calibrar_tv.tv_control.time, "sleep", return_value=None), patch(
        "builtins.input", side_effect=lambda _p="": next(respostas)
    ), redirect_stdout(buffer):
        codigo = calibrar_tv.main(argv or [])
    return codigo, buffer.getvalue(), teclas


class CalibracaoTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.receita = Path(self._tmp.name) / "tv_sintonia.json"
        self._env = patch.dict(
            os.environ,
            {
                tv_control.REMOTE_ENV: "remote.tv_sala",
                tv_control.MEDIA_PLAYER_ENV: "media_player.tv_sala",
                tv_control.RECEITA_ENV: str(self.receita),
                tv_control.LIVE_ENV: "",
                tv_control.AVISO_APP_ENV: "0",
            },
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()


class FluxoFelizTests(CalibracaoTestCase):
    def test_descobre_confirmar_e_subcanal(self):
        codigo, texto, teclas = rodar(
            [
                "s",  # pronto
                "s",  # os dígitos aparecem
                "s",  # DPAD_CENTER sintoniza
                "n",  # CHANNEL_UP não anda subcanal
                "s",  # DPAD_UP anda
                "s",  # salvar
            ]
        )
        self.assertEqual(codigo, 0)
        self.assertTrue(self.receita.exists())

        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["tecla_confirmar"], "DPAD_CENTER")
        self.assertEqual(dados["tecla_subcanal"], "DPAD_UP")
        self.assertEqual(dados["passos"], "auto")

        # a sequência mandada para a TV tem de conter os testes, não só o final
        self.assertEqual(teclas[:2], ["1", "3"])  # teste 1: dígitos sem confirmar
        self.assertIn("DPAD_CENTER", teclas)
        self.assertIn("CHANNEL_UP", teclas)
        self.assertIn("DPAD_UP", teclas)

    def test_confirmar_com_enter_quando_o_center_falha(self):
        _codigo, _texto, teclas = rodar(["s", "s", "n", "s", "s", "s", "s"])
        self.assertIn("ENTER", teclas)
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["tecla_confirmar"], "ENTER")

    def test_receita_salva_e_usada_pelo_controle(self):
        rodar(["s", "s", "n", "s", "s", "s"])  # confirmar = ENTER
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["tecla_confirmar"], "ENTER")

        with patch.dict(
            os.environ,
            {
                tv_control.CONFIRMAR_ENV: "",
                tv_control.TECLA_SUBCANAL_ENV: "",
                tv_control.SETA_ENV: "",
                tv_control.PASSOS_ENV: "",
            },
        ):
            cfg = tv_control.receita()
        self.assertEqual(cfg["confirmar"], "ENTER")
        self.assertTrue(cfg["calibrada"])


class AbortoTests(CalibracaoTestCase):
    def test_desiste_na_primeira_pergunta(self):
        codigo, _texto, teclas = rodar(["n"])
        self.assertEqual(codigo, 1)
        self.assertEqual(teclas, [])
        self.assertFalse(self.receita.exists())

    def test_numeros_nao_chegam_nao_salva(self):
        codigo, texto, teclas = rodar(["s", "n"])
        self.assertEqual(codigo, 1)
        self.assertIn("não estão chegando", texto)
        self.assertEqual(teclas, ["1", "3"])
        self.assertFalse(self.receita.exists())

    def test_nenhuma_tecla_confirma_nao_salva(self):
        codigo, texto, _teclas = rodar(["s", "s", "n", "n"])
        self.assertEqual(codigo, 1)
        self.assertIn("Nenhuma tecla de confirmar funcionou", texto)
        self.assertFalse(self.receita.exists())

    def test_sem_subcanal_salva_passos_zero(self):
        codigo, texto, _teclas = rodar(
            ["s", "s", "s", "n", "n", "n", "n", "s"]  # confirma com DPAD_CENTER; nenhum subcanal
        )
        self.assertEqual(codigo, 0)
        self.assertIn("passos = 0", texto)
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["passos"], "0")

    def test_recusa_salvar(self):
        codigo, _texto, _teclas = rodar(["s", "s", "s", "s", "n"])
        self.assertEqual(codigo, 1)
        self.assertFalse(self.receita.exists())

    def test_sem_entidade_de_controle(self):
        with patch.dict(os.environ, {tv_control.REMOTE_ENV: "", tv_control.MEDIA_PLAYER_ENV: ""}), patch.object(
            tv_control, "entidades", return_value=(None, None)
        ):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                codigo = calibrar_tv.main([])
        self.assertEqual(codigo, 1)
        self.assertIn("AURORA_TV_REMOTE", buffer.getvalue())

    def test_argumento_invalido(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            codigo = calibrar_tv.main(["treze"])
        self.assertEqual(codigo, 2)
        self.assertIn("Uso:", buffer.getvalue())


class ArquivoTests(CalibracaoTestCase):
    def test_salvar_cria_diretorio(self):
        destino = Path(self._tmp.name) / "sub" / "sintonia.json"
        caminho = calibrar_tv.salvar({"tecla_confirmar": "ENTER"}, destino)
        self.assertTrue(caminho.exists())
        self.assertEqual(json.loads(caminho.read_text(encoding="utf-8"))["tecla_confirmar"], "ENTER")


if __name__ == "__main__":
    unittest.main()
