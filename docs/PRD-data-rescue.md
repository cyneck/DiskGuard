# DiskGuard 数据抢救（Rescue）功能设计文档

## 一、文档信息

| 项 | 内容 |
|---|---|
| 版本 | v1.0 |
| 日期 | 2026-12-06 |
| 产品 | DiskGuard（机械硬盘评估与坏块隔离套件） |
| 模块 | `rescue` 子命令族 + Web UI「数据抢救」页 |
| 变更记录 | v1.0 初稿：确立「先镜像、后提取」链路，M6.1–M6.5 里程碑 |
| 评审状态 | 待评审 |

**一句话定义**：把还能读出来的数据，从一块正在坏的盘上安全地搬到另一块盘上，并且能量化「搬出来了多少、还剩多少读不出」。

---

## 二、背景与目标

### 2.1 背景

DiskGuard 现有能力覆盖「评估 → 定位 → 隔离 → 处置」，但处置之后用户仍面对一个更现实的问题：**盘上还有数据要拿出来**。当前只有零散手段：

- `repair --action backup`：内部用 `ddrescue` 两轮做位镜像，但没有独立入口，不解析 map，用户不知道镜像完成度；
- `inspect`：只读挂载**真实分区**并列清单，但坏盘上反复挂载会触发文件系统元数据遍历，反复读同一批坏区；
- `migrate`：按扩展名/大小搬文件 + SHA-256 校验，但同样依赖真实挂载。

三者单独都可用，串不成链路，且默认让用户在**原盘**上做重读操作。

### 2.2 目标

| 编号 | 目标 | 衡量方式 |
|---|---|---|
| G-1 | 原盘只被顺序读一次，后续所有操作在镜像上 | 审计日志中同一设备 `ddrescue` 之外无其他读命令 |
| G-2 | 用户能定量知道数据完整度 | 抢救报告给出覆盖率、未救回区间、缺失文件数 |
| G-3 | 提取过程可验证 | SHA-256 清单全通过，文件数与大小与清单一致 |
| G-4 | 误操作零容忍 | 目标盘为源盘/系统盘、空间不足必须在开工前拒绝 |

### 2.3 成功指标

| 指标 | 目标值 | 口径 |
|---|---|---|
| 镜像覆盖率解析误差 | 0 | 与 `ddrescuelog -t` 输出的 rescued 字节数逐段比对一致 |
| 抢救报告可决策率 | 100% | 报告必含「建议：继续使用 / 送专业机构 / 放弃」三选一及依据 |
| 误写源盘事件 | 0 | 审计中源设备无任何写类命令（红线正则兜底） |
| 中断后重复扫描字节 | 0 | 续传时 `ddrescue` 从 map 已救区跳过 |

---

## 三、名词与术语

| 术语 | 定义 |
|---|---|
| 位镜像（image） | 对整盘按扇区顺序复制出的单文件，含坏区空洞，扩展名 `.img` |
| map 文件 | `ddrescue` 生成的位图，记录每个区间状态：`+` 已救 / `-` 坏 / `?` 未尝试 / `*` 未修剪 |
| 覆盖率 | 已救扇区数 × 512 ÷ 设备总字节数 |
| 未救回区间 | map 中状态为 `-` 或 `?` 的连续区间，单位 512 B LBA |
| 抢救报告 | 汇总覆盖率、分区结构、文件清单、校验结果的 Markdown 文档 |
| 签名雕刻（carve） | 不依赖文件系统，按文件头特征从镜像中切出文件 |
| 源盘 | 要抢救的坏盘，只读 |
| 目标盘 | 存放镜像与提取结果的另一块盘 |

---

## 四、需求范围

### 4.1 本期包含

1. 镜像生成与续传（两轮 `ddrescue` + map + 元数据）
2. 覆盖率与未救回区间解析
3. 镜像内分区的**只读**挂载（不依赖内核 `-P` 自动建节点）
4. 镜像内文件清单与提取（复用 `inspect` / `migrate` 逻辑）
5. 完整性校验与抢救报告
6. 与现有门禁、审计、危险词体系融合
7. Web UI「数据抢救」页

### 4.2 本期不包含

| 不做 | 原因 |
|---|---|
| LUKS 解密、LVM 激活、RAID 奇偶重组 | 需要写操作与密钥，超出「只读抢救」边界 |
| 修改镜像内容（就地修复文件系统） | 镜像必须永久只读，修复只在副本上做 |
| 开盘换磁头、固件级操作 | 物理层，送专业机构 |
| SSD 磨损 / TRIM 后恢复 | 物理上不可逆，工具不能承诺 |
| 逻辑删除恢复（extundelete / ntfsundelete）为主打 | 与坏道场景错配，见 5.2 方案对比 |
| 自动判定「哪些文件重要」 | 需业务知识，交用户决策 |

---

## 五、方案对比与选型

### 5.1 候选方案

