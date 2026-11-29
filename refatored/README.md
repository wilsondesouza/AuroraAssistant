# 🤖 Aurora Assistant 2.0 (Refatorado)

Esta pasta contém a versão refatorada, modular e segura do **Aurora Voice Assistant**, projetada especificamente para operar de maneira rápida, confiável e com baixo consumo de recursos no Orange Pi 3 LTS.

---

## 🎯 Melhorias e Correções Implementadas

Com base no relatório técnico e na revisão do código original (`aurora-gpt.py`), foram realizadas as seguintes correções críticas e arquiteturais:

### 1. Correções Críticas de Segurança e Confiabilidade
- **Prevenção de sobrescrita de `entity_id`**: O `entity_id` agora é resolvido **exclusivamente** a partir do `DEVICE_REGISTRY`. Mesmo que uma LLM retorne um campo `entity_id` dentro de `parameters`, ele é descartado por meio de uma whitelist de parâmetros estrita.
- **Correção no Parser Determinístico (Ligar vs. Desligar)**: No código legado, a busca por substring `ligar` ocorria antes de `desligar`, fazendo com que comandos como *"desligar a luz"* fossem interpretados como `turn_on`. O novo parser usa expressões regulares com limites de palavra (`\b`) e verifica `desligar` antes de `ligar`. Além disso, frases negativas (*"não ligar a luz"*) são rejeitadas por segurança.
- **Extração de JSON Balanceada**: O regex original `\{.*?\}` cortava a resposta no primeiro `}`. A nova função `extrair_json()` implementa um algoritmo de contagem de profundidade de chaves que lida com objetos aninhados (ex: `parameters: {"brightness_pct": 50}`), além de suportar blocos Markdown e validar esquemas.
- **Proteção de Credenciais**:
  - A chave da OpenWeather foi removida do código-fonte e passa a ser lida da variável `OPENWEATHER_KEY` no arquivo de ambiente.
  - As URLs de streaming do Navidrome não expõem senhas em texto puro nos logs nem no arquivo `current_song.json`. Foi implementada sanitização em todas as saídas de depuração e autenticação por salt/token (padrão Subsonic).

### 2. Otimização de Desempenho e Fluxo de Decisão (LLM)
- **Fast-Path Local Antes da LLM**:
  - Comandos inequívocos de automação residencial (ligar/desligar luzes, acionar automações de TV ou ar-condicionado), hora certa, previsão do tempo e controle de música são processados **localmente sem latência de rede**.
  - Economiza de 2 a 4 segundos por comando e permite que comandos locais funcionem mesmo se o serviço de IA externa estiver indisponível.
- **Roteamento Inteligente com LLM**: Apenas comandos que não casam com os parsers locais determinísticos recorrem à LLM (para desambiguação e extração estruturada de JSON ou bate-papo amigável).
- **Tratamento de Quedas de Rede**: Se a LLM remota estiver fora do ar ou sofrer timeout, a Aurora responde com uma mensagem de áudio amigável, sem converter falhas de rede em alucinações de conversa.

### 3. Síntese de Voz Pluggável e Prosódia Expressiva (TTS)
- **Cliente TTS Multi-Provedor (`tts_client.py`)**: Espelhando a arquitetura do `llm_client.py`, permite alternar via `.env` (`TTS_PROVIDER`) entre `google` (`pt-BR-Chirp3-HD-Erinome`), `elevenlabs` (`eleven_multilingual_v2` / `eleven_flash_v2_5`) e `openrouter` (`/api/v1/audio/speech`, ex: `openai/gpt-4o-mini-tts-2025-12-15` com suporte a `instructions` de atuação e conversão automática de streams `audio/pcm` para `.wav`).
- **Cadeia de Fallback**: Defina `TTS_FALLBACK_PROVIDERS=elevenlabs,openrouter` para contingência automática entre nuvens antes de acionar o fallback offline `config/music/falha_tts.wav`.
- **Engenharia de Prosódia e Fonética Brasileira (RJ)**: O `PROMPT_CONVERSA` (`AURORA_SPEECH_STYLE=expressive_rj`) orienta a LLM a estruturar respostas com ritmo oral natural, marcadores discursivos, pausas dramáticas (` — `), atuação em citações (`'...'`) e entonação de pergunta final (`?`). O pipeline `prepare_text_for_speech()` preserva essa pontuação expressiva (que antes era removida pelo filtro de hífens) e converte medidas/horários abreviados (`1h30`, `85%`, `km/h`, `°C`, `R$`) para leitura natural em português.
- **Volume temporário para fala**: Antes de reproduzir uma resposta TTS, aumenta o controle ALSA configurado e restaura volume e estado de mudo ao final. Configure `TTS_VOLUME_LEVEL` (0–100, padrão `100`), `TTS_VOLUME_CONTROL` (padrão `Master`) e, se necessário, `TTS_VOLUME_CARD` no `.env`; o pacote de sistema `alsa-utils` fornece o `amixer`.
- **Limpeza Garantida de Arquivos Temporários**: Todos os arquivos de áudio temporários (`.mp3` e `.wav`) são gerenciados com blocos `try...finally`, garantindo que o disco do Orange Pi não fique lotado.

