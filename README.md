# AmberShell - API backend

AmberShell is an escrow service for deals in USDT on TON inside Telegram: the customer's money is locked in a
per-deal smart contract and goes to the executor only after the work is accepted.

This repository is the backend: FastAPI web API, the operator worker (the only holder of the operator key), the
blockchain watcher, backups, and the escrow contract (`blockchain/escrow`, Tolk + Acton). The Mini App lives in
`amber-app`, the documentation site in `amber-website`, the emergency refund page in `amber-emergency`.

```powershell
copy .env.example .env          # fill in; secrets never go to git
docker compose up -d            # db, backend, operator, watcher, backup (+ ngrok or Caddy by COMPOSE_PROFILES)
docker compose run --rm backend python -m pytest -q
docker compose run --rm -w /workspace/escrow acton test
```

The docker compose project name is the folder name (it also names the database volume). To keep a stable name,
set `COMPOSE_PROJECT_NAME` in `.env`.