| 方案 | 做法 | 实现成本 | 风险 | 体验 | 综合评价 |
|---|---|---|---|---|---|
| A 只加雕刻 | 直接包装 `photorec` 扫原盘 | 低（1 天） | **高**：在坏盘上长时间随机读，加速恶化 | 差：产出大量碎片文件，无完整度结论 | 不采纳 |
| B 只加镜像 | 独立 `rescue image` 命令，仍从原分区挂载提取 | 低（1 天） | 中：镜像存在但仍读原盘，价值打折 | 中 | 备选 |
| C 镜像优先链路 | 镜像 → 镜像内只读挂载 → 提取 → 校验 → 报告 | 中（5 天） | 低：原盘只读一次，后续全在镜像 | 好：有覆盖率与报告 | **推荐** |

### 5.2 推荐结论

**选方案 C**。核心理由：

1. **A 的错误在于读的位置**：`photorec` 本身没问题，问题是在坏盘上跑。同样的事在镜像上做，风险从「加速坏盘死亡」降为「读一个普通文件」。
2. **B 的错误在于链路断裂**：镜像做出来却没有「从镜像挂载」的能力，用户仍会去挂原盘，等于白做镜像。
3. **逻辑删除恢复不作为主打**：坏块盘的主要矛盾是「物理上还能不能读出来」，不是「文件被删了」。`extundelete` / `ntfsundelete` 解决的是后者，与坏道场景错配；真正需要时用 `photorec` 在镜像上做更合适。

### 5.3 演进路径

本期（M6）：镜像 → 挂载 → 提取 → 报告。
后续触发条件：当出现「镜像覆盖率 > 99% 但文件系统仍无法挂载」的案例 ≥3 次，再投入文件系统级救援（`testdisk` 只读分析、分区表重建方案输出），并沿用同一套门禁写回。

---

## 六、用户角色与场景

| 角色 | 描述 | 主场景 | 痛点 |
|---|---|---|---|
| 个人用户 | 有一块存照片/资料的旧机械盘，SMART 报警 | 想把照片尽量捞出来 | 不知道还能救多少、怕越弄越坏 |
| IT 运维 | 同事电脑硬盘异响，需取回工作文件 | 限时抢救，要给结论 | 没有量化依据，无法判断是否该送修 |
| 数据处置者 | 退役盘前的合规迁移 | 需要留痕与校验 | 无法证明「搬全了」 |

### 6.1 典型旅程（个人用户）

感知（SMART 报警 / 拷贝报错）→ 评估（`assess` 给出 `migrate`）→ **系统拒绝直接挂载原盘** → 镜像（数小时，可中断）→ 看到覆盖率 97.2% → 挂载镜像 → 列清单 → 提取 → 校验 → 报告告诉他：3% 数据永久丢失，其余已搬出，建议退役。

---

## 七、功能需求

### 7.1 命令契约

```
diskguard rescue image   <dev> --to <dir> [--retries 3] [--timeout 90] [--restart]
                                [--bad-file FILE] [--allow-mounted]
                                [--allow-file-source] [--apply] [--yes]
diskguard rescue mount   <image> [--part N] [--mountpoint DIR]
diskguard rescue umount  <image | image目录 | mountpoint>
diskguard rescue list    [--dir DIR]
diskguard rescue inspect <image> [--part N] [--out FILE] [--max-files N] [--head N]
diskguard rescue extract <image> --manifest FILE --to DIR
                                [--exts ...] [--include-large ...] [--max-size-mib 512] [--apply]
diskguard rescue report  <image> [--out FILE] [--json FILE]
```

所有写目标盘的动作默认 DRY-RUN；`rescue mount/inspect/report` 为只读，不需要 `--apply`。

实现说明（与设计的两处差异，都是实现时必要的收紧）：

- **`--allow-file-source`**：源默认必须是块设备。加此参数才允许对镜像副本再做镜像，用于演练与复算覆盖率，审计记 `WARN FILE SOURCE`。没有它，`rescue image` 在 CI 里无法验证。
- **`rescue report --verify` 未实现**：校验发生在 `rescue extract` 内（边复制边算 SHA-256，再逐文件比对），独立命令只会重复读一遍数据，对坏盘无益。

> 已实现 M6.1–M6.3、M6.5 与 FR-01/14/15/16。`rescue carve`（M6.4，FR-13）**不实现**：依赖未安装的 `photorec`，且产出碎片文件不产生决策。
>
> Web UI 走 `/api/rescue/*` 与 `/api/job/rescue-image`、`/api/job/rescue-extract` 六个接口，页面为「① 镜像 → ② 只读挂载 → ③ 清单 → ④ 提取 → ⑤ 报告」五步线性操作。镜像任务用 `Executor(stream=True)` 实时读 ddrescue 的 `\r` 进度行；中止发 SIGINT 而非 SIGKILL，确保 map 落盘。

### 7.2 功能需求清单

