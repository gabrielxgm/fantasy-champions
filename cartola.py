#!/usr/bin/env python3
"""
Fantasy da Champions no estilo Cartola: mercado, escalação, pontuação e ranking.

Lê os CSVs de dados_champions/ (pelas regras de pontuacao.py) e guarda os times em meus_times.json.
Atualize os dados antes de usar: python champions_sofascore.py

Uso:
  python cartola.py rodadas
  python cartola.py mercado [--pos G|D|M|F] [--clube TEXTO] [--nome TEXTO] [--ordem media|preco|pontos|custo] [--max-preco X] [-n 30]
  python cartola.py jogador ID_OU_NOME
  python cartola.py pontos [--rodada N] [--pos M] [-n 20]
  python cartola.py escalar --time NOME --formacao 4-3-3 --capitao ID  ID ID ... (os 11 ids)
  python cartola.py time --time NOME [--rodada N]
  python cartola.py ranking [--rodada N]
  python cartola.py regras

Para testar com jogos passados sem mexer nos times de verdade:
  python cartola.py --agora "2026-11-20 12:00" --times teste.json rodadas
"""
import argparse
import json
import sys
import threading
import unicodedata
from datetime import datetime
from pathlib import Path

import pontuacao as P

ARQ_TIMES = P.RAIZ / P.LIGA["times"]   # muda com --liga


# ---------------------------------------------------------------- utilidades

def sem_acento(texto):
    return "".join(c for c in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(c)).lower()


def corta(texto, n):
    texto = str(texto or "")
    return texto if len(texto) <= n else texto[: n - 1] + "…"


def tabela(cabecalho, linhas, alinhar_direita=()):
    larguras = [len(c) for c in cabecalho]
    for l in linhas:
        larguras = [max(w, len(str(v))) for w, v in zip(larguras, l)]

    def fmt(l):
        return "  ".join(str(v).rjust(w) if i in alinhar_direita else str(v).ljust(w)
                         for i, (v, w) in enumerate(zip(l, larguras))).rstrip()

    print(fmt(cabecalho))
    print("  ".join("-" * w for w in larguras))
    for l in linhas:
        print(fmt(l))


def fmt_data(d):
    return d.strftime("%d/%m %H:%M") if d else "-"


def media(dados, pid):
    pts = [a.pontos for a in dados.atuacoes_jogador(pid)]
    return round(sum(pts) / len(pts), 2) if pts else 0.0


def proximos_jogos(dados, rodada):
    """time_id -> 'x Adversário (C/F)' na rodada dada."""
    jogos = {}
    if not rodada:
        return jogos
    for j in rodada.jogos:
        jogos[int(j["mandante_id"])] = f"x {j['visitante']} (C)"
        jogos[int(j["visitante_id"])] = f"x {j['mandante']} (F)"
    return jogos


def escalacoes_da_rodada(dados, rodada):
    """player_id -> {"situacao", "motivo", "confirmada"} dos times cujo jogo na rodada já tem escalação
    (provável ou confirmada) no escalacoes_provaveis.csv. Jogador do elenco fora da lista = "não relacionado".
    Times sem escalação publicada não aparecem."""
    if not rodada:
        return {}
    times = {}
    for jg in rodada.jogos:
        ev = dados.provaveis.get(jg["event_id"])
        if ev:
            times[int(jg["mandante_id"])] = times[int(jg["visitante_id"])] = ev
    res = {}
    for j in dados.jogadores.values():
        ev = times.get(j.time_id)
        if ev and not P.eh_tecnico(j.player_id):
            sit, motivo = ev["jogadores"].get(j.player_id, ("não relacionado", ""))
            res[j.player_id] = {"situacao": sit, "motivo": motivo, "confirmada": ev["confirmada"]}
    return res


def achar_jogador(dados, texto):
    if str(texto).lstrip("-").isdigit():   # técnicos têm id negativo
        j = dados.jogadores.get(int(texto))
        if not j:
            sys.exit(f"Jogador {texto} não encontrado.")
        return j
    alvo = sem_acento(texto)
    achados = [j for j in dados.jogadores.values() if alvo in sem_acento(j.nome)]
    if len(achados) == 1:
        return achados[0]
    if not achados:
        sys.exit(f"Nenhum jogador com '{texto}' no nome.")
    print(f"Mais de um jogador com '{texto}'. Use o ID:")
    tabela(["ID", "Jogador", "Pos", "Time"], [[j.player_id, j.nome, j.posicao, j.time] for j in achados[:30]])
    sys.exit(1)


