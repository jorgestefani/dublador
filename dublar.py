#!/Users/jorgestefani/.pyenv/versions/3.10.13/bin/python3
"""Dubla um vídeo do YouTube/TikTok em português (voz Luciana no Mac; Francisca na nuvem).

uso: dublar.py LINK [pasta_saida]   -> imprime o caminho do .mp4 pronto
Etapas: baixa (H.264) -> transcreve (faster-whisper base, no Mac) -> traduz (claude haiku,
reserva Google Tradutor) -> fala (say) -> mistura (original a 15%).
"""
import json, os, re, shutil, subprocess, sys, tempfile, urllib.parse, urllib.request
from pathlib import Path

PY = sys.executable
os.environ["PATH"] = "/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")
NUVEM = bool(os.environ.get("DUB_NUVEM"))              # GitHub Actions: sem `say` nem Claude
CLAUDE = shutil.which("claude") or "/Users/jorgestefani/.local/bin/claude"
FFMPEG = shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/usr/local/bin/ffprobe"
VOZ, RITMO = "Luciana", 185                            # Mac
VOZ_NUVEM = "pt-BR-FranciscaNeural"                    # nuvem (edge-tts, voz neural da Microsoft)
VOL_ORIGINAL = 0.15
MAX_ACELERA = 1.35          # quanto a fala pode ser acelerada para caber no espaço
TMP_BASE = os.environ.get("DUB_TMP") or (None if NUVEM else "/Users/jorgestefani/claude-rc/dublador")


class Bloqueado(RuntimeError):
    """O site recusou o download (YouTube pedindo 'não sou robô')."""


def rodar(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name}: {(r.stderr or r.stdout)[-400:]}")
    return r.stdout


def duracao(f):
    return float(rodar([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)]).strip())


BLOQUEIO = re.compile(r"not a bot|Sign in to confirm|HTTP Error 429|Too Many Requests|blocked|IP address", re.I)


def _ytdlp(args):
    try:
        return rodar([PY, "-m", "yt_dlp", "--no-warnings", "--no-playlist"] + args)
    except RuntimeError as e:
        if BLOQUEIO.search(str(e)):
            raise Bloqueado(str(e))
        raise


def so_baixar(link, pasta, prog):
    """Só baixa o vídeo (usado pela TV box: sem converter, sem transcrever)."""
    prog(5, "Baixando o vídeo…")
    info = json.loads(_ytdlp(["-J", link]))
    titulo = info.get("title") or info.get("id") or "video"
    idioma = (info.get("language") or "").split("-")[0].lower() or None
    saida = str(pasta / "original.%(ext)s")
    fmt = ("bv*[vcodec^=avc1][height<=720]+ba/b[vcodec^=avc1][height<=720]/"
           "bv*[vcodec^=h264][height<=720]+ba/b[vcodec^=h264]/bv*[height<=720]+ba/b")
    _ytdlp(["-f", fmt, "--merge-output-format", "mp4", "-o", saida, link])
    arq = next(pasta.glob("original.*"))
    return arq, titulo, idioma


def garantir_h264(arq, pasta, prog):
    vc = rodar([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                "-of", "csv=p=0", str(arq)]).strip()
    if vc not in ("h264", "hevc"):                        # AV1/VP9 não abrem no QuickTime do Monterey
        prog(12, "Convertendo o vídeo para um formato que o Mac e o iPhone tocam…")
        novo = pasta / "original_h264.mp4"
        rodar([FFMPEG, "-y", "-loglevel", "error", "-i", str(arq), "-c:v", "libx264", "-preset", "veryfast",
               "-crf", "24", "-c:a", "aac", str(novo)])
        arq.unlink()
        arq = novo
    return arq


def baixar(link, pasta, prog):
    arq, titulo, idioma = so_baixar(link, pasta, prog)
    return garantir_h264(arq, pasta, prog), titulo, idioma


def transcrever(video, pasta, prog, idioma=None):
    prog(20, "Ouvindo o que é falado (transcrição)…")
    wav = pasta / "audio.wav"
    rodar([FFMPEG, "-y", "-loglevel", "error", "-i", str(video), "-ac", "1", "-ar", "16000", str(wav)])
    from faster_whisper import WhisperModel
    m = WhisperModel("base", device="cpu", compute_type="int8")
    segs, info = m.transcribe(str(wav), vad_filter=True, beam_size=5, language=idioma,
                              language_detection_segments=4)
    total = max(info.duration, 1)
    out = []
    for s in segs:
        t = s.text.strip()
        if t:
            out.append({"ini": round(s.start, 2), "fim": round(s.end, 2), "texto": t})
        prog(20 + 35 * min(s.end / total, 1), f"Transcrevendo… {int(s.end)}/{int(total)} s")
    wav.unlink(missing_ok=True)
    return out, info.language


def juntar_frases(segs, max_seg=12.0):
    """Une pedaços curtos para a tradução ficar natural."""
    out = []
    for s in segs:
        if out and (s["ini"] - out[-1]["fim"] < 0.6) and (s["fim"] - out[-1]["ini"] < max_seg) \
                and not re.search(r"[.!?]$", out[-1]["texto"]):
            out[-1]["fim"] = s["fim"]
            out[-1]["texto"] += " " + s["texto"]
        else:
            out.append(dict(s))
    return out