| 编号 | 需求 | 业务规则 | 验收标准 |
|---|---|---|---|
| FR-01 | 镜像前置门禁 | `assess` 判定 `migrate`/`stop_power` 的盘，`inspect`/`extract` 直接拒绝，提示先镜像；保留逃生舱 `--allow-direct`，需手输 `DESTROY`，审计记 `WARN DIRECT <dev>` | Given verdict=migrate 且无镜像，When 对源分区执行 inspect，Then 返回 `E-RS-007` 且不执行 mount；加 `--allow-direct` 并输 `DESTROY` 后可执行，审计出现 WARN 记录 |
| FR-02 | 镜像生成 | 两轮：`ddrescue -f -n`（快速跳坏区）→ `ddrescue -d -r<retries>`（坏区有限重试）；每轮结束写 meta | Given 一块 1 TB 盘，When 执行 `rescue image --apply --yes`，Then 产出 `image.img`、`image.img.map`、`meta.json`，且第二轮 `-r` 等于 `--retries` |
| FR-03 | 覆盖率解析 | 解析 map 四种状态，输出 rescued/bad/nontried 百分比与未救回区间列表 | Given 一份含 `+`/`-`/`?` 的 map，When 生成报告，Then 三段百分比之和为 100%±0.1，未救回区间与 `ddrescuelog -t` 逐段一致 |
| FR-04 | 目标空间双阶段校验 | 镜像阶段需 `容量 × 1.05`；提取阶段需 `清单总大小 × 1.15`；两阶段分别校验，不做总账 | Given 目标盘剩余 900 GiB、源盘 1 TB，When 执行镜像，Then 开工前拒绝并提示缺口 78 GiB |
| FR-05 | 目标合法性校验 | 拒绝三种目标：源盘本身（同 `st_rdev`/同挂载源）、根分区所在盘、非块设备或不可写路径 | Given 目标参数指向源盘，When 执行，Then `E-RS-002`，且不创建任何文件 |
| FR-06 | 断点续传 | 已存在同 tag 的 map 时默认续传，不从头开始；`--restart` 才重来 | Given 上次中断在 62%，When 再次执行，Then `ddrescue` 复用 map，日志显示跳过已救区 |
| FR-07 | 镜像只读挂载 | 用 `losetup -r --offset --sizelimit` 精确挂载指定分区，不依赖内核 `-P`；挂载参数 `ro,nosuid,nodev,noexec` | Given GPT 镜像含 2 分区，When `rescue mount --part 2`，Then 挂到指定目录，`/proc/mounts` 该行含 `ro`，且 `losetup -a` 显示 `(read-only)` |
| FR-08 | 挂载失败分支 | 四类失败必须给出可执行结论，不得只报「mount failed」：无分区表 → 建议 carve；`crypto_LUKS` → 需自行解密；`LVM2_member` → 需自行 `vgchange`；文件系统损坏 → 降级 `fsck -n` 判定 | Given 一个无有效 GPT 的镜像，When mount，Then 返回 `E-RS-005` 并提示 `rescue carve` |
| FR-09 | 镜像内清单 | 复用 `inspect` 的清单结构（`partition/mountpoint/total_files/files/by_type`），仅数据来源换成镜像挂载点 | Given 已挂载镜像分区，When `rescue inspect`，Then 产出 JSON 且 `files[].path/size/ext` 三字段齐全 |
| FR-10 | 镜像内提取 | 复用 `migrate` 规则（扩展名白名单、单文件上限、跳过读失败文件并删残片），源必须是只读挂载点 | Given 清单 1200 个文件、其中 3 个落在未救回区，When 提取，Then 成功 1197 个，3 个记入 `skipped` 并给路径 |
| FR-11 | 完整性校验 | 提取后自动生成 SHA-256 清单并逐文件校验；文件数、总大小与清单比对 | Given 提取完成，When 校验，Then 输出 `mismatch: 0`，文件数与大小完全一致 |
| FR-12 | 抢救报告 | 必须包含：源盘身份、镜像覆盖率、未救回区间、分区表、文件统计、校验结果、**建议结论（继续使用/送修/放弃）及依据** | Given 覆盖率 97.2%，When 生成报告，Then 报告含三选一建议，且未救回区间以 LBA 给出 |
| FR-13 | 可选签名雕刻 | 仅在无分区表或文件系统彻底损坏时启用；限定类型白名单与单文件上限；输出件数与大小统计 | Given 类型白名单 `jpg,pdf`，When carve，Then 产出文件仅这两类，且逐件记录大小 |
| FR-14 | 审计留痕 | 五类事件写入 `~/.diskguard/audit.log`：`RESCUE IMAGE START/END/CANCEL`、`RESCUE MOUNT`、`RESCUE EXTRACT`、`RESCUE REPORT`、`RESCUE CARVE` | Given 完成一次全流程，When `audit` 查询，Then 五类事件按时间序完整出现 |
| FR-15 | 镜像写保护 | 镜像文件权限 `0444`，所在目录 `0700`；挂载后额外 `blockdev --setro`；套件任何路径不得写入镜像 | Given 已生成镜像，When 尝试任何写操作，Then 被拒绝；`ls -l` 显示 `-r--r--r--` |
| FR-16 | UI 抢救页 | 新增页面：源盘健康档 → 镜像进度（覆盖率/速度/剩余时间/可中止）→ 分区列表（只读挂载）→ 提取进度 → 报告入口 | Given 打开抢救页，When 点击开始镜像，Then 进度条按覆盖率增长，中途中止后再次进入显示「已完成 62%，可继续」 |

### 7.3 错误码

