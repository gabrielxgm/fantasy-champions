"""Coletor modelo: gera os CSVs que o fantasy lê, a partir da fonte de dados que você escolher.

As funções de busca da classe Fonte estão vazias de propósito. Preencha cada uma com a sua fonte (uma API,
um site, arquivos baixados, uma planilha...) devolvendo listas de dicionários com as colunas descritas abaixo.
O resto (montar e gravar os CSVs no formato certo) já está pronto.

  python coletor.py                    # grava em dados_champions/
  python coletor.py --saida outra_pasta

Para o preço inicial usar a temporada anterior, rode também para ela com --saida dados_champions_2526.

Regras para a lógica do fantasy funcionar:
- Identifique jogadores, times e técnicos por ids numéricos estáveis (nunca pelo nome).
- Datas no formato "AAAA-MM-DD HH:MM", na hora local do PC.
- Respeite os termos de uso da fonte escolhida (pausa entre as chamadas, cache, nada de rajadas).
"""
import argparse
import csv
import os
import time
from pathlib import Path

COLUNAS = {
    # status: encerrado, agendado, ao vivo, adiado ou cancelado. fase: "Rodada 1", "Oitavas de final"...
    "partidas.csv": ["event_id", "data", "fase", "rodada", "status", "mandante_id", "mandante",
                     "visitante_id", "visitante", "gols_mandante", "gols_visitante"],
    # uma linha por jogador por jogo encerrado em que ele entrou em campo. posicao: G, D, M ou F.
    # mando: casa ou fora. titular: True/False. formacao ("4-3-3") e ordem_formacao (1 a 11, na ordem da
    # formação, do goleiro ao ataque) são opcionais e ajudam a separar lateral de zagueiro e ponta de meia.
    # As estatísticas vêm depois das colunas fixas; as que faltarem contam como 0.
    "estatisticas_jogadores.csv": ["event_id", "data", "fase", "time_id", "time", "adversario", "mando",
                                   "player_id", "jogador", "posicao", "camisa", "titular", "formacao",
                                   "ordem_formacao", "cartao_amarelo", "cartao_vermelho", "gol_contra"],
    # posicao_detalhada (opcional): DC = zagueiro, DL/DR = lateral, DM/MC/AM = meia, LW/RW/ST = atacante.
    # valor_mercado_eur: valor de mercado em euros (base do preço inicial). pais: código alpha2.
    "elencos.csv": ["time_id", "time", "player_id", "jogador", "posicao", "posicao_detalhada", "camisa",
                    "valor_mercado_eur", "lesionado", "pais", "pais_nome"],
    "tecnicos.csv": ["time_id", "time", "tecnico_id", "tecnico", "pais", "pais_nome"],
    "tecnicos_jogos.csv": ["event_id", "time_id", "time", "tecnico_id", "tecnico"],
    # situacao: titular, reserva, fora ou dúvida. motivo (de quem está fora): lesão, suspensão, seleção ou outro.
    "escalacoes_provaveis.csv": ["event_id", "data", "time_id", "time", "confirmada", "formacao", "player_id",
                                 "jogador", "situacao", "motivo", "atualizado_em"],
}

# estatísticas que viram scouts (nomes das colunas em estatisticas_jogadores.csv)
ESTATISTICAS = [
    "minutesPlayed",           # minutos em campo
    "goals",                   # gols (G)
    "goalAssist",              # assistências (A)
    "onTargetScoringAttempt",  # chutes no alvo, contando os gols (FD = no alvo - gols)
    "shotOffTarget",           # chutes para fora, contando os na trave
    "hitWoodwork",             # bolas na trave (FT)
    "blockedScoringAttempt",   # chutes bloqueados (entram em FF)
    "wasFouled",               # faltas sofridas (FS)
    "penaltyWon",              # pênaltis sofridos (PS)
    "totalTackle",             # desarmes (DS)
    "saves",                   # defesas do goleiro (DE)
    "penaltySave",             # pênaltis defendidos (DP)
    "goalsConceded",           # gols sofridos com o goleiro em campo (GS)
    "penaltyMiss",             # pênaltis perdidos (PP)
    "penaltyConceded",         # pênaltis cometidos (PC)
    "fouls",                   # faltas cometidas (FC)
    "totalOffside",            # impedimentos (I)
]


