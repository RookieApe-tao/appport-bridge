"""临时探测脚本：打印指定窗口的控件树摘要（人工排查用）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from appport_bridge.config import load_config  # noqa: E402
from appport_bridge.tools import run_tool  # noqa: E402


def flat(tree, depth=0):
    yield depth, tree
    for child in tree.get("children") or []:
        yield from flat(child, depth + 1)


def main() -> int:
    window = sys.argv[1]
    depth = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    config, _ = load_config()
    result = run_tool(
        "inspect_window", {"window": window, "max_depth": depth}, config=config
    )
    if not result["ok"]:
        print(result)
        return 1
    rows = list(flat(result["data"]["window"]))
    print(f"nodes={len(rows)} real_max_depth={max(d for d, _ in rows)}")
    for d, node in rows:
        if node["name"] or node["automation_id"] or node["control_type"] in ("Edit", "Document"):
            print(
                "  " * d,
                node["control_type"],
                "|",
                (node["name"] or "")[:50],
                "|",
                node["automation_id"],
                "|",
                node["class_name"],
                "|",
                node["rect"]["width"],
                "x",
                node["rect"]["height"],
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
