"""Request-local facts from the same public registry used for routing."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .operation_message import mask_sensitive_operation_data
from .server_environments import ServerEnvironments

_NUMBER = re.compile(r"(?<!\d)[0-9]{3,8}(?!\d)")
_TEMPORAL = re.compile(
    r"(?<!\d)(?:\d{4}[-./年]\d{1,2}[-./月]\d{1,2}日?|\d{4}年|\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?|\d{10,})(?!\d)"
)
_TARGET_PREFIX = re.compile(r"(?:国服|海外服?|港澳台|韩服|越南服|HMT|global|kr|vn|服号|服务器(?:编号)?|测试服|目标服|来源服|合到|清档|起服|关服|重启)[:：#]?$", re.I)
_TARGET_SUFFIX = re.compile(r"(?:服|号服|清档|清服|启动|起服|开服|关服|停服|重启|合到|查时|状态)")
_BUSINESS_VALUE = re.compile(r"(?:剧本|赛季|场景|账号|阈值|版本|中心号|集群|GVG)(?:为|是|号|编号|[:：=])?$", re.I)


@dataclass(frozen=True)
class ServerFact:
    server_id: str
    region: str = ""
    environment: str = ""

    @property
    def route_region(self) -> str:
        return ("cn" if self.region == "cn" else "overseas") if self.region else ""

    def public(self) -> dict:
        data = {"server_id": self.server_id, "registered": bool(self.region)}
        if self.region:
            data.update(region=self.region, environment=self.environment, route_region=self.route_region)
        return data


@dataclass(frozen=True)
class AssetGrounding:
    assets: ServerEnvironments
    servers: dict[str, ServerFact]
    candidates: tuple[str, ...]
    targets: tuple[str, ...]

    @classmethod
    def build(cls, assets: ServerEnvironments, text: str) -> AssetGrounding:
        servers = {sid: ServerFact(sid, region, env)
                   for region, spec in assets.regions.items()
                   for env, ids in spec["environments"].items() for sid in ids}
        text = _TEMPORAL.sub(" ", mask_sensitive_operation_data(text))
        candidates, targets = {}, {}
        centers = {str(cluster.number) for cluster in assets.gvg_clusters.values()}
        for match in _NUMBER.finditer(text):
            sid = match.group()
            before, after = text[max(0, match.start()-20):match.start()].rstrip(), text[match.end():match.end()+16].lstrip()
            if sid in centers and re.search(r"gvg|中心|集群", before, re.I):
                continue
            candidates[sid] = None
            # A numeric parameter is evidence for the prompt, not necessarily a route target.
            if _BUSINESS_VALUE.search(before) or re.match(r"(?:剧本|赛季|年|秒|分钟|人)", after):
                continue
            if _TARGET_PREFIX.search(before) or _TARGET_SUFFIX.match(after) or text.strip() == sid:
                targets[sid] = None
        return cls(assets, servers, tuple(candidates), tuple(targets))

    def fact(self, sid: str) -> ServerFact:
        return self.servers.get(sid, ServerFact(sid))

    def prompt(self) -> str:
        lines = ["当前生效的受控资产（优先于目录示例）：", *self.assets.region_context_lines(), *self.assets.gvg_context_lines()]
        for sid in self.candidates:
            fact = self.fact(sid)
            label = (f"已登记测试服（{fact.region}/{fact.environment}，route_region={fact.route_region}）"
                     if fact.region else "未在受控测试服资产中登记")
            lines.append(f"本句候选 {sid}：{label}")
        lines.append("明确的赛季、剧本等参数仍按原用途处理。已登记目标服号直接解析，禁止猜成年份或追问是否测试服。"
                     "未登记目标服号必须按未登记处理，不得猜测年份、替换服号或编造理由。route_region 不是输出字段。")
        return "\n".join(lines)
