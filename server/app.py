# RotiRatio AI server (Python)
# --------------------------------------------------------------
# Kaam: website se sawaal lo -> AWS Bedrock (Claude) ko bhejo -> jawab wapas do.
# AWS key sirf Render ke "Environment Variables" me rehti hai. Is file me KABHI mat likhna.
# --------------------------------------------------------------

import os
import re
import time
import datetime
import secrets
import hmac
import hashlib
import requests
from flask import Flask, request, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# ---------- 1. Settings (Render ke Environment Variables se aate hain) ----------
REGION = os.environ.get("AWS_REGION", "ap-south-1").strip()

# key ko saaf karo (agar galti se "export ..." ya quotes ke saath paste ho gayi ho)
TOKEN = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "")
TOKEN = re.sub(r"^\s*export\s+AWS_BEARER_TOKEN_BEDROCK\s*=\s*", "", TOKEN, flags=re.I)
TOKEN = TOKEN.strip().strip("\"'").strip()

# Google AI Studio (Gemini) ki free key. Ye ho to AI isi se chalega (AWS ki zaroorat nahi).
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip().strip("\"'").strip()

# ek visitor din me kitni baar AI use kar sakta hai (bill control)
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT_PER_USER", "60"))

# sirf in websites se request allowed hai
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "https://fitnessdiet.onrender.com").split(",")
    if o.strip()
]

# login settings (Render Environment Variables)
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
# password alag variable me bhi de sakte ho (link me <db_password> rehne do)
_MPW = os.environ.get("MONGODB_PASSWORD", "").strip()
if _MPW and "<db_password>" in MONGODB_URI:
    from urllib.parse import quote_plus
    MONGODB_URI = MONGODB_URI.replace("<db_password>", quote_plus(_MPW))
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()          # lamba random text, sirf Render me
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
TOKEN_DAYS = 60

# OTP email (Brevo). Render free par Gmail SMTP band hai, isliye Brevo ki HTTP API use karte hain.
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
MAIL_FROM = os.environ.get("MAIL_FROM", "").strip()            # Brevo me verify kiya hua sender email
EMAIL_OTP = bool(BREVO_API_KEY and MAIL_FROM)

# Payments (Razorpay). Jab tak ye keys Render me nahi daali, app poori free chalti hai (koi paywall nahi).
RZP_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
RZP_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
RZP_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
PAYWALL = bool(RZP_KEY_ID and RZP_KEY_SECRET)
TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", "7"))
# paise me (100 paise = 1 rupaya)
PLANS = {
    "month": {"amount": int(os.environ.get("PRICE_MONTH_PAISE", "9900")), "days": 30, "label": "RotiRatio Pro · 1 month"},
    "year": {"amount": int(os.environ.get("PRICE_YEAR_PAISE", "79900")), "days": 365, "label": "RotiRatio Pro · 1 year"},
}

# ---------- 2. Kaunse Claude models try karne hain (pehla na chale to agla) ----------
def unique(items):
    out = []
    for m in items:
        if m and m not in out:
            out.append(m)
    return out

FAST_MODELS = unique([
    os.environ.get("BEDROCK_MODEL_ID"),
    "global.anthropic.claude-haiku-5-5",
    "global.anthropic.claude-haiku-4-5-20251001-v1:0",
    "in.anthropic.claude-haiku-4-5-20251001-v1:0",
    "global.anthropic.claude-sonnet-4-6",
])
SMART_MODELS = unique([
    os.environ.get("BEDROCK_SMART_MODEL_ID"),
    "global.anthropic.claude-sonnet-5-5",
    "global.anthropic.claude-sonnet-4-6",
] + FAST_MODELS)

MODELS = {"quick": FAST_MODELS, "default": FAST_MODELS, "complex": SMART_MODELS}

# Gemini models (free tier). Pehla na chale (limit khatam / model band) to agla.
GEM_FAST = unique([
    os.environ.get("GEMINI_MODEL"),
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
])
GEM_SMART = unique([
    os.environ.get("GEMINI_SMART_MODEL"),
    "gemini-3.6-flash",
    "gemini-2.5-flash",
] + GEM_FAST)
GEM_MODELS = {"quick": GEM_FAST, "default": GEM_FAST, "complex": GEM_SMART}
last_working = {}  # tier -> model jo pichhli baar chala

# ye error aaye to matlab "ye model yahan nahi chalta", agla try karo
MODEL_UNAVAILABLE = re.compile(
    r"end of (its )?life|legacy|retired|deprecated|not supported|invalid model|"
    r"model identifier|isn't supported|doesn't support|does not support|"
    r"access to the model|don't have access|on-demand throughput|inference profile",
    re.I,
)

