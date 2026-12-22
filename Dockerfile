# Agent and demo page, one image (002 D4). The compose file picks the command.
# Build from committed files only: deploy/build.sh pipes `git archive` in, so an
# uncommitted .env can never reach the image (002 D7).
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# Dependencies on their own layer: a code change does not reinstall them.
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt

COPY app ./app
# DRILL E1 (002): /healthz answers 500. The tests cannot see it. Reverted right after.
RUN sed -i "s/\.is_up(/.is_upp(/" app/main.py && grep -q "is_upp(" app/main.py
COPY scripts ./scripts
COPY probes/shop_duplicate_return.py ./probes/

# /app/logs: Baldur keeps its control state there, relative to the working directory.
RUN useradd --system --uid 1000 agent && mkdir /data logs && chown agent /data logs
USER agent
ENV AGENT_DATA_DIR=/data

# Last, because it changes with every commit.
ARG GIT_SHA=dev
ENV AGENT_VERSION=$GIT_SHA

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8100"]
