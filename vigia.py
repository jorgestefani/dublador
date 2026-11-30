#!/Users/jorgestefani/.pyenv/versions/3.10.13/bin/python3
"""Atende a fila do Dublador (página no Apps Script), no Mac ou na nuvem.

Mac (LaunchAgent com.jorgestefani.dublador): roda sem parar; é a RESERVA — só pega vídeos que a
nuvem não conseguiu (YouTube bloqueou) ou que estão parados na fila há mais de MAC_ESPERA_MIN.
Nuvem (GitHub Actions, DUB_NUVEM=1): `vigia.py --uma-vez` dubla o que houver na fila e sai.
O vídeo pronto sobe direto para o Google Drive e não fica no computador.
"""
import json, os, shutil, subprocess, sys, tempfile, time, traceback, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
NUVEM = bool(os.environ.get("DUB_NUVEM"))
QUEM = "nuvem" if NUVEM else "mac"


def ler(env, arq):
    v = os.environ.get(env)
    return v.strip() if v else (HERE / arq).read_text().strip()


REMOTO = ler("DUB_REMOTO", ".remoto")
CHAVE = ler("DUB_CHAVE", ".chave")
FEITAS = HERE / "feitas.txt"
MAC_ESPERA_MIN = 20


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


def subir_drive(arquivo, nome):
    t = post({"acao": "token"})
    if not t.get("token"):
        raise RuntimeError("o Google não deu acesso ao Drive: " + str(t)[:150])
    meta = json.dumps({"name": nome, "parents": [t["pasta"]], "mimeType": "video/mp4"})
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


def quero(j, agora_ms):
    if NUVEM:
        return not j.get("nuvemFalhou")
    if FEITAS.exists() and j["id"] in FEITAS.read_text().split():
        return False
    parado_min = (agora_ms - j.get("criado", agora_ms)) / 60000
    return bool(j.get("nuvemFalhou")) or parado_min >= MAC_ESPERA_MIN


def executar(j):
    import dublar
    jid = j["id"]
    if not post({"acao": "pegar", "id": jid, "quem": QUEM}).get("ok"):
        return log("outro já pegou", jid)
    ultimo = [0.0]
    icone = "☁️ " if NUVEM else "💻 "

    def prog(pct, msg, estado="rodando", **extra):
        if not extra and estado == "rodando" and time.time() - ultimo[0] < 2.5:
            return
        ultimo[0] = time.time()
        r = post(dict({"id": jid, "pct": round(pct), "msg": icone + msg, "estado": estado}, **extra))
        if not r.get("ok"):
            log("progresso recusado:", r)
        log(f"[{pct:.0f}%] {msg}")

    if not NUVEM:
        with open(FEITAS, "a") as f:
            f.write(jid + "\n")
    saida = Path(tempfile.mkdtemp(prefix="pronto_", dir=None if NUVEM else str(HERE)))
    try:
        arq, titulo, segs = dublar.dublar(j["link"], saida, prog)
        prog(98, "Enviando para o Google Drive…", titulo=titulo)
        fid = subir_drive(arq, arq.name)
        mb = arq.stat().st_size / 1e6
        prog(100, "Pronto! Está no Google Drive.", "pronto", titulo=titulo, arquivo=fid, tamanho=round(mb, 1))
        telegram(f"🎙️ Dublagem pronta: {titulo}\n\n▶ Assistir: https://drive.google.com/file/d/{fid}/view\n\n"
                 "Manter ou apagar? Responda na página do Dublador.")
    except dublar.Bloqueado:
        log(traceback.format_exc()[-600:])
        if NUVEM:
            post({"id": jid, "estado": "pedido", "pct": 0, "nuvemFalhou": True, "quem": "",
                  "msg": "☁️ O YouTube bloqueou a nuvem. O 💻 Mac vai dublar assim que estiver ligado."})
        else:
            prog(100, "O site recusou o download (bloqueio). Tente de novo mais tarde.", "erro")
    except Exception as e:
        log(traceback.format_exc())
        prog(100, f"Não deu certo: {str(e)[:220]}", "erro")
    finally:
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
    log("vigia do dublador começou (reserva da nuvem)")
    while True:
        try:
            rodada()
        except Exception as e:
            log("erro no vigia:", type(e).__name__, str(e)[:200])
        time.sleep(8)


if __name__ == "__main__":
    main()
