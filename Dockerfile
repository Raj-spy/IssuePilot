FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Mount ./workspace to persist the database and dry-run patches.
ENTRYPOINT ["python", "-m", "issuepilot"]
CMD ["status"]
