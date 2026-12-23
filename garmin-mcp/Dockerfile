# python:3.12-slim, fixed to one exact image so that every build is the same.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src

WORKDIR /app
COPY requirements.txt .
# --require-hashes: a package that was changed after it was tested is refused.
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt \
    && python -m compileall -q /usr/local/lib/python3.12/site-packages

COPY src/ src/

RUN useradd --no-create-home --shell /usr/sbin/nologin --uid 10001 app
USER 10001

CMD ["python", "-m", "garmin_mcp.app"]
