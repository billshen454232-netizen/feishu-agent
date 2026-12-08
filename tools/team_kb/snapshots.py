"""Daily automatic snapshots, point-in-time full restore, and single-commit revert for Team KB."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import build_site

logger = logging.getLogger("team-kb")

SNAPSHOT_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[a-z0-9-]+")
COMMIT_SHA = re.compile(r"[0-9a-f]{7,40}")
KEEP_PER_KIND = 7
DEFAULT_DAILY_HOUR = 3
SNAPSHOT_KINDS = ("daily", "manual", "pre-restore")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _case_digests(cases_dir: Path) -> Dict[str, str]:
    digests: Dict[str, str] = {}
    if not cases_dir.is_dir():
        return digests
    for path in sorted(cases_dir.rglob("*.md")):
        if not path.is_file():
            continue
        rel = path.relative_to(cases_dir).as_posix()
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        digests[rel] = _sha256_bytes(path.read_bytes())
    return digests


def _count_summary(cases_dir: Path) -> Tuple[int, int]:
    features = 0
    total_cases = 0
    if not cases_dir.is_dir():
        return 0, 0
    for path in cases_dir.rglob("*.md"):
        if not path.is_file():
            continue
        rel = path.relative_to(cases_dir).as_posix()
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        features += 1
        meta, _ = build_site.parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        try:
            total_cases += int(meta.get("case_count") or 0)
        except (TypeError, ValueError):
            pass
    return features, total_cases


def _backup_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(src) as source_conn, sqlite3.connect(dst) as dest_conn:
        source_conn.backup(dest_conn)


def _prune_empty_dirs(root: Path, stop_at: Path) -> None:
    current = root
    stop = stop_at.resolve()
    while current.resolve() != stop:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            target = (dest_resolved / member.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"非法归档路径: {member.name}")
            if member.issym() or member.islnk():
                raise ValueError(f"归档不允许包含软/硬链接: {member.name}")
        tf.extractall(dest_resolved, members=members)


class SnapshotManager:
    """Manage daily/manual/pre-restore archives and point-in-time recovery for a Team KB root."""

    def __init__(
        self,
        kb_root: Path,
        *,
        backup_root: Optional[Path] = None,
        lock: Optional[threading.Lock] = None,
        reload_fn: Optional[Callable[[], None]] = None,
        post_restore_fn: Optional[Callable[[], None]] = None,
        daily_hour: int = DEFAULT_DAILY_HOUR,
        keep_per_kind: int = KEEP_PER_KIND,
    ) -> None:
        self.kb_root = Path(kb_root)
        self.backup_root = Path(backup_root) if backup_root else self.kb_root.parent / f"{self.kb_root.name}-backups"
        self.lock = lock or threading.Lock()
        self._reload_fn = reload_fn
        self._post_restore_fn = post_restore_fn
        self.daily_hour = max(0, min(23, int(daily_hour)))
        self.keep_per_kind = max(1, int(keep_per_kind))

    def _has_git(self) -> bool:
        return (self.kb_root / ".git").exists()

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(self.kb_root), *args],
            check=check,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _git_head(self) -> str:
        if not self._has_git():
            return ""
        proc = self._git("rev-parse", "HEAD", check=False)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def _git_commit_all(self, message: str, author: str = "admin <admin@team-kb>") -> str:
        if not self._has_git():
            return ""
        self._git("add", "-A", "cases", "cards", "index.md", check=False)
        groups = self.kb_root / "groups.json"
        if groups.exists():
            self._git("add", "groups.json", check=False)
        diff = self._git("diff", "--cached", "--quiet", check=False)
        if diff.returncode == 0:
            return self._git_head()
        self._git("commit", f"--author={author}", "-m", message, check=True)
        return self._git_head()

    def _snapshot_dir(self, snapshot_id: str) -> Path:
        if not SNAPSHOT_ID.fullmatch(snapshot_id):
            raise ValueError("无效的快照编号")
        return self.backup_root / snapshot_id

    def _load_manifests(self) -> List[Dict[str, Any]]:
        if not self.backup_root.is_dir():
            return []
        items: List[Dict[str, Any]] = []
        for path in self.backup_root.glob("*/manifest.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id"):
                    items.append(data)
            except (OSError, ValueError):
                continue
        items.sort(key=lambda d: (int(d.get("created_at") or 0), str(d.get("id") or "")), reverse=True)
        return items

    def _prune_locked(self, protect_id: str = "") -> None:
        manifests = self._load_manifests()
        by_kind: Dict[str, List[Dict[str, Any]]] = {k: [] for k in SNAPSHOT_KINDS}
        for item in manifests:
            kind = str(item.get("kind") or "manual")
            by_kind.setdefault(kind, []).append(item)
        for kind, group in by_kind.items():
            for stale in group[self.keep_per_kind:]:
                sid = str(stale.get("id") or "")
                if not sid or sid == protect_id or not SNAPSHOT_ID.fullmatch(sid):
                    continue
                shutil.rmtree(self.backup_root / sid, ignore_errors=True)

    def create_snapshot(
        self,
        kind: str = "manual",
        note: str = "",
        *,
        acquire_lock: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        if kind not in SNAPSHOT_KINDS:
            raise ValueError(f"不支持的快照类型: {kind}")
        ts = time.time() if now is None else float(now)

        def _create() -> Dict[str, Any]:
            self.backup_root.mkdir(parents=True, exist_ok=True)
            dt = datetime.fromtimestamp(ts)
            base_id = f"{dt.strftime('%Y%m%d-%H%M%S')}-{kind}"
            snapshot_id = base_id
            suffix = 1
            while (self.backup_root / snapshot_id).exists():
                snapshot_id = f"{base_id}-{suffix}"
                suffix += 1
            snap_dir = self.backup_root / snapshot_id
            stage_root = Path(tempfile.mkdtemp(prefix=f".staging-{snapshot_id}-", dir=str(self.backup_root)))
            try:
                content_dir = stage_root / "payload"
                content_dir.mkdir(parents=True, exist_ok=True)
                for area in ("cases", "cards"):
                    src_area = self.kb_root / area
                    dst_area = content_dir / area
                    if src_area.is_dir():
                        shutil.copytree(src_area, dst_area)
                    else:
                        dst_area.mkdir(parents=True, exist_ok=True)
                groups_file = self.kb_root / "groups.json"
                if groups_file.is_file():
                    shutil.copy2(groups_file, content_dir / "groups.json")
                qa_vec = self.kb_root / "registry" / "qa-vectors.sqlite3"
                if qa_vec.is_file() and qa_vec.stat().st_size > 0:
                    _backup_sqlite(qa_vec, content_dir / "registry" / "qa-vectors.sqlite3")

                archive_tmp = stage_root / "archive.tar.gz"
                with tarfile.open(archive_tmp, "w:gz") as tf:
                    for child in sorted(content_dir.iterdir()):
                        tf.add(child, arcname=child.name)

                digests = _case_digests(self.kb_root / "cases")
                features, total_cases = _count_summary(self.kb_root / "cases")
                manifest = {
                    "id": snapshot_id,
                    "created_at": int(ts),
                    "created_date": dt.strftime("%Y-%m-%d"),
                    "kind": kind,
                    "note": str(note or "")[:300],
                    "git_head": self._git_head(),
                    "feature_count": features,
                    "case_count": total_cases,
                    "size_bytes": archive_tmp.stat().st_size,
                    "files": digests,
                }
                manifest_tmp = stage_root / "manifest.json"
                manifest_tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

                snap_dir.mkdir(parents=True, exist_ok=True)
                archive_tmp.replace(snap_dir / "archive.tar.gz")
                manifest_tmp.replace(snap_dir / "manifest.json")
                self._prune_locked(protect_id=snapshot_id)
                logger.warning("snapshot created id=%s kind=%s features=%s size=%s", snapshot_id, kind, features, manifest["size_bytes"])
                return {k: v for k, v in manifest.items() if k != "files"}
            finally:
                shutil.rmtree(stage_root, ignore_errors=True)

        if acquire_lock:
            with self.lock:
                return _create()
        return _create()

    def maybe_run_daily(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        dt = datetime.fromtimestamp(ts)
        if dt.hour < self.daily_hour:
            return None
        today = dt.strftime("%Y-%m-%d")
        with self.lock:
            for item in self._load_manifests():
                if item.get("kind") == "daily" and item.get("created_date") == today:
                    return None
            return self.create_snapshot(kind="daily", note="每日自动快照", acquire_lock=False, now=ts)

    def list_commits(self, limit: int = 30) -> List[Dict[str, Any]]:
        if not self._has_git():
            return []
        proc = self._git(
            "log",
            f"-n{max(1, min(100, int(limit)))}",
            "--format=__COMMIT__%n%H%x1f%ct%x1f%an%x1f%s",
            "--name-status",
            "--",
            "cases",
            check=False,
        )
        if proc.returncode != 0:
            return []
        commits: List[Dict[str, Any]] = []
        current: Optional[Dict[str, Any]] = None
        for raw_line in proc.stdout.splitlines():
            line = raw_line.rstrip("\r\n")
            if line == "__COMMIT__":
                if current is not None:
                    commits.append(current)
                current = None
                continue
            if current is None:
                parts = line.split("\x1f", 3)
                if len(parts) == 4:
                    sha, ts_raw, author, subject = parts
                    try:
                        ts = int(ts_raw)
                    except ValueError:
                        ts = 0
                    current = {
                        "sha": sha,
                        "short_sha": sha[:7],
                        "timestamp": ts,
                        "author": author,
                        "subject": subject,
                        "files": [],
                    }
                continue
            if line.strip():
                cols = line.split("\t")
                status = cols[0].strip() if cols else ""
                rel_path = cols[-1].strip() if len(cols) >= 2 else ""
                if rel_path.startswith("cases/"):
                    rel_path = rel_path[len("cases/"):]
                if rel_path:
                    current["files"].append({"status": status[:1], "path": rel_path})
        if current is not None:
            commits.append(current)
        return commits

    def list_history(self, commit_limit: int = 30) -> Dict[str, Any]:
        snapshots = [{k: v for k, v in m.items() if k != "files"} for m in self._load_manifests()]
        return {
            "snapshots": snapshots,
            "commits": self.list_commits(limit=commit_limit),
            "current_head": self._git_head(),
            "backup_dir": str(self.backup_root),
            "keep_per_kind": self.keep_per_kind,
            "daily_hour": self.daily_hour,
        }

    def _preview_snapshot_locked(self, snapshot_id: str) -> Dict[str, Any]:
        snap_dir = self._snapshot_dir(snapshot_id)
        manifest_path = snap_dir / "manifest.json"
        archive_path = snap_dir / "archive.tar.gz"
        if not manifest_path.is_file() or not archive_path.is_file():
            raise ValueError(f"找不到快照: {snapshot_id}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        snap_files: Dict[str, str] = dict(manifest.get("files") or {})
        current_files = _case_digests(self.kb_root / "cases")
        restore = sorted(p for p in snap_files if p not in current_files)
        overwrite = sorted(p for p in snap_files if p in current_files and current_files[p] != snap_files[p])
        delete = sorted(p for p in current_files if p not in snap_files)
        return {
            "mode": "snapshot",
            "target": snapshot_id,
            "target_info": {k: v for k, v in manifest.items() if k != "files"},
            "restore": restore,
            "overwrite": overwrite,
            "delete": delete,
            "conflicts": [],
            "can_apply": True,
        }

    def _commit_meta_and_changes(self, sha: str) -> Tuple[Dict[str, Any], List[Tuple[str, str]], List[str]]:
        if not self._has_git():
            raise ValueError("当前知识库未初始化 Git 仓库，无法按提交撤回")
        if not COMMIT_SHA.fullmatch(sha):
            raise ValueError("无效的提交编号")
        verify = self._git("rev-parse", "--verify", f"{sha}^{{commit}}", check=False)
        if verify.returncode != 0:
            raise ValueError(f"找不到提交: {sha}")
        full_sha = verify.stdout.strip()
        info_proc = self._git("show", "-s", "--format=%H%x1f%ct%x1f%an%x1f%s", full_sha, check=True)
        parts = info_proc.stdout.strip().split("\x1f", 3)
        target_info = {
            "sha": full_sha,
            "short_sha": full_sha[:7],
            "timestamp": int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0,
            "author": parts[2] if len(parts) > 2 else "",
            "subject": parts[3] if len(parts) > 3 else "",
        }
        diff_proc = self._git("diff-tree", "--root", "--no-commit-id", "--name-status", "-r", full_sha, "--", "cases", check=True)
        changes: List[Tuple[str, str]] = []
        conflicts: List[str] = []
        for raw_line in diff_proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            cols = line.split("\t")
            status = cols[0][:1]
            repo_path = cols[-1]
            if not repo_path.startswith("cases/"):
                continue
            rel = repo_path[len("cases/"):]
            changes.append((status, rel))
            later = self._git("log", f"{full_sha}..HEAD", "--format=%H", "--", repo_path, check=False)
            if later.returncode == 0 and later.stdout.strip():
                conflicts.append(rel)
        return target_info, changes, sorted(set(conflicts))

    def _preview_commit_locked(self, sha: str) -> Dict[str, Any]:
        target_info, changes, conflicts = self._commit_meta_and_changes(sha)
        if not changes:
            raise ValueError("该提交没有涉及原文库（cases/）文件，无需撤回")
        restore = sorted(rel for status, rel in changes if status == "D")
        overwrite = sorted(rel for status, rel in changes if status not in ("A", "D"))
        delete = sorted(rel for status, rel in changes if status == "A")
        return {
            "mode": "commit",
            "target": target_info["sha"],
            "target_info": target_info,
            "restore": restore,
            "overwrite": overwrite,
            "delete": delete,
            "conflicts": conflicts,
            "can_apply": not conflicts,
        }

    def preview_restore(self, mode: str, target: str) -> Dict[str, Any]:
        with self.lock:
            return self._preview_locked(mode, target)

    def _preview_locked(self, mode: str, target: str) -> Dict[str, Any]:
        if mode == "snapshot":
            return self._preview_snapshot_locked(target)
        if mode == "commit":
            return self._preview_commit_locked(target)
        raise ValueError(f"不支持的还原模式: {mode}")

    def apply_restore(self, mode: str, target: str, *, operator: str = "管理员") -> Dict[str, Any]:
        with self.lock:
            preview = self._preview_locked(mode, target)
            if not preview["can_apply"]:
                raise ValueError(
                    "以下文件在该次上传之后又被其他提交修改过，无法安全单独撤回，请改用按时间快照还原："
                    + "、".join(preview["conflicts"][:5])
                )
            pre = self.create_snapshot(
                kind="pre-restore",
                note=f"还原前自动备份（{mode}:{target[:16]} by {operator}）",
                acquire_lock=False,
            )
            if mode == "snapshot":
                self._apply_snapshot_locked(target, operator)
            else:
                self._apply_commit_revert_locked(preview["target"], operator)
            build_site.build(self.kb_root)
            head = self._git_commit_all(
                f"restore ({mode} {target[:16]}) by {operator}",
                author=f"{operator or 'admin'} <admin@team-kb>",
            )
            if self._reload_fn is not None:
                self._reload_fn()
            if self._post_restore_fn is not None:
                self._post_restore_fn()
            return {
                "ok": True,
                "mode": mode,
                "target": target,
                "pre_restore_id": pre["id"],
                "git_head": head,
                "changes": preview,
            }

    def _apply_snapshot_locked(self, snapshot_id: str, operator: str) -> None:
        snap_dir = self._snapshot_dir(snapshot_id)
        archive_path = snap_dir / "archive.tar.gz"
        stage_dir = Path(tempfile.mkdtemp(prefix=".restore-stage-", dir=str(self.backup_root)))
        try:
            _safe_extract_tar(archive_path, stage_dir)
            for area in ("cases", "cards"):
                src = stage_dir / area
                dst = self.kb_root / area
                if dst.exists():
                    shutil.rmtree(dst)
                if src.is_dir():
                    shutil.copytree(src, dst)
                else:
                    dst.mkdir(parents=True, exist_ok=True)
            src_groups = stage_dir / "groups.json"
            dst_groups = self.kb_root / "groups.json"
            if src_groups.is_file():
                shutil.copy2(src_groups, dst_groups)
            src_qa = stage_dir / "registry" / "qa-vectors.sqlite3"
            dst_qa = self.kb_root / "registry" / "qa-vectors.sqlite3"
            if src_qa.is_file():
                _backup_sqlite(src_qa, dst_qa)
            logger.warning("snapshot extracted id=%s operator=%s", snapshot_id, operator)
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    def _apply_commit_revert_locked(self, full_sha: str, operator: str) -> None:
        _, changes, _ = self._commit_meta_and_changes(full_sha)
        parent_proc = self._git("rev-parse", "--verify", f"{full_sha}^", check=False)
        has_parent = parent_proc.returncode == 0
        for status, rel in changes:
            case_file = self.kb_root / "cases" / rel
            card_file = self.kb_root / "cards" / rel
            repo_case = f"cases/{rel}"
            repo_card = f"cards/{rel}"
            if status == "A" or not has_parent:
                if case_file.is_file():
                    case_file.unlink()
                    _prune_empty_dirs(case_file.parent, self.kb_root / "cases")
                if card_file.is_file():
                    card_file.unlink()
                    _prune_empty_dirs(card_file.parent, self.kb_root / "cards")
            else:
                self._git("checkout", f"{full_sha}^", "--", repo_case, check=True)
                has_parent_card = self._git("cat-file", "-e", f"{full_sha}^:{repo_card}", check=False).returncode == 0
                if has_parent_card:
                    self._git("checkout", f"{full_sha}^", "--", repo_card, check=False)
                elif card_file.is_file():
                    card_file.unlink()
                    _prune_empty_dirs(card_file.parent, self.kb_root / "cards")
        logger.warning("commit reverted sha=%s operator=%s", full_sha, operator)


class SnapshotScheduler(threading.Thread):
    """Daemon thread checking once per interval whether today's daily snapshot is due."""

    def __init__(self, manager: SnapshotManager, interval: float = 1800.0) -> None:
        super().__init__(name="team-kb-snapshots", daemon=True)
        self.manager = manager
        self.interval = max(10.0, float(interval))
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.manager.maybe_run_daily()
            except Exception:  # noqa: BLE001
                logger.exception("daily snapshot check failed")
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
