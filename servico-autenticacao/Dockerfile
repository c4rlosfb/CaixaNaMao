FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# asyncpg/bcrypt publicam wheels: não há necessidade de gcc/libpq-dev na imagem.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8001

# Migrations e seed são idempotentes e rodam antes do worker. Para pular
# (ex.: job de migration separado), defina RUN_MIGRATIONS=false / RUN_SEED_AUTH=false.
CMD ["sh", "-c", "set -e; if [ \"${RUN_MIGRATIONS:-true}\" != \"false\" ]; then alembic upgrade head; fi; if [ \"${RUN_SEED_AUTH:-true}\" != \"false\" ]; then python -m app.seed; fi; exec uvicorn app.main:app --host 0.0.0.0 --port 8001"]
