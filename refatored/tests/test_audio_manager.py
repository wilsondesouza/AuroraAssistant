"""Camada de áudio: volume, earcons, Modo Noturno, ducking e comandos de voz.

Nenhum teste abre microfone, toca som ou chama rede: `subprocess`, `shutil.which`
e o `MusicPlayer` são mockados, e os earcons são escritos num diretório temporário.
"""

import unittest
import wave
from datetime import datetime, time as dtime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from refatored import audio_manager as am

AMIXER_SAIDA_75 = "Front Left: Playback 75 [78%] [-10.00dB] [on]\nFront Right: Playback 75 [78%] [on]\n"


class BaseAudioTest(unittest.TestCase):
    def setUp(self):
        am._reset_backend_cache()
        with am._duck_lock:
            am._duck_depth = 0
        am.clear_stop_request()

    def tearDown(self):
        am._reset_backend_cache()
        with am._duck_lock:
            am._duck_depth = 0
        am.clear_stop_request()


# ============================================================== VOLUME
class VolumeTests(BaseAudioTest):
    def test_le_o_primeiro_percentual_do_amixer(self):
        with patch.object(am, "_amixer", return_value=AMIXER_SAIDA_75):
            self.assertEqual(am.get_volume(), 78)

    def test_amixer_ausente_devolve_none(self):
        with patch.object(am.shutil, "which", return_value=None), patch.object(
            am, "_run"
        ) as run:
            self.assertIsNone(am.get_volume())
        run.assert_not_called()

    def test_saida_ilegivel_devolve_none(self):
        with patch.object(am, "_amixer", return_value="sem percentual aqui"):
            self.assertIsNone(am.get_volume())

    @patch.object(am.shutil, "which", return_value="/usr/bin/amixer")
    @patch.object(am, "_run", return_value="")
    def test_comando_respeita_card_e_controle(self, run, _which):
        with patch.object(am, "VOZ_VOLUME_CARD", "1"), patch.object(
            am, "VOZ_VOLUME_CONTROL", "Master"
        ):
            self.assertTrue(am.set_volume(50))
        comando = run.call_args_list[0][0][0]
        self.assertEqual(comando[-4:], ["-c", "1", "sset", "Master 50%"])

    @patch.object(am.shutil, "which", return_value="/usr/bin/amixer")
    @patch.object(am, "_run", return_value="")
    def test_volume_acima_de_cem_e_limitado(self, run, _which):
        am.set_volume(150)
        self.assertIn("Master 100%", run.call_args_list[0][0][0])

    @patch.object(am.shutil, "which", return_value="/usr/bin/amixer")
    @patch.object(am, "_run", return_value="")
    def test_volume_zero_nao_desmuta(self, run, _which):
        am.set_volume(0)
        comandos = [" ".join(call[0][0]) for call in run.call_args_list]
        self.assertFalse(any("unmute" in c for c in comandos))

    @patch.object(am.shutil, "which", return_value="/usr/bin/amixer")
    @patch.object(am, "_run", return_value="")
    def test_volume_positivo_desmuta(self, run, _which):
        am.set_volume(40)
        comandos = [" ".join(call[0][0]) for call in run.call_args_list]
        self.assertTrue(any("unmute" in c for c in comandos))

    @patch.object(am, "set_volume", return_value=True)
    @patch.object(am, "get_volume", return_value=90)
    def test_aumentar_acima_de_cem_estaciona_no_maximo(self, _get, _set):
        self.assertEqual(am.adjust_volume(15), 100)

    @patch.object(am, "set_volume", return_value=True)
    @patch.object(am, "get_volume", return_value=10)
    def test_baixar_respeita_piso_minimo(self, _get, _set):
        self.assertEqual(am.adjust_volume(-50), am._VOLUME_MIN_PCT)

    @patch.object(am, "get_volume", return_value=None)
    def test_ajuste_sem_leitura_devolve_none(self, _get):
        self.assertIsNone(am.adjust_volume(15))

    @patch.object(am, "is_night_mode", return_value=False)
    def test_teto_de_volume_de_dia_e_o_do_tts(self, _night):
        from refatored.config import TTS_VOLUME_LEVEL

        self.assertEqual(am.tts_volume_ceiling(), TTS_VOLUME_LEVEL)

    @patch.object(am, "is_night_mode", return_value=True)
    def test_teto_de_volume_a_noite_e_reduzido(self, _night):
        self.assertLessEqual(am.tts_volume_ceiling(), am.NIGHT_MODE_TTS_VOLUME_PCT)


