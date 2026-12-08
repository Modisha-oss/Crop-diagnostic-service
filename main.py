import os
import time
import json
import uuid
import warnings
from datetime import datetime, timezone
from typing import List, Optional

import requests
import resend

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware

from google import genai
from google.genai import types

from supabase import create_client, Client


# ============================================================
# SUPPRESS NON-CRITICAL WARNINGS
# ============================================================

warnings.filterwarnings("ignore")


# ============================================================
# APPLICATION
# ============================================================

app = FastAPI(
    title="Modisha's Agricultural AI Assistant (Gemini, RunPod & Supabase)",
    version="2.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# ENVIRONMENT VARIABLES
# ============================================================

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
KOBO_TOKEN = os.environ.get("KOBO_TOKEN")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")
SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "crop-images")
RUNPOD_TEXT_URL = os.environ.get("RUNPOD_TEXT_URL")

SENDER_EMAIL = os.environ.get(
    "SENDER_EMAIL",
    "Modisha Crop Diagnostics <reports@modisha-agri.co.za>"
)


# ============================================================
# CLIENT INITIALIZATIONS
# ============================================================

if GEMINI_API_KEY:
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)
else:
    gemini_client = None
    print("WARNING: GEMINI_API_KEY is missing.")

if RESEND_API_KEY:
    resend.api_key = RESEND_API_KEY
else:
    print("WARNING: RESEND_API_KEY is missing.")

if SUPABASE_URL and SUPABASE_KEY:
    supabase_client: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
else:
    supabase_client = None
    print("WARNING: SUPABASE_URL or SUPABASE_KEY is missing.")


# ============================================================
# HELPER: FLATTEN PAYLOAD (KOBO & JOTFORM COMPATIBLE)
# ============================================================

def flatten_kobo_payload(payload_dict, parent_key=""):
    items = []
    if isinstance(payload_dict, dict):
        for k, v in payload_dict.items():
            new_key = f"{parent_key}/{k}" if parent_key else k
            if isinstance(v, (dict, list)):
                items.extend(flatten_kobo_payload(v, new_key).items())
            else:
                items.append((new_key, v))
    elif isinstance(payload_dict, list):
        for idx, item in enumerate(payload_dict):
            new_key = f"{parent_key}[{idx}]"
            if isinstance(item, (dict, list)):
                items.extend(flatten_kobo_payload(item, new_key).items())
            else:
                items.append((new_key, item))
    return dict(items)


# ============================================================
# HELPER: SAFE JOTFORM WIDGET LIST PARSER
# ============================================================

def parse_jotform_list(val):
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        val = val.strip()
        if val.startswith("[") or val.startswith("{"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, list):
                    return parsed
                elif isinstance(parsed, dict):
                    return [parsed]
            except Exception:
                pass
    return []


# ============================================================
# HELPER: SANITIZE EMAIL ADDRESS
# ============================================================

def sanitize_email(raw_val: str) -> str:
    if not raw_val or not isinstance(raw_val, str):
        return ""

    val = raw_val.strip()

    if "@" in val and "." in val:
        return val

    if "_gmail_com" in val:
        val = val.replace("_gmail_com", "@gmail.com")
    elif "_yahoo_com" in val:
        val = val.replace("_yahoo_com", "@yahoo.com")
    elif "_outlook_com" in val:
        val = val.replace("_outlook_com", "@outlook.com")
    else:
        parts = val.rsplit("_", 2)
        if len(parts) == 3:
            val = f"{parts[0]}@{parts[1]}.{parts[2]}"

    return val


# ============================================================
# HELPER: UPLOAD IMAGE TO SUPABASE STORAGE
# ============================================================

def upload_image_to_supabase(
    image_bytes: bytes,
    filename: Optional[str],
    content_type: Optional[str]
) -> Optional[str]:
    if not supabase_client or not image_bytes:
        return None

    try:
        ext = os.path.splitext(filename or "")[1].lower() or ".jpg"
        object_path = (
            f"diagnostics/{datetime.now(timezone.utc).strftime('%Y/%m/%d')}/"
            f"{uuid.uuid4().hex}{ext}"
        )

        supabase_client.storage.from_(SUPABASE_BUCKET).upload(
            path=object_path,
            file=image_bytes,
            file_options={"content-type": content_type or "image/jpeg", "upsert": "false"},
        )

        public_url = supabase_client.storage.from_(SUPABASE_BUCKET).get_public_url(object_path)
        if isinstance(public_url, str):
            return public_url
        if isinstance(public_url, dict):
            return public_url.get("publicUrl") or public_url.get("public_url")
        return getattr(public_url, "public_url", None)
    except Exception as error:
        print("--> Supabase Storage upload error:", type(error).__name__, str(error))
        return None


