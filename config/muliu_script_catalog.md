# Muliu 测试服脚本调用注册表

此文件是飞书机器人生成 Muliu `path` 与 `args` 的**唯一执行资料**，不是 Linux 原始脚本的完整说明书。

> **注册表规则**：只有本文件中明确登记的“允许调用模式”可以生成执行计划。每个模式都给出了脚本路径和参数数组模板；模型只能替换模板中声明的变量，不能从脚本名、相近词义、历史经验或原始脚本可能存在的其他分支推断额外参数。

## 全局生成规则

GMT 是游戏服管理后台。测试服在 GMT 中的选服页签归属由当前赛季（season）和剧本（scenario）决定。资产表中的国服 weekly/QA、海外越南服 LQA 等是区域/环境分组，用于资产说明和路由。

查询某服在哪个页签使用只读 `query-gmt-server-tab`，仅传服号。同一句同时查基础信息与页签时，必须保留 `basic-server-info` → `query-gmt-server-tab` 两步只读操作，不得省略或因该组合整单拒绝。仅在用户明确要求修改/切换页签且给出目标赛季和剧本时才生成单步 `preview-gmt-server-tab`，缺参则澄清。`apply-gmt-server-tab` 仅由系统确认链路生成。

海外 GMT 战区赛季管理使用模式 T：锁名额预告时间、下赛季开放剧本和结算阶段时长仅赛季进行期可改，匹配下赛季服务器仅匹配期可改。均须 `route_scope:"overseas"` 并单步独立发起，apply 由系统预检确认后生成。

1. 将用户请求拆为按顺序执行的一个或多个“允许调用模式”。每个步骤都必须使用一个模式给出的精确 `path` 和 `args` 模板；不得编造脚本、参数或步骤。
2. `path` 必须逐字使用资料中的绝对路径；`args` 必须是 JSON 字符串数组，模板里的每个元素都要独立保存，不能拼成 Shell 命令。
3. 一个计划最多 10 步。AI 可以拆分用户明确提出且每一步都已登记的顺序动作；不得省略用户动作、补充用户未要求的动作，或把一个步骤的参数混入另一个步骤。步骤按数组顺序执行：任一步出现明确失败或结果未知时，后续步骤一律不执行。
4. `<server_id>` 必须是 3 至 8 位 ASCII 数字，正则为 `[0-9]{3,8}`；在 JSON `args` 中必须作为字符串单独传入，例如 `"6001"`。用户若把环境标签和服号连写，例如 `HMT5000`，其中 `HMT` 是环境描述、`5000` 才是 `<server_id>`；计划只能把 `"5000"` 传给脚本，环境标签仅可写入摘要或描述。其他变量也必须符合对应调用模式的精确格式。
5. 不得把未登记参数、`bash`/`python` 命令、工作目录或环境变量加入计划。Linux 原始脚本支持但本文件未登记的调用形状，仍视为不可调用。
6. 每个请求必须输出受限 JSON 决策：`kind:"operation"` 只在用户请求的每个动作都能精确匹配已登记合同、且步骤总数不超过上限时使用；咨询当前能力、用途、风险、参数或“能否执行”时使用 `kind:"knowledge"` 和空步骤；已登记动作缺少必要信息或存在歧义时使用 `kind:"clarify"` 和空步骤；任一必要动作未登记或组合不受支持时使用 `kind:"reject"` 和空步骤。所有非 `operation` 决策都不得进入确认或执行。
7. 对明确登记范围路由的只读模式和海外 DEV GVG 4 的模式 F 专用合同，用户明确指定国服或海外时，计划根字段使用 `route_scope:"cn"` 或 `route_scope:"overseas"`。它只决定受控 Worker 路由，绝不是脚本参数，不能加入 `args`，也不包含 URL、账号、任务 ID、IP 或其他私有配置。
8. 已登记动作缺少合法服号、范围查询缺少国服/海外范围，或需在已登记意图之间消歧时，应返回 `kind:"clarify"` 并说明需要补充的信息，例如：

   ```json
   {"kind":"clarify","summary":"需要补充查询国服还是海外范围","steps":[]}
   ```

9. 本文件只规定可生成的调用形状；模型生成后仍会经过严格 JSON 校验、本地防火墙、调用合同校验和群内确认。资料中的“查询”不等于无需确认，也不表示不会接触远端服务器。

## 允许调用模式

### 模式 A：查询测试服基础信息与剧本数据（basic_info.sh）

- **用途**：读取测试服基础状态、当前时间、按剧本反查所有服务器、查询玩家账号历史赛季与积分。
- **精确脚本路径**：`/home/serverGeneralScript/basic_info.sh`
- **已登记参数数组模板**：
  - **A1. 单服基础信息**：`["<server_id>"]`
    - 匹配：`查询 6001 服基础信息`、`查看 6001 服务器当前状态`、`查看 6001 服开服信息`、`检查 6001 服版本和进程`、`查询 6000 服当前剧本`、`6000 服现在是什么剧本`。
  - **A2. 单服当前时间**：`["<server_id>", "ctime"]`
    - 匹配：`查询 5000 服当前时间`、`查看 5000 服服务器时间`。
    - 海外集群 `4` 的查时（「查海外 DEV GVG 时间」「海外 GVG 4 当前时间」、`overseas_devgvg`）使用 `basic-overseas-cluster-4-ctime`，固定参数 `["4", "ctime"]`。用户明确指定海外时，在根对象设置 `route_scope:"overseas"`，作为单步只读查询。只说「4」时先澄清环境。此固定参数不属于 `<server_id>`。
  - **A3. 按剧本反查指定范围的所有服务器**：`["ssinfo", "<scenario>"]`
    - 匹配：`查询国服所有剧本为 1000 的服务器`、`查询海外所有剧本为 1000 的服务器`、`查询国服有哪些 1000 剧本服务器`、`查询海外有哪些 1000 剧本服务器`。
    - 计划必须额外使用根字段 `route_scope:"cn"` 或 `route_scope:"overseas"`，由对应 Worker 的私有 Muliu profile 执行；脚本参数始终只有 `ssinfo` 和剧本号，绝不能添加“国服”或“海外”参数。未指定范围时必须要求补充。
  - **A4. 查询账号经历过的赛季**：`["ssnum", "<account>"]`
    - 匹配：`查询账号 xxx 经历过的赛季`、`查看玩家账号 xxx 历史赛季`。
  - **A5. 查询玩家赛季积分**：`["<server_id>", "<user_id>"]`
    - 匹配：`查询 5000 服玩家 123456 的赛季积分`。
- **预期输出**：目标服配置版本；或指定剧本匹配到的服务器列表；或账号赛季积分记录。
- **远端影响**：均为只读查询，不修改任何远端数据。

标准计划示例：

```json
{
  "kind": "operation",
  "summary": "查询 6001 服基础信息",
  "steps": [
    {
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": ["6001"],
      "description": "查询 6001 服基础信息、版本、开服时间和进程状态"
    }
  ]
}
```

```json
{
  "kind": "operation",
  "route_scope": "cn",
  "summary": "查询国服 2001 剧本的所有服务器",
  "steps": [
    {
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": ["ssinfo", "2001"],
      "description": "查询国服范围内归属 2001 剧本的所有服务器信息"
    }
  ]
}
```

### 模式 B：关服

- **用途**：关闭一个明确指定的测试服。
- **匹配的自然语言**：`关 5000 服`、`关闭 5000 服务器`、`5000 服正常关服`。
- **精确脚本路径**：`/home/serverGeneralScript/shutdown`
- **精确参数数组模板**：`["<server_id>"]` 或 `["<server_id>", "<shutdown_mode>"]`。
- **参数顺序**：第 1 项必须是 3 至 8 位数字服务器编号；第 2 项如提供，只能是 `normal`、`kill`、`autokill`、`gvgzone` 或 `gvgdaemon`。
- **远端影响**：停止目标服 game 与 Zone 服务；`kill`、`autokill` 等模式可能强制终止进程。此操作会造成目标测试服中断，仍必须先在群内确认。

标准计划示例：

```json
{
  "kind": "operation",
  "summary": "关闭 5000 服",
  "steps": [
    {
      "path": "/home/serverGeneralScript/shutdown",
      "args": ["5000"],
      "description": "正常关闭 5000 服 game 与 Zone 服务"
    }
  ]
}
```

### 模式 C：启动测试服

- **用途**：启动一个明确指定的测试服的 Zone 和游戏逻辑服务。
- **匹配的自然语言**：`启动 5000 服`、`开 5000 服务器`、`启动 5000 服游戏服务`。
- **精确脚本路径**：`/home/serverGeneralScript/start`
- **精确参数数组模板**：`["<server_id>"]` 或 `["<server_id>", "noz"]`
- **参数顺序**：第 1 项必须是 3 至 8 位数字服务器编号；第 2 项如提供，只能是 `noz`。
- **远端影响**：启动目标服服务；脚本返回成功不等同于服务已完全就绪，执行后应再查询基础信息核对。

