FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Europe/Madrid
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY oddsbot ./oddsbot
COPY config.yaml .

# fixed UID so the host folder ./data can be given to it: chown -R 1000:1000 data
RUN useradd -m -u 1000 bot && mkdir -p /app/data && chown -R bot /app
USER bot

CMD ["python", "-m", "oddsbot", "run"]
