"""Controle da TV da sala (F4.5): volume, navegação e sintonia de canais com subcanal.

Nenhum teste toca a rede: `chamar_servico_ha` e `read_entity_state` são substituídos e o
que se verifica é a **sequência de teclas** enviada — que é onde mora o risco, porque a
TV brasileira tem canal 13.1, 13.2, 13.3 e nenhuma tecla de ponto.
"""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from refatored import tv_channels, tv_control
from refatored.command_result import SpokenError

REMOTE = "remote.tv_sala"
PLAYER = "media_player.tv_sala"

AMBIENTE_LIMPO = {
    tv_control.SETA_ENV: "",
    tv_control.TECLA_SUBCANAL_ENV: "",
    tv_control.CONFIRMAR_ENV: "",
    tv_control.PASSOS_ENV: "",
    tv_control.RECEITA_ENV: "",
    tv_control.LIVE_ENV: "",
    tv_control.AVISO_APP_ENV: "0",
    tv_channels.CHANNELS_ENV: "",
}


class TVTestCase(unittest.TestCase):
    def setUp(self):
        ambiente = {
            tv_control.REMOTE_ENV: REMOTE,
            tv_control.MEDIA_PLAYER_ENV: PLAYER,
            tv_control.MODO_ENV: "sintonizar",
            **AMBIENTE_LIMPO,
        }
        self._env = patch.dict(os.environ, ambiente)
        self._env.start()
        tv_channels.recarregar()

        self.chamadas = []
        self.falhar_em = None  # (domínio, serviço) que deve falhar
        self.app = None

        def fake_chamar(domain, service, data):
            self.chamadas.append((domain, service, dict(data)))
            if self.falhar_em and (domain, service) == self.falhar_em:
                return False, "erro simulado"
            return True, ""

        self._patches = [
            patch.object(tv_control, "chamar_servico_ha", side_effect=fake_chamar),
            patch.object(tv_control.time, "sleep", return_value=None),
            patch.object(
                tv_control,
                "read_entity_state",
                side_effect=lambda _e: {"state": "on", "attributes": {"app_name": self.app}} if self.app else None,
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        tv_channels.recarregar()
        self._env.stop()

    def servicos(self):
        return [(dominio, servico) for dominio, servico, _ in self.chamadas]

    def teclas(self):
        return [dados["command"] for _, servico, dados in self.chamadas if servico == "send_command"]


# ============================================================ SINTONIA
class SintoniaTests(TVTestCase):
    """
    Dígitos + confirmação + teclas de subcanal.

    Dois fatos medidos na TV da casa, nesta ordem:
      1. sem confirmação o número é descartado e a tecla age no canal que estava no ar
         (sintoma: "13 e depois 34.1", "4 e depois 34.2", "11 e depois 34.3");
      2. confirmar para no canal **virtual**, então o `.1` também precisa de um toque —
         `13.1` = `1`, `3`, `DPAD_CENTER`, `CHANNEL_UP`.
    """

    def test_canal_1_precisa_de_um_toque_no_subcanal(self):
        fala = tv_control.parse_tv_local("muda pro canal 13")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])
        self.assertIn("13.1", fala)

    def test_canal_com_ponto_nao_manda_ponto(self):
        tv_control.parse_tv_local("canal 13.1")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])

    def test_subcanal_dois_anda_duas_teclas(self):
        fala = tv_control.parse_tv_local("muda pro canal 8.2")
        self.assertEqual(self.teclas(), ["8", "DPAD_CENTER", "CHANNEL_UP", "CHANNEL_UP"])
        self.assertIn("8.2", fala)

    def test_subcanal_quatro_anda_quatro_teclas(self):
        tv_control.parse_tv_local("canal 2.4")
        self.assertEqual(self.teclas(), ["2", "DPAD_CENTER"] + ["CHANNEL_UP"] * 4)

    def test_canal_com_dois_digitos_digita_os_dois(self):
        tv_control.parse_tv_local("canal 32")
        self.assertEqual(self.teclas(), ["3", "2", "DPAD_CENTER", "CHANNEL_UP"])

    def test_canal_falado_por_extenso(self):
        tv_control.parse_tv_local("põe no canal treze ponto um")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])

    def test_fala_traz_o_nome_do_registro(self):
        self.assertIn("Record Rio", tv_control.parse_tv_local("canal 13"))

    def test_regra_auto_nao_manda_toque_no_1(self):
        # Para TV em que confirmar já entra no .1 (o `auto` da calibração).
        with patch.dict(os.environ, {tv_control.PASSOS_ENV: "auto"}):
            tv_control.parse_tv_local("canal 13.1")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER"])

    def test_tecla_de_subcanal_configurada_no_env(self):
        with patch.dict(os.environ, {tv_control.SETA_ENV: "DPAD_UP"}):
            tv_control.parse_tv_local("canal 13.2")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "DPAD_UP", "DPAD_UP"])

    def test_tecla_de_subcanal_aceita_channel_up(self):
        # Regressão do mistério: CHANNEL_UP era trocado por DPAD_UP em silêncio.
        with patch.dict(os.environ, {tv_control.SETA_ENV: "CHANNEL_DOWN"}):
            tv_control.parse_tv_local("canal 13.2")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_DOWN", "CHANNEL_DOWN"])

    def test_passos_fixos_por_configuracao(self):
        with patch.dict(os.environ, {tv_control.PASSOS_ENV: "1"}):
            tv_control.parse_tv_local("canal 8.2")
        self.assertEqual(self.teclas(), ["8", "DPAD_CENTER", "CHANNEL_UP"])

    def test_confirmar_pode_ser_enter(self):
        with patch.dict(os.environ, {tv_control.CONFIRMAR_ENV: "ENTER", tv_control.PASSOS_ENV: "1"}):
            tv_control.parse_tv_local("canal 13")
        self.assertEqual(self.teclas(), ["1", "3", "ENTER", "CHANNEL_UP"])

    def test_confirmar_pode_ser_desligado(self):
        with patch.dict(os.environ, {tv_control.CONFIRMAR_ENV: "NONE", tv_control.PASSOS_ENV: "1"}):
            tv_control.parse_tv_local("canal 13")
        self.assertEqual(self.teclas(), ["1", "3", "CHANNEL_UP"])

    def test_pausa_entre_as_teclas(self):
        tv_control.parse_tv_local("canal 13.2")
        # 1→3, 3→confirmar, confirmar→subcanal e subcanal→subcanal
        self.assertGreaterEqual(tv_control.time.sleep.call_count, 4)

    def test_falha_no_meio_vira_erro_falado(self):
        self.falhar_em = ("remote", "send_command")
        self.assertIsInstance(tv_control.parse_tv_local("canal 13"), SpokenError)

    def test_sobe_e_desce_o_subcanal(self):
        self.chamadas.clear()
        tv_control.parse_tv_local("sobe o subcanal")
        self.assertEqual(self.teclas(), ["CHANNEL_UP"])
        self.chamadas.clear()
        tv_control.parse_tv_local("desce o subcanal")
        self.assertEqual(self.teclas(), ["CHANNEL_DOWN"])

    def test_subcanal_respeita_tecla_configurada(self):
        with patch.dict(os.environ, {tv_control.SETA_ENV: "DPAD_UP"}):
            tv_control.parse_tv_local("sobe o subcanal")
            self.assertEqual(self.teclas(), ["DPAD_UP"])
            self.chamadas.clear()
            tv_control.parse_tv_local("desce o subcanal")
            self.assertEqual(self.teclas(), ["DPAD_DOWN"])