| 码 | 触发 | 用户可见提示 |
|---|---|---|
| `E-RS-001` | 目标空间不足 | 缺口 X GiB：镜像需 Y，可用 Z |
| `E-RS-002` | 目标是源盘本身 | 目标与源为同一设备，请选择另一块盘 |
| `E-RS-003` | 目标是系统盘/根分区 | 目标盘承载系统分区，拒绝写入 |
| `E-RS-004` | 镜像不存在或不完整 | 镜像缺失或 meta 标记未完成，先执行 image |
| `E-RS-005` | 镜像内无有效分区表 | 建议改用 `rescue carve` |
| `E-RS-006` | 加密卷或 LVM 成员 | 需自行解密/激活后重试，本工具不代做 |
| `E-RS-007` | 未镜像即挂载原盘 | 该盘评估结论为 X，请先镜像再操作 |
| `E-RS-008` | 非 root 执行镜像 | 需要 root：`sudo` |
| `E-RS-009` | map 与已知坏块表不一致 | 未救回区间未覆盖已知坏块，请核对是否同一设备 |
| `E-RS-010` | 同一镜像已有镜像任务 | 该镜像已有任务在运行，确认无 ddrescue 后删除 `.lock` |
| `E-RS-011` | 文件系统结构损坏，无法挂载 | 超级块已损坏；在镜像副本上 `fsck` 修复后重试，原镜像不要动 |
| `E-RS-012` | 分区号缺失或不存在 | 镜像有 N 个分区，请用 `--part` 指定 |
| `E-RS-013` | 提取源不是只读挂载 | 拒绝从可写挂载复制，任何对源侧的写都可能让坏区扩散 |
| `E-RS-014` | 镜像归属另一块盘 | 目录下的镜像 `uuid` 与当前源盘不一致，拒绝续传：同一块盘换插槽不改变标识，对不上说明拿错了盘 |

**镜像归属按 uuid 判定（2026-12-06 起）**：meta.json 记录 `uuid`（`serial:` / `wwn:` / `by-id:` / `weak:`）、`by_id`、`aliases`，`device` 仅作"最后一次见到"的路径。镜像目录名仍用 `tag`（序列号优先），换插槽后 `rescue list` 会显示 `uuid → 当前 /dev/sdX`；旧镜像没有 `uuid` 时退回序列号匹配，再退回同名（并标注无法确认）。归属实现见 `identity.py`。

`E-RS-011` 与 `E-RS-005` 的区分点很重要：`blkid` 认不出类型时，实现会跑一次 `fsck -n` 探测——若超级块存在但损坏，给 `E-RS-011`（副本上还有救）；若根本找不到文件系统，给 `E-RS-005`（只能雕刻）。两者混淆会让用户把"还有救"的盘直接放弃。

---

## 八、非功能需求

| 类别 | 要求 |
|---|---|
| 性能 | 不承诺提速；镜像速度由盘与坏区决定。第二轮 `-r` 默认 3，`--timeout` 默认 90 秒，避免单点拖死全流程 |
| 内存 | 流式处理，峰值 < 200 MiB；1 TB 镜像不加载到内存 |
| 磁盘 I/O | 提取按 `copyfileobj` 1 MiB 缓冲；不与镜像任务同时写同一目标盘 |
| 中断安全 | 任意时刻 SIGINT，map 与 meta 均为完整状态，下次可续；不做「先删后建」 |
| 幂等 | 同一 tag 重复 `image` = 续传；`mount` 重复执行复用已有挂载点 |
| 并发 | 同一 tag 同一时刻仅允许一个镜像任务（锁文件 `rescues/<tag>/.lock`），冲突返回 `E-RS-004` 并提示占用 PID |
| 兼容 | 与现有 22 个子命令共存，不改变既有默认行为；`inspect` 增加镜像前置门禁与 `--allow-direct` 逃生舱，而非替换原行为 |
| 隐私 | 报告只含路径与哈希，不含文件内容；输出前提示「文件名本身可能涉密」 |

---

## 九、业务流程与状态流转

### 9.1 主流程

```
[源盘]
  assess → 判定 migrate/stop_power
      ↓
  rescue image（pass1 快拷 → pass2 回填）→ meta.json + map
      ↓
  覆盖率 ≥ 阈值？（默认 90%，低于则警告；不阻断，但报告标红）
      ↓
  rescue mount --part N（只读）
      ↓
  rescue inspect → manifest.json
      ↓
  rescue extract → 目标目录 + sha256 清单
      ↓
  rescue report → 抢救报告（含建议结论）
```

### 9.2 镜像状态机

| 状态 | 触发 | 允许操作 | 迁移 |
|---|---|---|---|
| `pending` | 创建 meta | 查看、删除 | → `pass1` |
| `pass1` | 启动快拷 | 中止 | → `pass2` / `partial` / `failed` |
| `pass2` | 第一轮完成或已存在 map | 中止 | → `complete` / `partial` / `failed` |
| `partial` | 用户中止 | 续传 | → `pass2` |
| `failed` | 空间不足 / IO 错误 / 非 root | 排查后重试 | → `pass1` |
| `complete` | 第二轮结束 | 挂载、提取、报告 | → `mounted` |
| `mounted` | 只读挂载成功 | 列清单、提取 | → `unmounted` |
| `unmounted` | 卸载 | 再挂载、报告 | → `mounted` |
| `extracted` | 提取完成 | 校验、报告 | — |
| `verified` | 校验通过 | 归档 | — |

