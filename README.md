# 值班录音分卷快照演示

音频块与定位索引分别追加到两个本地文件（模拟分卷存储），Flask 提供快照网页与
REST API。快照在待补录音补齐索引后才定下共同恢复点，分卷流式复制（内存恒定、
可暂停、可注入第二卷失败），两卷都复制成功后才原子替换下载包。

**重启续补**：待补状态通过旁路日志 `pending.journal` 落盘，服务重启后仍能找回
“音频已写全、索引未补”的录音继续补写；每次开写都发独立补写凭证 token，同号
录音各用各的，索引落盘而回执丢失时按凭证重试返回原记录、只追加一次。

## 目录结构

```
app/
  storage.py        # 双分卷存储引擎：两阶段写入、补写凭证、重启恢复、共同恢复点
  snapshot.py       # 快照管理器：等待恢复点、流式复制、暂停/失败注入、原子发布
  web.py            # Flask 路由（API + 样例 WAV 生成）
  static/index.html # 快照网页控制台
tests/
  smoke_test.py     # 端到端：交错写入 / 暂停 / 第二卷失败 / 丢回执重试 / 定位校验
  recovery_test.py  # 白盒：重启续补、同号录音、半条索引、半截音频、格式兼容
  restart_test.py   # 整进程重启后续补（配合 run_restart_test.sh 启停服务）
  run_restart_test.sh # 测试用启停脚本（start/stop/restart）
  memory_test.py    # 复制内存不随卷大小增长（tracemalloc 白盒测量）
Dockerfile
docker-compose.yml
requirements.txt
run_local.sh        # 无 Docker 时的本机试跑入口
```

## 分卷格式

| 文件 | 内容 |
| --- | --- |
| `data/volumes/audio.vol` | 只追加的音频字节（每条录音一个 WAV 块，顺序排列） |
| `data/volumes/index.vol` | 只追加的固定 64 字节定位记录 |

索引记录 `struct "<4s16sQQdI16x"`：魔数 `IDX1`、rec_id(16B)、音频绝对偏移、
块长度、时间戳、音频 CRC32、16B 保留。下载包里的每条索引都用“同包
audio.vol 内的 offset/length”定位，并附 CRC32 校验；manifest.json 再给一份
JSON 版索引和两卷 SHA256。

**分卷格式不变**，重启恢复所需的额外状态放在旁路文件 `data/volumes/pending.journal`
（只追加 JSON 行，不属于分卷格式）。原有 `audio.vol`/`index.vol` 完整记录继续可读。

## 关键语义如何实现

1. **两阶段写入（音频写完可暂停，稍后补索引）**
   - `POST /api/recordings/begin`：先向 `pending.journal` 记 `begin`，再把音频追加进
     `audio.vol`（fsync），随后记 `audio_ok`；返回一个**只属于本次开写**的补写凭证
     `token`，**不写索引**。
   - `POST /api/recordings/finish`：凭 `token` 把定位记录追加进 `index.vol` 并记
     `commit`，移出 pending。同一 `token` 重试**只追加一次**；若索引已落盘而回执
     丢失，再次提交返回**原索引记录**（`duplicate: true`）。
   - 同号录音可并存：每次开写各自一个 token，后续同号新录音不影响旧凭证指向的
     原始录音。按 `rec_id` 补写仅在唯一时可用，同名多条返回 409 要求用 token。
2. **重启后继续补写**
   - 启动时重放 `pending.journal` 并校验分卷：索引尾部半条记录截掉，对应录音重新
     列入待补；有 `begin` 无 `audio_ok` 的记录按“长度 + CRC”判定音频是否已写全。
   - 音频已写全、索引已存在的记录（索引落盘但 `commit` 未落）直接认定已提交，
     重试返回原记录，不会重复追加。
   - **音频没写全**的记录排除在待补之外，并截掉其尾部残片；它既不出现在待补清单，
     也不会让快照等待。
3. **快照等待两卷齐备再定共同恢复点**
   - 创建快照时抓取当时的 pending token 集合（含重启找回的录音），`wait_pending`
     只等这批；等待期间新开写的录音不属于本快照，只进后续快照。
   - 恢复点 = index 前 N 条完整记录；audio 截断点 = 所有入包索引
     `offset+length` 的最大值（补写顺序可能与开写顺序不同），尾部未建索引的音频
     不入包。