# ---------------------------------------------------------------- times salvos

# o servidor atende as ligas ao mesmo tempo: cada pedido (thread) diz qual arquivo de times usar
_pedido = threading.local()


def arquivo_times():
    return getattr(_pedido, "arquivo_times", None) or ARQ_TIMES


def ler_times():
    arq = arquivo_times()
    if not arq.exists():
        return {}
    return json.loads(arq.read_text(encoding="utf-8"))


gravar_json = P.gravar_json   # temporário + troca (fica no pontuacao, que também grava os valores congelados)


def salvar_times(times):
    gravar_json(arquivo_times(), times)


def pegar_time(times, nome):
    for n, t in times.items():
        if sem_acento(n) == sem_acento(nome):
            return n, t
    existentes = ", ".join(times) or "nenhum"
    sys.exit(f"Time '{nome}' não existe (times: {existentes}). Crie escalando: python cartola.py escalar --time {nome} ...")


def escalacao_na_rodada(time, numero):
    """Escalação que vale na rodada: a salva para ela ou, se não houver, a última anterior (como no Cartola)."""
    validas = [int(k) for k in time.get("escalacoes", {}) if int(k) <= numero]
    return time["escalacoes"][str(max(validas))] if validas else None


def patrimonio(dados, time, ate_rodada):
    """Patrimônio no início da rodada: inicial + valorização dos escalados nas rodadas encerradas antes dela."""
    total = P.PATRIMONIO_INICIAL
    for r in dados.rodadas:
        if r.numero >= ate_rodada or r.status != "encerrada":
            continue
        esc = escalacao_na_rodada(time, r.numero)
        if esc:
            total += sum(dados.variacoes.get(r.numero, {}).get(pid, 0) for pid in esc["jogadores"])
    return round(total, 2)