### 4. Fundação 2.5: estado persistente e conforto sonoro

- **Banco de estado (`storage.py`)**: as features novas (rotinas, lembretes, listas, recados, avisos) usam um banco próprio em `config/state/aurora_state.db`, **separado da Memória da Casa**. Schema versionado por `PRAGMA user_version` com migrações incrementais, `WAL` + `busy_timeout` para os quatro escritores concorrentes (voz, scheduler, WebSocket do HA e Telegram) e permissões `700/600`. Banco ilegível é isolado em `*.corrupt-<ts>` e recriado — a Aurora não deixa de subir por causa de um job perdido.
- **Fuso horário**: tudo é gravado em UTC ISO-8601 (`...Z`); a conversão para `America/Sao_Paulo` acontece só na borda de apresentação (`to_local`/`from_local`). Se o sistema não tiver o pacote `tzdata`, o módulo degrada para offset fixo `-03:00` com aviso, em vez de falhar na importação.
- **`audio_manager.py`**: camada única de áudio (volume, earcons, ducking, Modo Noturno). O backend de ducking é detectado na subida e logado: `pactl` (volume por stream), `alsasoftvol` (controle ALSA dedicado à música) ou `pause` (SIGSTOP/SIGCONT, retomando no ponto exato). O Modo Noturno reduz o volume e **também o teto de volume da fala** — sem isso o boost do TTS anularia a redução noturna.
- **Earcons gerados localmente**: `listening`, `thinking`, `done`, `error` e `notify` são sintetizados com a stdlib (`wave`) na primeira execução, sem versionar binários e sem dependência nova. No Modo Noturno, os sons de "ouvindo/pensando" são silenciados; erro e aviso continuam audíveis.
- **Comandos de voz** (`"aumenta o volume"`, `"fala mais baixo"`, `"volume em 50"`, `"ativa o modo noturno"`) são resolvidos no **fast-path local**, antes da LLM, com proteção contra falsos positivos: o parser exige a palavra volume/som, então `"abaixa a luz da sala"` continua sendo comando da casa.

### 5. Canal remoto e política de entrega (Telegram + notifier)

- **Telegram sem biblioteca pesada**: `telegram_bot.py` usa `requests` em long polling (`getUpdates`) numa thread daemon. `python-telegram-bot` traria `httpx`/`anyio` e um segundo modelo de concorrência para um caso de uso que não precisa dele.
- **Allowlist obrigatória e em dois pontos**: `TELEGRAM_ALLOWED_CHAT_IDS` é validado tanto em `message` quanto em `callback_query` — o caminho que costuma passar batido, porque o botão inline chega num update separado, vindo do `from.id`. Sem allowlist preenchida, **o bot não sobe**.
- **Token nunca em log**: a URL da Bot API carrega o token no caminho, então toda exceção de rede é mascarada antes de chegar ao `journalctl`.
- **`notifier.py` decide o canal** conforme prioridade × Modo Noturno: à noite, avisos `normal`/`low` não falam (vão para o Telegram em silêncio ou são suprimidos) e só `critical` vaza a noite. O desfecho (`sent`, `partial`, `suppressed_night`, `suppressed_cooldown`, `failed`) é gravado em `notification_log`, o que torna a política auditável depois.
- **Voz com dono único**: `notifier` fala adquirindo o mesmo `TURN_LOCK` do loop de voz. Se a Aurora está escutando ou respondendo, o aviso não fala por cima — cai para o Telegram.
- **Outbox persistente**: Telegram fora do ar não perde aviso. A mensagem vai para a tabela `outbox` e é reenviada com backoff exponencial (o flush roda no ciclo do próprio polling, sem thread extra), sobrevivendo a reboot.
- **Cooldown/dedupe** por chave (`dedupe_key`), para uma porta aberta não virar perseguição de 30 em 30 segundos.
- **Aurora inteira pelo chat (F4.3)**: `telegram_router.py` mantém **um** handler de texto livre e uma cadeia de passos registrados por nome (confirmação de lembrete → conversa), porque o Telegram só entrega texto para um handler — a segunda feature a registrar roubaria as mensagens da primeira. Um passo devolve `None` quando não reconhece; passo que estoura é logado e ignorado.
- **Nada de voz na casa quando a mensagem vem do celular**: `intent_router.modo_texto()` silencia fala/bipe do turno via `threading.local` (o turno de voz, em outra thread, continua falando). O mesmo `IntentRouter` da voz atende o chat — sem duplicar parser.
- **Áudio sob demanda**: `telegram_voice.py` manda a resposta **só** em áudio quando pedido ("manda em áudio") ou com `/voz on` (por chat, gravado em `settings`) — o texto fica registrado no log e entra como plano B se o TTS ou o envio falharem. A síntese reusa o `tts_client` da casa e `telegram_bot.send_voice` faz o POST multipart que a Bot API exige — OGG vai como `sendVoice`, MP3 como `sendAudio`. Se o TTS falhar, o texto já entregue continua valendo: áudio é conforto, não garantia.

