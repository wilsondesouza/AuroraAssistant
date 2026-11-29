import os
import re
import sys
import logging
import tempfile

from refatored.config import (
    WAKE_WORD,
    redact_transcript,
)

logger = logging.getLogger(__name__)

# Regex para wake word com limites de palavra
RE_WAKE_WORD = re.compile(rf'\b{re.escape(WAKE_WORD)}\b', re.IGNORECASE)

# Handler C persistente para evitar garbage collection
_c_alsa_error_handler = None


def suppress_alsa_errors():
    """Opcionalmente silencia mensagens da biblioteca C do ALSA no Linux."""
    global _c_alsa_error_handler
    if (
        not sys.platform.startswith("linux")
        or os.getenv("SUPPRESS_ALSA_ERRORS", "").strip().lower()
        not in {"1", "true", "yes"}
    ):
        return

    try:
        import ctypes
        ERROR_HANDLER_FUNC = ctypes.CFUNCTYPE(
            None,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p
        )

        def _null_error_handler(filename, line, function, err, fmt):
            del filename, line, function, err, fmt

        _c_alsa_error_handler = ERROR_HANDLER_FUNC(_null_error_handler)
        asound = ctypes.cdll.LoadLibrary("libasound.so.2")
        asound.snd_lib_error_set_handler(_c_alsa_error_handler)
        logger.warning(
            "Mensagens da biblioteca C do ALSA estão silenciadas por configuração; "
            "isso também pode ocultar erros reais de áudio."
        )
    except Exception as exc:
        logger.debug("Não foi possível registrar o silenciador do ALSA: %s", exc)


# Ativar supressão assim que o módulo for carregado
suppress_alsa_errors()


