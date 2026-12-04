# CART3R AI STUDIO

Private Flask interface for non-explicit AI image and video workflows. This repository requires a separately hosted ComfyUI server, compatible models, and private network access. The included video workflow is a placeholder and generation is not ready until configured.

## Deploy

Build command: `pip install -r requirements.txt`
Start command: `gunicorn app:app`

Configure `SECRET_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD_HASH`, and `COMFYUI_URL` as environment variables. Never commit `.env` or expose ComfyUI port 8188 publicly.

See the project files and `.env.example` for configuration details.