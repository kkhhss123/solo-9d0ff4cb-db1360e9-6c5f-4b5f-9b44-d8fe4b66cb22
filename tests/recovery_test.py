#!/usr/bin/env python3 -I
"""重启续补 / 丢回执重试 / 同号录音 / 半条索引 / 半截音频 / 现有格式兼容。

这个测试直接驱动 VolumeStorage（无需启动服务），通过“丢弃旧实例、用同一
数据目录新建实例”来模拟进程重启。只依赖标准库。

用法：python3 -I tests/recovery_test.py [data_dir]
"""

from __future__ import annotations

import os
import shutil
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.storage import (  # noqa: E402
    INDEX_RECORD_SIZE,
    AmbiguousFinishError,
    VolumeStorage,
)

PASS, FAIL = 0, 0


def check(cond: bool, name: str, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def payload(tag: str, size: int = 4000) -> bytes:
    seed = zlib.crc32(tag.encode()) & 0xFF
    return bytes(((i * 7 + seed) & 0xFF) for i in range(size))


def new_storage(root: str) -> VolumeStorage:
    return VolumeStorage(os.path.join(root, "volumes"))


def simulate_crash_after_index_append(storage: VolumeStorage, token: str) -> None:
    """模拟“索引已落盘、回执/提交日志还没写”就断电。"""
    rec = storage._pending[token]
    with open(storage.index_path, "ab") as f:
        f.write(rec.pack())
        f.flush()
        os.fsync(f.fileno())
    # 故意不改内存、不写 commit 日志：旧进程直接消失
    storage._pending.pop(token, None)


def main() -> int:
    root = sys.argv[1] if len(sys.argv) > 1 else "/tmp/recovery-test-data"
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)

    # ---------- 1. 重启后继续补写 ----------
    print("-- 1. 音频已写全、索引未写 -> 重启后待补清单仍可选中并补写")
    s1 = new_storage(root)
    t_a, rec_a = s1.begin_write("R-1", payload("a"))
    t_b, rec_b = s1.begin_write("R-2", payload("b"))
    check(s1.pending_tokens() == sorted([t_a, t_b]), "重启前有两条待补")
    del s1

    s2 = new_storage(root)
    entries = {e["token"]: e for e in s2.pending_entries()}
    check(set(entries) == {t_a, t_b}, "重启后从日志找回两条待补",
          f"实际 {sorted(entries)}")
    check(all(e["recovered"] for e in entries.values()), "找回条目带 recovered 标记")
    check(entries[t_a]["rec_id"] == "R-1" and entries[t_a]["offset"] == rec_a.offset,
          "找回的偏移与编号正确")
    tok, idx, dup = s2.finish_write(token=t_a)
    check(tok == t_a and not dup and idx.offset == rec_a.offset, "重启后可补写 R-1")
    check(s2.pending_tokens() == [t_b], "补写后 R-2 仍在待补")

    # ---------- 2. 丢回执后重试，返回原记录 ----------
    print("-- 2. 索引已落盘但回执没发出 -> 重试返回原索引记录，不重复追加")
    before = s2.index_count()
    tok, idx1, dup1 = s2.finish_write(token=t_a)
    tok2, idx2, dup2 = s2.finish_write(token=t_a)
    check(tok2 == t_a and idx2 == idx1, "同一凭证返回同一条索引记录")
    check(dup2 is True and s2.index_count() == before, "重试不追加第二条索引")

    print("-- 2b. 索引已落盘、回执丢失后再重启 -> 仍返回原记录，不重复追加")
    t_lost, rec_lost = s2.begin_write("R-LOST", payload("lost"))
    simulate_crash_after_index_append(s2, t_lost)
    index_after_crash = s2.index_size()
    del s2
    s2b = new_storage(root)
    check(t_lost not in s2b.pending_tokens(), "回执丢失的录音不再列为待补")
    tok, idx_lost, dup_lost = s2b.finish_write(token=t_lost)
    check(dup_lost is True and idx_lost.offset == rec_lost.offset,
          "重启后重试返回原索引记录")
    check(s2b.index_size() == index_after_crash, "重启后重试没有追加第二条")
    s2 = s2b

    # ---------- 3. 同号新录音，旧凭证仍指向原录音 ----------
    print("-- 3. 同号的新录音开写后，旧凭证仍指向原录音")
    t_c, rec_c = s2.begin_write("R-2", payload("c"))  # 与 t_b 同号
    check(t_c != t_b, "同号录音拿到不同的补写凭证")
    check(rec_c.offset >= rec_b.offset + rec_b.length, "同号新录音追加在旧录音之后")
    check({t_b, t_c} <= set(s2.pending_tokens()), "同号的两条各自独立待补")
    try:
        s2.finish_write(rec_id="R-2")
        check(False, "仅凭 rec_id 应拒绝有歧义的补写")
    except AmbiguousFinishError:
        check(True, "仅凭 rec_id 补写同号录音被拒绝（要求用凭证）")
    tok, idx_b, _ = s2.finish_write(token=t_b)
    check(idx_b.offset == rec_b.offset and idx_b.crc32 == rec_b.crc32,
          "旧凭证补写的是旧录音的偏移/CRC")
    tok, idx_c, _ = s2.finish_write(token=t_c)
    check(idx_c.offset == rec_c.offset and idx_c.offset != idx_b.offset,
          "新凭证补写的是新录音，两条索引互不覆盖")

    # ---------- 4. 仅凭 rec_id 仍可补唯一录音（兼容旧调用） ----------
    t_e, rec_e = s2.begin_write("R-9", payload("e"))
    tok, idx_e, dup_e = s2.finish_write(rec_id="R-9")
    check(tok == t_e and idx_e.offset == rec_e.offset, "唯一同号时仍支持按 rec_id 补写")

    # ---------- 5. 索引只写半条 ----------
    print("-- 5. 索引只写了半条 -> 重启后可重试补写")
    t_f, rec_f = s2.begin_write("R-HALF", payload("f"))
    with open(s2.index_path, "ab") as f:  # 只写半条记录即“断电”
        f.write(rec_f.pack()[:20])
        f.flush()
        os.fsync(f.fileno())
    s2._pending.pop(t_f, None)
    del s2
    s3 = new_storage(root)
    check(s3.index_size() % INDEX_RECORD_SIZE == 0, "重启时截掉半条索引记录")
    check(t_f in s3.pending_tokens(), "半条索引对应的录音回到待补")
    _, idx_f, dup_f = s3.finish_write(token=t_f)
    check(not dup_f and idx_f.offset == rec_f.offset and idx_f.length == rec_f.length,
          "半条索引的录音可完整重试补写")
    check(s3.index_count() * INDEX_RECORD_SIZE == s3.index_size(),
          "重试后索引文件全是完整记录")

    # ---------- 6. 音频没写全 ----------
    print("-- 6. 音频没写全的录音 -> 不列入待补、不让快照等候")
    t_g = "tok-audio-short"
    # 直接向日志写 begin + 半截音频，模拟写音频途中断电
    s3._append_journal(
        "begin", token=t_g, rec_id="R-SHORT",
        offset=s3.audio_size(), length=5000, ts=1.0, crc32=12345,
    )
    with open(s3.audio_path, "ab") as f:
        f.write(b"\x00" * 1000)
        f.flush()
        os.fsync(f.fileno())
    short_offset = s3.audio_size() - 1000
    del s3
    s4 = new_storage(root)
    check(t_g not in s4.pending_tokens(), "音频没写全的记录不列入待补")
    check("R-SHORT" not in s4.pending_ids(), "待补清单里也没有它的编号")
    check(s4.audio_size() == short_offset, "重启时截掉尾部半截音频",
          f"实际 audio_size={s4.audio_size()} 期望 {short_offset}")
    try:
        s4.finish_write(token=t_g)
        check(False, "音频没写全的记录不应允许补写索引")
    except KeyError:
        check(True, "音频没写全的记录拒绝补写索引")

    # ---------- 7. 已有完整记录继续可读 ----------
    print("-- 7. 现有分卷格式照用，原有完整记录继续可读")
    records = s4.read_records()
    ids = [(r.rec_id, r.offset) for r in records]
    check(("R-1", rec_a.offset) in ids, "旧索引记录仍可读")
    check(("R-2", rec_b.offset) in ids and ("R-2", rec_c.offset) in ids,
          "同号的两条旧记录都可读且互不覆盖")
    raw = open(s4.index_path, "rb").read()
    check(len(raw) == s4.index_count() * INDEX_RECORD_SIZE
          and raw[:4] == b"IDX1", "索引分卷仍是 64 字节 IDX1 记录格式")

    print(f"\n== 结果：{PASS} 通过，{FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
