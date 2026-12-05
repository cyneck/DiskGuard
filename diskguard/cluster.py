"""一维坏块聚类（单链接 DBSCAN）与自动隔离边界。

设计原则：
- 只在扫描结果出来后参与“隔离边界”决策，不参与、不干扰扫描过程；
- 纯标准库实现，无 sklearn/numpy 依赖，换环境可直接跑；
- 坏块在 LBA 上天然是一维有序数据，DBSCAN 不需要预设簇数。

产品口径（不再向用户暴露参数）：
- eps 内置 8 MiB：相邻坏点间隔小于它视为同一片损伤；
- 所有坏点（含孤立点）都必须落进软屏蔽区，绝不留可分配区里的坏块；
- 可用分区数有硬上限（默认最多 2 个），由 `auto_isolation` 自动收束：
  分区数超标时反复合并“间隔最小”的相邻隔离段，即新增浪费最少的那一对。
"""

import math
from bisect import bisect_left, bisect_right

SECTORS_PER_MIB = 1024 * 2                  # 512B 扇区：1 MiB = 2048 扇区
SECTORS_PER_GIB = SECTORS_PER_MIB * 1024
DEFAULT_EPS_SECTORS = 8 * SECTORS_PER_MIB   # 相邻坏点间隔 <= 8 MiB 视为同一簇
DEFAULT_MIN_SAMPLES = 2                     # 单独调用 dbscan_1d 时的默认值
DEFAULT_ALIGN = 2048                        # 1 MiB
DEFAULT_MARGIN = 16384                      # 8 MiB 安全边距
DEFAULT_MIN_SPAN = 32768                    # 小于 16 MiB 的好区不建分区
DEFAULT_MAX_PARTS = 2                       # 可用分区数硬上限
MAP_CHARS = " .-=+@"                        # 密度 0..4 对应字符


def dbscan_1d(points, eps=DEFAULT_EPS_SECTORS, min_samples=DEFAULT_MIN_SAMPLES):
    """一维 DBSCAN。返回 (clusters, noise)，cluster 为已排序的 LBA 列表。

    用排序 + 二分查找邻居范围，避免 O(n^2) 全量两两比较。
    """
    pts = sorted(set(int(p) for p in points))
    if not pts:
        return [], []
    eps = max(1, int(eps))
    min_samples = max(1, int(min_samples))
    n = len(pts)

    def neighbors(i):
        return (bisect_left(pts, pts[i] - eps),
                bisect_right(pts, pts[i] + eps))

    labels = [-1] * n            # -1 未访问，-2 噪声，>=0 簇号
    clusters = []
    cid = 0
    for i in range(n):
        if labels[i] != -1:
            continue
        lo, hi = neighbors(i)
        if hi - lo < min_samples:
            labels[i] = -2
            continue
        labels[i] = cid
        members = [i]
        queue = list(range(lo, hi))
        qi = 0
        while qi < len(queue):
            j = queue[qi]
            qi += 1
            if labels[j] == -2:
                labels[j] = cid          # 噪声点被拉回为边界点
                members.append(j)
                continue
            if labels[j] != -1:
                continue
            labels[j] = cid
            members.append(j)
            jlo, jhi = neighbors(j)
            if jhi - jlo >= min_samples:
                queue.extend(range(jlo, jhi))
        clusters.append([pts[k] for k in members])
        cid += 1
    noise = [pts[i] for i, l in enumerate(labels) if l == -2]
    return clusters, noise


