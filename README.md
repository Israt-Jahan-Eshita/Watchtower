# Watchtower

Real-time transaction risk & rule evaluation service exposing `GET /health` and `POST /decide`.

## Quick Start

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

python -m pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## Tests

```bash
pytest tests/engine -q
```

