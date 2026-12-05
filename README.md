# DiskGuard

机械硬盘评估与坏块隔离套件 —— **只读优先，写入需显式授权**。

坏盘最怕两种处理：不敢动（继续往坏道上写，能救的数据越救越少），和乱动（CHKDSK `/f`、可写 `fsck`、低格、反复上电、拿 `dd` 硬拷）。DiskGuard 把「体检 → 定位 → 隔离 → 处置」固化成一条可审计的流水线：先只读把问题定位到具体 LBA，再把坏区从分区表里切掉，剩下的健康空间继续用，全过程留命令级审计。

---

## 一、用途

**适用场景**：单块冷数据机械盘出现少量坏块、USB 硬盘盒里的旧盘、退役前的数据抢救与迁移、二手盘上机前的体检。

**它不做什么**：

- 不做写入式修复 —— `badblocks -w/-n`、`dd of=/dev/*`、`fsck -y`、`shred` 一律被红线正则拦住，套件不会发出这些命令。
- 不做物理层恢复 —— 不换磁头、不修固件、不做已删文件找回。
- 不做自动修复决策 —— 所有改盘操作默认 DRY-RUN，只打印将要执行的命令；执行需 `--apply`，危险动作还要 `--yes` 或手输 `DESTROY`。
- 不当唯一副本 —— 任何修复都不等于数据安全，修复前后都应有独立备份。

能读出来的数据走**只读抢救**链路（位镜像 → 镜像内只读挂载 → 提取 → 校验 → 报告），原盘只被顺序读一次。

## 二、产品架构

```
入口层    diskguard.py（CLI 启动器）            diskguard_ui.py（Web UI 启动器）
              │                                    │
              └────────────────┬───────────────────┘
                               │  共用同一套领域实现
         ┌─────────────────────┼─────────────────────┐
         ▼                     ▼                     ▼
    只读取证                方案生成              执行与出口
    assess / selftest       cluster / plan        fix / mkfs（写盘）
    scan / quick-scan       覆盖校验 + DRY-RUN    inspect / migrate / verify
                                                  rescue（镜像→提取→报告）

  ────────── 以上每一步的读写都经 safety：门禁 / 红线 / 审计 / Executor ──────────
  ────────── 所有持久记录按磁盘 UUID 归属，/dev/sdX 只是当前插槽名（identity）──────────
```

四条设计原则：

- **安全层不旁路**：所有写盘命令都必须过 `safety.Executor`，由它决定「打印还是执行」、检查红线、写审计。
- **一条实现两套入口**：Web UI 只把 HTTP 请求拼成参数交给 CLI 同名函数，不重写业务逻辑。
- **证据先于动作**：排障靠 SMART 五层证据定级，不是靠猜；写盘前要求已有体检记录与扫描结果。
- **盘认 UUID，不认 sdX**：体检、扫描检查点、坏块表、分区方案、镜像全部绑定序列号/WWN，换 SATA 口或 USB 口后旧数据仍然对得上；同名不同盘会被拒绝。

模块划分、两条数据流与运行产物布局见 [docs/architecture.md](docs/architecture.md)。

## 三、功能

| 子命令 | 作用 | 读写 |
|---|---|---|
| `doctor` | 新环境自检：依赖工具、权限、逻辑扇区大小、设备稳定标识 | 读 |
| `identity` | 查看每块盘的稳定标识（序列号/WWN/by-id）；`--migrate` 给旧记录补 UUID | 读 |
| `assess` | SMART 取证 → 五层证据 → 处置定级，输出评估 JSON + 文本报告 | 读 |
| `selftest` | 盘内 SMART 自检（short/long），不逐块读，最快定位 | 读 |
| `scan` | `badblocks -sv` 只读全盘分段扫描，8 GiB/段，支持断点续扫 | 读 |
| `quick-scan` | 快速定位：SMART 错误日志坏点附近重点扫 + 全盘稀疏抽样 | 读 |
| `cluster` | 对已有坏块结果做单链接聚类 + 贪心收束，算出隔离边界 | 读 |
| `fix` | 一键修复：自动聚类边界 + 重建 GPT + 按文件系统格式化 | **写** |
| `mkfs` | 单分区格式化，可选导入 4K 坏块表（仅 ext4） | **写** |
| `inspect` | 只读挂载分区并列出文件清单，输出迁移清单 | 读 |
| `migrate` | 按扩展名/大小规则迁移关键文件并生成 SHA-256 清单 | **写**（目标盘） |
| `verify` | 校验迁移后的 SHA-256 清单 | 读 |
| `rescue` | 数据抢救链路：位镜像 → 镜像内只读挂载 → 清单 → 提取 → 报告 | 读原盘 / **写**目标盘 |
| `audit` | 查看操作审计日志 | 读 |

