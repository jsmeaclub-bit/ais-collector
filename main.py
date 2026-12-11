import os
import io
import json
import time
import math
import heapq
import hashlib
import statistics
import asyncio
import subprocess
import sys
import websockets
import gzip
import csv
from collections import defaultdict
from datetime import datetime, timezone
import gspread
from google.oauth2.service_account import Credentials

try:
    import searoute as sr
    from shapely.geometry import Point, mapping
    from shapely.ops import unary_union
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "searoute", "shapely"])
    import searoute as sr
    from shapely.geometry import Point, mapping
    from shapely.ops import unary_union

try:
    from global_land_mask import globe
    import numpy as np
    HAS_LAND_MASK = True
except ImportError:
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "global-land-mask", "numpy"])
        from global_land_mask import globe
        import numpy as np
        HAS_LAND_MASK = True
    except Exception:
        HAS_LAND_MASK = False

try:
    import requests
    from PIL import Image
    HAS_TILE_VISION = True
except ImportError:
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "requests", "Pillow"])
        import requests
        from PIL import Image
        HAS_TILE_VISION = True
    except Exception:
        HAS_TILE_VISION = False

AISSTREAM_API_KEY = os.environ.get("AISSTREAM_API_KEY")
GCP_SA_KEY = os.environ.get("GCP_SA_KEY")
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID")

DATA_DIR = "data"
os.makedirs(DATA_DIR, exist_ok=True)

CURRENT_YEAR = datetime.now(timezone.utc).year
LATEST_FILE = os.path.join(DATA_DIR, f"latest_{CURRENT_YEAR}.json")
ROUTES_FILE = os.path.join(DATA_DIR, f"routes_{CURRENT_YEAR}.json")
ROUTE_CACHE_FILE = os.path.join(DATA_DIR, "route_cache.json.gz")
COVERAGE_POINTS_FILE = os.path.join(DATA_DIR, "coverage_points.json")
COVERAGE_FILE = os.path.join(DATA_DIR, "coverage.json")
EXPIRATION_SECONDS = 180 * 24 * 3600

MAX_GENERAL_SPEED_KNOTS = 26.0
MIN_TIME_HRS_FOR_SPEED  = 1.0
SPIKE_COS_THETA         = -0.25
SPIKE_LEG_MIN_DEG       = 0.15

TSUGARU_STRAIT     = [41.45, 140.55]
SOYA_STRAIT        = [45.65, 141.95]
SOYA_MAIN_GATE     = [45.72, 142.05]
ANIWA_BAY_GATE     = [46.15, 142.75]
OSUMI_STRAIT       = [30.90, 130.90]
BOSO_OFFSHORE      = [34.50, 140.50]
JOHORE_EAST_GATE_N = [1.36, 104.10]  # チャンギ・テコン島北東の海上ゲート
JOHORE_EAST_GATE_S = [1.28, 104.08]  # チャンギ南東のシンガポール海峡ゲート

OFFSHORE_BUFFER_DEG  = 0.12  # 約13kmの離岸バリア（実測・直線補完側のガードレール）
PORT_AREA_RADIUS_DEG = 0.45  # 仕向地エリア半径（デフォルト約50km）

# 北方四島周辺の精密回避エリア（道東沖の北緯42°台公海は開放）
NORTHERN_TERRITORIES_BOUNDS = (43.2, 45.6, 144.9, 149.0)

GLOBAL_SAFE_GRIDS = set()
GLOBAL_FINE_REAL_GRIDS = set()  # 画像認識A*用の高解像度実測グリッド（約1km単位）
JOHORE_REAL_POINTS = []
GLOBAL_MANUAL_ALGO_MAP = {}
GLOBAL_AUTO_ALGO_MAP = {}
GLOBAL_AVOID_NORTHERN = set()
MACRO_RESOLUTION = 2.0

# ルートエラー集計・詳細ログ用
ROUTE_ERROR_COUNTS = defaultdict(int)
ROUTE_ERROR_DETAILS = []
MAX_ERROR_LOG_DETAILS = 50

