FROM python:3.12-slim AS build
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends git
COPY requirements.lock .
RUN --mount=type=secret,id=ca_bundle,target=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir --prefix=/install -r requirements.lock

FROM python:3.12-slim
WORKDIR /app
COPY --from=build /install /usr/local
COPY --chown=10001:10001 .jobnavigator/backend/ backend/
COPY --chown=10001:10001 .jobnavigator/LICENSE LICENSE.JobNavigator
COPY --chown=10001:10001 job_agent/ job_agent/
ENV PYTHON_DOTENV_DISABLED=1 MT_STRICT=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
CMD ["python", "-m", "uvicorn", "job_agent.main:app", "--host", "0.0.0.0", "--port", "8000"]