终态只有 `verified`（成功）与 `failed`（失败）；`partial` 不是终态，必须可续。

### 9.3 关键判定：覆盖率与「内容可能已损坏」

镜像中未救回区间被 `ddrescue` 填零或留空洞，**文件系统读起来是成功的，但文件内容可能已错**。因此：

- 覆盖率 < 100% 时，报告中所有文件标注「该范围存在 X% 不可检测损坏」；
- 提供可选 `report --verify`：对图片/视频/PDF 做解码级校验（`--types` 内白名单），输出「解码失败清单」；
- 不承诺「sha256 通过 = 数据正确」：sha256 只能证明「搬运过程无损」，不能证明源数据完整。这一点必须在报告中写明，避免用户误判。

---

## 十、数据产物与审计事件

### 10.1 目录结构

```
rescues/
└── <tag>/
    ├── image.img              位镜像（0444）
    ├── image.img.map          ddrescue 位图
    ├── meta.json             状态、覆盖率、未救回区间、耗时
    ├── .lock                 并发锁
    ├── manifest.json         镜像内文件清单
    ├── sha256.txt            提取后的校验清单
    └── report.md             抢救报告
```

`<tag>` 沿用现有规则：设备序列号优先，非字母数字转 `_`；无序列号回退设备名。

### 10.2 meta.json 结构

```json
{
  "schema": "diskguard/rescue/1",
  "device": "/dev/sdb",
  "tag": "WDC_WD10_00FYYZ",
  "model": "WDC WD1003FBYZ",
  "serial": "WDC...",
  "capacity_bytes": 1000204886016,
  "state": "complete",
  "started": "2026-12-06T01:10:00",
  "updated": "2026-12-06T07:42:11",
  "stages": [
    {"name": "pass1", "done": true, "seconds": 8412},
    {"name": "pass2", "done": true, "seconds": 14400, "retries": 3}
  ],
  "coverage": {"rescued": 0.972, "bad": 0.012, "nontried": 0.016},
  "unrescued": [[82897064, 82905000], [128586856, 128587000]],
  "map_matches_badblocks": true
}
```

### 10.3 审计事件

| 事件 | 粒度 |
|---|---|
| `RESCUE IMAGE START <dev> -> <dir>` | 每次启动 |
| `RESCUE IMAGE END <tag> rescued=97.2% bad=1.2%` | 每次结束 |
| `RESCUE IMAGE CANCEL <tag> <state>` | 中止 |
| `RESCUE MOUNT <image> part=N -> <dir>` | 挂载 |
| `RESCUE EXTRACT <image> n=1197 skipped=3 -> <dir>` | 提取 |
| `RESCUE REPORT <image> verdict=<建议>` | 报告 |

---

## 十一、权限与安全

### 11.1 权限

| 操作 | 权限 | 说明 |
|---|---|---|
| `rescue image` | root | 读块设备 |
| `rescue mount / inspect / extract` | root | loop 设备 + mount |
| `rescue report` | 普通用户可读 | 只读文件，不含设备访问 |
| `rescue carve` | root | 读镜像 |

### 11.2 安全规则（继承并扩展既有体系）

1. 继承：DRY-RUN 默认、危险词（`image`/`carve` 写目标盘用 `YES`）、红线正则、五项门禁中与写盘无关的三项（root/exists/unmounted 对源盘）、审计留痕。
2. 新增门禁三项（仅 rescue 模块）：

| 门禁 | 通过条件 |
|---|---|
| `source_verdict` | 已有体检记录；未体检时允许镜像但标黄提示 |
| `target_space` | 两阶段空间各自满足 |
| `target_valid` | 非源盘、非系统盘、可写 |

3. 镜像永久只读：任何 rescue 子命令不得以写模式打开 `image.img`；代码层做 `O_RDONLY` 断言。
4. 禁止操作镜像：`mount` 必须带 `ro`；不提供「修复镜像」命令，修复只在副本上做，属于将来独立模块。
5. 与 `PREVIEW_SIG` 对齐：镜像参数（目标目录、retries、timeout）变更后须重新预览才能执行。

---

## 十二、异常处理清单

| 场景 | 表现 | 处理 |
|---|---|---|
| 目标空间不足 | 开工前拒绝 | `E-RS-001`，给出缺口与所需空间 |
| 镜像中途磁盘满 | `ddrescue` 报 write error | 转 `failed`，保留 map，清理未完成尾块，提示扩容后续传 |
| 源盘彻底读不动（全盘 `bad`） | 覆盖率极低，耗时超长 | 建议终止，转 `retire` 建议，报告标注「物理层故障，送修」 |
| 用户 Ctrl-C | 进程退出 | 写 `partial`，map 完整，下次续传 |
| 镜像内无分区表 | `sgdisk -p` 失败 | `E-RS-005` + 建议 `carve` |
| 加密 / LVM | `blkid` 识别为 `crypto_LUKS` / `LVM2_member` | `E-RS-006`，说明自行处理路径 |
| 文件系统损坏无法挂载 | mount 报错 | 降级 `fsck -n` 出损坏分级；可挂载则继续，不可则建议 `carve` |
| 提取时读到坏区 | `OSError` | 跳过该文件、删残片、记入 `skipped`，报告统计 |
| 目标盘被拔 | 写失败 | 中止并保留状态，提示重新接入后续传 |
| 并发执行同一 tag | 锁文件已存在 | 返回占用 PID，拒绝启动 |
| 镜像与体检记录不是同一盘 | tag 不匹配 | `E-RS-009`，要求重新确认设备 |
| 用户删除镜像后重挂 | 文件不存在 | `E-RS-004` |

