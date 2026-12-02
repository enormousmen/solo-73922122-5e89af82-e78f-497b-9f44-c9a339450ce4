#!/usr/bin/env python3
"""控制器应用回执端到端核对脚本(仅标准库)。

对运行中的演练服务验证本次新增的"控制器读取 -> 稍后回报已应用"语义:

  A. 复位到已知状态,状态/读取/回报接口与别名可用,读取快照符合版本视图
  B. v1/v2 读取后回报 -> 两版均"已应用当前配置"
  C. 只改灾备桶:v1 旧读取/确认仍有效;v2 须重新应用;v2 迟到旧票据被拒(stale),
     且现有确认不被覆盖;v2 重新读取回报后恢复
  D. 改主桶:两版都须重新应用;两版旧票据的迟到回报均被拒(stale),确认保留;
     重新读取回报后恢复
  E. 灾备桶改走再改回:值与旧确认相同也算变更,旧票据回报仍判 stale;
     期间 v1 不受灾备桶影响
  F. 单纯切换存储版本(v1<->v2 往返)不改变 cfgRev/应用状态/确认;
     v1 存储期间读取的票据,切回 v2 后仍可正常回报
  G. 同名删除重建:重建前的票据回报被拒(rebuilt),旧确认保留并标记失效;
     新 incarnation 读取回报后恢复;未知票据 404

用法: python3 scripts/apply_check.py [base_url]   (默认 http://127.0.0.1:8080)
退出码 0 = 全部通过。重启持久性由 scripts/restart_check.py 单独核对。
"""

import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8080"
API = f"{BASE}/apis/backup.example.com"
CTRL = f"{BASE}/api/controllers"
NAME = "sample-policy"

failures = []
checks = 0


