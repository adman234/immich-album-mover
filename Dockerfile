FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# requirements.txt pins exact versions so Renovate can update them
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
 && (useradd --uid 99 --gid 100 --no-create-home --shell /usr/sbin/nologin mover 2>/dev/null || true) \
 && mkdir -p /data && chown 99:100 /data

COPY app/ /app/
WORKDIR /app
USER 99:100
VOLUME /data

CMD ["python", "-u", "/app/mover.py"]