### 模式 D：清服

- **用途**：停止一个明确指定的测试服并清理其逻辑与 Zone 数据。
- **匹配的自然语言**：`清 5000 服`、`清档 5000`、`重置 5000 测试服`。
- **精确脚本路径**：`/home/serverGeneralScript/clear`
- **精确参数数组模板**：`["<server_id>"]`、`["<server_id>", "by"]` 或 `["<server_id>", "noby"]`
- **参数顺序**：第 1 项必须是 3 至 8 位数字服务器编号；第 2 项如提供，只能是 `by` 或 `noby`。
- **远端影响**：会关服并清理目标逻辑与 Zone 数据，属于破坏性操作；仍必须先在群内确认。

### 模式 E：修改赛季、剧本或正式开服时间

- 普通游戏服修改自身赛季、剧本用 `modify-game-config`，不是模式 S 的 GMT 选服页签，也不是模式 T 的战区赛季管理。仅在明确要求修改页签或战区配置时使用对应专用模式。
- 例「海外 6020 清档，改成 5 赛季 10 剧本，起服」：按 **D → E → C** 生成同一份计划，整单群内确认一次。服号按资产登记选区，省略 `route_scope`；不要漏步、交换赛季和剧本或要求拆单。
  1. `clear-server`，`params:{"server_id":"6020"}`，清档。
  2. `modify-game-config`，`params:{"server_id":"6020","season":"5","scenario":"10"}`，修改本服赛季和剧本。
  3. `start-server`，`params:{"server_id":"6020"}`，起服。

- **精确脚本路径**：`/home/serverGeneralScript/modify_game_config.sh`
- **赛季和剧本**：`["<server_id>", "<season>", "<scenario>"]`。匹配「把 5000 服改为赛季 3、剧本 2003」。三个参数均为独立的十进制数字字符串。
- **正式开服时间**：`["<server_id>", "--formal-open-time", "<timestamp>"]`。匹配「改正式开服时间」「设置正式开服时间」「正式对外开放时间」或明确要求设置 `NSLG_OPEN_SERVER_TIME`，例如「改 5000 服正式开服时间为 2030 年 12 月 1 日 10 点」。时间沿用模式 F 的北京时间转换规则。脚本核对新值晚于 Debug 模拟开服时间后，备份并写入单个配置项，随后回读。
- 「开服时间」「开服时候的时间」或「模拟开服时间」且未明确说正式、对外时，沿用模式 F 的 Debug 模拟开服时间语义，例如「改 5000 服开服时间为 2026 年 12 月 7 日 10 点」。查询正式开服时间用 A1，只读查看 `NSLG_OPEN_SERVER_TIME`.
- 两种写入均使用现有群内确认流程。

### 模式 F：检查或设置 Debug 开服时间

- **用途**：检查或修改一个明确指定测试服的 Debug 开服时间配置。
- **海外 DEV GVG 4**（`overseas_devgvg`）直接用中心号，不用国服 2022。仅允许单步显式 `route_scope:"overseas"`。检查 `check-overseas-gvg-start-time` 用 `["4"]`，还原/使用当前时间 `reset-overseas-gvg-start-time` 用 `["4","ctime","--backup","yes"]`，指定时间 `set-overseas-gvg-start-time` 用 `["4","<timestamp>","--backup","yes"]`。三种均需确认。只说 GVG 4 时先澄清地区。
- **匹配的自然语言**：`检查 5000 服开服时间配置`、`5000 服使用当前开服时间`、`设置 5000 服开服时间戳 1790820000`、`设置 5000 服开服时的时间为 2026 年 12 月 1 日 10 点`。这里的「开服时的时间」指 Debug 模拟开服时间。
- **精确脚本路径**：`/home/serverGeneralScript/starttime`
- **精确参数数组模板**：`["<server_id>"]`、`["<server_id>", "ctime", "--backup", "yes"]` 或 `["<server_id>", "<timestamp>", "--backup", "yes"]`
- **参数顺序**：服务器编号必须为数字。使用 `ctime` 或指定时间均属写入，必须带 `--backup yes`。
- **国服 GVG 修改开服时间的主节点服号**：`weeklygvg`（中心号 4）→ `2022`，`devgvg`（中心号 260005）→ `2026`，`qagvg`（中心号 260006）→ `2028`。
- **时间参数**：`<timestamp>` 位置不要自行换算——用户说日期时间时写北京时间 `YYYY-MM-DDTHH:MM`（如 `2026-11-07T10:00`），由系统确定性换算为时间戳并在确认卡显示可读时间；用户直接给数字时间戳时原样填写；没说具体几点时先澄清。
- **远端影响**：带时间参数时会改写远端配置或时间戳文件；仍必须先在群内确认。

### 模式 G：检查起服失败原因

- **用途**：读取一个明确指定测试服的固定 supervisor 启动日志，并提取近期启动异常信号。
- **匹配的自然语言**：`检查 5000 服起服失败原因`、`查询 5000 服启动失败日志`、`5000 服为什么起不来`、`查看 5000 服启动报错`。
- **精确脚本路径**：`/home/serverGeneralScript/server_log_query.py`
- **精确参数数组模板**：`["--server-id", "<server_id>", "--profile", "startup_errors", "--max-lines", "50"]`
- **参数顺序**：必须逐字使用以上选项与固定 profile；只替换合法数字 `<server_id>`。
- **预期输出**：固定 supervisor 日志中的 `error`、`fail`、`exception`、`fatal`、`panic`、`listen` 或 `traceback` 信号；无匹配时会明确显示固定档案未发现匹配日志。
- **远端影响**：只读固定日志档案，不接受任意路径、文件名、关键词或 Shell 参数；仍须群内确认。

### 模式 H：管理 Patch 列表和热更

- **用途**：查询或管理明确指定测试服的 `patch_order_list.json`，以及执行 Patch 热更。
- **匹配的自然语言**：`查询 6001 服务器的 Patch 列表`、`检查 5010 是否存在 avatar_patch_79941 patch`、`核实 5010 服是否包含某个补丁`、`对比 6001 和 6002 的 Patch`、`备份 6001 服 Patch 列表`、`恢复 6001 服 Patch 列表`、`清理 6001 服缺失 Patch 条目`、`热更 6001 服 Patch`。
- **精确脚本路径**：`/home/serverGeneralScript/cc_patch.py`
- **已登记参数数组模板**：
  - 查询单服：`["-s", "<server_id>", "-ck"]`；
  - 对比两服：`["-s", "<server_id_a>", "<server_id_b>", "-ck"]`；
  - 备份或恢复：`["-s", "<server_id>", "-r", "bak"]` 或 `["-s", "<server_id>", "-r", "re"]`；
  - 检查并清理缺失条目：`["-s", "<server_id>", "-ck", "-m"]`；
  - 热更：`["-s", "<server_id>", "-u"]`；
  - 删除指定Patch：`["-s", "<server_id>", "-d", "<patch_file>"]`；
  - 上传/更新指定Patch：`["-s", "<server_id>", "-f", "<patch_name>"]`。
- **远端影响**：查询与对比会读取远端列表；清理缺失条目、恢复备份、删除Patch和热更会修改远端状态，仍须群内确认。

标准计划示例：

```json
{
  "kind": "operation",
  "summary": "查询 6001 服当前 Patch 列表",
  "steps": [
    {
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": ["-s", "6001", "-ck"],
      "description": "查询 6001 服当前 Patch 列表并检查缺失文件"
    }
  ]
}
```

### 模式 I：批量查询多服务器代码版本

- **用途**：读取指定多台服务器或指定环境的当前代码版本（通过并发 SSH 读取各服 release_etc/version.txt）。
- **匹配的自然语言**：`查看海外所有DEV环境服务器代码版本`、`查询海外所有DEV环境代码版本`、`查看港澳台DEV代码版本`、`查询韩服DEV代码版本`、`查看国服weekly代码版本`、`查看 5000,5001 服务器代码版本`。
- **精确脚本路径**：`/home/serverGeneralScript/batch_server_query.py`
- **已登记参数数组模板**：`["--servers", "<server_ids>", "--label", "<label>"]`
- **参数顺序**：固定为 4 个参数：
  1. `--servers`
  2. `<server_ids>`：逗号分隔的合法服号列表，例如 `"5000,5001,6000,6001"`。
  3. `--label`
  4. `<label>`：查询概述标签，例如 `"海外所有DEV环境"`。
