"""Ar-condicionado do quarto (F4.5): modo, vento, temperatura e o "eco" que não existe.

O estado usado nos testes é o **real** da entidade `climate.ar_condicionado_quarto`
(Hisense 008-301, uploads/ar_condicionado_detalhes.yaml): `hvac_modes` sem `heat`,
`fan_modes: low|medium|high`, 16–30 °C e `supported_features: 393` — sem `preset_mode`.

É por isso que existe teste para "eco": pedir `climate.set_preset_mode` num aparelho sem
presets é 400/500 do HA, e o usuário ficaria sem resposta em vez de sem eco.
"""

import os
import unittest
from unittest.mock import patch

from refatored import climate_control
from refatored.command_result import SpokenError

ESTADO_HISENSE = {
    "entity_id": "climate.ar_condicionado_quarto",
    "state": "cool",
    "attributes": {
        "hvac_modes": ["off", "fan_only", "cool", "dry"],
        "min_temp": 16,
        "max_temp": 30,
        "target_temp_step": 1,
        "fan_modes": ["low", "medium", "high"],
        "current_temperature": 28,
        "temperature": 24,
        "fan_mode": "high",
        "supported_features": 393,
        "friendly_name": "Ar condicionado Hisense",
    },
}


def estado(**mudancas):
    """Cópia do estado real com os ajustes pedidos (atributos por cima)."""
    base = {
        "entity_id": ESTADO_HISENSE["entity_id"],
        "state": ESTADO_HISENSE["state"],
        "attributes": dict(ESTADO_HISENSE["attributes"]),
    }
    for chave, valor in mudancas.items():
        if chave == "state":
            base["state"] = valor
        elif chave == "attributes":
            base["attributes"].update(valor)
        else:
            base["attributes"][chave] = valor
    return base


class ClimateTestCase(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {climate_control.ENTITY_ENV: "climate.ar_condicionado_quarto"})
        self._env.start()
        self.estado_atual = estado()
        self.chamadas = []
        self.falhar_em = None

        def fake_chamar(domain, service, data):
            self.chamadas.append((domain, service, dict(data)))
            if self.falhar_em == service:
                return False, "erro simulado"
            return True, ""

        self._patch_ha = patch.object(climate_control, "chamar_servico_ha", side_effect=fake_chamar)
        self._patch_state = patch.object(
            climate_control, "read_entity_state", side_effect=lambda _e: self.estado_atual
        )
        self._patch_ha.start()
        self._patch_state.start()

    def tearDown(self):
        self._patch_state.stop()
        self._patch_ha.stop()
        self._env.stop()

    def servicos(self):
        return [servico for _, servico, _ in self.chamadas]

    def dados(self, servico):
        for _, nome, dados in self.chamadas:
            if nome == servico:
                return dados
        return None


# ============================================================ ESCOPO MÁXIMO
class EscopoMaximoTests(ClimateTestCase):
    def test_liga_no_baixo_eco_e_24_graus(self):
        fala = climate_control.parse_climate_local("Aurora, liga o ar no baixo, no modo eco e em 24 graus")

        self.assertEqual(self.servicos(), ["set_hvac_mode", "set_fan_mode", "set_temperature"])
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "cool")
        self.assertEqual(self.dados("set_fan_mode")["fan_mode"], "low")
        self.assertEqual(self.dados("set_temperature")["temperature"], 24)
        self.assertEqual(self.dados("set_hvac_mode")["entity_id"], "climate.ar_condicionado_quarto")

        # O eco não foi enviado (o aparelho não tem) e a fala diz isso, sem drama.
        self.assertNotIn("set_preset_mode", self.servicos())
        self.assertIn("não tem modo eco", fala)
        self.assertIn("24 graus", fala)

    def test_fala_nao_promete_o_que_nao_foi_feito(self):
        fala = climate_control.parse_climate_local("liga o ar no modo eco em 22 graus")
        self.assertIn("22 graus", fala)
        self.assertIn("Mas", fala)


# ============================================================ MODOS
class ModosTests(ClimateTestCase):
    def test_ventilar(self):
        fala = climate_control.parse_climate_local("liga o ar só pra ventilar")
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "fan_only")
        self.assertIn("só ventilar", fala)

    def test_secar(self):
        climate_control.parse_climate_local("bota o ar no modo secar")
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "dry")

    def test_resfriar(self):
        climate_control.parse_climate_local("liga o ar no gelado")
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "cool")

    def test_aquecer_nao_existe_neste_ar(self):
        # heat não está em hvac_modes: recusa e cai no resfriar, sem mandar serviço inválido.
        fala = climate_control.parse_climate_local("liga o ar no quente")
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "cool")
        self.assertIn("não existe", fala)

    def test_liga_simples_vira_resfriar(self):
        climate_control.parse_climate_local("liga o ar")
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "cool")

    def test_desliga(self):
        fala = climate_control.parse_climate_local("desliga o ar")
        self.assertEqual(self.servicos(), ["turn_off"])
        self.assertIn("Desliguei", fala)

    def test_modo_off_pelo_hvac(self):
        climate_control.parse_climate_local("coloca o ar no off")
        self.assertEqual(self.servicos(), ["turn_off"])


