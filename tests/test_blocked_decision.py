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


def test_duration_conversion_failure_maps_to_duration_field():
    decision = classify_block('reject', '步骤 2 的时长无法确定性换算：无法识别', '海外 601001 匹配期改成一会儿', None)
    assert decision.code == BlockCode.BLOCK_MISSING_PARAM
    assert decision.missing_fields == ('duration',)
    assert '阶段时长' in decision.reason()


@pytest.mark.parametrize('reason', ['请确认 601001 是否为海外战区', '请说明是国服还是海外'])
def test_region_clarification_maps_to_scope(reason):
    decision = classify_block('clarify', reason, '601001 匹配期改成一天', None)
    assert decision.code == BlockCode.BLOCK_MISSING_PARAM
    assert decision.missing_fields == ('scope',)
    assert '区域和环境' in decision.reason()


def test_explicit_overseas_scope_does_not_mask_missing_scenario():
    decision = classify_block(
        'clarify', '请确认海外 501201 战区要修改的目标剧本', '海外 501201 战区改剧本', None,
    )
    assert decision.code == BlockCode.BLOCK_MISSING_PARAM
    assert decision.missing_fields == ('scenario',)
