# DiskGuard

机械硬盘评估与坏块隔离套件 —— **只读优先，写入需显式授权**。

坏盘最怕两种处理：不敢动（继续往坏道上写，能救的数据越救越少），和乱动（CHKDSK `/f`、可写 `fsck`、低格、反复上电、拿 `dd` 硬拷）。DiskGuard 把「体检 → 定位 → 隔离 → 处置」固化成一条可审计的流水线：先只读把问题定位到具体 LBA，再把坏区从分区表里切掉，剩下的健康空间继续用，全过程留命令级审计。

适用场景：单块冷数据机械盘出现少量坏块、USB 硬盘盒里的旧盘、退役前的数据抢救与迁移、二手盘上机前的体检。

---

## 一、它不做什么

边界写在这里，避免误用：

- **不做写入式修复**：`badblocks -w/-n`、`dd of=/dev/*`、`fsck -y`、`shred` 一律由红线正则拦截，套件不会发出这些命令。
- **不做物理层恢复**：不换磁头、不修固件、不做已删文件找回、不修复损坏的文件系统。能读出来的数据走**只读抢救**链路（位镜像 → 镜像内只读挂载 → 提取 → 校验 → 报告），原盘只被顺序读一次。设计见 [docs/PRD-data-rescue.md](docs/PRD-data-rescue.md)。
- **不做自动修复决策**：所有改盘操作默认 DRY-RUN，只打印将要执行的命令；真正执行需要 `--apply`（CLI 中危险动作还需 `--yes` 或手输 `DESTROY`）。
- **不当唯一副本**：任何修复都不等于数据安全，修复前后都应有独立备份。

---

## 二、核心能力

| 子命令 | 作用 | 读写 |
|---|---|---|
| `doctor` | 新环境自检：依赖工具、权限、逻辑扇区大小、设备稳定标识 | 读 |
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

另有 `plan`、`report`、`repair`、`apply-plan`、`reread`、`unmount`、`scan-status`、`scan-reset`、`checksum`、`actions` 等辅助子命令，共 23 个主命令；`rescue` 下另有 `image`/`mount`/`umount`/`list`/`inspect`/`extract`/`report` 7 个动作。`python3 diskguard.py --help` 查看全量。

**处置策略**（`fix --strategy`）：

| 策略 | 做法 | 适用 |
|---|---|---|
| `isolate`（默认） | 坏区从分区表中切出去成为「未分配屏蔽区」，可用空间分成最多 2 个分区 | 所有文件系统，通用性最好 |
| `single-ext4` | 单分区 ext4 + `mkfs -l` 导入坏块表，由文件系统自己避开坏块 | 整盘给 ext4 且不想损失分区数 |
| `single-raw` | 单分区，不做任何屏蔽 | 明确知道坏块位置且不需要保护时 |

支持文件系统：`ext4` `xfs` `btrfs` `ntfs` `exfat` `vfat`；**只有 ext4 支持坏块表**，其余靠分区级屏蔽。NTFS 使用 `mkfs.ntfs -f -F` 快格，870 GiB 分区实测秒级完成（整个两分区修复流程 25 秒），不会全卷写零。

---

## 三、安装

### 系统要求

- Linux（依赖 `/sys/block`、`lsblk`、`/proc/mounts`）
- Python 3.8+，**无任何第三方依赖**（全部标准库）
- 逻辑扇区必须是 512 B：套件按 512 B LBA 定址，4Kn 盘会在扫描前被明确拒绝（避免算错偏移）
- 访问块设备需 root：CLI 用 `sudo`，Web UI 用 `sudo` 启动

### 依赖的外部工具

```bash
# Debian / Ubuntu
sudo apt install smartmontools e2fsprogs gdisk gddrescue util-linux \
                 dosfstools exfatprogs ntfs-3g xfsprogs btrfs-progs
```

按需装：`smartctl`(smartmontools) · `badblocks`(e2fsprogs) · `sgdisk`(gdisk) · `ddrescue`/`ddrescuelog`(gddrescue) · `losetup`/`lsblk`/`blockdev`(util-linux) · `mkfs.vfat`(dosfstools) · `mkfs.exfat`(exfatprogs) · `mkfs.ntfs`/`ntfsfix`(ntfs-3g) · `mkfs.xfs`(xfsprogs) · `mkfs.btrfs`(btrfs-progs)。

数据抢救额外依赖 `ddrescue` 与 `losetup`；`photorec`/`testdisk` 只有签名雕刻需要，本期未实现，不装不影响。

