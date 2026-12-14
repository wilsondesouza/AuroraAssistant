"""
Calibração da sintonia da TV — descobre a receita que **esta** TV aceita.

    python3 -m refatored.calibrar_tv              # assistente completo (~2 min)
    python3 -m refatored.calibrar_tv --sequencia 13.1   # só mostra as teclas (não envia)
    python3 -m refatored.calibrar_tv --testar 13.1      # envia uma vez e pergunta o resto

Por que isso existe: o `androidtv_remote` é `assumed_state` (não informa o canal) e a
sintonia depende de duas coisas que mudam por fabricante:

1. qual tecla **confirma** o número digitado;
2. qual tecla **entra no subcanal** — e quantas vezes.

E há um detalhe que só aparece no uso real: confirmar o número **não** entra no `.1`.
A TV para no canal virtual (`13`) e é a tecla de subcanal que entra no `13.1`. Por isso a
unidade testada aqui é sempre a **receita completa**:

    NÚMERO  +  CONFIRMAR  +  SUBCANAL     →  1 3 DPAD_CENTER CHANNEL_UP

Testar "número + confirmar" e perguntar se a TV foi para o `13.1` é o erro que fazia o
assistente nunca achar nada: nessa TV essa sequência termina no `13`, sempre.

Nada aqui é destrutivo: só envia número e teclas de navegação, e nunca salva uma receita
sem confirmação humana.
"""

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from refatored import tv_control

logger = logging.getLogger(__name__)

# Ordem importa: a primeira combinação que funcionar é a escolhida. `DPAD_CENTER` e
# `CHANNEL_UP` vêm primeiro por serem o caminho medido na TV desta casa.
CANDIDATOS_CONFIRMAR = ("DPAD_CENTER", "ENTER")
CANDIDATOS_SUBCANAL = ("CHANNEL_UP", "DPAD_UP", "MEDIA_NEXT", "CHANNEL_DOWN")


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


