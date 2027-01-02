"""
SheetLayout AI — Clean Database Access Layer (v2)
Connects directly to the 7 clean tables in Supabase:
- parts, rm, mrp, mos, app_mo, endbits, endbit_mo
"""

import os
import json
import re
import time
import logging
import threading
from datetime import datetime
import requests
from requests.adapters import HTTPAdapter
from dotenv import load_dotenv

load_dotenv()

_HTTP_LOCAL = threading.local()


def _get_http_session():
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.mount("https://", HTTPAdapter(pool_connections=10, pool_maxsize=10))
        sess.mount("http://", HTTPAdapter(pool_connections=10, pool_maxsize=10))
        _HTTP_LOCAL.session = sess
    return sess


class _ThreadLocalHTTP:
    """Thread-safe proxy giving each Gunicorn worker thread its own requests.Session."""
    def get(self, *args, **kwargs):
        return _get_http_session().get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return _get_http_session().post(*args, **kwargs)

    def patch(self, *args, **kwargs):
        return _get_http_session().patch(*args, **kwargs)


_HTTP = _ThreadLocalHTTP()

_APP_MOS_CACHE = {}
_APP_MOS_CACHE_TTL = 1800.0

_PART_CACHE = {}
_MRP_CACHE = {}
_RM_CACHE = {}
_ENTITY_CACHE_TTL = 1800.0

def _cache_get(store, key):
    item = store.get(key)
    if item and (time.time() - item[0]) < _ENTITY_CACHE_TTL:
        return item[1], True
    return None, False

def _cache_set(store, key, val):
    if len(store) > 500:
        store.clear()
    store[key] = (time.time(), val)
    return val

DEFAULT_SUPABASE_URL = "https://otqxytgeqijdszggxgif.supabase.co"
DEFAULT_SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Im90cXh5dGdlcWlqZHN6Z2d4Z2lmIiwicm9sZSI6ImFub24iLCJpYXQiOjE3OTA2NTA2MTYsImV4cCI6MjEwNjIyNjYxNn0.YY67ogTibPKhhYK3A3fAP4r7nAeQZsztT-YGZbrogJE"

SUPABASE_URL = (os.getenv("SUPABASE_URL") or DEFAULT_SUPABASE_URL).strip().rstrip("/")
SUPABASE_KEY = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_ANON_KEY") or DEFAULT_SUPABASE_KEY).strip()

logger = logging.getLogger("sheetlayout.db_clean")

def _get_headers():
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation"
    }

def _safe_supabase_get(endpoint_url, company_id=None, timeout=10):
    """
    Executes a GET query to Supabase PostgREST with company_id tenant isolation.
    If company_id is provided, appends company_id=eq.{company_id}.
    If the remote table does not yet have the company_id column (HTTP 400),
    gracefully falls back:
    - For PEI2: returns existing rows (all legacy Supabase rows belong to PEI2).
    - For PEPIPL (or other tenants): returns [] to ensure zero data leakage.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []

    c_id = (company_id or "").strip().upper() if company_id else None

    if c_id:
        separator = "&" if "?" in endpoint_url else "?"
        tenant_url = f"{endpoint_url}{separator}company_id=eq.{c_id}"
        try:
            res = _HTTP.get(tenant_url, headers=_get_headers(), timeout=timeout)
            if res.status_code == 200:
                return res.json()
            if res.status_code == 400 and ("company_id" in res.text or "column" in res.text):
                # Migration script not yet executed in Supabase SQL editor
                logger.debug(f"company_id column not present on table yet; applying fallback for {c_id}")
                if c_id == "PEI2":
                    fb = _HTTP.get(endpoint_url, headers=_get_headers(), timeout=timeout)
                    if fb.status_code == 200:
                        return fb.json()
                else:
                    return []
            else:
                logger.warning(f"Supabase GET status {res.status_code}: {res.text}")
        except Exception as e:
            logger.error(f"Supabase GET exception on {tenant_url}: {e}")
            return []

    try:
        res = _HTTP.get(endpoint_url, headers=_get_headers(), timeout=timeout)
        if res.status_code == 200:
            return res.json()
        return []
    except Exception as e:
        logger.error(f"Supabase GET exception on {endpoint_url}: {e}")
        return []

def _safe_supabase_post(endpoint_url, payload, timeout=10):
    """
    Executes a POST insert into Supabase table.
    If table does not yet have company_id column, strips it and retries safely.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False, "Database not configured", None
    try:
        res = _HTTP.post(endpoint_url, headers=_get_headers(), json=payload, timeout=timeout)
        if res.status_code in (200, 201):
            return True, None, (res.json()[0] if res.json() else payload)
        if res.status_code == 400 and "company_id" in res.text:
            cleaned = dict(payload)
            cleaned.pop("company_id", None)
            cleaned.pop("branch_code", None)
            res2 = _HTTP.post(endpoint_url, headers=_get_headers(), json=cleaned, timeout=timeout)
            if res2.status_code in (200, 201):
                return True, None, (res2.json()[0] if res2.json() else cleaned)
            return False, res2.text, None
        return False, res.text, None
    except Exception as e:
        return False, str(e), None

# ============================================================================
# 1. PARTS MASTER
# ============================================================================

def search_parts(query="", limit=30, company_id=None):
    """Search parts by part_no or part_desc scoped by company_id, with alphanumeric matching support"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    
    url = f"{SUPABASE_URL}/rest/v1/parts?select=*&limit={limit}"
    if query:
        q = query.strip()
        clean_q = re.sub(r'[^A-Z0-9]', '', q.upper())
        or_parts = [f"part_no.ilike.*{q}*", f"part_desc.ilike.*{q}*"]
        if clean_q and clean_q != q.upper():
            or_parts.append(f"part_no.ilike.*{clean_q}*")
        m_item = re.match(r'^([A-Z0-9]+?)(?:ITEM|ITM)0*(\d+)$', clean_q)
        if m_item:
            base_part_q, item_num_q = m_item.group(1), m_item.group(2)
            or_parts.append(f"part_no.ilike.*{base_part_q}_{item_num_q}*")
            or_parts.append(f"part_no.ilike.*{base_part_q}_{int(item_num_q):02d}*")
            or_parts.append(f"part_no.ilike.*{base_part_q}*Item*{item_num_q}*")
        elif "ITEM" in clean_q:
            base_pfx = clean_q.split("ITEM")[0]
            if base_pfx:
                or_parts.append(f"part_no.ilike.*{base_pfx}*")
        url += f"&or=({','.join(or_parts)})"
    url += "&order=part_no.asc"

    return _safe_supabase_get(url, company_id=company_id)

def get_part(part_no, company_id=None):
    """Fetch a single part by part_no scoped by company_id, with robust normalization fallback."""
    if not SUPABASE_URL or not SUPABASE_KEY or not part_no:
        return None
    part_clean = str(part_no).strip()
    cache_k = (part_clean.upper(), str(company_id or "").strip().upper())
    cached_val, hit = _cache_get(_PART_CACHE, cache_k)
    if hit:
        return cached_val

    clean_alnum = re.sub(r'[^A-Z0-9]', '', part_clean.upper())
    variants = []
    for v in (part_clean, clean_alnum):
        if v and v not in variants:
            variants.append(v)
    if clean_alnum and "ITEM" in clean_alnum:
        if "ITEM0" in clean_alnum:
            v_alt = clean_alnum.replace("ITEM0", "ITEM")
        else:
            v_alt = re.sub(r'ITEM(\d+)$', r'ITEM0\1', clean_alnum)
        if v_alt not in variants:
            variants.append(v_alt)

    # Single fast 'in' query covering exact + normalized ITEM variants when no commas/parens break PostgREST
    if variants and all("," not in v and "(" not in v and ")" not in v for v in variants):
        in_list = ",".join(variants)
        url_in = f"{SUPABASE_URL}/rest/v1/parts?part_no=in.({in_list})&limit=5"
        rows = _safe_supabase_get(url_in, company_id=company_id)
        if rows:
            exact = next((r for r in rows if (r.get("part_no") or "").strip().upper() == part_clean.upper()), rows[0])
            return _cache_set(_PART_CACHE, cache_k, exact)
    else:
        url = f"{SUPABASE_URL}/rest/v1/parts?part_no=eq.{part_clean}&limit=1"
        rows = _safe_supabase_get(url, company_id=company_id)
        if rows:
            return _cache_set(_PART_CACHE, cache_k, rows[0])

    # Case-insensitive fallback
    url_ilike = f"{SUPABASE_URL}/rest/v1/parts?part_no=ilike.{part_clean}&limit=1"
    rows = _safe_supabase_get(url_ilike, company_id=company_id)
    if rows:
        return _cache_set(_PART_CACHE, cache_k, rows[0])

    if clean_alnum:
        base_prefix = clean_alnum.split("ITEM")[0] if "ITEM" in clean_alnum else clean_alnum
        cand_rows = search_parts(base_prefix, limit=30, company_id=company_id)
        for r in cand_rows:
            r_alnum = re.sub(r'[^A-Z0-9]', '', (r.get("part_no") or "").upper())
            if r_alnum in variants:
                return _cache_set(_PART_CACHE, cache_k, r)

    return _cache_set(_PART_CACHE, cache_k, None)

def get_parts_by_spec(grade=None, thickness=None, limit=60, company_id=None):
    """
    Fetch parts with matching grade and thickness from the parts master scoped by company_id.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    url = f"{SUPABASE_URL}/rest/v1/parts?select=*&limit={limit}"
    if grade:
        url += f"&grade=ilike.*{grade.strip()}*"
    if thickness is not None:
        try:
            thk_val = float(thickness)
            url += f"&thickness=eq.{thk_val}"
        except Exception:
            pass
    return _safe_supabase_get(url, company_id=company_id)