# ============================================================ RECEITA CALIBRADA
class ReceitaTests(TVTestCase):
    def _receita_json(self, dados):
        import json
        from tempfile import TemporaryDirectory

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        arquivo = Path(tmp.name) / "tv_sintonia.json"
        arquivo.write_text(json.dumps(dados), encoding="utf-8")
        return arquivo

    def test_arquivo_calibrado_muda_a_sequencia(self):
        arquivo = self._receita_json({"tecla_confirmar": "ENTER", "tecla_subcanal": "MEDIA_NEXT"})
        with patch.dict(os.environ, {tv_control.RECEITA_ENV: str(arquivo)}):
            tv_control.parse_tv_local("canal 13.2")
        self.assertEqual(self.teclas(), ["1", "3", "ENTER", "MEDIA_NEXT", "MEDIA_NEXT"])

    def test_env_tem_prioridade_sobre_o_arquivo(self):
        arquivo = self._receita_json({"tecla_confirmar": "ENTER"})
        with patch.dict(
            os.environ, {tv_control.RECEITA_ENV: str(arquivo), tv_control.CONFIRMAR_ENV: "DPAD_CENTER"}
        ):
            tv_control.parse_tv_local("canal 13")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])

    def test_arquivo_ilegivel_nao_derruba_a_tv(self):
        from tempfile import TemporaryDirectory

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        arquivo = Path(tmp.name) / "quebrado.json"
        arquivo.write_text("{não é json", encoding="utf-8")
        with patch.dict(os.environ, {tv_control.RECEITA_ENV: str(arquivo)}):
            tv_control.parse_tv_local("canal 13")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])

    def test_valor_invalido_volta_ao_padrao(self):
        with patch.dict(os.environ, {tv_control.CONFIRMAR_ENV: "QUALQUERCOISA"}):
            self.assertEqual(tv_control.receita()["confirmar"], "DPAD_CENTER")
        with patch.dict(os.environ, {tv_control.TECLA_SUBCANAL_ENV: "FOO"}):
            self.assertEqual(tv_control.receita()["subcanal"], "CHANNEL_UP")

    def test_receita_mostra_de_onde_vem(self):
        with patch.dict(os.environ, {tv_control.RECEITA_ENV: ""}):
            cfg = tv_control.receita()
        self.assertFalse(cfg["calibrada"])
        self.assertTrue(cfg["arquivo"].endswith("tv_sintonia.json"))

    def test_passos_auto_sub_e_numero(self):
        self.assertEqual(tv_control.passos_subcanal(1, "sub"), 1)
        self.assertEqual(tv_control.passos_subcanal(3, "sub"), 3)
        self.assertEqual(tv_control.passos_subcanal(1, "auto"), 0)
        self.assertEqual(tv_control.passos_subcanal(3, "auto"), 2)
        self.assertEqual(tv_control.passos_subcanal(4, "2"), 2)
        self.assertEqual(tv_control.passos_subcanal(4, "lixo"), 4)  # lixo = padrão `sub`

    def test_padrao_sem_configuracao_e_sub(self):
        with patch.dict(os.environ, {tv_control.RECEITA_ENV: ""}):
            self.assertEqual(tv_control.receita()["passos"], "sub")


