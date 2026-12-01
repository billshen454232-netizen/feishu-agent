import importlib.util
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("team_kb_release", ROOT / "deployment/team-kb/release.py")
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


@pytest.fixture
def source_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in release.REQUIRED:
        source = ROOT / release.SOURCE / name
        target = repo / release.SOURCE / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    (repo / release.SOURCE / "ai.json").write_text('"fixture, must not ship"', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], check=True)
    return repo


def test_prepare_uses_commit_and_never_changes_current(tmp_path, source_repo, monkeypatch):
    original = subprocess.run
    calls = []

    def run(args, **kwargs):
        if args[0].removesuffix(".cmd") in {"npm", "node"}:
            calls.append(args)
            return
        return original(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", run)
    code_root = tmp_path / "code"
    code_root.mkdir()
    current = code_root / "current"
    current.mkdir()
    dirty = source_repo / release.SOURCE / "upload.html"
    dirty.write_text("not committed", encoding="utf-8")
    target = release.prepare(source_repo, "HEAD", code_root)
    assert (target / "upload.html").read_text(encoding="utf-8") != "not committed"
    assert (target / "REVISION").read_text().strip() == target.name
    assert not (target / "ai.json").exists()
    assert current.is_dir() and not list(current.iterdir())
    assert calls[0][1] == "ci" and "--ignore-scripts" in calls[0]
    assert len(calls) == 3
    with pytest.raises(FileExistsError):
        release.prepare(source_repo, "HEAD", code_root)
    assert list((code_root / "releases").iterdir()) == [target]

    # Restore only source data to a fresh root; generated pages and index come from the release.
    data = tmp_path / "restored"
    case = data / "cases/赛季组/测试员/示例.md"
    case.parent.mkdir(parents=True)
    case.write_text('---\ntitle: "迁机样例"\ncase_count: 1\n---\n# 示例\n', encoding="utf-8")
    original([release.sys.executable, "-B", str(target / "build_site.py"), str(data)], check=True)
    assert "迁机样例" in (data / "site/README.md").read_text(encoding="utf-8")
    assert (data / "site/赛季组/测试员/示例.md").is_file()
    assert "迁机样例" in (data / "index.md").read_text(encoding="utf-8")


def test_prepare_failure_does_not_publish_partial_release(tmp_path, source_repo, monkeypatch):
    original = subprocess.run

    def run(args, **kwargs):
        if args[0].removesuffix(".cmd") == "npm":
            raise subprocess.CalledProcessError(1, args)
        return original(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", run)
    code_root = tmp_path / "code"
    with pytest.raises(subprocess.CalledProcessError):
        release.prepare(source_repo, "HEAD", code_root)
    assert not list((code_root / "releases").iterdir())
    assert not (code_root / "current").exists()
