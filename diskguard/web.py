"""diskguard 本地 Web UI 后端。仅绑定 127.0.0.1，所有写操作需显式确认。"""

import argparse
import contextlib
import datetime
import io
import json
import os
import re
import signal
import subprocess
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__, cluster, identity as devid, isolation, metrics, repair, rescue
from .isolation import ScanCancelled
from .assess import LAYER_NAMES, SYMPTOMS, Assessment, assess
from .repair import ACTIONS, Context
from .report import render
from .safety import (AUDIT_LOG, Executor, JobCancelled, audit, die,
                     mounted_devices, preflight)
from .smart import Snapshot, capture

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ASSESS_DIR = os.path.join(ROOT, "assessments")
PLAN_DIR = os.path.join(ROOT, "plans")
UI_FILE = os.path.join(HERE, "ui.html")
# 镜像默认落在用户主目录，不放进仓库：一张 1TB 盘的镜像会直接撑爆工作区。
# 界面以 sudo 运行，~ 会展开成 /root；改用启动它的那个用户的主目录，
# 否则默认落点会静默跑到系统盘上。需要指定大盘时用界面里的下拉或
# DISKGUARD_RESCUE_DIR 环境变量。
def _user_home():
    who = os.environ.get("SUDO_USER") or os.environ.get("USER") or ""
    try:
        import pwd
        return pwd.getpwnam(who).pw_dir if who else os.path.expanduser("~")
    except KeyError:
        return os.path.expanduser("~")


RESCUE_DIR = os.path.abspath(os.environ.get("DISKGUARD_RESCUE_DIR")
                             or os.path.join(_user_home(), "diskguard-rescue"))

for d in (ASSESS_DIR, PLAN_DIR):
    os.makedirs(d, exist_ok=True)


class LogWriter:
    def __init__(self, sink):
        self.sink = sink

    def write(self, s):
        for line in str(s).splitlines():
            if line.strip():
                self.sink(line)

    def flush(self):
        pass


class Job:
    def __init__(self, kind):
        self.id = datetime.datetime.now().strftime("%H%M%S") + "-" + str(threading.get_ident())[-4:]
        self.kind = kind
        self.state = "running"
        self.log = []
        self.result = None
        self.error = None
        self.cancel = threading.Event()
        self.created = time.time()


class JobManager:
    def __init__(self):
        self.jobs = {}
        self.lock = threading.Lock()
        self.current = None

    def start(self, kind, fn, cancel=None):
        with self.lock:
            if self.current and self.current.state == "running":
                raise RuntimeError("已有任务在运行，请等待完成")
            job = Job(kind)
            if cancel is not None:
                job.cancel = cancel
            self.current = job
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job, fn), daemon=True).start()
        return job

    def _run(self, job, fn):
        try:
            job.result = fn(lambda line: job.log.append(str(line)))
            job.state = "done"
        except rescue.RescueError as e:
            # 抢救链路的错误自带错误码与多行处置建议：全量进日志，
            # 状态行只取首行，避免把一整段建议塞进徽标。
            job.state = "error"
            job.log.extend(str(e).splitlines())
            job.error = str(e).splitlines()[0]
            audit(f"JOB {job.id} RESCUE {e.err_code}")
        except ScanCancelled as e:
            job.state = "cancelled"
            job.log.append(str(e))
            job.log.append("检查点已保存，重新点击扫描即可从下一段继续。")
            audit(f"JOB {job.id} CANCELLED {e}")
        except JobCancelled as e:
            job.state = "cancelled"
            job.log.append(str(e))
            job.log.append("已中止当前命令。磁盘可能停在中间状态，"
                           "请重新执行修复以得到完整结果。")
            audit(f"JOB {job.id} ABORTED {e}")
        except SystemExit as e:
            # die() 抛 SystemExit（BaseException），不能被 Exception 捕获。
            # 过去这里会让任务永远停在 running 且日志为 0 行。
            job.state = "error"
            job.error = "预检失败: " + str(e)
            job.log.append(job.error)
            job.log.append("任务已在预检/参数校验阶段终止，未触碰磁盘。")
            audit(f"JOB {job.id} EXIT {job.error}")
        except Exception as e:
            job.error = f"{type(e).__name__}: {e}"
            job.log.append("错误: " + job.error)
            job.log.append(traceback.format_exc(limit=3))
            job.state = "error"
            audit(f"JOB {job.id} ERROR {job.error}")

    def get(self, jid):
        return self.jobs.get(jid)


JOBS = JobManager()
# 当前任务正在跑的命令执行器：用于「中止任务」时直接杀掉子进程
# （格式化大分区可能几十分钟，set 一个标志位等它自己返回是不现实的）。
RUNNING_EXEC = {"ex": None}


def qint(q, name, default):
    """兼容 parse_qs 的 list 值与 JSON body 的标量值。"""
    try:
        v = q.get(name, default)
        if isinstance(v, (list, tuple)):
            v = v[0] if v else default
        return int(v)
    except (ValueError, TypeError, IndexError):
        return default


def cluster_options(b):
    """提取边界参数。聚类已固定为自动模式，只需安全边距与分区数上限。"""
    return {
        "margin_mib": qint(b, "margin_mib", 0) or None,
        "max_parts": max(1, min(qint(b, "max_parts", isolation.MAX_PARTS),
                                isolation.MAX_PARTS)),
    }


def assessment_path(aid):
    path = os.path.join(ASSESS_DIR, os.path.basename(aid) + ".json")
    if not os.path.exists(path):
        raise RuntimeError("评估文件不存在: " + aid)
    return path


def load_a(aid):
    with open(assessment_path(aid)) as f:
        return Assessment.from_dict(json.load(f))


def check_assessment_device(a, dev):
    """评估必须属于目标盘：历史评估里可能混着别的硬盘。

    跨盘使用会把 B 盘的历史 UNC 当成 A 盘的坏点写进隔离区，属于静默的数据
    风险，因此直接拒绝而不是给提示。归属按 uuid/序列号判定——换插槽只是改了
    /dev 名字，盘还是同一块；同名不同盘则必须拦住。
    """
    src = (getattr(a.snapshot, "device", "") or "").strip()
    if not src:
        return
    ident = devid.identity(dev)
    level, note = devid.match({"uuid": getattr(a.snapshot, "uuid", ""),
                               "serial": a.snapshot.serial,
                               "device": src}, ident)
    if level is None:
        die(f"评估记录属于 {src}（{getattr(a.snapshot, 'uuid', '') or '无稳定标识'}），"
            f"与当前盘 {dev}（{ident['uuid']}）不是同一块，拒绝执行。\n"
            "  换插槽不影响识别，请确认选的是该盘自己的评估。")
    if level == "name":
        print(f"提示：这条评估只按 /dev 名字（{src}）匹配，无法确认同一性；"
              "若这块盘换过插槽，建议重新体检。")


VERDICT_SHORT = {
    "stop_power": "停止上电",
    "retire_soon": "尽快退役",
    "migrate": "迁移",
    "limited_cold": "限用冷备",
    "need_baseline": "待基线",
}


def list_assessments():
    """列出已有评估，供 UI 直接复用，避免每次打开页面都要重新采集 SMART。"""
    out = []
    for name in os.listdir(ASSESS_DIR):
        if not name.endswith(".json"):
            continue
        path = os.path.join(ASSESS_DIR, name)
        item = {"id": name[:-5], "mtime": os.path.getmtime(path),
                "bytes": os.path.getsize(path),
                "verdict": "", "device": "", "errors": 0,
                "uuid": "", "serial": ""}
        try:
            with open(path) as f:
                d = json.load(f)
            s = d.get("snapshot", d)
            item["verdict"] = d.get("verdict", "")
            item["device"] = s.get("device", "")
            item["uuid"] = s.get("uuid", "")
            item["serial"] = s.get("serial", "")
            item["errors"] = len(s.get("errors", []))
        except Exception:
            pass
        out.append(item)
    out.sort(key=lambda x: x["mtime"], reverse=True)
    for item in out:
        dt = datetime.datetime.fromtimestamp(item.pop("mtime"))
        item["time"] = dt.isoformat(timespec="seconds")
        # 用户不需要记内部 ID：下拉里直接显示"时间 · 磁盘 · 坏块数 · 结论"
        # 磁盘优先显示稳定标识：sdX 换插槽就变，写在历史记录里只会误导
        short = (devid.short(item["uuid"]) if item.get("uuid")
                 else (os.path.basename(item["device"] or "") or "未知盘"))
        verdict = VERDICT_SHORT.get(item["verdict"], item["verdict"] or "-")
        item["device_short"] = short
        item["verdict_short"] = verdict
        item["label"] = (f"{dt:%m-%d %H:%M} · {short} · "
                         f"{item['errors']} 坏块 · {verdict}")
    return out


def delete_assessments(ids):
    """删除体检记录。只删 assessments/ 下带 snapshot 的评估 JSON。

    体检记录是 SMART 采集的历史快照，删除不触碰磁盘任何字节；
    但仍要防两类误删：路径穿越（../）和同目录里混着的非评估文件。
    """
    root = os.path.realpath(ASSESS_DIR)
    removed, missing, refused = [], [], []
    for raw in ids:
        aid = os.path.basename(str(raw or "").strip())
        if not aid or aid in (".", "..", ".json"):
            refused.append(str(raw))
            continue
        path = os.path.join(root, aid if aid.endswith(".json") else aid + ".json")
        if os.path.dirname(os.path.realpath(path)) != root:
            refused.append(aid)
            continue
        if not os.path.isfile(path):
            missing.append(aid)
            continue
        try:
            with open(path) as f:
                doc = json.load(f)
        except Exception as e:
            refused.append(f"{aid}({e.__class__.__name__})")
            continue
        if not isinstance(doc, dict) or "snapshot" not in doc:
            refused.append(f"{aid}(不是体检记录)")
            continue
        try:
            os.remove(path)
        except OSError as e:
            refused.append(f"{aid}({e.strerror})")
            continue
        removed.append(aid)
        audit(f"ASSESS DELETE {aid}")
    return {"removed": removed, "missing": missing, "refused": refused,
            "remaining": len(list_assessments())}