SYSTEM_PROMPT = (
    "You are RotiRatio, a friendly Indian diet and gym mentor. Reply in simple English. "
    "You are not a doctor: never diagnose, never prescribe medicine, and suggest seeing "
    "a doctor for medical problems. Never encourage extreme dieting. "
    "When asked for JSON, reply with JSON only."
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 MB (photo ke liye)


# ---------- 3. CORS: browser ko batana ki hamari website allowed hai ----------
@app.after_request
def add_cors(resp):
    origin = request.headers.get("Origin")
    if origin and (origin in ALLOWED_ORIGINS or "*" in ALLOWED_ORIGINS):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp


# ---------- 4. Daily limit (har visitor ka counter, roz reset) ----------
usage = {}
usage_day = datetime.date.today()

def over_limit(ip):
    global usage_day
    today = datetime.date.today()
    if today != usage_day:
        usage.clear()
        usage_day = today
    usage[ip] = usage.get(ip, 0) + 1
    return usage[ip] > DAILY_LIMIT


# ---------- 5. Simple pages ----------
@app.get("/")
def home():
    return "RotiRatio AI server is running."

@app.get("/health")
def health():
    return jsonify(ok=True, ai=bool(GEMINI_KEY or TOKEN), provider=("gemini" if GEMINI_KEY else "bedrock" if TOKEN else None),
                   region=REGION, images=True, login=bool(MONGODB_URI and SECRET_KEY))


# ---------- 6. Main AI route ----------
def to_content(c):
    """Text ko Bedrock ke format [{'text': ...}] me badlo."""
    if isinstance(c, str):
        return [{"text": c}]
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, str):
                out.append({"text": p})
            elif isinstance(p, dict) and p.get("text"):
                out.append({"text": str(p["text"])})
        return out
    return [{"text": str(c or "")}]


@app.route("/api/ai", methods=["POST", "OPTIONS"])
def ai():
    if request.method == "OPTIONS":
        return "", 204
    if not (GEMINI_KEY or TOKEN):
        return jsonify(error="AI is not set up on the server yet."), 503

    # Paywall chalu ho to AI sirf trial / Pro users ke liye
    if PAYWALL:
        u = current_user()
        if not u:
            return jsonify(error="Create a free account to start your 7-day free trial.", code="login"), 401
        if not billing_info(u)["active"]:
            return jsonify(error="Your free trial has ended. Upgrade to Pro to keep using the AI mentor.", code="upgrade"), 402

    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    if over_limit(ip):
        return jsonify(error="Daily AI limit reached. Please try again tomorrow."), 429

    body = request.get_json(silent=True) or {}
    tier = body.get("tier") if body.get("tier") in MODELS else "default"

    # chat history ya ek prompt
    if isinstance(body.get("messages"), list) and body["messages"]:
        messages = [
            {"role": "assistant" if m.get("role") == "assistant" else "user",
             "content": to_content(m.get("content"))}
            for m in body["messages"][-20:]
        ]
    else:
        messages = [{"role": "user", "content": to_content(body.get("prompt", ""))}]
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    if not messages:
        return jsonify(error="Empty request."), 400

    # photo (base64) ko aakhri message me jodo
    for im in (body.get("images") or [])[:3]:
        fmt = str(im.get("media", "image/jpeg")).split("/")[-1].replace("jpg", "jpeg")
        if fmt in ("jpeg", "png", "webp", "gif") and im.get("data"):
            messages[-1]["content"].insert(0, {"image": {"format": fmt, "source": {"bytes": im["data"]}}})

    default_max = 4000 if tier == "complex" else 1500
    max_tokens = min(int(body.get("maxTokens") or default_max), 4000)

    last_error = None
    # pehle Gemini (free), phir AWS Bedrock (agar key ho)
    if GEMINI_KEY:
        gm = GEM_MODELS[tier]
        key = "g-" + tier
        start = gm.index(last_working[key]) if last_working.get(key) in gm else 0
        for model in gm[start:] + gm[:start]:
            try:
                text = call_gemini(model, messages, max_tokens)
                last_working[key] = model
                return jsonify(text=text, model=model)
            except ModelUnavailable as e:
                print(f"gemini {model} unavailable: {e}")
                last_error = e
                continue
            except Exception as e:
                print(f"gemini {model} error: {e}")
                last_error = e
                break
        if not TOKEN:
            print("AI error:", last_error)
            return jsonify(error="AI is busy right now. Please try again."), 502

    models = MODELS[tier]
    start = models.index(last_working[tier]) if last_working.get(tier) in models else 0
    for model in models[start:]:
        try:
            text = call_bedrock(model, messages, max_tokens)
            last_working[tier] = model
            return jsonify(text=text, model=model)
        except ModelUnavailable as e:
            print(f"model {model} unavailable: {e}")
            last_error = e
            continue
        except Exception as e:
            last_error = e
            break
    print("AI error:", last_error)
    return jsonify(error="AI is busy right now. Please try again."), 502


class ModelUnavailable(Exception):
    pass


