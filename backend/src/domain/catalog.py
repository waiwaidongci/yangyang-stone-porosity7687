"""Deterministic demo neighbor libraries for the A23 handover scenario.

The catalog is derived from the seeded ``limestone-coupon-a23.csv`` batch and
the *same* fixed holdout split used by :mod:`src.domain.algorithm`. Every
candidate only supplies alternative reference slices for the local neighbor
route; the holdout slices themselves never change.

The candidates are intentionally shaped to exercise every handover rule:

* ``a23-original`` — the incumbent library: the batch's own fold reference
  slices (the baseline the station currently runs).
* ``a23-safety-core`` — a saturation-post curated core of high-measured-porosity
  slices; it keeps every safety watch slice flagged and dominates the ordinary
  archives on the two miss axes.
* ``a23-compact-45`` / ``a23-wide-110`` / ``a23-shared-every5`` — ordinary
  neighbor archives of different sizes, all sharing most slice ids with the
  original library (so shared references cost one slot).
* ``a23-archive-drift`` — a neighboring archive whose porosity labels drifted
  during a recalibration; its holdout MAE fails the original 3.5 gate.
"""
from __future__ import annotations

import copy
from typing import Any, Sequence

import numpy as np

from src.domain import algorithm

ORIGINAL_CODE = "a23-original"
SAFETY_CORE_CODE = "a23-safety-core"
DRIFT_CODE = "a23-archive-drift"

SAFETY_CORE_POROSITY = 26.0


def _subset(rows: Sequence[dict[str, Any]], indices: np.ndarray) -> list[dict[str, Any]]:
    return [copy.deepcopy(rows[i]) for i in indices]


def demo_library_specs(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the deterministic catalog specification (without database ids)."""
    train_idx, _test_idx = algorithm.holdout_indices(len(rows))
    train_rows = [copy.deepcopy(rows[i]) for i in train_idx]

    safety_core = [
        copy.deepcopy(row) for row in train_rows if float(row["porosity_pct"]) >= SAFETY_CORE_POROSITY
    ]

    compact_rng = np.random.default_rng(20261206)
    compact_idx = compact_rng.choice(len(train_rows), size=min(45, len(train_rows)), replace=False)
    compact = _subset(train_rows, compact_idx)

    wide_rng = np.random.default_rng(41027)
    wide_idx = wide_rng.choice(len(train_rows), size=min(110, len(train_rows)), replace=False)
    wide = _subset(train_rows, wide_idx)

    shared = [copy.deepcopy(row) for position, row in enumerate(train_rows) if position % 5 == 0]

    drift = [copy.deepcopy(row) for row in train_rows]
    for row in drift:
        row["porosity_pct"] = round(min(55.0, float(row["porosity_pct"]) + 12.0), 6)

    return [
        {
            "code": ORIGINAL_CODE,
            "name": "A23 原库·堆叠近邻参照片",
            "kind": "original",
            "meta_alpha": 2.0,
            "description": "当前在用库：A23 同批折外堆叠的近邻参考片。",
            "rows": train_rows,
        },
        {
            "code": SAFETY_CORE_CODE,
            "name": "A23 饱水强化近邻库",
            "kind": "candidate",
            "meta_alpha": 2.0,
            "description": "饱水岗 curated 高实测孔隙片核心参考集，兼顾两路分歧片。",
            "rows": safety_core,
        },
        {
            "code": "a23-compact-45",
            "name": "A23 紧凑近邻库（45 片）",
            "kind": "candidate",
            "meta_alpha": 2.0,
            "description": "随机抽取的紧凑归档，槽位占用小。",
            "rows": compact,
        },
        {
            "code": "a23-wide-110",
            "name": "A23 宽幅近邻库（110 片）",
            "kind": "candidate",
            "meta_alpha": 2.0,
            "description": "大样本邻站归档，精度接近原库。",
            "rows": wide,
        },
        {
            "code": "a23-shared-every5",
            "name": "A23 共用抽样库（每 5 取 1）",
            "kind": "candidate",
            "meta_alpha": 2.0,
            "description": "与原库大量共用片的抽样归档，用于校验共用参照片只占一位。",
            "rows": shared,
        },
        {
            "code": DRIFT_CODE,
            "name": "A23 邻站漂移归档（标签失准）",
            "kind": "candidate",
            "meta_alpha": 2.0,
            "description": "邻站重标定后孔隙标签整体漂移，预期过不了原 MAE 门槛。",
            "rows": drift,
        },
    ]
