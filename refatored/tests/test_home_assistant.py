import unittest
from unittest.mock import Mock, patch

from refatored import home_assistant as ha
from refatored import intent_router
from refatored.home_assistant import (
    resolver_comando,
    DEVICE_REGISTRY,
    executar_comando_ha
)

class TestHomeAssistant(unittest.TestCase):

    def test_resolver_comando_valido(self):
        intencao = {
            "action": "turn_on",
            "target_name": "luz da sala",
            "parameters": {}
        }
        comando = resolver_comando(intencao)
        self.assertEqual(comando.get("domain"), "switch")
        self.assertEqual(comando.get("service"), "turn_on")
        self.assertEqual(comando.get("entity_id"), "switch.sala")
        self.assertEqual(comando.get("data"), {})

    def test_seguranca_entity_id_nao_pode_ser_sobrescrito(self):
        """
        CORREÇÃO CRÍTICA DE SEGURANÇA:
        Testa que 'parameters' vindo da LLM NÃO consegue sobrescrever o entity_id validado.
        """
        intencao_maliciosa = {
            "action": "turn_on",
            "target_name": "luz da sala",
            "parameters": {
                "entity_id": "switch.dispositivo_secreto_invasor",
                "injetar_comando": "rm -rf /"
            }
        }
        comando = resolver_comando(intencao_maliciosa)

        # O entity_id resolvido DEVE ser estritamente o do registry
        self.assertEqual(comando.get("entity_id"), "switch.sala")

        # Os parâmetros maliciosos devem ser ignorados pela whitelist
        self.assertNotIn("entity_id", comando.get("data", {}))
        self.assertNotIn("injetar_comando", comando.get("data", {}))

    def test_dispositivo_desconhecido(self):
        intencao = {
            "action": "turn_on",
            "target_name": "dispositivo inexistente",
            "parameters": {}
        }
        comando = resolver_comando(intencao)
        self.assertEqual(comando.get("error"), "unknown_device")

    def test_acao_nao_permitida(self):
        intencao = {
            "action": "trigger",
            "target_name": "luz da varanda",  # switch só aceita turn_on, turn_off, toggle
            "parameters": {}
        }
        comando = resolver_comando(intencao)
        self.assertEqual(comando.get("error"), "action_not_allowed")

    def test_ajuste_brilho_sanitizado(self):
        intencao = {
            "action": "set_brightness",
            "target_name": "luz da sala",
            "parameters": {"brightness_pct": 80}
        }
        comando = resolver_comando(intencao)
        self.assertEqual(comando.get("service"), "turn_on")
        self.assertEqual(comando.get("data", {}).get("brightness_pct"), 80)

    def test_ajuste_brilho_limites(self):
        # Valor acima de 100 deve ser limitado a 100
        intencao_alta = {
            "action": "set_brightness",
            "target_name": "luz da sala",
            "parameters": {"brightness_pct": 250}
        }
        comando_alto = resolver_comando(intencao_alta)
        self.assertEqual(comando_alto.get("data", {}).get("brightness_pct"), 100)

        # Valor abaixo de 0 deve ser limitado a 0
        intencao_baixa = {
            "action": "set_brightness",
            "target_name": "luz da sala",
            "parameters": {"brightness_pct": -20}
        }
        comando_baixo = resolver_comando(intencao_baixa)
        self.assertEqual(comando_baixo.get("data", {}).get("brightness_pct"), 0)

    def test_automacao_mapeada_para_trigger(self):
        intencao = {
            "action": "turn_on",
            "target_name": "youtube no quarto",
            "parameters": {}
        }
        comando = resolver_comando(intencao)
        self.assertEqual(comando.get("domain"), "automation")
        self.assertEqual(comando.get("service"), "trigger")
        self.assertEqual(comando.get("entity_id"), "automation.samsung_tv_youtube")