# ============================================================ APELIDOS
class ApelidosTests(TVTestCase):
    def test_record_por_nome(self):
        fala = tv_control.parse_tv_local("Aurora, coloque na Record na TV sala")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])
        self.assertIn("Record", fala)

    def test_globo_e_4_1(self):
        tv_control.parse_tv_local("põe na Globo")
        self.assertEqual(self.teclas(), ["4", "DPAD_CENTER", "CHANNEL_UP"])

    def test_subcanal_por_nome(self):
        fala = tv_control.parse_tv_local("coloca na Rede Vida Educação")
        self.assertEqual(self.teclas(), ["3", "4", "DPAD_CENTER"] + ["CHANNEL_UP"] * 3)
        self.assertIn("34.3", fala)

    def test_apelido_mais_longo_ganha(self):
        tv_control.parse_tv_local("quero ver record news")
        self.assertEqual(self.teclas(), ["5", "2", "DPAD_CENTER", "CHANNEL_UP"])

    def test_nome_de_canal_sem_a_palavra_tv(self):
        tv_control.parse_tv_local("muda pra Band")
        self.assertEqual(self.teclas(), ["7", "DPAD_CENTER", "CHANNEL_UP"])

    def test_sem_verbo_de_troca_nao_e_comando(self):
        # "a Record passou a novela" é conversa, não sintonia.
        self.assertIsNone(tv_control.parse_tv_local("a Record passou a novela ontem"))

    def test_canal_desconhecido_avisa_em_vez_de_inventar(self):
        resposta = tv_control.parse_tv_local("muda pro canal do esporte")
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("tv_channels.json", resposta)
        self.assertEqual(self.chamadas, [])

    def test_muda_de_canal_sem_numero_vai_para_o_proximo(self):
        tv_control.parse_tv_local("muda de canal")
        self.assertEqual(self.teclas(), ["CHANNEL_UP"])


