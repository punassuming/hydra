FROM python:3.15-slim

WORKDIR /app

# Fixed Debian packages newer than the base image's.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

# Runs as a fixed non-root identity (the chart's podSecurityContext uses the same UID, and runAsNonRoot needs a
# numeric USER to check). The same UID/GID as the worker images.
ARG HYDRA_UID=10001
ARG HYDRA_GID=10001
RUN groupadd --gid "${HYDRA_GID}" hydra \
    && useradd --uid "${HYDRA_UID}" --gid "${HYDRA_GID}" --no-create-home --shell /usr/sbin/nologin hydra

# uv does the install; the base image's pip and setuptools are then removed, since even current pip vendors an
# old setuptools with a known advisory. Job virtualenvs still get pip from the interpreter's bundled ensurepip.
RUN pip install --no-cache-dir uv==0.14.0 \
    && pip uninstall -y pip setuptools
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --extra full

COPY scheduler /app/scheduler
COPY hydra_common /app/hydra_common

EXPOSE 8000

ENV PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:$PATH"

# /health bypasses auth (see scheduler/utils/auth.py::_is_allowed_path) and
# touches Mongo/Redis, so a failing check means the API is up but can't
# actually serve requests — not just "the process started".
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health', timeout=3).status == 200 else 1)"

USER ${HYDRA_UID}:${HYDRA_GID}

CMD ["uvicorn", "scheduler.main:app", "--host", "0.0.0.0", "--port", "8000"]
