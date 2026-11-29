# Executar o DACOT-HUB a partir de um clone

Use Python 3.11, MongoDB 8, Node 22.13 ou posterior da linha 22, Yarn 1 para React e npm para o gateway. Os arquivos de lock ficam em `frontend/yarn.lock` e `whatsapp-service/package-lock.json`.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
Push-Location frontend
corepack yarn install --frozen-lockfile
corepack yarn build
Pop-Location
Push-Location whatsapp-service
npm ci
Pop-Location
```

Para testar a pilha no Windows sem ocupar a porta 8000, use o perfil `smoke`. Ele cria o banco e as credenciais em `.local-dev/smoke`, provisiona os índices com o utilitário administrativo e mantém o gateway desconectado. Prepare um certificado local com SAN `localhost` e sua chave em `.local-dev/tls/server-dev.crt` e `.local-dev/tls/server-dev.key`. Por exemplo, com OpenSSL em uma pasta TLS nova e exclusiva do clone:

```powershell
New-Item -ItemType Directory .local-dev\tls -Force
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj '/CN=localhost' -addext 'subjectAltName=DNS:localhost' -keyout .local-dev/tls/server-dev.key -out .local-dev/tls/server-dev.crt
.\scripts\local-start.ps1 -Profile smoke -Python (Resolve-Path .venv\Scripts\python.exe).Path -Mongod (Get-Command mongod.exe).Source -Node (Get-Command node.exe).Source
.\scripts\local-stop.ps1 -Profile smoke -Python (Resolve-Path .venv\Scripts\python.exe).Path
```

O HUB fica em `http://localhost:18000/login`. O listener HTTPS usa a porta 18444. Para o navegador, confie explicitamente no certificado de desenvolvimento conforme as regras do seu equipamento. A verificação do script usa esse certificado como CA. A configuração gerada a partir de `scripts/local.env.example` fica em `.local-dev/smoke/local.env`. O perfil `local` usa a porta 8000, inicia uma sessão WhatsApp independente e aceita `-ShowQr`. Use uma conta de teste autorizada. Dados MongoDB, SQLite cifrado, chaves, certificados e registros de processos pertencem ao ambiente local. Preserve o SQLite e sua chave juntos ao reiniciar. Os scripts validam o horário de início de um processo registrado antes de tratá-lo como pertencente ao perfil.

Para reproduzir o P0, configure `P0_MONGOD` e `P0_ORDERS_BACKEND` com caminhos absolutos para o binário e o backend Pedidos. O workflow fixa Pedidos em `f86ee66b079335f8e6e858f70137d69faf4f1c34` e provisiona seus bancos descartáveis. Execute `python -m pytest -c backend/pytest.ini backend/p0_tests`, `corepack yarn test --watchAll=false` no frontend e `npm test` no gateway.

## Publicação futura

Prepare backup e janela sem gravações antes da migração autorizada. Valide o contrato dos índices após aplicar a migração e só então publique a versão que os exige. Use origens HTTPS e CORS coerentes e segredos exclusivos para JWT, handoff, Resend e gateway. Os endereços de loopback pertencem apenas ao ambiente de desenvolvimento. Os procedimentos e as configurações por serviço estão em [AUTH_INDEX_RELEASE.md](AUTH_INDEX_RELEASE.md), [WHATSAPP_DELIVERY.md](WHATSAPP_DELIVERY.md) e [HUB_MODULE_HANDOFF_CONTRACT.md](HUB_MODULE_HANDOFF_CONTRACT.md).

O histórico diário começa na primeira coleta do ambiente. Análise & Decisão permanece indisponível enquanto não houver um identificador oficial no catálogo.
