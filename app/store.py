"""BackupPolicy CRD 存储层:SQLite 持久化 + 多版本转换(无 Flask 依赖,可单测)。

模拟 Kubernetes CRD 的存储版本(storage version)语义:

- 集群任意时刻只有一个 storage version(v1 或 v2),etcd 里落盘的 spec 以该版本保存。
- v1beta1(下称 v1)是老版本,spec 只认识主桶 primaryBucket。
- v2 在 v1 基础上增加灾备桶 drBucket。
- 读写时按"请求版本 <-> 存储版本"做转换:
    * 存储为 v1 时,落盘 spec 只含 primaryBucket;v2 写入的 drBucket 不落地,
      记入 dr_cache(每行跟随对象生命周期,删除即消失)。
    * 存储切回 v2 时,drBucket 从 dr_cache 恢复,即"取各自最后一次保存的值"。
- 删除对象会连同 dr_cache 一起删除,因此回退期间同名重建的对象没有灾备桶。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

V1 = "v1"
V2 = "v2"
VERSIONS = (V1, V2)

GROUP = "backup.example.com"
KIND = "BackupPolicy"
PLURAL = "backuppolicies"

SEED_NAME = "sample-policy"
SEED_PRIMARY = "main-bucket"
SEED_DR = "dr-bucket"


class StoreError(Exception):
    """存储层错误,status 用于映射 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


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
                    rv         INTEGER NOT NULL,     -- 该对象的 resourceVersion
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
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
                self._conn.execute(
                    "INSERT INTO objects(name, spec, dr_cache, rv, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (
                        SEED_NAME,
                        json.dumps(
                            {"primaryBucket": SEED_PRIMARY, "drBucket": SEED_DR}
                        ),
                        SEED_DR,
                        self._next_rv(),
                        now,
                        now,
                    ),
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
        """切换存储版本,并把已落盘对象迁移到新版本(类比 K8s storage migration)。"""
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
                self._conn.execute(
                    "INSERT INTO objects(name, spec, dr_cache, rv, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (name, stored_json, dr_cache, rv, now, now),
                )
                created = True
            else:
                self._conn.execute(
                    "UPDATE objects SET spec=?, dr_cache=?, rv=?, updated_at=? WHERE name=?",
                    (stored_json, dr_cache, rv, now, name),
                )
                created = False
            new_row = self._conn.execute(
                "SELECT * FROM objects WHERE name=?", (name,)
            ).fetchone()
        return self._served(new_row, version), created

    def delete(self, name: str, version: str) -> None:
        """删除对象,dr_cache 随行一起消失(同名重建即无灾备桶)。"""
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
                        "storedSpec": json.loads(r["spec"]),
                        "drCache": r["dr_cache"],
                        "resourceVersion": r["rv"],
                        "updatedAt": int(r["updated_at"]),
                    }
                    for r in rows
                ],
            }

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _check_version(version: str) -> None:
        if version not in VERSIONS:
            raise StoreError(f"不支持的版本: {version!r},可选 {VERSIONS}", status=404)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
