# Stage 1: Build React Flow Flowchart Studio (Vite)
FROM node:20-alpine AS studio-builder
WORKDIR /ui
COPY flowchart-ui/package.json ./
RUN npm install --no-audit --no-fund
COPY flowchart-ui/ ./
RUN mkdir -p /app/static/studio && npm run build

# Stage 2: Python FastAPI runtime
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
COPY --from=studio-builder /app/static/studio /app/app/static/studio

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
