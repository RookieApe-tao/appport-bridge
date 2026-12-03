"""变异验证：把定位缓存的红线逐条改坏，看守护测试是否变红。

每次变异只改一处，跑 tests/test_locate_cache.py，然后从备份还原。
结果落到 stdout（表格）。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "appport_bridge" / "uia.py"
BACKUP = ROOT / ".git" / "uia_mutation_backup.py"

ORIGINAL = SRC.read_text(encoding="utf-8")

# 每项：(编号, 说明, 原文片段, 改成)
MUTATIONS = [
    (
        "M1",
        "四字段比较整体短路成 return True",
        """        return (
            str(probe.get("name") or "") == entry.node_name
            and str(probe.get("automation_id") or "") == entry.node_automation_id
            and str(probe.get("control_type") or "") == entry.node_control_type
            and str(probe.get("class_name") or "") == entry.node_class_name
        )""",
        """        return True""",
    ),
    (
        "M2",
        "pid 检查短路（删掉 process_id 比较）",
        """        if _as_pid(probe.get("process_id")) != entry.node_pid:
            return False
""",
        """        _ = _as_pid(probe.get("process_id"))
""",
    ),
    (
        "M3",
        "删掉 runtime_id 空值守卫",
        """        if not runtime_id or not entry.node_runtime_id:
            return False
""",
        """        if False:  # 变异：不守空 runtime_id
            return False
""",
    ),
    (
        "M4",
        "跳过 runtime_id 相等比较",
        """        if runtime_id != entry.node_runtime_id:
            return False
""",
        """        if False:  # 变异：不比 runtime_id
            return False
""",
    ),
    (
        "M5",
        "read_value 绕过条件拆坏（只留 snapshot）",
        """        if snapshot or max_rows > 0:""",
        """        if snapshot:""",
    ),
    (
        "M6",
        "探活拿不到结果也放行（去掉 if not probe 守卫）",
        """        if not probe:
            return False
""",
        """        if not probe:
            return True
""",
    ),
]


def run_tests() -> tuple[bool, str]:
    proc = subprocess.run(
        [str(ROOT / ".venv" / "Scripts" / "python.exe"), "-m", "pytest", "tests/test_locate_cache.py", "-q"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    tail = [line for line in proc.stdout.splitlines() if line.strip()][-1:]
    return proc.returncode == 0, (tail[0] if tail else proc.stdout[-200:])


def main() -> int:
    if BACKUP.exists():
        BACKUP.unlink()
    shutil.copyfile(SRC, BACKUP)
    rows: list[tuple[str, str, bool, str]] = []
    try:
        ok, summary = run_tests()
        rows.append(("--", "未变异基线", ok, summary))
        for code, label, old, new in MUTATIONS:
            if old not in ORIGINAL:
                rows.append((code, label + "（找不到锚点！）", True, "ANCHOR MISSING"))
                continue
            SRC.write_text(ORIGINAL.replace(old, new, 1), encoding="utf-8")
            ok, summary = run_tests()
            rows.append((code, label, ok, summary))
            SRC.write_text(ORIGINAL, encoding="utf-8")
    finally:
        SRC.write_text(ORIGINAL, encoding="utf-8")
        if BACKUP.exists():
            BACKUP.unlink()
        print("源码已还原，git diff 应为空：")
        print(
            subprocess.run(
                ["git", "diff", "--stat"], cwd=str(ROOT), capture_output=True, text=True
            ).stdout.strip()
            or "(clean)"
        )

    print()
    print(f"{'编号':<4} {'结果':<8} {'说明':<44} 摘要")
    print("-" * 96)
    failures = 0
    for code, label, ok, summary in rows:
        verdict = "绿(未抓到)" if ok else "红(抓到)"
        if code != "--" and ok:
            failures += 1
        print(f"{code:<4} {verdict:<8} {label:<44} {summary}")
    print()
    caught = sum(1 for c, _, ok, _ in rows if c != "--" and not ok)
    print(f"变异捕获：{caught}/{len(MUTATIONS)}；漏网：{failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