def create_part(data):
    """
    Inserts a new Part record into public.parts table in Supabase.
    Optionally initializes an MRP demand record if monthly_schedule is provided.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()

    part_no = (data.get("part_no") or "").strip()
    if not part_no:
        return {"success": False, "error": "Part Number is required"}

    # Check if already exists
    existing = get_part(part_no)
    if existing:
        return {"success": False, "error": f"Part Number '{part_no}' already exists in Parts Master."}

    grade = (data.get("grade") or "HR").strip().upper()
    part_desc = (data.get("part_desc") or "").strip()
    
    try:
        thickness = round(float(data.get("thickness") or 0.0), 2)
        length = round(float(data.get("length") or 0.0), 2)
        width = round(float(data.get("width") or 0.0), 2)
    except (ValueError, TypeError):
        return {"success": False, "error": "Thickness, Length, and Width must be valid numbers"}

    if thickness <= 0 or length <= 0 or width <= 0:
        return {"success": False, "error": "Thickness, Length, and Width must all be greater than zero"}

    try:
        weight = float(data.get("weight") or 0.0)
    except (ValueError, TypeError):
        weight = 0.0

    if weight <= 0:
        weight = round((thickness * length * width * 7.85) / 1000000.0, 3)

    try:
        offtake = max(1, int(float(data.get("offtake") or 1)))
    except (ValueError, TypeError):
        offtake = 1

    try:
        strip_qty = max(1, int(float(data.get("strip_per_blank_qty") or 1)))
    except (ValueError, TypeError):
        strip_qty = 1

    standard_rm = (data.get("standard_rm") or "").strip() or None
    if standard_rm:
        rm_check = get_rm(standard_rm)
        if not rm_check:
            standard_rm = None

    cid = (data.get("company_id") or "PEPIPL").strip().upper() or "PEPIPL"
    if cid == "PEPI2":
        cid = "PEI2"

    payload = {
        "part_no": part_no,
        "part_desc": part_desc,
        "grade": grade,
        "thickness": thickness,
        "length": length,
        "width": width,
        "weight": weight,
        "offtake": offtake,
        "strip_per_blank_qty": strip_qty,
        "standard_rm": standard_rm,
        "company_id": cid
    }

    url = f"{SUPABASE_URL}/rest/v1/parts"
    try:
        res = requests.post(url, headers=_get_headers(), json=payload, timeout=10)
        if res.status_code not in (200, 201):
            return {"success": False, "error": f"Database insertion failed: {res.text}"}
        created = res.json()[0] if res.json() else payload
        return {"success": True, "part_no": part_no, "data": created}
    except Exception as e:
        return {"success": False, "error": str(e)}


def update_part(data):
    """Updates an existing Part specification in public.parts table in Supabase."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()

    part_no = (data.get("part_no") or "").strip()
    if not part_no:
        return {"success": False, "error": "Part Number is required"}

    grade = (data.get("grade") or "HR").strip().upper()
    part_desc = (data.get("part_desc") or "").strip()
    try:
        thickness = round(float(data.get("thickness") or 0.0), 2)
        length = round(float(data.get("length") or 0.0), 2)
        width = round(float(data.get("width") or 0.0), 2)
    except (ValueError, TypeError):
        return {"success": False, "error": "Thickness, Length, and Width must be valid numbers"}

    if thickness <= 0 or length <= 0 or width <= 0:
        return {"success": False, "error": "Thickness, Length, and Width must all be greater than zero"}

    try:
        weight = float(data.get("weight") or 0.0)
    except (ValueError, TypeError):
        weight = 0.0
    if weight <= 0:
        weight = round((thickness * length * width * 7.85) / 1000000.0, 3)

    try:
        offtake = max(1, int(float(data.get("offtake") or 1)))
    except (ValueError, TypeError):
        offtake = 1
    try:
        strip_qty = max(1, int(float(data.get("strip_per_blank_qty") or 1)))
    except (ValueError, TypeError):
        strip_qty = 1

    import urllib.parse
    standard_rm = (data.get("standard_rm") or "").strip() or None
    if standard_rm:
        # Ensure standard_rm exists in public.rm so parts_standard_rm_fkey never fails
        rm_enc_chk = urllib.parse.quote(standard_rm, safe="")
        rm_in_db = _safe_supabase_get(f"{SUPABASE_URL}/rest/v1/rm?rm_code=eq.{rm_enc_chk}&select=rm_code&limit=1")
        if not rm_in_db:
            rm_info = get_rm(standard_rm) or {}
            wt_s = float(rm_info.get("weight_per_sheet") or 0)
            if wt_s <= 0:
                nums = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)', standard_rm) if float(x) > 0]
                if len(nums) >= 3:
                    wt_s = round((nums[0] * nums[1] * nums[2] * 7.85) / 1000000.0, 3)
            _safe_supabase_post(f"{SUPABASE_URL}/rest/v1/rm", {
                "rm_code": standard_rm,
                "available_sheets": int(float(rm_info.get("available_sheets") or 0)),
                "weight_per_sheet": wt_s,
                "company_id": (data.get("company_id") or "PEPIPL").strip().upper() or "PEPIPL"
            }, timeout=8)

    patch_payload = {
        "part_desc": part_desc,
        "grade": grade,
        "thickness": thickness,
        "length": length,
        "width": width,
        "weight": weight,
        "offtake": offtake,
        "strip_per_blank_qty": strip_qty,
        "standard_rm": standard_rm,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }
    p_enc = urllib.parse.quote(part_no, safe="")
    company_id = (data.get("company_id") or "").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    base_url = f"{SUPABASE_URL}/rest/v1/parts?part_no=eq.{p_enc}"
    url = f"{base_url}&company_id=eq.{company_id}" if (company_id and company_id != "ALL") else base_url
    try:
        headers = {**_get_headers(), "Prefer": "return=representation"}
        res = requests.patch(url, headers=headers, json=patch_payload, timeout=10)
        if res.status_code in (200, 204):
            rows = res.json() if res.text else []
            if not rows and url != base_url:
                res = requests.patch(base_url, headers=headers, json=patch_payload, timeout=10)
                rows = res.json() if (res.status_code in (200, 204) and res.text) else []
            return {"success": True, "part_no": part_no, "data": rows[0] if rows else patch_payload}
        return {"success": False, "error": f"Database update failed: {res.text}"}
    except Exception as e:
        return {"success": False, "error": str(e)}

        created = res.json()[0] if res.json() else payload

        # Optional: Initialize MRP record if schedule or stock provided
        monthly_schedule = data.get("monthly_schedule")
        current_stock = data.get("current_stock")
        if monthly_schedule is not None or current_stock is not None:
            try:
                mrp_id = get_next_id("mrp")
                month_year = data.get("month_year") or datetime.now().strftime("%Y_%m")
                mrp_payload = {
                    "id": mrp_id,
                    "month_year": month_year,
                    "part_no": part_no,
                    "monthly_schedule": int(float(monthly_schedule or 0)),
                    "current_stock": int(float(current_stock or 0)),
                    "status": "ACTIVE"
                }
                requests.post(f"{SUPABASE_URL}/rest/v1/mrp", headers=_get_headers(), json=mrp_payload, timeout=5)
            except Exception as me:
                logger.warning(f"Failed to auto-create MRP for new part: {me}")

        return {"success": True, "part_no": part_no, "data": created}
    except Exception as e:
        logger.error(f"create_part exception: {e}")
        return {"success": False, "error": str(e)}

# ============================================================================
# 2. RAW MATERIAL (RM)
# ============================================================================

