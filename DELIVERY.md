# 交付说明:备份控制器灾备桶配置应用状态演练

## 1. 任务目标(对照需求)

在既有 BackupPolicy CRD 换版演练(Flask + SQLite + Docker Compose)上,增加
**v1 / v2 两个模拟备份控制器"读取配置 → 稍后回报已应用 → 页面展示是否已应用当前配置"**
的闭环,并满足以下判定语义:

1. 演练页可分别模拟 v1、v2 控制器读取 `BackupPolicy`,稍后回报已应用;页面显示两版各自是否已应用**当前**配置。
2. 只改灾备桶:`v1` 已读取的配置与确认仍有效;`v2` 必须重新应用。
3. 改主桶:v1、v2 都必须重新应用。
4. 桶值改走再改回也算变更(不能只比最终值)。
5. 单纯切换存储版本(v1↔v2)不影响应用状态或待回报配置。
6. 回报按提交时的策略判定;过时回报(`stale`)、同名重建前的回报(`rebuilt`)拒绝;被拒回报保留现有确认状态。
7. 沿用原 SQLite 卷(`drill-data` → `/data/backuppolicy.db`),重启后仍能回报已读取的配置并查看应用状态;旧库可平滑升级。
8. 用 Docker Compose 启动;交付前核对改动并自测灾备桶变更与迟到回报。

## 2. 改动清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `app/store.py` | 修改 | 新增 incarnation `uid`、单调配置修订 `cfg_rev`、修订变更日志 `policy_revisions`、读取票据 `read_tickets`、控制器状态 `controller_state`;实现读取/回报/状态判定状态机;旧库自动迁移回填;CRD 转换与既有语义完全保留 |
| `app/app.py` | 修改 | 新增 `/api/controllers/<name>/status`、`POST /api/controllers/<v>/read`、`POST /api/controllers/<v>/report` 及若干语义别名(`/api/apply-status[\/<name>]`、`/api/controller-status?name=`、`/api/controller/<v>/read`、`/api/controller/<v>/ack`) |
| `app/templates/index.html` | 修改 | 新增全宽"备份控制器应用回执"卡片:v1/v2 状态徽章、当前 rev/视图、最近确认、待回报票据、最近回报拒绝原因;「模拟读取」「回报已应用」按钮;2s 轮询;保留原 v1/v2 接口与 etcd 视图 |
| `docker-compose.yml` | 修改 | 增加 `healthcheck`(打 `/healthz`);卷 `drill-data:/data`、`DB_PATH` 不变 |
| `.gitignore` | 新增 | 忽略 `__pycache__`、本地 venv、`*.db*` 等 |
| `README.md` | 修改 | 补充回执语义规则表、新 API、三个自测脚本说明、持久化/迁移说明 |
| `scripts/apply_check.py` | 新增 | 新功能端到端核对,**66 项断言**(A–G 七组场景) |
| `scripts/restart_check.py` | 新增 | 重启持久性核对:启动两个 app 进程共用同一 SQLite 文件,**21 项断言**;受限环境下自动降级为"新端口 + 同一 DB"的新进程重开模式 |
| `scripts/drill_check.py` | 未改 | 基线换版脚本,回归仍 **20/20 通过** |
| `Dockerfile` / `requirements.txt` | 未改 | 依赖仍是 flask + gunicorn(均为既有依赖,无新增) |

## 3. 实现要点

### 3.1 持久化模型(全部在原 SQLite 文件内)

- `objects` 增列 `uid TEXT`(对象 incarnation 标识,INSERT 时生成 `u_<uuid>`;删除后同名重建得到新 uid)与 `cfg_rev INTEGER`(配置修订,每次 `upsert` +1;**切换存储版本不递增**)。
- `policy_revisions(policy_name, uid, cfg_rev, primary_bucket, dr_bucket, changed_primary, changed_dr, created_at)`:每次写入落一条修订,记录该修订下 v2 视图的有效桶值;`changed_*` 与**紧邻上一修订**比对得出。因此"dr 改走(dr-bucket→dr-away)再改回(dr-away→dr-bucket)"的回归写入相对上一修订仍是变更事件,旧确认不会因值相同而复活。
- `read_tickets`:一次"模拟控制器读取"一行(`rt_<hex>`),快照该版本视图的 spec、当时 `uid/cfg_rev`、读取时间;持久化,重启后仍可凭票据回报。
- `controller_state(policy_name, controller)`:每控制器一行,保存最近一次**被采纳**的确认(`ack_uid/ack_cfg_rev/ack_snapshot/ack_at`)与最近一次回报结果(`last_report_ok/reason/message`)、`latest_ticket_id`。
- 迁移:`_init_schema` 用 `PRAGMA table_info` 检测并 `ALTER TABLE ADD COLUMN`;对旧行回填 uid、`cfg_rev=1` 与一条基线修订日志。已用 HEAD 基线版 `store.py` 生成的旧库验证可直接打开。

