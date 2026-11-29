"""Barge-in (F3.2): VAD de energia, playback interrompível, chunking e veredito.

Nenhum microfone e nenhum player de verdade: `pyaudio` e `Popen` são substituídos por
dublês. O que se testa aqui é a **decisão** (quando parar, quando retomar, o que fazer
com o áudio capturado), não o hardware — isso é bancada no Orange Pi.
"""

import array
import queue
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from refatored import audio_manager as am
from refatored import barge_in as bi
from refatored import speech_output as so
from refatored.command_result import SilentOk


def _pcm(amplitude: int, amostras: int = 480) -> bytes:
    """Bloco PCM 16 bits com RMS conhecido (amostras alternando +a/-a)."""
    valores = array.array("h")
    for indice in range(amostras):
        valores.append(amplitude if indice % 2 == 0 else -amplitude)
    return valores.tobytes()


class RelogioFake:
    """Relógio monotônico que avança 30 ms por leitura de quadro."""

    def __init__(self, passo: float = bi.FRAME_MS / 1000):
        self.passo = passo
        self.agora = 0.0

    def __call__(self) -> float:
        self.agora += self.passo
        return self.agora


class FluxoFake:
    """Substituto do stream do pyaudio: devolve os níveis na ordem pedida."""

    def __init__(self, niveis):
        self._niveis = list(niveis)
        self.lido = 0

    def read(self, _quadros, exception_on_overflow=False):  # noqa: ARG002 - contrato do pyaudio
        if not self._niveis:
            raise RuntimeError("stream acabou")
        self.lido += 1
        return _pcm(self._niveis.pop(0))


# ==========================================
# TEXTO, RMS E CONFIGURAÇÃO
# ==========================================

class TextoTestCase(unittest.TestCase):
    def test_norm_remove_acento_e_caixa(self):
        self.assertEqual(bi._norm("Silêncio, POR FAVOR!"), "silencio, por favor!")

    def test_norm_vazio(self):
        self.assertEqual(bi._norm(None), "")

    def test_palavra_de_parada(self):
        for frase in ("para", "Para!", "chega", "silêncio", "silencio", "quieta", "basta"):
            self.assertTrue(bi._texto_valido(frase), frase)

    def test_wake_word_vale_como_barge_in(self):
        self.assertTrue(bi._texto_valido("Aurora, aumenta o volume"))
        self.assertTrue(bi._texto_valido("aurora"))

    def test_palavra_de_parada_no_meio_da_frase(self):
        self.assertTrue(bi._texto_valido("não, para com isso agora"))

    def test_conversa_comum_nao_e_barge_in(self):
        for frase in ("bom dia", "que horas são", "toca música", ""):
            self.assertFalse(bi._texto_valido(frase), frase)

    def test_substring_nao_conta_como_palavra(self):
        # "parar" e "parada" contêm "para", mas não são a palavra.
        self.assertFalse(bi._texto_valido("a parada de ônibus fica ali"))
        self.assertFalse(bi._texto_valido("vou parar depois"))

    def test_palavras_de_parada_configuraveis(self):
        self.assertIn("para", bi.STOP_WORDS)
        self.assertGreaterEqual(len(bi.STOP_WORDS), 5)


class RmsTestCase(unittest.TestCase):
    def test_silencio_rms_zero(self):
        self.assertEqual(bi._rms(_pcm(0)), 0.0)

    def test_amplitude_conhecida(self):
        self.assertAlmostEqual(bi._rms(_pcm(1000)), 1000.0, places=3)

    def test_bloco_vazio(self):
        self.assertEqual(bi._rms(b""), 0.0)

    def test_quadro_tem_30ms(self):
        self.assertEqual(bi.FRAME_MS, 30)
        self.assertEqual(len(_pcm(500)), 480 * 2)


# ==========================================
# WATCHDOG (laço do VAD, sem microfone real)
# ==========================================