# ============================================================
# SAVE TO SUPABASE DATABASE (FARM REPORTS)
# ============================================================

def save_report_to_supabase(
    farmer_name: str,
    farmer_phone: str,
    sender_email: str,
    site_name: str,
    region_location: str,
    date_planted: str,
    soil_type: str,
    seedling_crop_type: str,
    weekly_observation: str,
    diagnostic_report: str,
    ai_engine_used: str,
    status: str = "resolved",
    image_urls: Optional[List[str]] = None,
):
    if not supabase_client:
        print("WARNING: Supabase client is not configured. Skipping database record insertion.")
        return

    urls = image_urls or []
    primary_image_url = urls[0] if urls else None

    full_observation = weekly_observation
    meta_bits = []
    if farmer_name and farmer_name != "Not specified":
        meta_bits.append(f"Farmer: {farmer_name}")
    if farmer_phone and farmer_phone != "Not specified":
        meta_bits.append(f"Phone: {farmer_phone}")
    if meta_bits:
        full_observation = f"[{' | '.join(meta_bits)}] {weekly_observation}"

    try:
        data = {
            "farmer_email": sender_email,
            "site_name": site_name,
            "region_location": region_location,
            "date_planted": date_planted,
            "soil_type": soil_type,
            "crop_type": seedling_crop_type,
            "observation": full_observation,
            "diagnostic_report": diagnostic_report,
            "ai_engine": ai_engine_used,
            "status": status,
        }
        if primary_image_url:
            data["image_url"] = primary_image_url

        response = supabase_client.table("farm_reports").insert(data).execute()
        print("--> Saved report to Supabase:", response.data)

    except Exception as error:
        if primary_image_url and "image_url" in str(error).lower():
            try:
                data.pop("image_url", None)
                response = supabase_client.table("farm_reports").insert(data).execute()
                print("--> Saved record without image_url column:", response.data)
                return
            except Exception as retry_err:
                error = retry_err

        print("--> Supabase save error:", type(error).__name__, str(error))


# ============================================================
# SEND EMAIL FUNCTION (RESEND)
# ============================================================

def send_email_message(
    to_email: str,
    site_name: str,
    region_location: str,
    soil_type: str,
    seedling_crop_type: str,
    diagnostic_report: str
):
    clean_email = str(to_email or "").strip().lower()
    if not RESEND_API_KEY or not clean_email or "@" not in clean_email:
        return

    try:
        html_content = f"""
        <div style="font-family: Arial, sans-serif; font-size: 14px; line-height: 1.6; color: #333333;">
            <h2 style="color: #2e7d32; margin-bottom: 5px;">Agricultural Diagnostic Report</h2>
            <div style="background-color: #f1f8e9; padding: 12px; border-left: 4px solid #2e7d32; margin-bottom: 20px;">
                <p style="margin: 0; font-weight: bold;">Farm / Site Name: <span style="font-weight: normal;">{site_name}</span></p>
                <p style="margin: 4px 0 0 0; font-weight: bold;">Location: <span style="font-weight: normal;">{region_location}</span></p>
                <p style="margin: 4px 0 0 0; font-weight: bold;">Soil Type: <span style="font-weight: normal;">{soil_type}</span></p>
                <p style="margin: 4px 0 0 0; font-weight: bold;">Crop Type: <span style="font-weight: normal;">{seedling_crop_type}</span></p>
            </div>
            <hr style="border: 0; border-top: 1px solid #cccccc; margin-bottom: 20px;">
            <div>
                {diagnostic_report.replace(chr(10), '<br>')}
            </div>
        </div>
        """

        resend.Emails.send({
            "from": SENDER_EMAIL,
            "to": [clean_email],
            "subject": f"Crop Assessment Report - {site_name} ({region_location})",
            "html": html_content,
        })
        print("--> Report email sent to:", clean_email)

    except Exception as error:
        print("--> Email dispatch error:", type(error).__name__, str(error))


