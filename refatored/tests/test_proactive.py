"""Avisos proativos (#3, F4.1): regras, condições, transporte, anti-chateação e voz.

Nada de rede e nada de relógio real: `now` é injetado, o banco é temporário por teste e
o WebSocket é um objeto falso com mensagens enfileiradas.
"""

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import proactive as pr
from refatored import storage
from refatored.command_result import SpokenError

REGRAS = {
    "rules": {
        "porta-aberta": {
            "name": "porta da sala",
            "entity_id": "binary_sensor.porta_sala",
            "condition": {"type": "state", "is": "on", "for_minutes": 10},
            "message": "A porta da sala está aberta há mais de dez minutos.",
            "priority": "normal",
            "channel": "both",
            "cooldown_minutes": 30,
        },
        "maquina-terminou": {
            "name": "máquina de lavar",
            "entity_id": "sensor.potencia_lavanderia",
            "condition": {"type": "below", "value": 5, "for_minutes": 3, "after_above": 50},
            "message": "A máquina de lavar terminou.",
            "priority": "low",
            "channel": "voice",
            "cooldown_minutes": 120,
        },
        "forno-quente": {
            "name": "forno",
            "entity_id": "sensor.temperatura_forno",
            "condition": {"type": "above", "value": 220},
            "message": "O forno passou de duzentos e vinte graus.",
            "enabled": False,
        },
    }
}

SNAP_PORTA_ON = {"entity_id": "binary_sensor.porta_sala", "state": "on", "attributes": {}}
SNAP_PORTA_OFF = {"entity_id": "binary_sensor.porta_sala", "state": "off", "attributes": {}}
SNAP_LAVANDERIA_LIGADA = {"entity_id": "sensor.potencia_lavanderia", "state": "1200", "attributes": {}}
SNAP_LAVANDERIA_PARADA = {"entity_id": "sensor.potencia_lavanderia", "state": "1.2", "attributes": {}}
SNAP_FORNO_QUENTE = {"entity_id": "sensor.temperatura_forno", "state": "240", "attributes": {}}

AGORA = 1_800_000_000.0


