"""Runs the real shell scripts with a stand-in for gcloud, docker and curl. Nothing reaches Google."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
STUB = Path(__file__).parent / "stubs" / "stub.py"
CLIENT = "123-abc.apps.googleusercontent.com"
CLIENT_SECRET, GARMIN, EMAIL = "client-secret-value", "garmin-key-value", "owner@example.com"
ANSWERS = f"yes\n\n{CLIENT}\n{CLIENT_SECRET}\n{GARMIN}\n{EMAIL}\n"
CALLBACK = "https://garmin-mcp-123456789.asia-southeast1.run.app/auth/callback"
READ_ONLY = re.compile(r"\b(describe|list|get-value)\b")


class Cloud:
    def __init__(self, home):
        self.home = home
        (home / "bin").mkdir()
        for name in ("gcloud", "docker", "curl"):
            shutil.copy(STUB, home / "bin" / name)
            (home / "bin" / name).chmod(0o755)

    def run(self, script, answers="", **env):
        (self.home / "log.jsonl").unlink(missing_ok=True)
        base = {k: v for k, v in os.environ.items() if not k.startswith("CLOUDSDK") and k != "PROJECT"}
        path = f"{self.home / 'bin'}:{base['PATH']}"
        result = subprocess.run(
            ["bash", str(ROOT / script)],
            input=answers,
            capture_output=True,
            text=True,
            timeout=60,
            env=base | {"PATH": path, "STUB_HOME": str(self.home), "RETRY_WAIT": "0"} | env,
        )
        result.output = result.stdout + result.stderr
        return result

    @property
    def commands(self):
        lines = (self.home / "log.jsonl").read_text().splitlines()
        return [f"{c['name']} {' '.join(c['args'])}" for c in map(json.loads, lines)]

    @property
    def state(self):
        return json.loads((self.home / "state.json").read_text())


@pytest.fixture
def cloud(tmp_path):
    return Cloud(tmp_path)


def test_deploy_changes_nothing_until_yes(cloud):
    result = cloud.run("deploy.sh", "no\n")
    assert result.returncode == 1 and "Nothing was changed" in result.output
    assert CALLBACK in result.output, "the redirect address is shown before anything is created"
    assert cloud.commands and all(READ_ONLY.search(c) for c in cloud.commands), cloud.commands


def test_deploy_without_an_answer_changes_nothing(cloud):
    assert cloud.run("deploy.sh", "").returncode == 1
    assert all(READ_ONLY.search(c) for c in cloud.commands)


def test_deploy_stops_when_billing_is_off(cloud):
    result = cloud.run("deploy.sh", ANSWERS, STUB_BILLING="False")
    assert result.returncode == 1 and "never turns billing on" in result.output
    assert all(READ_ONLY.search(c) for c in cloud.commands)


def test_deploy(cloud):
    result = cloud.run("deploy.sh", ANSWERS)
    assert result.returncode == 0, result.output
    secrets = cloud.state["secrets"]
    assert secrets["garmin-mcp-garmin-key"] == [GARMIN]
    assert secrets["garmin-mcp-google-client-secret"] == [CLIENT_SECRET]
    assert secrets["garmin-mcp-allowed-emails"] == [EMAIL]
    assert all(len(secrets[f"garmin-mcp-{k}-key"][0]) >= 32 for k in ("jwt", "storage"))

    everything = "\n".join(cloud.commands)
    for value in (GARMIN, CLIENT_SECRET, *secrets["garmin-mcp-jwt-key"], *secrets["garmin-mcp-storage-key"]):
        assert value not in result.output and value not in everything
    assert "billing accounts" not in everything and "billing projects link" not in everything

    deploy = next(c for c in cloud.commands if c.startswith("gcloud run deploy"))
    for flag in (
        "--region=asia-southeast1",
        "--min-instances=0",
        "--max-instances=1",
        "--allow-unauthenticated",
    ):
        assert flag in deploy
    assert "--set-env-vars" not in deploy, "that would delete settings the owner added"
    roles = [c for c in cloud.commands if "add-iam-policy-binding" in c]
    assert len(roles) == 7
    assert all("secretAccessor" in c or "databases/garmin-mcp" in c for c in roles)


def test_deploy_twice_keeps_everything(cloud):
    assert cloud.run("deploy.sh", ANSWERS).returncode == 0
    before = cloud.state
    result = cloud.run("deploy.sh", "yes\n\n\n\n\n")
    assert result.returncode == 0, result.output
    assert cloud.state == before
    assert not any(" create " in c or "versions add" in c for c in cloud.commands)


def test_deploy_can_continue_after_a_failure(cloud):
    result = cloud.run("deploy.sh", ANSWERS, STUB_FAIL="docker push")
    assert result.returncode != 0 and "run ./deploy.sh again" in result.output
    assert cloud.run("deploy.sh", "yes\n\n\n\n\n").returncode == 0


@pytest.mark.parametrize(
    "step",
    [
        "service-accounts create",
        "repositories create",
        "databases create",
        "secrets create",
        "projects add-iam",
    ],
)
def test_deploy_waits_for_google_to_catch_up(cloud, step):
    result = cloud.run("deploy.sh", ANSWERS, STUB_FLAKY=step)
    assert result.returncode == 0 and "Not ready yet" in result.output, result.output


def test_deploy_refuses_a_wrong_client_id(cloud):
    result = cloud.run("deploy.sh", "yes\n\nnot-a-client-id\n")
    assert result.returncode == 1 and "Not accepted" in result.output
    assert not any("run deploy" in c for c in cloud.commands)


def test_deploy_says_so_when_mcp_is_open(cloud):
    result = cloud.run("deploy.sh", ANSWERS, STUB_MCP="200")
    assert result.returncode == 1 and "Expected /mcp to refuse" in result.output


def test_smoke_test(cloud):
    cloud.run("deploy.sh", ANSWERS)
    result = cloud.run("smoke_test.sh")
    assert result.returncode == 0, result.output
    assert (cloud.home / "smoke_stdin").read_text().strip() == GARMIN
    assert GARMIN not in result.output and GARMIN not in "\n".join(cloud.commands)
    assert any("run jobs delete garmin-mcp-check" in c for c in cloud.commands), "the one-off job is removed"
    blocked = cloud.run("smoke_test.sh", STUB_FAIL="run jobs execute")
    assert blocked.returncode == 1 and "gave Cloud Run no token" in blocked.output
    assert any("run jobs delete" in c for c in cloud.commands)
    assert cloud.run("smoke_test.sh", STUB_FAIL="docker run").returncode == 1
    assert cloud.run("smoke_test.sh", STUB_MCP="200").returncode == 1


def test_teardown(cloud):
    cloud.run("deploy.sh", ANSWERS)
    before = cloud.state
    assert cloud.run("teardown.sh", "yes\n").returncode == 1
    assert cloud.state == before
    result = cloud.run("teardown.sh", "my-project\n")
    assert result.returncode == 0, result.output
    assert cloud.state == {"things": [], "secrets": {}}
    assert cloud.run("teardown.sh", "my-project\n").returncode == 0, "safe to run twice"


SHEET = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit#gid=0"


def test_enable_sync(cloud):
    assert cloud.run("enable_sync.sh", "yes\n").returncode == 1, "needs the service first"
    cloud.run("deploy.sh", ANSWERS)
    before = cloud.state
    assert cloud.run("enable_sync.sh", "no\n").returncode == 1
    assert cloud.run("enable_sync.sh", "yes\nhttps://example.com/\n").returncode == 1
    assert cloud.state == before
    for _ in range(2):
        result = cloud.run("enable_sync.sh", f"yes\n{SHEET}\n")
        assert result.returncode == 0, result.output
        assert "job:garmin-mcp-sync" in cloud.state["things"]
        assert "SYNC_SHEET_ID=1AbCdEfGhIjKlMnOpQrStUvWxYz" in cloud.state["env"]
    assert "WOMENS" not in cloud.state["env"]
    result = cloud.run("teardown.sh", "my-project\n")
    assert result.returncode == 0 and cloud.state["things"] == []


def test_disable_sync(cloud):
    cloud.run("deploy.sh", ANSWERS)
    cloud.run("enable_sync.sh", f"yes\n{SHEET}\n")
    off = cloud.home / "off.sh"
    off.write_text(f"exec bash {ROOT / 'enable_sync.sh'} off\n")
    result = cloud.run(off, "yes\n")
    assert result.returncode == 0, result.output
    assert "job:garmin-mcp-sync" not in cloud.state["things"]
    assert cloud.state["env"] == "SYNC_ENABLED=false"
