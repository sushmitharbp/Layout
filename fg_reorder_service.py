"""
SheetLayout AI — Finished Goods (FG) Reorder Level & Dynamic RYG Inventory Service
Reads norms from 'FG RYG Norms.xlsx' (Inhouse: 89 parts)
and fetches live parent-part on-hand stock from Tara ERP PEPIPL_API/Stock_Details/ (API 3),
matching exact part numbers without subparts (excluding ITEM/ITM child items).

RYG Classification Logic (from 'Norms' sheet):
- BLACK  : Stock == 0 (0% of TOC Qty)
- RED    : 0 < Stock % < 50% of TOC Qty (Critical Reorder)
- YELLOW : 50% <= Stock % < 75% of TOC Qty (Buffer Warning)
- GREEN  : 75% <= Stock % <= 100% of TOC Qty (Optimal Stock)
- WHITE  : Stock % > 100% of TOC Qty (Excess / Overstock)
"""

import os
import re
import json
import time
import logging
import urllib.parse
from typing import Dict, Any, List, Optional

logger = logging.getLogger("FgReorderService")

# Inhouse FG Master TOC Norms (89 parts — matching RM RYG architecture, zero runtime Excel dependency)
FG_INHOUSE_NORMS: List[Dict[str, Any]] = [
    {"sl_no": 1, "part_no": "269512VF0A", "description": "TAIL LAMP BKT", "toc_qty": 50.0, "rate": 103.83, "group": "Inhouse"},
    {"sl_no": 2, "part_no": "960152VE0B", "description": "FUPD BEAM", "toc_qty": 25.0, "rate": 1846.0, "group": "Inhouse"},
    {"sl_no": 3, "part_no": "ACA11A00320", "description": "ACA11A00320-TAIL WHEEL ASSY-ADJUSTABLE", "toc_qty": 550.0, "rate": 1624.42, "group": "Inhouse"},
    {"sl_no": 4, "part_no": "B0103401", "description": "STAY CAB RETAINING", "toc_qty": 500.0, "rate": 570.72, "group": "Inhouse"},
    {"sl_no": 5, "part_no": "B0Y67711", "description": "WHEEL ARCH STRUCTURE LH", "toc_qty": 144.0, "rate": 809.47, "group": "Inhouse"},
    {"sl_no": 6, "part_no": "B1016410", "description": "SA OF SECOND CROSS MEMBER", "toc_qty": 25.0, "rate": 1301.54, "group": "Inhouse"},
    {"sl_no": 7, "part_no": "B1049415", "description": "SA OF REAR SPG FRT CROSS MEMB", "toc_qty": 200.0, "rate": 1214.79, "group": "Inhouse"},
    {"sl_no": 8, "part_no": "B1V29502", "description": "BRKT RADIATOR SUPPLY TANK", "toc_qty": 500.0, "rate": 487.14, "group": "Inhouse"},
    {"sl_no": 9, "part_no": "B5010210", "description": "S/A F TANK MTG BRKT", "toc_qty": 300.0, "rate": 423.14, "group": "Inhouse"},
    {"sl_no": 10, "part_no": "B5095904", "description": "S/A F T MTG BRKT", "toc_qty": 600.0, "rate": 593.74, "group": "Inhouse"},
    {"sl_no": 11, "part_no": "B5220002", "description": "SA OF FRONT FOOT STEP", "toc_qty": 370.0, "rate": 624.47, "group": "Inhouse"},
    {"sl_no": 12, "part_no": "B5435404", "description": "SA BODY FRNT FNDR RH", "toc_qty": 660.0, "rate": 910.47, "group": "Inhouse"},
    {"sl_no": 13, "part_no": "B5435405", "description": "SA BODY FRONT FNDR LH", "toc_qty": 660.0, "rate": 910.47, "group": "Inhouse"},
    {"sl_no": 14, "part_no": "B5435431", "description": "CAB FRONT FENDER -RH", "toc_qty": 318.0, "rate": 1934.48, "group": "Inhouse"},
    {"sl_no": 15, "part_no": "B5435432", "description": "CAB FRONT FENDER -LH", "toc_qty": 326.0, "rate": 1918.02, "group": "Inhouse"},
    {"sl_no": 16, "part_no": "B5B23902", "description": "SA OF CENTER BEARING X MEMBER", "toc_qty": 220.0, "rate": 1399.75, "group": "Inhouse"},
    {"sl_no": 17, "part_no": "B5B23903", "description": "GEAR BOX X MEMBER", "toc_qty": 120.0, "rate": 1658.71, "group": "Inhouse"},
    {"sl_no": 18, "part_no": "B5B43301", "description": "SA FRONT CROSS MBR BOSS 11T 14T AC REG", "toc_qty": 130.0, "rate": 1450.36, "group": "Inhouse"},
    {"sl_no": 19, "part_no": "B5B82701", "description": "ENGINE MTG X MEMBER", "toc_qty": 130.0, "rate": 1673.26, "group": "Inhouse"},
    {"sl_no": 20, "part_no": "B6N18802", "description": "GUARD PROPELLER SHAFT", "toc_qty": 120.0, "rate": 223.06, "group": "Inhouse"},
    {"sl_no": 21, "part_no": "B7Z02004", "description": "PULL ROD ASSY. FRONT", "toc_qty": 280.0, "rate": 616.4, "group": "Inhouse"},
    {"sl_no": 22, "part_no": "F0491914", "description": "MTG BRKT TOP", "toc_qty": 130.0, "rate": 132.27, "group": "Inhouse"},
    {"sl_no": 23, "part_no": "F0N01114", "description": "CENTRE BEARING BRKT", "toc_qty": 60.0, "rate": 178.07, "group": "Inhouse"},
    {"sl_no": 24, "part_no": "F1136013", "description": "COVERING PLATE", "toc_qty": 500.0, "rate": 4.51, "group": "Inhouse"},
    {"sl_no": 25, "part_no": "F1E01210", "description": "AIR FILTER MOUNTING BRACKET", "toc_qty": 60.0, "rate": 1023.12, "group": "Inhouse"},
    {"sl_no": 26, "part_no": "F2866013", "description": "END-GUSSET-INVERTED-HAT-LH", "toc_qty": 25.0, "rate": 66.57, "group": "Inhouse"},
    {"sl_no": 27, "part_no": "F2866113", "description": "END-GUSSET-INVERTED-HAT-RH", "toc_qty": 50.0, "rate": 66.57, "group": "Inhouse"},
    {"sl_no": 28, "part_no": "F2A05614", "description": "ENGINE MOUNTING BRACKET AT RE", "toc_qty": 90.0, "rate": 314.37, "group": "Inhouse"},
    {"sl_no": 29, "part_no": "F2J02714", "description": "FUEL TANK BOTTOM SUPP PLAT", "toc_qty": 25.0, "rate": 300.08, "group": "Inhouse"},
    {"sl_no": 30, "part_no": "F3B03814", "description": "SILENCER MTG", "toc_qty": 180.0, "rate": 75.19, "group": "Inhouse"},
    {"sl_no": 31, "part_no": "F3H08114", "description": "BUFFER MOUNTING BRACKET FRON", "toc_qty": 150.0, "rate": 194.21, "group": "Inhouse"},
    {"sl_no": 32, "part_no": "F3Y01014", "description": "BUMBER MTG BRKT LH", "toc_qty": 160.0, "rate": 209.22, "group": "Inhouse"},
    {"sl_no": 33, "part_no": "F3Y01114", "description": "BUMBER MTG BRKT", "toc_qty": 200.0, "rate": 209.22, "group": "Inhouse"},
    {"sl_no": 34, "part_no": "F4931410", "description": "Special Washer IN Plain 16.27mm ID X", "toc_qty": 4500.0, "rate": 13.19, "group": "Inhouse"},
    {"sl_no": 35, "part_no": "F4D00814", "description": "REAR TRANSVERSE MEMBER MULTIP", "toc_qty": 270.0, "rate": 2013.79, "group": "Inhouse"},
    {"sl_no": 36, "part_no": "F4G05914", "description": "BRACKETAIR INTAKE .", "toc_qty": 120.0, "rate": 622.88, "group": "Inhouse"},
    {"sl_no": 37, "part_no": "F4K00613", "description": "BRACKET-AIR TREATMENT DEVICE QSPV MTG", "toc_qty": 25.0, "rate": 58.38, "group": "Inhouse"},
    {"sl_no": 38, "part_no": "F4M00514", "description": "BATTERY CARRIER SPACER", "toc_qty": 450.0, "rate": 124.33, "group": "Inhouse"},
    {"sl_no": 39, "part_no": "F4N19614", "description": "GUSET TOP CB CROSS MEMBER", "toc_qty": 37.0, "rate": 237.87, "group": "Inhouse"},
    {"sl_no": 40, "part_no": "F4N64213", "description": "REAR CLOSING X MEMBER", "toc_qty": 70.0, "rate": 568.55, "group": "Inhouse"},
    {"sl_no": 41, "part_no": "F4N69613", "description": "FINISHED GOODS", "toc_qty": 45.0, "rate": 342.33, "group": "Inhouse"},
    {"sl_no": 42, "part_no": "F4T00110", "description": "BRACKET BOOSTER", "toc_qty": 170.0, "rate": 337.22, "group": "Inhouse"},
    {"sl_no": 43, "part_no": "F4Z14114", "description": "FENDER BRKT", "toc_qty": 700.0, "rate": 235.24, "group": "Inhouse"},
    {"sl_no": 44, "part_no": "F4Z80913", "description": "FENDER BRKT RH", "toc_qty": 500.0, "rate": 235.24, "group": "Inhouse"},
    {"sl_no": 45, "part_no": "F5J01113", "description": "COVER PLATEFLYWHEEL HSG", "toc_qty": 250.0, "rate": 43.43, "group": "Inhouse"},
    {"sl_no": 46, "part_no": "F5N06914", "description": "BRACKET", "toc_qty": 200.0, "rate": 177.86, "group": "Inhouse"},
    {"sl_no": 47, "part_no": "F5N07014", "description": "BRACKET", "toc_qty": 200.0, "rate": 157.5, "group": "Inhouse"},
    {"sl_no": 48, "part_no": "F5P03014", "description": "BRKT ENGINT MTG REAR", "toc_qty": 300.0, "rate": 382.36, "group": "Inhouse"},
    {"sl_no": 49, "part_no": "F5S00913", "description": "BRACKET EXHAUST ELBOW", "toc_qty": 75.0, "rate": 74.04, "group": "Inhouse"},
    {"sl_no": 50, "part_no": "F6C01413", "description": "F6C01413", "toc_qty": 600.0, "rate": 536.33, "group": "Inhouse"},
    {"sl_no": 51, "part_no": "F6C03213", "description": "F6C03213_FUEL TANK BRKT", "toc_qty": 150.0, "rate": 605.05, "group": "Inhouse"},
    {"sl_no": 52, "part_no": "F6C04314", "description": "F6C04314_FUEL TANK BRKT", "toc_qty": 400.0, "rate": 612.69, "group": "Inhouse"},
    {"sl_no": 53, "part_no": "F7962014", "description": "BKT ASSY PEDAL SUPPO", "toc_qty": 800.0, "rate": 465.8, "group": "Inhouse"},
    {"sl_no": 54, "part_no": "F8930014", "description": "INTEGRAL L BRKT FOR RESERVOIR AND FUEL F", "toc_qty": 60.0, "rate": 223.94, "group": "Inhouse"},
    {"sl_no": 55, "part_no": "FCF11113", "description": "FCF11113-CROSS MEMBER", "toc_qty": 400.0, "rate": 759.01, "group": "Inhouse"},
    {"sl_no": 56, "part_no": "FJP33413", "description": "GUSSET RH SIDE BOTTOM GB CROSS MEMEBR F", "toc_qty": 20.0, "rate": 207.41, "group": "Inhouse"},
    {"sl_no": 57, "part_no": "FJP33513", "description": "GUSSET LH SIDE BOTTOM GB CROSS MEMEBR F", "toc_qty": 20.0, "rate": 207.41, "group": "Inhouse"},
    {"sl_no": 58, "part_no": "FM115214", "description": "BRACKET L TYPE FIRST EXHAUST", "toc_qty": 40.0, "rate": 117.76, "group": "Inhouse"},
    {"sl_no": 59, "part_no": "FM137214", "description": "BRACKET LTYPE FOR SHIFT CABLE", "toc_qty": 250.0, "rate": 26.14, "group": "Inhouse"},
    {"sl_no": 60, "part_no": "FR100113", "description": "BRACKET SUPPORT ALTERNATOR", "toc_qty": 200.0, "rate": 140.36, "group": "Inhouse"},
    {"sl_no": 61, "part_no": "FS462613", "description": "FS462613-BOGIC PLATE", "toc_qty": 500.0, "rate": 296.76, "group": "Inhouse"},
    {"sl_no": 62, "part_no": "MB121010", "description": "MB121010-TIPPER SPARE WHEEL CARRIER", "toc_qty": 240.0, "rate": 4518.08, "group": "Inhouse"},
    {"sl_no": 63, "part_no": "MB121013", "description": "MB121013-SWC", "toc_qty": 40.0, "rate": 3778.92, "group": "Inhouse"},
    {"sl_no": 64, "part_no": "MB121014", "description": "MB121014", "toc_qty": 12.0, "rate": 3778.92, "group": "Inhouse"},
    {"sl_no": 65, "part_no": "MB121017", "description": "TIPPER SWC", "toc_qty": 45.0, "rate": 5420.54, "group": "Inhouse"},
    {"sl_no": 66, "part_no": "MB121018", "description": "SWC", "toc_qty": 250.0, "rate": 2121.03, "group": "Inhouse"},
    {"sl_no": 67, "part_no": "MB121021", "description": "SWC", "toc_qty": 200.0, "rate": 2139.58, "group": "Inhouse"},
    {"sl_no": 68, "part_no": "MB411050", "description": "FUEL TANK MTG BRKT", "toc_qty": 500.0, "rate": 821.14, "group": "Inhouse"},
    {"sl_no": 69, "part_no": "MB411061", "description": "FULE TAK MTG BRACKET", "toc_qty": 75.0, "rate": 704.6, "group": "Inhouse"},
    {"sl_no": 70, "part_no": "MB411064", "description": "SA FUEL TANK MOUNTING BRAKET FOR BOSS", "toc_qty": 37.0, "rate": 533.36, "group": "Inhouse"},
    {"sl_no": 71, "part_no": "MB502078", "description": "BULL BAR", "toc_qty": 324.0, "rate": 2709.35, "group": "Inhouse"},
    {"sl_no": 72, "part_no": "MBA01003", "description": "CROSS MBR CENTRE BRG NO FLITCH", "toc_qty": 339.0, "rate": 2426.05, "group": "Inhouse"},
    {"sl_no": 73, "part_no": "MBA01004", "description": "CROSS MBR RSFBRSRB NO FLITCH", "toc_qty": 156.0, "rate": 2683.22, "group": "Inhouse"},
    {"sl_no": 74, "part_no": "MBA01008", "description": "CROSS MBR RSFBRSRB FLITCH", "toc_qty": 285.0, "rate": 2678.2, "group": "Inhouse"},
    {"sl_no": 75, "part_no": "MBA01010", "description": "X MEMBER", "toc_qty": 120.0, "rate": 2973.43, "group": "Inhouse"},
    {"sl_no": 76, "part_no": "MBA01023", "description": "MBA01023X MEMBER", "toc_qty": 300.0, "rate": 2049.52, "group": "Inhouse"},
    {"sl_no": 77, "part_no": "MBA01024", "description": "X MEMBER", "toc_qty": 35.0, "rate": 2973.43, "group": "Inhouse"},
    {"sl_no": 78, "part_no": "MBA01089", "description": "MBA01089_CROSS MEMBER", "toc_qty": 50.0, "rate": 1820.88, "group": "Inhouse"},
    {"sl_no": 79, "part_no": "MBA01104", "description": "MBA01104-CROSS MEMBER", "toc_qty": 150.0, "rate": 1817.64, "group": "Inhouse"},
    {"sl_no": 80, "part_no": "MBA01133", "description": "MBA01133", "toc_qty": 35.0, "rate": 2473.52, "group": "Inhouse"},
    {"sl_no": 81, "part_no": "MBA01134", "description": "MBA01134-CROSS MEMBER", "toc_qty": 150.0, "rate": 1901.05, "group": "Inhouse"},
    {"sl_no": 82, "part_no": "MBA01216", "description": "SA CROSS MEMBER ENGINE MOUNTING FOR BOS", "toc_qty": 50.0, "rate": 2018.9, "group": "Inhouse"},
    {"sl_no": 83, "part_no": "MBA01217", "description": "SA CROSS MEMBER GB For Boss 16T18T", "toc_qty": 65.0, "rate": 1950.44, "group": "Inhouse"},
    {"sl_no": 84, "part_no": "MBA01221", "description": "FINISHED GOODS", "toc_qty": 120.0, "rate": 3225.21, "group": "Inhouse"},
    {"sl_no": 85, "part_no": "X0426414", "description": "L BRKT SIL MTG(1613)", "toc_qty": 150.0, "rate": 34.85, "group": "Inhouse"},
    {"sl_no": 86, "part_no": "X4105060", "description": "FIRST AID BOX", "toc_qty": 50.0, "rate": 365.47, "group": "Inhouse"},
    {"sl_no": 87, "part_no": "X4601010", "description": "STRIP - MUD FLAP-STALL", "toc_qty": 220.0, "rate": 132.99, "group": "Inhouse"},
    {"sl_no": 88, "part_no": "X7126810", "description": "BRKT FIRST AID BOX", "toc_qty": 70.0, "rate": 204.92, "group": "Inhouse"},
    {"sl_no": 89, "part_no": "XFG07713", "description": "BRACKET FAN WAIRING HARNESS MOUNTING", "toc_qty": 300.0, "rate": 10.48, "group": "Inhouse"},
]


