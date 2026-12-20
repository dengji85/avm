# -*- coding: utf-8 -*-
"""整库重算文件名标签：后台线程 + 进度轮询 + 可取消。

为什么单独成模块：
  * 大库上逐部读取文件名、跑规则、写关联是分钟级任务，同步 HTTP 会超时；
  * 复用 poster_job / translate_job 的状态契约（running/total/done/percent/cancel），
    路由层只留薄壳，不把有状态任务塞进 api.py。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict

from . import tag_rules
from .config import load_config
from .db import db
from .threadpool import submit_long

_JOB: Dict[str, Any] = {
    "running": False,
    "total": 0,
    "done": 0,
    "percent": 0,
    "tagged": 0,
    "failed": 0,
    "message": "",
    "cancel": False,
    "started_at": 0,
    "finished_at": 0,
}

_LOCK = threading.Lock()


def state() -> Dict[str, Any]:
    with _LOCK:
        return dict(_JOB)


def _set(**fields: Any) -> None:
    with _LOCK:
        _JOB.update(fields)


def start() -> Dict[str, Any]:
    """启动整库回填；已在跑时直接返回当前进度（幂等，防重复点击）。"""
    with _LOCK:
        if _JOB.get("running"):
            return dict(_JOB)
        _JOB.update({
            "running": True, "total": 0, "done": 0, "percent": 0,
            "tagged": 0, "failed": 0, "message": "准备中…", "cancel": False,
            "started_at": int(time.time()), "finished_at": 0,
        })
    submit_long(_run)
    return state()


def cancel() -> Dict[str, Any]:
    _set(cancel=True, message="正在取消…")
    return state()


def _run() -> None:
    """逐部重算文件名标签。异常按单部吞掉，不影响整批。"""
    try:
        cfg = load_config(refresh=True)
        with db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, folder FROM movies ORDER BY id").fetchall()]
        total = len(rows)
        _set(total=total, message="已开始…" if total else "没有需要处理的影片")
        tagged = failed = 0
        with db() as conn:
            for idx, row in enumerate(rows, 1):
                if state().get("cancel"):
                    _set(message="已取消",
                         percent=int((idx - 1) * 100 / total) if total else 100)
                    break
                try:
                    hits = tag_rules.apply_for_movie(
                        conn, int(row["id"]), folder=str(row.get("folder") or ""), cfg=cfg)
                    tagged += len(hits)
                except Exception:
                    failed += 1
                try:
                    conn.commit()
                except Exception:
                    pass
                _set(done=idx, tagged=tagged, failed=failed,
                     percent=int(idx * 100 / total) if total else 100,
                     message=f"已处理 {idx}/{total}")
        _set(running=False, finished_at=int(time.time()),
             message=f"完成：{tagged} 个文件标签" + (f"，{failed} 部失败" if failed else ""))
        try:
            from . import notify
            notify.event("task_done", "片匣：文件名标签重算完成",
                         f"处理 {tagged} 个文件标签" + (f"，{failed} 部失败" if failed else ""),
                         url="/#/maintenance")
        except Exception:  # noqa: BLE001 通知失败不影响任务
            pass
    except Exception as exc:                       # 任务级异常写进状态，不外抛
        _set(running=False, finished_at=int(time.time()), message=f"失败：{exc}")
