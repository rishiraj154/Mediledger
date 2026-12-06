FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn>=22.0

COPY backend/ ./backend/
COPY sensors/ ./sensors/
COPY blockchain/artifacts/ ./blockchain/artifacts/
COPY blockchain/deployed.json ./blockchain/deployed.json

WORKDIR /app/backend
EXPOSE 5000
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:5000", "app:app"]