# ============================================================== MODO NOTURNO
class NightModeWindowTests(BaseAudioTest):
    def test_janela_normal_e_cruzando_meia_noite(self):
        self.assertTrue(am._in_window(dtime(23, 0), dtime(22, 0), dtime(7, 0)))
        self.assertTrue(am._in_window(dtime(3, 0), dtime(22, 0), dtime(7, 0)))
        self.assertFalse(am._in_window(dtime(12, 0), dtime(22, 0), dtime(7, 0)))
        self.assertTrue(am._in_window(dtime(13, 0), dtime(12, 0), dtime(18, 0)))
        self.assertFalse(am._in_window(dtime(18, 0), dtime(12, 0), dtime(18, 0)))

    def test_janela_zero_nao_e_eterna(self):
        self.assertFalse(am._in_window(dtime(10, 0), dtime(10, 0), dtime(10, 0)))

    def test_parse_de_horario(self):
        self.assertEqual(am._parse_hhmm("22:00"), dtime(22, 0))
        self.assertEqual(am._parse_hhmm("7"), dtime(7, 0))
        self.assertEqual(am._parse_hhmm("6:30"), dtime(6, 30))
        for invalido in ("", "25:00", "22:75", "vinte e duas", "22:00:00"):
            self.assertIsNone(am._parse_hhmm(invalido), invalido)


class NightModeStateTests(BaseAudioTest):
    def _estado(self, agora: datetime, manual=None, habilitado=True, inicio="22:00", fim="07:00"):
        with patch.object(am.storage, "get_setting", return_value=manual), patch.object(
            am, "NIGHT_MODE_ENABLED", habilitado
        ), patch.object(am, "NIGHT_MODE_START", inicio), patch.object(am, "NIGHT_MODE_END", fim):
            return am.is_night_mode(agora)

    @staticmethod
    def _as(hora, minuto=0):
        return datetime(2026, 11, 27, hora, minuto)

    def test_bordas_da_janela(self):
        self.assertFalse(self._estado(self._as(21, 59)))
        self.assertTrue(self._estado(self._as(22, 0)))
        self.assertTrue(self._estado(self._as(6, 59)))
        self.assertFalse(self._estado(self._as(7, 0)))
        self.assertFalse(self._estado(self._as(12, 0)))

    def test_acionamento_manual_vence_a_janela(self):
        self.assertTrue(self._estado(self._as(12, 0), manual="1"))
        self.assertFalse(self._estado(self._as(23, 0), manual="0"))

    def test_desabilitado_ignora_a_janela(self):
        self.assertFalse(self._estado(self._as(23, 0), habilitado=False))

    def test_janela_invalida_cai_para_manual(self):
        self.assertFalse(self._estado(self._as(23, 0), inicio="22:xx"))

    @patch.object(am, "set_volume", return_value=True)
    @patch.object(am, "get_volume", return_value=80)
    @patch.object(am.storage, "set_setting", return_value=True)
    def test_ativar_guarda_volume_anterior_e_aplica_limite(self, set_setting, _get, set_vol):
        am.set_night_mode(True)
        chaves = {call[0][0]: call[0][1] for call in set_setting.call_args_list}
        self.assertEqual(chaves.get("volume_before_night"), "80")
        self.assertEqual(chaves.get("night_mode_manual"), "1")
        set_vol.assert_called_with(am.NIGHT_MODE_VOLUME_PCT, unmute=False)

    @patch.object(am, "set_volume", return_value=True)
    @patch.object(am.storage, "get_setting", return_value="80")
    @patch.object(am.storage, "set_setting", return_value=True)
    def test_desativar_restaura_volume(self, _set, _get, set_vol):
        am.set_night_mode(False)
        set_vol.assert_called_with(80)

    @patch.object(am, "set_volume", return_value=True)
    @patch.object(am.storage, "get_setting", return_value="lixo")
    @patch.object(am.storage, "set_setting", return_value=True)
    def test_volume_anterior_corrompido_nao_quebra(self, _set, _get, set_vol):
        am.set_night_mode(False)
        set_vol.assert_called_with(70)

    @patch.object(am, "set_volume", return_value=True)
    @patch.object(am, "get_volume", return_value=80)
    @patch.object(am, "is_night_mode", return_value=True)
    @patch.object(am.storage, "set_setting", return_value=True)
    def test_sincronizacao_e_idempotente(self, _set, _night, _get, _setv):
        am.sync_night_mode_volume()
        self.assertEqual(_setv.call_count, 1)
        with patch.object(am, "get_volume", return_value=am.NIGHT_MODE_VOLUME_PCT):
            am.sync_night_mode_volume()
        self.assertEqual(_setv.call_count, 1)


