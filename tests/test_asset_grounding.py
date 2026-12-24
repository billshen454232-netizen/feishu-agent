from pathlib import Path

import pytest

from src.asset_grounding import AssetGrounding
from src.server_environments import ServerEnvironments


@pytest.fixture
def assets():
    return ServerEnvironments.load(Path(__file__).parents[1] / 'config/server_environments.json')


@pytest.mark.parametrize('text', [
    '海外601001匹配期改成1天',
    '把海外 601001 的匹配期改成一天',
    '海外 601001 把匹配期改成一天',
    '海外 601001 将匹配期改成一天',
    '海外 601001 锁名额预告时间改为 1天',
])
def test_unregistered_overseas_gmt_target_without_zone_word_is_zone_candidate(assets, text):
    facts = AssetGrounding.build(assets, text)
    assert facts.targets == ('601001',)
    assert facts.gmt_zone_candidates == ('601001',)


def test_current_season_stage_without_zone_word_is_zone_candidate(assets):
    facts = AssetGrounding.build(assets, '查询海外 601001 当前赛季阶段')
    assert facts.targets == ('601001',)
    assert facts.gmt_zone_candidates == ('601001',)


def test_next_season_server_is_not_exempted_as_gmt_zone(assets):
    facts = AssetGrounding.build(assets, '给海外战区 501201 匹配下赛季服务器 9999')
    assert facts.targets == ('501201', '9999')
    assert facts.gmt_zone_candidates == ('501201',)
    assert '9999：未在受控测试服资产中登记' in facts.prompt()


def test_next_season_server_without_zone_word_is_not_exempted(assets):
    facts = AssetGrounding.build(assets, '给海外 501201 匹配下赛季服务器 9999')
    assert facts.targets == ('501201', '9999')
    assert facts.gmt_zone_candidates == ('501201',)


def test_cn_id_is_never_exempted_and_overseas_marker_is_required(assets):
    cn_facts = AssetGrounding.build(assets, '海外 2019 匹配期改成一天')
    assert cn_facts.targets == ('2019',)
    assert not cn_facts.gmt_zone_candidates

    unmarked_facts = AssetGrounding.build(assets, '601001匹配期改成一天')
    assert not unmarked_facts.targets
    assert not unmarked_facts.gmt_zone_candidates