def parse_rm_specs(rm_dict):
    """Parses rm_code into grade, thickness, length, and width"""
    if not rm_dict or not rm_dict.get("rm_code"):
        return rm_dict
    rm_code = str(rm_dict["rm_code"])
    parts = rm_code.split("-")
    grade = parts[0].strip() if len(parts) > 0 else "YS"
    thk = None
    l = 2500.0
    w = 1250.0
    nums = []
    for p in parts[1:]:
        clean = re.sub(r'[^0-9\.]', '', p)
        if clean:
            try:
                nums.append(float(clean))
            except Exception:
                pass
    if len(nums) >= 3:
        thk, l, w = nums[0], nums[1], nums[2]
    elif len(nums) == 2:
        thk, l = nums[0], nums[1]
    elif len(nums) == 1:
        thk = nums[0]
    
    rm_dict["grade"] = grade
    rm_dict["thickness"] = thk
    rm_dict["length"] = l
    rm_dict["width"] = w
    if "stores" not in rm_dict:
        rm_dict["stores"] = {"Main Stores": rm_dict.get("available_sheets", 0)}
    if "branch_code" not in rm_dict:
        rm_dict["branch_code"] = "ALL"
    return rm_dict

def get_all_rms(company_id=None):
    """Fetch all RM sheets from store scoped by company_id"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    url = f"{SUPABASE_URL}/rest/v1/rm?select=*&order=available_sheets.desc"
    rows = _safe_supabase_get(url, company_id=company_id)
    return [parse_rm_specs(r) for r in rows]

def get_rms_by_spec(grade=None, thickness=None, branch=None, company_id=None):
    """
    Fetch RM sheets matching grade and thickness:
    1. Try live Tara ERP ORDS API first (with optional branch filter e.g. PEPIPL, PEI2).
    2. Fallback to Supabase rm table scoped by company_id.
    """
    target_tenant = (branch or company_id or "PEPIPL").strip()
    b_code = target_tenant if target_tenant and target_tenant.upper() != "ALL" else "PEPIPL"

    if thickness is not None:
        try:
            from tara_erp_client import tara_erp_client
            erp_sheets = tara_erp_client.fetch_rm_sheet_details(thickness=float(thickness), grade=grade, branch_code=b_code)
            if erp_sheets:
                return erp_sheets
        except Exception as e:
            logger.warning(f"Tara ERP live RM fetch fallback: {e}")

    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    
    url = f"{SUPABASE_URL}/rest/v1/rm?select=*&order=available_sheets.desc"
    try:
        raw_rows = _safe_supabase_get(url, company_id=target_tenant)
        all_rms = [parse_rm_specs(r) for r in raw_rows]
        target_thk = float(thickness) if thickness is not None else None
        target_grade = str(grade).strip().upper() if grade else None
        
        filtered = []
        for r in all_rms:
            r_grade = (r.get("grade") or "").upper()
            r_thk = r.get("thickness")
            
            # Grade match
            if target_grade and target_grade not in r_grade and r_grade not in target_grade:
                continue
                
            # Strict thickness match (e.g. 3.0 must not match 16.0 or 3.8)
            if target_thk is not None:
                if r_thk is None or abs(r_thk - target_thk) > 0.05:
                    continue
                    
            filtered.append(r)
            
        return filtered
    except Exception as e:
        logger.error(f"get_rms_by_spec exception: {e}")
        return []

def get_rm(rm_code, branch=None, company_id=None):
    """Fetch single RM sheet details by rm_code (Tara ERP Live First, then Supabase)"""
    if not rm_code:
        return None

    target_tenant = (branch or company_id or "PEPIPL").strip()
    b_code = target_tenant if target_tenant and target_tenant.upper() != "ALL" else "PEPIPL"

    # 1. Try Tara ERP Live API
    try:
        from tara_erp_client import tara_erp_client, extract_grade_from_text
        nums = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)', rm_code) if float(x) > 0]
        thk_val = None
        for n in nums:
            if n <= 50.0:  # Sheet thickness is typically <= 50mm
                thk_val = n
                break
        if thk_val is not None:
            grd = extract_grade_from_text(rm_code)
            erp_sheets = tara_erp_client.fetch_rm_sheet_details(thickness=thk_val, grade=grd, branch_code=b_code, include_zero_stock=True)
            # 1a. Exact match on rm_code or item_code
            clean_input = rm_code.upper().replace(" ", "").replace("*", "-")
            for s in erp_sheets:
                s_code = (s.get("rm_code") or s.get("item_code") or "").upper().replace(" ", "").replace("*", "-")
                if s_code == clean_input:
                    return s
            # 1b. Dimension match (length and width within 2mm)
            if len(nums) >= 3:
                l_target, w_target = nums[1], nums[2]
                for s in erp_sheets:
                    s_len = float(s.get("length") or s.get("sheet_length") or 0)
                    s_wid = float(s.get("width") or s.get("sheet_width") or 0)
                    for l, w in [(l_target, w_target), (w_target, l_target)]:
                        if abs(s_len - l) < 2.0 and abs(s_wid - w) < 2.0:
                            return s
            # 1c. Substring match
            for s in erp_sheets:
                s_code = (s.get("rm_code") or s.get("item_code") or "").upper().replace(" ", "").replace("*", "-")
                if clean_input in s_code or s_code in clean_input:
                    return s
    except Exception as e:
        logger.warning(f"Tara ERP single RM fetch fallback: {e}")

    # 2. Supabase rm table fallback
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    url = f"{SUPABASE_URL}/rest/v1/rm?rm_code=eq.{rm_code}&limit=1"
    rows = _safe_supabase_get(url, company_id=target_tenant)
    if rows:
        return parse_rm_specs(rows[0])

    # 2b. Case-insensitive or wildcard match
    clean_rm = rm_code.replace("*", "-").replace(" ", "")
    url_ilike = f"{SUPABASE_URL}/rest/v1/rm?rm_code=ilike.*{clean_rm}*&limit=5"
    rows_ilike = _safe_supabase_get(url_ilike, company_id=target_tenant)
    if rows_ilike:
        return parse_rm_specs(rows_ilike[0])

    # 2c. Fallback by dimension parsing: e.g. "3.8*2500*1500" or "BSK-3.8-2500-1500"
    nums = [float(x) for x in re.findall(r'[\d\.]+', rm_code) if float(x) > 0]
    if len(nums) >= 3:
        thk, lng, wid = nums[0], nums[1], nums[2]
        grd = extract_grade_from_text(rm_code) if "extract_grade_from_text" in globals() else ""
        cands = get_rms_by_spec(grade=grd, thickness=thk, branch=branch, company_id=company_id)
        if not cands and grd:
            cands = get_rms_by_spec(grade=None, thickness=thk, branch=branch, company_id=company_id)
        for c in cands:
            c_len = float(c.get("length") or c.get("sheet_length") or 0)
            c_wid = float(c.get("width") or c.get("sheet_width") or 0)
            if (abs(c_len - lng) < 1.0 and abs(c_wid - wid) < 1.0) or (abs(c_len - wid) < 1.0 and abs(c_wid - lng) < 1.0):
                return c
        if cands:
            return cands[0]

    return None

def update_rm_sheets(rm_code, delta_sheets):
    """Deduct (negative) or add (positive) available sheets in rm table"""
    cur = get_rm(rm_code)
    if not cur:
        return False
    new_qty = max(0, int(cur.get("available_sheets", 0) + delta_sheets))
    url = f"{SUPABASE_URL}/rest/v1/rm?rm_code=eq.{rm_code}"
    try:
        res = requests.patch(
            url, 
            headers=_get_headers(), 
            json={"available_sheets": new_qty, "updated_at": datetime.utcnow().isoformat()}, 
            timeout=10
        )
        return res.status_code in (200, 204)
    except Exception as e:
        logger.error(f"update_rm_sheets exception: {e}")
        return False

def create_rm(data):
    """
    Inserts a new Raw Material sheet record into public.rm table in Supabase.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()
    
    rm_code = (data.get("rm_code") or "").strip().upper()
    if not rm_code:
        return {"success": False, "error": "RM Code is required"}
    
    # Check if already exists
    existing = get_rm(rm_code)
    if existing:
        return {"success": False, "error": f"RM Code '{rm_code}' already exists in store."}
    
    try:
        available_sheets = int(float(data.get("available_sheets") or 0))
    except (ValueError, TypeError):
        available_sheets = 0
        
    try:
        weight_per_sheet = round(float(data.get("weight_per_sheet") or 0.0), 3)
    except (ValueError, TypeError):
        weight_per_sheet = 0.0

    if weight_per_sheet <= 0:
        try:
            t = float(data.get("thickness") or 0)
            l = float(data.get("length") or 0)
            w = float(data.get("width") or 0)
            if t > 0 and l > 0 and w > 0:
                weight_per_sheet = round((t * l * w * 7.85) / 1000000.0, 3)
        except Exception:
            pass

    if weight_per_sheet <= 0:
        return {"success": False, "error": "Weight per sheet must be greater than zero."}

    cid = (data.get("company_id") or "PEPIPL").strip().upper() or "PEPIPL"
    if cid == "PEPI2":
        cid = "PEI2"

    payload = {
        "rm_code": rm_code,
        "available_sheets": max(0, available_sheets),
        "weight_per_sheet": weight_per_sheet,
        "company_id": cid
    }

    url = f"{SUPABASE_URL}/rest/v1/rm"
    try:
        res = requests.post(url, headers=_get_headers(), json=payload, timeout=10)
        if res.status_code in (200, 201):
            created = res.json()[0] if res.json() else payload
            return {"success": True, "rm_code": rm_code, "data": parse_rm_specs(created)}
        return {"success": False, "error": f"Database insertion failed: {res.text}"}
    except Exception as e:
        logger.error(f"create_rm exception: {e}")
        return {"success": False, "error": str(e)}


