"""Sobe o servidor do fantasy sozinho ao entrar no Windows (tarefa "Fantasy Champions - servidor").

Espera o Tailscale ter o IP deste PC (o servidor escuta nele), sobe `servidor.py --host IP` sem janela e,
se ele cair, sobe de novo. Se já houver um servidor respondendo na porta (ex.: aberto à mão), só fica olhando.
Mensagens em servidor_automatico.log (na pasta do projeto).

  pythonw servidor_automatico.py     # o que a tarefa roda
Parar: desativar a tarefa no Agendador e encerrar o "python.exe servidor.py" (ou reiniciar o PC).
"""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

PASTA = Path(__file__).resolve().parent
PORTA = 8000
# IP deste PC no Tailscale: descoberto com "tailscale ip -4" (ou fixado na variável de ambiente FANTASY_IP)
TAILSCALE_EXE = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
LOG = PASTA / "servidor_automatico.log"
LINHAS_LOG = 5000
SEM_JANELA = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def registrar(msg):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  [automático] {msg}\n")


def encurtar_log():
    if LOG.exists():
        linhas = LOG.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        if len(linhas) > LINHAS_LOG:
            LOG.write_text("".join(linhas[-LINHAS_LOG:]), encoding="utf-8")


def ip_tailscale():
    """IPv4 deste PC no Tailscale, ou None se o Tailscale ainda não subiu."""
    if os.environ.get("FANTASY_IP"):
        return os.environ["FANTASY_IP"]
    try:
        saida = subprocess.run([TAILSCALE_EXE, "ip", "-4"], capture_output=True, text=True, timeout=15,
                               creationflags=SEM_JANELA).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return saida[0] if saida else None


def ip_disponivel(ip):
    """O IP já existe neste PC? (dá para abrir um socket nele)"""
    try:
        with socket.socket() as s:
            s.bind((ip, 0))
        return True
    except OSError:
        return False


def esperar_ip():
    while True:
        ip = ip_tailscale()
        if ip and ip_disponivel(ip):
            return ip
        time.sleep(10)


def ja_tem_servidor(ip):
    try:
        return urllib.request.urlopen(f"http://{ip}:{PORTA}/api/estado", timeout=5).status == 200
    except Exception:
        return False


def main():
    encurtar_log()
    registrar("iniciado; esperando o Tailscale")
    ip = esperar_ip()
    registrar(f"Tailscale pronto ({ip})")
    falhas_seguidas = 0
    while True:
        if ja_tem_servidor(ip):             # outro servidor já está no ar (aberto à mão): não briga pela porta
            time.sleep(60)
            continue
        inicio = time.time()
        registrar("subindo o servidor")
        with LOG.open("a", encoding="utf-8") as saida:
            r = subprocess.run([str(Path(sys.executable).with_name("python.exe")), "-u", "servidor.py", "--host", ip,
                                "--porta", str(PORTA)], cwd=PASTA, stdout=saida, stderr=subprocess.STDOUT,
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"}, creationflags=SEM_JANELA)
        durou = time.time() - inicio
        falhas_seguidas = falhas_seguidas + 1 if durou < 60 else 0
        espera = min(300, 10 * 2 ** min(falhas_seguidas, 5))     # caiu logo de cara várias vezes: espera mais
        registrar(f"o servidor parou (código {r.returncode}, ficou {durou / 60:.1f} min no ar); subindo de novo em {espera} s")
        time.sleep(espera)
        ip = esperar_ip()                   # Tailscale caiu (ex.: PC acordando): espera voltar


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                  # sem janela: o log é o único lugar onde alguém vê o erro
        registrar(f"ERRO: {type(e).__name__}: {e}")
        raise
