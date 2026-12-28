# Build:  docker build -t catalog-verifier .
# Run:    docker run --rm -p 8000:8000 --env-file .env \
#           -v cv_data:/data -e CATALOG_DB_PATH=/data/catalog_verifier.db \
#           catalog-verifier
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
