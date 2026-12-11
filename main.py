"""
route_tracker.py
船舶軌跡計算・エラーコード出力・Webアプリ（GAS）連携用モジュール

ログで確認された状況（例：対象 1,819 隻中 1,581 隻完了、所要時間 4,298.6 秒）を踏まえ、
1. 1隻ごとの失敗理由をエラーコード（E_INPUT_*, E_LAND_*, E_TIME_*, E_OUT_*）付きで記録・出力
2. 例外が起きてもループ全体が途中で止まらず残りの船舶も処理
3. 完了隻数と対象隻数の不一致や、ルート描画不可の理由をログ・JSON・CSVへ出力
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
import math
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


# =====================================================================
# エラーコード定義
# =====================================================================
class ErrorCodes:
    # 入力データ不備
    E_INPUT_NO_POINTS = "E_INPUT_NO_POINTS"           # 座標点が0または1点のみ
    E_INPUT_INVALID_COORD = "E_INPUT_INVALID_COORD"   # 緯度・経度が不正、NaN、範囲外
    E_INPUT_BAD_TIME = "E_INPUT_BAD_TIME"             # タイムスタンプの形式不正・順序逆転

    # 陸地・障害物・経路探索失敗
    E_LAND_START_ON_LAND = "E_LAND_START_ON_LAND"     # 出発点が陸地（land mask）上
    E_LAND_END_ON_LAND = "E_LAND_END_ON_LAND"         # 到着点・経由点が陸地（land mask）上
    E_LAND_NO_PATH = "E_LAND_NO_PATH"                 # 探索上限到達・海路ルート未発見

    # タイムアウト・処理中断
    E_TIME_STEP_TIMEOUT = "E_TIME_STEP_TIMEOUT"       # 1隻あたりの経路計算時間超過
    E_TIME_JOB_LIMIT = "E_TIME_JOB_LIMIT"             # 全体実行時間の上限到達による中断

    # 出力・描画データ生成失敗
    E_OUT_EMPTY_GEOM = "E_OUT_EMPTY_GEOM"             # 軌跡座標配列が空・描画不能
    E_OUT_WRITE_FAIL = "E_OUT_WRITE_FAIL"             # 出力データ保存失敗

    # 想定外例外
    E_UNEXPECTED = "E_UNEXPECTED"                     # 未分類の例外


class RouteCalculationError(Exception):
    """ルート計算失敗時にエラーコードを保持する例外"""

    def __init__(self, code: str, message: str, detail: Optional[Dict[str, Any]] = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclass
class RouteResult:
    vessel_id: str
    ok: bool
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    coords: List[Tuple[float, float]] = field(default_factory=list)
    elapsed_sec: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "vessel_id": self.vessel_id,
            "ok": self.ok,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "point_count": len(self.coords),
            "coords": [[round(lat, 6), round(lon, 6)] for lat, lon in self.coords],
            "elapsed_sec": round(self.elapsed_sec, 3),
        }


# =====================================================================
# バリデーション・陸地判定・経路探索
# =====================================================================
def is_valid_lat_lon(lat: Any, lon: Any) -> bool:
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return False
    if math.isnan(lat_f) or math.isnan(lon_f) or math.isinf(lat_f) or math.isinf(lon_f):
        return False
    return -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0


def default_is_on_land(lat: float, lon: float) -> bool:
    """
    陸地判定フックのデフォルト実装。
    global-land-mask がある場合はそちらを利用するよう差し替えてください。
    例:
        from global_land_mask import globe
        return bool(globe.is_land(lat, lon))
    """
    return False


def normalize_points(raw_points: Iterable[Any], vessel_id: str) -> List[Tuple[float, float, Optional[float]]]:
    """
    入力ポイントを (lat, lon, timestamp_epoch_or_None) に正規化し、
    入力不備があれば適切なエラーコードを投げる。
    """
    if raw_points is None:
        raise RouteCalculationError(ErrorCodes.E_INPUT_NO_POINTS, f"{vessel_id}: points が None")

    pts_list = list(raw_points)
    if len(pts_list) < 2:
        raise RouteCalculationError(
            ErrorCodes.E_INPUT_NO_POINTS,
            f"{vessel_id}: 有効な軌跡ポイント数が不足（{len(pts_list)}点）",
            {"count": len(pts_list)},
        )

    normalized: List[Tuple[float, float, Optional[float]]] = []
    prev_ts: Optional[float] = None

    for idx, p in enumerate(pts_list):
        if isinstance(p, dict):
            lat = p.get("lat", p.get("latitude"))
            lon = p.get("lon", p.get("lng", p.get("longitude")))
            ts = p.get("ts", p.get("timestamp"))
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            lat, lon = p[0], p[1]
            ts = p[2] if len(p) >= 3 else None
        else:
            raise RouteCalculationError(
                ErrorCodes.E_INPUT_INVALID_COORD,
                f"{vessel_id}: index={idx} の座標形式が不正",
            )

        if not is_valid_lat_lon(lat, lon):
            raise RouteCalculationError(
                ErrorCodes.E_INPUT_INVALID_COORD,
                f"{vessel_id}: index={idx} の緯度経度が不正 (lat={lat}, lon={lon})",
            )

        lat_f = float(lat)
        lon_f = float(lon)

        ts_f: Optional[float] = None
        if ts is not None:
            try:
                ts_f = float(ts)
                if math.isnan(ts_f) or math.isinf(ts_f):
                    raise ValueError("non-finite timestamp")
            except (TypeError, ValueError):
                raise RouteCalculationError(
                    ErrorCodes.E_INPUT_BAD_TIME,
                    f"{vessel_id}: index={idx} のタイムスタンプが不正 (ts={ts})",
                )
            if prev_ts is not None and ts_f < prev_ts:
                raise RouteCalculationError(
                    ErrorCodes.E_INPUT_BAD_TIME,
                    f"{vessel_id}: index={idx} で時刻が逆転 (prev={prev_ts}, curr={ts_f})",
                )
            prev_ts = ts_f

        normalized.append((lat_f, lon_f, ts_f))

    return normalized


def segment_route_avoiding_land(
    start: Tuple[float, float],
    end: Tuple[float, float],
    is_on_land_fn: Callable[[float, float], bool],
    max_steps: int = 200,
    step_timeout_sec: float = 10.0,
) -> List[Tuple[float, float]]:
    """
    2点間の航路（簡易補間＋陸地回避ステップ）。
    実際のグリッド探索/A*等に置き換える場合も、同様のエラーコードを投げられるようにしています。
    """
    t0 = time.monotonic()
    lat1, lon1 = start
    lat2, lon2 = end

    if is_on_land_fn(lat1, lon1):
        raise RouteCalculationError(
            ErrorCodes.E_LAND_START_ON_LAND,
            f"出発点が陸地上: ({lat1:.5f}, {lon1:.5f})",
        )
    if is_on_land_fn(lat2, lon2):
        raise RouteCalculationError(
            ErrorCodes.E_LAND_END_ON_LAND,
            f"到着点が陸地上: ({lat2:.5f}, {lon2:.5f})",
        )

    dist = math.hypot(lat2 - lat1, lon2 - lon1)
    steps = max(1, min(max_steps, int(math.ceil(dist / 0.25))))
    if steps >= max_steps and dist > max_steps * 0.25:
        raise RouteCalculationError(
            ErrorCodes.E_LAND_NO_PATH,
            f"探索ステップ上限({max_steps})を超える距離/複雑さ: dist={dist:.3f}",
        )

    path: List[Tuple[float, float]] = [(lat1, lon1)]
    for s in range(1, steps + 1):
        if time.monotonic() - t0 > step_timeout_sec:
            raise RouteCalculationError(
                ErrorCodes.E_TIME_STEP_TIMEOUT,
                f"セグメント経路計算がタイムアウト ({step_timeout_sec}秒超過)",
            )
        ratio = s / steps
        cur_lat = lat1 + (lat2 - lat1) * ratio
        cur_lon = lon1 + (lon2 - lon1) * ratio

        if is_on_land_fn(cur_lat, cur_lon):
            # 緯度・経度方向に簡易回避を試行
            candidates = [
                (cur_lat + 0.25, cur_lon),
                (cur_lat - 0.25, cur_lon),
                (cur_lat, cur_lon + 0.25),
                (cur_lat, cur_lon - 0.25),
            ]
            found = False
            for c_lat, c_lon in candidates:
                if is_valid_lat_lon(c_lat, c_lon) and not is_on_land_fn(c_lat, c_lon):
                    cur_lat, cur_lon = c_lat, c_lon
                    found = True
                    break
            if not found:
                raise RouteCalculationError(
                    ErrorCodes.E_LAND_NO_PATH,
                    f"陸地回避ルートが見つからず: ({cur_lat:.5f}, {cur_lon:.5f})",
                )

        path.append((cur_lat, cur_lon))

    return path


def compute_single_vessel_route(
    vessel: Dict[str, Any],
    is_on_land_fn: Callable[[float, float], bool] = default_is_on_land,
    step_timeout_sec: float = 10.0,
) -> RouteResult:
    """1隻分の軌跡を計算し、RouteResult を返す"""
    start_time = time.monotonic()
    vessel_id = str(
        vessel.get("id")
        or vessel.get("mmsi")
        or vessel.get("imo")
        or vessel.get("name")
        or "UNKNOWN"
    )

    try:
        norm_pts = normalize_points(vessel.get("points"), vessel_id)
        merged_coords: List[Tuple[float, float]] = [(norm_pts[0][0], norm_pts[0][1])]

        for i in range(len(norm_pts) - 1):
            if time.monotonic() - start_time > step_timeout_sec:
                raise RouteCalculationError(
                    ErrorCodes.E_TIME_STEP_TIMEOUT,
                    f"{vessel_id}: 1隻あたりの計算制限時間({step_timeout_sec}秒)を超過",
                )
            p_start = (norm_pts[i][0], norm_pts[i][1])
            p_end = (norm_pts[i + 1][0], norm_pts[i + 1][1])
            seg = segment_route_avoiding_land(
                p_start,
                p_end,
                is_on_land_fn=is_on_land_fn,
                step_timeout_sec=step_timeout_sec,
            )
            merged_coords.extend(seg[1:])

        # 重複連続座標を除去
        deduped: List[Tuple[float, float]] = []
        for lat, lon in merged_coords:
            if not deduped or (deduped[-1][0] != lat or deduped[-1][1] != lon):
                deduped.append((lat, lon))

        if len(deduped) < 2:
            raise RouteCalculationError(
                ErrorCodes.E_OUT_EMPTY_GEOM,
                f"{vessel_id}: 描画可能な軌跡座標が2点未満（{len(deduped)}点）",
            )

        return RouteResult(
            vessel_id=vessel_id,
            ok=True,
            coords=deduped,
            elapsed_sec=time.monotonic() - start_time,
        )

    except RouteCalculationError as e:
        return RouteResult(
            vessel_id=vessel_id,
            ok=False,
            error_code=e.code,
            error_message=e.message,
            coords=[],
            elapsed_sec=time.monotonic() - start_time,
        )
    except Exception as e:
        return RouteResult(
            vessel_id=vessel_id,
            ok=False,
            error_code=ErrorCodes.E_UNEXPECTED,
            error_message=f"{type(e).__name__}: {e}",
            coords=[],
            elapsed_sec=time.monotonic() - start_time,
        )


# =====================================================================
# 全船舶バッチ実行・ログ出力・ファイル保存
# =====================================================================
def run_route_batch(
    vessels: List[Dict[str, Any]],
    is_on_land_fn: Callable[[float, float], bool] = default_is_on_land,
    max_job_seconds: Optional[float] = None,
    step_timeout_sec: float = 10.0,
    output_json_path: Optional[str] = "routes_output.json",
    fail_on_incomplete: bool = False,
) -> Dict[str, Any]:
    """
    全船舶の軌跡計算を実行する。
    途中で止まった場合もエラーコードを出力し、件数不一致を検知する。
    """
    job_start = time.monotonic()
    total = len(vessels)
    results: List[RouteResult] = []
    error_counts: Counter = Counter()
    processed_count = 0
    aborted_by_limit = False

    print(f"[INFO] 軌跡計算開始: 対象 {total} 隻...")

    for idx, vessel in enumerate(vessels):
        if max_job_seconds is not None and (time.monotonic() - job_start) >= max_job_seconds:
            aborted_by_limit = True
            remaining = total - idx
            print(
                f"[WARN][{ErrorCodes.E_TIME_JOB_LIMIT}] "
                f"全体制限時間({max_job_seconds}秒)に到達したため残 {remaining} 隻を中断"
            )
            for rem_v in vessels[idx:]:
                rem_id = str(rem_v.get("id") or rem_v.get("mmsi") or rem_v.get("imo") or "UNKNOWN")
                error_counts[ErrorCodes.E_TIME_JOB_LIMIT] += 1
                results.append(
                    RouteResult(
                        vessel_id=rem_id,
                        ok=False,
                        error_code=ErrorCodes.E_TIME_JOB_LIMIT,
                        error_message="全体制限時間到達のため未計算",
                    )
                )
            break

        res = compute_single_vessel_route(
            vessel,
            is_on_land_fn=is_on_land_fn,
            step_timeout_sec=step_timeout_sec,
        )
        results.append(res)
        processed_count += 1

        if not res.ok:
            error_counts[res.error_code or ErrorCodes.E_UNEXPECTED] += 1
            print(f"[ERROR][{res.error_code}] vessel={res.vessel_id} - {res.error_message}")

    total_elapsed = time.monotonic() - job_start
    success_count = sum(1 for r in results if r.ok)
    fail_count = total - success_count

    print(f"[INFO] 軌跡計算完了: 成功 {success_count} / 対象 {total} 隻 (所要時間: {total_elapsed:.1f}秒)")
    if processed_count < total:
        print(f"[WARN] ループ処理隻数({processed_count})が対象隻数({total})に達していません（未処理: {total - processed_count} 隻）")

    if error_counts:
        print("[WARN] エラーコード別集計:", dict(error_counts))

    summary = {
        "total_vessels": total,
        "processed_vessels": processed_count,
        "success_vessels": success_count,
        "failed_vessels": fail_count,
        "aborted_by_time_limit": aborted_by_limit,
        "elapsed_sec": round(total_elapsed, 2),
        "error_counts": dict(error_counts),
        "routes": [r.to_dict() for r in results if r.ok],
        "errors": [
            {
                "vessel_id": r.vessel_id,
                "error_code": r.error_code,
                "error_message": r.error_message,
            }
            for r in results
            if not r.ok
        ],
    }

    if output_json_path:
        try:
            with open(output_json_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=2)
            print(f"[INFO] 軌跡データを保存しました: {output_json_path}")
        except Exception as e:
            print(f"[ERROR][{ErrorCodes.E_OUT_WRITE_FAIL}] JSON保存失敗: {e}")

    if fail_on_incomplete and (success_count < total or aborted_by_limit):
        raise RouteCalculationError(
            ErrorCodes.E_OUT_EMPTY_GEOM,
            f"全隻数の軌跡生成が完了しませんでした（成功 {success_count}/{total} 隻、エラー内訳: {dict(error_counts)}）",
        )

    return summary


# =====================================================================
# Google Apps Script (webapp.gs / index.html) 向け描画ヘルパー（参考）
# =====================================================================
GAS_WEBAPP_SNIPPET = r"""
/**
 * GAS Webアプリ側で軌跡配列を検証し、描画不可時にエラーコードを返す関数
 * @param {Array} routeCoords - [[lat, lng], ...]
 * @param {string} vesselId
 * @return {{ok: boolean, code: ?string, coords: Array}}
 */