<!-- ENVIRONMENT_MAPPING:BEGIN -->
#### 环境服号映射（自动生成）

> 唯一来源：`config/server_environments.json`。环境成员只在区域的 `environments` 中登记一次；跨区域环境由 `groups` 的选择器派生，禁止在本文件手写或复制服号列表。

- `国服weekly环境`：`2003,2005,2010,2015,2016,2017,2019,2213,2018,2020,2022`
- `国服QA环境`：`2006,2007,2008,2011,2212,2028`
- `国服noversion环境`：`2110,2009,2004,2002,2214,2021,2030,2031,2026,2032`
- `国服前瞻环境`：`9800,2014`
- `港澳台DEV环境`：`5000,5001`
- `港澳台weekly环境`：`5010,5011,5012,5013`
- `港澳台QA环境`：`5020,5021`
- `全球服DEV环境`：`5500,5501`
- `全球服weekly环境`：`5510,5511`
- `全球服QA环境`：`5520,5521`
- `全球服lqa环境`：`5200`
- `韩服DEV环境`：`6000,6001`
- `韩服weekly环境`：`6010,6011`
- `韩服QA环境`：`6020,6021`
- `韩服提审环境`：`6100,6101`
- `越南服DEV环境`：`7001,7002`
- `越南服weekly环境`：`7010,7011`
- `越南服QA环境`：`7020`
- `越南服lqa环境`：`5201,5202`
- `海外所有DEV环境`：`5000,5001,5500,5501,6000,6001,7001,7002`
- `海外所有weekly环境`：`5010,5011,5012,5013,5510,5511,6010,6011,7010,7011`
- `海外所有QA环境`：`5020,5021,5520,5521,6020,6021,7020`
- 国服 Weekly GVG（weeklygvg，cn，路由 cn，中心号 4）：Debug 开服时间用主节点 2022。
- 国服 DEV GVG（devgvg，cn，路由 cn，中心号 260005）：Debug 开服时间用主节点 2026。
- 国服 QA GVG（qagvg，cn，路由 cn，中心号 260006）：Debug 开服时间用主节点 2028。
- 海外 DEV GVG（overseas_devgvg，hmt、global、kr、vn，路由 overseas，中心号 4）：又称海外 GVG 4、海外集群 4，所列区域 DEV 共用。查时和 Debug 开服时间直接用 4，必须显式 overseas，禁止用 2022。

**标准计划示例**：

```json
{
  "kind": "operation",
  "summary": "批量查询海外所有DEV环境服务器代码版本",
  "steps": [
    {
      "path": "/home/serverGeneralScript/batch_server_query.py",
      "args": ["--servers", "5000,5001,5500,5501,6000,6001,7001,7002", "--label", "海外所有DEV环境"],
      "description": "并发查询 5000,5001,5500,5501,6000,6001,7001,7002 服务器代码版本"
    }
  ]
}
```
<!-- ENVIRONMENT_MAPPING:END -->
- **预期输出**：按目标服务器列表并发汇总版本、对齐表格与版本一致性统计。
- **远端影响**：只并发读取版本文件，不修改任何远端数据。

### 模式 J：清理逻辑服数据库（clear_logic_game.py）

- **用途**：单独清理指定测试服的 Game 游戏逻辑数据库（MongoDB）。
- **匹配的自然语言**：`清理 5000 逻辑服数据库`、`单独清 5000 游戏服数据`。
- **精确脚本路径**：`/home/serverGeneralScript/clear_logic_game.py`
- **精确参数数组模板**：`["<server_id>"]`
- **远端影响**：删除目标服游戏逻辑库集合，破坏性操作，必须群内确认。

### 模式 K：清理战区数据库（clear_zone.py）

- **用途**：单独清理指定测试服的 Zone 战区数据库（MongoDB）。
- **匹配的自然语言**：`清理 5000 战区数据库`、`单独清 5000 zone数据`。
- **精确脚本路径**：`/home/serverGeneralScript/clear_zone.py`
- **精确参数数组模板**：`["<server_id>"]`
- **远端影响**：删除目标服战区库集合，破坏性操作，必须群内确认。

### 模式 L：清理合服数据（cleardb.py）

- **用途**：清理某个**合服来源服**留下的合服数据，便于重新合服或回到合服前状态。它**不是清档**：不清空游戏服数据库，只处理公共库里与该来源服相关的合服记录。
- **匹配的自然语言**：`清除 7001 合服数据`、`清理 7001 的合服数据`、`删除 7001 合服残留`、`越南 清除 7001 合服数据`（7001 为当初合服的起始服 / 来源服）。
- **精确脚本路径**：`/home/serverGeneralScript/cleardb.py`
- **精确参数数组模板**：`["<server_id>"]`，`<server_id>` 为合服来源服编号（3–8 位数字）。
- **远端影响**：在 `nslg_game_common.Combine` 中找出 `lastServerInfo.serverId` 等于该服的合服记录；对其中每个角色，从 `nslg_common.Account` 的 `role_list.<原服>` 与 `role_list.0`（回归服）移除该角色，并删除 `nslg_game_common.AvatarToTargetServer`、`nslg_game_common.Combine` 中的对应记录。破坏性操作，必须群内确认；脚本成功不代表可以安全开始下一次合服，仍需人工核对。
- **与其他清理的区别**：清空游戏服数据（清档）用模式 D（`clear`）；只清逻辑服库 / 战区库用模式 J / K；本模式只清合服数据。

### 模式 M：控制发布模式、GM 面板或外部体验开服（control_is_pub.sh）

- **用途**：对一个明确指定的测试服，执行以下三项彼此独立的操作之一：开启调试 / GM 面板、关闭调试 / GM 面板并切换为发布模式、或走外部体验开服脚本。
- **精确脚本路径**：`/home/serverGeneralScript/control_is_pub.sh`
- **已登记参数数组模板**：
  - 开启调试 / GM 面板：`["<server_id>", "k"]`。
    - 匹配：`开启 5000 服 GM 面板`、`打开 5000 服调试面板`、`关闭 5000 服发布模式`。
  - 关闭调试 / GM 面板并切换发布模式：`["<server_id>", "re"]`。
    - 匹配：`关闭 5000 服 GM 面板`、`关闭 5000 服调试面板`、`开启 5000 服发布模式`。
  - 走外部体验开服脚本：`["<server_id>", "op"]`。
    - 匹配：`用外部开服脚本启动 5000 服`、`按外部体验开服 5000 服`、`执行 5000 服 public_game 开服脚本`。
- **参数顺序**：第 1 项必须是 3 至 8 位数字服务器编号；第 2 项只能是固定字面量 `k`、`re` 或 `op`，分别对应上述三个独立操作。不得以普通“启动 / 开服”请求推断为 `op`；普通启动仍使用 `start` 合同。
- **远端影响**：
  - `k` 会将 `IS_PUBLISH` 和 `NSLG_IS_PUBLISH` 设置为 `false`，开启调试 / GM 面板；
  - `re` 会将两项设置为 `true`，关闭调试 / GM 面板并切换发布模式；
  - `op` 会调用目标服的 `release_bin/public_game.sh` 外部体验开服流程。

  三项均为高影响写操作，必须经群内确认；配置脚本返回成功不等于运行中的服务已经重新读取配置，也不等于游戏内状态已生效。

### 模式 N：执行受控合服（exc_server_merge.sh）

- **用途**：在一个明确指定的来源服节点上生成合服配置，覆盖该节点的合服工具配置，并启动合服工具。
- **匹配的自然语言**：`将 5000 服合到 5001 服，赛季 4、剧本 9`、`5000 合服到 5001，赛季 4 剧本 9`；双目标服：`2010 合服到 2018、2016，赛季 1、剧本 3001`；两个起始服：`5010（赛季 4 剧本 9）和 5011（赛季 5 剧本 10）合到 5012`。
- **精确脚本路径**：`/home/serverGeneralScript/exc_server_merge.sh`
- **精确参数数组模板**：
  - 单起始服、单目标服：`["<source_server_id>", "<target_server_id>", "<season>", "<scenario>"]`；
  - 单起始服、**双目标服**：`["<source_server_id>", "<first_target_server_id>", "<second_target_server_id>", "<season>", "<scenario>"]`；
  - 同一战区的两个起始服、单目标服：`["<source_server_id>", "<target_server_id>", "<season>", "<scenario>", "--also", "<second_source_server_id>", "<second_season>", "<second_scenario>"]`。

  第一个起始服 = 用户先说的那个，它决定执行节点与战区 `<第一个起始服>01`；两个起始服的赛季、剧本可以不同，也可以相同，都要原样写出。**不要自行判断两个起始服是否属于同一战区**——你没有战区数据，战区归属由合服工具第 1 步按 ServerInfo 子服列表校验，不一致会以失败返回；不要因此拒绝或要求澄清。