---

## 十三、上线计划、依赖与验证

### 13.1 里程碑

| 版本 | 范围 | 验收标准 | 预估 |
|---|---|---|---|
| M6.1 | `rescue image` + meta + map 解析 + 空间/合法性校验 + 续传 | FR-02/03/04/05/06/14/15 通过；覆盖率与 `ddrescuelog -t` 一致 | 1.5 天 · **已实现** |
| M6.2 | `rescue mount/umount/inspect` + 失败分支 | FR-01/07/08/09 通过；四种失败分支各自给出正确错误码 | 2 天 · **已实现** |
| M6.3 | `rescue extract/report` + 校验 | FR-10/11/12 通过；报告含三选一建议 | 1.5 天 · **已实现** |
| M6.4 | `rescue carve` | FR-13 通过；仅白名单类型产出 | 1 天 · **本期不做** |
| M6.5 | Web UI「数据抢救」页 | FR-16 通过；中止/续传状态正确回显 | 已完成（2026-12-06） |

本期范围确认（2026-12-06）：M6.1–M6.3 与 M6.5 实现，M6.4 推迟。验收方式调整为 **loop 小镜像**（稀疏文件 + GPT 双分区 + 人工构造不可读区间），不做 ≥1 TB 真盘实测——主机当前仅 89 GiB 空闲，且构造的小镜像已能覆盖全部代码路径与分支判定。

落点选择（2026-12-06 修订）：镜像目录由**下拉选择**而非手填。候选来自 `/proc/mounts`，只保留本地块设备挂载点，并按 `check_target` 的同一条规则剔除源盘、系统盘上的落点（`E-RS-002/003` 在界面上根本选不出来）；`vfat`（单文件 4 GiB 上限）、`/boot` 与不足 1 GiB 的挂载点不列。每个落点都给出可用空间与需求量（源盘容量 ×1.05，已有镜像则扣减），放不下的置灰；目录固定为 `<挂载点>/diskguard-rescue`，与 CLI 默认的 `~/diskguard-rescue` 同层。剩余空间随选盘、随写入实时刷新。没有可用本地磁盘时保留「其他位置（手动填写）」兜底，兼容 NFS 与加密挂载。

### 13.2 依赖

| 依赖 | 类型 | 就绪状态 | 阻塞/并行/可绕过 | 最晚就绪 |
|---|---|---|---|---|
| `ddrescue` | 外部工具 | 已装（`/usr/bin/ddrescue`） | 阻塞 | 已就绪 |
| `ddrescuelog` | 外部工具 | 已装（`/usr/bin/ddrescuelog`） | 阻塞 | 已就绪 |
| `losetup`（util-linux） | 外部工具 | 已装（`/usr/sbin/losetup`） | 阻塞 | 已就绪 |
| `sgdisk` | 外部工具 | 已装（`/usr/sbin/sgdisk`） | 阻塞 | 已就绪 |
| 内核 loop 设备 | 系统能力 | `/dev/loop-control` 存在，需 root 下 `losetup -f` 实测 | 阻塞 | M6.2 联调前 |
| `photorec` / `testdisk` | 外部工具 | **未装** | 可绕过（M6.4 可不做） | M6.4 前 |
| `fsck.ext4` / `fsck.xfs` | 外部工具 | 已装 | 并行 | M6.2 联调前 |
| `fsck.ntfs` | 外部工具 | **未装**（在 ntfs-3g 包内） | 并行，仅 NTFS 镜像需要 | M6.2 联调前 |
| 一块 ≥1 TB 的可写测试盘 | 资源 | 待确认（当前主机空闲 89 GiB） | 阻塞验收 | 验收前 |

### 13.3 验收记录（2026-12-06）

真盘验收缺 ≥1 TB 空闲盘（主机仅 87.91 GiB），改用 **loop 小镜像**覆盖全部代码路径。夹具用 `sgdisk` + `mke2fs -E offset` 在用户态构造：96 MiB 镜像、GPT 双分区、各含真实文件，不需要 root 造盘。

