"""Sonda: manda frases pelo roteador real e mostra a intenção detectada."""
import json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch

BASE = Path("/home/user")
sys.path.insert(0, str(BASE / "repo"))
tmp = Path(tempfile.mkdtemp())

from refatored import storage
storage.STATE_DB_PATH = tmp / "state.db"
storage.migrate()

# arquivos de exemplo
import shutil
from refatored import kitchen, routines, proactive, insights
kitchen.RECIPES_FILE = BASE / "repo/config/recipes.example.json"
routines.ROUTINES_FILE = BASE / "repo/config/routines.example.json"
proactive.RULES_FILE = BASE / "repo/config/proactive_rules.example.json"
insights.REGISTRY_FILE = BASE / "repo/config/home_insights.example.json"
kitchen.start()
routines.start()
proactive.rules(force=True)
insights.registry(force=True)

from refatored import intent_router
from refatored.intent_router import IntentRouter
router = IntentRouter()

FRASES = [
    # listas
    "coloca leite, pão e café na lista de compras",
    "o que tem na lista de compras",
    "tira o pão da lista",
    "limpa a lista de compras",
    "manda a lista no telegram",
    # lembretes
    "me lembra de tomar remédio daqui a 2 minutos",
    "quais lembretes eu tenho",
    # recados
    "deixa um recado pro João: chegou uma encomenda",
    "tem recado pra mim",
    # rotinas
    "bom dia",
    "quais rotinas eu tenho",
    # cozinha
    "vamos fazer bolo de cenoura",
    "próximo",
    "repete",
    "volta",
    "quais são os ingredientes",
    "onde eu estou",
    "quantos passos",
    "sair do modo cozinha",
    # timers nomeados
    "timer do bolo 40 minutos",
    "quanto falta pro timer do bolo",
    "cancela o timer do bolo",
    # conversões
    "quanto é 200 gramas de farinha em xícaras",
    "duas xícaras em mililitros",
    # avisos proativos
    "quais avisos estão ligados",
    "testa o aviso da porta",
    "desliga o aviso da máquina",
    "ativa o aviso do forno",
    # insights
    "quanto gastei de energia hoje",
    "como está o consumo comparado a ontem",
    "tem algum aparelho gastando muito agora",
    "que horas a porta da frente abriu hoje",
    "o ar-condicionado ficou ligado quanto tempo ontem",
    "e ontem",
    # vizinhos que NÃO podem ser capturados por esses módulos
    "que horas são",
    "toca música",
    "desliga a luz da sala",
    "que horas a luz da sala está ligada",
    "próxima música",
]

with patch("refatored.intent_router.falar"), patch(
    "refatored.intent_router.play_confirmation"
), patch("refatored.intent_router.chamar_modelo", return_value="(resposta da LLM)"), patch(
    "refatored.home_assistant.read_entity_state", return_value=None
), patch(
    "refatored.home_assistant.fetch_all_states", return_value=None
), patch(
    "refatored.home_assistant.ws_connect", side_effect=Exception("sem HA no ensaio")
), patch(
    "refatored.notifier.notify", return_value="sent"
):
    for frase in FRASES:
        try:
            res = router.processar_mensagem(frase)
            intent = res.get("intent")
            msg = str(res.get("message") or "")[:70]
        except Exception as exc:
            intent, msg = "ERRO", f"{type(exc).__name__}: {exc}"[:70]
        print(f"{frase!r:56} -> {str(intent):14} | {msg}")
