# DiskGuard 架构

> README 只讲「是什么、怎么装、怎么用」，本文说明内部怎么组成、数据怎么流、产物落在哪。
> 数据抢救的产品设计与状态机见 [PRD-data-rescue.md](PRD-data-rescue.md)。

## 1. 分层

| 层 | 组件 | 职责 |
|---|---|---|
| 入口 | `diskguard.py` / `diskguard_ui.py` | CLI 与 Web UI 启动器（`--port` / `--stop` / `--kill-pid`） |
| 接口 | `cli.py` | 24 个主命令 + `rescue` 7 个动作的参数与流程 |
| 接口 | `web.py` / `ui.html` | 本地 HTTP 服务 + JSON API（只监听 127.0.0.1）/ 单文件前端（无构建、无 CDN） |
| 领域 | `assess.py` | SMART 快照 → 五层证据 → 处置定级 |
| 领域 | `cluster.py` | 坏块聚类、密度分箱、隔离边界计算 |
| 领域 | `isolation.py` | 分段扫描、检查点、隔离区与覆盖校验 |
| 领域 | `repair.py` | 修复动作注册表（12 个动作）与执行 |
| 领域 | `rescue.py` | 位镜像、map 解析、只读挂载、提取、报告 |
| 领域 | `report.py` | 文本报告渲染 |
| 基础 | `identity.py` | 稳定设备标识：uuid 生成/别名/解析/旧记录匹配与迁移 |
| 采集 | `smart.py` | `smartctl` 调用与属性解析 |
| 采集 | `metrics.py` | 概览实时指标：CPU 使用率/温度（`/proc/stat` + hwmon）、磁盘空间（statvfs）与温度（sysfs → SMART 兜底） |
| 安全 | `safety.py` | DRY-RUN、门禁、红线正则、审计、Executor |

**关键约束：安全层不旁路。** 所有写盘命令都必须经过 `safety.Executor`，由它决定「打印还是执行」、检查红线正则、写审计、以及在 Web UI 中止时优先发 SIGINT（ddrescue 只有收到 SIGINT 才会把进度写进 map，SIGKILL 会丢）。

**盘认 UUID，不认 `/dev/sdX`。** `identity.py` 是唯一的判定入口：`/dev/sdX` 只用于当次打开设备，任何落盘的记录都带 `uuid`（`serial:` / `wwn:` / `by-id:` / `weak:` 四种形态，见下节）。`repair.run` 在执行前会把记录里的 uuid 解析回当前节点，解析不到就拒绝执行——同名的另一块盘顶替上来时不会写错盘。

**两条入口共用一套实现。** `web.py` 不重写业务逻辑，只把 HTTP 请求拼成 `argparse.Namespace` 交给 `cli`/`rescue` 里的同名函数。抢救链路全是「顺序读、遇坏跳过、只读挂载」这类硬约束，两套实现迟早走偏。

## 2. 两条数据流

### 2.1 处置流（体检 → 定位 → 隔离 → 验收）

```
设备 ──smartctl──▶ assess.py ──▶ assessments/<tag>.json   （定级：stop_power / retire_soon / migrate / limited_cold）
  │                   │
  │                   └─ SmartAlert 分级 + 五层证据（SMART 属性 / 错误日志 / 自检 / 症状 / 趋势）
  │
  ├──badblocks -sv──▶ isolation.py ──▶ plans/badblocks_<tag>.txt          （512B LBA 原始值）
  │                                   plans/badblocks_<tag>.txt.checkpoint.json
  │
  ├──cluster.py────▶ plans/plan_<tag>.json   （屏蔽区起止 / wasted_pct / 覆盖率）
  │                        │
  │                        └─ 覆盖校验：任一屏蔽区没盖住已知坏块 → 拒绝生成方案
  │
  └──fix / mkfs────▶ safety.Executor ──▶ sgdisk / mkfs.*（写盘）
                             │
                             └─ 验收：再跑一次只读全盘扫描，无新增坏块才算完
```

### 2.2 抢救流（原盘只读一次）

```
原盘 ──ddrescue 两轮──▶ rescues/<tag>/image.img (+ .map)
  │                        │
  │                        ├─ meta.json     状态机、两轮耗时、覆盖率、坏块交叉校验
  │                        │
  └─（原盘到此为止）        ├─ losetup -r --offset --sizelimit ──▶ mount -o ro ──▶ manifest.json
                           │
                           └─ extract ──▶ 目标盘（另一块盘）+ sha256.txt + verify.json
                                             │
                                             └─ report.md（覆盖率 / 未救回区间 / 建议）
```

两轮 ddrescue 的分工：第一轮 `-n` 快速跳过坏区抢能读的数据，第二轮 `-d -rN` 对坏区做有限次重试。覆盖率分母按整盘容量对齐，所以中断在 60% 时不会因为 map 只记了已尝试区间而虚报成 99%。

## 2.3 标识流（所有持久记录的公共前提）

```
/dev/sdb ──identity.identity()──▶ { uuid: "serial:WD-AAA111", aliases: [serial:/wwn:/by-id:...] }
   │                                     │
   │                                     ├─ 写记录：assessments/*.json（snapshot.uuid）
   │                                     │          plans/*.json（uuid）
   │                                     │          *.checkpoint.json（uuid）
   │                                     │          rescues/<tag>/meta.json（uuid）
   │                                     │          plans/.fixed_<tag>.json（uuid）
   │                                     │
   └─ 换插槽 → /dev/sdc ──identity.match(record, ident)──▶ uuid / serial / wwn / name / None
                                                              │
                                                              ├─ 强匹配：照常续扫、续镜像、照常写盘
                                                              ├─ name 弱匹配：放行但提示"仅同名，无法确认"
                                                              └─ None：拒绝，避免把两块盘的数据混在一起
```

