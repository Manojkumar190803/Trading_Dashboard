FROM node:18-bookworm-slim AS frontend
WORKDIR /app/frontend-react
COPY frontend-react/package*.json ./
RUN npm install
COPY frontend-react/ ./

FROM python:3.11-slim-bookworm

LABEL maintainer="Trading Strategy"
LABEL description="Trading Strategy Platform"

# Set timezone
ENV TZ=Asia/Kolkata
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# Set Python environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=frontend /usr/local/bin/node /usr/local/bin/node
COPY --from=frontend /app/frontend-react /app/frontend-react

# Copy and install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY run_strategy.py .
COPY strategy_daemon.py .
COPY export_dashboard_data.py .
COPY api_server.py .
COPY core ./core
COPY strategies ./strategies
COPY scripts ./scripts
COPY pytest.ini .
COPY .env.example .env.example
COPY container_supervisor.py .

# Create necessary directories (logs will be mounted as volume)
RUN mkdir -p logs data

# Environment defaults
ENV STRATEGY=ema21
ENV MODE=live
ENV SCRIPT="NIFTY BANKNIFTY"

EXPOSE 3000 4000 5003
CMD ["python3", "container_supervisor.py"]
