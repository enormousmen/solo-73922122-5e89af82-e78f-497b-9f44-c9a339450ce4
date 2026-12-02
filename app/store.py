"""BackupPolicy CRD 存储层:SQLite 持久化 + 多版本转换 + 控制器应用回执。

模拟 Kubernetes CRD 的存储版本(storage version)语义:

- 集群任意时刻只有一个 storage version(v1 或 v2),etcd 里落盘的 spec 以该版本保存。
- v1(旧版)spec 只认识主桶 primaryBucket。
- v2(新版)在 v1 基础上增加灾备桶 drBucket。
- 读写时按"请求版本 <-> 存储版本"做转换:
    * 存储为 v1 时,落盘 spec 只含 primaryBucket;v2 写入的 drBucket 不落地,
      记入 dr_cache(每行跟随对象生命周期,删除即消失)。
    * 存储切回 v2 时,drBucket 从 dr_cache 恢复,即"取各自最后一次保存的值"。
- 删除对象会连同 dr_cache 一起删除,因此回退期间同名重建的对象没有灾备桶。

控制器应用回执(本演练新增):

- 每个对象有稳定的 incarnation 标识 ``uid``(删除后同名重建会换新 uid)和
  单调递增的 ``cfg_rev``(每次写入 +1;切换存储版本不递增)。
- ``policy_revisions`` 记录每次写入后两版视图的有效桶值,以及本次写入相对
  上一修订是否改动了主桶/灾备桶(按"紧邻上一修订"比对,所以值改走再改回
  也会留下变更事件)。
- 演练页可分别模拟 v1/v2 控制器读取(生成持久化的 ``read_tickets`` 读取票据,
  快照当时的 uid/cfg_rev/视图 spec),稍后凭票据回报"已应用"。
- 回报按**提交时**的当前策略判定:
    * uid 不一致 -> ``rebuilt``:同名重建前的回报,拒绝;
    * 自读取修订以来,该控制器关心的桶维度出现变更事件 -> ``stale``:过时回报,拒绝
      (只改灾备桶时 v1 不受影响;改主桶时两版都受影响);
    * 否则采纳,写入 ``controller_state`` 的最新确认。
- 被拒绝的回报只记录 last_report 结果,**绝不覆盖**已有 ack,即保留现有确认状态。
- 所有状态都在同一个 SQLite 文件(原 Docker 卷 ``drill-data`` 的
  /data/backuppolicy.db)中;重启进程后票据、确认、应用状态均可读、可继续回报。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid

V1 = "v1"
V2 = "v2"
VERSIONS = (V1, V2)

GROUP = "backup.example.com"
KIND = "BackupPolicy"
PLURAL = "backuppolicies"

SEED_NAME = "sample-policy"
SEED_PRIMARY = "main-bucket"
SEED_DR = "dr-bucket"

# 回报/状态判定原因
REASON_STALE = "stale"            # 读取后相关配置已变更
REASON_REBUILT = "rebuilt"      # 同名策略删除后重建,uid 已变
REASON_MISSING = "missing"        # 策略已不存在


class StoreError(Exception):
    """存储层错误,status 用于映射 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _new_uid() -> str:
    return "u_" + uuid.uuid4().hex


