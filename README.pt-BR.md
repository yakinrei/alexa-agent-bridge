# Alexa Agent Bridge

[English](README.md) · [Changelog](CHANGELOG.md)

Ponte de voz bidirecional que conecta a **Amazon Alexa** a múltiplos agentes de código por IA, empacada como um único **plugin do Antigravity**, com **avisos locais ilimitados na Echo**, **túnel HTTPS fixo (Tailscale Funnel)** e **13 locales oficiais da Alexa**.

## Agentes suportados

| Backend (`BACKEND=`) | Letra grega | Como executa | Notificador de conclusão |
|---|---|---|---|
| `antigravity` *(padrão)* | **Alfa** | API local `ConversationService` + `/notify` | Hook `Stop` do Antigravity (`stop-alexa-hook.js`) |
| `dsh` ([DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)) | **Delta** | `dsh --profile headless "<ordem>"` | Plugin Cordis `agent/turn-stopping` (`dsh-alexa-notifier.mjs`) |
| `claude` (Claude Code CLI) | **Gama** | `claude -p "<ordem>"` | Hook `Stop` do Claude Code (`claude-alexa-hook.js`) |
| `codex` (OpenAI Codex CLI / Desktop) | **Ômega** | `codex exec "<ordem>"` | Hook `notify` do Codex com `--chain` (`codex-alexa-notifier.js`) |

> **Por que não Freebuff nem os chats web/desktop comuns?** O Freebuff não tem flag headless/não interativa, e os apps de chat comuns do Claude e ChatGPT não expõem API local nem hooks.
>
> **Iniciante em CLI?** Veja o passo a passo completo em [backends-setup.md](skills/alexa-setup/references/backends-setup.md).

## Por que mudamos a arquitetura (v1.1)

Veja os detalhes em [CHANGELOG.md](CHANGELOG.md):
- **Saída de voz (Echo TTS) — de Voice Monkey → daemon local `alexa-remote2` (`127.0.0.1:8788`):**
  A cota mensal gratuita do Voice Monkey (`HTTP 429 MONTHLY_QUOTA_EXCEEDED`) acaba rápido quando vários agentes mandam resumos. O daemon local `alexa-remote2` fala direto na Echo com a voz nativa da Alexa (`speak` ou `announcement`), **sem cota mensal** e com menor latência. Voice Monkey e TTS offline do Windows (`System.Speech`) continuam disponíveis como fallbacks opcionais (`TTS_PROVIDER=auto`).
- **Entrada de voz (túnel HTTPS) — de Cloudflare Quick Tunnel → Tailscale Funnel (`TUNNEL_PROVIDER=tailscale`):**
  Os túneis rápidos `*.trycloudflare.com` não têm garantia de uptime e podem retornar `NXDOMAIN` (`Status=3`) no DNS mesmo conectados. O **Tailscale Funnel** entrega uma **URL HTTPS fixa gratuita** (`https://<maquina>.<tailnet>.ts.net/alexa`), certificado Let's Encrypt automático (`sslCertificateType: "Trusted"`) e persistência nativa em segundo plano (`--bg`). O `cloudflared` continua suportado como opção padrão.

## Recursos

- **Fluxo de voz em 2 etapas ou em 1 frase:**
  - *"Eco, abrir protocolo"* → *"Qual o protocolo?"* → *"`<projeto>`"* → *"O que deseja?"* → *"`<ordem>`"* → *"Iniciando protocolo `<projeto>`."*
  - **Troca de agente por letra grega:** diga `"delta arena"` ou `"arena delta"` para direcionar a tarefa quando vários agentes rodam ao mesmo tempo (**Alfa**, **Delta**, **Gama**, **Ômega**).
  - Projetos desconhecidos perguntam *"Protocolo desconhecido. Devo criá-lo?"*.