# ============================================================== EARCONS
class EarconTests(BaseAudioTest):
    def setUp(self):
        super().setUp()
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "earcons"

    def tearDown(self):
        self._tmp.cleanup()
        super().tearDown()

    def test_gera_todos_os_earcons_validos(self):
        gerados = am.ensure_earcons(self.dir)
        self.assertEqual(set(gerados), set(am.EARCON_SPECS))
        for nome in am.EARCON_SPECS:
            caminho = self.dir / f"{nome}.wav"
            self.assertTrue(caminho.exists(), nome)
            with wave.open(str(caminho), "rb") as arquivo:
                self.assertEqual(arquivo.getnchannels(), 1)
                self.assertEqual(arquivo.getsampwidth(), 2)
                self.assertEqual(arquivo.getframerate(), am._EARCON_SAMPLE_RATE)
                self.assertGreater(arquivo.getnframes(), 0)
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_geracao_e_idempotente(self):
        am.ensure_earcons(self.dir)
        antes = (self.dir / "done.wav").stat().st_mtime_ns
        am.ensure_earcons(self.dir)
        self.assertEqual((self.dir / "done.wav").stat().st_mtime_ns, antes)

    def test_force_regenera(self):
        am.ensure_earcons(self.dir)
        antes = (self.dir / "done.wav").stat().st_mtime_ns
        am.ensure_earcons(self.dir, force=True)
        self.assertNotEqual((self.dir / "done.wav").stat().st_mtime_ns, antes)

    def test_arquivo_truncado_e_regenerado(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "done.wav").write_bytes(b"PK")  # menor que o cabeçalho WAV
        am.ensure_earcons(self.dir)
        with wave.open(str(self.dir / "done.wav"), "rb") as arquivo:
            self.assertGreater(arquivo.getnframes(), 0)

    def test_toca_earcon_existente_pelo_barramento_unico(self):
        with patch.object(am, "EARCONS_DIR", self.dir), patch.object(
            am, "EARCONS_ENABLED", True
        ), patch.object(am, "is_night_mode", return_value=False), patch(
            "refatored.speech_output.play_audio_file", return_value=True
        ) as play:
            self.assertTrue(am.play_earcon("done"))
        play.assert_called_once()
        self.assertTrue(str(play.call_args[0][0]).endswith("done.wav"))

    def test_desabilitado_nao_toca(self):
        with patch.object(am, "EARCONS_ENABLED", False), patch(
            "refatored.speech_output.play_audio_file"
        ) as play:
            self.assertFalse(am.play_earcon("done"))
        play.assert_not_called()

    def test_modo_noturno_silencia_ouvindo_mas_mantem_erro(self):
        with patch.object(am, "EARCONS_DIR", self.dir), patch.object(
            am, "EARCONS_ENABLED", True
        ), patch.object(am, "is_night_mode", return_value=True), patch(
            "refatored.speech_output.play_audio_file", return_value=True
        ) as play:
            self.assertFalse(am.play_earcon("listening"))
            play.assert_not_called()

            self.assertFalse(am.play_earcon("thinking"))
            play.assert_not_called()

            self.assertTrue(am.play_earcon("error"))
            play.assert_called_once()

    def test_nome_desconhecido_nao_toca(self):
        with patch("refatored.speech_output.play_audio_file") as play:
            self.assertFalse(am.play_earcon("inexistente"))
        play.assert_not_called()