另有 `plan`、`report`、`repair`、`apply-plan`、`reread`、`unmount`、`scan-status`、`scan-reset`、`checksum`、`actions` 等辅助子命令，共 24 个主命令；`rescue` 下另有 `image`/`mount`/`umount`/`list`/`inspect`/`extract`/`report` 7 个动作。`python3 diskguard.py --help` 查看全量。

**处置策略**（`fix --strategy`）：

| 策略 | 做法 | 适用 |
|---|---|---|
| `isolate`（默认） | 坏区从分区表中切出去成为「未分配屏蔽区」，可用空间分成最多 2 个分区 | 所有文件系统，通用性最好 |
| `single-ext4` | 单分区 ext4 + `mkfs -l` 导入坏块表，由文件系统自己避开坏块 | 整盘给 ext4 且不想损失分区数 |
| `single-raw` | 单分区，不做任何屏蔽 | 明确知道坏块位置且不需要保护时 |

支持文件系统：`ext4` `xfs` `btrfs` `ntfs` `exfat` `vfat`；**只有 ext4 支持坏块表**，其余靠分区级屏蔽。

**数据抢救**是唯一面向「盘已经救不回、只能搬数据」的链路：两轮 ddrescue（先跳坏区抢数据，再有限重试）→ 镜像内只读挂载 → 清单 → 提取 + SHA-256 校验 → 覆盖率报告。四条硬约束：镜像前置（评估为 `migrate`/`stop_power` 的盘拒绝直接挂载）、目标必须另一块盘、只读三重（`losetup -r` + `mount -o ro` + `blockdev --setro`）、覆盖率可见（未救回字节被填零，读起来是「成功」的）。

**Web UI** 六个页面：概览 / 磁盘评估 / 扫描隔离 / 数据抢救 / 修复动作 / 审计日志。只监听 `127.0.0.1`。概览页顶部实时显示 CPU 使用率、CPU 温度、当前磁盘使用率与磁盘温度（3 秒刷新，磁盘两项跟随顶栏选中盘）。

## 四、安装

系统要求：

- Linux（依赖 `/sys/block`、`lsblk`、`/proc/mounts`）
- Python 3.8+，**无任何第三方依赖**（全部标准库）
- 逻辑扇区必须是 512 B：套件按 512 B LBA 定址，4Kn 盘会在扫描前被明确拒绝（避免算错偏移）
- 访问块设备需 root：CLI 用 `sudo`，Web UI 用 `sudo` 启动

依赖的外部工具：

```bash
# Debian / Ubuntu
sudo apt install smartmontools e2fsprogs gdisk gddrescue util-linux \
                 dosfstools exfatprogs ntfs-3g xfsprogs btrfs-progs
```

按需装：`smartctl`(smartmontools) · `badblocks`(e2fsprogs) · `sgdisk`(gdisk) · `ddrescue`/`ddrescuelog`(gddrescue) · `losetup`/`lsblk`/`blockdev`(util-linux) · `mkfs.vfat`(dosfstools) · `mkfs.exfat`(exfatprogs) · `mkfs.ntfs`/`ntfsfix`(ntfs-3g) · `mkfs.xfs`(xfsprogs) · `mkfs.btrfs`(btrfs-progs)。

获取与自检：

```bash
git clone https://github.com/cyneck/DiskGuard.git
cd DiskGuard

sudo python3 diskguard.py doctor        # 检查工具/权限/扇区/设备标识，全部 OK 再往下
```

`doctor` 会额外打印每块盘的稳定标识（`serial:` / `wwn:` / `by-id:`），扫描检查点、坏块表、分区方案与镜像都以它归属——换 USB 口或 SATA 口导致的 `sdb → sdc` 不影响续扫，也不会把两块盘的数据串在一起。

