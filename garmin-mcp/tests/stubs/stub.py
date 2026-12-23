#!/usr/bin/env python3
"""Stands in for gcloud, docker and curl when the shell scripts are tested. Remembers what was created."""

import json
import os
import sys
from pathlib import Path

name, args = Path(sys.argv[0]).name, sys.argv[1:]
home = Path(os.environ["STUB_HOME"])
state_file, log_file = home / "state.json", home / "log.jsonl"
state = json.loads(state_file.read_text()) if state_file.exists() else {"things": [], "secrets": {}}
flags = dict(a[2:].split("=", 1) if "=" in a else (a[2:], "") for a in args if a.startswith("--"))
words = [a for a in args if not a.startswith("-")]
text = " ".join(words)
stdin = sys.stdin.read() if "data-file" in flags or (name == "docker" and "-i" in args) else ""
with log_file.open("a") as log:
    log.write(json.dumps({"name": name, "args": args}) + "\n")


def finish(code=0, out=""):
    state_file.write_text(json.dumps(state))
    if out:
        print(out)
    sys.exit(code)


def thing(kind, id_):
    return f"{kind}:{id_}"


if os.environ.get("STUB_FAIL") and os.environ["STUB_FAIL"] in f"{name} {text}":
    print("stub: told to fail", file=sys.stderr)
    finish(1)

flaky = os.environ.get("STUB_FLAKY")  # fails once, as Google does just after a service is switched on
if flaky and flaky in text and flaky not in state.setdefault("failed_once", []):
    state["failed_once"].append(flaky)
    finish(1)

if name == "curl":
    url = args[-1]
    codes = {"/health": 200, "/mcp": int(os.environ.get("STUB_MCP", "401")), "/register": 400}
    finish(out=str(next((c for end, c in codes.items() if url.endswith(".run.app" + end)), 200)).strip())

if name == "docker":
    if stdin:
        (home / "smoke_stdin").write_text(stdin)
    finish()

if text == "config get-value project":
    finish(out="my-project")
if text.startswith("projects describe"):
    finish(out="123456789")
if text.startswith("billing projects describe"):
    finish(out=os.environ.get("STUB_BILLING", "True"))

if words[:2] == ["secrets", "versions"]:
    versions = state["secrets"].get(words[3] if words[2] != "access" else flags["secret"], [])
    if words[2] == "add":
        versions.append(stdin)
        finish()
    if words[2] == "list":
        finish(out="1" if versions else "")
    finish(out=versions[-1]) if versions else finish(1)
if words[:2] in (["secrets", "create"], ["secrets", "describe"], ["secrets", "delete"]):
    verb, id_ = words[1:3]
    if verb == "create":
        if id_ in state["secrets"]:
            finish(1)
        state["secrets"][id_] = []
        finish()
    if id_ not in state["secrets"]:
        finish(1)
    if verb == "delete":
        del state["secrets"][id_]
    finish(out=id_)

for kind, prefix in {
    "service": "run services",
    "account": "iam service-accounts",
    "repository": "artifacts repositories",
    "database": "firestore databases",
    "job": "scheduler jobs",
}.items():
    if text.startswith(prefix):
        verb = words[2]
        id_ = flags.get("database") or (words[4] if words[2:4] == ["create", "http"] else words[3])
        id_ = id_.split("@")[0]
        if verb == "update" and words[3] == "http":
            id_ = words[4]
        if verb == "set-cleanup-policies":
            finish()
        exists = thing(kind, id_) in state["things"]
        if verb == "update" and kind == "service":
            state["env"] = flags["update-env-vars"]
        if verb == "create":
            if exists:
                finish(1)
            state["things"].append(thing(kind, id_))
            finish()
        if not exists:
            finish(1)
        if verb == "delete":
            state["things"].remove(thing(kind, id_))
        finish(out="image@sha256:1" if "containers" in flags.get("format", "") else id_)

if text.startswith("run deploy") and thing("service", words[2]) not in state["things"]:
    state["things"].append(thing("service", words[2]))
finish()
