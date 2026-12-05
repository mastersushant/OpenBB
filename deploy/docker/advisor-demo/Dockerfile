# Advisor UX demo backend: synthetic data and the sidebar agent (#1489), which
# calls the owner's LiteLLM proxy with stdlib urllib. No DB; the only secret
# (the LiteLLM key) is file-mounted at run time, never baked in.
# Build context: deploy/docker/advisor-demo (this directory only).
FROM python:3.12-slim

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_INPUT=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir fastapi==0.115.12 uvicorn==0.34.3 \
    && groupadd --gid 1000 demo \
    && useradd --uid 1000 --gid 1000 --no-create-home demo

WORKDIR /app
COPY advisor_demo /app/advisor_demo
USER demo
EXPOSE 6130
CMD ["python", "-m", "uvicorn", "advisor_demo.app:app", "--host", "0.0.0.0", "--port", "6130"]
