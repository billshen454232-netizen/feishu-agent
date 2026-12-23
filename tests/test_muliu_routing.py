from pathlib import Path

import pytest

from src.muliu_plan import MuliuPlan, MuliuStep
from src.muliu_routing import MuliuPlanRouteResolver, MuliuRoutingError
from src.muliu_script_catalog import MuliuScriptCatalog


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
