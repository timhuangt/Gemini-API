# Use a slim Python 3.12 base image for a smaller footprint
FROM python:3.12-slim

# Set environment variables to optimize Python execution
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Set the working directory in the container
WORKDIR /app

# Install system dependencies (curl-cffi downloads precompiled wheels, but curl is useful for healthcheck)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy pyproject.toml to install package dependencies first (better Docker caching)
COPY pyproject.toml ./

# Create a dummy src folder structure so pip install . can resolve metadata
COPY src/ ./src/

# Install the package itself along with FastAPI and Uvicorn
RUN pip install --root-user-action=ignore --upgrade pip && \
    SETUPTOOLS_SCM_PRETEND_VERSION=1.0.0 pip install --root-user-action=ignore . fastapi uvicorn

# Create a non-root user for running the application
RUN addgroup --system appuser && \
    adduser --system --ingroup appuser --home /app appuser

# Copy the server script and entrypoint
COPY server.py ./
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Create a config directory for cookies and other persistent settings
RUN mkdir -p /app/config && \
    echo '{"cookies": {}}' > /app/config/cookies.json && \
    chown -R appuser:appuser /app

# Expose the port FastAPI will run on
EXPOSE 8000

# Set default env variable for the cookies path
ENV COOKIES_PATH=/app/config/cookies.json

# Entrypoint fixes volume ownership (if started as root) and drops to appuser
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# Start the FastAPI server using Uvicorn (using python -m for robust binary path resolution)
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