def req(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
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


def status():
    s, d = req("GET", f"{CTRL}/{NAME}/status")
    assert s == 200, f"status 查询失败 {s}: {d}"
    return d


def read(controller, base=CTRL):
    s, d = req("POST", f"{base}/{controller}/read", {"name": NAME})
    assert s == 201, f"read {controller} 失败 {s}: {d}"
    return d


def report(controller, ticket_id, base=CTRL):
    return req("POST", f"{base}/{controller}/report",
               {"name": NAME, "ticketId": ticket_id})


def put(version, spec):
    return req("PUT", f"{API}/{version}/backuppolicies/{NAME}", {"spec": spec})


def switch(version):
    return req("POST", f"{BASE}/api/storage-version", {"version": version})


def cinfo(st, c):
    return st["controllers"][c]


print(f"== 控制器应用回执核对,目标: {BASE} ==")

# ---------------------------------------------------------------- A. 复位
print("\n-- A. 复位到已知状态并核对接口 --")
switch("v2")
req("DELETE", f"{API}/v2/backuppolicies/{NAME}")
s, d = put("v2", {"primaryBucket": "main-bucket", "drBucket": "dr-bucket"})
check("复位:预置双桶策略就绪", s in (200, 201), f"HTTP {s}")

st = status()
check("状态接口返回 exists 且存储版本 v2",
      st.get("exists") is True and st.get("storageVersion") == "v2",
      json.dumps({k: st.get(k) for k in ("exists", "storageVersion", "cfgRev")}, ensure_ascii=False))
check("新 incarnation 配置修订从 rev1 开始", st.get("cfgRev") == 1, f"cfgRev={st.get('cfgRev')}")
check("两版控制器状态齐备", set(st["controllers"]) == {"v1", "v2"})

s, d = req("GET", f"{BASE}/api/apply-status/{NAME}")
check("别名 GET /api/apply-status/<name> 可用", s == 200 and "controllers" in d, f"HTTP {s}")

t_v1_a = read("v1")
t_v2_a = read("v2")
check("v1 读取快照只有主桶",
      t_v1_a["snapshot"] == {"primaryBucket": "main-bucket"},
      json.dumps(t_v1_a["snapshot"], ensure_ascii=False))
check("v2 读取快照含主桶+灾备桶",
      t_v2_a["snapshot"] == {"primaryBucket": "main-bucket", "drBucket": "dr-bucket"},
      json.dumps(t_v2_a["snapshot"], ensure_ascii=False))
check("读取票据带 uid/cfgRev/ticketId",
      bool(t_v1_a.get("ticketId", "").startswith("rt_")) and t_v1_a["cfgRev"] == 1
      and bool(t_v1_a.get("uid")), json.dumps({k: t_v1_a.get(k) for k in ("ticketId", "cfgRev", "uid")}))
st = status()
check("状态中可见两版待回报票据",
      cinfo(st, "v1")["pendingTicket"]["ticketId"] == t_v1_a["ticketId"]
      and cinfo(st, "v2")["pendingTicket"]["ticketId"] == t_v2_a["ticketId"])

# 别名路由:POST /api/controller/<v>/read 与 /ack
s, d = req("POST", f"{BASE}/api/controller/v1/read", {"name": NAME})
check("别名 POST /api/controller/v1/read 可用", s == 201 and d.get("ticketId"), f"HTTP {s}")
t_v1_alias = d
s, d = req("POST", f"{BASE}/api/controller/v1/ack",
           {"name": NAME, "ticketId": t_v1_alias["ticketId"]})
check("别名 POST /api/controller/v1/ack 可采纳回报", s == 200 and d.get("accepted") is True, f"HTTP {s}")

# ---------------------------------------------------------------- B. 初次回报
print("\n-- B. 两版首次回报已应用 --")
s, d = report("v1", t_v1_a["ticketId"])
check("v1 票据回报采纳", s == 200 and d.get("accepted") is True, f"HTTP {s} {d.get('reason','')}")
s, d = report("v2", t_v2_a["ticketId"])
check("v2 票据回报采纳", s == 200 and d.get("accepted") is True, f"HTTP {s} {d.get('reason','')}")
st = status()
check("v1 显示已应用当前配置(rev1)",
      cinfo(st, "v1")["status"] == "current" and cinfo(st, "v1")["appliedCurrent"] is True
      and cinfo(st, "v1")["ack"]["cfgRev"] == 1,
      cinfo(st, "v1")["status"])
check("v2 显示已应用当前配置(rev1)",
      cinfo(st, "v2")["status"] == "current" and cinfo(st, "v2")["appliedCurrent"] is True
      and cinfo(st, "v2")["ack"]["cfgRev"] == 1,
      cinfo(st, "v2")["status"])

# ------------------------------------------------- C. 只改灾备桶的相关性规则
print("\n-- C. 只改灾备桶:v1 仍有效,v2 须重新应用;迟到回报拒绝 --")
s, d = put("v2", {"primaryBucket": "main-bucket", "drBucket": "dr-new"})
check("v2 改灾备桶保存成功", s == 200, f"HTTP {s}")
st = status()
check("配置修订递增到 rev2", st["cfgRev"] == 2, f"cfgRev={st['cfgRev']}")
check("只改灾备桶后 v1 仍判定已应用当前配置",
      cinfo(st, "v1")["appliedCurrent"] is True and cinfo(st, "v1")["status"] == "current",
      cinfo(st, "v1")["status"])
check("只改灾备桶后 v2 判定待重新应用",
      cinfo(st, "v2")["appliedCurrent"] is False and cinfo(st, "v2")["status"] == "needs_apply",
      cinfo(st, "v2")["status"])

s, d = report("v2", t_v2_a["ticketId"])
check("v2 对 rev1 旧票据的迟到回报被拒(409 stale)",
      s == 409 and d.get("accepted") is False and d.get("reason") == "stale",
      f"HTTP {s} reason={d.get('reason')}")
st = status()
check("被拒后 v2 现有确认保留(仍为 rev1)",
      cinfo(st, "v2")["ack"] is not None and cinfo(st, "v2")["ack"]["cfgRev"] == 1,
      json.dumps(cinfo(st, "v2")["ack"], ensure_ascii=False))
check("拒绝结果记录在最近回报中",
      cinfo(st, "v2")["lastReport"] and cinfo(st, "v2")["lastReport"]["ok"] is False
      and cinfo(st, "v2")["lastReport"]["reason"] == "stale")

# v1 的旧读取/确认在灾备桶变更后依然有效:旧票据再次回报应被采纳
s, d = report("v1", t_v1_a["ticketId"])
check("v1 旧票据在仅灾备桶变更后回报仍采纳(确认持续有效)",
      s == 200 and d.get("accepted") is True, f"HTTP {s} reason={d.get('reason')}")

t_v2_b = read("v2")
check("v2 重新读取快照为新灾备桶", t_v2_b["snapshot"].get("drBucket") == "dr-new",
      json.dumps(t_v2_b["snapshot"], ensure_ascii=False))
s, d = report("v2", t_v2_b["ticketId"])
check("v2 新票据回报采纳并恢复 current",
      s == 200 and d.get("accepted") is True
      and d["status"]["controllers"]["v2"]["status"] == "current", f"HTTP {s}")

# ------------------------------------------------------------- D. 改主桶
print("\n-- D. 改主桶:两版都要重新应用 --")
s, d = put("v1", {"primaryBucket": "main-changed"})
check("v1 改主桶保存成功(灾备桶记忆保持)", s == 200, f"HTTP {s}")
st = status()
check("配置修订递增到 rev3", st["cfgRev"] == 3, f"cfgRev={st['cfgRev']}")
check("改主桶后 v1 待重新应用", cinfo(st, "v1")["status"] == "needs_apply", cinfo(st, "v1")["status"])
check("改主桶后 v2 也待重新应用", cinfo(st, "v2")["status"] == "needs_apply", cinfo(st, "v2")["status"])

s, d = report("v1", t_v1_a["ticketId"])
check("v1 rev1 旧票据迟到回报被拒(stale)", s == 409 and d.get("reason") == "stale",
      f"HTTP {s} reason={d.get('reason')}")
s, d = report("v2", t_v2_a["ticketId"])
check("v2 rev1 旧票据迟到回报被拒(stale)", s == 409 and d.get("reason") == "stale",
      f"HTTP {s} reason={d.get('reason')}")
st = status()
check("两版现有确认均保留(v1=rev1,v2=rev2)",
      cinfo(st, "v1")["ack"]["cfgRev"] == 1 and cinfo(st, "v2")["ack"]["cfgRev"] == 2,
      f"v1={cinfo(st, 'v1')['ack']['cfgRev']} v2={cinfo(st, 'v2')['ack']['cfgRev']}")

t_v1_c = read("v1")
check("v1 重新读取只含新主桶", t_v1_c["snapshot"] == {"primaryBucket": "main-changed"},
      json.dumps(t_v1_c["snapshot"], ensure_ascii=False))
s, d = report("v1", t_v1_c["ticketId"])
check("v1 重新回报后 current(rev3)",
      s == 200 and d["status"]["controllers"]["v1"]["status"] == "current", f"HTTP {s}")
t_v2_c = read("v2")
check("v2 重新读取为新主桶+保留的灾备桶",
      t_v2_c["snapshot"] == {"primaryBucket": "main-changed", "drBucket": "dr-new"},
      json.dumps(t_v2_c["snapshot"], ensure_ascii=False))
s, d = report("v2", t_v2_c["ticketId"])
check("v2 重新回报后 current(rev3)",
      s == 200 and d["status"]["controllers"]["v2"]["status"] == "current", f"HTTP {s}")

# --------------------------------------------- E. 桶值改走再改回也算变更
print("\n-- E. 灾备桶改走再改回(值复原仍算变更) --")
put("v2", {"primaryBucket": "main-changed", "drBucket": "dr-away"})
s, d = put("v2", {"primaryBucket": "main-changed", "drBucket": "dr-new"})
check("灾备桶改回原值保存成功(rev5)", s == 200, f"HTTP {s}")
st = status()
check("修订到 rev5 且灾备桶值与 rev3 确认时相同",
      st["cfgRev"] == 5 and cinfo(st, "v2")["current"]["spec"].get("drBucket") == "dr-new",
      f"cfgRev={st['cfgRev']}")
check("主桶未再变,v1 保持 current(rev3)",
      cinfo(st, "v1")["status"] == "current" and cinfo(st, "v1")["ack"]["cfgRev"] == 3,
      cinfo(st, "v1")["status"])
check("值虽复原,v2 仍须重新应用(改走再改回算变更)",
      cinfo(st, "v2")["status"] == "needs_apply" and cinfo(st, "v2")["ack"]["cfgRev"] == 3,
      cinfo(st, "v2")["status"])
s, d = report("v2", t_v2_c["ticketId"])
check("rev3 旧票据在值复原后回报仍被拒(stale)",
      s == 409 and d.get("reason") == "stale", f"HTTP {s} reason={d.get('reason')}")
t_v2_d = read("v2")
check("新读取快照值确为复原后的 dr-new", t_v2_d["snapshot"].get("drBucket") == "dr-new")
s, d = report("v2", t_v2_d["ticketId"])
check("v2 按 rev5 重新回报后 current",
      s == 200 and d["status"]["controllers"]["v2"]["status"] == "current", f"HTTP {s}")

# ------------------------------------------- F. 纯存储版本切换不影响回执
print("\n-- F. 切换存储版本不影响应用状态/待回报配置 --")
before = status()
check("切换前两版均 current",
      cinfo(before, "v1")["status"] == "current" and cinfo(before, "v2")["status"] == "current")
s, d = switch("v1")
check("切到 v1 存储", s == 200 and d.get("storageVersion") == "v1")
t_sw_v1 = read("v1")
t_sw_v2 = read("v2")
check("v1 存储期间 v1 读取快照仍只有主桶",
      t_sw_v1["snapshot"] == {"primaryBucket": "main-changed"},
      json.dumps(t_sw_v1["snapshot"], ensure_ascii=False))
check("v1 存储期间 v2 读取仍能从 drCache 读到灾备桶",
      t_sw_v2["snapshot"].get("drBucket") == "dr-new",
      json.dumps(t_sw_v2["snapshot"], ensure_ascii=False))
s, d = switch("v2")
check("切回 v2 存储", s == 200 and d.get("storageVersion") == "v2")
after = status()
check("往返后 cfgRev 不变(仍 rev5)", after["cfgRev"] == before["cfgRev"] == 5,
      f"before={before['cfgRev']} after={after['cfgRev']}")
check("往返后两版状态与确认修订不变",
      cinfo(after, "v1")["status"] == "current" and cinfo(after, "v1")["ack"]["cfgRev"] == 3
      and cinfo(after, "v2")["status"] == "current" and cinfo(after, "v2")["ack"]["cfgRev"] == 5,
      f"v1={cinfo(after,'v1')['status']}/{cinfo(after,'v1')['ack']['cfgRev']} "
      f"v2={cinfo(after,'v2')['status']}/{cinfo(after,'v2')['ack']['cfgRev']}")
s, d = report("v1", t_sw_v1["ticketId"])
check("v1 存储期间读取的票据在切回后回报仍采纳", s == 200 and d.get("accepted") is True,
      f"HTTP {s} reason={d.get('reason')}")
s, d = report("v2", t_sw_v2["ticketId"])
check("v2 存储期间读取的票据在切回后回报仍采纳", s == 200 and d.get("accepted") is True,
      f"HTTP {s} reason={d.get('reason')}")
s, etcd = req("GET", f"{BASE}/api/etcd")
obj = next((o for o in etcd["objects"] if o["name"] == NAME), None)
check("往返后落盘仍为双桶最后值",
      obj is not None and obj["storedSpec"] == {"primaryBucket": "main-changed", "drBucket": "dr-new"},
      json.dumps(obj and obj["storedSpec"], ensure_ascii=False))

# ------------------------------------------- G. 同名重建前的回报必须拒绝
print("\n-- G. 删除并同名重建:重建前回报拒绝,确认保留 --")
t_old_v1 = read("v1")
t_old_v2 = read("v2")
s, _ = req("DELETE", f"{API}/v1/backuppolicies/{NAME}")
check("v1 删除策略成功", s == 200, f"HTTP {s}")
s, d = put("v1", {"primaryBucket": "main-reborn"})
check("v1 同名重建成功(新 incarnation)", s in (200, 201), f"HTTP {s}")
st = status()
check("重建后是新 uid 且 cfgRev 回到 1",
      st["cfgRev"] == 1 and st["uid"] != t_old_v2["uid"],
      f"curUid={str(st.get('uid'))[:12]} oldUid={str(t_old_v2['uid'])[:12]}")

s, d = report("v2", t_old_v2["ticketId"])
check("重建前 v2 票据回报被拒(409 rebuilt)",
      s == 409 and d.get("reason") == "rebuilt", f"HTTP {s} reason={d.get('reason')}")
s, d = report("v1", t_old_v1["ticketId"])
check("重建前 v1 票据回报被拒(409 rebuilt)",
      s == 409 and d.get("reason") == "rebuilt", f"HTTP {s} reason={d.get('reason')}")
st = status()
check("两版状态标记 rebuilt",
      cinfo(st, "v1")["status"] == "rebuilt" and cinfo(st, "v2")["status"] == "rebuilt",
      f"v1={cinfo(st,'v1')['status']} v2={cinfo(st,'v2')['status']}")
check("旧确认记录保留(uid 为重建前 incarnation,修订 rev5)",
      cinfo(st, "v1")["ack"] and cinfo(st, "v1")["ack"]["uid"] == t_old_v1["uid"]
      and cinfo(st, "v2")["ack"]["uid"] == t_old_v2["uid"]
      and cinfo(st, "v2")["ack"]["cfgRev"] == 5,
      json.dumps({"v1ack": cinfo(st, "v1")["ack"], "v2ack": cinfo(st, "v2")["ack"]}, ensure_ascii=False)[:300])
check("重建拒绝原因已记录",
      cinfo(st, "v1")["lastReport"]["reason"] == "rebuilt"
      and cinfo(st, "v2")["lastReport"]["reason"] == "rebuilt")

t_new_v1 = read("v1")
t_new_v2 = read("v2")
check("重建后 v2 视图没有灾备桶(新对象无 drCache)",
      "drBucket" not in t_new_v2["snapshot"], json.dumps(t_new_v2["snapshot"], ensure_ascii=False))
s, d = report("v1", t_new_v1["ticketId"])
check("新 incarnation 的 v1 回报采纳", s == 200 and d["status"]["controllers"]["v1"]["status"] == "current", f"HTTP {s}")
s, d = report("v2", t_new_v2["ticketId"])
check("新 incarnation 的 v2 回报采纳", s == 200 and d["status"]["controllers"]["v2"]["status"] == "current", f"HTTP {s}")
st = status()
check("两版确认已绑定新 uid/rev1",
      cinfo(st, "v1")["ack"]["uid"] == st["uid"] and cinfo(st, "v1")["ack"]["cfgRev"] == 1
      and cinfo(st, "v2")["ack"]["uid"] == st["uid"] and cinfo(st, "v2")["ack"]["cfgRev"] == 1)

s, d = report("v1", "rt_does_not_exist_xxxxxxxx")
check("未知票据回报返回 404", s == 404, f"HTTP {s}")

print(f"\n== 结果: {checks - len(failures)}/{checks} 通过 ==")
if failures:
    print("失败项:")
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("控制器应用回执全部通过。")