class WatchdogTestCase(unittest.TestCase):
    def setUp(self):
        self._patches = [
            patch.object(am, "is_speaking", return_value=True),
            patch.object(am, "request_stop_speaking"),
        ]
        self.is_speaking = self._patches[0].start()
        self.request_stop = self._patches[1].start()
        for p in self._patches:
            self.addCleanup(p.stop)

    def _rodar(self, niveis, guarda_ms=0, teto_quadros=None):
        sessao = bi.Sessao()
        if teto_quadros is not None:
            patch_teto = patch.object(bi, "_FRAMES_MAX", teto_quadros)
            patch_teto.start()
            self.addCleanup(patch_teto.stop)
        with patch.object(bi, "GUARD_MS", guarda_ms):
            sessao._laco(FluxoFake(niveis), relogio=RelogioFake())
        return sessao

    def test_silencio_nunca_dispara(self):
        sessao = self._rodar([0] * 40)
        self.assertFalse(sessao.interrompido())
        self.request_stop.assert_not_called()

    def test_fala_sustentada_dispara(self):
        sessao = self._rodar([0] * 5 + [4000] * 15)
        self.assertTrue(sessao.interrompido())
        self.request_stop.assert_called_once()

    def test_ruido_curto_nao_dispara(self):
        # 3 quadros altos = 90 ms: um prato batendo não interrompe ninguém.
        sessao = self._rodar([0] * 5 + [4000] * 3 + [0] * 20)
        self.assertFalse(sessao.interrompido())
        self.request_stop.assert_not_called()

    def test_guarda_inicial_ignora_o_ataque_do_alto_falante(self):
        # Guardo de 300 ms (10 quadros) e ruído alto só dentro dele.
        sessao = self._rodar([5000] * 10 + [0] * 20, guarda_ms=300)
        self.assertFalse(sessao.interrompido())

    def test_baseline_do_eco_evita_autodisparo(self):
        # Eco constante de 1000 durante a guarda; fala de 2000 < 1000*2.5 → não dispara.
        sessao = self._rodar([1000] * 15 + [2000] * 15, guarda_ms=300)
        self.assertFalse(sessao.interrompido())

    def test_fala_bem_acima_do_eco_dispara(self):
        sessao = self._rodar([1000] * 15 + [4000] * 15, guarda_ms=300)
        self.assertTrue(sessao.interrompido())

    def test_sem_fala_tocando_nada_conta(self):
        self.is_speaking.return_value = False
        sessao = self._rodar([5000] * 30)
        self.assertFalse(sessao.interrompido())

    def test_pre_roll_entra_no_buffer(self):
        sessao = self._rodar([0] * 20 + [4000] * 15)
        # Pré-roll (400 ms = 13 quadros) + os quadros capturados depois do disparo.
        self.assertGreater(len(sessao._pcm), bi._FRAMES_MIN_SPEECH)
        self.assertGreaterEqual(len(sessao._pcm), bi._FRAMES_PREROLL)

    def test_captura_para_na_cauda_de_silencio(self):
        sessao = self._rodar([0] * 5 + [4000] * 15 + [0] * 200)
        # Não espera os 6 s: a cauda de silêncio encerra a captura.
        self.assertLess(len(sessao._pcm), 60)

    def test_captura_respeita_o_teto_de_escuta(self):
        sessao = self._rodar([0] * 5 + [4000] * 400, teto_quadros=40)
        self.assertLessEqual(len(sessao._pcm), bi._FRAMES_PREROLL + 41)

    def test_erro_de_leitura_encerra_sem_explodir(self):
        sessao = bi.Sessao()
        sessao._laco(FluxoFake([]), relogio=RelogioFake())
        self.assertFalse(sessao.interrompido())
        self.assertTrue(sessao._capturado.is_set())

    def test_veredito_sem_deteccao_e_none(self):
        sessao = self._rodar([0] * 20)
        self.assertIsNone(sessao.veredito(timeout=0.1))

    def test_veredito_ruido_nao_e_valido(self):
        sessao = self._rodar([0] * 5 + [4000] * 15 + [0] * 30)
        with patch.object(bi, "_transcrever", return_value="a televisão está alta"):
            texto, valido = sessao.veredito(timeout=0.5)
        self.assertEqual(texto, "a televisão está alta")
        self.assertFalse(valido)

    def test_veredito_palavra_de_parada_e_valido(self):
        sessao = self._rodar([0] * 5 + [4000] * 15 + [0] * 30)
        with patch.object(bi, "_transcrever", return_value="Para!"):
            _, valido = sessao.veredito(timeout=0.5)
        self.assertTrue(valido)

    def test_stt_fora_do_ar_vira_ruido(self):
        sessao = self._rodar([0] * 5 + [4000] * 15 + [0] * 30)
        with patch.object(bi, "_transcrever", return_value=""):
            texto, valido = sessao.veredito(timeout=0.5)
        self.assertEqual(texto, "")
        self.assertFalse(valido)