### 6. Scheduler persistente (jobs que sobrevivem a reboot)

- **Uma thread, um tick de 1s** consultando a tabela `jobs`. Nada de `threading.Timer` por lembrete (o modelo anterior morria com o processo e não sobrevivia a `systemctl restart`).
- **Claim atômico** (`UPDATE ... WHERE status='pending'`): dois ticks — ou um restart no exato instante do disparo — nunca executam o mesmo job duas vezes.
- **Recuperação de órfãos**: na subida, jobs presos em `running` por um `poweroff` abrupto voltam para a fila.
- **Política de atraso** (`misfire`): `run` executa mesmo atrasado (lembrete de remédio continua valendo); `skip` descarta a ocorrência perdida **sem matar a série** (rotina "bom dia" não roda às 15h, mas volta amanhã).
- **Recorrência**: `daily`, `weekly:1,3,5` (1=segunda) e `interval:3600`, sempre calculada em horário local e persistida em UTC.
- **Retry** com backoff quando o handler falha, até `max_attempts`; depois o job vira `failed` com o motivo gravado em `last_error`.
- **Manutenção periódica**: sincroniza o Modo Noturno por horário (sem reiniciar o processo) e apaga histórico antigo, poupando o cartão SD.

```bash
python -m refatored.scheduler --list                       # fila pendente
python -m refatored.scheduler --add "Tomar remédio" --in 10m --repeat daily
python -m refatored.scheduler --cancel 3
python -m refatored.scheduler --tick                       # executa um tick e sai
```

### 7. Listas compartilhadas (compras e tarefas)

- **SQLite é a fonte da verdade.** A lista funciona sem Home Assistant, sem internet e com sinal ruim no mercado — o espelhamento na entidade `todo` do HA é *opcional* e **assíncrono** (thread daemon), então uma chamada HTTP ao HA nunca atrasa a resposta falada.
- **Dedupe por forma normalizada**: minúsculas, sem acento, sem artigo inicial e espaços colapsados. "Leite", "leite" e "o leite" são o mesmo item; um índice único parcial no banco garante isso também sob concorrência. Plural **não** é colapsado ("ovo" ≠ "ovos") — preferi previsibilidade a um stemmer que estraga "gás".
- **Comandos por voz** (fast-path, antes da LLM): adicionar ("coloca leite, pão e café na lista de compras"), ler, contar, remover ("tira o pão da lista"), limpar, marcar como comprado ("já comprei o leite") e enviar ("manda a lista no telegram").
- **`/lista` no Telegram**: `/lista` (todas), `/lista compras`, `/lista add leite, pão`, `/lista remover leite`, `/lista limpar compras` — para usar no corredor do supermercado.
- **Espelhamento seguro**: só é ativado se `AURORA_TODO_DEVICE` apontar para uma entrada do `DEVICE_REGISTRY` com `domain="todo"` e a ação permitida. `resolver_comando` passou a aceitar apenas `item` como dado em `todo.add_item` — `entity_id` continua vindo exclusivamente do registro.

### 8. Lembretes e agenda persistente (com confirmação)

