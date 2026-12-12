"""Run the published quickstart against the installed wheel in an empty directory."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check_replay(cli: str, work: Path) -> None:
    """Exercise both new paths with the installed console script, outside the checkout."""
    source = work / "batch.csv"
    recipe = work / "batch.yaml"
    cleaned = work / "batch.clean.csv"
    held = work / "held.csv"
    shutil.copyfile(ROOT / "examples/messy_customers.csv", source)
    shutil.copyfile(ROOT / "examples/customer.recipe.yaml", recipe)
    base = [cli, "apply", source.name, "--recipe", recipe.name, "--json"]
    preview = subprocess.run(
        [*base, "--dry-run", "--min-rows-out", "5", "--max-quarantine-rate", "0.2",
         "--max-parse-losses", "0"], cwd=work, capture_output=True,
    )
    if preview.returncode or set(work.iterdir()) != {source, recipe}:
        raise SystemExit(f"Installed wheel failed file-free replay: {preview.stderr!r}")
    payload = json.loads(preview.stdout)
    if (payload["dry_run"], payload["outputs"], payload["rows_out"],
            payload["rows_quarantined"], sum(payload["changes_by_column"].values())) != (
            True, {}, 5, 1, 18):
        raise SystemExit(f"Unexpected preview counts: {payload}")
    cleaned.write_bytes(b"previous data")
    held.write_bytes(b"previous quarantine")
    before = {p: p.read_bytes() for p in work.iterdir()}
    blocked = subprocess.run(
        [*base, "--max-quarantined", "0", "--out", cleaned.name, "--quarantine", held.name],
        cwd=work, capture_output=True,
    )
    if blocked.returncode != 4 or before != {p: p.read_bytes() for p in work.iterdir()}:
        raise SystemExit(f"Installed wheel failed to protect prior outputs: {blocked.stderr!r}")
    if json.loads(blocked.stdout)["violations"] != [
        {"limit": "max_quarantined", "threshold": 0, "actual": 1}
    ]:
        raise SystemExit(f"Unexpected quality gate failure: {blocked.stdout!r}")


def main() -> None:
    installed = version("cleanframe-engine")
    minor = ".".join(installed.split(".")[:2])
    installation = (ROOT / "docs/installation.md").read_text(encoding="utf-8")
    policy = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    if f"cleanframe-engine=={installed}\n" not in installation:
        raise SystemExit(f"Update the installation pin for {installed}")
    if f"| {minor}.x | Current release line" not in policy:
        raise SystemExit(f"Update the support policy for {minor}.x")

    guide = (ROOT / "docs/getting-started.md").read_text(encoding="utf-8")
    tutorial = guide.split("## 30-second CLI demo\n", 1)[1]
    cli = shutil.which("cleanframe", path=sysconfig.get_path("scripts"))
    if cli is None:
        raise SystemExit("The installed wheel has no cleanframe console script")
    with tempfile.TemporaryDirectory(prefix="cleanframe-quickstart-") as work:
        for language, snippet in re.findall(r"^```(bash|python)\n(.*?)^```", tutorial, re.M | re.S):
            expected = 0
            if language == "python":
                argv = [sys.executable, "-I", "-c", snippet]
            else:
                command = shlex.split(snippet.replace("\\\n", " "), comments=True)
                if command[0] != "cleanframe":
                    raise SystemExit(f"Unexpected quickstart command: {command}")
                argv = [cli, *command[1:]]
                if command[1] == "apply" and "customer.recipe.yaml" in command:
                    expected = 3  # the guide intentionally demonstrates stopping on drift
            run = subprocess.run(argv, cwd=work, capture_output=True)
            if run.returncode != expected:
                detail = (run.stdout + run.stderr).decode("utf-8", errors="replace")
                raise SystemExit(f"{snippet}\nExpected exit {expected}, got {run.returncode}\n{detail}")
        for name in ("out/quarantined.csv", "customer.recipe.patched.yaml", "clean.csv"):
            if not (Path(work) / name).stat().st_size:
                raise SystemExit(f"Empty quickstart artifact: {name}")
    with tempfile.TemporaryDirectory(prefix="cleanframe-replay-") as work:
        check_replay(cli, Path(work))
    print(f"Installed-wheel quickstart, replay and support references passed for {installed}")


if __name__ == "__main__":
    main()
