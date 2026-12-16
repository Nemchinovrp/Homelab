FROM python:3.13.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY exporter.py extended.py .
USER 65534:65534
EXPOSE 9780
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9780/metrics', timeout=3)" || exit 1
CMD ["python", "-u", "exporter.py"]
