# DiskGuard 使用手册

> README 只给最短闭环，这里是全量命令、参数与输出解读。
> 数据抢救的完整设计与验收见 [PRD-data-rescue.md](PRD-data-rescue.md)。

## 目录

- [0. 通用约定](#0-通用约定)
- [1. 体检与趋势](#1-体检与趋势)
- [2. 扫描与聚类](#2-扫描与聚类)
- [3. 写盘与格式化](#3-写盘与格式化)
- [4. 只读检查、迁移与校验](#4-只读检查迁移与校验)
- [5. 数据抢救（位镜像 → 提取 → 报告）](#5-数据抢救位镜像--提取--报告)
- [6. 审计](#6-审计)
- [7. Web UI](#7-web-ui)
- [8. 输出怎么读](#8-输出怎么读)

---

## 0. 通用约定

- 命令统一入口：`sudo python3 diskguard.py <子命令>`，全量参数看 `--help`。
- 下文的 `/dev/sdX` 是占位符。**每次写盘前先确认设备**：`lsblk -dno NAME,SIZE,MODEL,SERIAL`，再用 `lsblk /dev/sdX` 核对分区与挂载点。
- 所有改盘动作默认 **DRY-RUN**（只打印将要执行的命令），加 `--apply` 才执行；`fix` / `mkfs` 这类需要同时加 `--yes`，`isolate-apply`、`fsck-fix` 还要手输 `DESTROY`。
- **持久记录认 UUID，不认 `/dev/sdX`**：`/dev/sdX` 由内核按探测顺序分配，换一个 SATA/USB 口就可能变成 `sdc`，甚至和另一块盘互换。体检、扫描检查点、坏块表、分区方案、镜像、修复标记全部绑定 `serial:` / `wwn:` / `by-id:` 标识，`sdX` 只在当次执行时用来打开设备。查看与补齐：

```bash
sudo python3 diskguard.py identity             # 每块盘的稳定标识、当前节点、型号、容量
sudo python3 diskguard.py identity --dev /dev/sdb
sudo python3 diskguard.py identity --migrate   # 给旧记录补 uuid（只补能确认同一块盘的）
```

  标识优先级：序列号（SATA/NVMe/多数 USB 桥接都透传）→ WWN/EUI → udev by-id 名 → 无固件标识时退回 `weak:sdX`（会标 `stable=False`，换插槽后无法关联）。文件命名仍沿用 `tag`（序列号优先），历史 `badblocks_<tag>.txt` 不会失联。

---

## 1. 体检与趋势

```bash
# 首次体检，保存 JSON
sudo python3 diskguard.py assess /dev/sdX --out assessments/a1.json --data-value unique

# 两周后复检，与上次对比得出趋势（stable / worsening）
sudo python3 diskguard.py assess /dev/sdX --out assessments/a2.json --baseline assessments/a1.json

# USB 硬盘盒读不到 SMART 时指定 -d 参数
sudo python3 diskguard.py assess /dev/sdX --device-type sat

# 盘内自检（long 可能数小时，--wait 才会阻塞等待）
sudo python3 diskguard.py selftest /dev/sdX --type short --wait
sudo python3 diskguard.py selftest /dev/sdX --status
```

`--symptom` 可补充现场症状：`clicking` `no_spin` `crc` `slow_read` `fs_error` `hot` `slow_general` `not_detected`，会参与定级。

`--data-value` 影响定级：`unique`（唯一副本、不可再生）会比 `rebuildable`（可重建、可重新下载）更早给出退役建议。

---

## 2. 扫描与聚类

```bash
# 全盘只读扫描（默认 8 GiB/段、块大小 512B、每次读 16 块，检查点自动落盘）
sudo python3 diskguard.py scan /dev/sdX
sudo python3 diskguard.py scan-status /dev/sdX          # 看进度、已完成段、坏块数
sudo python3 diskguard.py scan-reset --dev /dev/sdX     # 清检查点重来（需 --yes）

# 快速定位：只扫 SMART 错误 LBA 前后各 16 MiB，再按每 1 GiB 抽 8 MiB 做全盘抽样
sudo python3 diskguard.py quick-scan /dev/sdX
sudo python3 diskguard.py quick-scan /dev/sdX --no-sample        # 只扫重点区，最快
sudo python3 diskguard.py quick-scan /dev/sdX --lba 12345678 87654321 --radius-mib 512

# 只有坏块文件时也能离线算边界，不碰设备
python3 diskguard.py cluster plans/badblocks_<tag>.txt --total-sectors 1953525168 --margin-mib 8
```

**隔离边界算法**：单链接聚类 + 贪心收束。相邻坏点间隔 ≤ 8 MiB 视为同一簇，簇两端各留 `--margin-mib`（默认 8 MiB）安全边距，按 1 MiB 对齐，可用分区数硬上限 2。结果保证坏块 100% 落在屏蔽区内；任一段屏蔽区没盖住已知坏块，方案直接拒绝生成。

**参数取舍**：

| 参数 | 默认 | 调法 |
|---|---|---|
| `--blocks` | 16 | 坏盘单次读超时报错范围已经很小；更保守用 8，确认健康的盘可提到 128 提速 |
| `--block` | 512 | 坏块记录精度。加 `--block 4096` 把读次数降到 1/8，精度变 4 KiB，速度换精度 |
| 分段大小 | 8 GiB | 段越大检查点越粗，中断损失越大；盘况极差可调小 |

扫描速度取决于盘本身：坏道上 `badblocks -sv` 读一块要重试数秒，1 TB 全盘可能超过 3 小时。急用走 `quick-scan`，但它只采样，不能替代全盘结论。

---

## 3. 写盘与格式化

```bash
# 一键隔离（DRY-RUN → --apply）
sudo python3 diskguard.py fix /dev/sdX --strategy isolate --fs btrfs --apply --yes

# 手工指定屏蔽区（START:END 为 LBA），可多个
sudo python3 diskguard.py fix /dev/sdX --isolate-range 100000:200000 8000000:8100000 --apply --yes

# 只格式化某个分区，不动分区表
sudo python3 diskguard.py mkfs /dev/sdX1 --label cold01

# ext4 还能导入坏块表：--bad-file 必须是 4096 块号（= 512B LBA ÷ 8），不是 LBA 原值
sudo python3 diskguard.py mkfs /dev/sdX1 --bad-file badblocks_4k.txt --block 4096

# 写 GPT 后让内核重读分区表
sudo python3 diskguard.py reread /dev/sdX
```

`fix` 的 DRY-RUN 会打印每段屏蔽区的起止 LBA、要建立的分区与卷标、以及将要执行的 `sgdisk` / `mkfs` 命令原文；确认无误再加 `--apply`。

NTFS 使用 `mkfs.ntfs -f -F` 快格，870 GiB 分区实测秒级完成（两分区修复全流程 25 秒），不会全卷写零。

---

## 4. 只读检查、迁移与校验

```bash
# 只读挂载分区，列出可迁移文件清单（绝不写入源盘）
sudo python3 diskguard.py inspect /dev/sdX1 --out inspect.json --head 40

# 该盘评估结论为 migrate / stop_power 时 inspect 会拒绝（先做镜像，别直接挂坏盘）
sudo python3 diskguard.py inspect /dev/sdX1 --allow-direct   # 需再手输 DESTROY

# 按规则迁移（默认 DRY-RUN，加 --apply 才复制），生成 SHA-256 清单
sudo python3 diskguard.py migrate --manifest inspect.json --dest ~/sdb-rescue --apply

# 校验迁移完整性
sudo python3 diskguard.py verify ~/sdb-rescue ~/sdb-rescue.sha256
```

`inspect` 只读挂载也要遍历元数据，遇到坏区会反复读同一批扇区。评估结论是 `migrate` / `stop_power` 的盘，正确做法是先走第 5 节的数据抢救，而不是直接挂。

---

## 5. 数据抢救（位镜像 → 提取 → 报告）

坏盘上直接 `mount` 只读同样会反复读坏区。所以原盘只被顺序读一次，之后所有操作都在镜像上做：

```bash
# 1) 位镜像：两轮 ddrescue（先跳坏区抢数据，再有限重试），DRY-RUN → --apply
sudo python3 diskguard.py rescue image /dev/sdX --to /mnt/big/rescues --apply --yes

# 2) 看进度与覆盖率（可随时 Ctrl-C，再执行同一命令即从断点续传）
sudo python3 diskguard.py rescue list --dir /mnt/big/rescues

# 3) 镜像内分区只读挂载（losetup -r，不依赖内核 -P 分区扫描）
sudo python3 diskguard.py rescue mount /mnt/big/rescues/<tag>/image.img --part 1

# 4) 清单 → 提取（目标必须是另一块盘，默认 DRY-RUN）
sudo python3 diskguard.py rescue inspect /mnt/big/rescues/<tag>/image.img
sudo python3 diskguard.py rescue extract /mnt/big/rescues/<tag>/image.img \
  --manifest /mnt/big/rescues/<tag>/manifest.json --to /mnt/big/out --apply

# 5) 报告：覆盖率 + 未救回区间 + 校验结果 + 建议
sudo python3 diskguard.py rescue report /mnt/big/rescues/<tag>/image.img

# 收尾
sudo python3 diskguard.py rescue umount /mnt/big/rescues/<tag>/image.img
```

四条硬约束：

- **镜像前置**：评估结论为 `migrate` / `stop_power` 的盘，`inspect` 直接拒绝。确需直接读原盘，加 `--allow-direct` 并手输 `DESTROY`，审计记 `WARN DIRECT`。
- **目标隔离**：镜像需 `容量 × 1.05`，提取需 `清单总大小 × 1.15`，两阶段分别校验；写到源盘上直接拒绝。
- **只读三重**：`losetup -r` + `mount -o ro,nosuid,nodev,noexec` + `blockdev --setro`；镜像文件 `0444`、所在目录 `0700`。
- **覆盖率可见**：未救回的字节被填零，文件系统读取照样「成功」。报告同时给出覆盖率与未救回区间（512B LBA）。

**报告怎么读**：结论按覆盖率分四档——`≥99.9%` 镜像完整、可提取后退役原盘；`≥99%` 数据可用性高，但要抽样打开文件确认；`≥95%` 多数可读，重点查目录树完整性；`<95%` 停止自行操作，送专业机构。`SHA-256 mismatch=0` 只说明「镜像 → 目标」搬运无损，**不说明源数据正确**。

失败分支都带错误码：

| 错误码 | 含义 |
|---|---|
| `E-RS-001` | 目标空间不足 |
| `E-RS-002` | 目标是源盘 / 源不存在 |
| `E-RS-003` | 目标是系统盘 |
| `E-RS-004` | 目录下没有镜像 |
| `E-RS-005` | 镜像内没有可识别文件系统 |
| `E-RS-006` | LUKS / LVM，需先解锁或激活 |
| `E-RS-007` | 镜像前置条件未满足 |
| `E-RS-009` | map 与坏块表不一致 |
| `E-RS-010` | 同一镜像已有任务在跑（并发锁） |
| `E-RS-011` | 超级块损坏（会给 `e2fsck -b 8193` 备选超级块建议） |
| `E-RS-012` | 分区号不存在 |
| `E-RS-013` | 提取源不是只读挂载 |
| `E-RS-014` | 镜像归属的另一块盘（uuid 不一致，拒绝续传以免混入两块盘的数据） |

---

## 6. 审计

```bash
python3 diskguard.py audit        # 最近操作记录
```

每条记录落到 `~/.diskguard/audit.log`，格式 `时间戳<TAB>事件`，事件前缀如 `DRY-RUN` / `EXEC` / `CANCELLED` / `ASSESS DELETE`，可以 diff 出「谁在什么时候对哪块盘做了什么」。

---

## 7. Web UI

```bash
sudo python3 diskguard_ui.py                    # http://127.0.0.1:8765
sudo python3 diskguard_ui.py --port 9000
sudo python3 diskguard_ui.py --stop             # 停止实例（root 实例需 sudo）
sudo python3 diskguard_ui.py --kill-pid 12345   # 清理卡住的子进程（如大分区格式化）
```

只监听 `127.0.0.1`，不对外暴露。六个页面（支持 `#rescue` 这类直链）：

- **概览** —— 本机状态（CPU 使用率/温度、当前磁盘使用率/温度，3 秒刷新）+ 本机磁盘表（含每盘使用率与温度），门禁状态与下一步建议
- **磁盘评估** —— 生成/查看体检记录，含 SMART 告警分级、五层证据、趋势对比；记录可删除，可展开看详情
- **扫描隔离** —— 全盘坏块条带地图（悬停看 LBA 区间）、隔离区覆盖、分段进度；启动/中止/续扫
- **数据抢救** —— ① 镜像 → ② 只读挂载 → ③ 文件清单 → ④ 提取 → ⑤ 报告，五步线性操作
- **修复动作** —— 方案预览、分区结果核对（分区/起始 LBA/容量/文件系统/卷标/状态）、挂载与卸载、格式化
- **审计日志** —— 命令级操作记录

### 概览页的几个数值

四个 KPI 每 3 秒刷一次，跟着顶栏选中的盘走；离开概览页或标签页切到后台就停止轮询。

| 指标 | 数据源 | 口径 / 边界 |
|---|---|---|
| CPU 使用率 | `/proc/stat` 两次采样的差值（含 iowait） | 距上次采样不足 0.3 s 时补一个 200 ms 窗口，不会除零 |
| CPU 温度 | `hwmon` 的 `coretemp`/`k10temp`，优先 Package/Tctl；退化到 `thermal_zone` 的 `x86_pkg_temp` | 都没有就显示「本机未暴露 CPU 温度传感器」；≥80℃ 标黄、≥90℃ 标红 |
| 磁盘使用率 | 该盘**已挂载分区**的 `statvfs` 汇总 | 未挂载的分区不计入；整盘未挂载时显示「未挂载，无法统计」 |
| 磁盘温度 | 先读 `/sys/block/<dev>/device/hwmon*/temp*_input`（NVMe），拿不到再 `smartctl -A -n standby` | SMART 路径需 root；带 30 秒缓存且**不唤醒休眠盘**；≥50℃ 标黄、≥60℃ 标红 |

「本机磁盘」表里每块盘都会列出使用率与温度：聚焦盘每轮必查，其余盘每轮补一块最久没更新的，几轮后全部补齐——避免一次请求对 N 块盘挨个跑 `smartctl`。以普通用户启动时 SATA 盘温度会显示「需要 root 读 SMART」，属预期行为。

### 数据抢救页怎么用

顶栏选源盘 → 在「镜像保存到」下拉里挑一块**其它磁盘** → 点「① 开始镜像」。

- 下拉只列本机本地磁盘的挂载点，**源盘与系统盘不会出现**（与 `E-RS-002/003` 同一条规则）；`vfat`、`/boot`、不足 1 GiB 的挂载点也不列。
- 每个落点后面标着可用空间，放不下源盘 ×1.05 的会置灰；目录固定为 `<挂载点>/diskguard-rescue`，页面下方显示实际路径。
- 右侧「目标剩余空间」跟着所选的盘实时算，镜像写入过程中每 2 秒更新；进度同样每 2 秒刷新（读的是 ddrescue 的 map，不是估算）。
- 点「中止」发 SIGINT，ddrescue 会先把进度写进 map；再点一次即续传。
- 没有其它本地磁盘时，下拉里只有「其他位置（手动填写）…」，可手填任意路径（NFS、加密挂载点等），选好后同样算剩余空间。默认值可用 `DISKGUARD_RESCUE_DIR` 覆盖。

三个容易踩的点：源盘目录 `0700` 只有 root 能进，报告要靠页面读出来看；提取产物会自动 `chown` 回启动 UI 的普通用户（否则抢救出来的文件自己读不了）；镜像必须写到**另一块盘**。

### 写盘门禁

执行写盘前页面会检查五项门禁（root / 设备存在 / 已卸载 / 有本盘体检记录 / 有扫描结果），全绿才放行；再加「已备份」勾选 + 手输设备名，以及预览参数签名锁。逐项含义见 [security.md](security.md#2-写盘门禁五项全绿才允许执行)。

---

## 8. 输出怎么读

### `assess` 的四个档位

| 定级 | 含义 | 下一步 |
|---|---|---|
| `stop_power` | 立即断电，别再上电（异响、SMART 急速恶化） | 送专业机构或直接做镜像 |
| `retire_soon` | 尽快退役 | 只做数据迁移 |
| `migrate` | 先迁移再处置 | 走数据抢救，不要原地修 |
| `limited_cold` | 可作冷备/离线盘 | 隔离坏区后定期复检 |

### `scan` / `cluster` 的产物

`plans/badblocks_<tag>.txt` 记录全部坏块 LBA（原始 512B 值），`plans/plan_<tag>.json` 是分区方案，含屏蔽区起止、浪费比例 `wasted_pct`、坏块覆盖率。`wasted_pct` 超过可接受阈值说明坏点太分散，这类盘应改判退役而不是硬隔。

### 一次修复算不算成功

必须同时满足三条：**只读全盘无新增坏块 + SMART 指标 2–4 周保持稳定 + 迁移清单哈希校验通过**。只满足其中一条都不算。