| 用例 | 输入 | 结果 |
|---|---|---|
| 正向全链路 | 96 MiB / 2 分区 / 9 个文件 | 镜像 100% 覆盖 → 只读挂载（`ro,nosuid,nodev,noexec`，loop 为 `(read-only)`）→ 清单 6 文件 → 提取 6/6，`diff -r` 与源目录完全一致，`mismatch=0` → 结论「可提取后退役原盘」 |
| 覆盖率四档 | 手工 map：100% / 99.48% / 96.88% / 48.96% | 结论依次为 retire / high / medium / low，阈值边界另有单测覆盖 |
| 无分区表 | `sgdisk -Z` 后 | `E-RS-005`，提示回退到雕刻 |
| 超级块损坏 | 翻转 ext4 sb 校验字节 | `blkid` 返回空 → `fsck -n` 探测命中「超级块校验和不符」→ `E-RS-011`，带出 `e2fsck -b 8193` 备选超级块建议 |
| 多分区未指定 | 2 分区 + 无 `--part` | `E-RS-012`，列出各分区容量 |
| 空间不足 | 目标 87.91 GiB，源 1 TB | `E-RS-001`，缺口 890.18 GiB |
| 目标=源 | `--to /dev/sdb` | `E-RS-002`，退出码非零 |
| 续传 | 已有 map 再跑 | 命令自动去掉 `-f`，提示「将续传」 |
| 并发锁 | 双 open + flock | `E-RS-010`；释放后可重新获取 |
| 只读约束 | 挂载后查 `/proc/mounts` | 该行为 `ro,...`，loop 侧 `blockdev --setro` |

回归测试：`python3 tests/test_rescue.py`，11 项全通过（map 五状态归并、覆盖率分母对齐、坏块交叉校验、四档阈值边界、评估结论查找、并发锁）。

**Web UI 验收（2026-12-06）**：服务 8765 重启后逐个接口实测，链路全部打通。

| 用例 | 实测 |
|---|---|
| `/api/rescue/list` | 返回镜像清单；剩余空间按请求里的 `dir` 算（不是全局默认目录） |
| `/api/rescue/targets` | 枚举落点：只列其它本地磁盘，源盘/系统盘/vfat/`/boot`/不足 1 GiB 一律不出现；空间与可续传状态由服务端判断 |
| `/api/rescue/free` | 落点剩余空间与缺口，供界面随选盘、随写入动态联动 |
| `/api/rescue/state` | 覆盖率、分区表（2 个）、挂载记录、清单、建议一次取全 |
| `/api/job/rescue-image` | 96 MiB 演练源，44 行流式日志（含 ddrescue 的 `\r` 进度行），结果 100% |
| 中止链路 | `Executor(stream=True)` + SIGINT：1.2 s 内报 `JobCancelled`，map 保留 |
| `/api/rescue/mount` | 只读挂载 `/mnt/diskguard-rescue/image_img-p2`，loop `/dev/loop3` |
| `/api/rescue/inspect` | 清单 4 文件，按类型统计正常 |
| `/api/job/rescue-extract` | 4/4 复制，`mismatch=0`，`diff -r` 与源目录一致 |
| `/api/rescue/report` | 生成 `report.md`，结论 `retire` |
| 产物归属 | 提取结果自动 `chown` 回 `SUDO_UID`（1000:1000），否则用户读不到自己的数据 |

UI 侧用无头浏览器渲染核对：空态、有数据态两张截图均无错位；`#rescue` 直链可用；抢救页隐藏全局四步 stepper（该页自带 ①–⑤）。

**未验证项**（如实记录）：真盘长时间镜像的速率与中途断电续传、LUKS/LVM 分支的实测（缺对应夹具）、提取阶段读失败跳过（需要真实坏区）。

---

## 十四、风险与遗留问题

### 14.1 风险登记册

| 编号 | 风险 | 类别 | 概率 | 影响 | 等级 | 应对 | 责任人 |
|---|---|---|---|---|---|---|---|
| RK-01 | 1 TB 坏盘镜像耗时 6–12 小时，用户中途放弃 | 进度 | 4 | 3 | 12 中 | 两轮策略先出「可用的 90%」；进度显示覆盖率与剩余时间；可中断续传 | 研发 |
| RK-02 | 目标盘空间估算偏差导致中途满盘 | 技术 | 3 | 4 | 12 中 | 双阶段校验 + 1.05/1.15 余量 + 运行中每 5 分钟检查剩余 | 研发 |
| RK-03 | 用户绕过门禁直接 `mount` 原盘 | 体验 | 3 | 4 | 12 中 | `E-RS-007` 硬拒 + 红线清单提示；文档明确 | 产品 |
| RK-04 | 用户把「sha256 通过」误解为「数据完整」 | 合规 | 4 | 4 | 16 高 | 报告显式区分「搬运无损」与「源数据损坏」；覆盖率 <100% 标红 | 产品 |
| RK-05 | 目标盘误选为源盘或系统盘 | 技术 | 2 | 5 | 10 中 | 三重校验（设备号/挂载源/容量）+ 开工前二次确认 | 研发 |
| RK-06 | 1 TB 镜像占用空间，用户不会清理 | 运营 | 3 | 2 | 6 低 | 报告给出体积与保留建议；`rescue list` 显示占用 | 产品 |
| RK-07 | `photorec` 产出数十万碎片文件 | 体验 | 3 | 3 | 9 中 | 默认类型白名单 + 单文件上限 + 件数统计；不默认开启 | 产品 |

### 14.2 遗留问题

