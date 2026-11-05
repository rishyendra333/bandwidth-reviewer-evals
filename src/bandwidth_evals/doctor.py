"""`evals doctor`: is this machine ready to run evals?"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess

from . import bedrock
from .runner import expand_env, load_reviewers
from .store import ROOT


def checks(live: bool = False, model: str | None = None) -> list[tuple[bool, str, str]]:
    """(ok, what, how to fix) for each check."""
    out = []
    git = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    version = tuple(int(x) for x in git.split()[2].split(".")[:2]) if git else (0, 0)
    out.append((version >= (2, 30), f"git {git.split()[-1] if git else 'missing'}", "install git 2.30 or newer"))
    gh = shutil.which("gh") and subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0
    out.append((bool(gh), "GitHub CLI logged in (needed by prepare and mine)", "gh auth login"))
    creds = bedrock.has_credentials()
    out.append((creds, "Bedrock credentials in the environment (needed for model runs, judge, categorize)",
                "export AWS_BEARER_TOKEN_BEDROCK=<your Bedrock API key>"))
    if live and not creds:
        out.append((True, "live Bedrock check skipped: no credentials (set the key, then run doctor --live again)", ""))
    if live and creds:
        try:
            client = bedrock.client()
            m = bedrock.default_model(model)
            client.converse(modelId=m, messages=[{"role": "user", "content": [{"text": "Reply OK."}]}],
                            inferenceConfig={"maxTokens": 10})
            out.append((True, f"Bedrock model {m} answers", ""))
        except (SystemExit, Exception) as e:  # botocore errors vary
            out.append((False, f"Bedrock call failed: {str(e)[:150]}", "check the model ID, region and model access"))
    for name, spec in load_reviewers().items():
        cmd = shlex.split(expand_env(spec["cmd"]))
        if "--directory" in cmd:
            path = (ROOT / cmd[cmd.index("--directory") + 1]).resolve()
            out.append((path.exists(), f"reviewer {name}: {path}", "clone the reviewer repo or set its *_DIR variable"))
        elif name == "bwr":
            if not os.environ.get("BWR_REVIEWER_CMD"):
                out.append((True, "reviewer bwr: not configured yet (optional until the product exists)", ""))
            else:
                tool = cmd[0]
                out.append((bool(shutil.which(tool)), f"reviewer bwr: `{tool}` on PATH",
                            "check BWR_REVIEWER_CMD points at the production reviewer's command"))
    free = shutil.disk_usage(ROOT).free / 1e9
    out.append((free >= 5, f"{free:.0f} GB free disk (mirrors need a few GB for a full run)", "free up disk space"))
    return out
