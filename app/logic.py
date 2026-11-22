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

import bisect
import csv
import io
import re
from collections import deque
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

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


@dataclass
class Survey:
    """坐标压缩后的核查剖分（不含任何 Web 依赖）。"""

    bbox: Tuple[int, int, int, int]
    xs: List[int]
    ys: List[int]
    # grid[j][i] = (pre_state, post_state, pre_frames, post_frames)
    grid: List[List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]]
    period_meta: Dict[str, dict]


def build_survey(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
) -> Survey:
    """按核查矩形与全部判读矩形边做坐标压缩，返回剖分结果。"""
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

    return Survey(bbox=bbox, xs=xs, ys=ys, grid=grid, period_meta=period_meta)


def compute(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
) -> dict:
    """按业务规则计算面积核查结果。

    :param records_by_period: {"pre": [Record...], "post": [Record...]}
    :param bbox: (xmin, ymin, xmax, ymax)，整数米
    :param exclusions: 每期临时排除的片号列表
    :return: 可直接 JSON 序列化的结果字典
    """
    return _result_from_survey(build_survey(records_by_period, bbox, exclusions))


def _result_from_survey(survey: Survey) -> dict:
    bx0, by0, bx1, by1 = survey.bbox
    xs, ys = survey.xs, survey.ys
    grid = survey.grid
    nx = len(xs) - 1
    ny = len(ys) - 1
    period_meta = survey.period_meta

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


# ---- 连通核查 -----------------------------------------------------------
# 判读状态到连通语义：
#   WATER                  -> 确定可通行
#   DRY                    -> 确定不可通行
#   CONFLICT / MISSING     -> 不确定：既可能可通行，也可能不可通行
UNCERTAIN_STATES = (CONFLICT, MISSING)

VERDICT_CONNECTED = "connected"        # 已证实
VERDICT_DISCONNECTED = "disconnected"  # 不连通
VERDICT_PENDING = "pending"            # 待核
VERDICT_WITHDRAWN = "withdrawn"        # 选点不能确认为积水，结论撤下

VERDICT_LABELS: Dict[str, str] = {
    VERDICT_CONNECTED: "已证实",
    VERDICT_DISCONNECTED: "不连通",
    VERDICT_PENDING: "待核",
    VERDICT_WITHDRAWN: "已撤下",
}

MEASURED_DRY = "dry"
MEASURED_WATER = "water"
MEASURED_LABELS: Dict[str, str] = {
    MEASURED_DRY: "干地",
    MEASURED_WATER: "积水",
}

# 只经「确定积水」即可通行的集合；把冲突/缺判也当作可通行的集合
CERTAIN_PASSABLE = frozenset({WATER})
OPTIMISTIC_PASSABLE = frozenset({WATER, CONFLICT, MISSING})


def _parse_rect_fields(rect: dict) -> Tuple[int, int, int, int]:
    """校验矩形四个整数米坐标；非法时抛 ValueError（消息可直接展示）。"""
    values: List[int] = []
    for key in ("xmin", "ymin", "xmax", "ymax"):
        raw = rect.get(key)
        text = str(raw).strip() if raw is not None else ""
        if not _INT_RE.match(text):
            raise ValueError(f"矩形 {key} 必须是整数米，收到：{raw!r}")
        values.append(int(text))
    xmin, ymin, xmax, ymax = values
    if xmin >= xmax or ymin >= ymax:
        raise ValueError("矩形无效：要求 xmin<xmax 且 ymin<ymax")
    return xmin, ymin, xmax, ymax


def make_measured_rect(rect: dict) -> dict:
    """校验并规范化一个实测矩形；非法时抛 ValueError。"""
    xmin, ymin, xmax, ymax = _parse_rect_fields(rect)
    kind = rect.get("kind")
    if kind not in (MEASURED_DRY, MEASURED_WATER):
        raise ValueError("实测结果必须是「干地」或「积水」")
    return {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax, "kind": kind}


