"""deploy/server/check.sh and secrets.sh (003 D2, D3, D7).

The scripts run as they are, from a copy of deploy/. ``docker`` and ``fallocate`` are
small programs put first on PATH, so that the script's own ``timeout`` is the real one;
``aws`` is a shell function. Not the real Docker or AWS: the seven failures on the real
server are in docs/drills/SERVER.md.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml  # comes with langchain-core

from tests.integration.test_update_script import BASH

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
needs_bash = pytest.mark.skipif(BASH is None, reason="no bash")

# --- check.sh ---------------------------------------------------------------------

NAMES = ["disk", "db", "redis", "worker", "worker_external"]
# Celery's own lines: one worker, then the other, then the count.
MAIN_ANSWERS = "->  main@4f1c: OK\n        pong\n"
EXTERNAL_ANSWERS = "->  external@9a2b: OK\n        pong\n"

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >>"$STATE/calls"
if [ "$1 $2" = "compose ps" ]; then
  [ "$HANGS" != docker ] || sleep 8 # slow, and then the ping hangs
  printf '%s\n' $UP; exit
fi
service="$4" # compose exec -T <service> timeout <seconds> <command...>
[[ " $UP " == *" $service "* ]] || { echo "service \"$service\" is not running" >&2; exit 1; }
[[ "$HANGS" != "$service" && "$HANGS:$service" != docker:shop ]] || exec sleep 60
case "$7" in
psql) [ "$DB" = ok ] || { echo "PANIC: could not write to file s3cret" >&2; exit 2; } ;;
redis-cli) printf '%s\n' "$REDIS" ;; # ends with 0 also when Redis refuses
celery) printf '%s' "$PONGS"; [ -n "$PONGS" ] ;;
esac
"""
FAKE_FALLOCATE = r"""#!/usr/bin/env bash
[ ! -e "$3" ] || echo "left behind" >>"$STATE/calls"
echo "fallocate $1 $2" >>"$STATE/calls"
[ "$HANGS" != disk ] || exec sleep 60
[ "$DISK" = ok ] || { : >"$3"; echo "fallocate: No space left on device" >&2; exit 1; }
: >"$3"
"""


@pytest.fixture
def check(tmp_path):
    """Run check.sh once in a world where all is well except what is given."""
    state, programs = tmp_path / "state", tmp_path / "bin"
    for folder in (state, programs, tmp_path / "server"):
        folder.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("fallocate", FAKE_FALLOCATE)):
        (programs / name).write_text(body, newline="\n")
        (programs / name).chmod(0o755)
    disk_file = tmp_path / "check-file"
    (tmp_path / ".env").write_text(f"SITE_ADDRESS=x\nSTATUS_DIR='{(tmp_path / 'status').as_posix()}'\n", newline="\n")

    def run(limit: int | None = None, **world):
        source = (DEPLOY / "server/check.sh").read_text("utf-8")
        source, n = re.subn(r"^DISK_FILE=.*$", f"DISK_FILE='{disk_file.as_posix()}'", source, flags=re.M)
        assert n == 1
        if limit:
            source, n = re.subn(r"^LIMIT_SECONDS=\d+", f"LIMIT_SECONDS={limit}", source, flags=re.M)
            assert n == 1
        (tmp_path / "server/check.sh").write_text(source, newline="\n")
        (state / "calls").write_text("")
        started = time.monotonic()
        done = subprocess.run(
            [BASH, "-c", 'PATH="$(cd "$1" && pwd):$PATH"; exec bash "$2"', "-",
             programs.as_posix(), (tmp_path / "server/check.sh").as_posix()],
            env={
                **os.environ,
                "STATE": state.as_posix(),
                "UP": "db redis shop worker worker_external web",
                "HANGS": "",
                "DISK": "ok",
                "DB": "ok",
                "REDIS": "OK",
                "PONGS": MAIN_ANSWERS + EXTERNAL_ANSWERS,
                **world,
            },
            capture_output=True, text=True, encoding="utf-8", timeout=50,
        )  # fmt: skip
        seconds = time.monotonic() - started
        file = tmp_path / "status/status.json"
        text = file.read_text("utf-8") if file.exists() else ""
        said = json.loads(text) if text else {}
        return SimpleNamespace(
            code=done.returncode, journal=done.stderr, text=text, said=said,
            failed=[k for k, v in said.get("checks", {}).items() if v != "ok"],
            calls=(state / "calls").read_text().splitlines(), folder=tmp_path, disk_file=disk_file,
            seconds=seconds,
        )  # fmt: skip

    return run


