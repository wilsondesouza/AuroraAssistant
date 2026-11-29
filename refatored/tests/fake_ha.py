"""Home Assistant falso (REST + WebSocket na mesma porta) para validar a F4.1.

Não é código do projeto: é o banco de ensaio. O HA real serve REST e WebSocket na mesma
porta (`/api/states` e `/api/websocket`), e é assim que `home_assistant.websocket_url()`
deriva a URL — então o falso precisa fazer igual, senão o teste provaria outra coisa.
"""

import json
import logging
import threading
import time
from datetime import datetime, timedelta

from websockets.http11 import Response
from websockets.datastructures import Headers
from websockets.sync.server import serve

PORTA = 8123
TOKEN = "token-de-ensaio"

ESTADOS = {
    "binary_sensor.porta_sala": {
        "entity_id": "binary_sensor.porta_sala",
        "state": "off",
        "attributes": {"device_class": "door", "friendly_name": "Porta da sala"},
        "last_changed": "2026-11-27T13:00:00+00:00",
    },
    "sensor.potencia_lavanderia": {
        "entity_id": "sensor.potencia_lavanderia",
        "state": "0.4",
        "attributes": {"unit_of_measurement": "W"},
        "last_changed": "2026-11-27T13:00:00+00:00",
    },
}

LIGACOES = []
CONSULTAS = []

ESTADOS["sensor.potencia_ar"] = {
    "entity_id": "sensor.potencia_ar",
    "state": "1240",
    "attributes": {"unit_of_measurement": "W"},
    "last_changed": "2026-11-27T13:00:00+00:00",
}


def _estatisticas(comando):
    """Buckets horários de `change` (kWh) — valores fixos, didáticos, por sensor."""
    inicio = datetime.fromisoformat(comando["start_time"].replace("Z", "+00:00"))
    fim = datetime.fromisoformat(comando["end_time"].replace("Z", "+00:00"))
    perfil = {
        "sensor.energia_casa_kwh": 0.35,      # ~4,2 kWh em 12 h
        "sensor.energia_ar_kwh": 0.9,         # ~10,8 kWh em 12 h
    }
    resultado = {}
    for statistic_id in comando.get("statistic_ids", []):
        passo = perfil.get(statistic_id)
        if passo is None:
            continue  # sensor sem estatística: chave ausente, como no HA real
        buckets = []
        cursor = inicio
        while cursor < fim:
            buckets.append({"start": int(cursor.timestamp() * 1000),
                            "end": int((cursor + timedelta(hours=1)).timestamp() * 1000),
                            "change": passo})
            cursor += timedelta(hours=1)
        resultado[statistic_id] = buckets
    return resultado


def _json(status, corpo):
    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Connection"] = "close"
    dados = json.dumps(corpo).encode()
    headers["Content-Length"] = str(len(dados))
    return Response(status, "OK", headers, dados)


