FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libssl-dev \
 && pip install --no-cache-dir oci-cli \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY oracle_vps.py entrypoint.sh ./
RUN chmod +x entrypoint.sh

ENTRYPOINT ["./entrypoint.sh"]
