"""deploy/remote_update.sh, deploy/server/make_env.sh and restore.sh (002 D7, D8, D10).

The scripts run as they are; ``aws`` and ``sleep`` are shell functions loaded through
BASH_ENV. Not the real AWS. The whole server, with a fake S3 and Parameter Store, was
run once by hand: 002 "구현 기록", step 4.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.test_update_script import BASH

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash")

FAKES = r"""
docker() {
  echo "docker $*" >>"$STATE/calls"
  [[ -z "$DOCKER_FAILS_AT" || "$*" != *"$DOCKER_FAILS_AT"* ]]
}
mktemp() { echo "$STATE/dump"; }
sleep() { SECONDS=$((SECONDS + $1)); }
aws() {
  echo "$*" >>"$STATE/calls"
  case "$1 $2" in
  "ec2 describe-instances") printf '%s\n' "$INSTANCES" ;;
  "ssm send-command") echo command-1 ;;
  "ssm get-command-invocation")
    case "$*" in
    *"--query Status "*)
      local n; n=$(($(cat "$STATE/asked") + 1)); echo "$n" >"$STATE/asked"
      set -- $STATUSES
      [ "$n" -le "$#" ] || n=$#
      [ "${!n}" != missing ] || { echo InvocationDoesNotExist >&2; return 254; }
      echo "${!n}" ;;
    *StandardOutputContent*) echo "what update.sh said" ;;
    *StandardErrorContent*) echo "" ;;
    *ResponseCode*) echo 1 ;;
    esac ;;
  "ssm get-parameters-by-path") cat "$STATE/parameters" ;;
  "s3 cp") echo dump >"${!#}" ;;
  *) echo "unexpected aws $*" >&2; return 1 ;;
  esac
}
"""


@pytest.fixture
def script(tmp_path):
    """Run one of the scripts from a copy of deploy/; returns how it ended."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "asked").write_text("0\n")
    (state / "calls").write_text("")
    (tmp_path / "fakes.sh").write_text(FAKES, newline="\n")
    (tmp_path / "server").mkdir()
    for name in ("remote_update.sh", "server/make_env.sh", "server/restore.sh", "server/set_demo_password.sh", "server/set_shop_passwords.py"):
        shutil.copy(DEPLOY / name, tmp_path / name)

    def run(name, *args, parameters="", **world):
        (state / "parameters").write_text(parameters, newline="\n")
        done = subprocess.run(
            [BASH, (tmp_path / name).as_posix(), *args],
            env={
                **os.environ,
                "BASH_ENV": (tmp_path / "fakes.sh").as_posix(),
                "STATE": state.as_posix(),
                "SEEDED": (state / "seeded").as_posix(),
                "BUCKET": "bucket",
                "DOCKER_FAILS_AT": "",
                "CONF": (tmp_path / "server.conf").as_posix(),
                **world,
            },
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )  # fmt: skip
        env_file = tmp_path / ".env"
        return SimpleNamespace(
            code=done.returncode,
            output=done.stdout + done.stderr,
            calls=(state / "calls").read_text().splitlines(),
            env=env_file.read_text() if env_file.exists() else None,
            leftovers=sorted(p.name for p in tmp_path.glob(".env.*")),
            folder=tmp_path,
        )

    return run


# --- remote_update.sh ---------------------------------------------------------


@pytest.mark.parametrize(
    ("statuses", "code"),
    [
        ("missing Pending InProgress Success", 0),
        ("InProgress Failed", 1),  # update.sh went back to the old version, or could not
        ("Delayed TimedOut", 1),
        ("Pending Cancelled", 1),
        ("InProgress", 1),  # never ends: gives up by itself
        ("missing", 1),
    ],
)
def test_remote_update_is_green_only_when_the_server_says_success(script, statuses, code):
    r = script("remote_update.sh", "0123456789ab", INSTANCES="i-0abc", STATUSES=statuses)
    assert r.code == code, r.output
    [sent] = [c for c in r.calls if c.startswith("ssm send-command")]
    assert "--document-name shopping-agent-deploy" in sent
    assert "--instance-ids i-0abc" in sent
    assert "tag=0123456789ab" in sent
    if statuses != "missing":
        assert "what update.sh said" in r.output


@pytest.mark.parametrize("instances", ["", "None", "i-0abc\ti-0def"])
def test_remote_update_without_exactly_one_server_sends_nothing(script, instances):
    r = script("remote_update.sh", "0123456789ab", INSTANCES=instances, STATUSES="Success")
    assert r.code == 1
    assert not [c for c in r.calls if "send-command" in c]


# --- make_env.sh ----------------------------------------------------------------

