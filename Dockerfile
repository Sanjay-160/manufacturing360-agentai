FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config.py main.py ./
COPY agents ./agents
COPY routes ./routes
COPY services ./services
# The app user must own /srv: without HUB_DATABASE_URL the app writes its SQLite file here.
RUN useradd --create-home hub && mkdir -p /data && chown -R hub /srv /data
USER hub
EXPOSE 8080
# Cloud Run / App Service pass the port in $PORT.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
