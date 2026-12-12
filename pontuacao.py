#!/usr/bin/env python3
"""
Regras do fantasy da Champions (estilo Cartola): scouts, pontuação, rodadas e preços.

Só lê os CSVs gerados por champions_sofascore.py (pasta dados_champions/). Nunca chama a API.
Todos os números do jogo ficam nas constantes abaixo, para facilitar a calibragem.
"""
import csv
import json
import math
import os
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

RAIZ = Path(__file__).resolve().parent
# Modos (ligas) do mesmo site: a mesma conta joga em todas, com um time por liga (cada liga tem a sua pasta de dados e
# o seu arquivo de times). valendo_desde: na rodada que contém essa hora, os jogos que começam antes dela não valem
# (o fantasy da liga começou no meio da rodada).
#   rodadas "datas": jogos agrupados por data (Champions: ida e volta do mata-mata viram rodadas separadas, e os
#                    jogos das 18:45 do primeiro dia não valem)
#   rodadas "numero": pela rodada do campeonato (coluna rodada do partidas.csv); jogo adiado e remarcado para
#                     longe do resto da rodada fica fora (não vale), como no Cartola
# A temporada anterior (só para o preço inicial) é gerada com, por exemplo:
#   python champions_sofascore.py --torneio 8 --temporada 25/26 --saida dados_laliga_2526 --sem-elencos
LIGAS = {
    "champions": {"nome": "Champions", "torneio": 7, "dados": "dados_champions", "anterior": "dados_champions_2526",
                  "times": "meus_times.json", "rodadas": "datas"},
    "laliga": {"nome": "La Liga", "torneio": 8, "dados": "dados_laliga", "anterior": "dados_laliga_2526",
               "times": "times_laliga.json", "rodadas": "numero",
               "valendo_desde": "2026-12-12 14:30"},   # rodada 16 a partir de Málaga x Barcelona
}
LIGA_PADRAO = "champions"


def usar_liga(nome):
    """Escolhe o modo (chave de LIGAS): troca as pastas de dados usadas por padrão."""
    global LIGA, PASTA_DADOS, PASTA_TEMPORADA_ANTERIOR
    LIGA = dict(LIGAS[nome], chave=nome)
    PASTA_DADOS = RAIZ / LIGA["dados"]
    PASTA_TEMPORADA_ANTERIOR = RAIZ / LIGA["anterior"]


usar_liga(os.environ.get("FANTASY_LIGA") or LIGA_PADRAO)
# valor de mercado usado no preço inicial, guardado na primeira vez em que o jogador (ou a vaga de técnico)
# aparece com valor. Fica na pasta dos dados. Apagar o arquivo recongela tudo com os valores do momento.
ARQ_VALORES_CONGELADOS = "valores_congelados.json"

# ---------------------------------------------------------------- regras

# sigla -> (descrição, pontos por ocorrência), no estilo dos scouts do Cartola
SCOUTS = {
    "G":  ("Gol", 8.0),
    "A":  ("Assistência", 5.0),
    "FT": ("Finalização na trave", 3.0),
    "FD": ("Finalização defendida", 1.2),
    "FF": ("Finalização para fora", 0.8),
    "FS": ("Falta sofrida", 0.5),
    "PS": ("Pênalti sofrido", 1.0),
    "DS": ("Desarme", 1.5),
    "SG": ("Jogo sem sofrer gol", 5.0),
    "DE": ("Defesa", 1.3),
    "DP": ("Defesa de pênalti", 7.0),
    "GC": ("Gol contra", -3.0),
    "CV": ("Cartão vermelho", -3.0),
    "CA": ("Cartão amarelo", -1.0),
    "GS": ("Gol sofrido", -1.0),
    "PP": ("Pênalti perdido", -4.0),
    "PC": ("Pênalti cometido", -1.0),
    "FC": ("Falta cometida", -0.3),
    "I":  ("Impedimento", -0.1),
}

POSICOES = {"G": "Goleiro", "L": "Lateral", "Z": "Zagueiro", "M": "Meia", "A": "Atacante", "T": "Técnico"}

# como no Cartola: linha de 3 = 3 zagueiros; de 4 = 2 zagueiros + 2 laterais; de 5 = 3 zagueiros + 2 laterais
FORMACOES = {
    "3-4-3": {"G": 1, "L": 0, "Z": 3, "M": 4, "A": 3, "T": 1},
    "3-5-2": {"G": 1, "L": 0, "Z": 3, "M": 5, "A": 2, "T": 1},
    "4-3-3": {"G": 1, "L": 2, "Z": 2, "M": 3, "A": 3, "T": 1},
    "4-4-2": {"G": 1, "L": 2, "Z": 2, "M": 4, "A": 2, "T": 1},
    "4-5-1": {"G": 1, "L": 2, "Z": 2, "M": 5, "A": 1, "T": 1},
    "5-3-2": {"G": 1, "L": 2, "Z": 3, "M": 3, "A": 2, "T": 1},
    "5-4-1": {"G": 1, "L": 2, "Z": 3, "M": 4, "A": 1, "T": 1},
}


def papel_na_formacao(formacao, ordem):
    """Função do titular no desenho tático do jogo: G, L, Z, M ou A (None se não der para dizer).
    Linha de 4 ou 5 atrás: as pontas são laterais. Linha de 3 atrás: as pontas da linha seguinte
    (com 4 ou mais) são alas e contam como laterais (Dimarco no 3-5-2 da Inter)."""
    try:
        linhas = [int(x) for x in str(formacao).split("-")]
        ordem = int(ordem)
    except ValueError:
        return None
    if ordem == 1:
        return "G"
    i = ordem - 2
    for k, n in enumerate(linhas):
        if i < n:
            ponta = i in (0, n - 1)
            if k == 0:
                return "L" if n >= 4 and ponta else "Z"
            if k == len(linhas) - 1:
                return "A"
            if k == 1 and linhas[0] == 3 and n >= 4 and ponta:
                return "L"
            # ponta só no ataque de 3 do 4-3-3 (última linha); nos lados do 4-2-3-1 é meia
            return "M"
        i -= n
    return None


MIN_JOGOS_FORMACAO = 2   # titularidades mínimas para a posição em campo valer mais que o cadastro