def update_rm(data):
    """Updates an existing Raw Material sheet record in public.rm table in Supabase."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()

    rm_code = (data.get("rm_code") or "").strip().upper()
    if not rm_code:
        return {"success": False, "error": "RM Code is required"}

    try:
        available_sheets = max(0, int(float(data.get("available_sheets") or 0)))
    except (ValueError, TypeError):
        available_sheets = 0

    try:
        weight_per_sheet = round(float(data.get("weight_per_sheet") or 0.0), 3)
    except (ValueError, TypeError):
        weight_per_sheet = 0.0

    if weight_per_sheet <= 0:
        try:
            t = float(data.get("thickness") or 0)
            l = float(data.get("length") or 0)
            w = float(data.get("width") or 0)
            if t > 0 and l > 0 and w > 0:
                weight_per_sheet = round((t * l * w * 7.85) / 1000000.0, 3)
        except Exception:
            pass

    if weight_per_sheet <= 0:
        return {"success": False, "error": "Weight per sheet must be greater than zero."}

    patch_payload = {
        "available_sheets": available_sheets,
        "weight_per_sheet": weight_per_sheet,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }
    import urllib.parse
    rm_enc = urllib.parse.quote(rm_code, safe="")
    company_id = (data.get("company_id") or "").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    base_url = f"{SUPABASE_URL}/rest/v1/rm?rm_code=eq.{rm_enc}"
    url = f"{base_url}&company_id=eq.{company_id}" if (company_id and company_id != "ALL") else base_url
    try:
        headers = {**_get_headers(), "Prefer": "return=representation"}
        res = requests.patch(url, headers=headers, json=patch_payload, timeout=10)
        if res.status_code in (200, 204):
            rows = res.json() if res.text else []
            if not rows and url != base_url:
                res = requests.patch(base_url, headers=headers, json=patch_payload, timeout=10)
                rows = res.json() if (res.status_code in (200, 204) and res.text) else []
            return {"success": True, "rm_code": rm_code, "data": parse_rm_specs(rows[0]) if rows else patch_payload}
        return {"success": False, "error": f"Database update failed: {res.text}"}
    except Exception as e:
        logger.error(f"update_rm exception: {e}")
        return {"success": False, "error": str(e)}

# ============================================================================
# 3. MRP (MONTHLY DEMAND & SCHEDULE)
# ============================================================================

def get_produced_qty_from_app_mo(part_no, company_id=None):
    """
    Computes total quantity already produced for this part across MOs in app_mo scoped by company_id
    that have received final ERP approval / release (RELEASED_TO_ERP / COMPLETED).
    Excludes pending/in-progress and REJECTED MOs.
    """
    if not SUPABASE_URL or not SUPABASE_KEY or not part_no:
        return 0.0

    p_clean = str(part_no).strip().lower()
    p_base = p_clean.split(" - ")[0].split(" / ")[0]

    try:
        mos = list_app_mos(limit=250, company_id=company_id)
        total_produced = 0.0

        for mo in mos:
            mo_status = str(mo.get("status", "")).upper()
            mo_stage = str(mo.get("current_stage", "")).upper()
            if "REJECTED" in mo_status or "CANCELLED" in mo_status:
                continue
            if mo_status not in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED") and mo_stage != "COMPLETED":
                continue
            parts = mo.get("parts_produced")
            if isinstance(parts, str):
                try:
                    parts = json.loads(parts)
                except Exception:
                    parts = []
            if isinstance(parts, list):
                for p in parts:
                    if isinstance(p, dict):
                        cand = str(p.get("part_no") or p.get("base_part") or "").strip().lower()
                        cand_base = cand.split(" - ")[0].split(" / ")[0]
                        if cand == p_clean or cand_base == p_base or cand == p_base or cand_base == p_clean:
                            q = float(p.get("qty") or p.get("target_qty") or p.get("blank_qty") or 0)
                            total_produced += q

        return total_produced
    except Exception as e:
        logger.error(f"get_produced_qty_from_app_mo exception: {e}")
        return 0.0

_MRP_SHEET_DATA = None

def _get_sheet_mrp_data(part_no):
    global _MRP_SHEET_DATA
    if _MRP_SHEET_DATA is None:
        try:
            mrp_json_path = os.path.join(os.path.dirname(__file__), "data_mrp_mo_produced.json")
            if os.path.exists(mrp_json_path):
                with open(mrp_json_path, "r", encoding="utf-8") as f:
                    _MRP_SHEET_DATA = json.load(f)
            else:
                _MRP_SHEET_DATA = {}
        except Exception as e:
            logger.warning(f"Failed to load data_mrp_mo_produced.json: {e}")
            _MRP_SHEET_DATA = {}
    
    if not _MRP_SHEET_DATA or not part_no:
        return {}
    
    p_clean = str(part_no).strip().upper()
    if p_clean in _MRP_SHEET_DATA:
        return _MRP_SHEET_DATA[p_clean]
    
    clean_alnum = re.sub(r'[^A-Z0-9]', '', p_clean)
    for k, v in _MRP_SHEET_DATA.items():
        if re.sub(r'[^A-Z0-9]', '', k.upper()) == clean_alnum:
            return v
    return {}

def get_mrp_for_part(part_no, month_year=None, company_id=None):
    """
    Fetch MRP record for a part (latest or specific month) scoped by company_id and incorporates
    parts already produced from active app_mo records:
    - initial_stock: original current_stock from MRP table
    - app_mo_produced: sum of parts produced from active app_mo orders
    - current_stock: initial_stock + app_mo_produced
    - qty_to_produce: max(0, monthly_schedule - current_stock)
    Supports robust fallback across normalized variants (e.g. MBA01221 - Item 2 vs MBA01221ITEM02).
    """
    if not part_no:
        return None
    
    part_clean = str(part_no).strip()
    mrp_cache_k = (part_clean.upper(), str(month_year or "").strip(), str(company_id or "").strip().upper())
    cached_mrp, mrp_hit = _cache_get(_MRP_CACHE, mrp_cache_k)
    if mrp_hit:
        return cached_mrp

    clean_alnum = re.sub(r'[^A-Z0-9]', '', part_clean.upper())
    variants = []
    for v in (part_clean, clean_alnum):
        if v and v not in variants:
            variants.append(v)
    if clean_alnum and "ITEM" in clean_alnum:
        if "ITEM0" in clean_alnum:
            v_alt = clean_alnum.replace("ITEM0", "ITEM")
        else:
            v_alt = re.sub(r'ITEM(\d+)$', r'ITEM0\1', clean_alnum)
        if v_alt not in variants:
            variants.append(v_alt)

    try:
        rows = []
        if SUPABASE_URL and SUPABASE_KEY:
            if variants and all("," not in v and "(" not in v and ")" not in v for v in variants):
                in_list = ",".join(variants)
                v_url = f"{SUPABASE_URL}/rest/v1/mrp?part_no=in.({in_list})"
                if month_year:
                    v_url += f"&month_year=eq.{month_year}"
                v_url += "&order=month_year.desc,updated_at.desc,id.desc&limit=5"
                rows = _safe_supabase_get(v_url, company_id=company_id)
            else:
                url = f"{SUPABASE_URL}/rest/v1/mrp?part_no=eq.{part_clean}"
                if month_year:
                    url += f"&month_year=eq.{month_year}"
                url += "&order=month_year.desc,updated_at.desc,id.desc&limit=1"
                rows = _safe_supabase_get(url, company_id=company_id)

            if not rows:
                url_ilike = f"{SUPABASE_URL}/rest/v1/mrp?part_no=ilike.{part_clean}"
                if month_year:
                    url_ilike += f"&month_year=eq.{month_year}"
                url_ilike += "&order=month_year.desc,updated_at.desc,id.desc&limit=1"
                rows = _safe_supabase_get(url_ilike, company_id=company_id)

        if not rows:
            sheet_rec = _get_sheet_mrp_data(part_clean)
            if sheet_rec:
                initial_stock = float(sheet_rec.get("current_stock", 0) or 0)
                monthly_sched = float(sheet_rec.get("monthly_schedule", 0) or 0)
                sheet_mo_qty = float(sheet_rec.get("mo_produced", 0) or 0)
                app_mo_qty = get_produced_qty_from_app_mo(part_clean, company_id=company_id)
                total_produced_qty = sheet_mo_qty + app_mo_qty
                base_qty_to_produce = max(0.0, monthly_sched - initial_stock)
                effective_stock = initial_stock + total_produced_qty
                balance_to_produce = max(0.0, base_qty_to_produce - total_produced_qty)
                return _cache_set(_MRP_CACHE, mrp_cache_k, {
                    "company_id": company_id or "PEPIPL",
                    "part_no": part_clean,
                    "month_year": sheet_rec.get("month_year", "2026-10"),
                    "monthly_schedule": monthly_sched,
                    "initial_stock": initial_stock,
                    "app_mo_produced": total_produced_qty,
                    "mo_produced": total_produced_qty,
                    "current_stock": effective_stock,
                    "base_qty_to_produce": base_qty_to_produce,
                    "qty_to_produce": base_qty_to_produce,
                    "parts_produced": total_produced_qty,
                    "balance_to_produce": balance_to_produce,
                    "remaining_quantity": balance_to_produce
                })
            return _cache_set(_MRP_CACHE, mrp_cache_k, None)

        mrp_row = rows[0]
        actual_part_no = mrp_row.get("part_no") or part_clean
        mrp_month = str(mrp_row.get("month_year") or "").strip()
        sheet_rec = _get_sheet_mrp_data(actual_part_no)
        sheet_month = str(sheet_rec.get("month_year") or "").strip()
        sheet_mo_qty = float(sheet_rec.get("mo_produced", 0) or 0) if (sheet_rec and mrp_month and sheet_month == mrp_month) else 0.0
        app_mo_qty = get_produced_qty_from_app_mo(actual_part_no, company_id=company_id)
        total_produced_qty = sheet_mo_qty + app_mo_qty

        initial_stock = float(mrp_row.get("current_stock") if mrp_row.get("current_stock") is not None else (sheet_rec.get("current_stock", 0) or 0))
        monthly_sched = float(mrp_row.get("monthly_schedule") if mrp_row.get("monthly_schedule") is not None else (sheet_rec.get("monthly_schedule", 0) or 0))

        # Card 1: Target Requirement (Qty to Produce = max(0, monthly_schedule - initial_stock))
        base_qty_to_produce = max(0.0, monthly_sched - initial_stock)
        # Card 2: MO Produced Qty = sheet MOs (from Excel) + live app MOs
        effective_stock = initial_stock + total_produced_qty
        # Card 3: Balance to Produce = max(0, Card 1 - Card 2)
        balance_to_produce = max(0.0, base_qty_to_produce - total_produced_qty)

        return _cache_set(_MRP_CACHE, mrp_cache_k, {
            **mrp_row,
            "initial_stock": initial_stock,
            "sheet_mo_produced": sheet_mo_qty,
            "excel_mo_produced": sheet_mo_qty,
            "app_mo_produced": app_mo_qty,
            "mo_produced": total_produced_qty,
            "current_stock": effective_stock,
            "base_qty_to_produce": base_qty_to_produce,
            "qty_to_produce": base_qty_to_produce,
            "parts_produced": total_produced_qty,
            "balance_to_produce": balance_to_produce,
            "remaining_quantity": balance_to_produce
        })
    except Exception as e:
        logger.error(f"get_mrp_for_part exception: {e}")
        return None

def get_mrp_for_parts_batch(part_nos, month_year=None, company_id=None):
    """
    Batch fetches MRP records for a list of part numbers from Supabase mrp table scoped by company_id.
    """
    if not SUPABASE_URL or not SUPABASE_KEY or not part_nos:
        return {}

    clean_parts = list({str(p).strip() for p in part_nos if str(p).strip()})
    if not clean_parts:
        return {}

    results = {}
    chunk_size = 50
    for i in range(0, len(clean_parts), chunk_size):
        chunk = clean_parts[i:i + chunk_size]
        joined = ",".join([f'"{p}"' for p in chunk])
        url = f"{SUPABASE_URL}/rest/v1/mrp?part_no=in.({joined})&select=*"
        if month_year:
            url += f"&month_year=eq.{month_year}"
        url += "&order=month_year.desc,updated_at.desc,id.desc"

        try:
            rows = _safe_supabase_get(url, company_id=company_id)
            for row in rows:
                p_no = row.get("part_no")
                if p_no and p_no not in results:
                    init_stock = float(row.get("current_stock") or 0)
                    sched = float(row.get("monthly_schedule") or 0)
                    mo_prod = get_produced_qty_from_app_mo(p_no, company_id=company_id)
                    eff_stock = init_stock + mo_prod
                    eff_to_prod = max(0.0, sched - eff_stock)
                    results[p_no] = {
                        **row,
                        "initial_stock": init_stock,
                        "app_mo_produced": mo_prod,
                        "current_stock": eff_stock,
                        "qty_to_produce": eff_to_prod
                    }
        except Exception as e:
            logger.error(f"get_mrp_for_parts_batch exception: {e}")

    return results

def create_or_update_mrp(data):
    """
    Inserts or updates an MRP Demand Schedule record in Supabase public.mrp table.
    Fields:
    - part_no: Component part number (e.g. MBA01008ITEM02)
    - month_year: Target scheduling month (e.g. 2026-11)
    - monthly_schedule: Total units required by MRP
    - current_stock: Current in-house stock count
    - company_id: Tenant scope (PEPIPL or PEI2)
    - status: 'ACTIVE' by default
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()

    part_no = (data.get("part_no") or "").strip()
    if not part_no:
        return {"success": False, "error": "Part Number is required"}

    company_id = (data.get("company_id") or "PEPIPL").strip().upper()
    month_year = _normalize_month_year(data.get("month_year"), datetime.now().strftime("%Y-%m"))
    status = (data.get("status") or "ACTIVE").strip().upper()

    try:
        monthly_schedule = int(float(data.get("monthly_schedule") or 0))
    except (ValueError, TypeError):
        monthly_schedule = 0

    try:
        current_stock = int(float(data.get("current_stock") or 0))
    except (ValueError, TypeError):
        current_stock = 0

    if monthly_schedule < 0:
        return {"success": False, "error": "Monthly Schedule cannot be negative"}
    if current_stock < 0:
        return {"success": False, "error": "Current Stock cannot be negative"}

    # Resolve normalized part_no if part exists in parts master
    resolved_part_no = part_no
    part_rec = get_part(part_no, company_id=company_id)
    if part_rec and part_rec.get("part_no"):
        resolved_part_no = part_rec.get("part_no")

    # Check if an existing MRP record exists for this part and month
    existing_url = f"{SUPABASE_URL}/rest/v1/mrp?part_no=eq.{resolved_part_no}&month_year=eq.{month_year}&limit=1"
    existing_rows = _safe_supabase_get(existing_url, company_id=company_id)
    if not existing_rows and part_no != resolved_part_no:
        existing_url2 = f"{SUPABASE_URL}/rest/v1/mrp?part_no=eq.{part_no}&month_year=eq.{month_year}&limit=1"
        existing_rows = _safe_supabase_get(existing_url2, company_id=company_id)

    now_iso = datetime.utcnow().isoformat() + "Z"

    if existing_rows:
        # Update existing record
        rec_id = existing_rows[0].get("id")
        patch_payload = {
            "monthly_schedule": monthly_schedule,
            "current_stock": current_stock,
            "status": status,
            "updated_at": now_iso
        }
        patch_url = f"{SUPABASE_URL}/rest/v1/mrp?id=eq.{rec_id}"
        try:
            res = requests.patch(patch_url, headers=_get_headers(), json=patch_payload, timeout=10)
            if res.status_code in (200, 204):
                return {
                    "success": True,
                    "action": "updated",
                    "part_no": resolved_part_no,
                    "month_year": month_year,
                    "monthly_schedule": monthly_schedule,
                    "current_stock": current_stock,
                    "qty_to_produce": max(0, monthly_schedule - current_stock)
                }
            return {"success": False, "error": f"Supabase update failed: {res.text}"}
        except Exception as pe:
            return {"success": False, "error": str(pe)}
    else:
        # Insert new MRP record (retry on primary key id collision)
        insert_payload = {
            "id": get_next_id("mrp"),
            "company_id": company_id,
            "month_year": month_year,
            "part_no": resolved_part_no,
            "monthly_schedule": monthly_schedule,
            "current_stock": current_stock,
            "status": status,
            "created_at": now_iso,
            "updated_at": now_iso
        }
        ok, err, saved = _safe_supabase_post(f"{SUPABASE_URL}/rest/v1/mrp", insert_payload, timeout=10)
        if not ok and err and ("23505" in err or "duplicate key" in err.lower() or "already exists" in err.lower()):
            insert_payload["id"] = get_next_id("mrp")
            ok, err, saved = _safe_supabase_post(f"{SUPABASE_URL}/rest/v1/mrp", insert_payload, timeout=10)
        if ok:
            return {
                "success": True,
                "action": "created",
                "part_no": resolved_part_no,
                "month_year": month_year,
                "monthly_schedule": monthly_schedule,
                "current_stock": current_stock,
                "qty_to_produce": max(0, monthly_schedule - current_stock),
                "data": saved
            }
        return {"success": False, "error": err or "Failed to insert MRP schedule"}

