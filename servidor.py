#!/usr/bin/env python3
"""
Servidor local do fantasy: interface web em http://localhost:8000

Uso:
  python servidor.py
  python servidor.py --porta 8080
  python servidor.py --agora "2026-11-20 12:00" --times teste.json   # testar com jogos passados

Por padrão só escuta em 127.0.0.1. Para os amigos jogarem pela VPN (Tailscale, Radmin...), suba com
--host IP_DA_VPN. Cada pessoa cria uma conta (usuário, senha e um time); só o dono salva a escalação do
time, e a dos outros só aparece depois que o mercado da rodada fecha. Contas em usuarios.json.

Os dados ficam em cache e são recalculados quando um CSV muda: depois de rodar o coletor, basta atualizar a página.
"""
import argparse
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from http.cookies import SimpleCookie
import webbrowser
from collections import defaultdict
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import mean
from urllib.parse import parse_qs, urlparse

import cartola as C
import pontuacao as P

try:   # o coletor (que baixa as imagens que faltam) é opcional: sem ele, só serve as imagens que já estão no disco
    import champions_sofascore as coletor
except ImportError:
    coletor = None

PAGINA = Path(__file__).resolve().parent / "web" / "index.html"
# fonte dos dados, mostrada no rodapé: variável FANTASY_FONTE_DADOS ("Nome" ou "Nome|https://site") ou o arquivo
# fonte_dados.txt ao lado deste (1ª linha o nome, 2ª o endereço). Sem nenhum dos dois, fica o texto genérico da página.
ARQUIVO_FONTE = PAGINA.parent.parent / "fonte_dados.txt"


def pagina_inicial():
    """index.html com a fonte de dados configurada no rodapé."""
    html = PAGINA.read_text(encoding="utf-8").replace("__LIGA__", escape(P.LIGAS[P.LIGA_PADRAO]["nome"]))
    html = html.replace("__LIGAS__", json.dumps({k: v["nome"] for k, v in P.LIGAS.items()}, ensure_ascii=False))
    if os.environ.get("FANTASY_FONTE_DADOS"):
        partes = os.environ["FANTASY_FONTE_DADOS"].split("|")
    elif ARQUIVO_FONTE.exists():
        partes = ARQUIVO_FONTE.read_text(encoding="utf-8-sig").splitlines()
    else:
        partes = []
    partes = [x.strip() for x in partes if x.strip()]
    nome = "coletor"   # sem configuração: "(fonte: coletor)" nos avisos
    if partes:
        nome = escape(re.sub(r"[\\\x00-\x1f]", "", partes[0]))   # sem barra invertida nem controle (vai numa string JS)
        url = partes[1] if len(partes) > 1 and partes[1].startswith(("https://", "http://")) else ""
        fonte = f'<a href="{escape(url)}" target="_blank" rel="noopener">{nome}</a>' if url else nome
        html = re.sub(r"<!--FONTE_DADOS-->.*?<!--/FONTE_DADOS-->", lambda m: fonte, html, flags=re.S)
    return html.replace("__FONTE_DADOS__", nome).encode("utf-8")


TRAVA = threading.Lock()          # uma escrita de cada vez no arquivo de times
TRAVA_IMAGEM = threading.Lock()   # um download de foto por vez (a fonte de imagens bloqueia rajadas)
_cliente_imagens = None
CONFIG = {"dados": P.RAIZ / P.LIGAS[P.LIGA_PADRAO]["dados"], "times": None, "agora": None, "forcar_mercado": False,
          "usuarios": Path(__file__).resolve().parent / "usuarios.json",
          "tailscale": False}   # True: uma conta por pessoa do Tailscale (ligado quando escuta fora do 127.0.0.1)


def pasta_dados(liga):
    """Pasta dos CSVs da liga (a da liga padrão pode vir de --dados, para testes)."""
    return Path(CONFIG["dados"]) if liga == P.LIGA_PADRAO else P.RAIZ / P.LIGAS[liga]["dados"]


def arquivo_times(liga):
    """Times da liga. Com --times (testes), as outras ligas usam o mesmo nome com _<liga> no fim."""
    if CONFIG["times"] is None:
        return P.RAIZ / P.LIGAS[liga]["times"]
    base = Path(CONFIG["times"])
    return base if liga == P.LIGA_PADRAO else base.with_name(f"{base.stem}_{liga}{base.suffix}")


def liga_do_pedido(q):
    liga = q.get("liga") or P.LIGA_PADRAO
    if liga not in P.LIGAS:
        raise ValueError("Liga desconhecida.")
    C._pedido.arquivo_times = arquivo_times(liga)   # ler_times/salvar_times deste pedido usam o arquivo da liga
    return liga


def garantir_time(u, liga):
    """A mesma conta joga em todas as ligas: na primeira vez numa liga, cria o time (mesmo nome) no arquivo dela."""
    times = C.ler_times()
    if any(C.sem_acento(n) == C.sem_acento(u["time"]) for n in times):
        return
    with TRAVA:
        times = C.ler_times()
        if not any(C.sem_acento(n) == C.sem_acento(u["time"]) for n in times):
            times[u["time"]] = {"criado_em": datetime.now().isoformat(timespec="seconds"), "escalacoes": {},
                                "usuario": u["usuario"]}
            C.salvar_times(times)


# Cache dos dados calculados (pontos, preços de todas as rodadas...): recalcular leva ~0,7 s por pedido.
# Refaz quando algum .csv/.json das pastas de dados muda (coleta nova, valores congelados) ou quando chega a
# hora de algum jogo começar (é o que fecha o mercado e muda o status da rodada). Os times e as contas não
# entram aqui: são lidos a cada pedido. As rotas só leem os dados, então o mesmo objeto serve a todos.
TRAVA_CARGA = threading.Lock()
_cache = {}   # liga -> {"chave", "dados", "valido_ate"}


def _assinatura_dados(liga):
    arqs = []
    for pasta in (pasta_dados(liga), P.RAIZ / P.LIGAS[liga]["anterior"]):
        if pasta.is_dir():
            for a in pasta.iterdir():
                if a.suffix in (".csv", ".json") and a.is_file():
                    st = a.stat()
                    arqs.append((a.name, str(pasta), st.st_mtime_ns, st.st_size))
    return tuple(sorted(arqs))


def _proximo_inicio(dados, agora):
    """Hora do próximo jogo a começar (None se não há mais nenhum)."""
    datas = [P.data(j["data"]) for r in dados.rodadas for j in (*r.jogos, *r.fora) if j.get("data")]
    futuras = [d for d in datas if d > agora]
    return min(futuras) if futuras else None


def carregar(liga=None):
    liga = liga or P.LIGA_PADRAO
    agora = CONFIG["agora"] or datetime.now()
    chave = _assinatura_dados(liga)
    with TRAVA_CARGA:
        c = _cache.setdefault(liga, {"chave": None, "dados": None, "valido_ate": None})
        if c["dados"] is not None and c["chave"] == chave and (c["valido_ate"] is None or agora < c["valido_ate"]):
            return c["dados"]
        dados = P.carregar(pasta_dados(liga), CONFIG["agora"], CONFIG["forcar_mercado"], liga=liga)
        # a chave é a de antes da carga: se a própria carga gravou algo (valores congelados), recarrega uma vez
        c.update(chave=chave, dados=dados, valido_ate=_proximo_inicio(dados, agora))
        return dados