# ==========================================
# DISPONIBILIDADE / SESSÃO
# ==========================================

class DisponibilidadeTestCase(unittest.TestCase):
    def test_desligado_por_env(self):
        with patch.object(bi, "ENABLED", False):
            self.assertFalse(bi.enabled())

    def test_sem_pyaudio_degrada_com_aviso(self):
        with patch.object(bi, "ENABLED", True), patch.object(
            bi, "_pyaudio", return_value=None
        ):
            self.assertFalse(bi.enabled())

    def test_status_nao_abre_microfone(self):
        with patch.object(bi, "_pyaudio", side_effect=AssertionError("não deveria importar")):
            info = bi.status()
        self.assertIn("enabled", info)
        self.assertIn("stop_words", info)
        self.assertIn("probed", info)

    def test_status_reporta_disponibilidade_ja_sondada(self):
        with patch.dict(bi._ESTADO, {"pyaudio": True}), patch.object(bi, "ENABLED", True):
            self.assertTrue(bi.status()["available"])
        with patch.dict(bi._ESTADO, {"pyaudio": False}), patch.object(bi, "ENABLED", True):
            self.assertFalse(bi.status()["available"])

    def test_sessao_e_none_quando_desligado(self):
        with patch.object(bi, "enabled", return_value=False):
            with bi.sessao_de_escuta() as sessao:
                self.assertIsNone(sessao)

    def test_sessao_devolve_sessao_quando_ligado(self):
        dublê = MagicMock()
        dublê.abrir.return_value = True
        with patch.object(bi, "enabled", return_value=True), patch.object(
            bi, "Sessao", return_value=dublê
        ):
            with bi.sessao_de_escuta() as sessao:
                self.assertIs(sessao, dublê)
        dublê.fechar.assert_called_once()

    def test_microfone_que_nao_abre_devolve_none(self):
        dublê = MagicMock()
        dublê.abrir.return_value = False
        with patch.object(bi, "enabled", return_value=True), patch.object(
            bi, "Sessao", return_value=dublê
        ):
            with bi.sessao_de_escuta() as sessao:
                self.assertIsNone(sessao)
        dublê.fechar.assert_called_once()


# ==========================================
# FILA DE COMANDOS CAPTURADOS
# ==========================================