function SN_validateRouteForMap(routeCoords, vesselId) {
  if (!Array.isArray(routeCoords) || routeCoords.length < 2) {
    console.warn('[E_OUT_EMPTY_GEOM] 軌跡座標不足: vessel=' + vesselId);
    return { ok: false, code: 'E_OUT_EMPTY_GEOM', coords: [] };
  }
  const valid = [];
  for (let i = 0; i < routeCoords.length; i++) {
    const pt = routeCoords[i];
    const lat = Array.isArray(pt) ? Number(pt[0]) : Number(pt && pt.lat);
    const lng = Array.isArray(pt) ? Number(pt[1]) : Number(pt && (pt.lng || pt.lon));
    if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
      valid.push([lat, lng]);
    }
  }
  if (valid.length < 2) {
    console.warn('[E_INPUT_INVALID_COORD] 有効座標不足: vessel=' + vesselId);
    return { ok: false, code: 'E_INPUT_INVALID_COORD', coords: [] };
  }
  return { ok: true, code: null, coords: valid };
}
"""


# =====================================================================
# 動作確認用サンプル実行
# =====================================================================
if __name__ == "__main__":
    sample_vessels = [
        {
            "id": "V001",
            "points": [
                {"lat": 1.2644, "lon": 103.8223, "ts": 1700000000},
                {"lat": 10.7626, "lon": 106.6602, "ts": 1700086400},
            ],
        },
        {
            "id": "V002_SINGLE_POINT",
            "points": [
                {"lat": 35.6528, "lon": 139.8394, "ts": 1700000000},
            ],
        },
        {
            "id": "V003_BAD_COORD",
            "points": [
                {"lat": None, "lon": 139.8, "ts": 1700000000},
                {"lat": 34.0, "lon": 135.0, "ts": 1700010000},
            ],
        },
    ]
    run_route_batch(sample_vessels, output_json_path=None)
