# Deployment

This hosted deployment is intentionally configured without Nature/CSTCloud PDF downloads.
Run the app locally when you need authenticated PDF access.

## Required environment variables

Set these in the hosting provider:

```bash
APP_ENV=production
ENABLE_PDF_DOWNLOADS=false
ENABLE_BROWSER_LOGIN=false
DEEPSEEK_API_KEY=your_deepseek_key
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

## Render-style settings

This repository includes `render.yaml`, `Procfile`, and `runtime.txt`.

If the provider does not read `render.yaml`, configure it manually:

```bash
Build command: pip install -r requirements.txt
Start command: gunicorn --timeout 300 web_app:app
```

## Local PDF mode

Use `run.bat` for local use. It sets:

```bash
APP_ENV=local
ENABLE_PDF_DOWNLOADS=true
ENABLE_BROWSER_LOGIN=true
```

Keep `articles/.cookies.json` only on your local machine. Do not commit it or upload it to the hosting provider.