def manter_cache_quente(intervalo=10):
    """Em segundo plano, a cada `intervalo` segundos, recalcula a liga cujos dados mudaram (coleta nova) ou que
    passou da hora de um jogo começar. Assim o recálculo (~1 s) não cai no pedido de ninguém."""
    avisado = set()
    while True:
        for liga in P.LIGAS:
            try:
                carregar(liga)
            except (Exception, SystemExit) as e:   # liga sem dados ainda, CSV no meio de uma troca...
                if liga not in avisado:
                    print(f"cache da {P.LIGAS[liga]['nome']}: {e}", flush=True)
                    avisado.add(liga)
        time.sleep(intervalo)


def baixar_imagem(metodo, *args):
    """Baixa uma imagem pelo cliente do coletor (uma por vez, com a pausa dele). None se não houver coletor."""
    global _cliente_imagens
    if coletor is None:
        return None
    with TRAVA_IMAGEM:
        if _cliente_imagens is None:
            _cliente_imagens = coletor.Cliente(Path(CONFIG["dados"]) / "cache", pausa=2.0)
        return getattr(_cliente_imagens, metodo)(*args)


def pasta_imagens():
    """Fotos, escudos e bandeiras ficam numa pasta só (os ids do SofaScore são os mesmos em todas as ligas)."""
    return Path(CONFIG["dados"]) / "imagens"


def linhas_de_todas_as_ligas(nome):
    return [l for liga in P.LIGAS for l in P.ler_csv(pasta_dados(liga) / nome)]


def foto_tecnico(mid):
    """Foto do técnico (id do SofaScore = -player_id no fantasy), baixada e guardada como a dos jogadores."""
    pasta = pasta_imagens()
    arq = pasta / "manager" / f"{int(mid)}.png"
    if arq.exists():
        return arq
    # só baixa técnico conhecido (atual de um clube ou que comandou algum jogo), não qualquer id pedido
    conhecidos = {l.get("tecnico_id") for nome in ("tecnicos.csv", "tecnicos_jogos.csv")
                  for l in linhas_de_todas_as_ligas(nome)}
    if str(int(mid)) not in conhecidos:
        return None
    return baixar_imagem("imagem", "manager", int(mid), pasta)


def escudo_clube(time_id):
    """Escudo do clube em dados_champions/imagens/team/, baixado do SofaScore só na primeira vez."""
    pasta = pasta_imagens()
    arq = pasta / "team" / f"{int(time_id)}.png"
    if arq.exists():
        return arq
    return baixar_imagem("imagem", "team", int(time_id), pasta)


def bandeira_pais(codigo):
    """Bandeira do país (alpha2 do SofaScore) em dados_champions/imagens/flag/, baixada só na primeira vez.
    Só países que aparecem no elencos.csv ou no tecnicos.csv, não qualquer código pedido."""
    pasta = pasta_imagens()
    arq = pasta / "flag" / f"{codigo}.png"
    if arq.exists():
        return arq
    if codigo not in {l.get("pais") for nome in ("elencos.csv", "tecnicos.csv")
                      for l in linhas_de_todas_as_ligas(nome)}:
        return None
    return baixar_imagem("bandeira", codigo, pasta)


def foto_jogador(pid):
    """Foto do jogador em dados_champions/imagens/player/. Baixa do SofaScore só na primeira vez,
    pelo cliente do coletor (mesma pausa, sem paralelismo), e depois serve do disco."""
    pasta = pasta_imagens()
    arq = pasta / "player" / f"{pid}.png"
    if arq.exists():
        return arq
    return baixar_imagem("imagem", "player", pid, pasta)


# ---------------------------------------------------------------- contas (usuário, senha, sessão)
# usuarios.json: {chave (usuário sem acento, minúsculo): {"usuario", "sal", "hash", "time", "criado_em",
# "sessoes": [sha256 dos tokens]}}. Senha com PBKDF2; o token da sessão fica num cookie HttpOnly.
ITERACOES_SENHA = 200_000
MAX_SESSOES = 5


def ler_usuarios():
    arq = Path(CONFIG["usuarios"])
    return json.loads(arq.read_text(encoding="utf-8")) if arq.exists() else {}


def salvar_usuarios(us):
    C.gravar_json(CONFIG["usuarios"], us)


def copia_de_seguranca(motivo):
    """Cópia dos dois JSON (contas e times) antes de mudanças que mexem nos dois; guarda as 30 últimas."""
    pasta = Path(CONFIG["usuarios"]).resolve().parent / "backups"
    pasta.mkdir(exist_ok=True)
    marca = datetime.now().strftime("%Y%m%d-%H%M%S")
    for arq in (*(arquivo_times(liga) for liga in P.LIGAS), Path(CONFIG["usuarios"])):
        if arq.exists():
            shutil.copy2(arq, pasta / f"{marca}_{motivo}_{arq.name}")
    for velho in sorted(pasta.glob("*.json"))[:-60]:
        velho.unlink()


def ler_times_da_liga(liga):
    arq = arquivo_times(liga)
    return json.loads(arq.read_text(encoding="utf-8")) if arq.exists() else {}


def nome_em_uso(nome, exceto=None):
    """O nome já é de outro time em alguma liga? (sem acento e maiúscula)"""
    return any(C.sem_acento(n) == C.sem_acento(nome) and C.sem_acento(n) != C.sem_acento(exceto or "")
               for liga in P.LIGAS for n in ler_times_da_liga(liga))


def renomear_time(u, novo):
    """Troca o nome do time do usuário (a chave) nos times de todas as ligas e em usuarios.json. Chamar com TRAVA."""
    novo = " ".join((novo or "").split())
    if not 2 <= len(novo) <= 30:
        raise ValueError("O nome do time precisa ter de 2 a 30 caracteres.")
    us = ler_usuarios()
    if novo == u["time"]:
        return novo
    if nome_em_uso(novo, exceto=u["time"]):
        raise ValueError("Já existe um time com esse nome.")
    copia_de_seguranca("renomear")
    for liga in P.LIGAS:
        times = ler_times_da_liga(liga)
        antigo = next((n for n in times if C.sem_acento(n) == C.sem_acento(u["time"])), None)
        if antigo:   # mesma ordem de antes, só a chave muda (o ranking desempata pela ordem de criação)
            P.gravar_json(arquivo_times(liga), {(novo if n == antigo else n): t for n, t in times.items()})
    chave = chave_usuario(u["usuario"])
    us[chave]["time"] = novo
    salvar_usuarios(us)
    return novo


def chave_usuario(nome):
    return C.sem_acento((nome or "").strip()).lower()