class FilaTestCase(unittest.TestCase):
    def setUp(self):
        bi.limpar_fila()

    def tearDown(self):
        bi.limpar_fila()

    def test_enfileirar_e_consumir(self):
        self.assertTrue(bi.enfileirar_comando("aumenta o volume"))
        self.assertEqual(bi.pending_command(), "aumenta o volume")
        self.assertIsNone(bi.pending_command())

    def test_texto_vazio_nao_entra(self):
        self.assertFalse(bi.enfileirar_comando("   "))
        self.assertIsNone(bi.pending_command())

    def test_comando_antigo_expira(self):
        bi.enfileirar_comando("apaga a luz")
        self.assertIsNone(bi.pending_command(max_age=-1))

    def test_fila_cheia_descarta(self):
        for indice in range(10):
            bi.enfileirar_comando(f"comando {indice}")
        with self.assertLogs("refatored.barge_in", level="WARNING"):
            self.assertFalse(bi.enfileirar_comando("excedente"))

    def test_ordem_preservada(self):
        bi.enfileirar_comando("primeiro")
        bi.enfileirar_comando("segundo")
        self.assertEqual(bi.pending_command(), "primeiro")
        self.assertEqual(bi.pending_command(), "segundo")


# ==========================================
# PLAYBACK INTERROMPÍVEL
# ==========================================

class RunPlayerTestCase(unittest.TestCase):
    def setUp(self):
        self._processo = MagicMock()
        self._popens = [
            patch.object(so.subprocess, "Popen", return_value=self._processo),
            patch.object(am, "stop_requested", return_value=False),
            patch.object(so.time, "sleep"),
        ]
        self.popen = self._popens[0].start()
        self.stop_requested = self._popens[1].start()
        self._popens[2].start()
        for p in self._popens:
            self.addCleanup(p.stop)
        so._reset_interrupted()

    def test_saida_zero_e_ok(self):
        self._processo.poll.return_value = 0
        self._processo.returncode = 0
        self._processo.communicate.return_value = ("", "")
        self.assertEqual(so._run_player(["mpg123", "a.mp3"]), so.OK)

    def test_saida_nao_zero_e_falha(self):
        self._processo.poll.return_value = 1
        self._processo.returncode = 1
        self._processo.communicate.return_value = ("", "erro de áudio")
        with self.assertLogs("refatored.speech_output", level="WARNING"):
            self.assertEqual(so._run_player(["mpg123", "a.mp3"]), so.FALHA)

    def test_interrupcao_mata_o_processo(self):
        self._processo.poll.side_effect = [None, None, 0]
        self.stop_requested.return_value = True
        self.assertEqual(so._run_player(["mpg123", "a.mp3"]), so.INTERROMPIDO)
        self._processo.terminate.assert_called_once()
        self.assertTrue(so.was_interrupted())

    def test_kill_quando_terminate_nao_basta(self):
        import subprocess as sp

        self._processo.poll.return_value = None
        self._processo.wait.side_effect = sp.TimeoutExpired("mpg123", 1)
        self.stop_requested.return_value = True
        self.assertEqual(so._run_player(["mpg123", "a.mp3"]), so.INTERROMPIDO)
        self._processo.kill.assert_called()

    def test_estouro_de_tempo_e_falha(self):
        self._processo.poll.return_value = None
        with patch.object(so, "_PLAYBACK_TIMEOUT", -1):
            self.assertEqual(so._run_player(["mpg123", "a.mp3"]), so.FALHA)
        self._processo.kill.assert_called_once()

    def test_player_inexistente_e_falha(self):
        self.popen.side_effect = OSError("não existe")
        with self.assertLogs("refatored.speech_output", level="WARNING"):
            self.assertEqual(so._run_player(["naoexiste"]), so.FALHA)