def _refine_survey(survey: Survey, measured: Sequence[dict]) -> Survey:
    """把实测矩形的边并入剖分网格，使每个单元要么整体在矩形内、要么在外。

    实测矩形可能切过原有判读区块；不细化就会把实测结果错误地套到整个
    区块上。细化后仍按「左/下边界计入、右/上不计入」判定覆盖。
    """
    xs_old, ys_old = survey.xs, survey.ys
    xs_set = set(xs_old)
    ys_set = set(ys_old)
    for rect in measured:
        xs_set.update((rect["xmin"], rect["xmax"]))
        ys_set.update((rect["ymin"], rect["ymax"]))
    xs = sorted(xs_set)
    ys = sorted(ys_set)
    if xs == xs_old and ys == ys_old:
        return survey

    def old_index(edges: List[int], value: int) -> int:
        return min(max(bisect.bisect_right(edges, value) - 1, 0), len(edges) - 2)

    grid: List[List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]]] = []
    for j in range(len(ys) - 1):
        oj = old_index(ys_old, ys[j])
        row: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
        for i in range(len(xs) - 1):
            oi = old_index(xs_old, xs[i])
            row.append(survey.grid[oj][oi])
        grid.append(row)
    return Survey(
        bbox=survey.bbox,
        xs=xs,
        ys=ys,
        grid=grid,
        period_meta=survey.period_meta,
    )