- **13 locales oficiais da Alexa** (9 arquivos de idioma em `bridge/locales/`):
  `pt-BR`, `en-US`, `en-GB`, `es-ES`, `es-MX`, `es-US`, `fr-FR`, `fr-CA`, `de-DE`, `it-IT`, `nl-NL`, `ja-JP` (prefixo sem espaços) e `hi-IN`.
  *(A Alexa não oferece chinês nem `pt-PT`; usuários em Portugal devem usar `pt-BR`.)*
- **Notificador unificado e ilimitado (sem avisos duplicados):**
  - O `config.json` compartilhado controla pausa (`enabled`), horário silencioso (`quietHours`) e apelidos (`projectAliases`) para todos os agentes.
  - Execuções iniciadas pela Alexa marcam `ALEXA_BRIDGE_ORIGIN=1` (ou `[Origin: Alexa | ...]`) para nunca tocar anúncio duplicado.
  - O pacote `alexa-remote2` e o cookie da Amazon ficam **fora do repositório** em `%USERPROFILE%\.alexa-agent-bridge\local-tts` — mantendo o plugin com **zero dependências**.
- **Core de orquestração em tempo real (v1.3–v1.7.3 — desacoplado da Alexa):**
  - **Fila persistente em SQLite** (`bridge/task_store.py`, modo WAL) com IDs sequenciais (`#1, #2...`), estados (`queued` / `running` / `done` / `failed` / `cancelled`), timeout padrão de **7 dias (`604800s`)** com heartbeat de 15s, reconciliação por timestamp de criação (`pid_started_at`, marcando processos irrecuperáveis como `orphaned` sem matar PIDs reutilizados ou legados com `NULL`), recuperação automática de tarefas `queued` após reinício, lock de instância única (`bridge/instance_lock.py`) e classificação estruturada de erros.
  - **Perfis de permissão e aprovação manual:** `trusted` (padrão), `restricted` (exige Docker + `cwd` validado, força `--network=none`, allowlist estrita `RESTRICTED_ENV_ALLOWLIST` sem encaminhar chaves de API do host e falha fechado em `host` ou `antigravity`) e `manual_approval` (`permissionProfile` em `POST /tasks`, segurada em `queued / awaiting_approval` até aprovação atômica via `POST /tasks/<id>/approve` ou botão **Aprovar** na UI). Configure `ALEXA_DEFAULT_PERMISSION_PROFILE` para aplicar `restricted` ou `manual_approval` por padrão tanto em tarefas quanto na criação de projetos por voz.
  - **Controle de concorrência (`TaskScheduler`):** limite global `MAX_CONCURRENT_TASKS` (padrão `2`) + máximo de **1 tarefa ativa por projeto** (a segunda fica `queued` e começa automaticamente ao término da primeira), com proteção contra `task_id` duplicado.
  - **Intents de voz para status e cancelamento** nos 13 locales (`StatusIntent`, `CancelTaskIntent`): *"qual o status?"*, *"status do projeto Arena"*, *"status da tarefa 6"*, *"cancelar projeto Arena"*, *"cancelar tarefa 6"*, além de anunciar `"Tarefa N."` ao iniciar.
  - **UI de monitoração em tempo real** em `http://127.0.0.1:8787/ui` (seletor dos 13 idiomas, modal de **Log** por tarefa com botão Copiar, botões **Repetir** / **Aprovar**, botão **Limpar** abaixo da tabela que reseta os IDs para `#1` quando não há tarefas ativas e seletor opcional **Sandbox: Host / Docker** com controles configuráveis de **CPU e RAM**) via **Server-Sent Events (`GET /events`)** + API REST local (`GET/POST /tasks`, `POST /tasks/clear`, `POST /tasks/<id>/retry` com `Idempotency-Key` preservando `permissionProfile`, `POST /tasks/<id>/approve`, `GET/POST /settings`, `GET /tasks/<id>`, `POST /tasks/<id>/cancel`) — tudo bloqueado externamente via proxy sem `NOTIFY_SECRET`. O `GET /health` público retorna apenas `{"ok": true}`.
  - **Cancelamento real da árvore de processos** via `subprocess.Popen` (`taskkill /T /F` no Windows / sessão dedicada `start_new_session` e kill do process group no POSIX) e **sandbox Docker opcional** (`SANDBOX_MODE=host|docker` em `bridge/sandbox.py` + template não-root `USER node` em `bridge/Dockerfile.sandbox`): o modo padrão `host` oferece apenas guardrails de `cwd` e remoção de segredos do bridge (não é isolamento de SO, sem exigir Docker); o modo opcional `docker` ativa `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--read-only`, `--tmpfs /tmp`, limites de CPU/RAM/PIDs, limpeza de containers nomeados (`aab-task-<id>`) e suporte a usuário não-root (UID `0` bloqueado salvo `SANDBOX_ALLOW_ROOT=true`).
  - **Interface formal `TTSProvider` (`bridge/tts.py`)** desacoplando `alexa_remote`, `voicemonkey` e `windows_tts` do motor de orquestração.
