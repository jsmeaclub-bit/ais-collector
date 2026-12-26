import os
import re
import json
import time
import math
import subprocess
import sys
from datetime import datetime, timezone, timedelta

try:
    from google import genai
    from google.genai import types as genai_types
    HAS_GENAI = True
except ImportError:
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "google-genai"])
        from google import genai
        from google.genai import types as genai_types
        HAS_GENAI = True
    except Exception:
        HAS_GENAI = False

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "auto")

# Search Grounding + JSON生成に適さない特化モデルを自動除外するキーワード
_EXCLUDED_MODEL_KEYWORDS = (
    "omni", "transcribe", "tts", "audio", "speech", "live",
    "image", "banana", "imagen", "veo", "video", "lyria", "music",
    "embedding", "aqa", "robotics", "computer-use", "gemma",
    "learnlm", "medlm", "vision", "lite", "1.0", "1.5", "2.0"
)
_FALLBACK_TEXT_FLASH_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
]
_RESOLVED_GEMINI_MODELS = None
GEMINI_MAX_QUERIES_PER_RUN = int(os.environ.get("GEMINI_MAX_QUERIES_PER_RUN", "25"))
GEMINI_UNSEEN_COUNT_PER_RUN = int(os.environ.get("GEMINI_UNSEEN_COUNT_PER_RUN", "0"))
GEMINI_UNSEEN_COOLDOWN_DAYS = int(os.environ.get("GEMINI_UNSEEN_COOLDOWN_DAYS", "7"))

GEMINI_GAP_CACHE_FILE = os.path.join("data", "gemini_gap_cache.json")
GEMINI_UNSEEN_CACHE_FILE = os.path.join("data", "gemini_unseen_cache.json")
GEMINI_ROUTE_FEATURES_LOG = os.path.join("data", "gemini_unseen_route_features.jsonl")

CAPE_GOOD_HOPE = [-34.95, 19.00]

# サハリン・オホーツク海発着船が北方領土回避エリア(43.2-45.6N, 144.9-149.0E)とサハリン・カムチャツカ陸地を避けて外洋に出る入口中継点
NSR_OKHOTSK_EXIT_EAST_TO_WEST = [
    [46.05, 142.85],   # アニワ湾出口
    [45.78, 143.65],   # 中知床岬(46.02N)南沖・北方領土上限(45.60N)北側の安全回廊
    [48.50, 150.50],   # オホーツク海中央
    [49.85, 155.00],   # 第四千島海峡（幌筵島南方の広い水路）
]

NSR_WAYPOINTS_EAST_TO_WEST = [
    [50.80, 158.50],   # カムチャツカ半島南端（ロパトカ岬）東方沖
    [53.20, 162.20],   # カムチャツカ南東沖
    [56.20, 164.80],   # カムチャツキー岬・コマンドルスキー諸島間の中央水路
    [59.00, 173.00],   # オリュトルスキー岬南東沖（陸岸から十分な離岸）
    [61.80, -177.50],  # ベーリング海西部（ナヴァリン岬南東沖）
    [64.15, -171.85],  # アナディリ海峡中央（チュクチ半島・セントローレンス島間）
    [65.75, -168.60],  # ベーリング海峡東水路（ダイオミード諸島回避）
    [67.85, -171.50],  # チュクチ海
    [69.85, -178.50],  # ロング海峡中央（チュクチ本土とウランゲリ島の中間）
    [72.00, 164.00],   # 東シベリア海（メドヴェジイ諸島北方沖）
    [75.20, 158.50],   # デ・ロング諸島東方沖
    [77.45, 148.00],   # ノヴォシビルスク諸島・ベネット島北方沖（開水面）
    [77.55, 125.00],   # ラプテフ海北部
    [77.65, 108.50],   # ヴィリキツキー海峡東アプローチ
    [77.87, 104.20],   # ヴィリキツキー海峡中央（チェリュスキン岬77.72Nの北沖）
    [77.85, 96.50],    # ルスキー島（ノルデンショルド群島）北方沖
    [77.85, 86.00],    # キーロフ諸島・ウエジネニヤ島北方沖（カラ海北部回廊）
    [77.65, 74.00],    # カラ海北西部（ヤマルへのV字南下をなくしノヴァヤゼムリャ東岸から離岸）
    [77.45, 68.00],    # ノヴァヤゼムリャ北端（ジェラニヤ岬76.95Nの北方30海里沖）
    [75.60, 52.00],    # バレンツ海北部
    [72.30, 31.00],    # バレンツ海西部（ムルマンスク・ヴァランゲル沖）
    [71.50, 24.50],    # ノールカップ北方沖
    [69.80, 16.00],    # トロムソ・アンデネス沖
    [63.00, 4.50],     # ノルウェー海（スタッド沖）
]

SPARSE_AIS_ZONES = {
    "CHINA":         (18.0, 41.5, 107.5, 124.5),
    "RUSSIA":        (45.0, 82.5, 30.0, 180.0),
    "RUSSIA_BERING": (60.0, 82.5, -180.0, -165.0),
    "INDIA":         (5.0, 25.5, 66.0, 92.0),
    "MIDDLE_EAST":   (11.0, 32.5, 31.5, 63.0),
}

_GEMINI_GAP_CACHE = {}
_GEMINI_UNSEEN_CACHE = {}
_GEMINI_CACHE_DIRTY = False
_UNSEEN_CACHE_DIRTY = False
_GEMINI_CLIENT = None
_GEMINI_QUERIES_THIS_RUN = 0

def wrap_lng(lng):
    if lng > 180.0 or lng < -180.0:
        lng = ((lng + 180.0) % 360.0) - 180.0
    return lng

