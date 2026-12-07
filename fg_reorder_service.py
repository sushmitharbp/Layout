"""
SheetLayout AI — Finished Goods (FG) Reorder Level & Dynamic RYG Inventory Service
Reads norms from 'FG RYG Norms.xlsx' (Inhouse: 89 parts, Outsource: 74 parts)
and fetches live Finished Goods on-hand stock from Tara ERP PEPIPL_API/Stock_Details/ (API 3).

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
import zipfile
import logging
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Dict, Any, List, Optional

logger = logging.getLogger("FgReorderService")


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
        self._fg_stock_cache_ttl: int = 60

    def _load_norms(self) -> Dict[str, List[Dict[str, Any]]]:
        if self._norms_cache:
            return self._norms_cache

        norms = {"INHOUSE": [], "OUTSOURCE": []}
        if not os.path.exists(self.excel_path):
            logger.warning(f"FG RYG Norms file not found: {self.excel_path}")
            return norms

        try:
            with zipfile.ZipFile(self.excel_path) as z:
                ss = []
                if "xl/sharedStrings.xml" in z.namelist():
                    s_root = ET.fromstring(z.read("xl/sharedStrings.xml"))
                    for si in s_root:
                        ss.append("".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))

                ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                wb = ET.fromstring(z.read("xl/workbook.xml"))
                sheets = [(s.attrib.get("name") or "", idx + 1) for idx, s in enumerate(wb.findall(".//m:sheet", ns))]

                for sname, sidx in sheets:
                    grp_key = "INHOUSE" if "inhouse" in sname.lower() else ("OUTSOURCE" if "outsource" in sname.lower() else None)
                    if not grp_key:
                        continue
                    sheet_xml = f"xl/worksheets/sheet{sidx}.xml"
                    if sheet_xml not in z.namelist():
                        continue
                    rows = ET.fromstring(z.read(sheet_xml)).findall(".//m:row", ns)
                    for r in rows[1:]:
                        cols = {}
                        for c in r.findall("m:c", ns):
                            col_letter = "".join(ch for ch in (c.attrib.get("r") or "") if ch.isalpha())
                            v = c.find("m:v", ns)
                            val = v.text if v is not None else ""
                            if c.attrib.get("t") == "s" and val != "":
                                val = ss[int(val)]
                            cols[col_letter] = str(val).strip()
                        part_no = cols.get("B", "").strip()
                        if not part_no:
                            continue
                        try:
                            sl_no = int(float(cols.get("A") or (len(norms[grp_key]) + 1)))
                        except (ValueError, TypeError):
                            sl_no = len(norms[grp_key]) + 1
                        try:
                            toc_qty = float(cols.get("D") or 0)
                        except (ValueError, TypeError):
                            toc_qty = 0.0
                        norms[grp_key].append({
                            "sl_no": sl_no,
                            "part_no": part_no,
                            "description": cols.get("C", "").strip(),
                            "toc_qty": toc_qty,
                            "group": "Inhouse" if grp_key == "INHOUSE" else "Outsource"
                        })
        except Exception as e:
            logger.error(f"Failed to load FG RYG Norms.xlsx: {e}")

        self._norms_cache = norms
        return norms

    def _fetch_live_fg_items(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Fetches all non-zero PEPIPL FINISHED GOODS items via ORDS ?q= filter (bypasses 25k un-filtered cap)."""
        now = time.time()
        if not force_refresh and self._fg_stock_cache is not None and (now - self._fg_stock_cache_ts < self._fg_stock_cache_ttl):
            return self._fg_stock_cache

        from tara_erp_client import tara_erp_client, EXCLUDED_STORES
        headers = tara_erp_client._get_headers()
        q_filter = urllib.parse.quote(json.dumps({
            "item_category_desc": "FINISHED GOODS",
            "branch_code": "PEPIPL",
            "onhand_stock": {"$gt": 0}
        }))

        raw_items: List[Dict[str, Any]] = []
        offset = 0
        page_limit = 500
        while True:
            url = f"{tara_erp_client.base_url}/Stock_Details/?q={q_filter}&limit={page_limit}&offset={offset}"
            res = tara_erp_client.session.get(url, headers=headers, timeout=tara_erp_client.timeout)
            if res.status_code == 401:
                headers = {
                    "Authorization": f"Bearer {tara_erp_client.get_access_token(force_refresh=True)}",
                    "Accept": "application/json"
                }
                res = tara_erp_client.session.get(url, headers=headers, timeout=tara_erp_client.timeout)
            if res.status_code != 200:
                raise RuntimeError(f"Tara ERP Stock_Details HTTP {res.status_code}: {res.text[:200]}")
            data = res.json()
            page_items = data.get("items", [])
            if not page_items:
                break
            for it in page_items:
                store_desc = str(it.get("store_desc") or "").strip()
                if store_desc.lower() in EXCLUDED_STORES:
                    continue
                raw_items.append(it)
            if not data.get("hasMore") or len(page_items) < page_limit:
                break
            offset += page_limit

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
        grp = (group or "INHOUSE").strip().upper()
        if grp == "ALL":
            selected_norms = norms["INHOUSE"] + norms["OUTSOURCE"]
        elif grp == "OUTSOURCE":
            selected_norms = norms["OUTSOURCE"]
        else:
            grp = "INHOUSE"
            selected_norms = norms["INHOUSE"]

        # Fetch live FG stock from Tara ERP PEPIPL_API/Stock_Details/ (API 3)
        fg_stock_map: Dict[str, float] = {}
        fg_store_map: Dict[str, str] = {}
        api_error = None
        try:
            stock_items = self._fetch_live_fg_items(force_refresh=force_refresh)
            for it in stock_items:
                code = str(it.get("item_code") or "").strip()
                if not code:
                    continue
                nk = _norm_part_code(code)
                qty = float(it.get("onhand_stock") or 0)
                fg_stock_map[nk] = fg_stock_map.get(nk, 0.0) + qty
                if it.get("store_desc"):
                    fg_store_map[nk] = str(it.get("store_desc")).strip()
        except Exception as e:
            api_error = str(e)
            logger.error(f"FG RYG Stock_Details API error: {e}")

        q_clean = (search_query or "").strip().lower()
        st_filter = (status_filter or "ALL").strip().upper()

        items: List[Dict[str, Any]] = []
        counts = {"BLACK": 0, "RED": 0, "YELLOW": 0, "GREEN": 0, "WHITE": 0}
        total_fg_stock = 0.0
        total_toc_qty = 0.0

        for idx, n in enumerate(selected_norms, 1):
            p_no = n["part_no"]
            nk = _norm_part_code(p_no)
            fg_stock = round(fg_stock_map.get(nk, 0.0), 2)
            toc_qty = float(n.get("toc_qty") or 0.0)
            eval_res = calculate_fg_ryg_status(fg_stock, toc_qty)

            counts[eval_res["status"]] = counts.get(eval_res["status"], 0) + 1
            total_fg_stock += fg_stock
            total_toc_qty += toc_qty

            shortfall = round(max(0.0, toc_qty - fg_stock), 2)

            if st_filter != "ALL" and eval_res["status"] != st_filter:
                continue
            if q_clean:
                hay = f"{p_no} {n.get('description', '')} {n.get('group', '')}".lower()
                if q_clean not in hay:
                    continue

            items.append({
                "sl_no": idx if grp == "ALL" else n["sl_no"],
                "part_no": p_no,
                "description": n.get("description", ""),
                "group": n.get("group", "Inhouse"),
                "toc_qty": int(toc_qty) if toc_qty == int(toc_qty) else toc_qty,
                "fg_stock": int(fg_stock) if fg_stock == int(fg_stock) else fg_stock,
                "shortfall_qty": int(shortfall) if shortfall == int(shortfall) else shortfall,
                "store_desc": fg_store_map.get(nk, "MAIN STORES"),
                "status": eval_res["status"],
                "status_label": eval_res["label"],
                "ratio_pct": eval_res["ratio_pct"],
                "badge_color": eval_res["badge_color"],
                "badge_bg": eval_res["badge_bg"],
                "badge_border": eval_res["badge_border"],
                "action_note": eval_res["action_note"]
            })

        overall_pct = round((total_fg_stock / total_toc_qty) * 100.0, 1) if total_toc_qty > 0 else 0.0
        return {
            "success": True,
            "group": grp,
            "group_counts": {
                "INHOUSE": len(norms["INHOUSE"]),
                "OUTSOURCE": len(norms["OUTSOURCE"]),
                "ALL": len(norms["INHOUSE"]) + len(norms["OUTSOURCE"])
            },
            "summary": {
                **counts,
                "grand_total": len(selected_norms),
                "total_fg_stock": round(total_fg_stock, 2),
                "total_toc_qty": round(total_toc_qty, 2),
                "overall_capacity_pct": overall_pct
            },
            "items": items,
            "api_error": api_error
        }


fg_reorder_service = FgReorderService()