# ============================================================ MODOS
class ModosTests(TVTestCase):
    def test_modo_canal_usa_o_media_player_e_depois_o_subcanal(self):
        with patch.dict(os.environ, {tv_control.MODO_ENV: "channel"}):
            fala = tv_control.parse_tv_local("canal 13.2")
        self.assertEqual(self.servicos()[0], ("media_player", "play_media"))
        play = [d for _, s_, d in self.chamadas if s_ == "play_media"][0]
        self.assertEqual(play["media_content_id"], 13)
        self.assertIsInstance(play["media_content_id"], int)
        self.assertEqual(play["media_content_type"], "channel")
        self.assertEqual(self.teclas(), ["CHANNEL_UP", "CHANNEL_UP"])
        self.assertIn("13.2", fala)

    def test_modo_canal_no_1_ainda_anda_um_toque(self):
        with patch.dict(os.environ, {tv_control.MODO_ENV: "channel"}):
            tv_control.parse_tv_local("canal 13.1")
        self.assertEqual(self.servicos(), [("media_player", "play_media"), ("remote", "send_command")])
        self.assertEqual(self.teclas(), ["CHANNEL_UP"])

    def test_modo_canal_cai_para_digitacao_se_o_play_media_falhar(self):
        with patch.dict(os.environ, {tv_control.MODO_ENV: "channel"}):
            self.falhar_em = ("media_player", "play_media")
            fala = tv_control.parse_tv_local("canal 13.1")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])
        self.assertIn("13.1", fala)

    def test_modo_digitos_confirma_e_nao_anda_subcanal(self):
        with patch.dict(os.environ, {tv_control.MODO_ENV: "digitos"}):
            tv_control.parse_tv_local("canal 13.2")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER"])

    def test_abre_o_app_de_tv_ao_vivo_quando_configurado(self):
        with patch.dict(os.environ, {tv_control.LIVE_ENV: "com.example.livetv"}):
            tv_control.parse_tv_local("canal 13")
        self.assertEqual(self.servicos()[0], ("media_player", "play_media"))
        self.assertEqual(self.chamadas[0][2]["media_content_type"], "app")
        self.assertEqual(self.teclas(), ["1", "3", "DPAD_CENTER", "CHANNEL_UP"])


# ============================================================ AVISO DE APP
class AvisoAppTests(TVTestCase):
    def test_avisa_quando_a_tv_esta_no_netflix(self):
        self.app = "Netflix"
        with patch.dict(os.environ, {tv_control.AVISO_APP_ENV: "1"}):
            fala = tv_control.parse_tv_local("canal 13")
        self.assertIn("Netflix", fala)

    def test_nao_avisa_no_app_de_tv(self):
        self.app = "TV ao vivo"
        with patch.dict(os.environ, {tv_control.AVISO_APP_ENV: "1"}):
            fala = tv_control.parse_tv_local("canal 13")
        self.assertNotIn("sair do app", fala)

    def test_aviso_desligado_por_configuracao(self):
        self.app = "YouTube"
        fala = tv_control.parse_tv_local("canal 13")
        self.assertNotIn("YouTube", fala)


