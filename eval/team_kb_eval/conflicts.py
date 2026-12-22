"""Conservative conflict candidates, never an adjudication queue."""
import json
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from .corpus import Document


def parse(path, raw):
    title = re.search(r'(?m)^(?:title:\s*|# +)([^\n]+)', raw)
    name = title[1].strip(' \"') if title else Path(path).stem
    version = re.search(r'(?im)^(?:version|版本)[:： ]+v?(\d+)', raw)
    suffix = re.search(r'(?i)[-_. ]v(\d+)$', Path(path).stem)
    name = re.sub(r'(?i)[-_. ]v\d+$|[（(]?[新旧]版[）)]?$', '', name).strip()
    body = re.sub(r'\A---\n.*?\n---\n', '', raw, flags=re.S)
    body = re.sub(r'(?m)^# [^\n]+\n?', '', body).strip()
    return Document(path, name, body, version=int((version or suffix)[1]) if version or suffix else 0)


def detect(docs, scope='golden'):
    topics = defaultdict(list)
    for doc in docs:
        topics[doc.group if '/' in doc.path else '', doc.title.casefold()].append(doc)
    found = []
    for (_, title), items in sorted(topics.items()):
        for a, b in combinations(sorted(items, key=lambda d: (d.version, d.path)), 2):
            if not title or not a.body or not b.body or re.sub(r'\s', '', a.body) == re.sub(r'\s', '', b.body):
                continue
            found.append(dict(scope=scope, kind='revision' if a.version < b.version else 'same_title',
                              paths=[a.path, b.path], versions=[a.version, b.version]))
    return found


def export(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == '.json':
        text = json.dumps(rows, ensure_ascii=False, indent=2)
    else:
        lines = ['# D5 冲突候选', '', '同组同标题正文差异，仅列路径及版本。相同版本不推断先后。', '']
        for row in rows:
            a, b = row['paths']
            va, vb = row['versions']
            lines.append(f"- {row['scope']} / {row['kind']} · `{a}` (v{va}) ↔ `{b}` (v{vb})")
        text = '\n'.join(lines)
    path.write_text(text + '\n', encoding='utf-8')
