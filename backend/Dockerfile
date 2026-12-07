FROM python:3.13-slim AS base
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libpq-dev curl \
    # camoufox (stealth Firefox) runtime libraries + minimal fonts
    libgtk-3-0 libdbus-glib-1-2 libxt6 libasound2 libx11-xcb1 libxcomposite1 \
    libxdamage1 libxrandr2 libxkbcommon0 libpango-1.0-0 libcairo2 libatk1.0-0 \
    libatk-bridge2.0-0 libcups2 libnss3 libnspr4 fonts-liberation \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
# Only the small runtime libraries above are baked in (~50 MB). The 1.3 GB
# Camoufox browser build lives in the `camoufox_data` volume; populate it once
# with:  docker compose --profile init run --rm camoufox-fetch
RUN pip install -r requirements.txt
COPY . .
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]