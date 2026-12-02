#!/usr/bin/env python3
"""重启持久性核对(本地可直接跑,无需 Docker)。

流程:
  1. 用临时目录里的 SQLite 文件启动 app/app.py(与容器内同一套 Store/卷语义);
  2. 制造 v1/v2 读取与确认、一次灾备桶变更后的迟到拒绝,并留下两张"已读取未回报"
     的待回报票据;
  3. 停止第一个进程(常规环境发 SIGTERM;若运行环境的 seccomp 禁止 kill(2),
     则保留旧进程、改用新端口启动第二个**同一 DB_PATH** 的新进程 —— 同样是
     "新进程重新打开原 SQLite 卷");
  4. 验证:历史确认/拒绝状态仍在、待回报票据仍在状态接口中,且重启后仍可凭旧票据
     回报成功;重启前的过时票据重启后依旧被拒。

用法: python3 scripts/restart_check.py
退出码 0 = 全部通过。
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app", "app.py")

failures = []
checks = 0


def check(label, cond, detail=""):
    global checks
    checks += 1
    print(f"[{'PASS' if cond else 'FAIL'}] {label}" + (f"  | {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def req(base, method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def wait_health(base, proc, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"服务进程提前退出 code={proc.returncode}")
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.3)
    raise TimeoutError("等待 /healthz 超时")


def start_server(db_path, port):
    """启动一个 app 进程;stdout/stderr 落日志文件,避免管道阻塞。"""
    env = os.environ.copy()
    env["DB_PATH"] = db_path
    env["PORT"] = str(port)
    log_path = f"{db_path}.server-{port}.log"
    logf = open(log_path, "ab")
    proc = subprocess.Popen(
        [sys.executable, APP], cwd=ROOT, env=env,
        stdout=logf, stderr=subprocess.STDOUT,
    )
    logf.close()  # 子进程已继承该 fd
    wait_health(f"http://127.0.0.1:{port}", proc)
    return proc, log_path


def stop_server(proc):
    """尽力停止;返回是否已退出。受限沙箱禁止 kill(2) 时返回 False。"""
    try:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        return True
    except PermissionError as e:
        print(f"(无法向服务进程 {proc.pid} 发信号:{e};旧进程保留)")
        return proc.poll() is not None
    except Exception as e:  # 停止失败不应掩盖核对结论
        print(f"(停止服务时出现异常:{e})")
        return proc.poll() is not None


def tail(path, n=1500):
    try:
        with open(path, "rb") as f:
            return f.read()[-n:].decode("utf-8", "replace")
    except OSError:
        return "(无日志文件)"


def main():
    workdir = tempfile.mkdtemp(prefix="bp-restart-")
    db_path = os.path.join(workdir, "backuppolicy.db")
    port1 = free_port()
    name = "sample-policy"
    base1 = f"http://127.0.0.1:{port1}"
    print(f"== 重启持久性核对 ==\nDB: {db_path}\n第一次 URL: {base1}")

    # ---------------------------------------------------- 第一次启动:制造状态
    proc1, log1 = start_server(db_path, port1)
    try:
        req(base1, "POST", "/api/storage-version", {"version": "v2"})
        req(base1, "DELETE", f"/apis/backup.example.com/v2/backuppolicies/{name}")
        s, _ = req(base1, "PUT", f"/apis/backup.example.com/v2/backuppolicies/{name}",
                   {"spec": {"primaryBucket": "main-bucket", "drBucket": "dr-bucket"}})
        check("首次启动并复位预置策略", s in (200, 201), f"HTTP {s}")

        s, t_v1 = req(base1, "POST", "/api/controllers/v1/read", {"name": name})
        check("重启前 v1 读取", s == 201 and t_v1.get("ticketId"), f"HTTP {s}")
        s, t_v2 = req(base1, "POST", "/api/controllers/v2/read", {"name": name})
        check("重启前 v2 读取", s == 201 and t_v2.get("ticketId"), f"HTTP {s}")

        s, d = req(base1, "POST", "/api/controllers/v1/report",
                   {"name": name, "ticketId": t_v1["ticketId"]})
        check("重启前 v1 回报采纳", s == 200 and d.get("accepted"), f"HTTP {s}")
        s, d = req(base1, "POST", "/api/controllers/v2/report",
                   {"name": name, "ticketId": t_v2["ticketId"]})
        check("重启前 v2 回报采纳", s == 200 and d.get("accepted"), f"HTTP {s}")

        # 灾备桶变更:v2 旧确认过时;保留一张旧票据用于重启后迟到判定。
        s, _ = req(base1, "PUT", f"/apis/backup.example.com/v2/backuppolicies/{name}",
                   {"spec": {"primaryBucket": "main-bucket", "drBucket": "dr-after-change"}})
        check("重启前改灾备桶", s == 200, f"HTTP {s}")
        s, d = req(base1, "POST", "/api/controllers/v2/report",
                   {"name": name, "ticketId": t_v2["ticketId"]})
        check("重启前 v2 迟到回报即被拒", s == 409 and d.get("reason") == "stale",
              f"HTTP {s} {d.get('reason')}")
        t_v2_late = t_v2["ticketId"]

        # 两张"已读取、尚未回报"的票据:重启后要能继续回报。
        s, pend_v1 = req(base1, "POST", "/api/controllers/v1/read", {"name": name})
        check("留下 v1 待回报票据", s == 201 and pend_v1.get("ticketId"), f"HTTP {s}")
        s, pend_v2 = req(base1, "POST", "/api/controllers/v2/read", {"name": name})
        check("留下 v2 待回报票据(rev2)",
              s == 201 and pend_v2.get("ticketId") and pend_v2.get("cfgRev") == 2,
              f"HTTP {s} rev={pend_v2.get('cfgRev')}")

        s, st1 = req(base1, "GET", f"/api/controllers/{name}/status")
        check("重启前状态:v1 current / v2 needs_apply",
              st1["controllers"]["v1"]["status"] == "current"
              and st1["controllers"]["v2"]["status"] == "needs_apply",
              f"v1={st1['controllers']['v1']['status']} v2={st1['controllers']['v2']['status']}")
    finally:
        stopped1 = stop_server(proc1)
        print("(第一次服务已停止)" if stopped1
              else "(第一次服务无法发信号停止;将在新端口启动新进程并复用同一 DB)")

    # ---------------------------------------------------- 第二次启动:同一卷
    # 正常环境复用同一端口(真实重启);受限沙箱下旧进程仍在,换新端口、同一 DB。
    port2 = port1 if stopped1 else free_port()
    base2 = f"http://127.0.0.1:{port2}"
    print(f"第二次启动(新进程,同一 DB): {base2}")
    proc2, log2 = start_server(db_path, port2)
    try:
        s, st2 = req(base2, "GET", f"/api/controllers/{name}/status")
        check("重启后状态接口可读", s == 200, f"HTTP {s}")
        check("重启后 cfgRev 保持 rev2", st2.get("cfgRev") == 2, f"cfgRev={st2.get('cfgRev')}")
        check("重启后 v1 确认仍在且为 current(DR 变更不影响 v1)",
              st2["controllers"]["v1"]["status"] == "current"
              and st2["controllers"]["v1"]["ack"]["cfgRev"] == 1,
              f"status={st2['controllers']['v1']['status']} ack="
              f"{st2['controllers']['v1']['ack'] and st2['controllers']['v1']['ack']['cfgRev']}")
        check("重启后 v2 确认保留但判定 needs_apply(rev1 < rev2)",
              st2["controllers"]["v2"]["status"] == "needs_apply"
              and st2["controllers"]["v2"]["ack"]["cfgRev"] == 1
              and st2["controllers"]["v2"]["lastReport"]["reason"] == "stale",
              f"status={st2['controllers']['v2']['status']}")
        check("重启后 v1 待回报票据仍在",
              st2["controllers"]["v1"]["pendingTicket"]["ticketId"] == pend_v1["ticketId"]
              and st2["controllers"]["v1"]["pendingTicket"]["cfgRev"] == 2)
        check("重启后 v2 待回报票据仍在",
              st2["controllers"]["v2"]["pendingTicket"]["ticketId"] == pend_v2["ticketId"])

        # 关键:重启后仍能回报"已读取的配置"。
        s, d = req(base2, "POST", "/api/controllers/v1/report",
                   {"name": name, "ticketId": pend_v1["ticketId"]})
        check("重启后凭持久化 v1 票据回报成功",
              s == 200 and d.get("accepted") is True
              and d["status"]["controllers"]["v1"]["status"] == "current",
              f"HTTP {s} {d.get('reason')} {d.get('message', '')[:80]}")
        s, d = req(base2, "POST", "/api/controllers/v2/report",
                   {"name": name, "ticketId": pend_v2["ticketId"]})
        check("重启后凭持久化 v2 票据回报成功(应用 rev2 灾备桶)",
              s == 200 and d.get("accepted") is True
              and d["status"]["controllers"]["v2"]["status"] == "current"
              and d["report"]["cfgRev"] == 2,
              f"HTTP {s} {d.get('reason')}")

        # 重启前的过时票据在重启后依然被拒,且不覆盖新确认。
        s, d = req(base2, "POST", "/api/controllers/v2/report",
                   {"name": name, "ticketId": t_v2_late})
        check("重启后旧过时票据仍被拒(stale)", s == 409 and d.get("reason") == "stale",
              f"HTTP {s} {d.get('reason')}")
        s, st3 = req(base2, "GET", f"/api/controllers/{name}/status")
        check("迟到拒绝后 v2 最新确认(rev2)保留",
              st3["controllers"]["v2"]["ack"]["cfgRev"] == 2
              and st3["controllers"]["v2"]["status"] == "current",
              f"ackRev={st3['controllers']['v2']['ack']['cfgRev']} "
              f"status={st3['controllers']['v2']['status']}")

        s, h = req(base2, "GET", "/healthz")
        check("健康检查正常", s == 200 and h.get("ok") is True)
    finally:
        stop_server(proc2)
        print("(第二次服务已尝试停止)")

    print(f"\nSQLite 卷(测试临时目录): {workdir}")
    print(f"== 结果: {checks - len(failures)}/{checks} 通过 ==")
    if failures:
        print("失败项:")
        for f in failures:
            print(" -", f)
        print("\n--- 第一次服务日志尾部 ---\n", tail(log1))
        print("\n--- 第二次服务日志尾部 ---\n", tail(log2))
        sys.exit(1)
    print("重启持久性全部通过。")


if __name__ == "__main__":
    main()