### 获取与自检

```bash
git clone https://github.com/cyneck/DiskGuard.git
cd DiskGuard

sudo python3 diskguard.py doctor        # 检查工具/权限/扇区/设备标识，全部 OK 再往下
```

`doctor` 会额外打印每块盘的 `tag`（序列号优先），扫描检查点与坏块文件都以它命名，换 USB 口续扫不会串盘。

---

## 四、快速开始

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

每次读块数默认 16（坏盘上单次读超时报错的范围已经很小）；更保守用 `--blocks 8`，确认健康的盘可提到 `--blocks 128` 提速。扫描块大小默认 512 B，即坏块记录精确到 512 B LBA；加 `--block 4096` 能把读次数降到 1/8、定位精度变成 4 KiB，速度换精度。

### 各步输出怎么看

`assess` 给出处置定级，四个档位对应四种后续动作：

- `stop_power` —— 立即断电，别再上电（异响、SMART 急速恶化）
- `retire_soon` —— 尽快退役，只做数据迁移
- `migrate` —— 先迁移再处置，不要在盘上原地修
- `limited_cold` —— 可作冷备/离线盘继续用，需隔离坏区并定期复检

`scan` 结束后 `plans/badblocks_<tag>.txt` 记录全部坏块 LBA，`plans/plan_<tag>.json` 是分区方案（含屏蔽区起止、浪费比例、坏块覆盖率）。方案生成后会做**坏块全覆盖校验**：任一段屏蔽区没盖住已知坏块就拒绝生成。

`fix` 的 DRY-RUN 会打印每段屏蔽区的起止 LBA、要建立的分区与卷标、以及将要执行的 `sgdisk` / `mkfs` 命令原文；确认无误再加 `--apply`。

---

## 五、常用命令详解

### 体检与趋势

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

### 扫描与聚类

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

隔离边界算法是「单链接聚类 + 贪心收束」：相邻坏点间隔 ≤ 8 MiB 视为同一簇，簇两端各留 `--margin-mib`（默认 8 MiB）安全边距，按 1 MiB 对齐，可用分区数硬上限 2。结果保证坏块 100% 落在屏蔽区内。

### 写盘与格式化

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

### 数据迁移与校验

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

### 数据抢救（位镜像 → 提取 → 报告）

坏盘上直接 `mount` 只读也会遍历元数据、反复读同一批坏区。所以原盘只被顺序读一次，之后所有操作都在镜像上做：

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

失败分支都带错误码：无分区表 `E-RS-005`、LUKS/LVM `E-RS-006`、超级块损坏 `E-RS-011`（会给出 `e2fsck -b` 备选超级块命令）、分区号缺失 `E-RS-012`、镜像任务冲突 `E-RS-010`。完整设计与验收记录见 [docs/PRD-data-rescue.md](docs/PRD-data-rescue.md)。

### 审计

```bash
python3 diskguard.py audit        # 最近操作记录
```

每条记录落到 `~/.diskguard/audit.log`，格式 `时间戳<TAB>事件`，事件前缀如 `DRY-RUN` / `EXEC` / `CANCELLED` / `ASSESS DELETE`，可以 diff 出「谁在什么时候对哪块盘做了什么」。

---

## 六、Web UI

```bash
sudo python3 diskguard_ui.py                    # http://127.0.0.1:8765
sudo python3 diskguard_ui.py --port 9000
sudo python3 diskguard_ui.py --stop             # 停止实例（root 实例需 sudo）
sudo python3 diskguard_ui.py --kill-pid 12345   # 清理卡住的子进程（如大分区格式化）
```

只监听 `127.0.0.1`，不对外暴露。六个页面（支持 `#rescue` 这类直链）：

- **概览** —— 设备摘要、门禁状态、下一步建议
- **磁盘评估** —— 生成/查看体检记录，含 SMART 告警分级、五层证据、趋势对比；记录可删除，可展开看详情
- **扫描隔离** —— 全盘坏块条带地图（悬停看 LBA 区间）、隔离区覆盖、分段进度；启动/中止/续扫
- **数据抢救** —— ① 镜像 → ② 只读挂载 → ③ 文件清单 → ④ 提取 → ⑤ 报告，五步线性操作
- **修复动作** —— 方案预览、分区结果核对（分区/起始 LBA/容量/文件系统/卷标/状态）、挂载与卸载、格式化
- **审计日志** —— 命令级操作记录