def posicao_pelos_jogos(estatisticas, jogadores, meias_sofascore=frozenset()):
    """Ajusta defensores e meias pelo que fizeram em campo, na maioria das titularidades:
      - lateral/ala vira L; defensor que jogou mais por dentro vira Z
      - meia (no SofaScore) que jogou mais de ponta vira A; meia que o cadastro pôs como atacante
        (LW/RW) mas jogou mais por dentro volta a M. Centroavantes e goleiros não mudam."""
    contagem = {}
    for l in estatisticas:
        papel = papel_na_formacao(l.get("formacao", ""), l.get("ordem_formacao", ""))
        if papel:
            contagem.setdefault(int(l["player_id"]), {}).setdefault(papel, 0)
            contagem[int(l["player_id"])][papel] += 1
    for pid, c in contagem.items():
        j = jogadores.get(pid)
        total = sum(c.values())
        meia = pid in meias_sofascore
        if not j or total < MIN_JOGOS_FORMACAO or not (j.posicao in ("L", "Z", "M") or meia):
            continue
        papel, n = max(c.items(), key=lambda x: x[1])
        if n * 2 <= total:
            continue   # sem maioria clara: fica o cadastro
        if papel == "L" or (papel == "Z" and j.posicao == "L"):
            j.posicao = papel
        elif meia and papel in ("A", "M"):
            j.posicao = papel


def posicao_fantasy(posicao, detalhada=""):
    """Posição no fantasy (G, L, Z, M, A) a partir da do SofaScore (G/D/M/F) e da detalhada
    (`positionsDetailed`, a principal primeiro), aproximando a classificação do Cartola:
      - defensor: DC = zagueiro, DL/DR = lateral (vale a primeira que aparecer); ala registrado
        como meia vira lateral; sem informação, zagueiro
      - meia cuja posição principal é ponta (LW/RW) ou centroavante (ST) vira atacante
        (Yamal, Raphinha, Olise...); principal DL/DR vira lateral; o resto (MC, AM, DM...) segue meia"""
    det = [d for d in (detalhada or "").split("/") if d]
    principal = det[0] if det else ""
    if posicao == "M":
        if principal in ("LW", "RW", "ST"):
            return "A"
        if principal in ("DL", "DR"):
            return "L"
        return "M"
    if posicao == "F":   # forward do SofaScore = atacante
        return "A"
    if posicao != "D":
        return posicao or ""
    for d in det:
        if d == "DC":
            return "Z"
        if d in ("DL", "DR"):
            return "L"
    return "L" if any(d in ("ML", "MR", "LW", "RW") for d in det) else "Z"

# exceções à regra automática de posição, por player_id (a regra não distingue casos iguais no SofaScore:
# Olise e Yamal são ambos "M" com detalhada só "RW")
AJUSTES_POSICAO = {
    978838: "M",   # Michael Olise (Bayern)
    1154605: "M",  # Désiré Doué (PSG): meia no Cartola, o SofaScore dá F (RW/LW)
    883537: "A",   # Luis Díaz (Bayern): atacante no Cartola, mesmo jogando de lado no 4-2-3-1
    284361: "L",   # Federico Dimarco (Inter): ala, o SofaScore só dá ML
    1134200: "L",  # Wesley (Roma): ala, o SofaScore dá ML/DR
    831808: "M",   # Federico Valverde (Real Madrid): meia no Cartola, mesmo jogando de lateral direito
    873106: "Z",   # Hiroki Itō (Bayern): zagueiro, o SofaScore dá DL/DC
    318927: "Z",   # Joe Gomez (Liverpool): zagueiro, mesmo jogando de lateral
}

MULT_CAPITAO = 1.5

# técnico (aproximação da regra do Cartola, sem fonte oficial confirmada): soma dos pontos dos
# jogadores do time na partida / 11, mais BONUS_VITORIA_TECNICO se o time vencer.
# O técnico é a pessoa, como no Cartola: id = -tecnico_id do SofaScore (negativo, não colide com jogadores).
# Os pontos de cada jogo vão para quem comandou o time naquele jogo (tecnicos_jogos.csv);
# jogo encerrado sem essa informação vai para o técnico atual do clube (tecnicos.csv). Quem troca de clube leva
# preço e histórico; quem sai da Champions fica "sem clube" (time_id 0), sem próximo jogo.
BONUS_VITORIA_TECNICO = 1.0
DIVISOR_TECNICO = 11
SEM_CLUBE = "sem clube"


def id_tecnico(tecnico_id):
    return -int(tecnico_id)


def eh_tecnico(pid):
    return int(pid) < 0
PATRIMONIO_INICIAL = 180.0        # cartoletas (C$)

# preço inicial, como no Cartola, vem do desempenho na temporada anterior (Champions 25/26):
#   preço pelo desempenho = média 25/26 / PONTOS_POR_CARTOLETA (o preço em que ele fica estável
#   se repetir a média), misturado com o preço pelo valor de mercado, que pesa como
#   PESO_VALOR_MERCADO jogos:  (jogos * desempenho + PESO * valor) / (jogos + PESO)
# Quem não jogou a 25/26 fica só com o valor de mercado: C$ VALOR_BASE + VALOR_INCLINACAO * log10(valor em € milhões)
# (antes do fator: €1M -> C$3,5, €10M -> C$7,5, €100M -> C$11,5)
# Calibrado (dez/2026) com as rodadas 1-6 de 26/27: os parâmetros que deixam os pontos por cartoleta de cada faixa de
# preço inicial (C$ 1-4, 4-7, 7-10, 10-14, 14-18, 18+) com o mesmo formato do Cartola de verdade (Brasileirão 2026,
# rodadas 1-6, projeto caRtola), mantendo o preço médio de antes (C$ 7,3) e perto dos preços reais do Cartola Campeões
# 25/26 (Haaland 24, Kane 21, Raphinha 17, Hakimi 16, Van Dijk 14). A curva antiga (3 + 7·log10, peso 16, 0,4 pt/C$,
# fator 0,9) deixava os titulares baratos baratos demais (C$ 1-4 subiram 118% em 6 rodadas; no Cartola, 53%) e os do
# meio caros demais; o erro de formato caiu de 0,025 para 0,004.
VALOR_BASE, VALOR_INCLINACAO = 3.5, 4.0
# peso do valor de mercado contra a média 25/26, em "jogos": com 4 jogos na 25/26 os dois valem metade cada
PESO_VALOR_MERCADO = 4
# depois da mistura, o preço inicial é multiplicado por FATOR_PRECO_INICIAL (mantém o preço médio), limitado e sem centavos
FATOR_PRECO_INICIAL = 1.16
# piso: a temporada passada não derruba o preço abaixo de 60% do que o valor de mercado daria sozinho
# (volantes e zagueiros caros com média baixa no Cartola começavam baratos demais: Isak C$ 7, Cubarsí C$ 4)
PISO_PRECO_VALOR = 0.6
PRECO_INICIAL_MIN, PRECO_INICIAL_MAX = 1, 24
PRECO_SEM_VALOR = 3.0
PRECO_MIN = 1.0

