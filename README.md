# Fantasy da Champions (estilo Cartola)

Fantasy game pessoal da UEFA Champions League, com as regras do Cartola FC: scouts e pesos, capitão,
banco de reservas, técnico, mercado que fecha no primeiro jogo da rodada e valorização dos jogadores.

- `coletor.py`: coletor modelo, com as buscas vazias para você escolher de onde vêm os dados.
- `pontuacao.py`: regras do jogo (pontuação, rodadas, preço inicial e valorização).
- `cartola.py`: linha de comando (mercado, escalar, time, ranking).
- `servidor.py` + `web/`: interface web local, com contas para os amigos jogarem por VPN.

## Como rodar

Primeiro, preencha a classe `Fonte` do `coletor.py` com a fonte de dados que você escolher (uma API, um site,
arquivos...) e rode `python coletor.py`. Ele grava os CSVs (UTF-8 com BOM) que o jogo lê da pasta `dados_champions/`
(e, para o preço inicial, a temporada anterior em `dados_champions_2526/`, no mesmo formato):

| Arquivo | Colunas principais |
|---|---|
| `partidas.csv` | `event_id, data, fase, rodada, status, mandante_id, mandante, visitante_id, visitante, gols_mandante, gols_visitante` |
| `estatisticas_jogadores.csv` | uma linha por jogador por jogo: `event_id, data, time_id, player_id, jogador, posicao, titular, minutesPlayed, goals, goalAssist, ...` |
| `elencos.csv` | `time_id, time, player_id, jogador, posicao, posicao_detalhada, valor_mercado_eur, lesionado, pais` |
| `tecnicos.csv`, `tecnicos_jogos.csv` | técnico atual de cada clube e de cada jogo |
| `escalacoes_provaveis.csv` | escalações prováveis dos próximos jogos (opcional) |
| `partidas_ao_vivo.csv`, `estatisticas_ao_vivo.csv` | parciais dos jogos em andamento, mesmas colunas de `partidas.csv` (+ `atualizado_em`) e `estatisticas_jogadores.csv` (opcional) |

Parciais: se esses dois arquivos existirem, os jogos ainda não encerrados no `partidas.csv` aparecem com pontos
provisórios (campo, ficha, ranking e aba Pontuação). Eles não mudam média, preço nem valorização.

Outras ligas: `LIGAS`, no topo do `pontuacao.py`, define cada modo (Champions por padrão e La Liga), com a
pasta de dados e o arquivo de times de cada um. O site tem um seletor de liga, e a mesma conta tem um time em
cada liga. Champions agrupa as rodadas por data; liga de pontos corridos usa a coluna `rodada` do `partidas.csv`.

```bash
python coletor.py                        # gera os CSVs com a sua fonte de dados
python cartola.py rodadas                # status das rodadas e do mercado
python cartola.py mercado --pos M        # jogadores com preço, média e próximo jogo
python cartola.py regras                 # regras de pontuação e valorização
python servidor.py                       # interface web em http://localhost:8000
python servidor.py --host IP_DA_VPN      # para os amigos acessarem pela VPN (ex.: Tailscale)
python cartola.py --liga laliga ranking  # linha de comando em outra liga
```

Variáveis opcionais: `FANTASY_FUSO` (fuso das datas, padrão o do sistema) e `FANTASY_IP` (IP para o
`servidor_automatico.py`, padrão o do Tailscale).

Fonte dos dados no rodapé do site: crie `fonte_dados.txt` com o nome na 1ª linha e o endereço na 2ª
(ou a variável `FANTASY_FONTE_DADOS="Nome|https://site"`). Sem isso, aparece "fonte configurada no coletor".

Projeto pessoal, sem fins comerciais e sem ligação com a UEFA, o SofaScore ou a Globo. Os dados
e as imagens não fazem parte deste repositório.

## Créditos

- Na versão usada pelo autor, os dados dos jogos, jogadores, escalações e imagens vêm do
  [SofaScore](https://www.sofascore.com) (o coletor dessa fonte não está neste repositório).
- Scouts, pontuação e regras inspirados no [Cartola](https://cartola.globo.com) (Globo).
- Fórmula de valorização ajustada com os dados do mercado do Cartola salvos rodada a rodada pelo projeto
  [caRtola](https://github.com/henriquepgomide/caRtola) (henriquepgomide/caRtola, licença MIT).

## Licença

MIT, veja `LICENSE`.