def _norm_part_code(s: str) -> str:
    up = str(s or "").upper().strip()
    return re.sub(r'[^A-Z0-9]', '', up)


def calculate_fg_ryg_status(fg_stock: float, toc_qty: float) -> Dict[str, Any]:
    """Classifies FG stock into BLACK / RED / YELLOW / GREEN / WHITE per FG RYG Norms."""
    if fg_stock <= 0:
        return {
            "status": "BLACK",
            "label": "BLACK (0% Stockout)",
            "ratio_pct": 0.0,
            "badge_color": "#ffffff",
            "badge_bg": "#0f172a",
            "badge_border": "#334155",
            "action_note": "Immediate Production / Dispatch Required"
        }

    ratio_pct = round((fg_stock / toc_qty) * 100.0, 1) if toc_qty > 0 else 100.0

    if ratio_pct < 50.0:
        return {
            "status": "RED",
            "label": "RED (<50% Critical)",
            "ratio_pct": ratio_pct,
            "badge_color": "#991b1b",
            "badge_bg": "#fee2e2",
            "badge_border": "#fca5a5",
            "action_note": "Critical Low FG — Plan MO Immediately"
        }
    if ratio_pct < 75.0:
        return {
            "status": "YELLOW",
            "label": "YELLOW (50-75% Buffer)",
            "ratio_pct": ratio_pct,
            "badge_color": "#854d0e",
            "badge_bg": "#fef9c3",
            "badge_border": "#fde047",
            "action_note": "Buffer Warning — Schedule Replenishment"
        }
    if ratio_pct <= 100.0:
        return {
            "status": "GREEN",
            "label": "GREEN (75-100% Optimal)",
            "ratio_pct": ratio_pct,
            "badge_color": "#166534",
            "badge_bg": "#dcfce7",
            "badge_border": "#86efac",
            "action_note": "Optimal Stock Level"
        }
    return {
        "status": "WHITE",
        "label": "WHITE (>100% Excess)",
        "ratio_pct": ratio_pct,
        "badge_color": "#1e293b",
        "badge_bg": "#f8fafc",
        "badge_border": "#cbd5e1",
        "action_note": "Overstock — Hold Production"
    }


