"""Validação ponta a ponta da F4.2 contra o HA falso (estatística WS + histórico REST).

Fluxo: registro de sensores carregado -> estatística de longo prazo pelo WebSocket ->
soma determinística dos buckets do período -> frase em português. Depois o histórico
REST para duração e horários de abertura.
"""

import json
import os
import sys
from datetime import timedelta
from pathlib import Path

BASE = Path("/home/user")
sys.path.insert(0, str(BASE / "repo"))

os.environ["HA_URL"] = "http://127.0.0.1:8123"
os.environ["HA_TOKEN"] = "token-de-ensaio"
os.environ["INSIGHTS_ENERGY_CACHE_MINUTES"] = "0"  # sempre perguntar ao HA no ensaio

import fake_ha  # noqa: E402

fake_ha.subir()

from refatored import insights as ins, storage  # noqa: E402
from refatored.storage import now_local  # noqa: E402

tmp = BASE / "fi_tmp"
tmp.mkdir(exist_ok=True)
storage.STATE_DB_PATH = tmp / "state.db"
storage.migrate()

registro = tmp / "home_insights.json"
registro.write_text(
    json.dumps(
        {
            "energy_sensors": {
                "casa": "sensor.energia_casa_kwh",
                "ar-condicionado": "sensor.energia_ar_kwh",
                "oficina": "sensor.energia_oficina_kwh",  # existe, mas sem estatística
            },
            "power_sensors": {"ar-condicionado": "sensor.potencia_ar"},
            "door_sensors": {"porta da frente": "binary_sensor.porta_frente"},
            "on_off_entities": {"ar-condicionado": "climate.ar_quarto"},
            "high_power_watts": 500,
        }
    ),
    encoding="utf-8",
)
ins.REGISTRY_FILE = registro
ins.registry(force=True)

print("registro:", ins.status_line())
print("agora (local):", now_local().strftime("%d/%m %H:%M"))

# --- energia hoje: soma dos buckets horários desde a meia-noite local ---
inicio, fim = ins.hoje()
consumo, erro = ins.consumo_energia("casa", inicio, fim)
print("\n[energia hoje] erro =", erro)
print("[energia hoje] dados =", consumo)
assert erro is None, erro
horas = round((fim - inicio).total_seconds() / 3600)
assert consumo["kwh"] == round(0.35 * horas, 3), consumo
print("[energia hoje] frase:", ins.frase_energia("casa", inicio, fim, consumo))

# --- comparação (mesmo horário de ontem x hoje) ---
ontem_dados, erro = ins.consumo_energia("casa", *ins.mesmo_horario_ontem())
print("\n[comparação] ontem =", ontem_dados["kwh"] if ontem_dados else erro)
print("[comparação] frase:", ins.frase_comparacao("casa", consumo, ontem_dados))

# --- sensor sem estatística: não pode virar zero ---
sem_stats, erro = ins.consumo_energia("oficina", inicio, fim)
print("\n[sem estatística] erro =", erro)
assert sem_stats is None and "estatística" in erro, (sem_stats, erro)

# --- potência agora (REST /api/states) ---
altos, erro = ins.potencia_agora()
print("\n[potência] erro =", erro, "| altos =", altos)
assert altos and altos[0]["watts"] == 1240, altos
print("[potência] frase:", ins.frase_potencia(altos or []))

# --- duração e horários (REST /api/history/period) ---
dados, erro = ins.duracao_ligado("ar-condicionado", inicio, fim)
print("\n[duração] erro =", erro, "| dados =", dados)
print("[duração] frase:", ins.frase_duracao("ar-condicionado", inicio, dados or {}))

dados, erro = ins.transicoes_para_ligado("porta da frente", inicio, fim)
print("\n[aberturas] erro =", erro)
if dados:
    print("[aberturas] horários locais:", [h.strftime("%H:%M") for h in dados["horarios"]])
    print("[aberturas] frase:", ins.frase_transicoes("porta da frente", inicio, dados))

# --- o parser inteiro, como a voz usa ---
print()
for pergunta in (
    "quanto gastei de energia hoje?",
    "como está o consumo comparado a ontem?",
    "tem algum aparelho gastando muito agora?",
    "que horas a porta da frente abriu hoje?",
    "o ar-condicionado ficou ligado quanto tempo hoje?",
    "e ontem?",
):
    print(f"  {pergunta!r:58} -> {ins.parse_insights_local(pergunta)}")

# --- cache: segunda consulta não bate no HA (aqui desligado de propósito) ---
os.environ["INSIGHTS_ENERGY_CACHE_MINUTES"] = "10"
ins.CACHE_ENERGY_MIN = 10
ins.clear_cache()
inicio2 = inicio + timedelta(minutes=0)
ins.consumo_energia("casa", inicio2, fim)
antes = len(fake_ha.CONSULTAS)
ins.consumo_energia("casa", inicio2, fim)
depois = len(fake_ha.CONSULTAS)
print("\n[cache] consultas de estatística antes/depois da 2ª:", antes, depois)
assert depois == antes, "o cache deveria evitar a segunda ida ao HA"

print("\nOK: F4.2 validada ponta a ponta (estatística WS, histórico REST, cache).")