def pontos_time(dados, esc, numero):
    """Pontuação do time na rodada, com banco de reservas e reserva de luxo (regras do Cartola).

    - Titular que não entrou em campo (jogo do time já terminou ou time sem jogo) é trocado pelo
      reserva da posição, se o reserva jogou e fez mais de 0 pontos.
    - Reserva de luxo: se todos os titulares da posição jogaram, entra no lugar do que fez menos
      pontos (pontos do jogador, sem o ×1,5 do capitão; o capitão também pode sair), desde que tenha
      feito mais pontos que ele.
    - O reserva (comum ou de luxo) que entra no lugar do capitão herda o capitão (×1,5).
      Se faltaram dois titulares da mesma posição e um é o capitão, o reserva entra no lugar do capitão.
    - Enquanto o jogo de alguém não terminou ("pendente"), nada é trocado envolvendo esse jogador.
    - Jogo em andamento com parcial (--so-ao-vivo): quem já entrou fica "parcial" e conta com os pontos do
      momento; como no pendente, nenhuma troca envolvendo ele até a coleta trazer o jogo encerrado.

    Devolve (linhas, total). Cada linha é um dict com pid, papel ("titular"/"reserva"), pos,
    bruto (pontos do jogador ou None), situacao ("jogou"/"nao_jogou"/"pendente"/"parcial"),
    pontos (o que conta para o time), capitao (quem pontua ×1,5 no fim, inclusive o reserva que herdou)
    e, nas trocas, "substituido_por" / "entrou_no_lugar_de".
    """
    r = dados.rodada(numero)
    pr = dados.pontos_rodada.get(numero, {})
    pp = dados.parciais.get(numero, {})
    pendentes = {int(j[k]) for j in (r.jogos if r else []) if j["status"] in ("agendado", "ao vivo")
                 for k in ("mandante_id", "visitante_id")}

    def linha(pid, papel):
        pid = int(pid)
        j = dados.jogadores.get(pid)
        if pid in pr:
            sit = "jogou"
        elif pid in pp:
            return {"pid": pid, "papel": papel, "pos": j.posicao if j else "", "bruto": pp[pid], "situacao": "parcial"}
        elif j and j.time_id in pendentes:
            sit = "pendente"
        else:
            sit = "nao_jogou"
        return {"pid": pid, "papel": papel, "pos": j.posicao if j else "", "bruto": pr.get(pid), "situacao": sit}

    capitao = esc["capitao"]
    luxo = esc.get("luxo")
    titulares = [linha(pid, "titular") for pid in esc["jogadores"]]
    reservas = [linha(pid, "reserva") for pid in (esc.get("reservas") or {}).values()]

    for rv in reservas:
        # reserva só entra se jogou e fez mais de 0 pontos
        if rv["situacao"] != "jogou" or (rv["bruto"] or 0) <= 0:
            continue
        da_pos = [t for t in titulares if t["pos"] == rv["pos"]]
        # se faltou mais de um da posição, o reserva entra primeiro no lugar do capitão (e herda o ×1,5)
        ausentes = [t for t in da_pos if t["situacao"] == "nao_jogou" and "substituido_por" not in t]
        ausente = next((t for t in ausentes if t["pid"] == capitao), ausentes[0] if ausentes else None)
        if ausente:
            ausente["substituido_por"], rv["entrou_no_lugar_de"] = rv["pid"], ausente["pid"]
        elif rv["pid"] == luxo and da_pos and all(t["situacao"] == "jogou" for t in da_pos):
            candidatos = [t for t in da_pos if "substituido_por" not in t]
            pior = min(candidatos, key=lambda t: t["bruto"]) if candidatos else None
            if pior and rv["bruto"] > pior["bruto"]:
                pior["substituido_por"], rv["entrou_no_lugar_de"] = rv["pid"], pior["pid"]

    # capitão no fim: o titular escolhido, ou o reserva que entrou no lugar dele
    cap = next((t for t in titulares if t["pid"] == capitao), None)
    if cap and "substituido_por" in cap:
        cap = next(rv for rv in reservas if rv["pid"] == cap["substituido_por"])
    for l in titulares + reservas:
        l["capitao"] = l is cap
    for t in titulares:
        mult = P.MULT_CAPITAO if t["capitao"] else 1
        t["pontos"] = 0.0 if "substituido_por" in t else round((t["bruto"] or 0) * mult, 2)
    for rv in reservas:
        mult = P.MULT_CAPITAO if rv["capitao"] else 1
        rv["pontos"] = round((rv["bruto"] or 0) * mult, 2) if "entrou_no_lugar_de" in rv else 0.0
    linhas = titulares + reservas
    return linhas, round(sum(l["pontos"] for l in linhas), 2)


# ---------------------------------------------------------------- comandos

def cmd_rodadas(dados, args):
    linhas = []
    for r in dados.rodadas:
        linhas.append([r.numero, r.fase, fmt_data(r.inicio), fmt_data(r.fim), len(r.jogos), r.status])
    tabela(["Rod", "Fase", "Início", "Fim", "Jogos", "Status"], linhas, alinhar_direita=(0, 4))
    aberta = dados.rodada_aberta()
    if aberta:
        print(f"\nMercado aberto para a rodada {aberta.numero}; fecha em {fmt_data(aberta.inicio)}.")
    else:
        print("\nMercado fechado (rodada em andamento ou temporada sem jogos futuros).")


