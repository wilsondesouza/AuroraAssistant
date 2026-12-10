"""
Calibração da sintonia da TV — descobre a receita que **esta** TV aceita.

    python3 -m refatored.calibrar_tv

Por que isso existe: o `androidtv_remote` é `assumed_state` (não informa o canal) e cada
fabricante trata a entrada de número de um jeito — alguns só sintonizam depois do "OK",
outros ignoram o número se vier qualquer tecla em seguida, e a tecla que anda um
subcanal muda (`CHANNEL_UP`, `DPAD_UP`, `MEDIA_NEXT`...). Em vez de adivinhar, o programa
manda uma sequência por vez, pergunta o que apareceu na tela e grava a resposta em
`config/tv_sintonia.json`, que a Aurora passa a usar na fala normal.

Nada aqui é destrutivo: só envia teclas de navegação e número, e nunca salva uma receita
sem confirmação humana.
"""

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from refatored import tv_control

logger = logging.getLogger(__name__)

CANDIDATOS_SUBCANAL = ("CHANNEL_UP", "DPAD_UP", "MEDIA_NEXT", "CHANNEL_DOWN")
CANDIDATOS_CONFIRMAR = ("DPAD_CENTER", "ENTER")


class CalibracaoCancelada(Exception):
    """Ctrl+C ou fim de entrada: aborta sem gravar nada."""


def _titulo(texto: str) -> None:
    print(f"\n— {texto}")


