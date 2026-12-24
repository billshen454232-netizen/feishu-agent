from pathlib import Path

import pytest

from src.muliu_plan import MuliuPlan, MuliuStep
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog


@pytest.mark.parametrize('ids, scope, expected', [
    (['6020'], 'overseas', 'overseas'), (['2019'], 'cn', 'cn'),
    (['2019'], 'overseas', 'cross'), (['6020'], 'cn', 'cross'),
    (['6020', '2019'], 'overseas', 'cross'), (['6020', '9999'], 'overseas', 'unknown'),
])
def test_explicit_server_scope_is_only_an_assertion(ids, scope, expected):
    config = Path(__file__).parents[1] / 'config'
    contracts = MuliuScriptCatalog(config / 'muliu_script_catalog.md').read_call_contracts()
    routes = MuliuPlanRouteResolver(str(config / 'server_environments.json'), contracts)
    steps = [MuliuStep(**contracts.compile_step('clear-server', {'server_id': sid}, '清档')) for sid in ids]
    plan = MuliuPlan('清档', steps, route_scope=scope)
    if expected == scope:
        assert routes.resolve(plan).region == expected
    else:
        with pytest.raises(MuliuRoutingError) as caught:
            routes.resolve(plan)
        assert caught.value.cross_region == (expected == 'cross')
        assert caught.value.unknown_ids == (('9999',) if expected == 'unknown' else ())


@pytest.mark.parametrize('name, params', [
    ('', {}),
    ('basic-account-season-history', {'account': '6020'}),
    ('batch-servers-version-query', {'server_ids': '6020,2019', 'label': '6020'}),
    ('merge-single-source-single-target', dict(source_server_id='6020', target_server_id='2019', season=5, scenario=10)),
    ('apply-overseas-gvg-topology', dict(operation='stop', scope='overseas_devgvg', signature='a' * 64)),
])
def test_route_assertion_requires_real_targets_in_every_step(name, params):
    config = Path(__file__).parents[1] / 'config'
    contracts = MuliuScriptCatalog(config / 'muliu_script_catalog.md').read_call_contracts()
    routes = MuliuPlanRouteResolver(str(config / 'server_environments.json'), contracts)
    steps = [MuliuStep(**contracts.compile_step(name, params, '海外6020'))] if name else []
    with pytest.raises(MuliuRoutingError):
        routes.resolve(MuliuPlan('海外6020', steps, route_scope='overseas'))


@pytest.mark.parametrize('second', [5012, 2010, 9999])
def test_auto_match_routes_only_when_every_destination_is_registered_overseas(second):
    config = Path(__file__).parents[1] / 'config'
    contracts = MuliuScriptCatalog(config / 'muliu_script_catalog.md').read_call_contracts()
    routes = MuliuPlanRouteResolver(str(config / 'server_environments.json'), contracts)
    params = dict(target_id=501201, next_server_id=[5013, second])
    step = MuliuStep(**contracts.compile_step('preview-overseas-season-match', params, '匹配预检'))
    plan = MuliuPlan('下赛季匹配', [step], route_scope='overseas')
    if second == 5012:
        assert routes.resolve(plan).region == 'overseas'
    else:
        with pytest.raises(MuliuRoutingError, match='登记为海外'):
            routes.resolve(plan)