def cmd_mercado(dados, args):
    r = dados.rodada_aberta() or dados.rodada_atual()
    prox = proximos_jogos(dados, r)
    ultima = dados.ultima_encerrada()
    linhas = []
    for j in dados.jogadores.values():
        if args.pos and j.posicao != args.pos.upper():
            continue
        if args.clube and sem_acento(args.clube) not in sem_acento(j.time):
            continue
        if args.nome and sem_acento(args.nome) not in sem_acento(j.nome):
            continue
        preco = dados.preco_atual(j.player_id)
        if args.max_preco is not None and preco > args.max_preco:
            continue
        atu = dados.atuacoes_jogador(j.player_id)
        med = media(dados, j.player_id)
        var = dados.variacoes.get(ultima.numero, {}).get(j.player_id, 0) if ultima else 0
        linhas.append({
            "j": j, "preco": preco, "media": med, "jogos": len(atu), "var": var,
            "total": round(sum(a.pontos for a in atu), 2),
            "custo": med / preco if preco else 0,
        })
    chave = {"media": "media", "preco": "preco", "pontos": "total", "custo": "custo"}[args.ordem]
    linhas.sort(key=lambda x: (x[chave], x["media"]), reverse=True)

    print(f"Mercado para a rodada {r.numero if r else '-'} ({len(linhas)} jogadores; mostrando {min(args.n, len(linhas))})\n")
    tabela(["ID", "Jogador", "Pos", "Time", "Preço", "Var", "Média", "J", "Total", "Próximo", ""],
           [[x["j"].player_id, corta(x["j"].nome, 24), x["j"].posicao, corta(x["j"].time, 18),
             f"{x['preco']:.2f}", f"{x['var']:+.2f}", f"{x['media']:.2f}", x["jogos"], f"{x['total']:.1f}",
             corta(prox.get(x["j"].time_id, "sem jogo"), 24), "lesionado" if x["j"].lesionado else ""]
            for x in linhas[: args.n]],
           alinhar_direita=(0, 4, 5, 6, 7, 8))


def cmd_jogador(dados, args):
    j = achar_jogador(dados, args.jogador)
    print(f"{j.nome} (ID {j.player_id}) - {P.POSICOES.get(j.posicao, j.posicao)} - {j.time}"
          + (" - LESIONADO" if j.lesionado else ""))
    if j.valor_eur:
        print(f"Valor de mercado: €{j.valor_eur / 1e6:.1f}M (preço por valor C$ {P.preco_por_valor(j.valor_eur):.2f})")
    ant = dados.anterior.get(j.player_id)
    if ant:
        print(f"Temporada anterior: {ant[0]} jogos, média {ant[1]:.2f}")
    print(f"Preço inicial: C$ {P.preco_inicial(j.valor_eur, ant):.2f}")
    print(f"Preço atual: C$ {dados.preco_atual(j.player_id):.2f}   Média: {media(dados, j.player_id):.2f}\n")
    linhas = []
    for a in sorted(dados.atuacoes_jogador(j.player_id), key=lambda a: a.rodada):
        linhas.append([a.rodada, f"x {a.adversario}" + (" (C)" if a.mando == "casa" else " (F)"), a.minutos,
                       f"{dados.precos[a.rodada].get(j.player_id, 0):.2f}",
                       f"{dados.variacoes[a.rodada].get(j.player_id, 0):+.2f}",
                       f"{a.pontos:.2f}", P.formatar_scouts(a.scouts)])
    if linhas:
        tabela(["Rod", "Jogo", "Min", "Preço", "Var", "Pts", "Scouts"], linhas, alinhar_direita=(0, 2, 3, 4, 5))
    else:
        print(f"Ainda não entrou em campo nesta {P.LIGA['nome']}.")


def cmd_pontos(dados, args):
    numero = args.rodada or max(dados.pontos_rodada, default=None)
    if not numero or numero not in dados.pontos_rodada:
        sys.exit("Ainda não há pontuação para essa rodada.")
    r = dados.rodada(numero)
    atu = [a for a in dados.atuacoes if a.rodada == numero
           and (not args.pos or dados.jogadores[a.player_id].posicao == args.pos.upper())]
    atu.sort(key=lambda a: a.pontos, reverse=True)
    print(f"Rodada {numero} ({r.fase}, {r.status}) - melhores pontuações\n")
    tabela(["ID", "Jogador", "Pos", "Time", "Jogo", "Min", "Pts", "Scouts"],
           [[a.player_id, corta(dados.jogadores[a.player_id].nome, 24), dados.jogadores[a.player_id].posicao,
             corta(dados.jogadores[a.player_id].time, 18), corta(f"x {a.adversario}", 20), a.minutos,
             f"{a.pontos:.2f}", P.formatar_scouts(a.scouts)] for a in atu[: args.n]],
           alinhar_direita=(0, 5, 6))


class ErroEscalacao(Exception):
    pass


def clubes(dados):
    """time_id -> nome dos clubes da competição (os que aparecem em partidas.csv)."""
    res = {}
    for p in dados.partidas:
        res[int(p["mandante_id"])] = p["mandante"]
        res[int(p["visitante_id"])] = p["visitante"]
    return res


