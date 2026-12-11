"""Check that a malformed catalog page leaves other assembly items verifiable."""

import io
import json
from pathlib import Path
import runpy
from unittest.mock import patch

stock = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/check-smt-stock.py")
)


def response(page):
    return io.BytesIO(
        json.dumps({"code": 200, "data": {"componentPageInfo": page}}).encode()
    )


with patch(
    "urllib.request.urlopen",
    side_effect=[
        response(None),
        response({"total": 1, "list": [None]}),
        response({"total": 0, "list": []}),
        response({"total": 1, "list": [{"componentCode": "C4", "stockCount": 0}]}),
    ],
):
    rows = {code: stock["query"](code) for code in ("C1", "C2", "C3", "C4")}

assert [row["lookup"] for row in rows.values()] == [
    "unverified",
    "unverified",
    "not-listed",
    "listed",
]
assert rows["C4"]["stock"] == 0
print("4 SMT catalog response cases passed")