# ============================================================== DUCKING
class DuckingBackendTests(BaseAudioTest):
    @patch.object(am.shutil, "which", side_effect=lambda nome: "/usr/bin/pactl" if nome == "pactl" else None)
    def test_auto_prefere_pactl(self, _which):
        self.assertEqual(am.detect_backend(), "pactl")

    @patch.object(am, "_music_control_exists", return_value=True)
    @patch.object(am.shutil, "which", return_value=None)
    def test_auto_cai_para_softvol(self, _which, _existe):
        self.assertEqual(am.detect_backend(), "alsasoftvol")

    @patch.object(am, "_music_control_exists", return_value=False)
    @patch.object(am.shutil, "which", return_value=None)
    def test_auto_cai_para_pausa(self, _which, _existe):
        self.assertEqual(am.detect_backend(), "pause")

    @patch.object(am.shutil, "which", return_value=None)
    @patch.object(am, "DUCKING_BACKEND", "pactl")
    def test_backend_explicito_invalido_degrada_com_aviso(self, _which):
        with self.assertLogs("refatored.audio_manager", level="WARNING"):
            self.assertEqual(am.detect_backend(), "pause")

    @patch.object(am.shutil, "which", side_effect=lambda nome: "/usr/bin/pactl" if nome == "pactl" else None)
    def test_deteccao_e_cacheada(self, _which):
        self.assertEqual(am.detect_backend(), "pactl")
        self.assertEqual(am.detect_backend(), "pactl")
        self.assertEqual(_which.call_count, 1)


class DuckingBehaviorTests(BaseAudioTest):
    def _player(self, tocando=True):
        player = Mock()
        player.is_playing = tocando
        player.suspend = Mock(return_value=True)
        player.resume = Mock(return_value=True)
        return player

    def test_sem_musica_nao_mexe_em_nada(self):
        player = self._player(tocando=False)
        with patch.object(am, "music_player", player):
            self.assertFalse(am.duck())
            player.suspend.assert_not_called()
        with am._duck_lock:
            self.assertEqual(am._duck_depth, 0)

    def test_backend_pausa_suspende_e_retoma(self):
        player = self._player()
        with patch.object(am, "music_player", player), patch.object(
            am, "detect_backend", return_value="pause"
        ):
            self.assertTrue(am.duck())
            player.suspend.assert_called_once()
            self.assertTrue(am.unduck())
            player.resume.assert_called_once()

    def test_backend_pactl_mexe_so_no_stream_da_musica(self):
        player = self._player()
        saida = (
            "Sink Input #12\n\tProperties:\n\t\tapplication.process.binary = \"firefox\"\n"
            "Sink Input #13\n\tProperties:\n\t\tapplication.process.binary = \"mpg123\"\n"
        )
        with patch.object(am, "music_player", player), patch.object(
            am, "detect_backend", return_value="pactl"
        ), patch.object(am.shutil, "which", return_value="/usr/bin/pactl"), patch.object(
            am, "_run", return_value=saida
        ) as run:
            am.duck()
            comando = run.call_args_list[-1][0][0]
            self.assertEqual(comando[-3:], ["set-sink-input-volume", "13", f"{am.DUCKING_LEVEL_PCT}%"])
            am.unduck()
            comando = run.call_args_list[-1][0][0]
            self.assertEqual(comando[-1], "100%")

    def test_backend_softvol_usa_o_controle_da_musica(self):
        player = self._player()
        with patch.object(am, "music_player", player), patch.object(
            am, "detect_backend", return_value="alsasoftvol"
        ), patch.object(am, "AUDIO_MUSIC_CONTROL", "Music"), patch.object(
            am, "_amixer", return_value=""
        ) as amixer:
            am.duck()
            self.assertIn("Music", amixer.call_args_list[0][0][1])

    def test_contexto_aninhado_so_restaura_no_ultimo(self):
        player = self._player()
        with patch.object(am, "music_player", player), patch.object(
            am, "detect_backend", return_value="pause"
        ):
            with am.ducked():
                with am.ducked():
                    pass
                self.assertEqual(player.resume.call_count, 0)
            player.suspend.assert_called_once()
            player.resume.assert_called_once()

    def test_excecao_no_contexto_restaura_a_musica(self):
        player = self._player()
        with patch.object(am, "music_player", player), patch.object(
            am, "detect_backend", return_value="pause"
        ):
            with self.assertRaises(RuntimeError):
                with am.ducked():
                    raise RuntimeError("TTS caiu")
            player.resume.assert_called_once()
        with am._duck_lock:
            self.assertEqual(am._duck_depth, 0)

    def test_desabilitado_nao_interfere(self):
        player = self._player()
        with patch.object(am, "music_player", player), patch.object(am, "DUCKING_ENABLED", False):
            with am.ducked():
                pass
            player.suspend.assert_not_called()

    def test_unduck_sem_duck_e_inofensivo(self):
        self.assertFalse(am.unduck())