# ============================================================
# GENERATE REPORT WITH GEMINI (PRIMARY)
# ============================================================

def generate_report_gemini(prompt_text: str, image_parts: list):
    if not gemini_client:
        print("--> Gemini client not configured. Skipping Gemini execution.")
        return None

    contents = [prompt_text] + image_parts
    max_retries = 3

    for attempt in range(1, max_retries + 1):
        try:
            print(f"--> Calling Gemini API ({GEMINI_MODEL}, Attempt {attempt}/{max_retries})...")
            response = gemini_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
            )
            if response and response.text:
                return response.text
        except Exception as error:
            print(f"--> Gemini attempt {attempt} failed: {error}")
            if attempt < max_retries:
                time.sleep(attempt * 2)

    return None


# ============================================================
# GENERATE REPORT WITH RUNPOD (FALLBACK)
# ============================================================

def generate_report_runpod(prompt_text: str):
    if not RUNPOD_TEXT_URL:
        print("--> RunPod URL not configured. Skipping RunPod execution.")
        return None

    base_url = RUNPOD_TEXT_URL.strip()
    endpoint_url = (
        base_url if base_url.endswith("/v1/chat/completions")
        else base_url.rstrip("/") + "/v1/chat/completions"
    )

    payload = {
        "model": "Qwen/Qwen3-0.6B",
        "messages": [
            {
                "role": "system",
                "content": "You are Modisha-Agri-Engine, an expert agricultural advisor analyzing field observations in South Africa."
            },
            {
                "role": "user",
                "content": prompt_text
            }
        ],
        "max_tokens": 600,
        "temperature": 0.4,
    }

    max_retries = 2
    for attempt in range(1, max_retries + 1):
        try:
            print(f"--> Calling RunPod (Attempt {attempt}/{max_retries}): {endpoint_url}")
            response = requests.post(endpoint_url, json=payload, verify=False, timeout=30)
            if response.status_code == 200:
                data = response.json()
                if "choices" in data and len(data["choices"]) > 0:
                    return data["choices"][0]["message"]["content"]
            else:
                print(f"--> RunPod returned status code {response.status_code}")
        except Exception as error:
            print(f"--> RunPod attempt {attempt} failed: {error}")
            if attempt < max_retries:
                time.sleep(2)

    return None


# ============================================================
# CORE DIAGNOSTIC PIPELINE
# ============================================================