SMART_KEY_IDS = [5, 187, 197, 198, 199, 9, 194, 4, 10, 196]


def _smart_alerts(snap, attrs, trend):
    """把 SMART 原始值翻译成用户能看懂的告警。只读判断，不触发任何命令。"""
    alerts = []

    def add(level, title, detail=""):
        alerts.append({"level": level, "title": title, "detail": detail})

    health = str(snap.health or "").upper()
    if health and "PASSED" not in health and health != "UNKNOWN":
        add("critical", "SMART 总体自检未通过", health)

    unc = [e for e in (snap.errors or [])
           if str(getattr(e, "type", "")).upper() == "UNC"]
    if unc:
        lbas = [getattr(e, "lba", None) for e in unc]
        lbas = [x for x in lbas if x is not None]
        sectors = sum(int(getattr(e, "sectors", 0) or 0) for e in unc)
        add("critical", f"错误日志含 {len(unc)} 条 UNC 不可纠正错误",
            f"累计 {sectors} 个扇区 · LBA " + ", ".join(str(x) for x in lbas)
            if lbas else f"累计 {sectors} 个扇区（未记录 LBA）")

    def raw(i):
        v = attrs.get(i)
        return None if v is None else int(v.get("raw") or 0)

    r5 = raw(5)
    if r5:
        add("critical" if r5 >= 100 else "watch", f"05 重映射扇区 = {r5}",
            "介质已把坏道重映射到备用区；≥100 通常预示批量劣化")
    r197 = raw(197)
    if r197:
        add("critical", f"C5 待映射扇区 = {r197}", "有待确认的读写错误，随时可能变成永久坏道")
    r198 = raw(198)
    if r198:
        add("critical", f"C6 不可纠正扇区 = {r198}", "离线扫描发现无法纠正的扇区，介质物理损伤")
    r187 = raw(187)
    if r187:
        add("watch", f"BB 报告不可纠正错误 = {r187}", "固件已记录但尚未完成重映射")
    r199 = raw(199)
    if r199:
        add("watch", f"BE CRC 错误 = {r199}", "多为数据线/接口接触问题，先换线复测，别急着弃盘")
    r9 = raw(9)
    if r9 and r9 >= 20000:
        add("info", f"通电时间 {r9} 小时（约 {r9/8760:.1f} 年）",
            "超过 20000 小时进入故障高发区间，建议缩短复测周期")
    r194 = raw(194) or raw(190)
    if r194 and r194 >= 50:
        add("watch", f"温度 {r194} ℃", "机械盘长期高于 50 ℃ 会加速劣化，检查散热与风道")
    if (snap.ata_error_count or 0) > 0:
        add("info", f"ATA 错误日志 {snap.ata_error_count} 条",
            "固件错误日志条数，与 UNC 一起构成本盘的损伤证据链")
    if trend == "worsening":
        add("critical", "趋势判定为劣化", "与基线相比关键属性在增长，请尽快迁移")
    elif trend == "unknown":
        add("info", "缺少对比基线", "无法判断稳定还是恶化，建议 2-4 周后复测一次")
    return alerts


def assessment_detail(aid):
    """体检记录详情：把一份评估 JSON 展开成可读的告警 + 证据 + 建议。"""
    a = load_a(aid)
    snap = a.snapshot
    attrs = {}
    for k, v in (snap.attributes or {}).items():
        if isinstance(v, dict):
            i = v.get("id") or k
            name = v.get("name") or v.get("label") or str(k)
            rawv = v.get("raw")
        else:
            i = getattr(v, "id", k)
            name = getattr(v, "name", "") or getattr(v, "label", "") or str(k)
            rawv = getattr(v, "raw", None)
        try:
            i = int(i)
        except (TypeError, ValueError):
            continue
        attrs[i] = {"id": i, "name": str(name), "raw": rawv}
    alerts = _smart_alerts(snap, attrs, a.trend)
    errors = []
    for e in snap.errors or []:
        errors.append({"type": getattr(e, "type", ""),
                       "lba": getattr(e, "lba", None),
                       "sectors": getattr(e, "sectors", 0),
                       "power_on_hours": getattr(e, "power_on_hours", None)})
    try:
        created = datetime.datetime.fromisoformat(str(a.created_at))
        created_text = created.strftime("%Y-%m-%d %H:%M")
    except Exception:
        created_text = str(a.created_at or "")
    return {
        "id": aid, "created_at": a.created_at, "created_text": created_text,
        "device": snap.device, "model": snap.model, "firmware": snap.firmware,
        "serial": snap.serial, "capacity": snap.capacity, "health": snap.health,
        "sector_sizes": snap.sector_sizes, "ata_error_count": snap.ata_error_count,
        "verdict": a.verdict, "verdict_short": VERDICT_SHORT.get(a.verdict, a.verdict),
        "verdict_text": a.verdict_text, "trend": a.trend,
        "trend_text": {"stable": "稳定", "worsening": "劣化",
                       "improving": "改善", "unknown": "未知"}.get(a.trend, a.trend),
        "trend_notes": a.trend_notes, "data_value": a.data_value,
        "symptoms": [{"code": c, "label": SYMPTOMS.get(c, ((), c))[1]}
                     for c in (a.symptoms or [])],
        "findings": [{"layer": f.layer, "layer_name": LAYER_NAMES.get(f.layer, ""),
                      "severity": f.severity, "evidence": f.evidence, "action": f.action}
                     for f in (a.findings or [])],
        "actions": list(a.actions or []),
        "alerts": alerts,
        "errors": errors,
        "key_attrs": [attrs[i] for i in SMART_KEY_IDS if i in attrs],
    }


