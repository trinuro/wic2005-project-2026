FROM python:3.12-slim-bookworm

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.env/bin:$PATH"
RUN apt-get update && apt-get install -y --no-install-recommends \
    ethtool hping3 iproute2 iputils-ping nftables openvswitch-common util-linux \
    && rm -rf /var/lib/apt/lists/*

# pyang installs the two RFC 6991 modules in the virtualenv's share/yang tree.
COPY requirements.txt .
RUN python -m venv .env && .env/bin/python -m pip install --no-cache-dir -r requirements.txt
COPY YANG/ YANG/
COPY config/ config/
COPY *.py ./
COPY tests/ tests/
COPY docs/evidence/c4/openapi.json docs/evidence/c4/openapi.json
RUN cp config/intent.yaml.example config/intent.yaml && python main.py --verify
CMD ["python", "api.py"]
