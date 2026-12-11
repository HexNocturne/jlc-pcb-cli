"""Query JLCPCB's public international assembly inventory by exact C number."""

import argparse
from collections import Counter
import concurrent.futures
from datetime import datetime, timezone
import json
import re
import time
from pathlib import Path
import urllib.error
import urllib.request

URL = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
FIELDS = {
    "componentCode": "code",
    "componentModelEn": "mpn",
    "componentBrandEn": "manufacturer",
    "componentSpecificationEn": "package",
    "componentLibraryType": "library",
    "stockCount": "stock",
    "isBuyComponent": "purchaseFlag",
    "allowPostFlag": "consignmentFlag",
    "leastPatchNumber": "minimumPatchReported",
    "lossNumber": "lossReported",
}


def query_once(code):
    payload = dict(keyword=code, currentPage=1, pageSize=10, componentLibraryType="")
    request = urllib.request.Request(
        URL,
        json.dumps(payload).encode(),
        {"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.load(response)
        if not isinstance(body, dict):
            raise ValueError("Malformed JLCPCB response")
        if body.get("code") != 200:
            raise ValueError(f"JLCPCB response code {body.get('code')}")
        page = body["data"]["componentPageInfo"]
        if not isinstance(page, dict) or not isinstance(page.get("list"), list):
            raise ValueError("Missing component records")
        records = page["list"]
        if any(not isinstance(entry, dict) for entry in records):
            raise ValueError("Malformed component record")
        hits = [entry for entry in records if entry.get("componentCode") == code]
        if not hits:
            if int(page["total"]) > len(page["list"]):
                raise ValueError("Search page did not exhaust nonexact candidates")
            return {"code": code, "lookup": "not-listed"}
        if len(hits) != 1:
            raise ValueError("Multiple exact matches")
        matched = {alias: hits[0].get(key) for key, alias in FIELDS.items()}
        stock = matched["stock"]
        if not isinstance(stock, int) or isinstance(stock, bool) or stock < 0:
            raise ValueError("Invalid public stock field")
        return {**matched, "lookup": "listed"}
    except (ValueError, KeyError, TypeError) as error:
        return {"code": code, "lookup": "unverified", "error": str(error)}


def query(code):
    for attempt in range(3):
        try:
            return query_once(code)
        except (TimeoutError, OSError) as error:
            retryable = not isinstance(error, urllib.error.HTTPError) or error.code in {
                429,
                500,
                502,
                503,
                504,
            }
            if attempt == 2 or not retryable:
                return {"code": code, "lookup": "unverified", "error": str(error)}
            time.sleep(attempt + 1)


def screen_stock(selection, stock, board_count):
    demand = Counter()
    for item in selection:
        if item.get("code") and item["mount"] not in {"boardOnly", "dnp"}:
            demand[item["code"]] += len(item["references"]) * board_count
    rows = []
    for item in selection:
        code, mount = item.get("code"), item["mount"]
        result = stock.get(code, {"lookup": "no-c-code", "code": code})
        needed = (
            0
            if mount in {"boardOnly", "dnp"}
            else len(item["references"]) * board_count
        )
        enough = (
            result["stock"] >= demand[code]
            if result["lookup"] == "listed" and needed
            else None
        )
        exact = (result.get("mpn") or "").casefold() == (
            item.get("mpn") or ""
        ).casefold()
        if mount != "smd":
            screen = "separate-process"
        elif result["lookup"] != "listed":
            screen = result["lookup"]
        elif not exact:
            screen = "mpn-mismatch"
        elif not enough:
            screen = "stock-shortfall"
        elif str(result.get("purchaseFlag")) != "1":
            screen = "purchase-review"
        else:
            screen = "public-catalog-candidate"
        rows.append(
            dict(
                references=item["references"],
                mount=mount,
                expectedMpn=item.get("mpn"),
                boardDemand=needed,
                skuDemand=demand[code] if code else None,
                stockMeetsBareCount=enough,
                screen=screen,
                **result,
            )
        )
    return rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--selection", type=Path, required=True, help="Verified selection JSON"
    )
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--board-count", type=int, default=1)
    opts = p.parse_args()
    if opts.board_count < 1:
        p.error("--board-count must be positive")
    selection = json.loads(opts.selection.read_text())
    codes = sorted({item["code"] for item in selection if item.get("code")})
    if any(not re.fullmatch(r"C[0-9]+", code) for code in codes):
        p.error("Invalid C number in selection")
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        stock = dict(zip(codes, pool.map(query, codes)))
    result = dict(
        observedAt=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        source=URL,
        region="JLCPCB international public assembly library",
        boardCount=opts.board_count,
        rows=screen_stock(selection, stock, opts.board_count),
    )
    with opts.out.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