- **Auto-cura em 2 camadas (invisível, sem janelas piscando):**
  - `server.py` (`AUTO_HEAL_ON_ERROR=true`): recarrega `.env`/projetos **1x** e repete o comando **1x** em erro.
  - Auto-cura do TTS local (`alexa-lib.js`, `server.py`, `watchdog.ps1`): reinicia o daemon `8788` oculto se cair, chama `POST /reload` **1x** e repete em erro `500`/`503`, renova o cookie sozinho a cada 4 dias e, se a Amazon revogar a sessão, **apenas abre a página de login no navegador uma única vez** (cooldown de 30 min) para você mesmo entrar.
  - Watchdog opcional (`AutoHeal.bat` / `watchdog.ps1`): monitora `server.py`, daemon `8788`, túnel ativo (`tailscale` ou `cloudflared`) e URL pública a cada **120s**, totalmente oculto (`-WindowStyle Hidden`). Use `Stop.bat` para encerrar tudo.

## Início rápido (Windows PowerShell 5.1)

1. Instale o plugin em `%USERPROFILE%\.gemini\config\plugins\alexa-agent-bridge`.
2. Rode `/alexa-setup` no Antigravity — ou configure manualmente:
   - Copie `config.example.json` → `config.json`, `bridge/.env.example` → `bridge/.env` e `bridge/config.example.json` → `bridge/config.json`.
   - Defina `BACKEND`, `BRIDGE_LOCALE` e `PROJECTS_BASE_DIR` (obrigatório para `dsh`/`claude`/`codex`).
   - *(Recomendado — TTS local ilimitado)* Execute `bridge\scripts\LoginAlexaLocal.bat` uma vez para instalar o `alexa-remote2` fora do repo e fazer login na Amazon pelo navegador (`TTS_PROVIDER=auto`).
   - *(Recomendado — URL HTTPS fixa)* Instale o Tailscale (`winget install --id Tailscale.Tailscale -e --source winget`), rode `tailscale up` e `tailscale funnel --bg --https=443 http://127.0.0.1:8787`, e defina `TUNNEL_PROVIDER=tailscale` no `bridge/.env`.
   - Gere o modelo com seus projetos reais: `py -3 bridge\tools\build_model.py --locale pt-BR --discover`.
   - Autentique a ASK CLI (`$env:NODE_OPTIONS='--use-system-ca'; ask configure`, respondendo **não** para AWS) e execute `bridge\scripts\Start.bat` (ou `AutoHeal.bat`).

## Notas e limitações