def call_gemini(model, messages, max_tokens):
    """Google Gemini API (AI Studio key) ko call karo aur jawab ka text lo."""
    contents = []
    for m in messages:
        parts = []
        for p in m["content"]:
            if "text" in p:
                parts.append({"text": p["text"]})
            elif "image" in p:
                im = p["image"]
                parts.append({"inline_data": {"mime_type": "image/" + im["format"], "data": im["source"]["bytes"]}})
        if parts:
            contents.append({"role": "model" if m["role"] == "assistant" else "user", "parts": parts})
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = requests.post(
        url,
        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            # thinking models bhi isi limit me sochte hain, isliye thodi zyada jagah
            "generationConfig": {"maxOutputTokens": min(max_tokens + 3000, 8192), "temperature": 0.5},
        },
        timeout=90,
    )
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok:
        err = data.get("error") or {}
        msg = str(err.get("message") or f"HTTP {r.status_code}")
        # 404 = model nahi mila, 429 = is model ki free limit khatam -> agla model try karo
        if r.status_code in (404, 429) or (r.status_code == 400 and re.search(r"model|not supported|not found", msg, re.I)):
            raise ModelUnavailable(f"HTTP {r.status_code}: {msg[:200]}")
        raise RuntimeError(f"HTTP {r.status_code}: {msg[:200]}")
    cands = data.get("candidates") or []
    if not cands:
        fb = (data.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"No answer ({fb or 'empty'})")
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise RuntimeError(f"No text returned ({cands[0].get('finishReason')})")
    return text


def call_bedrock(model, messages, max_tokens):
    """AWS Bedrock Converse API ko call karo aur jawab ka text lo."""
    url = f"https://bedrock-runtime.{REGION}.amazonaws.com/model/{requests.utils.quote(model, safe='')}/converse"
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        json={
            "system": [{"text": SYSTEM_PROMPT}],
            "messages": messages,
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0.5},
        },
        timeout=90,
    )
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok:
        msg = str(data.get("message") or f"HTTP {r.status_code}")
        if r.status_code in (400, 403, 404) and MODEL_UNAVAILABLE.search(msg):
            raise ModelUnavailable(msg)
        raise RuntimeError(msg)
    parts = (((data.get("output") or {}).get("message") or {}).get("content")) or []
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError("No text returned")
    return text


# =====================================================================
# 7. LOGIN + CLOUD SAVE
#    - email/password (password hash hi save hota hai, asli password kabhi nahi)
#    - Google login (Google ka ID token verify karte hain)
#    - har user ka app data (profile, food log, weight...) MongoDB me
# =====================================================================
_users = None
def users_col():
    """MongoDB collection 'users' (pehli baar connect karta hai)."""
    global _users
    if _users is not None:
        return _users
    if not MONGODB_URI:
        return None
    try:
        from pymongo import MongoClient
        client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
        col = client["fitmentor"]["users"]
        col.create_index("email", unique=True, sparse=True)
        col.create_index("google_sub", unique=True, sparse=True)
        _users = col
    except Exception as e:
        print("MongoDB connect error:", e)
        return None
    return _users

def signer():
    return URLSafeTimedSerializer(SECRET_KEY, salt="fitmentor-login")

def make_token(user_id):
    return signer().dumps(str(user_id))

def current_user():
    """Authorization: Bearer <token> se user nikaalo."""
    col = users_col()
    if col is None or not SECRET_KEY:
        return None
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    try:
        uid = signer().loads(auth[7:], max_age=TOKEN_DAYS * 86400)
    except (BadSignature, SignatureExpired):
        return None
    from bson import ObjectId
    try:
        return col.find_one({"_id": ObjectId(uid)})
    except Exception:
        return None

def public_user(u):
    return {"email": u.get("email"), "name": u.get("name", ""), "google": bool(u.get("google_sub")),
            "data": u.get("data") or {}, "updated": u.get("updated", 0), "billing": billing_info(u)}

# login attempts ki limit (password guess karne se rokne ke liye)
_attempts = {}
def too_many(key, limit=10, window=900):
    now = time.time()
    arr = [t for t in _attempts.get(key, []) if now - t < window]
    arr.append(now)
    _attempts[key] = arr
    return len(arr) > limit

def need_db():
    if users_col() is None or not SECRET_KEY:
        return jsonify(error="Login is not set up on the server yet."), 503
    return None

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

@app.get("/api/config")
def config():
    return jsonify(login=users_col() is not None and bool(SECRET_KEY), google_client_id=GOOGLE_CLIENT_ID,
                   email_otp=EMAIL_OTP)


# ---------- OTP (email par 6 number ka code) ----------
_otps = None
def otps_col():
    global _otps
    if _otps is None and users_col() is not None:
        _otps = users_col().database["otps"]
        _otps.create_index("exp", expireAfterSeconds=0)   # purane code MongoDB khud mita deta hai
    return _otps

def otp_hash(email, purpose, code):
    return hmac.new(SECRET_KEY.encode(), f"{purpose}:{email}:{code}".encode(), hashlib.sha256).hexdigest()

def send_mail(to, subject, html, text):
    r = requests.post("https://api.brevo.com/v3/smtp/email", timeout=15,
                      headers={"api-key": BREVO_API_KEY, "accept": "application/json"},
                      json={"sender": {"name": "RotiRatio", "email": MAIL_FROM}, "to": [{"email": to}],
                            "subject": subject, "htmlContent": html, "textContent": text})
    if not r.ok:
        print("Brevo error:", r.status_code, r.text[:300], flush=True)
        raise RuntimeError("mail failed")