- **参数顺序**：来源服在第 1 项；随后是 1 或 2 个目标服；最后依次是来源服的赛季、剧本。双目标服不是两次合服：它是一条脚本调用，配置会将两个目标服同时写入 `des_server_id` / `all_des_server_id`。
- **边界**：受控合同只允许以下两种目标结构：一个来源服 → 一个目标服，或一个来源服 → **两个目标服**；两个起始服时只允许一个目标服。暂不开放 3 个及以上目标服、两个起始服加多个目标服。起始服之间、起始服与目标服之间、两个目标服之间均不能重复。所有服号必须属于同一受控路由区域；国服与海外服不能混合。缺少任一参数时必须要求补充，不能猜测。
- **远端影响**：脚本先检查来源服所在机器是否已有合服工具进程（`GROUP=<编号>combine`），**已有则直接停止（exit 2，不生成、不覆盖、不启动）**并提示先确认上一次合服已结束；否则生成配置（生成失败立即停止）、覆盖来源服节点上的 `combine_tool_cluster_config.lua`，再以后台模式（`start_combine_tool.sh -b 1`）启动合服工具，随后每 5 秒用 `combine_status.sh`（与 Server Manager 相同的日志关键字）判定结果，最多等 90 秒（测试服合服通常 20–30 秒）：命中完成关键字返回成功（exit 0），命中失败关键字返回失败（exit 1），超时按异常返回（exit 3）；失败与超时会附带合服进度摘要（停在第几个流程、本次合服的失败记录）、命中的关键字、主控日志结尾（已过滤心跳）、trace 报错行与 nohup 输出，供解读；超时前合服工具已报告失败时首行为「合服卡住」——合服工具遇到失败通常不退出，只会停在当前流程一直等待，这类失败多为数据问题，需人工处理。合服工具合完**不会自动退出**，下一次合服前需先「关闭 X 服的合服工具」（否则合服前检查会拦下）。脚本成功表示合服日志出现了完成标记，数据正确性仍需人工核对。
- **组合请求**：`越南合服，起始服 7001，剧本 4001，赛季 1，目标服 7002，合服结束后关闭 7001 合服进程，7002 起服` 生成按顺序的三步：`exc_server_merge.sh ["7001","7002","1","4001"]` → `stop_combine_tool.sh ["7001"]`（模式 N2，起始服）→ `start ["7002"]`。合服步骤失败（含超时）时后续步骤不会执行。
- **合服日志位置**（来源服所在机器）：`/data/app/game-server` 是指向 `/data/publish/qa-game-server/code/<构建号>/qa-game-server` 的软链接，合服日志在其上一级的 `log/`，即 `readlink -f /data/app/game-server/../log`（构建号随发布变化，不要写死）。主控 `combine_server_gamemanager_<月日时>.log`、报错堆栈 `combine_trace_server_*.log`、进程输出 `nohup.log`；`bak/` 只保留上一次合服的日志。

### 模式 N2：关闭合服工具进程（stop_combine_tool.sh）

- **用途**：仅关闭由合服工具拉起的 `GROUP=combine` 进程。合服工具由模式 N 在**合服起始服（来源服）所在机器**上启动，所以参数是**起始服**编号；合服工具合完不会自动退出，合服结束后需要用本模式关闭。
- **匹配的自然语言**：`关闭 7001 的合服进程`、`停止 7001 服合服工具`、`关闭 7001 的 combine`、`合服结束后关闭 7001 合服进程`（7001 为合服起始服）。
- **精确脚本路径**：`/home/serverGeneralScript/stop_combine_tool.sh`
- **精确参数数组模板**：`["<source_server_id>"]`。
- **参数边界**：`<source_server_id>` 必须是 3 至 8 位数字的**合服起始服**编号（即模式 N 的第 1 个参数；用户说“关闭 X 的合服进程 / 合服工具”时 X 即此参数，不要求是合服目标服）。不得提供 PID、主机、进程名、`kill` / `autokill` 模式或任何额外参数。
- **远端影响**：脚本从受控 `config.ini` 精确定位 `<source_server_id>_game`，仅在该服所在机器执行固定的 `cd /data/app/game-server && bash bin/kill_combine.sh`。它不会关闭普通 `game`、`zone` 或 GVG 进程。属于高影响写操作，必须群内确认；脚本成功仅证明 `kill_combine.sh` 已以成功状态结束，不代表合服数据已经完成或验证。

### 模式 O：免重启热更服务器阈值配置（auto_hotfix_tool.py）

- **用途**：通过自动生成内存 Patch 并触发热更，免重启秒级修改测试服的人数限制、开启阈值、名额等数值配置。
- **匹配的自然语言**：
  - `给 5010 服热更弹劾人数为 1`
  - `帮我设置 5010 服霸业名额为 1`
  - `修改 5010 服弹劾发起同盟人数为 1`
  - `热更 5010 服务器同盟令人数为 1`
  - `把 5010 服 S7 专属建筑开启人数改为 1`
  - `热更 5010 服服务端弹劾人数为 1`（只写服务端侧）
  - `热更 5010 服客户端弹劾人数为 1`（只写客户端侧）
  - `给 5010 服以 common 类型热更霸业名额为 1`
  - `以 battle 类型给 5010 服热更弹劾人数为 1`
  - `清理 5010 服霸业名额的旧版自动补丁`
  - `还原 5010 服霸业名额的自动热更`
- **精确脚本路径**：`/home/serverGeneralScript/auto_hotfix_tool.py`
- **精确参数数组模板**：
  - 默认（双端）：`["-s", "<server_id>", "-k", "<key>", "-v", "<value>"]`。**用户未指定侧别时默认双端**——同时写 `common`（服务端加载）与 `client_avatar`（客户端加载）两份内容相同的补丁，宁可多写一份也不漏写。
  - 只写一侧：`["-s", "<server_id>", "-k", "<key>", "-v", "<value>", "--patch-type", "<patch_type>"]`。
  - 清理旧版：`["-s", "<server_id>", "--cleanup-legacy", "<key>"]`，仅移除早期误挂在 `client_avatar` 类型的旧命名自动 Patch，保留当前 `common` Patch。
  - 完整还原：`["-s", "<server_id>", "--restore-auto", "<key>"]`，移除该服该字段的全部自动 Patch，让原始配置重新加载。
- **侧别约定（Patch 类型决定哪一侧加载该文件）**：

  | 用户说法 | 传入 `--patch-type` | 效果 |
  | --- | --- | --- |
  | 不说明侧别（如「热更弹劾人数为 1」） | **不传** `--patch-type` | 双端两份：`common` + `client_avatar` |
  | 「热更**服务端**」「只改服务端」 | `common` | 只写服务端侧 |
  | 「热更**客户端**」「只改客户端」 | `client_avatar` | 只写客户端侧 |

  **不要因为字段名、脚本名或历史经验自行推断侧别**；用户没说就是双端。这是用户 2026-10-29 明确的省心原则：宁可多做，不要漏做。
- **变量规则**：
  - `<server_id>`：目标测试服编号（3-8位数字，如 `"5010"`）。
  - `<key>`：只能使用下方自动生成中文路由表映射出的已登记 ASCII key；不能直接传中文、真实 Lua 字段名或未登记 key。
  - `<value>`：目标数值（数字字符串，如 `"1"`、`"20"`）。
  - `<patch_type>`：仅在明确指定类型时填写，只允许 `avatar`、`battle`、`center`、`client_account`、`client_avatar`、`common`、`login`、`scene`、`test`、`union`、`unionmirror`。类型决定远端目录和清单 `patch_type`，不能填写路径或任意文本。
- **清理与还原规则**：执行前按服号和字段精确筛选清单中的自动 Patch，先备份清单；清理旧版只处理历史 `client_avatar/auto_patch_...` 文件，完整还原才会移除该字段的所有自动 Patch。两种动作都会更新清单、删除对应自动 `.lua` 文件并重新触发热更。
- **远端影响**：生成、清理或还原 Patch 都会修改目标服运行时配置，高风险操作，必须群内卡片确认。
- **两段式合同**：计划里只写 `-k <key>` 形态（上方模板）。Gateway 校验 key 已登记且启用后，确定性展开为执行形态 `-k <真实字段名> --table <表名> -v <value> --patch-type <类型>`（不说侧别时展开成 `common` + `client_avatar` 两步），清理 / 还原展开为真实字段名；文件末尾的机器合同登记的是执行形态。不要自己输出执行形态。

<!-- HOTFIX_THRESHOLD_REGISTRY:BEGIN -->
#### 已登记热更阈值中文路由（运行时生成）

