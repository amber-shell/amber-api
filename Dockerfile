FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# OPS-01: services do not run as root. Image files are owned by root and read-only - the app user cannot
# change the code inside the container. One-off commands that write to a mounted folder on a Linux server
# (operator_wallet create, alembic revision) must run with `docker compose run --user root ...`.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER app

# First Alembic brings the database to the latest schema version (applies missing migrations),
# then the server starts. If a migration fails, the server does not start: better not to run
# than to run against a wrong database.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