@needs_bash
def test_check_all_well_writes_a_time_and_five_names_and_nothing_else(check):
    r = check()
    assert r.code == 0, r.journal
    assert r.said == {"checked_at": r.said["checked_at"], "checks": dict.fromkeys(NAMES, "ok")}
    age = datetime.now(timezone.utc) - datetime.fromisoformat(r.said["checked_at"])
    assert timedelta(seconds=-1) <= age < timedelta(seconds=50)
    assert [p.name for p in (r.folder / "status").iterdir()] == ["status.json"]  # no half file
    assert not r.disk_file.exists()
    assert "fallocate -l 16777216" in r.calls  # one WAL file
    # every command in a container also has a limit in there, shorter than the one outside
    inside = [c for c in r.calls if " exec " in c]
    assert len(inside) == 3
    # (the ping's is less by what the question before it took)
    limits = [int(re.search(r"exec -T \w+ timeout (\d+) ", c)[1]) for c in inside]
    assert max(limits) == 25 and min(limits) >= 15


@needs_bash
@pytest.mark.parametrize(
    ("world", "failed"),
    [
        ({"DISK": "full"}, ["disk"]),
        ({"DB": "full"}, ["db"]),
        ({"REDIS": "MISCONF Errors writing to the AOF file: s3cret"}, ["redis"]),
        ({"REDIS": ""}, ["redis"]),
        ({"PONGS": EXTERNAL_ANSWERS}, ["worker"]),
        ({"PONGS": MAIN_ANSWERS}, ["worker_external"]),
        ({"PONGS": ""}, ["worker", "worker_external"]),
        ({"UP": "redis shop worker worker_external"}, ["db"]),
        ({"UP": ""}, ["db", "redis", "worker", "worker_external"]),  # Docker itself does not answer
    ],
)
def test_check_names_only_what_failed_and_says_why_only_in_the_journal(check, world, failed):
    r = check(**world)
    assert r.failed == failed
    assert set(r.said) == {"checked_at", "checks"}
    assert set(r.said["checks"].values()) <= {"ok", "fail"}
    assert "s3cret" not in r.text
    assert f"failed: {' '.join(failed)}" in r.journal


@needs_bash
@pytest.mark.parametrize(
    ("up", "asked"),
    [
        ("db redis shop worker worker_external", "shop"),
        ("db redis worker worker_external", "worker"),
        ("db redis worker_external", "worker_external"),
    ],
)
def test_check_pings_from_a_container_that_is_up(check, up, asked):
    r = check(UP=up)
    [ping] = [c for c in r.calls if "inspect ping" in c]
    assert f"exec -T {asked} " in ping
    assert r.failed == []  # the pongs decide, not the container that was asked


@needs_bash
@pytest.mark.parametrize(
    ("hangs", "failed"),
    [("db", ["db"]), ("disk", ["disk"]), ("docker", ["worker", "worker_external"])],
)
def test_check_that_gets_no_answer_fails_after_the_limit_and_the_others_still_count(check, hangs, failed):
    r = check(limit=10, HANGS=hangs)
    assert r.failed == failed
    assert r.seconds < 16  # one limit for all of a check, also when it asks Docker twice


@needs_bash
def test_check_that_dies_without_a_word_counts_as_failed(check, tmp_path):
    (tmp_path / "dies.sh").write_text("rm() { exit 0; }\n", newline="\n")  # ends the whole check
    r = check(BASH_ENV=(tmp_path / "dies.sh").as_posix())
    assert r.failed == ["disk"]


@needs_bash
def test_check_removes_a_file_left_behind_before_it_tries_the_disk(check):
    check()
    check_file = check().disk_file
    check_file.write_text("from a run that was killed")
    r = check(DISK="full")
    assert "left behind" not in r.calls
    assert r.failed == ["disk"]
    assert not check_file.exists()


@needs_bash
def test_check_replaces_the_result_of_the_run_before(check):
    assert check(DB="full").failed == ["db"]
    assert check().failed == []


# --- secrets.sh ---------------------------------------------------------------------

SECRET = "T000/B000/s3cretpart"
ADDRESS = f"https://hooks.slack.com/services/{SECRET}"
FAKE_AWS = r"""
docker() { cat >/dev/null; echo '$2a$14$abc/def.ghi'; }
aws() {
  echo "$*" >>"$STATE/calls"
  case "$1 $2" in
  "ssm get-parameters-by-path")
    local type name found=""
    [ "$4" != "$REFUSES" ] || { echo AccessDeniedException >&2; return 254; }
    while read -r type name; do
      [[ "$name" == "$4/"* ]] || continue
      [[ "$*" != *"Values=SecureString"* || "$type" = SecureString ]] || continue
      found+="${found:+$'\t'}$name"
    done <"$STATE/store"
    printf '%s\r\n' "$found" ;;
  "ssm put-parameter") cat "${4#file://}" >>"$STATE/put"; echo >>"$STATE/put" ;;
  "ssm delete-parameter") ;;
  *) echo "unexpected aws $*" >&2; return 1 ;;
  esac
}
"""
STORE = """SecureString /shopping-agent/DEMO_USER
SecureString /shopping-agent/GEMINI_API_KEY
SecureString /shopping-agent-alert/slack_webhook
String /shopping-agent-alert/state
"""


