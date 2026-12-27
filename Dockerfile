# One image for the agent's runtime: `python -m ingest` and `python -m worker`
# (the Deployment picks the command). The patient's images live under patient/.
FROM python:3.13-slim

WORKDIR /app
COPY pyproject.toml ./
COPY agent ./agent
COPY ingest ./ingest
COPY worker ./worker
RUN pip install --no-cache-dir . && rm -rf /app/*

# Any non-root user; the Deployments also set runAsNonRoot.
USER 65532:65532
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
