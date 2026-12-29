import werkzeug
if not hasattr(werkzeug, '__version__'):
    try:
        import importlib.metadata
        werkzeug.__version__ = importlib.metadata.version('werkzeug')
    except Exception:
        werkzeug.__version__ = "3.1.3"

import os
import gzip
import json
import re
import time
from datetime import datetime
from flask import Flask, render_template, request, jsonify, send_from_directory, session, redirect, url_for

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "sheetlayout-super-secret-key-2026")


@app.after_request
def compress_response(response):
    """Gzip-compress JSON/text responses >= 1KB when supported by client."""
    try:
        if (
            response.status_code < 200
            or response.status_code >= 300
            or "Content-Encoding" in response.headers
            or "gzip" not in request.headers.get("Accept-Encoding", "").lower()
        ):
            return response
        ct = (response.content_type or "").lower()
        if not any(t in ct for t in ("application/json", "text/", "javascript")):
            return response
        if response.direct_passthrough:
            if request.path.startswith("/static/") and any(t in ct for t in ("javascript", "css")):
                response.direct_passthrough = False
            else:
                return response
        data = response.get_data()
        if len(data) < 1024:
            return response
        gz_data = gzip.compress(data, compresslevel=5)
        if len(gz_data) < len(data):
            response.set_data(gz_data)
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Vary"] = "Accept-Encoding"
            response.headers["Content-Length"] = str(len(gz_data))
    except Exception:
        pass
    return response

# Register Clean v2 Database & Workflow API Blueprint
from api_clean_v2 import api_v2_bp
import db_clean as clean_db
import user_db
app.register_blueprint(api_v2_bp)

# Load data store from Supabase database (with fallback to local data_store.json)
from db_supabase import load_data_store

DATA_STORE, DATA_SOURCE = load_data_store()

PARTS = DATA_STORE["parts"]
BASE_PARTS = DATA_STORE["base_parts"]
SAMPLES = DATA_STORE["samples"]
STATS = DATA_STORE["stats"]
ALL_RECORDS = DATA_STORE["records"]

from sheet_intelligence import SheetIntelligenceEngine
SHEET_AI = SheetIntelligenceEngine(DATA_STORE)
from cut_optimizer import CUT_OPTIMIZER_2D

print(f"[{DATA_SOURCE.upper()}] Loaded {len(PARTS)} unique parts, {len(BASE_PARTS)} base parts, {len(ALL_RECORDS)} records.")
print("Sheet Intelligence Engine initialized.")

def normalize_key(s):
    if not s: return ""
    return re.sub(r'[^a-zA-Z0-9]', '', str(s)).lower()

# Build fast normalized lookup tables
NORM_PARTS = {}
for p_no, p_data in PARTS.items():
    NORM_PARTS[normalize_key(p_no)] = p_no

NORM_BASE_PARTS = {}
for b_no, b_data in BASE_PARTS.items():
    NORM_BASE_PARTS[normalize_key(b_no)] = b_no


def find_parts_by_query(query):
    """Fuzzy / prefix / normalized search for part numbers"""
    q_clean = query.strip()
    q_norm = normalize_key(q_clean)
    if not q_norm:
        return []

    # 1. Exact match in PARTS
    if q_clean in PARTS:
        return [q_clean]
    
    # 2. Exact match in normalized parts
    if q_norm in NORM_PARTS:
        return [NORM_PARTS[q_norm]]
        
    # 3. Base part match
    if q_clean in BASE_PARTS:
        return BASE_PARTS[q_clean]["item_parts"]
    if q_norm in NORM_BASE_PARTS:
        b_key = NORM_BASE_PARTS[q_norm]
        return BASE_PARTS[b_key]["item_parts"]
        
    # 4. Prefix or substring match
    matches = []
    # Check if query matches base part
    for b_no, b_data in BASE_PARTS.items():
        if q_norm in normalize_key(b_no):
            matches.extend(b_data["item_parts"])
            
    # Check parts
    for p_no in PARTS:
        if q_norm in normalize_key(p_no) and p_no not in matches:
            matches.append(p_no)
            if len(matches) >= 15:
                break
                
    return matches[:15]


DEPARTMENT_CREDENTIALS = {
    "shearing": {
        "username": "shearing",
        "password": "shearing123",
        "name": "Shearing (Production) Team",
        "title": "Shearing Production Workspace",
        "badge": "Production Floor",
        "icon": "fa-industry",
        "role": "shearing",
        "desc": "Create Manufacturing Orders, select cutting layouts, verify stock constraints, and route for approvals."
    },
    "laser": {
        "username": "laser",
        "password": "laser123",
        "name": "Laser (Production) Team",
        "title": "Laser Cutting Workspace",
        "badge": "Laser Floor",
        "icon": "fa-bolt",
        "role": "laser",
        "desc": "Add parts by RM sheet and nesting layout, create Laser MOs without OptiCutter, and route to Purchase & ERP."
    },
    "krysalis": {
        "username": "krysalis",
        "password": "krysalis123",
        "name": "Consultants (Krysalis) Team",
        "title": "Consultants (Krysalis) Layout Review",
        "badge": "Design & Layout",
        "icon": "fa-compass-drafting",
        "role": "krysalis",
        "desc": "Review and verify non-standard layout documents, technical blank nesting, and cutting plan feasibility."
    },
    "purchase": {
        "username": "purchase",
        "password": "purchase123",
        "name": "Purchase Team",
        "title": "Purchase & Procurement Clearance",
        "badge": "Procurement",
        "icon": "fa-cart-shopping",
        "role": "purchase",
        "desc": "Review raw material coil stock shortages, material yields, steel grade pricing, and supplier clearances."
    },
    "erp": {
        "username": "erp",
        "password": "erp123",
        "name": "ERP Team",
        "title": "ERP Master Data & Release Gateway",
        "badge": "ERP Systems",
        "icon": "fa-network-wired",
        "role": "erp",
        "desc": "Final authorization and release of fast-tracked standard orders and purchase-cleared MOs to live ERP."
    }
}

# Multi-Client Registered Companies Directory
CLIENT_COMPANIES = {
    "PEPIPL": {
        "company_id": "PEPIPL",
        "branch_code": "PEPIPL",
        "company_name": "Praveen Engineering Products India Pvt. Ltd. (Unit 1)",
        "short_name": "Praveen Unit 1",
        "unit_name": "Unit 1 (Main Stores)",
        "logo_icon": "fa-industry",
        "branches": [
            {"code": "PEPIPL", "name": "Praveen Unit 1 (PEPIPL)"}
        ],
        "departments": DEPARTMENT_CREDENTIALS
    },
    "PEI2": {
        "company_id": "PEI2",
        "branch_code": "PEI2",
        "company_name": "Praveen Engineering Products India Pvt. Ltd. - Unit 2",
        "short_name": "Praveen Unit 2",
        "unit_name": "Unit 2 (Stores & Shearing)",
        "logo_icon": "fa-industry",
        "branches": [
            {"code": "PEI2", "name": "Praveen Unit 2 (PEI2)"}
        ],
        "departments": DEPARTMENT_CREDENTIALS
    },
    "DEMO": {
        "company_id": "DEMO",
        "branch_code": "DEMO-U1",
        "company_name": "Demo Engineering Industries Ltd.",
        "short_name": "Demo Client",
        "logo_icon": "fa-building",
        "branches": [
            {"code": "DEMO-U1", "name": "Plant 1 (Main Works)"}
        ],
        "departments": {
            "shearing": {
                **DEPARTMENT_CREDENTIALS["shearing"],
                "password": "demo123"
            },
            "laser": {
                **DEPARTMENT_CREDENTIALS["laser"],
                "password": "demo123"
            },
            "krysalis": {
                **DEPARTMENT_CREDENTIALS["krysalis"],
                "password": "demo123"
            },
            "purchase": {
                **DEPARTMENT_CREDENTIALS["purchase"],
                "password": "demo123"
            },
            "erp": {
                **DEPARTMENT_CREDENTIALS["erp"],
                "password": "demo123"
            }
        }
    }
}


@app.before_request
def enforce_authentication():
    """Require valid authenticated session for all protected pages and API endpoints."""
    path = request.path or "/"
    if path in ("/", "/login", "/logout") or path.startswith("/static/"):
        return None
    role = session.get("role")
    if not role or role not in DEPARTMENT_CREDENTIALS:
        if path.startswith("/api/"):
            return jsonify({"error": "Authentication required. Please log in."}), 401
        return redirect(url_for("login"))
    return None


