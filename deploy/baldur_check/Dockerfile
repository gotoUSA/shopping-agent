# The Baldur check app and the mock servers, one image (002 D11). Baldur is the
# release on PyPI, unchanged: a defect found here is written down, not patched.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /check
# celery[redis]: Baldur's own extras leave out `packaging`, which a Celery worker on
# a Redis broker needs (docs/drills/, "Baldur에서 찾은 것").
RUN pip install --no-cache-dir "baldur[celery,fastapi,redis]==1.18.0" "celery[redis]==5.7.0"
COPY app.py mock_server.py ./
# /check/logs: Baldur keeps its control state there, relative to the working directory.
RUN useradd --system --create-home --uid 1000 check && mkdir logs && chown check logs
USER check