- **Timers × lembretes, fronteira explícita**: "me lembra em quinze minutos de X" continua sendo **timer** (RAM, sem confirmação, some no reboot). "Me lembra amanhã às quinze da consulta" vira **lembrete**: grava em `reminders`, cria um job no `scheduler` e sobrevive a queda de energia. O parser de lembretes roda *antes* dos timers e devolve `None` para durações relativas — quem chega primeiro no fast-path é ele.
- **Confirmação ativa**: no horário a Aurora fala *"Oi, tá na hora de dar o remédio. Já deu?"* e, se o microfone estiver livre, abre a escuta por alguns segundos para ouvir o "já dei" sem repetir a palavra de ativação (`REMINDERS_VOICE_FOLLOWUP=0` desliga isso e a confirmação passa a ser "Aurora, já dei").
- **Reavisos e escalonamento**: sem resposta, reavisa em 10 e 20 minutos (`REMINDERS_RETRY_INTERVALS`). No fim da fila o lembrete é **escalado para o Telegram** com botões ✅ Já fiz / ⏰ 15 min; sem Telegram configurado, a Aurora fala como prioridade `critical` (atravessa o Modo Noturno) em vez de desistir.
- **Atraso grande não vira susto**: um lembrete que venceu há mais de `REMINDERS_MAX_LATE_MINUTES` (padrão 120) não toca; o avulso fica registrado como `missed` e a série só espera a próxima ocorrência.
- **Parser pt-BR determinístico**: hoje/amanhã/depois de amanhã, dia da semana, "dia 5", "daqui a 3 dias", "às 20", "15:30", "15h", "oito da noite", "três e meia da tarde", meio-dia e meia-noite; recorrência "todo dia", "toda segunda", "de segunda a sexta". Hora com `?` no fim, números por extenso na fala e zero markdown.
- **Criação por voz**: "me lembra amanhã às 15 da consulta do dentista", "me lembra todo dia às 8 de dar o remédio", "cancela o lembrete do remédio", "quais são os meus lembretes?", "o que eu tenho pra hoje?".
- **Comandos no Telegram**: `/lembretes`, `/lembrete amanhã às 15 dentista`, `/lembrete feito 3`, `/lembrete adiar 3 15`, `/lembrete apagar 3` — aceita id ou assunto ("feito remédio").
- **Botões sem conflito de dono**: o Telegram só permite **um** handler de callback por bot. `telegram_bot.register_action_handler(prefixo, handler)` roteia por prefixo (`rem:`, e depois `pro:` dos avisos proativos), então a segunda feature a pedir botões não rouba os da primeira.

```bash
python -m refatored.reminders --selftest                          # lembretes ativos
python -m refatored.reminders --parse "todo dia às 8 de dar o remédio"   # só interpreta
python -m refatored.reminders --add "amanhã às 15 consulta do dentista"  # cria de verdade
python -m refatored.reminders --cancel 1
```

### 9. Recados e anúncios familiares

- **Recado ≠ anúncio.** Recado é assíncrono e endereçado ("deixa um recado pro João: a chave do carro está no gancho") e fica guardado até o João pedir ou até a presença avisá-lo. Anúncio é imediato e para todos ("anuncia que o jantar está pronto"): earcon de destaque + fala na hora.
- **Sem biometria, sem fingimento.** Quem fala é o que estiver em `FAMILY_SELF` (o morador daquele aparelho) ou "alguém". Por isso "tem recado pra mim?" sem `FAMILY_SELF` entrega **todos** os pendentes dizendo de quem é cada um, em vez de adivinhar quem está ali.
- **Entrega em três caminhos**: na hora (fala), Telegram de quem tem chat mapeado (manual ou via `FAMILY_FORWARD_TO_TELEGRAM`), e **presença** — `deliver_for_presence("person.joao")` é o gancho que a Fase 4 chama quando o WebSocket do HA avisa que a pessoa chegou.
- **Mapa de moradores em `config/family.json`** (JSON puro, sem dependência nova): nome, apelidos, `article` ("o"/"a", só para concordar "do João"/"da Maria"), `telegram_chat_id` e `person_entity`. O arquivo real é ignorado pelo git; o modelo é `config/family.example.json`.
- **Allowlist vale sempre**: o encaminhamento usa `telegram_bot.send_message`, que recusa chat fora de `TELEGRAM_ALLOWED_CHAT_IDS`. Recado para quem não está autorizado continua guardado em casa e o log diz o motivo — nunca há bypass.
- **Modo Noturno respeitado**: anúncio usa prioridade `normal`, então às três da manhã ele é suprimido em vez de acordar a casa.
- **Comandos por voz**: criar (3 formas), perguntar ("tem recado pra mim?", "tem recado pra Maria?"), cancelar ("apaga o recado pro João", "apaga todos os recados") e anunciar.
- **Telegram**: `/recados`, `/recado joão: a chave está no gancho`, `/recado feito 3`, `/recado apagar 3`, `/anuncia o jantar está pronto` (falar na casa a partir do celular).

```bash
python -m refatored.family_messages --selftest        # mapa de moradores e pendentes
python -m refatored.family_messages --add "deixa um recado pro João: a chave está no gancho"
python -m refatored.family_messages --pending         # o que apareceria no Telegram
python -m refatored.family_messages --announce "o jantar está pronto"
```

### 10. Rotinas e cenas por voz

