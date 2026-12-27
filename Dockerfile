# The recipe Docker follows to build the bot's image.

# Start from a small Linux with Python already installed.
FROM python:3.13-slim

# Show log lines immediately, and don't write .pyc cache files.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install the libraries first. Docker reuses this step when only the code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy in the bot. Your data and API key are deliberately not copied.
COPY ai_review.py dex_scanner.py dex_dashboard.html healthcheck.py ./

# 0.0.0.0 means "reachable from outside the container". compose.yaml then
# limits that to the VM itself, because the dashboard has no password.
CMD ["python", "dex_scanner.py", "--host", "0.0.0.0", "--no-browser"]
