"""Independent source fixtures. Paths are stable public IDs relative to cases/.

Only curated lines from repository Markdown enter the golden index. Mounts have
an entirely separate index and are never passed to a model.
"""
from dataclasses import dataclass
from pathlib import Path

from src import qa_library as library

ROOT = Path(__file__).resolve().parents[3]
GROUPS = ('系统组', '战斗组', '赛季组', 'SDK组', '未分组')


@dataclass(frozen=True)
class Document:
    path: str
    title: str
    body: str
    aliases: str = ''
    owner: str = '样例编辑'
    version: int = 1

    @property
    def group(self):
        return self.path.split('/')[0]

    def markdown(self):
        return (f'---\ntitle: {self.title}\nowner: {self.owner}\ngroup: {self.group}\n'
                f'version: {self.version}\n---\n# {self.title}\n{self.body}\n')


# file, title, line numbers (1-based), common search aliases
REFERENCES = [
    ('basic_info', '测试服基础状态', [5], 'basic_info 基础信息'),
    ('starttime', '开服时间配置', [5], 'starttime 时间戳'),
    ('server-routing-configuration', '服务器路由配置', [5, 10, 11], '路由解析 找不到服务器标识'),
    ('script-dependency-and-safety', '脚本依赖与安全边界', [5, 7], '执行许可 脚本调用关系'),
    ('game-server-runtime-and-log-layout', '运行目录与日志布局', [3], '日志诊断 日志权限'),
]

FACTS = [
    ('系统组/boot', '冷启动检查', '冷启动前先核验快照，再确认磁盘余量。', '开机检查 启动前'),
    ('系统组/halt', '停服顺序', '停服先关闭入口，等会话排空后停进程。', '关服 停机'),
    ('系统组/clean', '缓存清理', '缓存清理仅限临时分区，必须保留审计记录。', '清缓存'),
    ('系统组/clock', '时钟偏差', '时钟偏差超过三秒需暂停演练并上报。', '校时 时间检查'),
    ('战斗组/shield', '护盾叠加', '同源护盾叠加只取较高值，不累加。', '护罩 护盾堆叠'),
    ('战斗组/replay', '战报回放', '战报回放校验需要随机种子和帧序列。', '录像复盘 战斗回放'),
    ('战斗组/energy', '怒气恢复', '怒气恢复每回合增加五点，眩晕时暂停。', '回怒'),
    ('战斗组/stun', '眩晕解除', '眩晕解除发生在结算末尾，净化可提前解除。', '解控'),
    ('赛季组/reward', '赛季奖励', '赛季奖励按冻结榜单派发至邮箱。', '赛季奖品'),
    ('赛季组/lock', '冻结榜单', '冻结榜单时间为闭幕前两小时，此后不再计分。', '锁榜'),
    ('赛季组/ticket', '通行券兑换', '通行券兑换到闭幕截止，余额转成纪念章。', '换券'),
    ('赛季组/transfer', '跨季继承', '跨季继承保留头像框，清空临时积分。', '换季'),
    ('SDK组/login', '沙箱登录', '沙箱登录仅使用模拟身份，回调带场景编号。', 'sandbox 登入'),
    ('SDK组/pay', '支付回调', '支付回调以订单号去重，重复通知返回已处理。', 'pay 支付通知'),
    ('SDK组/retry', '通知重试', '通知重试最多三轮，按指数退避等待。', '重发通知'),
    ('SDK组/crash', '崩溃上报', '崩溃上报先移除个人标识，再压缩堆栈。', 'crash 闪退'),
    ('未分组/inbox', '待分派草稿', '待分派草稿保留在收件箱，归属确认后迁移。', '未认领'),
    ('未分组/triage', '归属核验', '归属核验由值班员查验原始提问群，不能依据编辑姓名推断。', '分组核对'),
]

# Same title and overlapping owner names in different groups.
WINDOWS = ['维护窗口', '连击窗口', '兑换窗口', '授权窗口', '待定窗口']

