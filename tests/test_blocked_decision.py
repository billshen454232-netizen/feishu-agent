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


@pytest.mark.parametrize('text', [
    '海外6020清档，改成 5赛季10剧本，起服', '修改6020服赛季为5，剧本号：10',
    '赛季5 剧本10', '改成赛季5剧本10', '赛季5 剧本号：10',
])
@pytest.mark.parametrize('reason', ['请补充赛季、剧本', 'params 键不匹配（缺少：season, scenario；多余：无）'])
def test_provided_values_are_not_reported_as_missing(text, reason):
    decision = classify_block('clarify', reason, text, None)
    assert decision.code is BlockCode.BLOCK_CLARIFY and not decision.missing_fields
    assert '请补充' not in decision.render()


def test_number_before_bare_scenario_does_not_supply_season():
    decision = classify_block('clarify', '请提供赛季和剧本', '改赛季 10剧本', None)
    assert decision.missing_fields == ('season',)
    assert '剧本' not in decision.render()


def test_only_request_the_value_still_missing():
    decision = classify_block('clarify', '请提供赛季和剧本', '6020改为5赛季', None)
    assert decision.missing_fields == ('scenario',)
    assert '赛季' not in decision.render()


@pytest.mark.parametrize('reason', ['请说明要改本服赛季还是战区赛季？', '请确认清档后修改剧本再起服的顺序。'])
def test_confirming_intent_does_not_imply_missing_parameters(reason):
    decision = classify_block('clarify', reason, '海外6020清档，改成5赛季10剧本，起服', None)
    assert decision.code is BlockCode.BLOCK_CLARIFY and not decision.missing_fields
    assert decision.reason() == reason


@pytest.mark.parametrize('tail', [r'C:\\private\\config.yaml', '/etc/agent/config', 'Traceback (most recent call last):',
                                  'contract=foo route_scope=cn', 'json schema steps', '密钥：不可公开',
                                  'Bearer hidden', 'https://service.example/private', 'api_key=abcdef',
                                  '192.168.1.22', 'sk-test123456', 'token: 123456', '私钥：绝不外传'])
def test_detail_stops_before_private_fragments(tail):
    reason = '本服配置与页签不能同时修改。'
    decision = classify_block('reject', reason + tail + '\n堆栈内容不可公开', '改配置', None)
    assert decision.reason() == reason and decision.template_source == 'sanitized_reason'
    assert decision.code is BlockCode.BLOCK_UNSUPPORTED_ACTION
    assert classify_block('reject', tail, '', None).template_source == 'deterministic_template'


def test_private_suffix_requires_a_complete_sentence_before_it():
    incomplete = classify_block('reject', '无法识别海外测试服的 server_id 参数', '', None)
    assert incomplete.template_source == 'deterministic_template'
    assert '无法识别海外测试服的' not in incomplete.render()
    complete = classify_block('reject', '原因说明。 token=secret', '', None)
    assert complete.template_source == 'sanitized_reason'
    assert complete.reason() == '原因说明。'


def test_missing_field_keeps_the_concrete_cause():
    decision = classify_block('clarify', '当前战区开放了多个剧本，请提供目标剧本号。', '海外战区匹配', None)
    assert decision.missing_fields == ('scenario',) and '开放了多个剧本' in decision.reason()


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
