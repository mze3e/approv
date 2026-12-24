FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY approv ./approv
RUN pip install --no-cache-dir ".[mcp]" && useradd --create-home approv && mkdir /data && chown approv /data

USER approv
ENV APPROV_DATA=/data
VOLUME /data
EXPOSE 8501
HEALTHCHECK --interval=30s --start-period=60s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"
# The API stays inside the container; only the web page is published.
CMD ["approv", "start", "--host", "0.0.0.0"]