- **Rotina = sequência curta com nome.** "Bom dia", "Cinema", "Vou dormir": uma frase executa vários passos em ordem. Os passos ficam no banco de estado (`routines` + `routine_steps`, schema v2) — sem arquivo paralelo, sem migração nova.
- **Sete tipos de passo**: `ha` (dispositivo do registro), `speak`, `briefing`, `music`, `night_mode`, `open_check` e `delay`. Um passo de casa guarda o **nome canônico** do dispositivo ("luz da sala"), nunca o `entity_id`, e é revalidado em `DEVICE_REGISTRY` a cada execução: rotina criada antes de um dispositivo sair do registro falha alto, em vez de acender a coisa errada.
- **Uma fala por turno.** O executor devolve um único texto e o roteador fala uma vez: cinco passos não viram cinco interrupções. Falha parcial **não aborta** a rotina — o texto começa com "Terminei com um problema." e o resto roda; orçamento de tempo estourado acrescenta "Parei aqui porque demorei demais.".
- **Briefing determinístico, zero LLM.** Hora + dia da semana, clima, lembretes do dia e contagem das listas, montados por regra. Peça indisponível (sem chave do OpenWeather, sem rede, lista vazia) **desaparece em silêncio** — um "bom dia" não pode virar erro na cara do usuário às sete da manhã.
- **Rotinas de fábrica** (`bom-dia` e `vou-dormir`) vêm ativas e usam só passos seguros: briefing, fala e Modo Noturno. Nenhuma ação de Home Assistant é chutada — o registro de dispositivos é do usuário.
- **Voz**: "bom dia", "boa noite", "vou dormir"; "executa a rotina cinema", "ativa a cena cinema"; "quais rotinas eu tenho?"; "cria uma rotina chamada cinema que apaga a luz da sala e liga a tv"; "na rotina cinema também liga a luz do banheiro"; "tira o último passo da rotina cinema"; "desativa/reativa a rotina cinema"; "apaga a rotina cinema"; "todo dia às sete roda a rotina bom dia".
- **`config/routines.json` manda no boot**: nome, `enabled` e passos declarados no arquivo são reaplicados a cada início. Arquivo ausente é normal; arquivo inválido gera WARNING e a Aurora sobe mesmo assim. O modelo é `config/routines.example.json`.
- **Telegram**: `/rotinas` (lista com estado), `/rotina bom dia` (executa), `/rotina add cinema: apaga a luz da sala, liga a tv`, `/rotina off cinema`, `/rotina apagar cinema`.
- **No scheduler**: "todo dia às sete roda a rotina bom dia" cria um job `kind="routine"` persistente (`misfire="skip"`), e o handler executa a rotina e entrega pelo notifier.

```bash
python -m refatored.routines --selftest              # rotinas cadastradas e limites
python -m refatored.routines --say "bom dia"         # ensaio: interpreta sem executar
python -m refatored.routines --briefing              # o briefing como seria falado
python -m refatored.routines --run cinema            # executa DE VERDADE (fala e mexe na casa)
```

### 11. Barge-in: interromper a Aurora falando

- **Energia decide parar; a transcrição decide se era comando.** O watchdog mede o microfone em quadros de 30 ms (`array`/RMS em Python puro — `audioop` está condenado pelo PEP 594), então a Aurora cala no mesmo instante, sem passar pela nuvem. O trecho capturado é transcrito depois: se trouxer palavra de parada ("para", "chega", "silêncio") ou a wake word, vira **comando**; se for só barulho, a fala **retoma da frase seguinte**.
- **O eco do alto-falante é calibrado em tempo real.** Como não há cancelamento de eco por hardware, a Aurora mede o próprio eco durante os primeiros 400 ms de cada frase (`BARGE_IN_GUARD_MS`) e exige `BARGE_IN_RATIO` (padrão 2,5×) acima dele por pelo menos 350 ms. É isso que impede a Aurora de se interromper sozinha.
- **Playback de verdade interrompível**: `subprocess.run` virou `Popen` + laço de 50 ms que obedece `audio_manager.stop_requested()`. Uma interrupção **não** cai para o próximo player (mpg123 → aplay → ffplay → vlc) e a música do `MusicPlayer` não é tocada por esse caminho, então "para" durante a fala não para a música.
- **Fala por frases (chunking).** O TTS toca uma frase por vez, o que permite interromper sem repetir o que já foi ouvido — e retomar da seguinte quando o disparo foi falso. `falar_em_stream` (conversa em streaming) encerra o turno em vez de retomar, porque a fila já está sintetizada à frente.
- **"Para" não fala "parei".** A frase inteira casa (`^para$`, `chega`, `silêncio`, `cala a boca`, `fica quieta`) — "para o timer" e "para a música" continuam sendo de outros domínios. A resposta é earcon `done` e uma classe `SilentOk`, que o roteador reconhece para não falar nada.
- **Comando capturado entra na fila** (`barge_in.pending_command()`, TTL de 60 s) e o loop de voz o processa com `TURN_LOCK`, sem exigir "Aurora" de novo: "Aurora, para... aumenta o volume" funciona.
- **Degradação limpa**: sem `pyaudio`, com `BARGE_IN_ENABLED=0` ou microfone ocupado, o barge-in se desliga com um WARNING e a Aurora fala como antes.