def traduzir_claude(textos, idioma):
    pedido = ("Traduza cada fala abaixo (idioma de origem: %s) para português do Brasil, natural e falado, "
              "para dublagem: frases curtas, mesmo sentido, sem explicações. Se uma fala vier truncada pelo "
              "reconhecimento de voz, traduza pelo sentido mais provável. Responda SOMENTE com um array JSON "
              "de strings, exatamente %d itens, na mesma ordem.\n\n%s"
              % (idioma, len(textos), json.dumps(textos, ensure_ascii=False)))
    r = subprocess.run([CLAUDE, "-p", "--model", "haiku", pedido], capture_output=True, text=True, timeout=300,
                       cwd="/Users/jorgestefani/claude-rc/dublador")
    m = re.search(r"\[.*\]", r.stdout, re.S)
    lista = json.loads(m.group(0)) if m else None
    if not isinstance(lista, list) or len(lista) != len(textos):
        raise RuntimeError("tradução do Claude veio incompleta")
    return [str(x).strip() for x in lista]


def traduzir_google(textos, idioma):
    out = []
    for t in textos:
        q = urllib.parse.urlencode({"client": "gtx", "sl": idioma or "auto", "tl": "pt", "dt": "t", "q": t})
        with urllib.request.urlopen("https://translate.googleapis.com/translate_a/single?" + q, timeout=30) as r:
            d = json.loads(r.read().decode())
        out.append("".join(p[0] for p in d[0] if p and p[0]))
    return out


def traduzir(segs, idioma, prog):
    prog(58, "Traduzindo para o português…")
    textos = [s["texto"] for s in segs]
    try:
        if NUVEM:
            raise RuntimeError("sem Claude na nuvem")
        pt = traduzir_claude(textos, idioma)
    except Exception:
        pt = traduzir_google(textos, idioma)
    for s, t in zip(segs, pt):
        s["pt"] = t
    return segs


def falar_e_misturar(video, segs, saida, pasta, prog):
    prog(70, "Gravando a voz em português…")
    dur_video = duracao(video)
    vozes, livre_em = [], 0.0
    for i, s in enumerate(segs):
        if not s.get("pt"):
            continue
        if NUVEM:
            aiff = pasta / f"v{i}.mp3"
            rodar([PY, "-m", "edge_tts", "--voice", VOZ_NUVEM, "--rate", "+8%", "--text", s["pt"],
                   "--write-media", str(aiff)])
        else:
            aiff = pasta / f"v{i}.aiff"
            rodar(["say", "-v", VOZ, "-r", str(RITMO), "-o", str(aiff), s["pt"]])
        d = duracao(aiff)
        prox = segs[i + 1]["ini"] if i + 1 < len(segs) else dur_video
        ini = max(s["ini"], livre_em)                       # pode atrasar, nunca encavalar
        espaco = max(prox - ini, 0.3)
        vel = min(max(d / espaco, 1.0), MAX_ACELERA)
        vozes.append((aiff, ini, vel))
        livre_em = ini + d / vel + 0.1
        prog(70 + 20 * (i + 1) / len(segs), f"Gravando a voz… {i + 1}/{len(segs)}")
    prog(92, "Juntando a voz com o vídeo…")
    cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", str(video)]
    filt, mix = [f"[0:a]volume={VOL_ORIGINAL}[o]"], "[o]"
    for k, (aiff, ini, vel) in enumerate(vozes):
        cmd += ["-i", str(aiff)]
        ms = int(ini * 1000)
        tempo = f"atempo={vel:.3f}," if vel > 1.01 else ""
        filt.append(f"[{k + 1}:a]{tempo}adelay={ms}|{ms},volume=1.6[v{k}]")
        mix += f"[v{k}]"
    filt.append(f"{mix}amix=inputs={len(vozes) + 1}:normalize=0:duration=first[a]")
    cmd += ["-filter_complex", ";".join(filt), "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
            "-b:a", "160k", "-movflags", "+faststart", str(saida)]
    rodar(cmd)


def nome_arquivo(titulo):
    t = re.sub(r'[\\/:*?"<>|#\n\r\t]+', " ", titulo).strip()[:80].strip() or "video"
    return f"{t} - dublado PT.mp4"


def dublar(link, pasta_saida, prog=lambda p, m: print(f"[{p:.0f}%] {m}", flush=True), original=None, titulo=None):
    """original: vídeo já baixado (pela TV box); aí não acessa o YouTube."""
    tmp = Path(tempfile.mkdtemp(prefix="dub_", dir=TMP_BASE))
    try:
        if original:
            prog(10, "Usando o vídeo que a TV box baixou…")
            video, dica = garantir_h264(Path(original), tmp, prog), None
            titulo = titulo or "video"
        else:
            video, titulo, dica = baixar(link, tmp, prog)
        segs, idioma = transcrever(video, tmp, prog, dica)
        if not segs:
            raise RuntimeError("não encontrei fala no vídeo")
        if idioma == "pt":
            raise RuntimeError("o vídeo já está em português")
        segs = traduzir(juntar_frases(segs), idioma, prog)
        saida = Path(pasta_saida) / nome_arquivo(titulo)
        falar_e_misturar(video, segs, saida, tmp, prog)
        (Path(pasta_saida) / (saida.stem + ".json")).write_text(
            json.dumps({"titulo": titulo, "idioma": idioma, "falas": segs}, ensure_ascii=False, indent=1))
        prog(98, "Dublagem pronta")
        return saida, titulo, segs
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    s, t, _ = dublar(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ".")
    print(s)