def salvar_escalacao(dados, nome_time, formacao, capitao, ids, reservas=None, luxo=None, clube=None):
    """Valida e salva a escalação para a rodada aberta. Usada pela linha de comando e pelo servidor.
    reservas: {posição: player_id}, no máximo um por posição; luxo: um dos reservas (ou None).
    clube: time_id do clube do coração (o escudo dele vira o do time); None mantém o que já estava.
    Devolve um dict com o resumo e os avisos; levanta ErroEscalacao se algo estiver errado."""
    r = dados.rodada_aberta()
    if not r:
        raise ErroEscalacao("Mercado fechado: não há rodada aberta agora.")
    if formacao not in P.FORMACOES:
        raise ErroEscalacao(f"Formação inválida. Opções: {', '.join(P.FORMACOES)}")
    nome_time = (nome_time or "").strip()
    if not nome_time:
        raise ErroEscalacao("Dê um nome ao time.")
    if len(ids) != 12 or len(set(ids)) != 12:
        raise ErroEscalacao(f"Escale 11 jogadores e 1 técnico, todos diferentes (há {len(ids)}, {len(set(ids))} distintos).")
    faltando = [i for i in ids if i not in dados.jogadores]
    if faltando:
        raise ErroEscalacao(f"IDs não encontrados no mercado: {faltando}")
    if capitao not in ids or P.eh_tecnico(capitao):
        raise ErroEscalacao("Escolha um capitão entre os 11 jogadores escalados (o técnico não pode ser capitão).")

    pedidos = P.FORMACOES[formacao]
    contagem = {pos: sum(1 for i in ids if dados.jogadores[i].posicao == pos) for pos in pedidos}
    if contagem != pedidos:
        fmt = lambda c: ", ".join(f"{n} {P.POSICOES[p].lower()}{'s' if n > 1 else ''}" for p, n in c.items() if n)
        raise ErroEscalacao(f"A formação {formacao} pede {fmt(pedidos)}; a escalação tem {fmt(contagem)}.")

    # banco: um reserva por posição, de graça, custando no máximo o titular mais barato da posição
    precos = dados.precos[r.numero]
    reservas = {pos: int(pid) for pos, pid in (reservas or {}).items() if pid}
    for pos, pid in reservas.items():
        j = dados.jogadores.get(pid)
        if pos not in P.POSICOES or pos == "T" or not j:
            raise ErroEscalacao(f"Reserva inválido: {pos} {pid} (técnico não tem reserva).")
        if j.posicao != pos:
            raise ErroEscalacao(f"{j.nome} é {P.POSICOES.get(j.posicao, j.posicao)}, não pode ser reserva de {P.POSICOES[pos]}.")
        if pid in ids:
            raise ErroEscalacao(f"{j.nome} já está entre os titulares.")
        da_pos = [precos[i] for i in ids if dados.jogadores[i].posicao == pos]
        if not da_pos:
            raise ErroEscalacao(f"A formação {formacao} não tem {P.POSICOES[pos].lower()} titular, "
                                f"então não cabe reserva de {P.POSICOES[pos].lower()}.")
        teto = min(da_pos)
        if precos[pid] > teto:
            raise ErroEscalacao(f"O reserva {j.nome} custa C$ {precos[pid]:.2f}; o reserva precisa custar no máximo "
                                f"o titular mais barato da posição (C$ {teto:.2f}).")
    luxo = int(luxo) if luxo else None
    if luxo and luxo not in reservas.values():
        raise ErroEscalacao("O reserva de luxo precisa ser um dos reservas.")
    clube = int(clube) if clube else None
    if clube and clube not in clubes(dados):
        raise ErroEscalacao(f"Clube {clube} não está na competição.")

    times = ler_times()
    nome = next((n for n in times if sem_acento(n) == sem_acento(nome_time)), nome_time)
    time = times.setdefault(nome, {"criado_em": datetime.now().isoformat(timespec="seconds"), "escalacoes": {}})
    if clube:
        time["clube"] = clube
    caixa = patrimonio(dados, time, r.numero)
    custo = round(sum(dados.precos[r.numero][i] for i in ids), 2)
    if custo > caixa:
        raise ErroEscalacao(f"Escalação custa C$ {custo:.2f}, mas o patrimônio de {nome} é C$ {caixa:.2f}.")

    avisos = []
    prox = proximos_jogos(dados, r)
    for i in list(ids) + list(reservas.values()):
        j = dados.jogadores[i]
        if j.time_id not in prox:
            avisos.append(f"{j.nome} ({j.time}) não joga na rodada {r.numero}.")
        if j.lesionado:
            avisos.append(f"{j.nome} está lesionado.")

    time["escalacoes"][str(r.numero)] = {
        "formacao": formacao, "jogadores": ids, "capitao": capitao,
        "reservas": reservas, "luxo": luxo,
        "salva_em": datetime.now().isoformat(timespec="seconds"),
    }
    salvar_times(times)
    return {"time": nome, "rodada": r.numero, "fecha_em": fmt_data(r.inicio),
            "custo": custo, "patrimonio": caixa, "saldo": round(caixa - custo, 2), "avisos": avisos}