def wrapped_lng_diff(lng1, lng2):
    return ((lng2 - lng1 + 180.0) % 360.0) - 180.0

def haversine_nm(p1, p2):
    r_nm = 3440.065
    lat1, lat2 = math.radians(p1[0]), math.radians(p2[0])
    dlat = lat2 - lat1
    dlng = math.radians(wrapped_lng_diff(p1[1], p2[1]))
    a = math.sin(dlat * 0.5) ** 2 + math.cos(lat1) * math.cos(lat2) * (math.sin(dlng * 0.5) ** 2)
    return 2.0 * r_nm * math.asin(min(1.0, math.sqrt(a)))

def route_length_nm(coords):
    if not coords or len(coords) < 2:
        return 0.0
    return sum(haversine_nm(coords[i], coords[i + 1]) for i in range(len(coords) - 1))

def get_queries_count():
    return _GEMINI_QUERIES_THIS_RUN

def _score_text_flash_model(model_id):
    """
    Search Grounding 用の標準テキスト Flash モデルを優先度スコア化する。
    omni / transcribe / lite 等の非対象モデルは None を返す。
    """
    m = model_id.lower().strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    if not m.startswith("gemini-"):
        return None
    for bad in _EXCLUDED_MODEL_KEYWORDS:
        if bad in m:
            return None
    # 標準の flash 系を最優先（pro はコスト・速度面で次点）
    is_flash = "flash" in m
    is_pro = "pro" in m
    is_helium = "helium" in m
    if not (is_flash or is_pro or is_helium):
        return None
    ver_match = re.search(r"gemini-(\d+)(?:\.(\d+))?", m)
    if ver_match:
        major = int(ver_match.group(1))
        minor = int(ver_match.group(2) or 0)
    elif is_helium:
        major, minor = 4, 0
    else:
        return None
    if major < 2 or (major == 2 and minor < 5):
        return None
    tier_bonus = 20 if (is_flash or is_helium) else 5
    stable_bonus = 0 if ("preview" in m or "exp" in m) else 3
    latest_penalty = -2 if m.endswith("-latest") else 0
    return (major * 100 + minor * 10 + tier_bonus + stable_bonus + latest_penalty, m)

def _resolve_candidate_models(client):
    global _RESOLVED_GEMINI_MODELS
    if _RESOLVED_GEMINI_MODELS:
        return _RESOLVED_GEMINI_MODELS
    configured = str(GEMINI_MODEL or "auto").strip()
    candidates = []
    # 明示指定がある場合でも、omni/transcribe 等の誤指定でなければ先頭候補にしつつ自動リストも後続に並べる
    if configured and configured.lower() != "auto":
        chk = _score_text_flash_model(configured)
        if chk is not None:
            candidates.append(chk[1])
        else:
            print(f"[WARN][GEMINI_AIS] 指定モデル '{configured}' はWeb検索補完に不向きなため自動選択へ切替えます", flush=True)
    scored = []
    try:
        for m_obj in client.models.list():
            name = getattr(m_obj, "name", "") or ""
            actions = getattr(m_obj, "supported_actions", None)
            if actions and isinstance(actions, (list, tuple, set)):
                act_l = {str(a).lower() for a in actions}
                if act_l and not any("generatecontent" in a for a in act_l):
                    continue
            sc = _score_text_flash_model(name)
            if sc is not None:
                scored.append(sc)
        scored.sort(key=lambda x: x[0], reverse=True)
        for _, m_id in scored:
            if m_id not in candidates:
                candidates.append(m_id)
    except Exception as e:
        print(f"[WARN][GEMINI_AIS] モデル一覧の自動取得失敗 (フォールバック候補を使用): {e}", flush=True)
    for fb in _FALLBACK_TEXT_FLASH_MODELS:
        if fb not in candidates:
            candidates.append(fb)
    _RESOLVED_GEMINI_MODELS = candidates
    print(f"[INFO][GEMINI_AIS] 使用モデル自動選択: primary={_RESOLVED_GEMINI_MODELS[0]} (候補={_RESOLVED_GEMINI_MODELS[:4]})", flush=True)
    return _RESOLVED_GEMINI_MODELS

def _build_gemini_config(model_name=None):
    tools = [genai_types.Tool(google_search=genai_types.GoogleSearch())]
    model_l = str(model_name or GEMINI_MODEL).lower()
    if model_l.startswith("gemini-3") or model_l.startswith("gemini-4") or "helium" in model_l:
        try:
            t_cfg = genai_types.ThinkingConfig(thinking_level="LOW")
            return genai_types.GenerateContentConfig(tools=tools, thinking_config=t_cfg)
        except Exception:
            return genai_types.GenerateContentConfig(tools=tools)
    return genai_types.GenerateContentConfig(tools=tools, temperature=0.0)

def _generate_content_with_fallback(client, prompt):
    global _RESOLVED_GEMINI_MODELS
    models = list(_resolve_candidate_models(client))
    last_err = None
    for idx, m_name in enumerate(models[:4]):
        try:
            resp = client.models.generate_content(
                model=m_name,
                contents=prompt,
                config=_build_gemini_config(m_name),
            )
            if idx > 0:
                # 失敗した先頭モデルを後ろへ回し、次回以降は成功したモデルを優先
                _RESOLVED_GEMINI_MODELS = [m_name] + [x for x in models if x != m_name]
                print(f"[INFO][GEMINI_AIS] フォールバック成功: 優先モデルを {m_name} に更新", flush=True)
            return resp
        except Exception as e:
            last_err = e
            err_s = str(e).lower()
            if any(k in err_s for k in ("not found", "404", "unsupported", "not supported", "invalid", "permission", "400", "deprecate")):
                print(f"[WARN][GEMINI_AIS] モデル {m_name} 非対応/エラーのため次候補へ切替: {e}", flush=True)
                continue
            raise
    if last_err:
        raise last_err
    return None