def hash_senha(senha, sal):
    return hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), bytes.fromhex(sal), ITERACOES_SENHA).hex()


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def nova_sessao(u):
    token = secrets.token_urlsafe(32)
    u["sessoes"] = (u.get("sessoes", []) + [hash_token(token)])[-MAX_SESSOES:]
    return token


def usuario_da_sessao(token):
    if not token:
        return None
    h = hash_token(token)
    return next((u for u in ler_usuarios().values() if h in u.get("sessoes", [])), None)


# ---------------------------------------------------------------- quem está conectando (Tailscale)
# "tailscale whois IP" diz de qual conta do Tailscale é o aparelho que fez a requisição. Cada amigo entra
# no Tailscale com a conta Google/Microsoft dele, então isso amarra uma conta do jogo a uma pessoa,
# valendo para todos os aparelhos dela (PC, celular...).
TAILSCALE_EXE = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
_whois = {}   # ip -> (momento, login)


def dono_tailscale(ip):
    """Login do Tailscale (ex.: fulano@gmail.com) dono do aparelho com esse IP, ou None. Cache de 10 min.
    "login:fulano@..." = já identificado pelo HTTPS do Tailscale (ver Handler._origem)."""
    if ip.startswith("login:"):
        return ip.removeprefix("login:") or None
    agora = time.time()
    if ip in _whois and agora - _whois[ip][0] < 600:
        return _whois[ip][1]
    login = None
    try:
        r = subprocess.run([TAILSCALE_EXE, "whois", "--json", ip], capture_output=True, text=True, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode == 0:
            login = (json.loads(r.stdout).get("UserProfile") or {}).get("LoginName") or None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    login = login.lower() if login else None
    _whois[ip] = (agora, login)
    return login


def conta_do_dono(us, login):
    return next((u for u in us.values() if login and u.get("tailscale") == login), None)


def cadastrar(corpo, ip=None):
    usuario = (corpo.get("usuario") or "").strip()
    senha = corpo.get("senha") or ""
    nome_time = (corpo.get("time") or "").strip()
    if not re.fullmatch(r"[\w.-]{3,20}", usuario):
        raise ValueError("Usuário: de 3 a 20 letras, números, ponto, traço ou sublinhado.")
    if len(senha) < 6:
        raise ValueError("A senha precisa ter pelo menos 6 caracteres.")
    if not 2 <= len(nome_time) <= 30:
        raise ValueError("Dê um nome ao time (de 2 a 30 caracteres).")
    clube = int(corpo["clube"]) if corpo.get("clube") else None
    login = dono_tailscale(ip) if CONFIG["tailscale"] and ip else None
    if CONFIG["tailscale"] and not login:
        raise ValueError("Não consegui identificar seu aparelho no Tailscale. Entre pelo endereço 100.x com o Tailscale ligado.")
    with TRAVA:
        us, times = ler_usuarios(), C.ler_times()
        ja = conta_do_dono(us, login)
        if ja:
            raise ValueError(f"Você já tem uma conta: {ja['usuario']}. É uma por pessoa; use a aba Entrar.")
        if chave_usuario(usuario) in us:
            raise ValueError("Esse usuário já existe.")
        if nome_em_uso(nome_time):
            raise ValueError("Já existe um time com esse nome.")
        sal = secrets.token_hex(16)
        u = {"usuario": usuario, "sal": sal, "hash": hash_senha(senha, sal), "time": nome_time,
             "criado_em": datetime.now().isoformat(timespec="seconds")}
        if login:
            u["tailscale"] = login
        token = nova_sessao(u)
        times[nome_time] = {"criado_em": u["criado_em"], "escalacoes": {}, "usuario": usuario}
        if clube:
            times[nome_time]["clube"] = clube
        C.salvar_times(times)
        us[chave_usuario(usuario)] = u
        salvar_usuarios(us)
    return u, token


def entrar(corpo, ip=None):
    login = dono_tailscale(ip) if CONFIG["tailscale"] and ip else None
    with TRAVA:
        us = ler_usuarios()
        u = us.get(chave_usuario(corpo.get("usuario")))
        if not u or not hmac.compare_digest(u["hash"], hash_senha(corpo.get("senha") or "", u["sal"])):
            time.sleep(1)   # atrasa tentativas de adivinhar senha
            raise ValueError("Usuário ou senha errados.")
        # conta criada antes da trava do Tailscale: fica com o dono do primeiro aparelho que entrar nela
        if login and not u.get("tailscale") and not conta_do_dono(us, login):
            u["tailscale"] = login
        token = nova_sessao(u)
        salvar_usuarios(us)
    return u, token


def sair(token):
    with TRAVA:
        us = ler_usuarios()
        for u in us.values():
            if hash_token(token or "") in u.get("sessoes", []):
                u["sessoes"].remove(hash_token(token))
        salvar_usuarios(us)


def pode_ver_escalacao(usuario, nome_time, rodada):
    """Escalação é segredo até o mercado da rodada fechar; o dono sempre vê a sua."""
    if rodada.status not in ("aberta", "futura"):
        return True
    return bool(usuario) and C.sem_acento(usuario["time"]) == C.sem_acento(nome_time)


def iso(d):
    return d.isoformat(timespec="minutes") if d else None


def por_jogador(dados):
    idx = defaultdict(list)
    for a in dados.atuacoes:
        idx[a.player_id].append(a)
    return idx


def mpv(dados, pid):
    """Mínimo para valorizar: pontos que o jogador precisa fazer no próximo jogo para não perder preço."""
    r = dados.rodada_aberta() or dados.rodada_atual()
    return P.minimo_para_valorizar(dados.preco_atual(pid), dados.ultimo_jogo.get(pid, 0.0),
                                   dados.jogos_disputados.get(pid, 0), dados.ordem_rodada.get(r.numero, 1) if r else 1,
                                   dados.preco_antes_estreia.get(pid), dados.ultima_variacao.get(pid, 0.0))


def variacao_estimada(dados, pid, pontos):
    """Quanto o preço mudaria se o jogo terminasse com estes pontos (mesma conta do MPV, com K = 0)."""
    r = dados.rodada_aberta() or dados.rodada_atual()
    preco = dados.preco_atual(pid)
    bruto = P.variacao_bruta(preco, pontos, dados.ultimo_jogo.get(pid, 0.0), dados.jogos_disputados.get(pid, 0),
                             dados.ordem_rodada.get(r.numero, 1) if r else 1, dados.preco_antes_estreia.get(pid),
                             dados.ultima_variacao.get(pid, 0.0))
    return P.variacao_preco(preco, bruto)


def info_jogador(dados, j):
    return {"id": j.player_id, "nome": j.nome, "pos": j.posicao, "time_id": j.time_id, "time": j.time,
            "lesionado": j.lesionado}


# ---------------------------------------------------------------- rotas GET

def parcial_do_jogo(dados, j):
    """Placar do momento de um jogo em andamento (parcial), para as abas Rodadas e Visão geral."""
    p = dados.ao_vivo.get(j["event_id"])
    if not p:
        return {}
    return {"parcial": {"gols_mandante": p.get("gols_mandante", ""), "gols_visitante": p.get("gols_visitante", ""),
                        "status": p.get("status", ""), "atualizado_em": (p.get("atualizado_em") or "").replace(" ", "T")}}


def api_estado(dados, q):
    aberta, atual = dados.rodada_aberta(), dados.rodada_atual()
    return {
        # com segundos: o cronômetro da visão geral conta a partir desta hora
        "agora": (CONFIG["agora"] or datetime.now()).isoformat(timespec="seconds"),
        "simulado": CONFIG["agora"] is not None,
        "rodadas": [{
            "numero": r.numero, "fase": r.fase, "inicio": iso(r.inicio), "fim": iso(r.fim), "status": r.status,
            "jogos": [{**{k: j[k] for k in ("event_id", "data", "status", "mandante", "mandante_id", "visitante", "visitante_id",
                                            "gols_mandante", "gols_visitante")}, **parcial_do_jogo(dados, j)}
                      for j in r.jogos],
            "fora": [{k: j[k] for k in ("event_id", "data", "status", "mandante", "mandante_id", "visitante", "visitante_id",
                                        "gols_mandante", "gols_visitante")}
                     for j in r.fora],
        } for r in dados.rodadas],
        "aberta": aberta.numero if aberta else None,
        "atual": atual.numero if atual else None,
        "parcial_em": ao_vivo_atualizado(dados),
        "times": sorted(C.ler_times()),
        "clubes": sorted(({"id": i, "nome": n} for i, n in C.clubes(dados).items()), key=lambda c: c["nome"]),
        "formacoes": P.FORMACOES,
        "posicoes": P.POSICOES,
        "scouts": {k: {"descricao": d, "pontos": v} for k, (d, v) in P.SCOUTS.items()},
        "patrimonio_inicial": P.PATRIMONIO_INICIAL,
        "mult_capitao": P.MULT_CAPITAO,
    }


def api_mercado(dados, q):
    r = dados.rodada_aberta() or dados.rodada_atual()
    prox = C.proximos_jogos(dados, r)
    ultima = dados.ultima_encerrada()
    var = dados.variacoes.get(ultima.numero, {}) if ultima else {}
    # "Últ." = pontos na última rodada encerrada (None se não jogou nela), não no último jogo dele
    pts_ultima = dados.pontos_rodada.get(ultima.numero, {}) if ultima else {}
    idx = por_jogador(dados)
    escalacoes = C.escalacoes_da_rodada(dados, r) if r and r.status != "encerrada" else {}
    lista = []
    for j in dados.jogadores.values():
        atu = sorted(idx.get(j.player_id, []), key=lambda a: a.rodada)
        pts = [a.pontos for a in atu]
        # "provável" só pela escalação (provável ou oficial) publicada pelo SofaScore; sem ela, ninguém é
        esc = escalacoes.get(j.player_id)
        provavel = bool(esc) and esc["situacao"] == "titular"
        lista.append({**info_jogador(dados, j),
                      "preco": dados.preco_atual(j.player_id), "var": var.get(j.player_id, 0),
                      "mpv": mpv(dados, j.player_id),
                      "media": round(mean(pts), 2) if pts else 0, "jogos": len(pts),
                      "total": round(sum(pts), 2), "ultima": pts_ultima.get(j.player_id),
                      "proximo": prox.get(j.time_id), "provavel": provavel, "escalacao": esc})
    return {"rodada": r.numero if r else None, "ultima_encerrada": ultima.numero if ultima else None,
            "jogadores": lista}


def api_time(dados, q):
    nome = (q.get("nome") or "").strip()
    times = C.ler_times()
    achado = next((n for n in times if C.sem_acento(n) == C.sem_acento(nome)), None)
    numero = int(q["rodada"]) if q.get("rodada") else None
    r = dados.rodada(numero) if numero else (dados.rodada_aberta() or dados.rodada_atual())
    if not r:
        raise ValueError("Rodada não encontrada.")
    base = {"nome": achado or nome, "existe": bool(achado), "rodada": r.numero, "status": r.status,
            "clube": times[achado].get("clube") if achado else None}
    if not achado:
        return {**base, "patrimonio": P.PATRIMONIO_INICIAL, "escalacao": None, "historico": []}

    time = times[achado]
    esc = C.escalacao_na_rodada(time, r.numero)
    resp = {**base, "patrimonio": C.patrimonio(dados, time, r.numero), "escalacao": None}
    if not pode_ver_escalacao(q.get("__usuario"), achado, r):
        esc = None
        resp["escondida"] = True
    if esc:
        linhas, total = C.pontos_time(dados, esc, r.numero)
        prox = C.proximos_jogos(dados, r)
        scouts = defaultdict(dict)
        resultado = {}
        for a in dados.atuacoes:
            if a.rodada == r.numero:
                for k, v in a.scouts.items():
                    scouts[a.player_id][k] = scouts[a.player_id].get(k, 0) + v
                if a.resultado:
                    resultado[a.player_id] = a.resultado
        def item(l):
            return {**info_jogador(dados, dados.jogadores[l["pid"]]),
                    "preco": dados.precos[r.numero].get(l["pid"], 0),
                    "pontos": l["pontos"], "bruto": l["bruto"], "situacao": l["situacao"], "capitao": l["capitao"],
                    "substituido_por": l.get("substituido_por"), "entrou_no_lugar_de": l.get("entrou_no_lugar_de"),
                    "scouts": P.formatar_scouts(scouts.get(l["pid"], {})) or resultado.get(l["pid"], ""),
                    "proximo": prox.get(dados.jogadores[l["pid"]].time_id)}
        resp["escalacao"] = {
            "formacao": esc["formacao"], "capitao": esc["capitao"], "luxo": esc.get("luxo"), "total": total,
            "salva_em": esc.get("salva_em"),
            "herdada": str(r.numero) not in time["escalacoes"],
            "jogadores": [item(l) for l in linhas if l["papel"] == "titular"],
            "banco": [item(l) for l in linhas if l["papel"] == "reserva"],
        }
    hist = []
    for rr in dados.rodadas:
        if rr.status in ("futura", "aberta"):
            continue
        e = C.escalacao_na_rodada(time, rr.numero)
        if e:
            hist.append({"rodada": rr.numero, "status": rr.status, "pontos": C.pontos_time(dados, e, rr.numero)[1]})
    resp["historico"] = hist
    return resp


def api_perfil(dados, q):
    """Aba "Meu perfil": patrimônio, última pontuação e total do time, as rodadas em que ele teve escalação
    e, para a rodada pedida, a comparação com a média dos times (pontos e patrimônio depois da rodada)."""
    times = C.ler_times()
    nome = next((n for n in times if C.sem_acento(n) == C.sem_acento(q.get("nome") or "")), None)
    if not nome:
        raise ValueError("Time não encontrado. Salve uma escalação na aba Escalação primeiro.")
    time = times[nome]
    jogadas = [r for r in dados.rodadas if r.status in ("encerrada", "em andamento")]

    def pontos(t, r):
        e = C.escalacao_na_rodada(t, r.numero)
        return C.pontos_time(dados, e, r.numero)[1] if e else None

    rodadas = [{"rodada": r.numero, "status": r.status, "pontos": pontos(time, r)} for r in jogadas]
    com_pts = [x for x in rodadas if x["pontos"] is not None]
    seguinte = (dados.rodada_aberta() or dados.rodada_atual())
    prox = seguinte.numero + (1 if seguinte.status != "aberta" else 0) if seguinte else 1
    resp = {"nome": nome, "clube": time.get("clube"), "criado_em": time.get("criado_em"),
            "patrimonio": C.patrimonio(dados, time, prox),
            "ultima": com_pts[-1]["pontos"] if com_pts else None,
            "total": round(sum(x["pontos"] for x in com_pts), 2), "rodadas": rodadas, "resumo": None}
    alvo = dados.rodada(int(q["rodada"])) if q.get("rodada") else (jogadas[-1] if jogadas else None)
    if alvo and C.escalacao_na_rodada(time, alvo.numero) and pode_ver_escalacao(q.get("__usuario"), nome, alvo):
        outros = [t for t in times.values() if C.escalacao_na_rodada(t, alvo.numero)]
        pts = [pontos(t, alvo) for t in outros]
        pat = [C.patrimonio(dados, t, alvo.numero + 1) for t in outros]
        resp["resumo"] = {"rodada": alvo.numero, "status": alvo.status, "pontos": pontos(time, alvo),
                          "media_pontos": round(mean(pts), 2), "patrimonio": C.patrimonio(dados, time, alvo.numero + 1),
                          "media_patrimonio": round(mean(pat), 2), "n_times": len(outros)}
    return resp


def api_ranking(dados, q):
    alvo = dados.rodada(int(q["rodada"])) if q.get("rodada") else dados.rodada_atual()
    if not alvo:
        raise ValueError("Rodada não encontrada.")
    return {"rodada": alvo.numero, "status": alvo.status, "linhas": C.calcular_ranking(dados, alvo)}


def ao_vivo_atualizado(dados):
    """Hora da parcial mais recente ("AAAA-MM-DDTHH:MM"), ou None se não há jogo com parcial."""
    horas = [p.get("atualizado_em") for p in dados.ao_vivo.values() if p.get("atualizado_em")]
    return max(horas).replace(" ", "T") if horas else None


def api_pontos(dados, q):
    numero = int(q["rodada"]) if q.get("rodada") else max([*dados.pontos_rodada, *dados.parciais], default=None)
    r = dados.rodada(numero) if numero else None
    if not r:
        return {"rodada": None, "linhas": []}
    # oficiais (jogos encerrados) + parciais (jogos em andamento, marcados)
    atu = [(a, False) for a in dados.atuacoes if a.rodada == r.numero]
    atu += [(a, True) for a in dados.atuacoes_parciais if a.rodada == r.numero]
    atu.sort(key=lambda x: x[0].pontos, reverse=True)
    return {"rodada": r.numero, "status": r.status, "fase": r.fase,
            "parcial_em": ao_vivo_atualizado(dados) if any(p for _, p in atu) else None, "linhas": [
        {**info_jogador(dados, dados.jogadores[a.player_id]), "adversario": a.adversario, "mando": a.mando,
         "minutos": a.minutos, "pontos": a.pontos, "scouts": P.descricao_atuacao(a), "parcial": parcial}
        for a, parcial in atu]}


def scouts_lista(scouts):
    """[{sigla, descricao, qtd, pontos}] na ordem da tabela de scouts (positivos primeiro, como no Cartola)."""
    return [{"sigla": k, "descricao": P.SCOUTS[k][0], "qtd": scouts[k], "pontos": round(scouts[k] * P.SCOUTS[k][1], 2)}
            for k in P.SCOUTS if scouts.get(k)]


def na_rodada(dados, j):
    """Com a rodada em andamento: o jogo do jogador nela, com pontos e scouts (oficiais ou parciais),
    ou a situação ("aguardando o jogo", "não entrou em campo", "sem jogo na rodada")."""
    r = dados.rodada_atual()
    if not r or r.status != "em andamento":
        return None
    jogo = next((x for x in r.jogos if j.time_id in (int(x["mandante_id"]), int(x["visitante_id"]))), None)
    base = {"rodada": r.numero, "jogo": C.proximos_jogos(dados, r).get(j.time_id)}
    a = next((a for a in dados.atuacoes if a.rodada == r.numero and a.player_id == j.player_id), None)
    parcial = False
    if not a:
        a = next((a for a in dados.atuacoes_parciais if a.rodada == r.numero and a.player_id == j.player_id), None)
        parcial = a is not None
    if a:
        return {**base, "pontos": a.pontos, "minutos": a.minutos, "parcial": parcial, "resultado": a.resultado,
                "variacao": variacao_estimada(dados, j.player_id, a.pontos), "mpv": mpv(dados, j.player_id),
                "parcial_em": ao_vivo_atualizado(dados) if parcial else None, "scouts": scouts_lista(a.scouts)}
    if not jogo:
        situacao = "sem jogo na rodada"
    elif jogo["status"] in ("agendado", "ao vivo"):
        situacao = "aguardando o jogo" if jogo["event_id"] not in dados.ao_vivo else "ainda não entrou em campo"
    else:
        situacao = "não entrou em campo"
    return {**base, "pontos": None, "situacao": situacao}


def api_jogador(dados, q):
    j = dados.jogadores.get(int(q.get("id") or 0))
    if not j:
        raise ValueError("Jogador não encontrado.")
    atu = {a.rodada: a for a in dados.atuacoes_jogador(j.player_id)}
    total_scouts = defaultdict(int)
    for a in atu.values():
        for k, v in a.scouts.items():
            total_scouts[k] += v
    # uma linha por rodada já disputada (ou em andamento), jogando ou não: é o que alimenta os gráficos
    historico = []
    for r in dados.rodadas:
        if r.status in ("futura", "aberta"):
            continue
        a = atu.get(r.numero)
        historico.append({"rodada": r.numero, "status": r.status,
                          "preco": dados.precos[r.numero].get(j.player_id, 0),
                          "var": dados.variacoes[r.numero].get(j.player_id, 0),
                          "pontos": a.pontos if a else None,
                          "adversario": a.adversario if a else None, "mando": a.mando if a else None,
                          "minutos": a.minutos if a else 0,
                          "scouts": P.descricao_atuacao(a) if a else ""})
    r_mercado = dados.rodada_aberta() or dados.rodada_atual()
    ultima = dados.ultima_encerrada()
    pts = [a.pontos for a in atu.values()]
    return {**info_jogador(dados, j), "valor_eur": j.valor_eur, "pais": j.pais, "pais_nome": j.pais_nome,
            "preco": dados.preco_atual(j.player_id), "mpv": mpv(dados, j.player_id),
            "var": dados.variacoes.get(ultima.numero, {}).get(j.player_id, 0) if ultima else 0,
            "media": C.media(dados, j.player_id), "jogos": len(pts),
            "minutos": sum(a.minutos for a in atu.values()),
            "maior": max(pts) if pts else None, "menor": min(pts) if pts else None,
            "proximo": C.proximos_jogos(dados, r_mercado).get(j.time_id),
            "scouts": [{"sigla": k, "descricao": P.SCOUTS[k][0], "qtd": total_scouts[k],
                        "pontos": round(total_scouts[k] * P.SCOUTS[k][1], 2)}
                       for k in P.SCOUTS if total_scouts.get(k)],
            "historico": historico, "na_rodada": na_rodada(dados, j)}


def api_jogo(dados, q):
    """Resumo de uma partida no estilo do Cartola: placar, soma dos pontos de cada time e a lista de quem jogou
    (com scouts). Jogo que ainda não aconteceu: a escalação provável/confirmada, se o SofaScore já publicou."""
    ev = str(q.get("id") or "")
    p = next((x for x in dados.partidas if x["event_id"] == ev), None)
    if not p:
        raise ValueError("Jogo não encontrado.")
    ordem = {pos: i for i, pos in enumerate("GLZMAT")}
    atu = [a for a in dados.atuacoes if str(a.event_id) == ev]
    # jogo em andamento (ou acabado, mas a coleta normal ainda não rodou): pontos e placar das parciais
    vivo = dados.ao_vivo.get(ev) if not atu else None
    if vivo:
        atu = [a for a in dados.atuacoes_parciais if str(a.event_id) == ev]
        p = {**p, "gols_mandante": vivo.get("gols_mandante", ""), "gols_visitante": vivo.get("gols_visitante", ""),
             "status": "ao vivo" if vivo.get("status") != "encerrado" else "encerrado"}
    prov = dados.provaveis.get(ev)
    times = []
    for lado in ("mandante", "visitante"):
        tid = int(p[f"{lado}_id"])
        lista = []
        for a in (x for x in atu if x.time_id == tid):
            j = dados.jogadores[a.player_id]
            lista.append({**info_jogador(dados, j), "minutos": a.minutos, "pontos": a.pontos,
                          "resultado": a.resultado,
                          "scouts": [{"sigla": k, "qtd": v, "descricao": P.SCOUTS[k][0], "pontos": round(v * P.SCOUTS[k][1], 2)}
                                     for k, v in sorted(a.scouts.items(), key=lambda kv: list(P.SCOUTS).index(kv[0]))]})
        if not atu and prov:   # antes do jogo: titulares da escalação publicada
            for pid, (sit, _) in prov["jogadores"].items():
                if sit == "titular" and pid in dados.jogadores:
                    lista.append({**info_jogador(dados, dados.jogadores[pid]), "minutos": None, "pontos": None,
                                  "resultado": "", "scouts": []})
            lista = [x for x in lista if x["time_id"] == tid]
        lista.sort(key=lambda x: (ordem.get(x["pos"], 9), -(x["minutos"] or 0), x["nome"]))
        times.append({"id": tid, "nome": p[lado], "gols": p[f"gols_{lado}"], "jogadores": lista,
                      "total": round(sum(x["pontos"] or 0 for x in lista), 2) if atu else None,
                      "tecnico": next((x["pontos"] for x in lista if x["pos"] == "T"), None)})
    return {"event_id": ev, "data": p["data"], "status": p["status"], "fase": p["fase"],
            "rodada": next((r.numero for r in dados.rodadas if any(j["event_id"] == ev for j in r.jogos)), None),
            "escalacao": (("confirmada" if prov["confirmada"] else "provável") if prov and not atu else None),
            "parcial_em": (vivo.get("atualizado_em") or "").replace(" ", "T") if vivo and atu else None,
            "fora_do_fantasy": any(j["event_id"] == ev for r in dados.rodadas for j in r.fora), "times": times}


def api_visao(dados, q):
    """Aba "Visão geral": rodada e mercado, o meu time (escalação da rodada, posição, pontos, patrimônio),
    alertas da minha escalação, o topo do ranking e os destaques da última rodada encerrada."""
    u = q.get("__usuario")
    times = C.ler_times()
    nome = u["time"] if u and u.get("time") in times else None
    r = dados.rodada_aberta() or dados.rodada_atual()
    ultima = dados.ultima_encerrada()
    # ranking: da rodada em andamento, senão da última encerrada (a aberta ainda não tem pontos)
    em_andamento = next((x for x in dados.rodadas if x.status == "em andamento"), None)
    alvo_rk = em_andamento or ultima
    ranking = C.calcular_ranking(dados, alvo_rk) if alvo_rk else []

    resp = {"rodada": None, "time": None, "alertas": [], "provaveis_publicadas": False,
            "ranking": {"rodada": alvo_rk.numero if alvo_rk else None, "n_times": len(ranking), "linhas": ranking[:5]},
            "destaques": None}
    if r:
        resp["rodada"] = {"numero": r.numero, "fase": r.fase, "status": r.status, "inicio": iso(r.inicio),
                          "fim": iso(r.fim), "jogos": len(r.jogos)}

    if nome and r:
        time = times[nome]
        esc = C.escalacao_na_rodada(time, r.numero)
        pos = next((i for i, l in enumerate(ranking, 1) if l["time"] == nome), None)
        linha = ranking[pos - 1] if pos else None
        resp["time"] = {
            "nome": nome, "clube": time.get("clube"), "posicao": pos,
            "total": linha["total"] if linha else 0, "na_rodada": linha["na_rodada"] if linha else None,
            "patrimonio": C.patrimonio(dados, time, r.numero),
            "escalacao": None if not esc else {
                "salva": str(r.numero) in time["escalacoes"],
                "de_rodada": max((int(n) for n in time["escalacoes"] if int(n) <= r.numero), default=None),
                "custo": round(sum(dados.precos[r.numero].get(i, 0) for i in esc["jogadores"]), 2),
                "salva_em": esc.get("salva_em")},
        }
        # alertas: quem da minha escalação não deve jogar (situação na escalação publicada, lesão, time sem jogo)
        if esc and r.status in ("aberta", "em andamento"):
            prox = C.proximos_jogos(dados, r)
            situacoes = C.escalacoes_da_rodada(dados, r)
            resp["provaveis_publicadas"] = bool(situacoes)
            reservas = {pid: pos for pos, pid in (esc.get("reservas") or {}).items()}
            for pid in list(esc["jogadores"]) + list(reservas):
                j = dados.jogadores.get(pid)
                if not j:
                    continue
                papel = "reserva" if pid in reservas else "titular"
                s = situacoes.get(pid)
                if j.time_id not in prox:
                    status, texto = "nulo", "sem jogo na rodada"
                elif s and s["situacao"] == "titular":
                    continue
                elif s:
                    status = {"dúvida": "duvida", "fora": {"lesão": "lesionado", "suspensão": "suspenso"}
                              .get(s["motivo"], "nulo")}.get(s["situacao"], "nulo")
                    texto = {"reserva": "no banco", "dúvida": "dúvida", "fora": "fora"}.get(s["situacao"], s["situacao"])
                    if s["motivo"]:
                        texto += f": {s['motivo']}"
                    texto += " (confirmado)" if s["confirmada"] else " (provável)"
                elif j.lesionado:
                    status, texto = "lesionado", "lesionado"
                else:
                    continue
                resp["alertas"].append({**info_jogador(dados, j), "papel": papel, "status": status, "texto": texto,
                                        "capitao": pid == esc.get("capitao")})

    if ultima:
        pts = dados.pontos_rodada.get(ultima.numero, {})
        var = dados.variacoes.get(ultima.numero, {})
        def item(pid, valor):
            return {**info_jogador(dados, dados.jogadores[pid]), "valor": valor}
        so_jogadores = [(pid, v) for pid, v in pts.items() if not P.eh_tecnico(pid)]
        resp["destaques"] = {
            "rodada": ultima.numero,
            "pontuadores": [item(pid, v) for pid, v in sorted(so_jogadores, key=lambda x: -x[1])[:5]],
            "valorizaram": [item(pid, v) for pid, v in sorted(var.items(), key=lambda x: -x[1])[:5] if v > 0],
            "desvalorizaram": [item(pid, v) for pid, v in sorted(var.items(), key=lambda x: x[1])[:5] if v < 0],
        }
    return resp


def api_eu(dados, q):
    u = q.get("__usuario")
    if u:
        return {"usuario": u["usuario"], "time": u["time"]}
    # sem sessão: se este aparelho já é de alguém com conta, a tela de login sugere o usuário
    login = dono_tailscale(q["__ip"]) if CONFIG["tailscale"] else None
    dono = conta_do_dono(ler_usuarios(), login)
    return {"usuario": None, "time": None, "conta_deste_aparelho": dono["usuario"] if dono else None}


ROTAS = {"eu": api_eu, "estado": api_estado, "mercado": api_mercado, "time": api_time, "ranking": api_ranking,
         "pontos": api_pontos, "jogador": api_jogador, "jogo": api_jogo, "perfil": api_perfil, "visao": api_visao}


# ---------------------------------------------------------------- HTTP

# fotos, escudos, bandeiras e fotos de técnicos: o navegador de quem acessa não guarda (pedidas de novo a cada vez)
CACHE_IMAGEM = "no-store"


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 com keep-alive: o navegador reaproveita a conexão para várias imagens e pedidos (metade das idas e
    # voltas pela VPN). Toda resposta leva Content-Length. Conexão parada por `timeout` segundos é fechada e
    # libera a thread.
    protocol_version = "HTTP/1.1"
    timeout = 15

    def _enviar(self, corpo, tipo, status=200, cache="no-store", etag=False):
        # etag: o navegador guarda a resposta e pergunta se mudou (If-None-Match); sem mudança, vai só um 304 vazio
        if etag:
            marca = '"' + hashlib.sha256(corpo).hexdigest()[:20] + '"'
            if marca in (self.headers.get("If-None-Match") or ""):
                self.send_response(304)
                self.send_header("ETag", marca)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                return
        # texto (HTML, JSON) vai comprimido quando o navegador aceita: ~85% menos dados pela VPN; imagem já vem comprimida
        comprimir = (status == 200 and len(corpo) > 1024 and not tipo.startswith("image/")
                     and "gzip" in (self.headers.get("Accept-Encoding") or ""))
        if comprimir:
            corpo = gzip.compress(corpo, compresslevel=5)
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", cache)
        if comprimir:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", marca)
        self.end_headers()
        self.wfile.write(corpo)

    def _origem(self):
        """De onde veio o pedido, para identificar a pessoa no Tailscale: o IP do aparelho ou, quando o pedido chega
        pelo HTTPS do Tailscale (tailscale serve), "login:<usuário>" tirado do cabeçalho que o próprio Tailscale põe.
        Pelo HTTPS quem conecta é o tailscaled deste PC, então o cabeçalho só vale vindo deste PC (ninguém de fora forja)."""
        ip = self.client_address[0]
        login = (self.headers.get("Tailscale-User-Login") or "").strip().lower()
        if login and ip in ("127.0.0.1", "::1", CONFIG.get("host")):
            return "login:" + login
        return ip

    def _json(self, obj, status=200):
        self._enviar(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._enviar(pagina_inicial(), "text/html; charset=utf-8", cache="no-cache", etag=True)
        # app instalável (PWA): manifesto e ícones, só os arquivos conhecidos da pasta web/
        if u.path == "/manifest.webmanifest":
            nomes = " e ".join(v["nome"] for v in P.LIGAS.values())
            manifesto = (PAGINA.parent / "manifest.webmanifest").read_text(encoding="utf-8").replace("__LIGA__", nomes)
            return self._enviar(manifesto.encode("utf-8"), "application/manifest+json", cache="max-age=3600")
        if u.path == "/favicon.ico":
            u = u._replace(path="/icones/favicon-32.png")
        if u.path.startswith("/icones/"):
            nome = u.path.removeprefix("/icones/")
            arq = PAGINA.parent / "icones" / nome
            if re.fullmatch(r"[a-z0-9-]+\.png", nome) and arq.is_file():
                return self._enviar(arq.read_bytes(), "image/png", cache="max-age=86400")
            return self._enviar(b"", "text/plain", 404)
        if u.path.startswith("/img/tecnico/"):
            mid = u.path.removeprefix("/img/tecnico/")
            arq = foto_tecnico(int(mid)) if mid.isdigit() else None
            if not arq:
                return self._json({"erro": "sem foto"}, 404)
            return self._enviar(arq.read_bytes(), "image/png", cache=CACHE_IMAGEM)
        if u.path.startswith("/img/bandeira/"):
            cod = u.path.removeprefix("/img/bandeira/")
            arq = bandeira_pais(cod) if re.fullmatch(r"[A-Z]{2}", cod) else None
            if not arq:
                return self._json({"erro": "sem bandeira"}, 404)
            return self._enviar(arq.read_bytes(), "image/png", cache=CACHE_IMAGEM)
        if u.path.startswith("/img/clube/"):
            tid = u.path.removeprefix("/img/clube/")
            arq = escudo_clube(int(tid)) if tid.isdigit() else None
            if not arq:
                return self._json({"erro": "sem escudo"}, 404)
            return self._enviar(arq.read_bytes(), "image/png", cache=CACHE_IMAGEM)
        if u.path.startswith("/img/jogador/"):
            pid = u.path.removeprefix("/img/jogador/")
            arq = foto_jogador(int(pid)) if pid.isdigit() else None
            if not arq:
                return self._json({"erro": "sem foto"}, 404)
            return self._enviar(arq.read_bytes(), "image/png", cache=CACHE_IMAGEM)
        rota = ROTAS.get(u.path.removeprefix("/api/")) if u.path.startswith("/api/") else None
        if not rota:
            return self._json({"erro": "não encontrado"}, 404)
        q = {k: v[0] for k, v in parse_qs(u.query).items() if not k.startswith("__")}
        q["__usuario"] = usuario_da_sessao(self._token())
        q["__ip"] = self._origem()
        try:
            liga = liga_do_pedido(q)
            if q["__usuario"]:
                garantir_time(q["__usuario"], liga)
            self._json(rota(carregar(liga), q))
        except (ValueError, C.ErroEscalacao) as e:
            self._json({"erro": str(e)}, 400)
        except SystemExit as e:  # carregar() sem CSV
            self._json({"erro": str(e)}, 500)

    def _token(self):
        c = SimpleCookie(self.headers.get("Cookie") or "")
        return c["sessao"].value if "sessao" in c else None

    def _json_sessao(self, obj, token):
        """Resposta JSON que grava (ou apaga, com token=None) o cookie da sessão."""
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        if token:
            self.send_header("Set-Cookie", f"sessao={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={60 * 60 * 24 * 180}")
        else:
            self.send_header("Set-Cookie", "sessao=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
        self.end_headers()
        self.wfile.write(corpo)

    def do_POST(self):
        # POST é raro (entrar, salvar escalação...): fecha a conexão no fim, para nunca sobrar corpo não lido nela
        self.close_connection = True
        caminho = urlparse(self.path).path
        try:
            liga = liga_do_pedido({k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()})
        except ValueError as e:
            return self._json({"erro": str(e)}, 400)
        if caminho not in ("/api/escalar", "/api/cadastro", "/api/entrar", "/api/sair", "/api/clube", "/api/nome-time"):
            return self._json({"erro": "não encontrado"}, 404)
        try:
            tamanho = int(self.headers.get("Content-Length") or 0)
            if tamanho > 100_000:
                raise ValueError("Requisição grande demais.")
            corpo = json.loads(self.rfile.read(tamanho) or b"{}")
            if caminho == "/api/cadastro":
                u, token = cadastrar(corpo, self._origem())
                return self._json_sessao({"usuario": u["usuario"], "time": u["time"]}, token)
            if caminho == "/api/entrar":
                u, token = entrar(corpo, self._origem())
                return self._json_sessao({"usuario": u["usuario"], "time": u["time"]}, token)
            if caminho == "/api/sair":
                sair(self._token())
                return self._json_sessao({"ok": True}, None)
            # /api/escalar, /api/clube e /api/nome-time: só o dono, e sempre no time dele (o nome mandado pela página é ignorado)
            u = usuario_da_sessao(self._token())
            if not u:
                return self._json({"erro": "Entre na sua conta."}, 401)
            garantir_time(u, liga)
            if caminho == "/api/nome-time":
                with TRAVA:
                    novo = renomear_time(u, corpo.get("nome"))
                return self._json({"time": novo})
            if caminho == "/api/clube":
                clube = int(corpo["clube"]) if corpo.get("clube") else None
                dados = carregar(liga)
                if clube and clube not in C.clubes(dados):
                    raise ValueError("Clube não está na competição.")
                with TRAVA:
                    times = C.ler_times()
                    nome = next((n for n in times if C.sem_acento(n) == C.sem_acento(u["time"])), None)
                    if not nome:
                        raise ValueError("Time não encontrado.")
                    if clube:
                        times[nome]["clube"] = clube
                    else:
                        times[nome].pop("clube", None)
                    C.salvar_times(times)
                return self._json({"clube": clube})
            ids = [int(i) for i in corpo.get("jogadores", [])]
            capitao = int(corpo["capitao"]) if corpo.get("capitao") else None
            reservas = {pos: int(pid) for pos, pid in (corpo.get("reservas") or {}).items() if pid}
            with TRAVA:
                res = C.salvar_escalacao(carregar(liga), u["time"], corpo.get("formacao"), capitao, ids,
                                         reservas, corpo.get("luxo"), corpo.get("clube"))
            self._json(res)
        except (ValueError, KeyError, TypeError, C.ErroEscalacao) as e:
            self._json({"erro": str(e)}, 400)

    def log_message(self, fmt, *args):
        pass  # sem log de cada requisição no terminal


def main():
    ap = argparse.ArgumentParser(description="Interface web local do fantasy (Champions, La Liga...).")
    ap.add_argument("--porta", type=int, default=8000)
    # aceito e ignorado: o vigia antigo (um servidor por liga) ainda passa --liga até o próximo login
    ap.add_argument("--liga", help=argparse.SUPPRESS)
    ap.add_argument("--host", default="127.0.0.1",
                    help="IP em que o servidor escuta. Para os amigos pela VPN, use o IP da VPN deste PC "
                         "(ex.: o 100.x do Tailscale). Evite 0.0.0.0: abre para toda a rede local")
    ap.add_argument("--usuarios", default=str(CONFIG["usuarios"]), help="arquivo das contas (padrão: usuarios.json)")
    ap.add_argument("--sem-tailscale", action="store_true",
                    help="não amarrar cada conta a uma pessoa do Tailscale (ligado sempre que --host não é 127.0.0.1)")
    ap.add_argument("--dados", default=str(CONFIG["dados"]), help="pasta de dados da Champions (testes)")
    ap.add_argument("--agora", help='simula outra data, ex.: "2026-11-20 12:00"')
    ap.add_argument("--forcar-mercado", action="store_true",
                    help="abre o mercado da próxima rodada mesmo com uma rodada em andamento (para testar)")
    ap.add_argument("--times", help="arquivo dos times da Champions, para testes (as outras ligas: <nome>_<liga>.json)")
    ap.add_argument("--abrir", action="store_true", help="abre o navegador ao subir")
    args = ap.parse_args()

    CONFIG["dados"] = Path(args.dados)
    CONFIG["agora"] = datetime.strptime(args.agora, "%Y-%m-%d %H:%M") if args.agora else None
    CONFIG["forcar_mercado"] = args.forcar_mercado
    CONFIG["times"] = Path(args.times) if args.times else None
    C.ARQ_TIMES = arquivo_times(P.LIGA_PADRAO)
    CONFIG["usuarios"] = Path(args.usuarios)
    CONFIG["tailscale"] = args.host != "127.0.0.1" and not args.sem_tailscale
    CONFIG["host"] = args.host
    carregar()  # falha logo se faltar CSV
    threading.Thread(target=manter_cache_quente, daemon=True).start()   # já calcula as outras ligas e segue atualizando

    srv = ThreadingHTTPServer((args.host, args.porta), Handler)
    url = f"http://{'localhost' if args.host == '127.0.0.1' else args.host}:{args.porta}"
    print(f"Fantasy ({', '.join(v['nome'] for v in P.LIGAS.values())}) em {url}  (Ctrl+C para parar)", flush=True)
    if CONFIG["agora"]:
        print(f"Simulando a data {args.agora}; times em {C.ARQ_TIMES}", flush=True)
    if args.forcar_mercado:
        print("Mercado forçado: dá para escalar a próxima rodada mesmo com uma em andamento.", flush=True)
    if args.abrir:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