def _normalize_month_year(raw_m, fallback=None):
    val = str(raw_m or fallback or "").strip()
    m = re.match(r'^(\d{4})[-_/](\d{1,2})$', val)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    return val or (fallback or datetime.now().strftime("%Y-%m"))


def bulk_import_mrp(rows, company_id=None, default_month_year=None):
    """
    Bulk inserts or updates MRP schedule records from CSV rows for the authenticated company.
    Normalized columns: part_no, monthly_schedule, current_stock, month_year.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()

    company_id = (company_id or "PEPIPL").strip().upper()
    default_month_year = _normalize_month_year(default_month_year, datetime.now().strftime("%Y-%m"))

    if not rows:
        return {"success": False, "error": "No data rows provided in CSV"}

    # 1. Fetch registered parts to allow case & formatting normalization and auto-register missing parts
    parts_url = f"{SUPABASE_URL}/rest/v1/parts?select=part_no&limit=5000"
    all_parts = _safe_supabase_get(parts_url, company_id=company_id) or []
    part_lookup = {}
    registered_parts_exact = set()
    for p in all_parts:
        pno = p.get("part_no") or ""
        if pno:
            registered_parts_exact.add(pno)
            part_lookup[pno] = pno
            p_clean = re.sub(r'[^A-Z0-9]', '', pno.upper())
            part_lookup[p_clean] = pno

    # 2. Parse and clean incoming rows
    months_needed = set()
    cleaned_rows = []
    skipped = []

    for idx, r in enumerate(rows):
        if not isinstance(r, dict):
            continue
        # Support flexible column header variations
        raw_pno = str(r.get("part_no") or r.get("part no") or r.get("part") or r.get("item_no") or r.get("item no") or r.get("component") or "").strip()
        if not raw_pno:
            skipped.append(f"Row {idx+1}: Missing part number")
            continue

        raw_sched = r.get("monthly_schedule") or r.get("schedule") or r.get("monthly target") or r.get("monthly_target") or r.get("target") or r.get("mrp_qty") or r.get("qty") or r.get("demand") or 0
        raw_stock = r.get("current_stock") or r.get("stock") or r.get("in_house_stock") or r.get("in house stock") or r.get("on_hand") or r.get("inventory") or 0
        m_year = _normalize_month_year(r.get("month_year") or r.get("month-year") or r.get("month"), default_month_year)

        try:
            monthly_schedule = int(float(str(raw_sched).replace(",", "").strip() or 0))
        except (ValueError, TypeError):
            monthly_schedule = 0

        try:
            current_stock = int(float(str(raw_stock).replace(",", "").strip() or 0))
        except (ValueError, TypeError):
            current_stock = 0

        if monthly_schedule < 0:
            monthly_schedule = 0
        if current_stock < 0:
            current_stock = 0

        # Match part against master catalog
        p_clean = re.sub(r'[^A-Z0-9]', '', raw_pno.upper())
        resolved_part_no = part_lookup.get(raw_pno) or part_lookup.get(p_clean) or raw_pno

        months_needed.add(m_year)
        cleaned_rows.append({
            "part_no": resolved_part_no,
            "raw_part_no": raw_pno,
            "monthly_schedule": monthly_schedule,
            "current_stock": current_stock,
            "month_year": m_year
        })

    if not cleaned_rows:
        return {"success": False, "error": "No valid rows found in CSV", "skipped": skipped}

    # 3. Query existing MRP records for all targeted months
    import urllib.parse
    existing_mrp_map = {}
    for m in months_needed:
        m_enc = urllib.parse.quote(str(m), safe="")
        m_url = f"{SUPABASE_URL}/rest/v1/mrp?month_year=eq.{m_enc}&company_id=eq.{company_id}&select=id,part_no,month_year&limit=5000"
        m_rows = _safe_supabase_get(m_url, company_id=company_id) or []
        for mr in m_rows:
            key = (str(mr.get("part_no") or "").strip().upper(), str(mr.get("month_year") or "").strip())
            existing_mrp_map[key] = mr.get("id")

    # 4. Separate rows into updates and inserts
    to_update = []
    to_insert = []
    now_iso = datetime.utcnow().isoformat() + "Z"
    next_id = get_next_id("mrp")

    created_count = 0
    updated_count = 0
    seen_in_batch = set()

    for item in cleaned_rows:
        key = (str(item["part_no"]).strip().upper(), str(item["month_year"]).strip())
        if key in seen_in_batch:
            continue
        seen_in_batch.add(key)

        existing_id = existing_mrp_map.get(key)
        if existing_id:
            to_update.append({
                "id": existing_id,
                "part_no": item["part_no"],
                "month_year": item["month_year"],
                "monthly_schedule": item["monthly_schedule"],
                "current_stock": item["current_stock"],
                "status": "ACTIVE",
                "updated_at": now_iso
            })
        else:
            to_insert.append({
                "id": next_id,
                "company_id": company_id,
                "month_year": item["month_year"],
                "part_no": item["part_no"],
                "monthly_schedule": item["monthly_schedule"],
                "current_stock": item["current_stock"],
                "status": "ACTIVE",
                "created_at": now_iso,
                "updated_at": now_iso
            })
            next_id += 1

    headers = _get_headers()

    # 4b. Auto-register any missing part numbers in `parts` master so FK `mrp_part_no_fkey` never fails
    missing_parts = []
    seen_missing = set()
    for ins in to_insert:
        pno = ins["part_no"]
        if pno not in registered_parts_exact and pno not in seen_missing:
            seen_missing.add(pno)
            missing_parts.append({"part_no": pno, "company_id": company_id})
    if missing_parts:
        parts_upsert_headers = {**headers, "Prefer": "resolution=ignore-duplicates,return=minimal"}
        for i in range(0, len(missing_parts), 100):
            try:
                requests.post(
                    f"{SUPABASE_URL}/rest/v1/parts?on_conflict=part_no",
                    headers=parts_upsert_headers,
                    json=missing_parts[i:i + 100],
                    timeout=12
                )
            except Exception as pe:
                logger.warning(f"Auto-register missing parts warning: {pe}")

    # 5. Execute Batch Updates (fast upsert in chunks of 100 instead of 1-by-1 PATCH)
    if to_update:
        upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
        upsert_url = f"{SUPABASE_URL}/rest/v1/mrp?on_conflict=id"
        for i in range(0, len(to_update), 100):
            chunk = [
                {
                    "id": u["id"],
                    "company_id": company_id,
                    "month_year": u["month_year"],
                    "part_no": u["part_no"],
                    "monthly_schedule": u["monthly_schedule"],
                    "current_stock": u["current_stock"],
                    "status": u["status"],
                    "updated_at": u["updated_at"]
                }
                for u in to_update[i:i + 100]
            ]
            try:
                res = requests.post(upsert_url, headers=upsert_headers, json=chunk, timeout=15)
                if res.status_code in (200, 201, 204):
                    updated_count += len(chunk)
                else:
                    # Fallback single PATCH on chunk error
                    for upd in to_update[i:i + 100]:
                        upd_id = upd["id"]
                        patch_payload = {
                            "monthly_schedule": upd["monthly_schedule"],
                            "current_stock": upd["current_stock"],
                            "status": upd["status"],
                            "updated_at": upd["updated_at"]
                        }
                        try:
                            p_res = requests.patch(f"{SUPABASE_URL}/rest/v1/mrp?id=eq.{upd_id}", headers=headers, json=patch_payload, timeout=8)
                            if p_res.status_code in (200, 204):
                                updated_count += 1
                            else:
                                skipped.append(f"Update failed for '{upd['part_no']}': {p_res.text[:140]}")
                        except Exception as pe:
                            skipped.append(f"Update error for '{upd['part_no']}': {str(pe)}")
            except Exception as e:
                skipped.append(f"Batch update error: {str(e)}")

    # 6. Execute Inserts in chunks of 50 (with automatic ID refresh on primary key collision)
    batch_size = 50
    post_url = f"{SUPABASE_URL}/rest/v1/mrp"
    for i in range(0, len(to_insert), batch_size):
        chunk = to_insert[i:i + batch_size]
        try:
            res = requests.post(post_url, headers=headers, json=chunk, timeout=12)
            if res.status_code not in (200, 201) and ("23505" in res.text or "duplicate key" in res.text.lower() or "already exists" in res.text.lower()):
                fresh_id = get_next_id("mrp")
                for row_obj in chunk:
                    row_obj["id"] = fresh_id
                    fresh_id += 1
                res = requests.post(post_url, headers=headers, json=chunk, timeout=12)

            if res.status_code in (200, 201):
                created_count += len(chunk)
            else:
                # Fallback to single row inserts if batch encounters an error (e.g. invalid part FK)
                for single in chunk:
                    try:
                        s_res = requests.post(post_url, headers=headers, json=[single], timeout=6)
                        if s_res.status_code not in (200, 201) and ("23505" in s_res.text or "duplicate key" in s_res.text.lower() or "already exists" in s_res.text.lower()):
                            single["id"] = get_next_id("mrp")
                            s_res = requests.post(post_url, headers=headers, json=[single], timeout=6)
                        if s_res.status_code in (200, 201):
                            created_count += 1
                        else:
                            skipped.append(f"Part '{single['part_no']}' failed: {s_res.text[:160]}")
                    except Exception as se:
                        skipped.append(f"Insert error for '{single['part_no']}': {str(se)}")
        except Exception as e:
            skipped.append(f"Batch insert error: {str(e)}")

    return {
        "success": True,
        "company_id": company_id,
        "total_rows": len(cleaned_rows),
        "created": created_count,
        "updated": updated_count,
        "skipped": skipped
    }

def get_mos_for_part(part_no, limit=10, branch=None, company_id=None):
    """Fetch ERP historical cutting orders for this part (Tara ERP Live First, then Supabase) scoped by tenant"""
    if not part_no:
        return []

    target_tenant = (branch or company_id or "PEPIPL").strip()
    b_code = target_tenant if target_tenant and target_tenant.upper() != "ALL" else "PEPIPL"

    # 1. Try Tara ERP Live API
    try:
        from tara_erp_client import tara_erp_client
        mo_res = tara_erp_client.fetch_sheet_cutting_orders(part_no=part_no, branch_code=b_code)
        orders = mo_res.get("orders", [])
        if orders:
            formatted = []
            for o in orders[:limit]:
                formatted.append({
                    "mo_number": o.get("cutting_order_no"),
                    "date": (o.get("cutting_order_date") or "")[:10],
                    "part_no": part_no,
                    "already_produced_stock": o.get("parent_qty", 0),
                    "rem_stock_toproduce": 0,
                    "rm_item_code": o.get("rm_item_code"),
                    "no_of_sets": o.get("no_of_sets")
                })
            return formatted
    except Exception as e:
        logger.warning(f"Tara ERP live MO fetch fallback: {e}")

    # 2. Supabase mos table fallback
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    url = f"{SUPABASE_URL}/rest/v1/mos?part_no=eq.{part_no}&order=date.desc&limit={limit}"
    return _safe_supabase_get(url, company_id=target_tenant)

# ============================================================================
# 5. APP_MO (APPLICATION MO WORKFLOW)
# ============================================================================

def get_next_id(table_name):
    """
    Computes next numeric ID for tables with sequence permission restrictions.
    Retries on transient failures so we don't fall back to 1 when rows already exist.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return 1
    url = f"{SUPABASE_URL}/rest/v1/{table_name}?select=id&order=id.desc&limit=1"
    for _ in range(3):
        try:
            res = requests.get(url, headers=_get_headers(), timeout=10)
            if res.status_code == 200:
                rows = res.json()
                if rows:
                    return int(rows[0]["id"]) + 1
                return 1
        except Exception:
            pass
    return 1

