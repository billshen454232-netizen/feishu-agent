# Team KB 独立发布与迁机

源码仍在同一仓库的 `tools/team_kb/`，但 Team KB 独立发布。Git 提交是程序源码的唯一来源。JKS 快照已核对：组别、拆分、上传页与本地源码一致，卡片生成规则与本地一致。实际运行配置和 Wiki 资料不是发布产物。

## 目录约定

- `/opt/team-kb-code/releases/<完整提交>`：完整代码、静态入口和按锁文件安装的 Pi 依赖。不要在版本目录修改文件。
- `/opt/team-kb-code/current`：指向一个 release；systemd 和 Nginx 使用同一版本。
- `/opt/team-kb`：现有持久目录，保留 `ai.json`、`groups.json`、`team-kb.env`、`cases/`、`cards/`、`inbox/`、`pending/`、`registry/`、数据仓库的 `.git` 和以后新增的 SQLite 文件及其备份。`site/_assets/` 是已有的离线 Docsify 资源，随数据备份或另行从受信来源恢复。`index.md` 和生成的页面可重建。保留现有数据仓库的权限和远程设置；源码发布不推送数据。
- Gateway 的连接参数目前仍从本机 Worker 配置读取。单独迁走 Team KB 时，只在目标机安全配置所需的 Gateway 地址和 Worker token 并调整 `--agent-config`，无需搬运完整 Worker 配置。不要把真实配置写进代码仓库。

## 准备版本（不改线上进程）

在有独立源码副本、Python ≥3.9、Node ≥22.19 和 npm 的机器上，从已验收的**可信提交**执行：

```sh
python3 deployment/team-kb/release.py --repo "$PWD" --ref <commit>
```

发布只读取提交对象，不读工作区的未提交文件。安装锁定依赖并验明 Python、Node 桥接可加载后才生成完整版本目录。失败不改变 `current`，不重试或切换线上版本。相同提交已经存在时先检查该版本目录，不直接覆盖。

## 首次迁移（操作前确认窗口）

1. 冻结上传，等现有导入任务结束，按内部方式备份持久目录和实际 systemd/Nginx 配置；避免把备份放在对外服务的目录。记录现有 Wiki 和健康检查状态。不要移动现有数据目录。
2. 准备新 release。记录完整路径，创建 `/opt/team-kb-code/current` 指向该 release。确认 Python 入口、两个 HTML 入口及 `REVISION` 存在。
3. 核对并安装 `tools/team_kb/team-kb.service`。只把 **8090 的 Team KB 站点**合入 `tools/team_kb/nginx-team-kb.conf` 的两个 HTML alias 和首页重写；保留现网的其他站点、访问控制和 `/wiki/` 反代。先做 `systemd-analyze verify` 和 `nginx -t`。通过后 `systemctl daemon-reload`，重启 `team-kb.service`，再热加载 Nginx。不要重启飞书 Gateway 或 Worker。
4. 验证 `systemctl is-active team-kb.service`、`/wiki/`、`/wiki/upload.html`、`/wiki/_assets/docsify.min.js`、`/wiki/api/health`、`/wiki/api/groups` 和已知搜索结果，再从飞书发送一条 Wiki 问题。检查 Python 命令行指向 `current` 对应的版本。首次迁移回退使用原 unit 和原 Nginx 配置，保留现有 `tools/` 和 `site` 旧入口直到验收结束。

## 后续更新与回滚

先准备版本，保存 `readlink /opt/team-kb-code/current` 的结果，再从同一目录用临时链接原子替换指针（GNU/Linux）：

```sh
cd /opt/team-kb-code
ln -s -- 'releases/<commit>' current.next
mv -Tf -- current.next current
systemctl restart team-kb.service
```

**同步指针和重启是同一次操作。** 健康检查失败先保留错误和状态，按约定确认后把链接切回上一版并重启。代码回滚不恢复或删除数据；未来引入不兼容的数据迁移时需另做备份及迁移/回滚验证。

## 迁机验收

先在隔离目录用合成或获准的持久数据备份，从同一提交准备 release。复制离线资源，运行 `python3 <release>/build_site.py <data-dir>` 重建生成页；启动一个不接生产 Gateway 的实例，验证健康、组别、搜索、上传、Pi 问答接口及两处静态入口。完成后再考虑生产切换。配置或数据中的秘密不得上传到源码仓库或未授权服务。
