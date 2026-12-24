"""Closed public messages for decisions that never reached execution."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from .asset_grounding import AssetGrounding
from .operation_message import format_rejection


class BlockCode(str, Enum):
    BLOCK_UNKNOWN_SERVER = 'BLOCK_UNKNOWN_SERVER'
    BLOCK_CROSS_REGION = 'BLOCK_CROSS_REGION'
    BLOCK_DISALLOWED_COMBO = 'BLOCK_DISALLOWED_COMBO'
    BLOCK_MISSING_PARAM = 'BLOCK_MISSING_PARAM'
    BLOCK_UNSUPPORTED_ACTION = 'BLOCK_UNSUPPORTED_ACTION'
    BLOCK_CLARIFY = 'BLOCK_CLARIFY'
    BLOCK_PLAN_ERROR = 'BLOCK_PLAN_ERROR'


_FIELDS = {
    'server_id': '服号', 'source_server_id': '来源服号', 'target_server_id': '目标服号',
    'first_target_server_id': '第一目标服号', 'second_target_server_id': '第二目标服号',
    'season': '赛季', 'scenario': '剧本', 'timestamp': '具体日期和时间', 'duration': '阶段时长', 'scope': '区域和环境',
}


@dataclass(frozen=True)
class BlockedDecision:
    code: BlockCode
    unknown_ids: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    combo: str = ''
    template_source: str = 'deterministic_template'

    def reason(self) -> str:
        if self.code is BlockCode.BLOCK_UNKNOWN_SERVER:
            ids = '、'.join(s for s in self.unknown_ids if re.fullmatch(r'[0-9]{3,8}', s))
            return f'服号 {ids} 未登记对应测试服。请核对服号，或在 /ops-config 添加测试服。'
        if self.code is BlockCode.BLOCK_CROSS_REGION:
            return '同一计划不能混用国服与海外服。请将国服和海外服请求分开发送。'
        if self.code is BlockCode.BLOCK_DISALLOWED_COMBO:
            if self.combo == 'standalone':
                return '该配置操作需要独立检查。请分开发送，例如先发配置检查请求，完成后再发其他操作。'
            return ('GVG 启停只能针对同一组，不能和普通服启停或修改开服时间混用。请分步发送。'
                    '例如先发「关闭国服 Weekly GVG」，确认完成后再发「将国服 Weekly GVG 开服时间设为当前时间」。')
        if self.code is BlockCode.BLOCK_MISSING_PARAM:
            labels = '、'.join(_FIELDS[k] for k in self.missing_fields if k in _FIELDS)
            return f'请补充{labels or "必要参数"}，并保留原请求中的操作和顺序。'
        if self.code is BlockCode.BLOCK_UNSUPPORTED_ACTION:
            return '请求中有操作未登记或不符合安全规则。请核对操作内容，或联系管理员确认支持范围。'
        if self.code is BlockCode.BLOCK_CLARIFY:
            return '请说明要对哪个目标执行什么操作。涉及多个动作时，可以在同一条消息中写明先后顺序。'
        return '暂时无法生成或校验操作计划。请核对请求后重试，若仍失败请联系管理员。'

    def render(self) -> str:
        return format_rejection(self.reason())


def _gvg_mix(text: str) -> bool:
    text = re.sub(r'\s+', '', text.lower())
    verb = r'(?:关闭|启动|重启|起服|停服|关服|开启|停止|拉起|启停)'
    gvg = r'(?:(?:国服|海外)?(?:weekly|dev|qa)?gvg4?(?:中心服)?)'
    if not re.search(rf'{verb}{gvg}|{gvg}{verb}', text):
        return False
    ordinary = r'(?:普通(?:游戏)?服|[0-9]{3,8}服?)'
    return bool(re.search(rf'{verb}{ordinary}|{ordinary}{verb}|(?:改|设|调|重置|还原).{{0,10}}时间|时间.{{0,6}}(?:设|改|调|还原)', text))


def _missing_fields(reason: str, grounded: bool) -> tuple[str, ...]:
    # Legacy clarify has only a summary. Translate recognized field names, never copy its prose.
    match = re.search(r'params 键不匹配（缺少：([^；]+)；', reason)
    if match:
        return tuple(key for key in match[1].split(', ') if key in _FIELDS)
    if '时间无法确定性换算' in reason:
        return ('timestamp',)
    if '时长无法确定性换算' in reason:
        return ('duration',)
    need = re.search(r'(?:缺少|缺失|缺了|还缺|补充|提供|未指定|未提供|请给出|需要填写|请说明|请确认)([^。；\n]*)', reason)
    if not need:
        return ()
    fields = {
        'season': r'(?<!下)赛季', 'scenario': '剧本', 'timestamp': '时间|时刻|几点',
        'duration': '时长|持续时间',
        'scope': r'区域|地区|环境|国服还是海外|海外还是国服|是否(?:为|属于)?(?:国服|海外)|哪(?:个|一)?区',
    }
    if not grounded:
        fields['server_id'] = '服号|服务器编号|服务器ID'
    return tuple(k for k, pattern in fields.items() if re.search(pattern, need[1], re.I))


def classify_block(kind: str, reason: str, text: str, grounding: AssetGrounding | None,
                   *, unknown_ids: tuple[str, ...] = (), cross_region: bool = False) -> BlockedDecision:
    targets = [grounding.fact(s) for s in grounding.targets] if grounding else []
    zone_candidates = grounding.gmt_zone_candidates if grounding else ()
    # Exempt only inferred unknowns; a routing error about an actual server ID remains authoritative.
    unknown = tuple(f.server_id for f in targets if not f.region and f.server_id not in zone_candidates)
    if kind == 'MuliuRoutingError':
        match = re.search(r'目标服号未在受控环境资产中登记：([0-9]{3,8})(?!\d)', reason)
        unknown = unknown_ids or unknown or ((match[1],) if match else ())
        cross_region |= '同一计划不能同时包含国服和海外服' in reason
    if unknown:
        return BlockedDecision(BlockCode.BLOCK_UNKNOWN_SERVER, unknown_ids=unknown)
    if cross_region or len({f.route_region or 'overseas' for f in targets}) > 1:
        return BlockedDecision(BlockCode.BLOCK_CROSS_REGION)
    if _gvg_mix(text) or ('gvg' in text.lower() and 'GVG 组合只允许先停服' in reason):
        return BlockedDecision(BlockCode.BLOCK_DISALLOWED_COMBO)
    if kind == 'MuliuRoutingError' and '单独发起' in reason:
        return BlockedDecision(BlockCode.BLOCK_DISALLOWED_COMBO, combo='standalone')
    missing = _missing_fields(reason, bool(targets))
    if missing and (kind in ('clarify', 'reject') or 'params 键不匹配' in reason
                    or '时间无法确定性换算' in reason or '时长无法确定性换算' in reason):
        return BlockedDecision(BlockCode.BLOCK_MISSING_PARAM, missing_fields=missing)
    if kind == 'clarify':
        return BlockedDecision(BlockCode.BLOCK_CLARIFY)
    if kind in ('reject', 'MuliuFirewallError') or any(term in reason for term in (
        '未知调用合同', '不符合任何已登记调用合同', '未登记或已停用',
    )):
        return BlockedDecision(BlockCode.BLOCK_UNSUPPORTED_ACTION)
    return BlockedDecision(BlockCode.BLOCK_PLAN_ERROR)
