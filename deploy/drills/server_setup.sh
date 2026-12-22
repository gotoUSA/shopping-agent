#!/usr/bin/env bash
# Once on the server, as root: a Python for the drills. Amazon Linux's own is too old.
#
#   deploy/drills/server_setup.sh
#   /opt/drills/bin/python deploy/drills/<script> ...
set -euo pipefail
dnf install -y -q python3.12
python3.12 -m venv /opt/drills
/opt/drills/bin/pip install -q "httpx>=0.29,<1"
/opt/drills/bin/python -c "import httpx; print('ready: /opt/drills/bin/python, httpx', httpx.__version__)"
