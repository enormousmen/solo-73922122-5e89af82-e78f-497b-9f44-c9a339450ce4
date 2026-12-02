# BackupPolicy CRD 换版演练(Flask + SQLite)

模拟"备份控制器临时退回只认一个桶的旧版"的 Kubernetes CRD 换版过程:

- CRD `backup.example.com` / `BackupPolicy`,两个服务版本:
  - **v1**(旧版):spec 只有主桶 `primaryBucket`
  - **v2**(新版):spec 增加灾备桶 `drBucket`
- 任意时刻只有一个**存储版本**(storage version),SQLite 里落盘的 spec 以该版本保存;
  读写时按"请求版本 ↔ 存储版本"自动转换。
- 首次启动预置 `sample-policy`(主桶 `main-bucket` + 灾备桶 `dr-bucket`),存储版本默认 v2。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8080
```

SQLite 文件落在 named volume `drill-data` 的 `/data/backuppolicy.db`,
**服务重启后沿用已生效的存储版本和全部配置**。

本地开发(不用 Docker):

```bash
pip install -r requirements.txt
DB_PATH=./data/backuppolicy.db python app/app.py
```

## 网页控制台

- 顶部:查看当前存储版本,一键"退回 v1 存储 / 切回 v2 存储"(切换即迁移所有落盘对象)。
- 左/中栏:分别通过 **v1、v2 接口**读、写、删除策略(两版任何时候都可编辑)。
- 右栏:**etcd 落盘视图**——实际存储的 spec、每对象的 `drCache`,每 2 秒自动刷新。

## 转换规则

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
GET                 /api/etcd                   # 实际落盘内容
GET                 /healthz
```

写对象请求体:`{"spec": {"primaryBucket": "...", "drBucket": "..."}}`(v1 忽略 `drBucket`)。

## 演练脚本

```bash
python3 scripts/drill_check.py http://127.0.0.1:8080
```

自动走一遍:v2 改双桶 → 退回 v1(落盘只留主桶、两版继续编辑)→ 切回 v2(各取最后值)
→ 再退回 v1 删除并同名重建(新策略无灾备桶),全部通过退出码为 0。
