"""Rotinas e cenas (F3.1): schema, validação de passos, briefing, executor, voz e Telegram.

Banco temporário real por teste. Home Assistant, música, áudio, notifier e scheduler
sempre mockados: nada aqui acende luz de verdade nem toca música.
"""

import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from refatored import routines
from refatored import storage
from refatored.command_result import SpokenError

REGISTRO_FIXTURE = {
    "luz da sala": {
        "entity_id": "switch.sala",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off", "toggle"],
    },
    "luz da varanda": {
        "entity_id": "switch.varanda",
        "domain": "switch",
        "allowed_actions": ["turn_on", "turn_off"],
    },
    "tv da sala": {
        "entity_id": "media_player.tv_sala",
        "domain": "media_player",
        "allowed_actions": ["turn_on", "turn_off"],
    },
}


class RoutineTestCase(unittest.TestCase):
    """Base: banco temporário, registro de dispositivos controlado, arquivo isolado."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self._db_original = storage.STATE_DB_PATH
        self._file_original = routines.ROUTINES_FILE
        storage.STATE_DB_PATH = Path(self._tmp.name) / "aurora_state.db"
        storage.migrate()
        routines.ROUTINES_FILE = Path(self._tmp.name) / "routines.json"

        self._patch_registry = patch.dict(
            "refatored.home_assistant.DEVICE_REGISTRY", REGISTRO_FIXTURE, clear=True
        )
        self._patch_registry.start()
        self.addCleanup(self._patch_registry.stop)

    def tearDown(self):
        routines.ROUTINES_FILE = self._file_original
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    # -- atalhos -------------------------------------------------------
    def _semear(self):
        self.assertTrue(routines.ensure_routines())

    def _criar(self, slug="cinema", nome="Cinema", passos=None, **kwargs):
        passos = passos or [
            {"kind": "ha", "payload": {"target": "luz da sala", "action": "turn_off"}},
        ]
        return routines.create(slug, nome, passos, **kwargs)


# ==========================================
# NORMALIZAÇÃO E NOME
# ==========================================

class NormalizeTestCase(RoutineTestCase):
    def test_normalize_remove_acento_e_caixa(self):
        self.assertEqual(routines.normalize("Bom DIA, Áurora!"), "bom dia, aurora!")

    def test_normalize_vazio(self):
        self.assertEqual(routines.normalize(None), "")

    def test_slugify(self):
        self.assertEqual(routines.slugify("Bom Dia!"), "bom-dia")

    def test_slugify_acentos(self):
        self.assertEqual(routines.slugify("Modo Ação"), "modo-acao")

    def test_slugify_vazio(self):
        self.assertEqual(routines.slugify("   "), "")

    def test_clean_name_capitaliza(self):
        self.assertEqual(routines._clean_name("cinema em casa"), "Cinema em casa")

    def test_clean_name_preserva_ja_maiusculo(self):
        self.assertEqual(routines._clean_name("BOM DIA"), "Bom dia")


# ==========================================
# VALIDAÇÃO DE PASSOS
# ==========================================

class ValidateStepTestCase(RoutineTestCase):
    def _ok(self, passo):
        ok, limpo = routines._validate_step(passo)
        self.assertTrue(ok, limpo)
        return limpo

    def _erro(self, passo):
        ok, msg = routines._validate_step(passo)
        self.assertFalse(ok)
        return msg

    def test_passo_nao_dict(self):
        self.assertIn("inválido", self._erro("ligar luz"))

    def test_kind_desconhecido(self):
        self.assertIn("desconhecido", self._erro({"kind": "voar", "payload": {}}))

    def test_kind_vazio(self):
        self.assertIn("vazio", self._erro({"kind": "", "payload": {}}))

    def test_payload_nao_dict(self):
        self.assertIn("Payload", self._erro({"kind": "speak", "payload": ["a"]}))

    def test_ha_guarda_nome_canonico(self):
        limpo = self._ok(
            {"kind": "ha", "payload": {"target": "Luz da Sala", "action": "turn_on"}}
        )
        self.assertEqual(limpo["payload"], {"target": "luz da sala", "action": "turn_on"})
        self.assertNotIn("entity_id", json.dumps(limpo))

    def test_ha_dispositivo_desconhecido(self):
        self.assertIn("Não conheço", self._erro(
            {"kind": "ha", "payload": {"target": "luz do foguete", "action": "turn_on"}}
        ))

    def test_ha_acao_nao_permitida(self):
        self.assertIn("não aceita", self._erro(
            {"kind": "ha", "payload": {"target": "luz da varanda", "action": "set_brightness"}}
        ))

    def test_ha_sem_alvo(self):
        self.assertIn("alvo e ação", self._erro(
            {"kind": "ha", "payload": {"target": "", "action": "turn_on"}}
        ))

    def test_speak_capitaliza_e_limpa(self):
        limpo = self._ok({"kind": "speak", "payload": {"text": "  cinema   vai começar "}})
        self.assertEqual(limpo["payload"]["text"], "Cinema vai começar")

    def test_speak_vazio(self):
        self.assertIn("texto", self._erro({"kind": "speak", "payload": {"text": "   "}}))

    def test_speak_respeita_limite(self):
        limpo = self._ok({"kind": "speak", "payload": {"text": "a" * 900}})
        self.assertEqual(len(limpo["payload"]["text"]), routines.MAX_SPEAK_CHARS)

    def test_briefing_filtra_partes_invalidas(self):
        limpo = self._ok({"kind": "briefing", "payload": {"parts": ["hora", "voar"]}})
        self.assertEqual(limpo["payload"]["parts"], ["hora"])

    def test_briefing_vazio_usa_padrao(self):
        limpo = self._ok({"kind": "briefing", "payload": {"parts": []}})
        self.assertEqual(limpo["payload"]["parts"], list(routines.DEFAULT_BRIEFING))

    def test_music_modo_invalido(self):
        self.assertIn("random", self._erro({"kind": "music", "payload": {"mode": "rock"}}))

    def test_music_modo_valido(self):
        self.assertEqual(
            self._ok({"kind": "music", "payload": {"mode": "continuous"}})["payload"],
            {"mode": "continuous"},
        )

    def test_night_mode_coage_booleano(self):
        limpo = self._ok({"kind": "night_mode", "payload": {"enabled": 0}})
        self.assertIs(limpo["payload"]["enabled"], False)

    def test_open_check_lista_de_alvos(self):
        limpo = self._ok({"kind": "open_check", "payload": {"targets": "porta da sala"}})
        self.assertEqual(limpo["payload"]["targets"], ["porta da sala"])

    def test_open_check_limita_alvos(self):
        limpo = self._ok(
            {"kind": "open_check", "payload": {"targets": [f"porta {i}" for i in range(20)]}}
        )
        self.assertEqual(len(limpo["payload"]["targets"]), 10)

    def test_delay_negativo(self):
        self.assertIn("positivo", self._erro({"kind": "delay", "payload": {"seconds": 0}}))

    def test_delay_texto(self):
        self.assertIn("inválido", self._erro({"kind": "delay", "payload": {"seconds": "muito"}}))

    def test_delay_estoura_limite(self):
        with self.assertLogs("refatored.routines", level="WARNING") as logs:
            limpo = self._ok({"kind": "delay", "payload": {"seconds": 999}})
        self.assertEqual(limpo["payload"]["seconds"], routines.MAX_DELAY_SECONDS)
        self.assertIn("limitado", logs.output[0])


# ==========================================
# BANCO
# ==========================================

class DatabaseTestCase(RoutineTestCase):
    def test_ensure_semeia_duas_rotinas(self):
        with self.assertLogs("refatored.routines", level="INFO"):
            self._semear()
        slugs = {r["slug"] for r in routines.all_routines(include_disabled=True)}
        self.assertEqual(slugs, {"bom-dia", "vou-dormir"})

    def test_ensure_idempotente(self):
        self._semear()
        with self.assertNoLogs("refatored.routines", level="INFO"):
            routines.ensure_routines()
        self.assertEqual(len(routines.all_routines(include_disabled=True)), 2)

    def test_semente_bom_dia_e_briefing(self):
        self._semear()
        rotina = routines.get("bom-dia")
        self.assertEqual([p["kind"] for p in rotina["steps"]], ["briefing"])
        self.assertTrue(rotina["enabled"])

    def test_semente_vou_dormir_sem_acao_chutada(self):
        self._semear()
        rotina = routines.get("vou-dormir")
        self.assertEqual(
            [p["kind"] for p in rotina["steps"]], ["open_check", "speak", "night_mode"]
        )
        self.assertEqual(rotina["steps"][0]["payload"]["targets"], [])

    def test_get_inexistente(self):
        self.assertIsNone(routines.get("nada"))

    def test_all_routines_esconde_desativada(self):
        self._semear()
        routines.set_enabled("bom-dia", False)
        self.assertNotIn("bom-dia", {r["slug"] for r in routines.all_routines()})
        self.assertIn("bom-dia", {r["slug"] for r in routines.all_routines(include_disabled=True)})

    def test_count_conta_ativas(self):
        self._semear()
        self.assertEqual(routines.count(), 2)
        routines.set_enabled("vou-dormir", False)
        self.assertEqual(routines.count(), 1)

    def test_resolve_por_apelido(self):
        self._semear()
        self.assertEqual(routines.resolve("bom dia")["slug"], "bom-dia")
        self.assertEqual(routines.resolve("hora de dormir")["slug"], "vou-dormir")

    def test_resolve_por_slug_e_nome(self):
        self._criar()
        self.assertEqual(routines.resolve("cinema")["slug"], "cinema")
        self.assertEqual(routines.resolve("Cinema")["slug"], "cinema")

    def test_resolve_apelido_sem_semente(self):
        self.assertIsNone(routines.resolve("bom dia"))

    def test_create_devolve_slug(self):
        self.assertEqual(self._criar(), "cinema")
        self.assertEqual(routines.get("cinema")["name"], "Cinema")

    def test_create_sem_passos(self):
        with self.assertLogs("refatored.routines", level="WARNING"):
            self.assertIsNone(routines.create("vazia", "Vazia", []))

    def test_create_acima_do_limite(self):
        passos = [{"kind": "speak", "payload": {"text": f"p{i}"}} for i in range(routines.MAX_STEPS + 1)]
        with self.assertLogs("refatored.routines", level="WARNING"):
            self.assertIsNone(routines.create("grande", "Grande", passos))

    def test_create_passo_invalido_nao_grava(self):
        with self.assertLogs("refatored.routines", level="WARNING"):
            self.assertIsNone(
                routines.create(
                    "meia",
                    "Meia",
                    [
                        {"kind": "speak", "payload": {"text": "oi"}},
                        {"kind": "ha", "payload": {"target": "luz do foguete", "action": "turn_on"}},
                    ],
                )
            )
        self.assertIsNone(routines.get("meia"))

    def test_create_sem_replace_preserva(self):
        self._criar()
        self.assertEqual(
            self._criar(passos=[{"kind": "speak", "payload": {"text": "outra"}}], replace=False),
            "cinema",
        )
        self.assertEqual(routines.get("cinema")["steps"][0]["kind"], "ha")

    def test_create_com_replace_troca_passos(self):
        self._criar()
        self._criar(passos=[{"kind": "speak", "payload": {"text": "outra"}}], replace=True)
        rotina = routines.get("cinema")
        self.assertEqual([p["kind"] for p in rotina["steps"]], ["speak"])

    def test_add_steps_anexa_no_fim(self):
        self._criar()
        ok, fala = routines.add_steps("cinema", [{"kind": "speak", "payload": {"text": "pronto"}}])
        self.assertTrue(ok)
        self.assertIn("2 passos", fala)
        self.assertEqual([p["kind"] for p in routines.get("cinema")["steps"]], ["ha", "speak"])

    def test_add_steps_rotina_inexistente(self):
        ok, fala = routines.add_steps("nada", [{"kind": "speak", "payload": {"text": "oi"}}])
        self.assertFalse(ok)
        self.assertIn("Não achei", fala)

    def test_add_steps_frase_sem_passo(self):
        self._criar()
        ok, fala = routines.add_steps("cinema", [])
        self.assertFalse(ok)
        self.assertIn("nenhum passo", fala)

    def test_add_steps_respeita_limite(self):
        passos = [{"kind": "speak", "payload": {"text": f"p{i}"}} for i in range(routines.MAX_STEPS)]
        routines.create("cheia", "Cheia", passos)
        ok, fala = routines.add_steps("cheia", [{"kind": "speak", "payload": {"text": "extra"}}])
        self.assertFalse(ok)
        self.assertIn("limite", fala)

    def test_remove_last_step(self):
        self._criar()
        ok, fala = routines.remove_last_step("cinema")
        self.assertTrue(ok)
        self.assertIn("último passo", fala)
        self.assertEqual(routines.get("cinema")["steps"], [])

    def test_remove_last_step_rotina_vazia(self):
        self._criar()
        routines.remove_last_step("cinema")
        ok, fala = routines.remove_last_step("cinema")
        self.assertFalse(ok)
        self.assertIn("sem passos", fala)

    def test_delete_apaga_passos_em_cascata(self):
        self._criar()
        rotina_id = routines.get("cinema")["id"]
        self.assertTrue(routines.delete("cinema"))
        conn = storage.connect()
        try:
            restantes = conn.execute(
                "SELECT COUNT(*) FROM routine_steps WHERE routine_id = ?", (rotina_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(restantes, 0)

    def test_set_enabled(self):
        self._criar()
        self.assertTrue(routines.set_enabled("cinema", False))
        self.assertFalse(routines.get("cinema")["enabled"])
        self.assertFalse(routines.set_enabled("inexistente", True))


# ==========================================
# ARQUIVO DE CONFIGURAÇÃO
# ==========================================

class SyncFileTestCase(RoutineTestCase):
    def _escrever(self, conteudo):
        if isinstance(conteudo, (dict, list)):
            conteudo = json.dumps(conteudo)
        routines.ROUTINES_FILE.write_text(conteudo, encoding="utf-8")

    def test_arquivo_ausente(self):
        self.assertEqual(routines.sync_from_file(), 0)

    def test_arquivo_invalido_avisa_e_segue(self):
        self._escrever("{ não é json")
        with self.assertLogs("refatored.routines", level="WARNING") as logs:
            self.assertEqual(routines.sync_from_file(), 0)
        self.assertIn("inválido", logs.output[0])

    def test_arquivo_sem_mapa(self):
        self._escrever({"routines": ["cinema"]})
        with self.assertLogs("refatored.routines", level="WARNING") as logs:
            self.assertEqual(routines.sync_from_file(), 0)
        self.assertIn("mapa", logs.output[0])

    def test_importa_rotinas(self):
        self._escrever({
            "routines": {
                "cinema": {
                    "name": "Cinema",
                    "steps": [
                        {"kind": "ha", "payload": {"target": "luz da sala", "action": "turn_off"}}
                    ],
                }
            }
        })
        self.assertEqual(routines.sync_from_file(), 1)
        self.assertEqual(routines.get("cinema")["name"], "Cinema")

    def test_arquivo_manda_no_boot(self):
        self._criar()
        self._escrever({
            "routines": {
                "cinema": {
                    "name": "Cinema da sala",
                    "steps": [{"kind": "speak", "payload": {"text": "vem ver"}}],
                }
            }
        })
        routines.sync_from_file()
        rotina = routines.get("cinema")
        self.assertEqual(rotina["name"], "Cinema da sala")
        self.assertEqual([p["kind"] for p in rotina["steps"]], ["speak"])

    def test_arquivo_respeita_desativada(self):
        self._escrever({
            "routines": {
                "cinema": {
                    "name": "Cinema",
                    "enabled": False,
                    "steps": [{"kind": "speak", "payload": {"text": "oi"}}],
                }
            }
        })
        routines.sync_from_file()
        self.assertFalse(routines.get("cinema")["enabled"])

    def test_definicao_invalida_e_ignorada(self):
        self._escrever({"routines": {"estranha": "não é dict"}})
        self.assertEqual(routines.sync_from_file(), 0)

    def test_arquivo_com_passo_ruim_nao_cria(self):
        self._escrever({
            "routines": {
                "ruim": {"name": "Ruim", "steps": [{"kind": "ha", "payload": {"target": "lua"}}]}
            }
        })
        with self.assertLogs("refatored.routines", level="WARNING"):
            self.assertEqual(routines.sync_from_file(), 0)
        self.assertIsNone(routines.get("ruim"))


# ==========================================
# BRIEFING
# ==========================================

class BriefingTestCase(RoutineTestCase):
    AGORA = datetime(2026, 11, 27, 7, 30)

    def _hora(self):
        return patch("refatored.routines.format_time_ptbr", return_value="São sete e trinta da manhã.")

    def test_hora_traz_dia_da_semana(self):
        with self._hora():
            texto = routines.build_briefing(["hora"], now=self.AGORA)
        self.assertEqual(texto, "São sete e trinta da manhã de sexta-feira.")

    def test_sem_clima_nao_sobra_buraco(self):
        with self._hora(), patch(
            "refatored.routines.get_weather_response", return_value=None
        ), patch("refatored.reminders.spoken_agenda", return_value=None):
            texto = routines.build_briefing(["hora", "clima", "lembretes"], now=self.AGORA)
        self.assertEqual(texto, "São sete e trinta da manhã de sexta-feira.")

    def test_spokenerror_no_clima_desaparece(self):
        with patch(
            "refatored.routines.get_weather_response",
            return_value=SpokenError("sem chave"),
        ):
            self.assertIsNone(routines._frase_clima())

    def test_clima_que_levanta_excecao_desaparece(self):
        with patch("refatored.routines.get_weather_response", side_effect=RuntimeError("x")):
            self.assertIsNone(routines._frase_clima())

    def test_lembretes_do_dia(self):
        with patch(
            "refatored.reminders.spoken_agenda", return_value="Você tem um lembrete: remédio."
        ):
            self.assertEqual(routines._frase_lembretes(), "Você tem um lembrete: remédio.")

    def test_listas_com_itens(self):
        with patch("refatored.lists.count", side_effect=lambda s: 5 if s == "compras" else 0):
            self.assertEqual(routines._frase_listas(), "Por aqui, a lista de compras está com cinco itens.")

    def test_lista_com_um_item_no_singular(self):
        with patch("refatored.lists.count", side_effect=lambda s: 1 if s == "compras" else 0):
            self.assertIn("um item", routines._frase_listas())

    def test_listas_vazias_somem(self):
        with patch("refatored.lists.count", return_value=0):
            self.assertIsNone(routines._frase_listas())

    def test_listas_desligadas_por_env(self):
        with patch.object(routines, "BRIEFING_LISTAS", False), patch(
            "refatored.lists.count", return_value=9
        ):
            self.assertIsNone(routines._frase_listas())

    def test_tocando_so_quando_tem_musica(self):
        player = MagicMock()
        player.is_playing = False
        with patch("refatored.music.music_player", player):
            self.assertIsNone(routines._frase_tocando())
        player.is_playing = True
        with patch("refatored.music.music_player", player), patch(
            "refatored.skills.get_current_song_response", return_value="Tocando Legião."
        ):
            self.assertEqual(routines._frase_tocando(), "Tocando Legião.")

    def test_ordem_fixa_independente_da_pedida(self):
        with self._hora(), patch(
            "refatored.routines.get_weather_response", return_value="Céu limpo."
        ):
            texto = routines.build_briefing(["clima", "hora"], now=self.AGORA)
        self.assertTrue(texto.startswith("São sete e trinta"))
        self.assertTrue(texto.endswith("Céu limpo."))

    def test_parte_desconhecida_ignorada(self):
        with self._hora():
            self.assertEqual(
                routines.build_briefing(["voar", "hora"], now=self.AGORA),
                "São sete e trinta da manhã de sexta-feira.",
            )

    def test_padrao_do_env(self):
        self.assertIn("hora", routines.DEFAULT_BRIEFING)


# ==========================================
# EXECUTOR
# ==========================================

class RunTestCase(RoutineTestCase):
    def test_rotina_inexistente(self):
        ok, texto = routines.run("nada")
        self.assertFalse(ok)
        self.assertIn("Não achei", texto)

    def test_rotina_desativada(self):
        self._criar()
        routines.set_enabled("cinema", False)
        ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("desativada", texto)

    def test_rotina_sem_passos(self):
        self._criar()
        routines.remove_last_step("cinema")
        ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("sem passos", texto)

    def test_fala_unica_no_fim(self):
        self._criar(passos=[
            {"kind": "speak", "payload": {"text": "primeira"}},
            {"kind": "speak", "payload": {"text": "segunda"}},
        ])
        ok, texto = routines.run("cinema")
        self.assertTrue(ok)
        self.assertEqual(texto, "Primeira Segunda")

    def test_sem_fala_devolve_conclusao(self):
        self._criar(passos=[{"kind": "night_mode", "payload": {"enabled": True}}])
        with patch("refatored.audio_manager.set_night_mode", return_value=True):
            ok, texto = routines.run("cinema")
        self.assertTrue(ok)
        self.assertEqual(texto, "Rotina Cinema concluída.")

    def test_ha_usa_nome_canonico(self):
        self._criar()
        comando = {"action": "turn_off", "target_name": "luz da sala", "parameters": {}}
        with patch("refatored.home_assistant.resolver_comando", return_value=comando) as resolver, patch(
            "refatored.home_assistant.executar_comando_ha", return_value=(True, "ok")
        ) as executar:
            ok, _ = routines.run("cinema")
        self.assertTrue(ok)
        self.assertEqual(resolver.call_args[0][0]["target_name"], "luz da sala")
        self.assertTrue(executar.called)

    def test_ha_recusado_no_registro(self):
        self._criar()
        with patch(
            "refatored.home_assistant.resolver_comando", return_value={"error": "fora do registro"}
        ):
            ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("Terminei com um problema.", texto)

    def test_falha_parcial_nao_aborta(self):
        self._criar(passos=[
            {"kind": "ha", "payload": {"target": "luz da sala", "action": "turn_off"}},
            {"kind": "ha", "payload": {"target": "luz da varanda", "action": "turn_off"}},
            {"kind": "speak", "payload": {"text": "pronto"}},
        ])

        def executar(comando):
            if comando["target_name"] == "luz da varanda":
                return False, "Sem resposta do Home Assistant."
            return True, "ok"

        with patch(
            "refatored.home_assistant.resolver_comando",
            side_effect=lambda dados: dict(dados, parameters={}),
        ), patch("refatored.home_assistant.executar_comando_ha", side_effect=executar):
            ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertTrue(texto.startswith("Terminei com um problema."))
        self.assertIn("luz da varanda", texto)
        self.assertTrue(texto.endswith("Pronto"))

    def test_excecao_no_passo_nao_derruba_execucao(self):
        self._criar(passos=[
            {"kind": "speak", "payload": {"text": "seguindo"}},
        ])
        with patch.object(routines, "_executar_passo", side_effect=RuntimeError("boom")):
            with self.assertLogs("refatored.routines", level="ERROR"):
                ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("concluída", texto)

    def test_orcamento_estourado(self):
        self._criar(passos=[
            {"kind": "speak", "payload": {"text": "um"}},
            {"kind": "speak", "payload": {"text": "dois"}},
        ])
        tempos = iter([0.0, 0.0, 999.0, 999.0])
        with patch.object(routines.time, "monotonic", side_effect=lambda: next(tempos, 999.0)):
            with self.assertLogs("refatored.routines", level="WARNING"):
                ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("Parei aqui porque demorou demais.", texto)

    def test_musica_random(self):
        self._criar(passos=[{"kind": "music", "payload": {"mode": "random"}}])
        player = MagicMock()
        player.play_random_music.return_value = (True, "tocando")
        with patch("refatored.music.music_player", player):
            ok, _ = routines.run("cinema")
        self.assertTrue(ok)
        player.play_random_music.assert_called_once()

    def test_musica_continua(self):
        self._criar(passos=[{"kind": "music", "payload": {"mode": "continuous"}}])
        player = MagicMock()
        player.start_continuous_play.return_value = (True, "tocando")
        with patch("refatored.music.music_player", player):
            ok, _ = routines.run("cinema")
        self.assertTrue(ok)
        player.start_continuous_play.assert_called_once()

    def test_musica_falha(self):
        self._criar(passos=[{"kind": "music", "payload": {"mode": "random"}}])
        player = MagicMock()
        player.play_random_music.return_value = (False, "sem rede")
        with patch("refatored.music.music_player", player):
            ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("Não consegui colocar música", texto)

    def test_musica_excecao(self):
        self._criar(passos=[{"kind": "music", "payload": {"mode": "random"}}])
        player = MagicMock()
        player.play_random_music.side_effect = RuntimeError("mpg123")
        with patch("refatored.music.music_player", player), self.assertLogs(
            "refatored.routines", level="ERROR"
        ):
            ok, _ = routines.run("cinema")
        self.assertFalse(ok)

    def test_modo_noturno(self):
        self._criar(passos=[{"kind": "night_mode", "payload": {"enabled": True}}])
        with patch("refatored.audio_manager.set_night_mode", return_value=True) as setter:
            self.assertTrue(routines.run("cinema")[0])
        self.assertTrue(setter.call_args[0][0])

    def test_modo_noturno_falha(self):
        self._criar(passos=[{"kind": "night_mode", "payload": {"enabled": True}}])
        with patch("refatored.audio_manager.set_night_mode", return_value=False):
            ok, texto = routines.run("cinema")
        self.assertFalse(ok)
        self.assertIn("modo noturno", texto)

    def test_open_check_sem_alvos_e_noop(self):
        self._criar(passos=[{"kind": "open_check", "payload": {"targets": []}}])
        ok, texto = routines.run("cinema")
        self.assertTrue(ok)
        self.assertEqual(texto, "Rotina Cinema concluída.")

    def test_open_check_detecta_aberta(self):
        self._criar(passos=[{"kind": "open_check", "payload": {"targets": ["porta da sala"]}}])
        with patch(
            "refatored.home_assistant.consultar_estado_dispositivo_ha", return_value="on"
        ):
            ok, texto = routines.run("cinema")
        self.assertTrue(ok)
        self.assertIn("a porta da sala ainda está aberta", texto)

    def test_open_check_varias_abertas(self):
        self._criar(passos=[
            {"kind": "open_check", "payload": {"targets": ["porta da sala", "janela do quarto"]}}
        ])
        with patch(
            "refatored.home_assistant.consultar_estado_dispositivo_ha", return_value="open"
        ):
            _, texto = routines.run("cinema")
        self.assertIn("tem coisa aberta", texto)

    def test_open_check_tudo_fechado(self):
        self._criar(passos=[{"kind": "open_check", "payload": {"targets": ["porta da sala"]}}])
        with patch(
            "refatored.home_assistant.consultar_estado_dispositivo_ha", return_value="off"
        ):
            ok, texto = routines.run("cinema")
        self.assertTrue(ok)
        self.assertNotIn("aberta", texto)

    def test_open_check_alvo_fora_do_registro_e_pulado(self):
        self._criar(passos=[{"kind": "open_check", "payload": {"targets": ["porta da lua"]}}])
        with patch(
            "refatored.home_assistant.consultar_estado_dispositivo_ha",
            return_value=SpokenError("fora do registro"),
        ):
            ok, _ = routines.run("cinema")
        self.assertTrue(ok)

    def test_open_check_excecao_e_pulada(self):
        self._criar(passos=[{"kind": "open_check", "payload": {"targets": ["porta da sala"]}}])
        with patch(
            "refatored.home_assistant.consultar_estado_dispositivo_ha",
            side_effect=RuntimeError("timeout"),
        ):
            ok, _ = routines.run("cinema")
        self.assertTrue(ok)

    def test_delay_respeita_o_limite(self):
        self._criar(passos=[{"kind": "delay", "payload": {"seconds": 5}}])
        with patch.object(routines.time, "sleep") as dormir:
            self.assertTrue(routines.run("cinema")[0])
        dormir.assert_called_once_with(5.0)


# ==========================================
# DESCRIÇÃO E FRASE → PASSOS
# ==========================================

class DescribeTestCase(RoutineTestCase):
    def test_describe_semente(self):
        self._semear()
        self.assertEqual(routines.describe(routines.get("vou-dormir")),
                         "checagem de portas, fala, modo noturno")

    def test_describe_rotina_vazia(self):
        self._criar()
        routines.remove_last_step("cinema")
        self.assertEqual(routines.describe(routines.get("cinema")), "sem passos")

    def test_describe_marca_desativada(self):
        self._criar()
        routines.set_enabled("cinema", False)
        self.assertIn("(desativada)", routines.describe(routines.get("cinema")))

    def test_frase_com_acao_e_fala(self):
        passos = routines.steps_from_phrase("apaga a luz da sala e fala que chegou")
        kinds = [p["kind"] for p in passos]
        self.assertEqual(kinds, ["ha", "speak"])
        self.assertEqual(passos[0]["payload"]["action"], "turn_off")
        self.assertEqual(passos[1]["payload"]["text"], "chegou")

    def test_frase_com_musica(self):
        passos = routines.steps_from_phrase("toca música")
        self.assertEqual(passos, [{"kind": "music", "payload": {"mode": "random"}}])

    def test_frase_sem_sentido(self):
        self.assertEqual(routines.steps_from_phrase("talvez um dia"), [])

    def test_frase_vazia(self):
        self.assertEqual(routines.steps_from_phrase("   "), [])

    def test_fala_por_ultimo(self):
        passos = routines.steps_from_phrase("fala que chegou e apaga a luz da sala")
        self.assertEqual([p["kind"] for p in passos], ["ha", "speak"])


# ==========================================
# VOZ (fast-path)
# ==========================================

class VoiceTestCase(RoutineTestCase):
    def setUp(self):
        super().setUp()
        self._semear()

    def test_saudacao_executa_bom_dia(self):
        with patch.object(routines, "run", return_value=(True, "Bom dia!")) as executor:
            self.assertEqual(routines.parse_routines_local("bom dia"), "Bom dia!")
        self.assertEqual(executor.call_args[0][0], "bom-dia")

    def test_saudacao_com_aurora(self):
        with patch.object(routines, "run", return_value=(True, "ok")) as executor:
            routines.parse_routines_local("Aurora, boa noite")
        self.assertEqual(executor.call_args[0][0], "vou-dormir")

    def test_saudacao_desconhecida_nao_casa(self):
        self.assertIsNone(routines.parse_routines_local("boa tarde"))

    def test_pergunta_nao_executa(self):
        with patch.object(routines, "run") as executor:
            self.assertIsNone(routines.parse_routines_local("bom dia, tudo bem?"))
        executor.assert_not_called()

    def test_pergunta_de_lista_funciona(self):
        self.assertIn("rotinas", routines.parse_routines_local("quais rotinas eu tenho?"))

    def test_listar_rotinas(self):
        fala = routines.parse_routines_local("quais são as minhas rotinas")
        self.assertIn("Bom dia", fala)
        self.assertIn("briefing", fala)

    def test_executar_por_verbo(self):
        with patch.object(routines, "run", return_value=(True, "feito")):
            self.assertEqual(routines.parse_routines_local("executa a rotina bom dia"), "feito")

    def test_executar_por_ativa(self):
        with patch.object(routines, "run", return_value=(True, "feito")) as executor:
            self.assertEqual(routines.parse_routines_local("ativa a rotina bom dia"), "feito")
        self.assertEqual(executor.call_args[0][0], "bom-dia")

    def test_executar_rotina_inexistente(self):
        resposta = routines.parse_routines_local("executa a rotina cinema")
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("Não achei", resposta)

    def test_falha_vira_spokenerror(self):
        with patch.object(routines, "run", return_value=(False, "Deu problema.")):
            resposta = routines.parse_routines_local("executa a rotina bom dia")
        self.assertIsInstance(resposta, SpokenError)
        self.assertEqual(str(resposta), "Deu problema.")

    def test_criar_em_uma_frase(self):
        fala = routines.parse_routines_local(
            "cria uma rotina chamada cinema que apaga a luz da sala e liga a tv da sala"
        )
        self.assertIn("Criei a rotina Cinema", fala)
        self.assertEqual(
            [p["kind"] for p in routines.get("cinema")["steps"]], ["ha", "ha"]
        )

    def test_criar_sem_passos_pergunta(self):
        resposta = routines.parse_routines_local("cria uma rotina chamada cinema")
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("o que ela deve fazer", str(resposta))

    def test_criar_duplicada_avisa(self):
        self._criar()
        resposta = routines.parse_routines_local(
            "cria uma rotina chamada cinema que liga a luz da sala"
        )
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("Já existe", str(resposta))

    def test_anexar_passo_direto(self):
        self._criar()
        fala = routines.parse_routines_local("na rotina cinema também liga a luz da varanda")
        self.assertIn("2 passos", fala)

    def test_anexar_por_verbo(self):
        self._criar()
        fala = routines.parse_routines_local("adiciona na rotina cinema fala que chegou")
        self.assertIn("2 passos", fala)

    def test_anexar_em_rotina_inexistente(self):
        resposta = routines.parse_routines_local("na rotina festival também liga a luz da sala")
        self.assertIsInstance(resposta, SpokenError)

    def test_remover_ultimo_passo(self):
        self._criar()
        fala = routines.parse_routines_local("tira o último passo da rotina cinema")
        self.assertIn("Tirei o último passo", fala)

    def test_desativar_por_voz(self):
        self._criar()
        fala = routines.parse_routines_local("desativa a rotina cinema")
        self.assertIn("desativei", fala)
        self.assertFalse(routines.get("cinema")["enabled"])

    def test_reativar_por_voz(self):
        self._criar()
        routines.set_enabled("cinema", False)
        fala = routines.parse_routines_local("reativa a rotina cinema")
        self.assertIn("está ativa", fala)
        self.assertTrue(routines.get("cinema")["enabled"])

    def test_apagar_por_voz(self):
        self._criar()
        fala = routines.parse_routines_local("apaga a rotina cinema")
        self.assertIn("Apaguei", fala)
        self.assertIsNone(routines.get("cinema"))

    def test_agendar_todo_dia(self):
        quando = {"when": datetime(2026, 11, 28, 7, 0), "recurrence": "daily"}
        with patch("refatored.reminders.parse_when", return_value=quando), patch(
            "refatored.scheduler.add_job", return_value=99
        ) as add_job, patch(
            "refatored.reminders.quando_extenso", return_value="amanhã às sete"
        ):
            fala = routines.parse_routines_local("todo dia às sete roda a rotina bom dia")
        self.assertIn("Combinado", fala)
        self.assertEqual(add_job.call_args.kwargs["kind"], "routine")
        self.assertEqual(add_job.call_args.kwargs["payload"], {"slug": "bom-dia"})
        self.assertEqual(add_job.call_args.kwargs["recurrence"], "daily")

    def test_agendar_horario_incompreendido(self):
        with patch("refatored.reminders.parse_when", return_value=None):
            resposta = routines.parse_routines_local("todo dia roda a rotina bom dia")
        self.assertIsInstance(resposta, SpokenError)

    def test_agendar_rotina_inexistente(self):
        resposta = routines.parse_routines_local("todo dia às sete roda a rotina cinema")
        self.assertIsInstance(resposta, SpokenError)

    def test_agendar_falha_do_scheduler(self):
        quando = {"when": datetime(2026, 11, 28, 7, 0), "recurrence": "daily"}
        with patch("refatored.reminders.parse_when", return_value=quando), patch(
            "refatored.scheduler.add_job", return_value=None
        ):
            resposta = routines.parse_routines_local("todo dia às sete roda a rotina bom dia")
        self.assertIsInstance(resposta, SpokenError)

    def test_frases_de_outros_dominios_passam(self):
        for frase in (
            "coloca leite na lista",
            "toca música",
            "que horas são",
            "me lembra às oito de tomar remédio",
            "tem recado pra mim",
        ):
            self.assertIsNone(routines.parse_routines_local(frase), frase)

    def test_ensaio_nao_executa(self):
        with patch.object(routines, "run") as executor:
            fala = routines.parse_routines_local("bom dia", executar=False)
        executor.assert_not_called()
        self.assertIn("eu executaria a rotina Bom dia", fala)

    def test_mensagem_vazia(self):
        self.assertIsNone(routines.parse_routines_local("   "))


# ==========================================
# TELEGRAM
# ==========================================

class TelegramTestCase(RoutineTestCase):
    def setUp(self):
        super().setUp()
        self._semear()

    def test_lista_vazia_de_argumentos(self):
        texto = routines._cmd_rotina("1", "", {})
        self.assertIn("Rotinas", texto)
        self.assertIn("(2)", texto)
        self.assertIn("/bom-dia", texto)

    def test_criar_pelo_telegram(self):
        texto = routines._cmd_rotina("1", "add cinema: apaga a luz da sala", {})
        self.assertIn("criada", texto)
        self.assertIsNotNone(routines.get("cinema"))

    def test_criar_sem_dois_pontos(self):
        self.assertIn("Manda assim", routines._cmd_rotina("1", "add cinema", {}))

    def test_criar_sem_acao_reconhecida(self):
        self.assertIn("não entendi", routines._cmd_rotina("1", "add cinema: talvez", {}).lower())

    def test_executar_pelo_telegram(self):
        with patch.object(routines, "run", return_value=(True, "feito")):
            self.assertIn("feito", routines._cmd_rotina("1", "bom dia", {}))

    def test_rotina_inexistente_pelo_telegram(self):
        self.assertIn("Não achei", routines._cmd_rotina("1", "cinema", {}))

    def test_desativar_pelo_telegram(self):
        self.assertIn("desativada", routines._cmd_rotina("1", "off bom dia", {}))
        self.assertFalse(routines.get("bom-dia")["enabled"])

    def test_ativar_pelo_telegram(self):
        routines.set_enabled("bom-dia", False)
        self.assertIn("ativa", routines._cmd_rotina("1", "on bom dia", {}))
        self.assertTrue(routines.get("bom-dia")["enabled"])

    def test_apagar_pelo_telegram(self):
        self.assertIn("apagada", routines._cmd_rotina("1", "apagar bom dia", {}))
        self.assertIsNone(routines.get("bom-dia"))

    def test_off_rotina_inexistente(self):
        self.assertIn("Não achei", routines._cmd_rotina("1", "off cinema", {}))


# ==========================================
# SCHEDULER E BOOT
# ==========================================

class HandlerTestCase(RoutineTestCase):
    def test_handler_executa_e_notifica(self):
        self._criar()
        contexto = {"id": 7, "payload": {"slug": "cinema"}}
        with patch("refatored.routines.run", return_value=(True, "feito")), patch(
            "refatored.notifier.notify", return_value="sent"
        ) as notify:
            self.assertTrue(routines._handler_routine(contexto))
        self.assertEqual(notify.call_args[0][0], "feito")

    def test_handler_sem_slug(self):
        with self.assertLogs("refatored.routines", level="WARNING"):
            self.assertFalse(routines._handler_routine({"id": 8, "payload": {}}))

    def test_handler_notify_falhou(self):
        self._criar()
        with patch("refatored.routines.run", return_value=(True, "feito")), patch(
            "refatored.notifier.notify", return_value="failed"
        ):
            self.assertFalse(routines._handler_routine({"id": 9, "payload": {"slug": "cinema"}}))

    def test_register_handlers(self):
        with patch("refatored.scheduler.register_handler") as registrar:
            routines.register_handlers()
        self.assertEqual(registrar.call_args[0][0], "routine")


class StartTestCase(RoutineTestCase):
    def test_start_semeia_e_importa_arquivo(self):
        routines.ROUTINES_FILE.write_text(
            json.dumps({"routines": {"cinema": {"name": "Cinema", "steps": [
                {"kind": "speak", "payload": {"text": "oi"}}
            ]}}}),
            encoding="utf-8",
        )
        with patch("refatored.scheduler.register_handler"), patch(
            "refatored.telegram_bot.register_command"
        ):
            self.assertTrue(routines.start())
        self.assertIsNotNone(routines.get("bom-dia"))
        self.assertIsNotNone(routines.get("cinema"))

    def test_start_sem_banco(self):
        with patch.object(storage, "ensure_schema", return_value=False):
            self.assertFalse(routines.start())


if __name__ == "__main__":
    unittest.main()
