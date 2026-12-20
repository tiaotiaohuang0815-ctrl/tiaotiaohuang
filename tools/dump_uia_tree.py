"""Stage 0 diagnostic tool: inspect WeCom (WXWork) Windows UIA accessibility tree.

Usage:
    python tools/dump_uia_tree.py
    python tools/dump_uia_tree.py --max-depth 12 --include-text
    python tools/dump_uia_tree.py --activate

By default, potentially sensitive chat text is redacted so the dump can be
shared safely for selector engineering. Pass --include-text only locally when
you want to inspect raw control text.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DUMP_DIR = PROJECT_ROOT / "logs" / "uia_dumps"

SAFE_STRUCTURAL_TOKENS = {
    "企业微信",
    "消息",
    "会话",
    "会话列表",
    "聊天",
    "聊天记录",
    "通讯录",
    "工作台",
    "日程",
    "会议",
    "文档",
    "微盘",
    "邮件",
    "搜索",
    "发送",
    "发送(S)",
    "输入",
    "表情",
    "截屏",
    "截图",
    "图片",
    "文件",
    "语音",
    "视频",
    "通话",
    "最小化",
    "最大化",
    "还原",
    "关闭",
    "设置",
    "更多",
    "文件传输助手",
    "置顶",
    "新消息",
    "未读",
    "WXWork",
    "WeWork",
    "OK",
    "Cancel",
}


def get_wecom_process_info() -> dict[str, Any]:
    """Read running WXWork.exe path and version info via PowerShell."""
    cmd = (
        "$p = Get-Process -Name 'WXWork' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "if ($p) { "
        "  $vi = (Get-Item $p.Path).VersionInfo; "
        "  @{ pid = $p.Id; path = $p.Path; title = $p.MainWindowTitle; "
        "     file_version = $vi.FileVersion; product_version = $vi.ProductVersion } | ConvertTo-Json -Compress "
        "}"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", cmd],
        capture_output=True,
        text=True,
        check=False,
    )
    raw = (res.stdout or "").strip()
    if not raw:
        return {"running": False}
    try:
        info = json.loads(raw)
        info["running"] = True
        return info
    except json.JSONDecodeError:
        return {"running": True, "raw": raw}


def redact_text(value: str, include_text: bool) -> str:
    if not value or include_text:
        return value
    stripped = value.strip()
    if stripped in SAFE_STRUCTURAL_TOKENS:
        return stripped
    if re.fullmatch(r"\d{1,4}\+?", stripped):
        return stripped
    if len(stripped) <= 2 and all(ord(c) < 128 for c in stripped):
        return stripped
    return f"<REDACTED len={len(stripped)}>"


def find_wecom_window(auto: Any, activate: bool = False) -> Any | None:
    """Locate the main WeCom top-level window without mutating chat state."""
    root = auto.GetRootControl()
    candidates = []
    for ctrl in root.GetChildren():
        cls = (ctrl.ClassName or "").strip()
        name = (ctrl.Name or "").strip()
        if cls == "WeWorkWindow" or "企业微信" in name:
            candidates.append(ctrl)

    if not candidates:
        return None

    # Prefer the largest visible WeWorkWindow
    def score(c: Any) -> tuple[int, int]:
        rect = c.BoundingRectangle
        area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
        is_main = 1 if (c.ClassName or "") == "WeWorkWindow" else 0
        return (is_main, area)

    win = max(candidates, key=score)
    if activate:
        try:
            win.SetActive()
        except Exception:
            pass
    return win


def dump_control_tree(
    ctrl: Any,
    *,
    max_depth: int,
    max_nodes: int,
    include_text: bool,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Traverse UIA subtree and collect structured nodes, text lines, and summary stats."""
    stats: dict[str, Any] = {
        "total_nodes": 0,
        "max_depth_seen": 0,
        "truncated": False,
        "control_type_counts": {},
        "list_controls": 0,
        "edit_controls": 0,
        "text_controls": 0,
        "button_controls": 0,
        "document_controls": 0,
        "pane_controls": 0,
        "has_non_empty_names": 0,
        "matched_hints": {
            "session_list": [],
            "message_list": [],
            "input_box": [],
            "send_button": [],
        },
    }
    lines: list[str] = []

    def walk(node: Any, depth: int) -> dict[str, Any]:
        stats["total_nodes"] += 1
        if depth > stats["max_depth_seen"]:
            stats["max_depth_seen"] = depth

        ctype = str(getattr(node, "ControlTypeName", "") or "")
        cls = str(getattr(node, "ClassName", "") or "")
        auto_id = str(getattr(node, "AutomationId", "") or "")
        raw_name = str(getattr(node, "Name", "") or "")
        safe_name = redact_text(raw_name, include_text)
        rect_obj = getattr(node, "BoundingRectangle", None)
        rect = (
            [rect_obj.left, rect_obj.top, rect_obj.right, rect_obj.bottom]
            if rect_obj is not None
            else None
        )
        is_offscreen = bool(getattr(node, "IsOffscreen", False))

        stats["control_type_counts"][ctype] = stats["control_type_counts"].get(ctype, 0) + 1
        if ctype == "ListControl":
            stats["list_controls"] += 1
        elif ctype == "EditControl":
            stats["edit_controls"] += 1
        elif ctype == "TextControl":
            stats["text_controls"] += 1
        elif ctype == "ButtonControl":
            stats["button_controls"] += 1
        elif ctype == "DocumentControl":
            stats["document_controls"] += 1
        elif ctype == "PaneControl":
            stats["pane_controls"] += 1

        if raw_name.strip():
            stats["has_non_empty_names"] += 1

        # Match structural hints without leaking raw private text
        lower_name = raw_name.lower()
        node_ref = {
            "depth": depth,
            "control_type": ctype,
            "class_name": cls,
            "automation_id": auto_id,
            "name": safe_name,
            "rect": rect,
        }
        if ctype in ("ListControl", "TreeControl") and any(
            k in lower_name for k in ("会话", "消息", "session", "chat")
        ):
            stats["matched_hints"]["session_list"].append(node_ref)
        if ctype in ("ListControl", "DocumentControl") and any(
            k in lower_name for k in ("消息", "聊天", "message")
        ):
            stats["matched_hints"]["message_list"].append(node_ref)
        if ctype in ("EditControl", "DocumentControl"):
            stats["matched_hints"]["input_box"].append(node_ref)
        if ctype == "ButtonControl" and ("发送" in raw_name or "send" in lower_name):
            stats["matched_hints"]["send_button"].append(node_ref)

        indent = "  " * depth
        rect_str = f"rect={rect}" if rect else "rect=None"
        lines.append(
            f"{indent}[d={depth}] {ctype} class='{cls}' id='{auto_id}' name='{safe_name}' "
            f"{rect_str} offscreen={is_offscreen}"
        )

        entry: dict[str, Any] = {
            "depth": depth,
            "control_type": ctype,
            "class_name": cls,
            "automation_id": auto_id,
            "name": safe_name,
            "rect": rect,
            "is_offscreen": is_offscreen,
            "children": [],
        }

        if depth >= max_depth:
            return entry

        try:
            children = node.GetChildren()
        except Exception:
            children = []

        for child in children:
            if stats["total_nodes"] >= max_nodes:
                stats["truncated"] = True
                break
            entry["children"].append(walk(child, depth + 1))

        return entry

    tree = walk(ctrl, 0)
    return tree, lines, stats