```bash
python -m refatored.barge_in    # configuração + teste de abertura do microfone
```

### 12. Modo Cozinha e conversões culinárias

- **Receita guiada sem gastar token.** "Vamos fazer bolo de cenoura" abre a sessão e lê o passo 1; depois é só "próximo", "repete", "volta", "ingredientes", "onde eu estou", "quantos passos", "sair do modo cozinha". Toda a navegação é local, sobre a lista já estruturada — nada de LLM por passo.
- **Receita vem do arquivo, depois da Memória da Casa.** `config/recipes.json` manda (modelo em `config/recipes.example.json`); receita que não está lá é procurada na Memória da Casa. Não achou, a Aurora diz que **não tem** — ela não inventa ingrediente nem quantidade, mesma regra das rotinas.
- **Sessão em RAM com TTL de 2 h**, renovado a cada comando: cozinhar demora e a janela de conversa de 3 minutos não serve. Reiniciar a Aurora encerra a sessão (coerente com os timers).
- **"Próxima música" continua sendo do player**: os comandos de sessão só valem com receita aberta, e o padrão de "próximo" tem lookahead negativo para música/faixa/canção.
- **Timers nomeados**: "timer do bolo 40 minutos" e "timer do molho 10 minutos" coexistem; o alerta fala o nome ("Terminou o timer do molho!") e dá para cancelar ou consultar **por nome** — "cancela o timer do molho" não derruba o do bolo; "cancela os timers" derruba todos.
- **Conversões culinárias determinísticas**: `g↔kg` e `ml↔xícaras` são exatas; massa↔volume usa **tabela de densidade** (`conversions.DENSITIES`) e a resposta sempre diz "mais ou menos". Ingrediente fora da tabela **não é chutado**: a Aurora explica por que não sabe. Artigos e plurais saem certos ("uma xícara", "duas xícaras", "uma xícara e meia").

```bash
python -m refatored.kitchen --selftest                  # receitas e ajustes do modo cozinha
python -m refatored.kitchen --open "bolo de cenoura"    # abre e mostra o passo 1
python -m refatored.conversions                         # exemplos de conversão
```

### 13. Avisos proativos (eventos da casa)

- **WebSocket do Home Assistant, não polling.** A Aurora assina `state_changed` e reage na hora em que a porta abre ou a máquina desliga. Se `websocket-client` não estiver instalado, ela **continua funcionando** por REST a cada `PROACTIVE_POLL_SECONDS` — mais devagar, sem falhar.
- **Evento não mede tempo decorrido.** Quem percebe "aberta há 10 minutos" é a varredura periódica: o evento marca *desde quando* a condição vale, o tique confere o tempo. Um depende do outro — foi por isso que o desenho não é só assinar eventos.
- **Duas condições, e só duas**: `state` (com `for_minutes`) e `above`/`below` numéricos. `after_above`/`after_below` é a memória que separa **"a máquina terminou"** de "a máquina nunca ligou" — sem ela, todo power sensor zerado viraria aviso.
- **A política anti-chateação é do `notifier`**: `cooldown_minutes` por regra, `priority` (`low`/`normal`/`critical`) e `channel` (`voice`/`telegram`/`both`). No Modo Noturno só `critical` fala; o resto vai em silêncio para o celular. Tudo fica auditável em `notification_log`.
- **Regra que não dá para avaliar não avisa**: HA fora do ar ou `entity_id` errado pula o ciclo **sem** zerar o tempo decorrido (perder o sensor não pode significar "a porta fechou") e loga um WARNING por `PROACTIVE_HA_WARN_SECONDS`.
- **Nenhuma regra vem semeada.** O arquivo é seu (`config/proactive_rules.json`, modelo em `.example.json`) e o "testa o aviso" existe para você conferir a leitura antes de confiar nele.
- **Por voz:** "quais avisos estão ligados", "desliga o aviso da máquina", "ativa o aviso do forno", "testa o aviso da porta". Criar regra é editar o arquivo — frase livre para condição + limiar + tempo + prioridade é um parser grande demais para acertar em silêncio.
- **Telegram:** `/avisos`, `/avisos on <regra>`, `/avisos off <regra>`, `/avisos testar <regra>`.
- Estado em SQLite **schema v3** (`proactive_state`): `since`, `saw_above`/`saw_below`, contador e o **override** de liga/desliga, que sobrevive ao reboot sem reescrever o seu arquivo.