class Fonte:
    """De onde vêm os dados. Preencha os métodos com a fonte que você escolher."""

    def partidas(self):
        """Todos os jogos da temporada (passados e futuros): lista de dicts com COLUNAS["partidas.csv"]."""
        raise NotImplementedError("escolha de onde buscar os jogos e preencha Fonte.partidas()")

    def estatisticas(self, partida):
        """Jogadores que entraram em campo numa partida encerrada: lista de dicts com as colunas fixas de
        COLUNAS["estatisticas_jogadores.csv"] e as ESTATISTICAS que a fonte tiver."""
        raise NotImplementedError("escolha de onde buscar as estatísticas e preencha Fonte.estatisticas()")

    def elenco(self, time_id):
        """Jogadores de um time: lista de dicts com COLUNAS["elencos.csv"]."""
        raise NotImplementedError("escolha de onde buscar os elencos e preencha Fonte.elenco()")

    def tecnico(self, time_id):
        """Técnico atual de um time (dict com COLUNAS["tecnicos.csv"]) ou None. Opcional."""
        return None

    def tecnicos_do_jogo(self, partida):
        """Técnico de cada time numa partida encerrada (lista de dicts com COLUNAS["tecnicos_jogos.csv"]). Opcional."""
        return []

    def escalacoes_provaveis(self, partida):
        """Escalação provável de uma partida agendada (lista de dicts com COLUNAS["escalacoes_provaveis.csv"]). Opcional."""
        return []


def salvar_csv(caminho: Path, linhas, colunas):
    """Grava em UTF-8 com BOM num temporário e troca no fim: o servidor nunca lê um arquivo pela metade."""
    linhas = list(linhas)
    for l in linhas:   # colunas extras (as estatísticas) vão no fim, na ordem em que aparecem
        colunas += [k for k in l if k not in colunas]
    tmp = caminho.with_name(caminho.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=colunas, restval="")
        w.writeheader()
        w.writerows(linhas)
    for _ in range(40):                  # no Windows a troca falha se o servidor estiver lendo naquele instante
        try:
            os.replace(tmp, caminho)
            break
        except PermissionError:
            time.sleep(0.25)
    else:
        raise PermissionError(f"não consegui substituir {caminho} (arquivo em uso)")
    print(f"  {caminho} ({len(linhas)} linhas)")


def coletar(fonte: Fonte, saida: Path):
    saida.mkdir(parents=True, exist_ok=True)
    partidas = fonte.partidas()
    salvar_csv(saida / "partidas.csv", partidas, list(COLUNAS["partidas.csv"]))

    encerradas = [p for p in partidas if p["status"] == "encerrado"]
    agendadas = [p for p in partidas if p["status"] == "agendado"]
    salvar_csv(saida / "estatisticas_jogadores.csv", (l for p in encerradas for l in fonte.estatisticas(p)),
               list(COLUNAS["estatisticas_jogadores.csv"]))
    salvar_csv(saida / "tecnicos_jogos.csv", (l for p in encerradas for l in fonte.tecnicos_do_jogo(p)),
               list(COLUNAS["tecnicos_jogos.csv"]))

    times = sorted({int(p["mandante_id"]) for p in partidas} | {int(p["visitante_id"]) for p in partidas})
    salvar_csv(saida / "elencos.csv", (l for t in times for l in fonte.elenco(t)), list(COLUNAS["elencos.csv"]))
    salvar_csv(saida / "tecnicos.csv", (t for t in map(fonte.tecnico, times) if t), list(COLUNAS["tecnicos.csv"]))
    salvar_csv(saida / "escalacoes_provaveis.csv", (l for p in agendadas for l in fonte.escalacoes_provaveis(p)),
               list(COLUNAS["escalacoes_provaveis.csv"]))


def main():
    ap = argparse.ArgumentParser(description="Gera os CSVs do fantasy a partir da fonte de dados escolhida.")
    ap.add_argument("--saida", default="dados_champions", help="pasta dos CSVs (padrão: dados_champions)")
    args = ap.parse_args()
    try:
        coletar(Fonte(), Path(args.saida))
    except NotImplementedError as e:
        raise SystemExit(f"Coletor ainda sem fonte de dados: {e}.")


if __name__ == "__main__":
    main()
