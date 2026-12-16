#!/usr/bin/env python3
"""同步环境映射到 Planner 静态资料，并派生候选部署产物。

热更阈值不经过本工具：中文路由与 key 白名单由 Gateway 热更阈值注册表
（``src/hotfix_thresholds.py``，网页 ``/thresholds``）在每次规划时实时生成。

GS-1 侧也不再需要阈值定义：``auto_hotfix_tool.py`` 已移除内置注册表，
表名与字段名一律由调用方用 ``--table`` / ``-k`` 显式给出。因此本工具不再
派生任何注册表镜像产物，唯一真源只有 Gateway。
"""

from __future__ import print_function

import argparse
import json
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from src.environment_catalog import (
    ENVIRONMENT_BEGIN, ENVIRONMENT_END, HotfixCatalogSyncError,
    render_environment_catalog, render_environment_mapping_section,
)
from src.muliu_script_catalog import MuliuScriptCatalog
from src.server_environments import ServerEnvironments, ServerEnvironmentsError


DEFAULT_CATALOG_PATH = REPOSITORY_ROOT / "config" / "muliu_script_catalog.md"
DEFAULT_ENVIRONMENT_PATH = REPOSITORY_ROOT / "config" / "server_environments.json"
DEFAULT_MANIFEST_PATH = REPOSITORY_ROOT / "deployment" / "gs1" / "muliu_runner_manifest.json"


def render_catalog(catalog_text, environment_path=DEFAULT_ENVIRONMENT_PATH):
    """Render the generated environment mapping section into the catalog."""
    try:
        environments = ServerEnvironments.load(environment_path)
    except ServerEnvironmentsError as exc:
        raise HotfixCatalogSyncError("环境注册表无效：{}".format(exc)) from exc
    return render_environment_catalog(catalog_text, environments)


def expected_artifacts(catalog_path=DEFAULT_CATALOG_PATH, environment_path=DEFAULT_ENVIRONMENT_PATH):
    """Return every static artifact derived from registered environment and hotfix data."""
    source_catalog = Path(catalog_path).read_text(encoding="utf-8")
    rendered_catalog = render_catalog(source_catalog, environment_path)
    rendered_manifest = json.dumps(
        MuliuScriptCatalog.from_text(rendered_catalog).read_runner_manifest().as_jsonable(),
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    return {
        Path(catalog_path): rendered_catalog,
        DEFAULT_MANIFEST_PATH: rendered_manifest,
    }


def check_artifacts(catalog_path=DEFAULT_CATALOG_PATH, environment_path=DEFAULT_ENVIRONMENT_PATH):
    """Return paths whose checked-in generated content differs from the registry."""
    drifted_paths = []
    for path, expected in expected_artifacts(catalog_path, environment_path).items():
        actual = path.read_text(encoding="utf-8") if path.exists() else None
        if actual != expected:
            drifted_paths.append(path)
    return tuple(drifted_paths)


def write_artifacts(catalog_path=DEFAULT_CATALOG_PATH, environment_path=DEFAULT_ENVIRONMENT_PATH):
    """Write all static outputs atomically enough for a local source checkout."""
    artifacts = expected_artifacts(catalog_path, environment_path)
    for path, content in artifacts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return tuple(artifacts)


def main():
    parser = argparse.ArgumentParser(
        description="同步环境映射到 Planner catalog，并派生候选 manifest。"
    )
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    parser.add_argument("--environments", type=Path, default=DEFAULT_ENVIRONMENT_PATH)
    parser.add_argument("--check", action="store_true", help="只检查静态产物是否与注册表一致")
    parser.add_argument("--write", action="store_true", help="写入静态产物")
    options = parser.parse_args()
    if options.check == options.write:
        parser.error("必须且只能指定 --check 或 --write")

    if options.check:
        drifted_paths = check_artifacts(options.catalog, options.environments)
        if drifted_paths:
            print("热更注册表静态产物不一致：")
            for path in drifted_paths:
                print("- {}".format(path))
            raise SystemExit(1)
        print("热更注册表静态产物一致")
        return

    for path in write_artifacts(options.catalog, options.environments):
        print("已同步：{}".format(path))


if __name__ == "__main__":
    main()
