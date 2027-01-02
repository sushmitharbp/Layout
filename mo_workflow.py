"""
SheetLayout AI — Manufacturing Order (MO) Workflow Engine
Handles MO creation, constraint evaluation, role-based state transitions,
and audit trails for Shearing, Krysalis, Purchase, and ERP teams.
"""

import os
import re
import json
import time
import math
import concurrent.futures
import threading
from datetime import datetime
import requests
from dotenv import load_dotenv

load_dotenv()

from db_clean import DEFAULT_SUPABASE_URL, DEFAULT_SUPABASE_KEY

SUPABASE_URL = (os.getenv("SUPABASE_URL") or DEFAULT_SUPABASE_URL).rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_ANON_KEY") or DEFAULT_SUPABASE_KEY
LOCAL_MO_FILE = "data_mo_store.json"
LOCAL_ENDBITS_FILE = "data_endbits_store.json"
LOCAL_LASER_MO_FILE = "data_laser_mos_store.json"
LOCAL_LASER_LAYOUTS_FILE = "data_laser_layouts_store.json"
from cut_optimizer import calculate_max_guillotine_capacity


def format_endbit_name(grade, thickness=None, length=None, width=None, dim_str=None):
    """
    Standardizes the endbit name as 'grade - size', e.g. 'hr - 3.8*140*2500'.
    Size format: thickness * min(width, length) * max(width, length).
    """
    g = str(grade or "hr").strip().lower()

    # Collect all available dimension numbers
    nums = []
    if dim_str:
        nums = [float(x) for x in re.findall(r'[\d\.]+', str(dim_str)) if float(x) > 0]
    if not nums:
        for v in [thickness, length, width]:
            try:
                fv = float(v or 0)
                if fv > 0: nums.append(fv)
            except Exception:
                pass
    elif thickness and float(thickness) > 0:
        t_val = float(thickness)
        if t_val not in nums:
            nums.append(t_val)

    def clean_num(val):
        if val is None or val == 0:
            return "0"
        return f"{int(val)}" if float(val) == int(val) else f"{float(val):g}"

    if len(nums) >= 3:
        # In sheet metal fabrication, thickness is the smallest dimension (<= 35mm)
        sorted_dims = sorted(nums[:3])
        t = sorted_dims[0]
        min_p = sorted_dims[1]
        max_p = sorted_dims[2]
        return f"{g} - {clean_num(t)}*{clean_num(min_p)}*{clean_num(max_p)}"
    elif len(nums) == 2:
        return f"{g} - {clean_num(min(nums))}*{clean_num(max(nums))}"
    elif dim_str:
        return f"{g} - {str(dim_str).strip()}"
    return f"{g} - endbit"

DB_TABLES_CONFIG = {
    "rm": {
        "title": "Raw Material Master (RM)",
        "icon": "fa-layer-group",
        "category": "Inventory",
        "badge_class": "badge-inventory",
        "description": "Raw Material coil and sheet opening stock in Main Stores",
        "default_sort": "available_sheets.desc",
        "search_fields": ["rm_code"],
        "display_columns": ["rm_code", "available_sheets", "weight_per_sheet", "total_stock_weight", "created_at"]
    },
    "parts": {
        "title": "Parts Master",
        "icon": "fa-puzzle-piece",
        "category": "Engineering",
        "badge_class": "badge-eng",
        "description": "Master component specifications, dimensions, offtake, and standard RM",
        "default_sort": "created_at.desc.nullslast,part_no.asc",
        "search_fields": ["part_no", "part_desc", "grade", "standard_rm"],
        "display_columns": ["part_no", "part_desc", "grade", "thickness", "length", "width", "offtake", "standard_rm"]
    },
    "mrp": {
        "title": "MRP Schedule & Demand",
        "icon": "fa-chart-line",
        "category": "Planning",
        "badge_class": "badge-mrp",
        "description": "Monthly production targets, live ERP stock, and net quantities to produce",
        "default_sort": "id.desc",
        "search_fields": ["part_no", "month_year", "status"],
        "display_columns": ["id", "month_year", "part_no", "monthly_schedule", "current_stock", "qty_to_produce", "status"]
    },
    "mos": {
        "title": "ERP MO History",
        "icon": "fa-receipt",
        "category": "ERP Records",
        "badge_class": "badge-erp",
        "description": "Historical ERP Cutting Orders and production executions",
        "default_sort": "id.desc",
        "search_fields": ["mo_number", "part_no"],
        "display_columns": ["id", "date", "mo_number", "part_no", "already_produced_stock", "rem_stock_toproduce"]
    },
    "app_mo": {
        "title": "Application MOs (Approval Workflow)",
        "icon": "fa-clipboard-list",
        "category": "Workflow",
        "badge_class": "badge-workflow",
        "description": "Active Material Order workflows with multi-part cuts and approval audits",
        "default_sort": "id.desc",
        "search_fields": ["mo_no", "rm_code", "workflow_path", "current_stage", "status"],
        "display_columns": ["id", "date", "mo_no", "rm_code", "no_of_rm_sheets", "parts_qty", "yield_pct", "current_stage", "status"]
    },
    "endbits": {
        "title": "End Bits Store (Batches)",
        "icon": "fa-scissors",
        "category": "Inventory",
        "badge_class": "badge-inventory",
        "description": "Batch-wise offcut and remnant sheet inventory generated from cutting",
        "default_sort": "id.desc",
        "search_fields": ["mo_no", "endbit"],
        "display_columns": ["id", "date", "mo_no", "endbit", "quantity", "weight", "created_at"]
    },
    "endbit_mo": {
        "title": "Endbit Cutting Orders",
        "icon": "fa-industry",
        "category": "Workflow",
        "badge_class": "badge-workflow",
        "description": "Production cutting orders executed directly from offcut batches",
        "default_sort": "id.desc",
        "search_fields": ["eb_mo_no", "endbit_code", "status"],
        "display_columns": ["id", "date", "eb_mo_no", "endbit_id", "endbit_code", "no_of_eb_sheets", "parts_qty", "status"]
    }
}

ROLES = {
    "shearing": {
        "id": "shearing",
        "name": "Shearing (Production) Team",
        "badge": "Production",
        "icon": "fa-industry",
        "can_create": True,
        "can_approve_stages": []
    },
    "laser": {
        "id": "laser",
        "name": "Laser (Production) Team",
        "badge": "Laser Cutting",
        "icon": "fa-bolt",
        "can_create": True,
        "can_approve_stages": []
    },
    "krysalis": {
        "id": "krysalis",
        "name": "Consultants (Krysalis) Team",
        "badge": "Design & Layout",
        "icon": "fa-compass-drafting",
        "can_create": False,
        "can_approve_stages": ["KRYSALIS"]
    },
    "purchase": {
        "id": "purchase",
        "name": "Purchase Team",
        "badge": "Procurement",
        "icon": "fa-cart-shopping",
        "can_create": False,
        "can_approve_stages": ["PURCHASE"]
    },
    "erp": {
        "id": "erp",
        "name": "ERP Team",
        "badge": "Systems & Master Data",
        "icon": "fa-network-wired",
        "can_create": False,
        "can_approve_stages": ["ERP"]
    }
}

from notification_engine import NotificationEngine