# ============================================================== COMANDOS DE VOZ
@patch.object(am, "is_night_mode", return_value=False)
class AudioCommandTests(BaseAudioTest):
    def test_aumenta_o_volume(self, _night):
        with patch.object(am, "adjust_volume", return_value=65) as adjust:
            resposta = am.handle_audio_command_local("aumenta o volume")
        self.assertEqual(resposta, "Aumentei, tá em sessenta e cinco por cento.")
        adjust.assert_called_once_with(am.VOLUME_STEP_PCT)

    def test_fala_mais_baixo_vira_passo_negativo(self, _night):
        with patch.object(am, "adjust_volume", return_value=20) as adjust:
            resposta = am.handle_audio_command_local("fala mais baixo")
        self.assertIn("vinte por cento", resposta)
        adjust.assert_called_once_with(-am.VOLUME_STEP_PCT)

    def test_volume_em_numero(self, _night):
        with patch.object(am, "set_volume", return_value=True) as set_vol:
            resposta = am.handle_audio_command_local("volume em 50")
        set_vol.assert_called_once_with(50)
        self.assertEqual(resposta, "Pronto, volume em cinquenta por cento.")

    def test_volume_em_palavras(self, _night):
        with patch.object(am, "set_volume", return_value=True) as set_vol:
            am.handle_audio_command_local("põe o volume em quarenta")
        set_vol.assert_called_once_with(40)

    def test_volume_zero_avisa_silencio(self, _night):
        with patch.object(am, "set_volume", return_value=True):
            self.assertIn("Silêncio total", am.handle_audio_command_local("volume em 0"))

    def test_teto_e_minimo_avisam(self, _night):
        with patch.object(am, "adjust_volume", return_value=100):
            self.assertIn("máximo", am.handle_audio_command_local("aumenta o volume"))
        with patch.object(am, "adjust_volume", return_value=am._VOLUME_MIN_PCT):
            self.assertIn("mínimo", am.handle_audio_command_local("abaixa o volume"))

    def test_falha_no_mixer_nao_mente_para_o_usuario(self, _night):
        with patch.object(am, "set_volume", return_value=False):
            self.assertIn("não consegui", am.handle_audio_command_local("volume em 30"))
        with patch.object(am, "adjust_volume", return_value=None):
            self.assertIn("não consegui", am.handle_audio_command_local("aumenta o volume"))

    def test_ativa_e_desativa_modo_noturno(self, _night):
        with patch.object(am, "set_night_mode", return_value=True) as set_night:
            resposta = am.handle_audio_command_local("ativa o modo noturno")
            set_night.assert_called_once_with(True)
        self.assertIn("Modo noturno ativado", resposta)

        with patch.object(am, "set_night_mode", return_value=True) as set_night:
            am.handle_audio_command_local("desliga o modo noturno")
            set_night.assert_called_once_with(False)

    def test_status_do_modo_noturno_com_pergunta(self, _night):
        with patch.object(am, "is_night_mode", return_value=True):
            self.assertIn("modo noturno está ativo", am.handle_audio_command_local("tá no modo noturno?"))
        with patch.object(am, "is_night_mode", return_value=False):
            self.assertIn("desligado", am.handle_audio_command_local("modo noturno?"))

    # ---- casos negativos: o parser não pode sequestrar outros domínios ----
    def test_nao_sequestra_comando_de_luz(self, _night):
        with patch.object(am, "adjust_volume") as adjust, patch.object(am, "set_volume") as set_vol:
            self.assertIsNone(am.handle_audio_command_local("abaixa a luz da sala"))
            self.assertIsNone(am.handle_audio_command_local("aumenta a luz do quarto"))
            self.assertIsNone(am.handle_audio_command_local("apaga a luz da varanda"))
        adjust.assert_not_called()
        set_vol.assert_not_called()

    def test_nao_sequestra_comando_de_musica(self, _night):
        with patch.object(am, "adjust_volume") as adjust:
            self.assertIsNone(am.handle_audio_command_local("solta o som"))
            self.assertIsNone(am.handle_audio_command_local("toca uma música"))
        adjust.assert_not_called()

    def test_negacao_e_ignorada(self, _night):
        with patch.object(am, "adjust_volume") as adjust, patch.object(am, "set_volume") as set_vol:
            for frase in (
                "não aumenta o volume",
                "não abaixa o volume",
                "não quero que diminui o volume",
            ):
                self.assertIsNone(am.handle_audio_command_local(frase), frase)
        adjust.assert_not_called()
        set_vol.assert_not_called()

    def test_conversa_comum_segue_para_a_llm(self, _night):
        for frase in ("quanto tempo falta pro timer", "como está o tempo hoje", "conta uma piada"):
            self.assertIsNone(am.handle_audio_command_local(frase), frase)

    def test_mensagem_vazia(self, _night):
        self.assertIsNone(am.handle_audio_command_local(""))
        self.assertIsNone(am.handle_audio_command_local("   "))