# valorização depois de cada rodada encerrada, só para quem entrou em campo (estimada do Cartola), em dois passos:
#   1) bruto = w1·pontos + w2·pontos do jogo anterior + w3·preço + w4·preço inicial + w5·variação anterior
#      com os pesos (w1..w5) do número de jogos que ele já tinha na temporada (n). "anterior" = último jogo disputado,
#      "preço inicial" = preço antes da estreia, "variação anterior" = a do último jogo.
#   2) soma zero: variação = bruto − K·preço, com K = Σ brutos ÷ Σ preços de todos que jogaram na rodada.
#      No Cartola a soma das variações de cada rodada dá ~0 (o que uns ganham, outros perdem); o desconto
#      proporcional ao preço é o que explica os pesos mudarem de rodada para rodada.
# Quem não joga não muda de preço. Ajustado com os Brasileirões 2025 e 2026 inteiros (projeto caRtola, https://github.com/henriquepgomide/caRtola,
# mercado salvo rodada a rodada, ~23 mil variações): erro médio C$ 0,029 em metade dos atletas guardada para teste
# (sem a soma zero: C$ 0,054). Do 6º jogo em diante w4 e w5 são ~0; depois do 21º jogo vale a linha 20.
# Os pesos de preço foram deslocados para o K médio das rodadas do Cartola ficar em 0 (com a soma zero, uma parte
# igual para todos no peso do preço se cancela); por isso o MPV usa o K médio das rodadas já encerradas.
PESOS_POR_JOGO = {   # jogos antes: (pontos, jogo anterior, preço, preço inicial, variação anterior)
     1: (+0.2835, -0.0142, +0.0000, -0.1147, -0.1251),   # no 2º jogo, preço = preço inicial + variação anterior
     2: (+0.2520, +0.0387, -0.1020, -0.0458, -0.3313),
     3: (+0.2385, -0.0597, -0.0577, -0.0559, -0.0947),
     4: (+0.2313, -0.0773, -0.0587, -0.0548, -0.0693),
     5: (+0.2159, -0.1042, -0.0637, -0.0003, -0.0124),
     6: (+0.2037, -0.1099, -0.0546, +0.0007, -0.0038),
     7: (+0.1940, -0.1109, -0.0472, -0.0005, -0.0097),
     8: (+0.1872, -0.1129, -0.0430, +0.0007, -0.0063),
     9: (+0.1818, -0.1173, -0.0365, -0.0007, +0.0002),
    10: (+0.1768, -0.1163, -0.0353, +0.0002, -0.0052),
    11: (+0.1725, -0.1183, -0.0300, -0.0013, -0.0044),
    12: (+0.1698, -0.1173, -0.0317, +0.0014, -0.0082),
    13: (+0.1662, -0.1189, -0.0277, +0.0006, -0.0023),
    14: (+0.1638, -0.1186, -0.0270, +0.0011, -0.0062),
    15: (+0.1608, -0.1192, -0.0244, +0.0009, +0.0010),
    16: (+0.1589, -0.1188, -0.0223, +0.0001, -0.0108),
    17: (+0.1575, -0.1187, -0.0224, +0.0014, -0.0106),
    18: (+0.1552, -0.1198, -0.0182, -0.0007, -0.0029),
    19: (+0.1533, -0.1209, -0.0180, +0.0014, -0.0028),
    20: (+0.1487, -0.1222, -0.0149, +0.0007, -0.0039),
}

# Estreia (n = 0): no Cartola os pesos dependem da rodada em que o atleta estreia, e não só dos jogos.
# Quem estreia no meio do campeonato perde bem menos pelo preço (Neymar estreou na rodada 4 com 19,2 pts:
# +5,24 no Cartola). Peso = A + B / (rodada − 1 + DESLOCAMENTO_RODADA), rodada = ordem na temporada (1 = primeira).
# Ajustado junto com a tabela acima (com a soma zero).
DESLOCAMENTO_RODADA = 2.45
PESOS_ESTREIA = {              # (A, B), já com o sinal
    "pontos": (0.3910, -0.0830),     # rodada 1: 0,357 ... rodada 5: 0,378 ... rodada 20: 0,387
    "preco":  (-0.0852, -0.1921),    # rodada 1: −0,164 ... rodada 5: −0,115 ... rodada 20: −0,094
}


def pesos_valorizacao(jogos_antes, rodada=1):
    """Pesos (pontos, jogo anterior, preço, preço inicial, variação anterior) do valor bruto para quem já tinha
    `jogos_antes` jogos. `rodada` (ordem da rodada na temporada, 1 = primeira) só conta na estreia."""
    if jogos_antes == 0:
        pp, pc = (a + b / (rodada - 1 + DESLOCAMENTO_RODADA)
                  for a, b in (PESOS_ESTREIA["pontos"], PESOS_ESTREIA["preco"]))
        return pp, 0.0, pc, 0.0, 0.0
    return PESOS_POR_JOGO[min(jogos_antes, max(PESOS_POR_JOGO))]

# só para o preço inicial: pontos por cartoleta do preço "justo" pela média da 25/26
PONTOS_POR_CARTOLETA = 0.5

# jogos separados por mais que isso caem em rodadas diferentes do fantasy
# (assim ida e volta do mata-mata viram rodadas distintas)
INTERVALO_ENTRE_RODADAS = timedelta(days=3)
# jogos do horário mais cedo (18:45 na Europa = 14:45 em Brasília; 13:45 no horário de verão europeu) do PRIMEIRO dia
# da rodada não valem para o fantasy: ficam isolados antes dos demais, então não pontuam, não contam para a
# valorização e não fecham o mercado. Os do mesmo horário nos outros dias valem. Só a fase de liga tem esse horário
HORA_MINIMA_EUROPA = 20
# as datas dos CSVs estão no fuso do PC (o coletor grava a hora local). FANTASY_FUSO (ex.: "America/Sao_Paulo")
# fixa outro fuso; sem ela, vale o do sistema (com horário de verão, se o sistema tiver)
FUSO_LOCAL = ZoneInfo(os.environ["FANTASY_FUSO"]) if os.environ.get("FANTASY_FUSO") else None
FUSO_EUROPA = ZoneInfo("Europe/Paris")