# 高速化用メモリキャッシュ
_LAND_CACHE = {}
_BUFFER_CACHE = {}
_DEEP_INLAND_CACHE = {}
_TILE_CACHE = {}
_PERSISTENT_ROUTE_CACHE = {}
_ROUTE_CACHE_DIRTY = False


def record_route_error(code, mmsi, p1, p2, detail=""):
    """ルート計算失敗の原因を集計し、先頭50件まで詳細をログ出力する"""
    ROUTE_ERROR_COUNTS[code] += 1
    if len(ROUTE_ERROR_DETAILS) < MAX_ERROR_LOG_DETAILS:
        msg = (
            f"[ROUTE_ERR][{code}] MMSI={mmsi} | "
            f"({p1[0]:.4f},{p1[1]:.4f})->({p2[0]:.4f},{p2[1]:.4f})"
            + (f" | {detail}" if detail else "")
        )
        ROUTE_ERROR_DETAILS.append(msg)
        print(msg, flush=True)


def wrap_lng(lng):
    """経度を [-180, 180] に正規化する"""
    if lng > 180.0 or lng < -180.0:
        lng = ((lng + 180.0) % 360.0) - 180.0
    return lng


def wrapped_lng_diff(lng1, lng2):
    """日付変更線（±180度）を考慮した最短経度差（[-180, 180)）"""
    return ((lng2 - lng1 + 180.0) % 360.0) - 180.0


def geo_dist_deg(p1, p2):
    """日付変更線を考慮した2点間の角度距離"""
    return math.hypot(p2[0] - p1[0], wrapped_lng_diff(p1[1], p2[1]))


def route_length_deg(coords):
    """日付変更線を考慮したルート全長"""
    if not coords or len(coords) < 2:
        return 0.0
    return sum(geo_dist_deg(coords[i], coords[i + 1]) for i in range(len(coords) - 1))


def unwrap_coords(coords):
    """日付変更線をまたぐ座標列を連続した経度値へ展開する（平滑化・細分化用）"""
    if not coords:
        return []
    unwrapped = [[coords[0][0], coords[0][1]]]
    for i in range(1, len(coords)):
        prev_lng = unwrapped[-1][1]
        dlng = wrapped_lng_diff(wrap_lng(prev_lng), wrap_lng(coords[i][1]))
        unwrapped.append([coords[i][0], prev_lng + dlng])
    return unwrapped


def split_coords_at_dateline(coords):
    """
    連続展開された（または±180度をまたぐ）座標列を、
    経度±180度の境界で正確に分割し、[-180, 180]に収まる複数セグメントのリストを返す。
    """
    if not coords or len(coords) < 2:
        return []

    unwrapped = unwrap_coords(coords)
    parts = []
    curr = [[round(unwrapped[0][0], 5), round(wrap_lng(unwrapped[0][1]), 5)]]

    for i in range(1, len(unwrapped)):
        a_lat, a_lng = unwrapped[i - 1]
        b_lat, b_lng = unwrapped[i]

        k_a = math.floor((a_lng + 180.0) / 360.0)
        k_b = math.floor((b_lng + 180.0) / 360.0)

        if k_a == k_b:
            curr.append([round(b_lat, 5), round(wrap_lng(b_lng), 5)])
        else:
            step = 1 if k_b > k_a else -1
            curr_k = k_a
            while curr_k != k_b:
                boundary_lng = (curr_k + 1) * 360.0 - 180.0 if step > 0 else curr_k * 360.0 - 180.0
                if abs(b_lng - a_lng) > 1e-9:
                    t = (boundary_lng - a_lng) / (b_lng - a_lng)
                    cross_lat = a_lat + (b_lat - a_lat) * t
                else:
                    cross_lat = (a_lat + b_lat) * 0.5

                exit_lng = 180.0 if step > 0 else -180.0
                enter_lng = -180.0 if step > 0 else 180.0

                curr.append([round(cross_lat, 5), exit_lng])
                if len(curr) >= 2:
                    parts.append(curr)
                curr = [[round(cross_lat, 5), enter_lng]]
                curr_k += step

            curr.append([round(b_lat, 5), round(wrap_lng(b_lng), 5)])

    if len(curr) >= 2:
        parts.append(curr)

    return parts