| 标识形态 | 来源 | 稳定性 | 说明 |
|---|---|---|---|
| `serial:<序列号>` | lsblk（udev 由 ATA IDENTIFY 取）→ sysfs 兜底 | 换口不变 | 首选；部分 NVMe/USB 桥接 sysfs 为空但 udev 有 |
| `wwn:<WWN/EUI>` | lsblk `wwn` / sysfs `wwid` | 出厂即定 | 无序列号时的全球唯一名 |
| `by-id:<udev 名>` | `/dev/disk/by-id/` | 换口不变 | 前两者都读不到时兜底，名里含 model |
| `weak:<sdX>` | sysfs 节点名 | **不稳定** | 固件完全没有标识；`stable=False`，界面会标注 |

`tag`（文件名后缀）仍按「序列号 → WWN → by-id → 名字」生成，所以历史 `badblocks_<tag>.txt`、`plans/plan_<tag>.json` 不会被改名。旧记录（没有 `uuid` 字段）通过 `diskguard identity --migrate` 补齐：只在该盘当前在位、且序列号能对上时才写，宁可跳过也不猜。

## 3. 目录结构

```
diskguard.py            启动器：python3 diskguard.py <子命令>
diskguard_ui.py         Web UI 启动器（--port / --stop / --kill-pid）
diskguard/
├── cli.py              24 个子命令的参数与流程
├── web.py              本地 HTTP 服务 + JSON API
├── ui.html             单文件前端（无构建、无 CDN 依赖）
├── assess.py           SMART 快照 → 五层证据 → 处置定级
├── identity.py         稳定标识：uuid 生成 / 别名解析 / 旧记录匹配与迁移
├── smart.py            smartctl 采集与属性解析
├── metrics.py          概览实时指标：CPU 使用率/温度、磁盘空间与温度（带缓存）
├── cluster.py          坏块聚类、密度分箱、边界计算
├── isolation.py        分段扫描、检查点、隔离区与覆盖校验
├── repair.py           修复动作注册表（12 个动作）与执行
├── rescue.py           数据抢救：位镜像、map 解析、只读挂载、提取、报告
├── safety.py           DRY-RUN、门禁、红线、审计、Executor
└── report.py           文本报告渲染
tests/test_rescue.py    抢救判定的回归测试（无依赖、不需要 root）
tests/test_identity.py  标识优先级 / 别名解析 / 跨盘拒绝的回归测试
tests/test_metrics.py   指标采集的回归测试（伪造 /sys 与 /proc/stat，不需要 root）
tools/kill_pid.py       终止残留子进程的小工具
docs/                   产品设计与使用文档
```

根目录的 `hdd_assess.py`、`hdd_repair.py`、`isolate_bad_sectors.py` 是最初的单文件实现，逻辑已并入 `diskguard` 包，保留作历史参考，**不建议再直接使用**（参数与安全门禁都已升级）。

## 4. 运行产物布局

```
assessments/                 体检记录（每次 assess 一份 JSON，UI 默认目录）
plans/
├── badblocks_<tag>.txt                       坏块 LBA 列表（原始 512B LBA）
├── badblocks_<tag>.txt.checkpoint.json       断点续扫检查点
├── badblocks_<tag>.txt.seg0000.txt           各分段结果（相对路径）
├── badblocks_quick_<tag>.txt                 quick-scan 的坏块结果
├── plan_<tag>.json                           scan 生成的分区方案
├── quick_plan_<tag>.json                     quick-scan 生成的方案
└── fix_plan_<tag>.json                       fix 生成/实际执行的方案
inspect.json                 只读检查生成的文件清单
rescues/<tag>/               数据抢救产物
├── image.img                位镜像（0444，只读）
├── image.img.map            ddrescue 位图，覆盖率与未救回区间的来源
├── meta.json                状态机、两轮耗时、覆盖率、坏块交叉校验结果
├── mounts.json              当前只读挂载的 loop 与挂载点
├── manifest.json            镜像内文件清单
├── sha256.txt               提取时的逐文件校验清单
├── verify.json              搬运校验结果（mismatch / skipped）
└── report.md                抢救报告
~/.diskguard/audit.log       操作审计日志（用户主目录，不在仓库内）
```

`<tag>` 由设备序列号派生，多盘并行不互相覆盖；无序列号时回退为设备名。检查点里存的是相对路径，所以 Web UI 启动时会 `chdir` 到项目根目录，从任意位置启动都能续扫。以上运行产物均已在 `.gitignore` 中排除。

镜像目录权限 `0700`、镜像 `0444`：只有 root 能进，普通账号读不到镜像内容。这是故意的——镜像里是整盘明文，和源盘等价敏感。

## 5. 扩展点

| 想加什么 | 动哪里 |
|---|---|
| 新的修复动作 | `repair.py` 的动作注册表（声明是否写盘、需要的确认词），CLI 的 `actions` 会自动列出 |
| 新的子命令 | `cli.py` 里 `add_parser` + 一个 `cmd_*`，写盘动作走 `safety.Executor` |
| 新的 Web 接口 | `web.py` 的 `do_GET` / `do_POST` 分支，业务逻辑复用 CLI 函数，别另写一套 |
| 新的前端页面 | `ui.html` 新增 `<section class="panel" id="panel-xxx">` 并注册到导航与 `show()` |