```bash
sudo python3 diskguard.py identity            # 本机每块盘的稳定标识
sudo python3 diskguard.py identity --migrate  # 给旧记录补 UUID（只在同一块盘可确认时写）
```

## 五、使用

### CLI：最短闭环

> 下面命令用 `/dev/sdX` 占位。**先确认目标盘**：`lsblk -dno NAME,SIZE,MODEL,SERIAL`，写盘前用 `lsblk /dev/sdX` 再核一次分区与挂载点。数据盘上的操作不可撤销。

```bash
# 1) 体检：SMART 取证 + 处置定级（只读）
sudo python3 diskguard.py assess /dev/sdX --out assessments/sdX.json --data-value unique

# 2) 定位：只读全盘扫描（1 TB 盘约 3 小时，可随时 Ctrl-C，下次自动续扫）
sudo python3 diskguard.py scan /dev/sdX

# 3) 预演：看聚类边界与将要执行的命令，不写盘
sudo python3 diskguard.py fix /dev/sdX --fs ntfs --assessment assessments/sdX.json

# 4) 执行：真正写 GPT + 格式化每个分区
sudo python3 diskguard.py fix /dev/sdX --fs ntfs --assessment assessments/sdX.json --apply --yes

# 5) 验收：重新只读全盘扫描，确认没有新增坏块
sudo python3 diskguard.py scan /dev/sdX --restart
```

处置定级决定下一步：`stop_power` 立即断电、`retire_soon` 只做迁移、`migrate` 先迁移再处置、`limited_cold` 可隔离坏区后作冷备。

### CLI：数据抢救

```bash
sudo python3 diskguard.py rescue image /dev/sdX --to /mnt/big/rescues --apply --yes
sudo python3 diskguard.py rescue list --dir /mnt/big/rescues
sudo python3 diskguard.py rescue mount /mnt/big/rescues/<tag>/image.img --part 1
sudo python3 diskguard.py rescue inspect /mnt/big/rescues/<tag>/image.img
sudo python3 diskguard.py rescue extract /mnt/big/rescues/<tag>/image.img \
  --manifest /mnt/big/rescues/<tag>/manifest.json --to /mnt/big/out --apply
sudo python3 diskguard.py rescue report /mnt/big/rescues/<tag>/image.img
```

报告按覆盖率分四档：`≥99.9%` 镜像完整可退役原盘、`≥99%` 抽样确认、`≥95%` 查目录树、`<95%` 送专业机构。

### Web UI

```bash
sudo python3 diskguard_ui.py                    # http://127.0.0.1:8765
sudo python3 diskguard_ui.py --stop             # 停止实例
```

写盘前五道门禁（root / 设备存在 / 已卸载 / 有本盘体检记录 / 有扫描结果）全绿才放行，另有「已备份」勾选、手输设备名与预览签名锁。

数据抢救页按 ①镜像 → ②只读挂载 → ③清单 → ④提取 → ⑤报告 顺序点。镜像落点从下拉里选**另一块盘**（源盘与系统盘不会出现在选项里，空间不够的置灰），右侧剩余空间随所选的盘和写入进度实时更新。

### 想深入看

| 文档 | 内容 |
|---|---|
| [docs/usage.md](docs/usage.md) | 全量命令与参数、各步产物怎么读、Web UI 每页操作、错误码表 |
| [docs/architecture.md](docs/architecture.md) | 模块分层、两条数据流、目录结构与运行产物 |
| [docs/security.md](docs/security.md) | 八道机制、写盘门禁、红线清单、已知边界、免责声明 |
| [docs/PRD-data-rescue.md](docs/PRD-data-rescue.md) | 数据抢救产品设计：需求、状态机、错误码、里程碑与验收 |
| [docs/report-2026-12-06-rescue-acceptance.md](docs/report-2026-12-06-rescue-acceptance.md) | 抢救链路一页验收记录 |

---

磁盘操作具有不可逆风险。本项目是辅助决策工具，不构成数据安全承诺：写盘前请确认目标设备、完成独立备份，并先在无价值盘上演练。完整免责与边界见 [docs/security.md](docs/security.md)。