def check_otp(email, purpose, code):
    """Code sahi hai to True (aur code use ho gaya, dobara nahi chalega)."""
    col = otps_col()
    doc = col.find_one({"email": email, "purpose": purpose})
    if not doc or doc.get("tries", 0) >= 5 or doc["exp"] < datetime.datetime.utcnow():
        return False
    if not hmac.compare_digest(doc["hash"], otp_hash(email, purpose, str(code).strip())):
        col.update_one({"_id": doc["_id"]}, {"$inc": {"tries": 1}})
        return False
    col.delete_one({"_id": doc["_id"]})
    return True

@app.route("/api/auth/otp", methods=["POST", "OPTIONS"])
def send_otp():
    if request.method == "OPTIONS":
        return "", 204
    bad = need_db()
    if bad: return bad
    if not EMAIL_OTP:
        return jsonify(error="Email codes are not set up yet."), 503
    b = request.get_json(silent=True) or {}
    email = str(b.get("email", "")).strip().lower()
    purpose = "reset" if b.get("purpose") == "reset" else "signup"
    if not EMAIL_RE.match(email):
        return jsonify(error="Please enter a valid email."), 400
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    if too_many("otpip:" + ip, 15, 3600) or too_many("otpmail:" + email, 5, 3600):
        return jsonify(error="Too many codes requested. Try again after some time."), 429
    u = users_col().find_one({"email": email})
    if purpose == "signup" and u and (u.get("pw") or u.get("google_sub")):
        return jsonify(error="An account with this email already exists. Please sign in."), 409
    if purpose == "reset" and not u:
        return jsonify(ok=True)   # kisi ko pata na chale ki email registered hai ya nahi
    old = otps_col().find_one({"email": email, "purpose": purpose})
    if old and time.time() - old.get("sent", 0) < 45:
        return jsonify(error="Please wait a few seconds before asking for a new code."), 429
    code = f"{secrets.randbelow(1000000):06d}"
    otps_col().update_one({"email": email, "purpose": purpose}, {"$set": {
        "hash": otp_hash(email, purpose, code), "tries": 0, "sent": time.time(),
        "exp": datetime.datetime.utcnow() + datetime.timedelta(minutes=10)}}, upsert=True)
    what = "create your RotiRatio account" if purpose == "signup" else "reset your RotiRatio password"
    try:
        send_mail(email, f"{code} is your RotiRatio code",
                  f"<div style='font-family:Arial,sans-serif;font-size:15px'><p>Use this code to {what}:</p>"
                  f"<p style='font-size:30px;font-weight:bold;letter-spacing:6px'>{code}</p>"
                  f"<p>It works for 10 minutes. If you did not ask for it, you can ignore this email.</p></div>",
                  f"Your RotiRatio code is {code}. Use it to {what}. It works for 10 minutes.")
    except Exception:
        return jsonify(error="Could not send the email. Please try again."), 502
    return jsonify(ok=True)

@app.route("/api/auth/reset", methods=["POST", "OPTIONS"])
def reset_pw():
    if request.method == "OPTIONS":
        return "", 204
    bad = need_db()
    if bad: return bad
    b = request.get_json(silent=True) or {}
    email = str(b.get("email", "")).strip().lower()
    pw = str(b.get("password", ""))
    if len(pw) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400
    if not EMAIL_OTP or not check_otp(email, "reset", b.get("otp", "")):
        return jsonify(error="Code is wrong or expired. Ask for a new code."), 400
    col = users_col()
    u = col.find_one({"email": email})
    if not u:
        return jsonify(error="No account with this email."), 404
    col.update_one({"_id": u["_id"]}, {"$set": {"pw": generate_password_hash(pw), "verified": True}})
    return jsonify(token=make_token(u["_id"]), user=public_user(u))

@app.route("/api/auth/register", methods=["POST", "OPTIONS"])
def register():
    if request.method == "OPTIONS":
        return "", 204
    bad = need_db()
    if bad: return bad
    b = request.get_json(silent=True) or {}
    email = str(b.get("email", "")).strip().lower()
    pw = str(b.get("password", ""))
    name = str(b.get("name", "")).strip()[:60]
    if not EMAIL_RE.match(email):
        return jsonify(error="Please enter a valid email."), 400
    if len(pw) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    if too_many("reg:" + ip, 8, 3600):
        return jsonify(error="Too many sign-ups from here. Try again later."), 429
    col = users_col()
    if col.find_one({"email": email}):
        return jsonify(error="An account with this email already exists. Please sign in."), 409
    if EMAIL_OTP and not check_otp(email, "signup", b.get("otp", "")):
        return jsonify(error="Code is wrong or expired. Ask for a new code."), 400
    doc = {"email": email, "name": name, "pw": generate_password_hash(pw), "created": int(time.time()),
           "trial_start": int(time.time()), "verified": EMAIL_OTP, "data": {}, "updated": 0}
    uid = col.insert_one(doc).inserted_id
    return jsonify(token=make_token(uid), user=public_user(doc))