SECRETS = {
    "DEMO_USER": "demo",
    "DEMO_PASSWORD_HASH": "$2a$14$abc/def.ghi",
    "DEMO_SHOP_PASSWORD": "s3cret-shop=",
    "GEMINI_API_KEY": "s3cret-gemini",
    "POSTGRES_PASSWORD": "s3cret-postgres=",
    "DJANGO_SECRET_KEY": "s3cret-django=",
    "ENCRYPTION_KEY": "s3cret-encryption=",
}
CONF = """PARAMETER_PATH=/shopping-agent
SITE_ADDRESS=shop.example
AGENT_IMAGE=registry.test/agent
FIRST_AGENT_TAG=first0000000
SHOP_TAG=shop00000000
"""


def store(**changes: str | None) -> str:
    values = {k: v for k, v in {**SECRETS, **changes}.items() if v is not None}
    return "".join(f"/shopping-agent/{k}\t{v}\n" for k, v in values.items())


def read_env(text: str) -> dict[str, str]:
    return {k: v.strip("'") for k, v in (line.split("=", 1) for line in text.splitlines())}


def make_env(script, parameters):
    folder = script("remote_update.sh").folder  # only to get at the folder
    (folder / "server.conf").write_text(CONF, newline="\n")
    return script("server/make_env.sh", parameters=parameters)


def test_make_env_writes_every_name_compose_needs_and_prints_no_value(script):
    r = make_env(script, store())
    assert r.code == 0, r.output
    env = read_env(r.env)
    assert SECRETS.items() <= env.items()
    assert env["AGENT_TAG"] == "first0000000"
    # the names the local run fills in by hand, minus the models, which have defaults
    example = {line.split("=")[0] for line in (DEPLOY / "env.example").read_text("utf-8").splitlines() if line[:1].isupper()}
    assert set(env) == example - {"AGENT_MODEL", "AGENT_FALLBACK_MODEL"}
    assert not [v for k, v in SECRETS.items() if k != "DEMO_USER" and v in r.output]
    assert "--with-decryption" in r.calls[-1]


def test_make_env_again_keeps_the_deployed_version_and_takes_the_new_secret(script):
    first = make_env(script, store())
    (first.folder / ".env").write_text(first.env.replace("first0000000", "deployed0000"), newline="\n")
    env = read_env(script("server/make_env.sh", parameters=store(GEMINI_API_KEY="another")).env)
    assert (env["AGENT_TAG"], env["GEMINI_API_KEY"]) == ("deployed0000", "another")


@pytest.mark.parametrize("bad", [None, "it's"])
def test_make_env_missing_or_unusable_secret_leaves_the_old_file(script, bad):
    before = make_env(script, store()).env
    r = script("server/make_env.sh", parameters=store(POSTGRES_PASSWORD=bad))
    assert r.code == 1
    assert "POSTGRES_PASSWORD" in r.output
    assert "it's" not in r.output
    assert (r.env, r.leftovers) == (before, [])


@pytest.mark.skipif(os.name == "nt", reason="no file modes on Windows")
def test_make_env_file_is_readable_by_its_owner_only(script):
    r = make_env(script, store())
    assert (r.folder / ".env").stat().st_mode & 0o777 == 0o600


# --- restore.sh -----------------------------------------------------------------

DROP_LIVE = "dropdb -U shopping_user --if-exists --force shopping_db"


def restore(script, **world):
    make_env(script, store())
    r = script("server/restore.sh", "seed/shop.dump", parameters=store(), **world)
    r.docker = [c for c in r.calls if c.startswith("docker")]
    r.seeded = (r.folder / "state" / "seeded").exists()
    return r


@pytest.mark.parametrize("fails_at", ["pg_restore", "DEMO_SHOP_PASSWORD"])
def test_restore_that_fails_leaves_the_live_database_and_the_site_alone(script, fails_at):
    # a dump that is cut off, or one without the demo account
    r = restore(script, DOCKER_FAILS_AT=fails_at)
    assert r.code != 0
    assert not [c for c in r.docker if c.endswith(DROP_LIVE) or " stop " in c]
    assert not r.seeded


def test_restore_sets_the_password_in_the_new_database_before_the_site_starts(script):
    r = restore(script)
    assert r.code == 0, r.output

    def at(text):
        [i] = [i for i, c in enumerate(r.docker) if text in c]
        return i

    start = max(i for i, c in enumerate(r.docker) if c.endswith("up -d"))
    assert at("pg_restore") < at("DATABASE_NAME=shopping_db_new") < at(" stop web") < at("RENAME TO shopping_db") < start
    assert r.seeded  # bootstrap.sh will not load the seed over it
    assert SECRETS["DEMO_SHOP_PASSWORD"] not in " ".join(r.calls)