def generate_next_mo_number():
    """Generates sequential MO number e.g. MO-2026-0001"""
    prefix = f"MO-{datetime.now().strftime('%Y')}-"
    url = f"{SUPABASE_URL}/rest/v1/app_mo?select=mo_no&order=id.desc&limit=1"
    try:
        res = requests.get(url, headers=_get_headers(), timeout=10)
        if res.status_code == 200 and res.json():
            last = res.json()[0].get("mo_no", "")
            if last.startswith(prefix):
                try:
                    num = int(last.replace(prefix, "")) + 1
                    return f"{prefix}{num:04d}"
                except ValueError:
                    pass
    except Exception:
        pass
    # Fallback with timestamp
    return f"{prefix}{int(datetime.now().timestamp()) % 10000:04d}"

def ensure_rm_in_db(rm_code: str, grade: str = "", thickness: float = None, length: float = None, width: float = None, company_id: str = "PEPIPL") -> str:
    """
    Ensures that the given rm_code satisfies the foreign key constraint app_mo_rm_code_fkey
    referencing public.rm(rm_code).
    1. Checks if rm_code exists in rm table.
    2. If not, checks normalized variants with grade and hyphens (e.g. 'HR-5.8-2500-1250' vs '5.8*2500*1250').
    3. If still missing, automatically registers the RM row into rm table.
    Returns the valid rm_code present in public.rm.
    """
    if not rm_code or not SUPABASE_URL or not SUPABASE_KEY:
        return rm_code or ""

    raw_clean = str(rm_code).strip()
    headers = _get_headers()

    # 1. Exact match in rm table
    try:
        url_check = f"{SUPABASE_URL}/rest/v1/rm?rm_code=eq.{raw_clean}&select=rm_code&limit=1"
        res = requests.get(url_check, headers=headers, timeout=5)
        if res.status_code == 200 and res.json():
            return raw_clean
    except Exception as e:
        logger.warning(f"Error checking rm existence: {e}")

    # 2. Variant checks (with grade, hyphens)
    grd = (grade or "").strip().upper()
    hyph = raw_clean.replace("*", "-")
    variants = []
    if grd:
        variants.append(f"{grd}-{raw_clean}".replace("*", "-"))
        variants.append(f"{grd}-{raw_clean}")
    variants.append(hyph)
    variants.append(raw_clean.replace(" ", ""))
    variants = [v for v in variants if v and v != raw_clean]

    for v in variants:
        try:
            url_v = f"{SUPABASE_URL}/rest/v1/rm?rm_code=eq.{v}&select=rm_code&limit=1"
            res_v = requests.get(url_v, headers=headers, timeout=5)
            if res_v.status_code == 200 and res_v.json():
                logger.info(f"Resolved RM code from '{raw_clean}' to existing '{v}' in database")
                return v
        except Exception:
            pass

    # 3. If not found anywhere, auto-insert into rm table so foreign key is guaranteed
    chosen_code = variants[0] if (grd and variants and grd in variants[0]) else (f"{grd}-{hyph}" if grd and not hyph.startswith(grd) else hyph)
    weight = 0.0
    if thickness and length and width:
        try:
            weight = round(float(thickness) * float(length) * float(width) * 0.00000785, 3)
        except Exception:
            weight = 0.0

    insert_payload = {
        "rm_code": chosen_code,
        "company_id": company_id or "PEPIPL",
        "available_sheets": 0,
        "weight_per_sheet": weight
    }

    try:
        url_ins = f"{SUPABASE_URL}/rest/v1/rm"
        res_ins = requests.post(url_ins, headers={**headers, "Prefer": "return=representation"}, json=insert_payload, timeout=6)
        if res_ins.status_code in (200, 201):
            logger.info(f"Auto-registered missing RM code '{chosen_code}' in public.rm table")
            return chosen_code
        else:
            logger.warning(f"Failed to auto-register RM code '{chosen_code}': {res_ins.text}")
    except Exception as e:
        logger.error(f"Exception auto-registering RM code: {e}")

    return chosen_code


