FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV DATA_DIR=/app/data
RUN mkdir -p /app/data

EXPOSE 8000
CMD ["sh", "-c", "gunicorn server:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:${PORT:-8000}"]
