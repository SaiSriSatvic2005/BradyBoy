"""Reproducible local OSWorld-lite / Tool-Pack Token & Latency Baseline Script.

Run:
    .venv\\Scripts\\python.exe tests\\evals\\osworld_lite_baseline.py
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.brain import BradyBrain
from core.tool_packs import select_cloud_tool_names
from core.ux_narrator import narrate_approval, narrate_tool_done


OSWORLD_LITE_TASKS = [
    ("system_time", "what time is it right now"),
    ("volume", "set volume to 35%"),
    ("brightness", "set brightness to 70%"),
    ("mute", "mute audio"),
    ("browser_gmail", "open gmail in brave"),
    ("window_tile", "tile chrome and vscode side by side"),
    ("files_sort", "plan smart organize my Downloads into Receipts and Contracts"),
    ("excel_append", "append invoice rows to expenses.xlsx"),
    ("screen_explain", "explain what is on my screen right now"),
    ("draft_reply", "rewrite the message in my active chat box politely without sending"),
]


def main() -> None:
    brain = BradyBrain(llm_client=object())
    all_names = list(getattr(brain.registry, "_tools", {}).keys())
    full_json = json.dumps(
        [
            {"name": n, "desc": brain.registry.get(n).description}
            for n in all_names
            if brain.registry.get(n) is not None
        ]
    )
    full_est_tokens = len(full_json) // 4

    print(f"Brady registered tools: {len(all_names)} (~{full_est_tokens} est. description tokens)")
    print("-" * 68)
    print(f"{'Task':<16} {'Tools':>9} {'Saved':>8} {'PackMs':>9}")
    print("-" * 68)

    total_pruned = 0
    for task_id, prompt in OSWORLD_LITE_TASKS:
        t0 = time.perf_counter()
        subset = select_cloud_tool_names(all_names, prompt)
        pack_ms = (time.perf_counter() - t0) * 1000.0
        used = len(subset) if subset is not None else len(all_names)
        total_pruned += used
        saved_pct = 100.0 * (1.0 - used / max(1, len(all_names)))
        print(f"{task_id:<16} {used:>4}/{len(all_names):<4} {saved_pct:>7.1f}% {pack_ms:>8.2f}ms")

    avg_saved = 100.0 * (1.0 - (total_pruned / len(OSWORLD_LITE_TASKS)) / max(1, len(all_names)))
    print("-" * 68)
    print(f"Average schema reduction with core/tool_packs.py: {avg_saved:.1f}%")
    print("Sample narration:", narrate_tool_done("execute_smart_organize", {"directory": "Downloads"}, {"success": True, "result": {"moved_count": 5, "undo_id": 1}}))
    print("Sample approval:", narrate_approval("power_action", {"action": "lock"}))


if __name__ == "__main__":
    main()
