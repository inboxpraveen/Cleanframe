"""Run the published quickstart against the installed wheel in an empty directory."""

from __future__ import annotations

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
    print(f"Installed-wheel quickstart and support references passed for {installed}")


if __name__ == "__main__":
    main()