class BaseProactive(unittest.TestCase):
    """Banco temporário + arquivo de regras temporário por teste."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = self.tmp / "state.db"
        storage.migrate()
        self._arquivo_original = pr.RULES_FILE
        self.arquivo = self.tmp / "proactive_rules.json"
        self.escrever(REGRAS)
        pr.RULES_FILE = self.arquivo
        pr.rules(force=True)
        pr.clear_cache()
        pr._estado.update(
            thread=None, stop=None, ws_thread=None, transport="off",
            connected=False, last_tick=None, last_error=None, warned_at=None, events=0,
        )
        self.addCleanup(self._limpar)

    def _limpar(self):
        pr.stop()
        pr.RULES_FILE = self._arquivo_original
        pr.rules(force=True)
        pr.clear_cache()
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()

    def escrever(self, conteudo):
        self.arquivo.write_text(json.dumps(conteudo), encoding="utf-8")
        pr.rules(force=True)


class RegrasTestCase(BaseProactive):
    def test_carrega_por_slug(self):
        self.assertEqual(set(pr.rules()), {"porta-aberta", "maquina-terminou", "forno-quente"})

    def test_normaliza_nome_e_condicao(self):
        regra = pr.rules()["porta-aberta"]
        self.assertEqual(regra["type"], "state")
        self.assertEqual(regra["is"], "on")
        self.assertEqual(regra["for_minutes"], 10.0)

    def test_arquivo_ausente_nao_e_erro(self):
        pr.RULES_FILE = self.tmp / "nao-existe.json"
        with self.assertLogs("refatored.proactive", level="INFO"):
            self.assertEqual(pr.load_rules(), {})

    def test_arquivo_invalido_avisa_e_segue(self):
        self.arquivo.write_text("{ quebrado", encoding="utf-8")
        with self.assertLogs("refatored.proactive", level="WARNING") as logs:
            self.assertEqual(pr.load_rules(), {})
        self.assertIn("inválido", logs.output[0])

    def test_sem_envelope_rules(self):
        self.escrever({"porta-aberta": REGRAS["rules"]["porta-aberta"]})
        self.assertIn("porta-aberta", pr.load_rules())

    def test_regra_sem_mensagem(self):
        ruim = json.loads(json.dumps(REGRAS))
        del ruim["rules"]["porta-aberta"]["message"]
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING") as logs:
            self.assertNotIn("porta-aberta", pr.load_rules())
        self.assertIn("message", logs.output[0])

    def test_regra_sem_entity_id(self):
        ruim = json.loads(json.dumps(REGRAS))
        del ruim["rules"]["porta-aberta"]["entity_id"]
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING"):
            self.assertNotIn("porta-aberta", pr.load_rules())

    def test_tipo_desconhecido(self):
        ruim = json.loads(json.dumps(REGRAS))
        ruim["rules"]["porta-aberta"]["condition"]["type"] = "vibração"
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING") as logs:
            self.assertNotIn("porta-aberta", pr.load_rules())
        self.assertIn("desconhecido", logs.output[0])

    def test_state_sem_is(self):
        ruim = json.loads(json.dumps(REGRAS))
        del ruim["rules"]["porta-aberta"]["condition"]["is"]
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING"):
            self.assertNotIn("porta-aberta", pr.load_rules())

    def test_above_sem_value(self):
        ruim = json.loads(json.dumps(REGRAS))
        del ruim["rules"]["forno-quente"]["condition"]["value"]
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING"):
            self.assertNotIn("forno-quente", pr.load_rules())

    def test_for_minutes_invalido(self):
        ruim = json.loads(json.dumps(REGRAS))
        ruim["rules"]["porta-aberta"]["condition"]["for_minutes"] = "muito"
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING"):
            self.assertNotIn("porta-aberta", pr.load_rules())

    def test_for_minutes_absurdo(self):
        ruim = json.loads(json.dumps(REGRAS))
        ruim["rules"]["porta-aberta"]["condition"]["for_minutes"] = 60 * 24 * 30
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING"):
            self.assertNotIn("porta-aberta", pr.load_rules())

    def test_prioridade_e_canal_invalidos_normalizam(self):
        ruim = json.loads(json.dumps(REGRAS))
        ruim["rules"]["porta-aberta"]["priority"] = "urgentíssima"
        ruim["rules"]["porta-aberta"]["channel"] = "fax"
        self.escrever(ruim)
        with self.assertLogs("refatored.proactive", level="WARNING"):
            regra = pr.load_rules()["porta-aberta"]
        self.assertEqual(regra["priority"], "normal")
        self.assertEqual(regra["channel"], "auto")

    def test_cooldown_invalido_usa_padrao(self):
        ruim = json.loads(json.dumps(REGRAS))
        ruim["rules"]["porta-aberta"]["cooldown_minutes"] = "meia hora"
        self.escrever(ruim)
        self.assertEqual(pr.load_rules()["porta-aberta"]["cooldown_minutes"], pr.DEFAULT_COOLDOWN_MINUTES)

    def test_limite_de_regras(self):
        muitas = {"rules": {}}
        for i in range(5):
            muitas["rules"][f"r{i}"] = {
                "entity_id": f"sensor.x{i}",
                "condition": {"type": "state", "is": "on"},
                "message": "oi",
            }
        self.escrever(muitas)
        with patch.object(pr, "MAX_RULES", 3), self.assertLogs(
            "refatored.proactive", level="WARNING"
        ) as logs:
            self.assertEqual(len(pr.load_rules()), 3)
        self.assertIn("3 primeiras", logs.output[0])

    def test_edicao_do_arquivo_vale_sem_reiniciar(self):
        self.assertIn("porta-aberta", pr.rules())
        novo = {"rules": {"outra": {"entity_id": "sensor.z", "condition": {"type": "state", "is": "on"}, "message": "z"}}}
        self.arquivo.write_text(json.dumps(novo), encoding="utf-8")
        pr.RULES_FILE.touch()
        import os

        os.utime(self.arquivo, (time.time() + 5, time.time() + 5))
        self.assertEqual(set(pr.rules()), {"outra"})


class FindRuleTestCase(BaseProactive):
    def test_por_slug(self):
        self.assertEqual(pr.find_rule("porta-aberta"), "porta-aberta")

    def test_por_nome(self):
        self.assertEqual(pr.find_rule("porta da sala"), "porta-aberta")

    def test_por_trecho(self):
        self.assertEqual(pr.find_rule("máquina"), "maquina-terminou")

    def test_sem_acento(self):
        self.assertEqual(pr.find_rule("maquina de lavar"), "maquina-terminou")

    def test_vazio(self):
        self.assertIsNone(pr.find_rule(""))

    def test_inexistente(self):
        self.assertIsNone(pr.find_rule("geladeira"))

    def test_ambiguo_nao_chuta(self):
        ambiguo = {
            "rules": {
                "luz-sala": {"entity_id": "light.sala", "condition": {"type": "state", "is": "on"}, "message": "a"},
                "luz-quarto": {"entity_id": "light.quarto", "condition": {"type": "state", "is": "on"}, "message": "b"},
            }
        }
        self.escrever(ambiguo)
        self.assertIsNone(pr.find_rule("luz"))


class CondicaoTestCase(BaseProactive):
    def test_state_com_acento_e_caixa(self):
        regra = dict(pr.rules()["porta-aberta"])
        regra["is"] = "Aberto"
        self.assertTrue(pr.condicao_vale(regra, {"state": "aberto"}, pr._estado_vazio()))

    def test_state_falso(self):
        self.assertFalse(pr.condicao_vale(pr.rules()["porta-aberta"], SNAP_PORTA_OFF, pr._estado_vazio()))

    def test_below_verdadeiro(self):
        regra = pr.rules()["maquina-terminou"]
        estado = pr._estado_vazio()
        estado["saw_above"] = True
        self.assertTrue(pr.condicao_vale(regra, SNAP_LAVANDERIA_PARADA, estado))

    def test_below_sem_pico_nao_vale(self):
        regra = pr.rules()["maquina-terminou"]
        estado = pr._estado_vazio()
        self.assertFalse(pr.condicao_vale(regra, SNAP_LAVANDERIA_PARADA, estado))

    def test_below_marca_pico(self):
        regra = pr.rules()["maquina-terminou"]
        estado = pr._estado_vazio()
        pr.condicao_vale(regra, SNAP_LAVANDERIA_LIGADA, estado)
        self.assertTrue(estado["saw_above"])

    def test_above(self):
        regra = pr.rules()["forno-quente"]
        self.assertTrue(pr.condicao_vale(regra, SNAP_FORNO_QUENTE, pr._estado_vazio()))
        self.assertFalse(pr.condicao_vale(regra, {"state": "180"}, pr._estado_vazio()))

    def test_above_com_after_below(self):
        regra = dict(pr.rules()["forno-quente"])
        regra["after_below"] = 100.0
        estado = pr._estado_vazio()
        self.assertFalse(pr.condicao_vale(regra, SNAP_FORNO_QUENTE, estado))
        pr.condicao_vale(regra, {"state": "50"}, estado)
        self.assertTrue(estado["saw_below"])
        self.assertTrue(pr.condicao_vale(regra, SNAP_FORNO_QUENTE, estado))

    def test_bloqueio_de_histerese_explicado(self):
        regra = pr.rules()["maquina-terminou"]
        self.assertEqual(pr._bloqueio_de_histerese(regra, SNAP_LAVANDERIA_PARADA), "after_above")
        self.assertIsNone(pr._bloqueio_de_histerese(regra, {"state": "indisponível"}))
        self.assertIsNone(pr._bloqueio_de_histerese(regra, SNAP_LAVANDERIA_LIGADA))
        self.assertIsNone(pr._bloqueio_de_histerese(pr.rules()["porta-aberta"], SNAP_PORTA_ON))

    def test_resultado_traz_blocked_by(self):
        resultado = pr.evaluate_rule("maquina-terminou", now=AGORA, snapshot=SNAP_LAVANDERIA_PARADA)
        self.assertEqual(resultado["reason"], "condicao_falsa")
        self.assertEqual(resultado["blocked_by"], "after_above")

    def test_valor_nao_numerico(self):
        regra = pr.rules()["maquina-terminou"]
        estado = pr._estado_vazio()
        estado["saw_above"] = True
        self.assertFalse(pr.condicao_vale(regra, {"state": "indisponível"}, estado))

    def test_virgula_decimal(self):
        regra = dict(pr.rules()["maquina-terminou"])
        regra["after_above"] = None
        self.assertTrue(pr.condicao_vale(regra, {"state": "4,5"}, pr._estado_vazio()))


class EvaluateTestCase(BaseProactive):
    def _avaliar(self, slug="porta-aberta", *, snapshot=SNAP_PORTA_ON, now=AGORA, **kw):
        with patch.object(pr, "notifier") as mock_notifier:
            mock_notifier.notify.return_value = "sent"
            resultado = pr.evaluate_rule(slug, now=now, snapshot=snapshot, **kw)
        return resultado, mock_notifier

    def test_sem_leitura_nao_avisa(self):
        resultado, mock_notifier = self._avaliar(snapshot=None)
        self.assertEqual(resultado["reason"], "sem_estado")
        mock_notifier.notify.assert_not_called()

    def test_condicao_falsa(self):
        resultado, mock_notifier = self._avaliar(snapshot=SNAP_PORTA_OFF)
        self.assertEqual(resultado["reason"], "condicao_falsa")
        mock_notifier.notify.assert_not_called()

    def test_aguardando_sustentacao(self):
        resultado, mock_notifier = self._avaliar()
        self.assertEqual(resultado["reason"], "aguardando")
        self.assertAlmostEqual(resultado["waiting_minutes"], 10.0)
        mock_notifier.notify.assert_not_called()

    def test_dispara_depois_do_tempo(self):
        self._avaliar(now=AGORA)  # marca o since
        resultado, mock_notifier = self._avaliar(now=AGORA + 11 * 60)
        self.assertEqual(resultado["reason"], "disparado")
        self.assertEqual(resultado["outcome"], "sent")
        mock_notifier.notify.assert_called_once()

    def test_argumentos_do_notify(self):
        self._avaliar(now=AGORA)
        _, mock_notifier = self._avaliar(now=AGORA + 11 * 60)
        kwargs = mock_notifier.notify.call_args.kwargs
        self.assertEqual(kwargs["channel"], "both")
        self.assertEqual(kwargs["priority"], "normal")
        self.assertEqual(kwargs["dedupe_key"], "proactive:porta-aberta")
        self.assertEqual(kwargs["cooldown_minutes"], 30)
        self.assertEqual(kwargs["source"], "proactive:porta-aberta")
        self.assertEqual(mock_notifier.notify.call_args.args[0], REGRAS["rules"]["porta-aberta"]["message"])

    def test_earcon_noturno_repassado(self):
        with patch.object(pr, "notifier") as mock_notifier:
            mock_notifier.notify.return_value = "sent"
            regra = dict(pr.rules()["porta-aberta"])
            regra["earcon_when_night"] = "notify"
            mapa = {"porta-aberta": regra}
            pr.evaluate_rule("porta-aberta", now=AGORA, snapshot=SNAP_PORTA_ON, mapa=mapa)
            pr.evaluate_rule("porta-aberta", now=AGORA + 11 * 60, snapshot=SNAP_PORTA_ON, mapa=mapa)
        self.assertEqual(mock_notifier.notify.call_args.kwargs["earcon_when_night"], "notify")

    def test_nao_repete_no_ciclo_seguinte(self):
        # Cada `_avaliar` usa um mock novo: o que importa é que o ciclo seguinte não
        # chega a chamar o notifier — nem para ser barrado por ele.
        self._avaliar(now=AGORA)
        _, segundo = self._avaliar(now=AGORA + 11 * 60)
        resultado, terceiro = self._avaliar(now=AGORA + 12 * 60)
        self.assertEqual(segundo.notify.call_count, 1)
        self.assertEqual(resultado["reason"], "cooldown")
        terceiro.notify.assert_not_called()

    def test_cooldown_expira_e_avisa_de_novo(self):
        self._avaliar(now=AGORA)
        self._avaliar(now=AGORA + 11 * 60)
        resultado, depois = self._avaliar(now=AGORA + 11 * 60 + 31 * 60)
        self.assertEqual(resultado["reason"], "disparado")
        self.assertEqual(depois.notify.call_count, 1)

    def test_condicao_cai_e_reinicia_o_tempo(self):
        self._avaliar(now=AGORA)
        self._avaliar(snapshot=SNAP_PORTA_OFF, now=AGORA + 5 * 60)
        resultado, _ = self._avaliar(now=AGORA + 6 * 60)
        self.assertEqual(resultado["reason"], "aguardando")
        self.assertAlmostEqual(resultado["waiting_minutes"], 10.0)

    def test_dry_run_nao_grava_nem_avisa(self):
        resultado, mock_notifier = self._avaliar(now=AGORA, dry_run=True)
        self.assertEqual(resultado["reason"], "aguardando")
        mock_notifier.notify.assert_not_called()
        self.assertIsNone(pr._load_state("porta-aberta", "binary_sensor.porta_sala")["since"])

    def test_dry_run_dispararia(self):
        self._avaliar(now=AGORA)
        resultado, mock_notifier = self._avaliar(now=AGORA + 11 * 60, dry_run=True)
        self.assertEqual(resultado["reason"], "dispararia")
        mock_notifier.notify.assert_not_called()

    def test_regra_desligada(self):
        resultado, mock_notifier = self._avaliar("forno-quente", snapshot=SNAP_FORNO_QUENTE)
        self.assertEqual(resultado["reason"], "desligada")
        mock_notifier.notify.assert_not_called()

    def test_regra_desconhecida(self):
        resultado, _ = self._avaliar("nao-existe")
        self.assertEqual(resultado["reason"], "regra_desconhecida")

    def test_estado_persiste_entre_chamadas(self):
        self._avaliar(now=AGORA)
        guardado = pr._load_state("porta-aberta", "binary_sensor.porta_sala")
        self.assertAlmostEqual(guardado["since"], AGORA, places=0)

    def test_fire_count_incrementa(self):
        self._avaliar(now=AGORA)
        self._avaliar(now=AGORA + 11 * 60)
        self.assertEqual(pr._load_state("porta-aberta", "binary_sensor.porta_sala")["fire_count"], 1)

    def test_histerese_resenta_depois_de_avisar(self):
        # sem for_minutes para não esperar: regra com 0 minuto
        regra_zero = dict(pr.rules()["maquina-terminou"])
        regra_zero["for_minutes"] = 0
        mapa = {"maquina-terminou": regra_zero}
        with patch.object(pr, "notifier") as mock_notifier:
            mock_notifier.notify.return_value = "sent"
            pr.evaluate_rule("maquina-terminou", now=AGORA, snapshot=SNAP_LAVANDERIA_LIGADA, mapa=mapa)
            primeiro = pr.evaluate_rule("maquina-terminou", now=AGORA + 5, snapshot=SNAP_LAVANDERIA_PARADA, mapa=mapa)
            segundo = pr.evaluate_rule("maquina-terminou", now=AGORA + 10, snapshot=SNAP_LAVANDERIA_PARADA, mapa=mapa)
        self.assertEqual(primeiro["reason"], "disparado")
        self.assertEqual(segundo["reason"], "condicao_falsa")  # precisa puxar corrente de novo
        self.assertEqual(mock_notifier.notify.call_count, 1)

    def test_erro_de_leitura_nao_zera_since(self):
        self._avaliar(now=AGORA)
        com_erro, _ = self._avaliar(snapshot=None, now=AGORA + 2 * 60)
        self.assertEqual(com_erro["reason"], "sem_estado")
        self.assertAlmostEqual(
            pr._load_state("porta-aberta", "binary_sensor.porta_sala")["since"], AGORA, places=0
        )

    def test_sem_estado_registra_erro(self):
        # Regressão: com `warned_at=0.0`, máquina recém-ligada engolia o primeiro WARNING.
        with patch.object(pr.time, "monotonic", return_value=5.0):
            with self.assertLogs("refatored.proactive", level="WARNING"):
                self._avaliar(snapshot=None)
        self.assertIn("Home Assistant", pr._load_state("porta-aberta", "binary_sensor.porta_sala")["error"])


class IngestTestCase(BaseProactive):
    def test_atualiza_cache(self):
        pr.ingest_state("binary_sensor.porta_sala", SNAP_PORTA_ON, now=AGORA)
        self.assertEqual(pr.entity_snapshot("binary_sensor.porta_sala")["state"], "on")

    def test_avalia_regra_da_entidade(self):
        with patch.object(pr, "notifier") as mock_notifier:
            mock_notifier.notify.return_value = "sent"
            resultados = pr.ingest_state("binary_sensor.porta_sala", SNAP_PORTA_ON, now=AGORA)
            pr.ingest_state("binary_sensor.porta_sala", SNAP_PORTA_ON, now=AGORA + 11 * 60)
        self.assertEqual(resultados[0]["reason"], "aguardando")
        self.assertEqual(mock_notifier.notify.call_count, 1)

    def test_entidade_sem_regra(self):
        self.assertEqual(pr.ingest_state("light.garagem", {"state": "on"}, now=AGORA), [])

    def test_entrada_invalida(self):
        self.assertEqual(pr.ingest_state("", {"state": "on"}), [])
        self.assertEqual(pr.ingest_state("light.x", None), [])

    def test_eventos_contados(self):
        pr.ingest_state("binary_sensor.porta_sala", SNAP_PORTA_ON, now=AGORA)
        self.assertEqual(pr.status()["events"], 1)

    def test_erro_numa_regra_nao_derruba_o_ciclo(self):
        with patch.object(pr, "evaluate_rule", side_effect=RuntimeError("boom")):
            with self.assertLogs("refatored.proactive", level="ERROR"):
                self.assertEqual(pr.ingest_state("binary_sensor.porta_sala", SNAP_PORTA_ON), [])


class TickTestCase(BaseProactive):
    def test_desligado(self):
        with patch.object(pr, "ENABLED", False):
            self.assertEqual(pr.tick()["reason"], "desligado")

    def test_sem_regras(self):
        pr.RULES_FILE = self.tmp / "vazio.json"
        pr.rules(force=True)
        self.assertEqual(pr.tick()["evaluated"], 0)

    def test_sem_websocket_rele_tudo(self):
        with patch.object(pr.home_assistant, "read_entity_state", return_value=SNAP_PORTA_ON) as leitura:
            resultado = pr.tick(now=AGORA)
        self.assertEqual(resultado["evaluated"], 2)  # porta e máquina
        self.assertGreaterEqual(leitura.call_count, 2)

    def test_com_websocket_conectado_pula_regras_sem_since(self):
        pr._estado.update(transport="websocket", connected=True)
        self.assertEqual(pr.tick(now=AGORA)["evaluated"], 0)

    def test_com_websocket_avalia_regras_em_andamento(self):
        pr.ingest_state("binary_sensor.porta_sala", SNAP_PORTA_ON, now=AGORA)
        pr._estado.update(transport="websocket", connected=True)
        with patch.object(pr, "notifier") as mock_notifier:
            mock_notifier.notify.return_value = "sent"
            resultado = pr.tick(now=AGORA + 11 * 60)
        self.assertEqual(resultado["fired"], 1)
        self.assertEqual(resultado["evaluated"], 1)

    def test_marca_last_tick(self):
        with patch.object(pr.home_assistant, "read_entity_state", return_value=None):
            pr.tick(now=AGORA)
        self.assertIsNotNone(pr.status()["last_tick"])

    def test_erro_numa_regra_nao_derruba_o_tick(self):
        with patch.object(pr, "evaluate_rule", side_effect=RuntimeError("boom")):
            with self.assertLogs("refatored.proactive", level="ERROR"):
                self.assertEqual(pr.tick(now=AGORA)["ok"], True)


class WebSocketTestCase(BaseProactive):
    def setUp(self):
        super().setUp()
        patcher = patch.object(pr, "HA_TOKEN", "token-de-teste")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_traduz_state_changed(self):
        mensagem = {
            "type": "event",
            "event": {
                "event_type": "state_changed",
                "data": {
                    "entity_id": "binary_sensor.porta_sala",
                    "new_state": {"state": "on", "attributes": {"device_class": "door"}},
                },
            },
        }
        entity_id, snapshot = pr._mensagem_estado(mensagem)
        self.assertEqual(entity_id, "binary_sensor.porta_sala")
        self.assertEqual(snapshot["state"], "on")
        self.assertEqual(snapshot["attributes"]["device_class"], "door")

    def test_ignora_outros_tipos(self):
        self.assertIsNone(pr._mensagem_estado({"type": "result"}))
        self.assertIsNone(pr._mensagem_estado(None))
        self.assertIsNone(
            pr._mensagem_estado({"type": "event", "event": {"event_type": "call_service", "data": {}}})
        )

    def test_ignora_evento_sem_new_state(self):
        mensagem = {
            "type": "event",
            "event": {"event_type": "state_changed", "data": {"entity_id": "x.y", "new_state": None}},
        }
        self.assertIsNone(pr._mensagem_estado(mensagem))

    def test_handshake_feliz(self):
        ws = FakeWS([{"type": "auth_required"}, {"type": "auth_ok"}, {"success": True, "id": 1}])
        pr._handshake(ws)
        enviados = [json.loads(m) for m in ws.enviados]
        self.assertEqual(enviados[0]["type"], "auth")
        self.assertEqual(enviados[1]["type"], "subscribe_events")
        self.assertEqual(enviados[1]["event_type"], "state_changed")
        self.assertEqual(enviados[0]["access_token"], pr.HA_TOKEN)

    def test_handshake_sem_token(self):
        ws = FakeWS([{"type": "auth_required"}])
        with patch.object(pr, "HA_TOKEN", ""):
            with self.assertRaises(pr._ErroWebSocket):
                pr._handshake(ws)

    def test_handshake_recusado(self):
        ws = FakeWS([{"type": "auth_required"}, {"type": "auth_invalid", "message": "bad"}])
        with self.assertRaises(pr._ErroWebSocket) as ctx:
            pr._handshake(ws)
        self.assertIn("recusada", str(ctx.exception))

    def test_handshake_sem_auth_required(self):
        ws = FakeWS([{"type": "auth_ok"}])
        with self.assertRaises(pr._ErroWebSocket):
            pr._handshake(ws)

    def test_assinatura_recusada(self):
        ws = FakeWS([{"type": "auth_required"}, {"type": "auth_ok"}, {"success": False}])
        with self.assertRaises(pr._ErroWebSocket):
            pr._handshake(ws)

    def test_consumir_aplica_eventos(self):
        evento = {
            "type": "event",
            "event": {
                "event_type": "state_changed",
                "data": {"entity_id": "binary_sensor.porta_sala", "new_state": {"state": "on"}},
            },
        }
        # O loop só termina quando a conexão cai: o número aplicado vem do contador.
        with self.assertRaises(pr._ErroWebSocket):
            pr._consumir(FakeWS([evento, evento]))
        self.assertEqual(pr.status()["events"], 2)
        self.assertEqual(pr.entity_snapshot("binary_sensor.porta_sala")["state"], "on")

    def test_consumir_ignora_lixo(self):
        evento = {
            "type": "event",
            "event": {
                "event_type": "state_changed",
                "data": {"entity_id": "binary_sensor.porta_sala", "new_state": {"state": "off"}},
            },
        }
        with self.assertRaises(pr._ErroWebSocket):
            pr._consumir(FakeWS(["não é json", {"type": "result"}, evento]))
        self.assertEqual(pr.status()["events"], 1)

    def test_consumir_levanta_quando_cai(self):
        with self.assertRaises(pr._ErroWebSocket):
            pr._consumir(FakeWS([]))

    def test_consumir_para_com_evento(self):
        import threading

        stop = threading.Event()
        stop.set()
        self.assertEqual(pr._consumir(FakeWS([]), stop=stop), 0)


class LoopsTestCase(BaseProactive):
    """Os dois laços de verdade (WebSocket e tique), com transporte falso."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(pr, "HA_TOKEN", "token-de-teste")
        patcher.start()
        self.addCleanup(patcher.stop)
        url_patcher = patch.object(pr.home_assistant, "websocket_url", return_value="ws://fake/api/websocket")
        url_patcher.start()
        self.addCleanup(url_patcher.stop)

    def _fakesocket(self, mensagens):
        modulo = type("FakeModulo", (), {})()
        modulo.create_connection = lambda *a, **k: FakeWS(mensagens)
        return modulo

    def test_loop_websocket_aplica_evento_e_marca_conectado(self):
        import threading

        evento = {
            "type": "event",
            "event": {
                "event_type": "state_changed",
                "data": {"entity_id": "binary_sensor.porta_sala", "new_state": {"state": "on"}},
            },
        }
        mensagens = [{"type": "auth_required"}, {"type": "auth_ok"}, {"success": True}, evento]
        stop = threading.Event()
        fake = self._fakesocket(mensagens)

        def _para_quando_aplicar(_segundos=None):
            # Depois do evento, a conexão cai; o laço tentaria reconectar — paramos aqui.
            stop.set()

        original_ingest = pr.ingest_state

        def _ingest_e_para(entity_id, snapshot, **kw):
            resultado = original_ingest(entity_id, snapshot, **kw)
            _para_quando_aplicar()
            return resultado

        with patch.object(pr, "websocket", fake), patch.object(
            pr, "ingest_state", _ingest_e_para
        ), patch.object(pr, "_semear_cache", return_value=0), patch.object(pr, "stop", lambda: None):
            pr._estado.update(transport="websocket", connected=False)
            pr._loop_websocket(stop)

        self.assertEqual(pr.entity_snapshot("binary_sensor.porta_sala")["state"], "on")
        self.assertFalse(pr.status()["connected"])  # caiu e o laço saiu

    def test_loop_websocket_registra_falha_e_nao_derruba(self):
        import threading

        modulo = type("FakeModulo", (), {})()
        modulo.create_connection = lambda *a, **k: (_ for _ in ()).throw(OSError("recusado"))
        stop = threading.Event()

        original_wait = stop.wait
        stop.wait = lambda _s=None: (stop.set(), original_wait(0))[1]

        with patch.object(pr, "websocket", modulo), patch.object(
            pr, "_semear_cache", return_value=0
        ), self.assertLogs("refatored.proactive", level="WARNING") as logs:
            pr._loop_websocket(stop)

        self.assertIn("reconecto", logs.output[0])
        self.assertIn("recusado", pr.status()["last_error"])

    def test_loop_tick_sem_websocket_rele_por_rest(self):
        import threading

        stop = threading.Event()
        chamadas = {"n": 0}
        original_wait = stop.wait
        stop.wait = lambda _s=None: (chamadas.__setitem__("n", chamadas["n"] + 1), stop.set(), original_wait(0))[1]

        with patch.object(pr.home_assistant, "read_entity_state", return_value=SNAP_PORTA_ON) as leitura:
            pr._loop_tick(stop)

        self.assertGreaterEqual(leitura.call_count, 2)
        self.assertIsNotNone(pr.status()["last_tick"])


