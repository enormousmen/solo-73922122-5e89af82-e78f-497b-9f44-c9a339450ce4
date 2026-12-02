"""BackupPolicy CRD 换版演练 —— Flask HTTP 层。

路由分三类:
- /apis/backup.example.com/{v1,v2}/backuppolicies[/<name>]  模拟 K8s CRD 两版接口
- /api/storage-version、/api/etcd                            演练控制面(切版本、看落盘)
- /                                                          网页控制台
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from store import GROUP, KIND, PLURAL, Store, StoreError

DB_PATH = os.environ.get("DB_PATH", "/data/backuppolicy.db")

app = Flask(__name__)
store = Store(DB_PATH)


@app.errorhandler(StoreError)
def handle_store_error(err: StoreError):
    return jsonify({"kind": "Status", "status": "Failure", "message": str(err)}), err.status


# ------------------------------------------------------------- CRD 两版接口
def crd_path(suffix: str = "") -> str:
    return f"/apis/{GROUP}/<version>/{PLURAL}{suffix}"


@app.get(crd_path())
def list_policies(version: str):
    return jsonify(store.list(version))


@app.post(crd_path())
def create_policy(version: str):
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("metadata") or {}).get("name") or body.get("name")
    if not name:
        return jsonify({"message": "缺少 metadata.name"}), 400
    obj, created = store.upsert(name, body.get("spec") or {}, version)
    return jsonify(obj), (201 if created else 200)


@app.get(crd_path("/<name>"))
def get_policy(version: str, name: str):
    return jsonify(store.get(name, version))


@app.put(crd_path("/<name>"))
def put_policy(version: str, name: str):
    body = request.get_json(force=True, silent=True) or {}
    obj, created = store.upsert(name, body.get("spec") or {}, version)
    return jsonify(obj), (201 if created else 200)


@app.delete(crd_path("/<name>"))
def delete_policy(version: str, name: str):
    store.delete(name, version)
    return jsonify({"kind": "Status", "status": "Success", "deleted": name})


# ------------------------------------------------------------- 演练控制面
@app.get("/api/storage-version")
def get_storage_version():
    return jsonify({"storageVersion": store.storage_version()})


@app.post("/api/storage-version")
def switch_storage_version():
    body = request.get_json(force=True, silent=True) or {}
    result = store.set_storage_version(body.get("version", ""))
    return jsonify({"storageVersion": store.storage_version(), "migration": result})


@app.get("/api/etcd")
def etcd_dump():
    """实际落盘内容(类比直接查 etcd)。"""
    return jsonify(store.raw())


# ------------------------------------------------------------- 网页控制台
@app.get("/")
def index():
    return render_template("index.html", group=GROUP, kind=KIND)


@app.get("/healthz")
def healthz():
    return {"ok": True}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
