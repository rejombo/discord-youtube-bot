FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    curl \
    unzip \
    ca-certificates \
    && curl -fsSL -o /tmp/warp-plus.zip https://github.com/bepass-org/warp-plus/releases/download/v1.2.6/warp-plus_linux-amd64.zip \
    && unzip -o /tmp/warp-plus.zip warp-plus -d /usr/local/bin \
    && chmod +x /usr/local/bin/warp-plus \
    && rm -f /tmp/warp-plus.zip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "bot.py"]