def cmd_escalar(dados, args):
    try:
        reservas = {}
        for pid in args.reservas or []:
            j = dados.jogadores.get(pid)
            if not j:
                raise ErroEscalacao(f"Reserva {pid} não encontrado.")
            if j.posicao in reservas:
                raise ErroEscalacao(f"Só um reserva por posição ({P.POSICOES[j.posicao]} repetido).")
            reservas[j.posicao] = pid
        res = salvar_escalacao(dados, args.time, args.formacao, args.capitao, args.jogadores, reservas, args.luxo,
                               args.clube)
    except ErroEscalacao as e:
        sys.exit(str(e))
    for a in res["avisos"]:
        print(f"Aviso: {a}")
    print(f"Escalação de {res['time']} salva para a rodada {res['rodada']} (fecha em {res['fecha_em']}).")
    print(f"Custo C$ {res['custo']:.2f} de C$ {res['patrimonio']:.2f}; sobram C$ {res['saldo']:.2f}.")


def cmd_time(dados, args):
    times = ler_times()
    nome, time = pegar_time(times, args.time)
    r = dados.rodada(args.rodada) if args.rodada else dados.rodada_atual()
    if not r:
        sys.exit("Rodada não encontrada.")
    esc = escalacao_na_rodada(time, r.numero)
    if not esc:
        sys.exit(f"{nome} não tem escalação valendo na rodada {r.numero}.")
    linhas_pts, total = pontos_time(dados, esc, r.numero)
    prox = proximos_jogos(dados, r)
    ordem_pos = "GLZMAT"
    linhas = []
    for l in sorted(linhas_pts, key=lambda l: (l["papel"] == "reserva", ordem_pos.index(l["pos"] or "A"))):
        j = dados.jogadores[l["pid"]]
        nome_j = corta(j.nome, 24) + (" (C)" if l["pid"] == esc["capitao"] else "") + (" (luxo)" if l["pid"] == esc.get("luxo") else "")
        if l["papel"] == "reserva":
            nome_j = "[R] " + nome_j
        troca = ("saiu" if "substituido_por" in l else "entrou" if "entrou_no_lugar_de" in l else "")
        linhas.append([l["pos"], nome_j, corta(j.time, 18), corta(prox.get(j.time_id, "sem jogo"), 24),
                       f"{dados.precos[r.numero].get(l['pid'], 0):.2f}",
                       f"{l['bruto']:.2f}" if l["bruto"] is not None else "-", troca])
    print(f"{nome} - rodada {r.numero} ({r.fase}, {r.status}) - {esc['formacao']}\n")
    tabela(["Pos", "Jogador", "Time", "Jogo", "Preço", "Pts", "Banco"], linhas, alinhar_direita=(4, 5))
    rotulo = "parcial" if r.status != "encerrada" else "final"
    print(f"\nPontuação {rotulo}: {total:.2f}")
    print(f"Patrimônio no início da rodada: C$ {patrimonio(dados, time, r.numero):.2f}")


