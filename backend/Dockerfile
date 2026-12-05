FROM python:3.11-slim

WORKDIR /app

# Install system dependencies:
# - libpq-dev + gcc: required by psycopg2-binary to compile
# - curl: required by Docker HEALTHCHECK
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq-dev gcc curl \
    && rm -rf /var/lib/apt/lists/*

# Copy only requirements first so Docker caches this layer.
# pip install will NOT re-run unless requirements.txt changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application code
COPY . .

EXPOSE 8000

# Run uvicorn directly (NOT python run.py) so there is only one process
# and reload=True from run.py does NOT activate inside the container.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