def latlng_to_pixel(lat, lng, zoom):
    """緯度経度をWebメルカトルのピクセル座標(x, y)に変換"""
    lat = max(-85.0511, min(85.0511, lat))
    sin_lat = math.sin(math.radians(lat))
    scale = 256 * (2 ** zoom)
    x = ((lng + 180.0) / 360.0) * scale
    y = (0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)) * scale
    return x, y


def pixel_to_latlng(px, py, zoom):
    """Webメルカトルのピクセル座標(x, y)を緯度経度に変換"""
    scale = 256 * (2 ** zoom)
    lng = (px / scale) * 360.0 - 180.0
    n = math.pi - 2.0 * math.pi * (py / scale)
    lat = math.degrees(math.atan(0.5 * (math.exp(n) - math.exp(-n))))
    return round(lat, 5), round(wrap_lng(lng), 5)


def fetch_esri_tile(z, tx, ty):
    """Esri World_Light_Gray_Base タイルを取得（メモリキャッシュ付き）"""
    if not HAS_TILE_VISION:
        return None
    key = (z, tx, ty)
    if key in _TILE_CACHE:
        return _TILE_CACHE[key]
    url = f"https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{ty}/{tx}"
    try:
        resp = requests.get(url, timeout=4.0, headers={"User-Agent": "AIS-Monitor/1.0"})
        if resp.status_code == 200:
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            _TILE_CACHE[key] = img
            time.sleep(0.03)
            return img
    except Exception:
        pass
    _TILE_CACHE[key] = None
    return None