def build_feasibility_verdict(stats: dict[str, Any]) -> dict[str, str]:
    total = stats["total_nodes"]
    if total <= 5:
        return {
            "overall": "UIA 控件树极浅（疑似 Qt/自绘窗口未暴露深层无障碍节点）",
            "session_list": "需要 OpenCV 红点检测 + RapidOCR 截图兜底（或检查窗口是否最小化在托盘）",
            "message_list": "需要 RapidOCR 截图兜底（或测试复制/剪贴板读取）",
            "input_box": "可通过相对窗口坐标点击 + 剪贴板粘贴 + Enter",
        }

    has_lists = stats["list_controls"] > 0
    has_edits = stats["edit_controls"] > 0 or stats["document_controls"] > 0
    has_texts = stats["text_controls"] > 0
    return {
        "overall": "UIA 控件树可见（可基于 UIA 读取，不足部分用 OCR/OpenCV 兜底）",
        "session_list": (
            f"检测到 {stats['list_controls']} 个 ListControl，优先 UIA 定位，红点可用 UIA+OpenCV 双重检测"
            if has_lists
            else "未发现 ListControl，会话列表建议用截图 + OpenCV 红点 + RapidOCR"
        ),
        "message_list": (
            f"检测到 {stats['text_controls']} 个 TextControl，可优先 UIA 读取，图片/卡片用 OCR 或多模态兜底"
            if has_texts
            else "TextControl 较少，消息正文建议用 RapidOCR 兜底"
        ),
        "input_box": (
            f"检测到 {stats['edit_controls']} 个 EditControl / {stats['document_controls']} 个 DocumentControl，可直接 UIA 定位"
            if has_edits
            else "未直接检测到 EditControl，可尝试先激活聊天窗口或使用窗口相对坐标定位"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 0: Inspect WeCom UIA control tree")
    parser.add_argument("--max-depth", type=int, default=10, help="Max traversal depth")
    parser.add_argument("--max-nodes", type=int, default=2500, help="Max nodes to visit")
    parser.add_argument(
        "--include-text",
        action="store_true",
        help="Include raw control Name text (OFF by default to protect chat privacy)",
    )
    parser.add_argument(
        "--activate",
        action="store_true",
        help="Bring WeCom window to foreground before scanning",
    )
    args = parser.parse_args()

    # Enable DPI awareness so BoundingRectangle matches actual screen pixels
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

    proc_info = get_wecom_process_info()
    print("=== Stage 0: 企业微信 UIA 诊断 ===")
    print(f"进程信息: {json.dumps(proc_info, ensure_ascii=False)}")

    try:
        import uiautomation as auto  # type: ignore
    except ImportError:
        print("错误：未安装 uiautomation，请先运行: pip install uiautomation", file=sys.stderr)
        return 1

    win = find_wecom_window(auto, activate=args.activate)
    if win is None:
        print("未找到企业微信可见主窗口（请确认企业微信已登录且未隐藏到系统托盘）。")
        return 2

    tree, lines, stats = dump_control_tree(
        win,
        max_depth=args.max_depth,
        max_nodes=args.max_nodes,
        include_text=args.include_text,
    )
    verdict = build_feasibility_verdict(stats)

    DUMP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    txt_path = DUMP_DIR / f"uia_tree_{ts}.txt"
    json_path = DUMP_DIR / f"uia_tree_{ts}.json"

    txt_path.write_text("\n".join(lines), encoding="utf-8")
    payload = {
        "timestamp": ts,
        "redacted": not args.include_text,
        "process_info": proc_info,
        "stats": stats,
        "verdict": verdict,
        "tree": tree,
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n窗口类名: {win.ClassName}")
    print(f"总节点数: {stats['total_nodes']} (最大深度: {stats['max_depth_seen']}, 截断: {stats['truncated']})")
    print(f"控件分布: {json.dumps(stats['control_type_counts'], ensure_ascii=False)}")
    print("\n--- 可行性结论 ---")
    for k, v in verdict.items():
        print(f"  {k}: {v}")
    print(f"\n已保存控件树文本: {txt_path}")
    print(f"已保存结构快照JSON: {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
