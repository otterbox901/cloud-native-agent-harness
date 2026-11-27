# syntax=docker/dockerfile:1
FROM python:3.12-slim
ARG TARGETARCH=amd64
ADD --chmod=755 https://dl.k8s.io/release/v1.34.1/bin/linux/${TARGETARCH}/kubectl /usr/local/bin/kubectl
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY harness.py .
ENV HOME=/tmp
USER 1000
ENTRYPOINT ["python", "-u", "harness.py"]