def run_diagnostic_pipeline(
    farmer_name: str,
    farmer_phone: str,
    sender_email: str,
    site_name: str,
    region_location: str,
    date_planted: str,
    soil_type: str,
    seedling_crop_type: str,
    growth_stage: str,
    irrigation_method: str,
    affected_percentage: str,
    symptom_onset: str,
    weather_conditions: str,
    fertiliser_used: str,
    pesticide_used: str,
    weekly_observation: str,
    additional_notes: str,
    image_parts: Optional[list] = None,
    image_urls: Optional[List[str]] = None,
) -> dict:
    clean_email = sanitize_email(sender_email)
    parts = image_parts or []
    urls = image_urls or []

    prompt_text = f"""
You are an agricultural expert helping smallholder farmers in South Africa.
Analyze the following farm report, crop condition, environmental factors, and attached crop photos.

FARMER NAME: {farmer_name}
FARMER PHONE: {farmer_phone}
FARM / SITE NAME: {site_name}
LOCATION / REGION: {region_location}
DATE PLANTED: {date_planted}
CROP TYPE: {seedling_crop_type}
GROWTH STAGE: {growth_stage}
SOIL TYPE: {soil_type}
IRRIGATION METHOD: {irrigation_method}
ESTIMATED AFFECTED AREA (%): {affected_percentage}%
SYMPTOM ONSET: {symptom_onset}
RECENT WEATHER CONDITIONS: {weather_conditions}
FERTILISER USED: {fertiliser_used or "None specified"}
PESTICIDES / CHEMICALS USED: {pesticide_used or "None specified"}
FIELD OBSERVATION: {weekly_observation or "None provided"}
ADDITIONAL NOTES: {additional_notes or "None provided"}

Provide a clear, practical agricultural assessment tailored to {region_location} in South Africa, including:
1. Likely causes (pests, diseases, nutrient deficiencies, or environmental/water stress)
2. Immediate practical steps for the farmer
3. Preventative measures going forward
4. When to consult a local agricultural extension officer
"""

    diagnostic_report = generate_report_gemini(prompt_text, parts)
    if diagnostic_report:
        ai_engine_used = f"Gemini ({GEMINI_MODEL})"
        submission_status = "resolved"
    else:
        diagnostic_report = generate_report_runpod(prompt_text)
        if diagnostic_report:
            ai_engine_used = "RunPod (Qwen/Qwen3-0.6B)"
            submission_status = "resolved"
        else:
            submission_status = "pending_manual_review"
            diagnostic_report = (
                "Report generation delayed. Automated AI models are currently unavailable. "
                "Your submission has been recorded for manual review."
            )
            ai_engine_used = "Queued for Manual Review"

    save_report_to_supabase(
        farmer_name=farmer_name,
        farmer_phone=farmer_phone,
        sender_email=clean_email,
        site_name=site_name,
        region_location=region_location,
        date_planted=date_planted,
        soil_type=soil_type,
        seedling_crop_type=seedling_crop_type,
        weekly_observation=weekly_observation,
        diagnostic_report=diagnostic_report,
        ai_engine_used=ai_engine_used,
        status=submission_status,
        image_urls=urls,
    )

    if clean_email and submission_status == "resolved":
        send_email_message(
            clean_email,
            site_name,
            region_location,
            soil_type,
            seedling_crop_type,
            diagnostic_report,
        )

    primary_url = urls[0] if urls else None

    return {
        "status": "ok",
        "report": diagnostic_report,
        "diagnosis": diagnostic_report,
        "ai_engine": ai_engine_used,
        "image_url": primary_url,
        "image_urls": urls,
        "submission_status": submission_status,
    }


# ============================================================
# ROUTES
# ============================================================

@app.get("/")
@app.get("/health")
def health():
    return {
        "status": "healthy",
        "gemini_model": GEMINI_MODEL,
        "gemini_configured": bool(GEMINI_API_KEY),
        "runpod_configured": bool(RUNPOD_TEXT_URL),
        "resend_configured": bool(RESEND_API_KEY),
        "supabase_configured": bool(SUPABASE_URL and SUPABASE_KEY),
    }


