import os
import sys
from pathlib import Path

# Garantir que a raiz do projeto esteja no sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import time
import signal
import logging
import argparse

from refatored.config import (
    setup_logging,
    validate_config,
    CONTINUOUS_CONVERSATION,
    CONTINUOUS_MAX_TURNS,
    CONTINUOUS_LISTEN_TIMEOUT,
)
from refatored import (
    audio_manager,
    barge_in,
    insights,
    kitchen,
    proactive,
    family_messages,
    lists,
    notifier,
    reminders,
    routines,
    scheduler,
    storage,
    telegram_bot,
    telegram_router,
    telegram_voice,
)
from refatored import telegram_assistant, telegram_audio
from refatored.domus_bridge import TURN_LOCK, running_bridge, stop_mobile_intake
from refatored.speech_input import speech_input
from refatored.speech_output import play_confirmation, play_error, falar
from refatored.intent_router import intent_router
from refatored.music import music_player
from refatored.skills import timer_manager

logger = logging.getLogger("aurora.app")


def print_banner():
    banner = """
    ╔═════════════════════════════════════════════════╗
    ║             AURORA ASSISTANT 2.5                ║
    ║   Automação | Música | Memória | Conversa Viva  ║
    ╚═════════════════════════════════════════════════╝
    """
    print(banner)


def configure_output_encoding():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def _shutdown_services():
    """Encerra reprodução de música, timers e canais remotos com segurança."""
    stop_mobile_intake()  # um POST não pode recriar um timer/player após a limpeza
    proactive.stop()      # para a varredura e o WebSocket antes de fechar o banco
    scheduler.stop()      # nenhum job novo dispara durante o encerramento
    telegram_bot.stop()   # para o polling antes de fechar o banco de estado
    music_player.stop()
    timer_manager.cancel_all()


def _register_telegram_commands() -> None:
    """
    Comandos mínimos do canal remoto.

    Servem de contrato para as próximas fases (F2 acrescentou `/lista` e `/recados`,
    F3.1 acrescentou `/rotinas`).
    Tudo devolve texto simples: a tela do celular aceita formatação, mas markdown
    quebrado no Telegram é pior do que texto limpo.
    """
    def _chat_do_turno():
        """Chat de quem mandou o comando (None na voz/CLI) — escopo do `/status`."""
        from refatored import identity

        return identity.current_chat()

    def _linha_avisos() -> str:
        return proactive.status_line()

    def _ajuda(_chat_id: str, _args: str, _ctx: dict) -> str:
        return (
            "Aurora por aqui. Nesta versão eu sei fazer isto:\n"
            "/status — como estou agora\n"
            "/lista — listas de compras e tarefas\n"
            "/lembretes — agenda e lembretes ativos\n"
            "/recados — os seus recados (/recados todos: visão da casa)\n"
            "/rotinas — rotinas e cenas da casa\n"
            "/avisos — avisos proativos da casa (/avisos testar <regra>)\n"
            "/voz on|off — também responder em áudio por aqui\n"
            "Áudio de voz: manda um recado falado que eu transcrevo e respondo "
            "no mesmo formato. /audio mostra o diagnóstico se algo falhar.\n"
            "/insights <pergunta> — energia, tempo ligado, horário de abertura\n"
            "Modo cozinha por voz: \"vamos fazer bolo de cenoura\" e depois "
            "\"próximo\", \"repete\", \"ingredientes\", \"sair do modo cozinha\".\n"
            "/anuncia <texto> — fala na casa agora\n"
            "/ajuda — esta mensagem\n\n"
            "Avisos proativos: eu vigio sensores do Home Assistant e só falo do que importa "
            "(\"testa o aviso da porta\" conferir a leitura).\n\n"
            "Pode escrever do jeito que você fala em casa — \"acende a luz da sala\", "
            "\"que horas são?\", \"põe leite na lista\" — que eu respondo por aqui, sem "
            "acender nada no alto-falante."
        )

    def _status(_chat_id: str, _args: str, _ctx: dict) -> str:
        volume = audio_manager.get_volume()
        linhas = [
            "Aurora no ar.",
            f"Volume: {volume}%" if volume is not None else "Volume: indisponível",
            "Modo noturno: ligado" if audio_manager.is_night_mode() else "Modo noturno: desligado",
            f"Música: {'tocando' if music_player.is_playing else 'parada'}",
            f"Ducking: {audio_manager.ducking_status()['backend']}",
            f"Agenda: {len(scheduler.snapshot())} job(s) pendente(s)",
            f"Lista de compras: {lists.count('compras')} item(ns)",
            f"Lembretes: {reminders.count_active(owner=_chat_do_turno())} ativo(s)",
            f"Recados: {family_messages.count_pending(owner=_chat_do_turno())} pendente(s)",
            f"Rotinas: {routines.count()} ativa(s)",
            "Modo cozinha: "
            + (
                f"receita aberta ({kitchen.status()['open']}, passo {kitchen.status()['step']})"
                if kitchen.active()
                else f"{kitchen.status()['recipes']} receita(s) no arquivo"
            ),
            _linha_avisos(),
            insights.status_line(),
            "Barge-in: "
            + (
                "ativo"
                if barge_in.status()["available"]
                else ("desligado" if not barge_in.ENABLED else "sem microfone")
            ),
        ]
        return "\n".join(linhas)

    telegram_bot.register_command("ajuda", _ajuda)
    telegram_bot.register_command("start", _ajuda)
    telegram_bot.register_command("status", _status)

    # /lista: consultar e adicionar itens direto do mercado (Fase 2).
    lists.register_telegram_commands()

    # /lembrete(s) e botões de confirmação (Fase 2).
    reminders.register_telegram_commands()

    # /recados, /recado e /anuncia (Fase 2).
    family_messages.register_telegram_commands()

    # /rotinas e /rotina (Fase 3): listar, executar, criar, ligar/desligar e apagar.
    routines.register_telegram_commands()

    # /avisos (Fase 4): listar, ligar/desligar e testar os avisos proativos.
    proactive.register_telegram_commands()

    # /insights (Fase 4): energia, tempo ligado e horário de abertura por texto.
    insights.register_telegram_commands()

    # /voz on|off (F4.3): resposta em áudio por chat.
    telegram_voice.register_telegram_commands()

    # Texto livre (F4.3): o roteador da Aurora inteira vem por último. Instalar depois
    # de as features registrarem os passos é o que define a ordem de prioridade —
    # confirmação de lembrete e recados respondem antes da conversa livre.
    telegram_assistant.register()
    telegram_router.install()

    # Áudio recebido (F4.4): transcrição → mesmo roteador → resposta em áudio.
    telegram_audio.install()


