"""
Diagnóstico dos controles da F4.5 — o que a Aurora enxerga agora.

    python3 -m refatored.conferir_aparelhos

Imprime, na ordem: banco do Smartlume (caminho, permissão e última amostra), TV da sala
(entidades descobertas e estado) e ar-condicionado (capacidades que o HA declara).

É o mesmo código que responde por voz — nada aqui inventa dado. Quando algo não aparece,
o diagnóstico diz **o que faltou** (arquivo, entidade, atributo), que é o que permite
resolver sem adivinhação.
"""

import logging
import os
import sys


def _titulo(texto: str) -> None:
    print(f"\n=== {texto} " + "=" * max(0, 60 - len(texto)))


def conferir_metricas() -> bool:
    from refatored import system_metrics

    _titulo("Métricas do sistema (Smartlume)")
    caminho = system_metrics.db_path()
    print(f"arquivo: {caminho}")
    if not caminho.exists():
        print("  ✗ não existe — confira AURORA_SYSTEM_DB")
        return False
    modo = caminho.stat().st_mode & 0o777
    print(f"permissão: {oct(modo)}  ·  lê: {os.access(caminho, os.R_OK)}")
    dados = system_metrics.atual()
    if dados is None:
        print("  ✗ banco aberto, mas sem amostra legível (tabelas sistema_info/sistema_info_media)")
        return False
    print(f"  fonte: {dados['fonte']}  ·  quando: {dados.get('quando')}")
    print(f"  cpu={dados.get('cpu')} ram={dados.get('ram')} "
          f"temperatura={dados.get('temperatura')} potencia={dados.get('potencia')}")
    fala = system_metrics.resumo_falado(dados)
    print(f"  fala: {fala}")
    return True


def conferir_tv() -> bool:
    from refatored import tv_control

    _titulo("TV da sala (androidtv_remote)")
    remoto, player = tv_control.entidades()
    print(f"remote:      {remoto or '✗ não encontrado'}")
    print(f"media_player:{player or '✗ não encontrado'}")
    from refatored import tv_channels

    registro = tv_channels.canais()
    arquivo = tv_channels.caminho()
    print(f"registro de canais: {len(registro)} canais "
          f"({'arquivo ' + str(arquivo) if arquivo.exists() else 'padrão do Rio'})")
    cfg = tv_control.receita()
    print(f"modo: {os.getenv(tv_control.MODO_ENV) or 'sintonizar'}"
          f"  ·  confirmar: {cfg['confirmar']}"
          f"  ·  subcanal: {cfg['subcanal']}"
          f"  ·  passos: {cfg['passos']}")
    print(f"receita: {cfg['arquivo']} {'(calibrada)' if cfg['calibrada'] else '(padrão, não calibrada)'}")
    print(f"app Live: {os.getenv(tv_control.LIVE_ENV) or '(não configurado)'}")
    print("sequência para 'canal 13.1': "
          f"{' '.join(list('13') + ([] if cfg['confirmar'] == 'NONE' else [cfg['confirmar']]))}")
    print("sequência para 'canal 13.2': "
          f"{' '.join(list('13') + ([] if cfg['confirmar'] == 'NONE' else [cfg['confirmar']])
                      + [cfg['subcanal']] * tv_control.passos_subcanal(2, cfg['passos']))}")
    for apelido in ("record", "globo", "rbi 2"):
        entrada = tv_channels.resolver(apelido)
        if entrada:
            print(f"  '{apelido}' → {tv_channels.numero(entrada)} ({tv_channels.descricao(entrada)})")
    if not remoto and not player:
        print("  → defina AURORA_TV_REMOTE / AURORA_TV_MEDIA_PLAYER no .env")
        return False
    estado = tv_control.estado_tv()
    if estado:
        print(f"  estado={estado.get('estado')} volume={estado.get('volume')} "
              f"mudo={estado.get('mudo')} app={estado.get('app')}")
    else:
        print("  (sem leitura de estado do media_player)")
    return bool(remoto or player)


def conferir_ar() -> bool:
    from refatored import climate_control

    _titulo("Ar-condicionado do quarto")
    entidade = climate_control.entidade()
    print(f"entidade: {entidade}")
    caps = climate_control.capacidades()
    if caps is None:
        print("  ✗ o HA não respondeu por esta entidade — confira o nome em AURORA_AR_ENTITY")
        return False
    print(f"  estado: {caps['hvac_atual']}")
    print(f"  hvac_modes:  {caps['hvac_modes'] or '(nenhum)'}")
    print(f"  fan_modes:   {caps['fan_modes'] or '(nenhum)'}")
    print(f"  preset_modes:{caps['preset_modes'] or '(nenhum — este aparelho não tem presets)'}")
    print(f"  faixa: {caps['min_temp']}–{caps['max_temp']} °C (passo {caps['passo']})")
    print(f"  fala: {climate_control._fala_estado(caps)}")
    return True


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    resultados = [conferir_metricas(), conferir_tv(), conferir_ar()]
    _titulo("Resumo")
    for nome, ok in zip(("métricas", "TV", "ar-condicionado"), resultados):
        print(f"  {nome}: {'ok' if ok else 'indisponível'}")
    return 0 if all(resultados) else 1


if __name__ == "__main__":
    sys.exit(main())
