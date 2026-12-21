#!/usr/bin/env python3
"""
drawing_tools.py — Persistent interactive Trend Lines, Horizontal Support/Resistance
Levels, and Support/Resistance Zones for Plotly/Dash charts.

Supports creation, selection/editing via Plotly relayoutData, deletion, JSON file
persistence, and exact coordinate rendering across pan/zoom scales.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from typing import Any, Dict, List, Optional, Tuple


class DrawingStore:
    """Thread-safe JSON persistence for interactive technical drawings."""

    def __init__(self, path: str = os.path.join("live_streak", "chart_drawings.json")):
        self.path = path
        self._lock = threading.Lock()
        self._drawings: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not os.path.isfile(self.path):
                self._drawings = []
                return
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    self._drawings = [d for d in data if isinstance(d, dict) and "id" in d]
            except Exception:
                self._drawings = []

    def _save(self) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._drawings, f, indent=2)
        os.replace(tmp, self.path)

    def list_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(d) for d in self._drawings]

    def add_trendline(
        self,
        x0: Any,
        y0: float,
        x1: Any,
        y1: float,
        color: str = "#2962ff",
        label: str = "",
        width: float = 2.0,
    ) -> Dict[str, Any]:
        item = {
            "id": str(uuid.uuid4())[:8],
            "type": "trendline",
            "x0": x0,
            "y0": float(y0),
            "x1": x1,
            "y1": float(y1),
            "color": color,
            "width": float(width),
            "label": label or "Trend",
        }
        with self._lock:
            self._drawings.append(item)
            self._save()
        return dict(item)

    def add_sr_level(
        self,
        y: float,
        kind: str = "resistance",
        color: Optional[str] = None,
        label: str = "",
    ) -> Dict[str, Any]:
        default_col = "#f23645" if kind == "resistance" else "#089981"
        item = {
            "id": str(uuid.uuid4())[:8],
            "type": "sr_level",
            "kind": kind,
            "y": float(y),
            "color": color or default_col,
            "label": label or f"{'R' if kind == 'resistance' else 'S'} ({float(y):.2f}x)",
        }
        with self._lock:
            self._drawings.append(item)
            self._save()
        return dict(item)

    def add_sr_zone(
        self,
        x0: Any,
        x1: Any,
        y0: float,
        y1: float,
        kind: str = "support",
        color: Optional[str] = None,
        label: str = "",
    ) -> Dict[str, Any]:
        low, high = sorted([float(y0), float(y1)])
        default_col = "#089981" if kind == "support" else "#f23645"
        item = {
            "id": str(uuid.uuid4())[:8],
            "type": "sr_zone",
            "kind": kind,
            "x0": x0,
            "x1": x1,
            "y0": low,
            "y1": high,
            "color": color or default_col,
            "label": label or f"{kind.title()} Zone {low:.2f}–{high:.2f}x",
        }
        with self._lock:
            self._drawings.append(item)
            self._save()
        return dict(item)

    def delete_by_id(self, drawing_id: str) -> bool:
        with self._lock:
            before = len(self._drawings)
            self._drawings = [d for d in self._drawings if d.get("id") != drawing_id]
            if len(self._drawings) != before:
                self._save()
                return True
        return False

    def clear_all(self) -> None:
        with self._lock:
            self._drawings = []
            self._save()

    def apply_plotly_relayout_edits(self, relayout_data: Optional[Dict[str, Any]]) -> bool:
        """
        Sync interactive Plotly shape edits (dragged endpoints / moved horizontal lines /
        resized S/R rectangles) back into the persistent JSON store.
        """
        if not relayout_data or not isinstance(relayout_data, dict):
            return False

        changed = False
        with self._lock:
            for key, val in relayout_data.items():
                if not key.startswith("shapes["):
                    continue
                try:
                    idx_part, attr = key.split("].", 1)
                    idx = int(idx_part[len("shapes[") :])
                except Exception:
                    continue
                if idx < 0 or idx >= len(self._drawings):
                    continue
                d = self._drawings[idx]
                if d["type"] == "sr_level" and attr in ("y0", "y1"):
                    d["y"] = float(val)
                    prefix = "R" if d.get("kind") == "resistance" else "S"
                    d["label"] = f"{prefix} ({float(val):.2f}x)"
                    changed = True
                elif attr in ("x0", "x1"):
                    d[attr] = val
                    changed = True
                elif attr in ("y0", "y1"):
                    d[attr] = float(val)
                    if d.get("type") == "sr_zone":
                        lo, hi = sorted([float(d["y0"]), float(d["y1"])])
                        kind = str(d.get("kind", "support"))
                        d["label"] = f"{kind.title()} Zone {lo:.2f}–{hi:.2f}x"
                    changed = True

            if changed:
                self._save()
        return changed

    def to_plotly_shapes_and_annotations(
        self,
        x_min: Any,
        x_max: Any,
        xref: str = "x",
        yref: str = "y",
        x_resolver: Any = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Convert stored drawings into editable Plotly shapes & right-edge labels."""
        shapes: List[Dict[str, Any]] = []
        annotations: List[Dict[str, Any]] = []

        def _rx(v: Any) -> Any:
            return x_resolver(v) if x_resolver is not None else v

        with self._lock:
            items = [dict(d) for d in self._drawings]

        for d in items:
            dtype = d.get("type")
            col = d.get("color", "#2962ff")
            if dtype == "trendline":
                shapes.append(
                    {
                        "type": "line",
                        "xref": xref,
                        "yref": yref,
                        "x0": _rx(d["x0"]),
                        "y0": d["y0"],
                        "x1": _rx(d["x1"]),
                        "y1": d["y1"],
                        "line": {"color": col, "width": d.get("width", 2.0)},
                        "editable": True,
                    }
                )
            elif dtype == "sr_level":
                shapes.append(
                    {
                        "type": "line",
                        "xref": xref,
                        "yref": yref,
                        "x0": x_min,
                        "x1": x_max,
                        "y0": d["y"],
                        "y1": d["y"],
                        "line": {"color": col, "width": 1.6, "dash": "dot"},
                        "editable": True,
                    }
                )
                annotations.append(
                    {
                        "x": 1.0,
                        "xref": "paper",
                        "y": d["y"],
                        "yref": yref,
                        "text": f" {d.get('label', '')} ",
                        "showarrow": False,
                        "xanchor": "left",
                        "font": {"size": 10, "color": "#ffffff"},
                        "bgcolor": col,
                        "borderpad": 2,
                    }
                )
            elif dtype == "sr_zone":
                rgba = _hex_to_rgba(col, 0.14)
                x0_r = _rx(d["x0"])
                x1_r = _rx(d["x1"])
                shapes.append(
                    {
                        "type": "rect",
                        "xref": xref,
                        "yref": yref,
                        "x0": x0_r,
                        "x1": x1_r,
                        "y0": d["y0"],
                        "y1": d["y1"],
                        "fillcolor": rgba,
                        "line": {"color": col, "width": 1.0},
                        "editable": True,
                    }
                )
                annotations.append(
                    {
                        "x": x0_r,
                        "xref": xref,
                        "y": d["y1"],
                        "yref": yref,
                        "text": d.get("label", "Zone"),
                        "showarrow": False,
                        "xanchor": "left",
                        "yanchor": "bottom",
                        "font": {"size": 10, "color": col},
                    }
                )

        return shapes, annotations


def _hex_to_rgba(hex_color: str, alpha: float) -> str:
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return f"rgba(41, 98, 255, {alpha})"
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r}, {g}, {b}, {alpha})"