class MOWorkflowEngine:
    def __init__(self):
        self.use_supabase = bool(SUPABASE_URL and SUPABASE_KEY)
        self._ensure_local_store()
        self._ensure_local_endbits_store()
        self.notification_engine = NotificationEngine()
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=2)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self._cached_mos = None
        self._cache_time = 0
        self._cache_ttl = 180.0  # 3-min cache backed by 5s lightweight 1-row signature check
        self._cached_sig = None
        self._mos_lock = threading.Lock()
        self._cache_refreshing = False
        self.erp_service = None

    def set_erp_service(self, erp_service):
        self.erp_service = erp_service

    def _ensure_local_store(self):
        if not os.path.exists(LOCAL_MO_FILE):
            with open(LOCAL_MO_FILE, "w", encoding="utf-8") as f:
                json.dump([], f, indent=2)

    def _ensure_local_endbits_store(self):
        if not os.path.exists(LOCAL_ENDBITS_FILE):
            with open(LOCAL_ENDBITS_FILE, "w", encoding="utf-8") as f:
                json.dump([], f, indent=2)

    def _load_endbits_local(self):
        self._ensure_local_endbits_store()
        try:
            with open(LOCAL_ENDBITS_FILE, "r", encoding="utf-8") as f:
                records = json.load(f)
            # Ensure name follows grade - size convention (e.g. hr - 3.8*140*2500)
            modified = False
            for r in records:
                cur_name = str(r.get("name") or "").strip()
                if (
                    not cur_name or
                    cur_name.lower().startswith("end bit") or
                    cur_name.lower().startswith("offcut remnant") or
                    cur_name.lower().startswith("manual") or
                    cur_name.lower().startswith("test ") or
                    " - " not in cur_name
                ):
                    new_name = format_endbit_name(
                        grade=r.get("grade"),
                        thickness=r.get("thickness"),
                        length=r.get("length"),
                        width=r.get("width"),
                        dim_str=r.get("dim")
                    )
                    if new_name != cur_name:
                        r["name"] = new_name
                        modified = True

                # Ensure weight_kg is calculated strictly in the form of (thickness*length*width*7.85)/1000000
                t = float(r.get("thickness") or 0)
                l = float(r.get("length") or 0)
                w = float(r.get("width") or 0)
                if (t <= 0 or l <= 0 or w <= 0) and r.get("dim"):
                    nums = [float(x) for x in re.findall(r'[\d\.]+', str(r.get("dim"))) if float(x) > 0]
                    if len(nums) >= 3:
                        sorted_d = sorted(nums[:3])
                        t, w, l = sorted_d[0], sorted_d[1], sorted_d[2]
                        r["thickness"] = t
                        r["width"] = w
                        r["length"] = l
                        modified = True
                if t > 0 and l > 0 and w > 0:
                    unit_wt = round((t * l * w * 7.85) / 1000000.0, 3)
                    if r.get("weight_kg") != unit_wt or r.get("total_weight_kg") is None:
                        r["weight_kg"] = unit_wt
                        r["total_weight_kg"] = round(unit_wt * float(r.get("initial_qty") or r.get("available_qty") or 1), 3)
                        modified = True
            if modified:
                self._save_endbits_local(records)
            return records
        except Exception:
            return []

    def _save_endbits_local(self, records):
        self._ensure_local_endbits_store()
        with open(LOCAL_ENDBITS_FILE, "w", encoding="utf-8") as f:
            json.dump(records, f, indent=2)

    def _get_supabase_headers(self):
        return {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=representation"
        }

    ALLOWED_MO_COLS = {
        "mo_number", "part_no", "base_part", "rm_erp", "grade",
        "is_standard_layout", "layout_name", "thickness", "length", "width",
        "target_qty", "sheets_required", "layout_doc_url", "layout_doc_filename",
        "constraints_status", "workflow_path", "current_stage", "status",
        "audit_trail", "created_by", "created_at", "updated_at"
    }

    def _sanitize_mo_for_db(self, mo_dict):
        """Sanitizes an MO record by retaining only schema columns that exist in the Supabase material_orders table."""
        if not isinstance(mo_dict, dict):
            return {}
        # Keep only columns that match allowed set
        clean = {k: v for k, v in mo_dict.items() if k in self.ALLOWED_MO_COLS}
        # Ensure endbits and parts are preserved inside constraints_status (JSONB)
        if "constraints_status" in clean and isinstance(clean["constraints_status"], dict):
            cs = dict(clean["constraints_status"])
            if mo_dict.get("endbits") and not cs.get("endbits"):
                cs["endbits"] = mo_dict.get("endbits")
            if mo_dict.get("parts") and not cs.get("parts"):
                cs["parts"] = mo_dict.get("parts")
            clean["constraints_status"] = cs
        return clean

    def set_layout_records(self, records):
        """Builds in-memory lookup caches to resolve yield_pct and endbits for parts and layouts."""
        self._raw_layout_records = records or []
        self._layout_records_lookup = {}
        self._layout_endbits_lookup = {}
        for r in records or []:
            p = (r.get("part_no") or "").strip().lower()
            rm = (r.get("rm_erp") or "").strip().lower()
            y = None
            if isinstance(r.get("per_sheet"), dict):
                y = r["per_sheet"].get("yield_pct")
            if y is None and isinstance(r.get("total_sheet"), dict):
                y = r["total_sheet"].get("yield_pct")
            if y is None:
                y = r.get("yield_pct") or r.get("material_yield_pct")
            if y is not None:
                try:
                    y_num = float(y)
                    if p and rm:
                        self._layout_records_lookup[(p, rm)] = y_num
                    if p and p not in self._layout_records_lookup:
                        self._layout_records_lookup[p] = y_num
                except (ValueError, TypeError):
                    pass

            ebs = r.get("endbits")
            if ebs and isinstance(ebs, list) and any((e.get("dim") or e.get("qty")) for e in ebs if isinstance(e, dict)):
                layout_meta = {
                    "endbits": ebs,
                    "per_sheet": r.get("per_sheet"),
                    "total_sheet": r.get("total_sheet"),
                    "thickness": r.get("thickness"),
                    "length": r.get("length"),
                    "width": r.get("width"),
                    "grade": r.get("grade")
                }
                if p and rm:
                    self._layout_endbits_lookup[(p, rm)] = layout_meta
                if p and p not in self._layout_endbits_lookup:
                    self._layout_endbits_lookup[p] = layout_meta

        # Perform one-time backfill of end bits from existing MOs if store is empty
        self._backfill_existing_mo_endbits()

    def _backfill_existing_mo_endbits(self):
        """Populates End Bits Store from existing MOs if endbits store has zero records."""
        try:
            cur_ebs = self._load_endbits_local()
            if not cur_ebs:
                mos = self._load_local()
                for m in mos:
                    m_st = str(m.get("status") or "").upper()
                    if m_st in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED") and not m.get("endbits"):
                        created = self.save_endbits_from_mo(m, persist=True)
                        if created:
                            m["endbits"] = created
                            if isinstance(m.get("constraints_status"), dict):
                                m["constraints_status"]["endbits"] = created
                with open(LOCAL_MO_FILE, "w", encoding="utf-8") as f:
                    json.dump(mos, f, indent=2)
        except Exception as e:
            print(f"[MO Workflow] Endbits backfill info: {e}")

    def _normalize_mo(self, mo):
        """Ensures yield_pct and endbits are exposed at the top level of the MO record."""
        if not isinstance(mo, dict):
            return mo

        # Map app_mo schema fields to frontend fields
        if not mo.get("mo_number") and mo.get("mo_no"):
            mo["mo_number"] = mo["mo_no"]
        if not mo.get("rm_erp") and mo.get("rm_code"):
            mo["rm_erp"] = mo["rm_code"]
        if not mo.get("parts") and mo.get("parts_produced"):
            mo["parts"] = mo["parts_produced"]
        if isinstance(mo.get("parts"), str):
            try:
                mo["parts"] = json.loads(mo["parts"])
            except Exception:
                pass
        if isinstance(mo.get("parts_produced"), str):
            try:
                mo["parts_produced"] = json.loads(mo["parts_produced"])
            except Exception:
                pass
        if not mo.get("target_qty") and mo.get("parts_qty"):
            mo["target_qty"] = mo["parts_qty"]
        if not mo.get("sheets_required") and mo.get("no_of_rm_sheets"):
            mo["sheets_required"] = mo["no_of_rm_sheets"]
        if not mo.get("notes") and mo.get("remarks"):
            mo["notes"] = mo["remarks"]
        if not mo.get("part_no") and mo.get("parts") and isinstance(mo["parts"], list) and len(mo["parts"]) > 0:
            p0 = mo["parts"][0]
            mo["part_no"] = p0.get("part_no") if isinstance(p0, dict) else str(p0)
            mo["base_part"] = mo["part_no"].split(" - ")[0] if " - " in mo["part_no"] else mo["part_no"]

        if not mo.get("grade"):
            pts = mo.get("parts") or mo.get("parts_produced")
            if isinstance(pts, list) and len(pts) > 0 and isinstance(pts[0], dict) and pts[0].get("grade"):
                mo["grade"] = str(pts[0]["grade"]).strip().upper()
            elif mo.get("rm_erp") or mo.get("rm_code"):
                rm_str = str(mo.get("rm_erp") or mo.get("rm_code") or "").strip()
                gm = re.match(r'^([A-Za-z]+[0-9]{0,2})(?:[-*\s]|$)', rm_str)
                if gm:
                    mo["grade"] = gm.group(1).upper()

        # Restore layout metadata (is_standard_layout, layout_doc_url, layout_doc_filename, layout_name) from audit_trail meta
        trail = mo.get("audit_trail")
        if isinstance(trail, str):
            try:
                trail = json.loads(trail)
                mo["audit_trail"] = trail
            except Exception:
                trail = None
        if isinstance(trail, list):
            for entry in trail:
                meta = entry.get("meta") if isinstance(entry, dict) else None
                if isinstance(meta, dict):
                    if "is_standard_layout" in meta and meta["is_standard_layout"] is not None:
                        mo["is_standard_layout"] = meta["is_standard_layout"]
                    if meta.get("layout_doc_url"):
                        mo["layout_doc_url"] = meta["layout_doc_url"]
                    if meta.get("layout_doc_filename"):
                        mo["layout_doc_filename"] = meta["layout_doc_filename"]
                    if meta.get("layout_name"):
                        mo["layout_name"] = meta["layout_name"]

        if mo.get("is_standard_layout") is None:
            wp_u = str(mo.get("workflow_path") or "").upper()
            mo["is_standard_layout"] = ("KRYSALIS" not in wp_u)

        if mo.get("yield_pct") is None:
            c_status = mo.get("constraints_status")
            if isinstance(c_status, dict):
                mo["yield_pct"] = c_status.get("yield_pct")
            elif isinstance(c_status, str):
                try:
                    c_dict = json.loads(c_status)
                    if isinstance(c_dict, dict):
                        mo["yield_pct"] = c_dict.get("yield_pct")
                except Exception:
                    pass
        if mo.get("yield_pct") is None and getattr(self, "_layout_records_lookup", None):
            p = (mo.get("part_no") or "").strip().lower()
            rm = (mo.get("rm_erp") or "").strip().lower()
            y = self._layout_records_lookup.get((p, rm)) or self._layout_records_lookup.get(p)
            if y is not None:
                mo["yield_pct"] = y

        # Ensure endbits are accessible at top-level as a list
        eb_val = mo.get("endbits")
        if isinstance(eb_val, str):
            s_eb = eb_val.strip()
            if s_eb:
                parsed_eb = None
                try:
                    parsed_eb = json.loads(s_eb)
                except Exception:
                    try:
                        import ast
                        parsed_eb = ast.literal_eval(s_eb)
                    except Exception:
                        parsed_eb = None
                mo["endbits"] = parsed_eb if isinstance(parsed_eb, list) else []
            else:
                mo["endbits"] = []

        if not mo.get("endbits"):
            if isinstance(trail, list):
                for entry in trail:
                    meta = entry.get("meta") if isinstance(entry, dict) else None
                    if isinstance(meta, dict) and meta.get("endbits"):
                        mo["endbits"] = meta["endbits"]
                        break

        if not mo.get("endbits"):
            c_status = mo.get("constraints_status")
            if isinstance(c_status, dict) and c_status.get("endbits"):
                mo["endbits"] = c_status.get("endbits")
            elif isinstance(c_status, str):
                try:
                    c_dict = json.loads(c_status)
                    if isinstance(c_dict, dict) and c_dict.get("endbits"):
                        mo["endbits"] = c_dict.get("endbits")
                except Exception:
                    pass

        # Ensure parts and stock_deducted are accessible at top-level
        if not mo.get("parts"):
            c_status = mo.get("constraints_status")
            if isinstance(c_status, dict) and c_status.get("parts"):
                mo["parts"] = c_status.get("parts")
            elif isinstance(c_status, str):
                try:
                    c_dict = json.loads(c_status)
                    if isinstance(c_dict, dict) and c_dict.get("parts"):
                        mo["parts"] = c_dict.get("parts")
                except Exception:
                    pass

        if mo.get("stock_deducted") is None:
            c_status = mo.get("constraints_status")
            if isinstance(c_status, dict) and "stock_deducted" in c_status:
                mo["stock_deducted"] = c_status.get("stock_deducted")
            elif isinstance(c_status, str):
                try:
                    c_dict = json.loads(c_status)
                    if isinstance(c_dict, dict) and "stock_deducted" in c_dict:
                        mo["stock_deducted"] = c_dict.get("stock_deducted")
                except Exception:
                    pass

        if not mo.get("erp_mo_number"):
            c_status = mo.get("constraints_status")
            if isinstance(c_status, dict) and c_status.get("erp_mo_number"):
                mo["erp_mo_number"] = c_status.get("erp_mo_number")
            elif isinstance(c_status, str):
                try:
                    c_dict = json.loads(c_status)
                    if isinstance(c_dict, dict) and c_dict.get("erp_mo_number"):
                        mo["erp_mo_number"] = c_dict.get("erp_mo_number")
                except Exception:
                    pass

        if not mo.get("erp_mo_number"):
            rem_top = str(mo.get("remarks") or "")
            m_top = re.search(r'\[ERP System MO #:\s*([^\]]+)\]', rem_top, re.IGNORECASE)
            if m_top and m_top.group(1).strip():
                mo["erp_mo_number"] = m_top.group(1).strip()

        if not mo.get("erp_mo_number"):
            trail = mo.get("audit_trail")
            if isinstance(trail, str):
                try:
                    trail = json.loads(trail)
                except Exception:
                    trail = []
            if isinstance(trail, list):
                for entry in reversed(trail):
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("erp_mo_number"):
                        mo["erp_mo_number"] = str(entry["erp_mo_number"]).strip()
                        break
                    rem = str(entry.get("remarks") or "")
                    m_erp = re.search(r'\[ERP System MO #:\s*([^\]]+)\]', rem, re.IGNORECASE)
                    if m_erp and m_erp.group(1).strip():
                        mo["erp_mo_number"] = m_erp.group(1).strip()
                        break

        # Standard layout parts, drawing, and sizes resolution
        # ONLY attach master layout drawings/parts for Standard layouts. Non-Standard layouts must not have extra images attached!
        is_mo_std = mo.get("is_standard_layout") is not False and str(mo.get("is_standard_layout", "")).lower() not in ("false", "0", "no")
        if not is_mo_std:
            mo["image_url"] = None
            mo["layout_record"] = None

        if is_mo_std and getattr(self, "_raw_layout_records", None):
            p_no = (mo.get("part_no") or "").strip().lower()
            rm_code = (mo.get("rm_erp") or "").strip().lower()
            matched_rec = None
            if p_no:
                for r in self._raw_layout_records:
                    r_p = (r.get("part_no") or "").strip().lower()
                    r_rm = (r.get("rm_erp") or "").strip().lower()
                    if r_p == p_no and (not rm_code or r_rm == rm_code):
                        matched_rec = r
                        break
                if not matched_rec:
                    for r in self._raw_layout_records:
                        if (r.get("part_no") or "").strip().lower() == p_no:
                            matched_rec = r
                            break

            if matched_rec:
                if not mo.get("layout_record"):
                    mo["layout_record"] = matched_rec
                if not mo.get("image_url") and matched_rec.get("image_url"):
                    mo["image_url"] = matched_rec.get("image_url")

                if not mo.get("layout_parts"):
                    l_parts = []
                    for pk, lbl, is_prim in [("part1", "Primary Part", True), ("part2", "Part 2", False), ("part3", "Part 3", False), ("part4", "Part 4", False)]:
                        child = matched_rec.get(pk)
                        if child and isinstance(child, dict) and child.get("part_no"):
                            cb = child.get("cut_blank") or matched_rec.get("cut_blank") or ""
                            l_parts.append({
                                "label": lbl,
                                "part_no": child.get("part_no"),
                                "base_part": child.get("base_part") or matched_rec.get("base_part", ""),
                                "cut_blank": cb,
                                "part_size": cb,
                                "blank_qty": child.get("blank_qty", 1),
                                "strip_qty": child.get("strip_qty", 1),
                                "total_blank_qty_sheet": child.get("total_blank_qty_sheet", 1),
                                "is_primary": is_prim
                            })
                    if l_parts:
                        mo["layout_parts"] = l_parts
                        if not mo.get("parts"):
                            mo["parts"] = l_parts

        return mo


    def evaluate_workflow_path(self, is_standard_layout, constraints_satisfied, yield_pct=None, company_id=None):
        """
        Determines the approval pipeline based on rules:
        1. Non-Standard layout (any Yield %, including > 96%):
           - PEPIPL -> KRYSALIS_PURCHASE_ERP (Shearing -> Krysalis -> Purchase -> ERP)
           - PEI2   -> KRYSALIS_ERP (Shearing -> Krysalis -> ERP, no Purchase team in PEI2)
        2. Standard layout:
           - All constraints satisfied -> DIRECT_ERP (Shearing -> ERP)
           - Any constraint failed     -> PURCHASE_ERP (Shearing -> Purchase -> ERP) [or DIRECT_ERP for PEI2]
        """
        cid = (company_id or "").strip().upper()
        if cid == "PEPI2":
            cid = "PEI2"
        no_purchase_team = (cid == "PEI2")

        if not is_standard_layout:
            if no_purchase_team:
                return {
                    "path": "KRYSALIS_ERP",
                    "first_stage": "KRYSALIS",
                    "status": "PENDING_KRYSALIS",
                    "description": "Non-standard layout for PEI2 routes to Krysalis review, then directly to ERP approval (no Purchase stage)."
                }
            return {
                "path": "KRYSALIS_PURCHASE_ERP",
                "first_stage": "KRYSALIS",
                "status": "PENDING_KRYSALIS",
                "description": (
                    "Non-standard layout with failed constraints requires Krysalis review, Purchase clearance, and final ERP approval."
                    if not constraints_satisfied
                    else "Non-standard layout routes to Krysalis review, Purchase clearance, and final ERP approval."
                )
            }
        
        if not constraints_satisfied and not no_purchase_team:
            return {
                "path": "PURCHASE_ERP",
                "first_stage": "PURCHASE",
                "status": "PENDING_PURCHASE",
                "description": "Constraint check failed. Requires Purchase team approval before ERP."
            }

        return {
            "path": "DIRECT_ERP",
            "first_stage": "ERP",
            "status": "PENDING_ERP",
            "description": (
                "PEI2 order routed directly to ERP approval (no Purchase stage)."
                if (no_purchase_team and not constraints_satisfied)
                else "Standardized layout with all constraints satisfied. Fast-tracked directly to ERP approval."
            )
        }

    def create_mo(self, mo_data, created_by_role="shearing"):
        """Create a new Material Order and route to first stage"""
        if created_by_role != "shearing":
            raise PermissionError("Unauthorized: Only the Shearing Production team can create Material Orders.")
        is_std = bool(mo_data.get("is_standard_layout", True))
        rm_str_check = str(mo_data.get("rm_erp", "")).upper()
        layout_str_check = str(mo_data.get("layout_name", "")).upper()
        if (
            "CUSTOM" in rm_str_check or 
            "CUSTOM" in layout_str_check or 
            mo_data.get("is_custom") or 
            rm_str_check == "__CUSTOM__" or
            str(mo_data.get("is_standard_layout", "")).lower() in ("false", "0", "no")
        ):
            is_std = False
        constraints = mo_data.get("constraints_status", {})
        if not isinstance(constraints, dict):
            constraints = {}
        constraints_satisfied = bool(constraints.get("all_satisfied", True))
        yield_pct = mo_data.get("yield_pct")
        if yield_pct is not None:
            constraints["yield_pct"] = yield_pct

        company_id = mo_data.get("company_id") or "PEPIPL"
        branch_code = mo_data.get("branch_code") or mo_data.get("branch") or company_id

        # Server-side FG RYG check for PEPIPL (GREEN / WHITE -> route to Purchase Approval)
        if str(branch_code or company_id).upper() == "PEPIPL":
            try:
                from fg_reorder_service import fg_reorder_service
                check_parts = []
                for p in (mo_data.get("part_no"), mo_data.get("base_part")):
                    if p and str(p).strip() and str(p).strip() not in check_parts:
                        check_parts.append(str(p).strip())
                for lp in (mo_data.get("parts") or []):
                    if isinstance(lp, dict):
                        p_val = lp.get("part_no") or lp.get("child_part_no") or lp.get("base_part")
                        if p_val and str(p_val).strip() and str(p_val).strip() not in check_parts:
                            check_parts.append(str(p_val).strip())

                fg_ryg_hit = None
                fg_ryg_first = None
                for cp in check_parts:
                    res = fg_reorder_service.get_fg_ryg_status_for_part(cp)
                    if res:
                        if not fg_ryg_first:
                            fg_ryg_first = res
                        if res.get("requires_purchase_approval"):
                            fg_ryg_hit = res
                            break

                chosen_ryg = fg_ryg_hit or fg_ryg_first
                if chosen_ryg:
                    constraints["fg_ryg_status"] = chosen_ryg["status"]
                    constraints["fg_ryg_part"] = chosen_ryg.get("part_no")
                    constraints["fg_ryg_ok"] = not chosen_ryg.get("requires_purchase_approval", False)
                if fg_ryg_hit:
                    failed_list = list(constraints.get("failed_constraints") or [])
                    reason = f"FG Stock {fg_ryg_hit['status']} ({fg_ryg_hit['part_no']}: {fg_ryg_hit['pipeline_total']}/{fg_ryg_hit['toc_qty']})"
                    if not any("FG Stock" in str(fc) for fc in failed_list):
                        failed_list.append(reason)
                    constraints["failed_constraints"] = failed_list
                    constraints["all_satisfied"] = False
                    constraints_satisfied = False
            except Exception:
                pass

        routing = self.evaluate_workflow_path(is_std, constraints_satisfied, yield_pct=yield_pct, company_id=company_id)
        now_iso = datetime.utcnow().isoformat() + "Z"

        mo_id = (mo_data.get("mo_number") or "").strip()
        if mo_id and self.get_mo(mo_id):
            mo_id = ""
        if not mo_id:
            try:
                import db_clean as clean_db
                seq = int(clean_db.get_next_id("app_mo") or 1)
                mo_id = f"MO-{datetime.utcnow().year}-{seq:04d}"
            except Exception:
                mo_id = f"MO-{int(time.time())}"
        
        audit_entry = {
            "action": "CREATED",
            "actor_role": created_by_role,
            "actor_name": ROLES.get(created_by_role, {}).get("name", "Shearing"),
            "timestamp": now_iso,
            "stage": routing["first_stage"],
            "company_id": company_id,
            "branch_code": branch_code,
            "remarks": mo_data.get("notes") or f"MO initiated by Shearing team. Routing: {routing.get('description', '')}",
            "meta": {
                "is_standard_layout": is_std,
                "layout_doc_url": mo_data.get("layout_doc_url", ""),
                "layout_doc_filename": mo_data.get("layout_doc_filename", ""),
                "layout_name": mo_data.get("layout_name", "")
            }
        }

        # Parse endbits if provided so they are persisted in both app_mo and audit_trail meta
        raw_eb = mo_data.get("endbits")
        if not raw_eb and isinstance(constraints, dict):
            raw_eb = constraints.get("endbits")
        parsed_endbits = []
        if isinstance(raw_eb, str) and raw_eb.strip():
            try:
                parsed_endbits = json.loads(raw_eb)
            except Exception:
                parsed_endbits = []
        elif isinstance(raw_eb, list):
            parsed_endbits = raw_eb
        if parsed_endbits:
            audit_entry["meta"]["endbits"] = parsed_endbits

        record = {
            "mo_number": mo_id,
            "company_id": company_id,
            "branch_code": branch_code,
            "branch": branch_code,
            "part_no": mo_data.get("part_no", ""),
            "base_part": mo_data.get("base_part", ""),
            "rm_erp": mo_data.get("rm_erp", ""),
            "grade": mo_data.get("grade", ""),
            "is_standard_layout": is_std,
            "layout_name": mo_data.get("layout_name", ""),
            "yield_pct": yield_pct,
            "thickness": mo_data.get("thickness"),
            "length": mo_data.get("length"),
            "width": mo_data.get("width"),
            "target_qty": mo_data.get("target_qty", 1),
            "sheets_required": mo_data.get("sheets_required", 1),
            "layout_doc_url": mo_data.get("layout_doc_url", ""),
            "layout_doc_filename": mo_data.get("layout_doc_filename", ""),
            "endbits": parsed_endbits,
            "endbit_weight": mo_data.get("endbit_weight") or 0,
            "constraints_status": constraints,
            "workflow_path": routing["path"],
            "current_stage": routing["first_stage"],
            "status": routing["status"],
            "audit_trail": [audit_entry],
            "created_by": created_by_role,
            "created_at": now_iso,
            "updated_at": now_iso,
            "stock_deducted": False
        }

        # Live database stock allocation occurs strictly upon final ERP approval
        if isinstance(record.get("constraints_status"), dict):
            record["constraints_status"]["stock_deducted"] = False

        # Multi-parts for non-standard layout (to increase yield)
        parts_data = mo_data.get("parts")
        parsed_parts = []
        if isinstance(parts_data, str) and parts_data.strip():
            try:
                parsed_parts = json.loads(parts_data)
            except Exception:
                parsed_parts = []
        elif isinstance(parts_data, list):
            parsed_parts = parts_data

        if parsed_parts:
            record["parts"] = parsed_parts
            record["parts_list"] = parsed_parts
            record["part1"] = parsed_parts[0] if len(parsed_parts) > 0 else None
            record["part2"] = parsed_parts[1] if len(parsed_parts) > 1 else None
            record["part3"] = parsed_parts[2] if len(parsed_parts) > 2 else None
            record["part4"] = parsed_parts[3] if len(parsed_parts) > 3 else None
            if isinstance(record.get("constraints_status"), dict):
                record["constraints_status"]["parts"] = parsed_parts

        # 1. Save to clean Supabase app_mo table FIRST so foreign keys exist
        saved = False
        if self.use_supabase:
            try:
                import db_clean as clean_db
                app_mo_data = {
                    "mo_no": record.get("mo_number"),
                    "rm_code": record.get("rm_erp"),
                    "grade": record.get("grade", ""),
                    "thickness": record.get("thickness"),
                    "length": record.get("length"),
                    "width": record.get("width"),
                    "company_id": company_id,
                    "branch_code": branch_code,
                    "no_of_rm_sheets": record.get("sheets_required") or 1,
                    "parts_produced": record.get("parts") or [],
                    "parts_qty": record.get("target_qty") or 0,
                    "endbits": json.dumps(record["endbits"]) if record.get("endbits") else "",
                    "endbit_weight": record.get("endbit_weight") or 0,
                    "yield_pct": record.get("yield_pct") or 0,
                    "workflow_path": record.get("workflow_path", "DIRECT_ERP"),
                    "current_stage": record.get("current_stage", "KRYSALIS"),
                    "status": record.get("status", "PENDING_KRYSALIS"),
                    "remarks": f"[{company_id} - {branch_code}] {record.get('notes', '')}".strip(),
                    "created_by": record.get("created_by_role", "shearing"),
                    "audit_trail": record.get("audit_trail", [])
                }
                res = clean_db.create_app_mo(app_mo_data, company_id=company_id)
                if res.get("success"):
                    saved = True
                    print(f"[MO Workflow] Successfully added {record.get('mo_number')} to clean app_mo table")
                else:
                    err_msg = res.get("error") or "Unknown database error"
                    print(f"[MO Workflow] app_mo insert error: {err_msg}")
                    raise RuntimeError(f"Database insertion failed: {err_msg}")
            except Exception as e:
                print(f"[MO Workflow] Error saving to app_mo: {e}")
                raise

        # 2. Plan end bits metadata on the MO record without adding to End Bits Store until ERP release
        created_endbits = self.save_endbits_from_mo(record, mo_data.get("endbits"), persist=False)
        record["endbits"] = created_endbits
        if "constraints_status" in record and isinstance(record["constraints_status"], dict):
            record["constraints_status"]["endbits"] = created_endbits
        if created_endbits:
            audit_entry["remarks"] = f"{audit_entry['remarks']} [End Bits Planned: {len(created_endbits)} offcut types (added on ERP release)]"

        # Always keep local backup store synchronized
        self._save_local(record)

        # Dispatch real-time notification to the assigned review department
        first_stage = routing.get("first_stage", "ERP")
        target_role = first_stage.lower()
        role_name = ROLES.get(target_role, {}).get("name", first_stage)
        self.notification_engine.create_notification(
            target_role=target_role,
            notif_type="MO_CREATED",
            mo_number=mo_id,
            title=f"New MO {mo_id} Received",
            message=f"New Material Order {mo_id} ({record.get('part_no','')}) created by Shearing. Assigned to {role_name} for clearance.",
            sender_role=created_by_role,
            sender_name=ROLES.get(created_by_role, {}).get("name", "Shearing"),
            priority="normal",
            extra_data={"part_no": record.get("part_no"), "stage": first_stage},
            company_id=record.get("company_id") or record.get("branch_code")
        )

        if self._cached_mos is not None:
            self._normalize_mo(record)
            self._cached_mos.insert(0, record)
        return record

    def list_mos(self, role=None, stage=None, status=None, company_id=None):
        """List MOs with optional filtering, company_id tenant isolation, single-flight lock & lightweight freshness check"""
        now = time.time()
        all_mos = None
        if self._cached_mos is not None:
            age = now - self._cache_time
            if age < 5.0:
                all_mos = self._cached_mos
            elif age < self._cache_ttl and self.use_supabase:
                try:
                    sig_res = requests.get(
                        f"{SUPABASE_URL}/rest/v1/app_mo?select=id,updated_at&order=updated_at.desc.nullslast&limit=1",
                        headers=self._get_supabase_headers(),
                        timeout=3
                    )
                    if sig_res.status_code == 200:
                        s_rows = sig_res.json() or []
                        cur_sig = (s_rows[0].get("id"), s_rows[0].get("updated_at")) if s_rows else None
                        if cur_sig == self._cached_sig:
                            self._cache_time = now
                            all_mos = self._cached_mos
                except Exception:
                    all_mos = self._cached_mos

        if all_mos is None:
            acquired = self._mos_lock.acquire(timeout=10)
            try:
                now2 = time.time()
                if self._cached_mos is not None and (now2 - self._cache_time) < 10.0:
                    all_mos = self._cached_mos
                else:
                    all_mos = []
                    fetched_from_supabase = False
                    if self.use_supabase:
                        # Use lightweight columns (~145KB instead of 41MB audit_trail base64 images) to save Render RAM & bandwidth
                        light_cols = "id,date,mo_no,rm_code,no_of_rm_sheets,parts_produced,parts_qty,endbits,endbit_weight,yield_pct,workflow_path,current_stage,status,remarks,created_at,updated_at,company_id,branch_code"
                        try:
                            page_size = 200
                            offset = 0
                            while True:
                                res = requests.get(
                                    f"{SUPABASE_URL}/rest/v1/app_mo?select={light_cols}&order=id.desc&limit={page_size}&offset={offset}",
                                    headers=self._get_supabase_headers(),
                                    timeout=6
                                )
                                if res.status_code == 200:
                                    batch = res.json() or []
                                    all_mos.extend(batch)
                                    fetched_from_supabase = True
                                    if len(batch) < page_size:
                                        break
                                    offset += page_size
                                else:
                                    print(f"[MO Workflow] Supabase query error on app_mo offset={offset}: HTTP {res.status_code}")
                                    break
                            # Attach erp_mo_number from lightweight erp_mo_reports (reference_no -> mo_doc_no)
                            try:
                                r_erp = requests.get(
                                    f"{SUPABASE_URL}/rest/v1/erp_mo_reports?select=reference_no,mo_doc_no&order=id.desc&limit=500",
                                    headers=self._get_supabase_headers(),
                                    timeout=4
                                )
                                if r_erp.status_code == 200:
                                    erp_map = {}
                                    for er in (r_erp.json() or []):
                                        ref = str(er.get("reference_no") or "").strip()
                                        doc = str(er.get("mo_doc_no") or "").strip()
                                        if ref and doc and doc != ref and ref not in erp_map:
                                            erp_map[ref] = doc
                                    for m in all_mos:
                                        m_no = str(m.get("mo_no") or m.get("mo_number") or "").strip()
                                        if m_no in erp_map:
                                            m["erp_mo_number"] = erp_map[m_no]
                            except Exception:
                                pass
                        except Exception as e:
                            print(f"[MO Workflow] Supabase query error on app_mo: {e}")

                    # Supabase PostgreSQL is the primary database. Fall back to local backup only if Supabase is offline
                    if not fetched_from_supabase:
                        all_mos = self._cached_mos if self._cached_mos is not None else self._load_local()

                    for m in all_mos:
                        self._normalize_mo(m)
                        # Strip heavy base64 screenshots from list cache (~38MB RAM saved); get_mo() fetches full image on demand
                        if isinstance(m, dict):
                            if str(m.get("layout_doc_url") or "").startswith("data:image/"):
                                m["has_layout_doc"] = True
                                m["layout_doc_url"] = ""
                            tr = m.get("audit_trail")
                            if isinstance(tr, list):
                                for entry in tr:
                                    if isinstance(entry, dict) and isinstance(entry.get("meta"), dict):
                                        if str(entry["meta"].get("layout_doc_url") or "").startswith("data:image/"):
                                            entry["meta"]["layout_doc_url"] = ""

                    if fetched_from_supabase or not self.use_supabase:
                        self._cached_mos = all_mos
                        self._cache_time = time.time()
                        if all_mos:
                            latest = max(all_mos, key=lambda x: str(x.get("updated_at") or ""))
                            self._cached_sig = (latest.get("id"), latest.get("updated_at"))
            finally:
                if acquired:
                    self._mos_lock.release()

        mos = all_mos
        if company_id:
            c_id = str(company_id).strip().upper()
            if c_id == "PEPI2":
                c_id = "PEI2"
            if c_id != "ALL":
                mos = [m for m in mos if (m.get("company_id") or m.get("branch_code") or m.get("branch") or "PEPIPL").strip().upper() == c_id]
        if stage:
            mos = [m for m in mos if m.get("current_stage") == stage]
        if status:
            mos = [m for m in mos if m.get("status") == status]

        return mos


    def get_mo(self, mo_number):
        """Get single MO by MO number from clean app_mo or local store"""
        if not mo_number:
            return None
        clean_mo = str(mo_number).strip()
        clean_upper = clean_mo.upper()
        if self.use_supabase:
            for tbl in ["app_mo"]:
                try:
                    found_mo = None
                    # 1. Try mo_no column
                    res = requests.get(
                        f"{SUPABASE_URL}/rest/v1/{tbl}?mo_no=eq.{clean_mo}&select=*",
                        headers=self._get_supabase_headers(),
                        timeout=10
                    )
                    if res.status_code == 200 and res.json():
                        found_mo = self._normalize_mo(res.json()[0])

                    # 2. Try mo_number column
                    if not found_mo:
                        res_num = requests.get(
                            f"{SUPABASE_URL}/rest/v1/{tbl}?mo_number=eq.{clean_mo}&select=*",
                            headers=self._get_supabase_headers(),
                            timeout=10
                        )
                        if res_num.status_code == 200 and res_num.json():
                            found_mo = self._normalize_mo(res_num.json()[0])

                    # 3. Also try lookup by id if mo_number is numeric
                    if not found_mo and clean_mo.isdigit():
                        res_id = requests.get(
                            f"{SUPABASE_URL}/rest/v1/{tbl}?id=eq.{clean_mo}&select=*",
                            headers=self._get_supabase_headers(),
                            timeout=10
                        )
                        if res_id.status_code == 200 and res_id.json():
                            found_mo = self._normalize_mo(res_id.json()[0])

                    if found_mo:
                        if not found_mo.get("endbits"):
                            mo_key = str(found_mo.get("mo_number") or clean_mo).strip()
                            eb_res = requests.get(
                                f"{SUPABASE_URL}/rest/v1/endbits?mo_no=eq.{mo_key}&select=*",
                                headers=self._get_supabase_headers(),
                                timeout=8
                            )
                            if eb_res.status_code == 200 and eb_res.json():
                                hydrated = []
                                for er in eb_res.json():
                                    eb_txt = str(er.get("endbit") or "").strip()
                                    if eb_txt.startswith("["):
                                        try:
                                            import ast
                                            nested = ast.literal_eval(eb_txt)
                                            if isinstance(nested, list):
                                                hydrated.extend(nested)
                                                continue
                                        except Exception:
                                            pass
                                    hydrated.append({
                                        "id": er.get("id"),
                                        "endbit_id": er.get("id"),
                                        "mo_number": mo_key,
                                        "dim": eb_txt,
                                        "grade": found_mo.get("grade") or "",
                                        "total_qty": er.get("quantity") or 1,
                                        "available_qty": er.get("quantity") or 1,
                                        "weight_kg": er.get("weight") or 0
                                    })
                                if hydrated:
                                    found_mo["endbits"] = hydrated
                        if not found_mo.get("endbits"):
                            for lm in self._load_local():
                                lm_no = str(lm.get("mo_number") or lm.get("mo_no") or "").strip().upper()
                                if lm_no == str(found_mo.get("mo_number") or clean_mo).strip().upper():
                                    lm_norm = self._normalize_mo(lm)
                                    if lm_norm.get("endbits"):
                                        found_mo["endbits"] = lm_norm["endbits"]
                                    break
                        return found_mo
                except Exception:
                    pass

        mos = self._load_local()
        for m in mos:
            m_no = str(m.get("mo_number") or m.get("mo_no") or "").strip().upper()
            m_id = str(m.get("id") or "").strip()
            if m_no == clean_upper or m_id == clean_mo or (clean_upper in m_no and len(clean_upper) >= 6):
                return self._normalize_mo(m)
        return None

    def approve_mo(self, mo_number, role, remarks="Approved", erp_mo_number=None):
        """Process role approval and advance to next stage in workflow"""
        mo = self.get_mo(mo_number)
        if not mo:
            return None, "Material Order not found."

        current_stage = mo.get("current_stage")
        role_info = ROLES.get(role, {})
        allowed_stages = role_info.get("can_approve_stages", [])

        if current_stage not in allowed_stages:
            return None, f"Role '{role}' is not authorized to approve stage '{current_stage}'."

        if role == "purchase":
            is_eb = bool(mo.get("is_endbit") or mo.get("is_end_bit") or mo.get("is_endbit_mo"))
            wf_path = mo.get("workflow_path") or ""
            if is_eb or "PURCHASE" not in wf_path or current_stage != "PURCHASE":
                return None, "Purchase clearance is strictly for orders requiring raw material clearance or layout verification, not for endbits or direct-ERP orders."

        now_iso = datetime.utcnow().isoformat() + "Z"
        audit_trail = mo.get("audit_trail", [])
        path = mo.get("workflow_path", "DIRECT_ERP")

        next_stage = None
        next_status = None

        if current_stage == "KRYSALIS":
            mo_cid = (mo.get("company_id") or mo.get("branch_code") or "").strip().upper()
            if mo_cid == "PEPI2":
                mo_cid = "PEI2"
            if mo_cid == "PEI2":
                mo["workflow_path"] = "KRYSALIS_ERP"
                next_stage = "ERP"
                next_status = "PENDING_ERP"
            else:
                if mo.get("workflow_path") == "KRYSALIS_ERP":
                    mo["workflow_path"] = "KRYSALIS_PURCHASE_ERP"
                next_stage = "PURCHASE"
                next_status = "PENDING_PURCHASE"
        elif current_stage == "PURCHASE":
            next_stage = "ERP"
            next_status = "PENDING_ERP"
        elif current_stage == "ERP":
            next_stage = "COMPLETED"
            next_status = "RELEASED_TO_ERP"
            if erp_mo_number:
                clean_erp_no = str(erp_mo_number).strip()
                mo["erp_mo_number"] = clean_erp_no
                if isinstance(mo.get("constraints_status"), dict):
                    mo["constraints_status"]["erp_mo_number"] = clean_erp_no
                remarks = f"{remarks} [ERP System MO #: {clean_erp_no}]"
            # Real-time multi-table database execution strictly upon final ERP release
            db_updates = self.execute_mo_completion(mo)
            mo["db_updates"] = db_updates
            rm_info = db_updates.get("rm_stock")
            eb_info = db_updates.get("endbit_stock")
            parts_info = db_updates.get("parts_stock")
            upd_parts = []
            if rm_info:
                upd_parts.append(f"Deducted {rm_info['deducted_sheets']} sheets from RM ({rm_info.get('item_code','')})")
            if eb_info:
                upd_parts.append(f"Deducted {eb_info['deducted']} offcut(s) from End Bits Store ({eb_info.get('endbit_id','')})")
            if parts_info:
                if isinstance(parts_info, list):
                    for pi in parts_info:
                        upd_parts.append(f"Added {pi['added_qty']} units to FG/WIP ({pi['item_code']})")
                elif isinstance(parts_info, dict):
                    upd_parts.append(f"Added {parts_info['added_qty']} units to FG/WIP ({parts_info.get('item_code','')})")
            if db_updates.get("erp_report"):
                upd_parts.append("ERP MO Cutting Report recorded")

            if upd_parts:
                remarks = f"{remarks}. [Database Updated: {'; '.join(upd_parts)}]"

        audit_trail.append({
            "action": "APPROVED",
            "actor_role": role,
            "actor_name": role_info.get("name", role),
            "timestamp": now_iso,
            "stage": current_stage,
            "remarks": remarks
        })

        mo["current_stage"] = next_stage
        mo["status"] = next_status
        mo["updated_at"] = now_iso
        mo["audit_trail"] = audit_trail

        self._update_mo(mo)

        # Dispatch real-time notifications based on stage movement
        if next_stage == "PURCHASE":
            self.notification_engine.create_notification(
                target_role="purchase",
                notif_type="MO_ROUTED",
                mo_number=mo_number,
                title=f"MO {mo_number} Routed to Purchase",
                message=f"Material Order {mo_number} ({mo.get('part_no','')}) cleared by Krysalis. Raw material clearance required by Purchase.",
                sender_role=role,
                sender_name=role_info.get("name", role),
                priority="normal",
                extra_data={"part_no": mo.get("part_no"), "stage": "PURCHASE"},
                company_id=mo.get("company_id") or mo.get("branch_code")
            )
        elif next_stage == "ERP":
            prev_name = role_info.get("name", role)
            self.notification_engine.create_notification(
                target_role="erp",
                notif_type="MO_ROUTED",
                mo_number=mo_number,
                title=f"MO {mo_number} Routed to ERP",
                message=f"Material Order {mo_number} ({mo.get('part_no','')}) cleared by {prev_name}. Pending final release into live ERP.",
                sender_role=role,
                sender_name=prev_name,
                priority="normal",
                extra_data={"part_no": mo.get("part_no"), "stage": "ERP"},
                company_id=mo.get("company_id") or mo.get("branch_code")
            )
        elif next_stage == "COMPLETED":
            erp_tag = f" (ERP MO: {mo.get('erp_mo_number')})" if mo.get("erp_mo_number") else ""
            self.notification_engine.create_notification(
                target_role="shearing",
                notif_type="MO_APPROVED",
                mo_number=mo_number,
                title=f"🎉 MO {mo_number} Released to Live ERP",
                message=f"Material Order {mo_number} ({mo.get('part_no','')}) has been approved and released to live ERP{erp_tag}! Production cutting can proceed.",
                sender_role=role,
                sender_name=role_info.get("name", role),
                priority="success",
                extra_data={"part_no": mo.get("part_no"), "erp_mo_number": mo.get("erp_mo_number"), "stage": "COMPLETED"},
                company_id=mo.get("company_id") or mo.get("branch_code")
            )

        return mo, None

    def execute_mo_completion(self, mo):
        """
        Executes real-time ERP completion across database tables upon final ERP approval:
        For Normal MO:
        1. Deducts sheets_required from rm_main_store_stock (Raw Material Inventory)
        2. Increments target_qty in parts_fg_wip_stock (Finished Goods / WIP Inventory) for all parts
        3. Inserts cutting order record into erp_mo_reports (ERP MO Report History) for all parts
        4. Updates mrp_rm_sheet_bom (increments inhouse_erp_qty, decrements balance_qty)

        For End Bit MO:
        1. Deducts endbits_used from endbit_records (Supabase) and data_endbits_store.json (Local)
        2. Increments produced quantity in parts_fg_wip_stock for all parts produced
        3. Inserts cutting order records into erp_mo_reports for each part produced
        Returns a summary dict of all table updates made.
        """
        updates_summary = {
            "rm_stock": None,
            "endbit_stock": None,
            "parts_stock": None,
            "erp_report": None,
            "mrp_sheet_bom": None
        }

        if mo.get("stock_deducted"):
            print(f"[MO Execution] Stock already deducted for {mo.get('mo_number')}, skipping duplicate execution.")
            return updates_summary

        cs = mo.get("constraints_status") or {}
        if isinstance(cs, str):
            try:
                cs = json.loads(cs)
            except Exception:
                cs = {}

        is_endbit = bool(
            cs.get("is_endbit_mo") or
            cs.get("endbit_id") or
            "ENDBIT" in str(mo.get("rm_erp", "")).upper() or
            "OFFCUT" in str(mo.get("layout_name", "")).upper() or
            mo.get("workflow_path") == "FROM_ENDBIT"
        )

        headers = self._get_supabase_headers() if self.use_supabase else {}
        sheets = float(mo.get("sheets_required") or 1.0)
        target_qty = float(mo.get("target_qty") or 1.0)
        part_no = mo.get("part_no", "")
        rm_erp = mo.get("rm_erp", "")
        now_date = datetime.utcnow().strftime("%Y-%m-%d")
        now_iso = datetime.utcnow().isoformat() + "Z"
        mo_num = mo.get("mo_number", "")

        # Extract list of all child parts produced
        parts_list = mo.get("parts") or cs.get("parts")
        if isinstance(parts_list, str):
            try:
                parts_list = json.loads(parts_list)
            except Exception:
                parts_list = []
        if not parts_list or not isinstance(parts_list, list):
            parts_list = [{
                "part_no": part_no,
                "base_part": mo.get("base_part") or (part_no.split(" - ")[0].strip() if part_no else ""),
                "no_of_parts": target_qty,
                "target_qty": target_qty
            }]

        if is_endbit:
            # =========================================================================
            # END BIT MO EXECUTION: Deduct endbits, update FG stock for each part, post cutting orders
            # =========================================================================
            endbit_id = cs.get("endbit_id") or mo.get("endbit_id") or ""
            endbit_name = cs.get("endbit_name") or mo.get("layout_name") or "End Bit"
            endbits_used = float(mo.get("sheets_required") or 1.0)
            dim_str = f"{mo.get('thickness','')}*{mo.get('length','')}*{mo.get('width','')}"

            # 1. Deduct from End Bits Store (Local + Supabase endbit_records)
            if endbit_id:
                try:
                    all_ebs = self._load_endbits_local()
                    target_eb = None
                    for eb in all_ebs:
                        if eb.get("endbit_id") == endbit_id or eb.get("id") == endbit_id:
                            avail = float(eb.get("available_qty") or 0)
                            new_avail = max(0.0, avail - endbits_used)
                            new_used = float(eb.get("used_qty") or 0) + endbits_used
                            eb["available_qty"] = int(new_avail) if new_avail == int(new_avail) else new_avail
                            eb["used_qty"] = int(new_used) if new_used == int(new_used) else new_used
                            eb["status"] = "CONSUMED" if new_avail <= 0 else "PARTIALLY_USED"
                            eb["updated_at"] = now_iso

                            if "parts_created" not in eb or not isinstance(eb["parts_created"], list):
                                eb["parts_created"] = []

                            for itm in parts_list:
                                p_code = itm.get("part_no", "")
                                p_q = float(itm.get("no_of_parts") or itm.get("target_qty") or 1)
                                tx = {
                                    "id": f"PFE-{int(time.time()*1000)}",
                                    "mo_number": mo_num,
                                    "part_no": p_code,
                                    "parts_produced": p_q,
                                    "endbits_used": endbits_used,
                                    "timestamp": now_iso,
                                    "stage": "COMPLETED",
                                    "remarks": f"MO {mo_num} approved by ERP and completed."
                                }
                                eb["parts_created"].insert(0, tx)

                            target_eb = eb
                            break

                    if target_eb:
                        self._save_endbits_local(all_ebs)
                        if self.use_supabase:
                            try:
                                self.session.patch(
                                    f"{SUPABASE_URL}/rest/v1/endbit_records?endbit_id=eq.{endbit_id}",
                                    headers=headers,
                                    json={
                                        "available_qty": target_eb["available_qty"],
                                        "used_qty": target_eb["used_qty"],
                                        "status": target_eb["status"],
                                        "parts_created": target_eb["parts_created"],
                                        "updated_at": now_iso
                                    },
                                    timeout=6
                                )
                            except Exception as e:
                                print(f"[MO Execution] Supabase endbit_records update error: {e}")

                        updates_summary["endbit_stock"] = {
                            "endbit_id": endbit_id,
                            "previous_qty": target_eb.get("available_qty", 0) + endbits_used,
                            "deducted": endbits_used,
                            "new_qty": target_eb.get("available_qty", 0)
                        }
                        print(f"[MO Execution] End bit {endbit_id} deducted: {endbits_used} Nos. Status: {target_eb.get('status')}")
                except Exception as e:
                    print(f"[MO Execution] Error deducting endbit stock: {e}")

            # 2. Update parts_fg_wip_stock for all parts (Live read & write)
            parts_credited = []
            if self.use_supabase:
                for itm in parts_list:
                    p_item = (itm.get("part_no") or "").strip()
                    if not p_item:
                        continue
                    p_prod = float(itm.get("no_of_parts") or itm.get("target_qty") or 1)
                    try:
                        r_fg = self.session.get(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?item_code=eq.{p_item}", headers=headers, timeout=6)
                        if r_fg.status_code == 200 and r_fg.json():
                            fg_row = r_fg.json()[0]
                            cur_fg = float(fg_row.get("onhand_stock") or 0)
                            new_fg = cur_fg + p_prod
                            self.session.patch(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?id=eq.{fg_row['id']}", headers=headers, json={"onhand_stock": new_fg}, timeout=6)
                            parts_credited.append({
                                "item_code": p_item,
                                "previous_stock": cur_fg,
                                "added_qty": p_prod,
                                "new_stock": new_fg
                            })
                            print(f"[MO Execution] parts_fg_wip_stock updated for {p_item}: {cur_fg} -> {new_fg}")
                        else:
                            new_fg_row = {
                                "item_code": p_item,
                                "item_desc": f"{p_item} (MO {mo_num} from Offcut {endbit_name})",
                                "uom": "NOS",
                                "store_desc": "FG AND WIP STORES",
                                "onhand_stock": p_prod,
                                "category_desc": "FINISHED GOODS"
                            }
                            self.session.post(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock", headers=headers, json=new_fg_row, timeout=6)
                            parts_credited.append({
                                "item_code": p_item,
                                "previous_stock": 0,
                                "added_qty": p_prod,
                                "new_stock": p_prod
                            })
                            print(f"[MO Execution] parts_fg_wip_stock inserted new row for {p_item}: {p_prod}")
                    except Exception as e:
                        print(f"[MO Execution] Error updating FG stock for {p_item}: {e}")

                    if self.erp_service:
                        self.erp_service.add_parts_stock_in_memory(p_item, p_prod, item_code=p_item)

            updates_summary["parts_stock"] = parts_credited

            # 3. Insert into erp_mo_reports for each part
            if self.use_supabase:
                for idx, itm in enumerate(parts_list):
                    p_item = (itm.get("part_no") or "").strip()
                    if not p_item:
                        continue
                    p_prod = float(itm.get("target_qty") or (float(itm.get("no_of_parts", 1)) * float(itm.get("blank_per_strip", 1))) or 1)
                    sub_order_no = f"CUT-{mo_num}-{idx+1}" if len(parts_list) > 1 else f"CUT-{mo_num}"
                    try:
                        erp_mo_id = mo.get("erp_mo_number") or mo_num
                        erp_entry = {
                            "mo_doc_no": erp_mo_id,
                            "doc_date": now_date,
                            "order_status": "COMPLETED",
                            "cutting_order_no": sub_order_no,
                            "cutting_order_date": now_date,
                            "rm_code": f"ENDBIT-{endbit_id or 'MANUAL'}",
                            "rm_desc": f"End Bit Offcut {endbit_name} ({dim_str})",
                            "number_of_sheets": endbits_used,
                            "reference_no": mo_num,
                            "parent_code": p_item,
                            "parent_qty_per_sheet": round(p_prod / max(1.0, endbits_used), 2),
                            "total_parent_qty": p_prod,
                            "cutting_plan_no": f"OFFCUT-{endbit_id or mo_num}",
                            "uom": "NOS"
                        }
                        self.session.post(f"{SUPABASE_URL}/rest/v1/erp_mo_reports", headers=headers, json=erp_entry, timeout=6)
                    except Exception as e:
                        print(f"[MO Execution] Error writing erp_mo_reports for {p_item}: {e}")

                updates_summary["erp_report"] = f"Created {len(parts_list)} cutting report entries"

            mo["stock_deducted"] = True
            if isinstance(mo.get("constraints_status"), dict):
                mo["constraints_status"]["stock_deducted"] = True
            return updates_summary

        else:
            # =========================================================================
            # NORMAL SHEET MO EXECUTION: Deduct rm_main_store_stock, update parts_fg_wip_stock, erp_mo_reports, mrp
            # =========================================================================
            # Persist generated end bits into End Bits Store strictly upon ERP release
            try:
                created_ebs = self.save_endbits_from_mo(mo, mo.get("endbits") or cs.get("endbits"), persist=True)
                if created_ebs:
                    mo["endbits"] = created_ebs
                    if isinstance(mo.get("constraints_status"), dict):
                        mo["constraints_status"]["endbits"] = created_ebs
                    updates_summary["endbits_created"] = len(created_ebs)
            except Exception as e:
                print(f"[MO Execution] Error saving endbits on ERP release: {e}")

            if not self.use_supabase:
                mo["stock_deducted"] = True
                return updates_summary

            # 1. Update rm_main_store_stock (Deduct sheets_required)
            try:
                rm_row = None
                t = mo.get("thickness")
                l = mo.get("length")
                w = mo.get("width")

                # A. Try exact match on item_code == rm_erp
                if rm_erp:
                    r = self.session.get(f"{SUPABASE_URL}/rest/v1/rm_main_store_stock?item_code=eq.{rm_erp}", headers=headers, timeout=6)
                    if r.status_code == 200 and r.json():
                        rm_row = r.json()[0]

                # B. Match by thickness AND dimensions (e.g. 1.5*2500*1250)
                if not rm_row and t and l and w:
                    t_str = str(t).rstrip(".0")
                    l_int = int(float(l))
                    w_int = int(float(w))
                    dim_q = f"item_desc.ilike.*{t_str}*{l_int}*{w_int}*,item_code.ilike.*{t_str}*{l_int}*{w_int}*"
                    r2 = self.session.get(f"{SUPABASE_URL}/rest/v1/rm_main_store_stock?or=({dim_q})&limit=5", headers=headers, timeout=6)
                    if r2.status_code == 200 and r2.json():
                        rm_row = r2.json()[0]

                # C. If dimensions without thickness, query with limit 50 and match
                if not rm_row and l and w:
                    l_int = int(float(l))
                    w_int = int(float(w))
                    r3 = self.session.get(f"{SUPABASE_URL}/rest/v1/rm_main_store_stock?or=(item_desc.ilike.*{l_int}*{w_int}*,item_code.ilike.*{l_int}*{w_int}*)&limit=50", headers=headers, timeout=6)
                    if r3.status_code == 200 and r3.json():
                        for row in r3.json():
                            desc = f"{row.get('item_desc','')} {row.get('item_code','')}"
                            if t and str(t) in desc:
                                rm_row = row
                                break
                        if not rm_row:
                            rm_row = r3.json()[0]

                if rm_row:
                    cur_stock = float(rm_row.get("onhand_stock") or 0)
                    new_stock = max(0.0, cur_stock - sheets)
                    patch_payload = {"onhand_stock": new_stock}
                    unit_wt = rm_row.get("weight")
                    if unit_wt:
                        patch_payload["total_weight"] = round(new_stock * float(unit_wt), 2)

                    self.session.patch(f"{SUPABASE_URL}/rest/v1/rm_main_store_stock?id=eq.{rm_row['id']}", headers=headers, json=patch_payload, timeout=6)
                    updates_summary["rm_stock"] = {
                        "item_code": rm_row.get("item_code"),
                        "item_desc": rm_row.get("item_desc"),
                        "previous_stock": cur_stock,
                        "deducted_sheets": sheets,
                        "new_stock": new_stock
                    }
                    print(f"[MO Execution] rm_main_store_stock updated for {rm_row.get('item_code')}: {cur_stock} -> {new_stock}")
                    if self.erp_service:
                        self.erp_service.deduct_rm_stock_in_memory(rm_erp, sheets, item_code=rm_row.get("item_code"))
            except Exception as e:
                print(f"[MO Execution] Error updating rm_main_store_stock: {e}")

            # 2. Update parts_fg_wip_stock for all parts (Increment qty)
            parts_credited = []
            try:
                for itm in parts_list:
                    p_code = (itm.get("part_no") or "").strip()
                    if not p_code:
                        continue
                    p_qty = float(itm.get("target_qty") or (float(itm.get("no_of_parts", 1)) * float(itm.get("blank_per_strip", 1)) * sheets) or target_qty)
                    fg_row = None
                    base_p = itm.get("base_part") or (p_code.split(" - ")[0].strip() if p_code else "")
                    item_match = re.search(r'item\s*(\d+)', p_code, re.IGNORECASE)
                    item_num = item_match.group(1) if item_match else ""

                    # A. Try exact match on item_code == p_code
                    r = self.session.get(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?item_code=eq.{p_code}", headers=headers, timeout=6)
                    if r.status_code == 200 and r.json():
                        fg_row = r.json()[0]

                    # B. Search base_part + Item X
                    if not fg_row and base_p and item_num:
                        q_part = f"item_code.ilike.*{base_p}*ITEM{item_num}*,item_code.ilike.*{base_p}*ITEM*{item_num}*,item_desc.ilike.*{base_p}*ITEM*{item_num}*"
                        r2 = self.session.get(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?or=({q_part})&limit=5", headers=headers, timeout=6)
                        if r2.status_code == 200 and r2.json():
                            fg_row = r2.json()[0]

                    # C. Search base_p prefix
                    if not fg_row and base_p:
                        r3 = self.session.get(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?item_code=ilike.{base_p}%&limit=10", headers=headers, timeout=6)
                        if r3.status_code == 200 and r3.json():
                            for row in r3.json():
                                if "SH" in row.get("item_code", "") or "SHEAR" in row.get("item_desc", ""):
                                    fg_row = row
                                    break
                            if not fg_row:
                                fg_row = r3.json()[0]

                    if fg_row:
                        cur_fg = float(fg_row.get("onhand_stock") or 0)
                        new_fg = cur_fg + p_qty
                        patch_fg = {"onhand_stock": new_fg}
                        self.session.patch(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?id=eq.{fg_row['id']}", headers=headers, json=patch_fg, timeout=6)
                        parts_credited.append({
                            "item_code": fg_row.get("item_code"),
                            "item_desc": fg_row.get("item_desc"),
                            "previous_stock": cur_fg,
                            "added_qty": p_qty,
                            "new_stock": new_fg
                        })
                        print(f"[MO Execution] parts_fg_wip_stock updated for {fg_row.get('item_code')}: {cur_fg} -> {new_fg}")
                    else:
                        new_fg_row = {
                            "item_code": p_code,
                            "item_desc": f"{p_code} (MO {mo_num})",
                            "uom": "NOS",
                            "store_desc": "FG AND WIP STORES",
                            "onhand_stock": p_qty,
                            "category_desc": "FINISHED GOODS"
                        }
                        self.session.post(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock", headers=headers, json=new_fg_row, timeout=6)
                        parts_credited.append({
                            "item_code": p_code,
                            "item_desc": new_fg_row["item_desc"],
                            "previous_stock": 0,
                            "added_qty": p_qty,
                            "new_stock": p_qty
                        })
                        print(f"[MO Execution] parts_fg_wip_stock inserted new row for {p_code}: {p_qty}")

                    if self.erp_service:
                        self.erp_service.add_parts_stock_in_memory(p_code, p_qty, item_code=fg_row.get("item_code") if fg_row else p_code)

                updates_summary["parts_stock"] = parts_credited
            except Exception as e:
                print(f"[MO Execution] Error updating parts_fg_wip_stock: {e}")

            # 3. Insert into erp_mo_reports (ERP Cutting Orders Report)
            try:
                r_check = self.session.get(f"{SUPABASE_URL}/rest/v1/erp_mo_reports?mo_doc_no=eq.{mo_num}&limit=1", headers=headers, timeout=6)
                if r_check.status_code == 200 and not r_check.json():
                    for idx, itm in enumerate(parts_list):
                        p_code = (itm.get("part_no") or part_no).strip()
                        p_qty = float(itm.get("no_of_parts") or itm.get("target_qty") or target_qty)
                        sub_order_no = f"CUT-{mo_num}-{idx+1}" if len(parts_list) > 1 else f"CUT-{mo_num}"
                        erp_mo_id = mo.get("erp_mo_number") or mo_num
                        erp_entry = {
                            "mo_doc_no": erp_mo_id,
                            "doc_date": now_date,
                            "order_status": "COMPLETED",
                            "cutting_order_no": sub_order_no,
                            "cutting_order_date": now_date,
                            "rm_code": rm_erp,
                            "rm_desc": f"RM Sheet ({mo.get('thickness','')}*L{mo.get('length','')}*W{mo.get('width','')})",
                            "number_of_sheets": sheets,
                            "reference_no": mo_num,
                            "parent_code": p_code,
                            "parent_qty_per_sheet": round(p_qty / max(1.0, sheets), 2),
                            "total_parent_qty": p_qty,
                            "cutting_plan_no": mo.get("layout_name") or mo_num,
                            "uom": "NOS"
                        }
                        res_erp = self.session.post(f"{SUPABASE_URL}/rest/v1/erp_mo_reports", headers=headers, json=erp_entry, timeout=6)
                        if res_erp.status_code in (200, 201):
                            print(f"[MO Execution] erp_mo_reports record added for {mo_num} ({p_code})")
                    updates_summary["erp_report"] = f"Created {len(parts_list)} cutting report entries"
            except Exception as e:
                print(f"[MO Execution] Error inserting erp_mo_reports: {e}")

            # 4. Update mrp_rm_sheet_bom (Child Part Inhouse ERP Qty & Balance Planning)
            try:
                clean_part = part_no.split(" - ")[0].strip()
                m_child = re.search(r'^(.*?)\s*[-_]\s*(item\s*\d+[a-zA-Z]?.*)$', part_no, re.IGNORECASE)
                child_tag = m_child.group(2).strip() if m_child else ""
                item_num_m = re.search(r'item\s*(\d+)', child_tag, re.IGNORECASE) or re.search(r'(\d+)', child_tag)
                target_num = int(item_num_m.group(1)) if item_num_m else None

                r_bom = self.session.get(
                    f"{SUPABASE_URL}/rest/v1/mrp_rm_sheet_bom?parent_part_no=ilike.{clean_part}%&order=id.asc&limit=20",
                    headers=headers, timeout=6
                )
                if r_bom.status_code == 200 and r_bom.json():
                    rows = r_bom.json()
                    target_row = rows[0]
                    if target_num is not None:
                        for r in rows:
                            num_m = re.search(r'item\s*(\d+)', r.get("child_part_no", "") or "", re.IGNORECASE) or re.search(r'item(\d+)', r.get("erp_part_no", "") or "", re.IGNORECASE)
                            if num_m and int(num_m.group(1)) == target_num:
                                target_row = r
                                break

                    cur_inhouse = float(target_row.get("inhouse_erp_qty") or 0)
                    cur_bal = float(target_row.get("balance_qty") or 0)
                    new_inhouse = cur_inhouse + target_qty
                    new_bal = max(0.0, cur_bal - target_qty)
                    self.session.patch(
                        f"{SUPABASE_URL}/rest/v1/mrp_rm_sheet_bom?id=eq.{target_row['id']}",
                        headers=headers,
                        json={"inhouse_erp_qty": new_inhouse, "balance_qty": new_bal},
                        timeout=6
                    )
                    updates_summary["mrp_sheet_bom"] = {
                        "parent_part": target_row.get("parent_part_no"),
                        "child_part": target_row.get("child_part_no"),
                        "inhouse_erp_qty": new_inhouse,
                        "balance_qty": new_bal
                    }
                    print(f"[MO Execution] mrp_rm_sheet_bom updated for {clean_part} ({target_row.get('child_part_no')}): Inhouse {cur_inhouse}->{new_inhouse}, Bal {cur_bal}->{new_bal}")
            except Exception as e:
                print(f"[MO Execution] Error updating mrp_rm_sheet_bom: {e}")

            mo["stock_deducted"] = True
            if isinstance(mo.get("constraints_status"), dict):
                mo["constraints_status"]["stock_deducted"] = True
            return updates_summary

    def complete_mo(self, mo_number, role="erp", remarks="Executed & Released to ERP", erp_mo_number=None):
        """Explicitly mark an MO as completed/done and execute database updates"""
        if role != "erp":
            return None, "Unauthorized: Only the ERP Team can complete and release Material Orders."
        mo = self.get_mo(mo_number)
        if not mo:
            return None, "Material Order not found."
        if str(mo.get("current_stage", "")).upper() == "COMPLETED" or str(mo.get("status", "")).upper() == "RELEASED_TO_ERP":
            return mo, {"already_completed": True, "message": "Material Order is already completed and released to ERP."}

        if erp_mo_number:
            clean_erp_no = str(erp_mo_number).strip()
            mo["erp_mo_number"] = clean_erp_no
            if isinstance(mo.get("constraints_status"), dict):
                mo["constraints_status"]["erp_mo_number"] = clean_erp_no

        now_iso = datetime.utcnow().isoformat() + "Z"
        audit_trail = mo.get("audit_trail", [])

        # Execute DB table updates
        summary = self.execute_mo_completion(mo)

        rm_info = summary.get("rm_stock")
        eb_info = summary.get("endbit_stock")
        parts_info = summary.get("parts_stock")
        upd_notes = []
        if rm_info:
            upd_notes.append(f"Deducted {rm_info['deducted_sheets']} sheets from RM Stock ({rm_info['item_code']})")
        if eb_info:
            upd_notes.append(f"Deducted {eb_info['deducted']} offcut(s) from End Bits Store ({eb_info['endbit_id']})")
        if parts_info:
            if isinstance(parts_info, list):
                for pi in parts_info:
                    upd_notes.append(f"Added {pi['added_qty']} units to FG/WIP Stock ({pi['item_code']})")
            elif isinstance(parts_info, dict):
                upd_notes.append(f"Added {parts_info['added_qty']} units to FG/WIP Stock ({parts_info['item_code']})")
        if summary.get("erp_report"):
            upd_notes.append(f"Posted cutting order to ERP MO Reports #{mo_number}")

        note_str = "; ".join(upd_notes) if upd_notes else "Live DB tables verified."
        erp_tag = f" [ERP System MO #: {mo.get('erp_mo_number')}]" if mo.get("erp_mo_number") else ""
        exec_remark = f"{remarks}{erp_tag}. [Live Tables Updated: {note_str}]"

        audit_trail.append({
            "action": "RELEASED_TO_ERP",
            "actor_role": role,
            "actor_name": ROLES.get(role, {}).get("name", "ERP Team"),
            "timestamp": now_iso,
            "stage": "COMPLETED",
            "remarks": exec_remark
        })

        mo["current_stage"] = "COMPLETED"
        mo["status"] = "RELEASED_TO_ERP"
        mo["updated_at"] = now_iso
        mo["audit_trail"] = audit_trail

        self._update_mo(mo)

        # Dispatch real-time release notification to Shearing
        erp_tag = f" (ERP MO: {mo.get('erp_mo_number')})" if mo.get("erp_mo_number") else ""
        self.notification_engine.create_notification(
            target_role="shearing",
            notif_type="MO_APPROVED",
            mo_number=mo_number,
            title=f"🎉 MO {mo_number} Released to Live ERP",
            message=f"Material Order {mo_number} ({mo.get('part_no','')}) has been approved and released to live ERP{erp_tag}! Production cutting can proceed.",
            sender_role=role,
            sender_name=ROLES.get(role, {}).get("name", "ERP Team"),
            priority="success",
            extra_data={"part_no": mo.get("part_no"), "erp_mo_number": mo.get("erp_mo_number"), "stage": "COMPLETED"},
            company_id=mo.get("company_id") or mo.get("branch_code")
        )

        return mo, summary

    def save_endbits_from_mo(self, mo_record, endbits_input=None, persist=True):
        """
        Extracts, calculates, and records end bits (offcuts) produced from an MO.
        When persist=True (on ERP release), saves each end bit into the End Bits Store.
        """
        mo_id = mo_record.get("mo_number") or ""
        sheets = max(1.0, float(mo_record.get("sheets_required") or 1.0))
        part_no = mo_record.get("part_no", "")
        base_part = mo_record.get("base_part", "")
        rm_erp = mo_record.get("rm_erp", "")
        grade = mo_record.get("grade", "")
        layout_name = mo_record.get("layout_name") or ""
        now_iso = datetime.utcnow().isoformat() + "Z"

        raw_endbits = []
        if endbits_input and isinstance(endbits_input, list):
            raw_endbits = endbits_input
        elif endbits_input and isinstance(endbits_input, str):
            try:
                raw_endbits = json.loads(endbits_input)
            except Exception:
                raw_endbits = []

        # If not provided, try to find from layout records lookup
        if not raw_endbits and getattr(self, "_layout_endbits_lookup", None):
            p_key = (part_no or "").strip().lower()
            rm_key = (rm_erp or "").strip().lower()
            layout_data = self._layout_endbits_lookup.get((p_key, rm_key)) or self._layout_endbits_lookup.get(p_key)
            if layout_data:
                raw_endbits = layout_data.get("endbits") or []

        processed_endbits = []
        if not isinstance(raw_endbits, list):
            raw_endbits = []

        for idx, eb in enumerate(raw_endbits):
            if not isinstance(eb, dict):
                continue
            dim_str = str(eb.get("dim") or "").strip()
            qty_raw = str(eb.get("qty") or "").strip()
            if not dim_str and not qty_raw:
                continue

            # Extract per-sheet quantity
            qty_nums = re.findall(r'[\d\.]+', qty_raw)
            per_sheet_qty = float(qty_nums[0]) if qty_nums else 1.0
            total_qty = round(per_sheet_qty * sheets, 2)
            if total_qty == int(total_qty):
                total_qty = int(total_qty)

            # Parse dimensions: e.g. "730.0*60.9*5.8" or "730*60.9"
            nums = [float(x) for x in re.findall(r'[\d\.]+', dim_str) if float(x) > 0]
            if len(nums) >= 3:
                sorted_d = sorted(nums[:3])
                eb_thk = sorted_d[0]
                eb_wid = sorted_d[1]
                eb_len = sorted_d[2]
            elif len(nums) == 2:
                eb_thk = float(mo_record.get("thickness") or 0.0)
                eb_wid = min(nums[0], nums[1])
                eb_len = max(nums[0], nums[1])
            else:
                eb_len = float(mo_record.get("length") or 0.0)
                eb_wid = float(mo_record.get("width") or 0.0)
                eb_thk = float(mo_record.get("thickness") or 0.0)

            # Calculate estimated weight strictly as (thickness * length * width * 7.85) / 1000000
            single_wt = round((eb_thk * eb_len * eb_wid * 7.85) / 1000000.0, 3) if (eb_thk and eb_len and eb_wid) else 0.0
            eb_wt = single_wt
            total_wt = round(single_wt * total_qty, 3)

            eb_id = eb.get("endbit_id") or f"EB-{mo_id}-{idx+1}"
            eb_name = eb.get("name")
            if not eb_name or eb_name.lower().startswith("end bit") or eb_name.lower().startswith("offcut") or " - " not in eb_name:
                eb_name = format_endbit_name(grade, eb_thk, eb_len, eb_wid, dim_str)

            eb_record = {
                "id": eb_id,
                "endbit_id": eb_id,
                "mo_number": mo_id,
                "parent_part_no": part_no,
                "base_part": base_part,
                "rm_erp": rm_erp,
                "layout_name": layout_name,
                "grade": grade,
                "name": eb_name,
                "dim": dim_str or f"{eb_len}*{eb_wid}*{eb_thk}",
                "thickness": eb_thk,
                "length": eb_len,
                "width": eb_wid,
                "qty_per_sheet": per_sheet_qty,
                "initial_qty": total_qty,
                "available_qty": total_qty,
                "used_qty": 0,
                "weight_kg": eb_wt,
                "total_weight_kg": total_wt,
                "status": "AVAILABLE",
                "parts_created": [],
                "created_at": now_iso,
                "updated_at": now_iso
            }
            processed_endbits.append(eb_record)

        if processed_endbits and persist:
            if self.use_supabase:
                import db_clean as clean_db
                # Avoid duplicate endbits if already logged for this MO
                existing_mo_ebs = []
                try:
                    chk = self.session.get(
                        f"{SUPABASE_URL}/rest/v1/endbits?mo_no=eq.{mo_id}&select=id",
                        headers=self._get_supabase_headers(),
                        timeout=5
                    )
                    if chk.status_code == 200:
                        existing_mo_ebs = chk.json() or []
                except Exception:
                    existing_mo_ebs = []
                if not existing_mo_ebs:
                    for eb_r in processed_endbits:
                        try:
                            dim_desc = eb_r.get("dim") or eb_r.get("name") or "Offcut"
                            qty = float(eb_r.get("available_qty") or eb_r.get("initial_qty") or 1)
                            wt = float(eb_r.get("weight_kg") or 0)
                            eb_comp = mo_record.get("company_id") or mo_record.get("branch_code") or "PEPIPL"
                            clean_db.log_endbit_batch(mo_id, dim_desc, qty, wt, company_id=eb_comp)
                        except Exception as e:
                            print(f"[MO Workflow] Supabase endbit log error: {e}")
            else:
                all_ebs = self._load_endbits_local()
                existing_ids = {e.get("endbit_id") for e in processed_endbits}
                all_ebs = [e for e in all_ebs if e.get("endbit_id") not in existing_ids]
                all_ebs = processed_endbits + all_ebs
                self._save_endbits_local(all_ebs)

        return processed_endbits

    def add_manual_endbit(self, data, created_by_role="shearing"):
        """
        Manually adds an offcut / end-bit into the store for future use.
        """
        now_ts = int(time.time() * 1000)
        now_iso = datetime.utcnow().isoformat() + "Z"

        eb_id = (data.get("endbit_id") or "").strip()
        if not eb_id:
            eb_id = f"EB-MAN-{now_ts}"

        try:
            thickness = float(data.get("thickness") or 4.8)
        except (ValueError, TypeError):
            thickness = 4.8

        try:
            length = float(data.get("length") or 0.0)
        except (ValueError, TypeError):
            length = 0.0

        try:
            width = float(data.get("width") or 0.0)
        except (ValueError, TypeError):
            width = 0.0

        if length <= 0 or width <= 0:
            return None, "Length and Width must be greater than zero."

        try:
            qty = int(float(data.get("quantity") or data.get("available_qty") or 1))
        except (ValueError, TypeError):
            qty = 1

        if qty <= 0:
            qty = 1

        grade = str(data.get("grade") or "YS").strip() or "YS"
        notes = str(data.get("notes") or "").strip()
        parent_part = str(data.get("parent_part_no") or data.get("part_no") or "Shop Floor Offcut").strip()
        dim_str = f"{thickness}*{length}*{width}"

        name = (data.get("name") or "").strip()
        if not name or name.lower().startswith("end bit") or name.lower().startswith("manual") or " - " not in name:
            name = format_endbit_name(grade, thickness, length, width, dim_str)

        # Calculate weight strictly using (thickness * length * width * 7.85) / 1000000
        single_wt = round((thickness * length * width * 7.85) / 1000000.0, 3) if (thickness and length and width) else 0.0
        total_wt = round(single_wt * qty, 3)

        record = {
            "id": eb_id,
            "endbit_id": eb_id,
            "mo_number": data.get("mo_number") or f"MANUAL-{now_ts}",
            "parent_part_no": parent_part,
            "base_part": data.get("base_part") or parent_part.split(" - ")[0],
            "rm_erp": f"{thickness}*{int(length)}*{int(width)}",
            "layout_name": "Manual Offcut",
            "grade": grade,
            "name": name,
            "dim": dim_str,
            "thickness": thickness,
            "length": length,
            "width": width,
            "qty_per_sheet": 1,
            "initial_qty": qty,
            "available_qty": qty,
            "used_qty": 0,
            "weight_kg": single_wt,
            "total_weight_kg": total_wt,
            "status": "AVAILABLE",
            "notes": notes,
            "is_manual": True,
            "created_by": created_by_role,
            "parts_created": [],
            "created_at": now_iso,
            "updated_at": now_iso
        }

        all_ebs = self._load_endbits_local()
        # Ensure unique ID
        all_ebs = [e for e in all_ebs if e.get("endbit_id") != eb_id]
        all_ebs = [record] + all_ebs
        self._save_endbits_local(all_ebs)

        if self.use_supabase:
            try:
                import db_clean as clean_db
                mo_num = record.get("mo_number") or f"MANUAL-{now_ts}"
                # Ensure parent record exists in app_mo for foreign key integrity
                clean_db.create_app_mo({
                    "mo_no": mo_num,
                    "rm_code": "CRCA-2.0-1250-2500",
                    "no_of_rm_sheets": 0,
                    "parts_produced": [],
                    "parts_qty": 0,
                    "remarks": f"Manual Endbit parent record for {eb_id}",
                    "status": "APPROVED",
                    "current_stage": "COMPLETED"
                })
                clean_db.log_endbit_batch(mo_num, dim_str, qty, single_wt)
            except Exception as e:
                print(f"[Manual Endbit] Supabase write notice: {e}")

        print(f"[Manual Endbit] Added end-bit {eb_id} ({dim_str} mm, {qty} Nos) to Store by {created_by_role}")
        return record, None

    def list_endbits(self, status=None, grade=None, mo_number=None, search=None, company_id=None):
        """List recorded end bits with optional filters, prioritizing Supabase endbits table and company_id isolation"""
        all_ebs = []
        if self.use_supabase:
            try:
                res = requests.get(
                    f"{SUPABASE_URL}/rest/v1/endbits?select=*&order=id.desc",
                    headers=self._get_supabase_headers(),
                    timeout=5
                )
                if res.status_code == 200:
                    mo_comp_map = {}
                    mo_grade_map = {}
                    mo_status_map = {}
                    try:
                        for m in self.list_mos():
                            m_no = m.get("mo_number") or m.get("mo_no")
                            m_cid = (m.get("company_id") or m.get("branch_code") or "").strip().upper()
                            m_grade = (m.get("grade") or "").strip().upper()
                            m_status = str(m.get("status") or "").strip().upper()
                            if not m_grade:
                                rm_str = str(m.get("rm_erp") or m.get("rm_code") or "").strip().upper()
                                g_m = re.match(r'^([A-Z]+(?:\s*-\s*[A-Z]+)?)', rm_str)
                                if g_m:
                                    m_grade = g_m.group(1).strip()
                            if m_no:
                                m_no_key = str(m_no).strip()
                                mo_status_map[m_no_key] = m_status
                                if m_cid:
                                    mo_comp_map[m_no_key] = m_cid
                                if m_grade:
                                    mo_grade_map[m_no_key] = m_grade
                    except Exception:
                        pass

                    for r in res.json():
                        m_no = str(r.get("mo_no") or "-").strip()
                        if m_no and m_no != "-" and not m_no.upper().startswith("MANUAL-") and m_no in mo_status_map:
                            if mo_status_map[m_no] not in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED", "APPROVED"):
                                continue
                        qty = float(r.get("quantity") or 0)
                        eb_desc = r.get("endbit") or ""
                        nums = [float(x) for x in re.findall(r'[\d\.]+', eb_desc) if float(x) > 0]
                        if len(nums) >= 3:
                            s_nums = sorted(nums[:3])
                            thk, wid, length = s_nums[0], s_nums[1], s_nums[2]
                        elif len(nums) == 2:
                            s_nums = sorted(nums)
                            thk, wid, length = 0, s_nums[0], s_nums[1]
                        else:
                            thk, wid, length = (nums[0] if nums else 0), 0, 0
                        m_no = str(r.get("mo_no") or "-").strip()
                        raw_eb_cid = str(r.get("company_id") or "").strip().upper()
                        if raw_eb_cid == "PEPI2":
                            raw_eb_cid = "PEI2"
                        resolved_cid = raw_eb_cid or mo_comp_map.get(m_no) or "PEPIPL"
                        if resolved_cid == "PEPI2":
                            resolved_cid = "PEI2"

                        eb_grade = (r.get("grade") or "").strip().upper()
                        if not eb_grade and "-" in eb_desc:
                            prefix = eb_desc.split("-", 1)[0].strip().upper()
                            if prefix and re.match(r'^[A-Z]+$', prefix):
                                eb_grade = prefix
                        if not eb_grade:
                            eb_grade = mo_grade_map.get(m_no) or "HR"

                        unit_wt = float(r.get("weight") or 0)
                        if unit_wt <= 0 and thk > 0 and length > 0 and wid > 0:
                            unit_wt = round((thk * length * wid * 7.85) / 1000000.0, 3)

                        all_ebs.append({
                            "id": r.get("id"),
                            "endbit_id": f"EB-{r.get('id')}",
                            "company_id": resolved_cid,
                            "branch_code": r.get("branch_code") or resolved_cid,
                            "mo_number": m_no or "-",
                            "source_mo_number": m_no or "-",
                            "name": eb_desc or f"Endbit #{r.get('id')}",
                            "dim": eb_desc or "-",
                            "thickness": thk,
                            "length": length,
                            "width": wid,
                            "grade": eb_grade,
                            "available_qty": qty,
                            "initial_qty": qty,
                            "weight_kg": unit_wt,
                            "total_weight_kg": round(unit_wt * qty, 3),
                            "status": "AVAILABLE" if qty > 0 else "CONSUMED",
                            "created_at": r.get("created_at")
                        })
            except Exception as e:
                print(f"[Endbits] Supabase read error: {e}")

        # Fallback to local store if Supabase returned 0 and not configured or empty
        if not all_ebs:
            local_ebs = self._load_endbits_local()
            try:
                local_mo_status = {
                    str(m.get("mo_number") or m.get("mo_no") or "").strip(): str(m.get("status") or "").strip().upper()
                    for m in self.list_mos()
                    if (m.get("mo_number") or m.get("mo_no"))
                }
            except Exception:
                local_mo_status = {}
            all_ebs = [
                e for e in local_ebs
                if (str(e.get("mo_number") or "").strip() not in local_mo_status)
                or str(e.get("mo_number") or "").strip().upper().startswith("MANUAL-")
                or local_mo_status.get(str(e.get("mo_number") or "").strip()) in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED", "APPROVED")
            ]

        filtered = all_ebs
        if company_id:
            c_id = str(company_id).strip().upper()
            if c_id == "PEPI2":
                c_id = "PEI2"
            if c_id != "ALL":
                filtered = [e for e in filtered if (e.get("company_id") or "PEPIPL").strip().upper() == c_id]
        if status and status.upper() != "ALL":
            filtered = [e for e in filtered if (e.get("status") or "").upper() == status.upper()]
        if grade:
            filtered = [e for e in filtered if (e.get("grade") or "").lower() == grade.lower()]
        if mo_number:
            filtered = [e for e in filtered if (e.get("mo_number") or "") == mo_number]
        if search and search.strip():
            q = search.strip().lower()
            filtered = [
                e for e in filtered
                if q in (e.get("endbit_id") or "").lower() or
                   q in (e.get("mo_number") or "").lower() or
                   q in (e.get("parent_part_no") or "").lower() or
                   q in (e.get("base_part") or "").lower() or
                   q in (e.get("grade") or "").lower() or
                   q in (e.get("dim") or "").lower() or
                   q in (e.get("status") or "").lower()
            ]
        return filtered

    def get_endbit(self, endbit_id):
        """Get a single end bit record by endbit_id"""
        all_ebs = self.list_endbits()
        for eb in all_ebs:
            if str(eb.get("endbit_id")) == str(endbit_id) or str(eb.get("id")) == str(endbit_id):
                return eb
        return None

    def produce_part_from_endbit(self, endbit_id, part_data, role="shearing"):
        """
        Produces parts from an available end bit, updates end bit inventory,
        increments finished goods / WIP stock, and records the cutting order.
        """
        if role != "shearing":
            return None, None, "Unauthorized: Only the Shearing Production team can produce parts or create Material Orders from end bits."
        all_ebs = self._load_endbits_local()
        target_eb = None
        for eb in all_ebs:
            if eb.get("endbit_id") == endbit_id or eb.get("id") == endbit_id:
                target_eb = eb
                break

        if not target_eb:
            return None, None, f"End bit '{endbit_id}' not found."

        avail = float(target_eb.get("available_qty") or 0)
        if avail <= 0:
            return None, None, f"End bit '{endbit_id}' has already been fully consumed (0 available)."

        endbits_used = float(part_data.get("endbits_used") or 1)
        if endbits_used <= 0:
            return None, None, "End bits used must be at least 1."
        if endbits_used > avail:
            return None, None, f"Cannot consume {endbits_used} end bits. Only {avail} available."

        target_part_no = (part_data.get("part_no") or "").strip()
        if not target_part_no:
            return None, None, "Part Number is required to produce parts."

        blanks_per_eb = float(part_data.get("blanks_per_endbit") or 1)
        parts_produced = float(
            part_data.get("total_parts_produced") or
            part_data.get("parts_produced") or
            (endbits_used * blanks_per_eb)
        )
        if parts_produced <= 0:
            return None, None, "Parts produced quantity must be greater than 0."

        notes = (part_data.get("notes") or "").strip()
        now_iso = datetime.utcnow().isoformat() + "Z"
        now_date = datetime.utcnow().strftime("%Y-%m-%d")
        new_mo_num = f"MO-EB-{int(time.time())}"
        new_co_num = f"CUT-EB-{int(time.time())}"

        # 1. Update End Bit state
        new_avail = max(0.0, avail - endbits_used)
        new_used = float(target_eb.get("used_qty") or 0) + endbits_used
        new_status = "CONSUMED" if new_avail <= 0 else "PARTIALLY_USED"

        tx_entry = {
            "id": f"PFE-{int(time.time()*1000)}",
            "part_no": target_part_no,
            "parts_produced": int(parts_produced) if parts_produced == int(parts_produced) else parts_produced,
            "endbits_used": int(endbits_used) if endbits_used == int(endbits_used) else endbits_used,
            "timestamp": now_iso,
            "created_by": role,
            "notes": notes or f"Manufactured {parts_produced} units of {target_part_no} from {endbits_used} offcut end bits ({target_eb.get('dim')})",
            "source_endbit_id": endbit_id,
            "source_mo_number": target_eb.get("mo_number"),
            "mo_number": new_mo_num,
            "cutting_order_no": new_co_num
        }

        if "parts_created" not in target_eb or not isinstance(target_eb["parts_created"], list):
            target_eb["parts_created"] = []
        target_eb["parts_created"].insert(0, tx_entry)
        target_eb["available_qty"] = int(new_avail) if new_avail == int(new_avail) else new_avail
        target_eb["used_qty"] = int(new_used) if new_used == int(new_used) else new_used
        target_eb["status"] = new_status
        target_eb["updated_at"] = now_iso

        self._save_endbits_local(all_ebs)

        # 2. Update Supabase endbit_records if available
        if self.use_supabase:
            try:
                self.session.patch(
                    f"{SUPABASE_URL}/rest/v1/endbit_records?endbit_id=eq.{endbit_id}",
                    headers=self._get_supabase_headers(),
                    json={
                        "available_qty": target_eb["available_qty"],
                        "used_qty": target_eb["used_qty"],
                        "status": target_eb["status"],
                        "parts_created": target_eb["parts_created"],
                        "updated_at": now_iso
                    },
                    timeout=5
                )
            except Exception:
                pass

        # 3. Increment FG / WIP Inventory (parts_fg_wip_stock)
        if self.use_supabase:
            try:
                headers = self._get_supabase_headers()
                r_fg = self.session.get(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?item_code=eq.{target_part_no}", headers=headers, timeout=5)
                if r_fg.status_code == 200 and r_fg.json():
                    fg_row = r_fg.json()[0]
                    cur_fg = float(fg_row.get("onhand_stock") or 0)
                    new_fg = cur_fg + parts_produced
                    self.session.patch(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock?id=eq.{fg_row['id']}", headers=headers, json={"onhand_stock": new_fg}, timeout=5)
                else:
                    new_fg_row = {
                        "item_code": target_part_no,
                        "item_desc": f"{target_part_no} (Cut from Endbit {endbit_id})",
                        "uom": "NOS",
                        "store_desc": "FG AND WIP STORES",
                        "onhand_stock": parts_produced,
                        "category_desc": "FINISHED GOODS"
                    }
                    self.session.post(f"{SUPABASE_URL}/rest/v1/parts_fg_wip_stock", headers=headers, json=new_fg_row, timeout=5)
            except Exception as e:
                print(f"[Endbit Part Production] Error updating FG stock: {e}")

        # 4. Insert into erp_mo_reports for auditability
        if self.use_supabase:
            try:
                erp_entry = {
                    "mo_doc_no": new_mo_num,
                    "doc_date": now_date,
                    "order_status": "COMPLETED",
                    "cutting_order_no": f"CUT-EB-{int(time.time())}",
                    "cutting_order_date": now_date,
                    "rm_code": f"ENDBIT-{endbit_id}",
                    "rm_desc": f"End Bit Offcut from MO {target_eb.get('mo_number')} ({target_eb.get('dim')})",
                    "number_of_sheets": endbits_used,
                    "parent_code": target_part_no,
                    "parent_qty_per_sheet": round(parts_produced / max(1.0, endbits_used), 2),
                    "total_parent_qty": parts_produced,
                    "cutting_plan_no": f"OFFCUT-{endbit_id}",
                    "uom": "NOS"
                }
                self.session.post(f"{SUPABASE_URL}/rest/v1/erp_mo_reports", headers=self._get_supabase_headers(), json=erp_entry, timeout=5)
            except Exception as e:
                print(f"[Endbit Part Production] Error writing erp_mo_reports: {e}")

        # 5. Also record as an MO in material_orders / data_mo_store so it shows up in MO list
        endbit_mo = {
            "mo_number": new_mo_num,
            "part_no": target_part_no,
            "base_part": target_part_no.split(" - ")[0].strip(),
            "rm_erp": f"ENDBIT {target_eb.get('dim')}",
            "grade": target_eb.get("grade", ""),
            "is_standard_layout": True,
            "layout_name": f"From Endbit {endbit_id}",
            "thickness": target_eb.get("thickness"),
            "length": target_eb.get("length"),
            "width": target_eb.get("width"),
            "target_qty": int(parts_produced),
            "sheets_required": endbits_used,
            "workflow_path": "FROM_ENDBIT",
            "current_stage": "COMPLETED",
            "status": "RELEASED_TO_ERP",
            "audit_trail": [
                {
                    "action": "CREATED_FROM_ENDBIT",
                    "actor_role": role,
                    "actor_name": ROLES.get(role, {}).get("name", "Shearing"),
                    "timestamp": now_iso,
                    "stage": "COMPLETED",
                    "remarks": f"Manufactured {parts_produced} units of {target_part_no} from {endbits_used} end bits ({endbit_id} of MO {target_eb.get('mo_number')}). Stock updated."
                }
            ],
            "created_by": role,
            "created_at": now_iso,
            "updated_at": now_iso
        }
        self._save_local(endbit_mo)

        return target_eb, tx_entry, None

    def create_mo_from_endbit(self, form_data, created_by_role="shearing"):
        """
        Creates a dedicated Material Order from sheet end bits / offcuts
        without predefined nesting layouts. Dimensions, parts, and counts
        are manually filled by the user.
        """
        if created_by_role != "shearing":
            return None, "Unauthorized: Only the Shearing Production team can create End Bit Material Orders."

        now_iso = datetime.utcnow().isoformat() + "Z"
        now_date = datetime.utcnow().strftime("%Y-%m-%d")
        ts = int(time.time())
        mo_number = (form_data.get("mo_number") or f"MO-EB-{ts}").strip()
        cutting_order_no = f"CUT-EB-{ts}"
        eb_company = (form_data.get("company_id") or form_data.get("branch_code") or "PEPIPL").strip().upper()
        if eb_company == "PEPI2":
            eb_company = "PEI2"
        eb_branch = (form_data.get("branch_code") or eb_company).strip().upper()

        # Parse dynamic parts payload early if available
        parts_data = form_data.get("parts")
        parsed_parts = []
        if isinstance(parts_data, str) and parts_data.strip():
            try:
                parsed_parts = json.loads(parts_data)
            except Exception:
                parsed_parts = []
        elif isinstance(parts_data, list):
            parsed_parts = parts_data

        part_no = (form_data.get("part_no") or "").strip()
        if not part_no and parsed_parts:
            valid_p = [p.get("part_no", "").strip() for p in parsed_parts if p.get("part_no", "").strip()]
            if valid_p:
                part_no = ", ".join(valid_p) if len(valid_p) > 1 else valid_p[0]

        if not part_no:
            return None, "Part Number is mandatory."

        base_part = (form_data.get("base_part") or part_no.split(" - ")[0]).strip()
        grade = (form_data.get("grade") or "YS").strip()

        # Numeric dimensions
        try:
            thickness = float(form_data.get("thickness") or 0)
        except (ValueError, TypeError):
            thickness = 0.0

        try:
            cut_length = float(form_data.get("cut_length") or form_data.get("blank_length") or 0)
            cut_width = float(form_data.get("cut_width") or form_data.get("blank_width") or 0)
        except (ValueError, TypeError):
            cut_length, cut_width = 0.0, 0.0

        try:
            offcut_length = float(form_data.get("offcut_length") or form_data.get("length") or 0)
            offcut_width = float(form_data.get("offcut_width") or form_data.get("width") or 0)
        except (ValueError, TypeError):
            offcut_length, offcut_width = 0.0, 0.0

        # Quantities
        try:
            endbits_used = max(1.0, float(form_data.get("endbits_used") or form_data.get("sheets_required") or 1))
        except (ValueError, TypeError):
            endbits_used = 1.0

        try:
            blanks_per_eb = max(1.0, float(form_data.get("blanks_per_endbit") or 1))
        except (ValueError, TypeError):
            blanks_per_eb = 1.0

        try:
            target_qty = int(form_data.get("target_qty") or form_data.get("total_parts_produced") or round(endbits_used * blanks_per_eb))
        except (ValueError, TypeError):
            target_qty = int(round(endbits_used * blanks_per_eb))

        # Yield %
        yield_pct = form_data.get("yield_pct")
        if yield_pct is not None and str(yield_pct).strip() != "" and "exceed" not in str(yield_pct).lower():
            try:
                yield_val = float(str(yield_pct).replace("%", "").strip())
            except ValueError:
                yield_val = None
        else:
            # Auto-calculate area yield if dimensions provided
            if cut_length > 0 and cut_width > 0 and offcut_length > 0 and offcut_width > 0:
                blank_area = cut_length * cut_width * target_qty
                eb_area = offcut_length * offcut_width * endbits_used
                if blank_area > eb_area:
                    yield_val = None
                else:
                    yield_val = round(min(100.0, (blank_area / eb_area) * 100.0), 2)
            else:
                yield_val = None

        parts_list = []
        if parsed_parts:
            for p in parsed_parts:
                p_no = (p.get("part_no") or "").strip()
                if not p_no:
                    continue
                p_qty = int(p.get("no_of_parts") or p.get("target_qty") or 1)
                parts_list.append({
                    "part_no": p_no,
                    "base_part": (p.get("base_part") or p_no.split(" - ")[0]).strip(),
                    "part_size": p.get("part_size") or f"{p.get('thickness', thickness)}*{p.get('cut_length', 0)}*{p.get('cut_width', 0)}",
                    "cut_length": float(p.get("cut_length") or 0),
                    "cut_width": float(p.get("cut_width") or 0),
                    "thickness": float(p.get("thickness") or thickness),
                    "no_of_parts": p_qty,
                    "yield_pct": p.get("yield_pct")
                })
            if parts_list:
                part_no = ", ".join(p["part_no"] for p in parts_list) if len(parts_list) > 1 else parts_list[0]["part_no"]
                base_part = parts_list[0]["base_part"]
                target_qty = sum(p["no_of_parts"] for p in parts_list)

        # Strict Physical Boundary & Pro-Rata Capacity Verification: Ensure part blanks fit and do not exceed capacity
        eb_max = max(offcut_length, offcut_width)
        eb_min = min(offcut_length, offcut_width)
        if eb_max > 0 and eb_min > 0:
            check_parts = parts_list if parts_list else [{
                "part_no": part_no,
                "cut_length": cut_length,
                "cut_width": cut_width,
                "no_of_parts": target_qty
            }]
            for cp in check_parts:
                p_l = max(float(cp.get("cut_length", 0)), float(cp.get("cut_width", 0)))
                p_w = min(float(cp.get("cut_length", 0)), float(cp.get("cut_width", 0)))
                if p_l > 0 and p_w > 0:
                    if p_l > eb_max or p_w > eb_min:
                        return None, (
                            f"Boundary Error: Part '{cp.get('part_no')}' blank size ({p_l:g} × {p_w:g} mm) "
                            f"exceeds the selected end-bit size ({eb_max:g} × {eb_min:g} mm). "
                            f"Cannot cut this part from this offcut."
                        )
                    guillotine_cap = calculate_max_guillotine_capacity(eb_max, eb_min, p_l, p_w)
                    opt1 = int(eb_max // p_l) * int(eb_min // p_w)
                    opt2 = int(eb_max // p_w) * int(eb_min // p_l)
                    parts_per_eb = max(guillotine_cap, opt1, opt2, 1)

                    # Also check if blanks_per_endbit was explicitly passed from OptiCutter or form
                    specified_blanks_per_eb = int(float(form_data.get("blanks_per_endbit") or 0))
                    if specified_blanks_per_eb > 0:
                        parts_per_eb = max(parts_per_eb, specified_blanks_per_eb)

                    max_allowed = parts_per_eb * int(endbits_used)
                    req_qty = int(cp.get("no_of_parts") or cp.get("target_qty") or 1)

                    part_total_area = p_l * p_w * req_qty
                    total_eb_area = eb_max * eb_min * endbits_used

                    # Strictly only block if requested qty exceeds both guillotine layout capacity and physical raw plate area
                    if req_qty > max_allowed and (part_total_area > total_eb_area or req_qty > int(total_eb_area // (p_l * p_w))):
                        needed = math.ceil(req_qty / parts_per_eb) if parts_per_eb > 0 else 999
                        return None, (
                            f"Capacity Error: Requested {req_qty} parts for '{cp.get('part_no')}' "
                            f"exceeds the raw material capacity of {int(endbits_used)} end-bit(s) "
                            f"({max_allowed} max units producible). "
                            f"Need at least {needed} end-bits to produce {req_qty} units."
                        )

            total_eb_area = offcut_length * offcut_width * endbits_used
            total_part_cut_area = sum(float(cp.get("cut_length", 0)) * float(cp.get("cut_width", 0)) * int(cp.get("no_of_parts", 1)) for cp in check_parts)
            if total_eb_area > 0 and total_part_cut_area > total_eb_area:
                return None, (
                    f"Capacity Error: Total blanks cut area ({total_part_cut_area:,.0f} mm²) exceeds "
                    f"total end-bit area ({total_eb_area:,.0f} mm²). Without sufficient raw material, cannot produce parts."
                )
            if total_eb_area > 0 and total_part_cut_area <= total_eb_area and (yield_val is None or yield_val == 0):
                yield_val = round(min(100.0, (total_part_cut_area / total_eb_area) * 100.0), 2)

        # Build offcut dimension string
        dim_str = f"{thickness}*{offcut_length}*{offcut_width}" if (offcut_length and offcut_width) else form_data.get("endbit_dim", "")
        cut_blank_str = f"{cut_length}*{cut_width}*{thickness}" if (cut_length and cut_width) else form_data.get("cut_blank", "")

        endbit_id = (form_data.get("endbit_id") or "").strip()
        endbit_name = (form_data.get("endbit_name") or "").strip()
        if not endbit_name or endbit_name.lower().startswith("end bit") or endbit_name.lower().startswith("shop floor") or " - " not in endbit_name:
            endbit_name = format_endbit_name(grade, thickness, offcut_length, offcut_width, dim_str)
        source_mo = (form_data.get("source_mo_number") or "").strip()
        work_center = (form_data.get("work_center") or "Shearing Guillotine").strip()
        notes = (form_data.get("notes") or "").strip()
        doc_url = (form_data.get("layout_doc_url") or "").strip()
        doc_filename = (form_data.get("layout_doc_filename") or "").strip()

        # Items to record for FG inventory and ERP cutting reports
        items_to_credit = parts_list if parts_list else [{
            "part_no": part_no,
            "target_qty": target_qty,
            "blanks_per_eb": blanks_per_eb,
            "part_size": cut_blank_str
        }]

        # 1. Audit Entry: Shearing initiates End Bit MO, routing directly to ERP
        audit_entry = {
            "action": "CREATED_FROM_ENDBIT",
            "actor_role": created_by_role,
            "actor_name": ROLES.get(created_by_role, {}).get("name", "Shearing"),
            "timestamp": now_iso,
            "stage": "ERP",
            "remarks": notes or f"Manual End Bit MO created by Shearing: {target_qty} units of {part_no} from {endbits_used} offcut(s) ({endbit_name or endbit_id or 'Shop Floor Offcut'}). Fast-tracked directly to ERP Approval."
        }

        # 2. Constraints status metadata
        constraints_status = {
            "is_endbit_mo": True,
            "endbit_id": endbit_id,
            "endbit_name": endbit_name,
            "source_mo_number": source_mo,
            "work_center": work_center,
            "cut_blank": cut_blank_str,
            "blanks_per_endbit": blanks_per_eb,
            "cutting_order_no": cutting_order_no,
            "all_satisfied": True,
            "yield_pct": yield_val,
            "parts": parts_list if parts_list else None,
            "stock_deducted": False
        }

        # 3. Create Material Order Record with DIRECT_ERP workflow (fast-track direct to ERP, skipping Krysalis and Purchase)
        # Note: Stock deduction and finished goods crediting occur strictly upon final ERP approval
        mo_record = {
            "mo_number": mo_number,
            "part_no": part_no,
            "base_part": base_part,
            "company_id": eb_company,
            "branch_code": eb_branch,
            "rm_erp": f"ENDBIT {dim_str}" if dim_str else "MANUAL ENDBIT OFFCUT",
            "grade": grade,
            "is_standard_layout": False,
            "layout_name": f"Manual End Bit Shearing ({endbit_name or 'Offcut'})",
            "yield_pct": yield_val,
            "thickness": thickness,
            "length": offcut_length,
            "width": offcut_width,
            "target_qty": target_qty,
            "sheets_required": endbits_used,
            "layout_doc_url": doc_url,
            "layout_doc_filename": doc_filename,
            "constraints_status": constraints_status,
            "workflow_path": "DIRECT_ERP",
            "current_stage": "ERP",
            "status": "PENDING_ERP",
            "parts": parts_list if parts_list else None,
            "part1": parts_list[0] if (parts_list and len(parts_list) > 0) else None,
            "part2": parts_list[1] if (parts_list and len(parts_list) > 1) else None,
            "part3": parts_list[2] if (parts_list and len(parts_list) > 2) else None,
            "part4": parts_list[3] if (parts_list and len(parts_list) > 3) else None,
            "audit_trail": [audit_entry],
            "created_by": created_by_role,
            "created_at": now_iso,
            "updated_at": now_iso,
            "stock_deducted": False
        }

        # Save to local store
        self._save_local(mo_record)

        # Save to Supabase app_mo (so it appears in MO Workflow & survives restarts) AND endbit_mo
        if self.use_supabase:
            import db_clean as clean_db
            app_parts = mo_record.get("parts") or [{
                "part_no": part_no,
                "base_part": base_part,
                "no_of_parts": target_qty,
                "thickness": thickness,
                "cut_length": cut_length,
                "cut_width": cut_width,
                "is_endbit_mo": True
            }]
            app_mo_data = {
                "mo_no": mo_number,
                "rm_code": mo_record.get("rm_erp"),
                "grade": grade,
                "thickness": thickness,
                "length": offcut_length,
                "width": offcut_width,
                "company_id": eb_company,
                "branch_code": eb_branch,
                "no_of_rm_sheets": endbits_used,
                "parts_produced": app_parts,
                "parts_qty": target_qty,
                "endbits": json.dumps([{"endbit_id": endbit_id, "name": endbit_name, "is_endbit_mo": True}]),
                "endbit_weight": mo_record.get("scrap_weight") or 0,
                "yield_pct": yield_val,
                "workflow_path": "DIRECT_ERP",
                "current_stage": "ERP",
                "status": "PENDING_ERP",
                "remarks": f"[{eb_company} - {eb_branch}] {notes}".strip(),
                "created_by": created_by_role,
                "audit_trail": mo_record.get("audit_trail", [])
            }
            app_res = clean_db.create_app_mo(app_mo_data, company_id=eb_company)
            if not app_res.get("success"):
                err_msg = app_res.get("error") or "Failed to save End Bit MO to app_mo"
                print(f"[Create MO From Endbit] Error inserting Supabase app_mo: {err_msg}")
                return None, f"Database insertion failed: {err_msg}"

            try:
                eb_payload = {
                    "eb_mo_no": mo_number,
                    "endbit_id": endbit_id,
                    "endbit_code": mo_record.get("rm_erp") or mo_record.get("endbit_code") or "",
                    "no_of_eb_sheets": endbits_used,
                    "parts_produced": app_parts,
                    "parts_qty": target_qty,
                    "scrap_weight": mo_record.get("scrap_weight") or 0,
                    "yield_pct": yield_val,
                    "current_stage": "ERP",
                    "status": "PENDING_ERP",
                    "remarks": notes,
                    "company_id": eb_company
                }
                eb_res = clean_db.create_endbit_mo(eb_payload, company_id=eb_company)
                if not eb_res.get("success"):
                    print(f"[Create MO From Endbit] Warning inserting Supabase endbit_mo: {eb_res.get('error')}")
            except Exception as e:
                print(f"[Create MO From Endbit] Error inserting Supabase endbit_mo: {e}")

        # Always keep local backup store synchronized
        self._save_local(mo_record)
        self._cached_mos = None  # Invalidate cache on new creation

        # Dispatch real-time notification to ERP
        self.notification_engine.create_notification(
            target_role="erp",
            notif_type="MO_CREATED",
            mo_number=mo_number,
            title=f"New End Bit MO {mo_number} Received",
            message=f"New End Bit Material Order {mo_number} ({mo_record.get('part_no','')}) created by Shearing from offcut stock. Fast-tracked for ERP master release.",
            sender_role=created_by_role,
            sender_name=ROLES.get(created_by_role, {}).get("name", "Shearing"),
            priority="normal",
            extra_data={"part_no": mo_record.get("part_no"), "stage": "ERP", "is_endbit": True},
            company_id=mo_record.get("company_id") or mo_record.get("branch_code")
        )

        return mo_record, None

    def get_endbit_stats(self, company_id=None):
        """Returns summary statistics for the End Bits Store filtered by company_id"""
        all_ebs = self.list_endbits(company_id=company_id)
        total_items = len(all_ebs)
        avail_items = sum(1 for e in all_ebs if (e.get("status") or "").upper() in ("AVAILABLE", "PARTIALLY_USED") and float(e.get("available_qty") or 0) > 0)
        partial_items = sum(1 for e in all_ebs if (e.get("status") or "").upper() == "PARTIALLY_USED")
        consumed_items = sum(1 for e in all_ebs if (e.get("status") or "").upper() == "CONSUMED")
        total_available_nos = sum(
            int(round(float(e.get("available_qty") or 0)))
            for e in all_ebs
            if (e.get("status") or "").upper() in ("AVAILABLE", "PARTIALLY_USED") and float(e.get("available_qty") or 0) > 0
        )
        total_parts_produced = sum(
            sum(p.get("parts_produced", 0) for p in e.get("parts_created", []))
            for e in all_ebs
        )
        total_weight_kg = sum(
            float(e.get("total_weight_kg") if e.get("total_weight_kg") is not None else (float(e.get("weight_kg") or 0) * float(e.get("available_qty") or 0)))
            for e in all_ebs
        )
        return {
            "total_endbits": total_items,
            "total_records": total_items,
            "available_endbits": avail_items,
            "total_available_nos": total_available_nos,
            "partially_used": partial_items,
            "consumed": consumed_items,
            "parts_produced": total_parts_produced,
            "total_parts_made": total_parts_produced,
            "total_weight_kg": round(total_weight_kg, 2)
        }

    def get_db_tables_overview(self, company_id=None):
        """Returns metadata and exact real-time row counts for all database tables (cached 120s per company, parallel fetch)"""
        cid = (company_id or "").strip().upper()
        if cid == "PEPI2":
            cid = "PEI2"
        cache_key = cid or "ALL"
        now = time.time()
        cache_map = getattr(self, "_db_tables_cache_by_co", None)
        if isinstance(cache_map, dict) and cache_key in cache_map:
            cached_ts, cached_val = cache_map[cache_key]
            if (now - cached_ts) < 120.0:
                return cached_val

        headers = {**self._get_supabase_headers(), "Range": "0-0", "Prefer": "count=exact"}

        def fetch_count(tbl_id):
            if not self.use_supabase:
                return tbl_id, 0
            try:
                base_u = f"{SUPABASE_URL}/rest/v1/{tbl_id}?limit=1"
                u = f"{base_u}&company_id=eq.{cid}" if (cid and cid != "ALL") else base_u
                res = requests.get(u, headers=headers, timeout=2.5)
                if res.status_code == 400 and u != base_u:
                    res = requests.get(base_u, headers=headers, timeout=2.5)
                cr = res.headers.get("content-range")
                if cr and "/" in cr:
                    part = cr.split("/")[1]
                    return tbl_id, int(part) if part.isdigit() else 0
            except Exception:
                pass
            return tbl_id, 0

        counts = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(DB_TABLES_CONFIG))) as executor:
            future_to_tbl = {executor.submit(fetch_count, tid): tid for tid in DB_TABLES_CONFIG.keys()}
            for f in concurrent.futures.as_completed(future_to_tbl):
                try:
                    t_id, c = f.result()
                    counts[t_id] = c
                except Exception:
                    pass

        tables = []
        for tbl_id, cfg in DB_TABLES_CONFIG.items():
            tables.append({
                "id": tbl_id,
                "title": cfg["title"],
                "icon": cfg["icon"],
                "category": cfg["category"],
                "badge_class": cfg["badge_class"],
                "description": cfg["description"],
                "count": counts.get(tbl_id, 0)
            })
        if not isinstance(getattr(self, "_db_tables_cache_by_co", None), dict):
            self._db_tables_cache_by_co = {}
        self._db_tables_cache_by_co[cache_key] = (now, tables)
        return tables

    def get_db_table_data(self, table_name, page=1, limit=25, search_query=None, company_id=None):
        """Fetch paginated rows from Supabase table or local store with search and company filter"""
        if table_name not in DB_TABLES_CONFIG:
            return None, f"Unknown database table: {table_name}"

        cfg = DB_TABLES_CONFIG[table_name]
        limit = min(100, max(5, int(limit)))
        page = max(1, int(page))
        start_idx = (page - 1) * limit
        end_idx = start_idx + limit - 1

        headers = {
            **self._get_supabase_headers(),
            "Range": f"{start_idx}-{end_idx}",
            "Prefer": "count=exact"
        }

        base_url = f"{SUPABASE_URL}/rest/v1/{table_name}?select=*"
        if search_query and search_query.strip():
            sq = search_query.strip()
            search_fields = cfg.get("search_fields", [])
            if search_fields:
                or_clause = ",".join([f"{f}.ilike.*{sq}*" for f in search_fields])
                base_url += f"&or=({or_clause})"

        sort_col = cfg.get("default_sort", "id.desc")
        base_url += f"&order={sort_col}"

        cid = (company_id or "").strip().upper()
        if cid == "PEPI2":
            cid = "PEI2"
        url = f"{base_url}&company_id=eq.{cid}" if (cid and cid != "ALL") else base_url

        try:
            res = self.session.get(url, headers=headers, timeout=8)
            if res.status_code == 400 and url != base_url:
                res = self.session.get(base_url, headers=headers, timeout=8)
            rows = res.json() if res.status_code in (200, 206) else []
            cr = res.headers.get("content-range")
            total_count = int(cr.split("/")[1]) if (cr and "/" in cr and cr.split("/")[1].isdigit()) else len(rows)
            total_pages = math.ceil(total_count / limit) if total_count > 0 else 1

            if rows:
                columns = list(rows[0].keys())
            else:
                columns = cfg.get("display_columns", self._get_table_all_columns(table_name))

            return {
                "table_name": table_name,
                "title": cfg["title"],
                "category": cfg["category"],
                "description": cfg["description"],
                "page": page,
                "limit": limit,
                "total_rows": total_count,
                "total_pages": total_pages,
                "columns": columns,
                "rows": rows
            }, None
        except Exception as e:
            return None, str(e)

    def _get_table_all_columns(self, table_name):
        known = {
            "rm": ['rm_code', 'available_sheets', 'weight_per_sheet', 'total_stock_weight', 'created_at', 'updated_at'],
            "parts": ['part_no', 'part_desc', 'grade', 'thickness', 'length', 'width', 'weight', 'offtake', 'strip_per_blank_qty', 'standard_rm', 'created_at', 'updated_at'],
            "mrp": ['id', 'month_year', 'part_no', 'monthly_schedule', 'current_stock', 'qty_to_produce', 'status', 'created_at', 'updated_at'],
            "mos": ['id', 'date', 'mo_number', 'part_no', 'already_produced_stock', 'rem_stock_toproduce', 'created_at'],
            "app_mo": ['id', 'date', 'mo_no', 'rm_code', 'no_of_rm_sheets', 'parts_produced', 'parts_qty', 'endbits', 'endbit_weight', 'yield_pct', 'workflow_path', 'current_stage', 'status', 'remarks', 'audit_trail', 'created_at', 'updated_at'],
            "endbits": ['id', 'date', 'mo_no', 'endbit', 'quantity', 'weight', 'created_at', 'updated_at'],
            "endbit_mo": ['id', 'date', 'eb_mo_no', 'endbit_id', 'endbit_code', 'no_of_eb_sheets', 'parts_produced', 'parts_qty', 'scrap_weight', 'yield_pct', 'current_stage', 'status', 'remarks', 'created_at']
        }
        return known.get(table_name, [])


    def reject_mo(self, mo_number, role, reason):
        """Reject an MO with required reason"""
        if not reason or not reason.strip():
            return None, "A clear rejection reason is required."

        mo = self.get_mo(mo_number)
        if not mo:
            return None, "Material Order not found."

        current_stage = mo.get("current_stage")
        role_info = ROLES.get(role, {})
        allowed_stages = role_info.get("can_approve_stages", [])

        if current_stage not in allowed_stages:
            return None, f"Role '{role}' is not authorized to reject stage '{current_stage}'."

        if role == "purchase":
            is_eb = bool(mo.get("is_endbit") or mo.get("is_end_bit") or mo.get("is_endbit_mo"))
            wf_path = mo.get("workflow_path") or ""
            if is_eb or "PURCHASE" not in wf_path or current_stage != "PURCHASE":
                return None, "Purchase clearance is strictly for orders requiring raw material clearance or layout verification, not for endbits or direct-ERP orders."

        now_iso = datetime.utcnow().isoformat() + "Z"
        audit_trail = mo.get("audit_trail", [])

        audit_trail.append({
            "action": "REJECTED",
            "actor_role": role,
            "actor_name": role_info.get("name", role),
            "timestamp": now_iso,
            "stage": current_stage,
            "remarks": reason
        })

        mo["status"] = "REJECTED"
        mo["updated_at"] = now_iso
        mo["audit_trail"] = audit_trail

        self._update_mo(mo)

        # Ensure no endbits remain in store for a cancelled MO
        try:
            local_ebs = self._load_endbits_local()
            cleaned_ebs = [e for e in local_ebs if str(e.get("mo_number") or "").strip() != str(mo_number).strip()]
            if len(cleaned_ebs) != len(local_ebs):
                self._save_endbits_local(cleaned_ebs)
            if self.use_supabase:
                self.session.delete(
                    f"{SUPABASE_URL}/rest/v1/endbits?mo_no=eq.{mo_number}",
                    headers=self._get_supabase_headers(),
                    timeout=5
                )
        except Exception:
            pass

        # Dispatch urgent rejection notification to Shearing
        role_label = role_info.get("name", role.upper())
        self.notification_engine.create_notification(
            target_role="shearing",
            notif_type="MO_REJECTED",
            mo_number=mo_number,
            title=f"⚠️ MO {mo_number} REJECTED by {role_label}",
            message=f"Material Order {mo_number} ({mo.get('part_no','')}) was rejected by {role_label}. Reason: '{reason}'. Action required: Edit & Resubmit.",
            sender_role=role,
            sender_name=role_label,
            priority="urgent",
            extra_data={"part_no": mo.get("part_no"), "reason": reason, "stage": current_stage},
            company_id=mo.get("company_id") or mo.get("branch_code")
        )

        return mo, None

    def _has_any_approval(self, mo):
        """Returns True if any approver has already approved/released this MO since creation or last resubmission."""
        if not isinstance(mo, dict):
            return False
        status = str(mo.get("status") or "").upper()
        stage = str(mo.get("current_stage") or "").upper()
        if status in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED") or stage == "COMPLETED":
            return True
        wp = str(mo.get("workflow_path") or "").upper()
        if wp.startswith("KRYSALIS_") and stage in ("PURCHASE", "ERP") and status != "REJECTED":
            return True
        if wp == "PURCHASE_ERP" and stage == "ERP" and status != "REJECTED":
            return True
        trail = mo.get("audit_trail") or []
        if isinstance(trail, str):
            try:
                trail = json.loads(trail)
            except Exception:
                trail = []
        approved_after_reset = False
        for entry in (trail if isinstance(trail, list) else []):
            if not isinstance(entry, dict):
                continue
            act = str(entry.get("action") or "").upper()
            if act in ("CREATED", "CREATED_FROM_ENDBIT", "RESUBMITTED"):
                approved_after_reset = False
            elif act in ("APPROVED", "RELEASED_TO_ERP"):
                approved_after_reset = True
        return approved_after_reset

    def _apply_mo_form_updates(self, mo, form_data):
        """Apply editable MO fields from form_data onto mo dict and keep parts_produced in sync."""
        raw_parts = form_data.get("parts")
        if raw_parts is not None:
            parsed_parts = None
            if isinstance(raw_parts, str) and raw_parts.strip():
                try:
                    parsed_parts = json.loads(raw_parts)
                except Exception:
                    parsed_parts = None
            elif isinstance(raw_parts, list):
                parsed_parts = raw_parts
            if isinstance(parsed_parts, list) and len(parsed_parts) > 0:
                cleaned_parts = []
                total_p_qty = 0
                for idx, p in enumerate(parsed_parts):
                    if not isinstance(p, dict):
                        continue
                    p_no = str(p.get("part_no") or p.get("child_part_no") or "").strip()
                    if not p_no:
                        continue
                    p_qty = max(1, int(float(p.get("target_qty") or p.get("qty") or 1)))
                    p_copy = dict(p)
                    p_copy["part_no"] = p_no
                    p_copy["target_qty"] = p_qty
                    p_copy["qty"] = p_qty
                    if "is_base" not in p_copy:
                        p_copy["is_base"] = (idx == 0)
                    cleaned_parts.append(p_copy)
                    total_p_qty += p_qty
                if cleaned_parts:
                    mo["parts"] = cleaned_parts
                    mo["parts_produced"] = cleaned_parts
                    mo["part_no"] = cleaned_parts[0]["part_no"]
                    mo["target_qty"] = total_p_qty

        if "target_qty" in form_data and str(form_data["target_qty"]).strip() and not raw_parts:
            try:
                new_qty = int(float(form_data["target_qty"]))
                mo["target_qty"] = new_qty
                parts_list = mo.get("parts") or mo.get("parts_produced")
                if isinstance(parts_list, list) and len(parts_list) == 1 and isinstance(parts_list[0], dict):
                    parts_list[0]["target_qty"] = new_qty
                    parts_list[0]["qty"] = new_qty
                    mo["parts"] = parts_list
                    mo["parts_produced"] = parts_list
            except (ValueError, TypeError):
                pass

        if "sheets_required" in form_data and str(form_data["sheets_required"]).strip():
            try:
                mo["sheets_required"] = float(form_data["sheets_required"])
            except (ValueError, TypeError):
                pass

        if form_data.get("rm_erp"):
            mo["rm_erp"] = str(form_data["rm_erp"]).strip()

        if form_data.get("grade"):
            mo["grade"] = str(form_data["grade"]).strip()

        for dim_field in ["thickness", "length", "width"]:
            if dim_field in form_data and str(form_data[dim_field]).strip():
                try:
                    mo[dim_field] = float(form_data[dim_field])
                except (ValueError, TypeError):
                    pass

        if "yield_pct" in form_data and form_data["yield_pct"] is not None and str(form_data["yield_pct"]).strip():
            try:
                mo["yield_pct"] = float(str(form_data["yield_pct"]).replace("%", "").strip())
            except (ValueError, TypeError):
                pass

        if "layout_name" in form_data and form_data["layout_name"]:
            mo["layout_name"] = str(form_data["layout_name"]).strip()

        if form_data.get("layout_doc_url"):
            mo["layout_doc_url"] = str(form_data["layout_doc_url"]).strip()
        if form_data.get("layout_doc_filename"):
            mo["layout_doc_filename"] = str(form_data["layout_doc_filename"]).strip()

        cs = mo.get("constraints_status") or {}
        if isinstance(cs, str):
            try:
                cs = json.loads(cs)
            except Exception:
                cs = {}
        if form_data.get("constraints_status"):
            new_cs = form_data["constraints_status"]
            if isinstance(new_cs, str):
                try:
                    new_cs = json.loads(new_cs)
                except Exception:
                    new_cs = None
            if isinstance(new_cs, dict):
                cs.update(new_cs)
                mo["constraints_status"] = cs
        return cs

    def edit_mo(self, mo_number, form_data, role="shearing"):
        """Allows Shearing team to edit an MO after creation until any approval has been given."""
        if role != "shearing":
            return None, "Unauthorized: Only the Shearing Production team can edit Material Orders."

        mo = self.get_mo(mo_number)
        if not mo:
            return None, "Material Order not found."

        status = str(mo.get("status") or "").upper()
        stage = str(mo.get("current_stage") or "").upper()
        if status in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED") or stage == "COMPLETED":
            return None, "Cannot edit: Material Order is already released to ERP."
        if status == "CANCELLED":
            return None, "Cannot edit: Material Order has been cancelled."
        if status == "REJECTED":
            return None, "Material Order is rejected; please use Revise & Resubmit."
        if self._has_any_approval(mo):
            return None, "Cannot edit: Material Order has already received an approval."

        now_iso = datetime.utcnow().isoformat() + "Z"
        audit_trail = mo.get("audit_trail") or []
        cs = self._apply_mo_form_updates(mo, form_data)

        is_endbit = bool(
            cs.get("is_endbit_mo") or
            cs.get("endbit_id") or
            "ENDBIT" in str(mo.get("rm_erp", "")).upper() or
            (mo.get("workflow_path") == "DIRECT_ERP" and "End Bit" in str(mo.get("layout_name", "")))
        )

        edit_remarks = form_data.get("revision_notes") or form_data.get("notes") or "MO edited by Shearing team before approval."

        if is_endbit:
            routing = {
                "path": "DIRECT_ERP",
                "first_stage": "ERP",
                "status": "PENDING_ERP",
                "description": "End Bit MO fast-tracked directly to ERP Approval."
            }
        else:
            is_std = bool(mo.get("is_standard_layout", True))
            if "is_standard_layout" in form_data:
                is_std = bool(form_data["is_standard_layout"])
                mo["is_standard_layout"] = is_std
            constraints_satisfied = bool(cs.get("all_satisfied", True))
            edit_yield = form_data.get("yield_pct") if "yield_pct" in form_data else mo.get("yield_pct")
            mo_cid = mo.get("company_id") or mo.get("branch_code")
            routing = self.evaluate_workflow_path(is_std, constraints_satisfied, yield_pct=edit_yield, company_id=mo_cid)

        audit_trail.append({
            "action": "EDITED",
            "actor_role": "shearing",
            "actor_name": ROLES.get("shearing", {}).get("name", "Shearing"),
            "timestamp": now_iso,
            "stage": routing["first_stage"],
            "remarks": edit_remarks,
            "meta": {
                "is_standard_layout": mo.get("is_standard_layout"),
                "layout_name": mo.get("layout_name", ""),
                "layout_doc_url": mo.get("layout_doc_url", ""),
                "layout_doc_filename": mo.get("layout_doc_filename", ""),
            }
        })

        mo["workflow_path"] = routing["path"]
        mo["current_stage"] = routing["first_stage"]
        mo["status"] = routing["status"]
        mo["remarks"] = edit_remarks
        mo["updated_at"] = now_iso
        mo["audit_trail"] = audit_trail

        self._update_mo(mo)
        return mo, None

    def cancel_mo(self, mo_number, role, reason=""):
        """Allows Shearing or ERP team to cancel an unnecessary MO before it is released to ERP."""
        if role not in ("shearing", "erp"):
            return None, "Unauthorized: Only Shearing or ERP teams can cancel Material Orders."

        mo = self.get_mo(mo_number)
        if not mo:
            return None, "Material Order not found."

        status = str(mo.get("status") or "").upper()
        stage = str(mo.get("current_stage") or "").upper()
        if status in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED") or stage == "COMPLETED":
            return None, "Cannot cancel: Material Order has already been released to ERP."
        if status == "CANCELLED":
            return None, "Material Order is already cancelled."

        now_iso = datetime.utcnow().isoformat() + "Z"
        audit_trail = mo.get("audit_trail") or []
        role_label = ROLES.get(role, {}).get("name", role.upper())
        clean_reason = (reason or "").strip() or f"Material Order cancelled by {role_label}."

        audit_trail.append({
            "action": "CANCELLED",
            "actor_role": role,
            "actor_name": role_label,
            "timestamp": now_iso,
            "stage": stage or "CANCELLED",
            "remarks": clean_reason
        })

        prev_stage = stage
        mo["current_stage"] = "CANCELLED"
        mo["status"] = "CANCELLED"
        mo["updated_at"] = now_iso
        mo["audit_trail"] = audit_trail

        self._update_mo(mo)

        # Ensure no endbits remain in store for a cancelled MO
        try:
            local_ebs = self._load_endbits_local()
            cleaned_ebs = [e for e in local_ebs if str(e.get("mo_number") or "").strip() != str(mo_number).strip()]
            if len(cleaned_ebs) != len(local_ebs):
                self._save_endbits_local(cleaned_ebs)
            if self.use_supabase:
                self.session.delete(
                    f"{SUPABASE_URL}/rest/v1/endbits?mo_no=eq.{mo_number}",
                    headers=self._get_supabase_headers(),
                    timeout=5
                )
        except Exception:
            pass

        target_role = "shearing" if role == "erp" else (prev_stage.lower() if prev_stage in ("KRYSALIS", "PURCHASE", "ERP") else "erp")
        self.notification_engine.create_notification(
            target_role=target_role,
            notif_type="MO_CANCELLED",
            mo_number=mo_number,
            title=f"🚫 MO {mo_number} Cancelled by {role_label}",
            message=f"Material Order {mo_number} ({mo.get('part_no','')}) was cancelled by {role_label}. Reason: '{clean_reason}'.",
            sender_role=role,
            sender_name=role_label,
            priority="normal",
            extra_data={"part_no": mo.get("part_no"), "reason": clean_reason},
            company_id=mo.get("company_id") or mo.get("branch_code")
        )

        return mo, None

    def resubmit_mo(self, mo_number, form_data, role="shearing"):
        """
        Allows Shearing team to edit and resubmit a rejected Material Order.
        Re-evaluates workflow path and routes to the appropriate stage until final approval.
        """
        if role != "shearing":
            return None, "Unauthorized: Only the Shearing Production team can revise and resubmit Material Orders."

        mo = self.get_mo(mo_number)
        if not mo:
            return None, "Material Order not found."

        now_iso = datetime.utcnow().isoformat() + "Z"
        audit_trail = mo.get("audit_trail") or []
        cs = self._apply_mo_form_updates(mo, form_data)

        is_endbit = bool(
            cs.get("is_endbit_mo") or
            cs.get("endbit_id") or
            "ENDBIT" in str(mo.get("rm_erp", "")).upper() or
            (mo.get("workflow_path") == "DIRECT_ERP" and "End Bit" in str(mo.get("layout_name", "")))
        )

        # Re-evaluate routing
        revision_remarks = form_data.get("revision_notes") or form_data.get("notes") or "MO revised and resubmitted by Shearing team."

        if is_endbit:
            # Endbit MOs go directly to ERP
            routing = {
                "path": "DIRECT_ERP",
                "first_stage": "ERP",
                "status": "PENDING_ERP",
                "description": "End Bit MO fast-tracked directly to ERP Approval."
            }
        else:
            is_std = bool(mo.get("is_standard_layout", True))
            if "is_standard_layout" in form_data:
                is_std = bool(form_data["is_standard_layout"])
                mo["is_standard_layout"] = is_std

            constraints_satisfied = bool(cs.get("all_satisfied", True))
            resub_yield = form_data.get("yield_pct") if "yield_pct" in form_data else mo.get("yield_pct")
            mo_cid = mo.get("company_id") or mo.get("branch_code")
            routing = self.evaluate_workflow_path(is_std, constraints_satisfied, yield_pct=resub_yield, company_id=mo_cid)

        audit_trail.append({
            "action": "RESUBMITTED",
            "actor_role": "shearing",
            "actor_name": ROLES.get("shearing", {}).get("name", "Shearing"),
            "timestamp": now_iso,
            "stage": routing["first_stage"],
            "remarks": f"{revision_remarks} (Resubmitted -> {routing['status']})",
            "meta": {
                "is_standard_layout": mo.get("is_standard_layout"),
                "layout_name": mo.get("layout_name", ""),
                "layout_doc_url": mo.get("layout_doc_url", ""),
                "layout_doc_filename": mo.get("layout_doc_filename", ""),
            }
        })

        mo["workflow_path"] = routing["path"]
        mo["current_stage"] = routing["first_stage"]
        mo["status"] = routing["status"]
        mo["updated_at"] = now_iso
        mo["audit_trail"] = audit_trail

        self._update_mo(mo)

        # Dispatch real-time notification to the receiving department
        target_stage = routing.get("first_stage", "ERP")
        target_role = target_stage.lower()
        role_name = ROLES.get(target_role, {}).get("name", target_stage)
        self.notification_engine.create_notification(
            target_role=target_role,
            notif_type="MO_RESUBMITTED",
            mo_number=mo_number,
            title=f"🔄 MO {mo_number} Resubmitted by Shearing",
            message=f"Material Order {mo_number} ({mo.get('part_no','')}) has been revised and resubmitted by Shearing. Assigned to {role_name} for clearance.",
            sender_role="shearing",
            sender_name=ROLES.get("shearing", {}).get("name", "Shearing"),
            priority="normal",
            extra_data={"part_no": mo.get("part_no"), "stage": target_stage},
            company_id=mo.get("company_id") or mo.get("branch_code")
        )

        return mo, None

    def get_stats(self, company_id=None):
        """Get summary counts for all departments filtered strictly by company_id"""
        mos = self.list_mos(company_id=company_id)
        active_mos = [m for m in mos if str(m.get("status") or "").upper() != "CANCELLED"]
        return {
            "total_mos": len(active_mos),
            "pending_krysalis": sum(1 for m in active_mos if m.get("current_stage") == "KRYSALIS" and m.get("status") != "REJECTED"),
            "pending_purchase": sum(1 for m in active_mos if m.get("current_stage") == "PURCHASE" and m.get("status") != "REJECTED"),
            "pending_erp": sum(1 for m in active_mos if m.get("current_stage") == "ERP" and m.get("status") != "REJECTED"),
            "released_to_erp": sum(1 for m in active_mos if m.get("status") == "RELEASED_TO_ERP"),
            "rejected": sum(1 for m in active_mos if m.get("status") == "REJECTED"),
            "cancelled": sum(1 for m in mos if str(m.get("status") or "").upper() == "CANCELLED")
        }

    def _load_local(self):
        self._ensure_local_store()
        try:
            with open(LOCAL_MO_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

    def _save_local(self, record):
        if self.use_supabase:
            return  # Supabase is the sole source of truth; avoids disk bloat & redundant I/O
        mos = self._load_local()
        # check duplicate
        updated = False
        for idx, m in enumerate(mos):
            if m.get("mo_number") == record.get("mo_number"):
                mos[idx] = record
                updated = True
                break
        if not updated:
            mos.insert(0, record)
        with open(LOCAL_MO_FILE, "w", encoding="utf-8") as f:
            json.dump(mos, f, indent=2)

    def _update_mo(self, mo):
        if self._cached_mos is not None and isinstance(mo, dict):
            mo_num = mo.get("mo_number") or mo.get("mo_no")
            self._normalize_mo(mo)
            for idx, existing in enumerate(self._cached_mos):
                if (existing.get("mo_number") or existing.get("mo_no")) == mo_num:
                    self._cached_mos[idx] = mo
                    break
        if self.use_supabase:
            try:
                mo_num = mo.get("mo_number") or mo.get("mo_no")
                url = f"{SUPABASE_URL}/rest/v1/app_mo?mo_no=eq.{mo_num}"
                patch_payload = {
                    "current_stage": mo.get("current_stage"),
                    "status": mo.get("status"),
                    "audit_trail": mo.get("audit_trail", []),
                    "updated_at": datetime.utcnow().isoformat()
                }
                if mo.get("rm_erp") or mo.get("rm_code"):
                    patch_payload["rm_code"] = mo.get("rm_erp") or mo.get("rm_code")
                if mo.get("sheets_required") is not None or mo.get("no_of_rm_sheets") is not None:
                    patch_payload["no_of_rm_sheets"] = float(mo.get("sheets_required") if mo.get("sheets_required") is not None else mo.get("no_of_rm_sheets") or 0)
                if mo.get("target_qty") is not None or mo.get("parts_qty") is not None:
                    patch_payload["parts_qty"] = float(mo.get("target_qty") if mo.get("target_qty") is not None else mo.get("parts_qty") or 0)
                if mo.get("parts_produced") is not None or mo.get("parts") is not None:
                    patch_payload["parts_produced"] = mo.get("parts_produced") if mo.get("parts_produced") is not None else mo.get("parts")
                if mo.get("yield_pct") is not None:
                    patch_payload["yield_pct"] = float(mo.get("yield_pct") or 0)
                if mo.get("workflow_path"):
                    patch_payload["workflow_path"] = mo.get("workflow_path")
                if mo.get("remarks") or mo.get("notes"):
                    patch_payload["remarks"] = mo.get("remarks") or mo.get("notes")
                erp_no = (mo.get("erp_mo_number") or "").strip()
                if erp_no:
                    cur_rem = str(patch_payload.get("remarks") or mo.get("remarks") or "").strip()
                    tag = f"[ERP System MO #: {erp_no}]"
                    if tag not in cur_rem:
                        patch_payload["remarks"] = f"{cur_rem} {tag}".strip()
                res = self.session.patch(
                    url, 
                    headers={**self._get_supabase_headers(), "Prefer": "return=representation"}, 
                    json=patch_payload, 
                    timeout=6
                )
                # If MO was not present in app_mo, automatically insert it
                if res.status_code == 200 and not res.json():
                    import db_clean as clean_db
                    cid = mo.get("company_id") or "PEPIPL"
                    clean_db.create_app_mo(mo, company_id=cid)
            except Exception as e:
                print(f"[MO Workflow] Error updating app_mo: {e}")
        else:
            self._save_local(mo)

    # ========================================================================
    # LASER MO WORKFLOW (SEPARATE FROM SHEARING / NO OPTICUTER / NO KRYSALIS)
    # ========================================================================

    # ========================================================================
    # LASER LAYOUTS (ONE-TIME SETUP, REUSED FOR LASER MO CREATION)
    # ========================================================================

    def _ensure_laser_layouts_store(self):
        if not os.path.exists(LOCAL_LASER_LAYOUTS_FILE):
            with open(LOCAL_LASER_LAYOUTS_FILE, "w", encoding="utf-8") as f:
                json.dump([], f, indent=2)

    def _load_laser_layouts_local(self):
        self._ensure_laser_layouts_store()
        try:
            with open(LOCAL_LASER_LAYOUTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_laser_layouts_local(self, layouts):
        self._ensure_laser_layouts_store()
        with open(LOCAL_LASER_LAYOUTS_FILE, "w", encoding="utf-8") as f:
            json.dump(layouts, f, indent=2)

    def list_laser_layouts(self, company_id=None):
        layouts = self._load_laser_layouts_local()
        if company_id:
            c_id = str(company_id).strip().upper()
            if c_id == "PEPI2":
                c_id = "PEI2"
            if c_id != "ALL":
                layouts = [
                    l for l in layouts
                    if (l.get("company_id") or l.get("branch_code") or "PEPIPL").strip().upper() == c_id
                ]
        return layouts

    def get_laser_layout(self, layout_id):
        if not layout_id:
            return None
        clean = str(layout_id).strip()
        for l in self._load_laser_layouts_local():
            if str(l.get("id") or "") == clean or str(l.get("layout_name") or "").strip().lower() == clean.lower():
                return l
        return None

    def create_laser_layout(self, data, created_by_role="laser"):
        company_id = (data.get("company_id") or data.get("branch_code") or "PEPIPL").strip().upper()
        if company_id == "PEPI2":
            company_id = "PEI2"
        layout_name = (data.get("layout_name") or "").strip()
        rm_erp = (data.get("rm_erp") or "").strip()
        parts = data.get("parts") or []
        if not layout_name:
            return None, "Layout / Nesting Name is required."
        if not rm_erp:
            return None, "Raw Material (RM) sheet is required."
        if not isinstance(parts, list) or len(parts) == 0:
            return None, "Please add at least one part to this Laser Layout."

        existing = self._load_laser_layouts_local()
        for l in existing:
            l_cid = (l.get("company_id") or "PEPIPL").strip().upper()
            if l_cid == company_id and str(l.get("layout_name") or "").strip().lower() == layout_name.lower():
                return None, f"Laser Layout '{layout_name}' already exists for {company_id}."

        now_iso = datetime.utcnow().isoformat() + "Z"
        lid = f"LL-{int(time.time()*1000)}"
        sheet_wt = float(data.get("rm_sheet_weight") or 0)
        part_wt_per_sh = sum((float(p.get("qty_per_sheet") or 1) * float(p.get("weight_kg") or 0)) for p in parts)
        est_yield = round(min(100.0, (part_wt_per_sh / sheet_wt) * 100.0), 2) if sheet_wt > 0 else 0.0

        rec = {
            "id": lid,
            "company_id": company_id,
            "branch_code": company_id,
            "layout_name": layout_name,
            "rm_erp": rm_erp,
            "grade": (data.get("grade") or "").strip().upper(),
            "thickness": data.get("thickness"),
            "length": data.get("length"),
            "width": data.get("width"),
            "rm_sheet_weight": sheet_wt,
            "is_standard_layout": bool(data.get("is_standard_layout", True)),
            "layout_doc_url": data.get("layout_doc_url", ""),
            "layout_doc_filename": data.get("layout_doc_filename", ""),
            "parts": parts,
            "est_yield_pct": est_yield,
            "created_by": created_by_role,
            "created_at": now_iso
        }
        existing.insert(0, rec)
        self._save_laser_layouts_local(existing)
        return rec, None

    def update_laser_layout(self, layout_id, data, role="laser"):
        if role not in ("laser", "erp"):
            return None, "Unauthorized: Only Laser or ERP teams can edit Laser Layouts."
        layouts = self._load_laser_layouts_local()
        target_idx = None
        for idx, l in enumerate(layouts):
            if str(l.get("id") or "") == str(layout_id):
                target_idx = idx
                break
        if target_idx is None:
            return None, "Laser Layout not found."

        cur = layouts[target_idx]
        layout_name = (data.get("layout_name") or cur.get("layout_name") or "").strip()
        rm_erp = (data.get("rm_erp") or cur.get("rm_erp") or "").strip()
        parts = data.get("parts") if isinstance(data.get("parts"), list) else cur.get("parts", [])
        if not layout_name:
            return None, "Layout / Nesting Name is required."
        if not rm_erp:
            return None, "Raw Material (RM) sheet is required."
        if not parts:
            return None, "Please add at least one part to this Laser Layout."

        cid = (cur.get("company_id") or "PEPIPL").strip().upper()
        for idx, l in enumerate(layouts):
            if idx != target_idx and (l.get("company_id") or "PEPIPL").strip().upper() == cid:
                if str(l.get("layout_name") or "").strip().lower() == layout_name.lower():
                    return None, f"Laser Layout '{layout_name}' already exists for {cid}."

        sheet_wt = float(data.get("rm_sheet_weight") if data.get("rm_sheet_weight") is not None else (cur.get("rm_sheet_weight") or 0))
        part_wt_per_sh = sum((float(p.get("qty_per_sheet") or 1) * float(p.get("weight_kg") or 0)) for p in parts)
        est_yield = round(min(100.0, (part_wt_per_sh / sheet_wt) * 100.0), 2) if sheet_wt > 0 else 0.0

        cur.update({
            "layout_name": layout_name,
            "rm_erp": rm_erp,
            "grade": (data.get("grade") if data.get("grade") is not None else cur.get("grade", "")).strip().upper(),
            "thickness": data.get("thickness") if data.get("thickness") is not None else cur.get("thickness"),
            "length": data.get("length") if data.get("length") is not None else cur.get("length"),
            "width": data.get("width") if data.get("width") is not None else cur.get("width"),
            "rm_sheet_weight": sheet_wt,
            "is_standard_layout": bool(data.get("is_standard_layout", cur.get("is_standard_layout", True))),
            "parts": parts,
            "est_yield_pct": est_yield,
            "updated_at": datetime.utcnow().isoformat() + "Z"
        })
        if data.get("layout_doc_url"):
            cur["layout_doc_url"] = data["layout_doc_url"]
            cur["layout_doc_filename"] = data.get("layout_doc_filename", cur.get("layout_doc_filename", ""))

        layouts[target_idx] = cur
        self._save_laser_layouts_local(layouts)
        return cur, None

    def delete_laser_layout(self, layout_id, role="laser"):
        if role not in ("laser", "erp"):
            return False, "Unauthorized: Only Laser or ERP teams can delete Laser Layouts."
        layouts = self._load_laser_layouts_local()
        new_list = [l for l in layouts if str(l.get("id") or "") != str(layout_id)]
        if len(new_list) == len(layouts):
            return False, "Laser Layout not found."
        self._save_laser_layouts_local(new_list)
        return True, None

    def _ensure_laser_store(self):
        if not os.path.exists(LOCAL_LASER_MO_FILE):
            with open(LOCAL_LASER_MO_FILE, "w", encoding="utf-8") as f:
                json.dump([], f, indent=2)

    def _load_laser_mos_local(self):
        self._ensure_laser_store()
        try:
            with open(LOCAL_LASER_MO_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_laser_mos_local(self, mos):
        self._ensure_laser_store()
        with open(LOCAL_LASER_MO_FILE, "w", encoding="utf-8") as f:
            json.dump(mos, f, indent=2)

    def evaluate_laser_workflow_path(self, constraints_satisfied, company_id=None):
        """
        Laser MO routing (Purchase & ERP only — Krysalis is never required for Laser):
        - PEI2 (no Purchase team): always DIRECT_ERP (Laser -> ERP)
        - PEPIPL:
            - All constraints satisfied -> DIRECT_ERP (Laser -> ERP)
            - Any constraint failed     -> PURCHASE_ERP (Laser -> Purchase -> ERP)
        """
        cid = (company_id or "").strip().upper()
        if cid == "PEPI2":
            cid = "PEI2"
        if cid == "PEI2" or constraints_satisfied:
            return {
                "path": "DIRECT_ERP",
                "first_stage": "ERP",
                "status": "PENDING_ERP",
                "description": (
                    "PEI2 Laser MO routed directly to ERP approval (no Purchase stage)."
                    if cid == "PEI2"
                    else "Laser MO with all constraints satisfied routed directly to ERP approval."
                )
            }
        return {
            "path": "PURCHASE_ERP",
            "first_stage": "PURCHASE",
            "status": "PENDING_PURCHASE",
            "description": "Laser MO constraint check failed. Requires Purchase clearance before ERP approval."
        }

    def list_laser_mos(self, role=None, stage=None, status=None, company_id=None):
        """List Laser MOs filtered by company_id, stage, status, and role."""
        mos = self._load_laser_mos_local()
        if company_id:
            c_id = str(company_id).strip().upper()
            if c_id == "PEPI2":
                c_id = "PEI2"
            if c_id != "ALL":
                mos = [
                    m for m in mos
                    if (m.get("company_id") or m.get("branch_code") or "PEPIPL").strip().upper() == c_id
                ]
        if stage:
            mos = [m for m in mos if m.get("current_stage") == stage]
        if status:
            mos = [m for m in mos if m.get("status") == status]
        if role:
            r_low = role.lower()
            if r_low == "purchase":
                mos = [m for m in mos if "PURCHASE" in str(m.get("workflow_path") or "")]
        return mos

    def get_laser_mo(self, mo_number):
        if not mo_number:
            return None
        clean = str(mo_number).strip().upper()
        for m in self._load_laser_mos_local():
            if str(m.get("mo_number") or "").strip().upper() == clean:
                return m
        return None

    def get_laser_stats(self, company_id=None):
        mos = self.list_laser_mos(company_id=company_id)
        active = [m for m in mos if str(m.get("status") or "").upper() != "CANCELLED"]
        return {
            "total_mos": len(active),
            "pending_purchase": sum(1 for m in active if m.get("current_stage") == "PURCHASE" and m.get("status") != "REJECTED"),
            "pending_erp": sum(1 for m in active if m.get("current_stage") == "ERP" and m.get("status") != "REJECTED"),
            "released_to_erp": sum(1 for m in active if m.get("status") == "RELEASED_TO_ERP"),
            "rejected": sum(1 for m in active if m.get("status") == "REJECTED"),
            "cancelled": sum(1 for m in mos if str(m.get("status") or "").upper() == "CANCELLED")
        }

    def create_laser_mo(self, mo_data, created_by_role="laser"):
        """Create a new Laser MO from RM + Layout + added parts (no OptiCutter, no Krysalis)."""
        company_id = (mo_data.get("company_id") or mo_data.get("branch_code") or "PEPIPL").strip().upper()
        if company_id == "PEPI2":
            company_id = "PEI2"
        branch_code = company_id

        rm_erp = (mo_data.get("rm_erp") or "").strip()
        if not rm_erp:
            return None, "Raw Material (RM) sheet is required."

        parts = mo_data.get("parts") or []
        if isinstance(parts, str):
            try:
                parts = json.loads(parts)
            except Exception:
                parts = []
        if not isinstance(parts, list) or len(parts) == 0:
            return None, "Please add at least one part to the layout before creating a Laser MO."

        sheets_required = max(1, int(float(mo_data.get("sheets_required") or 1)))
        is_std = bool(mo_data.get("is_standard_layout", True))
        layout_name = (mo_data.get("layout_name") or "").strip() or "Laser Nesting"

        constraints = mo_data.get("constraints_status") or {"all_satisfied": True, "failed_constraints": []}
        if isinstance(constraints, str):
            try:
                constraints = json.loads(constraints)
            except Exception:
                constraints = {"all_satisfied": True, "failed_constraints": []}
        constraints_satisfied = bool(constraints.get("all_satisfied", True))

        # Check FG RYG status for Purchase routing (if PEPIPL)
        if company_id != "PEI2":
            try:
                from fg_reorder_service import fg_reorder_service
                for lp in parts:
                    cp = lp.get("part_no") or lp.get("base_part")
                    if not cp:
                        continue
                    res = fg_reorder_service.get_fg_ryg_status_for_part(cp)
                    if res and res.get("requires_purchase_approval"):
                        failed_list = list(constraints.get("failed_constraints") or [])
                        reason = f"FG Stock {res['status']} ({res['part_no']}: {res['pipeline_total']}/{res['toc_qty']})"
                        if reason not in failed_list:
                            failed_list.append(reason)
                        constraints["failed_constraints"] = failed_list
                        constraints["fg_ryg_status"] = res["status"]
                        constraints["all_satisfied"] = False
                        constraints_satisfied = False
                        break
            except Exception:
                pass

        routing = self.evaluate_laser_workflow_path(constraints_satisfied, company_id=company_id)
        now_iso = datetime.utcnow().isoformat() + "Z"

        existing = self._load_laser_mos_local()
        seq = len(existing) + 1
        existing_nums = {str(m.get("mo_number") or "").upper() for m in existing}
        while f"LMO-{datetime.utcnow().year}-{seq:04d}" in existing_nums:
            seq += 1
        mo_id = f"LMO-{datetime.utcnow().year}-{seq:04d}"

        total_qty = sum(int(float(p.get("total_qty") or (float(p.get("qty_per_sheet") or p.get("offtake") or 1) * sheets_required))) for p in parts)
        p0 = parts[0]
        part_summary = p0.get("part_no", "") if len(parts) == 1 else f"{p0.get('part_no', '')} (+{len(parts)-1} more)"

        audit_entry = {
            "action": "CREATED",
            "actor_role": created_by_role,
            "actor_name": ROLES.get(created_by_role, {}).get("name", "Laser Team"),
            "timestamp": now_iso,
            "stage": routing["first_stage"],
            "company_id": company_id,
            "remarks": mo_data.get("notes") or f"Laser MO initiated ({layout_name}). Routing: {routing['description']}"
        }

        record = {
            "id": seq,
            "mo_number": mo_id,
            "mo_type": "LASER",
            "company_id": company_id,
            "branch_code": branch_code,
            "date": now_iso[:10],
            "part_no": part_summary,
            "base_part": p0.get("base_part") or p0.get("part_no", ""),
            "parts": parts,
            "rm_erp": rm_erp,
            "grade": (mo_data.get("grade") or p0.get("grade") or "").strip().upper(),
            "thickness": mo_data.get("thickness") or p0.get("thickness"),
            "length": mo_data.get("length"),
            "width": mo_data.get("width"),
            "rm_sheet_weight": float(mo_data.get("rm_sheet_weight") or 0),
            "layout_name": layout_name,
            "is_standard_layout": is_std,
            "layout_doc_url": mo_data.get("layout_doc_url", ""),
            "layout_doc_filename": mo_data.get("layout_doc_filename", ""),
            "sheets_required": sheets_required,
            "target_qty": total_qty,
            "yield_pct": round(float(mo_data.get("yield_pct") or 0), 2),
            "scrap_weight": round(float(mo_data.get("scrap_weight") or 0), 3),
            "constraints_status": constraints,
            "workflow_path": routing["path"],
            "current_stage": routing["first_stage"],
            "status": routing["status"],
            "notes": mo_data.get("notes", ""),
            "audit_trail": [audit_entry],
            "created_by": created_by_role,
            "created_at": now_iso,
            "updated_at": now_iso,
            "stock_deducted": False
        }

        existing.insert(0, record)
        self._save_laser_mos_local(existing)

        target_role = routing["first_stage"].lower()
        role_name = ROLES.get(target_role, {}).get("name", routing["first_stage"])
        self.notification_engine.create_notification(
            target_role=target_role,
            notif_type="MO_CREATED",
            mo_number=mo_id,
            title=f"New Laser MO {mo_id} Received",
            message=f"Laser MO {mo_id} ({part_summary} on {rm_erp}) created by Laser Team. Assigned to {role_name} for clearance.",
            sender_role=created_by_role,
            sender_name=ROLES.get(created_by_role, {}).get("name", "Laser Team"),
            priority="normal",
            extra_data={"part_no": part_summary, "stage": routing["first_stage"], "is_laser": True},
            company_id=company_id
        )
        return record, None

    def _save_laser_mo_record(self, mo):
        all_mos = self._load_laser_mos_local()
        for idx, m in enumerate(all_mos):
            if str(m.get("mo_number") or "").upper() == str(mo.get("mo_number") or "").upper():
                all_mos[idx] = mo
                break
        self._save_laser_mos_local(all_mos)

    def approve_laser_mo(self, mo_number, role, remarks="Approved", erp_mo_number=None):
        mo = self.get_laser_mo(mo_number)
        if not mo:
            return None, "Laser MO not found."
        current_stage = mo.get("current_stage")
        allowed_stages = ROLES.get(role, {}).get("can_approve_stages", [])
        if current_stage not in allowed_stages:
            return None, f"Unauthorized: Role '{role}' cannot approve stage '{current_stage}'."
        if mo.get("status") in ("RELEASED_TO_ERP", "REJECTED", "CANCELLED"):
            return None, f"Cannot approve Laser MO in status '{mo.get('status')}'."

        now_iso = datetime.utcnow().isoformat() + "Z"
        if current_stage == "PURCHASE":
            next_stage = "ERP"
            next_status = "PENDING_ERP"
        else:
            next_stage = "COMPLETED"
            next_status = "RELEASED_TO_ERP"
            if erp_mo_number:
                mo["erp_mo_number"] = str(erp_mo_number).strip()
                remarks = f"{remarks} [ERP System MO #: {mo['erp_mo_number']}]"
            if self.use_supabase and not mo.get("stock_deducted"):
                try:
                    import db_clean as clean_db
                    rm_code = (mo.get("rm_erp") or "").strip()
                    sheets = float(mo.get("sheets_required") or 0)
                    if rm_code and sheets > 0:
                        clean_db.update_rm_sheets(rm_code, -sheets)
                        mo["stock_deducted"] = True
                except Exception as e:
                    print(f"[Laser MO] RM deduction warning: {e}")

        mo.setdefault("audit_trail", []).append({
            "action": "APPROVED",
            "actor_role": role,
            "actor_name": ROLES.get(role, {}).get("name", role),
            "timestamp": now_iso,
            "stage": current_stage,
            "remarks": remarks
        })
        mo["current_stage"] = next_stage
        mo["status"] = next_status
        mo["updated_at"] = now_iso
        self._save_laser_mo_record(mo)

        if next_stage == "ERP":
            self.notification_engine.create_notification(
                target_role="erp",
                notif_type="MO_ROUTED",
                mo_number=mo["mo_number"],
                title=f"Laser MO {mo['mo_number']} Routed to ERP",
                message=f"Laser MO {mo['mo_number']} cleared by Purchase. Pending final release into ERP.",
                sender_role=role,
                sender_name=ROLES.get(role, {}).get("name", role),
                priority="normal",
                extra_data={"stage": "ERP", "is_laser": True},
                company_id=mo.get("company_id")
            )
        elif next_stage == "COMPLETED":
            erp_tag = f" (ERP MO: {mo.get('erp_mo_number')})" if mo.get("erp_mo_number") else ""
            self.notification_engine.create_notification(
                target_role="laser",
                notif_type="MO_APPROVED",
                mo_number=mo["mo_number"],
                title=f"🎉 Laser MO {mo['mo_number']} Released to ERP",
                message=f"Laser MO {mo['mo_number']} ({mo.get('part_no','')}) has been released to ERP{erp_tag}.",
                sender_role=role,
                sender_name=ROLES.get(role, {}).get("name", "ERP Team"),
                priority="success",
                extra_data={"stage": "COMPLETED", "is_laser": True},
                company_id=mo.get("company_id")
            )
        return mo, None

    def reject_laser_mo(self, mo_number, role, reason):
        mo = self.get_laser_mo(mo_number)
        if not mo:
            return None, "Laser MO not found."
        current_stage = mo.get("current_stage")
        allowed = ROLES.get(role, {}).get("can_approve_stages", [])
        if current_stage not in allowed:
            return None, f"Unauthorized: Role '{role}' cannot reject stage '{current_stage}'."
        if not reason or not str(reason).strip():
            return None, "Rejection reason is required."

        now_iso = datetime.utcnow().isoformat() + "Z"
        role_label = ROLES.get(role, {}).get("name", role.upper())
        mo.setdefault("audit_trail", []).append({
            "action": "REJECTED",
            "actor_role": role,
            "actor_name": role_label,
            "timestamp": now_iso,
            "stage": current_stage,
            "remarks": f"REJECTED: {reason.strip()}"
        })
        mo["status"] = "REJECTED"
        mo["rejection_reason"] = reason.strip()
        mo["rejected_by"] = role_label
        mo["updated_at"] = now_iso
        self._save_laser_mo_record(mo)

        self.notification_engine.create_notification(
            target_role="laser",
            notif_type="MO_REJECTED",
            mo_number=mo["mo_number"],
            title=f"⚠️ Laser MO {mo['mo_number']} REJECTED by {role_label}",
            message=f"Laser MO {mo['mo_number']} rejected. Reason: '{reason.strip()}'.",
            sender_role=role,
            sender_name=role_label,
            priority="urgent",
            extra_data={"stage": current_stage, "is_laser": True},
            company_id=mo.get("company_id")
        )
        return mo, None

    def resubmit_laser_mo(self, mo_number, form_data, role="laser"):
        if role != "laser":
            return None, "Only Laser Team can resubmit a rejected Laser MO."
        mo = self.get_laser_mo(mo_number)
        if not mo:
            return None, "Laser MO not found."
        if mo.get("status") != "REJECTED":
            return None, "Only rejected Laser MOs can be resubmitted."

        if "sheets_required" in form_data and form_data["sheets_required"]:
            mo["sheets_required"] = max(1, int(float(form_data["sheets_required"])))
        if "notes" in form_data:
            mo["notes"] = form_data["notes"]
        if "parts" in form_data and isinstance(form_data["parts"], list) and form_data["parts"]:
            mo["parts"] = form_data["parts"]
            mo["target_qty"] = sum(int(float(p.get("total_qty") or (float(p.get("qty_per_sheet") or 1) * mo["sheets_required"]))) for p in mo["parts"])
        if "yield_pct" in form_data:
            mo["yield_pct"] = round(float(form_data["yield_pct"] or 0), 2)

        cs = mo.get("constraints_status") or {}
        routing = self.evaluate_laser_workflow_path(bool(cs.get("all_satisfied", True)), company_id=mo.get("company_id"))
        now_iso = datetime.utcnow().isoformat() + "Z"
        mo.setdefault("audit_trail", []).append({
            "action": "RESUBMITTED",
            "actor_role": "laser",
            "actor_name": ROLES.get("laser", {}).get("name", "Laser Team"),
            "timestamp": now_iso,
            "stage": routing["first_stage"],
            "remarks": form_data.get("revision_remarks") or "Revised and resubmitted by Laser Team"
        })
        mo["workflow_path"] = routing["path"]
        mo["current_stage"] = routing["first_stage"]
        mo["status"] = routing["status"]
        mo["updated_at"] = now_iso
        self._save_laser_mo_record(mo)

        self.notification_engine.create_notification(
            target_role=routing["first_stage"].lower(),
            notif_type="MO_RESUBMITTED",
            mo_number=mo["mo_number"],
            title=f"🔄 Laser MO {mo['mo_number']} Resubmitted",
            message=f"Laser MO {mo['mo_number']} revised and resubmitted by Laser Team.",
            sender_role="laser",
            sender_name="Laser Team",
            priority="normal",
            extra_data={"stage": routing["first_stage"], "is_laser": True},
            company_id=mo.get("company_id")
        )
        return mo, None

    def cancel_laser_mo(self, mo_number, role, reason=""):
        if role not in ("laser", "erp"):
            return None, "Unauthorized: Only Laser or ERP teams can cancel Laser MOs."
        mo = self.get_laser_mo(mo_number)
        if not mo:
            return None, "Laser MO not found."
        if str(mo.get("status") or "").upper() in ("RELEASED_TO_ERP", "CANCELLED"):
            return None, f"Cannot cancel Laser MO in status '{mo.get('status')}'."

        now_iso = datetime.utcnow().isoformat() + "Z"
        role_label = ROLES.get(role, {}).get("name", role.upper())
        mo.setdefault("audit_trail", []).append({
            "action": "CANCELLED",
            "actor_role": role,
            "actor_name": role_label,
            "timestamp": now_iso,
            "stage": "CANCELLED",
            "remarks": reason.strip() or f"Cancelled by {role_label}"
        })
        mo["status"] = "CANCELLED"
        mo["current_stage"] = "CANCELLED"
        mo["updated_at"] = now_iso
        self._save_laser_mo_record(mo)
        return mo, None