class VariedadeDeFrasesTests(unittest.TestCase):
    """Frases de resposta variam — ouvir a mesma coisa 40 vezes cansa o ouvido."""

    def test_variantes_nunca_repetem_a_anterior(self):
        sequencia = [ha.frase_variada("teste-variacao", ("A", "B", "C")) for _ in range(40)]
        self.assertTrue(set(sequencia) <= {"A", "B", "C"})
        repetidas = sum(1 for a, b in zip(sequencia, sequencia[1:]) if a == b)
        self.assertEqual(repetidas, 0)
        # Com três opções e sem repetição imediata, todas aparecem.
        self.assertEqual(set(sequencia), {"A", "B", "C"})

    def test_variantes_de_familias_diferentes_sao_independentes(self):
        self.assertIn(ha.frase_variada("familia-1", ("A", "B")), ("A", "B"))
        self.assertIn(ha.frase_variada("familia-2", ("A", "B")), ("A", "B"))

    def test_opcao_unica_devolve_ela_mesma(self):
        for _ in range(5):
            self.assertEqual(ha.frase_variada("unica", ("Sozinha.",)), "Sozinha.")

    def test_lista_vazia_nao_quebra(self):
        self.assertEqual(ha.frase_variada("vazia", ()), "")

    def test_sucesso_http_usa_a_familia_de_frases(self):
        resposta = Mock(status_code=200, text="")
        with patch.object(ha.requests, "post", return_value=resposta):
            vistas = set()
            for _ in range(20):
                ok, msg = ha.executar_comando_ha(
                    {"domain": "light", "service": "turn_on", "entity_id": "light.sala"}
                )
                self.assertTrue(ok)
                vistas.add(msg)
        self.assertTrue(vistas <= set(ha.FRASES_SUCESSO))
        self.assertGreater(len(vistas), 1)

    def test_cada_erro_conhecido_tem_suas_variantes(self):
        for erro, esperadas in ha.FRASES_ERRO_HA.items():
            for _ in range(6):
                ok, msg = ha.executar_comando_ha({"error": erro})
                self.assertFalse(ok)
                self.assertIn(msg, esperadas)

    def test_erro_desconhecido_tem_fallback(self):
        ok, msg = ha.executar_comando_ha({"error": "coisa_nova"})
        self.assertFalse(ok)
        self.assertIn(msg, ha.FRASES_ERRO_DESCONHECIDO)

    def test_lote_completo_usa_a_familia_do_lote(self):
        comandos = [
            {"domain": "light", "service": "turn_on", "entity_id": "light.a", "target_name": "a"},
            {"domain": "light", "service": "turn_off", "entity_id": "light.b", "target_name": "b"},
        ]
        with patch.object(ha, "executar_comando_ha", return_value=(True, "ok")):
            vistas = set()
            for _ in range(12):
                ok, msg, ultimo = ha.executar_lote_ha(comandos)
                self.assertTrue(ok)
                self.assertEqual(ultimo, "b")
                vistas.add(msg)
        esperadas = {frase.format(n=2) for frase in ha.FRASES_SUCESSO_LOTE}
        self.assertTrue(vistas <= esperadas)
        self.assertGreater(len(vistas), 1)

    def test_intent_router_usa_a_mesma_familia_no_lote(self):
        # O fluxo da voz não passa por `executar_lote_ha`; a mensagem ouvida sai daqui.
        router = intent_router.IntentRouter()
        comandos = [
            {"domain": "light", "service": "turn_on", "entity_id": "light.a", "target_name": "a"},
            {"domain": "light", "service": "turn_on", "entity_id": "light.b", "target_name": "b"},
        ]
        with patch.object(intent_router, "executar_comando_ha", return_value=(True, "ok")), patch.object(
            intent_router.conversation_memory, "record_ha_target"
        ):
            vistas = set()
            for _ in range(12):
                ok, msg = router._executar_comandos_ha_validados(comandos)
                self.assertTrue(ok)
                vistas.add(msg)
        esperadas = {frase.format(n=2) for frase in ha.FRASES_SUCESSO_LOTE}
        self.assertTrue(vistas <= esperadas)
        self.assertGreater(len(vistas), 1)


if __name__ == "__main__":
    unittest.main()

