FROM docker.io/library/python:3.12-slim
ENV PYTHONUNBUFFERED=1 STATE_DIR=/data
WORKDIR /app
COPY monitor.py /app/monitor.py
RUN useradd -u 10001 -m app && mkdir -p /data && chown app /data
USER app
VOLUME /data
CMD ["python", "/app/monitor.py"]