def _install_signal_handlers():
    """
    Garante desligamento limpo quando o systemd envia SIGTERM (systemctl stop/restart).
    Sem isso, o processo morre deixando o mpg123 tocando e timers órfãos.
    """
    def _handle(signum, _frame):
        logger.info("Sinal %s recebido; encerrando serviços com segurança...", signum)
        _shutdown_services()
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            logger.debug("Não foi possível registrar handler para o sinal %s.", sig)


def _is_continuous_conversation_enabled() -> bool:
    env_val = os.getenv("CONTINUOUS_CONVERSATION")
    if env_val is not None:
        return env_val.lower().strip() in ("1", "true", "yes", "on")
    return CONTINUOUS_CONVERSATION


def _executar_loop_followup_voz(resultado_inicial: dict) -> None:
    """
    Quando a resposta da Aurora termina em pergunta ('?'), toca o bip de confirmação
    e escuta a resposta do usuário por alguns segundos sem exigir repetir 'Aurora'.
    """
    if not _is_continuous_conversation_enabled():
        return

    max_turns = max(
        1, int(os.getenv("CONTINUOUS_MAX_TURNS", str(CONTINUOUS_MAX_TURNS)))
    )
    listen_timeout = float(
        os.getenv("CONTINUOUS_LISTEN_TIMEOUT", str(CONTINUOUS_LISTEN_TIMEOUT))
    )

    resultado = resultado_inicial or {}
    turno = 0

    while resultado.get("expect_followup") and turno < max_turns:
        turno += 1
        logger.info(
            f"Conversa contínua ({turno}/{max_turns}): Aurora fez uma pergunta; "
            f"emitindo bip e aguardando resposta por {listen_timeout:.1f}s..."
        )
        play_confirmation(blocking=True)
        resposta_usuario = speech_input.escutar_comando(timeout=listen_timeout)

        if not resposta_usuario:
            logger.info("Silêncio na janela de continuação; retornando à escuta da wake word.")
            break

        resultado = intent_router.processar_mensagem(
            resposta_usuario,
            is_followup=True,
        )


