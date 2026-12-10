"""无成本修订：已计价明细成本归属与计价基础锁定。"""
from __future__ import annotations

import pytest

from blueprints.purchase_order_pure import (
    PurchaseOrderError,
    merge_nocost_revise_lines,
)


def test_merge_allows_qty_note_keeps_cost():
    existing = [{
        "line_no": "01", "item_id": 1, "quantity": 2.0, "unit": "件",
        "factor": 1.0, "unit_cost": 4.5, "note": "a",
    }]
    out = merge_nocost_revise_lines(existing, [{
        "line_no": "01", "item_id": 1, "quantity": 3, "unit": "件",
        "factor": 1, "note": "b",
    }])
    assert len(out) == 1
    assert out[0]["quantity"] == 3.0
    assert out[0]["unit_cost"] == 4.5
    assert out[0]["note"] == "b"
    assert out[0]["item_id"] == 1


def test_merge_rejects_item_change_on_priced_line():
    existing = [{
        "line_no": "01", "item_id": 1, "quantity": 2.0, "unit": "件",
        "factor": 1.0, "unit_cost": 4.5, "note": None,
    }]
    with pytest.raises(PurchaseOrderError) as exc:
        merge_nocost_revise_lines(existing, [{
            "line_no": "01", "item_id": 2, "quantity": 2, "unit": "件",
            "factor": 1,
        }])
    assert exc.value.code == "priced_line_item_locked"


def test_merge_rejects_basis_change_on_priced_line():
    existing = [{
        "line_no": "01", "item_id": 1, "quantity": 2.0, "unit": "件",
        "factor": 1.0, "unit_cost": 4.5, "note": None,
    }]
    with pytest.raises(PurchaseOrderError) as exc:
        merge_nocost_revise_lines(existing, [{
            "line_no": "01", "item_id": 1, "quantity": 2, "unit": "箱",
            "factor": 1,
        }])
    assert exc.value.code == "priced_line_basis_locked"


def test_merge_rejects_delete_priced_line_via_renumber():
    existing = [{
        "line_no": "01", "item_id": 1, "quantity": 2.0, "unit": "件",
        "factor": 1.0, "unit_cost": 4.5, "note": None,
    }]
    with pytest.raises(PurchaseOrderError) as exc:
        merge_nocost_revise_lines(existing, [{
            "line_no": "02", "item_id": 1, "quantity": 2, "unit": "件",
            "factor": 1,
        }])
    assert exc.value.code == "priced_line_required"


def test_merge_unpriced_allows_item_change_and_keeps_sibling():
    existing = [
        {
            "line_no": "01", "item_id": 1, "quantity": 2.0, "unit": "件",
            "factor": 1.0, "unit_cost": None, "note": None,
        },
        {
            "line_no": "02", "item_id": 2, "quantity": 5.0, "unit": "件",
            "factor": 1.0, "unit_cost": 9.0, "note": "keep",
        },
    ]
    out = merge_nocost_revise_lines(existing, [{
        "line_no": "01", "item_id": 3, "quantity": 4, "unit": "袋",
        "factor": 2, "note": "x",
    }])
    assert len(out) == 2
    assert out[0]["line_no"] == "01"
    assert out[0]["item_id"] == 3
    assert out[0]["unit_cost"] is None
    assert out[1]["line_no"] == "02"
    assert out[1]["unit_cost"] == 9.0
    assert out[1]["quantity"] == 5.0