**数据抢救页怎么用**：顶栏选源盘 → 在「镜像保存到」下拉里挑一块**其它磁盘**（下拉只列本机本地磁盘的挂载点，源盘与系统盘不会出现；每个落点后面标着可用空间，放不下源盘 ×1.05 的会灰掉；目录固定为 `<挂载点>/diskguard-rescue`，页面下方会显示实际路径）→ 点「① 开始镜像」。右侧「目标剩余空间」跟着所选的盘实时算，镜像写入过程中也会每 2 秒更新。镜像过程中进度同样每 2 秒刷新一次（读的是 ddrescue 的 map，不是估算），点「中止」发 SIGINT 让 ddrescue 把进度写完，再点一次即续传。镜像完成后按 ②–⑤ 顺序点，每步只有一两个按钮，参数都已填好默认值。

没有其它本地磁盘（例如只有一块盘、或移动硬盘没挂载）时，下拉里只有一项「其他位置（手动填写）…」，可以手填任意路径（NFS、加密挂载点等都行），选好后同样会算剩余空间。默认值仍可用环境变量 `DISKGUARD_RESCUE_DIR` 覆盖。

三个容易踩的点：源盘目录 `0700` 只有 root 能进，报告要靠页面读出来看；提取产物会自动 `chown` 回启动 UI 的普通用户（否则抢救出来的文件自己读不了）；镜像必须写到**另一块盘**，写回源盘、系统盘或空间不足都会被 `E-RS-001/002/003` 拒绝。

**写盘门禁**（五项全绿才允许执行）：

| 门禁 | 含义 |
|---|---|
| `root` | 以 sudo 启动，否则看不到设备节点 |
| `exists` | 设备节点存在且可访问 |
| `unmounted` | 目标盘及其分区全部卸载（页面提供「一键卸载」） |
| `assess` | 已有本盘体检记录（自动选本盘最新一条，跨盘记录会被拒绝） |
| `scan` | 已有扫描结果（缺失不阻断，但只用 SMART 历史 LBA，边界更粗） |

门禁之外还有两道确认：勾选「已备份」+ 手输设备名；以及参数签名锁 —— 预览后任何参数变动都会让签名失效，必须重新预览才能执行。

---

## 七、安全机制

1. **DRY-RUN 默认**：不写 `--apply` 就只打印命令，除方案 JSON 外不触碰磁盘。
2. **危险词确认**：写动作要求输入 `YES`，`isolate-apply` / `fsck-fix` 这类改分区表的要求输入 `DESTROY`。
3. **红线正则拦截**：`badblocks -w/-n`、`dd of=/dev/*`、`fsck -y`、`shred` 发不出去，直接报错退出。
4. **设备预检**：必须是块设备、未被挂载、`/sys/block/*/holders` 无占用（防止 LVM/RAID 成员被误写）。
5. **系统分区保护**：拒绝把根分区、`/boot`、swap 当作处置目标。
6. **跨盘防护**：体检记录、规划文件、方案 JSON 都带设备 tag 校验，拿 A 盘的记录去写 B 盘会被拦下。
7. **审计留痕**：所有命令（含 DRY-RUN）写 `~/.diskguard/audit.log`。
8. **可中断**：Web UI 任务可中止，正在跑的子进程会被 kill，而不是只能等它跑完。

**红线清单**（工具会反复提示）：不在坏盘上跑 CHKDSK `/f`、可写 `fsck`、低格或坏道修复工具；不对有异响的盘反复上电；不用 `dd`/`cp` 硬拷坏盘；不把坏盘当唯一副本；修复后必须做到「只读全盘无新增坏块 + 指标 2–4 周稳定 + 哈希校验通过」才算成功。

---

## 八、文件与数据布局

```
DiskGuard/
├── assessments/                 体检记录（每次 assess 一份 JSON，UI 默认目录）
├── plans/
│   ├── badblocks_<tag>.txt                      坏块 LBA 列表（原始 512B LBA）
│   ├── badblocks_<tag>.txt.checkpoint.json      断点续扫检查点
│   ├── badblocks_<tag>.txt.seg0000.txt          各分段结果（相对路径）
│   ├── badblocks_quick_<tag>.txt                quick-scan 的坏块结果
│   ├── plan_<tag>.json                          scan 生成的分区方案
│   ├── quick_plan_<tag>.json                    quick-scan 生成的方案
│   └── fix_plan_<tag>.json                      fix 生成/实际执行的方案
├── inspect.json                 只读检查生成的文件清单
├── rescues/<tag>/               数据抢救产物（默认 --to rescues）
│   ├── image.img                位镜像（0444，只读）
│   ├── image.img.map            ddrescue 位图，覆盖率与未救回区间的来源
│   ├── meta.json                状态机、两轮耗时、覆盖率、坏块交叉校验结果
│   ├── mounts.json              当前只读挂载的 loop 与挂载点
│   ├── manifest.json            镜像内文件清单
│   ├── sha256.txt               提取时的逐文件校验清单
│   ├── verify.json              搬运校验结果（mismatch / skipped）
│   └── report.md                抢救报告
└── ~/.diskguard/audit.log       操作审计日志（用户主目录，不在仓库内）
```