def check_connectivity(
    survey: Survey,
    point_a: Optional[Tuple[int, int]],
    point_b: Optional[Tuple[int, int]],
    measured: Optional[Sequence[dict]] = None,
) -> dict:
    """按同一份判读核查两点是否连通。

    连通规则：四点邻接，两个区块必须共享一段正长度的边才相连（仅角点相接
    不算）。判读区块的覆盖范围包含其左/下边界，不包含右/上边界；实测矩形
    同样只覆盖其内部（左/下设边界计入、右/上不计入），只补矩形内的冲突和
    缺判，不改变已有确定判读。

    :param survey: build_survey() 的结果（已含排除影像）
    :param point_a: (x, y) 整数米，可为 None
    :param point_b: (x, y) 整数米，可为 None
    :param measured: 已规范化的实测矩形（见 make_measured_rect）
    :return: 可直接 JSON 序列化的连通核查结果
    """
    bx0, by0, bx1, by1 = survey.bbox
    xs, ys = survey.xs, survey.ys
    nx = len(xs) - 1
    ny = len(ys) - 1
    measured = list(measured or [])
    if measured:
        # 实测矩形边并入网格，避免把实测结果套到被切开的整个判读区块
        survey = _refine_survey(survey, measured)
        xs, ys = survey.xs, survey.ys
        nx = len(xs) - 1
        ny = len(ys) - 1
    points = {"a": point_a, "b": point_b}

    def locate(point: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
        if point is None:
            return None
        x, y = point
        if not (bx0 <= x <= bx1 and by0 <= y <= by1):
            return None
        i = min(max(bisect.bisect_right(xs, x) - 1, 0), nx - 1)
        j = min(max(bisect.bisect_right(ys, y) - 1, 0), ny - 1)
        return i, j

    # 实测矩形覆盖到的网格单元：取单元中点判断是否落在矩形内，
    # 从而天然满足「左边和下边计入、右边和上边除外」。
    measured_cells: Dict[Tuple[int, int], str] = {}
    for rect in measured:
        for j in range(ny):
            cy = (ys[j] + ys[j + 1]) / 2.0
            if not (rect["ymin"] <= cy < rect["ymax"]):
                continue
            for i in range(nx):
                cx = (xs[i] + xs[i + 1]) / 2.0
                if rect["xmin"] <= cx < rect["xmax"]:
                    measured_cells[(i, j)] = rect["kind"]

    def state_of(i: int, j: int) -> int:
        """实测只补冲突和缺判；已有确定判读（积水/干地）不受实测影响。"""
        base = survey.grid[j][i][1]
        if base in UNCERTAIN_STATES and (i, j) in measured_cells:
            return WATER if measured_cells[(i, j)] == MEASURED_WATER else DRY
        return base

    def neighbors(i: int, j: int) -> Iterable[Tuple[int, int]]:
        # 四点邻接：共享一段正长度边，角点相接不算相连
        if i > 0:
            yield i - 1, j
        if i < nx - 1:
            yield i + 1, j
        if j > 0:
            yield i, j - 1
        if j < ny - 1:
            yield i, j + 1

    def component(
        start: Tuple[int, int],
        passable: Iterable[int],
        blocked_cells: Iterable[Tuple[int, int]] = (),
    ) -> Set[Tuple[int, int]]:
        passable = set(passable)
        blocked = set(blocked_cells)
        seen = {start}
        queue = deque([start])
        while queue:
            i, j = queue.popleft()
            for nb in neighbors(i, j):
                if nb in seen or nb in blocked:
                    continue
                if state_of(*nb) in passable:
                    seen.add(nb)
                    queue.append(nb)
        return seen

    def group_cells(cell_set: Set[Tuple[int, int]], group_type: int) -> List[dict]:
        """把同类型的单元按共边并成片区，给出外接最小矩形与组成矩形。"""
        seen: Set[Tuple[int, int]] = set()
        groups: List[dict] = []
        for start in sorted(cell_set):
            if start in seen:
                continue
            comp = {start}
            seen.add(start)
            queue = deque([start])
            while queue:
                i, j = queue.popleft()
                for nb in neighbors(i, j):
                    if nb in cell_set and nb not in seen:
                        seen.add(nb)
                        comp.add(nb)
                        queue.append(nb)
            group = _describe_group(comp, survey)
            group["type"] = STATE_LABELS[group_type]
            group["types"] = [STATE_LABELS[group_type]]
            groups.append(group)
        groups.sort(key=lambda g: (g["ymin"], g["xmin"]))
        return groups

    # ---- 选点状态 --------------------------------------------------------
    point_report: Dict[str, dict] = {}
    for name, point in points.items():
        loc = locate(point)
        if point is None:
            point_report[name] = {"point": None, "valid": False, "reason": "未填写选点"}
            continue
        if loc is None:
            point_report[name] = {
                "point": list(point), "valid": False,
                "reason": "选点不在核查范围内",
            }
            continue
        pre_s, _, _, post_frames = survey.grid[loc[1]][loc[0]]
        base_post_s = survey.grid[loc[1]][loc[0]][1]
        post_s = state_of(*loc)
        measured_applied = post_s != base_post_s
        # 选点自身必须是确定积水；只有实测能把冲突/缺判补成积水
        valid = post_s == WATER
        report = {
            "point": list(point),
            "valid": valid,
            "cell": {
                "xmin": xs[loc[0]], "ymin": ys[loc[1]],
                "xmax": xs[loc[0] + 1], "ymax": ys[loc[1] + 1],
            },
            "pre_state": pre_s,
            "pre_label": STATE_LABELS[pre_s],
            "post_state": post_s,
            "post_label": STATE_LABELS[post_s],
            "measured_applied": measured_applied,
            "post_frames": list(post_frames),
        }
        if not valid:
            if measured_applied:
                report["reason"] = "该点经实测标为干地，不能确认为积水"
            elif base_post_s == DRY:
                report["reason"] = "该点灾后判读为干地，不能确认为积水"
            else:
                report["reason"] = (
                    f"该点灾后为{STATE_LABELS[base_post_s]}，"
                    "且未被实测补为积水，不能确认为积水"
                )
        point_report[name] = report

    invalid_names = [n for n in ("a", "b") if not point_report[n]["valid"]]

    def collect_groups(state: int) -> List[dict]:
        cell_set = {
            (i, j) for j in range(ny) for i in range(nx) if state_of(i, j) == state
        }
        return group_cells(cell_set, state) if cell_set else []

    conflict_groups = collect_groups(CONFLICT)
    missing_groups = collect_groups(MISSING)
    uncertain_groups = conflict_groups + missing_groups

    def public_groups(groups: Sequence[dict]) -> List[dict]:
        return [{k: v for k, v in g.items() if k != "cells"} for g in groups]

    result: dict = {
        "points": point_report,
        "measured": measured,
        "verdict": VERDICT_PENDING,
        "verdict_label": VERDICT_LABELS[VERDICT_PENDING],
        "summary": "",
        "must_cut_groups": [],
        "has_necessary_group": False,
        "conflict_groups": public_groups(conflict_groups),
        "missing_groups": public_groups(missing_groups),
        "uncertain_groups": public_groups(uncertain_groups),
        "state_labels": {str(k): v for k, v in STATE_LABELS.items()},
        "measured_labels": dict(MEASURED_LABELS),
    }

    if invalid_names:
        missing_points = [n for n in invalid_names if point_report[n]["point"] is None]
        if missing_points:
            names = "、".join("选点" + n.upper() for n in missing_points)
            result["summary"] = f"请补齐{names}的整数米坐标后核查连通。"
            result["awaiting_points"] = True
            return result
        names = "、".join("选点" + n.upper() for n in invalid_names)
        reasons = "；".join(point_report[n]["reason"] for n in invalid_names)
        result["verdict"] = VERDICT_WITHDRAWN
        result["verdict_label"] = VERDICT_LABELS[VERDICT_WITHDRAWN]
        result["summary"] = f"{names} 不能确认为积水（{reasons}），连通结论已撤下。"
        result["withdrawn"] = True
        return result

    loc_a = locate(point_a)
    loc_b = locate(point_b)
    assert loc_a is not None and loc_b is not None

    water_reach = component(loc_a, CERTAIN_PASSABLE)
    if loc_b in water_reach:
        result["verdict"] = VERDICT_CONNECTED
        result["verdict_label"] = VERDICT_LABELS[VERDICT_CONNECTED]
        result["summary"] = "只经确定积水即可连通，两点相通已证实。"
        return result

    uncertain_reach = component(loc_a, OPTIMISTIC_PASSABLE)
    if loc_b not in uncertain_reach:
        result["verdict"] = VERDICT_DISCONNECTED
        result["verdict_label"] = VERDICT_LABELS[VERDICT_DISCONNECTED]
        result["summary"] = (
            "即使把冲突和缺判都当作可通行，两点仍走不通，判为不连通。"
        )
        return result

    # 待核：逐个把一片冲突/缺判片区单独判成干地（其余仍可通行），
    # 若两点因此断开，则该片区是「单独判成干地就会断开两点」的必经片区。
    # 「单独」指该片区之外全部按可通行处理，因此面积更大、包含其他
    # 片区通道的片区不会因为「内部另有通道」被误判。
    must_cut: List[dict] = []
    for group in uncertain_groups:
        comp = set(group["cells"])
        if loc_b not in component(loc_a, OPTIMISTIC_PASSABLE, comp):
            must_cut.append(group)
    result["must_cut_groups"] = public_groups(must_cut)
    result["has_necessary_group"] = bool(must_cut)
    if must_cut:
        result["summary"] = (
            "确定积水尚不能连通；下列冲突/缺判片区只要单独判成干地就会断开两点。"
        )
    else:
        result["summary"] = (
            "确定积水尚不能连通，且不存在「单独判成干地就会断开两点」的冲突/缺判片区："
            "没有单片必经，仍需多个片区共同判定或补充实测。"
        )
    return result


def _describe_group(cells: Set[Tuple[int, int]], survey: Survey) -> dict:
    """把一个共边连通片区汇总为外接矩形与组成矩形描述。"""
    xs, ys = survey.xs, survey.ys
    xmin = min(xs[i] for i, _ in cells)
    xmax = max(xs[i + 1] for i, _ in cells)
    ymin = min(ys[j] for _, j in cells)
    ymax = max(ys[j + 1] for _, j in cells)

    # 组成矩形：先按网格行求同状态的最大横向条带，再把上下相邻且
    # x 范围、状态相同的条带纵向合并，得到不重叠的最大矩形。
    row_runs: Dict[int, List[Tuple[int, int, int]]] = {}
    for j in sorted({j for _, j in cells}):
        row_idx = sorted(i for i, jj in cells if jj == j)
        starts = [row_idx[0]]
        for prev, cur in zip(row_idx, row_idx[1:]):
            if cur != prev + 1:
                starts.append(cur)
        bounds = starts + [None]
        for k in range(len(starts)):
            start = bounds[k]
            end = (bounds[k + 1] if bounds[k + 1] is not None else row_idx[-1] + 1)
            state = survey.grid[j][start][1]
            row_runs.setdefault(j, []).append((start, end, state))

    merged: List[dict] = []
    previous: Dict[Tuple[int, int, int], dict] = {}
    for j in sorted(row_runs):
        current: Dict[Tuple[int, int, int], dict] = {}
        for start, end, state in row_runs[j]:
            key = (start, end, state)
            if key in previous:
                rect = previous[key]
                rect["ymax"] = ys[j + 1]
            else:
                rect = {
                    "xmin": xs[start],
                    "ymin": ys[j],
                    "xmax": xs[end],
                    "ymax": ys[j + 1],
                    "types": [STATE_LABELS[state]],
                }
                merged.append(rect)
            current[key] = rect
        previous = current

    for rect in merged:
        rect["area"] = (rect["xmax"] - rect["xmin"]) * (rect["ymax"] - rect["ymin"])
    return {
        "xmin": xmin,
        "ymin": ymin,
        "xmax": xmax,
        "ymax": ymax,
        "area": (xmax - xmin) * (ymax - ymin),
        "cell_count": len(cells),
        "cells": sorted(cells),
        "pieces": merged,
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