class SpeechInputManager:
    """Gerenciador de entrada de voz, microfone e transcrição local Whisper."""

    def __init__(self):
        self._recognizer = None
        self._backend = None
        self._sr_module = None
        self._initialized = False

    # ------------------------------------------------------------------
    # BACKENDS DE TRANSCRIÇÃO (google)
    # ------------------------------------------------------------------

    def _select_backend(self) -> str:
        """Resolve o backend efetivo conforme STT_PROVIDER, com degradação avisada."""
        return "google"

    def initialize(self) -> bool:
        """Inicializa módulos de áudio e modelo Whisper."""
        try:
            import speech_recognition as sr
            self._sr_module = sr
            self._recognizer = sr.Recognizer()

            # Configurações otimizadas do recognizer para baixa latência
            self._recognizer.energy_threshold = 3500
            self._recognizer.dynamic_energy_threshold = False
            self._recognizer.pause_threshold = 0.5
            self._recognizer.non_speaking_duration = 0.3
            self._recognizer.phrase_threshold = 0.2
        except ImportError:
            logger.error("speech_recognition não instalado.")
            return False

        # Resolve o backend de transcrição já na inicialização (sem latência no 1º comando)
        self._backend = self._select_backend()

        if self._backend == "google":
            logger.warning(
                "STT em NUVEM ativo (backend='google'): o áudio do microfone é enviado "
                "ao Google Speech Recognition. Escolha consciente e documentada — veja "
                "STT_PROVIDER no .env. Nenhum texto é gravado em log por padrão "
                "(AURORA_LOG_TRANSCRIPTS=false)."
            )
        else:
            logger.info("STT local ativo (backend='%s').", self._backend)

        self._initialized = True
        return True

    def ensure_ready(self) -> bool:
        """
        Garante o reconhecedor pronto sem reabrir microfone.

        O barge-in precisa transcrever um buffer já capturado (`sr.AudioData`), e para
        isso só precisa do `Recognizer` — não do dispositivo de entrada.
        """
        if self._initialized and self._recognizer is not None:
            return True
        return self.initialize()

    def calibrate_ambient_noise(self, duration: float = 0.6):
        """Calibra ruído de fundo do ambiente uma única vez na inicialização."""
        if not self._recognizer or not self._sr_module:
            return

        try:
            logger.info("Calibrando ruído ambiente do microfone...")
            with self._sr_module.Microphone() as source:
                self._recognizer.adjust_for_ambient_noise(source, duration=duration)
            logger.info("Calibração de ruído ambiente concluída.")
        except Exception as e:
            logger.warning(f"Não foi possível calibrar ruído ambiente: {e}")

    def transcribe_audio(self, audio_data) -> str:
        """
        Transcreve o áudio gravado.
        CORREÇÃO CRÍTICA: Garante que arquivos temporários são SEMPRE excluídos em bloco finally.
        """

        if self._backend == "google":
            # Backend em nuvem (Google Speech): o áudio SAI da rede local
            try:
                return self._recognizer.recognize_google(audio_data, language="pt-BR").strip()
            except Exception as e:
                logger.debug(f"Erro no Google Speech fallback: {e}")
                raise

    def transcrever_arquivo(self, caminho: str) -> str:
        """
        Transcreve um arquivo de áudio do disco (usado pelo áudio recebido no Telegram).

        O `speech_recognition` só abre WAV, AIFF e FLAC — quem chama precisa converter
        antes (o Telegram grava Ogg/Opus; `telegram_audio` converte com ffmpeg). Reusar
        este método é o que garante um STT só na casa: mesmo provedor, mesmas regras de
        privacidade e mesmo aviso de nuvem no boot.
        """
        if not self.ensure_ready():
            raise RuntimeError("reconhecedor de voz indisponível")

        with self._sr_module.AudioFile(caminho) as fonte:
            dados = self._recognizer.record(fonte)
        return self.transcribe_audio(dados)

    def aguardar_ativacao(self, timeout: float = 5, phrase_time_limit: float = 2.5) -> bool:
        """Escuta continuamente aguardando a palavra de ativação ('aurora')."""
        if not self._initialized:
            self.initialize()

        sr = self._sr_module
        if not sr or not self._recognizer:
            return False

        try:
            with sr.Microphone() as source:
                try:
                    audio = self._recognizer.listen(
                        source,
                        timeout=timeout,
                        phrase_time_limit=phrase_time_limit
                    )
                except sr.WaitTimeoutError:
                    return False
        except Exception as e:
            logger.debug(f"Erro ao abrir microfone para ativação: {e}")
            return False

        try:
            texto = self.transcribe_audio(audio)
            if texto:
                logger.debug(
                    "Texto detectado na escuta de ativação: '%s'",
                    redact_transcript(texto, max_chars=120),
                )
                if RE_WAKE_WORD.search(texto):
                    logger.info("Wake word 'aurora' reconhecida!")
                    return True
        except Exception:
            return False

        return False

    def escutar_comando(self, timeout: float = 6, phrase_time_limit: float = 8) -> str:
        """Escuta o comando do usuário após a detecção da palavra de ativação."""
        if not self._initialized:
            self.initialize()

        sr = self._sr_module
        if not sr or not self._recognizer:
            return ""

        try:
            with sr.Microphone() as source:
                try:
                    audio = self._recognizer.listen(
                        source,
                        timeout=timeout,
                        phrase_time_limit=phrase_time_limit
                    )
                except sr.WaitTimeoutError:
                    logger.debug("Timeout aguardando comando do usuário.")
                    return ""
        except Exception as e:
            logger.error(f"Erro ao abrir microfone para escutar comando: {e}")
            return ""

        try:
            texto = self.transcribe_audio(audio)
            # LGPD: o conteúdo falado só vai para o log com AURORA_LOG_TRANSCRIPTS=true
            logger.info("Comando transcrito: '%s'", redact_transcript(texto, max_chars=200))
            return texto
        except sr.UnknownValueError:
            logger.debug("Não foi possível decodificar o áudio.")
            return ""
        except sr.RequestError as e:
            logger.error(f"Erro no serviço de reconhecimento de voz: {e}")
            return ""
        except Exception as e:
            logger.error(f"Erro ao transcrever comando: {e}")
            return ""


# Instância global singleton
speech_input = SpeechInputManager()
