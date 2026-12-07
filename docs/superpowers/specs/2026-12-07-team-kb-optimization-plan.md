# 团队知识库（Team KB）下一阶段优化方案

> 撰写日期：2026-12-07 · 基于当前线上基线 `d03d0f8`（256 份文档、32,384 条用例、1,473 条预热向量）

## 一、现状与核心短板

当前系统已完成 Pi Agent 常驻进程池、四路检索（`QAIndex` / SQLite FTS5 / `rg` / 向量切片）、并行查证子代理 `ResearchPool`、双层 QA 语义向量库（`reviewed_qa` + `fast_qa`）、结构性超时保护缓存以及每晚 20:00 后台缺口巡检与管理台「夜间巡检」闭环。

结合近期线上入库和源码核查，仍有 **4 类结构性短板** 待按优先级逐个解决：

1. **上传端不支持文件夹与子目录保留**：[upload.html](../../../tools/team_kb/upload.html) 仅支持平铺多选文件（最多 20 个），[server.py](../../../tools/team_kb/server.py) 的 `FILE_NAME` 与 `_one_file()` 拒绝带 `/` 的路径，[build_site.py](../../../tools/team_kb/build_site.py) 侧边栏按最多两级（`组别 → 作者 → 功能`）渲染。
2. **超长用例表（如 39 万字）存在 7,200 字向量盲区**：[wiki_tools.py](../../../tools/team_kb/wiki_tools.py) 中 `_collect_chunks()` 仅切分每篇前 `CHUNKS_PER_DOC = 6` 个 `1,200` 字切片（共 7,200 字），且 `MAX_SEMANTIC_DOCS = 512`。虽然夜间巡检已解除限制，但**白天在线语义召回仍看不到超长表后半段**。
3. **非表格说明/需求文档（`cases = 0`）白天无原生摘要卡**：[cards.py](../../../tools/team_kb/cards.py) 的 `card_input()` 对不含「预期结果」用例表的文档（如最近入库的 9 份 `SDK组` 需求/SOP 文档）返回 `None`，导致白天新入库后缺少 `关键词`、`典型问题` 与 `chunk=-1` 摘要向量（目前只能等夜间巡检补救）。
4. **缺少结构化同义别名（`aliases`）与巡检结果主动触达**：夜间 20:00 巡检报告目前只停留在管理后台「夜间巡检」页面，缺少飞书主动推送；文档缺少显式 `aliases` 导致游戏缩写/黑话依赖模型或夜间补词。

---

## 二、分阶段优化路线（逐项实施）

### 阶段 1（P0）：文件夹上传与多层级目录支持
- **目标**：支持直接拖入或选择整个文件夹（如 `SDK/`、`功能/`）批量上传，并妥善保留或映射子目录层级。
- **涉及模块**：
  - [upload.html](../../../tools/team_kb/upload.html)：
    - 增加「选择文件夹（`<input type="file" webkitdirectory multiple>`）」切换/并发按钮，自动过滤非 `.md` 文件并展示相对路径预览。
    - 突破单次 20 文件手动拆批限制：前端自动按每批 ≤ 20 个文件 / 总包 ≤ 20MB 分批提交 `POST /api/upload`，逐批合并展示结果表格与进度。
  - [server.py](../../../tools/team_kb/server.py)：
    - 允许上传项可选传受控 `rel_path`（校验禁止 `..`、绝对路径、非法字符及过深层级如 > 4 级，单文件名与总路径长度受限），在 `cases/<组别>/[作者/]<子目录>/<文件>.md` 下落盘。
    - 对同批大批量多文件上传，合并触发一次 `build_site.build()` 与 Git commit，避免每批重建拖慢响应。
  - [build_site.py](../../../tools/team_kb/build_site.py)：
    - 侧边栏 `_sidebar.md` 支持将 `cases/<group>/<sub...>/<file>.md` 按子目录层级缩进折叠展示，同时保持首页统计与 `QAIndex` 兼容。
- **验收标准**：本地选中含多级子目录的测试文件夹（≥ 25 个 `.md`）一键上传后全部正常规范化、建站、入索引并可跳转查看。

### 阶段 2（P1）：超长用例表全量切片向量化 + 纯文本文档制卡
- **目标**：消除白天在线向量检索的 7,200 字截断盲区，并让 `cases=0` 文档上传即生成摘要卡。
- **涉及模块**：
  - [wiki_tools.py](../../../tools/team_kb/wiki_tools.py)：
    - 取消或大幅放宽 `CHUNKS_PER_DOC = 6` 硬上限（改按结构化章节/每 N 行表格或 1,200 字滑窗切全篇，对超长文档设合理保护上限如单篇最多 400 片 / 分批后台算向量），按文档 `digest` 做增量差量更新，修改哪几段只重算对应切片。
    - 放宽或按组别预过滤替代 `MAX_SEMANTIC_DOCS = 512` 硬截断，防止后续文档数超 512 后旧文档掉出语义索引。
  - [cards.py](../../../tools/team_kb/cards.py) & [server.py](../../../tools/team_kb/server.py)：
    - 为 `cases=0` 的需求/SOP 文档新增 `prose_card_input()`（抽取标题、引用摘要、二级标题大纲与正文采样），在 `CardWorker` 入库队列中一并生成基础摘要卡并算入 `chunk=-1` 向量。
- **验收标准**：39 万字超长表尾部 80% 位置的用例行能通过 `semantic_search_wiki` 直接召回；新上传的纯文本 `.md` 在 1 分钟内自动生成卡片并参与 `QAIndex` 权重加权。

### 阶段 3（P2）：文档别名（`aliases`）、总入口索引与夜间巡检飞书推送
- **目标**：借鉴个人库 [INDEX.md](file:///D:/MySecondBrian/vault/INDEX.md) 思路提升口语/缩写召回稳定性，并打通夜间巡检结果的主动通知。
- **涉及模块**：
  - [normalize.py](../../../tools/team_kb/normalize.py) & [qa.py](../../../tools/team_kb/qa.py)：
    - 支持 frontmatter 可选字段 `aliases`（以及卡片中的同义说法），在 `QAIndex` 中给 `aliases` 赋予高权重，同时自动维护各组别的「检索总入口」索引页。
  - [src/team_kb_audit.py](../../../src/team_kb_audit.py) & [src/app.py](../../../src/app.py)：
    - 在 Gateway `POST /internal/team-kb/nightly-report` 落库后，若配置了通知群/管理员 `chat_id` 且当日存在 `gap` 或 `retrieved` 候选，自动调用 `FeishuClient` 推送一份精简日报卡片（汇总缺失项数量、自动补卡列表、管理后台直达提示）。
- **验收标准**：在配置了测试群 ID 时，执行 `--audit-now` 或「立即巡检」能在飞书收到结构化日报通知。

### 阶段 4（P3）：线上真题实测与 Pi 性能/质量回归
- **目标**：结合 `docs/HANDOFF-2026-12-04-FEISHU-TEAM-KB.md` 遗留验收项，在 JKS 与飞书完成真实场景基准对照。
- **验收清单**：
  - 分别验证 `reviewed_qa`、`fast_qa`、`qa-failure-cache` 三种缓存命中与失效路径在真实飞书消息中的行为；
  - 验证同一话题多轮追问时的 `SessionStore` 记忆召回与跨话题隔离；
  - 对比超长文档全量切片后，在线回答耗时与出处命中率变化，并补充相应自动化测试。