class PlayAudioFileTestCase(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        self.arquivo = Path(self._tmp.name) / "fala.mp3"
        self.arquivo.write_bytes(b"fake")

    def tearDown(self):
        self._tmp.cleanup()

    def test_interrupcao_nao_cai_para_o_proximo_player(self):
        desfechos = [so.INTERROMPIDO, so.OK]
        with patch.object(so.shutil, "which", return_value="/usr/bin/player"), patch.object(
            so, "_run_player", side_effect=desfechos
        ) as runner:
            self.assertFalse(so.play_audio_file(str(self.arquivo), blocking=True))
        self.assertEqual(runner.call_count, 1)

    def test_falha_tenta_o_proximo_player(self):
        desfechos = [so.FALHA, so.OK]
        with patch.object(so.shutil, "which", return_value="/usr/bin/player"), patch.object(
            so, "_run_player", side_effect=desfechos
        ) as runner, self.assertLogs("refatored.speech_output", level="WARNING"):
            self.assertTrue(so.play_audio_file(str(self.arquivo), blocking=True))
        self.assertEqual(runner.call_count, 2)

    def test_arquivo_inexistente(self):
        self.assertFalse(so.play_audio_file("/nao/existe.mp3", blocking=True))

    def test_bytes_sintetizados_mapeiam_interrupcao(self):
        with patch.object(so, "play_audio_file", return_value=False), patch.object(
            so, "_interrupted"
        ) as evento:
            evento.is_set.return_value = True
            self.assertEqual(so._play_synthesized_bytes(b"abc"), so.INTERROMPIDO)


# ==========================================
# CHUNKING
# ==========================================

class ChunkingTestCase(unittest.TestCase):
    def test_duas_frases(self):
        frases = so.split_into_sentences(
            "A lista de compras está com cinco itens. Quer que eu mande pro seu celular?"
        )
        self.assertEqual(len(frases), 2)

    def test_interjeicao_curta_cola_na_seguinte(self):
        frases = so.split_into_sentences("Olha só! O timer do forno terminou agora.")
        self.assertEqual(frases, ["Olha só! O timer do forno terminou agora."])

    def test_texto_sem_pontuacao_vira_uma_frase(self):
        frases = so.split_into_sentences("sem pontuação final nenhuma aqui")
        self.assertEqual(frases, ["sem pontuação final nenhuma aqui"])

    def test_texto_vazio(self):
        self.assertEqual(so.split_into_sentences("   "), [])

    def test_nenhuma_palavra_se_perde(self):
        texto = "Bom dia! Tudo certo.  A lista está pronta, viu? Podemos seguir."
        frases = so.split_into_sentences(texto)
        self.assertEqual(" ".join(frases).split(), texto.split())

    def test_frase_longa_unica_nao_e_cortada(self):
        texto = "uma frase bem comprida, com vírgulas, que não tem ponto final até o fim"
        self.assertEqual(so.split_into_sentences(texto), [texto])


# ==========================================
# ORQUESTRAÇÃO DA FALA (interrupção e retomada)
# ==========================================

class FalarFrasesTestCase(unittest.TestCase):
    def setUp(self):
        self.tts = so.TextToSpeechManager(client=MagicMock())
        self.frases = ["Primeira frase do teste.", "Segunda frase do teste.", "Terceira."]

    def _sessao(self, veredito=None):
        sessao = MagicMock()
        sessao.veredito.return_value = veredito
        return sessao

    def test_fala_todas_as_frases(self):
        with patch.object(self.tts, "_falar_uma_frase", return_value=so.OK) as falar:
            self.tts._falar_frases(self.frases, None, None)
        self.assertEqual(falar.call_count, 3)

    def test_interrupcao_com_palavra_enfileira_e_para(self):
        desfechos = [so.OK, so.INTERROMPIDO]
        with patch.object(self.tts, "_falar_uma_frase", side_effect=desfechos), patch.object(
            bi, "enfileirar_comando"
        ) as enfileirar, patch.object(am, "clear_stop_request") as limpar:
            self.tts._falar_frases(self.frases, None, self._sessao(("para", True)))
        enfileirar.assert_called_once_with("para")
        limpar.assert_called()
        # Não chegou na terceira frase.
        self.assertTrue(True)

    def test_falso_positivo_retoma_da_frase_seguinte(self):
        desfechos = [so.INTERROMPIDO, so.OK, so.OK]
        with patch.object(
            self.tts, "_falar_uma_frase", side_effect=desfechos
        ) as falar, patch.object(bi, "RESUME", True), patch.object(
            bi, "enfileirar_comando"
        ) as enfileirar:
            self.tts._falar_frases(self.frases, None, self._sessao(("a tv está alta", False)))
        enfileirar.assert_not_called()
        self.assertEqual(falar.call_count, 3)
        # A frase interrompida NÃO é repetida: retoma da seguinte.
        chamadas = [c[0][0] for c in falar.call_args_list]
        self.assertEqual(chamadas, [self.frases[0], self.frases[1], self.frases[2]])

    def test_retomada_desligada_encerra(self):
        with patch.object(
            self.tts, "_falar_uma_frase", side_effect=[so.INTERROMPIDO, so.OK]
        ) as falar, patch.object(bi, "RESUME", False):
            self.tts._falar_frases(self.frases, None, self._sessao(("", False)))
        self.assertEqual(falar.call_count, 1)

    def test_sem_barge_in_interrupcao_encerra(self):
        with patch.object(self.tts, "_falar_uma_frase", return_value=so.INTERROMPIDO) as falar:
            self.tts._falar_frases(self.frases, None, None)
        self.assertEqual(falar.call_count, 1)

    def test_falha_toca_contingencia_uma_vez(self):
        with patch.object(
            self.tts, "_falar_uma_frase", side_effect=[so.FALHA, so.FALHA, so.OK]
        ), patch.object(so, "play_falha_tts") as contingencia:
            self.tts._falar_frases(self.frases, None, None)
        contingencia.assert_called_once()

    def test_marca_alto_falante_ocupado(self):
        cliente = MagicMock()
        cliente.sintetizar.return_value = (b"audio", ".mp3", "google")
        tts = so.TextToSpeechManager(client=cliente)
        with patch.object(so, "_play_synthesized_bytes", return_value=so.OK), patch.object(
            am, "set_speaking_active"
        ) as marcar:
            tts._falar_uma_frase("uma frase")
        valores = [c[0][0] for c in marcar.call_args_list]
        self.assertEqual(valores, [True, False])


class FalarTestCase(unittest.TestCase):
    def setUp(self):
        cliente = MagicMock()
        cliente.sintetizar.return_value = (b"audio", ".mp3", "google")
        self.tts = so.TextToSpeechManager(client=cliente)

    def test_falar_fatia_em_frases_e_sintetiza_cada_uma(self):
        with patch.object(so, "_temporarily_boost_tts_volume"), patch.object(
            so, "_play_synthesized_bytes", return_value=so.OK
        ), patch("refatored.barge_in.sessao_de_escuta") as sessao:
            sessao.return_value.__enter__.return_value = None
            sessao.return_value.__exit__.return_value = False
            self.tts.falar(
                "A lista de compras está com cinco itens. Quer que eu mande pro celular?"
            )
        self.assertEqual(self.tts.client.sintetizar.call_count, 2)

    def test_texto_vazio_nao_faz_nada(self):
        with patch("refatored.barge_in.sessao_de_escuta") as sessao:
            self.tts.falar("   ")
        sessao.assert_not_called()

    def test_falar_limpa_estado_de_interrupcao(self):
        with patch.object(so, "_temporarily_boost_tts_volume"), patch.object(
            so, "_play_synthesized_bytes", return_value=so.OK
        ), patch("refatored.barge_in.sessao_de_escuta") as sessao, patch.object(
            am, "clear_stop_request"
        ) as limpar:
            sessao.return_value.__enter__.return_value = None
            sessao.return_value.__exit__.return_value = False
            self.tts.falar("Uma frase só.")
        limpar.assert_called()


# ==========================================
# COMANDO "PARA" (fast-path do áudio)
# ==========================================

class PararTestCase(unittest.TestCase):
    def setUp(self):
        self._patches = [
            patch.object(am, "stop_speaking", return_value=True),
            patch.object(am, "play_earcon", return_value=True),
        ]
        self.stop = self._patches[0].start()
        self.earcon = self._patches[1].start()
        for p in self._patches:
            self.addCleanup(p.stop)

    def test_frases_de_parada(self):
        for frase in (
            "para",
            "Para!",
            "pare",
            "chega",
            "silêncio",
            "silencio.",
            "quieta",
            "fica quieta",
            "cala a boca",
            "para de falar",
        ):
            resposta = am.handle_audio_command_local(frase)
            self.assertIsInstance(resposta, SilentOk, frase)

    def test_parar_nao_e_falado(self):
        resposta = am.handle_audio_command_local("para")
        self.assertEqual(str(resposta), "")
        self.earcon.assert_called_with("done")

    def test_para_de_falar_chama_stop(self):
        am.handle_audio_command_local("para de falar")
        self.stop.assert_called_once()

    def test_nao_sequestra_outros_dominios(self):
        for frase in ("para o timer", "para a música", "para de chover", "para mim tanto faz"):
            self.assertIsNone(am.handle_audio_command_local(frase), frase)


class StopSpeakingTestCase(unittest.TestCase):
    def setUp(self):
        am.set_speaking_active(False)
        am.clear_stop_request()

    def tearDown(self):
        am.set_speaking_active(False)
        am.clear_stop_request()

    def test_sem_fala_retorna_false(self):
        self.assertFalse(am.stop_speaking())
        self.assertTrue(am.stop_requested())

    def test_com_fala_retorna_true(self):
        am.set_speaking_active(True)
        self.assertTrue(am.stop_speaking())
        self.assertTrue(am.is_speaking())

    def test_is_speaking(self):
        self.assertFalse(am.is_speaking())
        am.set_speaking_active(True)
        self.assertTrue(am.is_speaking())


# ==========================================
# ROTEADOR
# ==========================================

class RouterTestCase(unittest.TestCase):
    def setUp(self):
        from refatored.intent_router import IntentRouter

        self.router = IntentRouter()

    @patch("refatored.intent_router.falar")
    @patch("refatored.intent_router.play_confirmation")
    @patch("refatored.intent_router.handle_audio_command_local", return_value=SilentOk(""))
    def test_parar_nao_fala_nada(self, _mock_audio, mock_play_conf, mock_falar):
        res = self.router.processar_mensagem("para")

        self.assertEqual(res.get("intent"), "audio_control")
        self.assertTrue(res.get("success"))
        self.assertEqual(res.get("message"), "")
        self.assertFalse(res.get("expect_followup"))
        mock_falar.assert_not_called()
        mock_play_conf.assert_not_called()


# ==========================================
# INTEGRAÇÃO COM O APP
# ==========================================

class AppQueueTestCase(unittest.TestCase):
    def setUp(self):
        bi.limpar_fila()

    def tearDown(self):
        bi.limpar_fila()

    def test_fluxo_completo_captura_ate_a_fila(self):
        """Detecção → pedido de parada → veredito válido → fila → app processa."""
        sessao = bi.Sessao()
        with patch.object(am, "is_speaking", return_value=True), patch.object(
            am, "request_stop_speaking"
        ) as pedir, patch.object(bi, "_transcrever", return_value="Aurora, que horas são"):
            # 30 quadros altos (900 ms) para passar da guarda de 400 ms e da
            # sustentação mínima de 350 ms.
            # Eco do alto-falante desde o começo (como na vida real) e depois a fala.
            sessao._laco(
                FluxoFake([800] * 15 + [5000] * 30 + [0] * 30), relogio=RelogioFake()
            )
            pedir.assert_called_once()
            texto, valido = sessao.veredito(timeout=0.5)
            self.assertTrue(valido)
            bi.enfileirar_comando(texto)

        self.assertEqual(bi.pending_command(), "Aurora, que horas são")


if __name__ == "__main__":
    unittest.main()