class FakeWS:
    """WebSocket de mentira: entrega mensagens na ordem e guarda o que foi enviado."""

    def __init__(self, recebidas):
        self._recebidas = list(recebidas)
        self.enviados = []

    def recv(self):
        if not self._recebidas:
            return ""
        return json.dumps(self._recebidas.pop(0))

    def send(self, dados):
        self.enviados.append(dados)

    def close(self):
        pass


class CicloDeVidaTestCase(BaseProactive):
    def test_start_desligado(self):
        with patch.object(pr, "ENABLED", False), self.assertLogs(
            "refatored.proactive", level="INFO"
        ) as logs:
            self.assertFalse(pr.start())
        self.assertIn("desligados", logs.output[0])

    def test_start_sem_credenciais(self):
        with patch.object(pr, "HA_TOKEN", ""), patch.object(pr, "HA_URL", ""), self.assertLogs(
            "refatored.proactive", level="WARNING"
        ) as logs:
            self.assertFalse(pr.start())
        self.assertIn("HA_URL", logs.output[0])

    def test_start_sobe_threads_e_para(self):
        with patch.object(pr, "HA_TOKEN", "tok"), patch.object(pr, "HA_URL", "http://localhost:8123"), patch.object(
            pr, "websocket", FakeWS([])
        ), patch.object(pr, "_loop_websocket", lambda stop: stop.wait(5)), patch.object(
            pr, "_loop_tick", lambda stop: stop.wait(5)
        ):
            self.assertTrue(pr.start())
            self.assertTrue(pr.status()["running"])
            self.assertTrue(pr.stop())
        self.assertFalse(pr.status()["running"])

    def test_start_sem_websocket_cai_para_polling(self):
        with patch.object(pr, "HA_TOKEN", "tok"), patch.object(pr, "HA_URL", "http://localhost:8123"), patch.object(
            pr, "websocket", None
        ), patch.object(pr, "_loop_websocket", lambda stop: stop.wait(5)), patch.object(
            pr, "_loop_tick", lambda stop: stop.wait(5)
        ), self.assertLogs("refatored.proactive", level="WARNING") as logs:
            self.assertTrue(pr.start())
            self.assertEqual(pr.status()["transport"], "polling")
        self.assertIn("contingência", logs.output[0])

    def test_stop_sem_start(self):
        self.assertFalse(pr.stop())

    def test_status_conta_ligadas(self):
        info = pr.status()
        self.assertEqual(info["rules"], 3)
        self.assertEqual(info["rules_enabled"], 2)  # forno vem desligado do arquivo