def _escolher(pergunta: str, opcoes: List[Tuple[str, str]]) -> str:
    """
    Pergunta de múltipla escolha ("onde a TV parou?").

    Texto livre não serve: a diferença entre `13` e `13.1` na tela é exatamente o dado que
    a calibração precisa capturar, e ninguém digita isso de forma consistente.
    """
    print(f"{pergunta}")
    for chave, rotulo in opcoes:
        print(f"   {chave}) {rotulo}")
    validas = {chave for chave, _ in opcoes}
    while True:
        try:
            resposta = input("   resposta: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            raise CalibracaoCancelada() from None
        if resposta in validas:
            return resposta
        print(f"   (responda {'/'.join(sorted(validas))})")


def _enviar(remoto: str, teclas: List[str]) -> bool:
    """Envia a sequência mostrando cada tecla (o usuário precisa ver o que foi mandado)."""
    print(f"   teclas: {' '.join(teclas)}")
    ok, detalhe = tv_control._enviar_teclas(remoto, teclas)  # noqa: SLF001 — mesma casa
    if not ok:
        print(f"   ✗ a TV recusou: {detalhe}")
    return ok


def receita_padrao_subcanal() -> str:
    return "CHANNEL_UP"


def combos() -> List[Tuple[str, str]]:
    """Pares (confirmar, subcanal) na ordem em que serão testados."""
    return [(confirmar, subcanal) for confirmar in CANDIDATOS_CONFIRMAR for subcanal in CANDIDATOS_SUBCANAL]


# ==========================================
# ASSISTENTE
# ==========================================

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
    print("4. A unidade testada é a receita completa: NÚMERO + CONFIRMAR + SUBCANAL.")
    if not _perguntar("Pronto para começar?", "s"):
        return None

    digitos = list(str(canal))

    # ---- 1) os dígitos chegam? ------------------------------------------------
    _titulo("Teste 1 — os números chegam na TV")
    print(f"Vou digitar {canal} e NÃO confirmar.")
    if not _enviar(remoto, digitos):
        return None
    print("   (a TV deve ter mostrado o número numa faixa/entrada na tela)")
    if not _perguntar(f"Apareceu '{canal}' na tela?"):
        print("\nOs números não estão chegando. Confira se a TV está no TV Live e se")
        print("AURORA_TV_REMOTE aponta para a entidade certa. Nada foi salvo.")
        return None

    # ---- 2) a receita completa entra no .1? ---------------------------------
    _titulo("Teste 2 — NÚMERO + CONFIRMAR + SUBCANAL")
    print(f"Cada tentativa manda {canal}, uma tecla de confirmar e UMA tecla de subcanal.")
    print(f"O alvo é o {canal}.1 — confirmar sozinho para no {canal}, e é a última tecla")
    print("que entra no subcanal.")

    confirmar_escolhida: Optional[str] = None
    subcanal_escolhida: Optional[str] = None
    regra: Optional[str] = None  # 'sub' ou 'auto'

    for confirmar, subcanal in combos():
        if not _enviar(remoto, digitos + [confirmar, subcanal]):
            continue
        print(f"   (enviou {canal} + {confirmar} + {subcanal})")
        escolha = _escolher(
            "Onde a TV parou?",
            [
                ("1", f"{canal}.1 — é esse!"),
                ("2", f"{canal}.2 (passou do alvo)"),
                ("3", f"{canal} sem subcanal"),
                ("4", "outro canal / nada mudou"),
            ],
        )
        if escolha == "1":
            confirmar_escolhida, subcanal_escolhida, regra = confirmar, subcanal, "sub"
            break
        if escolha == "2":
            # Confirmar já entrou no .1 e o toque foi adiante: o .1 não precisa de tecla.
            confirmar_escolhida, subcanal_escolhida, regra = confirmar, subcanal, "auto"
            break
        print("   → não foi essa. Tentando a próxima combinação.")

    # ---- 3) plano B: e se confirmar sozinho já entrar no .1? ----------------
    if confirmar_escolhida is None:
        _titulo("Teste 3 — e se confirmar já entrar no subcanal?")
        print("Algumas TVs entram no .1 ao confirmar. Vou testar isso agora.")
        for candidata in CANDIDATOS_CONFIRMAR:
            if not _enviar(remoto, digitos + [candidata]):
                continue
            print(f"   (enviou {canal} + {candidata})")
            if _perguntar(f"A TV ficou no {canal}.1?"):
                confirmar_escolhida, regra = candidata, "auto"
                subcanal_escolhida = receita_padrao_subcanal()
                break
            print("   → não foi essa.")

    if confirmar_escolhida is None:
        print("\nNenhuma combinação funcionou. Possibilidades:")
        print("  · a TV sintoniza com atraso: tente de novo esperando 2 s entre as teclas;")
        print("  · o app de TV ao vivo não aceita número (use o guia de programação);")
        print("  · a entidade do controle é de outro aparelho;")
        print("  · a tecla de subcanal é outra: tente MEDIA_NEXT ou CHANNEL_DOWN à mão em")
        print("    AURORA_TV_TECLA_SUBCANAL.");
        print("Nada foi salvo.")
        return None

    if regra == "auto":
        print(f"\n   → confirmar ({confirmar_escolhida}) já entra no {canal}.1:")
        print("     o .1 não leva tecla de subcanal, e cada subcanal seguinte custa uma.")
    else:
        print(f"\n   → o {canal}.1 só aparece depois do toque de {subcanal_escolhida}.")

    base = "subcanal1" if regra == "auto" else "virtual"
    return {
        "tecla_confirmar": confirmar_escolhida,
        "tecla_subcanal": subcanal_escolhida or receita_padrao_subcanal(),
        "passos": regra,
        "base": base,
        "observacao": (
            "Gerado por `python3 -m refatored.calibrar_tv`. editável à mão; "
            "o .env tem prioridade sobre este arquivo. base=virtual → confirmar para no "
            "canal virtual e cada subcanal custa um toque (passos=sub); "
            "base=subcanal1 → confirmar já entra no .1 (passos=auto)."
        ),
    }


def salvar(receita: Dict[str, Any], arquivo: Optional[Path] = None) -> Path:
    """Grava a receita calibrada (o `tv_control` relê a cada uso, sem reiniciar)."""
    destino = arquivo or tv_control._arquivo_receita()  # noqa: SLF001
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(json.dumps(receita, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destino


# ==========================================
# MODOS RÁPIDOS (sem assistente)
# ==========================================

def sequencia(canal: int, sub: int = 1) -> List[str]:
    """Teclas que a configuração **atual** mandaria para `canal.sub` (sem enviar nada)."""
    cfg = tv_control.receita()
    teclas = list(str(canal))
    if cfg["confirmar"] != "NONE":
        teclas.append(cfg["confirmar"])
    teclas.extend([cfg["subcanal"]] * tv_control.passos_subcanal(sub, cfg["passos"]))
    return teclas


def _parse_canal(texto: str) -> Optional[Tuple[int, int]]:
    achado = re.match(r"^(\d{1,3})(?:[.,](\d{1,2}))?$", (texto or "").strip())
    if not achado:
        return None
    return int(achado.group(1)), int(achado.group(2) or 1)


def mostrar_sequencia(canal: int, sub: int) -> int:
    """`--sequencia`: mostra o que sairia, sem tocar na TV."""
    cfg = tv_control.receita()
    teclas = sequencia(canal, sub)
    print(f"canal {canal}.{sub} → {' '.join(teclas)}")
    print(f"  modo: {os.getenv(tv_control.MODO_ENV) or 'sintonizar'}"
          f"  ·  confirmar: {cfg['confirmar']}  ·  subcanal: {cfg['subcanal']}"
          f"  ·  passos: {cfg['passos']}")
    if cfg["passos"] == "auto" and sub == 1:
        print("  ⚠ passos=auto: o .1 NÃO leva tecla de subcanal. Se a sua TV precisa do")
        print("    toque para entrar no .1, use AURORA_TV_PASSOS_SUBCANAL=sub (ou vazio).")
    return 0


def testar(canal: int, sub: int) -> int:
    """`--testar`: envia a sequência da configuração atual e pergunta onde a TV parou."""
    remoto, _player = tv_control.entidades()
    if not remoto:
        print("✗ sem entidade de controle (AURORA_TV_REMOTE).")
        return 1
    teclas = sequencia(canal, sub)
    print(f"Enviando para {remoto}: {' '.join(teclas)}")
    if not _enviar(remoto, teclas):
        return 1
    escolha = _escolher(
        "Onde a TV parou?",
        [
            ("1", f"{canal}.{sub} — a configuração está certa"),
            ("2", f"{canal}.{sub + 1} (passou um subcanal)"),
            ("3", f"{canal} sem subcanal (faltou tecla)"),
            ("4", "outro canal / nada mudou"),
        ],
    )
    if escolha == "1":
        print("\n✓ configuração atual funciona para este canal.")
        return 0
    if escolha == "2":
        print("\n→ passou do alvo: use AURORA_TV_PASSOS_SUBCANAL=auto (uma tecla a menos)")
        print("  ou troque a tecla de subcanal para a de sentido contrário.")
        return 1
    if escolha == "3":
        print("\n→ faltou a tecla de subcanal: use AURORA_TV_PASSOS_SUBCANAL=sub (ou vazio)")
        print("  e confirme AURORA_TV_TECLA_SUBCANAL=CHANNEL_UP.")
        return 1
    print("\n→ nada funcionou: rode o assistente completo `python3 -m refatored.calibrar_tv`.")
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    if argv and argv[0] in ("--sequencia", "--sequência", "--testar"):
        if len(argv) < 2:
            print("Uso: --sequencia <canal[.sub]> | --testar <canal[.sub]>")
            return 2
        alvo = _parse_canal(argv[1])
        if alvo is None:
            print("Canal inválido. Use o formato 13 ou 13.2.")
            return 2
        try:
            if argv[0] == "--testar":
                return testar(*alvo)
            return mostrar_sequencia(*alvo)
        except CalibracaoCancelada:
            print("\nCancelado.")
            return 1

    canal, nome = 13, "Record"
    if argv:
        try:
            canal = int(argv[0])
            nome = argv[1] if len(argv) > 1 else f"canal {canal}"
        except ValueError:
            print("Uso: python3 -m refatored.calibrar_tv [canal_inteiro] [nome]")
            print("     python3 -m refatored.calibrar_tv --sequencia 13.1")
            print("     python3 -m refatored.calibrar_tv --testar 13.1")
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
    print(f"  exemplo: canal {canal}.1 → "
          f"{' '.join(list(str(canal)) + [receita_escolhida['tecla_confirmar']] + [receita_escolhida['tecla_subcanal']] * (1 if receita_escolhida['passos'] == 'sub' else 0))}")
    if not _perguntar("Salvar esta receita?", "s"):
        print("Nada foi salvo.")
        return 1

    destino = salvar(receita_escolhida)
    print(f"\n✓ receita salva em {destino}")
    print("O `.env` tem prioridade sobre este arquivo: se AURORA_TV_TECLA_CONFIRMAR,")
    print("AURORA_TV_TECLA_SUBCANAL ou AURORA_TV_PASSOS_SUBCANAL estiverem preenchidos,")
    print("deixe-os vazios para a receita valer.")
    print("Teste por voz: \"põe na Record\" e depois \"muda pro canal 8.2\".")
    return 0


if __name__ == "__main__":
    sys.exit(main())
