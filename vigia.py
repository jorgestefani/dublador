#!/Users/jorgestefani/.pyenv/versions/3.10.13/bin/python3
"""Atende a fila do Dublador (página no Apps Script): nuvem, TV box ou Mac.

Nuvem (GitHub Actions, DUB_NUVEM=1): dubla. Se o YouTube/TikTok barrar o download, marca nuvemFalhou.
TV box (DUB_TVBOX=1): roda sem parar; só BAIXA os vídeos com nuvemFalhou pela internet de casa,
sobe o original para o Drive (pasta "Originais (temporário)"), apaga da TV box e chama a nuvem de novo,
que dubla a partir do Drive e depois joga o original na lixeira.

Mac (LaunchAgent com.jorgestefani.dublador): é o PRIMEIRO (desde 27/12/2026). Avisa a TV box por ssh
que está ligado e ela o chama a cada pedido; se ele estiver desligado, a TV box assume.
Reserva, se a TV box estiver fora: observa o GitHub e pega o que a nuvem não conseguiu.
Nuvem (GitHub Actions, DUB_NUVEM=1): `vigia.py --uma-vez` dubla o que houver na fila e sai.
O vídeo pronto sobe direto para o Google Drive e não fica no computador.
"""
import json, os, shutil, subprocess, sys, tempfile, threading, time, traceback, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
NUVEM = bool(os.environ.get("DUB_NUVEM"))
TVBOX = bool(os.environ.get("DUB_TVBOX")) and not NUVEM
QUEM = "nuvem" if NUVEM else ("tvbox" if TVBOX else "mac")
PASTA_ORIG = "Originais (temporário)"


def ler(env, arq):
    v = os.environ.get(env)
    return v.strip() if v else (HERE / arq).read_text().strip()


REMOTO = ler("DUB_REMOTO", ".remoto")
CHAVE = ler("DUB_CHAVE", ".chave")
FEITAS = HERE / "feitas.txt"
MAC_ESPERA_MIN = 6
RUNS = "https://api.github.com/repos/jorgestefani/dublador/actions/runs?per_page=5"
CONFERIR_S = 3600                       # garantia: confere a fila 1 vez por hora
INTERVALO_PROGRESSO = 2.5 if NUVEM else 10   # menos chamadas ao Apps Script
TVBOX_HOSTS = ["192.168.1.30", "100.87.98.102"]   # em casa; pelo Tailscale
chamados, acorda, ocupado = set(), threading.Event(), threading.Event()


class Abandonado(Exception):
    """A TV box assumiu o pedido enquanto o Mac dormia."""


def log(*a):
    print(datetime.now().strftime("%d/%m %H:%M:%S"), *a, flush=True)


def curl(args, entrada=None, tempo=60):
    r = subprocess.run(["curl", "-sL", "--max-time", str(tempo)] + args, input=entrada, capture_output=True)
    return r.stdout.decode(errors="replace")


def get_fila():
    return json.loads(curl([f"{REMOTO}?fila=1&quem={QUEM}&chave={CHAVE}"], tempo=30) or "{}")


def post(corpo):
    corpo = dict(corpo, chave=CHAVE)
    out = curl(["-H", "Content-Type: text/plain;charset=utf-8", "--data-binary", "@-", REMOTO],
               json.dumps(corpo, ensure_ascii=False).encode())
    try:
        return json.loads(out or "{}")
    except Exception:
        return {"ok": False, "erro": out[:200]}


def traduzir_apps(textos, idioma):
    pt = []
    for i in range(0, len(textos), 40):
        r = post({"acao": "traduzir", "textos": textos[i:i + 40], "de_idioma": idioma or ""})
        pt += r.get("textos") or []
    if len(pt) != len(textos):
        raise RuntimeError("tradução do Apps Script veio incompleta")
    return pt


