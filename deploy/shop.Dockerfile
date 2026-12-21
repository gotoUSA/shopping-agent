# The shop's production image (002 G1). The shop's own Dockerfile installs its
# development dependencies too (2.03 GB) and is left alone (process.md section 8).
# deploy/build.sh builds this from the shop's `git archive`.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /code

COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt

# Named one by one: the shop tracks an .env.local, which must stay out.
COPY manage.py gunicorn.conf.py ./
COPY myproject ./myproject
COPY shopping ./shopping

# The shop's logging settings create /code/logs at start.
RUN useradd --system --uid 1000 shop && mkdir logs && chown shop logs
USER shop

CMD ["gunicorn", "myproject.wsgi:application", "-c", "gunicorn.conf.py"]