@app.after_request
def add_cache_headers(response):
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.route("/")
def index():
    """First, user must login; otherwise redirect to role workspace"""
    role = session.get("role")
    if not role or role not in DEPARTMENT_CREDENTIALS:
        return redirect(url_for("login"))
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Multi-Client Department Login: Company ID, Department (1 in 4), and Password"""
    error = None
    if request.method == "POST":
        req_data = request.json if request.is_json else request.form
        raw_company = (req_data.get("company_id") or "PEPIPL").strip().upper()
        
        # Support aliases for Praveen Engineers Unit 1 & Unit 2
        if raw_company in ("PEPIPL", "UNIT1", "UNIT-1", "U1", "PRAVEEN1", "PRAVEEN", "PRAVEEN ENGINEERS"):
            company_id = "PEPIPL"
        elif raw_company in ("PEI2", "PEPIPL2", "UNIT2", "UNIT-2", "U2", "PRAVEEN2"):
            company_id = "PEI2"
        elif raw_company == "DEMO":
            company_id = "DEMO"
        else:
            company_id = raw_company

        department = (req_data.get("department") or req_data.get("role") or req_data.get("username") or "shearing").strip().lower()
        password = (req_data.get("password") or "").strip()

        if company_id not in CLIENT_COMPANIES or department not in DEPARTMENT_CREDENTIALS:
            error = "Invalid Company ID, Department, or Password."
        else:
            # Authenticate against Supabase public.app_users database table (with local fallback)
            is_valid, user_rec = user_db.verify_user(company_id, department, password)
            
            if is_valid and user_rec:
                company = CLIENT_COMPANIES[company_id]
                branch_code = user_rec.get("branch_code") or company.get("branch_code", company_id)
                session["company_id"] = company["company_id"]
                session["branch_code"] = branch_code
                session["company_name"] = company["company_name"]
                session["company_short"] = company.get("short_name", company["company_id"])
                session["role"] = department
                session["user_name"] = user_rec.get("display_name") or company["departments"][department]["name"]
                
                if request.is_json:
                    return jsonify({
                        "success": True,
                        "redirect": url_for("dashboard"),
                        "company_id": company_id,
                        "branch_code": branch_code,
                        "company_name": company["company_name"],
                        "role": department
                    })
                return redirect(url_for("dashboard"))
            else:
                error = "Invalid Company ID, Department, or Password."

        if request.is_json and error:
            return jsonify({"success": False, "error": error}), 401

    if session.get("role") in DEPARTMENT_CREDENTIALS:
        return redirect(url_for("dashboard"))

    return render_template(
        "login.html",
        departments=DEPARTMENT_CREDENTIALS,
        error=error
    )


@app.route("/logout")
def logout():
    """Sign out of current department & company"""
    session.clear()
    return redirect(url_for("login"))


@app.route("/api/user/set-password", methods=["POST"])
def api_set_password():
    """
    Sets or updates a department password in the database (public.app_users)
    and synchronizes the local fallback store.
    """
    data = request.json or request.form or {}
    company_id = (data.get("company_id") or session.get("company_id") or "").strip().upper()
    department = (data.get("department") or session.get("role") or "").strip().lower()
    new_password = (data.get("new_password") or data.get("password") or "").strip()

    if not company_id or not department or not new_password:
        return jsonify({"success": False, "error": "Company ID, Department, and New Password are required."}), 400

    if len(new_password) < 4:
        return jsonify({"success": False, "error": "Password must be at least 4 characters long."}), 400

    ok, msg = user_db.set_user_password(company_id, department, new_password)
    if ok:
        return jsonify({
            "success": True,
            "message": msg,
            "company_id": company_id,
            "department": department
        })
    return jsonify({"success": False, "error": msg}), 400


@app.route("/api/user/list", methods=["GET"])
def api_list_users():
    """List users for the active company with passwords masked"""
    company_id = request.args.get("company_id") or session.get("company_id")
    users = user_db.list_users(company_id=company_id)
    return jsonify({"success": True, "users": users})


@app.route("/dashboard")
@app.route("/mo")
@app.route("/mo_portal")
@app.route("/mo-portal")
def dashboard():
    """Role-based Workspace with Floating Chatbot in bottom-right corner"""
    role = session.get("role")
    if not role or role not in DEPARTMENT_CREDENTIALS:
        return redirect(url_for("login"))

    company_id = session.get("company_id", "PEPIPL")
    company = CLIENT_COMPANIES.get(company_id, CLIENT_COMPANIES["PEPIPL"])
    branch_code = session.get("branch_code", company.get("branch_code", company_id))
    user_info = company["departments"].get(role, DEPARTMENT_CREDENTIALS[role])

    return render_template(
        "mo_portal.html",
        current_role=role,
        current_company_id=company_id,
        current_branch_code=branch_code,
        current_company_name=company.get("company_name", "Praveen Engineering"),
        current_company_short=company.get("short_name", company_id),
        company=company,
        user_info=user_info,
        roles=ROLES,
        stats=STATS,
        samples=SAMPLES
    )


@app.route("/chat-full")
def chat_full():
    """Full-screen Chatbot canvas view"""
    return render_template("index.html", stats=STATS, samples=SAMPLES)


@app.route("/api/stats")
def get_stats():
    return jsonify(STATS)


@app.route("/api/samples")
def get_samples():
    return jsonify(SAMPLES)


@app.route("/api/search")
def search_parts():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify([])

    results = []
    seen_part_nos = set()

    def extract_base_part(p_str):
        if not p_str:
            return ""
        pts = re.split(r'[-_\s]*ITEM[-_\s]*', str(p_str), flags=re.IGNORECASE)
        return pts[0].strip() if pts else str(p_str).split(" - ")[0].strip()

    # 1. Prioritize clean 7-table Supabase DB
    if clean_db.SUPABASE_URL and clean_db.SUPABASE_KEY:
        try:
            company_id = request.args.get("company_id") or request.args.get("branch") or session.get("company_id") or "PEPIPL"
            db_parts = clean_db.search_parts(query=q, limit=20, company_id=company_id)
            for p in (db_parts or []):
                p_no = p.get("part_no")
                if not p_no:
                    continue
                p_norm = re.sub(r'[^A-Z0-9]', '', p_no.upper())
                if p_norm in seen_part_nos or p_no in seen_part_nos:
                    continue
                seen_part_nos.add(p_no)
                seen_part_nos.add(p_norm)
                results.append({
                    "part_no": p_no,
                    "base_part": extract_base_part(p_no),
                    "part_desc": p.get("part_desc") or "",
                    "grade": p.get("grade") or "",
                    "thickness": p.get("thickness", ""),
                    "length": p.get("length", ""),
                    "width": p.get("width", ""),
                    "offtake": p.get("offtake", 1),
                    "strip_per_blank_qty": p.get("strip_per_blank_qty", 1),
                    "rm_count": 1,
                    "standardized_rm": p.get("standard_rm")
                })
        except Exception as e:
            print("clean_db.search_parts error:", e)

    # 2. Complement with engineering CAD layouts from PARTS & ALL_RECORDS (PEPIPL only; PEI2 uses Supabase parts)
    req_cid = (request.args.get("company_id") or request.args.get("branch") or session.get("company_id") or "PEPIPL").strip().upper()
    if req_cid == "PEPI2":
        req_cid = "PEI2"
    if req_cid == "PEI2":
        return jsonify(results)

    q_norm = normalize_key(q)
    q_clean = re.sub(r'[^A-Z0-9]', '', q.upper())
    q_variants = {q_norm, q_clean}
    if "0" in q_clean:
        q_variants.add(q_clean.replace("0", "O"))
    if "O" in q_clean:
        q_variants.add(q_clean.replace("O", "0"))

    for p_no, p_data in PARTS.items():
        if len(results) >= 30:
            break
        p_no_norm = normalize_key(p_no)
        p_no_clean = re.sub(r'[^A-Z0-9]', '', p_no.upper())
        matches = any(v and (v in p_no_norm or v in p_no_clean or p_no_norm in v or p_no_clean in v) for v in q_variants)
        if matches:
            if p_no not in seen_part_nos and p_no_clean not in seen_part_nos:
                seen_part_nos.add(p_no)
                seen_part_nos.add(p_no_clean)
                records = p_data.get("records", [])
                r0 = records[0] if records else {}
                p1 = r0.get("part1") or {}
                bs = p1.get("blank_size") or {}
                results.append({
                    "part_no": p_no,
                    "base_part": p_data.get("base_part") or extract_base_part(p_no),
                    "part_desc": r0.get("part_desc") or f"{p_no} (Standard CAD Layout)",
                    "grade": r0.get("grade") or "",
                    "thickness": bs.get("thickness") or r0.get("thickness", ""),
                    "length": bs.get("length") or r0.get("length", ""),
                    "width": bs.get("width") or r0.get("width", ""),
                    "offtake": p1.get("blank_qty") or r0.get("blank_qty", 1),
                    "strip_per_blank_qty": p1.get("strip_qty") or r0.get("strip_qty", 1),
                    "rm_count": len(records),
                    "standardized_rm": next((r["rm_erp"] for r in records if "standardized" in str(r.get("status", "")).lower()), records[0]["rm_erp"] if records else None)
                })

    return jsonify(results)


@app.route("/api/layouts/search")
def search_all_layouts():
    """Search across all available layout records by RM code, cutting plan, layout name, or part number"""
    q = request.args.get("q", "").strip().lower()
    results = []
    seen = set()

    for r in ALL_RECORDS:
        key = (r.get("cutting_plan") or "") + "_" + (r.get("rm_erp") or "") + "_" + (r.get("part_no") or "")
        if key in seen:
            continue
        
        if not q:
            seen.add(key)
            results.append(r)
            if len(results) >= 40:
                break
        else:
            searchable = f"{r.get('rm_erp', '')} {r.get('cutting_plan', '')} {r.get('layout_name', '')} {r.get('part_no', '')} {r.get('base_part', '')} {r.get('grade', '')}".lower()
            if q in searchable:
                seen.add(key)
                results.append(r)
                if len(results) >= 40:
                    break

    return jsonify(results)


def get_layout_records_for(part_name):
    """
    Look up standardized engineering CAD layout records (with part1, part2, part3, part4) from layout_records / PARTS.
    Supports both formatted names (e.g. 'MBA01221 - Item 2') and unformatted/ERP codes (e.g. 'MBA01221ITEM02').
    """
    if not part_name:
        return []
    if part_name in PARTS:
        return PARTS[part_name].get("records", [])
    
    # Normalize alphanumeric with item padding/unpadding
    nq = re.sub(r'[^a-zA-Z0-9]', '', str(part_name)).upper()
    nq_canonical = re.sub(r'ITEM0*(\d+)', r'ITEM\1', nq)
    
    for p_no, p_data in PARTS.items():
        pk = re.sub(r'[^a-zA-Z0-9]', '', str(p_no)).upper()
        pk_canonical = re.sub(r'ITEM0*(\d+)', r'ITEM\1', pk)
        if nq_canonical == pk_canonical or nq == pk:
            return p_data.get("records", [])

    return []


def rm_spec_matches_dim(dim_str, rm):
    """Check if an RM sheet record matches layout dimension string (e.g. 7.8*2500*1500 vs BSK-7.8-2500-1500)"""
    nums1 = re.findall(r'\d+(?:\.\d+)?', str(dim_str))
    nums2 = re.findall(r'\d+(?:\.\d+)?', str(rm.get("rm_code", "")))
    if nums1 and nums2 and [float(x) for x in nums1] == [float(x) for x in nums2]:
        return True
    try:
        t = float(rm.get("thickness", 0))
        l = float(rm.get("length", 0))
        w = float(rm.get("width", 0))
        if nums1 and len(nums1) >= 3:
            fn = [float(x) for x in nums1[:3]]
            if fn[0] == t and ((fn[1] == l and fn[2] == w) or (fn[1] == w and fn[2] == l)):
                return True
    except Exception:
        pass
    return False


@app.route("/api/part/<path:part_no>")
def get_part_details(part_no):
    part_clean = part_no.strip()
    company_id = request.args.get("company_id") or request.args.get("branch") or session.get("company_id") or "PEPIPL"
    branch = request.args.get("branch") or company_id

    # 1. Prioritize clean 7-table Supabase DB
    cid_norm = str(company_id).strip().upper()
    if cid_norm == "PEPI2":
        cid_norm = "PEI2"
    try:
        db_part = clean_db.get_part(part_clean, company_id=cid_norm)
        if not db_part:
            clean_alnum = re.sub(r'[^A-Z0-9]', '', part_clean.upper())
            if clean_alnum:
                cands = clean_db.search_parts(clean_alnum, limit=10, company_id=cid_norm) or []
                for cand in cands:
                    cand_alnum = re.sub(r'[^A-Z0-9]', '', str(cand.get("part_no") or "").upper())
                    if cand_alnum == clean_alnum:
                        db_part = cand
                        break

        if db_part:
            import concurrent.futures
            target_part_no = db_part.get("part_no") or part_clean
            clean_base_tmp = re.split(r'[-_\s]*ITEM[-_\s]*', str(db_part.get("part_no", "")), flags=re.IGNORECASE)[0].strip() or str(db_part.get("part_no", "")).split(" - ")[0].strip()

            def _fetch_rms():
                return clean_db.get_rms_by_spec(grade=db_part.get("grade"), thickness=db_part.get("thickness"), branch=branch, company_id=cid_norm)

            def _fetch_mrp():
                return clean_db.get_mrp_for_part(target_part_no, company_id=cid_norm) or clean_db.get_mrp_for_part(part_clean, company_id=cid_norm) or {}

            def _fetch_wip():
                try:
                    from tara_erp_client import tara_erp_client
                    return tara_erp_client.get_wip_stock_for_item(target_part_no, branch_code=branch)
                except Exception:
                    return {"wip_stock": 0.0, "categories": []}

            def _fetch_ryg():
                if str(branch or cid_norm or "PEPIPL").upper() != "PEPIPL":
                    return None
                try:
                    from fg_reorder_service import fg_reorder_service
                    return fg_reorder_service.get_fg_ryg_status_for_part(target_part_no or clean_base_tmp)
                except Exception:
                    return None

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                f_rms = pool.submit(_fetch_rms)
                f_mrp = pool.submit(_fetch_mrp)
                f_wip = pool.submit(_fetch_wip)
                f_ryg = pool.submit(_fetch_ryg)
                matching_rms = f_rms.result()
                mrp_rec = f_mrp.result()
                wip_res = f_wip.result()
                fg_ryg_val = f_ryg.result()

            if not mrp_rec or not mrp_rec.get("monthly_schedule"):
                try:
                    erp_mrp = ERP_STOCK_SERVICE.get_mrp_monthly_schedule(target_part_no) or ERP_STOCK_SERVICE.get_mrp_monthly_schedule(part_clean)
                    if erp_mrp:
                        chosen = erp_mrp[0] if isinstance(erp_mrp, list) else erp_mrp
                        ms = chosen.get("monthly_schedule") or chosen
                        sched = float(ms.get("monthly_total") or ms.get("schedule_qty") or chosen.get("schedule_qty") or chosen.get("total_qty") or 0)
                        stk = float(ms.get("fg_pc_stock") or chosen.get("inhouse_erp_qty") or chosen.get("current_stock") or 0)
                        mo_prod = clean_db.get_produced_qty_from_app_mo(target_part_no, company_id=cid_norm)
                        eff_stk = stk + mo_prod
                        mrp_rec = {
                            "monthly_schedule": int(sched),
                            "initial_stock": int(stk),
                            "current_stock": int(eff_stk),
                            "app_mo_produced": int(mo_prod),
                            "qty_to_produce": max(0, int(sched - eff_stk))
                        }
                except Exception as e:
                    pass
            
            # Check if this part has engineering CAD layout records in layout_records / PARTS (PEPIPL only)
            records = []
            layout_recs = [] if cid_norm == "PEI2" else (get_layout_records_for(part_clean) or get_layout_records_for(target_part_no))
            for lr in layout_recs:
                lr_copy = dict(lr)
                # Match available stock from matching_rms if available
                rm_dim = lr.get("rm_erp", "")
                rm_match = next((rm for rm in matching_rms if rm_spec_matches_dim(rm_dim, rm)), None)
                if rm_match:
                    lr_copy["available_sheets"] = rm_match.get("available_sheets", 0)
                    lr_copy["weight_per_sheet"] = rm_match.get("weight_per_sheet", 0)
                    if not lr_copy.get("grade"):
                        lr_copy["grade"] = rm_match.get("grade")
                p1_rec = lr_copy.get("part1") or {}
                p1_blanks = p1_rec.get("blank_qty") or p1_rec.get("total_blank_qty_sheet")
                if p1_blanks and not lr_copy.get("blank_qty"):
                    lr_copy["blank_qty"] = p1_blanks
                if p1_rec.get("strip_qty") and not lr_copy.get("strip_qty"):
                    lr_copy["strip_qty"] = p1_rec.get("strip_qty")
                records.append(lr_copy)

            # If no layout records found from layout_records (e.g. custom parts), construct from matching_rms
            clean_base = re.split(r'[-_\s]*ITEM[-_\s]*', str(db_part.get("part_no", "")), flags=re.IGNORECASE)[0].strip()
            if not clean_base:
                clean_base = str(db_part.get("part_no", "")).split(" - ")[0].strip()

            if not records:
                for rm in matching_rms:
                    rm_grade = rm.get("grade") or db_part.get("grade") or "YS"
                    rm_thk = rm.get("thickness") if rm.get("thickness") is not None else db_part.get("thickness")
                    rm_len = rm.get("length") if rm.get("length") is not None else 2500.0
                    rm_wid = rm.get("width") if rm.get("width") is not None else 1250.0
                    records.append({
                        "rm_erp": rm.get("rm_code"),
                        "grade": rm_grade,
                        "thickness": rm_thk,
                        "length": rm_len,
                        "width": rm_wid,
                        "sheet_size": f"{rm_thk}*{rm_len}*{rm_wid}",
                        "available_sheets": rm.get("available_sheets", 0),
                        "weight_per_sheet": rm.get("weight_per_sheet", 0),
                        "status": "Standardized" if rm.get("rm_code") == db_part.get("standard_rm") else "Active RM Store",
                        "part_no": db_part.get("part_no"),
                        "base_part": clean_base,
                        "strip_qty": db_part.get("strip_per_blank_qty", 1),
                        "blank_qty": db_part.get("offtake", 1),
                        "part1": {
                            "part_no": db_part.get("part_no"),
                            "cut_blank": f"{db_part.get('thickness')}*{db_part.get('length')}*{db_part.get('width')}",
                            "blank_qty": db_part.get("offtake", 1),
                            "strip_qty": db_part.get("strip_per_blank_qty", 1),
                            "strip_per_blank_qty": db_part.get("strip_per_blank_qty", 1),
                            "blank_size": {
                                "thickness": db_part.get("thickness"),
                                "length": db_part.get("length"),
                                "width": db_part.get("width")
                            }
                        },
                        "per_sheet": {
                            "yield_pct": None
                        }
                    })
            wip_stock_val = wip_res.get("wip_stock", 0.0) if isinstance(wip_res, dict) else 0.0
            wip_cats = wip_res.get("categories", []) if isinstance(wip_res, dict) else []

            return jsonify({
                "base_part": clean_base,
                "part_no": db_part.get("part_no"),
                "part_desc": db_part.get("part_desc") or "",
                "grade": db_part.get("grade"),
                "thickness": db_part.get("thickness"),
                "length": db_part.get("length"),
                "width": db_part.get("width"),
                "strip_per_blank_qty": db_part.get("strip_per_blank_qty", 1),
                "standard_rm": db_part.get("standard_rm"),
                "offtake": db_part.get("offtake", 1),
                "records": records,
                "matching_rms": matching_rms,
                "wip_stock": wip_stock_val,
                "wip_categories": wip_cats,
                "fg_ryg": fg_ryg_val,
                "mrp": {
                    "monthly_schedule": mrp_rec.get("monthly_schedule", 0),
                    "initial_stock": mrp_rec.get("initial_stock", mrp_rec.get("current_stock", 0)),
                    "excel_mo_produced": mrp_rec.get("excel_mo_produced", mrp_rec.get("sheet_mo_produced", 0)),
                    "app_mo_produced": mrp_rec.get("app_mo_produced", 0),
                    "mo_produced": mrp_rec.get("mo_produced", 0),
                    "current_stock": mrp_rec.get("current_stock", 0),
                    "base_qty_to_produce": mrp_rec.get("base_qty_to_produce", mrp_rec.get("qty_to_produce", 0)),
                    "qty_to_produce": mrp_rec.get("qty_to_produce", 0),
                    "balance_to_produce": mrp_rec.get("balance_to_produce", 0),
                    "wip_stock": wip_stock_val,
                    "wip_categories": wip_cats
                }
            })
    except Exception as e:
        print("clean_db.get_part error:", e)

    # Fallback to local store
    target_part_data = None
    if part_clean in PARTS:
        target_part_data = dict(PARTS[part_clean])
    else:
        q_norm = normalize_key(part_clean)
        if q_norm in NORM_PARTS:
            target_part_data = dict(PARTS[NORM_PARTS[q_norm]])
        else:
            matches = find_parts_by_query(part_clean)
            if matches and matches[0] in PARTS:
                target_part_data = dict(PARTS[matches[0]])
            else:
                recs = get_layout_records_for(part_clean)
                if recs:
                    for p_no, p_data in PARTS.items():
                        if p_data.get("records") == recs:
                            target_part_data = dict(p_data)
                            target_part_data["part_no"] = p_no
                            break

    if target_part_data:
        mrp_rec = clean_db.get_mrp_for_part(part_clean)
        if mrp_rec:
            target_part_data["mrp"] = {
                "monthly_schedule": mrp_rec.get("monthly_schedule", 0),
                "current_stock": mrp_rec.get("current_stock", 0),
                "qty_to_produce": mrp_rec.get("qty_to_produce", 0)
            }
        else:
            try:
                erp_mrp = ERP_STOCK_SERVICE.get_mrp_monthly_schedule(part_clean) or []
                if erp_mrp:
                    chosen = erp_mrp[0] if isinstance(erp_mrp, list) else erp_mrp
                    ms = chosen.get("monthly_schedule") or chosen
                    sched = float(ms.get("monthly_total") or ms.get("schedule_qty") or chosen.get("schedule_qty") or chosen.get("total_qty") or 0)
                    stk = float(ms.get("fg_pc_stock") or chosen.get("inhouse_erp_qty") or chosen.get("current_stock") or 0)
                    target_part_data["mrp"] = {
                        "monthly_schedule": int(sched),
                        "current_stock": int(stk),
                        "qty_to_produce": max(0, int(sched - stk))
                    }
                else:
                    target_part_data["mrp"] = {"monthly_schedule": 0, "current_stock": 0, "qty_to_produce": 0}
            except Exception:
                target_part_data["mrp"] = {"monthly_schedule": 0, "current_stock": 0, "qty_to_produce": 0}
        try:
            from tara_erp_client import tara_erp_client
            wip_res = tara_erp_client.get_wip_stock_for_item(part_clean, branch_code=branch)
            target_part_data["wip_stock"] = wip_res.get("wip_stock", 0.0)
            target_part_data["wip_categories"] = wip_res.get("categories", [])
            target_part_data["mrp"]["wip_stock"] = wip_res.get("wip_stock", 0.0)
            target_part_data["mrp"]["wip_categories"] = wip_res.get("categories", [])
        except Exception:
            pass
        if str(branch or "PEPIPL").upper() == "PEPIPL":
            try:
                from fg_reorder_service import fg_reorder_service
                target_part_data["fg_ryg"] = fg_reorder_service.get_fg_ryg_status_for_part(part_clean)
            except Exception:
                target_part_data["fg_ryg"] = None
        return jsonify(target_part_data)
        
    return jsonify({"error": "Part not found"}), 404


@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.json or {}
    message = (data.get("message") or "").strip()
    current_part = data.get("current_part")
    current_rm = data.get("current_rm")
    history = data.get("history") or []

    if not message:
        return jsonify({
            "reply": "Please enter a Part Number (e.g. `MBA01008 - Item 1`), ask for **Monthly Yield**, **Highest Scrap Weight**, **Remaining Scrap**, or request a **Cutting Plan**.",
            "type": "help",
            "actions": [
                {"label": "Monthly Yield Analysis", "value": "monthly yield"},
                {"label": "Highest Scrap Weight", "value": "most scrap weight"},
                {"label": "Monthly Scrap Report", "value": "this month scrap generated"},
                {"label": "Cutting Plan: MBA01010", "value": "cutting plan for MBA01010"}
            ]
        })

    # 0a. End-Bit Capacity Agent (Calculates pro-rata parts from selected endbits without exceeding endbit size)
    eb_capacity_resp = ENDBIT_CAPACITY_AGENT.handle_natural_language_query(message)
    if eb_capacity_resp:
        return jsonify(eb_capacity_resp)

    # 0b. Production Planner Agent (Monthly Yield, Most Scrap Weight, Monthly Scrap, Cutting & Production Plans with Memory)
    planner_resp = PRODUCTION_PLANNER_AGENT.handle_user_prompt(message, history=history, current_part=current_part, current_rm=current_rm)
    if planner_resp:
        return jsonify(planner_resp)

    msg_lower = message.lower()
    
    # 1. Check if user is asking for layout of a specific RM ERP code or current part
    layout_trigger_words = ["layout", "fetch layout", "show layout", "diagram", "blueprint", "image", "drawing"]
    is_layout_request = any(word in msg_lower for word in layout_trigger_words)
    
    # Check if an RM ERP code is directly mentioned in message (e.g. 4.8*2350*1500)
    rm_match = re.search(r'(\d+(?:\.\d+)?\s*\*\s*\d+(?:\.\d+)?\s*\*\s*\d+(?:\.\d+)?)', message)
    target_rm = rm_match.group(1).replace(" ", "") if rm_match else None

    # Case A: User selected an RM ERP code or explicitly requested layout for current part
    if (is_layout_request or target_rm) and current_part and current_part in PARTS:
        records = PARTS[current_part]["records"]
        target_rec = None
        
        if target_rm:
            # find record with this rm
            for r in records:
                if r["rm_erp"] and normalize_key(target_rm) in normalize_key(r["rm_erp"]):
                    target_rec = r
                    break
        elif "2nd" in msg_lower:
            target_rec = next((r for r in records if "2nd" in r["status"].lower()), None)
        elif "non" in msg_lower:
            target_rec = next((r for r in records if "non" in r["status"].lower()), None)
        else:
            # Default to standardized or first with image
            target_rec = next((r for r in records if "standardized" in r["status"].lower() and r["image_url"]), None)
            if not target_rec:
                target_rec = next((r for r in records if r["image_url"]), records[0])

        if target_rec:
            is_second = "2nd" in target_rec.get("status", "").lower()
            plan_title = "Standardized Layout Plan - 2" if is_second else "Standardized Layout Plan - 1"
            reply_text = f"Here is the standardized engineering print sheet for **{current_part}** ({plan_title}) with RM ERP Code `{target_rec['rm_erp']}`."
            
            # Comparison records (all records for this part)
            comp_records = [r for r in records]
            
            return jsonify({
                "reply": reply_text,
                "type": "print_sheet",
                "plan_title": plan_title,
                "part_no": current_part,
                "record": target_rec,
                "comparison_records": comp_records,
                "all_rm_codes": [r["rm_erp"] for r in records if r["rm_erp"]],
                "actions": [
                    {"label": f"Switch to {r['rm_erp']} ({r.get('grade') or 'YS'} - {r['status']})", "action": "fetch_layout", "value": r["rm_erp"]}
                    for r in records if r != target_rec and r["rm_erp"]
                ]
            })

    # Case A.2: Check for ERP Intelligence / MO Report / Stock / MRP Queries
    is_mo_history_query = any(k in msg_lower for k in ["previous mo", "past mo", "mo history", "mo report", "mos created", "earlier mo"])
    is_rm_stock_query = any(k in msg_lower for k in ["rm stock", "main store", "raw material stock", "opening stock of rm", "rm opening"])
    is_part_stock_query = any(k in msg_lower for k in ["parts opening", "parts stock", "fg stock", "wip stock", "opening stock for part", "fg & wip"])
    is_mrp_query = any(k in msg_lower for k in ["monthly schedule", "mrp schedule", "sales schedule", "schedule from mrp", "schedule for the part"])
    is_clearance_query = any(k in msg_lower for k in ["clearance", "stock check", "can we shear", "inventory check"])

    if is_mo_history_query or is_rm_stock_query or is_part_stock_query or is_mrp_query or is_clearance_query:
        # Detect part or rm code from query or current context
        detected_parts = SHEET_AI.extract_part_numbers(message) or find_parts_by_query(message)
        if not detected_parts:
            for t in re.findall(r'[a-zA-Z0-9_-]{4,}', message):
                tk = normalize_key(t)
                if tk in ERP_STOCK_SERVICE.previous_mos or tk in ERP_STOCK_SERVICE.parts_stock or tk in ERP_STOCK_SERVICE.mrp_schedule:
                    detected_parts.append(t)
                    break

        query_part = detected_parts[0] if detected_parts else current_part
        query_rm = target_rm or current_rm
        if not query_rm:
            for t in re.findall(r'[a-zA-Z0-9_.*-]{4,}', message):
                tk = normalize_key(t)
                if tk in ERP_STOCK_SERVICE.rm_stock or tk in ERP_STOCK_SERVICE.previous_mos_by_rm:
                    query_rm = t
                    break

        # If previous MO history requested
        if is_mo_history_query and (query_part or query_rm):
            mos = ERP_STOCK_SERVICE.get_previous_mos(query_part or "", rm_code=query_rm)
            if mos:
                mo_rows = []
                for m in mos[:6]:
                    mo_rows.append(f"• **MO Doc #{m['mo_doc_no']}** | Date: `{m.get('doc_date') or '-'}` | Status: `{m.get('status')}` | Sheets: **{m.get('no_of_sheets') or '-'}** | Plan: `{m.get('cutting_plan_no') or '-'}` | Parent: `{m.get('parent_code') or '-'}`")
                reply = f"Found **{len(mos)} previous Manufacturing Order(s)** in ERP for **{query_part or query_rm}**:\n\n" + "\n".join(mo_rows)
                if len(mos) > 6:
                    reply += f"\n\n*(Showing top 6 of {len(mos)} previous orders)*"
                return jsonify({
                    "reply": reply,
                    "type": "erp_intelligence",
                    "part_no": query_part,
                    "records": mos
                })
            else:
                return jsonify({
                    "reply": f"No previous MO records found in ERP MO Report for **{query_part or query_rm}**.",
                    "type": "info"
                })

        # If RM stock query
        if is_rm_stock_query and (query_rm or query_part):
            rm_code_to_check = query_rm
            if not rm_code_to_check and query_part and query_part in PARTS:
                recs = PARTS[query_part]["records"]
                if recs:
                    rm_code_to_check = recs[0].get("rm_erp")
            
            rm_data = ERP_STOCK_SERVICE.get_rm_opening_stock(rm_code_to_check or "")
            if rm_data:
                wt_val = rm_data.get('total_weight')
                wt_str = f"{float(wt_val):,.1f} kg" if wt_val else "-"
                price_str = f"₹{rm_data.get('last_po_price')}" if rm_data.get('last_po_price') else "N/A"
                reply = (
                    f"📦 **RM Opening Stock (Main Store)** for `{rm_data.get('item_code')}`:\n\n"
                    f"• **Onhand Stock:** **{rm_data.get('onhand_stock')} Sheets**\n"
                    f"• **Total Weight:** {wt_str}\n"
                    f"• **Description:** {rm_data.get('item_desc')}\n"
                    f"• **Last PO Price:** {price_str}\n"
                    f"• **UOM:** {rm_data.get('uom', 'NOS')}"
                )
                return jsonify({"reply": reply, "type": "erp_intelligence", "data": rm_data})
            else:
                return jsonify({"reply": f"No RM stock record found in Main Store for `{rm_code_to_check}`.", "type": "info"})

        # If parts stock (FG & WIP) query
        if is_part_stock_query and query_part:
            fg_items = ERP_STOCK_SERVICE.get_parts_opening_stock(query_part)
            if fg_items:
                total_qty = sum(it.get("onhand_stock", 0) for it in fg_items)
                item_lines = [f"• **{it['item_code']}** ({it.get('category', 'Stock')}): **{it.get('onhand_stock', 0)} Nos**" for it in fg_items[:5]]
                reply = f"🏭 **Parts Opening Stock (002 - FG & WIP)** for **{query_part}**:\n\n• **Total Onhand:** **{total_qty} Nos** across {len(fg_items)} item(s)\n" + "\n".join(item_lines)
                return jsonify({"reply": reply, "type": "erp_intelligence", "items": fg_items})
            else:
                return jsonify({"reply": f"No opening stock records found in 002 - FG & WIP for **{query_part}**.", "type": "info"})

        # If MRP monthly schedule query
        if is_mrp_query and query_part:
            mrp_data = ERP_STOCK_SERVICE.get_mrp_monthly_schedule(query_part)
            if mrp_data:
                first = mrp_data[0]
                tot = first.get("total_qty") or first.get("schedule_qty") or 0
                sched = first.get("schedule_qty") or 0
                offtake = first.get("offtake") or 1.0
                bal = first.get("balance_qty") or 0
                inhouse = first.get("inhouse_erp_qty") or 0
                child_p = first.get("child_part") or "Child Item"
                sheet = first.get("existing_sheet_used") or "-"
                reply = (
                    f"📅 **MRP Planning Schedule (RM Sheet BOM)** for **{query_part}**:\n\n"
                    f"• **Child Item:** **{child_p}** (Off-take: **{offtake}**)\n"
                    f"• **Child MRP Required Target:** **{int(tot):,} Nos**\n"
                    f"• **Parent Schedule Quantity:** {int(sched):,} Nos\n"
                    f"• **Inhouse ERP Stock:** {int(inhouse):,} Nos\n"
                    f"• **Balance for Planning:** **{int(bal):,} Nos**\n"
                    f"• **Sheet Assigned:** `{sheet}`"
                )
                return jsonify({"reply": reply, "type": "erp_intelligence", "mrp": mrp_data})
            else:
                return jsonify({"reply": f"No active schedule found in MRP RM Sheet BOM for **{query_part}**.", "type": "info"})

        # Comprehensive Clearance Query
        if query_part:
            intel = ERP_STOCK_SERVICE.get_part_comprehensive_intelligence(query_part, rm_code=query_rm)
            onhand_rm = intel["rm_opening_stock"].get("onhand_stock", 0) if intel["rm_opening_stock"] else 0
            fg_tot = intel["parts_opening_stock"]["total_onhand_qty"]
            mrp_tot = intel["mrp_schedule"]["monthly_total"] or "-"
            prev_mo_cnt = intel["previous_mos"]["total_found"]
            reply = (
                f"📊 **Complete ERP & Inventory Clearance Intelligence** for **{query_part}**:\n\n"
                f"1. **RM Opening Stock (Main Store):** **{onhand_rm} Sheets** onhand\n"
                f"2. **Parts Opening Stock (002 FG & WIP):** **{fg_tot} Nos** available\n"
                f"3. **Monthly MRP Schedule:** **{mrp_tot} Nos**\n"
                f"4. **Previous MOs Created:** **{prev_mo_cnt} past MO records** logged in ERP MO Report\n"
            )
            return jsonify({"reply": reply, "type": "erp_intelligence", "intel": intel})

    # Case B: Questions & Analytical Inquiries about Sheet Data
    question_triggers = [
        "what", "how", "which", "why", "who", "when", "where",
        "yield", "grade", "steel", "sheet", "summary", "overview", "stat", "stats",
        "best", "highest", "lowest", "max", "min", "top", "compare", "comparison", "difference",
        "most", "popular", "common", "size", "dimension", "thick", "thickness",
        "standardized vs", "2nd choice", "second choice", "non-standard", "cutting plan", "blank",
        "weight", "endbit", "scrap", "erp code", "meaning", "definition", "explain", "help"
    ]
    is_question = any(q_word in msg_lower for q_word in question_triggers) or message.endswith("?")

    if is_question:
        answer_result = SHEET_AI.answer_query(message, current_part=current_part)
        if answer_result:
            return jsonify(answer_result)

    # Case C: Search for Part Number
    # Clean possible prefixes like "show", "get", "part", etc.
    cleaned_query = re.sub(r'^(show|get|fetch|find|search|check|details\s+for|layout\s+for|part\s*(?:number|no|#)?\s*:?)\s+', '', message, flags=re.I).strip()
    
    matches = find_parts_by_query(cleaned_query) or find_parts_by_query(message)
    
    # If single exact or primary match
    if matches and (len(matches) == 1 or matches[0].lower() == cleaned_query.lower()):
        selected_part = matches[0]
        part_data = PARTS[selected_part]
        records = part_data["records"]
        
        std_rec = next((r for r in records if "standardized" in r["status"].lower()), None)
        
        reply_lines = [
            f"Found part **{selected_part}** with **{len(records)} RM ERP Code(s)** present:",
        ]
        
        return jsonify({
            "reply": "\n".join(reply_lines),
            "type": "part_rm_list",
            "part_no": selected_part,
            "base_part": part_data["base_part"],
            "records": records,
            "default_layout": std_rec["image_url"] if std_rec else (records[0]["image_url"] if records else None),
            "actions": [
                {"label": f"View Layout: {r['rm_erp']} ({r.get('grade') or 'YS'} - {r['status']})", "action": "fetch_layout", "value": r["rm_erp"]}
                for r in records if r["rm_erp"]
            ]
        })

    # If multiple parts matched (e.g. user entered base part 'MBA01008' having Item 1 & Item 2)
    if matches:
        is_base = any(cleaned_query.lower() == b.lower() for b in BASE_PARTS)
        reply_title = f"Found **{len(matches)} items** under base part **{cleaned_query.upper()}**:" if is_base else f"Found **{len(matches)} matching parts** for **\"{cleaned_query}\"**:"
        
        summary_items = []
        for m in matches:
            p_recs = PARTS[m]["records"]
            summary_items.append({
                "part_no": m,
                "rm_count": len(p_recs),
                "rm_codes": [f"{r['rm_erp']} ({r.get('grade') or 'YS'})" for r in p_recs if r["rm_erp"]][:3],
                "has_image": any(r["image_url"] for r in p_recs)
            })

        return jsonify({
            "reply": f"{reply_title} Please choose a part number to view its RM ERP codes and layout:",
            "type": "part_choices",
            "items": summary_items,
            "actions": [{"label": m["part_no"], "action": "select_part", "value": m["part_no"]} for m in summary_items]
        })

    # Case D: Fallback to SheetIntelligenceEngine for general or conversational responses
    answer_result = SHEET_AI.answer_query(message, current_part=current_part)
    return jsonify(answer_result)


# =====================================================================
# Material Order (MO) Approval Workflow Routes
# =====================================================================
from werkzeug.utils import secure_filename
from mo_workflow import MOWorkflowEngine, ROLES
from erp_stock_service import ERPStockService

MO_ENGINE = MOWorkflowEngine()
MO_ENGINE.set_layout_records(ALL_RECORDS)
ERP_STOCK_SERVICE = ERPStockService()
MO_ENGINE.set_erp_service(ERP_STOCK_SERVICE)
from rm_advisor_agent import RMAdvisorAgent
RM_ADVISOR_AGENT = RMAdvisorAgent(DATA_STORE, ERP_STOCK_SERVICE)
from purchase_advisor_agent import PurchaseAdvisorAgent
PURCHASE_ADVISOR_AGENT = PurchaseAdvisorAgent(DATA_STORE, ERP_STOCK_SERVICE, MO_ENGINE, RM_ADVISOR_AGENT)
from production_planner_agent import ProductionPlannerAgent
PRODUCTION_PLANNER_AGENT = ProductionPlannerAgent(DATA_STORE, ERP_STOCK_SERVICE, MO_ENGINE)
from endbit_capacity_agent import EndbitCapacityAgent
ENDBIT_CAPACITY_AGENT = EndbitCapacityAgent(DATA_STORE, MO_ENGINE)
from part_coproduction_agent import PartCoProductionAgent
CO_PRODUCTION_AGENT = PartCoProductionAgent()
SHEET_AI.set_services(ERP_STOCK_SERVICE, MO_ENGINE, PRODUCTION_PLANNER_AGENT, ENDBIT_CAPACITY_AGENT)
from cut_optimizer import CUT_OPTIMIZER_2D
MO_UPLOAD_DIR = os.path.join(app.root_path, "static", "uploads", "mo_documents")
os.makedirs(MO_UPLOAD_DIR, exist_ok=True)
ALLOWED_MO_EXTENSIONS = {"png", "jpg", "jpeg", "pdf", "webp", "dwg", "dxf"}

def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_MO_EXTENSIONS


# =====================================================================
# ERP, Stock & MRP Intelligence Routes
# =====================================================================
@app.route("/api/rm-stock/raw-material-sheets")
def get_raw_material_sheets():
    """
    Fetch RM sheet stock for Custom RM Selection:
    1. Prioritizes Live Tara ERP Main Store inventory scoped to branch (default PEPIPL for Unit 1).
    2. Includes all RYG Standards (AL & VST) with live stock.
    3. Merges any additional legacy items from ERP_STOCK_SERVICE.rm_stock.
    """
    q = request.args.get("q", "").strip().lower()
    branch = request.args.get("branch") or request.args.get("company_id") or session.get("company_id") or "PEPIPL"
    if branch.upper() == "ALL":
        branch = "PEPIPL"

    combined = {}

    # 1. Fetch unified RYG table data (AL and VST standards)
    try:
        from reorder_level_service import reorder_level_service, _norm_code
        al_data = reorder_level_service.get_reorder_level_data(customer="AL", search_query="", status_filter="")
        vst_data = reorder_level_service.get_reorder_level_data(customer="VST", search_query="", status_filter="")

        for row in (al_data.get("items", []) + vst_data.get("items", [])):
            code = (row.get("rm_code") or "").strip()
            if not code:
                continue
            stk = float(row.get("sheet_stock") or 0.0)
            t = float(row.get("thickness") or 0)
            l = float(row.get("length") or 0)
            w = float(row.get("width") or 0)
            wt = float(row.get("weight_per_sheet") or 0.0)
            grade = row.get("grade") or code[:2].upper()

            combined[code.upper()] = {
                "item_code": code,
                "item_desc": f"SHEET-{code}",
                "onhand_stock": stk,
                "uom": "NOS",
                "weight": wt,
                "store": f"MAIN STORES ({branch})",
                "category": "RAW MATERIAL SHEET",
                "grade": grade,
                "thickness": t,
                "length": l,
                "width": w,
                "sheet_size": f"{t:g} * {l:g} * {w:g}" if (t and l and w) else code
            }

        # 1b. Add any remaining items from Live Tara ERP Main Stores
        erp_rm_map, erp_dim_map = reorder_level_service._get_tara_erp_rm_map(branch)
        for erp_item in erp_rm_map.values():
            code = (erp_item.get("rm_code") or erp_item.get("item_code") or "").strip()
            if not code:
                continue
            t = float(erp_item.get("thickness") or 0)
            l = float(erp_item.get("length") or erp_item.get("sheet_length") or 0)
            w = float(erp_item.get("width") or erp_item.get("sheet_width") or 0)
            avail = float(erp_item.get("available_sheets") or 0.0)

            if code.upper() not in combined:
                combined[code.upper()] = {
                    "item_code": code,
                    "item_desc": erp_item.get("item_desc") or f"SHEET-{code}",
                    "onhand_stock": avail,
                    "uom": "NOS",
                    "weight": float(erp_item.get("weight_per_sheet") or 0.0),
                    "store": f"MAIN STORES ({branch})",
                    "category": "RAW MATERIAL SHEET",
                    "grade": erp_item.get("grade") or code[:2].upper(),
                    "thickness": t,
                    "length": l,
                    "width": w,
                    "sheet_size": f"{t:g} * {l:g} * {w:g}" if (t and l and w) else (erp_item.get("item_desc") or code)
                }
            elif avail > 0 and combined[code.upper()]["onhand_stock"] == 0:
                combined[code.upper()]["onhand_stock"] = avail
    except Exception as e:
        logger.warning(f"Live Tara ERP fetch in get_raw_material_sheets fallback: {e}")

    # 2. Merge legacy items from ERP_STOCK_SERVICE.rm_stock ONLY if not in RYG/Tara
    if hasattr(ERP_STOCK_SERVICE, "rm_stock"):
        for item in ERP_STOCK_SERVICE.rm_stock.values():
            cat = (item.get("category") or "").upper()
            if "RAW MATERIAL SHEET" not in cat:
                continue

            code = (item.get("item_code") or "").strip()
            if not code or code.upper() in combined:
                continue

            desc = (item.get("item_desc") or "").strip()
            onhand = float(item.get("onhand_stock") or 0.0)
            uom = item.get("uom") or "NOS"
            weight = item.get("weight")
            store = item.get("store") or "MAIN STORES"

            grade = code[:2].upper()
            nums = re.findall(r'\d+(?:\.\d+)?', code)
            t, l, w = None, None, None
            if len(nums) >= 3:
                w = float(nums[-1])
                l = float(nums[-2])
                t = float(nums[-3])
            elif len(nums) == 2:
                t = float(nums[0])
                l = float(nums[1])
                w = 1250.0

            def _fmt_num(n):
                if n is None: return ""
                return str(int(n)) if n == int(n) else str(n)

            sheet_sz = f"{_fmt_num(t)} * {_fmt_num(l)} * {_fmt_num(w)}" if (t and l and w) else desc

            combined[code.upper()] = {
                "item_code": code,
                "item_desc": desc,
                "onhand_stock": onhand,
                "uom": uom,
                "weight": weight,
                "store": store,
                "category": item.get("category") or "RAW MATERIAL SHEET",
                "grade": grade,
                "thickness": t,
                "length": l,
                "width": w,
                "sheet_size": sheet_sz
            }

    # 3. Filter by search query
    results = []
    for rec in combined.values():
        if q:
            match = (
                q in rec["item_code"].lower() or
                q in str(rec.get("item_desc") or "").lower() or
                q in str(rec.get("grade") or "").lower() or
                q in str(rec.get("sheet_size") or "").lower()
            )
            if not match:
                continue
        results.append(rec)

    # 4. Sort: Items with onhand_stock > 0 first, then alphabetically by item_code
    results.sort(key=lambda x: (-x["onhand_stock"], x["item_code"]))
    return jsonify(results)

def resolve_part_size_info(p_code, rm_code=None):
    if not p_code:
        return ""
    p_str = str(p_code).strip()
    p_norm = normalize_key(p_str)

    # 1. Match from ALL_RECORDS (prefer matching rm_code if given)
    for r in ALL_RECORDS:
        r_rm = (r.get("rm_erp") or "").strip().lower()
        if rm_code and r_rm and rm_code.strip().lower() != r_rm:
            continue
        for pk in ["part1", "part2", "part3", "part4"]:
            child = r.get(pk)
            if child and isinstance(child, dict):
                c_no = str(child.get("part_no") or "").strip()
                if c_no and (c_no == p_str or normalize_key(c_no) == p_norm):
                    cb = child.get("cut_blank") or r.get("cut_blank")
                    if cb and cb.replace("*", "").strip():
                        return cb
        r_p = str(r.get("part_no") or "").strip()
        if r_p and (r_p == p_str or normalize_key(r_p) == p_norm):
            cb = r.get("cut_blank")
            if cb and cb.replace("*", "").strip():
                return cb

    # 2. Match from ALL_RECORDS without rm_code constraint
    for r in ALL_RECORDS:
        for pk in ["part1", "part2", "part3", "part4"]:
            child = r.get(pk)
            if child and isinstance(child, dict):
                c_no = str(child.get("part_no") or "").strip()
                if c_no and (c_no == p_str or normalize_key(c_no) == p_norm):
                    cb = child.get("cut_blank") or r.get("cut_blank")
                    if cb and cb.replace("*", "").strip():
                        return cb
        r_p = str(r.get("part_no") or "").strip()
        if r_p and (r_p == p_str or normalize_key(r_p) == p_norm):
            cb = r.get("cut_blank")
            if cb and cb.replace("*", "").strip():
                return cb

    # 3. Match from PARTS dictionary
    if p_str in PARTS:
        for rec in PARTS[p_str].get("records", []):
            cb = rec.get("cut_blank") or ((rec.get("part1") or {}).get("cut_blank") if rec.get("part1") else "")
            if cb and cb.replace("*", "").strip():
                return cb

    return ""


def format_part_size_display(sz_str):
    if not sz_str:
        return ""
    s = str(sz_str).strip()
    parts = [x.strip() for x in s.split("*") if x.strip()]
    if len(parts) >= 2:
        clean_parts = []
        for p in parts:
            try:
                num = float(p)
                clean_parts.append(f"{int(num)}" if num == int(num) else f"{num}")
            except Exception:
                clean_parts.append(p)
        return " × ".join(clean_parts) + " mm"
    return s


@app.route("/api/intelligence/part/<path:part_no>")
def get_part_intelligence(part_no):
    """
    Returns previous MOs, RM opening stock in Main Store,
    FG & WIP opening stock, and MRP monthly schedule for a part.
    Prioritizes clean 7-table Supabase DB!
    """
    part_clean = part_no.strip()
    rm_code = request.args.get("rm")
    branch = request.args.get("branch")
    
    raw_extra = request.args.getlist("parts") or request.args.getlist("extra_parts")
    extra_parts = []
    for ep in raw_extra:
        for p in str(ep).split(","):
            p_str = p.strip()
            if p_str and p_str not in extra_parts:
                extra_parts.append(p_str)

    all_req_parts = [part_clean]
    for ep in extra_parts:
        if ep and ep != part_clean and ep not in all_req_parts:
            all_req_parts.append(ep)

    company_id = session.get("company_id") or request.args.get("company_id") or request.args.get("branch") or "PEPIPL"
    branch = request.args.get("branch") or company_id
    sheets_needed = float(request.args.get("sheets") or 1)

    # 1. Prioritize clean 7-table Supabase DB (with fallback to ERP service for additional parts)
    try:
        db_part = clean_db.get_part(part_clean, company_id=company_id)
        if db_part:
            target_rm = rm_code or db_part.get("standard_rm")
            rm_rec = clean_db.get_rm(target_rm, branch=branch, company_id=company_id) if target_rm else None
            if not rm_rec and target_rm:
                grd = request.args.get("grade") or db_part.get("grade")
                thk = float(request.args.get("thickness") or db_part.get("thickness") or 0)
                if thk:
                    cands = clean_db.get_rms_by_spec(grade=grd, thickness=thk, branch=branch, company_id=company_id)
                    if cands:
                        rm_rec = cands[0]
            rm_sheets = float(rm_rec.get("available_sheets", 0) if rm_rec else 0)

            parts_planning_list = []
            all_mos_list = []

            for p_name in all_req_parts:
                p_part = db_part if p_name == part_clean else (clean_db.get_part(p_name, company_id=company_id) or {})
                p_mrp = clean_db.get_mrp_for_part(p_name, company_id=company_id) or {}
                p_mos = clean_db.get_mos_for_part(p_name, branch=branch, company_id=company_id) or []

                p_produced_erp = 0
                if not p_mrp and ERP_STOCK_SERVICE:
                    try:
                        erp_intel = ERP_STOCK_SERVICE.get_part_comprehensive_intelligence(p_name) or {}
                        p_plan = erp_intel.get("planning_summary") or {}
                        if p_plan:
                            p_mrp = {
                                "monthly_schedule": p_plan.get("mrp_monthly_target", 0),
                                "current_stock": p_plan.get("current_stock", 0),
                                "qty_to_produce": p_plan.get("qty_to_produce", p_plan.get("remaining_quantity", 0)),
                                "month_year": p_plan.get("target_month", "2026-10")
                            }
                            p_produced_erp = p_plan.get("parts_produced", 0)
                        if not p_mos:
                            p_mos = (erp_intel.get("previous_mos") or {}).get("records", [])
                    except Exception:
                        pass

                all_mos_list.extend(p_mos)

                p_mrp_target = float(p_mrp.get("monthly_schedule") or 0)
                p_init_stock = float(p_mrp.get("initial_stock") if p_mrp.get("initial_stock") is not None else (p_mrp.get("current_stock") or 0))
                p_cur_stock = float(p_mrp.get("current_stock") or 0)
                
                # MO produced: prioritize clean_db mrp mo_produced (Excel MO produced + Live App MO produced)
                p_excel_mo = float(p_mrp.get("sheet_mo_produced") or p_mrp.get("excel_mo_produced") or 0)
                p_app_mo = float(p_mrp.get("app_mo_produced") or 0)
                p_produced = float(p_mrp.get("mo_produced") if p_mrp.get("mo_produced") is not None else (p_excel_mo + p_app_mo))
                if not p_produced:
                    if p_mos and any("qty_produced" in m for m in p_mos):
                        p_produced = sum(m.get("qty_produced", 0) for m in p_mos)
                    elif p_produced_erp:
                        p_produced = p_produced_erp
                    else:
                        p_produced = 0

                # Card 1: Target Requirement (Qty to Produce before MOs)
                p_qty_to_prod = float(p_mrp.get("base_qty_to_produce") if p_mrp.get("base_qty_to_produce") is not None else (p_mrp.get("qty_to_produce") if p_mrp.get("qty_to_produce") is not None else max(0.0, p_mrp_target - p_init_stock)))
                # Card 3: Balance to Produce strictly = max(0, Card 1 - Card 2)
                p_remaining = max(0.0, p_qty_to_prod - p_produced)
                p_size = (p_part.get("part_size") or p_part.get("cut_blank") or "") if p_part else ""
                p_strip = p_part.get("strip_per_blank_qty") or p_part.get("strip_qty") or 1

                p_wip_stock = 0.0
                p_wip_cats = []
                try:
                    from tara_erp_client import tara_erp_client
                    wip_res = tara_erp_client.get_wip_stock_for_item(p_name, branch_code=branch)
                    p_wip_stock = wip_res.get("wip_stock", 0.0)
                    p_wip_cats = wip_res.get("categories", [])
                except Exception:
                    pass

                parts_planning_list.append({
                    "part_no": p_name,
                    "child_part_no": p_name,
                    "part_size": p_size,
                    "strip_per_blank_qty": p_strip,
                    "strip_qty": p_strip,
                    "mrp_monthly_target": p_mrp_target,
                    "initial_stock": p_init_stock,
                    "current_stock": p_cur_stock,
                    "base_qty_to_produce": p_qty_to_prod,
                    "qty_to_produce": p_qty_to_prod,
                    "excel_mo_produced": p_excel_mo,
                    "app_mo_produced": p_app_mo,
                    "mo_produced": p_produced,
                    "parts_produced": p_produced,
                    "remaining_quantity": p_remaining,
                    "balance_to_produce": p_remaining,
                    "wip_stock": p_wip_stock,
                    "wip_categories": p_wip_cats,
                    "monthly_mo_records": p_mos,
                    "monthly_mo_count": len(p_mos),
                    "target_month": p_mrp.get("month_year", "2026-10")
                })

            primary_plan = parts_planning_list[0] if parts_planning_list else {}
            mrp_rec = clean_db.get_mrp_for_part(part_clean) or {}

            fg_ryg_info = None
            if str(branch or company_id or "PEPIPL").upper() == "PEPIPL":
                try:
                    from fg_reorder_service import fg_reorder_service
                    for p_item in parts_planning_list:
                        p_ryg = fg_reorder_service.get_fg_ryg_status_for_part(p_item.get("part_no") or "")
                        p_item["fg_ryg"] = p_ryg
                        if p_ryg and p_ryg.get("requires_purchase_approval") and not fg_ryg_info:
                            fg_ryg_info = p_ryg
                    if not fg_ryg_info:
                        fg_ryg_info = primary_plan.get("fg_ryg") or fg_reorder_service.get_fg_ryg_status_for_part(part_clean)
                except Exception:
                    fg_ryg_info = None

            return jsonify({
                "part_no": part_clean,
                "fg_ryg": fg_ryg_info,
                "planning_summary": {
                    "part_no": part_clean,
                    "child_part_no": part_clean,
                    "part_size": primary_plan.get("part_size", ""),
                    "mrp_monthly_target": primary_plan.get("mrp_monthly_target", 0),
                    "initial_stock": primary_plan.get("initial_stock", 0),
                    "current_stock": primary_plan.get("current_stock", 0),
                    "base_qty_to_produce": primary_plan.get("base_qty_to_produce", primary_plan.get("qty_to_produce", 0)),
                    "qty_to_produce": primary_plan.get("qty_to_produce", 0),
                    "excel_mo_produced": primary_plan.get("excel_mo_produced", 0),
                    "app_mo_produced": primary_plan.get("app_mo_produced", 0),
                    "mo_produced": primary_plan.get("mo_produced", primary_plan.get("parts_produced", 0)),
                    "parts_produced": primary_plan.get("parts_produced", 0),
                    "remaining_quantity": primary_plan.get("remaining_quantity", 0),
                    "balance_to_produce": primary_plan.get("balance_to_produce", primary_plan.get("remaining_quantity", 0)),
                    "wip_stock": primary_plan.get("wip_stock", 0),
                    "wip_categories": primary_plan.get("wip_categories", []),
                    "rm_sheets_on_hand": rm_sheets,
                    "rm_onhand_sheets": rm_sheets,
                    "target_month": mrp_rec.get("month_year", "2026-10"),
                    "parts": parts_planning_list,
                    "is_multi_part": len(parts_planning_list) > 1,
                    "totals": {
                        "mrp_monthly_target": sum(p["mrp_monthly_target"] for p in parts_planning_list),
                        "parts_produced": sum(p["parts_produced"] for p in parts_planning_list),
                        "remaining_quantity": sum(p["remaining_quantity"] for p in parts_planning_list),
                        "parts_count": len(parts_planning_list)
                    }
                },
                "rm_opening_stock": {
                    "item_code": target_rm,
                    "onhand_stock": rm_sheets,
                    "uom": "NOS"
                },
                "mrp_demand": {
                    "monthly_schedule": primary_plan.get("mrp_monthly_target", 0),
                    "current_stock": primary_plan.get("current_stock", 0),
                    "qty_to_produce": primary_plan.get("qty_to_produce", 0),
                    "month_year": mrp_rec.get("month_year", "2026-10")
                },
                "previous_mos": all_mos_list,
                "stock_feasibility": {
                    "sheets_needed": float(sheets_needed),
                    "sheets_onhand": float(rm_sheets),
                    "is_sufficient": rm_sheets >= sheets_needed,
                    "shortfall": max(0.0, float(sheets_needed) - float(rm_sheets)),
                    "feasible": rm_sheets >= sheets_needed,
                    "available_sheets": float(rm_sheets)
                }
            })
    except Exception as e:
        print("clean_db get_part_intelligence error:", e)

    grade = request.args.get("grade")
    thickness = request.args.get("thickness")
    length = request.args.get("length")
    width = request.args.get("width")
    sheets_needed = request.args.get("sheets", 1)
    month = request.args.get("month", "2026-09")

    raw_extra = request.args.getlist("parts") or request.args.getlist("extra_parts")
    extra_parts = []
    for ep in raw_extra:
        for p in str(ep).split(","):
            if p.strip() and p.strip() not in extra_parts:
                extra_parts.append(p.strip())

    data = ERP_STOCK_SERVICE.get_part_comprehensive_intelligence(
        part_no=part_no,
        rm_code=rm_code,
        grade=grade,
        thickness=float(thickness) if thickness else None,
        length=float(length) if length else None,
        width=float(width) if width else None,
        sheets_needed=float(sheets_needed) if sheets_needed else 1,
        target_month=month,
        extra_parts=extra_parts
    )

    # Enrich each part with part_size and formatted_part_size
    plan = data.get("planning_summary") or {}
    parts_list = plan.get("parts") or []
    for p in parts_list:
        p_code = p.get("part_no") or p.get("child_part_no") or ""
        cb = resolve_part_size_info(p_code, rm_code)
        if not cb and p.get("child_part_no") and p.get("child_part_no") != p_code:
            cb = resolve_part_size_info(p.get("child_part_no"), rm_code)
        if not cb and p.get("parent_part_no") and p.get("child_part_no"):
            cb = resolve_part_size_info(f"{p['parent_part_no']} - {p['child_part_no']}", rm_code)
        if cb:
            p["cut_blank"] = cb
            p["part_size"] = format_part_size_display(cb)
        elif not p.get("part_size"):
            cb_parent = resolve_part_size_info(p.get("parent_part_no") or part_no, rm_code)
            if cb_parent:
                p["cut_blank"] = cb_parent
                p["part_size"] = format_part_size_display(cb_parent)

    primary_cb = resolve_part_size_info(part_no, rm_code)
    if primary_cb:
        plan["cut_blank"] = primary_cb
        plan["part_size"] = format_part_size_display(primary_cb)

    if str(branch or company_id or "PEPIPL").upper() == "PEPIPL":
        try:
            from fg_reorder_service import fg_reorder_service
            fg_ryg_info = None
            for p_item in parts_list:
                p_ryg = fg_reorder_service.get_fg_ryg_status_for_part(p_item.get("part_no") or p_item.get("child_part_no") or "")
                p_item["fg_ryg"] = p_ryg
                if p_ryg and p_ryg.get("requires_purchase_approval") and not fg_ryg_info:
                    fg_ryg_info = p_ryg
            if not fg_ryg_info:
                fg_ryg_info = fg_reorder_service.get_fg_ryg_status_for_part(part_no)
            data["fg_ryg"] = fg_ryg_info
        except Exception:
            data["fg_ryg"] = None

    return jsonify(data)




@app.route("/api/intelligence/rm/<path:rm_code>")
def get_rm_intelligence(rm_code):
    """Returns RM Opening stock in Main Store prioritizing clean 7-table Supabase DB"""
    try:
        db_rm = clean_db.get_rm(rm_code)
        if db_rm:
            return jsonify({
                "item_code": db_rm.get("rm_code"),
                "onhand_stock": db_rm.get("available_sheets", 0),
                "weight_per_sheet": db_rm.get("weight_per_sheet", 0),
                "total_weight": db_rm.get("total_stock_weight", 0),
                "uom": "NOS"
            })
    except Exception as e:
        print("clean_db.get_rm error:", e)

    grade = request.args.get("grade")
    thickness = request.args.get("thickness")
    length = request.args.get("length")
    width = request.args.get("width")

    stock = ERP_STOCK_SERVICE.get_rm_opening_stock(
        rm_code=rm_code,
        grade=grade,
        thickness=float(thickness) if thickness else None,
        length=float(length) if length else None,
        width=float(width) if width else None
    )
    if not stock:
        return jsonify({"found": False, "rm_code": rm_code})
    return jsonify({"found": True, "stock": stock})


@app.route("/api/intelligence/suggest-parts", methods=["GET", "POST"])
def suggest_coproduction_parts():
    """
    AI Co-Production & Yield Optimization Agent endpoint.
    Suggests companion parts to cut on the same sheet.
    First priority: Highest Yield % / Yield Boost (OptiCutter 2D simulation)
    Second priority: Low stock / Pending MRP demand
    """
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        base_part = data.get("base_part") or data.get("part_no")
        sheet_length = data.get("sheet_length")
        sheet_width = data.get("sheet_width")
        grade = data.get("grade")
        thickness = data.get("thickness")
        base_blanks = data.get("base_blanks")
        base_blank_len = data.get("base_blank_length")
        base_blank_wid = data.get("base_blank_width")
        current_parts = data.get("current_parts") or []
        existing_parts = data.get("existing_parts") or []
        filter_mode = data.get("filter_mode") or "all"
    else:
        base_part = request.args.get("base_part") or request.args.get("part_no")
        sheet_length = request.args.get("sheet_length")
        sheet_width = request.args.get("sheet_width")
        grade = request.args.get("grade")
        thickness = request.args.get("thickness")
        base_blanks = request.args.get("base_blanks")
        base_blank_len = request.args.get("base_blank_length")
        base_blank_wid = request.args.get("base_blank_width")
        raw_parts = request.args.getlist("current_parts") or request.args.getlist("parts")
        current_parts = []
        for p in raw_parts:
            for s in str(p).split(","):
                if s.strip() and s.strip() not in current_parts:
                    current_parts.append(s.strip())
        raw_existing = request.args.get("existing_parts")
        existing_parts = []
        if raw_existing:
            try:
                import json
                existing_parts = json.loads(raw_existing)
            except Exception:
                pass
        filter_mode = request.args.get("filter_mode") or "all"

    if not base_part:
        return jsonify({"success": False, "error": "base_part is required", "recommendations": []})

    try:
        s_len = float(sheet_length) if sheet_length else 2500.0
        s_wid = float(sheet_width) if sheet_width else 1250.0
    except (ValueError, TypeError):
        s_len, s_wid = 2500.0, 1250.0

    try:
        thk = float(thickness) if thickness is not None and str(thickness).strip() != "" else None
    except (ValueError, TypeError):
        thk = None

    try:
        b_blanks = int(base_blanks) if base_blanks else None
    except (ValueError, TypeError):
        b_blanks = None

    try:
        b_len = float(base_blank_len) if base_blank_len else None
    except (ValueError, TypeError):
        b_len = None

    try:
        b_wid = float(base_blank_wid) if base_blank_wid else None
    except (ValueError, TypeError):
        b_wid = None

    company_id = session.get("company_id") or request.args.get("company_id") or (data.get("company_id") if request.method == "POST" else None) or "PEPIPL"

    result = CO_PRODUCTION_AGENT.suggest_parts(
        base_part_no=base_part,
        sheet_length=s_len,
        sheet_width=s_wid,
        grade=grade,
        thickness=thk,
        base_blanks_qty=b_blanks,
        current_parts=current_parts,
        filter_mode=filter_mode,
        base_blank_length=b_len,
        base_blank_width=b_wid,
        existing_parts=existing_parts,
        company_id=company_id
    )
    return jsonify(result)


@app.route("/api/mo/roles")
def get_mo_roles():
    """Get all departments and role definitions"""
    return jsonify(ROLES)


@app.route("/api/mo/stats")
def get_mo_stats():
    """Get pending counts for all departments filtered strictly by company_id"""
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    return jsonify(MO_ENGINE.get_stats(company_id=company_id))


@app.route("/api/mo/next-number")
def get_next_mo_number():
    """Return the next sequential App MO number (e.g. MO-2026-0202)."""
    yr = datetime.now().year
    next_num = 1
    try:
        next_num = int(clean_db.get_next_id("app_mo") or 1)
    except Exception:
        try:
            mos = MO_ENGINE.list_mos(company_id="ALL")
            max_id = max([int(m.get("id") or 0) for m in mos] + [len(mos)])
            next_num = max_id + 1
        except Exception:
            next_num = 1
    return jsonify({"mo_number": f"MO-{yr}-{next_num:04d}", "seq": next_num})


@app.route("/api/mo/list")
def list_mos():
    """List MOs with optional filters for role, stage, status, scoped by company_id"""
    role = request.args.get("role")
    stage = request.args.get("stage")
    status = request.args.get("status")
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    mos = MO_ENGINE.list_mos(role=role, stage=stage, status=status, company_id=company_id)
    # Strip heavy base64 layout screenshots from list payload (41MB -> ~150KB); full image loads on /api/mo/<mo_number>
    light_mos = []
    for m in mos:
        if not isinstance(m, dict):
            continue
        mc = dict(m)
        doc_url = str(mc.get("layout_doc_url") or "")
        if doc_url.startswith("data:image/"):
            mc["has_layout_doc"] = True
            mc["layout_doc_url"] = ""
        trail = mc.get("audit_trail")
        if isinstance(trail, list) and trail:
            clean_trail = []
            for entry in trail:
                if not isinstance(entry, dict):
                    clean_trail.append(entry)
                    continue
                ec = dict(entry)
                meta = ec.get("meta")
                if isinstance(meta, dict) and str(meta.get("layout_doc_url") or "").startswith("data:image/"):
                    mc_meta = dict(meta)
                    mc_meta["layout_doc_url"] = ""
                    ec["meta"] = mc_meta
                clean_trail.append(ec)
            mc["audit_trail"] = clean_trail
        light_mos.append(mc)
    return jsonify(light_mos)


@app.route("/api/mo/summary")
def get_mo_summary():
    """Live MO Production & Material Yield Summary with per-MO RM weight, part weight, and yield %."""
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    status_filter = (request.args.get("status") or "RELEASED").strip().upper()
    layout_type = (request.args.get("layout_type") or "ALL").strip().upper()
    q = (request.args.get("q") or "").strip().lower()
    date_from = (request.args.get("date_from") or "").strip()[:10]
    date_to = (request.args.get("date_to") or "").strip()[:10]

    mos = MO_ENGINE.list_mos(company_id=company_id)
    STEEL_DENSITY = 7.85e-6  # kg per mm^3

    def _parse_dims_from_str(s):
        if not s:
            return None
        nums = [float(x) for x in re.findall(r'[\d.]+', str(s))]
        if len(nums) >= 3:
            # Heuristic: thickness is typically <= 50mm, length & width > 50mm
            small = [n for n in nums if 0 < n <= 50]
            large = [n for n in nums if n > 50]
            if small and len(large) >= 2:
                return small[0], large[0], large[1]
            return nums[0], nums[1], nums[2]
        return None

    part_wt_cache = {}

    def _get_part_blank_weight(part_no, mo_rec=None, item_rec=None):
        mo_comp = ((mo_rec.get("company_id") or mo_rec.get("branch_code") or mo_rec.get("branch")) if isinstance(mo_rec, dict) else None) or (company_id if company_id != "ALL" else "PEPIPL")
        strip_qty = 1.0
        if isinstance(item_rec, dict):
            sq = float(item_rec.get("strip_per_blank_qty") or item_rec.get("strip_qty") or 0)
            if sq > 0:
                strip_qty = sq
        cache_key = (str(part_no or "").strip().upper(), str((item_rec or {}).get("part_size") or (item_rec or {}).get("blank_size") or (item_rec or {}).get("size") or ""), strip_qty, mo_comp)
        if cache_key in part_wt_cache and part_wt_cache[cache_key] > 0:
            return part_wt_cache[cache_key]

        t = l = w = 0.0
        if isinstance(item_rec, dict):
            t = float(item_rec.get("thickness") or 0)
            l = float(item_rec.get("length") or 0)
            w = float(item_rec.get("width") or 0)
            bs_item = item_rec.get("blank_size") or item_rec.get("part_size") or item_rec.get("cut_blank") or item_rec.get("size")
            if isinstance(bs_item, dict):
                t = t or float(bs_item.get("thickness") or 0)
                l = l or float(bs_item.get("length") or 0)
                w = w or float(bs_item.get("width") or 0)
            elif isinstance(bs_item, str) and (not l or not w):
                nums = [float(x) for x in re.findall(r'[\d.]+', bs_item)]
                if len(nums) >= 3:
                    parsed_b = _parse_dims_from_str(bs_item)
                    if parsed_b:
                        t = t or parsed_b[0]
                        l = l or parsed_b[1]
                        w = w or parsed_b[2]
                elif len(nums) == 2:
                    l = l or nums[0]
                    w = w or nums[1]

        p_info = None
        if part_no:
            p_info = PARTS.get(part_no)
            if not p_info:
                nk = normalize_key(part_no)
                if nk in NORM_PARTS:
                    p_info = PARTS.get(NORM_PARTS[nk])
        if p_info:
            if strip_qty == 1.0:
                sq_p = float(p_info.get("strip_per_blank_qty") or p_info.get("strip_qty") or 0)
                if sq_p > 0:
                    strip_qty = sq_p
            t = t or float(p_info.get("thickness") or 0)
            l = l or float(p_info.get("length") or 0)
            w = w or float(p_info.get("width") or 0)
            if (not t or not l or not w) and p_info.get("records"):
                r0 = p_info["records"][0]
                p1 = r0.get("part1") or {}
                bs = p1.get("blank_size") or {}
                t = t or float(bs.get("thickness") or r0.get("thickness") or 0)
                l = l or float(bs.get("length") or 0)
                w = w or float(bs.get("width") or 0)

        if (not t or not l or not w) and part_no:
            try:
                db_p = clean_db.get_part(part_no, company_id=mo_comp)
                if not db_p:
                    cands = clean_db.search_parts(part_no, limit=5, company_id=mo_comp) or []
                    p_up = str(part_no).strip().upper()
                    db_p = next((c for c in cands if str(c.get("part_no") or "").strip().upper().startswith(p_up + "-")), None)
                if db_p:
                    if strip_qty == 1.0:
                        sq_db = float(db_p.get("strip_per_blank_qty") or db_p.get("strip_qty") or 0)
                        if sq_db > 0:
                            strip_qty = sq_db
                    t = t or float(db_p.get("thickness") or 0)
                    l = l or float(db_p.get("length") or 0)
                    w = w or float(db_p.get("width") or 0)
                    if (not l or not w) and db_p.get("part_size"):
                        p_sz_str = str(db_p.get("part_size"))
                        nums = [float(x) for x in re.findall(r'[\d.]+', p_sz_str)]
                        if len(nums) >= 3:
                            parsed_p = _parse_dims_from_str(p_sz_str)
                            if parsed_p:
                                t = t or parsed_p[0]
                                l = l or parsed_p[1]
                                w = w or parsed_p[2]
                        elif len(nums) == 2:
                            l = l or nums[0]
                            w = w or nums[1]
            except Exception:
                pass

        if not t and mo_rec:
            t = float(mo_rec.get("thickness") or 0)
        if t > 0 and l > 0 and w > 0:
            wt = (t * l * w * STEEL_DENSITY) / max(1.0, strip_qty)
            part_wt_cache[cache_key] = wt
            return wt
        return 0.0

    rows = []
    total_rm_wt = 0.0
    total_part_wt = 0.0
    total_sheets = 0.0
    rm_wt_cache = {}

    for mo in mos:
        mo_status = str(mo.get("status") or "").upper()
        mo_stage = str(mo.get("current_stage") or "").upper()
        if "REJECTED" in mo_status or "CANCELLED" in mo_status:
            continue
        is_released = (mo_stage == "COMPLETED" or mo_status in ("RELEASED_TO_ERP", "RELEASED", "COMPLETED"))
        if status_filter == "RELEASED" and not is_released:
            continue
        if status_filter == "PENDING" and is_released:
            continue
        is_std_mo = (mo.get("is_standard_layout") is not False and str(mo.get("is_standard_layout")).lower() != "false")
        if layout_type == "STANDARD" and not is_std_mo:
            continue
        if layout_type == "NON_STANDARD" and is_std_mo:
            continue

        mo_date = str(mo.get("date") or str(mo.get("created_at") or "")[:10])[:10]
        if date_from and (not mo_date or mo_date < date_from):
            continue
        if date_to and (not mo_date or mo_date > date_to):
            continue

        mo_num = mo.get("mo_number") or mo.get("mo_no") or "-"
        rm_erp = mo.get("rm_erp") or mo.get("rm_code") or "-"
        grade = mo.get("grade") or ""
        sheets_used = float(mo.get("sheets_required") or mo.get("no_of_rm_sheets") or 1)
        stored_yield = float(mo.get("yield_pct") or 0)

        # Compute RM sheet unit weight & total RM weight (use exact steel geometry first to avoid slow ERP calls)
        mo_comp = (mo.get("company_id") or mo.get("branch_code") or mo.get("branch")) or (company_id if company_id != "ALL" else "PEPIPL")
        wt_per_sheet = 0.0
        t = float(mo.get("thickness") or 0)
        l = float(mo.get("length") or 0)
        w = float(mo.get("width") or 0)
        if t > 0 and l > 0 and w > 0:
            wt_per_sheet = t * l * w * STEEL_DENSITY
        else:
            parsed = _parse_dims_from_str(rm_erp)
            if parsed:
                wt_per_sheet = parsed[0] * parsed[1] * parsed[2] * STEEL_DENSITY

        if wt_per_sheet <= 0 and rm_erp and rm_erp != "-":
            rm_cache_k = (rm_erp, mo_comp)
            if rm_cache_k in rm_wt_cache:
                wt_per_sheet = rm_wt_cache[rm_cache_k]
            else:
                try:
                    rm_db = clean_db.get_rm(rm_erp, branch=mo_comp, company_id=mo_comp)
                    if rm_db and rm_db.get("weight_per_sheet"):
                        wt_per_sheet = float(rm_db.get("weight_per_sheet") or 0)
                except Exception:
                    pass
                rm_wt_cache[rm_cache_k] = wt_per_sheet

        rm_weight_kg = round(wt_per_sheet * sheets_used, 2)

        # Extract parts & respective quantities produced in this MO (main part + all sub-parts)
        parts_list = []
        cs_dict = mo.get("constraints_status") if isinstance(mo.get("constraints_status"), dict) else {}
        raw_parts = (
            mo.get("parts_list")
            or mo.get("parts_payload")
            or cs_dict.get("parts_list")
            or cs_dict.get("parts")
            or mo.get("parts")
            or mo.get("parts_produced")
        )
        if isinstance(raw_parts, str):
            try:
                raw_parts = json.loads(raw_parts)
            except Exception:
                raw_parts = None

        if not isinstance(raw_parts, list) or len(raw_parts) == 0:
            slot_parts = [mo.get(k) for k in ("part1", "part2", "part3", "part4") if isinstance(mo.get(k), dict)]
            if slot_parts:
                raw_parts = slot_parts

        raw_item_map = []
        seen_part_keys = set()
        if isinstance(raw_parts, list) and len(raw_parts) > 0:
            for item in raw_parts:
                if isinstance(item, dict):
                    p_no = item.get("part_no") or item.get("child_part_no") or item.get("base_part") or mo.get("part_no") or "-"
                    p_qty = float(
                        item.get("qty")
                        or item.get("target_qty")
                        or item.get("qty_produced")
                        or item.get("parts_qty")
                        or item.get("no_of_parts")
                        or item.get("blank_qty")
                        or item.get("total_qty")
                        or 0
                    )
                    dedup_key = (str(p_no).strip().upper(), p_qty, str(item.get("size") or item.get("cut_blank") or ""))
                    if p_no and p_no != "-" and dedup_key not in seen_part_keys:
                        seen_part_keys.add(dedup_key)
                        p_entry = {"part_no": p_no, "qty": p_qty}
                        parts_list.append(p_entry)
                        raw_item_map.append((p_entry, item))
        if not parts_list:
            main_part = mo.get("part_no") or mo.get("base_part") or "-"
            main_qty = float(mo.get("target_qty") or mo.get("parts_produced") or mo.get("parts_qty") or 0)
            p_entry = {"part_no": main_part, "qty": main_qty}
            parts_list.append(p_entry)
            raw_item_map.append((p_entry, None))

        # Compute Part Weight across all main + sub-parts
        calc_part_wt = 0.0
        calc_part_wt_nodiv = 0.0
        has_strip_gt1 = False
        all_items_per_sheet = len(raw_item_map) > 0 and sheets_used > 1
        for p_item, item_rec in raw_item_map:
            unit_wt = _get_part_blank_weight(p_item["part_no"], mo, item_rec=item_rec)
            p_item_wt = round(unit_wt * p_item["qty"], 2) if unit_wt > 0 and p_item["qty"] > 0 else 0.0
            p_item["part_weight_kg"] = p_item_wt
            calc_part_wt += p_item_wt
            sq_item = float((item_rec or {}).get("strip_per_blank_qty") or (item_rec or {}).get("strip_qty") or 1) if isinstance(item_rec, dict) else 1.0
            if sq_item > 1:
                has_strip_gt1 = True
                calc_part_wt_nodiv += round(unit_wt * sq_item * p_item["qty"], 2) if unit_wt > 0 and p_item["qty"] > 0 else 0.0
            else:
                calc_part_wt_nodiv += p_item_wt
            if isinstance(item_rec, dict):
                bps = float(item_rec.get("blanks_per_sheet") or item_rec.get("blank_qty") or 0)
                stq = float(item_rec.get("strip_per_blank_qty") or item_rec.get("strip_qty") or 1)
                if bps <= 0 or abs(p_item["qty"] - (bps * stq)) > 0.01:
                    all_items_per_sheet = False
            else:
                all_items_per_sheet = False

        # If an MO stored per-sheet blank_qty instead of total (blank_qty * sheets_used), scale to total
        if all_items_per_sheet and calc_part_wt > 0 and rm_weight_kg > 0 and (calc_part_wt * sheets_used) <= (rm_weight_kg * 1.02):
            calc_part_wt = 0.0
            calc_part_wt_nodiv = 0.0
            for p_item, item_rec in raw_item_map:
                p_item["qty"] = round(p_item["qty"] * sheets_used, 2)
                p_item["part_weight_kg"] = round(p_item["part_weight_kg"] * sheets_used, 2)
                calc_part_wt += p_item["part_weight_kg"]
                sq_item = float((item_rec or {}).get("strip_per_blank_qty") or (item_rec or {}).get("strip_qty") or 1) if isinstance(item_rec, dict) else 1.0
                calc_part_wt_nodiv += round(p_item["part_weight_kg"] * sq_item, 2) if sq_item > 1 else p_item["part_weight_kg"]

        # If size was already the individual part size (not strip size), avoid over-dividing by strip_qty
        if has_strip_gt1 and rm_weight_kg > 0 and stored_yield >= 50 and calc_part_wt < (rm_weight_kg * 0.35):
            if 0 < calc_part_wt_nodiv <= (rm_weight_kg * 1.02) and calc_part_wt_nodiv > calc_part_wt:
                calc_part_wt = 0.0
                for p_item, item_rec in raw_item_map:
                    sq_item = float((item_rec or {}).get("strip_per_blank_qty") or (item_rec or {}).get("strip_qty") or 1) if isinstance(item_rec, dict) else 1.0
                    if sq_item > 1:
                        p_item["part_weight_kg"] = round(p_item["part_weight_kg"] * sq_item, 2)
                    calc_part_wt += p_item["part_weight_kg"]

        # Conserve physical mass: part weight can never exceed RM weight
        has_missing_part_wt = any(pi.get("qty", 0) > 0 and pi.get("part_weight_kg", 0) <= 0 for pi in parts_list)
        if rm_weight_kg <= 0:
            if calc_part_wt > 0 and 0 < stored_yield <= 100:
                rm_weight_kg = round(calc_part_wt / (stored_yield / 100.0), 2)
                part_weight_kg = round(calc_part_wt, 2)
            else:
                part_weight_kg = 0.0
        elif calc_part_wt <= 0 or calc_part_wt > rm_weight_kg or (has_missing_part_wt and 0 < stored_yield <= 100):
            if 0 < stored_yield <= 100:
                part_weight_kg = round(rm_weight_kg * (stored_yield / 100.0), 2)
            else:
                part_weight_kg = min(round(calc_part_wt, 2), rm_weight_kg)
        else:
            part_weight_kg = round(calc_part_wt, 2)

        # Compute Yield %
        if rm_weight_kg > 0 and part_weight_kg > 0:
            yield_pct = round(min(100.0, (part_weight_kg / rm_weight_kg) * 100.0), 2)
        else:
            yield_pct = round(stored_yield, 2)

        if q:
            haystack = f"{mo_num} {rm_erp} {grade} " + " ".join(p["part_no"] for p in parts_list)
            if q not in haystack.lower():
                continue

        total_rm_wt += rm_weight_kg
        total_part_wt += part_weight_kg
        total_sheets += sheets_used

        rows.append({
            "mo_number": mo_num,
            "erp_mo_number": mo.get("erp_mo_number") or "",
            "date": mo.get("date") or str(mo.get("created_at") or "")[:10],
            "status": mo.get("status") or "",
            "current_stage": mo.get("current_stage") or "",
            "parts": parts_list,
            "rm_erp": rm_erp,
            "grade": grade,
            "sheets_used": round(sheets_used, 2),
            "rm_weight_kg": rm_weight_kg,
            "part_weight_kg": part_weight_kg,
            "scrap_weight_kg": round(max(0.0, rm_weight_kg - part_weight_kg), 2),
            "yield_pct": yield_pct,
        })

    total_rm_wt = round(total_rm_wt, 2)
    total_part_wt = round(total_part_wt, 2)
    monthly_yield_pct = round((total_part_wt / total_rm_wt) * 100.0, 2) if total_rm_wt > 0 else 0.0
    scrap_weight_kg = round(max(0.0, total_rm_wt - total_part_wt), 2)

    return jsonify({
        "summary": {
            "total_mos": len(rows),
            "total_sheets": round(total_sheets, 2),
            "total_rm_weight_kg": total_rm_wt,
            "total_part_weight_kg": total_part_wt,
            "monthly_yield_pct": monthly_yield_pct,
            "scrap_weight_kg": scrap_weight_kg,
        },
        "rows": rows,
    })


@app.route("/api/mo/<mo_number>")
def get_mo_detail(mo_number):
    """Get detailed MO view with complete audit trail"""
    mo = MO_ENGINE.get_mo(mo_number)
    if not mo:
        return jsonify({"error": "Material Order not found"}), 404

    # Ensure recorded endbits from the `endbits` table are attached when `mo.endbits` is empty
    existing_ebs = mo.get("endbits")
    if not existing_ebs or not isinstance(existing_ebs, list) or len(existing_ebs) == 0:
        try:
            eb_rows = MO_ENGINE.list_endbits(mo_number=mo_number)
            if eb_rows:
                mo["endbits"] = eb_rows
        except Exception:
            pass

    is_std = mo.get("is_standard_layout") is not False and str(mo.get("is_standard_layout", "")).lower() not in ("false", "0", "no")
    if is_std and not mo.get("image_url"):
        p_no = mo.get("part_no") or mo.get("base_part") or ""
        rm_erp = str(mo.get("rm_erp") or mo.get("rm_code") or "").strip().lower()
        recs = get_layout_records_for(p_no)
        if recs:
            matched = next(
                (r for r in recs if r.get("image_url") and rm_erp and str(r.get("rm_erp") or "").strip().lower() in rm_erp),
                None
            ) or next((r for r in recs if r.get("image_url")), None)
            if matched:
                mo["image_url"] = matched.get("image_url")
                if not mo.get("layout_record"):
                    mo["layout_record"] = matched

    # Attach live FG RYG status for PEPIPL MOs so all roles see it in View MO
    mo_comp = str(mo.get("company_id") or mo.get("branch_code") or "PEPIPL").strip().upper()
    if mo_comp == "PEPIPL":
        try:
            from fg_reorder_service import fg_reorder_service
            parts_fg_ryg = {}
            p_primary = mo.get("part_no") or mo.get("base_part") or ""
            primary_ryg = fg_reorder_service.get_fg_ryg_status_for_part(p_primary) if p_primary else None
            if p_primary and primary_ryg:
                parts_fg_ryg[p_primary] = primary_ryg
            raw_ps = mo.get("parts") or mo.get("parts_produced") or (mo.get("constraints_status") or {}).get("parts") or []
            if isinstance(raw_ps, list):
                for item in raw_ps:
                    if isinstance(item, dict):
                        ip = item.get("part_no") or item.get("child_part_no") or ""
                        if ip and ip not in parts_fg_ryg:
                            iryg = fg_reorder_service.get_fg_ryg_status_for_part(ip)
                            if iryg:
                                parts_fg_ryg[ip] = iryg
                                if not primary_ryg:
                                    primary_ryg = iryg
            mo["fg_ryg"] = primary_ryg
            mo["parts_fg_ryg"] = parts_fg_ryg
        except Exception:
            pass

    return jsonify(mo)


@app.route("/api/mo/create", methods=["POST"])
def create_mo():
    """Shearing team creates an MO with constraints evaluation & optional document upload"""
    if request.form or (request.content_type and "multipart/form-data" in request.content_type):
        form = request.form
        rm_erp_val = (form.get("rm_erp") or "").strip()
        if not rm_erp_val or rm_erp_val == "__custom__":
            return jsonify({"error": "RM ERP Code is mandatory. Please select a valid RM ERP Code."}), 400

        yield_str = str(form.get("yield_pct", "")).replace("%", "").strip()
        try:
            yield_val = float(yield_str) if yield_str and yield_str.lower() != "n/a" else None
        except ValueError:
            yield_val = None

        is_std = form.get("is_standard_layout", "true").lower() in ("true", "1", "yes")
        rm_str_check = str(rm_erp_val or "").strip().upper()
        layout_name_check = str(form.get("layout_name") or "").strip().upper()
        if (
            "CUSTOM" in rm_str_check or 
            "CUSTOM" in layout_name_check or 
            form.get("is_custom") in ("true", "1", "yes") or
            rm_str_check == "__CUSTOM__"
        ):
            is_std = False

        data = {
            "mo_number": form.get("mo_number"),
            "part_no": form.get("part_no"),
            "base_part": form.get("base_part"),
            "rm_erp": rm_erp_val,
            "grade": form.get("grade"),
            "layout_name": form.get("layout_name"),
            "yield_pct": yield_val,
            "is_standard_layout": is_std,
            "thickness": float(form.get("thickness", 0)) if form.get("thickness") else None,
            "length": float(form.get("length", 0)) if form.get("length") else None,
            "width": float(form.get("width", 0)) if form.get("width") else None,
            "target_qty": int(form.get("target_qty", 1)) if form.get("target_qty") else 1,
            "sheets_required": float(form.get("sheets_required", 1)) if form.get("sheets_required") else 1,
            "notes": form.get("notes", ""),
            "company_id": (form.get("company_id") or "").strip().upper() or None,
            "branch_code": (form.get("branch_code") or "").strip().upper() or None
        }

        # Check if available sheets in Tara ERP / store is 0: MO cannot be produced!
        try:
            rm_rec = clean_db.get_rm(rm_erp_val, branch=data.get("branch_code") or "PEPIPL", company_id=data.get("company_id") or "PEPIPL")
            avail_sheets = float(rm_rec.get("available_sheets") if rm_rec and rm_rec.get("available_sheets") is not None else 0)
            if avail_sheets <= 0:
                return jsonify({
                    "error": f"Cannot produce MO: Available stock for RM {rm_erp_val} is 0 Sheets in Tara ERP. Please select another sheet or layout."
                }), 400
        except Exception as e:
            logger.warning(f"Error checking RM stock in create_mo: {e}")

        # Handle constraints json
        constraints_str = form.get("constraints_status")
        if constraints_str:
            try:
                data["constraints_status"] = json.loads(constraints_str)
            except Exception:
                data["constraints_status"] = {}

        if not data.get("constraints_status"):
            stock_val = form.get("constraint_stock", "true").lower()
            mrp_val = form.get("constraint_mrp", "true").lower()
            rem_val = form.get("constraint_remaining", "true").lower()
            yield_val_c = form.get("constraint_yield", "true").lower()
            stock_ok = stock_val in ("true", "on", "1", "yes")
            mrp_ok = mrp_val in ("true", "on", "1", "yes")
            rem_ok = rem_val in ("true", "on", "1", "yes")
            yield_ok = yield_val_c in ("true", "on", "1", "yes")
            all_ok = stock_ok and mrp_ok and rem_ok
            data["constraints_status"] = {
                "stock_available": stock_ok,
                "mrp_available": mrp_ok,
                "remaining_quota_satisfied": rem_ok,
                "yield_satisfied": yield_ok,
                "all_satisfied": all_ok
            }
        else:
            # Ensure boolean types
            cs = data["constraints_status"]
            cs["stock_available"] = bool(cs.get("stock_available", True))
            cs["mrp_available"] = bool(cs.get("mrp_available", True))
            cs["remaining_quota_satisfied"] = bool(cs.get("remaining_quota_satisfied", True))
            cs["yield_satisfied"] = bool(cs.get("yield_satisfied", True))
            cs["all_satisfied"] = bool(cs.get("all_satisfied", cs["stock_available"] and cs["mrp_available"] and cs["remaining_quota_satisfied"]))

        # Embed yield_pct inside constraints_status JSONB
        if yield_val is not None:
            data["constraints_status"]["yield_pct"] = yield_val

        # Handle endbits json from form
        endbits_str = form.get("endbits")
        if endbits_str:
            try:
                data["endbits"] = json.loads(endbits_str)
            except Exception:
                data["endbits"] = []

        # Handle multi-parts for non-standard layout (to increase yield)
        parts_str = form.get("parts")
        if parts_str:
            try:
                data["parts"] = json.loads(parts_str) if isinstance(parts_str, str) else parts_str
            except Exception:
                data["parts"] = []

        # Handle uploaded document file for non-standard layouts
        if "layout_doc" in request.files:
            file = request.files["layout_doc"]
            if file and file.filename and allowed_file(file.filename):
                import base64
                raw_bytes = file.read()
                filename = secure_filename(f"mo_{int(time.time())}_{file.filename}")
                filepath = os.path.join(MO_UPLOAD_DIR, filename)
                with open(filepath, "wb") as out_f:
                    out_f.write(raw_bytes)
                ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                mime_map = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "svg": "image/svg+xml", "webp": "image/webp", "gif": "image/gif"}
                if ext in mime_map and len(raw_bytes) <= 1_500_000:
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    data["layout_doc_url"] = f"data:{mime_map[ext]};base64,{b64}"
                else:
                    data["layout_doc_url"] = f"/static/uploads/mo_documents/{filename}"
                data["layout_doc_filename"] = file.filename
    else:
        data = request.json or {}
        rm_erp_val = (data.get("rm_erp") or "").strip()
        if not rm_erp_val or rm_erp_val == "__custom__":
            return jsonify({"error": "RM ERP Code is mandatory. Please select a valid RM ERP Code."}), 400
        if "yield_pct" in data and data["yield_pct"] is not None:
            try:
                data["yield_pct"] = float(str(data["yield_pct"]).replace("%", "").strip())
                if "constraints_status" not in data or not isinstance(data["constraints_status"], dict):
                    data["constraints_status"] = {}
                data["constraints_status"]["yield_pct"] = data["yield_pct"]
            except (ValueError, TypeError):
                data["yield_pct"] = None

    created_by = session.get("role") or ""
    if created_by != "shearing":
        return jsonify({"error": "Unauthorized: Only the Shearing Production team can create or produce Material Orders. Other departments have view-only access."}), 403

    company_id = data.get("company_id") or session.get("company_id") or "PEPIPL"
    branch_code = data.get("branch_code") or session.get("branch_code") or company_id
    data["company_id"] = company_id
    data["branch_code"] = branch_code

    try:
        record = MO_ENGINE.create_mo(data, created_by_role=created_by)
        return jsonify(record), 201
    except Exception as e:
        logger.error(f"Error creating MO: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 400


@app.route("/api/mo/create-endbit", methods=["POST"])
def create_endbit_mo():
    """Shearing team creates an MO directly from sheet end bits/offcuts without layouts"""
    created_by = session.get("role") or ""
    if created_by != "shearing":
        return jsonify({"error": "Unauthorized: Only the Shearing Production team can create Material Orders from end bits. Other departments have view-only access."}), 403
    if request.form or (request.content_type and "multipart/form-data" in request.content_type):
        data = request.form.to_dict()
        if "layout_doc" in request.files:
            file = request.files["layout_doc"]
            if file and file.filename and allowed_file(file.filename):
                filename = secure_filename(f"mo_eb_{int(time.time())}_{file.filename}")
                filepath = os.path.join(MO_UPLOAD_DIR, filename)
                file.save(filepath)
                data["layout_doc_url"] = f"/static/uploads/mo_documents/{filename}"
                data["layout_doc_filename"] = file.filename
    else:
        data = request.json or {}

    record, err = MO_ENGINE.create_mo_from_endbit(data, created_by_role=created_by)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(record), 201


@app.route("/api/agent/endbit-capacity", methods=["GET", "POST"])
def calculate_endbit_capacity_endpoint():
    """
    AI Agent endpoint to calculate maximum parts that can be produced within
    selected end-bits without exceeding the end-bit dimensions.
    """
    if request.method == "POST":
        data = request.json or request.form.to_dict() or {}
    else:
        data = request.args.to_dict()

    endbit_id = data.get("endbit_id")
    eb_l = float(data.get("endbit_length") or data.get("offcut_length") or data.get("length") or 0)
    eb_w = float(data.get("endbit_width") or data.get("offcut_width") or data.get("width") or 0)
    eb_t = float(data.get("endbit_thickness") or data.get("thickness") or 4.8)
    eb_count = int(data.get("endbits_count") or data.get("endbits_used") or 1)

    # If endbit_id provided, look up from MO_ENGINE endbit records if dimensions not supplied
    if endbit_id and (eb_l == 0 or eb_w == 0) and MO_ENGINE and hasattr(MO_ENGINE, "endbit_records"):
        eb_rec = MO_ENGINE.endbit_records.get(endbit_id)
        if eb_rec:
            eb_l = float(eb_rec.get("length") or 0)
            eb_w = float(eb_rec.get("width") or 0)
            eb_t = float(eb_rec.get("thickness") or eb_t)

    # Check if multi-parts payload provided
    parts_payload = data.get("parts")
    if parts_payload:
        if isinstance(parts_payload, str):
            try:
                parts_list = json.loads(parts_payload)
            except Exception:
                parts_list = []
        else:
            parts_list = parts_payload
        if parts_list:
            res = ENDBIT_CAPACITY_AGENT.calculate_multi_part_capacity(
                endbit_length=eb_l,
                endbit_width=eb_w,
                endbit_thickness=eb_t,
                endbits_count=eb_count,
                parts_list=parts_list
            )
            return jsonify(res)

    # Single part calculation
    b_l = float(data.get("blank_length") or data.get("cut_length") or 0)
    b_w = float(data.get("blank_width") or data.get("cut_width") or 0)
    b_t = float(data.get("blank_thickness") or eb_t)
    part_no = data.get("part_no")
    target_qty = int(data.get("target_qty") or data.get("no_of_parts") or 0) if data.get("target_qty") or data.get("no_of_parts") else None

    res = ENDBIT_CAPACITY_AGENT.calculate_endbit_capacity(
        endbit_length=eb_l,
        endbit_width=eb_w,
        endbit_thickness=eb_t,
        endbits_count=eb_count,
        blank_length=b_l,
        blank_width=b_w,
        blank_thickness=b_t,
        part_no=part_no,
        target_qty=target_qty
    )
    return jsonify(res)


@app.route("/api/agent/suggest-rm-alternatives", methods=["GET", "POST"])
def suggest_rm_alternatives():
    """
    AI Agent endpoint: Evaluates RM shortages and returns ranked alternative RM recommendations,
    including alternative verified CAD layouts, in-stock store sheet sizes, and offcut salvage options.
    """
    if request.method == "POST":
        params = request.json or request.form.to_dict() or {}
    else:
        params = request.args.to_dict()

    part_no = params.get("part_no", "").strip()
    current_rm = params.get("rm_erp", "").strip()
    target_qty = int(params.get("target_qty") or 1)
    sheets_needed = int(params.get("sheets_needed") or 1)
    thickness = params.get("thickness")
    grade = params.get("grade")
    current_onhand = params.get("onhand_stock")
    if current_onhand is not None:
        try:
            current_onhand = float(current_onhand)
        except Exception:
            current_onhand = None

    company_id = session.get("company_id") or request.args.get("company_id") or params.get("company_id") or "PEPIPL"
    branch = params.get("branch") or session.get("branch_code") or company_id
    analysis = RM_ADVISOR_AGENT.analyze_rm_shortage_and_suggest(
        part_no=part_no,
        current_rm=current_rm,
        target_qty=target_qty,
        sheets_needed=sheets_needed,
        thickness=thickness,
        grade=grade,
        current_onhand=current_onhand,
        branch=branch,
        company_id=company_id
    )
    if isinstance(analysis, dict) and "recommendations" in analysis:
        analysis["recommendations"] = [
            r for r in analysis["recommendations"]
            if float(r.get("onhand_stock") or r.get("available_qty") or 0.0) > 0
        ]
        analysis["total_alternatives_found"] = len(analysis["recommendations"])
    return jsonify(analysis)


@app.route("/api/agent/purchase-advisor", methods=["GET", "POST"])
def api_purchase_advisor():
    """
    AI Purchase Decision Agent endpoint:
    Evaluates failing constraints (RM store shortage, MRP monthly schedule deficits, quota violations)
    for a Material Order and generates an executive procurement decision, PO sizing,
    in-stock substitution clearance, and 1-click signoff remarks.
    """
    if request.method == "POST":
        params = request.json or request.form.to_dict() or {}
    else:
        params = request.args.to_dict()

    mo_number = params.get("mo_number", "").strip()
    mo_record = {}
    if mo_number and MO_ENGINE:
        mo_record = MO_ENGINE.get_mo(mo_number) or {}

    merged_data = dict(mo_record) if mo_record else {}
    for k, v in params.items():
        if v is not None and v != "":
            merged_data[k] = v

    analysis = PURCHASE_ADVISOR_AGENT.analyze_order_and_decide(merged_data)
    return jsonify(analysis)


# =====================================================================
# Production Planner Agent Routes (Yield, Scrap & Cutting Plans)
# =====================================================================
@app.route("/api/analytics/monthly-yield")
def api_monthly_yield():
    """Returns monthly material yield performance analytics."""
    month = request.args.get("month")
    res = PRODUCTION_PLANNER_AGENT.analyze_monthly_yield(month)
    return jsonify(res)


@app.route("/api/analytics/monthly-scrap")
def api_monthly_scrap():
    """Returns monthly scrap generated, wastage cost, and end-bit recovery metrics."""
    month = request.args.get("month")
    res = PRODUCTION_PLANNER_AGENT.analyze_monthly_scrap(month)
    return jsonify(res)


@app.route("/api/analytics/cutting-plan")
def api_cutting_plan():
    """Generates comprehensive shop-floor cutting and production plan for a part."""
    part_no = request.args.get("part") or request.args.get("part_no") or request.args.get("query")
    target_qty = int(request.args.get("qty")) if request.args.get("qty") else None
    rm_erp = request.args.get("rm_erp")
    res = PRODUCTION_PLANNER_AGENT.generate_cutting_plan(part_query=part_no, target_qty=target_qty, rm_erp=rm_erp)
    return jsonify(res)


@app.route("/api/optimizer/2d-cut-list", methods=["POST", "GET"])
def optimize_2d_cut_list():
    """
    OptiCutter-inspired 2D Guillotine Cut-List Nesting & Yield Optimizer endpoint.
    Calculates exact blank placements, yield %, scrap, and OptiCutter export formats.
    Supports single-part and multi-part batch nesting.
    """
    if request.method == "POST":
        params = request.get_json(silent=True) or request.form.to_dict() or {}
    else:
        params = request.args.to_dict()

    sheet_l = float(params.get("sheet_length") or params.get("length") or 0.0)
    sheet_w = float(params.get("sheet_width") or params.get("width") or 0.0)
    blank_l = float(params.get("blank_length") or params.get("cut_length") or 0.0)
    blank_w = float(params.get("blank_width") or params.get("cut_width") or 0.0)
    part_no = str(params.get("part_no") or "Part")
    strategy_mode = (params.get("strategy") or params.get("strategy_mode") or "auto").strip().lower()
    kerf = float(params.get("kerf") or 0.0)
    target_qty = int(params.get("target_qty")) if params.get("target_qty") else None
    can_rotate = bool(params.get("can_rotate", True))

    parts = params.get("parts")
    if isinstance(parts, str):
        try:
            parts = json.loads(parts)
        except Exception:
            parts = None

    result = CUT_OPTIMIZER_2D.optimize_nesting(
        sheet_length=sheet_l,
        sheet_width=sheet_w,
        blank_length=blank_l,
        blank_width=blank_w,
        part_no=part_no,
        strategy_mode=strategy_mode,
        kerf=kerf,
        target_qty=target_qty,
        can_rotate=can_rotate,
        parts=parts
    )
    return jsonify(result)



@app.route("/api/mo/<mo_number>/approve", methods=["POST"])
def approve_mo(mo_number):
    """Approve an MO and advance workflow to next stage"""
    body = request.json or {}
    role = session.get("role") or ""
    remarks = body.get("remarks", "Approved")
    erp_mo_number = body.get("erp_mo_number") or request.args.get("erp_mo_number")
    mo, err = MO_ENGINE.approve_mo(mo_number, role, remarks, erp_mo_number=erp_mo_number)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/mo/<mo_number>/reject", methods=["POST"])
def reject_mo(mo_number):
    """Reject an MO with required reason"""
    body = request.json or {}
    role = session.get("role") or ""
    reason = body.get("reason", "")
    mo, err = MO_ENGINE.reject_mo(mo_number, role, reason)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


def _extract_mo_edit_payload():
    """Extract JSON or multipart form payload (with optional layout_doc upload) for MO edit/resubmit."""
    if request.form or (request.content_type and "multipart/form-data" in request.content_type):
        data = request.form.to_dict()
        if "layout_doc" in request.files:
            file = request.files["layout_doc"]
            if file and file.filename and allowed_file(file.filename):
                filename = secure_filename(f"mo_rev_{int(time.time())}_{file.filename}")
                filepath = os.path.join(MO_UPLOAD_DIR, filename)
                file.save(filepath)
                data["layout_doc_url"] = f"/static/uploads/mo_documents/{filename}"
                data["layout_doc_filename"] = file.filename
        return data
    return request.json or {}


@app.route("/api/mo/<mo_number>/resubmit", methods=["POST"])
def resubmit_mo_endpoint(mo_number):
    """Shearing team edits and resubmits a rejected Material Order back into approval workflow"""
    role = session.get("role") or ""
    if role != "shearing":
        return jsonify({"error": "Unauthorized: Only the Shearing Production team can edit and resubmit Material Orders."}), 403

    data = _extract_mo_edit_payload()
    mo, err = MO_ENGINE.resubmit_mo(mo_number, data, role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/mo/<mo_number>/edit", methods=["POST"])
def edit_mo_endpoint(mo_number):
    """Shearing team edits a newly created Material Order before any approval has been given"""
    role = session.get("role") or ""
    if role != "shearing":
        return jsonify({"error": "Unauthorized: Only the Shearing Production team can edit Material Orders."}), 403

    data = _extract_mo_edit_payload()
    mo, err = MO_ENGINE.edit_mo(mo_number, data, role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/mo/<mo_number>/cancel", methods=["POST"])
def cancel_mo_endpoint(mo_number):
    """Shearing or ERP team cancels an unnecessary Material Order before ERP release"""
    role = session.get("role") or ""
    if role not in ("shearing", "erp"):
        return jsonify({"error": "Unauthorized: Only Shearing or ERP teams can cancel Material Orders."}), 403

    body = request.json or {}
    reason = body.get("reason") or body.get("remarks") or ""
    mo, err = MO_ENGINE.cancel_mo(mo_number, role=role, reason=reason)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/mo/<mo_number>/complete", methods=["POST"])
def complete_mo_endpoint(mo_number):
    """Mark an MO as executed and update respective database tables in real-time"""
    body = request.json or {}
    role = session.get("role") or ""
    if role != "erp":
        return jsonify({"error": "Unauthorized: Only the ERP Team can complete and release Material Orders."}), 403
    remarks = body.get("remarks", "Executed and released to live ERP")
    erp_mo_number = body.get("erp_mo_number") or request.args.get("erp_mo_number")
    mo, updates_summary = MO_ENGINE.complete_mo(mo_number, role=role, remarks=remarks, erp_mo_number=erp_mo_number)
    if not mo:
        return jsonify({"error": updates_summary if isinstance(updates_summary, str) else "Failed to complete MO."}), 400
    return jsonify({
        "success": True,
        "mo": mo,
        "db_updates": updates_summary
    })


# =====================================================================
# End Bits & Offcuts Recovery API Endpoints
# =====================================================================
@app.route("/api/endbits")
def get_endbits():
    """List recorded end bits / offcuts with optional filters and company_id scoping"""
    status = request.args.get("status")
    grade = request.args.get("grade")
    mo = request.args.get("mo")
    q = request.args.get("q")
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    endbits = MO_ENGINE.list_endbits(status=status, grade=grade, mo_number=mo, search=q, company_id=company_id)
    return jsonify(endbits)


@app.route("/api/endbits/stats")
def get_endbit_stats():
    """Get KPI summary statistics for the End Bits Store scoped by company_id"""
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    stats = MO_ENGINE.get_endbit_stats(company_id=company_id)
    return jsonify(stats)


@app.route("/api/endbits/manual-add", methods=["POST"])
def add_manual_endbit_endpoint():
    """Manually add an offcut / end-bit into the store inventory for future use"""
    body = request.json or request.form.to_dict() or {}
    role = session.get("role") or ""
    if role != "shearing":
        return jsonify({"error": "Unauthorized: Only the Shearing Production team can add end bits to the inventory. Other departments have view-only access."}), 403
    record, err = MO_ENGINE.add_manual_endbit(body, created_by_role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(record), 201


@app.route("/api/clean/rms")
def get_clean_rms():
    """Return matching RM sheets for the Add/Edit Part modal Standard RM dropdown."""
    grade = (request.args.get("grade") or "").strip().upper() or None
    thk_raw = request.args.get("thickness")
    try:
        thk = float(thk_raw) if thk_raw not in (None, "", "0", "0.0") else None
    except (ValueError, TypeError):
        thk = None
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"

    rms = []
    seen = set()

    # 1. Fetch live Tara ERP RM sheets including 0-stock for exact (grade, thickness)
    if thk is not None:
        try:
            from tara_erp_client import tara_erp_client
            erp_rms = tara_erp_client.fetch_rm_sheet_details(
                thickness=thk,
                grade=grade,
                branch_code=company_id,
                include_zero_stock=True
            ) or []
            for r in erp_rms:
                rc = (r.get("rm_code") or "").strip()
                if rc and rc not in seen:
                    seen.add(rc)
                    rms.append(r)
        except Exception:
            pass

    # 2. Merge matching rows from Supabase rm table (strictly keeping thickness/grade filter)
    db_rms = clean_db.get_rms_by_spec(grade=grade, thickness=thk, branch=company_id, company_id=company_id) or []
    for r in db_rms:
        rc = (r.get("rm_code") or "").strip()
        if rc and rc not in seen:
            seen.add(rc)
            rms.append(r)

    # 3. Only if still empty and both grade & thk were given, relax grade (keep thickness!)
    if not rms and grade and thk is not None:
        rms = clean_db.get_rms_by_spec(grade=None, thickness=thk, branch=company_id, company_id=company_id) or []
    elif not rms and thk is None:
        rms = clean_db.get_rms_by_spec(grade=grade, thickness=None, branch=company_id, company_id=company_id) or []

    return jsonify(rms)


@app.route("/api/rm/create", methods=["POST"])
def add_rm_endpoint():
    """ERP team adds a new Raw Material sheet to store master"""
    body = request.json or request.form.to_dict() or {}
    role = (session.get("role") or "").strip().lower()
    if role != "erp":
        return jsonify({"error": "Unauthorized: Only the ERP Team can add new Raw Material sheets to Master Data."}), 403

    cid = (body.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if cid == "PEPI2":
        cid = "PEI2"
    body["company_id"] = cid
    res = clean_db.create_rm(body)
    if not res.get("success"):
        return jsonify({"error": res.get("error", "Failed to create RM sheet")}), 400
    if hasattr(MO_ENGINE, "_db_tables_cache_by_co"):
        MO_ENGINE._db_tables_cache_by_co.clear()
    return jsonify(res), 201


@app.route("/api/rm/update", methods=["POST"])
def update_rm_endpoint():
    """ERP team edits an existing Raw Material sheet in store master"""
    body = request.json or request.form.to_dict() or {}
    role = (session.get("role") or "").strip().lower()
    if role != "erp":
        return jsonify({"error": "Unauthorized: Only the ERP Team can edit Raw Material sheets."}), 403

    body["company_id"] = session.get("company_id") or body.get("company_id") or ""
    res = clean_db.update_rm(body)
    if not res.get("success"):
        return jsonify({"error": res.get("error", "Failed to update RM sheet")}), 400
    return jsonify(res), 200


@app.route("/api/part/create", methods=["POST"])
def add_part_endpoint():
    """ERP team adds a new Part master to the engineering catalog"""
    body = request.json or request.form.to_dict() or {}
    role = (session.get("role") or "").strip().lower()
    if role != "erp":
        return jsonify({"error": "Unauthorized: Only the ERP Team can add new Part specifications to Master Data."}), 403

    cid = (body.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if cid == "PEPI2":
        cid = "PEI2"
    body["company_id"] = cid
    res = clean_db.create_part(body)
    if not res.get("success"):
        return jsonify({"error": res.get("error", "Failed to create Part")}), 400
    if hasattr(MO_ENGINE, "_db_tables_cache_by_co"):
        MO_ENGINE._db_tables_cache_by_co.clear()

    # Live update in-memory PARTS and autocomplete dictionary so UI immediately finds it
    part_no = (body.get("part_no") or "").strip()
    if part_no:
        PARTS[part_no] = {
            "part_no": part_no,
            "base_part": body.get("base_part") or part_no.split(" - ")[0],
            "part_desc": body.get("part_desc", ""),
            "grade": body.get("grade", "HR"),
            "thickness": float(body.get("thickness", 0)),
            "length": float(body.get("length", 0)),
            "width": float(body.get("width", 0)),
            "offtake": int(body.get("offtake", 1)),
            "strip_per_blank_qty": int(body.get("strip_per_blank_qty", 1)),
            "standard_rm": body.get("standard_rm") or None,
            "records": []
        }
        NORM_PARTS[normalize_key(part_no)] = part_no

    return jsonify(res), 201


@app.route("/api/part/update", methods=["POST"])
def update_part_endpoint():
    """ERP team edits an existing Part master in the engineering catalog"""
    body = request.json or request.form.to_dict() or {}
    role = (session.get("role") or "").strip().lower()
    if role != "erp":
        return jsonify({"error": "Unauthorized: Only the ERP Team can edit Part specifications."}), 403

    body["company_id"] = session.get("company_id") or body.get("company_id") or ""
    res = clean_db.update_part(body)
    if not res.get("success"):
        return jsonify({"error": res.get("error", "Failed to update Part")}), 400

    part_no = (body.get("part_no") or "").strip()
    if part_no and part_no in PARTS:
        PARTS[part_no].update({
            "part_desc": body.get("part_desc", PARTS[part_no].get("part_desc", "")),
            "grade": body.get("grade", PARTS[part_no].get("grade", "HR")),
            "thickness": float(body.get("thickness", PARTS[part_no].get("thickness", 0))),
            "length": float(body.get("length", PARTS[part_no].get("length", 0))),
            "width": float(body.get("width", PARTS[part_no].get("width", 0))),
            "offtake": int(body.get("offtake", PARTS[part_no].get("offtake", 1))),
            "strip_per_blank_qty": int(body.get("strip_per_blank_qty", PARTS[part_no].get("strip_per_blank_qty", 1))),
            "standard_rm": body.get("standard_rm") or None,
        })

    return jsonify(res), 200


@app.route("/api/mrp/create", methods=["POST"])
def add_mrp_endpoint():
    """ERP team adds or updates an MRP Demand Schedule Target"""
    body = request.json or request.form.to_dict() or {}
    role = session.get("role") or ""
    if role != "erp":
        return jsonify({"error": "Unauthorized: Only the ERP Team can manage MRP Monthly Schedules."}), 403

    company_id = session.get("company_id") or "PEPIPL"
    body["company_id"] = company_id
    res = clean_db.create_or_update_mrp(body)
    if not res.get("success"):
        return jsonify({"error": res.get("error", "Failed to save MRP schedule")}), 400
    return jsonify(res), 201


@app.errorhandler(500)
def handle_api_500(err):
    if (request.path or "").startswith("/api/"):
        orig = getattr(err, "original_exception", err)
        return jsonify({"error": f"{type(orig).__name__}: {str(orig)}"}), 500
    return "<h1>Internal Server Error</h1>", 500


@app.route("/api/mrp/upload-csv", methods=["POST"])
def upload_mrp_csv_endpoint():
    """ERP team bulk uploads monthly MRP demand & stock schedules via CSV"""
    try:
        role = (session.get("role") or "").strip().lower()
        if role != "erp":
            return jsonify({"error": "Unauthorized: Only the ERP Team can upload MRP schedules."}), 403

        company_id = session.get("company_id") or "PEPIPL"
        month_year = request.form.get("month_year") or request.args.get("month_year") or datetime.now().strftime("%Y-%m")

        rows = []
        # 1. Check for JSON payload (client-side pre-parsed rows)
        if request.is_json:
            payload = request.get_json(silent=True) or {}
            rows = payload.get("rows") or []
            month_year = payload.get("month_year") or month_year
        # 2. Check for multipart/form-data CSV file
        elif "file" in request.files:
            uploaded_file = request.files["file"]
            if not uploaded_file.filename:
                return jsonify({"error": "No CSV file selected"}), 400

            import csv
            import io
            content = uploaded_file.stream.read().decode("utf-8-sig", errors="replace")
            stream = io.StringIO(content)
            reader = csv.DictReader(stream)
            for r in reader:
                clean_r = {str(k).strip(): str(v).strip() for k, v in r.items() if k is not None}
                rows.append(clean_r)

        if not rows:
            return jsonify({"error": "No valid data rows found in uploaded CSV. Please check columns."}), 400

        res = clean_db.bulk_import_mrp(rows, company_id=company_id, default_month_year=month_year)
        if not res.get("success"):
            return jsonify({"error": res.get("error", "Failed to import MRP CSV")}), 400
        return jsonify(res), 200
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"MRP CSV import exception: {type(e).__name__}: {str(e)}"}), 500


# ============================================================================
# RAW MATERIAL REORDER LEVEL & DYNAMIC RYG MONITOR ENDPOINTS
# ============================================================================

from reorder_level_service import reorder_level_service

@app.route("/api/reorder-level", methods=["GET"])
def get_reorder_level_endpoint():
    """
    Returns dynamic RYG inventory table & summary metrics for AL or VST
    Parameters:
    - customer: 'AL' (default) or 'VST'
    - q: search query string
    - status: filter by RYG status ('BLACK', 'RED', 'YELLOW', 'GREEN', 'WHITE', 'ALL')
    - grade: optional grade filter
    """
    customer = (request.args.get("customer") or "AL").strip().upper()
    if customer not in ("AL", "VST"):
        customer = "AL"

    q = request.args.get("q", "")
    status_filter = request.args.get("status", "ALL")
    grade_filter = request.args.get("grade", "")

    data = reorder_level_service.get_reorder_level_data(
        customer=customer,
        search_query=q,
        status_filter=status_filter,
        grade_filter=grade_filter,
    )
    return jsonify(data)


@app.route("/api/fg-reorder-level", methods=["GET"])
def get_fg_reorder_level_endpoint():
    """Returns live FG RYG inventory table & summary metrics from FG RYG Norms.xlsx + Stock_Details/ API."""
    from fg_reorder_service import fg_reorder_service
    group = (request.args.get("group") or "INHOUSE").strip().upper()
    q = request.args.get("q", "")
    status_filter = request.args.get("status", "ALL")
    refresh = str(request.args.get("refresh", "false")).lower() in ("true", "1", "yes")
    data = fg_reorder_service.get_fg_ryg_data(
        group=group,
        search_query=q,
        status_filter=status_filter,
        force_refresh=refresh
    )
    return jsonify(data)


@app.route("/api/reorder-level/update-stock", methods=["POST"])
def update_reorder_level_stock_endpoint():
    """Allows updating physical sheet stock count for an RM code dynamically"""
    body = request.json or request.form.to_dict() or {}
    rm_code = body.get("rm_code")
    sheet_stock = body.get("sheet_stock")
    if not rm_code or sheet_stock is None:
        return jsonify({"error": "rm_code and sheet_stock are required"}), 400
    try:
        stock_val = float(sheet_stock)
        if stock_val < 0:
            return jsonify({"error": "sheet_stock cannot be negative"}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "sheet_stock must be a valid number"}), 400

    res = reorder_level_service.update_stock(rm_code, stock_val)
    return jsonify(res)


@app.route("/api/reorder-level/update-max-qty", methods=["POST"])
def update_reorder_level_max_qty_endpoint():
    """Allows updating Max Qty threshold for an RM code dynamically"""
    body = request.json or request.form.to_dict() or {}
    rm_code = body.get("rm_code")
    max_qty = body.get("max_qty")
    if not rm_code or max_qty is None:
        return jsonify({"error": "rm_code and max_qty are required"}), 400
    try:
        max_val = float(max_qty)
        if max_val <= 0:
            return jsonify({"error": "max_qty must be greater than zero"}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "max_qty must be a valid number"}), 400

    res = reorder_level_service.update_max_qty(rm_code, max_val)
    return jsonify(res)


@app.route("/api/reorder-level/export-excel", methods=["GET"])
def export_reorder_level_excel_endpoint():
    """Exports Unit 1 (PEPIPL) AL or VST RYG table as formatted Excel (.xlsx) with highlighted RYG colors"""
    from flask import Response
    customer = (request.args.get("customer") or "AL").strip().upper()
    cust_label = "VST" if customer == "VST" else "AL"
    q = request.args.get("q", "")
    status_filter = request.args.get("status", "ALL")
    excel_bytes = reorder_level_service.generate_excel_report(
        customer=cust_label, search_query=q, status_filter=status_filter
    )
    today_str = datetime.now().strftime("%Y-%m-%d")
    return Response(
        excel_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=PEPIPL_{cust_label}_RM_RYG_{today_str}.xlsx"}
    )


@app.route("/api/reorder-level/export-csv", methods=["GET"])
def export_reorder_level_csv_endpoint():
    """Exports Unit 1 (PEPIPL) AL or VST RYG table as CSV download"""
    import csv, io
    from flask import Response
    customer = (request.args.get("customer") or "AL").strip().upper()
    cust_label = "VST" if customer == "VST" else "AL"
    q = request.args.get("q", "")
    status_filter = request.args.get("status", "ALL")
    data = reorder_level_service.get_reorder_level_data(
        customer=cust_label, search_query=q, status_filter=status_filter
    )
    items = data.get("items", [])

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Sl.No.", "ITEM DESCRIPTIONS", "Max QTY (KGS)", "SHEET STOCK", "STOCK IN KGS", "STOCK %", "RYG STATUS", "ACTION NOTE"])
    for it in items:
        writer.writerow([
            it["sl_no"],
            it["rm_code"],
            it["max_qty"],
            it["sheet_stock"],
            it["stock_in_kgs"],
            f"{it['ratio_pct']}%",
            it["status"],
            it["action_note"]
        ])

    csv_data = output.getvalue()
    today_str = datetime.now().strftime("%Y-%m-%d")
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=PEPIPL_{cust_label}_RM_RYG_{today_str}.csv"}
    )



@app.route("/api/endbits/<endbit_id>")
def get_endbit_detail(endbit_id):
    """Get single end bit with its parts creation history"""
    eb = MO_ENGINE.get_endbit(endbit_id)
    if not eb:
        return jsonify({"error": "End bit not found"}), 404
    return jsonify(eb)


@app.route("/api/endbits/<endbit_id>/produce-part", methods=["POST"])
def produce_part_from_endbit_endpoint(endbit_id):
    """Produce parts from an existing end bit and record the transaction"""
    body = request.json or {}
    role = session.get("role") or ""
    if role != "shearing":
        return jsonify({"error": "Unauthorized: Only the Shearing Production team can produce parts or create Material Orders from end bits. Other departments have view-only access."}), 403
    updated_eb, tx_entry, err = MO_ENGINE.produce_part_from_endbit(endbit_id, body, role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify({
        "success": True,
        "message": f"Successfully produced {tx_entry['parts_produced']} units of {tx_entry['part_no']} from end bit {endbit_id}",
        "endbit": updated_eb,
        "transaction": tx_entry,
        "record": {
            "part_no": tx_entry.get("part_no"),
            "total_parts_produced": tx_entry.get("parts_produced"),
            "cutting_order_no": tx_entry.get("cutting_order_no") or tx_entry.get("mo_number"),
            "endbits_used": tx_entry.get("endbits_used"),
            "remaining_endbits": updated_eb.get("available_qty")
        }
    })


@app.route("/api/parts/search-blank")
def search_parts_blank():
    """Search master parts with cut blank dimensions (T*L*W) for fit check in end bit recovery & Laser layouts"""
    q = (request.args.get("q") or request.args.get("query") or "").strip()
    if not q:
        return jsonify([])
    company_id = (request.args.get("company_id") or request.args.get("branch") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"

    results = []
    seen = set()

    # 1. Prioritize live Supabase public.parts (scoped by company_id, includes all Unit 1, Unit 2 & newly added parts)
    if clean_db.SUPABASE_URL and clean_db.SUPABASE_KEY:
        try:
            db_parts = clean_db.search_parts(query=q, limit=25, company_id=company_id) or []
            for p in db_parts:
                p_no = (p.get("part_no") or "").strip()
                if not p_no or p_no in seen:
                    continue
                seen.add(p_no)
                b_thick = float(p.get("thickness") or 0)
                b_len = float(p.get("length") or 0)
                b_wid = float(p.get("width") or 0)
                wt = float(p.get("weight") or 0)
                if wt <= 0 and b_thick > 0 and b_len > 0 and b_wid > 0:
                    wt = round((b_thick * b_len * b_wid * 7.85) / 1000000.0, 3)
                results.append({
                    "part_no": p_no,
                    "base_part": p_no.split("_")[0].split(" - ")[0],
                    "part_desc": p.get("part_desc") or "",
                    "cut_blank": f"{b_len}*{b_wid}*{b_thick}" if (b_len and b_wid and b_thick) else "",
                    "thickness": b_thick,
                    "length": b_len,
                    "width": b_wid,
                    "blank_length": b_len,
                    "blank_width": b_wid,
                    "grade": (p.get("grade") or "").strip().upper(),
                    "offtake": p.get("offtake") or 1,
                    "weight": wt,
                    "blank_weight": wt
                })
        except Exception as e:
            print("search_parts_blank supabase error:", e)

    if company_id == "PEI2":
        return jsonify(results[:25])

    q_norm = normalize_key(q)
    for p_no in PARTS:
        if q_norm in normalize_key(p_no):
            if p_no not in seen:
                seen.add(p_no)
                records = PARTS[p_no]["records"]
                r0 = records[0] if records else {}
                cb = r0.get("cut_blank") or ""
                p1 = r0.get("part1") or {}
                bs = p1.get("blank_size") or {}
                b_thick = bs.get("thickness") or r0.get("thickness")
                b_len = bs.get("length")
                b_wid = bs.get("width")

                # If blank length/width missing, parse cut_blank string (Length*Width*Thickness or T*L*W)
                if (not b_len or not b_wid) and cb:
                    nums = [float(x) for x in re.findall(r'[\d.]+', cb)]
                    if len(nums) >= 3:
                        t_cand = float(b_thick or 0)
                        if t_cand > 0 and t_cand in nums:
                            rem = [n for n in nums if n != t_cand or nums.count(n) > 1]
                            b_len = max(rem) if rem else nums[0]
                            b_wid = min(rem) if rem else nums[1]
                        else:
                            s_nums = sorted(nums)
                            b_thick = s_nums[0]
                            b_len = max(s_nums[1], s_nums[2])
                            b_wid = min(s_nums[1], s_nums[2])
                    elif len(nums) == 2:
                        b_len = max(nums[0], nums[1])
                        b_wid = min(nums[0], nums[1])

                b_len = float(b_len or 0)
                b_wid = float(b_wid or 0)
                b_thick = float(b_thick or 0)

                results.append({
                    "part_no": p_no,
                    "base_part": PARTS[p_no]["base_part"],
                    "cut_blank": cb or (f"{b_len}*{b_wid}*{b_thick}" if b_len and b_wid else ""),
                    "thickness": b_thick,
                    "length": b_len,
                    "width": b_wid,
                    "blank_length": b_len,
                    "blank_width": b_wid,
                    "grade": r0.get("grade") or "YS",
                    "blank_weight": p1.get("blank_weight")
                })
        if len(results) >= 15:
            break
    return jsonify(results)



@app.route("/api/db/tables")
def get_db_tables():
    """Get real-time list of all 7 database tables with live row counts"""
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    tables = MO_ENGINE.get_db_tables_overview(company_id=company_id)
    return jsonify({"tables": tables})


@app.route("/api/db/table/<table_name>")
def get_db_table_records(table_name):
    """Fetch paginated records from a database table with live search"""
    page = request.args.get("page", 1)
    limit = request.args.get("limit", 25)
    query = request.args.get("q", "")
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    data, err = MO_ENGINE.get_db_table_data(table_name, page=page, limit=limit, search_query=query, company_id=company_id)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(data)


@app.route("/api/mo/export")
def export_mos():
    """Export filtered Material Orders as a downloadable PDF report (or CSV if format=csv)"""
    import io
    from flask import Response

    fmt = (request.args.get("format") or "pdf").lower()
    role = request.args.get("role")
    stage = request.args.get("stage")
    status = request.args.get("status")
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")
    search = (request.args.get("q") or "").strip().lower()
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"

    mos = MO_ENGINE.list_mos(role=role, stage=stage, status=status, company_id=company_id)
    if not status or status.strip().upper() != "CANCELLED":
        mos = [m for m in mos if str(m.get("status") or "").upper() != "CANCELLED"]

    if search:
        mos = [
            m for m in mos if (
                search in (m.get("mo_number") or "").lower() or
                search in (m.get("part_no") or "").lower() or
                search in (m.get("rm_erp") or "").lower() or
                search in (m.get("base_part") or "").lower()
            )
        ]

    if from_date:
        mos = [m for m in mos if (m.get("created_at") or "")[:10] >= from_date]
    if to_date:
        mos = [m for m in mos if (m.get("created_at") or "")[:10] <= to_date]

    layout_type = request.args.get("layout_type")
    if layout_type == "standard":
        mos = [m for m in mos if m.get("is_standard_layout") is not False]
    elif layout_type == "non_standard":
        mos = [m for m in mos if m.get("is_standard_layout") is False]

    today_str = time.strftime("%Y-%m-%d")

    # CSV Format option
    if fmt == "csv":
        import csv
        output = io.StringIO()
        output.write("\ufeff")  # UTF-8 BOM for Excel
        writer = csv.writer(output)

        writer.writerow([
            "MO Number", "Date Created", "Part Number", "Base Part", "RM ERP Code",
            "Grade", "Thickness (mm)", "Length (mm)", "Width (mm)", "Sheets Required",
            "Target Quantity (Units)", "Layout Type", "Layout Name / Plan",
            "Current Stage", "Status", "Workflow Route", "Stock Met", "Yield Met", "Notes"
        ])

        for m in mos:
            constraints = m.get("constraints_status") or {}
            writer.writerow([
                m.get("mo_number", ""),
                m.get("created_at", ""),
                m.get("part_no", ""),
                m.get("base_part", ""),
                m.get("rm_erp", ""),
                m.get("grade", ""),
                m.get("thickness", ""),
                m.get("length", ""),
                m.get("width", ""),
                m.get("sheets_required", 1),
                m.get("target_qty", 1),
                "Standardized" if m.get("is_standard_layout") else "Non-Standard",
                m.get("layout_name", ""),
                m.get("current_stage", ""),
                m.get("status", ""),
                m.get("workflow_path", ""),
                "YES" if constraints.get("stock_available") else "NO",
                "YES" if constraints.get("yield_satisfied") else "NO",
                m.get("notes", "")
            ])

        csv_data = output.getvalue()
        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=Material_Orders_Report_{today_str}.csv"}
        )

    # Default: Professional PDF Report via ReportLab
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

    pdf_buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        pdf_buffer,
        pagesize=landscape(A4),
        leftMargin=18,
        rightMargin=18,
        topMargin=18,
        bottomMargin=18
    )
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=15,
        leading=18,
        textColor=colors.HexColor('#0f172a')
    )
    subtitle_style = ParagraphStyle(
        'DocSubtitle',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8,
        textColor=colors.HexColor('#64748b'),
        leading=11
    )
    cell_style = ParagraphStyle(
        'CellText',
        fontName='Helvetica',
        fontSize=6.5,
        leading=8.5,
        textColor=colors.HexColor('#1e293b')
    )
    header_cell_style = ParagraphStyle(
        'HeaderCell',
        fontName='Helvetica-Bold',
        fontSize=7,
        leading=9,
        textColor=colors.white
    )

    elements = []

    # Title & Subtitle Banner
    elements.append(Paragraph("SheetLayout AI — Precision Manufacturing Orders (MO) Report", title_style))
    meta_info = f"Generated: {datetime.now().strftime('%d-%b-%Y %H:%M')} | Records: {len(mos)} | Filter: {(status or 'ALL').upper()}"
    if from_date or to_date:
        meta_info += f" | Date Range: {from_date or 'Start'} to {to_date or 'End'}"
    elements.append(Paragraph(meta_info, subtitle_style))
    elements.append(Spacer(1, 10))

    # Table Header & Rows
    table_data = [[
        Paragraph("#", header_cell_style),
        Paragraph("MO Number", header_cell_style),
        Paragraph("Date", header_cell_style),
        Paragraph("Part Number", header_cell_style),
        Paragraph("Base Part", header_cell_style),
        Paragraph("RM ERP Code", header_cell_style),
        Paragraph("Thk", header_cell_style),
        Paragraph("Sheets", header_cell_style),
        Paragraph("Target Qty", header_cell_style),
        Paragraph("Stage", header_cell_style),
        Paragraph("Status", header_cell_style),
        Paragraph("Route", header_cell_style)
    ]]

    for i, m in enumerate(mos):
        d_str = (m.get("created_at") or "")[:10]
        thk_str = f"{m.get('thickness')}mm" if m.get('thickness') else "-"
        status_val = str(m.get("status") or "DRAFT")
        status_color = "#166534" if status_val == "RELEASED" else ("#b91c1c" if "REJECTED" in status_val else "#b45309")
        status_p = Paragraph(f'<font color="{status_color}"><b>{status_val}</b></font>', cell_style)

        table_data.append([
            Paragraph(str(i + 1), cell_style),
            Paragraph(f"<b>{m.get('mo_number','-')}</b>", cell_style),
            Paragraph(d_str, cell_style),
            Paragraph(m.get("part_no", "-")[:35], cell_style),
            Paragraph(m.get("base_part", "-")[:25], cell_style),
            Paragraph(m.get("rm_erp", "-")[:30], cell_style),
            Paragraph(thk_str, cell_style),
            Paragraph(str(m.get("sheets_required", 1)), cell_style),
            Paragraph(str(m.get("target_qty", 1)), cell_style),
            Paragraph(str(m.get("current_stage", "-")), cell_style),
            status_p,
            Paragraph(str(m.get("workflow_path", "DIRECT_ERP")), cell_style)
        ])

    col_widths = [18, 75, 50, 130, 90, 125, 30, 35, 45, 45, 80, 80]
    t = Table(table_data, colWidths=col_widths, repeatRows=1)
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f172a')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
    ]))
    elements.append(t)

    doc.build(elements)
    pdf_bytes = pdf_buffer.getvalue()

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=Material_Orders_Report_{today_str}.pdf"}
    )





# ==========================================
# NOTIFICATION API ENDPOINTS
# ==========================================

@app.route("/api/notifications", methods=["GET"])
def get_notifications_endpoint():
    """Returns real-time notifications for the active authenticated department and company"""
    role = session.get("role") or "shearing"
    limit = int(request.args.get("limit", 50))
    unread_only = request.args.get("unread_only", "").lower() in ("true", "1", "yes")
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    res = MO_ENGINE.notification_engine.get_notifications_for_role(role, limit=limit, unread_only=unread_only, company_id=company_id)
    return jsonify(res)


@app.route("/api/notifications/mark-read", methods=["POST"])
def mark_notifications_read_endpoint():
    """Mark a specific notification or all notifications as read for current department"""
    body = request.get_json(silent=True) or {}
    role = session.get("role") or "shearing"
    notif_id = body.get("notif_id")
    if notif_id in (None, "", "null", "undefined"):
        notif_id = None
    MO_ENGINE.notification_engine.mark_as_read(role, notif_id=notif_id)
    return jsonify({"success": True})


@app.route("/api/notifications/dismiss", methods=["POST"])
def dismiss_notification_endpoint():
    """Dismiss a specific notification so it is marked done and removed for current department"""
    body = request.get_json(silent=True) or {}
    role = session.get("role") or "shearing"
    notif_id = body.get("notif_id")
    if notif_id:
        MO_ENGINE.notification_engine.dismiss_notification(role, notif_id=notif_id)
    return jsonify({"success": True})


@app.route("/api/notifications/clear", methods=["POST"])
def clear_notifications_endpoint():
    """Mark all notifications as read / cleared for current department"""
    role = session.get("role") or "shearing"
    company_id = (session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    MO_ENGINE.notification_engine.clear_notifications_for_role(role, company_id=company_id)
    return jsonify({"success": True})


# ==========================================
# TARA ERP LIVE API ENDPOINTS
# ==========================================

@app.route("/api/erp/test", methods=["GET"])
def erp_test_connection():
    """Tests connection to Tara ERP (Oracle ORDS) API"""
    from tara_erp_client import tara_erp_client
    res = tara_erp_client.test_connection()
    return jsonify(res)


@app.route("/api/erp/rm-sheets", methods=["GET"])
def erp_get_rm_sheets():
    """Fetches live RM sheet stock from Tara ERP API by thickness and optional grade"""
    from tara_erp_client import tara_erp_client
    thk = float(request.args.get("thickness", 4.8))
    grade = request.args.get("grade")
    branch = request.args.get("branch")
    sheets = tara_erp_client.fetch_rm_sheet_details(thickness=thk, grade=grade, branch_code=branch)
    return jsonify({"success": True, "count": len(sheets), "sheets": sheets})


@app.route("/api/erp/cutting-orders", methods=["GET"])
def erp_get_cutting_orders():
    """Fetches sheet cutting orders / MO history for a part from Tara ERP API"""
    from tara_erp_client import tara_erp_client
    part_no = request.args.get("part_no", "")
    month = request.args.get("month")
    year = int(request.args.get("year", 0)) if request.args.get("year") else None
    branch = request.args.get("branch")
    res = tara_erp_client.fetch_sheet_cutting_orders(part_no=part_no, month=month, year=year, branch_code=branch)
    return jsonify({"success": True, **res})


@app.route("/api/erp/stock-details", methods=["GET"])
def erp_get_stock_details():
    """Fetches all item stock details (Main, WIP, Shearing, FG & WIP stores) from Tara ERP PEPIPL_API/Stock_Details/"""
    from tara_erp_client import tara_erp_client
    item_code = request.args.get("item_code") or request.args.get("q") or ""
    branch = request.args.get("branch") or session.get("company_id") or "PEPIPL"
    store = request.args.get("store") or ""
    category = request.args.get("category") or ""
    include_zero = str(request.args.get("include_zero", "true")).lower() not in ("false", "0", "no")
    refresh = str(request.args.get("refresh", "false")).lower() in ("true", "1", "yes")
    items = tara_erp_client.fetch_stock_details(
        item_code=item_code or None,
        branch_code=branch,
        store_filter=store or None,
        category_filter=category or None,
        include_zero_stock=include_zero,
        force_refresh=refresh
    )
    total_onhand = sum(float(i.get("onhand_stock") or 0) for i in items)
    return jsonify({
        "success": True,
        "count": len(items),
        "total_onhand_stock": total_onhand,
        "items": items
    })


# ==========================================
# LASER MO API ENDPOINTS (SEPARATE FROM SHEARING)
# ==========================================

@app.route("/api/laser/layouts", methods=["GET"])
def list_laser_layouts_endpoint():
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    return jsonify(MO_ENGINE.list_laser_layouts(company_id=company_id))


@app.route("/api/laser/layouts/create", methods=["POST"])
def create_laser_layout_endpoint():
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    if role not in ("laser", "erp"):
        return jsonify({"error": "Unauthorized: Only Laser Team can create Laser Layouts."}), 403
    if not body.get("company_id"):
        body["company_id"] = session.get("company_id") or "PEPIPL"
    if not body.get("branch_code"):
        body["branch_code"] = session.get("branch_code") or body["company_id"]
    rec, err = MO_ENGINE.create_laser_layout(body, created_by_role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(rec), 201


@app.route("/api/laser/layouts/<layout_id>/update", methods=["POST"])
def update_laser_layout_endpoint(layout_id):
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    rec, err = MO_ENGINE.update_laser_layout(layout_id, body, role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(rec)


@app.route("/api/laser/layouts/<layout_id>/delete", methods=["POST", "DELETE"])
def delete_laser_layout_endpoint(layout_id):
    role = (session.get("role") or "").strip().lower()
    ok, err = MO_ENGINE.delete_laser_layout(layout_id, role=role)
    if not ok:
        return jsonify({"error": err}), 400
    return jsonify({"success": True})


@app.route("/api/laser/stats", methods=["GET"])
def get_laser_stats_endpoint():
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    return jsonify(MO_ENGINE.get_laser_stats(company_id=company_id))


@app.route("/api/laser/list", methods=["GET"])
def list_laser_mos_endpoint():
    role = request.args.get("role")
    stage = request.args.get("stage")
    status = request.args.get("status")
    company_id = (request.args.get("company_id") or session.get("company_id") or "PEPIPL").strip().upper()
    if company_id == "PEPI2":
        company_id = "PEI2"
    return jsonify(MO_ENGINE.list_laser_mos(role=role, stage=stage, status=status, company_id=company_id))


@app.route("/api/laser/<mo_number>", methods=["GET"])
def get_laser_mo_endpoint(mo_number):
    mo = MO_ENGINE.get_laser_mo(mo_number)
    if not mo:
        return jsonify({"error": "Laser MO not found"}), 404
    return jsonify(mo)


@app.route("/api/laser/create", methods=["POST"])
def create_laser_mo_endpoint():
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    if role not in ("laser", "erp"):
        return jsonify({"error": "Unauthorized: Only Laser Team can create Laser MOs."}), 403
    if not body.get("company_id"):
        body["company_id"] = session.get("company_id") or "PEPIPL"
    if not body.get("branch_code"):
        body["branch_code"] = session.get("branch_code") or body["company_id"]
    mo, err = MO_ENGINE.create_laser_mo(body, created_by_role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo), 201


@app.route("/api/laser/<mo_number>/approve", methods=["POST"])
def approve_laser_mo_endpoint(mo_number):
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    remarks = body.get("remarks", "Approved")
    erp_mo_number = body.get("erp_mo_number")
    mo, err = MO_ENGINE.approve_laser_mo(mo_number, role=role, remarks=remarks, erp_mo_number=erp_mo_number)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/laser/<mo_number>/reject", methods=["POST"])
def reject_laser_mo_endpoint(mo_number):
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    reason = body.get("reason", "")
    mo, err = MO_ENGINE.reject_laser_mo(mo_number, role=role, reason=reason)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/laser/<mo_number>/resubmit", methods=["POST"])
def resubmit_laser_mo_endpoint(mo_number):
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    mo, err = MO_ENGINE.resubmit_laser_mo(mo_number, form_data=body, role=role)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


@app.route("/api/laser/<mo_number>/cancel", methods=["POST"])
def cancel_laser_mo_endpoint(mo_number):
    body = request.json or {}
    role = (session.get("role") or "").strip().lower()
    reason = body.get("reason", "")
    mo, err = MO_ENGINE.cancel_laser_mo(mo_number, role=role, reason=reason)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(mo)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
else:
    # Pre-warm Tara ERP Stock_Details cache in background on Gunicorn/Render boot (+5.8MB RAM, 0 Supabase egress)
    import threading
    def _warm_tara_stock_on_boot():
        try:
            time.sleep(1.0)
            from tara_erp_client import tara_erp_client
            from fg_reorder_service import fg_reorder_service
            tara_erp_client.fetch_stock_details()
            fg_reorder_service.get_fg_ryg_data()
            MO_ENGINE.list_mos(company_id="ALL")
        except Exception:
            pass
    threading.Thread(target=_warm_tara_stock_on_boot, daemon=True).start()