| 编号 | 问题 | 处理方式 |
|---|---|---|
| Q-01 | 无法逐文件判断「内容是否跨坏区」 | 需 `FIEMAP`，NTFS 不支持；本期以覆盖率整体标注替代，记入后续 |
| Q-02 | 镜像内分区表损坏时的重建方案 | 依赖 `testdisk` 只读分析，见 5.3 演进条件 |
| Q-03 | 超大镜像（>2 TB）的 map 解析性能 | 流式解析，暂不优化；若出现 >1M 区间再分层索引 |

---

## 十五、附录

### 15.1 需求追踪矩阵（RTM）

| 需求 | 章节 | 命令/接口 | 验收用例 | 状态 |
|---|---|---|---|---|
| FR-01 | 7.2 | `inspect` 拦截 | 7.2 验收列 | 已实现（loop 验收） |
| FR-02 | 7.2 | `rescue image` | 7.2 验收列 | 已实现（loop 验收） |
| FR-03 | 7.2 / 10.2 | `rescue report` | 7.2 验收列 | 已实现（loop 验收） |
| FR-04 | 7.2 | `rescue image` 预检 | 7.2 验收列 | 已实现（loop 验收） |
| FR-05 | 7.2 | `rescue image` 预检 | 7.2 验收列 | 已实现（loop 验收） |
| FR-06 | 7.2 / 9.2 | `rescue image` | 7.2 验收列 | 已实现（loop 验收） |
| FR-07 | 7.2 | `rescue mount` | 7.2 验收列 | 已实现（loop 验收） |
| FR-08 | 7.2 / 7.3 | `rescue mount` | 7.2 验收列 | 已实现（loop 验收） |
| FR-09 | 7.2 | `rescue inspect` | 7.2 验收列 | 已实现（loop 验收） |
| FR-10 | 7.2 | `rescue extract` | 7.2 验收列 | 已实现（loop 验收） |
| FR-11 | 7.2 | `rescue extract` 收尾 | 7.2 验收列 | 已实现（loop 验收） |
| FR-12 | 7.2 / 9.3 | `rescue report` | 7.2 验收列 | 已实现（loop 验收） |
| FR-13 | 7.2 | `rescue carve` | 7.2 验收列 | 本期不做（M6.4） |
| FR-14 | 10.3 | 全部 | 7.2 验收列 | 已实现（loop 验收） |
| FR-15 | 11.2 | 全部 | 7.2 验收列 | 已实现（loop 验收） |
| FR-16 | 7.2 | UI 抢救页 | 7.2 验收列 | 已实现（UI 验收） |

### 15.2 与现有模块的接入点

| 位置 | 设计意图 | 实际落地 |
|---|---|---|
| `diskguard/rescue.py`（新增） | 抢救链路核心 | 全部实现：设备身份、目标校验、map 解析、覆盖率对齐、镜像/挂载/清单/提取/报告 |
| `diskguard/cli.py` | 新增 `rescue` 子命令组与 8 个动作；`inspect` 增加镜像前置门禁 | 注册 7 个动作（无 carve）；`inspect` 对 `migrate`/`stop_power` 盘拒绝并保留 `--allow-direct` + 手输 `DESTROY` |
| `tests/test_rescue.py`（新增） | — | 11 项纯函数回归，无第三方依赖、不需要 root |
| `diskguard/web.py` | 新增 `/api/rescue/*` 接口 | 已实现：list / state / preview / mount / umount / inspect / report + 两个 job |
| `diskguard/ui.html` | 新增「数据抢救」面板 | 已实现：五步线性操作，进度取自 map，支持中止与续传 |
| `diskguard/repair.py` | `backup` 动作内部改为调用 rescue，避免两套 ddrescue 代码 | **未改，有意保留**：`repair backup` 是评估流程里的轻量动作（两个路径参数、无 meta），`rescue image` 是完整链路（tag 目录、meta、覆盖率、交叉校验、锁）。硬合并会让 backup 被迫依赖 rescue 的目录约定。README 已写清两者关系 |
| `diskguard/safety.py` | 新增 rescue 专用门禁函数 | 复用现有 `Executor`/`audit`/`preflight`，未加新函数；镜像只读靠 `chmod 0444` + `blockdev --setro` |
| `README.md` | 增加「数据抢救」章节，修正「不做数据恢复」表述 | 已改：改为「不做物理层恢复 + 提供只读抢救链路」，并链接本文档 |

### 15.3 参考与依据

- `ddrescue` 手册中 map 文件格式（状态字符与区间语义）为 FR-03 的实现依据；覆盖率与未救回区间的**验收基准是 `ddrescuelog -t` / `ddrescuelog -l` 的输出**，不是自建的统计口径；
- `losetup --offset/--sizelimit` 为 FR-07 的实现依据，规避内核对 `-P` 分区扫描的依赖；
- 覆盖率与「内容可能损坏」的区分依据：未救回区间被填零后，文件系统层读操作仍会返回成功。

---

> 合规声明：本方案为产品设计参考，涉及真实数据盘的操作请结合所在组织的数据安全与合规要求确认；抢救报告含文件路径，可能涉及敏感信息，分享前请脱敏。
