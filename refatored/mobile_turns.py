"""Jornal em RAM de turnos da casa. Acompanhamento e TTS nunca chamam o router."""

import hashlib
import re
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar

current_turn = ContextVar("domus_turn", default=None)
MAX_TEXT = 64 * 1024
MAX_EVENTS = 4096
MAX_PARTS = 256
MAX_CLIP = 6 * 1024 * 1024
# Pontuação forte/linha. Um ponto imediatamente após número pode ser decimal;
# títulos abreviados não fecham a frase. Não cortar uma frase a cada token.
BOUNDARY = re.compile(r"""[.!?…]+["”’')]*(?=\s|$)|\n+""")
ABBREVIATION = re.compile(r"\b(?:Sr|Sra|Srta|Dr|Dra|Prof|Profa|Ex|p\.ex)\.$", re.I)
ID = r"[0-9a-f]{32}"


class TurnError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class IncompleteReply(Exception):
    """Nunca recomeçar uma geração que já publicou conteúdo no telefone."""


class Turn:
    def __init__(self, profile, key, digest):
        self.profile, self.key, self.digest = profile, key, digest
        self.cache_id = object()
        self.condition = threading.Condition()
        self.events, self.phrases = [], []
        self.size = 0
        self._pending = self._tail = ""
        self._flushed = 0.0
        self.audio_complete = True
        self.finished = None

    def _put(self, kind, **fields):
        if len(self.events) >= MAX_EVENTS and kind != "end":
            raise IncompleteReply("Limite de eventos do turno atingido.")
        self.events.append(
            dict(seq=len(self.events) + 1, kind=kind, turn_id=self.key, profile_id=self.profile, **fields)
        )
        self.condition.notify_all()

    def _flush_text(self):
        if self._pending:
            self._put("delta", text=self._pending)
            self._pending = ""
            self._flushed = time.monotonic()

    def _part(self, text):
        # Só chegamos aqui DEPOIS da fronteira de frase ou do fim real. Uma
        # frase excepcionalmente longa pode então ser dividida para o provedor.
        text = text.strip()
        while text:
            if len(self.phrases) >= MAX_PARTS:
                self.audio_complete = False
                return  # o limite de áudio nunca interrompe a entrega de texto
            end = len(text)
            if end > 1000:  # <= 4000 bytes mesmo em Unicode de quatro bytes
                end = text.rfind(" ", 500, 1001)
                if end < 0:
                    end = 1000
            self._flush_text()
            self._put("phrase", part=len(self.phrases))
            self.phrases.append(text[:end])
            text = text[end:].strip()

    def _split(self, final=False):
        start = 0
        for match in BOUNDARY.finditer(self._tail):
            end = match.end()
            if match.group() == ".":
                if ABBREVIATION.search(self._tail, max(start, end - 10), end):
                    continue
                if end == len(self._tail) and self._tail[end - 2 : end - 1].isdigit() and not final:
                    continue
            self._part(self._tail[start:end])
            start = end
        self._tail = self._tail[start:]
        if final:
            self._part(self._tail)
            self._tail = ""

    def delta(self, piece):
        if not isinstance(piece, str) or not piece:
            return
        with self.condition:
            self.size += len(piece.encode("utf-8"))
            if self.size > MAX_TEXT:
                raise IncompleteReply("Resposta excedeu o limite do turno.")
            prior = self._tail[-1:]
            self._pending += piece
            self._tail += piece
            if not self.events or len(self._pending) >= 128 or time.monotonic() - self._flushed >= 0.045:
                self._flush_text()
            if any(c in piece for c in ".!?…\n") or (prior == "." and piece[0].isspace()):
                self._split()

    def finish(self, text, ok):
        with self.condition:
            if not self.size:
                self.delta(text)  # local/tools: só após o resultado efetivo
            self._flush_text()
            self._split(final=True)
            self._end(text, ok)

    def _end(self, text, ok, interrupted=False):
        self._put(
            "end",
            text=text,
            ok=ok,
            parts=len(self.phrases),
            interrupted=interrupted,
            audio_complete=self.audio_complete,
        )
        self.finished = time.monotonic()

    def fail(self):
        with self.condition:
            # Não transformar uma resposta parcial em sucesso nem em memória final.
            if len(self.events) < MAX_EVENTS:
                self._flush_text()
            self._end(
                "A resposta foi interrompida. Confira o estado antes de repetir uma ação.", False, True
            )

    def frames(self, after, heartbeat=8):
        while True:
            with self.condition:
                self.condition.wait_for(
                    lambda: len(self.events) > after or self.finished is not None, timeout=heartbeat
                )
                batch = self.events[after : after + 64]
                done = self.finished is not None
            if not batch:
                if done:
                    return
                yield None
            else:
                for event in batch:
                    yield event
                    after += 1
                    if event["kind"] == "end":
                        return

    def phrase(self, index):
        with self.condition:
            if not 0 <= index < len(self.phrases):
                raise TurnError(404, "Frase indisponível.")
            return self.phrases[index]


class Turns:
    def __init__(self):
        self.lock = threading.Lock()
        self.items = OrderedDict()

    def _prune(self):
        now = time.monotonic()
        for key, t in list(self.items.items()):
            if t.finished is not None and now - t.finished >= 600:
                del self.items[key]

    def lookup(self, profile, key):
        with self.lock:
            self._prune()
            turn = self.items.get((profile, key))
            if not turn:
                raise TurnError(410, "Turno ausente ou expirado.")
            return turn

    def open(self, profile, key, text, create):
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        with self.lock:
            self._prune()
            prior = self.items.get((profile, key))
            if prior:
                if prior.digest != digest:
                    raise TurnError(409, "Identificador já usado com outro texto.")
                return prior, False
            if not create:
                return None, False
            if len(self.items) >= 32:
                oldest = next((k for k, t in self.items.items() if t.finished is not None), None)
                if oldest is None:
                    raise TurnError(503, "Ponte ocupada.")
                del self.items[oldest]
            turn = self.items[profile, key] = Turn(profile, key, digest)
            return turn, True


class Clips:
    """Uma síntese de cada vez no Pi; cache LRU pequeno, nunca áudio em JSON/SSE."""

    def __init__(self, synthesize):
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.synthesize = synthesize

    def get(self, turn, index):
        text = turn.phrase(index)  # sempre verificar id, perfil e expiração antes do cache
        key = (turn.cache_id, index)
        if not self.lock.acquire(timeout=2):
            raise TurnError(503, "Voz ocupada.")
        try:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            generated = self.synthesize(text)
            if not generated:
                raise TurnError(503, "Síntese indisponível.")
            data, ext, _ = generated
            mime = {".mp3": "audio/mpeg", ".wav": "audio/wav"}.get(ext)
            if not mime or not isinstance(data, bytes) or not 0 < len(data) <= MAX_CLIP:
                raise TurnError(502, "Áudio de frase incompatível.")
            self.cache[key] = (mime, data)
            while len(self.cache) > 16 or sum(len(v[1]) for v in self.cache.values()) > 8 * 1024 * 1024:
                self.cache.popitem(last=False)
            return mime, data
        finally:
            self.lock.release()
