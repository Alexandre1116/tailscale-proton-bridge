<div align="center">

<img src="docs/media/logo.svg" alt="Tailscale VPN Bridge" width="112" height="112">

# Tailscale VPN Bridge

**Encaminhe o tráfego privado do Tailscale por qualquer fornecedor WireGuard ou OpenVPN, com um container Docker por exit node.**

<a href="https://alexandre1116.github.io/tailscale-vpn-bridge/">Site (em inglês)</a> &middot; <a href="https://github.com/Alexandre1116/tailscale-vpn-bridge/releases/latest">Releases</a> &middot; <a href="#instalação-rápida-recomendada-via-cli">Instalação rápida</a> &middot; <a href="#web-ui-de-configuração">Web UI</a> &middot; <a href="README.md">English</a>

<a href="https://buymeacoffee.com/alexandre1116"><img src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black" alt="Buy Me a Coffee"></a>

[![Docker Build](https://img.shields.io/badge/docker-ready-blue.svg?logo=docker)](https://www.docker.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Tailscale](https://img.shields.io/badge/Tailscale-Exit_Node-informational?logo=tailscale)](https://tailscale.com)
[![VPN](https://img.shields.io/badge/VPN-WireGuard_%2F_OpenVPN-informational)](#)
[![Multi-Arch](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-brightgreen)](#)

</div>

O Tailscale VPN Bridge transforma um ficheiro WireGuard <code>.conf</code> ou OpenVPN <code>.ovpn</code> num exit node do Tailscale. Adiciona os nós numa Web UI com configuração guiada, liga ou desliga cada um e vê o tráfego em tempo real. Qualquer dispositivo da sua tailnet pode usar o nó, e o tráfego de internet sai pelo seu fornecedor de VPN.

Cada exit node é um dispositivo Tailscale com IP próprio, tal como a Web UI. Funciona com Proton VPN, Mullvad, NordVPN, IVPN, Windscribe ou o seu próprio servidor.

Release atual: [`v1.1.0`](https://github.com/Alexandre1116/tailscale-vpn-bridge/releases/tag/v1.1.0)

Esta versão beta destina-se à validação nas plataformas indicadas na matriz
abaixo. Teste o bloqueio de tráfego quando a VPN cai antes de usar a bridge
com tráfego de produção.

```mermaid
graph LR
    subgraph Tailnet ["Sua Rede Tailnet"]
        A[📱 Telemóvel] -->|Tráfego Tailscale Seguro| C[🐳 Bridge Exit Node]
        B[💻 Portátil] -->|Tráfego Tailscale Seguro| C
    end

    subgraph DockerBridge ["Container Docker"]
        C -->|iptables NAT & Kill Switch| D[🔒 WireGuard / OpenVPN]
    end

    subgraph VPNNetwork ["Fornecedor de VPN"]
        D -->|Túnel Encriptado| E[🌍 Servidor VPN]
    end

    E -->|IP público da VPN| F[🌐 Internet Pública]
```

---

## Veja antes de instalar

Uma visita de 2 minutos ao primeiro arranque numa instalação limpa: iniciar sessão, o assistente em quatro passos, o primeiro exit node, a adição de um segundo com código QR e as Definições. Reproduz-se aqui mesmo. Clique numa imagem para abrir o vídeo em qualidade total.

<table>
  <tr>
    <td align="center"><a href="docs/media/first-setup-light.mp4"><img src="docs/media/first-setup-light.gif" alt="Modo claro: primeiro arranque" width="440"></a><br><sub>Modo claro</sub></td>
    <td align="center"><a href="docs/media/first-setup-dark.mp4"><img src="docs/media/first-setup-dark.gif" alt="Modo escuro: primeiro arranque" width="440"></a><br><sub>Modo escuro</sub></td>
  </tr>
</table>

A Web UI segue a definição clara ou escura do seu sistema.

---

## Diferenças face ao Gluetun

O [Gluetun](https://github.com/qdm12/gluetun) é um excelente container cliente de VPN, com muitos fornecedores integrados, e a forma habitual de pôr outros containers atrás de uma VPN. O Tailscale VPN Bridge resolve outro problema: a VPN aparece como um **exit node do Tailscale**, e o telemóvel ou o portátil escolhe-o na app do Tailscale.

| | Tailscale VPN Bridge | Gluetun |
|---|---|---|
| Uso principal | Exit nodes para a tailnet | Pôr containers atrás de uma VPN |
| Tailscale | Integrado, um dispositivo por nó | Tem de o juntar e ligar |
| Configuração VPN | Envia o seu `.conf` ou `.ovpn` | Escolhe fornecedor e servidor numa lista |
| Vários nós | Sim, cada um com o seu interruptor | Um container por túnel |
| Web UI | Configuração, tráfego em tempo real, updates | Servidor de controlo (API) |

Use o Gluetun para encaminhar containers por um fornecedor no mesmo anfitrião. Use este projeto para escolher um país na app do Tailscale em qualquer dispositivo.

---

## Requisitos Prévios

1. **Conta Proton VPN** (o plano Free/Gratuito é totalmente compatível).
2. **Conta Tailscale** com acesso à consola de administração.
3. **Docker e Docker Compose** instalados na máquina hospedeira (PC, Servidor, Synology/QNAP NAS ou Raspberry Pi).

---

## Instalação Rápida (Recomendada via CLI)

Para facilitar todo o processo de instalação e configuração, criamos um script interativo em Python que cria as pastas necessárias automaticamente, ajuda-o a gerar o ficheiro `.env` e inicia o container Docker de forma guiada.

Basta abrir o seu terminal na pasta do projeto e executar:

```bash
python setup.py
```

Siga as instruções indicadas no ecrã! Se preferir realizar a configuração de forma manual, siga o guia passo a passo abaixo.

---

## Passo a Passo de Configuração Manual

### Passo 1: Preparar as Pastas de Configuração
Crie a estrutura de pastas no diretório do projeto para colocar os seus ficheiros da VPN (já criadas se clonou com `.gitkeep`):
* Para **WireGuard** (Recomendado): `./vpn/wireguard/`
* Para **OpenVPN**: `./vpn/openvpn/`

---

### Passo 2: Obter os Ficheiros da Proton VPN

Pode optar por uma das duas vias (a Proton VPN suporta ambas no plano gratuito):

#### Opção A: WireGuard (Recomendado - Mais rápido e menor consumo de CPU)
1. Inicie sessão no seu painel em [account.protonvpn.com](https://account.protonvpn.com).
2. No menu esquerdo, vá a **Downloads** e clique no separador **WireGuard configuration**.
3. Defina um nome para a configuração, selecione a plataforma (**Linux**), ative o **VPN Accelerator** e selecione um servidor gratuito (Free server).
4. Clique em **Create** e depois faça o **Download** do ficheiro `.conf`.
5. Renomeie o ficheiro descarregado para `protonvpn.conf` e coloque-o na pasta:
   `./vpn/wireguard/vpn.conf`

#### Opção B: OpenVPN (Alternativa)
1. No painel [account.protonvpn.com](https://account.protonvpn.com), no menu **Downloads**, selecione **OpenVPN configuration files**.
2. Escolha a plataforma (**Linux**), o protocolo (**UDP** recomendado) e descarregue um perfil de servidor gratuito.
3. Renomeie o ficheiro para `protonvpn.ovpn` e coloque-o na pasta:
   `./vpn/openvpn/vpn.ovpn`
4. Na mesma página da conta Proton, procure por **OpenVPN / IKEv2 username and password** e copie o utilizador e a palavra-passe fornecidos (são diferentes dos seus dados de login normais).
   * Pode colocar estes valores no ficheiro `.env` (variáveis `VPN_USER` e `VPN_PASSWORD`), **OU**
   * Criar um ficheiro de texto chamado `credentials.txt` contendo o utilizador na primeira linha e a palavra-passe na segunda linha, guardando-o na pasta `./vpn/openvpn/credentials.txt`.

---

### Passo 3: Configurar o Ficheiro `.env`

1. Copie o ficheiro de exemplo `.env.example` para `.env`:
   ```bash
   cp .env.example .env
   ```
2. Abra o `.env` e preencha as variáveis:
   * **`TS_AUTHKEY`**: Obtenha na consola do Tailscale em **Settings -> Keys -> Generate Auth Key**. Para uma bridge de longa duração, use uma chave reutilizável e pré-autorizada. Se deixar em branco, autentique através do link apresentado nos logs e na Web UI.
   * **`VPN_TYPE`**: Defina como `wireguard` ou `openvpn` (ou deixe `auto` para deteção automática do ficheiro presente).
   * **`TS_HOSTNAME`**: O nome que deseja dar a este Exit Node na sua consola Tailscale (ex: `tailscale-vpn-bridge`).
   * (Apenas para OpenVPN se não usar `credentials.txt`): Insira o `VPN_USER` e `VPN_PASSWORD`.
   * **`WEBUI_USERNAME`** e **`WEBUI_PASSWORD`**: Credenciais obrigatórias da Web UI. A Web UI não inicia com a password vazia.

---

### Passo 4: Iniciar os contentores

Com todas as configurações preparadas, inicie os containers:

```bash
docker compose up -d
```

Isto descarrega as imagens já construídas (amd64 e arm64) do GitHub Container Registry, por isso nada é compilado na sua máquina. Para construir a partir do código, por exemplo depois de o editar, use `docker compose up -d --build`.

Pode acompanhar a inicialização e os logs usando:
```bash
docker compose logs -f
```

---

### Passo 5: Aprovar o Exit Node no Tailscale

Por questões de segurança, novos nós que anunciam capacidade de Exit Node precisam ser aprovados manualmente na sua conta Tailscale:

1. Aceda à consola de administração da Tailscale ([login.tailscale.com](https://login.tailscale.com)).
2. Vá a **Machines** e procure pelo seu nó (ex: `tailscale-vpn-bridge`).
3. Clique nos **três pontos (...)** à direita da máquina e selecione **Edit route settings**.
4. Ative a opção **Use as exit node** e salve.

Pronto! O seu Exit Node está totalmente ativo e pronto para uso.

---

## Web UI de Configuração

Além do terminal, o projeto inclui uma interface web intuitiva para gerir a bridge sem precisar de aceder ao host por SSH:

1. Após `docker compose up -d --build`, aceda a `http://<ip-do-host>:8080` (a porta é configurável através de `WEBUI_PORT` no `.env`).
2. **Autenticação**: Defina `WEBUI_USERNAME`/`WEBUI_PASSWORD` no `.env` antes de iniciar a Web UI. A password vazia impede o arranque.
3. **Assistente Inicial**: Na primeira utilização, a Web UI abre automaticamente um assistente de 4 passos com suporte para arrastar e largar os ficheiros de VPN.
4. **Link de Login Manual**: Se não definir `TS_AUTHKEY`, o link para autenticar o Tailscale surge em destaque diretamente na Web UI.
5. **Aplicação de Alterações**: Por segurança (para não expor o socket do Docker à Web UI), após gravar alterações no painel recrie ambos os serviços:
   ```bash
   docker compose up -d --build vpn-tailscale-bridge webui
   ```

6. **Atualizações**: O painel consulta a release estável mais recente no GitHub e mostra um aviso quando existe uma versão nova. Use **Install available update** para atualizar com um clique. Em **Automatic updates**, ative a verificação diária e escolha a hora local do anfitrião. Quando encontrar uma release nova, o updater instala-a e reconstrói os dois serviços.

### Vários exit nodes e localizações

A Web UI permite criar vários perfis Proton VPN no mesmo bridge. Cada perfil tem:

* um ficheiro WireGuard ou OpenVPN;
* uma identidade Tailscale e um hostname próprio;
* uma interface VPN e uma tabela de routing isoladas.

Depois de reiniciar o bridge, os perfis aparecem na aplicação Tailscale como exit nodes separados, por exemplo `protonvpn-portugal` e `protonvpn-netherlands`. A escolha do exit node é feita no dispositivo Tailscale do utilizador. A Web UI gere os perfis e mostra o estado de cada um.

Na Web UI, use **Add profile**, carregue o ficheiro descarregado da Proton e indique uma auth key reutilizável do Tailscale. Grave e aplique a configuração com:

```bash
docker compose up -d --build vpn-tailscale-bridge webui
```

Os perfis ficam em `./vpn/profiles/<id>/`. Cada perfil cria um dispositivo Tailscale separado, por isso conta para o limite de dispositivos da sua Tailnet. O modo multi-localização é ativado por defeito; defina `MULTI_PROFILE_ENABLED=0` para continuar a usar apenas a configuração legacy.

Quando existe pelo menos um perfil válido, os valores legacy em `./vpn/wireguard`, `./vpn/openvpn` e no `.env` deixam de ser usados pelo bridge.
O dashboard também mostra o número de dispositivos com sessões encaminhadas ativas através do exit node. A contagem vem da tabela de connection tracking do bridge. Por isso, representa dispositivos observados recentemente no plano de dados, não todos os dispositivos que escolheram o exit node mas estão sem tráfego.

### Configurar o updater

O updater é um serviço separado. Apenas ele tem acesso ao Docker socket; a Web UI comunica através de `./updater/state`. Em Linux/Synology, defina no `.env` o caminho absoluto do projeto no anfitrião:

```dotenv
APP_VERSION=v1.1.0
GITHUB_REPOSITORY=Alexandre1116/tailscale-vpn-bridge
AUTO_UPDATE_ENABLED=0
AUTO_UPDATE_HOUR=03:00
UPDATE_HOST_PROJECT_PATH=/volume1/docker/tailscale-vpn-bridge
```

Depois inicie todos os serviços:

```bash
docker compose up -d --build
```

`AUTO_UPDATE_ENABLED=0` deixa as atualizações sob controlo manual. O updater instala apenas tags de releases válidas e recusa continuar se existirem alterações locais no Git. O serviço consulta a API pública de releases do GitHub. Se a rede estiver indisponível, a última informação permanece visível e a tentativa seguinte é feita normalmente. O updater também recusa continuar se `UPDATE_HOST_PROJECT_PATH` estiver vazio ou for diferente do caminho montado.

### Docker dentro de um container LXC (Proxmox)

Se a bridge não arrancar em Docker-in-LXC por causa do AppArmor, defina `BRIDGE_SECURITY_OPT=apparmor=unconfined` no `.env` em vez de editar o `docker-compose.yml`. Alterações locais bloqueiam o updater.

Dentro de um LXC, o `/proc/sys` é só de leitura para os contentores e alguns recursos do kernel estão restringidos, por isso o tailscaled regista avisos que não exigem ação: `failed to enable src_valid_mark` (os `sysctls:` do Compose já definiram o valor), `failed to force-set UDP ... buffer size` (afeta apenas o débito) e `peerapi ... bind: cannot assign requested address` (o IPv6 é desativado por desenho). Não são falhas do túnel.

### Resiliência de DNS e dos testes de saúde

Em modo de perfil único, a bridge escreve os servidores DNS do túnel Proton e resolvidores de reserva (`DNS_FALLBACK_SERVERS`, por defeito `1.1.1.1 9.9.9.9`; um valor vazio desativa-os) no `/etc/resolv.conf` do contentor (máximo de três nameservers; musl e c-ares ignoram os restantes). Em modo OpenVPN, as entradas de reserva são acrescentadas aos resolvidores já configurados. O resolvidor musl da Alpine consulta todos os servidores em paralelo, por isso uma entrada de reserva responde assim que o DNS do túnel deixa de responder. Essas reservas só transportam pedidos do próprio bridge (testes de saúde, nomes do plano de controlo do Tailscale) e continuam a sair pelo túnel VPN; a Cloudflare e a Quad9 veem esses pedidos, pelo que podes definir `DNS_FALLBACK_SERVERS` para resolvidores teus ou uma lista vazia para desativar. Os dispositivos da Tailnet usam o resolvidor que configurarem. As reservas existem porque uma falha de DNS da Proton fazia as sondas da própria bridge falharem e o contentor reiniciar em loop. Os testes de saúde experimentam todos os URLs de `VPN_HEALTHCHECK_URLS` (o teu `VPN_HEALTHCHECK_URL` mais `checkip.amazonaws.com` e `ifconfig.me` por defeito; definir a lista substitui-a por completo) antes de contar uma falha, repartindo `HEALTHCHECK_BUDGET_SECONDS` (por defeito 18s) pelas URLs para que nem o ciclo de monitorização nem o healthcheck do Docker (timeout 20s) fiquem parados em endpoints mortos. Em modo multi-perfil, o túnel de cada perfil é validado sondando através da própria interface do perfil.

### Ligações diretas do Tailscale

Por defeito (`TS_DIRECT_UNDERLAY=1`), apenas a porta UDP WireGuard do próprio tailscaled (`TS_PORT`, por defeito `41641`) sai pela rede local. O tráfego do exit node, o DNS, o plano de controlo e os relays DERP continuam a passar pela Proton VPN. Sem isto, o NAT da Proton obriga todos os peers a usar relays DERP. Os peers podem ver o seu IP público real como endpoint do Tailscale; defina `TS_DIRECT_UNDERLAY=0` se preferir manter tudo dentro do túnel.

---

## Como Usar nos Seus Dispositivos

1. Abra a aplicação do **Tailscale** no seu dispositivo (Telemóvel, Computador, etc.).
2. Ligue-se à sua Tailnet.
3. Procure pela opção **Exit Node** na interface.
4. Selecione o nó `tailscale-vpn-bridge`.
5. Aceda a [https://ipinfo.io](https://ipinfo.io) ou [https://dnsleaktest.com](https://dnsleaktest.com) e confirme que o seu IP público e DNS pertencem à Proton VPN!

---

## Resolução de problemas

Comece por `docker compose ps` e `docker compose logs --tail 80 <serviço>`. Nunca cole chaves de autenticação, palavras-passe ou o seu `.env` ao pedir ajuda.

| O que vê | Porquê, e o que fazer |
|---|---|
| O container da Web UI reinicia sempre com `WEBUI_PASSWORD must be set` | A Web UI recusa arrancar sem palavra-passe. Defina `WEBUI_PASSWORD` no `.env` e corra `docker compose up -d`. |
| O bridge não arranca num LXC do Proxmox | Defina `BRIDGE_SECURITY_OPT=apparmor=unconfined` no `.env` e corra `docker compose up -d`. Não edite o `docker-compose.yml`, o updater recusa instalar sobre alterações locais. O LXC precisa também de `/dev/net/tun`. |
| O `tailscaled` mostra avisos `src_valid_mark`, `UDP buffer size` ou `peerapi ... bind` num LXC | Não precisam de ação. São limites do container, não falhas do túnel. |
| Um nó mostra "Needs sign-in" | Abra a ligação de início de sessão junto ao nó. Para um nó duradouro use uma chave reutilizável e pré-autorizada. |
| Update bloqueado: "the Git worktree contains local changes" | Editou um ficheiro versionado ou a pasta tem alterações. Ponha as definições em `.env` e `vpn/`, ou veja `git status` e desfaça a alteração. |
| O updater diz que `UPDATE_HOST_PROJECT_PATH` está vazio ou errado | Defina o caminho absoluto do projeto no anfitrião, o mesmo que está montado no updater. |
| A Web UI não abre a partir de outro dispositivo | Verifique `WEBUI_PORT`, `WEBUI_ACCESS_MODE` e `WEBUI_ALLOWED_CIDRS` no `.env`. A Web UI altera os seus ficheiros de VPN, por isso não publique a porta na Internet. Use o endereço próprio dela na tailnet. |
| O tráfego pára quando a VPN cai | É o kill switch a funcionar. O tráfego reencaminhado só sai pela interface da VPN. |
| Docker Desktop no Windows ou macOS | O exit node precisa do dispositivo TUN e da rede do anfitrião Linux. Use um anfitrião ou VM Linux. |

Continua preso? [Abra uma discussão](https://github.com/Alexandre1116/tailscale-vpn-bridge/discussions) para ajuda, ou um [issue](https://github.com/Alexandre1116/tailscale-vpn-bridge/issues/new/choose) para um erro.

---

## Segurança e Robustez de Rede

* **Sem Modo Privilegiado (`privileged: false`)**: O contentor apenas utiliza as capacidades mínimas do Linux (`cap_add: NET_ADMIN, NET_RAW`), prevenindo riscos de segurança no anfitrião.
* **Kill Switch para tráfego encaminhado**:
  * Política padrão de firewall `iptables -P FORWARD DROP`.
  * Tráfego de saída só passa se for encaminhado através da interface segura da VPN (`protonvpn` ou `tun0`).
  * IPv6 é integralmente desativado dentro do container (`disable_ipv6=1` e `ip6tables -P FORWARD DROP`) para prevenir fugas de tráfego fora do túnel (IPv6 Leaks).
* **Compatibilidade com Docker / resolvconf**: Tratamento transparente de `/etc/resolv.conf` sem causar conflitos de montagem no Docker com `openresolv`.
* **Auto-healing e Healthchecks**: O bridge testa Tailscale, a interface VPN e um pedido HTTPS através da VPN. Depois de falhas consecutivas, sai para que o Docker o reinicie.
* **Análise das imagens**: A CI analisa ambas as imagens com Trivy. Findings críticos fazem falhar a build; findings de severidade alta nas imagens upstream continuam visíveis no resultado para revisão.
* **Multi-Arquitetura**: Totalmente compatível com processadores `x86_64` (PC / Servidores) e `ARM64` (Raspberry Pi 4/5, Synology NAS, Apple Silicon).

---

### Transporte e acesso da Web UI

Configure estas variáveis no `.env` antes de iniciar os contentores:

```dotenv
WEBUI_USERNAME=admin
WEBUI_PASSWORD=escolha-uma-password-forte
WEBUI_PROTOCOL=http
WEBUI_ACCESS_MODE=all
WEBUI_BIND_ADDRESS=0.0.0.0
```

Para HTTPS, coloque o certificado e a chave em `webui/certs/fullchain.pem` e
`webui/certs/privkey.pem`, e altere `WEBUI_PROTOCOL=https`. O certificado deve
ser válido para o nome/IP usado no browser. Um certificado autoassinado mostra
um aviso no browser e não deve ser usado numa publicação pública.
Os ficheiros montados devem ser legíveis pelo utilizador do container da Web UI (UID 1000).

Para restringir a porta à Tailnet, defina `WEBUI_ACCESS_MODE=tailnet` e use o
IP Tailscale IPv4 do anfitrião, por exemplo:

```dotenv
WEBUI_ACCESS_MODE=tailnet
WEBUI_BIND_ADDRESS=100.101.102.103
```

Para as credenciais do bridge, crie ficheiros em `secrets/` com permissões que
permitam a leitura apenas ao utilizador do container que precisa delas, e use
estas variáveis em vez de guardar os valores no `.env`:

```dotenv
TS_AUTHKEY_FILE=/run/secrets/ts_authkey
VPN_USER_FILE=/run/secrets/vpn_user
VPN_PASSWORD_FILE=/run/secrets/vpn_password
WEBUI_PASSWORD_FILE=/run/secrets/webui_password
```

O bridge corre como root dentro do container e consegue ler os seus secrets.
A Web UI corre com UID 1000, por isso `webui_password` tem de ser legível por
esse UID. Nunca faça commit do conteúdo de `secrets/`.

O modo `tailnet` também aceita por defeito as redes Tailscale IPv4 e IPv6. A
restrição mais forte é o bind a um IP Tailscale específico. A Web UI escreve
credenciais no `.env`, por isso não publique esta porta diretamente na Internet.

### Matriz de compatibilidade

| Plataforma | Estado | Notas |
|---|---|---|
| Debian/Ubuntu Linux com Docker Engine | Suportada | Requer `/dev/net/tun`, forwarding IPv4/IPv6 e permissões de rede. |
| Synology DSM 7.x com Container Manager | Suportada com validação | Confirmar `/dev/net/tun`, o backend iptables disponível e a arquitetura do NAS. |
| Raspberry Pi 4/5, Raspberry Pi OS 64-bit | Suportada | A imagem CI cobre `arm64`; testar o desempenho do OpenVPN no modelo usado. |
| Docker Desktop em Windows/macOS | Não suportada para o bridge | A UI pode ser construída, mas o exit node requer o dispositivo TUN e rede Linux no anfitrião. |

O teste de integração exige um segundo contentor com Tailscale. Consulte
`tests/integration/test_exit_node.py` e defina `TS_CLIENT_CONTAINER` e
`TS_EXIT_NODE` para o executar.

As verificações locais são:

```bash
python -m pip install -r webui/requirements-dev.txt pip-audit
pytest -q
shellcheck entrypoint.sh healthcheck.sh webui/entrypoint.sh webui/healthcheck.sh
pip-audit -r webui/requirements.txt
```

## Licença

Distribuído sob a licença **MIT**. Consulte o ficheiro [LICENSE](LICENSE) para mais detalhes.
