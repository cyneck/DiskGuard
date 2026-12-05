"""rescue 模块纯函数回归测试。不依赖 pytest，也不需要 root：

    python3 tests/test_rescue.py

覆盖的是「最容易静默错」的判定：map 状态归并、覆盖率分母、已知坏块
交叉校验、四档建议阈值、评估结论查找。挂载与提取需要真实设备，放在
端到端脚本里验证，不在这里重复。
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from diskguard import rescue  # noqa: E402

CAP = 0x06000000  # 96 MiB


def write_map(path, total, segs):
    """按 ddrescue 真实 map 格式写文件：十六进制，首行 pos/status/pass。"""
    lines = ["# Mapfile. test fixture",
             "# current_pos  current_status  current_pass",
             "0x%08X     +               1" % total,
             "#      pos        size  status"]
    for pos, size, st in segs:
        lines.append("0x%08X  0x%08X  %s" % (pos, size, st))
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def test_parse_map_full(tmp):
    p = os.path.join(tmp, "full.map")
    write_map(p, CAP, [(0, CAP, "+")])
    cov = rescue.parse_map(p)
    assert cov["total"] == CAP
    assert cov["coverage"]["rescued"] == 1.0
    assert cov["unrescued"] == []


def test_parse_map_statuses(tmp):
    """五种状态字符各自归类，三段占比相加为 1。"""
    p = os.path.join(tmp, "mix.map")
    write_map(p, CAP, [
        (0x00000000, 0x01000000, "+"),   # 16 MiB 救回
        (0x01000000, 0x00100000, "-"),   # 1 MiB 确认坏
        (0x01100000, 0x00100000, "/"),   # 1 MiB 未裁剪
        (0x01200000, 0x00100000, "*"),   # 1 MiB 未刮擦
        (0x01300000, 0x00200000, "?"),   # 2 MiB 未尝试
        (0x01500000, CAP - 0x01500000, "+"),
    ])
    cov = rescue.parse_map(p)
    assert cov["detail"]["bad_sector"] == 1024 * 1024
    assert cov["detail"]["non_trimmed"] == 1024 * 1024
    assert cov["detail"]["non_scraped"] == 1024 * 1024
    assert cov["detail"]["nontried"] == 2 * 1024 * 1024
    total_pct = sum(cov["coverage"].values())
    assert abs(total_pct - 1.0) < 1e-6, cov["coverage"]
    # 四段未救回区间相邻，应合并成一段
    assert len(cov["unrescued"]) == 1, cov["unrescued"]
    assert cov["unrescued"][0] == [0x01000000, 0x01500000]


def test_merge_ranges():
    assert rescue.merge_ranges([[0, 10], [10, 20], [30, 40]]) == [[0, 20], [30, 40]]
    assert rescue.merge_ranges([[0, 100], [10, 20]]) == [[0, 100]]
    assert rescue.merge_ranges([]) == []


def test_align_coverage():
    """map 只覆盖前一半时，未覆盖部分必须算未尝试，不能抬高覆盖率。"""
    cov = {"total": CAP // 2, "rescued": CAP // 2, "bad": 0, "nontried": 0,
           "detail": {"rescued": CAP // 2, "bad_sector": 0, "non_trimmed": 0,
                      "non_scraped": 0, "nontried": 0},
           "coverage": {"rescued": 1.0, "bad": 0.0, "nontried": 0.0},
           "unrescued": [], "unrescued_tried": [], "segments": 1}
    out = rescue.align_coverage(cov, CAP)
    assert out["total"] == CAP
    assert abs(out["coverage"]["rescued"] - 0.5) < 1e-9, out["coverage"]
    assert abs(out["coverage"]["nontried"] - 0.5) < 1e-9
    assert out["unrescued"] == [[CAP // 2, CAP]]
    # 原始 dict 不被改写
    assert cov["total"] == CAP // 2


def test_crosscheck(tmp):
    p = os.path.join(tmp, "bad.txt")
    with open(p, "w") as f:
        f.write("40960\n41000\n50000\n")  # 40960/41000 在坏区内，50000 不在
    cov = {"total": CAP, "coverage": {"rescued": 0.99, "bad": 0.01, "nontried": 0.0},
           "unrescued": [[0x01400000, 0x01480000]],
           "detail": {}, "rescued": 0, "bad": 0, "nontried": 0,
           "unrescued_tried": [], "segments": 1}
    cc = rescue.crosscheck_badblocks(cov, CAP, p)
    assert cc["checked"] == 3
    assert cc["covered"] == 2
    assert cc["matches"] is False
    assert 50000 in cc["uncovered"]


def test_crosscheck_ok(tmp):
    p = os.path.join(tmp, "bad2.txt")
    with open(p, "w") as f:
        f.write("# 注释\n40960\n41000\n")
    cov = {"total": CAP, "coverage": {"rescued": 0.99, "bad": 0.01, "nontried": 0.0},
           "unrescued": [[0x01400000, 0x01480000]], "detail": {},
           "rescued": 0, "bad": 0, "nontried": 0, "unrescued_tried": [], "segments": 1}
    cc = rescue.crosscheck_badblocks(cov, CAP, p)
    assert cc["matches"] is True
    assert cc["checked"] == 2


def cov_at(ratio):
    return {"total": 1000, "coverage": {"rescued": ratio, "bad": 1 - ratio,
                                        "nontried": 0.0},
            "unrescued": [[0, 1]], "detail": {}, "rescued": 0, "bad": 0,
            "nontried": 0, "unrescued_tried": [], "segments": 1}


def test_recommend_levels():
    cases = [
        (1.0, "retire"),
        (0.999, "retire"),      # 边界：>= 99.9% 判完整
        (0.998, "high"),
        (0.99, "high"),         # 边界：>= 99% 判高可用
        (0.988, "medium"),
        (0.96, "medium"),       # 边界：>= 95% 判多数可读
        (0.949, "low"),
        (0.5, "low"),
    ]
    for ratio, expect in cases:
        key, _, reasons = rescue.recommend(cov_at(ratio), None, None)
        assert key == expect, f"{ratio} -> {key}, 期望 {expect}"
        assert reasons
    # 校验不一致必须写进依据里，不能被覆盖率掩盖
    _, _, reasons = rescue.recommend(cov_at(1.0), {"mismatch": 3}, None)
    assert any("不一致" in r for r in reasons)


def test_recommend_no_coverage():
    key, title, reasons = rescue.recommend(None, None, None)
    assert key == "unknown"
    assert reasons


def test_find_verdict():
    """评估结论查找：同设备取最新，跨设备不串。"""
    cwd = os.getcwd()
    tmp = tempfile.mkdtemp()
    try:
        os.makedirs(os.path.join(tmp, "assessments"))
        for stamp, device, verdict in (
            ("2026-12-01T10:00:00", "/dev/sdz", "limited_cold"),
            ("2026-12-05T10:00:00", "/dev/sdz", "migrate"),
            ("2026-12-06T10:00:00", "/dev/sdy", "stop_power"),
        ):
            name = stamp.replace(":", "").replace("-", "") + ".json"
            with open(os.path.join(tmp, "assessments", name), "w") as f:
                json.dump({"snapshot": {"device": device}, "verdict": verdict,
                           "created_at": stamp}, f)
        os.chdir(tmp)
        from diskguard.cli import NO_DIRECT_MOUNT, find_verdict
        verdict, src = find_verdict("/dev/sdz")
        assert verdict == "migrate", verdict
        assert verdict in NO_DIRECT_MOUNT
        assert find_verdict("/dev/sdx") == (None, None)
    finally:
        os.chdir(cwd)


def test_image_lock(tmp):
    """同一个镜像不能有两个写任务：第二个必须拿到 E-RS-010。"""
    img = os.path.join(tmp, "lockdir", "image.img")
    os.makedirs(os.path.dirname(img))
    open(img, "wb").close()
    with rescue.image_lock(img):
        try:
            with rescue.image_lock(img):
                assert False, "第二个任务不该拿到锁"
        except SystemExit as e:
            assert "E-RS-010" in str(e), e
    # 释放后应能重新获取
    with rescue.image_lock(img):
        pass


def test_fmt_bytes():
    assert rescue.fmt_bytes(0) == "0 B"
    assert rescue.fmt_bytes(1024) == "1.00 KiB"
    assert rescue.fmt_bytes(1536).startswith("1.50 KiB")


def main():
    tmp = tempfile.mkdtemp()
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        if fn.__code__.co_argcount:
            fn(tmp)
        else:
            fn()
        print(f"  ok  {fn.__name__}")
    print(f"\n{len(tests)} 项全部通过")


if __name__ == "__main__":
    main()