def list_devices():
    """顶栏磁盘列表。uuid 是归属依据，name 只是当前插槽名。"""
    try:
        p = subprocess.run(["lsblk", "-J", "-o",
                            "NAME,SIZE,MODEL,SERIAL,TYPE,MOUNTPOINT,FSTYPE"],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        data = json.loads(p.stdout)
    except Exception:
        out = []
        for name in os.listdir("/sys/block"):
            if name.startswith(("loop", "ram")):
                continue
            out.append({"name": name, "size": "", "model": "", "mountpoint": None})
        return out
    devices = []
    for d in data.get("blockdevices", []):
        if d.get("type") != "disk":
            continue
        name = d.get("name", "")
        if name.startswith(("loop", "ram")):
            continue
        ident = devid.identity("/dev/" + name)
        devices.append({
            "name": name,
            "path": "/dev/" + name,
            "size": d.get("size") or "",
            "model": (d.get("model") or "").strip(),
            "serial": (d.get("serial") or "").strip(),
            "uuid": ident["uuid"],
            "stable": ident["stable"],
            "by_id": ident["by_id"],
            "mountpoint": d.get("mountpoint"),
            "node": os.path.exists("/dev/" + name),
        })
    return devices


def fixed_state(dev):
    """最近一次真实写盘（apply）的完成标记。

    预览也会写 plans/fix_plan_*.json，因此不能用计划文件判断“已修复”；
    只有 run_fix(apply=True) 全部成功后才落 .fixed_<tag>.json。
    """
    tag = isolation.device_tag(dev)
    path = os.path.join(PLAN_DIR, ".fixed_" + tag + ".json")
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            d = json.load(f)
        d["stamp"] = path
        # 标记文件按 tag 命名；没序列号的盘 tag 就是 sdX，换盘会撞名
        u = (d.get("uuid") or "").strip()
        if u and u != devid.identity(dev)["uuid"]:
            return None
        return d
    except Exception:
        return None


def _part_start(name):
    """分区起始 LBA（来自 /sys，读不到就返回 0）。"""
    try:
        with open(f"/sys/class/block/{name}/start") as f:
            return int(f.read().strip())
    except Exception:
        return 0


def _part_sectors(name):
    try:
        with open(f"/sys/class/block/{name}/size") as f:
            return int(f.read().strip())
    except Exception:
        return 0


def _system_partition(part):
    """判断分区是否是系统在用分区（根/boot/swap 等）。

    只有挂到 /mnt、/media、/run/media 下的才算"我们的"数据分区，
    其余挂载点一律不许通过 Web 卸载，避免把根分区/系统盘卸掉。
    """
    try:
        with open("/proc/mounts") as f:
            for line in f:
                fields = line.split()
                if len(fields) < 2:
                    continue
                src, mnt = fields[0], fields[1]
                if os.path.realpath(src) == os.path.realpath(part):
                    if not mnt.startswith(("/mnt/", "/mnt", "/media", "/run/media")):
                        return True
    except Exception:
        pass
    try:
        with open("/proc/swaps") as f:
            for line in f.readlines()[1:]:
                if line.split() and os.path.realpath(line.split()[0]) == os.path.realpath(part):
                    return True
    except Exception:
        pass
    return False


def part_info(part):
    """读取单个分区的文件系统/卷标/挂载点（lsblk 直接查分区，返回自身）。"""
    try:
        p = subprocess.run(
            ["lsblk", "-J", "-b", "-o",
             "NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT,TYPE", part],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        node = (json.loads(p.stdout or "{}").get("blockdevices") or [{}])[0]
        if node.get("type") != "part":
            return None
        return {"path": part, "name": node.get("name") or "",
                "fstype": node.get("fstype") or "",
                "label": node.get("label") or "",
                "mountpoint": node.get("mountpoint") or "",
                "bytes": int(node.get("size") or 0)}
    except Exception:
        return None


def device_state(dev, aid=None):
    """聚合单盘状态：分区 / 文件系统 / 挂载 / 扫描进度 / 隔离段 / 执行门禁。

    供顶栏状态带、四步 stepper 与「执行修复」按钮使用，让前置条件在
    点击之前就可见，而不是等写完整个流程才被后端预检拒绝。
    """
    ident = devid.identity(dev)
    state = {
        "device": dev, "root": os.geteuid() == 0,
        "identity": {"uuid": ident["uuid"], "kind": ident["kind"],
                     "stable": ident["stable"], "by_id": ident["by_id"],
                     "serial": ident["serial"], "model": ident["model"]},
        "exists": os.path.exists(dev),
        "partitions": [], "fstypes": [], "mounted": [],
        "bad_count": 0, "isolated": [], "isolated_bytes": 0,
        "total_sectors": 0,
        "scan": {"exists": False, "done": 0, "segments": 0,
                 "percent": 0, "bad_count": 0, "accessible": False},
        "assess": {"id": aid, "exists": False, "verdict": None, "errors": 0},
        "last_fix": fixed_state(dev),
        "gates": [], "ready": False,
    }
    try:
        p = subprocess.run(
            ["lsblk", "-J", "-b", "-o",
             "NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT,PARTUUID,PARTN,TYPE", dev],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        node = (json.loads(p.stdout or "{}").get("blockdevices") or [{}])[0]
        for c in node.get("children") or []:
            name = c.get("name") or ""
            state["partitions"].append({
                "name": name, "path": "/dev/" + name,
                "size": c.get("size") or "",
                "bytes": int(c.get("size") or 0) if str(c.get("size") or "").isdigit() else 0,
                "fstype": c.get("fstype") or "",
                "label": c.get("label") or "",
                "partuuid": c.get("partuuid") or "",
                "number": int(c.get("partn") or 0) if str(c.get("partn") or "").isdigit() else 0,
                "mountpoint": c.get("mountpoint") or "",
                "start": _part_start(name),
                "sectors": _part_sectors(name)})
            if c.get("fstype"):
                state["fstypes"].append(c["fstype"])
            if c.get("mountpoint"):
                state["mounted"].append("/dev/" + c["name"])
        if node.get("mountpoint"):
            state["mounted"].append(dev)
    except Exception:
        pass

    bad_file, _ = scan_paths(dev)
    try:
        state["scan"] = isolation.scan_status(dev, bad_file)
    except SystemExit:
        pass
    blocks = isolation.read_bad_file(bad_file) if os.path.exists(bad_file) else []
    blocks = sorted(set(blocks))
    state["bad_count"] = len(blocks)
    try:
        total = isolation.total_sectors(dev)
        state["total_sectors"] = total
        if blocks:
            iso = isolation.isolate_ranges(blocks, total)
            state["isolated"] = [list(x) for x in iso]
            state["isolated_bytes"] = sum((b - a + 1) * 512 for a, b in iso)
    except SystemExit:
        pass

    if aid:
        try:
            a = load_a(aid)
            snap = a.snapshot
            src = (snap.device or "").strip()
            level, note = devid.match({"uuid": getattr(snap, "uuid", ""),
                                       "serial": snap.serial,
                                       "device": src}, ident)
            same = level is not None
            strong = level in ("uuid", "serial", "wwn")
            state["assess"] = {
                "id": aid, "exists": same, "verdict": a.verdict,
                "errors": len(snap.errors), "device": src,
                "uuid": getattr(snap, "uuid", ""), "match": level, "note": note,
                # mismatch 只在这种情况才有值：记录看着对不上，界面要解释原因
                "mismatch": None if strong else (src if same else src),
                "weak": same and not strong,
            }
        except Exception:
            pass

    # 抢救：本盘是否已有镜像。按 uuid 归属——镜像可能建在别的目录下，
    # 也可能是在这块盘还叫 /dev/sdb 时建的（换插槽后名字变了）。
    state["rescue"] = {"root": RESCUE_DIR, "images": [], "current": None}
    try:
        mine = []
        for r in rescue.list_images(RESCUE_DIR):
            level, _note = devid.match({"uuid": r.get("uuid"), "serial": r.get("serial"),
                                        "device": r.get("device")}, ident)
            if level:
                r["match"] = level
                mine.append(r)
        strong = [r for r in mine if r["match"] in ("uuid", "serial", "wwn")]
        weak = [r for r in mine if r["match"] == "name"]
        strong.sort(key=lambda r: r.get("updated") or "", reverse=True)
        weak.sort(key=lambda r: r.get("updated") or "", reverse=True)
        state["rescue"]["images"] = strong + weak
        state["rescue"]["current"] = (strong + weak or [None])[0]
    except Exception:
        pass

    assess_hint = "本盘还没有体检记录：到「磁盘评估」生成一次"
    if state["assess"]["exists"]:
        if state["assess"].get("weak"):
            assess_hint = (f"这条记录只按 /dev 名字匹配（{state['assess']['device']}），"
                           "换过插槽就无法确认是同一块盘，建议重新体检")
        else:
            assess_hint = "已关联本盘体检记录（" + (state["assess"].get("note") or "标识一致") + "）"
    elif state["assess"].get("mismatch"):
        assess_hint = (f"所选记录属于 {state['assess']['mismatch']}"
                       f"（{state['assess'].get('uuid') or '无稳定标识'}），"
                       "不是当前这块盘，已忽略")

    gates = [
        {"code": "root", "ok": state["root"], "label": "root 权限",
         "hint": "需以 sudo 启动 UI"},
        {"code": "exists", "ok": state["exists"], "label": "设备可访问",
         "hint": "当前环境看不到该设备节点"},
        {"code": "unmounted", "ok": not state["mounted"], "label": "未挂载",
         "hint": ("写盘前需先卸载：" + " ".join(state["mounted"]))
                 if state["mounted"] else ""},
        {"code": "assess", "ok": state["assess"]["exists"], "label": "体检记录",
         "hint": assess_hint},
        {"code": "scan", "ok": bool(state["bad_count"]), "label": "已有扫描结果",
         "hint": "缺失时仅用 SMART 历史 LBA，建议先扫描"},
    ]
    state["gates"] = gates
    # 扫描结果缺失不算阻断：仍可用 SMART 历史坏点生成计划。
    state["ready"] = all(g["ok"] for g in gates if g["code"] != "scan")
    return state


# --------------------------------------------------------------- 数据抢救（rescue）

RESCUE_DEFAULTS = dict(
    dev=None, to=None, retries=rescue.DEFAULT_RETRIES,
    timeout=rescue.DEFAULT_TIMEOUT, restart=False, bad_file=None,
    allow_mounted=False, allow_file_source=False, apply=False, yes=False,
    stream=False, image=None, part=None, mountpoint=None, out=None,
    head=40, max_files=0, max_size_mib=512, manifest=None, exts=None,
    json=None, target=None, dir=None,
)


def rescue_args(**kw):
    """把 Web 请求拼成 rescue.cmd_* 需要的 Namespace。

    复用同一条 CLI 实现、不另写一套：抢救链路里全是「顺序读、遇坏跳过、
    只读挂载」这类硬约束，两套实现迟早走偏。
    """
    a = dict(RESCUE_DEFAULTS)
    a["include_large"] = []
    a["exts"] = list(rescue.DEFAULT_EXTS)
    a.update(kw)
    return argparse.Namespace(**a)


def _rescue_source(b):
    """校验镜像源。返回 (dev, allow_file)；dev 为 None 表示不合法。

    优先用前端传来的 uuid 解析当前节点：页面可能停在换插槽之前，`/dev/sdb`
    此刻也许已经是另一块盘，甚至是空的。uuid 解析不到就明确拒绝，不做猜测。

    块设备是唯一正式入口。allow_file_source 与 CLI 同名，只用于对镜像副本
    再做一次镜像（演练 / 复算覆盖率），界面不会发送这个字段。
    """
    uuid = (b.get("uuid") or "").strip()
    if uuid:
        real = devid.resolve(uuid)
        if not real:
            return None, False
        return real, False
    dev = (b.get("device") or "").strip()
    if re.match(r"^/dev/[A-Za-z0-9._-]+$", dev):
        return dev, False
    if b.get("allow_file_source") and os.path.isabs(dev) and os.path.isfile(dev):
        return os.path.abspath(dev), True
    return None, False


def _source_missing_msg(b):
    """源盘解析失败时给一句能照做的说明，而不是笼统的「不合法」。"""
    if (b.get("uuid") or "").strip():
        return "该磁盘当前未接入（按 UUID 找不到它）：插回同一块盘后刷新页面再试"
    return "设备不合法"


def rescue_image_ok(path):
    """已存在镜像的访问校验。

    只接受 `<目录>/image.img` 且目录名是安全字符：这样接口不会被用来读取
    任意文件，同时允许镜像建在 DISKGUARD_RESCUE_DIR 以外的盘上。
    """
    real = os.path.abspath(path)
    parent = os.path.basename(os.path.dirname(real))
    return (os.path.basename(real) == "image.img"
            and re.match(r"^[A-Za-z0-9._-]+$", parent or "") is not None
            and os.path.exists(real))


# 镜像落点候选。目录固定为 `<挂载点>/diskguard-rescue`：与 CLI 默认的
# ~/diskguard-rescue 同一层结构，用户只需选盘、不用记路径。
TARGET_SUBDIR = "diskguard-rescue"

PSEUDO_FS = {
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "ramfs", "cgroup", "cgroup2",
    "securityfs", "pstore", "bpf", "debugfs", "tracefs", "configfs", "fusectl",
    "mqueue", "hugetlbfs", "autofs", "binfmt_misc", "efivarfs", "overlay",
    "squashfs", "iso9660", "udf", "nsfs", "rpc_pipefs", "selinuxfs", "devfs",
}
NET_FS = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse", "9p", "ceph", "glusterfs"}


def _mounts():
    """本机本地块设备的挂载点，按源设备去重（btrfs 子卷会重复出现同一源）。"""
    out, seen = [], set()
    try:
        with open("/proc/mounts") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        src, mp, fs, opts = (parts[0], parts[1].replace("\\040", " "),
                             parts[2], parts[3])
        if not src.startswith("/dev/") or os.path.basename(src).startswith("loop"):
            continue
        if fs in PSEUDO_FS or fs in NET_FS or fs.startswith("fuse."):
            continue
        real = os.path.realpath(src)
        if real in seen:
            continue
        seen.add(real)
        out.append({"source": real, "mount": mp, "fs": fs,
                    "rw": "ro" not in opts.split(",")})
    return out


def rescue_capacity(dev):
    """源盘容量与镜像目录名（tag）。拿不到就返回 0：界面照样能选盘。"""
    try:
        ident = rescue.device_identity(dev)
        return ident["capacity_bytes"], ident["tag"]
    except (SystemExit, OSError):
        try:
            return os.path.getsize(dev), None
        except OSError:
            return 0, None


def rescue_targets(dev):
    """镜像落点的候选清单。

    只列「另一块本地盘」上的挂载点——源盘和系统盘上的目录直接不出现，
    与 check_target 的 E-RS-002/003 是同一条规则，避免界面选得到、后面却被拒。
    空间够不够由服务端算，界面只显示，不参与判断。
    """
    cap, tag = rescue_capacity(dev) if dev else (0, None)
    need_total = int(cap * rescue.SPACE_FACTOR_IMAGE)
    root_src = rescue.mount_source_for("/")
    targets, existing = [], None
    for m in _mounts():
        mp, src = m["mount"], m["source"]
        if not os.path.isdir(mp):
            continue
        # 系统分区与 FAT 系不列：/boot 上放不下一份镜像，vfat 单文件还有 4 GiB 上限。
        if mp.rstrip("/") == "/boot" or mp.startswith("/boot/"):
            continue
        if m["fs"] in ("vfat", "msdos", "fat"):
            continue
        if dev and rescue.same_disk(src, dev):
            continue
        if root_src and rescue.same_disk(src, root_src):
            continue
        try:
            free = rescue.free_bytes(mp)
        except OSError:
            continue
        if free < 1024 ** 3:    # 不足 1 GiB 的落点写不下一份镜像，列出来只是噪音
            continue
        target = os.path.join(mp, TARGET_SUBDIR)
        have = 0
        if tag:
            img = os.path.join(target, tag, "image.img")
            if os.path.exists(img):
                have = os.path.getsize(img)
                existing = target
        need = max(0, need_total - have)
        targets.append({
            "dir": target, "mount": mp, "source": src, "fs": m["fs"],
            "disk": "/dev/" + rescue.parent_disk(src),
            "free_bytes": free, "need_bytes": need, "existing_bytes": have,
            "resumable": have > 0, "ok": m["rw"] and free >= need,
        })
    targets.sort(key=lambda t: (0 if t["ok"] else 1, -t["free_bytes"]))
    return {"device": dev, "capacity_bytes": cap, "need_bytes": need_total,
            "tag": tag, "targets": targets,
            "default": existing or next((t["dir"] for t in targets if t["ok"]), None),
            "fallback": RESCUE_DIR}


def _nearest_dir(path):
    """把待创建的目录回溯到最近的已存在祖先，用它算剩余空间。"""
    p = os.path.abspath(path)
    while p != "/" and not os.path.isdir(p):
        p = os.path.dirname(p)
    return p


def rescue_free(dirpath, dev=None):
    """某个落点当前的可用空间与还差多少，用于界面上的动态联动。"""
    probe = _nearest_dir(dirpath)
    try:
        free = rescue.free_bytes(probe)
    except OSError as e:
        return {"error": f"读不到 {probe} 的可用空间: {e}"}
    cap, tag = rescue_capacity(dev) if dev else (0, None)
    need_total = int(cap * rescue.SPACE_FACTOR_IMAGE)
    have = 0
    if tag:
        img = os.path.join(os.path.abspath(dirpath), tag, "image.img")
        if os.path.exists(img):
            have = os.path.getsize(img)
    need = max(0, need_total - have)
    return {"dir": os.path.abspath(dirpath), "probe": probe,
            "free_bytes": free, "need_bytes": need, "existing_bytes": have,
            "ok": free >= need}


def rescue_text(fn, ns):
    """调用 CLI 实现并收回它的 stdout，用作界面上的日志正文。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(ns)
    return buf.getvalue()


def rescue_image_job(ns, log):
    try:
        with contextlib.redirect_stdout(LogWriter(log)):
            rescue.cmd_image(ns)
    finally:
        rescue.CURRENT_EXEC["ex"] = None


def rescue_extract_job(ns, log):
    try:
        with contextlib.redirect_stdout(LogWriter(log)):
            rescue.cmd_extract(ns)
    finally:
        _hand_back(ns.to)


def _hand_back(path):
    """把提取结果的所有权交还给启动 UI 的普通用户。

    UI 以 sudo 运行，抢救出来的文件若留在 root 名下，用户要么读不到、
    要么删不掉——抢救等于白做。镜像目录仍保持 root 0700（那是证据），
    只把提取产物交还。
    """
    uid = os.environ.get("SUDO_UID")
    gid = os.environ.get("SUDO_GID") or uid
    if not uid or os.geteuid() != 0 or not os.path.isdir(path):
        return
    for base, _dirs, files in os.walk(path):
        for item in [base] + [os.path.join(base, f) for f in files]:
            try:
                os.chown(item, int(uid), int(gid))
            except OSError:
                pass


def required_phrase(names):
    dangerous = {"fsck-fix", "isolate-apply"}
    if dangerous.intersection(names):
        return "DESTROY"
    if any(ACTIONS[n].write for n in names):
        return "YES"
    return None


def run_repair_apply(a, ctx, names, log):
    lw = LogWriter(log)
    ex = Executor(apply=True, assume_yes=True, out=lambda s: lw.write(s), capture=True)
    with contextlib.redirect_stdout(lw):
        repair.run(a, ex, ctx, names)
    return {"actions": names}


def scan_paths(dev):
    """坏块/检查点文件路径；计划文件固定落在 plans/。

    早期 CLI 全盘扫描（117 段 / 3 小时）与分段检查点落在项目根目录。
    UI 沿用同一套文件，避免打开页面后误判为「未扫描」而重跑数小时。
    检查点内的分段文件名是相对路径，故 UI 需在项目根目录启动。
    """
    tag = isolation.device_tag(dev)
    bad_file = os.path.join(PLAN_DIR, "badblocks_" + tag + ".txt")
    plan_file = os.path.join(PLAN_DIR, "plan_" + tag + ".json")
    legacy = os.path.join(ROOT, "badblocks_" + tag + ".txt")
    if not os.path.exists(bad_file + ".checkpoint.json") and os.path.exists(legacy):
        bad_file = legacy
    return bad_file, plan_file


def scan_map(dev, bad_file, include_clusters=False, margin_mib=None,
             max_parts=None, bins=200):
    """从已完成分段汇总坏块 → 密度条带 / 分段状态 / 可选自动聚类边界。"""
    got = isolation.collect_scan_blocks(dev, bad_file)
    total = got["total"]
    if not total:
        return {"total": 0, "bins": [], "segments": [], "bad_count": 0,
                "accessible": got["accessible"]}
    bad = got["blocks"]
    # 分段文件只记录本次只读扫描新发现的坏块；主坏块文件保存 SMART 历史
    # UNC / extra-bad（同为 512B LBA）。两者合并才是完整已知坏点，
    # 否则会出现「117 段 100% 完成却显示 0 坏块」的误导。
    if os.path.exists(bad_file):
        bad = sorted(set(bad + isolation.read_bad_file(bad_file)))
    out = {
        "total": total,
        "bad_count": len(bad),
        "bins": cluster.density_bins(bad, total, bins),
        "segments": got["segments"],
        "accessible": got["accessible"],
    }
    if include_clusters:
        info = isolation.isolation_with_info(bad, total, margin_mib=margin_mib,
                                             max_parts=max_parts)
        out.update({
            "clusters": info["places"],
            "isolated": info["ranges"],
            "spans": info["spans"],
            "quality": info["quality"],
            "params": info["params"],
            "merges": info["merges"],
            "cluster_text": cluster.summary_text(info),
        })
    return out


def run_scan(dev, extra, log, restart=False, segment_gib=8, cancel=None,
             margin_mib=None, max_parts=None):
    lw = LogWriter(log)
    bad_file, plan_file = scan_paths(dev)
    lw.write(f"只读分段扫描 {dev}，结果写入 {bad_file}")
    lw.write(f"每段 {segment_gib} GiB；中断后重新点击扫描会从下一段继续。")
    blocks = isolation.scan_resumable(
        dev, bad_file, extra_bad=extra,
        segment=segment_gib * 1024 * 1024 * 2,
        cancel=cancel, out=lw.write, restart=restart)
    total = isolation.total_sectors(dev)
    info = isolation.isolation_with_info(blocks, total, margin_mib=margin_mib,
                                         max_parts=max_parts)
    isolated = [tuple(x) for x in info["ranges"]]
    spans = [tuple(x) for x in info["spans"]]
    if not spans:
        raise RuntimeError("没有足够大的连续好区，建议退役该盘")
    isolation.save_plan(dev, total, len(set(blocks)), isolated, spans, plan_file,
                        extra={"method": "auto-cluster",
                               "layout": {"source": "auto",
                                          "params": info["params"],
                                          "merges": info["merges"],
                                          "places": info["places"],
                                          "quality": info["quality"]}})
    lw.write(cluster.ascii_map(blocks, total, 64, isolated))
    lw.write(cluster.summary_text(info))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        isolation.show_plan(dev, total, len(set(blocks)), isolated, spans)
    lw.write(buf.getvalue())
    return {"plan_file": plan_file, "bad_count": len(set(blocks)),
            "isolated": len(isolated), "spans": len(spans),
            "method": "auto-cluster", "quality": info["quality"]}


def run_quick_scan(dev, extra, log, no_sample=False, cancel=None,
                   margin_mib=None, max_parts=None):
    lw = LogWriter(log)
    bad_file, plan_file = scan_paths(dev)
    quick_bad = bad_file.replace("badblocks_", "badblocks_quick_")
    quick_plan = plan_file.replace("plan_", "quick_plan_")
    r = isolation.quick_scan(dev, lbas=extra or None, bad_file=quick_bad,
                             no_sample=no_sample, cancel=cancel, out=lw.write)
    total = r["total"]
    info = isolation.isolation_with_info(r["blocks"], total, margin_mib=margin_mib,
                                         max_parts=max_parts)
    isolated = [tuple(x) for x in info["ranges"]]
    spans = [tuple(x) for x in info["spans"]]
    isolation.save_plan(
        dev, total, len(r["blocks"]), isolated, spans, quick_plan,
        extra={"coverage": "focus" if no_sample else "focus+sample",
               "covered_sectors": r["coverage"], "method": "auto-cluster",
               "layout": {"source": "auto", "params": info["params"],
                          "merges": info["merges"], "places": info["places"],
                          "quality": info["quality"]}})
    lw.write(cluster.ascii_map(r["blocks"], total, 64, isolated))
    lw.write(cluster.summary_text(info))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        isolation.show_plan(dev, total, len(r["blocks"]), isolated, spans)
    lw.write(buf.getvalue())
    lw.write("注意：快速方案未覆盖全盘，写入分区表前建议完成全盘分段扫描。")
    return {"plan_file": quick_plan, "bad_count": len(r["blocks"]),
            "covered_gib": round(r["coverage"] * 512 / 1024 ** 3, 2),
            "method": "auto-cluster", "quality": info["quality"]}


def run_plan_apply(dev, plan_file, log):
    lw = LogWriter(log)
    plan = isolation.load_plan(plan_file)
    ex = Executor(apply=True, assume_yes=True, out=lambda s: lw.write(s), capture=True)
    with contextlib.redirect_stdout(lw):
        isolation.apply(dev, plan, ex)
    return {"plan_file": plan_file}


def auto_layout(blocks, total, max_parts=None):
    """自动聚类布局，供 UI 可视化与预览共用同一份口径。"""
    limit = max(1, min(int(max_parts or isolation.MAX_PARTS), isolation.MAX_PARTS))
    auto = cluster.auto_isolation(blocks, total, max_parts=limit,
                                  margin=isolation.MARGIN,
                                  align=isolation.ALIGN,
                                  min_span=isolation.MIN_SPAN)
    return {
        "total": total,
        "bad_count": len(set(int(b) for b in (blocks or []))),
        "bad_lbas": sorted(set(int(b) for b in (blocks or []))),
        "isolated": [list(x) for x in auto["ranges"]],
        "spans": [list(x) for x in auto["spans"]],
        "places": auto["places"],
        "merges": auto["merges"],
        "params": auto["params"],
        "quality": auto["quality"],
        "uncovered": auto["uncovered"],
        "align": isolation.ALIGN,
        "min_span": isolation.MIN_SPAN,
        "margin": isolation.MARGIN,
        "max_parts": limit,
    }


def run_fix(dev, a, strategy, bad_file, plan_file, bb_file, block, label,
            log, extra=None, apply=True, fs=None, max_parts=None, custom=None):
    """产品级一键修复：自动聚类边界 → GPT → 按文件系统格式化。"""
    lw = LogWriter(log)
    ex = Executor(apply=apply, assume_yes=True, out=lambda s: lw.write(s), capture=True)
    RUNNING_EXEC["ex"] = ex
    try:
        return _run_fix(dev, a, strategy, bad_file, plan_file, bb_file, block,
                        label, lw, ex, extra=extra, apply=apply, fs=fs,
                        max_parts=max_parts, custom=custom)
    finally:
        RUNNING_EXEC["ex"] = None


def _run_fix(dev, a, strategy, bad_file, plan_file, bb_file, block, label,
             lw, ex, extra=None, apply=True, fs=None, max_parts=None,
             custom=None):
    """run_fix 的主体，独立出来便于统一登记/清理当前执行器。"""
    with contextlib.redirect_stdout(lw):
        blocks = isolation.read_bad_file(bad_file) if os.path.exists(bad_file) else []
        blocks = sorted(set(blocks + list(extra or []) +
                            [e.lba for e in a.snapshot.errors]))
        total = isolation.total_sectors(dev)
        plan = repair.build_fix_plan(
            dev, strategy, blocks, total, block_size=block, label=label,
            fs=fs or repair.DEFAULT_FS, max_parts=max_parts,
            custom_isolated=custom or None)
        repair.save_fix_plan(plan, plan_file)
        isolation.show_plan(dev, total, plan["bad_count"],
                            [tuple(x) for x in plan["isolated"]],
                            [tuple(x) for x in plan["spans"]])
        q = (plan.get("layout") or {}).get("quality") or {}
        lw.write(f"修复策略: {strategy} — {repair.STRATEGIES[strategy]}")
        lw.write(f"文件系统: {plan['filesystem']}　可用分区: {len(plan['spans'])} 个"
                 f"（上限 {plan['max_parts']}）　坏块表: "
                 f"{'导入' if plan['badblocks_table'] else '不适用'}")
        if q:
            lw.write(f"容量: 可用 {q.get('usable_gib')} GiB · "
                     f"浪费 {q.get('wasted_gib')} GiB（{q.get('wasted_pct')}%）"
                     f" · 自动收束 {q.get('merge_count')} 次")
        isolation.apply(dev, plan, ex, note_format=True)
        if not apply:
            mnt = mounted_devices(dev)
            if mnt:
                lw.write(f"提示: {dev} 当前挂载 {mnt}；以上仅为 DRY-RUN，"
                         "真正执行前必须先卸载，否则写盘阶段会被安全预检拒绝。")
        ex.run(["blockdev", "--rereadpt", dev], "刷新内核分区表", write=True)
        parts = repair.partition_list(dev, len(plan["spans"]))
        bad_for_mkfs = bb_file if plan["badblocks_table"] else None
        if bad_for_mkfs:
            if apply:
                vals = repair.write_badblocks_file(blocks, bb_file, 2048, block)
                lw.write(f"坏块表已生成: {bb_file}（{len(vals)} 块，分区内相对块号）")
            else:
                vals = repair.badblocks_to_fs_blocks(blocks, 2048, block)
                lw.write(f"将生成 {bb_file}（{len(vals)} 个 {block // 1024}K 坏块）")
        for i, part in enumerate(parts, 1):
            plabel = label if len(parts) == 1 else f"{label}{i:02d}"
            cmd = repair.mkfs_command(plan["filesystem"], part, block, plabel,
                                      bad_for_mkfs if i == 1 else None)
            ex.run(cmd, f"格式化 {part} 为 {plan['filesystem']}", write=True,
                   danger=True, phrase="FORMAT")
            check = repair.fsck_readonly_command(plan["filesystem"], part)
            if check:
                ex.run(check, f"只读检查 {part}")
        if apply:
            stamp = os.path.join(PLAN_DIR, ".fixed_" + isolation.device_tag(dev) + ".json")
            ident = devid.identity(dev)
            with open(stamp, "w") as f:
                json.dump({"at": datetime.datetime.now().isoformat(timespec="seconds"),
                           "device": dev, "uuid": ident["uuid"],
                           "serial": ident["serial"],
                           "filesystem": plan["filesystem"],
                           "strategy": strategy, "partitions": parts,
                           "bad_count": len(blocks),
                           "label": plan.get("label")}, f, ensure_ascii=False, indent=2)
    return {"plan_file": plan_file, "strategy": strategy,
            "filesystem": plan["filesystem"], "partitions": parts,
            "bad_count": len(blocks)}


def run_format(dev, fs, block, label, targets, log, apply=True):
    """只格式化现有分区（不动分区表）。用于"分区已建好，只想换文件系统"。

    与一键修复共用同一套 Executor / 确认词 / 只读校验，写盘入口不另开旁路。
    """
    lw = LogWriter(log)
    ex = Executor(apply=apply, assume_yes=True, out=lambda s: lw.write(s), capture=True)
    RUNNING_EXEC["ex"] = ex
    try:
        with contextlib.redirect_stdout(lw):
            info = repair.fs_info(fs)
            fs = info["name"]
            block = repair.validate_block_size(fs, block)
            label = repair.validate_label(fs, label)
            parts = [p for p in (targets or []) if p] or \
                [p["path"] for p in device_state(dev)["partitions"]]
            if not parts:
                die(f"{dev} 当前没有分区：请先用「一键修复」建立分区表")
            # 卷标后缀跟分区在盘内的序号走（两分区 → cold01 / cold02），
            # 这样单独格式化某一个分区时不会把卷标改成裸名，与一键修复保持一致。
            order = {p["path"]: i for i, p in enumerate(device_state(dev)["partitions"], 1)}
            many = len(order) > 1
            lw.write(f"格式化目标: {', '.join(parts)} → {fs}"
                     f"（块 {block}B，卷标 {label or '无'}）")
            if not info["badblocks"]:
                lw.write(f"说明: {fs} 没有坏块表机制，坏块只能靠分区软屏蔽；"
                         "格式化不会也无法标记坏块。")
            for part in parts:
                if not os.path.exists(part):
                    die(f"{part} 不存在")
                preflight(part, need_root=apply)
                idx = order.get(part, 1)
                plabel = f"{label}{idx:02d}" if (many and label) else label
                cmd = repair.mkfs_command(fs, part, block, plabel)
                ex.run(cmd, f"格式化 {part} 为 {fs}", write=True,
                       danger=True, phrase="FORMAT")
                check = repair.fsck_readonly_command(fs, part)
                if check:
                    ex.run(check, f"只读检查 {part}")
        return {"filesystem": fs, "partitions": parts, "block": block}
    finally:
        RUNNING_EXEC["ex"] = None


class Handler(BaseHTTPRequestHandler):
    server_version = "diskguardUI/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            with open(UI_FILE, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path == "/api/status":
            return self.send_json({"version": __version__, "root": os.geteuid() == 0,
                                   "time": datetime.datetime.now().isoformat(timespec="seconds")})
        if u.path == "/api/metrics":
            # 概览页轮询：CPU 使用率/温度 + 每块盘的空间/温度。全程只读，
            # 磁盘温度带 30 秒缓存，轮询不会反复唤醒休眠盘。
            dev = q.get("dev", [""])[0] or None
            try:
                return self.send_json(metrics.snapshot(dev))
            except Exception as e:
                return self.send_json({"error": f"指标采集失败: {e}"}, 500)
        if u.path == "/api/devices":
            return self.send_json({"devices": list_devices()})
        if u.path == "/api/device/state":
            dev = q.get("device", [""])[0]
            if not dev:
                return self.send_json({"error": "缺少 device"}, 400)
            return self.send_json(device_state(dev, q.get("id", [""])[0] or None))
        if u.path == "/api/assessments":
            return self.send_json({"assessments": list_assessments()})
        if u.path == "/api/job":
            job = JOBS.get(q.get("id", [""])[0])
            if not job:
                return self.send_json({"error": "任务不存在"}, 404)
            return self.send_json({"id": job.id, "kind": job.kind, "state": job.state,
                                   "log": job.log[-400:], "result": job.result,
                                   "error": job.error})
        if u.path == "/api/job/list":
            jobs = [{"id": j.id, "kind": j.kind, "state": j.state,
                     "log_lines": len(j.log), "error": j.error,
                     "created": datetime.datetime.fromtimestamp(
                         j.created).isoformat(timespec="seconds")}
                    for j in reversed(list(JOBS.jobs.values()))]
            return self.send_json({"jobs": jobs})
        if u.path == "/api/scan/status":
            dev = q.get("device", [""])[0]
            if not dev:
                return self.send_json({"error": "缺少 device"}, 400)
            bad_file, _ = scan_paths(dev)
            res = isolation.scan_status(dev, bad_file)
            res["map"] = scan_map(
                dev, bad_file,
                include_clusters=q.get("cluster", ["0"])[0] in ("1", "true", "True"),
                margin_mib=qint(q, "margin_mib", 0) or None,
                max_parts=max(1, qint(q, "max_parts", isolation.MAX_PARTS)))
            return self.send_json(res)
        if u.path == "/api/rescue/list":
            base = os.path.abspath(q.get("dir", [""])[0] or RESCUE_DIR)
            try:
                images = rescue.list_images(base)
            except Exception as e:
                return self.send_json({"error": f"读取镜像目录失败: {e}"}, 400)
            # 剩余空间按「用户选中的那个落点」算，不是全局默认目录。
            try:
                free = rescue.free_bytes(_nearest_dir(base))
            except Exception:
                free = 0
            return self.send_json({"root": RESCUE_DIR, "dir": base,
                                   "exists": os.path.isdir(base),
                                   "free_bytes": free, "images": images})
        if u.path == "/api/rescue/targets":
            dev = (q.get("dev", [""])[0] or "").strip()
            real, _allow = _rescue_source({"device": dev}) if dev else (None, False)
            if dev and real is None:
                return self.send_json({"error": "设备不合法"}, 400)
            try:
                return self.send_json(rescue_targets(real or ""))
            except Exception as e:
                return self.send_json({"error": f"枚举落点失败: {e}"}, 400)
        if u.path == "/api/rescue/free":
            dirp = (q.get("dir", [""])[0] or "").strip()
            if not dirp or not os.path.isabs(dirp):
                return self.send_json({"error": "目录不合法"}, 400)
            dev = (q.get("dev", [""])[0] or "").strip()
            real, _allow = _rescue_source({"device": dev}) if dev else (None, False)
            return self.send_json(rescue_free(dirp, real or None))
        if u.path == "/api/rescue/state":
            image = (q.get("image", [""])[0] or "").strip()
            if not image:
                return self.send_json({"error": "缺少 image"}, 400)
            if not rescue_image_ok(image):
                return self.send_json({"error": "镜像路径不合法"}, 400)
            try:
                return self.send_json(rescue.image_state(image))
            except rescue.RescueError as e:
                return self.send_json({"error": str(e), "code": e.err_code}, 400)
        if u.path == "/api/audit":
            n = int(q.get("n", ["50"])[0])
            if not os.path.exists(AUDIT_LOG):
                return self.send_json({"lines": []})
            with open(AUDIT_LOG) as f:
                lines = f.read().splitlines()
            return self.send_json({"lines": lines[-n:]})
        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            b = self.body()
        except Exception as e:
            return self.send_json({"error": str(e)}, 400)
        try:
            if u.path == "/api/assess":
                dev = b["device"]
                ident = devid.identity(dev)
                snap = capture(dev, datetime.datetime.now().isoformat(timespec="seconds"))
                # 基线自动取本盘上一条记录，用户不需要理解「基线」这个概念。
                # 归属按 uuid/序列号判定：换过插槽的盘仍能接上自己的历史。
                baseline_id = b.get("baseline")
                if not baseline_id:
                    for item in list_assessments():
                        level, _note = devid.match(
                            {"uuid": item.get("uuid"), "serial": item.get("serial"),
                             "device": item.get("device")}, ident)
                        if level in ("uuid", "serial", "wwn"):
                            baseline_id = item["id"]
                            break
                baseline = load_a(baseline_id).snapshot if baseline_id else None
                a = assess(snap, b.get("data_value", "rebuildable"), b.get("symptoms", []), baseline)
                aid = (datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-"
                       + devid.uuid_tag(ident["uuid"]))
                with open(os.path.join(ASSESS_DIR, aid + ".json"), "w") as f:
                    json.dump(a.to_dict(), f, ensure_ascii=False, indent=2)
                return self.send_json({"id": aid, "assessment": a.to_dict(), "report": render(a)})

            if u.path == "/api/plan":
                a = load_a(b["id"])
                return self.send_json({"verdict": a.verdict, "verdict_text": a.verdict_text,
                                       "trend": a.trend, "data_value": a.data_value,
                                       # 显示当前节点：记录里存的是采集那次的名字
                                       "device": (devid.resolve(getattr(a.snapshot, "uuid", ""))
                                                  or a.snapshot.device),
                                       "actions": [{"name": n, "desc": ACTIONS[n].desc,
                                                    "write": ACTIONS[n].write}
                                                   for n in repair.plan_for(a)]})

            if u.path == "/api/preview":
                a = load_a(b["id"])
                names = b.get("actions") or repair.plan_for(a)
                ctx = Context(target=b.get("target"), partition=b.get("partition"),
                              directory=b.get("directory"), checkfile=b.get("checkfile"),
                              bad_file=b.get("bad_file"), plan_file=b.get("plan_file"))
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    ex = Executor(apply=False)
                    repair.run(a, ex, ctx, names)
                return self.send_json({"text": buf.getvalue()})

            if u.path == "/api/job/repair":
                a = load_a(b["id"])
                names = b.get("actions") or repair.plan_for(a)
                phrase = required_phrase(names)
                if phrase and b.get("confirm") != phrase:
                    return self.send_json({"error": f"确认词不正确，应输入 {phrase}"}, 400)
                ctx = Context(target=b.get("target"), partition=b.get("partition"),
                              directory=b.get("directory"), checkfile=b.get("checkfile"),
                              bad_file=b.get("bad_file"), plan_file=b.get("plan_file"))
                job = JOBS.start("repair", lambda log: run_repair_apply(a, ctx, names, log))
                return self.send_json({"job": job.id})

            if u.path == "/api/job/scan":
                extra = [int(x) for x in b.get("extra", []) if str(x).isdigit()]
                cancel = threading.Event()
                opt = cluster_options(b)
                job = JOBS.start(
                    "scan",
                    lambda log: run_scan(b["device"], extra, log,
                                         restart=bool(b.get("restart")),
                                         segment_gib=int(b.get("segment_gib") or 8),
                                         cancel=cancel, **opt),
                    cancel=cancel)
                return self.send_json({"job": job.id})

            if u.path == "/api/scan/reset":
                if JOBS.current and JOBS.current.state == "running":
                    return self.send_json({"error": "请先停止扫描再重置"}, 400)
                if b.get("confirm") != "RESET":
                    return self.send_json({"error": "确认词不正确，应输入 RESET"}, 400)
                bad_file, _ = scan_paths(b["device"])
                return self.send_json({"removed": isolation.reset_scan(bad_file)})

            if u.path == "/api/job/quick-scan":
                extra = [int(x) for x in b.get("extra", []) if str(x).isdigit()]
                cancel = threading.Event()
                opt = cluster_options(b)
                job = JOBS.start(
                    "quick-scan",
                    lambda log: run_quick_scan(b["device"], extra, log,
                                               no_sample=bool(b.get("no_sample")),
                                               cancel=cancel, **opt),
                    cancel=cancel)
                return self.send_json({"job": job.id})

            if u.path == "/api/job/selftest":
                typ = b.get("type", "short")
                if typ not in ("short", "long"):
                    return self.send_json({"error": "type 只能是 short 或 long"}, 400)
                cmd = ["smartctl"]
                if b.get("device_type"):
                    cmd += ["-d", str(b["device_type"])]
                cmd += ["-t", typ, b["device"]]
                try:
                    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, timeout=30)
                except subprocess.TimeoutExpired:
                    return self.send_json({"error": "smartctl 超时，设备可能正忙"}, 400)
                if p.returncode:
                    return self.send_json({"error": (p.stderr or p.stdout).strip()}, 400)
                return self.send_json({"text": p.stdout.strip() +
                                       "\n\n稍后用 smartctl -l selftest <设备> 查看结果"})

            if u.path == "/api/assessments/detail":
                aid = str(b.get("id") or "").strip()
                if not aid:
                    return self.send_json({"error": "缺少记录 id"}, 400)
                try:
                    return self.send_json(assessment_detail(aid))
                except Exception as e:
                    return self.send_json(
                        {"error": f"读取记录失败: {e.__class__.__name__}"}, 404)

            if u.path == "/api/assessments/delete":
                ids = b.get("ids")
                if ids is None:
                    ids = [b.get("id")] if b.get("id") else []
                if isinstance(ids, str):
                    ids = [ids]
                if not isinstance(ids, list) or not ids:
                    return self.send_json({"error": "缺少要删除的记录 id"}, 400)
                if len(ids) > 200:
                    return self.send_json({"error": "单次最多删除 200 条"}, 400)
                return self.send_json(delete_assessments(ids))

            if u.path in ("/api/mount", "/api/umount"):
                part = (b.get("part") or "").strip()
                if not re.match(r"^/dev/[A-Za-z0-9._-]+$", part) or not os.path.exists(part):
                    return self.send_json({"error": f"分区不存在: {part}"}, 400)
                cur = part_info(part)
                if not cur:
                    return self.send_json({"error": f"{part} 不是可用的分区"}, 400)
                if _system_partition(part):
                    return self.send_json(
                        {"error": f"{part} 是系统在用分区（根/boot/swap），拒绝挂载或卸载"}, 400)
                if u.path == "/api/umount":
                    if not cur["mountpoint"]:
                        return self.send_json({"error": f"{part} 未挂载"}, 400)
                    ex = Executor(apply=True, assume_yes=True)
                    try:
                        ex.run(["umount", part], f"卸载 {part}", write=True)
                    except SystemExit as e:
                        return self.send_json({"error": str(e)}, 400)
                    return self.send_json({"ok": True, "unmounted": part})
                if cur["mountpoint"]:
                    return self.send_json(
                        {"error": f"{part} 已挂载在 {cur['mountpoint']}"}, 400)
                fstype = cur["fstype"] or repair.fs_type(part)
                if not fstype:
                    return self.send_json(
                        {"error": f"{part} 没有文件系统签名，无法挂载（请先完成格式化）"}, 400)
                name = (cur["label"] or cur["name"]).strip()
                name = re.sub(r"[^A-Za-z0-9._-]", "", name) or cur["name"]
                target = os.path.join("/mnt", name)
                # ntfs 优先内核 ntfs3（需先加载模块），失败再退回 ntfs-3g 助手；
                # 其他文件系统交给 mount 按 blkid 结果自动选驱动。
                attempts = []
                if fstype == "ntfs":
                    attempts.append(["sh", "-c",
                                     f"modprobe ntfs3 2>/dev/null; mkdir -p {target} "
                                     f"&& mount -t ntfs3 {part} {target}"])
                    attempts.append(["sh", "-c",
                                     f"mkdir -p {target} && mount {part} {target}"])
                else:
                    attempts.append(["sh", "-c",
                                     f"mkdir -p {target} && mount {part} {target}"])
                err = ""
                for cmd in attempts:
                    ex = Executor(apply=True, assume_yes=True, capture=True)
                    try:
                        ex.run(cmd, f"挂载 {part} → {target}", write=True)
                        return self.send_json({"ok": True, "mountpoint": target})
                    except SystemExit as e:
                        lines = (ex.last or str(e)).strip().splitlines()
                        err = lines[-1] if lines else "未知原因"
                return self.send_json(
                    {"error": f"挂载失败：{err}"}, 400)

            # ---------------------------------------------------------- 数据抢救
            if u.path == "/api/rescue/preview":
                dev, allow_file = _rescue_source(b)
                if dev is None:
                    return self.send_json({"error": _source_missing_msg(b)}, 400)
                ns = rescue_args(dev=dev, to=os.path.abspath(b.get("to") or RESCUE_DIR),
                                 restart=bool(b.get("restart")), apply=False,
                                 allow_file_source=allow_file)
                try:
                    return self.send_json({"text": rescue_text(rescue.cmd_image, ns)})
                except rescue.RescueError as e:
                    return self.send_json({"error": str(e), "code": e.err_code}, 400)

            if u.path == "/api/job/rescue-image":
                dev, allow_file = _rescue_source(b)
                if dev is None:
                    return self.send_json({"error": _source_missing_msg(b)}, 400)
                to = os.path.abspath(b.get("to") or RESCUE_DIR)
                # 目标盘由用户指定（可能是另一块大盘），合法性交给 check_target：
                # 它会拒绝写回源盘、写系统盘、空间不足。
                if to == "/" or len(to.strip("/").split("/")) < 2:
                    return self.send_json({"error": f"镜像目录不合法: {to}"}, 400)
                ns = rescue_args(dev=dev, to=to, apply=True, yes=True, stream=True,
                                 restart=bool(b.get("restart")),
                                 allow_file_source=allow_file,
                                 bad_file=b.get("bad_file") or None)
                try:
                    job = JOBS.start("rescue-image",
                                     lambda log: rescue_image_job(ns, log))
                except RuntimeError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"job": job.id})

            if u.path in ("/api/rescue/mount", "/api/rescue/umount"):
                image = (b.get("image") or "").strip()
                if not image or not rescue_image_ok(image):
                    return self.send_json({"error": "镜像路径不合法"}, 400)
                try:
                    if u.path == "/api/rescue/umount":
                        text = rescue_text(rescue.cmd_umount,
                                           rescue_args(target=image))
                        return self.send_json({"ok": True, "text": text})
                    part = b.get("part")
                    ns = rescue_args(image=image,
                                     part=int(part) if part not in (None, "") else None)
                    text = rescue_text(rescue.cmd_mount, ns)
                    rec = rescue.load_mounts(rescue.resolve_image(image)) or {}
                    return self.send_json({"ok": True, "text": text,
                                           "mountpoint": rec.get("mountpoint"),
                                           "loop": rec.get("loop"),
                                           "fstype": rec.get("fstype")})
                except rescue.RescueError as e:
                    return self.send_json({"error": str(e), "code": e.err_code}, 400)
                except SystemExit as e:
                    return self.send_json({"error": str(e)}, 400)

            if u.path == "/api/rescue/inspect":
                image = (b.get("image") or "").strip()
                if not image or not rescue_image_ok(image):
                    return self.send_json({"error": "镜像路径不合法"}, 400)
                part = b.get("part")
                ns = rescue_args(image=image, head=int(b.get("head") or 40),
                                 max_files=int(b.get("max_files") or 0),
                                 part=int(part) if part not in (None, "") else None)
                try:
                    text = rescue_text(rescue.cmd_inspect, ns)
                except rescue.RescueError as e:
                    return self.send_json({"error": str(e), "code": e.err_code}, 400)
                except SystemExit as e:
                    return self.send_json({"error": str(e)}, 400)
                st = rescue.image_state(image)
                return self.send_json({"ok": True, "text": text,
                                       "manifest": st.get("manifest")})

            if u.path == "/api/job/rescue-extract":
                image = (b.get("image") or "").strip()
                if not image or not rescue_image_ok(image):
                    return self.send_json({"error": "镜像路径不合法"}, 400)
                img = rescue.resolve_image(image)
                mp = rescue.sidecar(img, "manifest.json")
                if not os.path.exists(mp):
                    return self.send_json(
                        {"error": "还没有文件清单：先点「查看清单」生成"}, 400)
                to = os.path.abspath(b.get("to") or
                                     os.path.join(os.path.dirname(img), "extracted"))
                ns = rescue_args(image=img, manifest=mp, to=to, apply=True,
                                 exts=b.get("exts") or list(rescue.DEFAULT_EXTS),
                                 include_large=b.get("include_large") or [],
                                 max_size_mib=int(b.get("max_size_mib") or 512))
                try:
                    job = JOBS.start("rescue-extract",
                                     lambda log: rescue_extract_job(ns, log))
                except RuntimeError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"job": job.id, "to": to})

            if u.path == "/api/rescue/report":
                image = (b.get("image") or "").strip()
                if not image or not rescue_image_ok(image):
                    return self.send_json({"error": "镜像路径不合法"}, 400)
                img = rescue.resolve_image(image)
                out = rescue.sidecar(img, "report.md")
                try:
                    text = rescue_text(rescue.cmd_report,
                                       rescue_args(image=img, out=out, json=None))
                except rescue.RescueError as e:
                    return self.send_json({"error": str(e), "code": e.err_code}, 400)
                report = ""
                if os.path.exists(out):
                    with open(out) as f:
                        report = f.read()
                st = rescue.image_state(img)
                return self.send_json({"ok": True, "path": out, "text": text,
                                       "report": report,
                                       "recommend": st.get("recommend")})

            if u.path == "/api/job/cancel":
                job = JOBS.current
                if not job or job.state != "running":
                    return self.send_json({"error": "当前没有运行中的任务"}, 400)
                if getattr(job, "cancel", None) is not None:
                    job.cancel.set()
                ex = RUNNING_EXEC.get("ex") or rescue.CURRENT_EXEC.get("ex")
                killed = bool(ex and ex.terminate())
                return self.send_json({"job": job.id, "cancel_requested": True,
                                       "killed_process": killed})

            if u.path == "/api/layout":
                # 评估 ID 可选：只做过扫描的用户也应能看到分区/坏块布局。
                # 修复预览与执行仍强制要求评估（SMART 历史 LBA 是计划来源之一）。
                aid = (b.get("id") or "").strip()
                dev = b["device"]
                max_parts = int(b.get("max_parts") or isolation.MAX_PARTS)
                bad_file, _ = scan_paths(dev)
                blocks = isolation.read_bad_file(bad_file) if os.path.exists(bad_file) else []
                if aid:
                    a_lay = load_a(aid)
                    check_assessment_device(a_lay, dev)
                    blocks = blocks + [e.lba for e in a_lay.snapshot.errors]
                blocks = sorted(set(blocks))
                total = isolation.total_sectors(dev)
                lay = auto_layout(blocks, total, max_parts)
                lay["filesystems"] = [
                    {"id": k, "desc": v["desc"], "badblocks": v["badblocks"],
                     "min_mib": v["min_mib"], "label_max": v["label_max"],
                     "blocks": v["blocks"], "block_note": v["block_note"],
                     "strategies": list(repair.strategies_for(k))}
                    for k, v in repair.FILESYSTEMS.items()
                ]
                lay["mounted"] = mounted_devices(dev)
                lay["assessment"] = aid or None
                return self.send_json(lay)

            if u.path in ("/api/fix/preview", "/api/job/fix"):
                aid = (b.get("id") or "").strip()
                if not aid:
                    return self.send_json({
                        "error": "请先选择评估 ID（或在“磁盘评估”面板重新生成一次）"}, 400)
                a = load_a(aid)
                dev = b["device"]
                check_assessment_device(a, dev)
                fs = (b.get("fs") or repair.DEFAULT_FS).strip().lower()
                if fs not in repair.FILESYSTEMS:
                    return self.send_json(
                        {"error": f"不支持的文件系统 {fs}"
                                  f"（可选 {', '.join(repair.FILESYSTEMS)}）"}, 400)
                strategy = b.get("strategy") or "isolate"
                if strategy not in repair.strategies_for(fs):
                    return self.send_json(
                        {"error": f"文件系统 {fs} 不支持策略 {strategy}"
                                  f"（可用 {', '.join(repair.strategies_for(fs))}）"}, 400)
                block = int(b.get("block") or 4096)
                label = b.get("label") or "cold"
                max_parts = int(b.get("max_parts") or isolation.MAX_PARTS)
                extra = [int(x) for x in b.get("extra", []) if str(x).isdigit()]
                custom = []
                for r in b.get("custom_isolated") or []:
                    try:
                        custom.append([int(r[0]), int(r[1])])
                    except (TypeError, IndexError, ValueError):
                        return self.send_json(
                            {"error": f"屏蔽区格式错误: {r}（应为 [start, end]）"}, 400)
                bad_file, _ = scan_paths(dev)
                tag = isolation.device_tag(dev)
                plan_file = os.path.join(PLAN_DIR, f"fix_plan_{tag}.json")
                bb_file = os.path.join(
                    PLAN_DIR, f"badblocks_{block // 512}relative_{tag}.txt")
                if u.path == "/api/fix/preview":
                    buf = io.StringIO()
                    result = run_fix(dev, a, strategy, bad_file, plan_file, bb_file,
                                     block, label, lambda s: buf.write(str(s) + "\n"),
                                     extra=extra, apply=False, fs=fs,
                                     max_parts=max_parts, custom=custom or None)
                    return self.send_json({"text": buf.getvalue(), "result": result})
                # 门禁三件套：前置条件全绿 + 勾选「已备份」+ 手动输入设备名（如 sdb）。
                # 比记忆 FORMAT/DESTROY 更抗误操作；旧 phrase 保留以兼容脚本调用。
                dev_name = os.path.basename(dev)
                confirm_text = str(b.get("confirm") or "").strip()
                legacy = "DESTROY" if strategy == "isolate" else "FORMAT"
                if confirm_text not in (dev_name, legacy):
                    return self.send_json(
                        {"error": f"确认失败：请手动输入设备名 {dev_name}（不接受空值或记忆式确认词）"}, 400)
                if b.get("backed_up") is not True:
                    return self.send_json({"error": "确认失败：请先勾选「我已备份」"}, 400)
                st = device_state(dev, b.get("id"))
                if not st["ready"]:
                    blocked = [g["label"] for g in st["gates"]
                               if not g["ok"] and g["code"] != "scan"]
                    return self.send_json(
                        {"error": "前置条件未满足：" + "、".join(blocked)}, 400)
                job = JOBS.start(
                    "fix",
                    lambda log: run_fix(dev, a, strategy, bad_file, plan_file,
                                        bb_file, block, label, log,
                                        extra=extra, apply=True, fs=fs,
                                        max_parts=max_parts,
                                        custom=custom or None))
                return self.send_json({"job": job.id})

            if u.path in ("/api/format/preview", "/api/job/format"):
                # 「只格式化」通道：分区表不动，只对现有分区重做文件系统。
                # 适用于"分区已经建好、只想换文件系统 / 格式化失败要重来"。
                dev = b["device"]
                fs = (b.get("fs") or repair.DEFAULT_FS).strip().lower()
                if fs not in repair.FILESYSTEMS:
                    return self.send_json(
                        {"error": f"不支持的文件系统 {fs}"
                                  f"（可选 {', '.join(repair.FILESYSTEMS)}）"}, 400)
                block = int(b.get("block") or 4096)
                label = (b.get("label") or "cold").strip()
                targets = [t for t in (b.get("parts") or []) if isinstance(t, str) and t]
                if u.path == "/api/format/preview":
                    buf = io.StringIO()
                    try:
                        result = run_format(dev, fs, block, label, targets,
                                            lambda s: buf.write(str(s) + "\n"),
                                            apply=False)
                    except SystemExit as e:
                        return self.send_json({"error": str(e)}, 400)
                    return self.send_json({"text": buf.getvalue(), "result": result})
                dev_name = os.path.basename(dev)
                if b.get("backed_up") is not True:
                    return self.send_json({"error": "确认失败：请先勾选「我已备份」"}, 400)
                if str(b.get("confirm") or "").strip() != dev_name:
                    return self.send_json(
                        {"error": f"确认失败：请手动输入设备名 {dev_name}"}, 400)
                job = JOBS.start(
                    "format",
                    lambda log: run_format(dev, fs, block, label, targets, log,
                                           apply=True))
                return self.send_json({"job": job.id})

            if u.path == "/api/job/plan-apply":
                # 旧版扫描面板的写盘入口。UI 已收敛到「一键修复」，但接口
                # 保留给脚本用；门禁补齐：已备份 + 设备名确认，避免绕过修复面板。
                dev = b["device"]
                dev_name = os.path.basename(dev)
                if b.get("backed_up") is not True:
                    return self.send_json({"error": "确认失败：请先勾选「我已备份」"}, 400)
                if str(b.get("confirm") or "").strip() not in (dev_name, "DESTROY"):
                    return self.send_json(
                        {"error": f"确认失败：请手动输入设备名 {dev_name}"}, 400)
                job = JOBS.start("plan-apply",
                                 lambda log: run_plan_apply(dev, b["plan_file"], log))
                return self.send_json({"job": job.id})

            return self.send_json({"error": "not found"}, 404)
        except SystemExit as e:
            # die() 抛 SystemExit（BaseException），Exception 捕获不到；
            # 过去会让 HTTP 连接直接断开，前端只看到「空响应」。
            return self.send_json({"error": "预检失败: " + str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": str(e)}, 400)


def ui_processes(port=None):
    """列出本脚本的 UI 进程。

    通过 /proc 读取 cmdline 匹配 diskguard_ui.py，避免依赖 pgrep。
    只认「python 解释器 + 脚本」这种真实实例，排除 sudo 父进程与
    命令行里恰好包含脚本名的 bash 包装进程（否则会误杀自己的父 shell）。
    指定 port 时只返回该端口上的实例；自身进程与带 --stop 的进程会被排除。
    """
    found = []
    me = os.getpid()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                parts = [p.decode("utf-8", "replace") for p in f.read().split(b"\0") if p]
        except OSError:
            continue
        if len(parts) < 2:
            continue
        if os.path.basename(parts[0]) not in ("python", "python3", "python3.12", "python3.13"):
            continue
        if not parts[1].endswith("diskguard_ui.py"):
            continue
        if "--stop" in parts:
            continue
        proc_port = None
        for i, a in enumerate(parts):
            if a == "--port" and i + 1 < len(parts):
                proc_port = parts[i + 1]
            elif a.startswith("--port="):
                proc_port = a.split("=", 1)[1]
        if port is not None and str(port) != str(proc_port or 8765):
            continue
        found.append((pid, proc_port or "8765", " ".join(parts)))
    return sorted(found)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_ui(port, timeout=8.0):
    """停止监听指定端口的 UI 实例：先 SIGTERM，超时再 SIGKILL。"""
    targets = ui_processes(port)
    if not targets:
        print(f"[stop] 端口 {port} 上未发现 diskguard UI 进程，无需停止")
        return 0
    for pid, _p, cmd in targets:
        print(f"[stop] SIGTERM pid={pid}  {cmd[:110]}")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            print(f"[stop] 权限不足，无法停止 pid={pid}（请用 sudo 运行本命令）")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not any(_alive(pid) for pid, _p, _c in targets):
            break
        time.sleep(0.2)
    for pid, _p, cmd in targets:
        if _alive(pid):
            print(f"[stop] 未在 {timeout:.0f}s 内退出，SIGKILL pid={pid}")
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    time.sleep(0.3)
    left = ui_processes(port)
    if left:
        print(f"[stop] 警告：仍有 {len(left)} 个进程存活: {[p for p, _x, _c in left]}")
        return 1
    print(f"[stop] 端口 {port} 已释放，共停止 {len(targets)} 个进程")
    return 0


def main():
    ap = argparse.ArgumentParser(description="diskguard 本地 Web UI")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--stop", action="store_true",
                    help="停止监听该端口的 UI 实例（root 进程需 sudo 运行）")
    ap.add_argument("--stop-timeout", type=float, default=8.0,
                    help="SIGTERM 后等待退出的秒数，超时改用 SIGKILL")
    args = ap.parse_args()
    # 检查点内保存的分段文件名是相对路径，统一工作目录，
    # 保证从任意目录启动都能复用已完成的分段扫描结果。
    os.chdir(ROOT)
    if args.stop:
        raise SystemExit(stop_ui(args.port, args.stop_timeout))
    print(f"diskguard UI: http://{args.host}:{args.port}")
    print(f"工作目录: {os.getcwd()}（检查点分段文件按相对路径解析）")
    print("仅监听本机。涉及设备访问时请用 sudo 启动。")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