class OverrideTestCase(BaseProactive):
    def test_desligar_por_override(self):
        self.assertTrue(pr.set_enabled("porta-aberta", False))
        self.assertEqual(pr.status()["rules_enabled"], 1)
        resultado = pr.evaluate_rule("porta-aberta", now=AGORA, snapshot=SNAP_PORTA_ON)
        self.assertEqual(resultado["reason"], "desligada")

    def test_override_sobrevive_a_recarga_do_arquivo(self):
        pr.set_enabled("porta-aberta", False)
        pr.rules(force=True)
        self.assertEqual(pr.evaluate_rule("porta-aberta", now=AGORA)["reason"], "desligada")

    def test_ligar_regra_que_vem_desligada(self):
        pr.set_enabled("forno-quente", True)
        self.assertEqual(pr.status()["rules_enabled"], 3)

    def test_desligar_zera_since(self):
        pr.evaluate_rule("porta-aberta", now=AGORA, snapshot=SNAP_PORTA_ON)
        pr.set_enabled("porta-aberta", False)
        self.assertIsNone(pr._load_state("porta-aberta", "binary_sensor.porta_sala")["since"])

    def test_regra_inexistente(self):
        self.assertFalse(pr.set_enabled("nao-existe", True))


class VozTestCase(BaseProactive):
    def test_lista(self):
        fala = pr.parse_proactive_local("quais avisos estão ligados")
        self.assertIn("3 avisos configurados", fala)
        self.assertIn("porta da sala", fala)

    def test_lista_curta(self):
        fala = pr.parse_proactive_local("meus avisos")
        self.assertIn("2 ligado", fala)

    def test_testar(self):
        with patch.object(pr, "entity_snapshot", return_value=SNAP_PORTA_ON):
            fala = pr.parse_proactive_local("testa o aviso da porta")
        self.assertIn("porta da sala", fala)
        self.assertIn("faltam", fala)

    def test_testar_sem_leitura(self):
        with patch.object(pr, "entity_snapshot", return_value=None):
            fala = pr.parse_proactive_local("testa o aviso da porta")
        self.assertIn("Não consegui ler", fala)
        self.assertIn("binary_sensor.porta_sala", fala)
        self.assertIn("porta da sala", fala)
        self.assertNotIn("{nome}", fala)

    def test_testar_explica_falta_do_pico(self):
        with patch.object(pr, "entity_snapshot", return_value=SNAP_LAVANDERIA_PARADA):
            fala = pr.parse_proactive_local("testa o aviso da máquina")
        self.assertIn("ainda não passou de 50", fala)
        self.assertIn("não ligou", fala)

    def test_testar_condicao_falsa(self):
        with patch.object(pr, "entity_snapshot", return_value=SNAP_PORTA_OFF):
            fala = pr.parse_proactive_local("testa o aviso da porta")
        self.assertIn("não dispararia", fala)

    def test_testar_regra_desligada(self):
        fala = pr.parse_proactive_local("testa o aviso do forno")
        self.assertIn("desligado", fala)

    def test_testar_inexistente(self):
        self.assertIsInstance(pr.parse_proactive_local("testa o aviso da geladeira"), SpokenError)

    def test_desligar(self):
        fala = pr.parse_proactive_local("desliga o aviso da máquina")
        self.assertIn("desliguei o aviso máquina de lavar", fala)
        self.assertEqual(pr.status()["rules_enabled"], 1)

    def test_ligar(self):
        fala = pr.parse_proactive_local("ativa o aviso do forno")
        self.assertIn("liguei o aviso forno", fala)

    def test_acionar_sem_alvo(self):
        fala = pr.parse_proactive_local("desliga o aviso")
        self.assertIn("De qual aviso", fala)

    def test_nao_sequestra_luz(self):
        self.assertIsNone(pr.parse_proactive_local("desliga a luz da sala"))

    def test_nao_sequestra_timers(self):
        self.assertIsNone(pr.parse_proactive_local("cancela os timers"))

    def test_desligado_por_env(self):
        with patch.object(pr, "ENABLED", False):
            self.assertIsNone(pr.parse_proactive_local("quais avisos estão ligados"))

    def test_frase_vazia(self):
        self.assertIsNone(pr.parse_proactive_local(""))

    def test_lista_vazia(self):
        pr.RULES_FILE = self.tmp / "vazio.json"
        pr.rules(force=True)
        self.assertIn("nenhum aviso", pr.list_rules_message())


