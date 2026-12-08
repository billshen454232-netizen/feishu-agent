import base64
import importlib.util
import json
import subprocess
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1] / "tools/team_kb"
_SPEC = importlib.util.spec_from_file_location("team_kb_server", _TOOLS / "server.py")
server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(server)

cards = server.cards
normalize = server.normalize


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_prose_card_input_extracts_headings_excerpts_and_masks():
    prose_md = """# SDK测试自动化平台
> 用于驱动8个安卓渠道包自动运行SDK登录与支付校验。

## 一、环境准备
- 配置 adb 设备序列号
- 密钥 secret: supersecretvalue

## 二、执行流程
1. 上传安装包体后创建回归任务。
2. 校验埋点上报与支付弹窗结果。
"""
    stored, _ = normalize.normalize(
        prose_md, title_fallback="SDK测试自动化", group="SDK组", owner="shentao",
        extra_meta={"uploaded_by": "shentao", "uploaded_at": "20261207-180000"},
    )
    assert cards.card_input(stored) is None
    title, summary = cards.prose_card_input(stored)
    assert title == "SDK测试自动化平台"
    assert "## 章节结构" in summary and "一、环境准备" in summary
    assert "supersecretvalue" not in summary
    assert cards.any_card_input(stored) == (title, summary)

    # Skips README/index and tiny docs (<20 chars).
    readme_stored, _ = normalize.normalize("# README\n足够长度的索引说明文本。\n", title_fallback="README", group="SDK组", owner="shentao", extra_meta={})
    assert cards.prose_card_input(readme_stored) is None
    short_stored, _ = normalize.normalize("# 标题\n太短", title_fallback="标题", group="SDK组", owner="shentao", extra_meta={})
    assert cards.prose_card_input(short_stored) is None


def test_card_ai_generate_prose_uses_prose_prompt_and_worker_processes_prose_upload(tmp_path):
    ai = cards.CardAI([{"model": "m", "api_key": "k", "base_url": "https://x.invalid/v1"}])
    seen_systems = []

    def fake_chat(model, user, system=cards.PROMPT, max_tokens=1500):
        seen_systems.append(system)
        return (
            "功能名：SDK测试自动化平台\n"
            "一句话：驱动多渠道安卓包的登录支付自动化回归平台。\n"
            "简介：支持8个安卓包体自动化执行与截图留痕校验。\n"
            "测试关注点：\n- 校验支付弹窗与埋点结果\n"
            "关键词：SDK自动化、安卓渠道包、支付校验\n"
            "典型问题：\n- SDK自动化支持哪些渠道包？\n"
        )

    ai._chat = fake_chat
    card_text, used_model = ai.generate_prose("SDK测试自动化平台", "摘要")
    assert used_model == "m" and "SDK自动化" in card_text
    assert seen_systems == [cards.PROSE_PROMPT]

    # End-to-end upload -> enqueue -> CardWorker.process -> searchable
    (tmp_path / "groups.json").write_text(json.dumps(["SDK组", "其他"], ensure_ascii=False), encoding="utf-8")
    (tmp_path / "cases").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    kb = server.KnowledgeBase(tmp_path, require_review=False)
    kb.cards = server.CardWorker(kb, ai)
    queued = []
    kb.cards.enqueue = queued.append

    prose = "# SDK测试自动化平台\n## 一、核心流程\n自动安装8个渠道安卓包并完成支付宝支付回归测试与截图核验。\n"
    res = kb.upload({
        "uploader": "shentao", "group": "SDK组", "owner": "shentao",
        "files": [{"name": "SDK测试自动化.md", "content": _b64(prose)}],
    })
    assert res["files"][0]["status"] == "added"
    assert queued == ["SDK组/SDK测试自动化.md"]
    assert kb.cards.process(queued[0]) == "written by m"
    assert (tmp_path / "cards/SDK组/SDK测试自动化.md").is_file()
    assert kb.index.search("安卓渠道包")["features"][0]["path"] == "SDK组/SDK测试自动化.md"
