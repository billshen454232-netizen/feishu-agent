# Team KB 部署与迁机

Team KB 直接运行 `feishu-agent` 仓库里的 `tools/team_kb/`，有自己的 `team-kb.service`。日常更新见[仓库首页](../../README.md#jks-更新-team-kbwiki)。不需要运行 `release.py`、复制代码或维护 `current` 链接。如果此前运行过旧发布脚本，它生成的副本不参与这套部署，不必删除。

## 首次切换 JKS（仅一次）

1. 在 JKS 上进入**平时拉取 `feishu-agent` 的目录**，运行 `git rev-parse --show-toplevel` 确认仓库位置。用 Node ≥22.19 安装 Pi 依赖：`npm --prefix tools/team_kb/pi ci --ignore-scripts`。这些依赖留在仓库的 `tools/team_kb/pi/node_modules/`，不需要复制。
2. 等上传和导入结束，备份现有 systemd unit 和 Nginx 站点，备份不要放到网页目录。AI 配置放在仓库的 `config/team-kb.ai.json`（权限 `0600`，Git 忽略）；旧部署可从 `/opt/team-kb/ai.json` 原样复制，保留旧文件作回退，不覆盖已有新配置。新部署可参考 [配置示例](../../config/team-kb.ai.example.json)。保留 `team-kb.env` 中已有设置，无需新增仓库路径变量。
3. 在 `/etc/systemd/system/team-kb.service` 中应用 [`team-kb.service`](../../tools/team_kb/team-kb.service) 的启动配置。只修改 Nginx 的 **8090 Wiki 站点**：按 [Nginx 模板](../../tools/team_kb/nginx-team-kb.conf) 把 `/`、`/index.html`、`/upload.html` 三个入口转给 Team KB。资料页和离线资源仍由 Nginx 从现有 `site/` 提供。保留现网访问控制、其他站点和 `/wiki/` 反代。
4. 运行 `sudo systemd-analyze verify /etc/systemd/system/team-kb.service` 和 `sudo nginx -t`。两项通过后运行 `sudo systemctl daemon-reload && sudo systemctl restart team-kb.service`。在 JKS 用 `curl -fsS http://127.0.0.1:8091/api/health` 和 `curl -fsS -o /dev/null http://127.0.0.1:8091/upload.html` 验证，再运行 `sudo systemctl reload nginx`。从浏览器验证 Wiki 首页、上传页、离线资源和搜索，从飞书复测一条问答。

任何一步报错先停。首次切换需回退时，恢复先前备份的 unit、环境文件和 Nginx 站点，检查后重载和重启对应服务。不搬数据，也不用删除旧代码。

## 迁机要带什么

- Git 仓库重新拉取，按锁文件安装 Pi 依赖。按新机实际仓库位置调整 unit 中三个仓库内路径。单独备份并恢复仓库下的 `config/team-kb.ai.json`；不要把真实配置提交到仓库。
- 备份并恢复 `/opt/team-kb` 中的 `groups.json`、`team-kb.env`、`cases/`、`cards/`、`inbox/`、`pending/`、`registry/`、数据仓库的 `.git` 与新增的数据文件；`site/_assets/` 中的离线资源也要保留。`site/` 的生成页面和 `index.md` 可用 `python3 tools/team_kb/build_site.py /opt/team-kb` 重建。
- 如果只迁 Wiki、不迁 Worker，在目标机安全配置 Gateway 地址和 Worker token，并在 unit 指定对应的 `--agent-config`，无需搬运完整 Worker 私有配置。先在不接生产 Gateway 的实例验证恢复结果。