# ============================================================== BARGE-IN / BOOT
class BargeInTests(BaseAudioTest):
    """Contrato do evento de parada que o playback interrompível da F3.2 obedece."""

    def test_pedido_de_interrupcao_e_registrado_e_limpo(self):
        self.assertFalse(am.stop_requested())
        self.assertFalse(am.stop_speaking())  # nada tocando: só registra o pedido
        self.assertTrue(am.stop_requested())
        am.clear_stop_request()
        self.assertFalse(am.stop_requested())

    def test_com_fala_em_andamento_stop_speaking_retorna_true(self):
        am.set_speaking_active(True)
        try:
            self.assertTrue(am.is_speaking())
            self.assertTrue(am.stop_speaking())
        finally:
            am.set_speaking_active(False)
            am.clear_stop_request()
        self.assertFalse(am.is_speaking())


class InitializeTests(BaseAudioTest):
    def test_inicializacao_nao_quebra_sem_audio_no_sistema(self):
        with TemporaryDirectory() as tmp:
            with patch.object(am, "EARCONS_DIR", Path(tmp) / "earcons"), patch.object(
                am, "get_volume", return_value=None
            ), patch.object(am, "sync_night_mode_volume"), patch.object(
                am, "is_night_mode", return_value=False
            ), patch.object(am, "detect_backend", return_value="pause"):
                estado = am.initialize()
        self.assertEqual(estado["earcons"], len(am.EARCON_SPECS))
        self.assertIsNone(estado["volume"])
        self.assertEqual(estado["ducking"]["backend"], "pause")


if __name__ == "__main__":
    unittest.main()