def responder(connection, request):
    """Rotas REST do HA; `None` deixa o websockets seguir com o upgrade do WebSocket."""
    if request.path == "/api/websocket":
        return None

    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Connection"] = "close"

    if request.path.startswith("/api/history/period/"):
        # Formato do HA: lista de listas (uma por entidade filtrada).
        entidade = ""
        if "?" in request.path:
            from urllib.parse import parse_qs

            entidade = (parse_qs(request.path.split("?", 1)[1]).get("filter_entity_id") or [""])[0]
        HISTORICO = {
            "binary_sensor.porta_frente": [
                {"entity_id": "binary_sensor.porta_frente", "state": "off",
                 "last_changed": "2026-11-27T09:00:00+00:00"},
                {"state": "on", "last_changed": "2026-11-27T10:12:00+00:00"},
                {"state": "off", "last_changed": "2026-11-27T10:20:00+00:00"},
                {"state": "on", "last_changed": "2026-11-27T18:40:00+00:00"},
            ],
            "climate.ar_quarto": [
                {"entity_id": "climate.ar_quarto", "state": "off",
                 "last_changed": "2026-11-27T09:00:00+00:00"},
                {"state": "cool", "last_changed": "2026-11-27T12:00:00+00:00"},
                {"state": "off", "last_changed": "2026-11-27T15:00:00+00:00"},
                {"state": "cool", "last_changed": "2026-11-27T18:00:00+00:00"},
            ],
        }
        return _json(200, [HISTORICO.get(entidade, [])])
    if request.path.startswith("/api/states/"):
        entity_id = request.path.rsplit("/", 1)[-1]
        if entity_id.startswith("climate."):
            # "climate" não está em ESTADOS: responde on com histórico no REST.
            return _json(200, {"entity_id": entity_id, "state": "on", "attributes": {},
                               "last_changed": "2026-11-27T09:00:00+00:00"})
        if entity_id in ESTADOS:
            return _json(200, ESTADOS[entity_id])
        return Response(404, "Not Found", Headers(), b"")
    if request.path == "/api/states":
        corpo = json.dumps(list(ESTADOS.values())).encode()
    elif request.path.startswith("/api/states/"):
        entity_id = request.path.rsplit("/", 1)[-1]
        if entity_id not in ESTADOS:
            return Response(404, "Not Found", Headers(), b"")
        corpo = json.dumps(ESTADOS[entity_id]).encode()
    else:
        return Response(404, "Not Found", Headers(), b"")

    headers["Content-Length"] = str(len(corpo))
    return Response(200, "OK", headers, corpo)


def handler(ws):
    """Protocolo do HA: auth_required -> auth -> auth_ok -> subscribe_events -> evento."""
    ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.11.0"}))
    pedido = json.loads(ws.recv())
    if pedido.get("type") != "auth" or pedido.get("access_token") != TOKEN:
        ws.send(json.dumps({"type": "auth_invalid", "message": "token inválido"}))
        return
    ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.11.0"}))

    # Comandos de consulta (o app abre uma conexão só para isso).
    while True:
        comandos = json.loads(ws.recv())
        tipo = comandos.get("type")
        if tipo == "recorder/statistics_during_period":
            CONSULTAS.append(comandos)
            ws.send(json.dumps({"id": comandos["id"], "type": "result", "success": True,
                                "result": _estatisticas(comandos)}))
            continue
        if tipo != "subscribe_events":
            ws.send(json.dumps({"id": comandos.get("id"), "type": "result", "success": False,
                                "error": {"message": f"tipo desconhecido: {tipo}"}}))
            return
        break

    assinatura = comandos
    if assinatura.get("type") != "subscribe_events":
        ws.send(json.dumps({"id": assinatura.get("id"), "type": "result", "success": False}))
        return
    ws.send(json.dumps({"id": assinatura["id"], "type": "result", "success": True}))
    LIGACOES.append(time.time())

    # A porta abre: evento no formato exato do HA.
    ESTADOS["binary_sensor.porta_sala"]["state"] = "on"
    ESTADOS["binary_sensor.porta_sala"]["last_changed"] = "2026-11-27T13:05:00+00:00"
    ws.send(
        json.dumps(
            {
                "id": assinatura["id"],
                "type": "event",
                "event": {
                    "event_type": "state_changed",
                    "time_fired": "2026-11-27T13:05:00+00:00",
                    "data": {
                        "entity_id": "binary_sensor.porta_sala",
                        "old_state": {"state": "off"},
                        "new_state": ESTADOS["binary_sensor.porta_sala"],
                    },
                },
            }
        )
    )

    try:
        while True:
            ws.recv()  # mantém a conexão viva; ignora o que o cliente mandar
    except Exception:
        return


def subir():
    log = logging.getLogger("fake_ha")
    log.setLevel(logging.CRITICAL)
    servidor = serve(handler, "127.0.0.1", PORTA, process_request=responder, logger=log)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    return servidor


if __name__ == "__main__":
    subir()
    print(f"HA falso no ar em http://127.0.0.1:{PORTA} (WS no mesmo porto)", flush=True)
    while True:
        time.sleep(1)