> 本区块由 Gateway 在每次规划时用热更阈值注册表（`/thresholds` 页面）实时替换；仓库里的静态文件不登记任何阈值。
<!-- HOTFIX_THRESHOLD_REGISTRY:END -->

标准计划示例：

```json
{
  "kind": "operation",
  "summary": "热更 5010 服弹劾发起同盟人数为 1",
  "steps": [
    {
      "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
      "args": ["-s", "5010", "-k", "union_impeach_min", "-v", "1"],
      "description": "热更 5010 服弹劾发起同盟人数阈值为 1"
    }
  ]
}
```

显式类型标准计划示例：

```json
{
  "kind": "operation",
  "summary": "以 common 类型热更 5010 服霸业名额为 1",
  "steps": [
    {
      "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
      "args": ["-s", "5010", "-k", "capital_city_extra_quota", "-v", "1", "--patch-type", "common"],
      "description": "以 common 类型热更 5010 服霸业名额为 1"
    }
  ]
}
```

### 模式 Q：新服开服配置检查（真机 UI 自动化，霸业时间 / 选服开服时间）

- **用途**：新服上线前，用预先登记的测试账号在真机上登录目标服，截取「选服列表中目标服（含开服时间）」与「进入游戏后的霸业页面」两张图，供人核对开服时间与霸业时间配置。由内网 Worker 调用 UI 自动化接口执行，**不经过木流 / GS-1**。
- **匹配的自然语言**：`检查 1800 服开服配置`、`查询 1800 服开服配置情况`、`看下 1800 服霸业时间和开服时间`、`1800 服开服配置检查`；带期望开服时间：`检查 1800 服开服配置，开服时间 11月9日12点`、`1800 服开服时间应该是 2026-11-09 12:00，检查一下开服配置`。
- **精确脚本路径**：`/home/serverGeneralScript/_bot/baye_open_time_check`（虚拟路径，仅用于机器人登记，GS-1 上没有这个文件）
- **精确参数数组模板**：用户没给开服时间时 `["<check_server>"]`；用户给了期望开服时间时 `["<check_server>", "<timestamp>"]`，`<timestamp>` 按通用规则原样写成北京时间 `YYYY-MM-DDTHH:MM`（如“11月9日12点”写 `2026-11-09T12:00`，系统会换算），用户只说日期没说几点时用 `kind:"clarify"` 询问。`<check_server>` 为服号（3–8 位数字），如 `1800`。账号、密码、完整服务器名由 Worker 本地账号表按服号查找，**计划里不能出现账号或密码**。
- **执行方式**：必须**单独发起**，不能和其他操作放在同一个计划里。Worker 提交后立即回复「已提交」，约 3–10 分钟后在同一话题追加结果卡片（含两张截图）。给了期望开服时间且执行机返回了截图识别文字时，卡片附自动判定：开服时间应等于期望值，霸业第一阶段结束应为期望开服时间 + 4 小时。
- **远端影响**：会清除检查手机上游戏的本地数据并重新登录（不影响游戏服数据）；占用检查手机，同一手机上一次未结束时会被拒绝。没给开服时间时不做自动判定，需人工核对截图。

### 模式 R：查询 GVG 拓扑、连接配置及按批次启停

- 海外 DEV GVG、海外 GVG 4 指 `overseas_devgvg`，四区 DEV 共享中心 4。显式 `route_scope:"overseas"`，使用 `list-overseas-gvg-connections`、`preview-overseas-gvg-topology`，参数与国服拓扑同形。停服包含动态发现的依赖服，起服仅起中心，重启不会恢复依赖服。不能把海外 GVG 4 当作国服 Weekly。
- 查 NSLG_GVGZONENUM 或连接配置用 `list-weekly-gvg-config`（国服 weeklygvg，cn）或 `list-overseas-gvg-config`（海外 overseas_devgvg，overseas），只读核对登记的普通游戏服。查询实际关联服、依赖和运行态用拓扑。

- 查询示例「列出国服 Weekly GVG 连接了哪些游戏服」「国服 QA GVG 有哪些关联服」。支持 Weekly、DEV、QA，分别对应 `weeklygvg`、`devgvg`、`qagvg`。
- **国服 GVG 修改开服时间的主节点服号（模式 F）**：`weeklygvg`（中心号 4）→ `2022`，`devgvg`（中心号 260005）→ `2026`，`qagvg`（中心号 260006）→ `2028`。模式 R 不得用这些主节点服号或中心号替代 `scope` 或动态预检。
- 国服拓扑查询合同使用 `kind:"operation"`、`route_scope:"cn"`、单步 `path:"/home/serverGeneralScript/gvg_topology.py"` 和 `args:["list", "<scope>"]`，用用户明确给出的环境填充 `<scope>`。
- Worker 经 Task 89 运行 GS-1 拓扑扫描，报告 GVG 侧运行态和关联服状态。
- GVG 停服自动按拓扑先停关联游戏服，再停所选 GVG。AI 对停服和起服分别生成 `["preview-stop", "<scope>"]` 和 `["preview-start", "<scope>"]`，两种都沿用相应地区的拓扑路径和路由。
- 用户要求重启（如「关掉连着的游戏服，重启 Weekly GVG 中心服」）时，AI 按顺序为同一组 GVG 生成这两个预检步骤。系统会把起服预检调整为停服后的场景，展示两个批次的确认卡。执行器核实停服成功后才启动 GVG。停下的普通游戏服另行起服。`preview-start-after-stop`、`stop` 和 `start` 是系统参数，由模型之外的流程生成。
- **分步发送**：GVG 启停不可和模式 F `starttime` 修改开服时间或普通服启停（如重启 2016）混在同一条消息。按顺序逐条发送，按提示确认并等待当前操作完成后再发下一条。例如「关闭国服 weekly gvg」→「2022 服开服时间设置为当前时间」→「启动国服 weekly gvg」→ 另发「启动 2016 服」。
- **配置变更入口**：「国服 Weekly GVG 只保留 2016 的连接配置」「恢复 GVG 变更单 <单号>」「海外 DEV GVG 只保留 5000 的连接配置」「恢复海外 DEV GVG 变更单 <单号>」。两区也支持单服「海外 DEV GVG 连接 5000」「海外 DEV GVG 断开 5000」，仅限 nil 与本区 4 互换。由 Gateway 直接解析请求，Worker 只读预检后生成确认卡。模型仅能规划连接配置的 `list` 查询。`preview-connect`、`preview-disconnect`、`preview-keep`、`preview-disconnect-all`、`preview-restore` 和 `apply` 都由系统生成。配置写入前核对文件摘要，写后回读，最多 20 台，游戏服重启后加载新配置，不要求修改前先停服。
- **批量置 nil**：支持「把海外连接 GVG 4 的游戏服配置全部置 nil」「断开所有连接海外 DEV GVG 的游戏服」「批量全部置 nil，排除 5000、5001」等写法，也支持国服 Weekly GVG。只扫描本区登记的普通游戏服中当前指向中心 4 的配置，排除项必须属于同区登记普通服，中心节点不在扫描范围内，仍复用变更快照和按单恢复。
- **海外 DEV GVG 保底直启停**：明确带「强制」的「强制重启/强制关闭/强制启动 海外 DEV GVG 4」只生成海外固定 `devgvg` 合同，跳过拓扑扫描，必须由原请求人确认。强制重启严格先停后启，期间不关闭关联游戏服，关联服会短暂报错断连。

### 模式 S：查询或修改测试服的 GMT 选服页签

- **用途**：按服号只读查询 GMT 当前页签归属，或预检明确请求的页签变更。
- **精确路径**：`/home/serverGeneralScript/_bot/gmt_server_tab`，由分区 Worker 直接处理。根据已登记服号选择国服或海外 GMT。此模式的服号必须符合 `[1-9][0-9]{2,7}`。
- **只读查询 `query-gmt-server-tab`**：示例「5201 服在哪个页签」→ `args:["query", "5201"]`。具名 `params` 仅含 `server_id`，不接收赛季、剧本、签名或账号。按标准群内确认卡执行，展示服号、服名、GMT ServerId、当前赛季和剧本。GMT ServerId 是服务器记录 ID，不用它或服名推断独立页签名。
- **A1+S 组合**：示例「查询海外5201服务器信息，并且告诉我他在哪个页签」→ 第一步 `basic-server-info`（`params:{"server_id":"5201"}`），第二步 `query-gmt-server-tab`（`params:{"server_id":"5201"}`）。不声明 `route_scope`。同单只允许同一区域的只读查询。
- **修改预检 `preview-gmt-server-tab`**：示例「把 2003 服的选服页签改为赛季 10、剧本 16」。服号、目标赛季和目标剧本由用户明确指定，缺任一项时澄清。模型只生成独立一步 `args:["preview", "<server_id>", "<season>", "<scenario>"]`。
- **确认变更 `apply-gmt-server-tab`**：Worker 读取现值后，Gateway 向原请求人展示变更前后的赛季和剧本。系统从预检回执生成独立 apply 步骤，经确认后由 Worker 提交并回读。

