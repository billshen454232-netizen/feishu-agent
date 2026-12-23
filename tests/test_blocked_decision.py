import pytest

from src.blocked_decision import BlockCode, classify_block


@pytest.mark.parametrize('text, reason, expected', [
    ('匹配下赛季服务器', '请提供下赛季的剧本号', ('scenario',)),
    ('匹配下赛季服务器', '缺少下赛季目标服号', ('server_id',)),
    ('合服', '请补充合服后的赛季、剧本', ('season', 'scenario')),
    ('清档', '请提供清档后的赛季号', ('season',)),
    ('清档', '请补充下赛季的赛季号和剧本号', ('season', 'scenario')),
])
def test_missing_parameters_distinguish_next_season_from_season_field(text, reason, expected):
    decision = classify_block('clarify', reason, text, None)
    assert decision.code == BlockCode.BLOCK_MISSING_PARAM
    assert decision.missing_fields == expected