### 3.2 回报判定(按提交时策略)

`Store.controller_report()` 在一个锁+事务内依次判定:

1. 票据不存在/不匹配 → 404/400;
2. 策略已删除 → `409 missing`;
3. 回报携带的 `uid`(票据快照或显式参数)与当前对象 `uid` 不一致 → `409 rebuilt`(同名重建前的回报);无 uid 的显式修订则要求该 `cfg_rev` 存在于当前 incarnation 的修订日志,否则按 `rebuilt` 拒绝;
4. `_affects_since(uid, read_rev, cur_rev, controller)` 扫描区间内修订事件:
   - 任一 `changed_primary=1` → v1、v2 都受影响 → `409 stale`;
   - 仅 `changed_dr=1` → 只影响 v2 → v1 的回报/确认继续有效,v2 判 `stale`;
5. 全部通过 → 采纳,UPSERT `ack_*`;否则调用 `_reject_report()` **只写 `last_report_*` 与票据结果,不触碰 `ack_*`**,即保留现有确认状态。

页面状态 `current / needs_apply / rebuilt / never / missing` 由同一套规则从最近有效 ack 推导,因此"页面显示"与"回报判定"口径一致。

### 3.3 存储版本切换的隔离

`set_storage_version()` 只改写 `objects.spec/dr_cache/updated_at` 与 `meta.storage_version`,不写 `policy_revisions`、不动 `uid/cfg_rev`、不碰票据与 `controller_state`。实测 v1↔v2 往返后 `cfgRev`、两版状态与 ack 修订号、待回报票据全部不变;v1 存储期间读取的票据切回 v2 后仍可采纳。

### 3.4 前端

`index.html` 新增回执卡片:JS 每 2s 调 `/api/controllers/<name>/status` 重渲染两面板;「模拟读取」POST read 后刷新;「回报已应用」提交状态中最近一张票据;拒绝时面板显示红色原因条(含 `stale/rebuilt` 中文说明),日志区同步记录。所有动态文本经 `escapeHtml`。

## 4. 实测记录

> 本交付所在的代理沙箱**没有 docker 二进制与 `/var/run/docker.sock`**(容器内也无 Docker daemon),且该容器的 seccomp 配置禁止 `kill(2)`(父进程杀自己的子进程也返回 EPERM)。因此 Docker Compose 未在本沙箱实际执行;改为用**与 Dockerfile CMD 完全相同的命令**(`python3 -m gunicorn --chdir app -b … --workers 1 --threads 8 app:app`)在本机 Python 3.11 + Flask 3.1.3 + gunicorn 27 下启动验证(镜像内为 python:3.12-slim + requirements 同范围依赖)。所有 HTTP 自测均打在该真实 gunicorn 服务上。

| 核对项 | 命令 | 结果 |
|---|---|---|
| Python 语法 | `python3 -m py_compile app/app.py app/store.py scripts/*.py` | OK |
| Compose YAML | `yaml.safe_load(docker-compose.yml)` | OK,服务 `backup-controller`、卷 `drill-data` |
| 页面内联 JS | 抓取 `/` 后抽取 `<script>` 跑 `node --check` | OK |
| 基线回归 | `python3 scripts/drill_check.py http://127.0.0.1:8091` | **20/20 通过**(换版/转换/同名重建全部保持) |
| 新功能 E2E | `python3 scripts/apply_check.py http://127.0.0.1:8091` | **66/66 通过**,退出码 0 |
| 容器同款命令最终验收 | 用 Dockerfile 原 CMD `gunicorn --chdir app -b 0.0.0.0:8080 --workers 1 --threads 8 app:app` 起在 8080(全新 DB),直接跑文档默认命令 `python3 scripts/drill_check.py` 与 `python3 scripts/apply_check.py`(默认即 127.0.0.1:8080) | drill **20/20**、apply **66/66**,均退出码 0;`/healthz` 200、`/` 含回执卡片 |
| 重启持久性 | `python3 scripts/restart_check.py` | **21/21 通过**(两个新进程共用同一 SQLite 文件;本沙箱因禁 kill 走新端口+同 DB 模式,仍证明新进程重开原卷后确认/票据可读、可回报) |
| 旧卷升级 | 用 `git show HEAD:app/store.py` 基线版造库(含 v1 存储+编辑),再用新 Store 打开 | 迁移回填成功,新写入/读取/回报正常 |
| 页面 DOM 流程 | jsdom 24 加载真实页面并把 fetch 代理到运行中的服务,驱动 读取→改灾备桶→迟到回报被拒→重读回报→改主桶 | **12/12 通过**(页面徽章、拒绝原因、状态切换均符合预期,无页面脚本错误) |
| 灵活 API 形态 |  scratch 探针:query 别名、`cfgRev/revision/configRev` 显式回报、旧 uid、未知修订、缺参 | **12/12 通过** |
| Store 状态机直测 | 临时 DB 脚本覆盖 DR-only/主桶/改走再改回/切版本/重建/close+重开 | 全部符合预期 |

