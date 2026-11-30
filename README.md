# Dublador

Dubla vídeos do YouTube e do TikTok em português e guarda no Google Drive.

- A página (Google Apps Script) recebe o link e põe na fila.
- Este repositório confere a fila a cada ~5 min (GitHub Actions), transcreve (faster-whisper),
  traduz (Google Tradutor), grava a voz (edge-tts, Francisca) e sobe o vídeo para o Drive.
- Se o YouTube bloquear a nuvem, o Mac do dono faz o vídeo quando estiver ligado.

Segredo necessário: `DUB_CHAVE`. Opcionais (aviso no Telegram): `TG_TOKEN`, `TG_CHAT`.
