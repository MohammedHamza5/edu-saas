# Production Worker Container for EdSentre Universal Exam PDF Importer (Render / Railway)
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    PACING_MODE=safe

# Copy minimal packaging and core worker source
COPY pyproject.toml ./
COPY core ./core
COPY services ./services
COPY run_worker.py ./

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

EXPOSE 8080

CMD ["python", "run_worker.py"]
