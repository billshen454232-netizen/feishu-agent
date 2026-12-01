#!/usr/bin/env python3
"""Prepare an immutable Team KB release from a Git commit; do not activate it."""

import argparse
import io
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile

SOURCE = "tools/team_kb/"
REQUIRED = {
    "server.py", "build_site.py", "cards.py", "normalize.py", "qa.py", "pi_qa.py",
    "split_upload.py", "table_qa.py", "index.html", "upload.html", "groups.example.json",
    "pi/answer.mjs", "pi/package.json", "pi/package-lock.json",
}


def prepare(repo: Path, ref: str, code_root: Path) -> Path:
    if not code_root.is_absolute():
        raise ValueError("--code-root must be absolute")
    commit = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"], text=True,
    ).strip()
    if len(commit) not in (40, 64) or any(c not in "0123456789abcdef" for c in commit):
        raise ValueError("unexpected Git object ID")
    releases = code_root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    target = releases / commit
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Release already exists: {target}")
    archive = subprocess.check_output(["git", "-C", str(repo), "archive", "--format=tar", commit, "--", SOURCE.rstrip("/")])
    stage = Path(tempfile.mkdtemp(prefix=".prepare-", dir=releases))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as files:
            members = {entry.name: entry for entry in files.getmembers()}
            for name in sorted(REQUIRED):
                entry = members.get(SOURCE + name)
                if entry is None or not entry.isfile():
                    raise ValueError(f"Missing regular release file: {name}")
                dest = stage.joinpath(*PurePosixPath(name).parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with files.extractfile(entry) as source, dest.open("wb") as output:
                    shutil.copyfileobj(source, output)
        npm = "npm.cmd" if sys.platform == "win32" else "npm"
        subprocess.run([npm, "ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=stage / "pi", check=True)
        subprocess.run(["node", "--check", str(stage / "pi/answer.mjs")], check=True)
        subprocess.run(["node", "--input-type=module", "-e",
                        "await import('@earendil-works/pi-agent-core'); await import('@earendil-works/pi-ai/api/openai-completions'); await import('@earendil-works/pi-schema');"],
                       cwd=stage / "pi", check=True)
        subprocess.run([sys.executable, "-B", str(stage / "server.py"), "--help"], check=True, stdout=subprocess.DEVNULL)
        (stage / "REVISION").write_text(commit + "\n", encoding="ascii")
        # Nginx needs traversal access for the two static HTML entry points.
        stage.chmod(0o755)
        stage.rename(target)
        return target
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--ref", required=True, help="Committed Git ref to release")
    parser.add_argument("--code-root", type=Path, default=Path("/opt/team-kb-code"))
    args = parser.parse_args()
    print(prepare(args.repo.resolve(), args.ref, args.code_root))


if __name__ == "__main__":
    main()
