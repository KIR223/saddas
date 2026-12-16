FROM node:22-bookworm-slim

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    MAX_PYTHON=/opt/max-venv/bin/python \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:99

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates novnc openbox python3-venv util-linux websockify x11-utils x11vnc xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/max-schedule
COPY max-schedule/package.json max-schedule/package-lock.json ./
RUN npm ci --omit=dev \
    && npx playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o node -g node /state

COPY max-schedule/requirements.txt ./
RUN python3 -m venv /opt/max-venv \
    && /opt/max-venv/bin/pip install --no-cache-dir -r requirements.txt

COPY max-schedule/watch.mjs max-schedule/session.mjs max-schedule/service.py max-schedule/extract.py max-schedule/plan.py ./
COPY backend/app/migrations /app/backend/app/migrations
COPY --chmod=755 max-schedule/docker-entrypoint.sh /usr/local/bin/max-schedule

COPY --chmod=755 max-schedule/docker-console.sh /usr/local/bin/max-console

USER node
ENTRYPOINT ["/usr/local/bin/max-schedule"]
