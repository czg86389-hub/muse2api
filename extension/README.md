# Conectar uma conta Muse

Este complemento permite ligar sua conta Muse ao serviço Muse2API. Você entra no Muse com sua senha no próprio site; o complemento não pede nem lê sua senha. Para o uso normal pelo Estúdio, você também não precisa copiar uma chave de acesso.

## Instalar uma vez

1. Baixe o arquivo `muse2api-extension.zip` na página do serviço Muse2API.
2. No Explorador de Arquivos, clique com o botão direito no ZIP e escolha **Extrair tudo**. Deixe a pasta extraída em um local que não será apagado.
3. No Chrome, abra `chrome://extensions`. No Edge, abra `edge://extensions`.
4. Ative **Modo do desenvolvedor** e escolha **Carregar sem compactação** (Chrome) ou **Carregar extensão descompactada** (Edge).
5. Escolha a pasta extraída que contém `manifest.json`. Se o navegador mostrar o ícone de extensões, você pode fixar o Muse2API na barra.

## Conectar ou religar uma conta

1. Abra o Estúdio e entre na aba **Muse**.
2. Clique em **Adicionar conta**. Para renovar uma conta, abra o menu dela e escolha **Religar sessão**.
3. O Estúdio abre o site Muse. Entre na sua conta normalmente, se o Muse pedir.
4. Na mesma janela do navegador, clique no ícone do complemento **Importação de Cookies do Muse2API** e depois em **Conectar conta**.
5. Volte ao Estúdio. A conta aparece na lista depois que o serviço confirma a conexão.

O Estúdio entrega ao complemento uma autorização temporária, usada uma única vez. No fluxo normal, não copie nem digite a chave principal do serviço. Antes de ler a sessão, o navegador pede permissão para o endereço HTTPS do serviço escolhido. A sessão Muse é enviada somente a esse endereço. Endereços HTTP são aceitos apenas para `localhost` neste computador.

## Se algo der errado

- **“Não encontrei a sessão do muse.ai”**: confirme que você entrou no Muse na mesma janela do navegador e tente novamente.
- **“A conexão temporária expirou”**: volte à aba Muse no Estúdio e clique em **Adicionar conta** ou **Religar sessão** de novo.
- **A janela do Muse não abriu**: permita janelas adicionais para o Estúdio e repita a ação.
- **A extensão não aparece**: confirme que ela está ativada em `chrome://extensions` ou `edge://extensions` e que está usando o mesmo perfil do navegador que abriu o Estúdio.

Depois da conexão, o Estúdio verifica a conta. Uma mensagem de “conectada” confirma que a sessão foi recebida; não garante que o Muse aceitará todos os pedidos futuros. Se o Muse pedir login novamente, use **Religar sessão**.

## Remover

Abra `chrome://extensions` (Chrome) ou `edge://extensions` (Edge), localize **Importação de Cookies do Muse2API** e escolha **Remover**. Isso remove o complemento do navegador; a conta já conectada continua cadastrada no serviço até você a retirar na tela Muse.
