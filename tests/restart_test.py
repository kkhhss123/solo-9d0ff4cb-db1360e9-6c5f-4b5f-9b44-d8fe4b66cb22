#!/usr/bin/env python3 -I
"""整进程重启后续补的 HTTP 级测试。

流程（由外层驱动脚本负责启停服务）：
  1. 开始写两条录音（音频落盘、索引未写），可选模拟“索引已落盘但回执丢失”
  2. 杀掉服务进程，重启（同一 DATA_DIR）
  3. 重启后 /api/state 的待补清单仍能选中这些录音
  4. 用各自的补写凭证补写；重复提交返回原记录、不重复追加
  5. 拍快照：必须等找回的录音补完索引；音频没写全的录音不列入待补也不拖快照
  6. 同号新录音开写后，旧凭证仍指向原录音

用法：python3 -I tests/restart_test.py <phase> [base_url]
      phase=prepare   写录音并返回状态（服务第 1 次启动时调用）
      phase=verify    校验重启后的续补与快照（服务第 2 次启动时调用）
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

PHASE = sys.argv[1] if len(sys.argv) > 1 else "verify"
BASE = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000"
STATE_FILE = os.environ.get("RESTART_STATE", "/tmp/restart-test-state.json")

PASS, FAIL = 0, 0


def check(cond: bool, name: str, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def call(method: str, path: str, body=None, timeout: int = 15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def wait_job(job_id: str, expect: str, timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        _, last = call("GET", f"/api/snapshots/{job_id}")
        if last.get("status") in ("done", "failed"):
            break
        time.sleep(0.1)
    check(last.get("status") == expect, f"作业终态为 {expect}",
          f"实际 {last.get('status')} {last.get('error','')}")
    return last


def prepare() -> int:
    st, _ = call("POST", "/api/test/reset")
    assert st == 200, f"reset 失败 HTTP {st}"
    out = {}
    # A：音频写全、索引待补；重启后应被找回
    st, a = call("POST", "/api/recordings/begin", {"rec_id": "RST-A"})
    check(st == 200 and a.get("token"), "prepare: A 开写并拿到凭证")
    out["a_token"] = a["token"]
    out["a_record"] = a["record"]
    # B：同号第二条，验证重启后旧凭证仍指向原录音
    st, b = call("POST", "/api/recordings/begin", {"rec_id": "RST-A"})
    check(st == 200 and b["token"] != a["token"], "prepare: 同号 B 拿到不同凭证")
    out["b_token"] = b["token"]
    out["b_record"] = b["record"]
    # C：音频没写全的残片（直接造在数据目录里，见驱动脚本），这里只占位
    st, state = call("GET", "/api/state")
    out["index_count_before"] = state["volumes"]["index_count"]
    out["pending_before"] = sorted(e["token"] for e in state["pending_entries"])
    check(set(out["pending_before"]) == {a["token"], b["token"]},
          "prepare: 两条都在待补清单")
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f)
    print(json.dumps(out, ensure_ascii=False))
    print(f"\n== prepare：{PASS} 通过，{FAIL} 失败 ==")
    return 1 if FAIL else 0


def verify() -> int:
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        prep = json.load(f)
    a_token, b_token = prep["a_token"], prep["b_token"]
    a_rec, b_rec = prep["a_record"], prep["b_record"]

    st, state = call("GET", "/api/state")
    check(st == 200, "重启后服务健康")
    entries = {e["token"]: e for e in state["pending_entries"]}
    check(set(entries) == {a_token, b_token}, "重启后待补清单找回两条录音",
          f"实际 {sorted(entries)}")
    check(entries.get(a_token, {}).get("offset") == a_rec["offset"],
          "找回的 A 偏移与重启前一致")
    check(entries.get(b_token, {}).get("offset") == b_rec["offset"],
          "找回的同号 B 偏移与重启前一致")
    check(state["volumes"]["index_count"] == prep["index_count_before"],
          "重启未改动已落盘索引")
    # 音频没写全的残片既不在待补，也不该让快照等待
    check("RST-SHORT" not in state["pending"],
          "音频没写全的录音不在待补清单")

    # 只凭 rec_id 补同号录音应被拒绝，必须用凭证
    st, _ = call("POST", "/api/recordings/finish", {"rec_id": "RST-A"})
    check(st == 409, "同号录音仅凭 rec_id 补写返回 409", f"实际 {st}")

    # 重启后先拍快照：必须等找回的录音补完索引 -> 处于 waiting
    st, snap = call("POST", "/api/snapshots")
    check(st == 202, "重启后创建快照成功受理")
    saw_wait = False
    for _ in range(100):
        _, job = call("GET", f"/api/snapshots/{snap['id']}")
        if job.get("status") == "waiting" and set(job.get("waited_for", [])) >= {"RST-A"}:
            saw_wait = True
            break
        if job.get("status") in ("copying", "paused", "packaging", "done", "failed"):
            break
        time.sleep(0.02)
    check(saw_wait, "快照等候重启找回的录音补齐索引")

    # 用 A 的凭证补写；重复提交返回原记录、不追加
    st, fa = call("POST", "/api/recordings/finish", {"token": a_token})
    check(st == 200 and fa["record"]["offset"] == a_rec["offset"],
          "重启后用凭证补写 A 成功")
    st, fa2 = call("POST", "/api/recordings/finish", {"token": a_token})
    check(fa2.get("duplicate") is True and fa2["record"] == fa["record"]
          and fa2["index_count"] == fa["index_count"],
          "丢回执后重试 A 返回原索引记录且不重复追加")
    # 旧凭证 b_token 仍指向 B（同号），补写它
    st, fb = call("POST", "/api/recordings/finish", {"token": b_token})
    check(st == 200 and fb["record"]["offset"] == b_rec["offset"],
          "旧凭证 b 仍指向原录音 B")

    job = wait_job(snap["id"], "done")
    rp = job["recovery_point"]
    check(rp["index_records"] == prep["index_count_before"] + 2,
          "快照恢复点含 A/B 两条补写后的索引")
    check(rp["pending_tokens"] == [], "补写后无剩余待补")

    # 下载包校验：A/B 两条索引都能定位，同号不串
    with urllib.request.urlopen(BASE + "/download", timeout=15) as r:
        blob = r.read()
    import io
    import tarfile
    import zlib

    tf = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz")
    audio = tf.extractfile("audio.vol").read()
    manifest = json.loads(tf.extractfile("manifest.json").read())
    by_tok = {r.get("token"): r for r in manifest["records"] if r.get("token")}
    ok = True
    for tok, rec in ((a_token, a_rec), (b_token, b_rec)):
        m = by_tok.get(tok)
        if not m or m["offset"] != rec["offset"]:
            ok = False
            continue
        chunk = audio[m["offset"]:m["offset"] + m["length"]]
        if (zlib.crc32(chunk) & 0xFFFFFFFF) != m["crc32"]:
            ok = False
    check(ok, "下载包里 A/B 各自的凭证定位到各自音频且 CRC 一致")
    check(by_tok[a_token]["offset"] != by_tok[b_token]["offset"],
          "同号 A/B 在包内是两条不同记录")

    print(f"\n== verify：{PASS} 通过，{FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(prepare() if PHASE == "prepare" else verify())
