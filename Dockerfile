FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Target-repo tests run here, not on your laptop. Mount ./workspace as a volume to keep clones.
ENTRYPOINT ["python", "-m", "issuepilot"]
CMD ["status"]