@app.route("/api/auth/login", methods=["POST", "OPTIONS"])
def login():
    if request.method == "OPTIONS":
        return "", 204
    bad = need_db()
    if bad: return bad
    b = request.get_json(silent=True) or {}
    email = str(b.get("email", "")).strip().lower()
    pw = str(b.get("password", ""))
    if too_many("login:" + email, 10, 900):
        return jsonify(error="Too many attempts. Wait 15 minutes and try again."), 429
    u = users_col().find_one({"email": email})
    if not u or not u.get("pw") or not check_password_hash(u["pw"], pw):
        return jsonify(error="Email or password is wrong."), 401
    return jsonify(token=make_token(u["_id"]), user=public_user(u))

@app.route("/api/auth/google", methods=["POST", "OPTIONS"])
def google_login():
    if request.method == "OPTIONS":
        return "", 204
    bad = need_db()
    if bad: return bad
    if not GOOGLE_CLIENT_ID:
        return jsonify(error="Google login is not set up yet."), 503
    cred = str((request.get_json(silent=True) or {}).get("credential", ""))
    try:
        r = requests.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": cred}, timeout=10)
        info = r.json() if r.ok else {}
    except Exception:
        info = {}
    if info.get("aud") != GOOGLE_CLIENT_ID or info.get("iss") not in ("accounts.google.com", "https://accounts.google.com") or str(info.get("email_verified")) != "true":
        return jsonify(error="Google sign-in failed. Please try again."), 401
    col = users_col()
    sub, email = info["sub"], info.get("email", "").lower()
    u = col.find_one({"google_sub": sub}) or (col.find_one({"email": email}) if email else None)
    if u:
        if not u.get("google_sub"):
            upd = {"$set": {"google_sub": sub, "verified": True}}
            # bina verify wala password kisi aur ne bhi bana ho sakta hai -> hata do (Google ne email confirm kiya hai)
            if u.get("pw") and not u.get("verified"):
                upd["$unset"] = {"pw": ""}
            col.update_one({"_id": u["_id"]}, upd)
    else:
        u = {"email": email, "name": info.get("given_name") or info.get("name", ""), "google_sub": sub, "verified": True, "created": int(time.time()), "trial_start": int(time.time()), "data": {}, "updated": 0}
        u["_id"] = col.insert_one(dict(u)).inserted_id
    return jsonify(token=make_token(u["_id"]), user=public_user(u))

@app.route("/api/me", methods=["GET", "DELETE", "OPTIONS"])
def me():
    if request.method == "OPTIONS":
        return "", 204
    u = current_user()
    if not u:
        return jsonify(error="Please sign in again."), 401
    if request.method == "DELETE":
        users_col().delete_one({"_id": u["_id"]})
        return jsonify(ok=True)
    return jsonify(user=public_user(u))

@app.route("/api/data", methods=["PUT", "OPTIONS"])
def save_data():
    if request.method == "OPTIONS":
        return "", 204
    u = current_user()
    if not u:
        return jsonify(error="Please sign in again."), 401
    b = request.get_json(silent=True) or {}
    data = b.get("data")
    if not isinstance(data, dict):
        return jsonify(error="Bad data."), 400
    if len(request.data or b"") > 1_500_000:
        return jsonify(error="Data too large."), 413
    now = int(time.time() * 1000)
    users_col().update_one({"_id": u["_id"]}, {"$set": {"data": data, "updated": now}})
    return jsonify(ok=True, updated=now)


# =====================================================================
# 8. BILLING: 7 din free trial, phir Pro (₹99/mahina ya ₹799/saal) Razorpay se
#    - payment ki pushti server par signature check karke hoti hai (browser par bharosa nahi)
#    - webhook bhi same kaam karta hai (agar user payment ke baad tab band kar de)
# =====================================================================
DAY = 86400

