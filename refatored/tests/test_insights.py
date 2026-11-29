"""Insights da casa (#8, F4.2): aritmética, períodos, frases, parser e cache.

Nada de rede: estatística e histórico são injetados. O que se testa aqui é o que a spec
chama de "cálculo determinístico em Python" — se um número sai errado, ele sai errado
para o usuário com voz de certeza.
"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from refatored import insights as ins
from refatored import storage
from refatored.command_result import SpokenError
from refatored.storage import LOCAL_TZ

REGISTRO = {
    "energy_sensors": {"casa": "sensor.energia_casa_kwh"},
    "power_sensors": {"ar-condicionado": "sensor.potencia_ar", "geladeira": "sensor.potencia_geladeira"},
    "door_sensors": {"porta da frente": "binary_sensor.porta_frente"},
    "on_off_entities": {"ar-condicionado": "climate.ar_quarto"},
    "high_power_watts": 500,
}

INICIO = datetime(2026, 11, 27, 0, 0, tzinfo=LOCAL_TZ)
FIM = datetime(2026, 11, 27, 12, 0, tzinfo=LOCAL_TZ)


class BaseInsights(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

        self._db_original = storage.STATE_DB_PATH
        storage.STATE_DB_PATH = self.tmp / "state.db"
        storage.migrate()

        self._arquivo_original = ins.REGISTRY_FILE
        self.registro = self.tmp / "home_insights.json"
        self.registro.write_text(json.dumps(REGISTRO), encoding="utf-8")
        ins.REGISTRY_FILE = self.registro
        ins.registry(force=True)
        ins._ultima.update(tipo=None, quando=0.0, detalhe={})
        self.addCleanup(self._limpar)

    def _limpar(self):
        ins.clear_cache()
        ins.REGISTRY_FILE = self._arquivo_original
        ins.registry(force=True)
        storage.STATE_DB_PATH = self._db_original
        self._tmp.cleanup()


# ============================================================== REGISTRO
class RegistroTestCase(BaseInsights):
    def test_carrega_blocos(self):
        r = ins.registry()
        self.assertEqual(r["energy"]["casa"], "sensor.energia_casa_kwh")
        self.assertEqual(r["high_power_watts"], 500.0)

    def test_arquivo_ausente(self):
        ins.REGISTRY_FILE = self.tmp / "nao.json"
        with self.assertLogs("refatored.insights", level="INFO"):
            r = ins.load_registry()
        self.assertEqual(r["energy"], {})
        self.assertEqual(r["high_power_watts"], ins.DEFAULT_HIGH_POWER_WATTS)

    def test_json_invalido(self):
        self.registro.write_text("{ nope", encoding="utf-8")
        with self.assertLogs("refatored.insights", level="WARNING"):
            self.assertEqual(ins.load_registry(self.registro)["energy"], {})

    def test_bloco_que_nao_e_objeto(self):
        self.registro.write_text(json.dumps({"energy_sensors": ["sensor.x"]}), encoding="utf-8")
        with self.assertLogs("refatored.insights", level="WARNING"):
            self.assertEqual(ins.load_registry(self.registro)["energy"], {})

    def test_entity_id_vazio(self):
        self.registro.write_text(json.dumps({"energy_sensors": {"casa": "  "}}), encoding="utf-8")
        with self.assertLogs("refatored.insights", level="WARNING"):
            self.assertEqual(ins.load_registry(self.registro)["energy"], {})

    def test_entity_id_com_espaco_ou_barra(self):
        self.registro.write_text(
            json.dumps({"energy_sensors": {"a": "sensor a", "b": "sensor/b"}}), encoding="utf-8"
        )
        with self.assertLogs("refatored.insights", level="WARNING"):
            self.assertEqual(ins.load_registry(self.registro)["energy"], {})

    def test_high_power_invalido(self):
        self.registro.write_text(json.dumps({"high_power_watts": "muitos"}), encoding="utf-8")
        with self.assertLogs("refatored.insights", level="WARNING"):
            self.assertEqual(
                ins.load_registry(self.registro)["high_power_watts"], ins.DEFAULT_HIGH_POWER_WATTS
            )

    def test_resolve_por_nome_entity_e_trecho(self):
        self.assertEqual(ins._entity_for("energy", "casa"), "sensor.energia_casa_kwh")
        self.assertEqual(ins._entity_for("energy", "sensor.energia_casa_kwh"), "sensor.energia_casa_kwh")
        self.assertEqual(ins._entity_for("power", "geladeira"), "sensor.potencia_geladeira")

    def test_resolve_nao_chuta(self):
        self.assertIsNone(ins._entity_for("energy", "oficina"))
        self.assertIsNone(ins._entity_for("energy", ""))


# ============================================================== PERÍODOS
class PeriodosTestCase(BaseInsights):
    def test_hoje_comeca_a_meia_noite_local(self):
        inicio, fim = ins.hoje()
        self.assertEqual((inicio.hour, inicio.minute, inicio.second), (0, 0, 0))
        self.assertEqual(inicio.tzinfo, LOCAL_TZ)
        self.assertGreaterEqual(fim, inicio)

    def test_ontem_tem_24_horas(self):
        inicio, fim = ins.ontem()
        self.assertEqual(fim - inicio, timedelta(days=1))

    def test_mesmo_horario_ontem_dura_o_que_hoje(self):
        inicio, fim = ins.mesmo_horario_ontem()
        inicio_hoje, agora = ins.hoje()
        self.assertAlmostEqual((fim - inicio).total_seconds(), (agora - inicio_hoje).total_seconds(), 1)

    def test_periodo_falado(self):
        self.assertEqual(ins._periodo_falado(*ins.hoje()), "hoje")
        inicio, _ = ins.ontem()
        self.assertEqual(ins._periodo_falado(inicio, inicio + timedelta(hours=1)), "ontem")

    def test_fuso_tem_hora_inteira(self):
        self.assertTrue(ins._offset_em_horas_inteiras())


# ============================================================== ARITMÉTICA
class SomaTestcase(BaseInsights):
    def _buckets(self, valores, base=INICIO):
        return [
            {"start": int((base + timedelta(hours=i)).timestamp() * 1000), "change": v}
            for i, v in enumerate(valores)
        ]

    def test_soma_simples(self):
        soma = ins.soma_consumo(self._buckets([0.5, 0.75, 0.25]), INICIO, INICIO + timedelta(hours=3))
        self.assertAlmostEqual(soma["kwh"], 1.5)
        self.assertTrue(soma["exato"])

    def test_bucket_antes_do_inicio_e_descartado(self):
        buckets = self._buckets([99.0], base=INICIO - timedelta(hours=1)) + self._buckets([1.0])
        self.assertAlmostEqual(ins.soma_consumo(buckets, INICIO, INICIO + timedelta(hours=2))["kwh"], 1.0)

    def test_bucket_depois_do_fim_e_descartado(self):
        buckets = self._buckets([1.0]) + self._buckets([50.0], base=INICIO + timedelta(hours=5))
        self.assertAlmostEqual(ins.soma_consumo(buckets, INICIO, INICIO + timedelta(hours=2))["kwh"], 1.0)

    def test_change_nulo_nao_quebra(self):
        soma = ins.soma_consumo(self._buckets([0.5, None, 0.5]), INICIO, INICIO + timedelta(hours=3))
        self.assertAlmostEqual(soma["kwh"], 1.0)
        self.assertEqual(soma["buckets"], 3)
        self.assertEqual(soma["usados"], 2)

    def test_bucket_malformado(self):
        self.assertAlmostEqual(
            ins.soma_consumo([{"start": "nada", "change": 9}, {"change": 9}, "lixo"], INICIO, FIM)["kwh"],
            0.0,
        )

    def test_start_em_iso_tambem_vale(self):
        buckets = [{"start": INICIO.astimezone(timezone.utc).isoformat(), "change": 2.5}]
        self.assertAlmostEqual(ins.soma_consumo(buckets, INICIO, FIM)["kwh"], 2.5)

    def test_lista_vazia(self):
        self.assertEqual(ins.soma_consumo([], INICIO, FIM)["kwh"], 0)

    def test_arredonda_tres_casas(self):
        self.assertEqual(ins.soma_consumo(self._buckets([0.1111, 0.2222]), INICIO, FIM)["kwh"], 0.333)

    def test_reset_de_medidor_chega_como_change_positivo(self):
        # O `recorder` já resolve o reset: depois do reset o change da hora seguinte é o
        # consumo real, não um número negativo gigante.
        soma = ins.soma_consumo(self._buckets([0.4, 0.0, 0.3]), INICIO, INICIO + timedelta(hours=3))
        self.assertAlmostEqual(soma["kwh"], 0.7)


class ConsumoEnergiaTestCase(BaseInsights):
    def test_caminho_feliz(self):
        dados = {"sensor.energia_casa_kwh": [
            {"start": int(INICIO.timestamp() * 1000), "change": 1.0},
            {"start": int((INICIO + timedelta(hours=1)).timestamp() * 1000), "change": 2.0},
        ]}
        with patch.object(ins, "statistics", return_value=dados):
            consumo, erro = ins.consumo_energia("casa", INICIO, INICIO + timedelta(hours=2))
        self.assertIsNone(erro)
        self.assertAlmostEqual(consumo["kwh"], 3.0)
        self.assertEqual(consumo["entity_id"], "sensor.energia_casa_kwh")

    def test_pede_unidade_em_kwh(self):
        with patch.object(ins, "statistics", return_value={"sensor.energia_casa_kwh": []}) as stats:
            ins.consumo_energia("casa", INICIO, FIM)
        self.assertEqual(stats.call_args.kwargs["units"], {"energy": "kWh"})

    def test_ha_fora_do_ar(self):
        with patch.object(ins, "statistics", return_value=None):
            consumo, erro = ins.consumo_energia("casa", INICIO, FIM)
        self.assertIsNone(consumo)
        self.assertIn("Não consegui falar com o Home Assistant", erro)

    def test_sensor_sem_estatistica(self):
        # Chave ausente/vazia = sensor sem state_class: isso NÃO é consumo zero.
        with patch.object(ins, "statistics", return_value={}):
            consumo, erro = ins.consumo_energia("casa", INICIO, FIM)
        self.assertIsNone(consumo)
        self.assertIn("estatística de longo prazo", erro)
        self.assertIn("state_class", erro)

    def test_alvo_desconhecido_lista_o_que_tem(self):
        consumo, erro = ins.consumo_energia("oficina", INICIO, FIM)
        self.assertIsNone(consumo)
        self.assertIn("casa", erro)

    def test_sem_sensores_cadastrados(self):
        ins.REGISTRY_FILE = self.tmp / "vazio.json"
        ins.registry(force=True)
        _, erro = ins.consumo_energia("casa", INICIO, FIM)
        self.assertIn("nenhum sensor de energia", erro)

    def test_cache_evita_segunda_consulta(self):
        dados = {"sensor.energia_casa_kwh": [{"start": int(INICIO.timestamp() * 1000), "change": 1.0}]}
        with patch.object(ins, "statistics", return_value=dados) as stats:
            primeiro, _ = ins.consumo_energia("casa", INICIO, FIM)
            segundo, _ = ins.consumo_energia("casa", INICIO, FIM)
        self.assertEqual(stats.call_count, 1)
        self.assertEqual(primeiro["kwh"], segundo["kwh"])

    def test_cache_desligado_por_ttl_zero(self):
        dados = {"sensor.energia_casa_kwh": [{"start": int(INICIO.timestamp() * 1000), "change": 1.0}]}
        with patch.object(ins, "statistics", return_value=dados) as stats, patch.object(
            ins, "CACHE_ENERGY_MIN", 0
        ):
            ins.consumo_energia("casa", INICIO, FIM)
            ins.consumo_energia("casa", INICIO, FIM)
        self.assertEqual(stats.call_count, 2)

    def test_cache_corrompido_nao_explode(self):
        ins._cache_put("energia:sensor.energia_casa_kwh:%s:%s" % (INICIO.isoformat(), FIM.isoformat()), None)
        dados = {"sensor.energia_casa_kwh": [{"start": int(INICIO.timestamp() * 1000), "change": 1.0}]}
        with patch.object(ins, "statistics", return_value=dados):
            consumo, erro = ins.consumo_energia("casa", INICIO, FIM)
        self.assertIsNone(erro)
        self.assertEqual(consumo["kwh"], 1.0)


# ============================================================== HISTÓRICO
def _amostras(*pares):
    """`(offset_minutos, estado)` → amostras no formato que o módulo consome."""
    return [
        {"state": estado, "when": (INICIO + timedelta(minutes=minutos)).astimezone(timezone.utc).isoformat()}
        for minutos, estado in pares
    ]


class DuracaoTestCase(BaseInsights):
    def _duracao(self, amostras, inicio=INICIO, fim=FIM):
        with patch.object(ins.home_assistant, "history_period", return_value=amostras):
            return ins.duracao_ligado("ar-condicionado", inicio, fim)

    def test_ligado_o_periodo_inteiro(self):
        dados, erro = self._duracao(_amostras((0, "on")))
        self.assertIsNone(erro)
        self.assertEqual(dados["segundos"], 12 * 3600)

    def test_ligou_no_meio(self):
        dados, _ = self._duracao(_amostras((0, "off"), (120, "on")))
        self.assertEqual(dados["segundos"], 10 * 3600)

    def test_varias_faixas(self):
        dados, _ = self._duracao(
            _amostras((0, "on"), (60, "off"), (180, "on"), (240, "off"))
        )
        self.assertEqual(dados["segundos"], 2 * 3600)

    def test_estado_antes_do_periodo_conta(self):
        dados, _ = self._duracao(_amostras((-60, "on"), (60, "off")))
        self.assertEqual(dados["segundos"], 3600)

    def test_nunca_ligou(self):
        dados, _ = self._duracao(_amostras((0, "off"), (600, "off")))
        self.assertEqual(dados["segundos"], 0)

    def test_sem_historico(self):
        dados, erro = self._duracao([])
        self.assertIsNone(dados)
        self.assertIn("nenhum registro", erro)

    def test_ha_fora_do_ar(self):
        with patch.object(ins.home_assistant, "history_period", return_value=None):
            dados, erro = ins.duracao_ligado("ar-condicionado", INICIO, FIM)
        self.assertIsNone(dados)
        self.assertIn("Não consegui ler o histórico", erro)

    def test_amostra_sem_horario_e_ignorada(self):
        amostras = _amostras((0, "on")) + [{"state": "off", "when": "nada"}]
        dados, _ = self._duracao(amostras)
        self.assertEqual(dados["segundos"], 12 * 3600)

    def test_alvo_desconhecido(self):
        dados, erro = ins.duracao_ligado("micro-ondas", INICIO, FIM)
        self.assertIsNone(dados)
        self.assertIn("Não achei", erro)

    def test_cobertura_parcial_marcada(self):
        dados, _ = self._duracao(_amostras((600, "on")))
        self.assertLess(dados["cobertura"], 0.9)


class TransicoesTestCase(BaseInsights):
    def _transicoes(self, amostras, inicio=INICIO, fim=FIM):
        with patch.object(ins.home_assistant, "history_period", return_value=amostras):
            return ins.transicoes_para_ligado("porta da frente", inicio, fim)

    def test_duas_aberturas(self):
        dados, erro = self._transicoes(_amostras((0, "off"), (60, "on"), (120, "off"), (180, "on")))
        self.assertIsNone(erro)
        self.assertEqual(dados["aberturas"], 2)
        self.assertEqual(dados["horarios"][0].hour, 1)
        self.assertEqual(dados["horarios"][1].hour, 3)

    def test_nenhuma(self):
        dados, _ = self._transicoes(_amostras((0, "off"), (60, "off")))
        self.assertEqual(dados["aberturas"], 0)

    def test_nao_conta_duas_vezes_o_mesmo_estado(self):
        dados, _ = self._transicoes(_amostras((0, "off"), (60, "on"), (90, "on")))
        self.assertEqual(dados["aberturas"], 1)

    def test_ja_aberta_no_inicio_nao_e_abertura(self):
        dados, _ = self._transicoes(_amostras((-30, "on"), (60, "off"), (120, "on")))
        self.assertEqual(dados["aberturas"], 1)

    def test_abertura_no_fim_do_periodo_e_ignorada(self):
        dados, _ = self._transicoes(_amostras((0, "off"), (13 * 60, "on")))
        self.assertEqual(dados["aberturas"], 0)

    def test_sem_portas_cadastradas(self):
        ins.REGISTRY_FILE = self.tmp / "vazio.json"
        ins.registry(force=True)
        _, erro = ins.transicoes_para_ligado("porta da frente", INICIO, FIM)
        self.assertIn("nenhuma porta", erro)


class PotenciaTestCase(BaseInsights):
    def test_acima_do_limiar(self):
        estados = {
            "sensor.potencia_ar": {"state": "1240", "attributes": {"unit_of_measurement": "W"}},
            "sensor.potencia_geladeira": {"state": "80", "attributes": {}},
        }
        with patch.object(ins.home_assistant, "fetch_all_states", return_value=estados):
            altos, erro = ins.potencia_agora()
        self.assertIsNone(erro)
        self.assertEqual([a["nome"] for a in altos], ["ar-condicionado"])

    def test_ordena_do_maior_para_o_menor(self):
        estados = {
            "sensor.potencia_ar": {"state": "600", "attributes": {}},
            "sensor.potencia_geladeira": {"state": "900", "attributes": {}},
        }
        with patch.object(ins.home_assistant, "fetch_all_states", return_value=estados):
            altos, _ = ins.potencia_agora()
        self.assertEqual([a["nome"] for a in altos], ["geladeira", "ar-condicionado"])

    def test_nada_acima(self):
        estados = {"sensor.potencia_ar": {"state": "10", "attributes": {}}}
        with patch.object(ins.home_assistant, "fetch_all_states", return_value=estados):
            self.assertEqual(ins.potencia_agora()[0], [])

    def test_kw_convertido(self):
        estados = {"sensor.potencia_ar": {"state": "1.5", "attributes": {"unit_of_measurement": "kW"}}}
        with patch.object(ins.home_assistant, "fetch_all_states", return_value=estados):
            altos, _ = ins.potencia_agora()
        self.assertEqual(altos[0]["watts"], 1500)

    def test_sensor_nao_numerico(self):
        estados = {"sensor.potencia_ar": {"state": "unavailable", "attributes": {}}}
        with patch.object(ins.home_assistant, "fetch_all_states", return_value=estados):
            self.assertEqual(ins.potencia_agora()[0], [])

    def test_sensor_ausente_no_snapshot(self):
        with patch.object(ins.home_assistant, "fetch_all_states", return_value={}):
            self.assertEqual(ins.potencia_agora()[0], [])

    def test_ha_fora_do_ar(self):
        with patch.object(ins.home_assistant, "fetch_all_states", return_value=None):
            _, erro = ins.potencia_agora()
        self.assertIn("Não consegui consultar", erro)


# ============================================================== FRASES
class FrasesTestCase(BaseInsights):
    def test_kwh(self):
        self.assertEqual(ins.falar_kwh(4.2), "4,2 kWh")
        self.assertEqual(ins.falar_kwh(10.0), "10 kWh")
        self.assertEqual(ins.falar_kwh(0.05), "0,1 kWh")

    def test_horario(self):
        self.assertEqual(ins.falar_horario(datetime(2026, 11, 27, 0, 5, tzinfo=LOCAL_TZ)), "0h05")
        self.assertEqual(ins.falar_horario(datetime(2026, 11, 27, 23, 59, tzinfo=LOCAL_TZ)), "23h59")

    def test_duracao(self):
        self.assertEqual(ins.falar_duracao(5 * 3600 + 20 * 60), "5 horas e 20 minutos")
        self.assertEqual(ins.falar_duracao(3600), "1 hora")
        self.assertEqual(ins.falar_duracao(120), "2 minutos")
        self.assertEqual(ins.falar_duracao(30), "menos de um minuto")

    def test_energia(self):
        self.assertIn("consumo de casa foi de 4,2 kWh", ins.frase_energia("casa", INICIO, FIM, {"kwh": 4.2, "exato": True}))

    def test_energia_zero(self):
        self.assertIn("não registrei consumo", ins.frase_energia("casa", INICIO, FIM, {"kwh": 0, "exato": True}))

    def test_energia_aproximada(self):
        fala = ins.frase_energia("casa", INICIO, FIM, {"kwh": 4.2, "exato": False})
        self.assertIn("mais ou menos", fala)

    def test_comparacao_abaixo(self):
        fala = ins.frase_comparacao("casa", {"kwh": 3.1}, {"kwh": 3.5})
        self.assertIn("11% abaixo", fala)
        self.assertIn("3,1 kWh contra 3,5 kWh", fala)

    def test_comparacao_acima(self):
        self.assertIn("acima", ins.frase_comparacao("casa", {"kwh": 5.0}, {"kwh": 2.0}))

    def test_comparacao_igual(self):
        self.assertIn("Praticamente igual", ins.frase_comparacao("casa", {"kwh": 3.5}, {"kwh": 3.5}))

    def test_comparacao_ontem_zero(self):
        fala = ins.frase_comparacao("casa", {"kwh": 1.0}, {"kwh": 0.0})
        self.assertIn("não havia registro", fala)

    def test_comparacao_ambos_zero(self):
        self.assertIn(
            "Nem hoje nem ontem", ins.frase_comparacao("casa", {"kwh": 0}, {"kwh": 0})
        )

    def test_potencia_frase(self):
        fala = ins.frase_potencia([{"nome": "ar-condicionado", "watts": 1240}])
        self.assertIn("1.240 watts", fala)

    def test_potencia_varios(self):
        fala = ins.frase_potencia(
            [{"nome": "ar-condicionado", "watts": 1240}, {"nome": "geladeira", "watts": 600}]
        )
        self.assertIn("Também acima do limiar: geladeira", fala)

    def test_potencia_nada(self):
        self.assertIn("nada acima de 500 watts", ins.frase_potencia([]))

    def test_transicoes_uma(self):
        horarios = [datetime(2026, 11, 27, 7, 12, tzinfo=LOCAL_TZ)]
        self.assertIn("abriu uma vez, às 7h12", ins.frase_transicoes("porta da frente", INICIO, {"horarios": horarios}))

    def test_transicoes_varias(self):
        horarios = [
            datetime(2026, 11, 27, 7, 12, tzinfo=LOCAL_TZ),
            datetime(2026, 11, 27, 15, 40, tzinfo=LOCAL_TZ),
        ]
        fala = ins.frase_transicoes("porta da frente", INICIO, {"horarios": horarios})
        self.assertIn("abriu 2 vezes", fala)
        self.assertIn("A última foi às 15h40", fala)

    def test_transicoes_nenhuma(self):
        self.assertIn("não abriu nenhuma vez", ins.frase_transicoes("porta da frente", INICIO, {"horarios": []}))

    def test_duracao_frase(self):
        fala = ins.frase_duracao("ar-condicionado", INICIO, {"segundos": 5 * 3600, "cobertura": 1.0})
        self.assertIn("ficou ligado 5 horas", fala)

    def test_duracao_zero(self):
        self.assertIn("não ficou ligado", ins.frase_duracao("ar-condicionado", INICIO, {"segundos": 0}))

    def test_duracao_cobertura_baixa_avisa(self):
        fala = ins.frase_duracao("ar-condicionado", INICIO, {"segundos": 600, "cobertura": 0.5})
        self.assertIn("com base nas leituras que tenho", fala)


# ============================================================== LLM
class RedigirTestCase(BaseInsights):
    def test_desligado_devolve_o_template(self):
        with patch.object(ins, "LLM_PHRASING", False):
            self.assertEqual(ins.redigir("Hoje foram 4,2 kWh."), "Hoje foram 4,2 kWh.")

    def test_ligado_usa_a_llm(self):
        with patch.object(ins, "LLM_PHRASING", True), patch(
            "refatored.intent_router.chamar_modelo", return_value="Hoje deu 4,2 kWh, viu?"
        ):
            self.assertEqual(ins.redigir("Hoje foram 4,2 kWh."), "Hoje deu 4,2 kWh, viu?")

    def test_numero_sumido_volta_ao_template(self):
        with patch.object(ins, "LLM_PHRASING", True), patch(
            "refatored.intent_router.chamar_modelo", return_value="Hoje gastou bastante."
        ), self.assertLogs("refatored.insights", level="WARNING") as logs:
            self.assertEqual(ins.redigir("Hoje foram 4,2 kWh."), "Hoje foram 4,2 kWh.")
        self.assertIn("4,2", logs.output[0])

    def test_numero_extra_nao_e_bloqueado_mas_numero_trocado_sim(self):
        with patch.object(ins, "LLM_PHRASING", True), patch(
            "refatored.intent_router.chamar_modelo", return_value="Foram 5,2 kWh hoje."
        ):
            self.assertEqual(ins.redigir("Foram 4,2 kWh hoje."), "Foram 4,2 kWh hoje.")

    def test_llm_falhando(self):
        with patch.object(ins, "LLM_PHRASING", True), patch(
            "refatored.intent_router.chamar_modelo", side_effect=RuntimeError("sem rede")
        ):
            self.assertEqual(ins.redigir("Foram 4,2 kWh."), "Foram 4,2 kWh.")

    def test_llm_vazia(self):
        with patch.object(ins, "LLM_PHRASING", True), patch(
            "refatored.intent_router.chamar_modelo", return_value="  "
        ):
            self.assertEqual(ins.redigir("Foram 4,2 kWh."), "Foram 4,2 kWh.")

    def test_llm_verbosa(self):
        with patch.object(ins, "LLM_PHRASING", True), patch(
            "refatored.intent_router.chamar_modelo", return_value="4,2 kWh. " * 40
        ):
            self.assertEqual(ins.redigir("Foram 4,2 kWh."), "Foram 4,2 kWh.")

    def test_numeros_com_virgula_e_ponto(self):
        self.assertEqual(ins._numeros("4.2 e 4,2"), {"4,2"})


# ============================================================== PARSER
class ParserTestCase(BaseInsights):
    def _energia_hoje(self, *_, **__):
        return {"kwh": 4.2, "entity_id": "sensor.energia_casa_kwh", "exato": True}

    def test_energia_hoje(self):
        with patch.object(ins, "consumo_energia", return_value=(self._energia_hoje(), None)):
            fala = ins.parse_insights_local("quanto gastei de energia hoje?")
        self.assertIn("Hoje", fala)
        self.assertIn("4,2 kWh", fala)

    def test_energia_ontem(self):
        with patch.object(ins, "consumo_energia", return_value=({"kwh": 9.8, "exato": True}, None)):
            fala = ins.parse_insights_local("e a energia de ontem?")
        self.assertIn("Ontem", fala)

    def test_comparacao(self):
        # A primeira consulta é a de ontem (mesmo horário); a segunda, a de hoje.
        valores = [({"kwh": 3.5, "exato": True}, None), ({"kwh": 3.1, "exato": True}, None)]
        with patch.object(ins, "consumo_energia", side_effect=valores):
            fala = ins.parse_insights_local("como está o consumo comparado a ontem?")
        self.assertIn("abaixo", fala)

    def test_continuacao_e_ontem(self):
        with patch.object(ins, "consumo_energia", return_value=({"kwh": 4.2, "exato": True}, None)):
            ins.parse_insights_local("quanto gastei de energia hoje")
        with patch.object(ins, "consumo_energia", return_value=({"kwh": 9.8, "exato": True}, None)):
            fala = ins.parse_insights_local("e ontem?")
        self.assertIn("Ontem", fala)

    def test_continuacao_sem_contexto(self):
        self.assertIsNone(ins.parse_insights_local("e ontem?"))

    def test_potencia_agora(self):
        with patch.object(ins, "potencia_agora", return_value=([{"nome": "ar-condicionado", "watts": 1240}], None)):
            fala = ins.parse_insights_local("tem algum aparelho gastando muito agora?")
        self.assertIn("1.240 watts", fala)

    def test_abertura_hoje(self):
        horarios = [datetime(2026, 11, 27, 7, 12, tzinfo=LOCAL_TZ)]
        with patch.object(ins, "transicoes_para_ligado", return_value=({"horarios": horarios}, None)):
            fala = ins.parse_insights_local("que horas a porta da frente abriu hoje?")
        self.assertIn("7h12", fala)

    def test_duracao_ontem(self):
        with patch.object(ins, "duracao_ligado", return_value=({"segundos": 5 * 3600, "cobertura": 1.0}, None)):
            fala = ins.parse_insights_local("o ar-condicionado ficou ligado quanto tempo ontem?")
        self.assertIn("5 horas", fala)

    def test_erro_vira_spokenerror(self):
        with patch.object(ins, "consumo_energia", return_value=(None, "sem estatística")):
            resposta = ins.parse_insights_local("quanto gastei de energia hoje")
        self.assertIsInstance(resposta, SpokenError)
        self.assertIn("sem estatística", resposta)

    def test_frases_de_outros_dominios(self):
        for frase in (
            "toca música",
            "que horas são",
            "quanto é 200 gramas de farinha em xícaras",
            "quais avisos estão ligados",
            "próximo",
            "coloca leite na lista",
            "",
        ):
            self.assertIsNone(ins.parse_insights_local(frase), frase)

    def test_desligado_por_env(self):
        with patch.object(ins, "ENABLED", False):
            self.assertIsNone(ins.parse_insights_local("quanto gastei de energia hoje"))

    def test_alvo_do_registro_reconhecido(self):
        with patch.object(ins, "consumo_energia", return_value=({"kwh": 1.0, "exato": True}, None)) as consumo:
            ins.parse_insights_local("quanto de energia a casa gastou hoje")
        self.assertEqual(consumo.call_args.args[0], "casa")


# ============================================================== INTEGRAÇÃO
class StatusTestCase(BaseInsights):
    def test_status_conta(self):
        info = ins.status()
        self.assertEqual(info["energy"], 1)
        self.assertEqual(info["power"], 2)
        self.assertEqual(info["total"], 5)

    def test_status_line(self):
        self.assertIn("1 energia", ins.status_line())

    def test_status_line_sem_sensores(self):
        ins.REGISTRY_FILE = self.tmp / "vazio.json"
        ins.registry(force=True)
        self.assertIn("nenhum sensor", ins.status_line())

    def test_status_line_desligado(self):
        with patch.object(ins, "ENABLED", False):
            self.assertIn("desligados", ins.status_line())

    def test_start(self):
        with self.assertLogs("refatored.insights", level="INFO") as logs:
            self.assertTrue(ins.start())
        self.assertIn("sensor", logs.output[0])

    def test_start_sem_sensores(self):
        ins.REGISTRY_FILE = self.tmp / "vazio.json"
        ins.registry(force=True)
        with self.assertLogs("refatored.insights", level="INFO") as logs:
            self.assertTrue(ins.start())
        self.assertIn("sem sensores", logs.output[0])

    def test_start_desligado(self):
        with patch.object(ins, "ENABLED", False), self.assertLogs("refatored.insights", level="INFO"):
            self.assertFalse(ins.start())


class TelegramTestCase(BaseInsights):
    def setUp(self):
        super().setUp()
        from refatored import telegram_bot

        self.bot = telegram_bot
        ins.register_telegram_commands()

    def _cmd(self, args=""):
        return self.bot._command_handlers["insights"]("chat", args, {})

    def test_ajuda_sem_argumento(self):
        self.assertIn("/insights", self._cmd())

    def test_pergunta(self):
        with patch.object(ins, "consumo_energia", return_value=({"kwh": 4.2, "exato": True}, None)):
            self.assertIn("4,2 kWh", self._cmd("quanto gastei de energia hoje"))

    def test_pergunta_nao_entendida(self):
        self.assertIn("Não entendi", self._cmd("qual a cor do céu"))

    def test_registro_idempotente(self):
        ins.register_telegram_commands()
        ins.register_telegram_commands()
        self.assertIn("insights", self.bot._command_handlers)


# ============================================================== TRANSPORTE
class TransporteTestCase(BaseInsights):
    """`home_assistant.ws_command` e `history_period` sem rede."""

    class FakeWS:
        def __init__(self, respostas):
            self._respostas = list(respostas)
            self.enviados = []

        def send(self, dados):
            self.enviados.append(json.loads(dados))

        def recv(self):
            if not self._respostas:
                raise RuntimeError("sem resposta")
            return json.dumps(self._respostas.pop(0))

        def close(self):
            pass

    def test_comando_feliz(self):
        from refatored import home_assistant as ha

        ws = self.FakeWS([{"id": 1, "type": "result", "success": True, "result": {"x": []}}])
        self.assertEqual(ha.ws_command(ws, {"type": "x"}), {"x": []})
        self.assertEqual(ws.enviados[0]["id"], 1)

    def test_comando_recusado(self):
        from refatored import home_assistant as ha

        ws = self.FakeWS([
            {"id": 1, "type": "result", "success": False, "error": {"message": "not admin"}}
        ])
        with self.assertRaises(ha.HAWebSocketError) as ctx:
            ha.ws_command(ws, {"type": "x"})
        self.assertIn("not admin", str(ctx.exception))

    def test_ignora_mensagem_de_outro_id(self):
        from refatored import home_assistant as ha

        ws = self.FakeWS([
            {"id": 99, "type": "event"},
            {"id": 1, "type": "result", "success": True, "result": 42},
        ])
        self.assertEqual(ha.ws_command(ws, {"type": "x"}), 42)

    def test_conexao_cai_durante_consulta(self):
        from refatored import home_assistant as ha

        with self.assertRaises(ha.HAWebSocketError) as ctx:
            ha.ws_command(self.FakeWS([]), {"type": "x"})
        self.assertIn("caiu", str(ctx.exception))

    def test_history_period_sem_requests(self):
        from refatored import home_assistant as ha

        with patch.object(ha, "requests", None):
            self.assertIsNone(ha.history_period("sensor.x", INICIO, FIM))

    def test_history_period_resposta_estranha(self):
        from refatored import home_assistant as ha

        with patch.object(ha.requests, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"não": "lista"}
            self.assertIsNone(ha.history_period("sensor.x", INICIO, FIM))

    def test_history_period_achata_e_ordena(self):
        from refatored import home_assistant as ha

        corpo = [[
            {"state": "off", "last_changed": "2026-11-27T03:00:00+00:00"},
            {"state": "on", "last_changed": "2026-11-27T02:00:00+00:00"},
            {"state": "x"},
        ]]
        with patch.object(ha.requests, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = corpo
            amostras = ha.history_period("sensor.x", INICIO, FIM)
        self.assertEqual([a["state"] for a in amostras], ["on", "off"])

    def test_start_utc_iso(self):
        from refatored import home_assistant as ha

        self.assertEqual(ha.start_utc_iso(INICIO), "2026-11-27T03:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