```bash
python -m refatored.proactive --selftest        # semântica das condições e da histerese
python -m refatored.proactive --list            # regras + status do motor
python -m refatored.proactive --test porta-aberta
python -m refatored.proactive --say "quais avisos estão ligados"
```

### 14. Insights da casa (energia e histórico)

- **Os números são calculados em Python, nunca pela LLM.** Somatórios de kWh, durações e conversões UTC → local são código. A LLM, quando ligada (`INSIGHTS_LLM_PHRASING=1`), só reescreve a frase — e o resultado é **conferido**: se algum número do template desaparecer, a frase do template volta. Número inventado em "gastei 40 kWh" é pior do que frase robótica.
- **Consumo vem da estatística de longo prazo do `recorder`** (`recorder/statistics_during_period`, só existe no WebSocket — não há rota REST). O HA entrega `change` por hora já com reset de medidor resolvido e unidade convertida; a **soma e o recorte de período** são meus.
- **Sensor sem estatística não vira zero**: sem `state_class`/estatística habilitada, o HA devolve mapa vazio e a Aurora explica o que houve — nunca estima.
- **Duração e horários usam `/api/history/period`**: "ficou ligado quanto tempo" e "que horas a porta abriu" não existem em estatística, só em histórico de estados. O estado de cada amostra vale até a seguinte, e as faixas são recortadas nas bordas do período.
- **Comparação é no mesmo horário de ontem**, não contra o dia inteiro: senão todo dia às 8h a resposta seria "hoje está 90% menor".
- **`config/home_insights.json` é obrigatório** (modelo em `.example.json`): a Aurora não sai caçando `sensor.*` no seu HA. Sem registro, ela diz que não tem sensores.
- **Cache por tipo** (`insights_cache`, schema v1): energia 10 min, duração 30 min, potência 1 min. Pergunta repetida não martela o HA nem o cartão SD.
- Retenção do `recorder` (padrão 10 dias) e `INSIGHTS_MAX_DAYS=7` limitam o período; cobertura parcial aparece na fala ("com base nas leituras que tenho").

```bash
python -m refatored.insights --selftest     # aritmética, períodos e frases
python -m refatored.insights --status       # sensores cadastrados
python -m refatored.insights --say "quanto gastei de energia hoje"
```

### 15. Reprodução de áudio e logs
- **Saída configurável**: `AUDIO_OUTPUT_DRIVER` e `AUDIO_OUTPUT_DEVICE` definem, respectivamente, o driver mpg123 (por exemplo, `alsa` ou `pulse`) e o dispositivo (por exemplo, `plughw:2,0`). Os valores padrão vazios preservam a seleção padrão do sistema. No Orange Pi, confira o dispositivo real com `aplay -l` antes de configurar; não copie o número de placa dos exemplos.
- **Cache de música validado**: URLs HTTP(S) e arquivos locais existentes são aceitos; caminhos locais antigos que não existem são descartados para permitir a atualização da playlist pelo Navidrome.
- **Logs ALSA**: por padrão, as mensagens do ALSA permanecem visíveis. `SUPPRESS_ALSA_ERRORS=1` silencia todas as mensagens C do ALSA e pode ocultar erros reais; use apenas se já tiver confirmado que o ruído é inofensivo.

---

## 📁 Estrutura de Arquivos