def calcular_ranking(dados, alvo):
    """Lista de dicts (time, total, na_rodada, patrimonio) até a rodada alvo, do primeiro ao último."""
    linhas = []
    for nome, time in ler_times().items():
        total, na_rodada = 0.0, 0.0
        for r in dados.rodadas:
            if r.numero > alvo.numero or r.status in ("futura", "aberta"):
                continue
            esc = escalacao_na_rodada(time, r.numero)
            if esc:
                _, pts = pontos_time(dados, esc, r.numero)
                total += pts
                if r.numero == alvo.numero:
                    na_rodada = pts
        prox = next((r.numero for r in dados.rodadas if r.numero > alvo.numero), alvo.numero + 1)
        linhas.append({"time": nome, "clube": time.get("clube"), "total": round(total, 2), "na_rodada": round(na_rodada, 2),
                       "patrimonio": patrimonio(dados, time, prox)})
    linhas.sort(key=lambda l: l["total"], reverse=True)
    return linhas


def cmd_ranking(dados, args):
    if not ler_times():
        sys.exit("Nenhum time ainda. Crie um com: python cartola.py escalar --time NOME ...")
    alvo = dados.rodada(args.rodada) if args.rodada else dados.rodada_atual()
    linhas = [[l["time"], l["total"], l["na_rodada"], l["patrimonio"]] for l in calcular_ranking(dados, alvo)]
    print(f"Ranking até a rodada {alvo.numero} ({alvo.status})\n")
    tabela(["#", "Time", "Total", f"Rod {alvo.numero}", "Patrimônio"],
           [[i, n, f"{t:.2f}", f"{p:.2f}", f"{c:.2f}"] for i, (n, t, p, c) in enumerate(linhas, 1)],
           alinhar_direita=(0, 2, 3, 4))


def cmd_regras(dados, args):
    print("Scouts\n")
    tabela(["Sigla", "Descrição", "Pontos"], [[k, d, f"{v:+.1f}"] for k, (d, v) in P.SCOUTS.items()],
           alinhar_direita=(2,))
    print("\nSG: goleiro, zagueiro ou lateral que entrou em campo, com o time sem sofrer gol.")
    print("GS: gols sofridos com o goleiro em campo.")
    print("Formações: com 3 atrás são 3 zagueiros; com 4, 2 zagueiros e 2 laterais; com 5, 3 zagueiros e 2 laterais.")
    print("Banco: um reserva por posição, de graça, custando no máximo o titular mais barato da posição.")
    print("Reserva de luxo: se todos os titulares da posição jogarem, entra no lugar do que fez menos pontos "
          "(sem o x1,5 do capitão) se fizer mais. Reserva que entra no lugar do capitão herda o capitão.")
    print(f"Técnico: soma dos pontos dos jogadores do time ÷ {P.DIVISOR_TECNICO}, +{P.BONUS_VITORIA_TECNICO:g} se vencer. "
          "Não pode ser capitão nem tem reserva. Id do técnico = -id dele no SofaScore; "
          "preço e histórico são da pessoa e vão junto se ele trocar de clube.")
    print(f"Capitão: pontos x{P.MULT_CAPITAO}.")
    print(f"Formações: {', '.join(P.FORMACOES)}")
    print(f"\nPatrimônio inicial: C$ {P.PATRIMONIO_INICIAL:.0f}. Preço inicial pelo valor de mercado "
          f"(antes do fator x{P.FATOR_PRECO_INICIAL}: €1M = C${P.preco_por_valor(1e6):g}, €10M = C${P.preco_por_valor(1e7):g}, "
          f"€100M = C${P.preco_por_valor(1e8):g}), misturado com a média na temporada anterior.")
    print("Depois de cada rodada: bruto = a x pontos + b x pontos do jogo anterior + c x preço")
    print("  + d x preço inicial + e x variação anterior; variação = bruto - K x preço, com K escolhido para a soma")
    print("  das variações de quem jogou dar zero na rodada (como no Cartola: o que uns ganham, outros perdem).")
    print("Os pesos dependem de quantos jogos o atleta já fez: no começo o preço varia mais e depois estabiliza.")
    for n in (1, 2, 3, 5, 8, 12, 20):
        a, b, c, d, e = P.pesos_valorizacao(n)
        print(f"  {n:2d} jogos antes: a={a:+.3f} b={b:+.3f} c={c:+.3f} d={d:+.3f} e={e:+.3f}")
    print("Na estreia os pesos dependem da rodada (quem estreia mais tarde perde menos pelo preço):")
    for r in (1, 3, 6, 10):
        a, _, c, _, _ = P.pesos_valorizacao(0, r)
        print(f"  estreia na rodada {r:2d}: a={a:+.3f} c={c:+.3f}")
    print("Quem não joga não muda de preço.")
    print("O mercado fecha no primeiro jogo da rodada. Sem escalação nova, vale a da rodada anterior.")