# ============================================================ REGISTRO
class RegistroTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {tv_channels.CHANNELS_ENV: ""})
        self._env.start()
        tv_channels.recarregar()

    def tearDown(self):
        tv_channels.recarregar()
        self._env.stop()

    def test_padrao_e_o_rio_de_janeiro(self):
        canais = {tv_channels.numero(c): c["nome"] for c in tv_channels.canais()}
        self.assertEqual(canais["13.1"], "Record Rio")
        self.assertEqual(canais["4.1"], "TV Globo")
        self.assertEqual(canais["11.1"], "SBT Rio")
        self.assertEqual(canais["34.3"], "Rede Vida Educação")
        self.assertEqual(canais["8.2"], "RBI TV (2)")

    def test_arquivo_json_substitui_o_padrao(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as tmp:
            arquivo = Path(tmp) / "canais.json"
            arquivo.write_text(
                json.dumps({"canais": [{"canal": 5, "sub": 3, "nome": "Canal Teste", "aliases": ["teste"]}]}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {tv_channels.CHANNELS_ENV: str(arquivo)}):
                tv_channels.recarregar()
                entrada = tv_channels.resolver("põe no teste")
                self.assertEqual((entrada["canal"], entrada["sub"]), (5, 3))
                self.assertIsNone(tv_channels.resolver("record"))

    def test_json_invalido_cai_para_o_padrao(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as tmp:
            arquivo = Path(tmp) / "quebrado.json"
            arquivo.write_text("{isso não é json", encoding="utf-8")
            with patch.dict(os.environ, {tv_channels.CHANNELS_ENV: str(arquivo)}):
                tv_channels.recarregar()
                self.assertIsNotNone(tv_channels.resolver("record"))

    def test_canal_invalido_no_json_e_ignorado(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as tmp:
            arquivo = Path(tmp) / "canais.json"
            arquivo.write_text(
                json.dumps({"canais": [{"canal": "abc"}, {"canal": 7, "nome": "Bom"}]}), encoding="utf-8"
            )
            with patch.dict(os.environ, {tv_channels.CHANNELS_ENV: str(arquivo)}):
                tv_channels.recarregar()
                canais = tv_channels.canais()
                self.assertEqual([c["nome"] for c in canais], ["Bom"])

    def test_recarregar_pega_edicao_sem_reiniciar(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as tmp:
            arquivo = Path(tmp) / "canais.json"
            arquivo.write_text(json.dumps({"canais": [{"canal": 3, "nome": "A", "aliases": ["aa"]}]}), encoding="utf-8")
            with patch.dict(os.environ, {tv_channels.CHANNELS_ENV: str(arquivo)}):
                tv_channels.recarregar()
                self.assertEqual(tv_channels.resolver("aa")["canal"], 3)
                arquivo.write_text(json.dumps({"canais": [{"canal": 9, "nome": "B", "aliases": ["bb"]}]}), encoding="utf-8")
                tv_channels.recarregar()
                self.assertEqual(tv_channels.resolver("bb")["canal"], 9)

    def test_exemplo_do_repositorio_e_valido(self):
        from pathlib import Path

        exemplo = Path(__file__).resolve().parents[2] / "config" / "tv_channels.example.json"
        self.assertTrue(exemplo.exists())
        with patch.dict(os.environ, {tv_channels.CHANNELS_ENV: str(exemplo)}):
            tv_channels.recarregar()
            self.assertEqual(tv_channels.resolver("record")["canal"], 13)


# ============================================================ VOLUME
class VolumeTests(TVTestCase):
    def test_aumenta_o_volume_da_tv(self):
        fala = tv_control.parse_tv_local("aumenta o volume da tv")
        self.assertEqual(self.servicos(), [("media_player", "volume_up")])
        self.assertEqual(self.chamadas[0][2]["entity_id"], PLAYER)
        self.assertIn("Aumentei", fala)

    def test_abaixa_o_volume_da_televisao(self):
        fala = tv_control.parse_tv_local("abaixa o volume da televisão")
        self.assertEqual(self.servicos(), [("media_player", "volume_down")])
        self.assertIn("Abaixei", fala)

    def test_em_n_com_verbo_de_subir_sao_passos(self):
        tv_control.parse_tv_local("sobe o volume da tv em 3")
        self.assertEqual(self.servicos(), [("media_player", "volume_up")] * 3)

    def test_passos_limitados(self):
        tv_control.parse_tv_local("abaixa o volume da tv em 50")
        self.assertEqual(len(self.servicos()), 10)

    def test_volume_absoluto_vira_fracao(self):
        fala = tv_control.parse_tv_local("volume da tv em 30")
        self.assertEqual(self.servicos(), [("media_player", "volume_set")])
        self.assertAlmostEqual(self.chamadas[0][2]["volume_level"], 0.3)
        self.assertIn("30 por cento", fala)

    def test_volume_absoluto_limitado_a_100(self):
        tv_control.parse_tv_local("volume da tv em 150")
        self.assertAlmostEqual(self.chamadas[0][2]["volume_level"], 1.0)

    def test_silencia_a_tv(self):
        tv_control.parse_tv_local("silencia a tv")
        self.assertEqual(self.servicos(), [("media_player", "volume_mute")])
        self.assertTrue(self.chamadas[0][2]["is_volume_muted"])

    def test_tira_o_mudo(self):
        fala = tv_control.parse_tv_local("tira o mudo da tv")
        self.assertFalse(self.chamadas[0][2]["is_volume_muted"])
        self.assertIn("mudo", fala)

    def test_sem_player_avisa(self):
        with patch.dict(os.environ, {tv_control.MEDIA_PLAYER_ENV: ""}), patch.object(
            tv_control, "fetch_all_states", return_value={}
        ):
            resposta = tv_control.parse_tv_local("aumenta o volume da tv")
        self.assertIsInstance(resposta, SpokenError)

    def test_volume_do_sistema_nao_e_da_tv(self):
        # Regressão: "aumenta o volume" é o som da casa (audio_manager), não a TV.
        self.assertIsNone(tv_control.parse_tv_local("aumenta o volume"))


# ============================================================ CANAIS AO VIVO
class CanaisAoVivoTests(TVTestCase):
    def test_proximo_canal(self):
        fala = tv_control.parse_tv_local("próximo canal")
        self.assertEqual(self.teclas(), ["CHANNEL_UP"])
        self.assertIn("Próximo", fala)

    def test_canal_anterior(self):
        tv_control.parse_tv_local("volta o canal")
        self.assertEqual(self.teclas(), ["CHANNEL_DOWN"])

    def test_tecla_recusada_vira_erro_falado(self):
        self.falhar_em = ("remote", "send_command")
        resposta = tv_control.parse_tv_local("próximo canal")
        self.assertIsInstance(resposta, SpokenError)

    def test_pergunta_de_canal_nao_troca_nada(self):
        self.assertIsNone(tv_control.parse_tv_local("que canal está passando na tv?"))


# ============================================================ NAVEGAÇÃO
class NavegacaoTests(TVTestCase):
    def test_teclas_de_navegacao(self):
        casos = {
            "aperta o ok na tv": "DPAD_CENTER",
            "aperta pra cima na tv": "DPAD_UP",
            "clica no menu da tv": "MENU",
            "volta na tv": "BACK",
            "vai pra home da tv": "HOME",
            "abre o guia na tv": "GUIDE",
        }
        for frase, esperado in casos.items():
            with self.subTest(frase=frase):
                self.chamadas.clear()
                tv_control.parse_tv_local(frase)
                self.assertEqual(self.teclas(), [esperado])

    def test_direcao_solta_com_tv(self):
        tv_control.parse_tv_local("vai pra direita na tv")
        self.assertEqual(self.teclas(), ["DPAD_RIGHT"])

    def test_pausa_e_play(self):
        self.chamadas.clear()
        tv_control.parse_tv_local("pausa a tv")
        self.assertEqual(self.teclas(), ["MEDIA_PAUSE"])
        self.chamadas.clear()
        tv_control.parse_tv_local("dá play na tv")
        self.assertEqual(self.teclas(), ["MEDIA_PLAY"])

    def test_musica_nao_e_sequestrada(self):
        self.assertIsNone(tv_control.parse_tv_local("pausa a música"))

    def test_comando_de_luz_nao_casa(self):
        self.assertIsNone(tv_control.parse_tv_local("liga a luz da sala"))


# ============================================================ DESCOBERTA
class DescobertaTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {})
        self._env.start()
        for var in (tv_control.REMOTE_ENV, tv_control.MEDIA_PLAYER_ENV):
            os.environ.pop(var, None)

    def tearDown(self):
        self._env.stop()

    def test_env_tem_prioridade(self):
        with patch.dict(os.environ, {tv_control.REMOTE_ENV: "remote.quarto"}):
            remoto, _ = tv_control.entidades()
        self.assertEqual(remoto, "remote.quarto")

    def test_descobre_pelo_atributo_da_integracao(self):
        states = {
            "remote.tv_sala": {"attributes": {"current_activity": "TV Live"}},
            "media_player.tv_sala": {"attributes": {"app_id": "com.google.android.tvlauncher"}},
        }
        with patch.object(tv_control, "fetch_all_states", return_value=states):
            remoto, player = tv_control.entidades()
        self.assertEqual(remoto, "remote.tv_sala")
        self.assertEqual(player, "media_player.tv_sala")

    def test_descobre_pelo_nome_quando_falta_atributo(self):
        states = {"remote.controle_tv": {"attributes": {}}}
        with patch.object(tv_control, "fetch_all_states", return_value=states):
            remoto, _ = tv_control.entidades()
        self.assertEqual(remoto, "remote.controle_tv")

    def test_sem_entidade_nenhuma(self):
        with patch.object(tv_control, "fetch_all_states", return_value={}):
            remoto, player = tv_control.entidades()
        self.assertIsNone(remoto)
        self.assertIsNone(player)

    def test_estado_da_tv(self):
        estado = {"state": "playing", "attributes": {"volume_level": 0.35, "app_name": "TV Live"}}
        with patch.dict(os.environ, {tv_control.MEDIA_PLAYER_ENV: PLAYER}), patch.object(
            tv_control, "read_entity_state", return_value=estado
        ):
            dados = tv_control.estado_tv()
        self.assertEqual(dados["volume"], 35)
        self.assertEqual(dados["app"], "TV Live")

    @patch.object(tv_control, "read_entity_state", return_value=None)
    def test_estado_indisponivel(self, _mock):
        with patch.dict(os.environ, {tv_control.MEDIA_PLAYER_ENV: PLAYER}):
            self.assertEqual(tv_control.estado_tv(), {})


if __name__ == "__main__":
    unittest.main()