@app.post("/api/diagnose")
async def api_diagnose(
    farmer_name: str = Form("Not specified"),
    farmer_phone: str = Form("Not specified"),
    farmer_email: str = Form(""),
    farm_name: str = Form("Not specified"),
    farm_location: str = Form("Not specified"),
    planting_date: str = Form("Not specified"),
    crop_type: str = Form("Not specified"),
    growth_stage: str = Form("Not specified"),
    soil_type: str = Form("Not specified"),
    irrigation_method: str = Form("Not specified"),
    affected_percentage: str = Form("0"),
    symptom_onset: str = Form("Not specified"),
    weather_conditions: str = Form("Not specified"),
    fertiliser_used: str = Form(""),
    pesticide_used: str = Form(""),
    field_observation: str = Form(""),
    additional_notes: str = Form(""),
    images: Optional[List[UploadFile]] = File(None),
):
    try:
        image_parts = []
        image_urls: List[str] = []

        if images:
            for upload in images[:3]:
                if upload and upload.filename:
                    img_bytes = await upload.read()
                    if img_bytes:
                        img_mime = upload.content_type or "image/jpeg"
                        image_parts.append(
                            types.Part.from_bytes(data=img_bytes, mime_type=img_mime)
                        )
                        uploaded_url = upload_image_to_supabase(
                            image_bytes=img_bytes,
                            filename=upload.filename,
                            content_type=img_mime,
                        )
                        if uploaded_url:
                            image_urls.append(uploaded_url)

        return run_diagnostic_pipeline(
            farmer_name=farmer_name.strip() or "Not specified",
            farmer_phone=farmer_phone.strip() or "Not specified",
            sender_email=farmer_email.strip(),
            site_name=farm_name.strip() or "Not specified",
            region_location=farm_location.strip() or "Not specified",
            date_planted=planting_date.strip() or "Not specified",
            soil_type=soil_type.strip() or "Not specified",
            seedling_crop_type=crop_type.strip() or "Not specified",
            growth_stage=growth_stage.strip() or "Not specified",
            irrigation_method=irrigation_method.strip() or "Not specified",
            affected_percentage=affected_percentage.strip() or "0",
            symptom_onset=symptom_onset.strip() or "Not specified",
            weather_conditions=weather_conditions.strip() or "Not specified",
            fertiliser_used=fertiliser_used.strip(),
            pesticide_used=pesticide_used.strip(),
            weekly_observation=field_observation.strip(),
            additional_notes=additional_notes.strip(),
            image_parts=image_parts,
            image_urls=image_urls,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/reports")
def get_reports(limit: int = 50):
    if not supabase_client:
        return {"reports": []}

    try:
        res = (
            supabase_client.table("farm_reports")
            .select("*")
            .order("id", desc=True)
            .limit(limit)
            .execute()
        )
        rows = res.data or []
        formatted = []
        for row in rows:
            obs = row.get("observation") or ""
            farmer_name = "Not specified"
            if obs.startswith("[Farmer: "):
                end_idx = obs.find("]")
                if end_idx != -1:
                    farmer_part = obs[9:end_idx]
                    farmer_name = farmer_part.split(" | ")[0].strip()

            img_url = row.get("image_url")
            formatted.append({
                "id": row.get("id"),
                "farmer_name": farmer_name,
                "farm_name": row.get("site_name", "Unknown farm"),
                "farm_location": row.get("region_location", ""),
                "crop_type": row.get("crop_type", "Unknown crop"),
                "soil_type": row.get("soil_type", ""),
                "planting_date": row.get("date_planted", ""),
                "created_at": row.get("created_at", ""),
                "report": row.get("diagnostic_report", ""),
                "image_url": img_url,
                "image_urls": [img_url] if img_url else [],
                "ai_engine": row.get("ai_engine", ""),
                "status": row.get("status", ""),
            })
        return {"reports": formatted}
    except Exception as error:
        print("--> Error fetching reports:", error)
        raise HTTPException(status_code=500, detail="Failed to retrieve reports")


@app.post("/webhook/kobo")
@app.post("/webhook/jotform")
async def form_webhook(request: Request):
    try:
        payload = await request.json()
    except Exception:
        form = await request.form()
        payload = dict(form)

    flat = flatten_kobo_payload(payload)
    farmer_name = "Not specified"
    farmer_phone = "Not specified"
    sender_email = ""
    site_name = "Not specified"
    region_location = "Not specified"
    date_planted = "Not specified"
    soil_type = "Not specified"
    seedling_crop_type = "Not specified"
    weekly_observation = ""

    for k, v in flat.items():
        if v is None:
            continue
        val_str = str(v).strip()
        kl = k.lower()
        if "email" in kl:
            sender_email = sanitize_email(val_str)
        elif "farmer" in kl and "name" in kl:
            farmer_name = val_str
        elif "phone" in kl or "cell" in kl:
            farmer_phone = val_str
        elif "site" in kl or "farm" in kl:
            site_name = val_str
        elif "region" in kl or "location" in kl or "area" in kl:
            region_location = val_str
        elif "soil" in kl:
            soil_type = val_str
        elif "crop" in kl or "seedling" in kl:
            seedling_crop_type = val_str
        elif "observation" in kl or "issue" in kl:
            weekly_observation = val_str
        elif "date" in kl:
            date_planted = val_str

    return run_diagnostic_pipeline(
        farmer_name=farmer_name,
        farmer_phone=farmer_phone,
        sender_email=sender_email,
        site_name=site_name,
        region_location=region_location,
        date_planted=date_planted,
        soil_type=soil_type,
        seedling_crop_type=seedling_crop_type,
        growth_stage="Not specified",
        irrigation_method="Not specified",
        affected_percentage="0",
        symptom_onset="Not specified",
        weather_conditions="Not specified",
        fertiliser_used="",
        pesticide_used="",
        weekly_observation=weekly_observation,
        additional_notes="",
    )