# ============================================================ VENTO E TEMPERATURA
class VentoTemperaturaTests(ClimateTestCase):
    def test_vento_medio(self):
        climate_control.parse_climate_local("liga o ar no médio")
        self.assertEqual(self.dados("set_fan_mode")["fan_mode"], "medium")

    def test_vento_forte_vira_alto(self):
        climate_control.parse_climate_local("liga o ar no forte")
        self.assertEqual(self.dados("set_fan_mode")["fan_mode"], "high")

    def test_vento_silencioso_nao_existe(self):
        fala = climate_control.parse_climate_local("liga o ar no silencioso")
        self.assertIsNone(self.dados("set_fan_mode"))
        self.assertIn("não existe", fala)

    def test_temperatura_por_digito(self):
        climate_control.parse_climate_local("coloca o ar em 26 graus")
        self.assertEqual(self.dados("set_temperature")["temperature"], 26)

    def test_temperatura_por_extenso(self):
        climate_control.parse_climate_local("põe o ar em vinte e quatro graus")
        self.assertEqual(self.dados("set_temperature")["temperature"], 24)

    def test_temperatura_fora_da_faixa_e_recusada_com_limite(self):
        fala = climate_control.parse_climate_local("coloca o ar em 15 graus")
        self.assertEqual(self.dados("set_temperature")["temperature"], 16)
        self.assertIn("16 a 30", fala)

    def test_temperatura_alta_demais(self):
        climate_control.parse_climate_local("coloca o ar em 32 graus")
        self.assertEqual(self.dados("set_temperature")["temperature"], 30)


# ============================================================ ESTADO
class EstadoTests(ClimateTestCase):
    def test_pergunta_do_estado(self):
        fala = climate_control.parse_climate_local("como está o ar do quarto?")
        self.assertEqual(self.chamadas, [])
        self.assertIn("resfriar", fala)
        self.assertIn("alto", fala)
        self.assertIn("24 graus", fala)

    def test_ar_desligado(self):
        self.estado_atual = estado(state="off")
        self.assertEqual(climate_control.parse_climate_local("como está o ar?"), "O ar está desligado.")

    def test_sem_ha_avisa(self):
        self.estado_atual = None
        resposta = climate_control.parse_climate_local("liga o ar no baixo")
        self.assertIsInstance(resposta, SpokenError)

    def test_falha_do_servico_vira_erro_falado(self):
        self.falhar_em = "set_fan_mode"
        resposta = climate_control.parse_climate_local("liga o ar no baixo")
        self.assertIsInstance(resposta, SpokenError)


# ============================================================ NÃO SEQUESTRAR
class NaoSequestrarTests(ClimateTestCase):
    def test_clima_e_outra_coisa(self):
        for frase in ("vai chover hoje?", "qual a previsão do tempo", "como está o clima hoje"):
            with self.subTest(frase=frase):
                self.assertIsNone(climate_control.parse_climate_local(frase))

    def test_temperatura_do_quarto_sem_ar_nao_e_comando(self):
        self.assertIsNone(climate_control.parse_climate_local("qual a temperatura do quarto"))

    def test_luz_e_tv_nao_casam(self):
        self.assertIsNone(climate_control.parse_climate_local("liga a luz da sala"))
        self.assertIsNone(climate_control.parse_climate_local("aumenta o volume da tv"))

    def test_ar_do_carro_nao_e_o_da_casa(self):
        self.assertIsNone(climate_control.parse_climate_local("liga o ar do carro"))

    def test_palavras_com_ar_no_meio_nao_casam(self):
        for frase in ("liga a lâmpada", "abre a porta da sala", "para o timer"):
            with self.subTest(frase=frase):
                self.assertIsNone(climate_control.parse_climate_local(frase))


# ============================================================ CAPACIDADES DINÂMICAS
class CapacidadesDinamicasTests(ClimateTestCase):
    def test_aparelho_com_presets_recebe_o_eco(self):
        # Se o connectlife-ha passar a expor preset_modes, o eco funciona sem mexer no código.
        self.estado_atual = estado(attributes={"preset_modes": ["none", "eco", "boost"]})
        fala = climate_control.parse_climate_local("liga o ar no modo eco")
        self.assertEqual(self.dados("set_preset_mode")["preset_mode"], "eco")
        self.assertIn("eco", fala)
        self.assertNotIn("não tem", fala)

    def test_hvac_modes_vem_do_ha(self):
        self.estado_atual = estado(attributes={"hvac_modes": ["off", "cool", "heat"]})
        fala = climate_control.parse_climate_local("liga o ar no quente")
        self.assertEqual(self.dados("set_hvac_mode")["hvac_mode"], "heat")
        self.assertNotIn("não existe", fala)

    def test_ar_sem_fan_modes_nao_recebe_vento(self):
        self.estado_atual = estado(attributes={"fan_modes": ["auto"]})
        fala = climate_control.parse_climate_local("liga o ar no baixo")
        self.assertNotIn("set_fan_mode", self.servicos())
        self.assertIn("vento baixo não existe", fala)


if __name__ == "__main__":
    unittest.main()