def create_app_mo(data, company_id=None):
    """
    Creates an MO record, deducts RM sheets, logs generated endbits, and records audit trail.
    Assigns explicit ID to prevent PostgreSQL sequence permission errors with anon keys.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()

    if company_id:
        data["company_id"] = data.get("company_id") or company_id

    mo_no = data.get("mo_no") or generate_next_mo_number()
    raw_rm = data.get("rm_code") or ""
    grade = data.get("grade") or ""
    thk = data.get("thickness")
    lng = data.get("length")
    wdt = data.get("width")
    target_company = data.get("company_id") or company_id or "PEPIPL"

    # Ensure RM code satisfies foreign key constraint
    rm_code = ensure_rm_in_db(raw_rm, grade=grade, thickness=thk, length=lng, width=wdt, company_id=target_company)
    data["rm_code"] = rm_code

    no_of_rm_sheets = float(data.get("no_of_rm_sheets") or 0)
    parts_produced = data.get("parts_produced") or []
    parts_qty = float(data.get("parts_qty") or 0)

    # Ensure parts_qty represents the complete sum of all parts produced (not just base part)
    if isinstance(parts_produced, str):
        try:
            parts_produced = json.loads(parts_produced)
        except Exception:
            pass

    sum_from_parts = 0.0
    if isinstance(parts_produced, list):
        for p in parts_produced:
            if isinstance(p, dict):
                sum_from_parts += float(p.get("qty") or p.get("target_qty") or p.get("blank_qty") or 0)
            elif isinstance(p, (int, float)):
                sum_from_parts += float(p)

    if sum_from_parts > 0 and (parts_qty == 0 or sum_from_parts != parts_qty):
        parts_qty = sum_from_parts

    endbits_desc = data.get("endbits") or ""
    endbit_weight = float(data.get("endbit_weight") or 0)
    yield_pct = float(data.get("yield_pct") or 0)
    remarks = data.get("remarks") or ""
    created_by = data.get("created_by") or "Shearing Team"
    row_id = data.get("id") or get_next_id("app_mo")

    audit = data.get("audit_trail") or [{
        "stage": "INITIATED",
        "action": "Created Material Order",
        "by": created_by,
        "timestamp": datetime.utcnow().isoformat(),
        "notes": remarks
    }]

    company_id = target_company
    record = {
        "id": row_id,
        "company_id": company_id,
        "branch_code": data.get("branch_code") or company_id,
        "mo_no": mo_no,
        "rm_code": rm_code,
        "no_of_rm_sheets": no_of_rm_sheets,
        "parts_produced": parts_produced,
        "parts_qty": parts_qty,
        "endbits": endbits_desc,
        "endbit_weight": endbit_weight,
        "yield_pct": yield_pct,
        "workflow_path": data.get("workflow_path", "DIRECT_ERP"),
        "current_stage": data.get("current_stage", "KRYSALIS"),
        "status": data.get("status", "PENDING_KRYSALIS"),
        "remarks": remarks,
        "audit_trail": audit
    }

    url = f"{SUPABASE_URL}/rest/v1/app_mo"
    ok, err, inserted = _safe_supabase_post(url, record, timeout=10)
    if not ok:
        return {"success": False, "error": f"Failed to insert MO: {err}"}
    _APP_MOS_CACHE.clear()
    _MRP_CACHE.clear()

    # 1. Deduct sheets from RM stock ONLY when already released/completed (pending/cancelled MOs are not made yet)
    mo_status_upper = str(record.get("status") or "").upper()
    if rm_code and no_of_rm_sheets > 0 and mo_status_upper in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED"):
        update_rm_sheets(rm_code, -no_of_rm_sheets)

    # 2. Log generated endbit into endbits table ONLY when MO is released to ERP / completed
    if endbits_desc and no_of_rm_sheets > 0 and mo_status_upper in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED"):
        log_endbit_batch(mo_no, endbits_desc, no_of_rm_sheets, endbit_weight, company_id=company_id)

    return {"success": True, "mo_no": mo_no, "data": inserted or record}

def update_app_mo_status(mo_no, current_stage=None, status=None, audit_entry=None):
    """Updates approval status/stage in Supabase app_mo table"""
    if not SUPABASE_URL or not SUPABASE_KEY or not mo_no:
        return False
    patch_data = {"updated_at": datetime.utcnow().isoformat()}
    if current_stage:
        patch_data["current_stage"] = current_stage
    if status:
        patch_data["status"] = status
    
    # If audit entry provided, fetch current and append
    if audit_entry:
        try:
            get_res = requests.get(f"{SUPABASE_URL}/rest/v1/app_mo?mo_no=eq.{mo_no}&select=audit_trail", headers=_get_headers(), timeout=5)
            if get_res.status_code == 200 and get_res.json():
                current_audit = get_res.json()[0].get("audit_trail") or []
                current_audit.append(audit_entry)
                patch_data["audit_trail"] = current_audit
        except Exception:
            pass

    try:
        url = f"{SUPABASE_URL}/rest/v1/app_mo?mo_no=eq.{mo_no}"
        res = _HTTP.patch(url, headers=_get_headers(), json=patch_data, timeout=10)
        _APP_MOS_CACHE.clear()
        _MRP_CACHE.clear()
        return res.status_code in (200, 204)
    except Exception as e:
        logger.error(f"update_app_mo_status exception: {e}")
        return False

def list_app_mos(status=None, stage=None, limit=50, company_id=None):
    """List application MOs with optional status, stage, and company_id tenant filters (5s TTL cache)"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    cache_k = (status or "", stage or "", int(limit), (company_id or "").upper())
    now = time.time()
    cached = _APP_MOS_CACHE.get(cache_k)
    if cached and (now - cached[0]) < _APP_MOS_CACHE_TTL:
        return cached[1]
    url = f"{SUPABASE_URL}/rest/v1/app_mo?select=id,date,mo_no,rm_code,no_of_rm_sheets,parts_produced,parts_qty,endbits,endbit_weight,yield_pct,workflow_path,current_stage,status,remarks,created_at,updated_at,company_id,branch_code&order=id.desc&limit={limit}"
    if status:
        url += f"&status=eq.{status}"
    if stage:
        url += f"&current_stage=eq.{stage}"
    rows = _safe_supabase_get(url, company_id=company_id)
    _APP_MOS_CACHE[cache_k] = (now, rows)
    return rows