def _align_range(s, e, total, margin, align):
    # 起点不强制从 1 MiB 开始：最前 1 MiB 里的坏点也必须被隔离。
    # 分区仍由 good_spans() 从 1 MiB 起建，GPT 区域不会因此被写数据。
    s = max(0, s - margin)
    e = min(total - 1, e + margin)
    if e < s:
        return None
    # 对齐后必须再钳一次：末端的 ceil 可能越过盘尾，产生
    # “隔离区超出总扇区数”的假区间（会让 spans_for 少算最后一段）。
    s2 = max(0, s // align * align)
    e2 = min(total - 1, (e // align + 1) * align - 1)
    if e2 <= s2:
        return None
    return (s2, e2)


def merge_ranges(ranges):
    out = []
    for s, e in sorted(ranges):
        if e < s:
            continue
        if out and s <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [tuple(x) for x in out]


def cluster_isolation(points, total, eps=DEFAULT_EPS_SECTORS,
                      min_samples=DEFAULT_MIN_SAMPLES, margin=DEFAULT_MARGIN,
                      align=DEFAULT_ALIGN):
    """按簇生成隔离区间。孤立噪声点单独加同款安全边距，绝不留 unprotected 坏点。

    返回 dict: ranges / clusters / noise / params
    """
    clusters, noise = dbscan_1d(points, eps, min_samples)
    ranges = []
    meta = []
    for idx, c in enumerate(clusters, 1):
        r = _align_range(c[0], c[-1], total, margin, align)
        if not r:
            continue
        ranges.append(r)
        meta.append({
            "id": idx, "kind": "cluster", "start": c[0], "end": c[-1],
            "count": len(c), "span_sectors": c[-1] - c[0] + 1,
            "iso_start": r[0], "iso_end": r[1],
        })
    offset = len(meta)
    for i, b in enumerate(noise, offset + 1):
        r = _align_range(b, b, total, margin, align)
        if not r:
            continue
        ranges.append(r)
        meta.append({
            "id": i, "kind": "noise", "start": b, "end": b,
            "count": 1, "span_sectors": 1,
            "iso_start": r[0], "iso_end": r[1],
        })
    return {
        "ranges": merge_ranges(ranges),
        "clusters": meta,
        "noise": noise,
        "params": {"eps_mib": round(eps / SECTORS_PER_MIB, 2),
                   "min_samples": min_samples,
                   "margin_mib": round(margin / SECTORS_PER_MIB, 2)},
    }


def spans_for(ranges, total, align=DEFAULT_ALIGN, min_span=DEFAULT_MIN_SPAN):
    """由隔离段反推可用分区（1 MiB 对齐，过小的好区不建分区）。

    与 isolation.good_spans 同口径，抽到本模块是为了让自动收束能在
    聚类侧独立判断“当前分区数是否超标”，不必反向依赖 isolation。
    """
    spans = []
    cur, end = align, total - align - 1
    for s, e in ranges:
        if s > cur:
            spans.append((cur, s - 1))
        cur = max(cur, e + 1)
    if cur <= end:
        spans.append((cur, end))
    return [(s, e) for s, e in spans if e - s + 1 >= min_span]


def uncovered_blocks(blocks, ranges):
    """返回没有被任何隔离段覆盖的坏块。用于强制校验“坏块全部进软屏蔽区”。"""
    out = []
    for b in sorted(set(int(x) for x in (blocks or []))):
        if not any(s <= b <= e for s, e in ranges):
            out.append(b)
    return out


def auto_isolation(blocks, total, max_parts=DEFAULT_MAX_PARTS,
                   margin=DEFAULT_MARGIN, align=DEFAULT_ALIGN,
                   min_span=DEFAULT_MIN_SPAN, eps=DEFAULT_EPS_SECTORS):
    """自动聚类并收敛到最多 max_parts 个可用分区。无需用户填写任何参数。

    第一步（聚类）：单链接 DBSCAN（min_samples=1），间隔 <= eps 的坏点连成
    同一簇；每个簇与每个孤立点都加同样的安全边距。min_samples=1 使“噪声点”
    不存在——孤立坏块自成一簇并单独隔离，保证坏块不会漏在可分配区里。

    第二步（收束）：可用分区数超过 max_parts 时，反复选“间隔最小”的相邻
    隔离段合并（新增浪费最少），每轮减少一个隔离段。单段时必然满足约束，
    因此循环一定终止，且不会为了凑分区数而牺牲更多容量。

    返回 dict：
      ranges / spans / places / merges / params / quality / uncovered
    """
    pts = sorted(set(int(b) for b in (blocks or [])))
    base_params = {
        "auto": True,
        "eps_mib": round(eps / SECTORS_PER_MIB, 2),
        "margin_mib": round(margin / SECTORS_PER_MIB, 2),
        "align_mib": round(align / SECTORS_PER_MIB, 2),
        "min_span_mib": round(min_span / SECTORS_PER_MIB, 2),
        "max_parts": max_parts,
    }

    if not total:
        return {"ranges": [], "spans": [], "places": [], "merges": [],
                "params": base_params, "uncovered": [],
                "quality": {"partition_count": 0, "isolated_gib": 0.0,
                            "usable_gib": 0.0, "wasted_gib": 0.0,
                            "wasted_pct": 0.0, "merge_count": 0}}

    if not pts:
        spans = [(align, total - align - 1)]
        usable = sum(e - s + 1 for s, e in spans)
        return {"ranges": [], "spans": spans, "places": [], "merges": [],
                "params": base_params, "uncovered": [],
                "quality": {"partition_count": len(spans),
                            "isolated_gib": 0.0,
                            "usable_gib": round(usable / SECTORS_PER_GIB, 3),
                            "wasted_gib": round((total - usable) / SECTORS_PER_GIB, 3),
                            "wasted_pct": round((total - usable) / total * 100, 2),
                            "merge_count": 0}}

    clusters, _noise = dbscan_1d(pts, eps=eps, min_samples=1)
    ranges = []
    for c in clusters:
        r = _align_range(c[0], c[-1], total, margin, align)
        if r:
            ranges.append(list(r))
    ranges = [list(x) for x in merge_ranges(ranges)]

    merges = []
    while True:
        spans = spans_for(ranges, total, align, min_span)
        if len(spans) <= max_parts:
            break
        if len(ranges) > 1:
            best = min(range(len(ranges) - 1),
                       key=lambda k: (ranges[k + 1][0] - ranges[k][1], k))
            gap = ranges[best + 1][0] - ranges[best][1] - 1
            merges.append({
                "kind": "merge",
                "index": best + 1,
                "gap_sectors": int(gap),
                "gap_mib": round(gap / SECTORS_PER_MIB, 2),
                "merged_from": [list(ranges[best]), list(ranges[best + 1])],
            })
            ranges[best] = [ranges[best][0], ranges[best + 1][1]]
            del ranges[best + 1]
            continue
        # 只剩一段却仍超出分区上限：只能把屏蔽区延伸到盘首或盘尾，
        # 牺牲其中一侧的好区。选牺牲更小的一侧。
        s, e = ranges[0]
        span_start, span_end = align, total - align - 1
        front = s - span_start
        back = span_end - e
        if front <= 0 and back <= 0:
            break
        if front <= back and front > 0:
            ranges[0] = [span_start, e]
            merges.append({"kind": "extend_front", "absorbed_sectors": int(front)})
        elif back > 0:
            ranges[0] = [s, span_end]
            merges.append({"kind": "extend_back", "absorbed_sectors": int(back)})
        else:
            break
        if len(spans_for(ranges, total, align, min_span)) >= len(spans):
            break

    spans = spans_for(ranges, total, align, min_span)
    ranges = [tuple(x) for x in ranges]
    spans = [tuple(x) for x in spans]

    places = []
    for i, (s, e) in enumerate(ranges, 1):
        inside = [b for b in pts if s <= b <= e]
        places.append({
            "id": i,
            "start": s,
            "end": e,
            "bad_count": len(inside),
            "first_bad": inside[0] if inside else None,
            "last_bad": inside[-1] if inside else None,
            "gib": round((e - s + 1) / SECTORS_PER_GIB, 3),
        })

    usable = sum(e - s + 1 for s, e in spans)
    isolated = sum(e - s + 1 for s, e in ranges)
    return {
        "ranges": ranges,
        "spans": spans,
        "places": places,
        "merges": merges,
        "params": base_params,
        "uncovered": uncovered_blocks(pts, ranges),
        "quality": {
            "partition_count": len(spans),
            "isolated_gib": round(isolated / SECTORS_PER_GIB, 3),
            "usable_gib": round(usable / SECTORS_PER_GIB, 3),
            "wasted_gib": round((total - usable) / SECTORS_PER_GIB, 3),
            "wasted_pct": round((total - usable) / total * 100, 2),
            "merge_count": len(merges),
        },
    }


def density_bins(points, total, bins=200):
    """把全盘切成 bins 个密度桶，供 UI 画条带。"""
    if not total or bins <= 0:
        return []
    bins = min(bins, max(1, total))
    size = math.ceil(total / bins)
    counts = [0] * bins
    for p in points:
        i = min(bins - 1, max(0, int(p) // size))
        counts[i] += 1
    peak = max(counts) or 1
    out = []
    for i, c in enumerate(counts):
        if c == 0:
            level = 0
        else:
            level = min(4, 1 + int(3 * math.sqrt(c / peak)))
        out.append({"s": i * size, "e": min(total - 1, (i + 1) * size - 1),
                    "count": c, "level": level})
    return out


def ascii_map(points, total, bins=64, isolated=None):
    """CLI 用的 ASCII 密度图；isolated 为隔离区间，用 ^ 标记。"""
    if not total:
        return "（容量未知，无法绘图）"
    ds = density_bins(points, total, min(bins, 64))
    if not ds:
        return "（无数据）"
    bar = "".join(MAP_CHARS[b["level"]] for b in ds)
    lines = [
        "坏块密度  0%                25%               50%               75%               100%",
        "          " + bar,
        "图例      ' ' 无坏块  '.' 少量  '-' 中  '=' 多  '+' 密集  '@'  hottest",
    ]
    if isolated:
        marks = []
        for b in ds:
            marks.append("^" if any(s <= b["e"] and e >= b["s"]
                                    for s, e in isolated) else " ")
        lines.append("隔离区    " + "".join(marks))
    return "\n".join(lines)


def summary_text(info):
    """把 auto_isolation / isolation_with_info 的结果渲染成可读文本。"""
    p = info.get("params", {})
    q = info.get("quality", {})
    places = info.get("places") or info.get("clusters") or []
    bad_total = sum(x.get("bad_count", x.get("count", 0)) for x in places)
    lines = [
        f"边界算法: 自动聚类（eps {p.get('eps_mib', '?')} MiB 内置，"
        f"边距 {p.get('margin_mib', '?')} MiB，对齐 {p.get('align_mib', '?')} MiB）",
        f"坏块 {bad_total} 个 · 软屏蔽 {len(info.get('ranges', []))} 段 · "
        f"可用分区 {q.get('partition_count', len(info.get('spans', [])))} 个"
        f"（上限 {p.get('max_parts', '?')}）",
        f"隔离 {q.get('isolated_gib', '?')} GiB · 可用 {q.get('usable_gib', '?')} GiB · "
        f"合计浪费 {q.get('wasted_gib', '?')} GiB（{q.get('wasted_pct', '?')}%）",
    ]
    if p.get("auto") is False:
        lines[0] += "（旧调用方传入的参数已忽略，统一走自动聚类）"
    for c in places[:20]:
        tag = "簇" if c.get("kind") == "cluster" else "屏蔽区"
        lines.append(
            f"  {tag}#{c['id']}: LBA {c['start']}-{c['end']} "
            f"· {c.get('bad_count', c.get('count', 0))} 坏点 "
            f"· 隔离 {c.get('start')}-{c.get('end')}")
    if len(places) > 20:
        lines.append(f"  ... 其余 {len(places) - 20} 个区域省略")
    merges = info.get("merges") or []
    if merges:
        lines.append(f"分区数收束: 合并了 {len(merges)} 对相邻隔离段"
                     f"（每次选间隔最小的一对，新增浪费最少）")
    if info.get("uncovered"):
        lines.append(f"警告: {len(info['uncovered'])} 个坏块未被隔离，需人工指定边界")
    return "\n".join(lines)
