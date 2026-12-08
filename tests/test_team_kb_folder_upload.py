import base64
import importlib.util
import json
import subprocess
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"
_SPEC = importlib.util.spec_from_file_location("team_kb_server", _TOOLS / "server.py")
server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(server)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _kb(tmp_path: Path):
    (tmp_path / "groups.json").write_text(json.dumps(["系统组", "赛季组", "SDK组", "其他"], ensure_ascii=False), encoding="utf-8")
    (tmp_path / "cases").mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return server.KnowledgeBase(tmp_path, require_review=False)


def test_folder_upload_nested_subpaths_review_and_security_rejections(tmp_path):
    kb = _kb(tmp_path)
    res = kb.upload({
        "uploader": "shentao",
        "group": "SDK组",
        "owner": "shentao",
        "files": [
            {"name": "app push.md", "rel_path": "push/app push.md", "content": _b64("# App Push\n国内推送说明\n")},
            {"name": "apns.md", "rel_path": r"push\ios\apns.md", "content": _b64("# APNs\n证书测试\n")},
            {"name": "held.md", "rel_path": "push/internal.md", "content": _b64("# 内网\n地址 10.20.30.40\n")},
            {"name": "bad1.md", "rel_path": "../escape.md", "content": _b64("x")},
            {"name": "bad2.md", "rel_path": ".obsidian/state.md", "content": _b64("x")},
            {"name": "bad3.md", "rel_path": "/abs/root.md", "content": _b64("x")},
            {"name": "bad4.md", "rel_path": "a/b/c/d/e/too_deep.md", "content": _b64("x")},
        ],
    })
    assert res["ok"] is True
    statuses = [f["status"] for f in res["files"]]
    assert statuses == ["added", "added", "held", "rejected", "rejected", "rejected", "rejected"]
    assert res["files"][0]["path"] == "SDK组/push/app push.md"
    assert res["files"][1]["path"] == "SDK组/push/ios/apns.md"
    assert (tmp_path / "cases/SDK组/push/app push.md").is_file()
    assert (tmp_path / "cases/SDK组/push/ios/apns.md").is_file()

    # Approving held nested file stores it at nested path cleanly.
    review_id = res["files"][2]["review_id"]
    ok, msg = kb.apply_decision({"id": review_id, "action": "approve", "operator": "admin"})
    assert ok is True and "SDK组/push/internal.md" in msg
    assert (tmp_path / "cases/SDK组/push/internal.md").is_file()

    # Re-uploading unchanged nested file reports unchanged.
    again = kb.upload({
        "uploader": "shentao",
        "group": "SDK组",
        "owner": "shentao",
        "files": [{"name": "app push.md", "rel_path": "push/app push.md", "content": _b64("# App Push\n国内推送说明\n")}],
    })
    assert again["files"][0]["status"] == "unchanged"

    # Non-same owner / 系统组 preserves owner folder + nested subdir.
    sys_res = kb.upload({
        "uploader": "shentao",
        "group": "系统组",
        "owner": "张宇杰",
        "files": [{"name": "详情.md", "rel_path": "战斗/详情.md", "content": _b64("# 详情\n测试正文\n")}],
    })
    assert sys_res["files"][0]["status"] == "added"
    assert sys_res["files"][0]["path"] == "系统组/张宇杰/战斗/详情.md"
    assert (tmp_path / "cases/系统组/张宇杰/战斗/详情.md").is_file()


def test_upload_html_has_folder_picker_and_batching():
    html = (_TOOLS / "upload.html").read_text(encoding="utf-8")
    assert "webkitdirectory" in html
    assert 'id="strip-root"' in html
    assert "rel_path" in html
    assert "makeBatches" in html
