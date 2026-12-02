# BackupPolicy CRD 换版演练(Flask + SQLite)

模拟"备份控制器临时退回只认一个桶的旧版"的 Kubernetes CRD 换版过程,并新增
**控制器应用回执**演练:切回 v2 后,值班员可以分别模拟 v1 / v2 备份控制器读取
`BackupPolicy`、稍后回报"已应用",页面实时显示两版是否已应用**当前**配置。

- CRD `backup.example.com` / `BackupPolicy`,两个服务版本:
  - **v1**(旧版):spec 只有主桶 `primaryBucket`
  - **v2**(新版):spec 增加灾备桶 `drBucket`
- 任意时刻只有一个**存储版本**(storage version),SQLite 里落盘的 spec 以该版本保存;
  读写时按"请求版本 ↔ 存储版本"自动转换。
- 首次启动预置 `sample-policy`(主桶 `main-bucket` + 灾备桶 `dr-bucket`),存储版本默认 v2。
- 所有状态(策略、配置修订日志、控制器读取票据、应用确认、拒绝记录)都在同一个
  SQLite 文件里,**容器/进程重启后沿用**。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8080
```

SQLite 文件落在 named volume `drill-data` 的 `/data/backuppolicy.db`,
**服务重启后沿用已生效的存储版本、全部配置与控制器回执状态**。
旧版(基线)数据库文件会在首次打开时自动补列、回填 uid 与基线修订,无需手工迁移。

本地开发(不用 Docker):

```bash
pip install -r requirements.txt
DB_PATH=./data/backuppolicy.db python app/app.py
# 或与容器相同的启动方式:
DB_PATH=./data/backuppolicy.db python -m gunicorn --chdir app -b 0.0.0.0:8080 --workers 1 --threads 8 app:app
```

## 网页控制台

- 顶部:查看当前存储版本,一键"退回 v1 存储 / 切回 v2 存储"(切换即迁移所有落盘对象)。
- **控制器应用回执(新增,页面顶部全宽卡片)**:
  - 每个版本一张面板(v1 / v2),显示状态徽章:`已应用当前配置` / `配置已变更,待重新应用`
    / `确认属于同名重建前,已失效` / `尚未回报确认`;顶部摘要一行汇总两版。
  - 每个面板两个动作:**模拟 V1/V2 控制器读取**(按该版本视图读取当前策略并生成持久化
    读取票据)、**回报已应用(最近读取票据)**(稍后提交回执)。
  - 面板展示当前配置修订 rev、当前版本视图、最近有效确认(rev/时间)、待回报票据
    (票据号/读取 rev/时间)以及最近一次回报的采纳或拒绝原因;每 2 秒自动刷新。
- 左/中栏:分别通过 **v1、v2 接口**读、写、删除策略(两版任何时候都可编辑)。
- 右栏:**etcd 落盘视图**——实际存储的 spec、`uid`、`configRev`、每对象的 `drCache`,
  每 2 秒自动刷新。

### 应用状态判定规则(演练核心)

每次策略写入都使该对象的配置修订 `cfg_rev` 单调 +1(删除后同名重建会换新 `uid`、
修订从 1 重新计);`policy_revisions` 记录每次写入相对上一修订是否改动主桶/灾备桶。
回执绑定"读取时的 (uid, cfg_rev)",回报时按**提交时的当前策略**判定:

| 变更情形 | v1 控制器(只认主桶) | v2 控制器(主桶+灾备桶) |
|---|---|---|
| 只改灾备桶 | 已读取的配置与确认**仍有效** | 须**重新读取并回报** |
| 改主桶 | 两版都须重新应用 | 两版都须重新应用 |
| 桶值改走再改回(值复原) | 主桶未变则不受影响 | **仍算变更**,旧回执判过时 |
| 单纯切换存储版本(v1↔v2) | 应用状态/待回报票据**不变** | 同左 |
| 删除后同名重建 | 重建前的回报一律拒绝(`rebuilt`) | 同左 |
| 回报时策略已删除 | 拒绝(`missing`) | 同左 |

- 过时回报返回 HTTP `409`、`reason="stale"`;同名重建前回报返回 `409`、`reason="rebuilt"`。
- **被拒绝的回报只记录最近回报结果,绝不覆盖上一次有效确认**(页面仍显示旧确认与拒绝原因)。
- 读取票据与确认持久化在 SQLite;重启后状态、待回报票据都在,可继续回报。

## 转换规则(存储版本)

| 场景 | 落盘结果 |
|---|---|
| 存储=v1,任意版本写入 | spec 只留 `primaryBucket`;v2 写入的 `drBucket` 记入该对象的 `drCache` |
| 存储=v2,v1 写入 | `primaryBucket` 更新,`drBucket` 保留最后已知值 |
| 存储=v2,v2 写入 | 两个桶都落盘 |
| 切换到 v1 存储 | 所有对象落盘 spec 只留主桶,灾备桶最后值留在 `drCache` |
| 切回到 v2 存储 | 主桶用落盘最新值,灾备桶从 `drCache` 恢复——**各取最后一次保存的值** |
| 删除对象 | 行连同 `drCache` 一起删除;同名重建的对象**没有灾备桶** |

## API

```
GET/POST            /apis/backup.example.com/{v1,v2}/backuppolicies
GET/PUT/DELETE      /apis/backup.example.com/{v1,v2}/backuppolicies/<name>
GET/POST            /api/storage-version        # 查看/切换存储版本
GET                 /api/etcd                   # 实际落盘内容(含 uid/configRev)
GET                 /healthz

# 控制器应用回执(新增)
GET                 /api/controllers/<name>/status
POST                /api/controllers/{v1,v2}/read        # 模拟控制器读取,返回 ticketId/快照
POST                /api/controllers/{v1,v2}/report     # 凭 ticketId 回报已应用(采纳 200 / 拒绝 409)
GET                 /api/apply-status/<name>              # status 的语义别名
POST                /api/controller/{v1,v2}/read          # 单数别名
POST                /api/controller/{v1,v2}/ack         # report 的别名
```

读取请求体:`{"name": "sample-policy"}`。
回报请求体:`{"name": "sample-policy", "ticketId": "rt_..."}`
(也支持 `{"name": ..., "uid": "...", "cfgRev": 3}` 显式回报)。
写对象请求体:`{"spec": {"primaryBucket": "...", "drBucket": "..."}}`(v1 忽略 `drBucket`)。

`status` 响应中每个控制器的 `status` 取值:`current`(已应用当前配置)、
`needs_apply`(相关配置已变更)、`rebuilt`(确认来自同名重建前)、
`never`(从未确认)、`missing`(策略不存在);并带 `ack`(最近有效确认)、
`pendingTicket`(最近读取票据)、`lastReport`(最近回报结果)与 `current`(当前版本视图)。

## 演练 / 自测脚本(均仅用 Python 标准库)

```bash
# 1) 基线:存储版本换版与转换(20 项断言)
python3 scripts/drill_check.py http://127.0.0.1:8080

# 2) 新增:控制器读取/回报、灾备桶与主桶的相关性、改走再改回、
#    迟到回报 stale、同名重建 rebuilt、拒绝保留确认、别名路由(66 项断言)
python3 scripts/apply_check.py http://127.0.0.1:8080

# 3) 重启持久性:自行启动两个 app 进程共用同一 SQLite 文件,
#    验证重启后确认/待回报票据仍在且可继续回报(21 项断言;无需 Docker)
python3 scripts/restart_check.py
```

三个脚本全部通过时退出码为 0。交付核对记录见 `DELIVERY.md`。