class FgReorderService:
    """Service for Finished Goods RYG monitoring backed by FG RYG Norms.xlsx and Stock_Details/ API."""

    def __init__(self, excel_path: Optional[str] = None):
        self.excel_path = excel_path or os.path.join(os.path.dirname(__file__), "FG RYG Norms.xlsx")
        self._norms_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._fg_stock_cache: Optional[List[Dict[str, Any]]] = None
        self._fg_stock_cache_ts: float = 0.0
        self._fg_stock_cache_ttl: int = 180

    def _load_norms(self) -> Dict[str, List[Dict[str, Any]]]:
        return {"INHOUSE": FG_INHOUSE_NORMS}

    def _query_stock_details(self, q_dict: Dict[str, Any], headers: Dict[str, str], max_pages: int = 6) -> List[Dict[str, Any]]:
        """Helper to paginate Tara ERP Stock_Details/ with an ORDS ?q= filter."""
        from tara_erp_client import tara_erp_client
        q_filter = urllib.parse.quote(json.dumps(q_dict))

        out: List[Dict[str, Any]] = []
        offset = 0
        page_limit = 500
        for _ in range(max_pages):
            url = f"{tara_erp_client.base_url}/Stock_Details/?q={q_filter}&limit={page_limit}&offset={offset}"
            res = None
            for attempt in range(3):
                res = tara_erp_client.session.get(url, headers=headers, timeout=15)
                if res.status_code == 401:
                    headers = {
                        "Authorization": f"Bearer {tara_erp_client.get_access_token(force_refresh=True)}",
                        "Accept": "application/json"
                    }
                    res = tara_erp_client.session.get(url, headers=headers, timeout=15)
                if res.status_code in (429, 502, 503, 504) and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                break
            if res is None or res.status_code != 200:
                status = res.status_code if res is not None else "unknown"
                body = (res.text or "").strip() if res is not None else ""
                if "<html" in body.lower() or "<!doctype" in body.lower():
                    raise RuntimeError(f"Tara ERP Stock_Details temporarily unavailable (HTTP {status}). Please retry in a moment.")
                raise RuntimeError(f"Tara ERP Stock_Details HTTP {status}: {body[:200]}")
            data = res.json()
            page_items = data.get("items", [])
            if not page_items:
                break
            out.extend(page_items)
            if not data.get("hasMore") or len(page_items) < page_limit:
                break
            offset += page_limit
        return out

    def _fetch_live_fg_items(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Fetches FINISHED GOODS, -PC, and REJECTION STORES in parallel (fast, ~3-4 pages total vs 14+)."""
        now = time.time()
        if not force_refresh and self._fg_stock_cache is not None and (now - self._fg_stock_cache_ts < self._fg_stock_cache_ttl):
            return self._fg_stock_cache

        from tara_erp_client import tara_erp_client
        from concurrent.futures import ThreadPoolExecutor
        try:
            headers = tara_erp_client._get_headers()
        except Exception:
            time.sleep(0.5)
            headers = tara_erp_client._get_headers()
        queries = [
            {"item_category_desc": "FINISHED GOODS", "branch_code": "PEPIPL", "onhand_stock": {"$gt": 0}},
            {"item_category_desc": "FG CHILD STOCK", "branch_code": "PEPIPL", "onhand_stock": {"$gt": 0}},
            {"item_category_desc": "POWDER COATING CHILD STOCK", "branch_code": "PEPIPL", "onhand_stock": {"$gt": 0}},
            {"item_category_desc": "SHOT BLASTING CHILD STOCK", "branch_code": "PEPIPL", "onhand_stock": {"$gt": 0}},
        ]
        raw_items: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self._query_stock_details, q, headers) for q in queries]
            # First future (FINISHED GOODS) is primary; secondary ones shouldn't fail the whole request
            try:
                raw_items.extend(futures[0].result())
            except Exception as pri_err:
                if self._fg_stock_cache is not None:
                    logger.warning(f"FG RYG primary Stock_Details query failed ({pri_err}); returning cached stock.")
                    return self._fg_stock_cache
                raise
            for f in futures[1:]:
                try:
                    raw_items.extend(f.result())
                except Exception as sec_err:
                    logger.warning(f"FG RYG secondary Stock_Details query warning: {sec_err}")

        self._fg_stock_cache = raw_items
        self._fg_stock_cache_ts = now
        return raw_items

    def get_fg_ryg_data(
        self,
        group: str = "INHOUSE",
        search_query: str = "",
        status_filter: str = "ALL",
        force_refresh: bool = False
    ) -> Dict[str, Any]:
        norms = self._load_norms()
        grp = "INHOUSE"
        selected_norms = norms["INHOUSE"]

        # Fetch live FG, Godown, Waiting for FG entry (FG CHILD STOCK), PC (POWDER COATING CHILD STOCK),
        # Waiting for PC entry (SHOT BLASTING CHILD STOCK), Rework, and Rejection from Stock_Details/ API
        fg_only_map: Dict[str, float] = {}
        godown_map: Dict[str, float] = {}
        waiting_fg_map: Dict[str, float] = {}
        pc_stock_map: Dict[str, float] = {}
        waiting_pc_map: Dict[str, float] = {}
        rework_map: Dict[str, float] = {}
        rejection_map: Dict[str, float] = {}
        norm_keys = {_norm_part_code(n["part_no"]) for n in selected_norms}
        api_error = None
        try:
            from tara_erp_client import EXCLUDED_STORES
            stock_items = self._fetch_live_fg_items(force_refresh=force_refresh)
            for it in stock_items:
                code = str(it.get("item_code") or "").strip()
                if not code:
                    continue
                code_up = code.upper()
                if "ITEM" in code_up or "ITM" in code_up:
                    continue

                nk = _norm_part_code(code)
                if nk not in norm_keys and "-" in code:
                    base_nk = _norm_part_code(code.split("-", 1)[0])
                    if base_nk in norm_keys:
                        nk = base_nk
                    else:
                        continue
                elif nk not in norm_keys:
                    continue

                cat_desc = str(it.get("item_category_desc") or "").strip().upper()
                store_desc = str(it.get("store_desc") or "").strip()
                store_up = store_desc.upper()
                qty = float(it.get("onhand_stock") or 0)
                if qty <= 0:
                    continue

                if store_desc.lower() in EXCLUDED_STORES:
                    rejection_map[nk] = rejection_map.get(nk, 0.0) + qty
                    continue
                if "REWORK" in store_up:
                    rework_map[nk] = rework_map.get(nk, 0.0) + qty
                    continue

                if cat_desc == "FINISHED GOODS":
                    if store_up == "GODOWN":
                        godown_map[nk] = godown_map.get(nk, 0.0) + qty
                    else:
                        fg_only_map[nk] = fg_only_map.get(nk, 0.0) + qty
                elif cat_desc == "FG CHILD STOCK":
                    waiting_fg_map[nk] = waiting_fg_map.get(nk, 0.0) + qty
                elif cat_desc == "POWDER COATING CHILD STOCK":
                    pc_stock_map[nk] = pc_stock_map.get(nk, 0.0) + qty
                elif cat_desc == "SHOT BLASTING CHILD STOCK":
                    waiting_pc_map[nk] = waiting_pc_map.get(nk, 0.0) + qty
        except Exception as e:
            api_error = str(e)
            logger.error(f"FG RYG Stock_Details API error: {e}")

        q_clean = (search_query or "").strip().lower()
        st_filter = (status_filter or "ALL").strip().upper()

        items: List[Dict[str, Any]] = []
        counts = {"BLACK": 0, "RED": 0, "YELLOW": 0, "GREEN": 0, "WHITE": 0}
        after_counts = {"BLACK": 0, "RED": 0, "YELLOW": 0, "GREEN": 0, "WHITE": 0}
        total_fg_only = 0.0
        total_godown = 0.0
        total_fg_stock = 0.0
        total_waiting_fg = 0.0
        total_under_qc = 0.0
        total_pc = 0.0
        total_waiting_pc = 0.0
        total_pipeline = 0.0
        total_toc_qty = 0.0
        total_rework = 0.0
        total_rejection = 0.0
        total_value = 0.0

        def _fmt_num(v: float):
            return int(v) if v == int(v) else v

        for idx, n in enumerate(selected_norms, 1):
            p_no = n["part_no"]
            nk = _norm_part_code(p_no)
            fg_qty = round(fg_only_map.get(nk, 0.0), 2)
            godown_qty = round(godown_map.get(nk, 0.0), 2)
            fg_stock = round(fg_qty + godown_qty, 2)
            waiting_fg_qty = round(waiting_fg_map.get(nk, 0.0), 2)
            under_qc_qty = 0.0
            pc_qty = round(pc_stock_map.get(nk, 0.0), 2)
            waiting_pc_qty = round(waiting_pc_map.get(nk, 0.0), 2)
            pipeline_total = round(fg_qty + godown_qty + waiting_fg_qty + under_qc_qty + pc_qty + waiting_pc_qty, 2)
            rework_qty = round(rework_map.get(nk, 0.0), 2)
            rejection_qty = round(rejection_map.get(nk, 0.0), 2)
            toc_qty = float(n.get("toc_qty") or 0.0)
            rate = float(n.get("rate") or 0.0)
            value = round(rejection_qty * rate, 2)

            # Compare Total (FG + Godown + Waiting for FG entry + Under QC + PC + Waiting for PC entry) against TOC Stock
            before_eval = calculate_fg_ryg_status(fg_stock, toc_qty)
            eval_res = calculate_fg_ryg_status(pipeline_total, toc_qty)

            counts[eval_res["status"]] = counts.get(eval_res["status"], 0) + 1
            after_counts[before_eval["status"]] = after_counts.get(before_eval["status"], 0) + 1
            total_fg_only += fg_qty
            total_godown += godown_qty
            total_fg_stock += fg_stock
            total_waiting_fg += waiting_fg_qty
            total_under_qc += under_qc_qty
            total_pc += pc_qty
            total_waiting_pc += waiting_pc_qty
            total_pipeline += pipeline_total
            total_toc_qty += toc_qty
            total_rework += rework_qty
            total_rejection += rejection_qty
            total_value += value

            shortfall = round(max(0.0, toc_qty - pipeline_total), 2)

            if st_filter != "ALL" and eval_res["status"] != st_filter:
                continue
            if q_clean:
                hay = f"{p_no} {n.get('description', '')} {n.get('group', '')}".lower()
                if q_clean not in hay:
                    continue

            items.append({
                "sl_no": n["sl_no"],
                "part_no": p_no,
                "description": n.get("description", ""),
                "group": n.get("group", "Inhouse"),
                "toc_qty": _fmt_num(toc_qty),
                "fg_qty": _fmt_num(fg_qty),
                "godown_qty": _fmt_num(godown_qty),
                "fg_stock": _fmt_num(fg_stock),
                "before_status": before_eval["status"],
                "waiting_fg_qty": _fmt_num(waiting_fg_qty),
                "under_qc_qty": _fmt_num(under_qc_qty),
                "pc_qty": _fmt_num(pc_qty),
                "waiting_pc_qty": _fmt_num(waiting_pc_qty),
                "pipeline_total": _fmt_num(pipeline_total),
                "rate": rate,
                "value": value,
                "rework_qty": _fmt_num(rework_qty),
                "rejection_qty": _fmt_num(rejection_qty),
                "shortfall_qty": _fmt_num(shortfall),
                "status": eval_res["status"],
                "status_label": eval_res["label"],
                "ratio_pct": eval_res["ratio_pct"],
                "badge_color": eval_res["badge_color"],
                "badge_bg": eval_res["badge_bg"],
                "badge_border": eval_res["badge_border"],
                "action_note": eval_res["action_note"]
            })

        overall_pct = round((total_pipeline / total_toc_qty) * 100.0, 1) if total_toc_qty > 0 else 0.0
        return {
            "success": True,
            "group": "INHOUSE",
            "group_counts": {
                "INHOUSE": len(norms["INHOUSE"])
            },
            "summary": {
                **counts,
                "after_counts": after_counts,
                "grand_total": len(selected_norms),
                "total_fg_only": round(total_fg_only, 2),
                "total_godown": round(total_godown, 2),
                "total_fg_stock": round(total_fg_stock, 2),
                "total_waiting_fg": round(total_waiting_fg, 2),
                "total_under_qc": round(total_under_qc, 2),
                "total_pc": round(total_pc, 2),
                "total_waiting_pc": round(total_waiting_pc, 2),
                "total_pipeline": round(total_pipeline, 2),
                "total_toc_qty": round(total_toc_qty, 2),
                "total_rework": round(total_rework, 2),
                "total_rejection": round(total_rejection, 2),
                "total_value": round(total_value, 2),
                "overall_capacity_pct": overall_pct
            },
            "items": items,
            "api_error": api_error
        }

    @staticmethod
    def extract_base_part_no(part_no: str) -> str:
        """Strip subpart suffixes like ' - Item 5', 'ITEM05', '_5' to get the base FG part number."""
        s = str(part_no or "").strip()
        if not s:
            return ""
        # Strip ' - Item 5', ' - ITM 2', etc.
        s = re.split(r'\s+-\s+(?:item|itm)\b', s, flags=re.IGNORECASE)[0].strip()
        # Strip 'ITEM05' / 'ITM05' / '-ITEM5'
        s = re.split(r'[-_\s]*(?:item|itm)\d*$', s, flags=re.IGNORECASE)[0].strip()
        # Strip '_5' / '_12'
        s = re.split(r'_\d+$', s)[0].strip()
        return s

    def get_fg_ryg_status_for_part(self, part_no: str) -> Optional[Dict[str, Any]]:
        """
        Look up live FG RYG status for a part (or its base FG part) from cached/live FG RYG data.
        Returns dict with status, toc_qty, pipeline_total, ratio_pct, requires_purchase_approval (GREEN/WHITE),
        or None if the part is not in FG_INHOUSE_NORMS.
        """
        raw = str(part_no or "").strip()
        if not raw:
            return None
        base = self.extract_base_part_no(raw)
        candidates = []
        for c in (raw, base):
            nk = _norm_part_code(c)
            if nk and nk not in candidates:
                candidates.append(nk)
        if not candidates:
            return None

        # Quick check against FG_INHOUSE_NORMS before hitting API
        norm_keys = {_norm_part_code(n["part_no"]) for n in FG_INHOUSE_NORMS}
        if not any(c in norm_keys for c in candidates):
            return {
                "part_no": base or raw,
                "matched_from": raw,
                "status": "STRANGER",
                "status_label": "STRANGER (Not in FG RYG)",
                "toc_qty": 0,
                "pipeline_total": 0,
                "ratio_pct": None,
                "requires_purchase_approval": False,
            }

        data = self.get_fg_ryg_data()
        for item in data.get("items") or []:
            item_nk = _norm_part_code(item.get("part_no", ""))
            if item_nk in candidates:
                st = str(item.get("status", "")).upper()
                return {
                    "part_no": item.get("part_no"),
                    "matched_from": raw,
                    "status": st,
                    "status_label": item.get("status_label", st),
                    "toc_qty": item.get("toc_qty", 0),
                    "pipeline_total": item.get("pipeline_total", 0),
                    "ratio_pct": item.get("ratio_pct", 0),
                    "requires_purchase_approval": st in ("GREEN", "WHITE"),
                }
        return None


fg_reorder_service = FgReorderService()