```text
refatored/
├── __init__.py
├── config.py             # Configurações de ambiente, caminhos, logs e validação
├── app.py                # Ponto de entrada, orquestrador do loop de eventos e modo CLI
├── storage.py            # Banco de estado das features 2.x (WAL, migrações versionadas, UTC↔local)
├── audio_manager.py      # Volume do sistema, earcons, ducking, Modo Noturno e base do barge-in
├── telegram_bot.py       # Canal remoto: long polling, allowlist estrita, botões inline e envio
├── notifier.py           # Política única de entrega (voz / Telegram / ambos), cooldown e outbox
├── telegram_router.py    # Texto livre do Telegram: cadeia de passos, um handler só, falha isolada
├── telegram_assistant.py # Aurora inteira no chat: turno de texto sem falar na casa, resposta + áudio
├── telegram_voice.py     # Áudio no Telegram: /voz on|off por chat, síntese e envio multipart
├── scheduler.py          # Jobs persistentes em SQLite: recorrência, misfire, retry e recuperação
├── lists.py              # Listas de compras/tarefas: voz, SQLite, /lista no Telegram e espelho HA
├── reminders.py          # Lembretes persistentes: parser pt-BR, confirmação, reavisos e escalonamento
├── family_messages.py    # Recados endereçados e anúncios: SQLite, entrega por voz/Telegram/presença
├── routines.py           # Rotinas e cenas: passos em SQLite, briefing sem LLM, voz e /rotinas
├── barge_in.py           # Barge-in: VAD de energia no microfone, veredito e fila de comandos
├── kitchen.py            # Modo cozinha: receitas em JSON, sessão em RAM, navegação por voz
├── conversions.py        # Conversões culinárias determinísticas (tabela de densidade)
├── proactive.py          # Avisos proativos: WebSocket do HA, regras em JSON, histerese
├── insights.py           # Insights: estatística do recorder, histórico, frases verificadas
├── llm_client.py         # Cliente LLM universal (Structured JSON, Tool Calling <=2 passos e Streaming SSE)
├── conversation_memory.py# Janela deslizante curta em RAM com TTL, anáfora HA e prefixo fixo p/ KV-Cache
├── memory_store.py       # Mini-RAG doméstico em SQLite FTS5 + Embeddings gratuitos Gemini em Python puro
├── web_search_client.py  # Cliente de busca web pluggável (Serper Google BR, Tavily e modo Free sem API key)
├── skills.py             # Timers/lembretes em thread, música atual, busca web e registro de Tools
├── speech_input.py       # Microfone, calibração, wake word ('aurora') e Whisper local
├── tts_client.py         # Cliente TTS universal pluggável (Google, ElevenLabs, OpenRouter) e normalização prosódica
├── speech_output.py      # Orquestrador de fala, streaming por frase em fila, boost ALSA e fallback estático
├── intent_router.py      # Orquestrador do fluxo: fast-path local + contexto + RAG + roteamento LLM
├── home_assistant.py     # Registro de dispositivos, parser simples/multi/anafórico e consulta de estado HA
├── music.py              # Controlador thread-safe do player de música e Navidrome
├── local_intents.py      # Hora por extenso e clima (OpenWeather)
├── prompts.py            # Prompts estruturados e versionados
├── README.md             # Esta documentação
```

---

## 🚀 Como Executar

### Sincronização do status de música com SmartLume
Ao iniciar ou parar uma faixa, a Aurora atualiza `config/music/current_song.json` e também `SmartLume/ultima_musica.json`, mantendo apenas título, artista e álbum nos arquivos compartilhados (sem persistir a URL autenticada do Navidrome). Por padrão, o SmartLume é localizado como pasta irmã da pasta `Aurora`; se estiver em outro local, configure `SMARTLUME_STATUS_FILE` com o caminho completo para `ultima_musica.json`.

### 1. Execução por Voz (Modo Principal)
Para iniciar o assistente ouvindo a palavra de ativação `"aurora"` no microfone:
```bash
python refatored/app.py
```

### 2. Execução Interativa via Terminal (Modo CLI)
Ideal para testar comandos pelo teclado, sem necessitar de microfone ou quando estiver desenvolvendo remotamente:
```bash
python refatored/app.py --cli
```

---

## 🧪 Suíte de Testes Automatizados

Para rodar todos os testes unitários (executa em menos de 1 segundo, sem requisições de rede externas):
```bash
python -m unittest discover refatored/tests
```

### Diagnóstico do canal remoto (Orange Pi)

```bash
python -m refatored.telegram_bot --selftest    # valida token (getMe) e a allowlist, sem enviar nada
python -m refatored.lists                     # mostra as listas e se o espelho HA está ativo
python -m refatored.lists --add "café, açúcar"
python -m refatored.reminders                   # lembretes ativos, reavisos e janela de confirmação
python -m refatored.reminders --add "daqui a 2 minutos de testar o aviso"
python -m refatored.scheduler --tick            # dispara o lembrete vencido na hora
python -m refatored.family_messages             # mapa de moradores e recados pendentes
python -m refatored.family_messages --add "recado pro joao: a chave está no gancho"
```

### Diagnóstico de áudio e estado (Orange Pi)

```bash
python -m refatored.storage --selftest          # schema, WAL, tabelas, fuso
python -m refatored.audio_manager --selftest    # volume, backend de ducking, earcons
python -m refatored.audio_manager --selftest --play   # toca todos os earcons
```

### Consulta do clima

A resposta do clima usa descrições curtas em português brasileiro, além de temperatura, sensação térmica, umidade e velocidade do vento.

Os testes cobrem:
- Parsing de "ligar" vs "desligar" e rejeição de negações.
- Prevenção de injeção de parâmetros maliciosos sobre `entity_id`.
- Extração de JSONs aninhados e blocos Markdown.
- Roteamento e chamadas determinísticas sem LLM.
- Comandos musicais e imunidade a falsos positivos (ex: "música para relaxar").
- Formatação de horários em português.