def _perguntar(pergunta: str, padrao: str = "n") -> bool:
    """Pergunta s/n com padrão; qualquer coisa diferente de s/S/y/Y é 'não'."""
    try:
        resposta = input(f"{pergunta} [s/n, padrão {padrao}] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        raise CalibracaoCancelada() from None
    if not resposta:
        resposta = padrao
    return resposta in ("s", "sim", "y", "yes", "1")


def _enviar(remoto: str, teclas: List[str]) -> bool:
    """Envia a sequência mostrando cada tecla (o usuário precisa ver o que foi mandado)."""
    print(f"   teclas: {' '.join(teclas)}")
    ok, detalhe = tv_control._enviar_teclas(remoto, teclas)  # noqa: SLF001 — mesma casa
    if not ok:
        print(f"   ✗ a TV recusou: {detalhe}")
    return ok


def calibrar(canal: int = 13, nome: str = "Record") -> Optional[Dict[str, Any]]:
    """Roda o roteiro e devolve a receita escolhida (ou None se nada funcionou)."""
    remoto, player = tv_control.entidades()
    print("Entidades encontradas:")
    print(f"  remote:       {remoto or '✗ nenhum'}")
    print(f"  media_player: {player or '✗ nenhum'}")
    if not remoto:
        print("\n✗ sem entidade de controle não há como calibrar.")
        print("  Defina AURORA_TV_REMOTE no .env (ex.: remote.tv_sala) e rode de novo.")
        return None

    estado = tv_control.estado_tv()
    if estado.get("app"):
        print(f"  app atual:    {estado['app']}")

    _titulo("Antes de começar")
    print("1. Deixe a TV ligada e aberta no app de TV ao vivo (TV Live / Canais).")
    print("2. Fique de frente para a tela: as perguntas são sobre o que aparece nela.")
    print(f"3. Vou testar com o canal {canal} ({nome}).")
    if not _perguntar("Pronto para começar?", "s"):
        return None

    # ---- 1) os dígitos chegam? ------------------------------------------------
    _titulo("Teste 1 — os números chegam na TV")
    print(f"Vou digitar {canal} e NÃO confirmar.")
    digitos = list(str(canal))
    if not _enviar(remoto, digitos):
        return None
    print("   (a TV deve ter mostrado o número numa faixa/entrada na tela)")
    if not _perguntar(f"Apareceu '{canal}' na tela?"):
        print("\nOs números não estão chegando. Confira se a TV está no TV Live e se")
        print("AURORA_TV_REMOTE aponta para a entidade certa. Nada foi salvo.")
        return None

    # ---- 2) qual tecla confirma o número? ------------------------------------
    _titulo("Teste 2 — qual tecla confirma o número digitado")
    confirmar_escolhida: Optional[str] = None
    for candidata in CANDIDATOS_CONFIRMAR:
        if not _enviar(remoto, digitos + [candidata]):
            continue
        print(f"   (digitou {canal} e apertou {candidata})")
        if _perguntar(f"A TV sintonizou o canal {canal}.1?"):
            confirmar_escolhida = candidata
            print(f"   ✓ confirmar = {candidata}")
            break
        print("   → não foi essa. Tentando a próxima.")

    if confirmar_escolhida is None:
        print("\nNenhuma tecla de confirmar funcionou. Possibilidades:")
        print("  · a TV sintoniza sozinha, mas com atraso: tente de novo esperando 2 s;")
        print("  · o app de TV ao vivo não aceita número (use o guia de programação);")
        print("  · a entidade do controle é de outro aparelho.")
        print("Nada foi salvo.")
        return None

    # ---- 3) qual tecla anda um subcanal? ------------------------------------
    _titulo("Teste 3 — qual tecla entra no subcanal seguinte")
    print(f"Para chegar em {canal}.2 eu preciso confirmar {canal} e andar um canal adiante.")
    subcanal_escolhida: Optional[str] = None
    for candidata in CANDIDATOS_SUBCANAL:
        _enviar(remoto, digitos + [confirmar_escolhida])
        if not _enviar(remoto, [candidata]):
            continue
        print(f"   (confirmou {canal} e apertou {candidata})")
        if _perguntar(f"A TV foi para o {canal}.2?"):
            subcanal_escolhida = candidata
            print(f"   ✓ subcanal = {candidata}")
            break
        print("   → não foi essa. Tentando a próxima.")

    if subcanal_escolhida is None:
        print("\nNenhuma tecla andou um subcanal. Duas saídas:")
        print("  · deixe o subcanal de fora (a Aurora sintoniza sempre o .1) e troque de")
        print("    subcanal pelo guia da TV;")
        print("  · ou investigue o firmware: algumas TVs só mudam de subcanal pelo guia.")
        print(f"Vou salvar só a confirmação ({confirmar_escolhida}) e passos = 0.")

    receita: Dict[str, Any] = {
        "tecla_confirmar": confirmar_escolhida,
        "tecla_subcanal": subcanal_escolhida or receita_padrao_subcanal(),
        "passos": "auto" if subcanal_escolhida else "0",
        "observacao": (
            "Gerado por `python3 -m refatored.calibrar_tv`. editável à mão; "
            "o .env tem prioridade sobre este arquivo."
        ),
    }
    return receita


def receita_padrao_subcanal() -> str:
    return "CHANNEL_UP"


def salvar(receita: Dict[str, Any], arquivo: Optional[Path] = None) -> Path:
    """Grava a receita calibrada (o `tv_control` relê a cada uso, sem reiniciar)."""
    destino = arquivo or tv_control._arquivo_receita()  # noqa: SLF001
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(json.dumps(receita, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destino


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    argv = list(sys.argv[1:] if argv is None else argv)
    canal = 13
    nome = "Record"
    if argv:
        try:
            canal = int(argv[0])
            nome = argv[1] if len(argv) > 1 else f"canal {canal}"
        except ValueError:
            print("Uso: python3 -m refatored.calibrar_tv [canal_inteiro] [nome]")
            return 2

    try:
        receita_escolhida = calibrar(canal, nome)
    except CalibracaoCancelada:
        print("\nCalibração cancelada — nada foi salvo.")
        return 1
    if receita_escolhida is None:
        return 1

    _titulo("Resumo")
    print(f"  confirmar = {receita_escolhida['tecla_confirmar']}")
    print(f"  subcanal  = {receita_escolhida['tecla_subcanal']}")
    print(f"  passos    = {receita_escolhida['passos']}")
    if not _perguntar("Salvar esta receita?", "s"):
        print("Nada foi salvo.")
        return 1

    destino = salvar(receita_escolhida)
    print(f"\n✓ receita salva em {destino}")
    print("Teste por voz: \"põe na Record\" e depois \"muda pro canal 8.2\".")
    print("Para conferir o que está em uso: python3 -m refatored.conferir_aparelhos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