def get_tile_water_path(p1, p2):
    """
    Esri地図タイルの画像認識（水域抽出）とAIS実測値を組み合わせたA*探索。
    ヨーロッパ内陸の河川、米国東海岸の湾奥・河口港、ボルネオなどの小島・湾内エリアで、
    1kmメッシュの陸地判定では描けない水路沿いの正確な軌跡を自動生成する。
    """
    if not HAS_TILE_VISION:
        return None
    straight_dist = geo_dist_deg(p1, p2)
    if straight_dist > 1.2 or abs(p2[1] - p1[1]) > 10.0:
        return None

    zoom = 12 if straight_dist <= 0.35 else 11
    x1, y1 = latlng_to_pixel(p1[0], p1[1], zoom)
    x2, y2 = latlng_to_pixel(p2[0], p2[1], zoom)

    min_tx = int(min(x1, x2) // 256)
    max_tx = int(max(x1, x2) // 256)
    min_ty = int(min(y1, y2) // 256)
    max_ty = int(max(y1, y2) // 256)

    if (max_tx - min_tx + 1) * (max_ty - min_ty + 1) > 25:
        zoom = 10
        x1, y1 = latlng_to_pixel(p1[0], p1[1], zoom)
        x2, y2 = latlng_to_pixel(p2[0], p2[1], zoom)
        min_tx = int(min(x1, x2) // 256)
        max_tx = int(max(x1, x2) // 256)
        min_ty = int(min(y1, y2) // 256)
        max_ty = int(max(y1, y2) // 256)
        if (max_tx - min_tx + 1) * (max_ty - min_ty + 1) > 25:
            return None

    w_tiles = max_tx - min_tx + 1
    h_tiles = max_ty - min_ty + 1
    canvas = Image.new("RGB", (w_tiles * 256, h_tiles * 256), (242, 242, 242))

    loaded_any = False
    for tx in range(min_tx, max_tx + 1):
        for ty in range(min_ty, max_ty + 1):
            tile_img = fetch_esri_tile(zoom, tx, ty)
            if tile_img is not None:
                canvas.paste(tile_img, ((tx - min_tx) * 256, (ty - min_ty) * 256))
                loaded_any = True

    if not loaded_any:
        return None

    cell_px = 4
    gw = canvas.width // cell_px
    gh = canvas.height // cell_px
    small = canvas.resize((gw, gh), Image.BILINEAR)
    px_data = small.load()

    origin_px = min_tx * 256
    origin_py = min_ty * 256

    sx = max(0, min(gw - 1, int((x1 - origin_px) // cell_px)))
    sy = max(0, min(gh - 1, int((y1 - origin_py) // cell_px)))
    ex = max(0, min(gw - 1, int((x2 - origin_px) // cell_px)))
    ey = max(0, min(gh - 1, int((y2 - origin_py) // cell_px)))

    if math.hypot(sx - ex, sy - ey) <= 1.5:
        return [list(p1), list(p2)]

    water_grid = [[False] * gw for _ in range(gh)]
    label_grid = [[False] * gw for _ in range(gh)]
    for gy in range(gh):
        for gx in range(gw):
            r, g, b = px_data[gx, gy]
            if 145 <= r <= 226 and 145 <= g <= 228 and 145 <= b <= 232 and (b - r) >= -3:
                water_grid[gy][gx] = True
            elif r < 145:
                label_grid[gy][gx] = True

    passable_bridge = [[False] * gw for _ in range(gh)]
    for gy in range(1, gh - 1):
        for gx in range(1, gw - 1):
            if label_grid[gy][gx]:
                if water_grid[gy-1][gx] or water_grid[gy+1][gx] or water_grid[gy][gx-1] or water_grid[gy][gx+1]:
                    passable_bridge[gy][gx] = True

    def heuristic(node):
        return math.hypot(node[0] - ex, node[1] - ey) * 0.9

    start_node = (sx, sy)
    end_node = (ex, ey)
    open_heap = [(heuristic(start_node), 0.0, start_node)]
    came_from = {}
    g_score = {start_node: 0.0}
    closed_set = set()

    iterations = 0
    max_iter = 30000
    while open_heap and iterations < max_iter:
        iterations += 1
        _, curr_g, current = heapq.heappop(open_heap)
        if current in closed_set:
            continue
        closed_set.add(current)

        if current == end_node:
            path = [list(p2)]
            curr_n = current
            while curr_n in came_from:
                curr_n = came_from[curr_n]
                if curr_n != start_node:
                    lat_v, lng_v = pixel_to_latlng(
                        origin_px + (curr_n[0] + 0.5) * cell_px,
                        origin_py + (curr_n[1] + 0.5) * cell_px,
                        zoom
                    )
                    path.append([lat_v, lng_v])
            path.append(list(p1))
            path.reverse()

            if curr_g > math.hypot(sx - ex, sy - ey) * 35.0:
                return None

            smoothed = moving_average_smooth(path, window_size=5)
            if len(smoothed) > 40:
                step = max(1, len(smoothed) // 35)
                reduced = [smoothed[0]] + smoothed[step:-1:step] + [smoothed[-1]]
                return reduced
            return smoothed

        cx, cy = current
        for dx, dy in ((0,1),(1,0),(0,-1),(-1,0),(1,1),(1,-1),(-1,1),(-1,-1)):
            nx, ny = cx + dx, cy + dy
            if not (0 <= nx < gw and 0 <= ny < gh):
                continue
            neighbor = (nx, ny)
            if neighbor in closed_set:
                continue

            step_dist = 1.4142 if (dx != 0 and dy != 0) else 1.0

            if water_grid[ny][nx]:
                lat_n, lng_n = pixel_to_latlng(origin_px + (nx + 0.5) * cell_px, origin_py + (ny + 0.5) * cell_px, zoom)
                fgk = (int(round(lat_n * 100)), int(round(lng_n * 100)))
                cost = 0.7 if fgk in GLOBAL_FINE_REAL_GRIDS else 1.0
            elif passable_bridge[ny][nx]:
                cost = 2.5
            elif math.hypot(nx - sx, ny - sy) <= 3 or math.hypot(nx - ex, ny - ey) <= 3:
                cost = 5.0
            else:
                cost = 120.0

            tentative_g = curr_g + step_dist * cost
            if tentative_g < g_score.get(neighbor, float('inf')):
                came_from[neighbor] = current
                g_score[neighbor] = tentative_g
                heapq.heappush(open_heap, (tentative_g + heuristic(neighbor), tentative_g, neighbor))

    return None


def get_spreadsheet_client():
    if not GCP_SA_KEY:
        return None
    sa_info = json.loads(GCP_SA_KEY)
    scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
    return gspread.authorize(Credentials.from_service_account_info(sa_info, scopes=scopes))


def get_config_signature():
    """
    手動設定やロジックバージョンが変更された場合にキャッシュを自動更新するための署名ハッシュ
    """
    sig_obj = {
        "v": 18,
        "manual": sorted(GLOBAL_MANUAL_ALGO_MAP.items()),
        "avoid": sorted(list(GLOBAL_AVOID_NORTHERN)),
        "buffer": OFFSHORE_BUFFER_DEG
    }
    raw = json.dumps(sig_obj, sort_keys=True)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def load_persistent_route_cache():
    global _PERSISTENT_ROUTE_CACHE
    _PERSISTENT_ROUTE_CACHE.clear()
    if not os.path.exists(ROUTE_CACHE_FILE):
        return
    try:
        with gzip.open(ROUTE_CACHE_FILE, "rt", encoding="utf-8") as f:
            payload = json.load(f)
            if payload.get("sig") == get_config_signature():
                _PERSISTENT_ROUTE_CACHE = payload.get("routes", {})
                print(f"[INFO] ルートキャッシュを読み込みました: {len(_PERSISTENT_ROUTE_CACHE)} 件", flush=True)
            else:
                print("[INFO] ルール更新を検知したため、ルートキャッシュをリフレッシュします。", flush=True)
    except Exception:
        _PERSISTENT_ROUTE_CACHE = {}


def save_persistent_route_cache():
    global _ROUTE_CACHE_DIRTY
    if not _ROUTE_CACHE_DIRTY:
        return
    try:
        if len(_PERSISTENT_ROUTE_CACHE) > 50000:
            keys_to_keep = list(_PERSISTENT_ROUTE_CACHE.keys())[-50000:]
            trimmed = {k: _PERSISTENT_ROUTE_CACHE[k] for k in keys_to_keep}
        else:
            trimmed = _PERSISTENT_ROUTE_CACHE

        payload = {
            "sig": get_config_signature(),
            "routes": trimmed
        }
        with gzip.open(ROUTE_CACHE_FILE, "wt", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        _ROUTE_CACHE_DIRTY = False
    except Exception:
        pass


def sync_and_load_algorithm_map(client, active_points=None):
    global GLOBAL_MANUAL_ALGO_MAP, GLOBAL_AUTO_ALGO_MAP, GLOBAL_AVOID_NORTHERN
    GLOBAL_MANUAL_ALGO_MAP.clear()
    GLOBAL_AUTO_ALGO_MAP.clear()
    GLOBAL_AVOID_NORTHERN.clear()
    
    if not client or not SPREADSHEET_ID:
        return
        
    try:
        wb = client.open_by_key(SPREADSHEET_ID)
        try:
            ws_algo = wb.worksheet("Algorithm_Map")
        except Exception:
            ws_algo = wb.add_worksheet("Algorithm_Map", 5000, 10)
            
        existing_data = ws_algo.get_all_records()
        
        if active_points:
            mesh_counts = defaultdict(int)
            for (lat, lng) in active_points:
                lat_b = math.floor(lat / MACRO_RESOLUTION) * MACRO_RESOLUTION
                lng_b = math.floor(lng / MACRO_RESOLUTION) * MACRO_RESOLUTION
                mesh_counts[(lat_b, lng_b)] += 1
                
            override_algo_dict = {}
            override_avoid_dict = {}
            remarks_dict = {}
            
            for row in existing_data:
                try:
                    k = (float(row.get("Lat_Block", 0)), float(row.get("Lng_Block", 0)))
                    algo_val = str(row.get("Manual_Algorithm", "")).strip()
                    if not algo_val and "Manual_Override" in row:
                        algo_val = str(row.get("Manual_Override", "")).strip()
                    if algo_val:
                        override_algo_dict[k] = algo_val
                        
                    avoid_val = str(row.get("Manual_Avoid_Northern", "")).strip().upper()
                    if avoid_val in ("TRUE", "FALSE"):
                        override_avoid_dict[k] = avoid_val
                        
                    remark_val = str(row.get("備考", "")).strip()
                    if remark_val:
                        remarks_dict[k] = remark_val
                except Exception:
                    pass
                    
            ws_algo.clear()
            headers = ["Lat_Block", "Lng_Block", "Point_Count", "Auto_Algorithm", "Auto_Avoid_Northern", "Manual_Algorithm", "Manual_Avoid_Northern", "備考"]
            rows = [headers]
            
            all_blocks = set(mesh_counts.keys()).union(set(override_algo_dict.keys())).union(set(override_avoid_dict.keys())).union(set(remarks_dict.keys()))
            
            for (lat_b, lng_b) in sorted(all_blocks, key=lambda x: (x[0], x[1])):
                count = mesh_counts.get((lat_b, lng_b), 0)
                auto_algo = "測定点ベース" if count >= 3 else "主要航路ベース"
                # 2度メッシュの広域自動回避は廃止し、北方四島は精密座標(43.2~45.6N, 144.9~149.0E)で判定
                auto_avoid = "FALSE"
                
                manual_algo = override_algo_dict.get((lat_b, lng_b), "")
                manual_avoid = override_avoid_dict.get((lat_b, lng_b), "")
                remark_text = remarks_dict.get((lat_b, lng_b), "")
                
                rows.append([lat_b, lng_b, count, auto_algo, auto_avoid, manual_algo, manual_avoid, remark_text])
                
            ws_algo.append_rows(rows)
            print(f"[INFO] Algorithm_Map シートを {len(rows)-1} エリアで更新しました。", flush=True)
            records = ws_algo.get_all_records()
        else:
            records = existing_data

        for r in records:
            try:
                lat_b = float(r.get("Lat_Block", 0))
                lng_b = float(r.get("Lng_Block", 0))
                k = (lat_b, lng_b)
                
                manual_algo = str(r.get("Manual_Algorithm", "")).strip()
                if not manual_algo and "Manual_Override" in r:
                    manual_algo = str(r.get("Manual_Override", "")).strip()
                if manual_algo in ("主要航路ベース", "測定点ベース"):
                    GLOBAL_MANUAL_ALGO_MAP[k] = manual_algo
                    
                auto_algo = str(r.get("Auto_Algorithm", "")).strip()
                if auto_algo in ("主要航路ベース", "測定点ベース"):
                    GLOBAL_AUTO_ALGO_MAP[k] = auto_algo
                
                # 手動で明示指定された回避ブロックのみ尊重する
                manual_avoid = str(r.get("Manual_Avoid_Northern", "")).strip().upper()
                if manual_avoid == "TRUE":
                    GLOBAL_AVOID_NORTHERN.add(k)
            except Exception:
                pass
                
        print(f"[INFO] Algorithm_Map 読み込み完了: 手動固定 {len(GLOBAL_MANUAL_ALGO_MAP)} 件 / 自動エリア {len(GLOBAL_AUTO_ALGO_MAP)} 件 / 手動回避 {len(GLOBAL_AVOID_NORTHERN)} 件", flush=True)
    except Exception as e:
        print(f"[WARN] Algorithm_Map の処理中にエラーが発生しました: {e}", flush=True)


def is_johore_singapore_zone(p1, p2):
    in1 = (0.9 <= p1[0] <= 2.1 and 103.2 <= p1[1] <= 104.6)
    in2 = (0.9 <= p2[0] <= 2.1 and 103.2 <= p2[1] <= 104.6)
    return in1 and in2


def is_johore_strait_north(pt):
    """
