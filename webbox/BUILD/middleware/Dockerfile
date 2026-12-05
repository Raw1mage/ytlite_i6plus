FROM python:3.12-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends curl ffmpeg unzip ca-certificates && rm -rf /var/lib/apt/lists/*

# Install deno (JavaScript runtime required by modern yt-dlp for YouTube JS challenges).
# Without it yt-dlp warns "No supported JavaScript runtime could be found" and drops formats.
RUN curl -fsSL -o /tmp/deno.zip https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip \
    && unzip -o /tmp/deno.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/deno \
    && rm -f /tmp/deno.zip \
    && deno --version

# Install Python dependencies
COPY webbox/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install headless ytlite_core package into site-packages
COPY pyproject.toml README.md /opt/ytlite_core/
COPY ytlite_core /opt/ytlite_core/ytlite_core
RUN pip install --no-cache-dir --no-deps /opt/ytlite_core

# Copy middleware source code
COPY webbox/src/middleware .

# Expose port
EXPOSE 8080

# Run FastAPI (using Uvicorn)
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
