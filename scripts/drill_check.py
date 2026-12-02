#!/usr/bin/env python3
"""换版演练端到端核对脚本(仅标准库)。

对运行中的服务依次验证需求点:
  1. 预置策略存在,v2 能读到主桶+灾备桶,v1 只读到主桶
  2. v2 保存新值 -> 退回 v1 存储 -> 落盘 spec 只留主桶,两版仍可编辑
  3. 切回 v2 -> 两个桶都取各自最后一次保存的值
  4. 回退期间用 v1 删除并同名重建 -> 新策略没有灾备桶
用法: python3 drill_check.py [base_url]   (默认 http://127.0.0.1:8080)
退出码 0 = 全部通过。
"""

import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8080"
API = f"{BASE}/apis/backup.example.com"
NAME = "sample-policy"

failures = []
checks = 0


def req(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def check(label, cond, detail=""):
    global checks
    checks += 1
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {label}" + (f"  | {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def etcd():
    _, d = req("GET", f"{BASE}/api/etcd")
    return d


def stored_spec(name=NAME):
    for o in etcd()["objects"]:
        if o["name"] == name:
            return o["storedSpec"], o["drCache"]
    return None, None


print(f"== 目标: {BASE} ==\n-- 0. 复位:切回 v2 并重建预置策略 --")
req("POST", f"{BASE}/api/storage-version", {"version": "v2"})
req("DELETE", f"{API}/v2/backuppolicies/{NAME}")
s, _ = req("PUT", f"{API}/v2/backuppolicies/{NAME}",
           {"spec": {"primaryBucket": "main-bucket", "drBucket": "dr-bucket"}})
check("复位:预置策略就绪", s in (200, 201))

print("-- 1. 预置策略与两版可读 --")
s, v1 = req("GET", f"{API}/v1/backuppolicies/{NAME}")
check("v1 读到主桶", v1.get("spec", {}).get("primaryBucket") == "main-bucket",
      json.dumps(v1.get("spec")))
check("v1 视图不含灾备桶字段", "drBucket" not in v1.get("spec", {}))
s, v2 = req("GET", f"{API}/v2/backuppolicies/{NAME}")
check("v2 读到主桶+灾备桶",
      v2.get("spec", {}).get("primaryBucket") == "main-bucket"
      and v2["spec"].get("drBucket") == "dr-bucket", json.dumps(v2.get("spec")))

print("-- 2. v2 保存新值后退回 v1 存储 --")
req("PUT", f"{API}/v2/backuppolicies/{NAME}",
    {"spec": {"primaryBucket": "main-v2", "drBucket": "dr-v2"}})
s, d = req("POST", f"{BASE}/api/storage-version", {"version": "v1"})
check("切换到 v1 存储", s == 200 and d.get("storageVersion") == "v1")
spec, cache = stored_spec()
check("落盘 spec 只留主桶", spec == {"primaryBucket": "main-v2"}, json.dumps(spec))
check("灾备桶最后值留在 dr_cache", cache == "dr-v2", f"drCache={cache}")

print("-- 3. v1 存储期间两版仍可编辑 --")
s, v1 = req("PUT", f"{API}/v1/backuppolicies/{NAME}",
            {"spec": {"primaryBucket": "main-v1edit"}})
check("v1 可编辑主桶", s == 200 and v1["spec"]["primaryBucket"] == "main-v1edit")
s, v2 = req("GET", f"{API}/v2/backuppolicies/{NAME}")
check("v1 存储下 v2 仍可读(灾备桶来自记忆)",
      v2["spec"].get("drBucket") == "dr-v2", json.dumps(v2.get("spec")))
s, v2 = req("PUT", f"{API}/v2/backuppolicies/{NAME}",
            {"spec": {"primaryBucket": "main-v2edit", "drBucket": "dr-v2edit"}})
check("v1 存储下 v2 仍可编辑", s == 200)
spec, cache = stored_spec()
check("编辑后落盘仍只留主桶", spec == {"primaryBucket": "main-v2edit"}, json.dumps(spec))
check("新灾备桶值更新到 dr_cache", cache == "dr-v2edit", f"drCache={cache}")

print("-- 4. 切回 v2:两个桶各取最后一次保存的值 --")
s, d = req("POST", f"{BASE}/api/storage-version", {"version": "v2"})
check("切换到 v2 存储", s == 200 and d.get("storageVersion") == "v2")
spec, _ = stored_spec()
check("落盘恢复为双桶,且都是最后保存值",
      spec == {"primaryBucket": "main-v2edit", "drBucket": "dr-v2edit"},
      json.dumps(spec))
s, v2 = req("GET", f"{API}/v2/backuppolicies/{NAME}")
check("v2 读到双桶最后值",
      v2["spec"].get("primaryBucket") == "main-v2edit"
      and v2["spec"].get("drBucket") == "dr-v2edit")

print("-- 5. 回退期间 v1 删除并同名重建 -> 无灾备桶 --")
req("POST", f"{BASE}/api/storage-version", {"version": "v1"})
s, _ = req("DELETE", f"{API}/v1/backuppolicies/{NAME}")
check("v1 删除成功", s == 200)
s, _ = req("PUT", f"{API}/v1/backuppolicies/{NAME}",
           {"spec": {"primaryBucket": "main-reborn"}})
check("v1 同名重建成功", s in (200, 201))
s, v2 = req("GET", f"{API}/v2/backuppolicies/{NAME}")
check("新策略 v2 视图没有灾备桶",
      "drBucket" not in v2.get("spec", {}), json.dumps(v2.get("spec")))
_, cache = stored_spec()
check("新策略 dr_cache 为空", cache is None, f"drCache={cache}")
s, d = req("POST", f"{BASE}/api/storage-version", {"version": "v2"})
spec, _ = stored_spec()
check("切回 v2 后新策略仍无灾备桶",
      spec == {"primaryBucket": "main-reborn"}, json.dumps(spec))

print(f"\n== 结果: {checks - len(failures)}/{checks} 通过 ==")
if failures:
    print("失败项:")
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("全部通过。")