def fora_do_fantasy(partida):
    """Jogo que começa antes das 20h na Europa (o horário das 18:45). Só pesa no primeiro dia da rodada."""
    inicio = data(partida["data"])
    inicio = (inicio.replace(tzinfo=FUSO_LOCAL) if FUSO_LOCAL else inicio).astimezone(FUSO_EUROPA)   # sem fuso: o do sistema
    return inicio.hour < HORA_MINIMA_EUROPA


# ---------------------------------------------------------------- estruturas

@dataclass
class Rodada:
    numero: int
    jogos: list
    inicio: datetime = None       # primeiro jogo: é quando o mercado fecha
    fim: datetime = None
    status: str = ""              # aberta, futura, em andamento, encerrada
    fora: list = field(default_factory=list)   # jogos da semana que não valem (horário das 18:45 na Europa)

    @property
    def fase(self):
        fases = Counter(j["fase"] for j in self.jogos)
        return fases.most_common(1)[0][0] if fases else ""


@dataclass
class Jogador:
    player_id: int
    nome: str
    posicao: str
    time_id: int
    time: str
    valor_eur: float = 0.0
    lesionado: bool = False
    tecnico_id: int = 0   # só para técnico: id do técnico no SofaScore (= -player_id; foto)
    pais: str = ""        # alpha2 do SofaScore (elencos.csv), para a bandeira
    pais_nome: str = ""


@dataclass
class Atuacao:
    player_id: int
    event_id: int
    rodada: int
    time_id: int
    adversario: str
    mando: str
    minutos: int
    scouts: dict
    pontos: float
    resultado: str = ""   # só para técnico: vitória, empate ou derrota


@dataclass
class Dados:
    partidas: list
    rodadas: list
    jogadores: dict                                   # player_id -> Jogador
    atuacoes: list
    pontos_rodada: dict = field(default_factory=dict) # rodada -> {player_id: pontos}
    precos: dict = field(default_factory=dict)        # rodada -> {player_id: preço no início dela}
    variacoes: dict = field(default_factory=dict)     # rodada -> {player_id: variação ao fim dela}
    anterior: dict = field(default_factory=dict)      # player_id -> (jogos, média) na Champions anterior
    # escalações prováveis (ou confirmadas) dos jogos que ainda não começaram, de escalacoes_provaveis.csv:
    # event_id -> {"confirmada": bool, "jogadores": {player_id: (situação, motivo)}}
    # situação: titular, reserva, fora ou dúvida. Jogador do time fora da lista = não relacionado
    provaveis: dict = field(default_factory=dict)
    # parciais dos jogos em andamento (partidas_ao_vivo.csv + estatisticas_ao_vivo.csv): provisórias, só para
    # acompanhar a rodada. Não entram em atuacoes, média, preço, valorização nem no fechamento da rodada
    parciais: dict = field(default_factory=dict)       # rodada -> {player_id: pontos parciais}
    atuacoes_parciais: list = field(default_factory=list)
    ao_vivo: dict = field(default_factory=dict)        # event_id -> linha de partidas_ao_vivo.csv (placar, status...)

    def rodada(self, numero):
        return next((r for r in self.rodadas if r.numero == numero), None)

    def rodada_aberta(self):
        return next((r for r in self.rodadas if r.status == "aberta"), None)

    def ultima_encerrada(self):
        enc = [r for r in self.rodadas if r.status == "encerrada"]
        return enc[-1] if enc else None

    def rodada_atual(self):
        """A que está rolando; se nenhuma, a aberta; se nenhuma, a última."""
        for status in ("em andamento", "aberta"):
            r = next((r for r in self.rodadas if r.status == status), None)
            if r:
                return r
        return self.rodadas[-1] if self.rodadas else None

    def preco_atual(self, pid):
        """Preço para comprar agora: o da rodada aberta (ou o mais recente calculado)."""
        r = self.rodada_aberta() or self.rodada_atual()
        return self.precos.get(r.numero, {}).get(pid, PRECO_SEM_VALOR) if r else PRECO_SEM_VALOR

    def atuacoes_jogador(self, pid):
        return [a for a in self.atuacoes if a.player_id == pid]


# ---------------------------------------------------------------- leitura

def ler_csv(caminho):
    if not caminho.exists():
        return []
    with caminho.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def num(linha, chave):
    """Valor numérico de uma coluna; ausente ou vazia vale 0."""
    v = linha.get(chave)
    if v in (None, ""):
        return 0.0
    try:
        return float(v)
    except ValueError:
        return 0.0


def data(texto):
    return datetime.strptime(texto, "%Y-%m-%d %H:%M") if texto else None


# ---------------------------------------------------------------- rodadas

def agrupar_por_data(jogos):
    """Jogos (em ordem de data) em blocos: mais de INTERVALO_ENTRE_RODADAS entre dois jogos abre outro bloco."""
    blocos, atual, anterior = [], [], None
    for p in jogos:
        quando = data(p["data"])
        if anterior and quando - anterior > INTERVALO_ENTRE_RODADAS:
            blocos.append(atual)
            atual = []
        atual.append(p)
        anterior = quando
    if atual:
        blocos.append(atual)
    return blocos


def rodadas_por_numero(jogos):
    """Liga por pontos corridos: (jogos que valem, jogos fora) de cada rodada do campeonato, em ordem de data.
    Vale o maior bloco de jogos próximos da rodada; jogo adiado e remarcado para longe dele fica fora."""
    por_numero = defaultdict(list)
    for p in jogos:
        por_numero[p.get("rodada") or p["fase"]].append(p)
    grupos = []
    for js in por_numero.values():
        principal = max(agrupar_por_data(js), key=len)
        grupos.append((principal, [p for p in js if p not in principal]))
    return sorted(grupos, key=lambda g: g[0][0]["data"])


