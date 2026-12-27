# Dockerfile  (build context: patient/sentiment-api/)
#
# Local changes from the EKS version:
#   - CPU-only torch: the cluster has no GPU, and the default PyPI torch pulls
#     several GB of CUDA libraries
#   - the model is downloaded at build time and baked into the image, so pods
#     start the same way every time, with no network access needed

# Stage 1: builder
FROM python:3.13-slim AS builder
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.11.0 \
 && pip install --no-cache-dir -r requirements.txt
ENV HF_HOME=/app/hf-cache
RUN python -c "from transformers import pipeline; pipeline('sentiment-analysis', model='distilbert/distilbert-base-uncased-finetuned-sst-2-english')"

# Stage 2: runtime
FROM python:3.13-slim AS runtime
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /app/hf-cache /app/hf-cache
COPY app/ ./app/
ENV HF_HOME=/app/hf-cache HF_HUB_OFFLINE=1
EXPOSE 8000

# once the container is deployed, uvicorn is runned automatically
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