### 模式 T：海外 GMT 战区赛季配置与下赛季匹配

**用途**：查询海外战区赛季阶段及开放剧本，预检锁名额预告时间、开放剧本、结算阶段时长或下赛季服务器匹配。

- 受控 Worker 路径 `/home/serverGeneralScript/_bot/gmt_season`，只支持海外，必须单步发起。`target_id` 可用海外战区号（如 501201、600001）或已登记的海外普通游戏服号。战区号不要求登记在普通测试服资产表中；只要未登记为国服（cn），规划及语义复核不得仅因未在受控资产表登记而 reject 或 clarify。参数齐全时正常生成 preview/query，由海外 Worker 直连 GMT 实时核验战区归属与成员合法性。
- `query-overseas-season-status` 只读查询，需群内确认。例如「查询海外 501201 战区当前赛季阶段、锁名额预告时间和开放剧本」。
- `preview-overseas-season-prep` 自动预检，修改需原请求人群内确认。例如「把海外 5012 战区的锁名额预告时间改为 2026-12-26 10:00，开放剧本按 17、16 的顺序配置」。`season_start_time` 填用户提供的东八区日期时间（可用「明天10点」），系统转为 `YYYY-MM-DD-HH-MM-SS`，模型无需计算。`scenario_ids` 填保序逗号串如 `17,16`。单改一项时另一项填 `none`，两项不能同时为 `none`。仅阶段 1 可修改。
- `preview-overseas-season-match` 只需目标战区/服号和下赛季目标服号，剧本号可省略。例「给海外战区 501201 匹配下赛季服务器 5013」直接预检，`params` 填 `{"target_id":"501201","next_server_id":["5013"]}`，不追问赛季或剧本。省略 `scenario_id`（或填 `auto`）由海外 Worker 预检读取战区已配置的开放剧本，仅有一个时自动沿用，否则拦截提示。仅阶段 6 可修改，需原请求人群内确认。
- `next_server_id` 是非空数组，每个目标服必须已登记为海外普通服。用户显式给出剧本号时原样传 `scenario_id` 数组：一个剧本适用于全部目标服，或与目标服按顺序一一对应，不得混用数字和 `auto`。例「给海外战区 600001 匹配下赛季服务器 6001 对应剧本 16、5012 对应剧本 17」。匹配 apply 仅接受预检锁定的数字剧本号和 SHA-256 签名。
- `preview-overseas-season-durations` 设置结算阶段时长，仅在阶段 1（赛季进行期）开放，不能改阶段 1 自身。`stage_id`：2=锁名额预告期、3=结算预告期、4=本服组队期、5=跨服组队期、6=匹配期、7=公示期、8=关服期（关服时长）。改匹配期时长不是匹配下赛季服务器，改关服时长不是立即关服。
- `stage_id` 和 `duration` 均为非空等长数组，只填用户指定的阶段，不得重复。时长保留原文（如 `0秒`、`1天10小时`、`1d10h30m`，纯数字为秒），系统换算成非负整数秒，模型不要心算。每项不能超过阶段 1 时长。预检展示各阶段预计结束时间（UTC+8），原请求人群内确认后才修改。
  - 单改「海外 601001 战区结算预告期改为 2 天」：`{"target_id":"601001","stage_id":["3"],"duration":["2 天"]}`。
  - 多改「把海外 6010 的匹配期时长改为 10 分钟，公示期改为 5 分钟」：`{"target_id":"6010","stage_id":["6","7"],"duration":["10 分钟","5 分钟"]}`。
- `apply-overseas-season-prep`、`apply-overseas-season-match`、`apply-overseas-season-durations` 仅由系统确认链路生成。提交前重新读取并验证状态，写后回读。结果未知时先核对现状。

## 维护要求

新增可执行模式时，在同一次修改中更新本文件的自然语言映射、精确模板和文件末尾的机器可校验合同，并为该模式及其与其他已登记动作的组合补充本地测试。本地资料和调用合同负责让 AI 生成合规 `path + args`；任务入口脚本只负责根目录、普通文件、固定 argv 与 `shell=False`，不应再维护第二份服务器端业务白名单或按扩展名决定能否执行。脚本必须已放入本机 `knowledge/scripts/` 作为阅读参考，并确认实际部署在 GS-1 的相同路径；通过本地测试后才可供机器人执行。