def telegram(texto):
    try:
        tok, chat = os.environ.get("TG_TOKEN", ""), os.environ.get("TG_CHAT", "")
        if not NUVEM:
            env = dict(l.split("=", 1) for l in Path.home().joinpath(".fcc/.env").read_text().splitlines()
                       if "=" in l and not l.startswith("#"))
            tok = env.get("TELEGRAM_BOT_TOKEN", "").strip().strip('"')
            chat = env.get("ALLOWED_TELEGRAM_USER_ID", "").strip().strip('"').split(",")[0]
        if tok and chat:
            dados = urllib.parse.urlencode({"chat_id": chat, "text": texto, "disable_web_page_preview": "true"}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", dados, timeout=20).read()
    except Exception as e:
        log("telegram falhou:", type(e).__name__)


def drive_token():
    t = post({"acao": "token"})
    if not t.get("token"):
        raise RuntimeError("o Google não deu acesso ao Drive: " + str(t)[:150])
    return t


def drive_api(token, args, tempo=60):
    r = subprocess.run(["curl", "-s", "--max-time", str(tempo), "-H", "Authorization: Bearer " + token] + args,
                       capture_output=True, text=True)
    try:
        return json.loads(r.stdout or "{}")
    except Exception:
        return {"erro": r.stdout[:200]}


def pasta_originais(t):
    q = (f"name = '{PASTA_ORIG}' and '{t['pasta']}' in parents and "
         "mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    r = drive_api(t["token"], ["-G", "https://www.googleapis.com/drive/v3/files",
                               "--data-urlencode", "q=" + q, "--data-urlencode", "fields=files(id)"])
    if r.get("files"):
        return r["files"][0]["id"]
    r = drive_api(t["token"], ["-X", "POST", "https://www.googleapis.com/drive/v3/files",
                               "-H", "Content-Type: application/json",
                               "--data-binary", json.dumps({"name": PASTA_ORIG, "parents": [t["pasta"]],
                                                            "mimeType": "application/vnd.google-apps.folder"})])
    if not r.get("id"):
        raise RuntimeError("não consegui criar a pasta dos originais: " + str(r)[:150])
    return r["id"]


def subir_drive(arquivo, nome, t=None, pasta=None):
    t = t or drive_token()
    meta = json.dumps({"name": nome, "parents": [pasta or t["pasta"]], "mimeType": "video/mp4"})
    r = subprocess.run(["curl", "-s", "-D", "-", "-o", "/dev/null", "-X", "POST",
                        "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
                        "-H", "Authorization: Bearer " + t["token"], "-H", "Content-Type: application/json; charset=UTF-8",
                        "-H", "X-Upload-Content-Type: video/mp4", "--data-binary", meta], capture_output=True, text=True)
    loc = next((l.split(":", 1)[1].strip() for l in r.stdout.splitlines() if l.lower().startswith("location:")), None)
    if not loc:
        raise RuntimeError("o Drive recusou o envio: " + r.stdout[:200])
    out = subprocess.run(["curl", "-s", "--max-time", "1800", "-X", "PUT", loc, "-H", "Content-Type: video/mp4",
                          "--data-binary", "@" + str(arquivo)], capture_output=True, text=True).stdout
    fid = json.loads(out).get("id")
    if not fid:
        raise RuntimeError("o envio ao Drive não terminou: " + out[:200])
    return fid


def achar_original(jid):
    """Na nuvem: o vídeo que a TV box baixou para este pedido, se houver."""
    t = drive_token()
    q = f"name = 'original-{jid}.mp4' and trashed = false"
    r = drive_api(t["token"], ["-G", "https://www.googleapis.com/drive/v3/files",
                               "--data-urlencode", "q=" + q, "--data-urlencode", "fields=files(id)"])
    fs = r.get("files") or []
    return (t, fs[0]["id"]) if fs else (t, None)


