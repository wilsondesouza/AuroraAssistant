"""Calibração da sintonia da TV (`python3 -m refatored.calibrar_tv`).

O ponto que estes testes travam: a unidade testada é a **receita completa**
(`NÚMERO + CONFIRMAR + SUBCANAL`). Testar só `número + confirmar` e esperar o `.1` é o
erro que fazia o assistente nunca achar nada — nessa TV essa sequência termina no canal
virtual.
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
                tv_control.CONFIRMAR_ENV: "",
                tv_control.TECLA_SUBCANAL_ENV: "",
                tv_control.SETA_ENV: "",
                tv_control.PASSOS_ENV: "",
            },
        )
        self._env.start()
        self.teclas = []

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def rodar(self, entradas, argv=None):
        def fake_chamar(_dominio, _servico, dados):
            self.teclas.append(dados.get("command"))
            return True, ""

        respostas = iter(entradas)
        buffer = io.StringIO()
        with patch.object(calibrar_tv.tv_control, "chamar_servico_ha", side_effect=fake_chamar), (
            patch.object(calibrar_tv.tv_control, "estado_tv", return_value={"app": "TV ao vivo"})
        ), patch.object(calibrar_tv.tv_control.time, "sleep", return_value=None), patch(
            "builtins.input", side_effect=lambda _p="": next(respostas)
        ), redirect_stdout(buffer):
            codigo = calibrar_tv.main(argv or [])
        return codigo, buffer.getvalue()


# ============================================================ RECEITA COMPLETA
class ReceitaCompletaTests(CalibracaoTestCase):
    def test_calibra_com_numero_confirmar_e_subcanal(self):
        # 1) dígitos aparecem; 2) DPAD_CENTER+CHANNEL_UP leva ao 13.1; 3) salvar
        codigo, _texto = self.rodar(["s", "s", "1", "s"])

        self.assertEqual(codigo, 0)
        # teste 1 (dígitos) e depois a receita completa, com o toque de subcanal no fim
        self.assertEqual(self.teclas, ["1", "3", "1", "3", "DPAD_CENTER", "CHANNEL_UP"])

        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["tecla_confirmar"], "DPAD_CENTER")
        self.assertEqual(dados["tecla_subcanal"], "CHANNEL_UP")
        self.assertEqual(dados["passos"], "sub")
        self.assertEqual(dados["base"], "virtual")

    def test_nenhuma_tentativa_para_no_confirmar(self):
        # O defeito antigo: testar "número + confirmar" e esperar o .1. Toda tentativa que
        # vai para a TV tem de terminar na tecla de subcanal.
        self.rodar(["s", "s", "4", "1", "s"])
        tentativas = [self.teclas[2:6], self.teclas[6:10]]
        for tentativa in tentativas:
            self.assertEqual(len(tentativa), 4)  # 2 dígitos + confirmar + subcanal
            self.assertIn(tentativa[-1], calibrar_tv.CANDIDATOS_SUBCANAL)
        self.assertEqual(tentativas[0], ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])
        self.assertEqual(tentativas[1], ["1", "3", "DPAD_CENTER", "DPAD_UP"])

    def test_combinacao_seguinte_quando_o_channel_up_nao_funciona(self):
        # alvo 13.1: 1ª combinação (DPAD_CENTER+CHANNEL_UP) dá outro canal (4);
        # 2ª (DPAD_CENTER+DPAD_UP) acerta (1)
        codigo, _texto = self.rodar(["s", "s", "4", "1", "s"])
        self.assertEqual(codigo, 0)
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["tecla_subcanal"], "DPAD_UP")
        self.assertIn("DPAD_UP", self.teclas)

    def test_enter_como_tecla_de_confirmar(self):
        # DPAD_CENTER falha duas vezes (CHANNEL_UP e DPAD_UP), depois MEDIA_NEXT e
        # CHANNEL_DOWN; então ENTER+CHANNEL_UP acerta.
        codigo, _texto = self.rodar(["s", "s", "4", "4", "4", "4", "1", "s"])
        self.assertEqual(codigo, 0)
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["tecla_confirmar"], "ENTER")
        self.assertEqual(dados["tecla_subcanal"], "CHANNEL_UP")
        self.assertIn("ENTER", self.teclas)

    def test_passou_do_alvo_leva_a_regra_auto(self):
        # Com um toque a TV foi para o 13.2 → confirmar já entrava no .1.
        codigo, texto = self.rodar(["s", "s", "2", "s"])
        self.assertEqual(codigo, 0)
        self.assertIn("passos    = auto", texto)
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["passos"], "auto")
        self.assertEqual(dados["base"], "subcanal1")

    def test_receita_calibrada_vira_a_sequencia_da_voz(self):
        self.rodar(["s", "s", "1", "s"])
        cfg = tv_control.receita()
        self.assertTrue(cfg["calibrada"])
        self.assertEqual(cfg["passos"], "sub")
        # 13.1 com a receita calibrada = dígitos + confirmar + uma tecla
        self.assertEqual(calibrar_tv.sequencia(13, 1), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])


# ============================================================ PLANO B E ABORTOS
class PlanoBTests(CalibracaoTestCase):
    def test_plano_b_quando_confirmar_ja_entra_no_subcanal(self):
        # Todas as 8 combinações falham (4), e o teste 3 acha DPAD_CENTER sozinho (s).
        codigo, texto = self.rodar(["s", "s", "4", "4", "4", "4", "4", "4", "4", "4", "s", "s"])
        self.assertEqual(codigo, 0)
        self.assertIn("Teste 3", texto)
        dados = json.loads(self.receita.read_text(encoding="utf-8"))
        self.assertEqual(dados["passos"], "auto")
        self.assertEqual(dados["tecla_confirmar"], "DPAD_CENTER")

    def test_nada_funciona_nao_salva(self):
        codigo, texto = self.rodar(["s", "s"] + ["4"] * 8 + ["n", "n"])
        self.assertEqual(codigo, 1)
        self.assertIn("Nenhuma combinação funcionou", texto)
        self.assertFalse(self.receita.exists())

    def test_numeros_nao_chegam_nao_salva(self):
        codigo, texto = self.rodar(["s", "n"])
        self.assertEqual(codigo, 1)
        self.assertIn("não estão chegando", texto)
        self.assertFalse(self.receita.exists())

    def test_desiste_na_primeira_pergunta(self):
        codigo, _texto = self.rodar(["n"])
        self.assertEqual(codigo, 1)
        self.assertEqual(self.teclas, [])
        self.assertFalse(self.receita.exists())

    def test_recorda_que_o_env_tem_prioridade(self):
        _codigo, texto = self.rodar(["s", "s", "1", "s"])
        self.assertIn("O `.env` tem prioridade", texto)

    def test_sem_entidade_de_controle(self):
        with patch.object(tv_control, "entidades", return_value=(None, None)):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                codigo = calibrar_tv.main([])
        self.assertEqual(codigo, 1)
        self.assertIn("AURORA_TV_REMOTE", buffer.getvalue())


# ============================================================ MODOS RÁPIDOS
class ModosRapidosTests(CalibracaoTestCase):
    def test_sequencia_mostra_as_teclas_sem_enviar(self):
        codigo, texto = self.rodar([], ["--sequencia", "13.1"])
        self.assertEqual(codigo, 0)
        self.assertIn("1 3 DPAD_CENTER CHANNEL_UP", texto)
        self.assertEqual(self.teclas, [])  # nada foi enviado

    def test_sequencia_avisa_quando_auto_remove_o_toque(self):
        with patch.dict(os.environ, {tv_control.PASSOS_ENV: "auto"}):
            _codigo, texto = self.rodar([], ["--sequencia", "13.1"])
        self.assertIn("NÃO leva tecla de subcanal", texto)

    def test_testar_acerta(self):
        codigo, texto = self.rodar(["1"], ["--testar", "13.1"])
        self.assertEqual(codigo, 0)
        self.assertIn("funciona", texto)
        self.assertEqual(self.teclas, ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])

    def test_testar_passou_do_alvo_sugere_auto(self):
        codigo, texto = self.rodar(["2"], ["--testar", "13.1"])
        self.assertEqual(codigo, 1)
        self.assertIn("AURORA_TV_PASSOS_SUBCANAL=auto", texto)

    def test_testar_faltou_tecla_sugere_sub(self):
        with patch.dict(os.environ, {tv_control.PASSOS_ENV: "0"}):
            codigo, texto = self.rodar(["3"], ["--testar", "13.1"])
        self.assertEqual(codigo, 1)
        self.assertIn("AURORA_TV_PASSOS_SUBCANAL=sub", texto)

    def test_canal_invalido(self):
        codigo, texto = self.rodar([], ["--sequencia", "treze"])
        self.assertEqual(codigo, 2)
        self.assertIn("Canal inválido", texto)

    def test_ajuda(self):
        codigo, texto = self.rodar([], ["--help"])
        self.assertEqual(codigo, 0)
        self.assertIn("calibrar_tv", texto)


# ============================================================ ARQUIVO
class ArquivoTests(CalibracaoTestCase):
    def test_salvar_cria_diretorio(self):
        destino = Path(self._tmp.name) / "sub" / "sintonia.json"
        caminho = calibrar_tv.salvar({"tecla_confirmar": "ENTER"}, destino)
        self.assertTrue(caminho.exists())
        self.assertEqual(json.loads(caminho.read_text(encoding="utf-8"))["tecla_confirmar"], "ENTER")


if __name__ == "__main__":
    unittest.main()
