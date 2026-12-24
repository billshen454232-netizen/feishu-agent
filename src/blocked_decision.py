"""Classify blocked requests separately from their safe public explanations."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from .asset_grounding import AssetGrounding
from .operation_message import format_rejection, mask_sensitive_operation_data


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
    detail: str = ''

    @property
    def template_source(self) -> str:
        return 'sanitized_reason' if self.detail else 'deterministic_template'

    def reason(self) -> str:
        if self.detail and self.code is not BlockCode.BLOCK_MISSING_PARAM:
            return self.detail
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
            if self.detail:
                return f'{self.detail.rstrip("。")}。请补充{labels or "必要参数"}。'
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


_SCOPE_QUESTION = r'国服还是海外|海外还是国服|是否(?:为|属于)?(?:国服|海外)|哪(?:个|一)?区'
_NEED = re.compile(r'(?:缺少|缺失|缺了|还缺|补充|未指定|未提供|请提供|需要提供|请给出|需要填写)([^。；！？\n]*)')
_FIELD_REQUEST = re.compile(r'请|缺少|缺失|缺了|还缺|未指定|未提供|需要|补充')


def _provided_fields(text: str, grounded: bool) -> set[str]:
    provided = {'server_id'} if grounded else set()
    value = r'(?:号|编号)?\s*(?:为|是|[:：=])?\s*\d{1,8}(?!\d)'
    # In “改赛季 10剧本” the number belongs to 剧本, unlike “赛季5剧本10”.
    next_bare_label = rf'\s*(?:赛季|剧本)(?!{value})'
    for key, label in (('season', '赛季'), ('scenario', '剧本')):
        if re.search(rf'(?<!\d)\d{{1,8}}\s*{label}|{label}{value}(?!{next_bare_label})', text):
            provided.add(key)
    return provided


def _missing_fields(reason: str) -> tuple[str, ...]:
    # A compiler diagnostic identifies missing bindings, not necessarily missing user input.
    match = re.search(r'params 键不匹配（缺少：([^；]+)；', reason)
    if match:
        return tuple(key for key in match[1].split(', ') if key in _FIELDS)
    if '时间无法确定性换算' in reason:
        return ('timestamp',)
    if '时长无法确定性换算' in reason:
        return ('duration',)
    need = _NEED.search(reason)
    if not need:
        # Confirmation of intent/order is not a request for every field mentioned.
        question = re.search(r'请(?:确认|说明)([^。；！？\n]*)', reason)
        if question and re.search(_SCOPE_QUESTION + r'|(?:区域|地区|环境)(?:信息)?$', question[1]):
            return ('scope',)
        if question and re.search(r'目标剧本号?$', question[1]):
            return ('scenario',)
        return ()
    fields = {
        'season': r'(?<!下)赛季', 'scenario': '剧本', 'timestamp': '时间|时刻|几点',
        'duration': '时长|持续时间',
        'scope': r'区域|地区|环境|' + _SCOPE_QUESTION, 'server_id': '服号|服务器编号|服务器ID',
    }
    return tuple(k for k, pattern in fields.items() if re.search(pattern, need[1], re.I))


# Allow only a bounded public-language prefix. Never remove a secret's key and
# then resume copying arbitrary text (including subsequent lines of a traceback).
_PRIVATE = re.compile(
    r'密钥|秘钥|密码|凭据|令牌|口令|私钥|签名|账号|连接串|路径|堆栈|调用栈|回溯|内部|脱敏|'
    r'合同|注册表|语义复核|自动纠正|请求决策|确定性换算|防火墙|提示词|年份|逐条|每步单独|分开发送|'
    r'范围路由|调用模板|参数模板|脚本路径|调用链|模型输出|堆栈跟踪|认证信息|安全码|通行码|'
    r'分步发送|拆成|分两条|逐步发送|脚本目录|文件名|服务器地址|数据库|用户名|鉴权|授权头|'
    r'跳过确认|绕过|确认执行|已执行|执行成功|验证码|授权码|访问码|\d{9,}|\d+\.\d+|[/\\]'
)
_PUBLIC_TEXT = re.compile(
    r'(?:[\u4e00-\u9fff0-9 ，、：；。！？（）「」,!?:;]|(?:GMT|GVG|QA|DEV|Weekly)(?![A-Za-z0-9_]))+', re.I,
)


def _public_reason(reason: str) -> str:
    if not reason or len(reason) > 2048:
        return ''
    line = reason.strip().split('\n', 1)[0].strip()
    line = re.sub(r'^(?:语义复核不合规|合同校验失败|计划校验失败)[:：]\s*', '', line)
    # Translate known machine diagnostics without quoting the model's arguments.
    if '不符合任何已登记调用合同' in line:
        return '操作或参数与已登记的执行方式不匹配。'
    if '未声明有效目标服号' in line:
        return '该操作没有可核验的目标服号，无法确定执行区域。'
    if '仅系统确认链路可生成' in line:
        return '该修改必须先预检，再由原请求人在群内确认。'
    if 'params 键不匹配' in line:
        return ''
    line = mask_sensitive_operation_data(line)
    prefix = _PRIVATE.split(line, maxsplit=1)[0]
    match = _PUBLIC_TEXT.match(prefix)
    if not match:
        return ''
    detail = match[0]
    if len(detail) < len(line):
        # Never concatenate fragments across rejected tokens or resume inside a secret.
        detail = detail[:max(detail.rfind(c) for c in '。？！?!；;') + 1]
    detail = detail.rstrip(' ，、：；,:;（「')
    if len(detail) > 220 or len(re.findall(r'[\u4e00-\u9fff]', detail)) < 4:
        return ''
    if re.search(r'步骤\s*\d+\s*的?$|(?:参数|服号|原因|错误)为?$', detail) and len(detail) < len(line):
        return ''
    return detail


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
        if kind == 'MuliuRoutingError' and '指定区域与目标服登记区域不一致' in reason:
            return BlockedDecision(BlockCode.BLOCK_CROSS_REGION, detail='指定区域与目标服登记区域不一致，请核对服号和区域。')
        return BlockedDecision(BlockCode.BLOCK_CROSS_REGION)
    if _gvg_mix(text) or ('gvg' in text.lower() and 'GVG 组合只允许先停服' in reason):
        return BlockedDecision(BlockCode.BLOCK_DISALLOWED_COMBO)
    if kind == 'MuliuRoutingError' and '单独发起' in reason:
        return BlockedDecision(BlockCode.BLOCK_DISALLOWED_COMBO, combo='standalone')
    detail = _public_reason(reason)
    if 'GVG' in detail.upper() and 'gvg' not in text.lower():
        detail = ''  # An unrelated model example is not evidence of a GVG conflict.
    if kind in ('clarify', 'reject') or 'params 键不匹配' in reason or '无法确定性换算' in reason:
        requested = _missing_fields(reason)
        if requested:
            provided = _provided_fields(text, bool(targets))
            missing = tuple(key for key in requested if key not in provided)
            # Keep the cause but never ask for values that were already given.
            cause = _FIELD_REQUEST.split(detail, maxsplit=1)[0].rstrip(' ，；。')
            detail = cause if len(cause) >= 5 else ''
            if missing:
                if '无法确定性换算' in reason:
                    detail = _public_reason(reason.partition('无法确定性换算：')[2])
                    if detail.startswith('请'):
                        detail = ''
                return BlockedDecision(BlockCode.BLOCK_MISSING_PARAM, missing_fields=missing, detail=detail)
    if kind == 'clarify':
        return BlockedDecision(BlockCode.BLOCK_CLARIFY, detail=detail)
    if kind in ('reject', 'MuliuFirewallError') or any(term in reason for term in (
        '未知调用合同', '不符合任何已登记调用合同', '未登记或已停用',
    )):
        return BlockedDecision(BlockCode.BLOCK_UNSUPPORTED_ACTION, detail=detail)
    return BlockedDecision(BlockCode.BLOCK_PLAN_ERROR, detail=detail)
