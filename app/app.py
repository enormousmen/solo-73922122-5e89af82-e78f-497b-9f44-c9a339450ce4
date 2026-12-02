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


# ----------------------------------------------- 控制器读取 / 应用回执演练
@app.get("/api/controllers/<name>/status")
def controller_status(name: str):
    """两版模拟控制器各自是否已应用当前配置(页面轮询)。"""
    return jsonify(store.controller_status(name))


@app.get("/api/apply-status/<name>")
def apply_status_alias(name: str):
    """同上,便于按"应用状态"语义调用。"""
    return jsonify(store.controller_status(name))


@app.get("/api/apply-status")
def apply_status_query():
    name = (request.args.get("name") or "").strip()
    if not name:
        raise StoreError("缺少 name 查询参数", status=400)
    return jsonify(store.controller_status(name))


@app.get("/api/controller-status")
def controller_status_query_alias():
    """查询形式的应用状态别名:/api/controller-status?name=<name>。"""
    return apply_status_query()


@app.post("/api/controllers/<controller>/read")
def controller_read(controller: str):
    """模拟指定版本控制器读取 BackupPolicy,生成持久化读取票据。"""
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        raise StoreError("缺少 name", status=400)
    result = store.controller_read(name, controller)
    return jsonify(result), 201


@app.post("/api/controller/<controller>/read")
def controller_read_alias(controller: str):
    return controller_read(controller)


@app.post("/api/controllers/<controller>/report")
def controller_report(controller: str):
    """控制器稍后回报"已应用";按提交时策略判定,过时/重建前回报返回 409。"""
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        raise StoreError("缺少 name", status=400)
    ticket_id = body.get("ticketId") or body.get("ticket_id")
    result = store.controller_report(
        name,
        controller,
        ticket_id=ticket_id,
        explicit=body if not ticket_id else None,
    )
    return jsonify(result), (200 if result.get("accepted") else 409)


@app.post("/api/controller/<controller>/ack")
def controller_ack_alias(controller: str):
    """回报(ack)别名,请求体同 /api/controllers/<v>/report。"""
    return controller_report(controller)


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