- **Windows + macOS/Linux:** scripts em PowerShell 5.1 (`bridge\scripts\Start.bat` / `AutoHeal.bat` / `Stop.bat`) no Windows, mais o launcher leve `bridge/scripts/start.sh` para macOS e Linux.
- **Tailscale Funnel vs. rede local:** uma Alexa Custom Skill exige um endpoint HTTPS público (porta `443`) acessível pela nuvem da Amazon. O Tailscale Funnel oferece URL fixa `*.ts.net` grátis com limite de uso justo de banda (plano Personal, uso não comercial) — mais que suficiente para webhooks JSON de ~1–3 KB. Os avisos de conclusão via `alexa-remote2` já não usam túnel nenhum.
- **Reinício do Antigravity (limitação na sincronização de porta/token):** os hooks `SessionStart` e `Stop` estão preparados para sincronizar `ANTIGRAVITY_LS_ADDRESS` e `ANTIGRAVITY_CSRF_TOKEN` no `bridge/.env` (e o `server.py` os relê antes do envio). Porém, o Antigravity filtra variáveis `ANTIGRAVITY_*` de servidores MCP de plugins e pode não expô-las aos hooks antes de uma interação. Se reiniciar o Antigravity e as ordens falharem com conexão recusada, rode `bridge\scripts\start.ps1` de dentro do Antigravity.
- **Descoberta automática do Antigravity (melhor esforço):** lê `~/.gemini/antigravity/conversation_summaries.db` em modo somente leitura. Se o schema mudar em uma atualização futura, cai para os apelidos do `bridge/config.json` e sinaliza `discovery_warning` no `/health`.
- **Migração do `alexa-protocol-notifier` antigo:** desative ou desinstale o plugin antigo depois de ativar o `alexa-agent-bridge` para evitar avisos duplicados.
- **Segurança (v1.2–v1.7.3 — fail-closed por padrão):**
  - Verificação criptográfica das requisições `/alexa` em [bridge/alexa_security.py](bridge/alexa_security.py): validação estrita de `SignatureCertChainUrl` contra SSRF (`https`, `s3.amazonaws.com`, porta `443`, path `/echo.api/` normalizado, sem redirecionamentos), cadeia X.509 e raiz confiável, SAN `echo-api.amazon.com`, assinatura `Signature-256` (RSA-SHA256) / `Signature` (RSA-SHA1) sobre o corpo bruto, janela de ±150s em `request.timestamp`, `request.requestId` obrigatório quando `VERIFY_ALEXA_SIGNATURE=true` e **idempotência persistente por `requestId`** em SQLite (`consumed_requests`) com cache da resposta `200` e recuperação de requisições `in_flight` vinculadas a `task_id` (`pip install -r bridge/requirements-security.txt`).
  - Validação de `ALEXA_SKILL_ID` em tempo constante (`hmac.compare_digest`), **fail-closed por padrão** (`REQUIRE_ALEXA_SKILL_ID=true` retorna `HTTP 403` se vazio).
  - Proteção contra loopback falso via proxy reverso em endpoints administrativos (`/tasks`, `/settings`, `/notify`, `/test-voice`, `/ui`, `/events`): requisições com cabeçalhos de encaminhamento (`X-Forwarded-For`, `Tailscale-Funnel-Request`, `CF-Connecting-IP`, etc.) são bloqueadas sem `NOTIFY_SECRET`. Use `REQUIRE_NOTIFY_SECRET=true` para desativar completamente o fallback de loopback.
  - Redação global de logs (`_SecretRedactingFormatter` + `redact_secrets()`) removendo chaves de API, tokens Bearer, JWTs e chaves privadas PEM nas mensagens **e** nos tracebacks `exc_info`.
  - Trade-offs conhecidos: `trusted` + `host` continuam como padrão para facilitar o setup local (recomenda-se `ALEXA_DEFAULT_PERMISSION_PROFILE=manual_approval` ou `restricted` + Docker para projetos não confiáveis), `restricted` não encaminha chaves de API do host por segurança, e `retry` reexecuta a ordem sem rollback automático via `git worktree`.
  - Nunca versione `.env`, `config.json`, `alexa-cookie.json`, logs ou `state/`.

## Testes

```powershell
py -3 -m unittest discover -s bridge\tests -v
```

## Licença

[MIT](LICENSE) — © 2026 [yakinrei](https://github.com/yakinrei)