# ============================================================================
# 6. ENDBITS (OFFCUT BATCH STORE)
# ============================================================================

def log_endbit_batch(mo_no, endbit_desc, quantity, weight, endbit_id_num=None, company_id=None):
    """Logs a new endbit batch generated from an MO with explicit ID and company_id"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    url = f"{SUPABASE_URL}/rest/v1/endbits"
    eb_id = endbit_id_num or get_next_id("endbits")
    c_id = company_id or "PEPIPL"
    payload = {
        "id": eb_id,
        "company_id": c_id,
        "mo_no": mo_no,
        "endbit": endbit_desc,
        "quantity": float(quantity),
        "weight": float(weight)
    }
    ok, err, inserted = _safe_supabase_post(url, payload, timeout=10)
    return ok

def get_available_endbits(company_id=None):
    """Fetch all available endbit batches with stock > 0 scoped by company_id"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    url = f"{SUPABASE_URL}/rest/v1/endbits?quantity=gt.0&order=id.desc"
    return _safe_supabase_get(url, company_id=company_id)

# ============================================================================
# 7. ENDBIT_MO (CUTTING FROM ENDBITS)
# ============================================================================

def create_endbit_mo(data, company_id=None):
    """Create order cutting parts from an existing endbit batch with explicit ID and company_id"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return {"success": False, "error": "Database not configured"}
    _PART_CACHE.clear()
    _MRP_CACHE.clear()
    
    eb_mo_no = data.get("eb_mo_no") or f"EB-MO-{int(datetime.now().timestamp()) % 10000:04d}"
    raw_eb_id = data.get("endbit_id")
    try:
        endbit_id = int(raw_eb_id) if raw_eb_id is not None and str(raw_eb_id).strip().isdigit() else None
    except (ValueError, TypeError):
        endbit_id = None
    no_of_eb_sheets = float(data.get("no_of_eb_sheets") or 0)
    row_id = data.get("id") or get_next_id("endbit_mo")
    c_id = data.get("company_id") or company_id or "PEI2"

    record = {
        "id": row_id,
        "company_id": c_id,
        "eb_mo_no": eb_mo_no,
        "endbit_id": endbit_id,
        "endbit_code": data.get("endbit_code", ""),
        "no_of_eb_sheets": no_of_eb_sheets,
        "parts_produced": data.get("parts_produced") or [],
        "parts_qty": float(data.get("parts_qty") or 0),
        "scrap_weight": float(data.get("scrap_weight") or 0),
        "yield_pct": float(data.get("yield_pct") or 0),
        "current_stage": data.get("current_stage", "KRYSALIS"),
        "status": data.get("status", "PENDING"),
        "remarks": data.get("remarks", "")
    }

    url = f"{SUPABASE_URL}/rest/v1/endbit_mo"
    ok, err, inserted = _safe_supabase_post(url, record, timeout=10)
    if not ok:
        return {"success": False, "error": f"Failed to insert Endbit MO: {err}"}
        
    # Deduct quantity from endbits batch
    if endbit_id and no_of_eb_sheets > 0:
        get_eb_url = f"{SUPABASE_URL}/rest/v1/endbits?id=eq.{endbit_id}"
        eb_res = requests.get(get_eb_url, headers=_get_headers(), timeout=10)
        if eb_res.status_code == 200 and eb_res.json():
            cur_eb = eb_res.json()[0]
            new_eb_qty = max(0, float(cur_eb.get("quantity", 0)) - no_of_eb_sheets)
            requests.patch(
                get_eb_url, 
                headers=_get_headers(), 
                json={"quantity": new_eb_qty, "updated_at": datetime.utcnow().isoformat()}, 
                timeout=10
            )

    return {"success": True, "eb_mo_no": eb_mo_no, "data": inserted or record}