class TelegramTestCase(BaseProactive):
    def setUp(self):
        super().setUp()
        from refatored import telegram_bot

        self.bot = telegram_bot
        pr.register_telegram_commands()

    def _cmd(self, args=""):
        return self.bot._command_handlers["avisos"]("chat-1", args, {})

    def test_lista(self):
        self.assertIn("3 avisos configurados", self._cmd())

    def test_desligar(self):
        self.assertIn("desligado", self._cmd("off máquina"))
        self.assertEqual(pr.status()["rules_enabled"], 1)

    def test_ligar(self):
        self.assertIn("ligado", self._cmd("on forno"))

    def test_testar(self):
        with patch.object(pr, "entity_snapshot", return_value=SNAP_PORTA_ON):
            self.assertIn("porta da sala", self._cmd("testar porta"))

    def test_testar_sem_alvo(self):
        self.assertIn("/avisos testar", self._cmd("testar"))

    def test_alvo_inexistente(self):
        self.assertIn("Não achei", self._cmd("off geladeira"))

    def test_acao_desconhecida(self):
        self.assertIn("/avisos", self._cmd("xyz"))

    def test_registro_idempotente(self):
        pr.register_telegram_commands()
        pr.register_telegram_commands()
        self.assertIn("avisos", self.bot._command_handlers)

    def test_linha_de_status(self):
        linha = pr.status_line()
        self.assertIn("Avisos proativos", linha)
        self.assertIn("2 ligado", linha)

    def test_linha_de_status_desligado(self):
        with patch.object(pr, "ENABLED", False):
            self.assertIn("desligados", pr.status_line())


class MensagensTestCase(BaseProactive):
    def test_descrever_state(self):
        fala = pr._descrever(pr.rules()["porta-aberta"], True)
        self.assertIn("estiver em on", fala)
        self.assertIn("10 minuto", fala)

    def test_descrever_above(self):
        fala = pr._descrever(pr.rules()["forno-quente"], False)
        self.assertIn("acima de 220", fala)
        self.assertIn("desligado", fala)

    def test_numero_falado(self):
        self.assertEqual(pr._numero_falado(5.0), "5")
        self.assertEqual(pr._numero_falado(2.5), "2,5")
        self.assertEqual(pr._numero_falado(None), "?")

    def test_lista_com_muitas_regras(self):
        muitas = {"rules": {}}
        for i in range(6):
            muitas["rules"][f"r{i}"] = {
                "name": f"regra {i}",
                "entity_id": f"sensor.x{i}",
                "condition": {"type": "state", "is": "on"},
                "message": "oi",
            }
        self.escrever(muitas)
        self.assertIn("e mais 2", pr.list_rules_message())


if __name__ == "__main__":
    unittest.main()
