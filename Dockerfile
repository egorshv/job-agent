FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src:/app/vendor
# ops/build supplies the hash-checked production dependencies from uv.lock.
COPY --chown=1000:1000 vendor/ vendor/
COPY --chown=1000:1000 docs/ docs/
COPY --chown=1000:1000 config/ config/
COPY --chown=1000:1000 migrations/ migrations/
COPY --chown=1000:1000 src/ src/
COPY --chown=1000:1000 ops/ ops/
USER 1000:1000
CMD ["python", "-m", "search_engine", "api"]