4. **复制可暂停，新录音照常写完**
   - 后台线程按固定 64KB 缓冲分块流式复制恢复点区间（`limit` 复制前已固定），
     每块经门控锁检查暂停事件；`pause()` 与“检查+写块”互斥，pause 返回后保证
     不再落字节。暂停期间新录音照常写两卷，但因 limit 固定，只进后续快照。
5. **内存不随卷大小增长**
   - 复制、SHA256、tar 打包全部固定缓冲流式处理；`tests/memory_test.py` 实测
     卷扩大 4 倍时复制期间 Python 堆峰值增量不变（约 140KB）。
6. **两卷都成功才替换下载包**
   - 成功后先写 `staging/` 与 `snapshot.tar.gz`，再用 `os.replace` 原子切换
     `current` 符号链接。失败作业只保留 staging 供排查，发布点不动。
7. **第二卷复制失败注入**
   - `POST /api/snapshots?fail_second_volume=1`：第一卷正常复制，第二卷在完成前
     抛错，作业 failed，上一份完整快照仍可从 `/download` 下载。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据存于命名卷 `recorder-data`（容器内 `/data`），容器重建后分卷与已发布快照
保留；启动时若 `current` 链接丢失会自动指向仍存在的最新快照。

## 无 Docker 环境的本机试跑

```bash
./run_local.sh                 # 默认数据目录 ./local-data，端口 8000
```

冒烟测试需要服务以测试开关启动（仅测试用，容器默认不开）：

```bash
ENABLE_TEST_RESET=1 \
COPY_CHUNK_BYTES=512 COPY_CHUNK_DELAY_S=0.02 \
DATA_DIR=./local-data ./run_local.sh
# 另开一个终端：
python3 -I tests/smoke_test.py                 # 端到端冒烟（61 项断言）
python3 -I tests/recovery_test.py /tmp/recovery-test-data   # 重启续补白盒（29 项）
python3 -I tests/memory_test.py /tmp/memtest-data           # 复制内存恒定
```

整进程重启续补测试（需要杀进程/重启，用脚本驱动）：

```bash
DATA_DIR=/tmp/restart-data tests/run_restart_test.sh start
python3 -I tests/restart_test.py prepare
DATA_DIR=/tmp/restart-data tests/run_restart_test.sh restart   # 真正重启进程
python3 -I tests/restart_test.py verify
DATA_DIR=/tmp/restart-data tests/run_restart_test.sh stop
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `/data` | 分卷与快照根目录 |
| `ENABLE_TEST_RESET` | 未设置 | 为 `1` 时开放 `POST /api/test/reset` 清空数据 |
| `COPY_CHUNK_BYTES` | `65536` | 复制缓冲块大小（测试可调小以放大暂停窗口） |
| `COPY_CHUNK_DELAY_S` | `0` | 每复制一块后的延迟秒数（仅测试减速用） |

`/api/test/reset` 未启用开关时返回 403；生产容器不设置该变量，端点不可用。

## HTTP API 摘要

| 方法/路径 | 作用 |
| --- | --- |
| `GET /` | 快照网页（状态、两阶段写入、暂停/恢复、失败注入、下载） |
| `GET /api/state` | 分卷大小、恢复点、待补清单（含凭证）、全部作业、当前下载包 |
| `POST /api/recordings/begin` | 写样例录音音频块，返回本次补写凭证 `token`（body 可带 `rec_id`(≤16 ASCII)、`duration_ms`） |
| `POST /api/recordings/finish` | 凭 `token` 补写定位索引（body: `{"token": "..."}`；唯一时也兼容 `{"rec_id": "..."}`） |
| `POST /api/snapshots[?fail_second_volume=1]` | 创建快照作业（返回 202） |
| `POST /api/snapshots/<id>/pause` / `resume` | 暂停/恢复复制 |
| `GET /api/snapshots/<id>` | 查询作业（进度、恢复点、错误） |
| `GET /download` | 下载当前完整快照 `snapshot-<id>.tar.gz`（无快照时 404） |
| `POST /api/test/reset` | 仅测试用清空数据（需 `ENABLE_TEST_RESET=1`，否则 403） |

下载包内容：`audio.vol`、`index.vol`、`manifest.json`（含恢复点、卷 SHA256、
JSON 版索引）。
