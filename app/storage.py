"""值班录音双文件分卷存储引擎。

音频块与定位索引分别追加到两个本地文件，模拟分卷存储：
  data/audio.vol   追加音频字节
  data/index.vol   追加固定长度的定位记录

一条索引记录（struct 格式，共 64 字节）：
  magic   4s   魔数 b'IDX1'
  rec_id  16s  记录 ID（ASCII，不足补 NUL）
  offset  Q    音频块在 audio.vol 中的绝对字节偏移
  length  Q    音频块长度（字节）
  ts      d    写入完成时间戳
  crc32   I    音频块 CRC32 校验值
  保留    16x  对齐填充

分卷格式保持不变。为了让“音频已写、索引待补”的状态在进程重启后仍然存在，
另外维护一个只追加的旁路日志（不属于分卷格式）：
  data/pending.journal   每行一个 JSON 事件

  {"op":"begin","token":..., "rec_id":..., "offset":..., "length":..., "ts":..., "crc32":...}
  {"op":"audio_ok","token":...}
  {"op":"commit","token":...}
  {"op":"abort","token":..., "reason":...}

每次 begin 都生成一个独立的补写凭证 token（与 rec_id 无关），finish 以 token
定位到那一次具体的录音；同一 token 重复提交只追加一次索引并返回原索引记录。
"""

from __future__ import annotations

import json
import os
import struct
import threading
import time
import uuid
import zlib
from dataclasses import dataclass
from typing import Optional

INDEX_MAGIC = b"IDX1"
INDEX_RECORD_SIZE = 64
_INDEX_STRUCT = struct.Struct("<4s16sQQdI16x")
assert _INDEX_STRUCT.size == INDEX_RECORD_SIZE

JOURNAL_NAME = "pending.journal"
_RECOVERY_CHUNK = 256 * 1024


class AmbiguousFinishError(Exception):
    """只给了 rec_id，但存在多条同名待补录音，无法确定补写哪一条。"""


@dataclass
class IndexRecord:
    rec_id: str
    offset: int
    length: int
    ts: float
    crc32: int

    def pack(self) -> bytes:
        rid = self.rec_id.encode("ascii")[:16].ljust(16, b"\x00")
        return _INDEX_STRUCT.pack(
            INDEX_MAGIC, rid, self.offset, self.length, self.ts, self.crc32
        )

    @classmethod
    def unpack(cls, buf: bytes) -> "IndexRecord":
        magic, rid, offset, length, ts, crc = _INDEX_STRUCT.unpack(buf)
        if magic != INDEX_MAGIC:
            raise ValueError(f"坏的索引记录魔数: {magic!r}")
        return cls(
            rec_id=rid.rstrip(b"\x00").decode("ascii"),
            offset=offset,
            length=length,
            ts=ts,
            crc32=crc,
        )

    def to_dict(self) -> dict:
        return {
            "rec_id": self.rec_id,
            "offset": self.offset,
            "length": self.length,
            "ts": self.ts,
            "crc32": self.crc32,
        }


@dataclass
class _TokenState:
    token: str
    record: IndexRecord
    audio_ok: bool = False
    committed: bool = False
    aborted: bool = False


