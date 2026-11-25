"""IPC e jornal de turnos: não abre HA/provedores, não ouve nem toca som."""

import http.client
import json
import os
import threading
import unittest
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

from refatored import domus_bridge as b
from refatored.command_result import SpokenError
from refatored.mobile_turns import Clips, IncompleteReply, TurnError, Turns, current_turn

KEY = "ab" * 16


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.book = Turns()
        self.turn, _ = self.book.open(1, KEY, "teste", True)

    def test_sentences_not_tokens_preserve_original_utf8_and_speak_unpunctuated_tail(self):
        pieces = ["O Dr.", " Silva pagou 3.", "14 reais!", "\n", "E amanhã", " sem ponto"]
        for piece in pieces[:3]:
            self.turn.delta(piece)
        self.assertEqual(self.turn.phrases, ["O Dr. Silva pagou 3.14 reais!"])
        self.assertIsNone(self.turn.finished)
        for piece in pieces[3:]:
            self.turn.delta(piece)
        self.turn.finish("".join(pieces), True)
        events = list(self.turn.frames(0))
        self.assertEqual("".join(e["text"] for e in events if e["kind"] == "delta"), "".join(pieces))
        self.assertEqual(self.turn.phrases[-1], "E amanhã sem ponto")
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(events[-1]["parts"], 2)
        self.assertEqual(list(self.turn.frames(len(events))), [])

    def test_long_sentence_waits_for_its_end_audio_limit_never_loses_text(self):
        text = ("longo " * 480).strip()
        self.turn.delta(text)
        self.assertFalse(self.turn.phrases)
        self.turn.finish(text, True)
        self.assertEqual(" ".join(self.turn.phrases), text)
        self.assertTrue(all(len(x.encode()) <= 4000 for x in self.turn.phrases))
        t, _ = self.book.open(2, KEY, "outro", True)
        with patch("refatored.mobile_turns.MAX_PARTS", 1):
            t.finish("Uma. Duas!", True)
        self.assertEqual(t.events[-1]["text"], "Uma. Duas!")
        self.assertTrue(t.events[-1]["ok"])
        self.assertFalse(t.events[-1]["audio_complete"])

    def test_ttl_capacity_scope_and_no_stale_clip_for_reused_key(self):
        synth = Mock(side_effect=lambda text: (text.encode(), ".mp3", "falso"))
        cache = Clips(synth)
        self.turn.finish("Um.", True)
        self.assertEqual(cache.get(self.turn, 0), ("audio/mpeg", b"Um."))
        self.assertEqual(cache.get(self.turn, 0), ("audio/mpeg", b"Um."))
        for profile, key in [(2, KEY), (1, "ff" * 16)]:
            with self.assertRaises(TurnError) as err:
                self.book.lookup(profile, key)
            self.assertEqual(err.exception.status, 410)
        with patch("refatored.mobile_turns.time.monotonic", return_value=self.turn.finished + 601):
            with self.assertRaises(TurnError):
                self.book.lookup(1, KEY)
            other, new = self.book.open(1, KEY, "teste", True)
            self.assertTrue(new)
            other.finish("Outra.", True)
            self.assertEqual(cache.get(other, 0), ("audio/mpeg", b"Outra."))
        self.assertEqual(synth.call_count, 2)
        for i in range(40):
            t, _ = self.book.open(1, f"{i:032x}", "outro", True)
            t.finish("Ok.", True)
        self.assertEqual(len(self.book.items), 32)

    def test_size_and_invalid_clips_never_fabricate_success(self):
        with self.assertRaises(IncompleteReply):
            self.turn.delta("á" * 65536)
        self.turn.fail()
        self.assertTrue(self.turn.events[-1]["interrupted"])
        t, _ = self.book.open(2, KEY, "teste", True)
        t.finish("Olá!", True)
        for invalid, status in [
            (None, 503),
            ((b"", ".wav", "test"), 502),
            ((b"abc", ".json", "test"), 502),
        ]:
            with self.assertRaises(TurnError) as err:
                Clips(lambda _: invalid).get(t, 0)
            self.assertEqual(err.exception.status, status)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.use = stack.enter_context
        self.book = Turns()
        self.use(patch.object(b, "turns", self.book))
        self.use(patch.object(b, "_draining", threading.Event()))
        self.synth = Mock(return_value=(b"RIFF-falso", ".wav", "teste"))
        self.use(patch.object(b, "clips", Clips(self.synth)))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), b.Handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def connect(self, method, suffix, profile=1, payload=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        c.request(
            method,
            b.TURNS + suffix,
            headers={"x-domus-profile": str(profile), "Content-Type": "application/json"},
            body=None if payload is None else json.dumps(payload).encode(),
        )
        return c, c.getresponse()

    def call(self, method, suffix, profile=1, payload=None):
        c, r = self.connect(method, suffix, profile, payload)
        try:
            return r.status, r.read()
        finally:
            r.close()
            c.close()

    def submit(self, text="pedido", key=KEY):
        return self.call("POST", "", payload={"text": text, "turn_id": key})[0]

    def events(self, after=0):
        code, raw = self.call("GET", f"/{KEY}/events?after={after}")
        self.assertEqual(code, 200)
        return [json.loads(line[5:]) for line in raw.splitlines() if line.startswith(b"data:")]

    def test_receipt_immediate_one_execution_resume_audio_and_busy_lock(self):
        waiting, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def route(text):
            turn = current_turn.get()
            turn.delta("Primeira.")
            waiting.set()
            if not release.wait(4):
                raise TimeoutError("Teste bloqueado")
            turn.delta(" Segunda!")
            return {"message": "Primeira. Segunda!", "success": True}

        with patch.object(b, "_route_text", side_effect=route) as router:
            try:
                self.assertEqual(self.submit(), 202)
                self.assertTrue(waiting.wait(1))
                self.assertEqual(self.submit(), 202)  # mesmo perfil/id/corpo, ainda ativo
                self.assertEqual(self.submit("diferente"), 409)
                self.assertEqual(self.submit("outro", "cd" * 16), 503)
                c, r = self.connect("GET", f"/{KEY}/events?after=0")
                try:
                    while True:
                        line = r.readline()
                        if line.startswith(b"data:") and json.loads(line[5:])["kind"] == "phrase":
                            cursor = json.loads(line[5:])["seq"]
                            break
                finally:
                    r.close()
                    c.close()  # somente este leitor morre
                self.assertEqual(self.call("GET", f"/{KEY}/audio/0"), (200, b"RIFF-falso"))
                self.assertEqual(self.call("GET", f"/{KEY}/audio/0", 2)[0], 410)
                self.assertEqual(self.call("GET", f"/{KEY}/events?after=0", 2)[0], 410)
                self.assertEqual(self.call("GET", f"/{KEY}/events?after=80")[0], 409)
            finally:
                release.set()
            rest = self.events(cursor)
            self.assertEqual([e["kind"] for e in rest], ["delta", "phrase", "end"])
            self.assertEqual(rest[0]["seq"], cursor + 1)
            self.assertEqual(rest[-1]["parts"], 2)
            self.assertEqual(self.submit(), 202)
            router.assert_called_once_with("pedido")
            self.synth.assert_called_once_with("Primeira.")

    def test_stream_ends_without_provider_done_does_not_restart_or_save_partial(self):
        class Provider:
            status_code = 200
            headers = {"Content-Type": "text/event-stream"}

            def iter_lines(self, **kwargs):
                yield "data: " + json.dumps({"choices": [{"delta": {"content": "Apenas parte"}}]})
                # EOF limpo no socket, sem finish_reason nem [DONE].

            def close(self):
                pass

        self.use(patch("refatored.intent_router.classificar_mensagem_llm", return_value="conversation"))
        self.use(patch.dict(os.environ, {"LLM_ENABLE_TOOLS": "false", "LLM_STREAM_TTS": "false"}))
        self.use(
            patch.object(
                b.llm_client,
                "_build_headers_and_endpoint",
                return_value=("custom", "simulado", "teste", {}),
            )
        )
        self.use(patch.object(b.memory_store, "search", return_value=[]))
        call = self.use(patch("refatored.llm_client.requests.post", return_value=Provider()))
        fallback = self.use(patch.object(b.llm_client, "chamar"))
        save = self.use(patch.object(b.conversation_memory, "add_turn"))
        self.assertEqual(self.submit("Descreva um jardim."), 202)
        events = self.events()
        self.assertEqual(events[0]["text"], "Apenas parte")
        self.assertTrue(events[-1]["interrupted"])
        self.assertFalse(events[-1]["ok"])
        call.assert_called_once()
        fallback.assert_not_called()
        save.assert_not_called()
        self.synth.assert_not_called()

    def test_local_failure_is_machine_readable_and_never_speaks_inline(self):
        self.use(
            patch(
                "refatored.intent_router.parse_ha_state_query_local",
                return_value=SpokenError("Sem sinal."),
            )
        )
        speak = self.use(patch("refatored.speech_output.tts_manager.falar"))
        beep = self.use(patch("refatored.speech_output.play_audio_file"))
        self.use(patch.object(b.conversation_memory, "add_turn"))
        self.assertEqual(self.submit("A luz está acesa?"), 202)
        event = self.events()[-1]
        self.assertFalse(event["ok"])
        self.assertFalse(event["interrupted"])
        self.assertEqual(event["text"], "Sem sinal.")
        speak.assert_not_called()
        beep.assert_not_called()
        self.synth.assert_not_called()

    def test_refuses_raw_audio_text_for_tts_injected_options_invalid_ids_and_draining(self):
        with patch.object(b, "_route_text") as execute:
            for body in (
                {"text": "x"},
                {"turn_id": KEY, "text": ""},
                {"turn_id": "../", "text": "a"},
                {"turn_id": KEY, "text": "x", "speak_on_pi": True},
                {"audio": "abc", "turn_id": KEY},
            ):
                self.assertEqual(self.call("POST", "", payload=body)[0], 400)
            self.assertEqual(self.call("POST", f"/{KEY}/audio/0", payload={"text": "x"})[0], 404)
            b._draining.set()
            self.assertEqual(self.submit(), 503)
            execute.assert_not_called()