def montar_rodadas(partidas, agora, forcar_mercado=False, liga=None):
    cfg = liga or LIGA
    jogos = sorted((p for p in partidas if p["status"] != "cancelado" and p["data"]),
                   key=lambda p: p["data"])
    if cfg["rodadas"] == "numero":
        grupos = rodadas_por_numero(jogos)
    else:
        grupos = []
        for todos in agrupar_por_data(jogos):
            dia1 = todos[0]["data"][:10]
            js = [p for p in todos if not (p["data"][:10] == dia1 and fora_do_fantasy(p))] or todos
            grupos.append((js, [p for p in todos if p not in js]))

    if cfg.get("valendo_desde"):
        desde = data(cfg["valendo_desde"])
        for i, (js, fora) in enumerate(grupos):
            if data(js[0]["data"]) < desde <= data(js[-1]["data"]):
                grupos[i] = ([p for p in js if data(p["data"]) >= desde], fora + [p for p in js if data(p["data"]) < desde])

    resultado = []
    for n, (js, fora) in enumerate(grupos, 1):
        r = Rodada(n, js, data(js[0]["data"]), data(js[-1]["data"]), fora=fora)
        pendentes = [j for j in js if j["status"] in ("agendado", "ao vivo")]
        if not pendentes:
            r.status = "encerrada"     # jogo adiado não segura a rodada
        elif r.inicio <= agora or any(j["status"] != "agendado" for j in js):
            r.status = "em andamento"
        else:
            r.status = "futura"
        resultado.append(r)

    # como no Cartola, o mercado só reabre quando a rodada em andamento termina
    # (para isso, rode o coletor de novo depois do último jogo)
    rolando = any(r.status == "em andamento" for r in resultado)
    proxima = next((r for r in resultado if r.status == "futura"), None)
    # forcar_mercado: abre a próxima rodada mesmo com outra em andamento (só para testes)
    if proxima and (not rolando or forcar_mercado):
        proxima.status = "aberta"
    return resultado


# ---------------------------------------------------------------- scouts e pontos

def gols_sofridos_por_time(partidas):
    """(event_id, time_id) -> gols sofridos no jogo."""
    gs = {}
    for p in partidas:
        if p["status"] != "encerrado":
            continue
        gm, gv = int(num(p, "gols_mandante")), int(num(p, "gols_visitante"))
        gs[(p["event_id"], p["mandante_id"])] = gv
        gs[(p["event_id"], p["visitante_id"])] = gm
    return gs


def calcular_scouts(l, posicao, gols_sofridos, goleiro_principal):
    """Converte uma linha de estatisticas_jogadores.csv nos scouts do fantasy."""
    gols = num(l, "goals")
    # no SofaScore totalShots = no alvo + fora + bloqueado, e a bola na trave já está dentro
    # desses grupos (quase sempre em "fora"). Trave que virou gol fica só como gol.
    fora = num(l, "shotOffTarget")
    trave = min(num(l, "hitWoodwork"), fora)
    s = {
        "G": gols,
        "A": num(l, "goalAssist"),
        "FT": trave,
        # o chute no alvo inclui o gol; FD é só o que o goleiro defendeu
        "FD": max(0.0, num(l, "onTargetScoringAttempt") - gols),
        "FF": fora - trave + num(l, "blockedScoringAttempt"),
        "FS": num(l, "wasFouled"),
        "PS": num(l, "penaltyWon"),
        # desarme: todos os do SofaScore (totalTackle, ganhos ou não). Só os ganhos (wonTackle) davam ~35% menos DS
        # que o Cartola por posição; com todos, a média de laterais e zagueiros fica perto da do Brasileirão
        "DS": num(l, "totalTackle") if l.get("totalTackle") not in (None, "") else num(l, "wonTackle"),
        "DE": num(l, "saves"),
        "DP": num(l, "penaltySave"),
        "GC": num(l, "gol_contra"),
        "CV": num(l, "cartao_vermelho"),
        "CA": num(l, "cartao_amarelo"),
        "PP": num(l, "penaltyMiss"),
        "PC": num(l, "penaltyConceded"),
        "FC": num(l, "fouls"),
        "I": num(l, "totalOffside"),
    }
    minutos = num(l, "minutesPlayed")
    # SG: goleiro, zagueiro ou lateral que entrou em campo (qualquer minutagem) e time sem sofrer gol
    if posicao in ("G", "Z", "L") and gols_sofridos == 0 and minutos > 0:
        s["SG"] = 1
    if posicao == "G":
        # goalsConceded conta só os gols com ele em campo; sem a coluna, o placar vai para o goleiro principal
        if l.get("goalsConceded") not in (None, ""):
            s["GS"] = num(l, "goalsConceded")
        elif goleiro_principal:
            s["GS"] = gols_sofridos
    return {k: int(v) for k, v in s.items() if v}


def pontos_de(scouts):
    return round(sum(SCOUTS[k][1] * q for k, q in scouts.items()), 2)


def descricao_atuacao(a):
    """Scouts de um jogador, ou o resultado do jogo para o técnico."""
    return formatar_scouts(a.scouts) or a.resultado


def formatar_scouts(scouts):
    ordem = list(SCOUTS)
    return " ".join(f"{k}{q if q > 1 else ''}" for k, q in
                    sorted(scouts.items(), key=lambda kv: ordem.index(kv[0])))


# ---------------------------------------------------------------- preços

def preco_por_valor(valor_eur, limitar=True):
    if not valor_eur or valor_eur <= 0:
        return PRECO_SEM_VALOR
    p = VALOR_BASE + VALOR_INCLINACAO * math.log10(valor_eur / 1e6)
    return round(min(max(p, PRECO_INICIAL_MIN), PRECO_INICIAL_MAX), 2) if limitar else p


def preco_inicial(valor_eur, anterior=None):
    """anterior = (jogos, média) do jogador na Champions passada, ou None."""
    p_valor = p = preco_por_valor(valor_eur, limitar=False)
    if anterior and anterior[0]:
        jogos, med = anterior
        p = (jogos * med / PONTOS_POR_CARTOLETA + PESO_VALOR_MERCADO * p) / (jogos + PESO_VALOR_MERCADO)
        p = max(p, PISO_PRECO_VALOR * p_valor)
    # sem centavos: corta a parte decimal (C$ 13,87 -> C$ 13)
    return float(max(PRECO_INICIAL_MIN, math.floor(min(p * FATOR_PRECO_INICIAL, PRECO_INICIAL_MAX))))


