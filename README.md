# Dublador

Dubla vídeos do YouTube e do TikTok em português e guarda no Google Drive.

- A página (Google Apps Script) recebe o link e põe na fila.
- Este repositório confere a fila a cada ~5 min (GitHub Actions), transcreve (faster-whisper),
  traduz (Google Tradutor), grava a voz (edge-tts, Francisca) e sobe o vídeo para o Drive.
- Se o YouTube bloquear a nuvem, a TV box de casa (`DUB_TVBOX=1 vigia.py`, sempre ligada) só baixa o vídeo,
  sobe o original para o Drive e chama a nuvem de novo, que dubla e joga o original na lixeira.
  A TV box não guarda vídeo nenhum. O Mac (sem `DUB_TVBOX`) continua podendo ser reserva.

Segredo necessário: `DUB_CHAVE`. Opcionais (aviso no Telegram): `TG_TOKEN`, `TG_CHAT`.
