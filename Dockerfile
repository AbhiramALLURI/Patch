FROM python:3.12-slim
RUN pip install --no-cache-dir 'fastapi>=0.115,<1' 'httpx>=0.28,<1'
USER 65534:65534