def gravar_json(arq, obj):
    """Grava num temporário e troca no fim: se algo falhar no meio, o arquivo antigo continua inteiro."""
    arq = Path(arq)
    tmp = arq.with_name(arq.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    for _ in range(40):                  # no Windows a troca falha se outro processo estiver lendo naquele instante
        try:
            os.replace(tmp, arq)
            return
        except PermissionError:
            time.sleep(0.25)
    raise PermissionError(f"não consegui gravar {arq} (arquivo em uso)")


_trava_congelados = threading.Lock()


def ler_congelados(arq):
    try:
        return json.loads(Path(arq).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def congelar_valores(pasta, jogadores):
    """O preço inicial é refeito a cada carga, então um valor de mercado novo no elencos.csv (refeito a cada 72h)
    mudaria o preço de todas as rodadas, inclusive as já encerradas, e com ele o patrimônio dos times.
    Por isso cada player_id (inclusive o técnico, id = -tecnico_id) usa o primeiro valor de mercado com que
    apareceu. Quem ainda não tem valor (só aparece nas estatísticas) não é congelado: fica com o preço provisório
    e congela quando o elenco trouxer o valor. Quem sai do elenco (vendido para fora da Champions) segue com o
    valor guardado, em vez de cair para o preço de quem não tem valor.
    Congela-se o valor de mercado, não o preço: mudar as constantes de preço continua valendo para todos."""
    arq = Path(pasta) / ARQ_VALORES_CONGELADOS
    congelados = ler_congelados(arq)
    novos = {str(pid): j for pid, j in jogadores.items() if j.valor_eur and str(pid) not in congelados}
    if novos:
        with _trava_congelados:
            congelados = ler_congelados(arq)   # relê dentro da trava: outra requisição pode ter gravado antes
            hoje = datetime.now().strftime("%Y-%m-%d")
            faltam = {k: j for k, j in novos.items() if k not in congelados}
            if faltam:
                for k, j in faltam.items():
                    congelados[k] = {"valor_eur": j.valor_eur, "jogador": j.nome, "time": j.time,
                                     "congelado_em": hoje}
                gravar_json(arq, congelados)
    for pid, j in jogadores.items():
        c = congelados.get(str(pid))
        if c:
            j.valor_eur = float(c["valor_eur"])


_cache_anterior = {}


def medias_temporada_anterior(pasta=None, liga=None):
    """player_id -> (jogos, média) na Champions anterior, pelas mesmas regras de pontuação.
    Vazio se a pasta não existir. Fica em memória enquanto o CSV não mudar."""
    pasta = Path(pasta or PASTA_TEMPORADA_ANTERIOR)
    arq = pasta / "estatisticas_jogadores.csv"
    if not arq.exists() or not (pasta / "partidas.csv").exists():
        return {}
    chave = (str(pasta), arq.stat().st_mtime)
    if chave not in _cache_anterior:
        ant = carregar(pasta, agora=datetime(2100, 1, 1), temporada_anterior=False, congelar=False, liga=liga)
        soma = defaultdict(lambda: [0, 0.0])
        for a in ant.atuacoes:
            soma[a.player_id][0] += 1
            soma[a.player_id][1] += a.pontos
        _cache_anterior.clear()
        _cache_anterior[chave] = {pid: (n, round(t / n, 2)) for pid, (n, t) in soma.items()}
    return _cache_anterior[chave]


def variacao_bruta(preco, pontos, anterior=0.0, jogos_antes=0, rodada=1, preco_inicial=None, var_anterior=0.0):
    """Passo 1 da valorização: o valor antes do desconto da soma zero."""
    w = pesos_valorizacao(jogos_antes, rodada)
    if preco_inicial is None:
        preco_inicial = preco
    return w[0] * pontos + w[1] * anterior + w[2] * preco + w[3] * preco_inicial + w[4] * var_anterior


def ajuste_soma_zero(brutos_e_precos):
    """K da rodada: Σ brutos ÷ Σ preços de quem jogou (lista de pares (bruto, preço))."""
    soma_p = sum(p for _, p in brutos_e_precos)
    return sum(b for b, _ in brutos_e_precos) / soma_p if soma_p else 0.0


def variacao_preco(preco, bruto, ajuste=0.0):
    """Passo 2: desconta K·preço (soma zero) e respeita o preço mínimo."""
    return round(max(PRECO_MIN, preco + bruto - ajuste * preco) - preco, 2)


def minimo_para_valorizar(preco, anterior=0.0, jogos_antes=0, rodada=1, preco_inicial=None, var_anterior=0.0, ajuste=0.0):
    """Pontos que o jogador precisa fazer no próximo jogo para não perder preço.
    `ajuste` = K da soma zero da rodada, que só se sabe depois dela. O padrão 0 é o melhor palpite: no Cartola o K
    tem média ~0 (Brasileirões 2025 e 2026), e com K = 0 o MPV acertou se o jogador valorizou ou não em 97% dos
    casos, um pouco melhor que com a média dos K das rodadas anteriores."""
    w = pesos_valorizacao(jogos_antes, rodada)
    if preco_inicial is None:
        preco_inicial = preco
    resto = w[1] * anterior + w[2] * preco + w[3] * preco_inicial + w[4] * var_anterior - ajuste * preco
    return round(-resto / w[0], 2)


def calcular_precos(dados):
    preco = {pid: preco_inicial(j.valor_eur, dados.anterior.get(pid)) for pid, j in dados.jogadores.items()}
    congelado = False   # depois da primeira rodada não encerrada, os preços param de mudar
    ultimo = {}         # pontos do último jogo disputado, para o termo "anterior"
    jogos = {}          # jogos já disputados na temporada
    inicial = {}        # preço antes da estreia
    var_ant = {}        # variação do último jogo disputado
    dados.ultimo_jogo, dados.jogos_disputados = ultimo, jogos
    dados.preco_antes_estreia, dados.ultima_variacao = inicial, var_ant
    dados.ordem_rodada = {}   # número da rodada -> ordem na temporada (1 = primeira), para os pesos da estreia
    dados.ajustes = {}        # número da rodada -> K da soma zero
    for ordem, r in enumerate(dados.rodadas, 1):
        dados.ordem_rodada[r.numero] = ordem
        dados.precos[r.numero] = dict(preco)
        dados.variacoes[r.numero] = {}
        if r.status != "encerrada" or congelado:
            congelado = True
            continue
        pontos = dados.pontos_rodada.get(r.numero, {})
        bruto = {}
        for pid, pts in pontos.items():
            inicial.setdefault(pid, preco[pid])
            bruto[pid] = variacao_bruta(preco[pid], pts, ultimo.get(pid, 0.0), jogos.get(pid, 0), ordem,
                                        inicial[pid], var_ant.get(pid, 0.0))
        k = dados.ajustes[r.numero] = ajuste_soma_zero([(bruto[pid], preco[pid]) for pid in pontos])
        for pid, pts in pontos.items():
            var = variacao_preco(preco[pid], bruto[pid], k)
            var_ant[pid] = var
            dados.variacoes[r.numero][pid] = var
            preco[pid] = round(preco[pid] + var, 2)
            ultimo[pid] = pts
            jogos[pid] = jogos.get(pid, 0) + 1


# ---------------------------------------------------------------- carga geral

def carregar(pasta=None, agora=None, forcar_mercado=False, temporada_anterior=True, congelar=True, liga=None):
    """liga: chave de LIGAS (padrão: a escolhida com usar_liga). Define as rodadas e a temporada anterior."""
    cfg = dict(LIGAS[liga], chave=liga) if liga else LIGA
    pasta = Path(pasta or RAIZ / cfg["dados"])
    agora = agora or datetime.now()
    partidas = ler_csv(pasta / "partidas.csv")
    if not partidas:
        raise SystemExit(f"Não achei {pasta / 'partidas.csv'}. Rode antes: python champions_sofascore.py")
    estatisticas = ler_csv(pasta / "estatisticas_jogadores.csv")
    elencos = ler_csv(pasta / "elencos.csv")

    # o que começa depois de "agora" ainda não aconteceu (vale para simular datas passadas)
    for p in partidas:
        if p["data"] and data(p["data"]) > agora:
            p.update(status="agendado", gols_mandante="", gols_visitante="")
    # a posição usa todos os jogos já coletados, mesmo simulando uma data passada: é classificação, não resultado
    todas_estatisticas = estatisticas
    estatisticas = [l for l in estatisticas if data(l["data"]) <= agora]

    rodadas = montar_rodadas(partidas, agora, forcar_mercado, cfg)
    rodada_do_jogo = {j["event_id"]: r.numero for r in rodadas for j in r.jogos}

    # jogadores: o elenco manda; quem só aparece nas estatísticas entra com o último time em que jogou
    jogadores = {}
    for l in elencos:
        if not l["player_id"]:
            continue
        pid = int(l["player_id"])
        if pid in jogadores:
            continue
        jogadores[pid] = Jogador(pid, l["jogador"], posicao_fantasy(l["posicao"], l.get("posicao_detalhada")),
                                 int(l["time_id"]), l["time"],
                                 num(l, "valor_mercado_eur"), l["lesionado"] == "True",
                                 pais=l.get("pais") or "", pais_nome=l.get("pais_nome") or "")
    for l in sorted(estatisticas, key=lambda l: l["data"]):
        pid = int(l["player_id"])
        if pid not in jogadores:
            jogadores[pid] = Jogador(pid, l["jogador"], posicao_fantasy(l["posicao"]), int(l["time_id"]), l["time"])
        elif not jogadores[pid].posicao:
            jogadores[pid].posicao = posicao_fantasy(l["posicao"])
    posicao_pelos_jogos(todas_estatisticas, jogadores, {int(l["player_id"]) for l in elencos if l["posicao"] == "M"})
    for pid, pos in AJUSTES_POSICAO.items():
        if pid in jogadores:
            jogadores[pid].posicao = pos

    # técnicos (a pessoa). Preço pelo "valor": média dos 11 jogadores mais valiosos do elenco do clube atual
    # (ou do último que comandou, se saiu da Champions), congelado na primeira vez como o dos jogadores
    clubes = {}
    for p in partidas:
        clubes[int(p["mandante_id"])] = p["mandante"]
        clubes[int(p["visitante_id"])] = p["visitante"]
    valores = {}
    for j in jogadores.values():
        if j.valor_eur:
            valores.setdefault(j.time_id, []).append(j.valor_eur)

    def valor_clube(tid):
        top = sorted(valores.get(tid, []), reverse=True)[:11]
        return sum(top) / len(top) if top else 0.0

    # técnico atual de cada clube da competição (tecnicos.csv)
    atual = {}
    for l in ler_csv(pasta / "tecnicos.csv"):
        tid = int(l["time_id"])
        if l.get("tecnico_id") and tid in clubes:
            atual[tid] = int(l["tecnico_id"])
            jogadores[id_tecnico(l["tecnico_id"])] = Jogador(
                id_tecnico(l["tecnico_id"]), l["tecnico"], "T", tid, clubes[tid], valor_clube(tid),
                tecnico_id=int(l["tecnico_id"]), pais=l.get("pais") or "", pais_nome=l.get("pais_nome") or "")
    # quem comandou cada jogo (tecnicos_jogos.csv); quem não é mais técnico de clube da Champions fica sem clube
    data_jogo = {p["event_id"]: p["data"] for p in partidas}
    tecnico_do_jogo = {}
    for l in sorted(ler_csv(pasta / "tecnicos_jogos.csv"), key=lambda l: data_jogo.get(l["event_id"], "")):
        mid, tid = int(l["tecnico_id"]), int(l["time_id"])
        tecnico_do_jogo[(l["event_id"], tid)] = mid
        if id_tecnico(mid) not in jogadores or jogadores[id_tecnico(mid)].time_id == 0:
            # sem clube: o valor é o do último clube que comandou (a lista está em ordem de data)
            jogadores[id_tecnico(mid)] = Jogador(id_tecnico(mid), l["tecnico"], "T", 0, SEM_CLUBE,
                                                 valor_clube(tid), tecnico_id=mid)
    if congelar:
        congelar_valores(pasta, jogadores)

    # gol sofrido vai para o goleiro que mais jogou em cada time em cada jogo
    gs = gols_sofridos_por_time(partidas)
    goleiro_principal = {}
    for l in estatisticas:
        pos = jogadores[int(l["player_id"])].posicao
        if pos != "G":
            continue
        chave = (l["event_id"], l["time_id"])
        if chave not in goleiro_principal or num(l, "minutesPlayed") > goleiro_principal[chave][1]:
            goleiro_principal[chave] = (l["player_id"], num(l, "minutesPlayed"))

    atuacoes = []
    for l in estatisticas:
        rodada = rodada_do_jogo.get(l["event_id"])
        if rodada is None:
            continue
        pid = int(l["player_id"])
        pos = jogadores[pid].posicao
        chave = (l["event_id"], l["time_id"])
        principal = goleiro_principal.get(chave, (None,))[0] == l["player_id"]
        sc = calcular_scouts(l, pos, gs.get(chave, 0), principal)
        atuacoes.append(Atuacao(pid, int(l["event_id"]), rodada, int(l["time_id"]), l["adversario"],
                                l["mando"], int(num(l, "minutesPlayed")), sc, pontos_de(sc)))

    # pontuação do técnico em cada jogo encerrado
    soma_time = {}
    for a in atuacoes:
        soma_time[(a.event_id, a.time_id)] = soma_time.get((a.event_id, a.time_id), 0) + a.pontos
    for p in partidas:
        rodada = rodada_do_jogo.get(p["event_id"])
        if p["status"] != "encerrado" or rodada is None:
            continue
        ev, gm, gv = int(p["event_id"]), int(num(p, "gols_mandante")), int(num(p, "gols_visitante"))
        for tid, adv, mando, pro, contra in ((int(p["mandante_id"]), p["visitante"], "casa", gm, gv),
                                             (int(p["visitante_id"]), p["mandante"], "fora", gv, gm)):
            if (ev, tid) not in soma_time:
                continue   # jogo sem estatísticas
            # quem estava no banco naquele jogo; sem essa informação, o técnico atual do clube
            mid = tecnico_do_jogo.get((p["event_id"], tid)) or atual.get(tid)
            if not mid:
                continue
            venceu = pro > contra
            pts = round(soma_time[(ev, tid)] / DIVISOR_TECNICO + (BONUS_VITORIA_TECNICO if venceu else 0), 2)
            res = "vitória" if venceu else "empate" if pro == contra else "derrota"
            atuacoes.append(Atuacao(id_tecnico(mid), ev, rodada, tid, adv, mando, 90, {}, pts, res))

    dados = Dados(partidas, rodadas, jogadores, atuacoes)
    for a in atuacoes:
        pr = dados.pontos_rodada.setdefault(a.rodada, {})
        pr[a.player_id] = round(pr.get(a.player_id, 0) + a.pontos, 2)
    dados.anterior = medias_temporada_anterior(RAIZ / cfg["anterior"], cfg["chave"]) if temporada_anterior else {}
    dados.provaveis = ler_provaveis(pasta, partidas)
    ler_parciais(dados, pasta, rodada_do_jogo, tecnico_do_jogo, atual, agora)
    calcular_precos(dados)
    return dados


def ler_parciais(dados, pasta, rodada_do_jogo, tecnico_do_jogo, atual, agora):
    """Pontos provisórios dos jogos que a coleta normal ainda não trouxe como encerrados, a partir das parciais
    (champions_sofascore.py --so-ao-vivo). Mesmas regras de scouts, com o placar do momento (SG e GS provisórios)."""
    status = {p["event_id"]: p["status"] for p in dados.partidas}
    vivos = {p["event_id"]: p for p in ler_csv(pasta / "partidas_ao_vivo.csv")
             if status.get(p["event_id"]) not in (None, "encerrado") and p["event_id"] in rodada_do_jogo
             and p.get("data") and data(p["data"]) <= agora and data(p.get("atualizado_em") or p["data"]) <= agora}
    if not vivos:
        return
    estat = [l for l in ler_csv(pasta / "estatisticas_ao_vivo.csv")
             if l["event_id"] in vivos and int(l["player_id"]) in dados.jogadores]
    gs = {}
    for p in vivos.values():
        gm, gv = int(num(p, "gols_mandante")), int(num(p, "gols_visitante"))
        gs[(p["event_id"], p["mandante_id"])], gs[(p["event_id"], p["visitante_id"])] = gv, gm
    goleiro = {}
    for l in estat:
        if dados.jogadores[int(l["player_id"])].posicao == "G":
            chave = (l["event_id"], l["time_id"])
            if chave not in goleiro or num(l, "minutesPlayed") > goleiro[chave][1]:
                goleiro[chave] = (l["player_id"], num(l, "minutesPlayed"))
    atu = []
    for l in estat:
        pid, chave = int(l["player_id"]), (l["event_id"], l["time_id"])
        sc = calcular_scouts(l, dados.jogadores[pid].posicao, gs.get(chave, 0), goleiro.get(chave, (None,))[0] == l["player_id"])
        atu.append(Atuacao(pid, int(l["event_id"]), rodada_do_jogo[l["event_id"]], int(l["time_id"]), l["adversario"],
                           l["mando"], int(num(l, "minutesPlayed")), sc, pontos_de(sc)))
    # técnico: mesma conta, com o placar do momento (o +1 da vitória vale para quem está ganhando)
    soma = {}
    for a in atu:
        soma[(a.event_id, a.time_id)] = soma.get((a.event_id, a.time_id), 0) + a.pontos
    for ev, p in vivos.items():
        gm, gv = int(num(p, "gols_mandante")), int(num(p, "gols_visitante"))
        for tid, adv, mando, pro, contra in ((int(p["mandante_id"]), p["visitante"], "casa", gm, gv),
                                             (int(p["visitante_id"]), p["mandante"], "fora", gv, gm)):
            mid = tecnico_do_jogo.get((ev, tid)) or atual.get(tid)
            if (int(ev), tid) not in soma or not mid or id_tecnico(mid) not in dados.jogadores:
                continue
            pts = round(soma[(int(ev), tid)] / DIVISOR_TECNICO + (BONUS_VITORIA_TECNICO if pro > contra else 0), 2)
            res = "vitória" if pro > contra else "empate" if pro == contra else "derrota"
            atu.append(Atuacao(id_tecnico(mid), int(ev), rodada_do_jogo[ev], tid, adv, mando, 90, {}, pts, res))
    dados.ao_vivo = vivos
    dados.atuacoes_parciais = atu
    for a in atu:
        pr = dados.parciais.setdefault(a.rodada, {})
        pr[a.player_id] = round(pr.get(a.player_id, 0) + a.pontos, 2)


def ler_provaveis(pasta, partidas):
    """Só os jogos que ainda não terminaram (depois do jogo valem as estatísticas)."""
    abertos = {p["event_id"] for p in partidas if p["status"] in ("agendado", "ao vivo")}
    prov = {}
    for l in ler_csv(Path(pasta) / "escalacoes_provaveis.csv"):
        if l["event_id"] not in abertos or not l["player_id"]:
            continue
        ev = prov.setdefault(l["event_id"], {"confirmada": l["confirmada"] == "True", "jogadores": {}})
        ev["jogadores"][int(l["player_id"])] = (l["situacao"], l["motivo"])
    return prov
