"""Flask 核查页应用。

状态保存在服务端内存会话中（cookie 只存随机会话 ID）：核查矩形、两期已
解析的判读记录、每期临时排除片号。记录最多 80 条，放在 cookie 会触及
4KB 上限，因此不放客户端。上传/校验失败时只返回错误，不修改既有状态，
从而保留当前可查看的结果。

内存会话与 docker-compose 中的单 worker（多线程）部署匹配；多实例部署
应换成 Redis 等共享存储。
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import OrderedDict
from typing import Dict, List, Tuple

from flask import Flask, jsonify, render_template, request

from . import logic
from .logic import CSVParseError, MAX_RECORDS_PER_PERIOD, PERIODS, Record

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(
    __name__,
    template_folder=os.path.join(_ROOT, "templates"),
    static_folder=os.path.join(_ROOT, "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024  # 4MB，CSV 足够

_COOKIE_NAME = "survey_sid"
_MAX_SESSIONS = 2000
_SESSION_TTL_SECONDS = 12 * 3600
_sessions: "OrderedDict[str, tuple]" = OrderedDict()  # sid -> (expire_at, state)
_sessions_lock = threading.Lock()


def _new_state() -> dict:
    return {
        "bbox": None,  # [xmin, ymin, xmax, ymax]
        "records": {"pre": [], "post": []},
        "uploaded": {"pre": False, "post": False},
        "filenames": {"pre": None, "post": None},
        "exclusions": {"pre": [], "post": []},
    }


def get_state() -> dict:
    """取得当前会话状态；不存在则新建并通过 cookie 绑定随机会话 ID。"""
    sid = request.cookies.get(_COOKIE_NAME)
    now = time.time()
    with _sessions_lock:
        entry = _sessions.get(sid) if sid else None
        if entry is not None and entry[0] > now:
            _sessions.move_to_end(sid)
            state = entry[1]
        else:
            sid = secrets.token_urlsafe(24)
            state = _new_state()
            _sessions[sid] = (now + _SESSION_TTL_SECONDS, state)
            while len(_sessions) > _MAX_SESSIONS:
                _sessions.popitem(last=False)
        request._survey_sid = sid  # type: ignore[attr-defined]
    # 兼容旧结构
    for key, default in _new_state().items():
        if key not in state:
            state[key] = default
    return state


def bind_session_cookie(response):
    """把新建/既有会话 ID 写入 HttpOnly cookie。"""
    sid = getattr(request, "_survey_sid", None)
    if sid:
        response.set_cookie(
            _COOKIE_NAME,
            sid,
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
        )
    return response


@app.after_request
def _attach_session_cookie(response):
    return bind_session_cookie(response)


def _records_from_dicts(items: List[dict]) -> List[Record]:
    return [
        Record(
            frame=it["frame"],
            priority=it["priority"],
            xmin=it["xmin"],
            ymin=it["ymin"],
            xmax=it["xmax"],
            ymax=it["ymax"],
            result=it["result"],
        )
        for it in items
    ]


def _parse_bbox(payload: dict) -> Tuple[int, int, int, int]:
    keys = ("xmin", "ymin", "xmax", "ymax")
    values: List[int] = []
    for key in keys:
        raw = payload.get(key)
        text = str(raw).strip() if raw is not None else ""
        if not logic._INT_RE.match(text):  # 复用整数校验规则
            raise ValueError(f"核查范围 {key} 必须是整数米，收到：{raw!r}")
        values.append(int(text))
    xmin, ymin, xmax, ymax = values
    if xmin >= xmax or ymin >= ymax:
        raise ValueError("核查范围无效：要求 xmin<xmax 且 ymin<ymax")
    return xmin, ymin, xmax, ymax


def _build_view(state: dict) -> dict:
    """组装前端所需状态；条件不足时 result 为 None。"""
    view = {
        "bbox": state["bbox"],
        "uploaded": dict(state["uploaded"]),
        "filenames": dict(state["filenames"]),
        "exclusions": {p: list(state["exclusions"].get(p, [])) for p in PERIODS},
        "max_records": MAX_RECORDS_PER_PERIOD,
        "period_labels": logic.PERIOD_LABELS,
        "records": {
            p: [Record(**r).to_dict() for r in state["records"].get(p, [])]
            for p in PERIODS
        },
        "result": None,
    }
    if state["bbox"] is not None and all(state["uploaded"].values()):
        records_by_period = {p: _records_from_dicts(state["records"][p]) for p in PERIODS}
        view["result"] = logic.compute(
            records_by_period,
            tuple(state["bbox"]),  # type: ignore[arg-type]
            state["exclusions"],
        )
    return view


@app.get("/")
def index():
    get_state()  # 确保会话初始化
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    return jsonify(_build_view(get_state()))


@app.post("/api/bbox")
def api_bbox():
    state = get_state()
    payload = request.get_json(silent=True) or {}
    try:
        bbox = _parse_bbox(payload)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    # 成功才覆盖，失败保留旧范围与全部结果
    state["bbox"] = list(bbox)
    return jsonify({"ok": True, "state": _build_view(state)})


@app.post("/api/upload/<period>")
def api_upload(period: str):
    if period not in PERIODS:
        return jsonify({"ok": False, "error": "未知的影像期别"}), 400
    state = get_state()
    file = request.files.get("file")
    if file is None or file.filename == "":
        # 未选择文件：不动现有状态与结果
        return jsonify({"ok": False, "error": "未选择 CSV 文件，当前结果已保留"}), 400
    try:
        raw = file.read()
        text = logic.decode_csv_bytes(raw)
        records = logic.parse_csv(text)
    except CSVParseError as exc:
        # 解析失败：不修改任何状态，当前结果继续可看
        return jsonify({"ok": False, "error": f"上传失败：{exc}（当前结果已保留）"}), 400
    except Exception as exc:  # 防御性兜底，同样不触碰状态
        return jsonify({"ok": False, "error": f"上传失败：{exc}（当前结果已保留）"}), 400

    state["records"][period] = [r.__dict__ for r in records]
    state["uploaded"][period] = True
    state["filenames"][period] = file.filename
    # 新数据与旧排除可能已不匹配，重置该期排除清单
    state["exclusions"][period] = []
    return jsonify({"ok": True, "state": _build_view(state)})


@app.post("/api/exclusions")
def api_exclusions():
    state = get_state()
    payload = request.get_json(silent=True) or {}
    new_exclusions: Dict[str, List[str]] = {}
    for period in PERIODS:
        frames = payload.get(period, [])
        if not isinstance(frames, list) or not all(isinstance(f, str) for f in frames):
            return jsonify({"ok": False, "error": "排除片号必须是字符串数组"}), 400
        known = {r["frame"] for r in state["records"].get(period, [])}
        unknown = [f for f in frames if f not in known]
        if unknown:
            return jsonify(
                {"ok": False, "error": f"{logic.PERIOD_LABELS[period]}不存在片号：{'、'.join(unknown)}"}
            ), 400
        # 去重保序
        new_exclusions[period] = list(dict.fromkeys(frames))
    state["exclusions"] = new_exclusions
    return jsonify({"ok": True, "state": _build_view(state)})


@app.get("/api/sample/<period>")
def api_sample(period: str):
    if period not in PERIODS:
        return jsonify({"ok": False, "error": "未知的影像期别"}), 404
    csv_text = logic.sample_csv(period)
    from flask import Response

    return Response(
        "\ufeff" + csv_text,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="sample_{period}.csv"'
        },
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