# ---------------------------------------------------------------- main

def main():
    global ARQ_TIMES
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    # --liga primeiro: ela muda os padrões das outras opções (pasta de dados e arquivo dos times)
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--liga", choices=list(P.LIGAS), default=P.LIGA["chave"])
    P.usar_liga(pre.parse_known_args()[0].liga)
    ARQ_TIMES = P.RAIZ / P.LIGA["times"]

    ap = argparse.ArgumentParser(description=f"Fantasy da {P.LIGA['nome']} no estilo Cartola.")
    ap.add_argument("--liga", choices=list(P.LIGAS), default=P.LIGA["chave"],
                    help="modo: " + ", ".join(f"{k} ({v['nome']})" for k, v in P.LIGAS.items()))
    ap.add_argument("--dados", default=str(P.PASTA_DADOS), help="pasta com os CSVs do coletor")
    ap.add_argument("--forcar-mercado", action="store_true",
                    help="abre o mercado da próxima rodada mesmo com uma rodada em andamento (para testar)")
    ap.add_argument("--agora", help='simula outra data, ex.: "2026-10-01 12:00" (para testar com jogos passados; '
                                    'só enxerga jogos e estatísticas até essa data)')
    ap.add_argument("--times", default=str(ARQ_TIMES), help=f"arquivo onde ficam os times (padrão: {P.LIGA['times']})")
    sub = ap.add_subparsers(dest="comando", required=True)

    sub.add_parser("rodadas", help="lista as rodadas e o status do mercado")

    s = sub.add_parser("mercado", help="lista jogadores com preço e média")
    s.add_argument("--pos", choices=list("GLZMATglzmat"))
    s.add_argument("--clube")
    s.add_argument("--nome")
    s.add_argument("--ordem", choices=["media", "preco", "pontos", "custo"], default="media")
    s.add_argument("--max-preco", type=float)
    s.add_argument("-n", type=int, default=30)

    s = sub.add_parser("jogador", help="histórico de um jogador")
    s.add_argument("jogador", help="ID ou parte do nome")

    s = sub.add_parser("pontos", help="melhores pontuações de uma rodada")
    s.add_argument("--rodada", type=int)
    s.add_argument("--pos", choices=list("GLZMATglzmat"))
    s.add_argument("-n", type=int, default=20)

    s = sub.add_parser("escalar", help="salva a escalação para a rodada aberta")
    s.add_argument("--time", required=True)
    s.add_argument("--formacao", required=True)
    s.add_argument("--capitao", type=int, required=True)
    s.add_argument("--reservas", nargs="*", type=int, help="até 5 IDs, um por posição (G, L, Z, M, A)")
    s.add_argument("--luxo", type=int, help="ID do reserva de luxo (um dos reservas)")
    s.add_argument("--clube", type=int, help="time_id do clube do coração (escudo do time no ranking)")
    s.add_argument("jogadores", nargs="+", type=int, help="os 11 IDs dos jogadores + o do técnico (negativo)")

    s = sub.add_parser("time", help="mostra a escalação e a pontuação de um time")
    s.add_argument("--time", required=True)
    s.add_argument("--rodada", type=int)

    s = sub.add_parser("ranking", help="classificação dos times")
    s.add_argument("--rodada", type=int)

    sub.add_parser("regras", help="mostra a tabela de scouts e as regras de preço")

    args = ap.parse_args()
    ARQ_TIMES = Path(args.times)
    agora = datetime.strptime(args.agora, "%Y-%m-%d %H:%M") if args.agora else None
    dados = P.carregar(args.dados, agora, args.forcar_mercado)
    globals()[f"cmd_{args.comando}"](dados, args)


if __name__ == "__main__":
    main()
