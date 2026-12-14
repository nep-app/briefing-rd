# Briefing RD

Briefing de drogas, política de drogas e redução de riscos e danos: **do mundo, para a Europa**.

Corre sozinho todos os dias no GitHub Actions e publica:

- `docs/index.html`: o briefing do dia (página web, via GitHub Pages)
- `docs/arquivo.html`: todos os dias anteriores
- `docs/feed.xml`: RSS, para leres num leitor de RSS

## Como funciona

1. **Recolha** (grátis, sem IA)
   - GDELT: imprensa do mundo inteiro, pesquisada em inglês e traduzida de 65 línguas
   - Google News: as mesmas ideias em português, inglês, espanhol, francês, alemão, italiano, neerlandês e polaco
   - OpenAlex: artigos científicos publicados nos últimos dias
   - feeds RSS opcionais (em `config.yaml`)
2. **Limpeza**: tira repetidos, domínios excluídos e tudo o que já apareceu nos últimos 45 dias.
3. **Filtro e resumos** (Gemini, nível gratuito): fica o que serve a quem trabalha nisto na Europa, incluindo coisas de fora e remotas quando trazem precedentes, dados ou práticas. A IA dá uma nota de 1 a 5, arruma por secção e escreve uma ou duas frases a partir do título e do excerto.
4. **Publicação**: página do dia, arquivo e RSS, guardados no próprio repositório.

## O que mudar e onde

Tudo o que se procura está em `config.yaml`: termos, línguas, feeds, domínios a excluir, nota mínima.
O critério do filtro está em `briefing.py`, no texto `INSTRUCOES`.

## Configuração (uma vez)

1. **Secrets** (Settings → Secrets and variables → Actions → New repository secret):
   - `GEMINI_API_KEY`: chave do Google AI Studio (obrigatória para filtrar e resumir)
   - `OPENALEX_API_KEY`: chave gratuita do OpenAlex (opcional; sem ela o limite diário é mais baixo)
2. **Variável** opcional `GEMINI_MODEL` para fixar o modelo. Sem ela, o script escolhe sozinho o Gemini Flash mais recente disponível.
3. **Pages**: Settings → Pages → Deploy from a branch → `haha` / `docs` (o ramo principal deste repositório). No plano gratuito, só funciona com o repositório público.

Para correr à mão: separador **Actions** → **Briefing RD** → **Run workflow**.

Feito automaticamente com IA: confirma sempre na fonte antes de usar.