def run_cli_mode():
    """Modo interativo por terminal para testes rápidos sem depender de microfone."""
    logger.info("Iniciando Aurora Assistant em modo texto (CLI)...")
    print("\nModo texto ativado. Digite seus comandos ou 'sair' para encerrar.\n")

    em_followup = False
    while True:
        try:
            prompt_label = "\n[Você (continuação)]: " if em_followup else "\n[Você]: "
            comando = input(prompt_label).strip()
            if not comando:
                em_followup = False
                continue
            if comando.lower() in ("sair", "exit", "quit"):
                print("Encerrando Aurora Assistant.")
                _shutdown_services()
                break

            with TURN_LOCK:
                resultado = intent_router.processar_mensagem(comando, is_followup=em_followup)
            print(f"[Aurora]: {resultado.get('message')}")
            em_followup = bool(
                _is_continuous_conversation_enabled() and resultado.get("expect_followup")
            )

        except KeyboardInterrupt:
            print("\nEncerrando.")
            _shutdown_services()
            break
        except Exception as e:
            logger.error(f"Erro no processamento: {e}")
            em_followup = False


def run_voice_mode():
    """Modo principal contínuo acionado por voz (wake word 'aurora' + follow-up inteligente)."""
    logger.info("Iniciando Aurora Assistant em modo de voz...")

    # 1. Inicializar entrada de voz e calibrar microfone
    if not speech_input.initialize():
        logger.error("Falha ao inicializar subsistema de voz. Encerrando.")
        return

    speech_input.calibrate_ambient_noise()
    logger.info("Aurora pronta e aguardando pela palavra de ativação...")
    print("\nPronto! Diga 'Aurora' para ativar...\n")

    while True:
        try:
            # Barge-in: "Aurora, para... aumenta o volume" já é a ativação. O comando
            # capturado entra no fluxo normal, sem exigir a wake word de novo.
            capturado = barge_in.pending_command()
            if capturado:
                logger.info("Processando comando capturado no barge-in.")
                with TURN_LOCK:
                    resultado = intent_router.processar_mensagem(capturado, is_followup=False)
                    _executar_loop_followup_voz(resultado)
                continue

            if speech_input.aguardar_ativacao():
                # Não abrir o microfone sobre uma resposta móvel; não segurar o lock
                # durante a espera ociosa pela palavra de ativação.
                if not TURN_LOCK.acquire(blocking=False):
                    continue
                try:
                    play_confirmation(blocking=True)
                    logger.info("Escutando comando do usuário...")
                    comando = speech_input.escutar_comando()

                    if comando:
                        resultado = intent_router.processar_mensagem(comando, is_followup=False)
                        _executar_loop_followup_voz(resultado)
                    else:
                        logger.debug("Nenhum comando detectado após ativação.")
                finally:
                    TURN_LOCK.release()
            else:
                time.sleep(0.15)

        except KeyboardInterrupt:
            logger.info("Interrupção pelo usuário (Ctrl+C). Encerrando...")
            _shutdown_services()
            break
        except Exception as e:
            logger.error(f"Erro inesperado no loop principal: {e}")
            time.sleep(0.5)


def main():
    configure_output_encoding()

    parser = argparse.ArgumentParser(description="Aurora Voice Assistant")
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Executar em modo texto interativo (sem microfone)"
    )
    args = parser.parse_args()

    # Configurar logging padronizado
    setup_logging(level=logging.INFO)
    _install_signal_handlers()
    print_banner()

    # Validar e exibir status das configurações
    status = validate_config()
    logger.info("Status dos serviços configurados:")
    for servico, ok in status.items():
        marcador = "✓" if ok else "✗"
        logger.info(f"  [{marcador}] {servico.upper()}")

    # Banco de estado das features 2.x: schema idempotente na subida.
    storage.migrate()

    # Camada de áudio: earcons, volume do Modo Noturno e log do backend de ducking.
    audio_manager.initialize()

    # Barge-in: só loga disponibilidade (o microfone é aberto durante cada fala).
    barge_in.start()

    # Modo cozinha: loga quantas receitas existem (arquivo é opcional).
    kitchen.start()

    # Avisos proativos: WebSocket do HA em thread própria (contingência por REST).
    proactive.start()

    # Insights: só loga o registro de sensores (as consultas são sob demanda).
    insights.start()

    # Canal remoto (Telegram) + notifier: o notifier fala sob o mesmo TURN_LOCK da voz.
    notifier.set_turn_lock(TURN_LOCK)
    _register_telegram_commands()
    notifier.start()

    # Recados: banco + comandos do Telegram + mapa de moradores.
    family_messages.start()

    # Rotinas: banco + config/routines.json (o arquivo manda no boot) + handlers.
    routines.start()

    # Lembretes: handlers do scheduler e botões do Telegram ANTES de o motor subir,
    # senão um lembrete vencido enquanto o processo subia viraria "job sem handler".
    reminders.start()

    # Motor de jobs persistentes: recupera atrasados e passa a vigiar a fila.
    scheduler.start()

    with running_bridge():
        if args.cli:
            run_cli_mode()
        else:
            run_voice_mode()


if __name__ == "__main__":
    main()
