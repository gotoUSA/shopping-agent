""".github/workflows/deploy.yml: what a push may and may not do (002 D8)."""

from __future__ import annotations

from pathlib import Path

import yaml  # comes with langchain-core

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text("utf-8"))


def test_deploy_touches_aws_only_in_the_job_that_the_switch_turns_on():
    jobs = load("deploy.yml")["jobs"]
    assert jobs["deploy"]["if"] == "vars.DEPLOY_ENABLED == 'true'"
    # without id-token a job cannot get AWS credentials at all
    assert [name for name, job in jobs.items() if job.get("permissions", {}).get("id-token")] == ["deploy"]


def test_deploy_runs_one_at_a_time_and_only_after_the_tests():
    workflow = load("deploy.yml")
    assert workflow["concurrency"] == {"group": "deploy", "cancel-in-progress": False}
    jobs = workflow["jobs"]
    assert jobs["test"]["uses"] == "./.github/workflows/ci.yml"
    assert (jobs["image"]["needs"], jobs["deploy"]["needs"]) == ("test", "image")
    # "on" is read as the boolean True; the tests must not run a second time on their own
    assert set(load("ci.yml")[True]) == {"workflow_call", "pull_request"}
