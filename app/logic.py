"""暴雨积水核查的核心纯算法模块（不依赖 Flask）。

业务规则
========
1. 两期影像（灾前 pre / 灾后 post），每期最多 40 条判读记录。
2. 每条记录包含：片号、优先级（整数，越大优先级越高）、矩形整数米坐标、
   判读结果（干地 / 积水）。
3. 对核查范围内任意一处，逐期取「覆盖该处的最高优先级」记录：
   - 最高优先级中同时出现干地和积水 -> 冲突
   - 没有任何记录覆盖             -> 缺判
   - 否则取该最高优先级的判读结果。
4. 按两期状态的 4x4 组合统计精确面积，每一处只计一次。
5. 支持临时排除某一期的若干影像（片号），按剩余证据重新计算。

实现方法
========
对核查矩形与所有相关矩形的边做坐标压缩，形成初等网格：每个网格单元内部
任一时期的状态恒定。网格数量只与矩形边数（即记录条数）有关，与坐标的绝对
跨度无关，从而满足「记录数相同时扩大坐标跨度保持同等规模计算」。
同行相邻且状态与命中片号完全相同的单元合并为一个区块，用于面积下钻明细。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# ---- 状态常量 -----------------------------------------------------------
WATER = 1      # 积水
DRY = 2        # 干地
CONFLICT = 3   # 冲突
MISSING = 4    # 缺判

STATE_LABELS: Dict[int, str] = {
    WATER: "积水",
    DRY: "干地",
    CONFLICT: "冲突",
    MISSING: "缺判",
}
STATE_ORDER: Tuple[int, int, int, int] = (WATER, DRY, CONFLICT, MISSING)

PERIODS: Tuple[str, str] = ("pre", "post")
PERIOD_LABELS: Dict[str, str] = {"pre": "灾前", "post": "灾后"}

MAX_RECORDS_PER_PERIOD = 40


class CSVParseError(ValueError):
    """CSV 解析失败时抛出，消息可直接展示给用户。"""


@dataclass(frozen=True)
class Record:
    frame: str
    priority: int
    xmin: int
    ymin: int
    xmax: int
    ymax: int
    result: int  # WATER / DRY

    def to_dict(self) -> dict:
        return {
            "frame": self.frame,
            "priority": self.priority,
            "xmin": self.xmin,
            "ymin": self.ymin,
            "xmax": self.xmax,
            "ymax": self.ymax,
            "result": self.result,
            "result_label": STATE_LABELS[self.result],
        }


# ---- CSV 解析 -----------------------------------------------------------
_HEADER_ALIASES = {
    "frame": {"片号", "影像", "影像片号", "帧号", "frame", "frame_id", "id", "image"},
    "priority": {"优先级", "优先级别", "priority", "pri", "level", "rank"},
    "xmin": {"xmin", "x_min", "minx", "west", "左", "x0"},
    "ymin": {"ymin", "y_min", "miny", "south", "下", "y0"},
    "xmax": {"xmax", "x_max", "maxx", "east", "右", "x1"},
    "ymax": {"ymax", "y_max", "maxy", "north", "上", "y1"},
    "result": {"判读结果", "判读", "结果", "result", "interpretation", "label", "class"},
}
_REQUIRED_FIELDS = ("frame", "priority", "xmin", "ymin", "xmax", "ymax", "result")

_RESULT_WATER = {"积水", "水", "有水", "水淹", "water", "flood", "flooded", "w"}
_RESULT_DRY = {"干地", "干", "无水", "dry", "d"}

_INT_RE = re.compile(r"^[+-]?\d+$")


def decode_csv_bytes(raw: bytes) -> str:
    """按 UTF-8（含 BOM）优先、GBK 兜底解码上传字节。"""
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CSVParseError("文件编码无法识别，请使用 UTF-8 或 GBK 编码的 CSV")


def _parse_int(value: str, field: str, row_no: int) -> int:
    value = value.strip()
    if not _INT_RE.match(value):
        raise CSVParseError(f"第 {row_no} 行字段「{field}」不是整数米坐标/整数优先级：{value!r}")
    return int(value)


def _normalize_header(name: str) -> str:
    return name.strip().lstrip("\ufeff").lower()


def parse_csv(text: str) -> List[Record]:
    """解析一期判读 CSV，返回 Record 列表；失败抛 CSVParseError。

    表头支持中英文别名，判读结果支持 积水/干地（及 water/dry 等）。
    """
    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader]
    if not rows or all(not any(cell.strip() for cell in row) for row in rows):
        raise CSVParseError("CSV 内容为空")

    header = [_normalize_header(cell) for cell in rows[0]]
    col_index: Dict[str, int] = {}
    for idx, name in enumerate(header):
        for field, aliases in _HEADER_ALIASES.items():
            if name in aliases and field not in col_index:
                col_index[field] = idx
    missing = [f for f in _REQUIRED_FIELDS if f not in col_index]
    if missing:
        raise CSVParseError(
            "表头缺少必需列：" + "、".join(missing)
            + "。需要列：片号、优先级、xmin、ymin、xmax、ymax、判读结果"
        )

    records: List[Record] = []
    for offset, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue  # 跳过整行空白
        if len(records) >= MAX_RECORDS_PER_PERIOD:
            raise CSVParseError(f"每期最多 {MAX_RECORDS_PER_PERIOD} 条判读记录")
        try:
            frame = row[col_index["frame"]].strip()
        except IndexError:
            frame = ""
        if not frame:
            raise CSVParseError(f"第 {offset} 行片号为空")
        priority = _parse_int(row[col_index["priority"]], "优先级", offset)
        xmin = _parse_int(row[col_index["xmin"]], "xmin", offset)
        ymin = _parse_int(row[col_index["ymin"]], "ymin", offset)
        xmax = _parse_int(row[col_index["xmax"]], "xmax", offset)
        ymax = _parse_int(row[col_index["ymax"]], "ymax", offset)
        if xmin >= xmax or ymin >= ymax:
            raise CSVParseError(
                f"第 {offset} 行矩形坐标无效：要求 xmin<xmax 且 ymin<ymax，"
                f"得到 ({xmin},{ymin})-({xmax},{ymax})"
            )
        result_text = row[col_index["result"]].strip().lower()
        if result_text in _RESULT_WATER:
            result = WATER
        elif result_text in _RESULT_DRY:
            result = DRY
        else:
            raise CSVParseError(
                f"第 {offset} 行判读结果无法识别：{result_text!r}，仅支持 干地 / 积水"
            )
        records.append(
            Record(
                frame=frame,
                priority=priority,
                xmin=xmin,
                ymin=ymin,
                xmax=xmax,
                ymax=ymax,
                result=result,
            )
        )

    if len(records) > MAX_RECORDS_PER_PERIOD:
        raise CSVParseError(f"每期最多 {MAX_RECORDS_PER_PERIOD} 条判读记录")
    return records


# ---- 平面剖分与面积计算 -------------------------------------------------
@dataclass(frozen=True)
class _Clipped:
    frame: str
    priority: int
    result: int
    xmin: int
    ymin: int
    xmax: int
    ymax: int


def _clip(rec: Record, bbox: Tuple[int, int, int, int]) -> Optional[_Clipped]:
    bx0, by0, bx1, by1 = bbox
    x0 = max(rec.xmin, bx0)
    y0 = max(rec.ymin, by0)
    x1 = min(rec.xmax, bx1)
    y1 = min(rec.ymax, by1)
    if x0 < x1 and y0 < y1:
        return _Clipped(rec.frame, rec.priority, rec.result, x0, y0, x1, y1)
    return None


def _period_cell_state(
    clipped: Sequence[_Clipped],
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> Tuple[int, Tuple[str, ...]]:
    """返回某网格单元在一期内的状态与最高优先级全部片号。"""
    best_priority: Optional[int] = None
    best_frames: List[str] = []
    best_results = set()
    for c in clipped:
        # 网格边与矩形边对齐：覆盖整个单元或完全不覆盖
        if c.xmin <= x0 and c.ymin <= y0 and c.xmax >= x1 and c.ymax >= y1:
            if best_priority is None or c.priority > best_priority:
                best_priority = c.priority
                best_frames = [c.frame]
                best_results = {c.result}
            elif c.priority == best_priority:
                if c.frame not in best_frames:
                    best_frames.append(c.frame)
                best_results.add(c.result)
    if best_priority is None:
        return MISSING, ()
    if len(best_results) > 1:
        return CONFLICT, tuple(best_frames)
    (only,) = best_results
    return only, tuple(best_frames)


def _dedupe(frames: Iterable[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for f in frames:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def compute(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
) -> dict:
    """按业务规则计算核查结果。

    :param records_by_period: {"pre": [Record...], "post": [Record...]}
    :param bbox: (xmin, ymin, xmax, ymax)，整数米
    :param exclusions: 每期临时排除的片号列表
    :return: 可直接 JSON 序列化的结果字典
    """
    bx0, by0, bx1, by1 = bbox
    exclusions = exclusions or {}

    # 1) 排除影像并裁剪到核查范围，收集剖分边
    xs_set = {bx0, bx1}
    ys_set = {by0, by1}
    clipped_by_period: Dict[str, List[_Clipped]] = {}
    period_meta: Dict[str, dict] = {}

    for period in PERIODS:
        excluded = set(exclusions.get(period, ()))
        clipped: List[_Clipped] = []
        all_frames: List[str] = []
        used_frames: List[str] = []
        for rec in records_by_period.get(period, ()):
            if rec.frame not in all_frames:
                all_frames.append(rec.frame)
            if rec.frame in excluded:
                continue
            c = _clip(rec, bbox)
            if c is None:
                continue
            clipped.append(c)
            xs_set.add(c.xmin)
            xs_set.add(c.xmax)
            ys_set.add(c.ymin)
            ys_set.add(c.ymax)
            if rec.frame not in used_frames:
                used_frames.append(rec.frame)
        clipped_by_period[period] = clipped
        period_meta[period] = {
            "record_count": len(records_by_period.get(period, ())),
            "frames": all_frames,
            "used_frames": used_frames,
            "excluded_frames": [f for f in all_frames if f in excluded],
        }

    xs = sorted(xs_set)
    ys = sorted(ys_set)
    nx = len(xs) - 1
    ny = len(ys) - 1

    # 2) 逐单元判定两期状态（网格内部状态恒定，与坐标跨度无关）
    grid: List[List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]] = []
    for j in range(ny):
        row: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
        y0, y1 = ys[j], ys[j + 1]
        for i in range(nx):
            x0, x1 = xs[i], xs[i + 1]
            pre_state, pre_frames = _period_cell_state(clipped_by_period["pre"], x0, y0, x1, y1)
            post_state, post_frames = _period_cell_state(clipped_by_period["post"], x0, y0, x1, y1)
            row.append((pre_state, post_state, pre_frames, post_frames))
        grid.append(row)

    # 3) 同行合并同键（状态 + 两期命中片号均相同）的连续单元为区块
    blocks: List[dict] = []
    table = {
        pre: {post: {"area": 0, "block_count": 0, "blocks": []} for post in STATE_ORDER}
        for pre in STATE_ORDER
    }
    for j in range(ny):
        y0, y1 = ys[j], ys[j + 1]
        run_i = 0
        run_key = grid[j][0]
        for i in range(1, nx + 1):
            cur_key = grid[j][i] if i < nx else None
            if cur_key != run_key:
                pre_s, post_s, pre_frames, post_frames = run_key
                x0, x1 = xs[run_i], xs[i]
                area = (x1 - x0) * (y1 - y0)
                block = {
                    "xmin": x0,
                    "ymin": y0,
                    "xmax": x1,
                    "ymax": y1,
                    "area": area,
                    "pre_state": pre_s,
                    "post_state": post_s,
                    "pre_frames": list(pre_frames),
                    "post_frames": list(post_frames),
                }
                blocks.append(block)
                cell = table[pre_s][post_s]
                cell["area"] += area
                cell["block_count"] += 1
                cell["blocks"].append(block)
                run_i = i
                run_key = cur_key

    bbox_area = (bx1 - bx0) * (by1 - by0)
    summed = sum(table[p][q]["area"] for p in STATE_ORDER for q in STATE_ORDER)
    assert summed == bbox_area, f"面积对账失败：{summed} != {bbox_area}"

    matrix = []
    for pre in STATE_ORDER:
        row_out = []
        for post in STATE_ORDER:
            cell = table[pre][post]
            row_out.append(
                {
                    "pre_state": pre,
                    "post_state": post,
                    "pre_label": STATE_LABELS[pre],
                    "post_label": STATE_LABELS[post],
                    "area": cell["area"],
                    "block_count": cell["block_count"],
                    "is_new_water": post == WATER and pre != WATER,
                }
            )
        matrix.append(row_out)

    return {
        "bbox": {"xmin": bx0, "ymin": by0, "xmax": bx1, "ymax": by1, "area": bbox_area},
        "state_labels": {str(k): v for k, v in STATE_LABELS.items()},
        "state_order": list(STATE_ORDER),
        "matrix": matrix,
        "blocks_by_cell": {
            f"{pre}-{post}": table[pre][post]["blocks"]
            for pre in STATE_ORDER
            for post in STATE_ORDER
        },
        "totals": {
            "bbox_area": bbox_area,
            "grid_cells": nx * ny,
            "block_count": len(blocks),
            "x_edges": len(xs),
            "y_edges": len(ys),
        },
        "periods": period_meta,
    }


def sample_csv(period: str) -> str:
    """生成供下载的示例 CSV（中文表头，UTF-8 带 BOM 由调用方负责）。"""
    if period == "pre":
        rows = [
            ["片号", "优先级", "xmin", "ymin", "xmax", "ymax", "判读结果"],
            ["PRE-A01", "5", "0", "0", "60", "60", "干地"],
            ["PRE-A02", "5", "60", "0", "100", "60", "干地"],
            ["PRE-B01", "3", "20", "20", "80", "80", "干地"],
        ]
    else:
        rows = [
            ["片号", "优先级", "xmin", "ymin", "xmax", "ymax", "判读结果"],
            ["POST-A01", "5", "0", "0", "60", "60", "干地"],
            ["POST-A02", "5", "60", "0", "100", "60", "积水"],
            ["POST-B01", "3", "20", "20", "80", "80", "积水"],
        ]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerows(rows)
    return buf.getvalue()
