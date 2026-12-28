# Alexa Agent Bridge

[English](README.md)

Ponte de voz bidirecional que conecta a **Amazon Alexa** (via **Voice Monkey v3**) a múltiplos agentes de código por IA, empacotada como um único **plugin do Antigravity**, com avisos automáticos de conclusão e **13 locales oficiais da Alexa**.

## Agentes suportados

| Backend (`BACKEND=`) | Como executa | Descoberta de projetos |
|---|---|---|
| `antigravity` *(padrão)* | API local `ConversationService` + `/notify` | Descoberta automática (melhor esforço) via `conversation_summaries.db` + `bridge/config.json` |
| `dsh` ([DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)) | `dsh --profile headless "<ordem>"` | Subpastas de `PROJECTS_BASE_DIR` + `bridge/config.json` |
| `claude` (Claude Code CLI) | `claude -p "<ordem>"` | Subpastas de `PROJECTS_BASE_DIR` + `bridge/config.json` |
| `codex` (OpenAI Codex CLI) | `codex exec "<ordem>"` | Subpastas de `PROJECTS_BASE_DIR` + `bridge/config.json` |

> **Por que não Freebuff nem os apps desktop?** O Freebuff não tem modo headless/flag de prompt (fica travado esperando TTY), e os apps desktop de Claude e ChatGPT não expõem uma API local de conversas como o Antigravity.
>
> **Iniciante em CLI?** Veja o passo a passo completo em [backends-setup.md](skills/alexa-setup/references/backends-setup.md) para instalar e autenticar `antigravity`, `claude`, `codex` ou `dsh`.

## Recursos

- **Fluxo de voz em 2 etapas ou em 1 frase:**
  - *"Eco, abrir protocolo"* → *"Qual o protocolo?"* → *"`<projeto>`"* → *"O que deseja?"* → *"`<ordem>`"* → *"Iniciando protocolo `<projeto>`."*
  - **Troca de agente por letra grega** quando você usa vários agentes ao mesmo tempo (fale antes do projeto ou com preposição, ex.: `"delta arena"`, `"arena no gama"`): **Alfa** (`antigravity`), **Delta** (`dsh` / DeepSeek Harness), **Gama** (`claude`), **Ômega** (`codex`). Sem letra grega, usa o `BACKEND` padrão.
  - Projetos desconhecidos perguntam *"Protocolo desconhecido. Devo criá-lo?"* — diga *"sim"* para criar a pasta (se `PROJECTS_BASE_DIR` estiver definido) e iniciar a tarefa.
- **13 locales oficiais da Alexa** (9 arquivos de idioma em `bridge/locales/`):
  `pt-BR`, `en-US`, `en-GB`, `es-ES`, `es-MX`, `es-US`, `fr-FR`, `fr-CA`, `de-DE`, `it-IT`, `nl-NL`, `ja-JP` (prefixo sem espaços) e `hi-IN`.
  *(A Alexa não oferece chinês nem `pt-PT`; usuários em Portugal devem usar `pt-BR`.)*
- **Notificador unificado (`alexa-protocol-notifier` integrado):**
  - O hook `Stop` do Antigravity anuncia automaticamente tarefas concluídas sem chamadas extras ao modelo.
  - O `config.json` compartilhado controla pausa (`enabled`), horário silencioso (`quietHours`) e apelidos de pronúncia (`projectAliases`) nos dois sentidos.
  - Conversas iniciadas pela Alexa são ignoradas pelo hook `Stop` (`skipBridgeConversations: true`) para nunca tocar anúncio duplicado.
- **Zero dependências externas:** biblioteca padrão do Python 3.10+ em `bridge/` e do Node.js 22+ em `scripts/`.
- **Auto-cura em 2 camadas (invisível, sem janelas piscando):**
  - Sob demanda no `server.py` (`AUTO_HEAL_ON_ERROR=true`): se uma tarefa falhar (ex.: token do Antigravity rotacionado), recarrega `.env` e projetos **1x** e repete o comando **1x**.
  - Watchdog opcional (`AutoHeal.bat` / `watchdog.ps1`): verifica `server.py`, `cloudflared` e a URL pública a cada **120s** (ajustável com `-IntervalSeconds`, ou checagem única com `-Once`) rodando oculto (`-WindowStyle Hidden`). Use `Stop.bat` para encerrar tudo.
- **Skill de configuração guiada (`/alexa-setup`):** conduz pré-requisitos, Voice Monkey, criação da skill via ASK CLI (sem clicar no Developer Console) e testes.

## Início rápido (Windows PowerShell 5.1)

1. Instale o plugin em `%USERPROFILE%\.gemini\config\plugins\alexa-agent-bridge`.
2. Rode `/alexa-setup` no Antigravity — ou configure manualmente:
   - Copie `config.example.json` → `config.json`, `bridge/.env.example` → `bridge/.env` e `bridge/config.example.json` → `bridge/config.json`.
   - Preencha `BACKEND`, `BRIDGE_LOCALE`, `VOICEMONKEY_TOKEN`, `VOICEMONKEY_DEVICE` e `PROJECTS_BASE_DIR` (obrigatório para `dsh`/`claude`/`codex`).
   - Gere o modelo com seus projetos reais: `py -3 bridge\tools\build_model.py --locale pt-BR --discover`.
   - Autentique a ASK CLI (`$env:NODE_OPTIONS='--use-system-ca'; ask configure`, respondendo **não** para AWS) e dê duplo clique em `bridge\scripts\Start.bat` (ou `AutoHeal.bat`).

## Notas e limitações

- **Windows na v1:** scripts em PowerShell 5.1; suporte a macOS/Linux fica para a v2.
- **Reinício do Antigravity (limitação na sincronização de porta/token):** os hooks `SessionStart` e `Stop` atualizam automaticamente `ANTIGRAVITY_LS_ADDRESS` e `ANTIGRAVITY_CSRF_TOKEN` no `bridge/.env` quando o Antigravity reinicia em uma nova porta/token (e o `server.py` os relê antes do envio). Porém, **se o Antigravity reiniciar e você falar com a Alexa *antes* de abrir uma conversa ou enviar qualquer mensagem no Antigravity**, nenhum hook terá disparado ainda — então o bridge continuará com a porta/token antigos até você iniciar ou concluir qualquer interação no Antigravity (ou rodar `bridge\scripts\start.ps1` de dentro do Antigravity).
- **Descoberta automática do Antigravity (melhor esforço):** lê `~/.gemini/antigravity/conversation_summaries.db` em modo somente leitura. Como é um arquivo interno e não documentado, se o schema mudar em uma atualização futura, o bridge cai para os apelidos do `bridge/config.json` e sinaliza `discovery_warning` no `/health`.
- **Migração do `alexa-protocol-notifier` antigo:** desative ou desinstale o plugin antigo depois de ativar o `alexa-agent-bridge` para evitar avisos duplicados.
- **Segurança:** `/alexa` valida `ALEXA_SKILL_ID` quando configurado, e `/notify` aceita apenas loopback (ou `NOTIFY_SECRET`). A validação da assinatura da requisição da Alexa fica para a v2. Nunca versione `.env`, `config.json`, logs ou `state/`.

## Testes

```powershell
py -3 -m unittest discover -s bridge\tests -v
```

## Licença

[MIT](LICENSE) — © 2026 [yakinrei](https://github.com/yakinrei)