`<tag>` 由设备序列号派生，多盘并行不互相覆盖；无序列号时回退为设备名。检查点内保存的是相对路径，所以 Web UI 启动时会 `chdir` 到项目根目录，从任意位置启动都能续扫。以上运行产物均已在 `.gitignore` 中排除。

`rescues/<tag>/` 目录权限 `0700`、镜像 `0444`：只有 root 能进，普通账号读不到镜像内容。这是故意的——镜像里是整盘明文，和源盘等价敏感。

---

## 九、目录结构

```
diskguard.py            启动器：python3 diskguard.py <子命令>
diskguard_ui.py         Web UI 启动器（--port / --stop / --kill-pid）
diskguard/
├── cli.py              23 个子命令的参数与流程
├── web.py              本地 HTTP 服务 + JSON API
├── ui.html             单文件前端（无构建、无 CDN 依赖）
├── assess.py           SMART 快照 → 五层证据 → 处置定级
├── smart.py            smartctl 采集与属性解析
├── cluster.py          坏块聚类、密度分箱、边界计算
├── isolation.py        分段扫描、检查点、隔离区与覆盖校验
├── repair.py           修复动作注册表（12 个动作）与执行
├── rescue.py           数据抢救：位镜像、map 解析、只读挂载、提取、报告
├── safety.py           DRY-RUN、门禁、红线、审计、Executor
└── report.py           文本报告渲染
tests/test_rescue.py    抢救判定的回归测试（无依赖、不需要 root）
tools/kill_pid.py       终止残留子进程的小工具
docs/PRD-data-rescue.md 数据抢救产品设计（需求、状态机、错误码、验收记录）
```

根目录的 `hdd_assess.py`、`hdd_repair.py`、`isolate_bad_sectors.py` 是最初的单文件实现，逻辑已并入 `diskguard` 包，保留作历史参考，**不建议再直接使用**（参数与安全门禁都已升级）。

---

## 十、已知边界

- 只支持 Linux；Windows / macOS 没有对应实现（`smartctl`、`badblocks`、`sgdisk` 行为差异太大）。
- 扫描速度取决于盘本身：坏道盘 `badblocks -sv` 读一块要重试数秒，1 TB 全盘可能超过 3 小时；急用走 `quick-scan`。
- `max_parts` 硬上限为 2：屏蔽区在盘中间时，两侧空间分成两个分区；这是刻意收紧，避免碎成多块后每块都难用。
- 坏块位置过于分散（跨越多个 MB 级区域）时，屏蔽区浪费比例会明显上升，方案 JSON 里会给出 `wasted_pct`，超过可接受阈值应改判退役。
- 4Kn（逻辑扇区 4096）盘会被扫描前拦截。这类盘上 `badblocks` 的块号语义按逻辑扇区计数，硬套 512 B 定址会算错隔离区，所以宁可不做。
- 数据抢救**不做签名雕刻**（`photorec` 包装，PRD 里的 M6.4）：分区表或文件系统彻底损坏时，只能手动对 `image.img` 用 photorec。也不代做 LUKS 解密与 LVM 激活，遇到直接报 `E-RS-006`。
- **覆盖率不等于文件可用率**：未救回字节被填零，文件系统读起来是成功的。`SHA-256 mismatch=0` 只证明搬运无损，重要文件仍需人工打开确认。

---

## 免责声明

磁盘操作具有不可逆风险。本项目提供的是辅助决策工具，不构成数据安全承诺：任何写盘动作前请确认目标设备、完成独立备份，并先在无价值盘上演练。因误选设备、跳过备份或强行绕过门禁造成的损失，作者不承担责任。

使用即表示你已阅读并接受上述边界。涉及真实业务数据时，请结合所在组织的运维与合规要求执行。
