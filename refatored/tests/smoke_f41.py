"""Validação ponta a ponta da F4.1 contra o HA falso (REST + WebSocket reais).

Fluxo: motor sobe -> WebSocket autentica e assina -> chega `state_changed` -> regra da
porta (for_minutes=0) dispara -> notifier é chamado com os argumentos da política.
"""

import json
import os
import sys
import time
from pathlib import Path

BASE = Path("/home/user")
sys.path.insert(0, str(BASE / "repo"))

os.environ["HA_URL"] = "http://127.0.0.1:8123"
os.environ["HA_TOKEN"] = "token-de-ensaio"
os.environ["PROACTIVE_POLL_SECONDS"] = "30"
os.environ["PROACTIVE_ENTITY_CACHE_SECONDS"] = "0"

import fake_ha  # noqa: E402

fake_ha.subir()

from refatored import proactive as pr, storage  # noqa: E402

tmp = BASE / "fh_tmp"
tmp.mkdir(exist_ok=True)
# Banco limpo: rodar de novo não pode “lembrar” do disparo anterior (é o cooldown).
storage.STATE_DB_PATH = tmp / "state.db"
storage.migrate()
regras = tmp / "proactive_rules.json"
regras.write_text(
    json.dumps(
        {
            "rules": {
                "porta-aberta": {
                    "name": "porta da sala",
                    "entity_id": "binary_sensor.porta_sala",
                    "condition": {"type": "state", "is": "on", "for_minutes": 0},
                    "message": "A porta da sala abriu.",
                    "priority": "normal",
                    "channel": "both",
                    "cooldown_minutes": 30,
                    "earcon_when_night": "notify",
                },
                "maquina-terminou": {
                    "name": "máquina de lavar",
                    "entity_id": "sensor.potencia_lavanderia",
                    "condition": {"type": "below", "value": 5, "for_minutes": 1, "after_above": 50},
                    "message": "A máquina de lavar terminou.",
                },
            }
        }
    ),
    encoding="utf-8",
)
pr.RULES_FILE = regras
pr.rules(force=True)

capturados = []
pr.notifier.notify = lambda texto, **kw: (capturados.append((texto, kw)), "sent")[1]

print("HA_URL:", pr.HA_URL)
print("websocket_url:", pr.home_assistant.websocket_url())
print("REST /api/states:", {k: v["state"] for k, v in (pr.home_assistant.fetch_all_states() or {}).items()})
print("read_entity_state:", pr.home_assistant.read_entity_state("binary_sensor.porta_sala")["state"])

assert pr.start(), "motor não subiu"

# espera o WebSocket conectar e o evento chegar
limite = time.time() + 15
while time.time() < limite:
    info = pr.status()
    if capturados or (info["connected"] and info["events"] > 0 and capturados):
        break
    time.sleep(0.2)

info = pr.status()
print("\nstatus:", {k: info[k] for k in ("running", "transport", "connected", "events", "rules")})
print("conexões WS recebidas pelo HA falso:", len(fake_ha.LIGACOES))
print("avisos disparados:", capturados)

assert info["transport"] == "websocket", info
assert info["connected"], "WebSocket não conectou"
assert fake_ha.LIGACOES, "o HA falso não registrou a assinatura"
assert capturados, "nenhum aviso disparado a partir do evento"
texto, kwargs = capturados[0]
assert texto == "A porta da sala abriu.", texto
assert kwargs["dedupe_key"] == "proactive:porta-aberta", kwargs
assert kwargs["source"] == "proactive:porta-aberta", kwargs
assert kwargs["earcon_when_night"] == "notify", kwargs
print("argumentos do notifier:", kwargs)

# A regra da máquina não pode disparar: ela viu "0.4 W" e nunca passou de 50 W.
print("\nteste em voz:", pr.parse_proactive_local("testa o aviso da máquina"))
print("lista em voz:", pr.parse_proactive_local("quais avisos estão ligados"))

# O ciclo periódico com WebSocket conectado não relê REST (só confere duração).
antes = pr.status()["events"]
print("tick:", pr.tick())
assert pr.status()["events"] == antes, "o tick não deveria ler REST com WS conectado"

# Segunda avaliação da mesma regra: o cooldown do notifier é a última linha de defesa.
segunda = pr.evaluate_rule("porta-aberta", snapshot={"entity_id": "binary_sensor.porta_sala", "state": "on"})
print("reavaliação imediata:", segunda["reason"])
assert segunda["reason"] == "cooldown", segunda
assert len(capturados) == 1, capturados

pr.stop()
print("\nOK: F4.1 validada ponta a ponta (auth, subscribe, evento, regra, notifier, cooldown).")
