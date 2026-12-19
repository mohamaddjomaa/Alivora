FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/alivora
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin alivora \
 && mkdir /data && chown 10001:10001 /data
COPY alembic.ini start.sh ./
COPY app ./app
COPY migrations ./migrations
USER 10001:10001
ENV DATABASE_URL=sqlite:////data/alivora.db PORT=8000
EXPOSE 8000
CMD ["sh", "./start.sh"]