def _can_query_gemini():
    return bool(HAS_GENAI and GEMINI_API_KEY and _GEMINI_QUERIES_THIS_RUN < GEMINI_MAX_QUERIES_PER_RUN)

def _get_client():
    global _GEMINI_CLIENT
    if _GEMINI_CLIENT is None:
        if not HAS_GENAI or not GEMINI_API_KEY:
            return None
        try:
            _GEMINI_CLIENT = genai.Client(api_key=GEMINI_API_KEY)
        except Exception as e:
            print(f"[WARN][GEMINI_AIS] Client初期化失敗: {e}", flush=True)
            return None
    return _GEMINI_CLIENT

def load_gemini_caches():
    global _GEMINI_GAP_CACHE, _GEMINI_UNSEEN_CACHE
    _GEMINI_GAP_CACHE.clear()
    _GEMINI_UNSEEN_CACHE.clear()
    if os.path.exists(GEMINI_GAP_CACHE_FILE):
        try:
            with open(GEMINI_GAP_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _GEMINI_GAP_CACHE = data
                    print(f"[INFO] Gemini空白区間キャッシュ読込: {len(_GEMINI_GAP_CACHE)} 件", flush=True)
        except Exception:
            _GEMINI_GAP_CACHE = {}
    if os.path.exists(GEMINI_UNSEEN_CACHE_FILE):
        try:
            with open(GEMINI_UNSEEN_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _GEMINI_UNSEEN_CACHE = data
                    print(f"[INFO] Gemini未測定船キャッシュ読込: {len(_GEMINI_UNSEEN_CACHE)} 件", flush=True)
        except Exception:
            _GEMINI_UNSEEN_CACHE = {}

def save_gemini_caches():
    global _GEMINI_CACHE_DIRTY, _UNSEEN_CACHE_DIRTY
    if _GEMINI_CACHE_DIRTY:
        try:
            os.makedirs(os.path.dirname(GEMINI_GAP_CACHE_FILE), exist_ok=True)
            with open(GEMINI_GAP_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(_GEMINI_GAP_CACHE, f, ensure_ascii=False, indent=2)
            _GEMINI_CACHE_DIRTY = False
        except Exception as e:
            print(f"[WARN] Gemini空白区間キャッシュ保存失敗: {e}", flush=True)
    if _UNSEEN_CACHE_DIRTY:
        try:
            os.makedirs(os.path.dirname(GEMINI_UNSEEN_CACHE_FILE), exist_ok=True)
            with open(GEMINI_UNSEEN_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(_GEMINI_UNSEEN_CACHE, f, ensure_ascii=False, indent=2)
            _UNSEEN_CACHE_DIRTY = False
        except Exception as e:
            print(f"[WARN] Gemini未測定船キャッシュ保存失敗: {e}", flush=True)

def _extract_json_object(raw_text):
    if not raw_text:
        return None
    cleaned = re.sub(r"```(?:json)?", "", raw_text, flags=re.IGNORECASE).strip()
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None

def _clean_waypoints(raw_wps):
    out = []
    for wp in (raw_wps or []):
        if not isinstance(wp, dict):
            continue
        try:
            la = float(wp.get("lat"))
            ln = float(wp.get("lng"))
            if -85.0 <= la <= 85.0 and -180.0 <= ln <= 180.0:
                out.append({
                    "name": str(wp.get("name", "")).strip()[:60],
                    "lat": round(la, 4),
                    "lng": round(wrap_lng(ln), 4),
                    "timestamp": str(wp.get("timestamp", "")).strip()[:25],
                })
        except Exception:
            continue
    return out[:6]

def append_route_feature_log(mmsi, ship_info, record):
    info = ship_info or {}
    feats = record.get("features") or []
    if not isinstance(feats, list):
        feats = [str(feats)] if feats else []
    clean_feats = [str(x).strip()[:40] for x in feats if str(x).strip()][:8]
    entry = {
        "logged_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "mmsi": str(mmsi),
        "ship_name": info.get("name", ""),
        "imo": info.get("imo", "-"),
        "category": info.get("category", "-"),
        "ship_type": info.get("type", "-"),
        "found": bool(record.get("found")),
        "lat": record.get("lat"),
        "lng": record.get("lng"),
        "location": record.get("location", ""),
        "date": record.get("date", ""),
        "corridor": record.get("corridor", "UNKNOWN"),
        "features": clean_feats,
        "waypoints": record.get("waypoints", []),
        "route_summary": record.get("route_summary", ""),
    }
    feat_label = ", ".join(clean_feats) if clean_feats else "none"
    print(
        f"[ROUTE_FEATURE] MMSI={entry['mmsi']} ({entry['ship_name']}) "
        f"type={entry['ship_type']} found={entry['found']} "
        f"pos=({entry['lat']}, {entry['lng']}) [{entry['location']}] "
        f"corridor={entry['corridor']} features=[{feat_label}] "
        f"summary={entry['route_summary']}",
        flush=True,
    )
    try:
        os.makedirs(os.path.dirname(GEMINI_ROUTE_FEATURES_LOG), exist_ok=True)
        with open(GEMINI_ROUTE_FEATURES_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[WARN][ROUTE_FEATURE] ログ書込失敗 MMSI={mmsi}: {e}", flush=True)

def detect_sparse_regions_between(p1, p2, time_diff_hrs):
    if not time_diff_hrs or time_diff_hrs < 72.0:
        return []
    d_nm = haversine_nm(p1, p2)
    hit = []
    dlng = wrapped_lng_diff(p1[1], p2[1])
    steps = max(6, int(math.hypot(p2[0] - p1[0], dlng) / 1.0))
    for z_name, (la1, la2, ln1, ln2) in SPARSE_AIS_ZONES.items():
        for s in range(steps + 1):
            t = s / float(steps)
            lat = p1[0] + (p2[0] - p1[0]) * t
            lng = wrap_lng(p1[1] + dlng * t)
            if la1 <= lat <= la2 and ln1 <= lng <= ln2:
                lbl = "RUSSIA" if z_name == "RUSSIA_BERING" else z_name
                if lbl not in hit:
                    hit.append(lbl)
                break
    if d_nm >= 450.0 and hit:
        return hit
    if d_nm >= 2500.0 and time_diff_hrs >= 168.0:
        return hit if hit else ["LONG_OCEAN"]
    if time_diff_hrs >= 144.0 and d_nm >= 25.0:
        for z_name, (la1, la2, ln1, ln2) in SPARSE_AIS_ZONES.items():
            if (la1 - 6.0 <= p1[0] <= la2 + 6.0 and ln1 - 6.0 <= p1[1] <= ln2 + 6.0) or \
               (la1 - 6.0 <= p2[0] <= la2 + 6.0 and ln1 - 6.0 <= p2[1] <= ln2 + 6.0):
                lbl = "RUSSIA" if z_name == "RUSSIA_BERING" else z_name
                if lbl not in hit:
                    hit.append(lbl)
        if hit:
            return hit
    return []

def query_gemini_sparse_waypoints(mmsi, ship_info, t1, p1, t2, p2, prev_dest, curr_dest, sparse_zones):
    global _GEMINI_CACHE_DIRTY, _GEMINI_QUERIES_THIS_RUN
    t1_day = t1.strftime("%Y-%m-%d") if t1 != datetime.min else "unknown"
    t2_day = t2.strftime("%Y-%m-%d") if t2 != datetime.min else "unknown"
    cache_key = f"{mmsi}|{t1_day}|{round(p1[0],2)},{round(p1[1],2)}->{t2_day}|{round(p2[0],2)},{round(p2[1],2)}"
    if cache_key in _GEMINI_GAP_CACHE:
        return _GEMINI_GAP_CACHE[cache_key]
    if not _can_query_gemini():
        return None
    info = ship_info or {}
    ship_name = info.get("name", "").strip()
    imo_no = info.get("imo", "-").strip()
    ship_type = info.get("type", "-").strip()
    if not ship_name and imo_no in ("-", "", "0"):
        return None
    client = _get_client()
    if not client:
        return None
    _GEMINI_QUERIES_THIS_RUN += 1
    t1_str = t1.strftime("%Y-%m-%d %H:%M UTC")
    t2_str = t2.strftime("%Y-%m-%d %H:%M UTC")
    zones_str = ", ".join(sparse_zones)
    prompt = (
        f"Search public AIS tracking records, port call histories, and maritime position reports for vessel "
        f"'{ship_name}' (MMSI: {mmsi}, IMO: {imo_no}, Type: {ship_type}).\n"
        f"Observed terrestrial AIS points:\n"
        f"- Start: {t1_str} at ({p1[0]:.4f}, {p1[1]:.4f}), declared destination: '{prev_dest or '-'}'\n"
        f"- End:   {t2_str} at ({p2[0]:.4f}, {p2[1]:.4f}), declared destination: '{curr_dest or '-'}'\n"
        f"- Candidate low-coverage regions: {zones_str} (China, Russia/Arctic NSR, India, Middle East/Red Sea).\n\n"
        f"Find publicly reported intermediate AIS positions, port calls (arrivals/departures), or strait/canal transits "
        f"between {t1_str} and {t2_str}. Do NOT guess or fabricate coordinates; only include waypoints backed by search results.\n"
        f"Respond ONLY with valid JSON:\n"
        f'{{"corridor": "NSR" | "CAPE" | "SUEZ" | "PANAMA" | "CHINA_COAST" | "INDIA_ME" | "STANDARD" | "UNKNOWN", '
        f'"confidence": "high" | "medium" | "low", '
        f'"waypoints": [{{"name": "port or sea area", "lat": 0.0, "lng": 0.0, "timestamp": "YYYY-MM-DD HH:MM"}}], '
        f'"features": ["short_route_feature_tags"], '
        f'"route_summary": "concise summary of observed route"}}'
    )
    try:
        resp = _generate_content_with_fallback(client, prompt)
        parsed = _extract_json_object(getattr(resp, "text", ""))
        if not isinstance(parsed, dict):
            parsed = {"corridor": "UNKNOWN", "confidence": "low", "waypoints": [], "features": [], "route_summary": "unparsed"}
        feats = parsed.get("features") or []
        if not isinstance(feats, list):
            feats = [str(feats)] if feats else []
        record = {
            "corridor": str(parsed.get("corridor", "UNKNOWN")).upper(),
            "confidence": str(parsed.get("confidence", "low")).lower(),
            "waypoints": _clean_waypoints(parsed.get("waypoints")),
            "features": [str(x).strip()[:40] for x in feats if str(x).strip()][:8],
            "route_summary": str(parsed.get("route_summary", "")).strip()[:240],
            "queried_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }
        _GEMINI_GAP_CACHE[cache_key] = record
        _GEMINI_CACHE_DIRTY = True
        print(
            f"[INFO][GEMINI_AIS] MMSI={mmsi} ({ship_name}) zones={zones_str} -> "
            f"corridor={record['corridor']} ({record['confidence']}) wps={len(record['waypoints'])}",
            flush=True,
        )
        return record
    except Exception as e:
        print(f"[WARN][GEMINI_AIS] 検索エラー MMSI={mmsi}: {type(e).__name__}: {e}", flush=True)
        return None

def search_unseen_vessels_fixed(
    master_map,
    observed_mmsis,
    count_per_run=GEMINI_UNSEEN_COUNT_PER_RUN,
    cooldown_days=GEMINI_UNSEEN_COOLDOWN_DAYS,
):
    global _GEMINI_QUERIES_THIS_RUN, _UNSEEN_CACHE_DIRTY
    if count_per_run <= 0 or not _can_query_gemini():
        return {}
    unseen_mmsis = [m for m in master_map.keys() if m not in observed_mmsis]
    if not unseen_mmsis:
        return {}
    now_utc = datetime.now(timezone.utc)
    cooldown_delta = timedelta(days=max(1, cooldown_days))
    eligible = []
    for mmsi in unseen_mmsis:
        rec = _GEMINI_UNSEEN_CACHE.get(mmsi)
        last_q_str = (rec or {}).get("queried_at")
        if last_q_str:
            try:
                last_q = datetime.strptime(last_q_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                if now_utc - last_q < cooldown_delta:
                    continue
            except Exception:
                pass
            sort_key = (1, last_q_str, mmsi)
        else:
            sort_key = (0, "", mmsi)
        eligible.append((sort_key, mmsi))
    eligible.sort(key=lambda x: x[0])
    selected = [mmsi for _, mmsi in eligible[:count_per_run]]
    if not selected:
        return {}
    client = _get_client()
    if not client:
        return {}
    located_ships = {}
    searched_cnt = 0
    for mmsi in selected:
        if not _can_query_gemini():
            break
        info = master_map.get(mmsi, {})
        ship_name = info.get("name", "").strip()
        imo_no = info.get("imo", "-").strip()
        ship_type = info.get("type", "-").strip()
        if not ship_name and imo_no in ("-", "", "0"):
            continue
        _GEMINI_QUERIES_THIS_RUN += 1
        searched_cnt += 1
        prompt = (
            f"Search public terrestrial AIS records, port call histories, and coastal/strait/canal reports for vessel "
            f"'{ship_name}' (MMSI: {mmsi}, IMO: {imo_no}, Type: {ship_type}).\n"
            f"Focus on coastal/port/strait/canal observations within terrestrial AIS coverage (rather than mid-ocean satellite positions) "
            f"AND summarize route characteristics (especially long-haul corridors, China port calls, Arctic NSR, or canal/strait transits).\n"
            f"Do NOT fabricate coordinates if not found in search results.\n"
            f"Respond ONLY with valid JSON:\n"
            f'{{"found": true/false, "lat": 0.0, "lng": 0.0, "location": "coastal port, strait, or anchorage", '
            f'"date": "YYYY-MM-DD", "destination": "", '
            f'"corridor": "NSR" | "CAPE" | "SUEZ" | "PANAMA" | "CHINA_COAST" | "INDIA_ME" | "REGIONAL" | "UNKNOWN", '
            f'"features": ["tags_like_china_port_call_or_long_haul_corridor_or_arctic_nsr_or_cape_detour_or_strait_transit"], '
            f'"waypoints": [{{"name": "port or strait", "lat": 0.0, "lng": 0.0, "timestamp": "YYYY-MM-DD"}}], '
            f'"route_summary": "concise summary of route, long-haul/China port calls, and operating pattern"}}'
        )
        try:
            resp = _generate_content_with_fallback(client, prompt)
            parsed = _extract_json_object(getattr(resp, "text", "")) or {}
            found = bool(parsed.get("found"))
            lat_v = parsed.get("lat")
            lng_v = parsed.get("lng")
            lat_clean = None
            lng_clean = None
            if found and lat_v is not None and lng_v is not None:
                try:
                    lf = float(lat_v)
                    lnf = float(lng_v)
                    if -85.0 <= lf <= 85.0 and -180.0 <= lnf <= 180.0 and not (abs(lf) < 0.001 and abs(lnf) < 0.001):
                        lat_clean = round(lf, 4)
                        lng_clean = round(wrap_lng(lnf), 4)
                    else:
                        found = False
                except Exception:
                    found = False
            feats = parsed.get("features") or []
            if not isinstance(feats, list):
                feats = [str(feats)] if feats else []
            entry = {
                "found": found and lat_clean is not None and lng_clean is not None,
                "lat": lat_clean,
                "lng": lng_clean,
                "location": str(parsed.get("location", "")).strip()[:80],
                "date": str(parsed.get("date", "")).strip()[:20],
                "destination": str(parsed.get("destination", "")).strip()[:40],
                "corridor": str(parsed.get("corridor", "UNKNOWN")).upper(),
                "features": [str(x).strip()[:40] for x in feats if str(x).strip()][:8],
                "waypoints": _clean_waypoints(parsed.get("waypoints")),
                "route_summary": str(parsed.get("route_summary", "")).strip()[:240],
                "queried_at": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
            }
            _GEMINI_UNSEEN_CACHE[mmsi] = entry
            _UNSEEN_CACHE_DIRTY = True
            append_route_feature_log(mmsi, info, entry)
            if entry["found"]:
                located_ships[mmsi] = entry
            time.sleep(0.4)
        except Exception as e:
            print(f"[WARN][GEMINI_UNSEEN] 検索エラー MMSI={mmsi}: {type(e).__name__}: {e}", flush=True)
    save_gemini_caches()
    print(
        f"[INFO][GEMINI_UNSEEN] 未測定船 {len(unseen_mmsis)} 隻中 {searched_cnt} 隻を検索(固定枠={count_per_run})、"
        f"{len(located_ships)} 隻の位置を特定",
        flush=True,
    )
    return located_ships

def _is_okhotsk_or_sakhalin_point(pt):
    return 45.5 <= pt[0] <= 55.5 and 140.0 <= pt[1] <= 155.5

def reroute_via_northern_sea_route(p1, p2, query_searoute_fn, subdivide_fn, crosses_land_fn, extra_waypoints=None):
    east_to_west = (p1[1] > 90.0 or p1[1] < -150.0) and (-25.0 <= p2[1] <= 45.0)
    if east_to_west:
        prefix_wps = [list(w) for w in NSR_OKHOTSK_EXIT_EAST_TO_WEST] if _is_okhotsk_or_sakhalin_point(p1) else []
        base_wps = prefix_wps + [list(w) for w in NSR_WAYPOINTS_EAST_TO_WEST]
    else:
        suffix_wps = [list(w) for w in reversed(NSR_OKHOTSK_EXIT_EAST_TO_WEST)] if _is_okhotsk_or_sakhalin_point(p2) else []
        base_wps = [list(w) for w in reversed(NSR_WAYPOINTS_EAST_TO_WEST)] + suffix_wps

    # 北極圏(>=60N)ではGemini由来の湾奥中継点(サベッタ等)を混ぜると半島横断やカクつきの原因になるため、検証済み沖合幹線に統一する
    if extra_waypoints:
        for wp in extra_waypoints:
            if 45.0 <= wp[0] < 60.0 and base_wps:
                best_pos = min(range(len(base_wps)), key=lambda idx: haversine_nm(base_wps[idx], wp))
                base_wps.insert(best_pos + 1, list(wp))

    trimmed_wps = []
    for wp in base_wps:
        min_clear = 20.0 if (45.5 <= wp[0] <= 52.0 and 142.0 <= wp[1] <= 160.0) else 120.0
        if haversine_nm(p1, wp) > min_clear and haversine_nm(wp, p2) > min_clear:
            trimmed_wps.append(wp)

    chain = [list(p1)] + trimmed_wps + [list(p2)]
    combined = [list(p1)]
    for idx in range(len(chain) - 1):
        a_pt, b_pt = chain[idx], chain[idx + 1]
        leg = None
        is_okhotsk_corridor = (_is_okhotsk_or_sakhalin_point(a_pt) or _is_okhotsk_or_sakhalin_point(b_pt)) and (a_pt[0] >= 45.6 and b_pt[0] >= 45.6)
        # 北緯60度以上の北極圏では searoute の粗い格子メッシュ（カラ海峡への巨大コの字迂回）を呼ばない
        if not is_okhotsk_corridor and a_pt[0] < 60.0 and b_pt[0] < 60.0:
            leg = query_searoute_fn(a_pt, b_pt)
        if not leg:
            sub_seg = subdivide_fn([a_pt, b_pt], 1.0)
            if a_pt[0] >= 60.0 or b_pt[0] >= 60.0 or is_okhotsk_corridor:
                leg = sub_seg
            elif not crosses_land_fn(sub_seg, use_buffer=False):
                leg = sub_seg
            else:
                leg = query_searoute_fn(a_pt, b_pt) or sub_seg
        if leg and len(leg) >= 2:
            combined.extend(leg[1:])
        else:
            combined.append(list(b_pt))
    return combined if len(combined) >= 2 else None

def is_arctic_nsr_candidate_vessel(ship_info=None, gemini_rec=None):
    """
    船主・運航者・船名や Gemini 検索結果から北極海航路(NSR / Yamal / Sabetta / Arc7)関連船か判定する。
    """
    info = ship_info or {}
    meta_blob = " ".join([
        str(info.get("name", "")),
        str(info.get("owner", "")),
        str(info.get("operator", "")),
        str(info.get("type", "")),
    ]).upper()
    arctic_keywords = (
        "ARCTIC", "YAMAL", "SABETTA", "NSR", "MURMANSK", "ARC7",
        "URVANTSEV", "ZUBOV", " VIZE", "SHOKALSKY", "DAVYDOV",
        "VORONIN", "MALYGIN", "SEDOV", "BRUSILOV", "LAPTEV", "VILKITSKY",
    )
    if any(k in meta_blob for k in arctic_keywords):
        return True
    if gemini_rec and isinstance(gemini_rec, dict):
        if str(gemini_rec.get("corridor", "")).upper() == "NSR":
            return True
        g_blob = (
            str(gemini_rec.get("route_summary", "")) + " " +
            " ".join(str(f) for f in (gemini_rec.get("features") or [])) + " " +
            " ".join(str((w or {}).get("name", "")) for w in (gemini_rec.get("waypoints") or []))
        ).upper()
        if any(k in g_blob for k in ("SABETTA", "YAMAL", "NORTHERN SEA ROUTE", "ARCTIC", "BERING", "MURMANSK", "NSR")):
            return True
    return False

def should_divert_to_nsr(base_coords, p1, p2, time_diff_hrs, nsr_builder_fn, ship_info=None, prev_vec=None, next_vec=None, gemini_rec=None):
    if not time_diff_hrs or time_diff_hrs < 120.0:
        return False
    is_p1_asia = (p1[0] >= 18.0 and (p1[1] >= 105.0 or p1[1] <= -160.0))
    is_p2_asia = (p2[0] >= 18.0 and (p2[1] >= 105.0 or p2[1] <= -160.0))
    is_p1_euro = (p1[0] >= 42.0 and -15.0 <= p1[1] <= 45.0)
    is_p2_euro = (p2[0] >= 42.0 and -15.0 <= p2[1] <= 45.0)
    if not ((is_p1_asia and is_p2_euro) or (is_p2_asia and is_p1_euro)):
        return False

    arctic_hint = is_arctic_nsr_candidate_vessel(ship_info=ship_info, gemini_rec=gemini_rec)
    euro_pt = p2 if is_p2_euro else p1
    asia_pt = p1 if is_p1_asia else p2
    # 欧州側がノルウェー海・バレンツ海圏(58N以北)、または欧州到着直後に高緯度北上中、またはアジア側サハリン以北(44N以北)
    euro_arctic_approach = (
        euro_pt[0] >= 58.0 or
        (is_p2_euro and next_vec is not None and euro_pt[0] >= 42.5 and next_vec[0] > 1.2) or
        (is_p1_euro and prev_vec is not None and euro_pt[0] >= 42.5 and prev_vec[0] < -1.2)
    )
    high_lat_asia = asia_pt[0] >= 44.0

    if arctic_hint:
        nsr_path = nsr_builder_fn(p1, p2)
        if nsr_path:
            nsr_spd = route_length_nm(nsr_path) / time_diff_hrs
            if 5.5 <= nsr_spd <= 21.5:
                return True

    if high_lat_asia and is_p1_euro or (high_lat_asia and is_p2_euro):
        base_nm = route_length_nm(base_coords) if base_coords else haversine_nm(p1, p2) * 1.35
        if (base_nm / time_diff_hrs) >= 16.5 or euro_arctic_approach:
            nsr_path = nsr_builder_fn(p1, p2)
            if nsr_path:
                nsr_spd = route_length_nm(nsr_path) / time_diff_hrs
                if 7.5 <= nsr_spd <= 20.5:
                    return True
    return False

def _max_plausible_long_haul_speed(ship_info, default_max=25.0):
    info = ship_info or {}
    t_str = str(info.get("type", "")).upper()
    if any(k in t_str for k in ("LNG", "TANKER", "BULK", "ORE", "WOOD", "CHIP", "GENERAL CARGO", "CHEMICAL", "LPG")):
        return 21.5
    if any(k in t_str for k in ("VEHICLE", "CAR", "RO-RO", "CONTAINER")):
        return 24.5
    return min(default_max, 25.0)

def build_route_from_gemini_guidance(
    p1, p2, time_diff_hrs, gemini_rec,
    port_approach_fn, interpolate_leg_fn, cape_reroute_fn, nsr_reroute_fn,
    max_speed_knots=26.0, mmsi="UNKNOWN", ship_info=None
):
    is_asia_euro = (
        (p1[0] >= 18.0 and (p1[1] >= 105.0 or p1[1] <= -160.0) and p2[0] >= 42.0 and -15.0 <= p2[1] <= 45.0) or
        (p2[0] >= 18.0 and (p2[1] >= 105.0 or p2[1] <= -160.0) and p1[0] >= 42.0 and -15.0 <= p1[1] <= 45.0)
    )
    arctic_vessel = is_arctic_nsr_candidate_vessel(ship_info=ship_info, gemini_rec=gemini_rec)

    if not gemini_rec and not (is_asia_euro and arctic_vessel):
        return None
    corridor = str((gemini_rec or {}).get("corridor", "UNKNOWN")).upper()
    # 北極圏関連船(Arc7 LNG船等)のアジア<->欧州区間は、旧キャッシュがCAPE/SUEZ/STANDARDでもNSRが妥当速力ならNSRへ強制上書き
    if is_asia_euro and arctic_vessel:
        nsr_test = nsr_reroute_fn(p1, p2)
        if nsr_test and time_diff_hrs and time_diff_hrs > 0:
            nsr_spd = route_length_nm(nsr_test) / time_diff_hrs
            if 5.0 <= nsr_spd <= 21.5:
                corridor = "NSR"
        elif nsr_test and (not time_diff_hrs or time_diff_hrs <= 0):
            corridor = "NSR"

    if gemini_rec and gemini_rec.get("confidence") == "low" and corridor not in ("NSR", "CAPE"):
        return None

    raw_wps = (gemini_rec or {}).get("waypoints") or []
    valid_wps = []
    for wp in raw_wps:
        pt = [wp["lat"], wp["lng"]]
        if corridor == "NSR" and pt[0] < 45.0:
            continue
        approach = port_approach_fn(pt) or pt
        if haversine_nm(p1, approach) > 18.0 and haversine_nm(approach, p2) > 18.0:
            if not valid_wps or haversine_nm(valid_wps[-1], approach) > 18.0:
                valid_wps.append(approach)
    candidate = None
    if corridor == "NSR":
        candidate = nsr_reroute_fn(p1, p2, extra_waypoints=valid_wps)
    elif corridor == "CAPE" and not valid_wps:
        candidate = cape_reroute_fn(p1, p2)
    elif valid_wps:
        if corridor == "CAPE" and not any(w[0] < -25.0 and 10.0 <= w[1] <= 35.0 for w in valid_wps):
            d_p1_cape = haversine_nm(p1, CAPE_GOOD_HOPE)
            temp_wps, inserted = [], False
            for w in valid_wps:
                if not inserted and haversine_nm(p1, w) > d_p1_cape:
                    temp_wps.append(list(CAPE_GOOD_HOPE))
                    inserted = True
                temp_wps.append(w)
            if not inserted:
                temp_wps.append(list(CAPE_GOOD_HOPE))
            valid_wps = temp_wps
        chain = [list(p1)] + valid_wps + [list(p2)]
        built = [list(p1)]
        ok = True
        for idx in range(len(chain) - 1):
            a_pt, b_pt = chain[idx], chain[idx + 1]
            if a_pt[0] >= 65.0 or b_pt[0] >= 65.0:
                leg = nsr_reroute_fn(a_pt, b_pt)
            else:
                leg = interpolate_leg_fn(a_pt, b_pt)
            if not leg or len(leg) < 2:
                ok = False
                break
            built.extend(leg[1:])
        if ok and len(built) >= 2:
            candidate = built
    if candidate and len(candidate) >= 2:
        if time_diff_hrs and time_diff_hrs >= 1.0:
            total_nm = route_length_nm(candidate)
            req_spd = total_nm / time_diff_hrs
            limit_spd = _max_plausible_long_haul_speed(ship_info, max_speed_knots) if total_nm > 3000.0 else max_speed_knots
            if req_spd > limit_spd:
                print(f"[WARN][GEMINI_AIS] 速度超過のため検索ルート棄却 MMSI={mmsi}: {req_spd:.1f}kt (上限{limit_spd:.1f}kt)", flush=True)
                return None
        return candidate
    return None


# ==============================================================================
# ② 運河・狭水路ショートカット（E_SPEED_EXCEEDED 誤判定対策）
# ==============================================================================
KNOWN_CANALS = [
    {
        "name": "KIEL_CANAL",
        "west": [53.8880, 9.1360],   # Brunsbuettel (Elbe)
        "east": [54.3660, 10.1450],  # Kiel-Holtenau (Baltic)
        "waypoints": [
            [53.8880, 9.1360],
            [54.0200, 9.3100],
            [54.1850, 9.5400],
            [54.3100, 9.6900],
            [54.3660, 10.1450],
        ],
        "radius_nm": 45.0,
    },
    {
        "name": "CD_CANAL",
        "west": [39.5050, -75.9200], # Chesapeake Bay side
        "east": [39.5500, -75.5450], # Delaware River side
        "waypoints": [
            [39.5050, -75.9200],
            [39.5280, -75.8150],
            [39.5480, -75.6700],
            [39.5500, -75.5450],
        ],
        "radius_nm": 35.0,
    },
]

def try_known_canal_shortcut(p1, p2, subdivide_fn=None):
    """
    キール運河・C&D運河など searoute が大回りしてしまう既知運河の通過経路を生成する。
    該当しない場合は None を返す。
    """
    for canal in KNOWN_CANALS:
        r = canal["radius_nm"]
        w_pt = canal["west"]
        e_pt = canal["east"]
        wps = canal["waypoints"]
        d1_w = haversine_nm(p1, w_pt)
        d2_e = haversine_nm(p2, e_pt)
        d1_e = haversine_nm(p1, e_pt)
        d2_w = haversine_nm(p2, w_pt)
        # 始点と終点が運河の反対側にある場合のみ発動（同じ湾内・河川内での誤発火を防止）
        we_ok = (d1_w <= r and d2_e <= r and d1_w < d1_e and d2_e < d2_w)
        ew_ok = (d1_e <= r and d2_w <= r and d1_e < d1_w and d2_w < d2_e)
        if not (we_ok or ew_ok):
            continue
        # 両方向が半径内の場合は進行方向（距離合計が短い側）を選択し、逆走ジグザグを防止
        if we_ok and (not ew_ok or (d1_w + d2_e) <= (d1_e + d2_w)):
            ordered = [list(pt) for pt in wps]
        else:
            ordered = [list(pt) for pt in reversed(wps)]
        # 始点・終点に近すぎる中継点を間引いて折り返しを防止
        mid = [pt for pt in ordered if haversine_nm(p1, pt) > 1.5 and haversine_nm(pt, p2) > 1.5]
        path = [list(p1)] + mid + [list(p2)]
        return subdivide_fn(path, 0.25) if subdivide_fn else path
    return None

# ==============================================================================
# ① 長距離ルートエラー（E_LAND_CROSS / E_NO_VALID_ROUTE）時の Gemini フォールバック
# ==============================================================================
def query_gemini_route_error_fallback(
    mmsi, ship_info, t1, p1, t2, p2, error_code,
    prev_dest="", curr_dest="", min_distance_nm=500.0
):
    """
    通常ルート計算が E_LAND_CROSS / E_NO_VALID_ROUTE で失敗した長距離区間に対し、
    Gemini Search Grounding で中継港・通過海峡を取得して補完する。
    """
    if error_code not in ("E_LAND_CROSS", "E_NO_VALID_ROUTE"):
        return None
    if haversine_nm(p1, p2) < min_distance_nm:
        return None
    zones = [f"ERR_{error_code}"]
    return query_gemini_sparse_waypoints(
        mmsi=mmsi,
        ship_info=ship_info,
        t1=t1,
        p1=p1,
        t2=t2,
        p2=p2,
        prev_dest=prev_dest,
        curr_dest=curr_dest,
        sparse_zones=zones,
    )


# ==============================================================================
# ③ スエズ運河通過ルート案の個別検証（Gemini Web/AIS 補完）
# ==============================================================================
def query_gemini_suez_verification(
    mmsi, ship_info, t1, p1, t2, p2, prev_dest="", curr_dest=""
):
    """
    通常ルート計算でスエズ運河・紅海通過案となった区間に対し、
    その船舶の実際の公開AIS・寄港履歴を Gemini Search Grounding で個別照会する。
    """
    return query_gemini_sparse_waypoints(
        mmsi=mmsi,
        ship_info=ship_info,
        t1=t1,
        p1=p1,
        t2=t2,
        p2=p2,
        prev_dest=prev_dest,
        curr_dest=curr_dest,
        sparse_zones=["SUEZ_TRANSIT_VERIFY"],
    )