def billing_info(u):
    """User ka plan: trial kab tak, Pro kab tak, aur abhi AI/Pro features chalu hain ya nahi."""
    now = int(time.time())
    ts = u.get("trial_start")
    if PAYWALL and not ts and u.get("_id") is not None and users_col() is not None:
        # purane users ka trial paywall chalu hone ke din se shuru
        ts = now
        users_col().update_one({"_id": u["_id"], "trial_start": {"$exists": False}}, {"$set": {"trial_start": ts}})
    ts = ts or now
    trial_end = ts + TRIAL_DAYS * DAY
    pro_until = int(u.get("pro_until") or 0)
    pro = pro_until > now
    trial = now < trial_end
    return {
        "paywall": PAYWALL,
        "active": (not PAYWALL) or pro or trial,
        "pro": pro,
        "pro_until": pro_until or None,
        "trial": trial and not pro,
        "trial_end": trial_end,
        "trial_days_left": max(0, -(-(trial_end - now) // DAY)) if trial else 0,
        "plans": {k: {"amount": v["amount"], "days": v["days"]} for k, v in PLANS.items()},
        "key_id": RZP_KEY_ID or None,
    }

def rzp(method, path, **kw):
    r = requests.request(method, "https://api.razorpay.com/v1" + path, auth=(RZP_KEY_ID, RZP_KEY_SECRET), timeout=20, **kw)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok:
        print("Razorpay error:", r.status_code, str(data)[:300], flush=True)
        raise RuntimeError("razorpay")
    return data

def payments_col():
    col = users_col()
    if col is None:
        return None
    p = col.database["payments"]
    p.create_index("payment_id", unique=True)
    return p

def grant_pro(user_id, plan, payment_id, order_id, amount):
    """Payment ek hi baar gine (payment_id unique). Pro ki tareekh aage badhao."""
    from bson import ObjectId
    from pymongo.errors import DuplicateKeyError
    days = PLANS[plan]["days"]
    try:
        payments_col().insert_one({"payment_id": payment_id, "order_id": order_id, "user": ObjectId(str(user_id)),
                                   "plan": plan, "amount": amount, "at": int(time.time())})
    except DuplicateKeyError:
        return False  # pehle hi gin liya
    col = users_col()
    u = col.find_one({"_id": ObjectId(str(user_id))})
    if not u:
        return False
    start = max(int(time.time()), int(u.get("pro_until") or 0))
    col.update_one({"_id": u["_id"]}, {"$set": {"pro_until": start + days * DAY, "plan": plan}})
    return True

@app.get("/api/billing/status")
def billing_status():
    u = current_user()
    if not u:
        return jsonify(billing={"paywall": PAYWALL, "active": not PAYWALL, "pro": False, "trial": False,
                                "plans": {k: {"amount": v["amount"], "days": v["days"]} for k, v in PLANS.items()},
                                "key_id": RZP_KEY_ID or None, "guest": True})
    return jsonify(billing=billing_info(u))

@app.route("/api/billing/order", methods=["POST", "OPTIONS"])
def billing_order():
    if request.method == "OPTIONS":
        return "", 204
    if not PAYWALL:
        return jsonify(error="Payments are not set up yet."), 503
    u = current_user()
    if not u:
        return jsonify(error="Please sign in first."), 401
    plan = (request.get_json(silent=True) or {}).get("plan")
    if plan not in PLANS:
        return jsonify(error="Unknown plan."), 400
    if too_many("order:" + str(u["_id"]), 15, 3600):
        return jsonify(error="Too many attempts. Try again later."), 429
    try:
        o = rzp("POST", "/orders", json={"amount": PLANS[plan]["amount"], "currency": "INR",
                                          "receipt": f"fm_{str(u['_id'])[-8:]}_{int(time.time())}",
                                          "notes": {"user": str(u["_id"]), "plan": plan}})
    except Exception:
        return jsonify(error="Could not start payment. Please try again."), 502
    return jsonify(order_id=o["id"], amount=o["amount"], currency="INR", key_id=RZP_KEY_ID,
                   name=PLANS[plan]["label"], email=u.get("email"), user_name=u.get("name", ""))

@app.route("/api/billing/verify", methods=["POST", "OPTIONS"])
def billing_verify():
    if request.method == "OPTIONS":
        return "", 204
    if not PAYWALL:
        return jsonify(error="Payments are not set up yet."), 503
    u = current_user()
    if not u:
        return jsonify(error="Please sign in first."), 401
    b = request.get_json(silent=True) or {}
    oid, pid, sig = str(b.get("razorpay_order_id", "")), str(b.get("razorpay_payment_id", "")), str(b.get("razorpay_signature", ""))
    good = hmac.new(RZP_KEY_SECRET.encode(), f"{oid}|{pid}".encode(), hashlib.sha256).hexdigest()
    if not (oid and pid and hmac.compare_digest(good, sig)):
        return jsonify(error="Payment could not be verified."), 400
    try:
        o = rzp("GET", f"/orders/{oid}")
    except Exception:
        return jsonify(error="Could not confirm payment. If money was taken, it will be added in a few minutes."), 502
    notes = o.get("notes") or {}
    plan = notes.get("plan")
    if notes.get("user") != str(u["_id"]) or plan not in PLANS or int(o.get("amount", 0)) != PLANS[plan]["amount"]:
        return jsonify(error="Payment details do not match."), 400
    grant_pro(u["_id"], plan, pid, oid, o.get("amount"))
    return jsonify(billing=billing_info(users_col().find_one({"_id": u["_id"]})))

@app.route("/api/billing/webhook", methods=["POST"])
def billing_webhook():
    """Razorpay webhook (order.paid). Dashboard me URL: https://fitnessdiet-ai.onrender.com/api/billing/webhook"""
    if not (PAYWALL and RZP_WEBHOOK_SECRET):
        return "", 204
    raw = request.get_data()
    good = hmac.new(RZP_WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, request.headers.get("X-Razorpay-Signature", "")):
        return jsonify(error="bad signature"), 400
    ev = request.get_json(silent=True) or {}
    if ev.get("event") in ("order.paid", "payment.captured"):
        pay = (((ev.get("payload") or {}).get("payment") or {}).get("entity")) or {}
        order = (((ev.get("payload") or {}).get("order") or {}).get("entity")) or {}
        oid = pay.get("order_id") or order.get("id")
        notes = order.get("notes") or pay.get("notes") or {}
        if not notes.get("user") and oid:
            try:
                notes = rzp("GET", f"/orders/{oid}").get("notes") or {}
            except Exception:
                notes = {}
        plan, uid = notes.get("plan"), notes.get("user")
        if plan in PLANS and uid and pay.get("id") and int(pay.get("amount", 0)) == PLANS[plan]["amount"]:
            try:
                grant_pro(uid, plan, pay["id"], oid, pay.get("amount"))
            except Exception as e:
                print("webhook grant error:", e, flush=True)
    return jsonify(ok=True)



# =====================================================================
# 9. PAANI KE REMINDER (web push notifications) — bilkul free
#    - phone/browser ek "subscription" deta hai, hum MongoDB me rakhte hain
#    - har kuch minute me server dekhta hai kiska time ho gaya, aur notification bhejta hai
#    - VAPID keys server khud ek baar bana ke MongoDB me rakh leta hai (Render me kuch daalna nahi padta)
#    - sirf jaani-maani push services ko bhejte hain (Google, Mozilla, Apple, Microsoft)
# =====================================================================
import json
import threading
from urllib.parse import urlparse

PUSH_HOSTS = re.compile(r"(^|\.)(fcm\.googleapis\.com|android\.googleapis\.com|push\.services\.mozilla\.com|"
                        r"push\.apple\.com|notify\.windows\.com)$")
PUSH_CONTACT = os.environ.get("PUSH_CONTACT", "mailto:shriganeshfirst@gmail.com").strip()
WATER_MSGS = [
    ("💧 Paani ka time!", "Ek glass paani pi lo. Tap “Pi liya” to add it to today."),
    ("💧 Thoda paani?", "A glass of water now keeps hunger and headaches away."),
    ("💧 Hydration check", "Time for one glass. Small sips count too."),
    ("💧 Glass bhar lo", "Ek glass paani — your body will thank you."),
]
_vapid = None
_push = None
_tick_lock = threading.Lock()
_last_tick = 0.0
_worker_started = False

def push_col():
    global _push
    if _push is None and users_col() is not None:
        _push = users_col().database["push"]
        _push.create_index("endpoint", unique=True)
        _push.create_index("next")
    return _push

def vapid():
    """(Vapid object, public key) — pehli baar banti hai aur MongoDB me save hoti hai."""
    global _vapid
    if _vapid:
        return _vapid
    col = users_col()
    if col is None:
        return None
    from py_vapid import Vapid01
    from py_vapid.utils import b64urlencode
    from cryptography.hazmat.primitives import serialization
    cfg = col.database["config"]
    doc = cfg.find_one({"_id": "vapid"})
    if not doc:
        v = Vapid01()
        v.generate_keys()
        pem = v.private_pem().decode()
        try:
            cfg.insert_one({"_id": "vapid", "pem": pem})
        except Exception:
            pass  # kisi aur worker ne pehle bana di
        doc = cfg.find_one({"_id": "vapid"})
    v = Vapid01.from_pem(doc["pem"].encode())
    raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    _vapid = (v, b64urlencode(raw))
    return _vapid

def clock_min(x, default):
    try:
        x = int(x)
    except Exception:
        return default
    return max(0, min(24 * 60, x))

def next_time(now, every, start, end, tz):
    """Agla reminder kab: abhi + every minute, par sirf user ke start..end time ke beech (user ke local time me)."""
    cand = now + every * 60
    local = cand + tz * 60
    day0 = local - (local % DAY)              # local aadhi raat (seconds)
    m = (local - day0) // 60
    if m < start:
        return day0 + start * 60 - tz * 60
    if m >= end:
        return day0 + DAY + start * 60 - tz * 60
    return cand

def local_day(now, tz):
    return time.strftime("%Y-%m-%d", time.gmtime(now + tz * 60))

@app.get("/api/push/key")
def push_key():
    v = vapid()
    if not v:
        return jsonify(error="Reminders are not set up on the server yet."), 503
    return jsonify(key=v[1])

@app.route("/api/push/subscribe", methods=["POST", "OPTIONS"])
def push_subscribe():
    if request.method == "OPTIONS":
        return "", 204
    if push_col() is None:
        return jsonify(error="Reminders are not set up on the server yet."), 503
    if too_many("push:" + (request.headers.get("X-Forwarded-For", request.remote_addr) or ""), 20, 3600):
        return jsonify(error="Too many tries. Please try later."), 429
    b = request.get_json(silent=True) or {}
    sub = b.get("sub") or {}
    ep = str(sub.get("endpoint") or "")
    keys = sub.get("keys") or {}
    host = urlparse(ep).hostname or ""
    if not ep.startswith("https://") or len(ep) > 1000 or not PUSH_HOSTS.search(host) \
            or not isinstance(keys.get("p256dh"), str) or not isinstance(keys.get("auth"), str):
        return jsonify(error="This browser's notification address is not supported."), 400
    every = int(b.get("every") or 120)
    if every not in (60, 90, 120, 180):
        every = 120
    start, end = clock_min(b.get("from"), 8 * 60), clock_min(b.get("to"), 21 * 60)
    if end <= start:
        start, end = 8 * 60, 21 * 60
    tz = max(-720, min(840, int(b.get("tz") or 330)))
    now = int(time.time())
    doc = {"endpoint": ep, "keys": {"p256dh": keys["p256dh"][:200], "auth": keys["auth"][:100]},
           "every": every, "from": start, "to": end, "tz": tz,
           "next": next_time(now, every, start, end, tz), "updated": now, "fails": 0}
    u = current_user()
    if u:
        doc["user"] = u["_id"]
    push_col().update_one({"endpoint": ep}, {"$set": doc, "$setOnInsert": {"created": now}}, upsert=True)
    return jsonify(ok=True, next=doc["next"])

@app.route("/api/push/unsubscribe", methods=["POST", "OPTIONS"])
def push_unsubscribe():
    if request.method == "OPTIONS":
        return "", 204
    if push_col() is None:
        return jsonify(ok=True)
    ep = str((request.get_json(silent=True) or {}).get("endpoint") or "")
    if ep:
        push_col().delete_one({"endpoint": ep})
    return jsonify(ok=True)

@app.route("/api/push/done", methods=["POST", "OPTIONS"])
def push_done():
    """Aaj ka paani poora ho gaya — aaj aur reminder mat bhejo."""
    if request.method == "OPTIONS":
        return "", 204
    b = request.get_json(silent=True) or {}
    ep, day = str(b.get("endpoint") or ""), str(b.get("day") or "")
    if push_col() is not None and ep and re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        push_col().update_one({"endpoint": ep}, {"$set": {"done_day": day}})
    return jsonify(ok=True)

@app.route("/api/push/test", methods=["POST", "OPTIONS"])
def push_test():
    if request.method == "OPTIONS":
        return "", 204
    ep = str((request.get_json(silent=True) or {}).get("endpoint") or "")
    d = push_col().find_one({"endpoint": ep}) if (push_col() is not None and ep) else None
    if not d:
        return jsonify(error="Reminders are not on for this phone. Turn them on again."), 404
    if too_many("pushtest:" + ep[-40:], 5, 3600):
        return jsonify(error="Too many tests. Try again in an hour."), 429
    if not send_push(d, "💧 Test: reminders work!", "You'll get water reminders at the times you chose."):
        return jsonify(error="Couldn't reach this phone. Turn reminders off and on again."), 502
    return jsonify(ok=True)

def send_push(doc, title, body, tag="water"):
    from pywebpush import webpush, WebPushException
    v = vapid()
    try:
        webpush({"endpoint": doc["endpoint"], "keys": doc["keys"]},
                data=json.dumps({"title": title, "body": body, "tag": tag, "url": "/#home"}),
                vapid_private_key=v[0], vapid_claims={"sub": PUSH_CONTACT}, ttl=3600, timeout=10)
        return True
    except WebPushException as e:
        code = getattr(getattr(e, "response", None), "status_code", 0)
        if code in (404, 410):          # user ne permission hata di / subscription khatam
            push_col().delete_one({"_id": doc["_id"]})
        else:
            push_col().update_one({"_id": doc["_id"]}, {"$inc": {"fails": 1}})
            print("push error:", code, str(e)[:200], flush=True)
        return False
    except Exception as e:
        print("push error:", str(e)[:200], flush=True)
        return False

def push_tick():
    """Jinka time ho gaya unhe reminder bhejo. Kai workers ho to bhi har reminder ek hi baar jaata hai."""
    col = push_col()
    if col is None:
        return 0
    now, sent = int(time.time()), 0
    for d in list(col.find({"next": {"$lte": now}}).limit(300)):
        nxt = next_time(now, d.get("every", 120), d.get("from", 480), d.get("to", 1260), d.get("tz", 330))
        # pehle "claim" karo (next aage badhao); jo worker claim kare wahi bheje
        if not col.find_one_and_update({"_id": d["_id"], "next": d["next"]}, {"$set": {"next": nxt}}):
            continue
        if d.get("fails", 0) >= 20:
            col.delete_one({"_id": d["_id"]})
            continue
        if d.get("done_day") == local_day(now, d.get("tz", 330)):
            continue
        late = now - d["next"] > 3 * 3600      # server so raha tha — purana reminder mat bhejo
        if late:
            continue
        title, body = WATER_MSGS[(now // 3600) % len(WATER_MSGS)]
        if send_push(d, title, body):
            sent += 1
    return sent

def maybe_tick():
    global _last_tick
    if time.time() - _last_tick < 60 or not _tick_lock.acquire(blocking=False):
        return
    try:
        _last_tick = time.time()
        push_tick()
    except Exception as e:
        print("push tick error:", e, flush=True)
    finally:
        _tick_lock.release()

def _push_worker():
    while True:
        time.sleep(90)
        maybe_tick()

@app.before_request
def start_push_worker():
    global _worker_started
    if not _worker_started and MONGODB_URI:
        _worker_started = True
        threading.Thread(target=_push_worker, daemon=True).start()

@app.get("/api/push/tick")
def push_tick_route():
    """cron-job.org ise bhi bula sakta hai (server ko jagaye rakhne ke saath reminder bhi chalenge)."""
    maybe_tick()
    return jsonify(ok=True)

# local test ke liye: python app.py   (Render par gunicorn chalata hai)
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