# group, slug, topic, superseded value, current value
CHANGES = [
    ('系统组', 'keep', '快照保留期', '两天', '七天'),
    ('系统组', 'rotate', '日志轮换周期', '每周', '每日'),
    ('战斗组', 'limit', '连击上限', '四段', '六段'),
    ('战斗组', 'speed', '回放倍速', '两倍', '三倍'),
    ('赛季组', 'shop', '商店刷新日', '周一', '周五'),
    ('赛季组', 'rank', '段位保护次数', '一次', '三次'),
    ('SDK组', 'cache', '头像缓存周期', '一天', '半天'),
    ('SDK组', 'batch', '埋点批量上限', '十条', '二十条'),
]

# group, stable message slug, canonical question, keywords, downvoted and corrected values
FEEDBACK = [
    ('系统组', 'backup', '备份验收看什么？', '备份验收 恢复演练', '只看大小', '抽样恢复'),
    ('战斗组', 'draw', '平局判定依据是什么？', '平局判定 同帧', '先手获胜', '同帧双倒'),
    ('赛季组', 'medal', '勋章补发途径是什么？', '勋章补发 遗漏', '商店领取', '邮件补寄'),
    ('SDK组', 'offline', '离线队列何时清空？', '离线队列 清空 恢复联网', '应用启动', '确认送达后'),
    ('系统组', 'alert', '巡检告警如何消重？', '巡检告警 消重 重复提醒', '仅按日期', '按节点合并'),
    ('战斗组', 'assist', '助攻统计窗口多长？', '助攻统计窗口 时长', '三秒', '八秒'),
    ('赛季组', 'invite', '邀请资格如何核对？', '邀请资格 核对 参赛', '只看等级', '核对报名名单'),
    ('SDK组', 'locale', '语言回退使用哪种文本？', '语言回退 缺少译文', '空白文本', '内置简体文本'),
]


def documents():
    for slug, title, lines, aliases in REFERENCES:
        path = f'knowledge/docs/{slug}.md'
        raw = (ROOT / path).read_text(encoding='utf-8').splitlines()
        body = '\n'.join(raw[n-1] for n in lines).replace('[../../config/muliu_script_catalog.md](../../config/muliu_script_catalog.md)', '脚本目录')
        yield Document(path, title, body, aliases)
    for slug, title, body, aliases in FACTS:
        yield Document(slug + '.md', title, body, aliases)
    for group, value in zip(GROUPS, WINDOWS):
        yield Document(f'{group}/window.md', '蓝桥窗口', f'蓝桥窗口指{value}，归属{group}。', owner='编辑甲')
    for group, slug, title, old, new in CHANGES:
        for version, value in enumerate((old, new), 1):
            yield Document(f'{group}/{slug}-v{version}.md', title, f'{title}：{value}。', version=version)
    for group, slug, _, keywords, old, _ in FEEDBACK[:2]:
        title = keywords.split()[0]
        yield Document(f'{group}/{slug}-v1.md', title, f'{title}：{old}。')


def archives(root):
    store = library.QaStore(root / 'qa.sqlite3')
    store.initialize()
    domain = library.DOMAIN_TEAM_KB
    for group, slug, question, keywords, old, new in FEEDBACK:
        title = keywords.split()[0]
        store.record(slug, question, old, sources={}, model='fixture', elapsed_ms=0,
                     domain=domain, group_hint=group, asker_name='提问乙')
        if not store.set_feedback(slug, 'down', domain=domain):
            raise RuntimeError('feedback not recorded')
        store.add_revision(slug, '纠正旧结论', new, model='fixture', elapsed_ms=0, operator='审核甲', domain=domain)
        store.add_archive(source_message_id=slug, canonical_question=question, answer=f'{title}：{new}。',
                          keywords=keywords, category='通用', scripts='', catalog_digest='', operator='审核甲',
                          domain=domain, archive_source=True)
    rows = store.active_archive(domain)
    for row in rows:
        slug = row['source_message_id']
        record = store.get_record(slug, domain=domain)
        row.update(group=record['group_hint'], path=f"{record['group_hint']}/archive/{slug}")
    return rows