def baixar_do_drive(t, fid, destino):
    r = subprocess.run(["curl", "-sfL", "--max-time", "1800", "-H", "Authorization: Bearer " + t["token"],
                        "-o", str(destino), f"https://www.googleapis.com/drive/v3/files/{fid}?alt=media"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not destino.exists() or destino.stat().st_size < 1000:
        raise RuntimeError("não consegui pegar no Drive o vídeo que a TV box baixou")


def lixeira_drive(t, fid):
    drive_api(t["token"], ["-X", "PATCH", f"https://www.googleapis.com/drive/v3/files/{fid}",
                           "-H", "Content-Type: application/json", "--data-binary", '{"trashed": true}'])


def disparar_nuvem():
    curl([f"{REMOTO}?fila=1&disparar=1&chave={CHAVE}"], tempo=30)


def quero(j, agora_ms):
    if NUVEM:
        return not j.get("nuvemFalhou")
    if TVBOX:
        return bool(j.get("nuvemFalhou"))
    if FEITAS.exists() and j["id"] in FEITAS.read_text().split():
        return False
    if j["id"] in chamados:
        return True
    if "TV box baixou" in j.get("msg", ""):
        return False                    # a nuvem já vai dublar
    parado_min = (agora_ms - j.get("criado", agora_ms)) / 60000
    return bool(j.get("nuvemFalhou")) or parado_min >= MAC_ESPERA_MIN


def executar_tvbox(j):
    """TV box: só baixa, sobe o original para o Drive, apaga daqui e devolve o pedido para a nuvem."""
    import dublar
    jid = j["id"]
    if not post({"acao": "pegar", "id": jid, "quem": QUEM}).get("ok"):
        return log("outro já pegou", jid)
    tmp = Path(tempfile.mkdtemp(prefix="baixa_"))
    try:
        post({"id": jid, "pct": 3, "msg": "🏠 A TV box está baixando o vídeo pela internet de casa…"})
        arq, titulo, _ = dublar.so_baixar(j["link"], tmp, lambda p, m: log(f"[{p:.0f}%] {m}"))
        if arq.suffix.lower() != ".mp4":
            novo = tmp / "original_remux.mp4"
            dublar.rodar([dublar.FFMPEG, "-y", "-loglevel", "error", "-i", str(arq), "-c", "copy", str(novo)])
            arq.unlink()
            arq = novo
        post({"id": jid, "pct": 8, "msg": "🏠 Enviando o vídeo baixado para o Drive…", "titulo": titulo})
        t = drive_token()
        subir_drive(arq, f"original-{jid}.mp4", t, pasta_originais(t))
        post({"id": jid, "estado": "pedido", "pct": 0, "nuvemFalhou": False, "quem": "", "titulo": titulo,
              "msg": "🏠 A TV box baixou o vídeo. ☁️ A nuvem vai dublar…"})
        disparar_nuvem()
        log("baixado e devolvido para a nuvem:", jid, titulo)
    except dublar.Bloqueado:
        log(traceback.format_exc()[-600:])
        post({"id": jid, "estado": "erro", "pct": 100,
              "msg": "O site recusou o download até pela internet de casa. Tente de novo mais tarde."})
    except Exception as e:
        log(traceback.format_exc())
        post({"id": jid, "estado": "erro", "pct": 100, "msg": f"🏠 Não deu certo baixar: {str(e)[:200]}"})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)          # a TV box não guarda nenhum vídeo


def executar(j):
    if TVBOX:
        return executar_tvbox(j)
    import dublar
    dublar.traduzir_reserva = traduzir_apps
    jid = j["id"]
    if not post({"acao": "pegar", "id": jid, "quem": QUEM}).get("ok"):
        return log("outro já pegou", jid)
    ultimo = [0.0]
    icone = "☁️ " if NUVEM else "💻 "
    envio, outro = [None], threading.Event()

    def avisar(corpo):
        r = post(corpo)
        if r.get("erro") == "outro":
            outro.set()
        elif not r.get("ok"):
            log("progresso recusado:", r)

    def prog(pct, msg, estado="rodando", **extra):
        if outro.is_set():
            raise Abandonado(jid)
        simples = not extra and estado == "rodando"
        if simples and envio[0] and envio[0].is_alive():
            return
        if simples and time.time() - ultimo[0] < INTERVALO_PROGRESSO:
            return
        ultimo[0] = time.time()
        log(f"[{pct:.0f}%] {msg}")
        corpo = dict({"id": jid, "pct": round(pct), "msg": icone + msg, "estado": estado, "de": QUEM}, **extra)
        if envio[0]:
            envio[0].join()                          # mantém a ordem dos avisos
        if simples:                                  # não para a dublagem para esperar o Google
            envio[0] = threading.Thread(target=avisar, args=(corpo,), daemon=True)
            envio[0].start()
            return
        avisar(corpo)
        if outro.is_set():
            raise Abandonado(jid)

    if not NUVEM:
        with open(FEITAS, "a") as f:
            f.write(jid + "\n")
    saida = Path(tempfile.mkdtemp(prefix="pronto_", dir=None if NUVEM else str(HERE)))
    orig_t, orig_id = (None, None)
    try:
        original = None
        if NUVEM:
            orig_t, orig_id = achar_original(jid)
            if orig_id:
                prog(4, "Pegando no Drive o vídeo que a TV box baixou…")
                original = saida / "original_tvbox.mp4"
                baixar_do_drive(orig_t, orig_id, original)
        arq, titulo, segs = dublar.dublar(j["link"], saida, prog, original=original, titulo=j.get("titulo"))
        prog(98, "Enviando para o Google Drive…", titulo=titulo)
        fid = subir_drive(arq, arq.name)
        mb = arq.stat().st_size / 1e6
        prog(100, "Pronto! Está no Google Drive.", "pronto", titulo=titulo, arquivo=fid, tamanho=round(mb, 1))
        telegram(f"🎙️ Dublagem pronta: {titulo}\n\n▶ Assistir: https://drive.google.com/file/d/{fid}/view\n\n"
                 "Manter ou apagar? Responda na página do Dublador.")
    except Abandonado:
        log("a TV box já assumiu este pedido; parei:", jid)
    except dublar.Bloqueado:
        log(traceback.format_exc()[-600:])
        if NUVEM:
            post({"id": jid, "estado": "pedido", "pct": 0, "nuvemFalhou": True, "quem": "",
                  "msg": "☁️ O YouTube bloqueou a nuvem. 🏠 A TV box vai baixar o vídeo…"})
        elif jid in chamados:                        # a TV box assume em menos de 1 min
            prog(5, "O site recusou o download no Mac. 🏠 A TV box vai tentar…", "pedido", quem="")
        else:
            prog(100, "O site recusou o download (bloqueio). Tente de novo mais tarde.", "erro")
    except Exception as e:
        log(traceback.format_exc())
        prog(100, f"Não deu certo: {str(e)[:220]}", "erro")
    finally:
        if orig_id:
            try:
                lixeira_drive(orig_t, orig_id)        # o original baixado pela TV box não fica guardado
            except Exception:
                pass
        shutil.rmtree(saida, ignore_errors=True)          # nada fica guardado


def rodada():
    f = get_fila()
    if not f.get("ok"):
        log("fila não respondeu:", str(f)[:150])
        return 0
    feitos = 0
    for j in f.get("pedidos", []):
        if quero(j, f.get("agora", int(time.time() * 1000))):
            log("pedido", j["id"], j["link"])
            executar(j)
            feitos += 1
    return feitos


def main():
    if "--uma-vez" in sys.argv:
        while rodada():          # na nuvem: repete enquanto aparecerem pedidos novos
            pass
        return
    log("vigia do dublador começou:", "TV box (só baixa)" if TVBOX else "Mac (primeiro da fila)")
    if TVBOX:
        while True:
            try:
                rodada()
            except Exception as e:
                log("erro no vigia:", type(e).__name__, str(e)[:200])
            time.sleep(8)
    threading.Thread(target=ligar_tvbox, daemon=True).start()
    vistas, proxima = set(), 0          # proxima = 0: confere a fila uma vez ao ligar
    while True:
        chamado = acorda.wait(90)       # o GitHub sem senha aceita 60 consultas por hora
        acorda.clear()
        ocupado.set()
        try:
            novas = set() if chamado else nuvem_terminou() - vistas
            if chamado or novas or time.time() >= proxima:
                proxima = time.time() + CONFERIR_S
                vistas |= novas
                rodada()
        except Exception as e:
            log("erro no vigia:", type(e).__name__, str(e)[:200])
        finally:
            ocupado.clear()


def ligar_tvbox():
    """Sinal de vida do Mac para a TV box a cada 5 s; a resposta traz os pedidos para dublar."""
    n, avisou = 0, None
    while True:
        host = TVBOX_HOSTS[n % len(TVBOX_HOSTS)]
        p = None
        try:
            p = subprocess.Popen(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5",
                                  "-o", "ServerAliveCountMax=3", "root@" + host, "python3 -u /opt/dublador/app/escuta_mac.py"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
            while True:
                p.stdin.write("ocupado\n" if ocupado.is_set() else "livre\n")
                p.stdin.flush()
                r = p.stdout.readline()
                if not r:
                    break
                if avisou != host:
                    log("ligado à TV box por", host)
                    avisou = host
                ids = [i for i in r.split() if i != "-"]
                if ids:
                    log("a TV box chamou para", *ids)
                    chamados.update(ids)
                    acorda.set()
                time.sleep(5)
        except Exception as e:
            log("ligação com a TV box:", type(e).__name__)
        finally:
            if p:
                p.kill()
                p.wait()
        if avisou:
            log("sem ligação com a TV box; tentando de novo")
            avisou = None
        n += 1
        time.sleep(10)


def nuvem_terminou():
    """Execuções já encerradas na nuvem (repositório público, não usa o Google)."""
    try:
        r = json.loads(curl([RUNS], tempo=30) or "{}")
        return {x["id"] for x in r.get("workflow_runs", []) if x.get("status") == "completed"}
    except Exception:
        return set()


if __name__ == "__main__":
    main()