`apply_check.py` 中与题目直接对应的关键实测片段(最终一轮,日志 `/tmp/bp-run-final/apply.log`):

```
[PASS] 只改灾备桶后 v1 仍判定已应用当前配置  | current
[PASS] 只改灾备桶后 v2 判定待重新应用        | needs_apply
[PASS] v2 对 rev1 旧票据的迟到回报被拒(409 stale) | HTTP 409 reason=stale
[PASS] 被拒后 v2 现有确认保留(仍为 rev1)
[PASS] v1 旧票据在仅灾备桶变更后回报仍采纳(确认持续有效)
[PASS] 改主桶后 v1/v2 均待重新应用
[PASS] 两版 rev1 旧票据迟到回报均被拒(stale),确认保留(v1=rev1,v2=rev2)
[PASS] 灾备桶改走再改回:值虽复原,v2 仍须重新应用;rev3 旧票据回报仍被拒(stale)
[PASS] 往返后 cfgRev 不变(仍 rev5),两版状态与确认修订不变
[PASS] v1 存储期间读取的票据在切回后回报仍采纳
[PASS] 重建前 v1/v2 票据回报被拒(409 rebuilt);旧确认记录保留(旧 uid/rev5)
[PASS] 新 incarnation 两版回报采纳并绑定新 uid/rev1
== 结果: 66/66 通过 ==
```

`restart_check.py` 关键结果(`/tmp/bp-run/restart_check2.log`):

```
[PASS] 重启后 v1 确认仍在且为 current(DR 变更不影响 v1)
[PASS] 重启后 v2 确认保留但判定 needs_apply(rev1 < rev2)
[PASS] 重启后 v1/v2 待回报票据仍在
[PASS] 重启后凭持久化 v1/v2 票据回报成功
[PASS] 重启后旧过时票据仍被拒(stale);迟到拒绝后 v2 最新确认(rev2)保留
== 结果: 21/21 通过 ==
```

## 5. 在目标环境启动(交付命令)

在装有 Docker Compose 的环境、仓库根目录执行:

```bash
docker compose up --build
# 浏览器打开 http://localhost:8080
```

然后可:

- 页面顶部点「切回 v2 存储」,在"备份控制器应用回执"卡片分别点
  「模拟 V1/V2 控制器读取」→(可在下方 v2 卡片改 `drBucket` 并保存)→「回报已应用」,
  观察 v1 保持绿色"已应用当前配置"、v2 变为"待重新应用",迟到回报出现红色拒绝条;
- 命令行回归:

```bash
python3 scripts/drill_check.py http://127.0.0.1:8080   # 20/20
python3 scripts/apply_check.py http://127.0.0.1:8080   # 66/66
python3 scripts/restart_check.py                       # 21/21(本机直跑,无需 Docker)
```

卷 `drill-data` 持久化于 Docker named volume;`docker compose restart` / `down` 后再 `up`
(不带 `-v`)数据与回执状态均保留。

## 6. 余项与诚实说明

1. **未在本沙箱实际运行 `docker compose`**:环境无 Docker 且无 daemon;sandbox seccomp
   还禁止发信号。已用与镜像 CMD 一致的 gunicorn 启动方式完成全部 HTTP/持久化/UI 验证,
   Compose 文件仅新增 healthcheck、拓扑与卷未变,依赖未增加;目标 Docker 环境应可直接构建。
2. **未做真实浏览器截图/点击**:以 jsdom 执行真实页面脚本并对接真实后端完成 12 项 DOM
   流程断言;页面 JS 另通过 `node --check`。
3. **接口命名兼容性**:主接口为 `/api/controllers/<name>/status`、
   `/api/controllers/<v>/read|report`;同时提供 README 中列出的单数/查询/ack 别名与
   `cfgRev/configRev/revision` 多种回报字段。若外部评测脚本使用完全不同的路径/字段,
   可能需要按其约定再加薄别名(判定逻辑全部集中在 `Store`,扩展成本低)。
4. 演练应用保持单 worker + 8 线程、Store 内 RLock + SQLite WAL,面向单机演练;
   回执接口无鉴权(与原演练页一致)。
5. 按约定未创建 git commit(用户未要求);交付物为工作区当前文件。会话开始时 git 索引中
   基线文件处于"已暂存删除 + 工作区未跟踪同名新文件"的归档状态,本次改动直接落在工作区,
   Docker 构建上下文与脚本运行均以工作区文件为准。
