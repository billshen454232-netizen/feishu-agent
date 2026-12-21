"""Bounded local reads for the planner's intermediate JSON protocol."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .asset_grounding import AssetGrounding
from .muliu_catalog_index import expand_modes

LOOKUP_RULE = """仅初判缺少模式正文或需要核实资产时，可先返回一次中间请求，替代下方五种终态，格式如下：
{"kind":"lookup","summary":"核实模式和目标","requests":[{"tool":"load_modes","mode_ids":["E","F"]},{"tool":"lookup_servers","server_ids":["2019"]}]}
只保留需要的请求。最多 4 项，模式总计最多 4 个。查服可用 region 替代 server_ids，禁止其他工具和字段。"""


@dataclass(frozen=True)
class LookupResult:
    catalog: str
    loaded_modes: tuple[str, ...]
    requests: tuple[dict, ...]
    results: tuple[dict, ...]


def lookup_object(raw: str) -> dict | None:
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) and obj.get('kind') == 'lookup' else None


def _identifiers(values: object, pattern: str, limit: int) -> list[str]:
    if (not isinstance(values, list) or not 1 <= len(values) <= limit
            or not all(isinstance(v, str) and re.fullmatch(pattern, v) for v in values)):
        raise ValueError('检索编号无效')
    return values


def run_lookup(obj: dict, full_catalog: str, selected: tuple[str, ...], prompt_catalog: str,
               grounding: AssetGrounding | None) -> LookupResult:
    summary, requests = obj.get('summary'), obj.get('requests')
    if (set(obj) != {'kind', 'summary', 'requests'} or obj['kind'] != 'lookup'
            or not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 120
            or not isinstance(requests, list) or not 1 <= len(requests) <= 4):
        raise ValueError('检索请求无效')
    modes, results = [], []
    for request in requests:
        if not isinstance(request, dict):
            raise ValueError('检索参数无效')
        tool = request.get('tool')
        if tool == 'load_modes' and set(request) in ({'tool', 'mode_ids'}, {'tool', 'modes'}):
            ids = _identifiers(request.get('mode_ids', request.get('modes')), r'[A-Z][0-9]?', 4 - len(modes))
            modes.extend(ids)
            results.append({'tool': tool, 'loaded_modes': ids})
        elif tool == 'lookup_servers' and grounding is not None:
            if set(request) == {'tool', 'server_ids'}:
                ids = _identifiers(request['server_ids'], r'[0-9]{3,8}', 64)
                servers = [grounding.fact(sid) for sid in ids]
            elif set(request) == {'tool', 'region'}:
                region = request['region']
                if not isinstance(region, str) or region not in (*grounding.assets.regions, 'overseas'):
                    raise ValueError('检索区域无效')
                servers = [f for f in grounding.servers.values() if region in (f.region, f.route_region)]
            else:
                raise ValueError('检索参数无效')
            results.append({'tool': tool, 'servers': [f.public() for f in servers]})
        else:
            raise ValueError('检索工具或参数无效')
    loaded = tuple(dict.fromkeys(modes))
    catalog = expand_modes(full_catalog, selected, loaded) if loaded else prompt_catalog
    return LookupResult(catalog, loaded, tuple(requests), tuple(results))