@pytest.fixture
def secrets(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "server").mkdir()
    shutil.copy(DEPLOY / "server/secrets.sh", tmp_path / "server/secrets.sh")
    (tmp_path / "fakes.sh").write_text(FAKE_AWS, newline="\n")

    def run(what, store="", webhook=None, refuses=""):
        (state / "store").write_text(store, newline="\n")
        (state / "calls").write_text("")
        (state / "put").write_text("")
        if webhook is not None:
            (tmp_path / ".env.slack_webhook").write_text(webhook, newline="")
        done = subprocess.run(
            [BASH, (tmp_path / "server/secrets.sh").as_posix(), what],
            env={**os.environ, "BASH_ENV": (tmp_path / "fakes.sh").as_posix(), "STATE": state.as_posix(),
                 "REFUSES": refuses, "GEMINI_API_KEY": "s3cret-gemini"},
            capture_output=True, text=True, encoding="utf-8", timeout=50,
        )  # fmt: skip
        calls = (state / "calls").read_text().splitlines()
        return SimpleNamespace(
            code=done.returncode, stdout=done.stdout, output=done.stdout + done.stderr, calls=calls,
            put=[json.loads(line) for line in (state / "put").read_text().splitlines()],
            deleted=[c.split()[-1] for c in calls if "delete-parameter" in c],
            copy_left=(tmp_path / ".env.put").exists(),
        )  # fmt: skip

    return run


@needs_bash
@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_webhook_stores_the_address_encrypted_and_shows_it_nowhere(secrets, ending):
    r = secrets("webhook", webhook=ADDRESS + ending)
    assert r.code == 0, r.output
    assert r.put == [{"Name": "/shopping-agent-alert/slack_webhook", "Type": "SecureString", "Value": ADDRESS}]
    assert "--overwrite" in r.calls[0]  # a new address, while the server runs
    assert SECRET not in r.output + "".join(r.calls)
    assert not r.copy_left


@needs_bash
@pytest.mark.parametrize(
    "value",
    ["", f"http://hooks.slack.com/services/{SECRET}", f"https://hooks.slack.com.evil.test/{SECRET}", f'{ADDRESS}","x":"'],
)
def test_webhook_refuses_what_is_not_a_slack_address_without_repeating_it(secrets, value):
    r = secrets("webhook", webhook=value)
    assert (r.code, r.put, r.calls) == (1, [], [])
    assert "s3cretpart" not in r.output


@needs_bash
def test_put_is_stopped_by_the_servers_secrets_but_not_by_the_slack_address(secrets):
    alert_only = "".join(line for line in STORE.splitlines(True) if "-alert/" in line)
    r = secrets("put", store=alert_only)
    assert r.code == 0, r.output
    assert len(r.put) == 7
    assert {p["Type"] for p in r.put} == {"SecureString"}
    r = secrets("put", store=STORE)
    assert (r.code, r.put) == (1, [])


@needs_bash
def test_names_and_delete_cover_both_paths_but_not_terraforms_state(secrets):
    expected = ["/shopping-agent/DEMO_USER", "/shopping-agent/GEMINI_API_KEY", "/shopping-agent-alert/slack_webhook"]
    assert secrets("names", store=STORE).stdout.split() == expected
    r = secrets("delete", store=STORE)
    assert (r.code, r.deleted) == (0, expected)


@needs_bash
@pytest.mark.parametrize("path", ["/shopping-agent", "/shopping-agent-alert"])
def test_delete_that_cannot_list_a_path_fails_instead_of_looking_done(secrets, path):
    r = secrets("delete", store=STORE, refuses=path)
    assert r.code != 0
    assert r.deleted == []


# --- the same places in the files of the server ----------------------------------------------


def test_status_folder_is_the_same_for_the_check_the_boot_and_caddy():
    server = DEPLOY / "server"
    folder = re.search(r'STATUS_DIR=([^"]+)"', (server / "make_env.sh").read_text("utf-8"))[1]
    assert re.search(rf"^d {folder} 0755 ", (server / "check.tmpfiles.conf").read_text("utf-8"), re.M)
    caddy = yaml.safe_load((DEPLOY / "compose.yml").read_text("utf-8"))["services"]["caddy"]
    [mount] = [v for v in caddy["volumes"] if v.startswith("${STATUS_DIR")]
    assert mount.endswith("}:/srv/status:ro")
    assert "root * /srv/status\n" in (DEPLOY / "Caddyfile").read_text("utf-8")


def test_redis_container_clears_away_what_the_check_leaves_in_it():
    # Alpine's timeout leaves a finished process at every run, and Redis as process 1 keeps them
    redis = yaml.safe_load((DEPLOY / "compose.yml").read_text("utf-8"))["services"]["redis"]
    assert "alpine" in redis["image"]
    assert redis["init"] is True


def test_every_deploy_script_can_be_executed_after_a_checkout():
    # check.sh was once committed without it, and the server could not start it
    listed = subprocess.run(
        ["git", "ls-files", "-s", "deploy/*.sh"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert any(line.endswith("deploy/server/check.sh") for line in listed)
    assert [line for line in listed if not line.startswith("100755 ")] == []
