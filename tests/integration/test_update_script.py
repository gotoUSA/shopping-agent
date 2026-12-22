"""deploy/update.sh: replace, wait, go back (002 D9).

The script runs as it is. Only ``docker``, ``curl`` and ``sleep`` are shell
functions here, loaded through BASH_ENV: they record what was asked, answer for
the version that is "running", and let the 60 seconds pass without waiting.
The body ``curl`` returns is what the demo page's own /healthz answers, so a
change in its format fails here. Real containers: docs/drills/E1_E2_E6_local.md.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.helpers import demo_web_health

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "update.sh"

FAKES = r"""
docker() {
  case "$1 $2" in
  "image inspect") [[ " $LOCAL_IMAGES " == *" $3 "* ]] ;;
  "pull -q") echo "pull $3" >>"$STATE/calls"; [[ " $REGISTRY_IMAGES " == *" $3 "* ]] ;;
  "compose up")
    shift 2
    echo "up $AGENT_TAG at=$SECONDS env=$(sed -n 's/^AGENT_TAG=//p' .env) args=$*" >>"$STATE/calls"
    [ "$AGENT_TAG" != "$CANNOT_START" ] || return 1
    echo "$AGENT_TAG" >"$STATE/running"
    echo "$SECONDS" >"$STATE/since"
    ;;
  *) echo "unexpected docker $*" >>"$STATE/calls"; return 1 ;;
  esac
}
curl() {
  echo "$*" >"$STATE/curl"
  local running since limit
  running="$(cat "$STATE/running")"
  since="$(cat "$STATE/since")"
  [ "$INTERRUPT_WHILE" != "$running" ] || kill -TERM $$
  # This runs in a subshell, so the time an answer takes is passed on in a file.
  limit="$(sed 's/.*--max-time \([0-9]*\).*/\1/' "$STATE/curl")"
  if [ "$ANSWER_TAKES" -gt "$limit" ]; then
    echo "$limit" >"$STATE/took"
    printf ' 000'
    return 28
  fi
  echo "$ANSWER_TAKES" >"$STATE/took"
  if [[ " $HEALTHY " != *" $running "* ]] || [ $((SECONDS + ANSWER_TAKES - since)) -lt "$READY_AFTER" ]; then
    printf '{"status":"unavailable"} 503'
    return
  fi
  sed -e "s/@WEB@/${STUCK_WEB:-$running}/" -e "s/@AGENT@/${STUCK_AGENT:-$running}/" "$STATE/body" | tr -d '\n'
  printf ' 200'
}
sleep() { SECONDS=$((SECONDS + $1 + $(cat "$STATE/took"))); }
sed() {
  # The redirect has already made the file: this is the mode it was created with.
  [ ! -e .env.next ] || stat -c %a .env.next >"$STATE/mode"
  command sed "$@"
}
"""

ENV_FILE = """AGENT_IMAGE=registry.test/agent
AGENT_TAG={tag}
SITE_ADDRESS={site}
DEMO_PASSWORD_HASH='$2a$14$abc/def&ghi'
"""


def find_bash() -> str | None:
    if sys.platform != "win32":
        return shutil.which("bash")
    # On Windows a plain "bash" can be WSL's, which does not get this environment.
    git = shutil.which("git")
    folders = Path(git).parents if git else []
    return next((str(f / "bin/bash.exe") for f in folders if (f / "bin/bash.exe").exists()), None)


BASH = find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash")


@pytest.fixture
async def update(tmp_path, monkeypatch):
    """Run update.sh with ``old`` running; returns what happened."""
    agent = httpx.Response(200, json={"status": "ok", "version": "@AGENT@", "shop": "ok"})
    page, _ = await demo_web_health(monkeypatch, "@WEB@", agent)
    state = tmp_path / "state"
    state.mkdir()
    (state / "body").write_bytes(page.content)
    (state / "running").write_text("old\n")
    (state / "since").write_text("-1000\n")
    (state / "calls").write_text("")
    (tmp_path / "fakes.sh").write_text(FAKES, newline="\n")
    shutil.copy(SCRIPT, tmp_path / "update.sh")

    def run(tag="new", *, env_tag="old", site="localhost", **world):
        (tmp_path / ".env").write_text(ENV_FILE.format(tag=env_tag, site=site), newline="\n")
        env = {
            **os.environ,
            "BASH_ENV": (tmp_path / "fakes.sh").as_posix(),
            "STATE": state.as_posix(),
            "LOCAL_IMAGES": "registry.test/agent:new",
            "REGISTRY_IMAGES": "",
            "HEALTHY": "old new",
            "READY_AFTER": "2",
            "CANNOT_START": "",
            "ANSWER_TAKES": "0",
            "INTERRUPT_WHILE": "",
            **world,
        }
        env.pop("HEALTH_TIMEOUT_SECONDS", None)  # the script's own 60 seconds
        done = subprocess.run(
            [BASH, (tmp_path / "update.sh").as_posix(), tag],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
        )  # fmt: skip
        calls = (state / "calls").read_text().splitlines()
        return SimpleNamespace(
            code=done.returncode,
            output=done.stdout + done.stderr,
            calls=calls,
            ups=[re.match(r"up (\S+) at=(\d+) env=(\S*) args=(.*)", c).groups() for c in calls if c.startswith("up")],
            running=(state / "running").read_text().strip(),
            env_file=(tmp_path / ".env").read_text(),
            curl=(state / "curl").read_text() if (state / "curl").exists() else "",
            mode=(state / "mode").read_text().strip() if (state / "mode").exists() else "",
        )

    return run


def test_update_healthy_version_stays_and_only_the_tag_in_env_changes(update):
    r = update()
    assert (r.code, r.running) == (0, "new"), r.output
    assert r.env_file == ENV_FILE.format(tag="new", site="localhost")
    # .env still named the old version while the new one was starting
    [(tag, _, env_then, args)] = r.ups
    assert (tag, env_then) == ("new", "old")
    assert args.split() == ["-d", "--no-deps", "--quiet-pull", "agent", "web"]


def test_update_version_that_never_gets_healthy_goes_back_after_60_seconds(update):
    r = update(HEALTHY="old")
    assert (r.code, r.running) == (1, "old"), r.output
    assert [up[0] for up in r.ups] == ["new", "old"]
    assert 60 <= int(r.ups[1][1]) - int(r.ups[0][1]) <= 70
    assert r.env_file == ENV_FILE.format(tag="old", site="localhost")


@pytest.mark.parametrize(("ready_after", "code", "running"), [("45", 0, "new"), ("75", 2, "old")])
def test_update_slow_start_counts_only_within_the_limit(update, ready_after, code, running):
    # Both versions need the same time here, so past the limit going back fails too.
    r = update(READY_AFTER=ready_after)
    assert (r.code, r.running) == (code, running), r.output


def test_update_answer_that_arrives_after_the_limit_does_not_count(update):
    # Asked at second 56, answered at 63: healthy by then, but too late.
    r = update(READY_AFTER="59", ANSWER_TAKES="7")
    assert (r.code, r.running) == (2, "old"), r.output


def test_update_stopped_while_waiting_goes_back(update):
    # e.g. a deploy job that is cancelled or runs into its own time limit
    r = update(HEALTHY="old", INTERRUPT_WHILE="new")
    assert (r.code, r.running) == (1, "old"), r.output
    assert r.env_file == ENV_FILE.format(tag="old", site="localhost")


@pytest.mark.skipif(sys.platform == "win32", reason="no file modes on Windows")
def test_update_copy_of_the_secrets_is_never_readable_by_others(update):
    old_umask = os.umask(0o022)
    try:
        r = update()
    finally:
        os.umask(old_umask)
    assert (r.code, r.mode) == (0, "600"), r.output


@pytest.mark.parametrize("stuck", ["STUCK_WEB", "STUCK_AGENT"])
def test_update_one_container_still_answering_with_the_old_version_is_not_healthy(update, stuck):
    r = update(**{stuck: "old"})
    assert (r.code, r.running) == (1, "old"), r.output


def test_update_nothing_healthy_exits_2_and_keeps_the_old_tag(update):
    r = update(HEALTHY="")
    assert (r.code, r.running) == (2, "old"), r.output
    assert r.env_file == ENV_FILE.format(tag="old", site="localhost")


def test_update_container_that_cannot_start_goes_back_without_waiting(update):
    r = update(CANNOT_START="new")
    assert (r.code, r.running) == (1, "old"), r.output
    assert int(r.ups[1][1]) - int(r.ups[0][1]) < 10


def test_update_image_that_cannot_be_fetched_touches_nothing(update):
    r = update(LOCAL_IMAGES="")
    assert (r.code, r.running) == (1, "old"), r.output
    assert r.calls == ["pull registry.test/agent:new"]


def test_update_image_only_in_the_registry_is_fetched_before_the_old_one_stops(update):
    r = update(LOCAL_IMAGES="", REGISTRY_IMAGES="registry.test/agent:new")
    assert (r.code, r.running) == (0, "new"), r.output
    assert [c.split()[0] for c in r.calls] == ["pull", "up"]


def test_update_without_a_version_to_go_back_to_refuses(update):
    r = update(env_tag="")
    assert (r.code, r.calls) == (2, []), r.output


@pytest.mark.parametrize(("site", "skips_check"), [("localhost", True), ("shop.example", False), ('"shop.example"', False)])
def test_update_certificate_is_checked_except_on_localhost(update, site, skips_check):
    r = update(site=site)
    assert r.code == 0, r.output
    # compose accepts a quoted value too, so the script has to
    assert f"https://{site.strip('"')}/healthz" in r.curl
    assert ("-k" in r.curl.split()) is skips_check


@pytest.mark.skipif(shutil.which("flock") is None, reason="no flock on Windows")
def test_update_while_another_one_runs_touches_nothing(update, tmp_path):
    with subprocess.Popen(["flock", str(tmp_path / ".update.lock"), "sh", "-c", "echo held; read _"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as other:  # fmt: skip
        assert other.stdout.readline() == "held\n"
        r = update()
        other.communicate("\n")
    assert (r.code, r.running, r.calls) == (1, "old", []), r.output
    assert update().code == 0  # and it is free again afterwards
