FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production

WORKDIR /app

COPY cityflow_api/requirements.txt ./cityflow_api/requirements.txt
RUN python -m pip install --no-cache-dir -r ./cityflow_api/requirements.txt

COPY cityflow_api ./cityflow_api
COPY project2.html ./project2.html

USER 10001:10001
EXPOSE 8000

CMD ["python", "-m", "uvicorn", "cityflow_api.app:app", "--host", "0.0.0.0", "--port", "8000"]