<!-- MULIU_CALL_CONTRACTS
{
  "max_plan_steps": 10,
  "contracts": [
    {
      "name": "basic-server-info",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "read"
    },
    {
      "name": "basic-server-ctime",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": [
        "{server_id}",
        "ctime"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "read"
    },
    {
      "name": "basic-overseas-cluster-4-ctime",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": ["4", "ctime"],
      "variables": {},
      "runner": "bash",
      "risk": "read",
      "route_scopes": ["overseas"]
    },
    {
      "name": "basic-scenario-servers-info",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": [
        "ssinfo",
        "{scenario}"
      ],
      "variables": {
        "scenario": "[0-9]{1,8}"
      },
      "runner": "bash",
      "risk": "read",
      "route_scopes": [
        "cn",
        "overseas"
      ]
    },
    {
      "name": "basic-account-season-history",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": [
        "ssnum",
        "{account}"
      ],
      "variables": {
        "account": "[A-Za-z0-9_.-]{1,64}"
      },
      "runner": "bash",
      "risk": "read"
    },
    {
      "name": "basic-player-season-score",
      "path": "/home/serverGeneralScript/basic_info.sh",
      "args": [
        "{server_id}",
        "{user_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "user_id": "[0-9]{1,16}"
      },
      "runner": "bash",
      "risk": "read"
    },
    {
      "name": "shutdown-normal",
      "path": "/home/serverGeneralScript/shutdown",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "shutdown-overseas-devgvg",
      "path": "/home/serverGeneralScript/shutdown",
      "args": ["devgvg"],
      "variables": {},
      "runner": "bash",
      "risk": "write",
      "route_scopes": ["overseas"],
      "backend": "muliu"
    },
    {
      "name": "start-overseas-devgvg",
      "path": "/home/serverGeneralScript/start",
      "args": ["devgvg"],
      "variables": {},
      "runner": "bash",
      "risk": "write",
      "route_scopes": ["overseas"],
      "backend": "muliu"
    },
    {
      "name": "shutdown-mode",
      "path": "/home/serverGeneralScript/shutdown",
      "args": [
        "{server_id}",
        "{shutdown_mode}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "shutdown_mode": "normal|kill|autokill|gvgzone|gvgdaemon"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "start-server",
      "path": "/home/serverGeneralScript/start",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "start-game-only",
      "path": "/home/serverGeneralScript/start",
      "args": [
        "{server_id}",
        "noz"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "clear-server",
      "path": "/home/serverGeneralScript/clear",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "clear-server-opening-time",
      "path": "/home/serverGeneralScript/clear",
      "args": [
        "{server_id}",
        "{clear_mode}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "clear_mode": "by|noby"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "modify-game-config",
      "path": "/home/serverGeneralScript/modify_game_config.sh",
      "args": [
        "{server_id}",
        "{season}",
        "{scenario}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "season": "[0-9]{1,8}",
        "scenario": "[0-9]{1,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "set-formal-open-time",
      "path": "/home/serverGeneralScript/modify_game_config.sh",
      "args": ["{server_id}", "--formal-open-time", "{timestamp}"],
      "variables": {"server_id": "[0-9]{3,8}", "timestamp": "[0-9]{9,12}"},
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "enable-gm-panel",
      "path": "/home/serverGeneralScript/control_is_pub.sh",
      "args": [
        "{server_id}",
        "k"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "disable-gm-panel-enable-publish-mode",
      "path": "/home/serverGeneralScript/control_is_pub.sh",
      "args": [
        "{server_id}",
        "re"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "start-external-experience-server",
      "path": "/home/serverGeneralScript/control_is_pub.sh",
      "args": [
        "{server_id}",
        "op"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "merge-single-source-single-target",
      "path": "/home/serverGeneralScript/exc_server_merge.sh",
      "args": [
        "{source_server_id}",
        "{target_server_id}",
        "{season}",
        "{scenario}"
      ],
      "variables": {
        "source_server_id": "[0-9]{3,8}",
        "target_server_id": "[0-9]{3,8}",
        "season": "[0-9]{1,8}",
        "scenario": "[0-9]{1,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "merge-single-source-two-targets",
      "path": "/home/serverGeneralScript/exc_server_merge.sh",
      "args": [
        "{source_server_id}",
        "{first_target_server_id}",
        "{second_target_server_id}",
        "{season}",
        "{scenario}"
      ],
      "variables": {
        "source_server_id": "[0-9]{3,8}",
        "first_target_server_id": "[0-9]{3,8}",
        "second_target_server_id": "[0-9]{3,8}",
        "season": "[0-9]{1,8}",
        "scenario": "[0-9]{1,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "merge-two-sources-single-target",
      "path": "/home/serverGeneralScript/exc_server_merge.sh",
      "args": [
        "{source_server_id}",
        "{target_server_id}",
        "{season}",
        "{scenario}",
        "--also",
        "{second_source_server_id}",
        "{second_season}",
        "{second_scenario}"
      ],
      "variables": {
        "source_server_id": "[0-9]{3,8}",
        "target_server_id": "[0-9]{3,8}",
        "season": "[0-9]{1,8}",
        "scenario": "[0-9]{1,8}",
        "second_source_server_id": "[0-9]{3,8}",
        "second_season": "[0-9]{1,8}",
        "second_scenario": "[0-9]{1,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "stop-combine-tool",
      "path": "/home/serverGeneralScript/stop_combine_tool.sh",
      "args": [
        "{source_server_id}"
      ],
      "variables": {
        "source_server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "check-overseas-gvg-start-time",
      "path": "/home/serverGeneralScript/starttime",
      "args": ["4"], "variables": {},
      "runner": "bash", "risk": "write", "route_scopes": ["overseas"]
    },
    {
      "name": "reset-overseas-gvg-start-time",
      "path": "/home/serverGeneralScript/starttime",
      "args": ["4", "ctime", "--backup", "yes"], "variables": {},
      "runner": "bash", "risk": "write", "route_scopes": ["overseas"]
    },
    {
      "name": "set-overseas-gvg-start-time",
      "path": "/home/serverGeneralScript/starttime",
      "args": ["4", "{timestamp}", "--backup", "yes"], "variables": {"timestamp": "[0-9]{9,12}"},
      "runner": "bash", "risk": "write", "route_scopes": ["overseas"]
    },
    {
      "name": "check-start-time",
      "path": "/home/serverGeneralScript/starttime",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "set-start-time-current",
      "path": "/home/serverGeneralScript/starttime",
      "args": [
        "{server_id}",
        "ctime",
        "--backup",
        "yes"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "set-start-time-timestamp",
      "path": "/home/serverGeneralScript/starttime",
      "args": [
        "{server_id}",
        "{timestamp}",
        "--backup",
        "yes"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "timestamp": "[0-9]{9,12}"
      },
      "runner": "bash",
      "risk": "write"
    },
    {
      "name": "startup-failure-diagnosis",
      "path": "/home/serverGeneralScript/server_log_query.py",
      "args": [
        "--server-id",
        "{server_id}",
        "--profile",
        "startup_errors",
        "--max-lines",
        "50"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "read"
    },
    {
      "name": "single-server-patch-list-check",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id}",
        "-ck"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "read"
    },
    {
      "name": "two-server-patch-list-compare",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id_a}",
        "{server_id_b}",
        "-ck"
      ],
      "variables": {
        "server_id_a": "[0-9]{3,8}",
        "server_id_b": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "read"
    },
    {
      "name": "patch-list-backup-or-restore",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id}",
        "-r",
        "{patch_recovery_mode}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "patch_recovery_mode": "bak|re"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "patch-list-check-and-clean-missing",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id}",
        "-ck",
        "-m"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "patch-hot-update",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id}",
        "-u"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "batch-servers-version-query",
      "path": "/home/serverGeneralScript/batch_server_query.py",
      "args": [
        "--servers",
        "{server_ids}",
        "--label",
        "{label}"
      ],
      "variables": {
        "server_ids": "[0-9]{3,8}(,[0-9]{3,8})*",
        "label": "[^\"'\\n\\r]{1,64}"
      },
      "runner": "python3.7",
      "risk": "read"
    },
    {
      "name": "patch-delete-item",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id}",
        "-d",
        "{patch_file}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "patch_file": "[A-Za-z0-9_.-]{1,64}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "patch-upload-item",
      "path": "/home/serverGeneralScript/cc_patch.py",
      "args": [
        "-s",
        "{server_id}",
        "-f",
        "{patch_name}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "patch_name": "[A-Za-z0-9_.-]{1,64}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "clear-logic-game",
      "path": "/home/serverGeneralScript/clear_logic_game.py",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "clear-zone",
      "path": "/home/serverGeneralScript/clear_zone.py",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "clear-db",
      "path": "/home/serverGeneralScript/cleardb.py",
      "args": [
        "{server_id}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "hotfix-threshold-apply",
      "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
      "args": [
        "-s",
        "{server_id}",
        "-k",
        "{field}",
        "--table",
        "{table}",
        "-v",
        "{value}",
        "--patch-type",
        "{patch_type}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "field": "[A-Za-z_][A-Za-z0-9_]{0,63}",
        "table": "[A-Za-z_][A-Za-z0-9_]{0,63}",
        "value": "[0-9]{1,16}",
        "patch_type": "avatar|battle|center|client_account|client_avatar|common|login|scene|test|union|unionmirror"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "hotfix-threshold-apply-multi-table",
      "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
      "args": [
        "-s",
        "{server_id}",
        "-k",
        "{field}",
        "--table",
        "{table}",
        "--table",
        "{table2}",
        "-v",
        "{value}",
        "--patch-type",
        "{patch_type}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "field": "[A-Za-z_][A-Za-z0-9_]{0,63}",
        "table": "[A-Za-z_][A-Za-z0-9_]{0,63}",
        "table2": "[A-Za-z_][A-Za-z0-9_]{0,63}",
        "value": "[0-9]{1,16}",
        "patch_type": "avatar|battle|center|client_account|client_avatar|common|login|scene|test|union|unionmirror"
      },
      "repeat": ["--table", "{table2}"],
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "cleanup-legacy-auto-hotfix",
      "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
      "args": [
        "-s",
        "{server_id}",
        "--cleanup-legacy",
        "{field}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "field": "[A-Za-z_][A-Za-z0-9_]{0,63}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "restore-auto-hotfix",
      "path": "/home/serverGeneralScript/auto_hotfix_tool.py",
      "args": [
        "-s",
        "{server_id}",
        "--restore-auto",
        "{field}"
      ],
      "variables": {
        "server_id": "[0-9]{3,8}",
        "field": "[A-Za-z_][A-Za-z0-9_]{0,63}"
      },
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "baye-open-time-check",
      "path": "/home/serverGeneralScript/_bot/baye_open_time_check",
      "args": [
        "{check_server}"
      ],
      "variables": {
        "check_server": "[0-9]{3,8}"
      },
      "runner": "bash",
      "risk": "write",
      "backend": "baye_check"
    },
    {
      "name": "baye-open-time-check-with-time",
      "path": "/home/serverGeneralScript/_bot/baye_open_time_check",
      "args": [
        "{check_server}",
        "{timestamp}"
      ],
      "variables": {
        "check_server": "[0-9]{3,8}",
        "timestamp": "[0-9]{9,12}"
      },
      "runner": "bash",
      "risk": "write",
      "backend": "baye_check"
    },
    {
      "name": "list-cn-gvg-connections",
      "path": "/home/serverGeneralScript/gvg_topology.py",
      "args": ["list", "{scope}"],
      "variables": {"scope": "weeklygvg|devgvg|qagvg"},
      "runner": "python3.7",
      "risk": "read",
      "route_scopes": ["cn"]
    },
    {
      "name": "preview-cn-gvg-topology",
      "path": "/home/serverGeneralScript/gvg_topology.py",
      "args": ["{preview_mode}", "{scope}"],
      "variables": {"preview_mode": "preview-stop|preview-start|preview-start-after-stop", "scope": "weeklygvg|devgvg|qagvg"},
      "runner": "python3.7",
      "risk": "read",
      "route_scopes": ["cn"]
    },
    {
      "name": "apply-cn-gvg-topology",
      "path": "/home/serverGeneralScript/gvg_topology.py",
      "args": ["{operation}", "{scope}", "{signature}"],
      "variables": {"operation": "stop|start", "scope": "weeklygvg|devgvg|qagvg", "signature": "[a-f0-9]{64}"},
      "runner": "python3.7",
      "risk": "write"
    },
    {
      "name": "list-overseas-gvg-connections",
      "path": "/home/serverGeneralScript/gvg_topology.py",
      "args": ["list", "{scope}"], "variables": {"scope": "overseas_devgvg"},
      "runner": "python3.7", "risk": "read", "route_scopes": ["overseas"]
    },
    {
      "name": "preview-overseas-gvg-topology",
      "path": "/home/serverGeneralScript/gvg_topology.py",
      "args": ["{preview_mode}", "{scope}"],
      "variables": {"preview_mode": "preview-stop|preview-start|preview-start-after-stop", "scope": "overseas_devgvg"},
      "runner": "python3.7", "risk": "read", "route_scopes": ["overseas"]
    },
    {
      "name": "apply-overseas-gvg-topology",
      "path": "/home/serverGeneralScript/gvg_topology.py",
      "args": ["{operation}", "{scope}", "{signature}"],
      "variables": {"operation": "stop|start", "scope": "overseas_devgvg", "signature": "[a-f0-9]{64}"},
      "runner": "python3.7", "risk": "write"
    },
    {
      "name": "list-weekly-gvg-config",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["list", "weeklygvg"], "variables": {},
      "runner": "bash", "risk": "read", "route_scopes": ["cn"], "backend": "gvg_query"
    },
    {
      "name": "list-overseas-gvg-config",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["list", "overseas_devgvg"], "variables": {},
      "runner": "bash", "risk": "read", "route_scopes": ["overseas"], "backend": "gvg_query"
    },
    {
      "name": "preview-weekly-gvg-switch",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["{mode}", "weeklygvg", "{server_id}"],
      "variables": {"mode": "preview-connect|preview-disconnect", "server_id": "[0-9]{3,8}"},
      "runner": "bash", "risk": "read", "route_scopes": ["cn"], "backend": "gvg_query"
    },
    {
      "name": "preview-weekly-gvg-disconnect-all",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["preview-disconnect-all", "weeklygvg", "{exclude_server_ids}"],
      "variables": {"exclude_server_ids": "none|[0-9]{3,8}(?:,[0-9]{3,8}){0,19}"},
      "runner": "bash", "risk": "read", "route_scopes": ["cn"], "backend": "gvg_query"
    },
    {
      "name": "preview-overseas-gvg-disconnect-all",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["preview-disconnect-all", "overseas_devgvg", "{exclude_server_ids}"],
      "variables": {"exclude_server_ids": "none|[0-9]{3,8}(?:,[0-9]{3,8}){0,19}"},
      "runner": "bash", "risk": "read", "route_scopes": ["overseas"], "backend": "gvg_query"
    },
    {
      "name": "preview-overseas-gvg-switch",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["{mode}", "overseas_devgvg", "{server_id}"],
      "variables": {"mode": "preview-connect|preview-disconnect|preview-keep", "server_id": "[0-9]{3,8}"},
      "runner": "bash", "risk": "read", "route_scopes": ["overseas"], "backend": "gvg_query"
    },
    {
      "name": "preview-overseas-gvg-restore",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["preview-restore", "overseas_devgvg", "{change_id}"], "variables": {"change_id": "[0-9a-f]{16}"},
      "runner": "bash", "risk": "read", "route_scopes": ["overseas"], "backend": "gvg_query"
    },
    {
      "name": "apply-overseas-gvg-config",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["apply", "overseas_devgvg", "{change_id}", "{server_ids}"],
      "variables": {"change_id": "[0-9a-f]{16}", "server_ids": "[0-9]{3,8}(?:,[0-9]{3,8}){0,19}"},
      "runner": "bash", "risk": "write", "backend": "gvg_change"
    },
    {
      "name": "preview-weekly-gvg-keep",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["preview-keep", "weeklygvg", "{server_id}"],
      "variables": {"server_id": "[0-9]{3,8}"},
      "runner": "bash",
      "risk": "read",
      "route_scopes": ["cn"],
      "backend": "gvg_query"
    },
    {
      "name": "preview-weekly-gvg-restore",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["preview-restore", "weeklygvg", "{change_id}"],
      "variables": {"change_id": "[0-9a-f]{16}"},
      "runner": "bash",
      "risk": "read",
      "route_scopes": ["cn"],
      "backend": "gvg_query"
    },
    {
      "name": "apply-weekly-gvg-config",
      "path": "/home/serverGeneralScript/_bot/gvg_connection",
      "args": ["apply", "weeklygvg", "{change_id}", "{server_ids}"],
      "variables": {"change_id": "[0-9a-f]{16}", "server_ids": "[0-9]{3,8}(?:,[0-9]{3,8}){0,19}"},
      "runner": "bash",
      "risk": "write",
      "backend": "gvg_change"
    },
    {
      "name": "query-gmt-server-tab",
      "path": "/home/serverGeneralScript/_bot/gmt_server_tab",
      "args": ["query", "{server_id}"],
      "variables": {"server_id": "[1-9][0-9]{2,7}"},
      "runner": "bash",
      "risk": "read",
      "backend": "gmt_tab"
    },
    {
      "name": "preview-gmt-server-tab",
      "path": "/home/serverGeneralScript/_bot/gmt_server_tab",
      "args": ["preview", "{server_id}", "{season}", "{scenario}"],
      "variables": {"server_id": "[1-9][0-9]{2,7}", "season": "[0-9]{1,8}", "scenario": "[0-9]{1,8}"},
      "runner": "bash",
      "risk": "read",
      "backend": "gmt_tab"
    },
    {
      "name": "apply-gmt-server-tab",
      "path": "/home/serverGeneralScript/_bot/gmt_server_tab",
      "args": ["apply", "{server_id}", "{season}", "{scenario}", "{signature}"],
      "variables": {"server_id": "[1-9][0-9]{2,7}", "season": "[0-9]{1,8}", "scenario": "[0-9]{1,8}", "signature": "[a-f0-9]{64}"},
      "runner": "bash",
      "risk": "write",
      "backend": "gmt_tab"
    },
    {
      "name": "query-overseas-season-status",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["query-status", "{target_id}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}"},
      "runner": "bash", "risk": "read", "backend": "gmt_season", "route_scopes": ["overseas"]
    },
    {
      "name": "preview-overseas-season-prep",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["preview-prep", "{target_id}", "{season_start_time}", "{scenario_ids}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}", "season_start_time": "(?:none|[0-9]{4}(?:-[0-9]{2}){5})", "scenario_ids": "(?:none|[1-9][0-9]{0,7}(?:,[1-9][0-9]{0,7})*)"},
      "runner": "bash", "risk": "read", "backend": "gmt_season", "route_scopes": ["overseas"]
    },
    {
      "name": "apply-overseas-season-prep",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["apply-prep", "{target_id}", "{season_start_time}", "{scenario_ids}", "{signature}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}", "season_start_time": "(?:none|[0-9]{4}(?:-[0-9]{2}){5})", "scenario_ids": "(?:none|[1-9][0-9]{0,7}(?:,[1-9][0-9]{0,7})*)", "signature": "[a-f0-9]{64}"},
      "runner": "bash", "risk": "write", "backend": "gmt_season", "route_scopes": ["overseas"]
    },
    {
      "name": "preview-overseas-season-durations",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["preview-durations", "{target_id}", "{stage_id}", "{duration}"],
      "repeat": ["{stage_id}", "{duration}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}", "stage_id": "[2-8]", "duration": "[0-9]{1,8}"},
      "runner": "bash", "risk": "read", "backend": "gmt_season", "route_scopes": ["overseas"]
    },
    {
      "name": "apply-overseas-season-durations",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["apply-durations", "{target_id}", "{stage_id}", "{duration}", "{signature}"],
      "repeat": ["{stage_id}", "{duration}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}", "stage_id": "[2-8]", "duration": "[0-9]{1,8}", "signature": "[a-f0-9]{64}"},
      "runner": "bash", "risk": "write", "backend": "gmt_season", "route_scopes": ["overseas"]
    },
    {
      "name": "preview-overseas-season-match",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["preview-match", "{target_id}", "{next_server_id}", "{scenario_id}"],
      "repeat": ["{next_server_id}", "{scenario_id}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}", "next_server_id": "[1-9][0-9]{2,7}", "scenario_id": "(?:auto|[1-9][0-9]{0,7})"},
      "runner": "bash", "risk": "read", "backend": "gmt_season", "route_scopes": ["overseas"]
    },
    {
      "name": "apply-overseas-season-match",
      "path": "/home/serverGeneralScript/_bot/gmt_season",
      "args": ["apply-match", "{target_id}", "{next_server_id}", "{scenario_id}", "{signature}"],
      "repeat": ["{next_server_id}", "{scenario_id}"],
      "variables": {"target_id": "[1-9][0-9]{2,7}", "next_server_id": "[1-9][0-9]{2,7}", "scenario_id": "[1-9][0-9]{0,7}", "signature": "[a-f0-9]{64}"},
      "runner": "bash", "risk": "write", "backend": "gmt_season", "route_scopes": ["overseas"]
    }
  ]
}
MULIU_CALL_CONTRACTS -->