def _new_ticket_id() -> str:
    return "rt_" + uuid.uuid4().hex[:16]


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()
        self._seed()

    # ------------------------------------------------------------------ schema
    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS objects (
                    name       TEXT PRIMARY KEY,
                    spec       TEXT NOT NULL,        -- 以当前存储版本落盘的 spec(JSON)
                    dr_cache   TEXT,                 -- 最近一次已知的 drBucket(不随 v1 落盘)
                    uid        TEXT,                 -- 对象 incarnation 标识,同名重建即换新
                    cfg_rev    INTEGER NOT NULL DEFAULT 0,  -- 配置修订:每次写入 +1,切版本不动
                    rv         INTEGER NOT NULL,     -- 该对象的 resourceVersion(全局单调)
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            # 每次写入一条配置修订日志,记录两版视图下的有效桶值与变更维度。
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS policy_revisions (
                    policy_name     TEXT NOT NULL,
                    uid             TEXT NOT NULL,
                    cfg_rev         INTEGER NOT NULL,
                    primary_bucket  TEXT,
                    dr_bucket       TEXT,           -- v2 视图下的有效灾备桶(可为空)
                    changed_primary INTEGER NOT NULL,
                    changed_dr      INTEGER NOT NULL,
                    created_at      REAL NOT NULL,
                    PRIMARY KEY (policy_name, uid, cfg_rev)
                )
                """
            )
            # 模拟控制器的"读取票据":一次读取一行,持久化,重启后仍可凭以回报。
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS read_tickets (
                    id          TEXT PRIMARY KEY,
                    policy_name TEXT NOT NULL,
                    controller  TEXT NOT NULL,      -- v1 / v2
                    uid         TEXT NOT NULL,      -- 读取时的对象 incarnation
                    cfg_rev     INTEGER NOT NULL,  -- 读取时的配置修订
                    snapshot    TEXT NOT NULL,      -- 该控制器版本视图的 spec JSON
                    read_at     REAL NOT NULL,
                    report_at   REAL,
                    report_ok   INTEGER,
                    report_reason TEXT
                )
                """
            )
            # 每个 (策略, 控制器) 一行:最近一次被采纳的确认 + 最近一次回报结果。
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS controller_state (
                    policy_name        TEXT NOT NULL,
                    controller         TEXT NOT NULL,
                    latest_ticket_id   TEXT,
                    ack_uid            TEXT,
                    ack_cfg_rev        INTEGER,
                    ack_snapshot       TEXT,
                    ack_at             REAL,
                    last_report_at     REAL,
                    last_report_ok     INTEGER,
                    last_report_reason TEXT,
                    last_report_message TEXT,
                    updated_at         REAL NOT NULL,
                    PRIMARY KEY (policy_name, controller)
                )
                """
            )
            self._migrate_legacy_objects()

    def _migrate_legacy_objects(self) -> None:
        """给旧版(基线)SQLite 卷补列并回填 uid/cfg_rev/首条修订日志。

        保证"沿用原 SQLite 卷":旧库文件直接打开即可继续,已有对象获得
        一个稳定 uid 和 rev=1 的基线修订,后续写入从 rev=2 递增。
        """
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(objects)").fetchall()}
        if "uid" not in cols:
            self._conn.execute("ALTER TABLE objects ADD COLUMN uid TEXT")
        if "cfg_rev" not in cols:
            self._conn.execute(
                "ALTER TABLE objects ADD COLUMN cfg_rev INTEGER NOT NULL DEFAULT 0"
            )
        rows = self._conn.execute("SELECT * FROM objects ORDER BY name").fetchall()
        now = time.time()
        for r in rows:
            uid = r["uid"] or _new_uid()
            rev = int(r["cfg_rev"] or 0) or 1
            if r["uid"] is None or int(r["cfg_rev"] or 0) == 0:
                self._conn.execute(
                    "UPDATE objects SET uid=?, cfg_rev=? WHERE name=?", (uid, rev, r["name"])
                )
            exists = self._conn.execute(
                "SELECT 1 FROM policy_revisions WHERE policy_name=? AND uid=? AND cfg_rev=?",
                (r["name"], uid, rev),
            ).fetchone()
            if exists is None:
                stored = json.loads(r["spec"])
                primary = stored.get("primaryBucket", "")
                dr = stored.get("drBucket", r["dr_cache"])
                self._conn.execute(
                    "INSERT INTO policy_revisions(policy_name, uid, cfg_rev, primary_bucket,"
                    " dr_bucket, changed_primary, changed_dr, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (r["name"], uid, rev, primary, dr, 0, 0, now),
                )

    def _seed(self) -> None:
        """首次启动:默认存储版本 v2,并预置一份 BackupPolicy。"""
        with self._lock, self._conn:
            if self._get_meta("storage_version") is None:
                self._set_meta("storage_version", V2)
            if self._get_meta("rv") is None:
                self._set_meta("rv", "1")
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM objects"
            ).fetchone()
            if row["n"] == 0:
                now = time.time()
                uid = _new_uid()
                rv = self._next_rv()
                self._conn.execute(
                    "INSERT INTO objects(name, spec, dr_cache, uid, cfg_rev, rv,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        SEED_NAME,
                        json.dumps(
                            {"primaryBucket": SEED_PRIMARY, "drBucket": SEED_DR}
                        ),
                        SEED_DR,
                        uid,
                        1,
                        rv,
                        now,
                        now,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO policy_revisions(policy_name, uid, cfg_rev, primary_bucket,"
                    " dr_bucket, changed_primary, changed_dr, created_at)"
                    " VALUES (?,?,1,?,?,1,1,?)",
                    (SEED_NAME, uid, SEED_PRIMARY, SEED_DR, now),
                )

    # ------------------------------------------------------------------- meta
    def _get_meta(self, key: str):
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def _next_rv(self) -> int:
        rv = int(self._get_meta("rv") or "0") + 1
        self._set_meta("rv", str(rv))
        return rv

    # --------------------------------------------------------- storage version
    def storage_version(self) -> str:
        return self._get_meta("storage_version") or V2

    def set_storage_version(self, version: str) -> dict:
        """切换存储版本,并把已落盘对象迁移到新版本(类比 K8s storage migration)。

        只改写落盘表示,不动 uid/cfg_rev/修订日志/票据/确认:
        单纯切换存储版本不影响应用状态或待回报的配置。
        """
        if version not in VERSIONS:
            raise StoreError(f"不支持的存储版本: {version!r},可选 {VERSIONS}")
        with self._lock, self._conn:
            old = self.storage_version()
            rows = self._conn.execute("SELECT * FROM objects ORDER BY name").fetchall()
            for row in rows:
                stored = json.loads(row["spec"])
                primary = stored.get("primaryBucket", "")
                dr_known = stored.get("drBucket", row["dr_cache"])
                if version == V1:
                    # 退回 v1:落盘只留主桶;灾备桶最后一次的值留在 dr_cache。
                    new_spec = {"primaryBucket": primary}
                    new_cache = dr_known
                else:
                    # 升级到 v2:主桶用落盘最新值,灾备桶取最后一次保存的值。
                    new_spec = {"primaryBucket": primary}
                    if dr_known:
                        new_spec["drBucket"] = dr_known
                    new_cache = dr_known
                self._conn.execute(
                    "UPDATE objects SET spec=?, dr_cache=?, updated_at=? WHERE name=?",
                    (json.dumps(new_spec), new_cache, time.time(), row["name"]),
                )
            self._set_meta("storage_version", version)
        return {"old": old, "new": version, "migrated": len(rows)}

    # -------------------------------------------------------------- conversion
    def _to_storage(self, name: str, spec: dict, from_version: str, row) -> tuple[str, str | None]:
        """把请求版本的 spec 转成存储版本,返回 (落盘 spec, 新 dr_cache)。"""
        sv = self.storage_version()
        primary = str(spec.get("primaryBucket", "") or "")
        incoming_dr = spec.get("drBucket") if from_version == V2 else None
        if incoming_dr is not None:
            incoming_dr = str(incoming_dr)
        old_cache = row["dr_cache"] if row else None

        # v1 写入不触碰灾备桶记忆;v2 写入则刷新它。
        dr_known = incoming_dr if incoming_dr is not None else old_cache

        stored = {"primaryBucket": primary}
        if sv == V2 and dr_known:
            stored["drBucket"] = dr_known
        return json.dumps(stored), dr_known

    def _served(self, row, version: str) -> dict:
        """把落盘行转换成请求版本的视图。"""
        stored = json.loads(row["spec"])
        spec = {"primaryBucket": stored.get("primaryBucket", "")}
        if version == V2:
            if self.storage_version() == V2:
                dr = stored.get("drBucket", row["dr_cache"])
            else:
                dr = row["dr_cache"]
            if dr:
                spec["drBucket"] = dr
        return {
            "apiVersion": f"{GROUP}/{version}",
            "kind": KIND,
            "metadata": {
                "name": row["name"],
                "resourceVersion": str(row["rv"]),
                "creationTimestamp": int(row["created_at"]),
                "updatedAt": int(row["updated_at"]),
            },
            "spec": spec,
        }

    # ------------------------------------------------------------------- CRUD
    def get(self, name: str, version: str) -> dict:
        self._check_version(version)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE name=?", (name,)
            ).fetchone()
        if row is None:
            raise StoreError(f"{KIND} {name!r} 不存在", status=404)
        return self._served(row, version)

    def list(self, version: str) -> dict:
        self._check_version(version)
        with self._lock:
            rows = self._conn.execute("SELECT * FROM objects ORDER BY name").fetchall()
        return {
            "apiVersion": f"{GROUP}/{version}",
            "kind": f"{KIND}List",
            "items": [self._served(r, version) for r in rows],
        }

    def upsert(self, name: str, spec: dict, version: str) -> tuple[dict, bool]:
        """按请求版本写入(存在即更新,不存在即创建)。返回 (对象, 是否新建)。"""
        self._check_version(version)
        if not isinstance(spec, dict):
            raise StoreError("spec 必须是对象")
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE name=?", (name,)
            ).fetchone()
            stored_json, dr_cache = self._to_storage(name, spec, version, row)
            now = time.time()
            rv = self._next_rv()
            if row is None:
                uid = _new_uid()
                cfg_rev = 1
                self._conn.execute(
                    "INSERT INTO objects(name, spec, dr_cache, uid, cfg_rev, rv,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (name, stored_json, dr_cache, uid, cfg_rev, rv, now, now),
                )
                created = True
                prev_rev = None
            else:
                # 每次写入都是一个新的配置修订:即使桶值改走再改回,修订也递增。
                uid = row["uid"] or _new_uid()
                cfg_rev = int(row["cfg_rev"] or 0) + 1
                self._conn.execute(
                    "UPDATE objects SET spec=?, dr_cache=?, uid=?, cfg_rev=?, rv=?,"
                    " updated_at=? WHERE name=?",
                    (stored_json, dr_cache, uid, cfg_rev, rv, now, name),
                )
                created = False
                prev_rev = cfg_rev - 1
            new_row = self._conn.execute(
                "SELECT * FROM objects WHERE name=?", (name,)
            ).fetchone()

            # 记录本次修订下两版视图的有效桶值与变更维度(与紧邻上一修订比对)。
            served_v2 = self._served(new_row, V2)
            eff_primary = served_v2["spec"].get("primaryBucket", "")
            eff_dr = served_v2["spec"].get("drBucket")
            prev_journal = None
            if prev_rev is not None:
                prev_journal = self._conn.execute(
                    "SELECT primary_bucket, dr_bucket FROM policy_revisions"
                    " WHERE policy_name=? AND uid=? AND cfg_rev=?",
                    (name, uid, prev_rev),
                ).fetchone()
            changed_primary = 1 if (
                prev_journal is None
                or (prev_journal["primary_bucket"] or "") != (eff_primary or "")
            ) else 0
            changed_dr = 1 if (
                prev_journal is None
                or (prev_journal["dr_bucket"] or None) != (eff_dr or None)
            ) else 0
            self._conn.execute(
                "INSERT INTO policy_revisions(policy_name, uid, cfg_rev, primary_bucket,"
                " dr_bucket, changed_primary, changed_dr, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (name, uid, cfg_rev, eff_primary, eff_dr,
                 changed_primary, changed_dr, now),
            )
        return self._served(new_row, version), created

    def delete(self, name: str, version: str) -> None:
        """删除对象,dr_cache 随行一起消失(同名重建即无灾备桶)。

        回执相关的票据/确认/修订日志刻意保留:重建后旧票据凭 uid 判定为
        "重建前回报"并拒绝,现有确认状态也不因删除动作被清掉。
        """
        self._check_version(version)
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM objects WHERE name=?", (name,))
            self._next_rv()
        if cur.rowcount == 0:
            raise StoreError(f"{KIND} {name!r} 不存在", status=404)

    # -------------------------------------------------------------- raw / etcd
    def raw(self) -> dict:
        """实际落盘视图:当前存储版本 + 每行原始内容。"""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM objects ORDER BY name").fetchall()
            return {
                "storageVersion": self.storage_version(),
                "objects": [
                    {
                        "name": r["name"],
                        "uid": r["uid"],
                        "configRev": r["cfg_rev"],
                        "storedSpec": json.loads(r["spec"]),
                        "drCache": r["dr_cache"],
                        "resourceVersion": r["rv"],
                        "updatedAt": int(r["updated_at"]),
                    }
                    for r in rows
                ],
            }

    # ------------------------------------------- 控制器读取 / 应用回执状态机
    def controller_read(self, name: str, controller: str) -> dict:
        """模拟某个版本的备份控制器读取当前 BackupPolicy,落一张读取票据。"""
        self._check_version(controller)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                raise StoreError(
                    f"{KIND} {name!r} 不存在,无法模拟 {controller} 控制器读取",
                    status=404,
                )
            snapshot = self._served(row, controller)["spec"]
            ticket_id = _new_ticket_id()
            now = time.time()
            cfg_rev = int(row["cfg_rev"] or 1)
            self._conn.execute(
                "INSERT INTO read_tickets(id, policy_name, controller, uid, cfg_rev,"
                " snapshot, read_at) VALUES (?,?,?,?,?,?,?)",
                (ticket_id, name, controller, row["uid"], cfg_rev,
                 json.dumps(snapshot, ensure_ascii=False), now),
            )
            self._conn.execute(
                "INSERT INTO controller_state(policy_name, controller, latest_ticket_id,"
                " updated_at) VALUES (?,?,?,?)"
                " ON CONFLICT(policy_name, controller) DO UPDATE SET"
                " latest_ticket_id=excluded.latest_ticket_id, updated_at=excluded.updated_at",
                (name, controller, ticket_id, now),
            )
        return {
            "ticketId": ticket_id,
            "controller": controller,
            "name": name,
            "uid": row["uid"],
            "cfgRev": cfg_rev,
            "snapshot": snapshot,
            "readAt": now,
        }

    def controller_report(
        self,
        name: str,
        controller: str,
        ticket_id: str | None = None,
        explicit: dict | None = None,
    ) -> dict:
        """控制器回报"已应用"。按提交时的当前策略判定,返回采纳/拒绝结果。

        拒绝时不修改 ack_* 字段,保留上一次有效确认。
        """
        self._check_version(controller)
        explicit = explicit or {}
        with self._lock, self._conn:
            ticket = None
            explicit = explicit or {}
            if ticket_id:
                ticket = self._conn.execute(
                    "SELECT * FROM read_tickets WHERE id=?", (ticket_id,)
                ).fetchone()
                if ticket is None:
                    raise StoreError(
                        f"读取票据 {ticket_id!r} 不存在(服务是否换过数据库?)",
                        status=404,
                    )
                if ticket["policy_name"] != name or ticket["controller"] != controller:
                    raise StoreError("读取票据与提交的策略名称/控制器版本不匹配", status=400)
                rep_uid = ticket["uid"]
                rep_rev = int(ticket["cfg_rev"])
                snapshot = json.loads(ticket["snapshot"])
            else:
                # 无票据的显式回报:接受 cfgRev/configRev/revision 等常见字段名。
                rep_uid = explicit.get("uid") or explicit.get("policyUid")
                rep_rev = int(
                    explicit.get("cfgRev")
                    or explicit.get("cfg_rev")
                    or explicit.get("configRev")
                    or explicit.get("revision")
                    or 0
                )
                snapshot = explicit.get("snapshot") or {}
                if not rep_rev:
                    raise StoreError(
                        "回报需要 ticketId;或在 body 中提供 cfgRev/configRev/revision",
                        status=400,
                    )

            row = self._conn.execute(
                "SELECT * FROM objects WHERE name=?", (name,)
            ).fetchone()
            now = time.time()

            if row is None:
                return self._reject_report(
                    name, controller, ticket, now, REASON_MISSING,
                    f"策略 {name!r} 已不存在,回报无法按当前策略判定,予以拒绝;"
                    "现有确认状态保留",
                )
            if not rep_uid:
                # 未带 uid:以当前 incarnation 为准,但修订号必须属于当前 incarnation
                # 的修订日志;否则说明它来自同名重建前(或不存在的修订)。
                rep_uid = row["uid"]
                known = self._conn.execute(
                    "SELECT 1 FROM policy_revisions WHERE policy_name=? AND uid=?"
                    " AND cfg_rev=?",
                    (name, rep_uid, rep_rev),
                ).fetchone()
                if known is None:
                    return self._reject_report(
                        name, controller, ticket, now, REASON_REBUILT,
                        f"回报的配置修订 rev{rep_rev} 不属于当前策略 incarnation"
                        f" {str(rep_uid)[:12]}…(可能是同名重建前的读取);"
                        "重建前的回报一律拒绝,现有确认状态保留",
                    )
            if row["uid"] != rep_uid:
                return self._reject_report(
                    name, controller, ticket, now, REASON_REBUILT,
                    f"回报基于同名策略 {name!r} 重建前的读取快照(incarnation "
                    f"{str(rep_uid)[:12]}…),当前对象已是 {str(row['uid'])[:12]}…;"
                    "同名重建前的回报一律拒绝,现有确认状态保留",
                )
            cur_rev = int(row["cfg_rev"] or 1)
            if self._affects_since(name, rep_uid, rep_rev, cur_rev, controller):
                relevant = "主桶" if controller == V1 else "主桶/灾备桶"
                return self._reject_report(
                    name, controller, ticket, now, REASON_STALE,
                    f"该控制器读取于配置修订 rev{rep_rev},此后{controller} 关心的"
                    f" {relevant} 配置发生过变更(当前 rev{cur_rev});迟到回报按提交时"
                    "策略判定为过时,拒绝且不覆盖现有确认",
                )

            # 采纳:写入(或刷新)该控制器最近一次有效确认。
            self._conn.execute(
                "INSERT INTO controller_state(policy_name, controller, ack_uid, ack_cfg_rev,"
                " ack_snapshot, ack_at, last_report_at, last_report_ok,"
                " last_report_reason, last_report_message, updated_at)"
                " VALUES (?,?,?,?,?,?,?,1,NULL,?,?)"
                " ON CONFLICT(policy_name, controller) DO UPDATE SET"
                " ack_uid=excluded.ack_uid, ack_cfg_rev=excluded.ack_cfg_rev,"
                " ack_snapshot=excluded.ack_snapshot, ack_at=excluded.ack_at,"
                " last_report_at=excluded.last_report_at, last_report_ok=1,"
                " last_report_reason=NULL,"
                " last_report_message=excluded.last_report_message,"
                " updated_at=excluded.updated_at",
                (name, controller, rep_uid, rep_rev,
                 json.dumps(snapshot, ensure_ascii=False), now,
                 now, f"{controller} 已应用当前配置 rev{rep_rev}", now),
            )
            if ticket is not None:
                self._conn.execute(
                    "UPDATE read_tickets SET report_at=?, report_ok=1,"
                    " report_reason=NULL WHERE id=?",
                    (now, ticket["id"]),
                )
            status = self._controller_status_locked(name)
            return {
                "accepted": True,
                "ok": True,
                "reason": None,
                "message": f"{controller} 控制器回报已采纳:已应用当前配置 rev{rep_rev}",
                "report": {
                    "controller": controller,
                    "name": name,
                    "uid": rep_uid,
                    "cfgRev": rep_rev,
                    "at": now,
                },
                "status": status,
            }

    def _reject_report(self, name, controller, ticket, now, reason, message) -> dict:
        """记录一次被拒回报;刻意不触碰 ack_* 列。"""
        self._conn.execute(
            "INSERT INTO controller_state(policy_name, controller, last_report_at,"
            " last_report_ok, last_report_reason, last_report_message, updated_at)"
            " VALUES (?,?,?,0,?,?,?)"
            " ON CONFLICT(policy_name, controller) DO UPDATE SET"
            " last_report_at=excluded.last_report_at, last_report_ok=0,"
            " last_report_reason=excluded.last_report_reason,"
            " last_report_message=excluded.last_report_message,"
            " updated_at=excluded.updated_at",
            (name, controller, now, reason, message, now),
        )
        if ticket is not None:
            self._conn.execute(
                "UPDATE read_tickets SET report_at=?, report_ok=0, report_reason=?"
                " WHERE id=?",
                (now, reason, ticket["id"]),
            )
        return {
            "accepted": False,
            "ok": False,
            "reason": reason,
            "message": message,
            "status": self._controller_status_locked(name),
        }

    def controller_status(self, name: str) -> dict:
        """返回某策略下 v1/v2 两版控制器的应用状态(页面每 2s 轮询)。"""
        with self._lock:
            return self._controller_status_locked(name)

    def _controller_status_locked(self, name: str) -> dict:
        row = self._conn.execute(
            "SELECT * FROM objects WHERE name=?", (name,)
        ).fetchone()
        result = {
            "name": name,
            "exists": row is not None,
            "storageVersion": self.storage_version(),
            "controllers": {},
        }
        if row is not None:
            result["uid"] = row["uid"]
            result["cfgRev"] = int(row["cfg_rev"] or 1)
        for controller in VERSIONS:
            state = self._conn.execute(
                "SELECT * FROM controller_state WHERE policy_name=? AND controller=?",
                (name, controller),
            ).fetchone()
            ticket = None
            ticket_id = state["latest_ticket_id"] if state is not None else None
            if ticket_id:
                ticket = self._conn.execute(
                    "SELECT * FROM read_tickets WHERE id=?", (ticket_id,)
                ).fetchone()
            if ticket is None:
                ticket = self._conn.execute(
                    "SELECT * FROM read_tickets WHERE policy_name=? AND controller=?"
                    " ORDER BY read_at DESC, rowid DESC LIMIT 1",
                    (name, controller),
                ).fetchone()
            result["controllers"][controller] = self._one_controller_status(
                name, controller, row, state, ticket
            )
        return result

    def _one_controller_status(self, name, controller, row, state, ticket) -> dict:
        cur_uid = row["uid"] if row is not None else None
        cur_rev = int(row["cfg_rev"] or 1) if row is not None else None
        current_spec = self._served(row, controller)["spec"] if row is not None else None

        ack = None
        if state is not None and state["ack_cfg_rev"] is not None:
            try:
                ack_snapshot = json.loads(state["ack_snapshot"]) if state["ack_snapshot"] else None
            except (ValueError, TypeError):
                ack_snapshot = None
            ack = {
                "uid": state["ack_uid"],
                "cfgRev": int(state["ack_cfg_rev"]),
                "at": state["ack_at"],
                "snapshot": ack_snapshot,
            }

        pending_ticket = None
        if ticket is not None:
            pending_ticket = {
                "ticketId": ticket["id"],
                "uid": ticket["uid"],
                "cfgRev": int(ticket["cfg_rev"]),
                "snapshot": json.loads(ticket["snapshot"]),
                "readAt": ticket["read_at"],
                "reportAt": ticket["report_at"],
                "reportOk": (None if ticket["report_ok"] is None
                             else bool(ticket["report_ok"])),
                "reportReason": ticket["report_reason"],
            }

        last_report = None
        if state is not None and state["last_report_at"] is not None:
            last_report = {
                "at": state["last_report_at"],
                "ok": bool(state["last_report_ok"]),
                "reason": state["last_report_reason"],
                "message": state["last_report_message"],
            }

        # 状态判定(与回报判定共用同一套"相关变更事件"规则)。
        if row is None:
            status = "missing"
            applied_current = False
        elif ack is None:
            status = "never"
            applied_current = False
        elif ack["uid"] != cur_uid:
            # 最近一次确认属于同名重建前的 incarnation,不能代表当前对象。
            status = "rebuilt"
            applied_current = False
        elif self._affects_since(name, cur_uid, ack["cfgRev"], cur_rev, controller):
            status = "needs_apply"
            applied_current = False
        else:
            status = "current"
            applied_current = True

        return {
            "controller": controller,
            "status": status,
            "appliedCurrent": applied_current,
            "current": {"uid": cur_uid, "cfgRev": cur_rev, "spec": current_spec},
            "ack": ack,
            "pendingTicket": pending_ticket,
            "lastReport": last_report,
        }

    def _affects_since(self, name: str, uid: str, since_rev: int,
                       until_rev: int, controller: str) -> bool:
        """区间 (since_rev, until_rev] 内是否出现该控制器关心的桶变更事件。"""
        if until_rev is None or since_rev is None or until_rev <= since_rev:
            return False
        rows = self._conn.execute(
            "SELECT changed_primary, changed_dr FROM policy_revisions"
            " WHERE policy_name=? AND uid=? AND cfg_rev > ? AND cfg_rev <= ?"
            " ORDER BY cfg_rev",
            (name, uid, since_rev, until_rev),
        ).fetchall()
        for r in rows:
            if r["changed_primary"]:
                return True  # 主桶变更对 v1/v2 都有影响
            if controller == V2 and r["changed_dr"]:
                return True  # 灾备桶变更只影响 v2
        return False

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _check_version(version: str) -> None:
        if version not in VERSIONS:
            raise StoreError(f"不支持的版本: {version!r},可选 {VERSIONS}", status=404)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