class VolumeStorage:
    """管理 audio.vol / index.vol 两个分卷文件。

    写录音分两步，中间可暂停：
      1. begin_write() 追加音频块，返回一个只属于本次开写的补写凭证 token
      2. finish_write() 凭 token 把定位记录追加到 index.vol

    音频已写完、索引尚未写入的记录（pending）会随补写日志落盘；
    重启后从日志和分卷中恢复，快照必须等这些记录补齐索引后才能定下恢复点。
    音频没写全的记录在恢复时被排除（尾部残片会被截掉），既不算待补，
    也不会让快照等待。
    """

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.audio_path = os.path.join(data_dir, "audio.vol")
        self.index_path = os.path.join(data_dir, "index.vol")
        self.journal_path = os.path.join(data_dir, JOURNAL_NAME)
        # 确保两个分卷文件都存在
        open(self.audio_path, "ab").close()
        open(self.index_path, "ab").close()
        self._lock = threading.RLock()
        # token -> 已写音频、等待索引的记录
        self._pending: dict[str, IndexRecord] = {}
        # token -> 索引已落盘的记录（重复提交时返回原记录）
        self._committed: dict[str, IndexRecord] = {}
        # 已确认音频没写全、被排除的 token
        self._aborted: set[str] = set()
        # 本次进程启动时从日志里找回的 pending token
        self._recovered: set[str] = set()
        self._recover()

    # ---------- 基础查询 ----------

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def audio_size(self) -> int:
        return os.path.getsize(self.audio_path)

    def index_size(self) -> int:
        return os.path.getsize(self.index_path)

    def index_count(self) -> int:
        size = self.index_size()
        if size % INDEX_RECORD_SIZE != 0:
            raise ValueError("index.vol 长度不是记录大小的整数倍，文件可能损坏")
        return size // INDEX_RECORD_SIZE

    def read_records(self) -> list[IndexRecord]:
        with self._lock:
            with open(self.index_path, "rb") as f:
                blob = f.read()
            records = []
            for i in range(0, len(blob), INDEX_RECORD_SIZE):
                records.append(IndexRecord.unpack(blob[i : i + INDEX_RECORD_SIZE]))
            return records

    def read_audio(self, offset: int, length: int) -> bytes:
        with self._lock:
            with open(self.audio_path, "rb") as f:
                f.seek(offset)
                return f.read(length)

    def pending_ids(self) -> list[str]:
        """待补索引的录音编号（兼容旧接口；同一编号可能对应多条）。"""
        with self._lock:
            return sorted(rec.rec_id for rec in self._pending.values())

    def pending_tokens(self) -> list[str]:
        with self._lock:
            return sorted(self._pending.keys())

    def committed_tokens(self) -> dict[tuple, str]:
        """已落盘索引的 (rec_id, offset) -> 补写凭证，供快照清单标注来源。"""
        with self._lock:
            return {
                (rec.rec_id, rec.offset): token
                for token, rec in self._committed.items()
            }

    def pending_entries(self) -> list[dict]:
        """待补录音明细，每条都带独立补写凭证 token。"""
        with self._lock:
            items = []
            for token, rec in self._pending.items():
                d = rec.to_dict()
                d["token"] = token
                d["recovered"] = token in self._recovered
                items.append(d)
            items.sort(key=lambda d: (d["offset"], d["token"]))
            return items

    # ---------- 两阶段写入（音频 -> 暂停 -> 索引） ----------

    def begin_write(self, rec_id: str, payload: bytes) -> tuple[str, IndexRecord]:
        """第一阶段：追加音频块，返回本次开写专属的补写凭证 token。

        允许 rec_id 重复：每次开写都是独立的一次录音，token 各自不同，
        旧 token 永远指向它当时写下的那段音频。
        """
        if not rec_id or len(rec_id) > 16:
            raise ValueError("rec_id 不能为空且长度不能超过 16 字节")
        try:
            rec_id.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("rec_id 只能包含 ASCII 字符") from exc
        with self._lock:
            offset = self.audio_size()
            token = uuid.uuid4().hex
            rec = IndexRecord(
                rec_id=rec_id,
                offset=offset,
                length=len(payload),
                ts=time.time(),
                crc32=zlib.crc32(payload) & 0xFFFFFFFF,
            )
            # 先记意图，再写音频：若在写音频途中崩溃，恢复时能发现未完成的记录
            self._append_journal(
                "begin",
                token=token,
                rec_id=rec.rec_id,
                offset=rec.offset,
                length=rec.length,
                ts=rec.ts,
                crc32=rec.crc32,
            )
            try:
                with open(self.audio_path, "ab") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                with self._lock:
                    self._aborted.add(token)
                self._append_journal("abort", token=token, reason="audio_write_failed")
                raise
            # 音频 fsync 之后才记 audio_ok；崩溃在这里之前也能靠长度+CRC 恢复
            self._append_journal("audio_ok", token=token)
            self._pending[token] = rec
            return token, rec

    def finish_write(
        self, token: Optional[str] = None, rec_id: Optional[str] = None
    ) -> tuple[str, IndexRecord, bool]:
        """第二阶段：凭 token 把定位记录追加到 index.vol。

        幂等：同一 token 的重试只会追加一次；若索引已落盘而回执丢失，
        再次提交返回最初那条索引记录（duplicate=True）。

        为兼容旧调用方，也接受 rec_id；仅当该编号只有一条待补录音时可用，
        同名多条会抛 AmbiguousFinishError，必须改用 token。
        """
        with self._lock:
            if token:
                if token in self._committed:
                    return token, self._committed[token], True
                rec = self._pending.get(token)
                if rec is None:
                    if token in self._aborted:
                        raise KeyError(f"录音 {token} 的音频未写全，不能补写索引")
                    raise KeyError(f"未知的补写凭证: {token}")
            elif rec_id:
                matches = [
                    (t, r) for t, r in self._pending.items() if r.rec_id == rec_id
                ]
                if len(matches) == 1:
                    token, rec = matches[0]
                elif len(matches) > 1:
                    raise AmbiguousFinishError(
                        f"录音 {rec_id} 有多条待补记录，请改用补写凭证 token"
                    )
                else:
                    committed = [
                        (t, r)
                        for t, r in self._committed.items()
                        if r.rec_id == rec_id
                    ]
                    if len(committed) == 1:
                        t, r = committed[0]
                        return t, r, True
                    raise KeyError(f"没有待补索引的录音 {rec_id}")
            else:
                raise ValueError("缺少补写凭证 token 或 rec_id")

            if self.index_size() % INDEX_RECORD_SIZE != 0:
                raise RuntimeError("index.vol 尾部有半条记录，需重启恢复后再补写")
            with open(self.index_path, "ab") as f:
                f.write(rec.pack())
                f.flush()
                os.fsync(f.fileno())
            try:
                self._append_journal("commit", token=token)
            except Exception:
                # 索引已持久化；即使日志追加失败，也应记住回执，避免重复追加
                self._pending.pop(token, None)
                self._recovered.discard(token)
                self._committed[token] = rec
                raise
            self._pending.pop(token, None)
            self._recovered.discard(token)
            self._committed[token] = rec
            return token, rec, False

    def wait_pending(self, token_ids: set[str], timeout: float = 30.0) -> list[str]:
        """等待指定的（快照开始时已开写的）录音全部补齐索引。

        期间新产生的 pending 不影响本次等待，其内容只进后续快照。
        返回超时后仍未完成的 token 列表（正常情况下为空）。
        """
        deadline = time.time() + timeout
        while True:
            with self._lock:
                stuck = [tid for tid in token_ids if tid in self._pending]
            if not stuck or time.time() >= deadline:
                return stuck
            time.sleep(0.05)

    # ---------- 共同恢复点 ----------

    def recovery_point(self) -> dict:
        """计算当前共同恢复点。

        以 index.vol 中完整索引记录为准；audio.vol 的截断位置取入包索引
        `offset+length` 的最大值（补写顺序可能与开写顺序不同，不能只看最后
        一条记录）。audio 尾部若还有未建索引的音频（暂不补写、或等待期间
        新开写而本快照不等它），这部分尾部不入包，但更早的已索引区间仍可
        发布，因此按“头部完整区”截取，而不是把整份快照让给尾部待补录音。
        """
        with self._lock:
            records = self.read_records()
            index_cut = len(records) * INDEX_RECORD_SIZE
            audio_cut = max((r.offset + r.length for r in records), default=0)
            return {
                "index_records": len(records),
                "index_cut_bytes": index_cut,
                "audio_cut_bytes": audio_cut,
                "audio_total_bytes": self.audio_size(),
                "index_total_bytes": self.index_size(),
                "pending": [r.rec_id for r in self._pending.values()],
                "pending_tokens": sorted(self._pending.keys()),
            }

    # ---------- 补写日志 / 重启恢复 ----------

    def _append_journal(self, op: str, **fields) -> None:
        entry = {"op": op, **fields}
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(self.journal_path, "ab") as f:
            f.write(line.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())

    def _read_journal(self) -> dict[str, _TokenState]:
        """读取补写日志；截掉崩溃留下的半行，避免半条日志影响恢复。"""
        if not os.path.exists(self.journal_path):
            return {}
        with open(self.journal_path, "rb") as f:
            blob = f.read()
        entries: list[dict] = []
        valid_end = 0
        for raw in blob.splitlines(keepends=True):
            if not raw.endswith(b"\n"):
                break  # 半行（崩溃时未写完整）
            try:
                entry = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                break
            entries.append(entry)
            valid_end += len(raw)
        if valid_end != len(blob):
            with open(self.journal_path, "r+b") as f:
                f.truncate(valid_end)

        states: dict[str, _TokenState] = {}
        for entry in entries:
            token = entry.get("token")
            if not isinstance(token, str) or not token:
                continue
            op = entry.get("op")
            if op == "begin":
                try:
                    rec = IndexRecord(
                        rec_id=str(entry["rec_id"]),
                        offset=int(entry["offset"]),
                        length=int(entry["length"]),
                        ts=float(entry["ts"]),
                        crc32=int(entry["crc32"]) & 0xFFFFFFFF,
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                states[token] = _TokenState(token=token, record=rec)
            elif op == "audio_ok":
                if token in states:
                    states[token].audio_ok = True
            elif op == "commit":
                if token in states:
                    states[token].committed = True
            elif op == "abort":
                if token in states:
                    states[token].aborted = True
        return states

    def _scan_index(self, audio_size: int) -> list[IndexRecord]:
        """从头读取完整索引记录，截掉尾部半条/损坏记录。

        只做廉价字段校验（魔数、编号非空、长度非零、音频区间存在），
        不在启动时对整卷做 CRC 校验。已有完整记录原样可读。
        """
        records: list[IndexRecord] = []
        valid_end = 0
        with open(self.index_path, "rb") as f:
            while True:
                blob = f.read(INDEX_RECORD_SIZE)
                if len(blob) < INDEX_RECORD_SIZE:
                    break
                try:
                    rec = IndexRecord.unpack(blob)
                except (ValueError, UnicodeDecodeError):
                    break
                if not rec.rec_id or rec.length <= 0:
                    break
                if rec.offset + rec.length > audio_size:
                    break
                records.append(rec)
                valid_end += INDEX_RECORD_SIZE
        if valid_end != self.index_size():
            with open(self.index_path, "r+b") as f:
                f.truncate(valid_end)
        return records

    def _region_matches(self, rec: IndexRecord) -> bool:
        """流式校验音频区间是否完整且 CRC 一致（用于恢复未记 audio_ok 的记录）。"""
        remaining = rec.length
        crc = 0
        try:
            with open(self.audio_path, "rb") as f:
                f.seek(rec.offset)
                while remaining > 0:
                    chunk = f.read(min(_RECOVERY_CHUNK, remaining))
                    if not chunk:
                        return False
                    crc = zlib.crc32(chunk, crc)
                    remaining -= len(chunk)
        except OSError:
            return False
        return (crc & 0xFFFFFFFF) == rec.crc32

    @staticmethod
    def _record_key(rec: IndexRecord) -> tuple:
        return (rec.rec_id, rec.offset, rec.length, rec.crc32)

    def _recover(self) -> None:
        """进程启动时从日志 + 分卷恢复待补状态。

        规则：
        - 索引尾部半条记录截掉；对应录音仍是 pending，可重试补写。
        - 日志有 begin 无 audio_ok：音频长度+CRC 完整则算待补，否则排除，
          尾部半截音频截掉，不列入 pending、也不让快照等待。
        - 音频完整、索引也已存在（索引落盘但回执/日志未落）时，直接认定
          已提交，重复提交返回原索引记录，绝不会再追加一条。
        """
        with self._lock:
            audio_size = self.audio_size()
            index_records = self._scan_index(audio_size)
            index_keys = {self._record_key(r) for r in index_records}
            states = self._read_journal()
            audio_size = self.audio_size()

            # 1. 校验没有 audio_ok 的记录：音频是否其实已经写全
            for state in states.values():
                if state.committed or state.aborted or state.audio_ok:
                    continue
                rec = state.record
                if (
                    rec.offset + rec.length <= audio_size
                    and self._region_matches(rec)
                ):
                    state.audio_ok = True
                    self._append_journal("audio_ok", token=state.token)
                else:
                    state.aborted = True
                    self._aborted.add(state.token)
                    self._append_journal(
                        "abort", token=state.token, reason="audio_incomplete"
                    )

            # 2. 截掉尾部没写全音频留下的残片；只有确认它确实是最后一段、
            #    且没有别的记录占用这段区间时才截，避免误伤后写的数据
            truncate_to: Optional[int] = None
            for state in states.values():
                if not state.aborted:
                    continue
                rec = state.record
                if rec.offset + rec.length <= audio_size or rec.offset > audio_size:
                    continue
                blocked = any(
                    other is not state
                    and not other.aborted
                    and other.record.offset >= rec.offset
                    for other in states.values()
                )
                blocked = blocked or any(
                    r.offset >= rec.offset for r in index_records
                )
                if not blocked:
                    truncate_to = (
                        rec.offset
                        if truncate_to is None
                        else min(truncate_to, rec.offset)
                    )
            if truncate_to is not None and truncate_to < audio_size:
                with open(self.audio_path, "r+b") as f:
                    f.truncate(truncate_to)

            # 3. 认领能恢复的 token
            for state in states.values():
                if state.aborted:
                    continue
                rec = state.record
                if state.committed:
                    if self._record_key(rec) in index_keys:
                        self._committed[state.token] = rec
                    else:
                        # 日志说已提交，但索引里没有这条（例如索引尾部半条被截）：
                        # 回到待补，允许重试补写
                        self._pending[state.token] = rec
                elif state.audio_ok:
                    if self._record_key(rec) in index_keys:
                        # 索引已落盘、日志 commit 没来得及写：视为已提交
                        state.committed = True
                        self._committed[state.token] = rec
                        self._append_journal(
                            "commit", token=state.token, recovered=True
                        )
                    else:
                        self._pending[state.token] = rec
            self._recovered = set(self._pending.keys())
