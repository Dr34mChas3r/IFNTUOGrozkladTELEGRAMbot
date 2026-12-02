FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --uid 10001 app

COPY bot_global.py image_gen.py storage_postgres.py Roboto-Regular.ttf ./

USER app

CMD ["python", "bot_global.py"]
