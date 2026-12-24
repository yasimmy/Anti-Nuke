FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ANTI_NUKE_CONFIG=/run/config/config.json \
    ANTI_NUKE_DB=/data/bot.db

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt

RUN groupadd --system bot \
    && useradd --system --gid bot --home-dir /app bot \
    && mkdir -p /data \
    && chown bot:bot /data

COPY --chown=bot:bot . .

USER bot

CMD ["python", "main.py"]
