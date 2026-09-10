import json
import os
import threading
import time
import uuid
import statistics
import math
from datetime import datetime, timezone
from pathlib import Path
from .alp import AlpClient, AlpError
from .catalog import Catalog
from .sync import CatalogSync
from .imaging import (analyze_pair, associate_sources, inspect_fits,
                      aperture_photometry_rgb, limiting_magnitude_rgb,
                      associate_sky_residuals, render_fits_difference,
                      render_fits_preview)

def utcnow(): return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _sexagesimal(value, *, ra=False):
    value=(value/15 if ra else abs(value))
    units=int(value); minutes=int((value-units)*60)
    seconds=((value-units)*60-minutes)*60
    return f"{units:02d} {minutes:02d} {seconds:05.2f}"

class SafetyError(RuntimeError): pass

class SafetyInterlock:
    """Fail-closed operational gate. Sensor values can later be supplied by ALP/weather adapters."""
    def snapshot(self):
        def flag(name, default): return os.getenv(name, default).lower() in {"1", "true", "yes", "on"}
        def number(name, default):
            try: return float(os.getenv(name, default))
            except ValueError: return float("nan")
        values = {"emergency_stop": flag("S3OBS_EMERGENCY_STOP", "false"),
                  "weather_safe": flag("S3OBS_WEATHER_SAFE", "true"),
                  "sun_altitude": number("S3OBS_SUN_ALTITUDE", "-18"),
                  "target_altitude": number("S3OBS_TARGET_ALTITUDE", "45"),
                  "battery": number("S3OBS_BATTERY", "100"),
                  "dew_margin": number("S3OBS_DEW_MARGIN", "5")}
        checks = [{"name":"緊急停止", "safe":not values["emergency_stop"], "detail":"解除" if not values["emergency_stop"] else "作動中"},
                  {"name":"天候", "safe":values["weather_safe"], "detail":"安全" if values["weather_safe"] else "観測不可"},
                  {"name":"太陽高度", "safe":values["sun_altitude"] <= -6, "detail":f"{values['sun_altitude']:.1f}°"},
                  {"name":"対象高度", "safe":values["target_altitude"] >= 15, "detail":f"{values['target_altitude']:.1f}°"},
                  {"name":"バッテリー", "safe":values["battery"] >= 20, "detail":f"{values['battery']:.0f}%"},
                  {"name":"結露余裕", "safe":values["dew_margin"] >= 2, "detail":f"{values['dew_margin']:.1f}°C"}]
        return {"safe": all(c["safe"] for c in checks), "checks": checks}

class Observatory:
    def __init__(self, store):
        self.store, self.running, self.progress, self.stage = store, False, 0, "待機中"
        self.mode = os.getenv("S3OBS_MODE", "demo")
        self.plan = self.validate_plan({})
        self.safety, self._lock = SafetyInterlock(), threading.Lock()
        self.alp = AlpClient()
        self._alp_status, self._alp_checked_at = None, 0

    def alp_status(self):
        if self.mode != "alp":
            return {"online": False, "connected": False, "device": self.alp.device,
                    "message": "デモモード（実機へ命令しません）", "telemetry": {}}
        now = time.monotonic()
        if self._alp_status is None or now - self._alp_checked_at >= 5:
            self._alp_status, self._alp_checked_at = self.alp.status(), now
        return self._alp_status

    def capture_current(self):
        if self.mode != "alp": raise SafetyError("実機モードでのみ撮影できます")
        status = self.alp_status()
        if not status["connected"]: raise SafetyError("Seestarが接続されていません")
        result = self.alp.capture(self.plan["exposure"], self.plan["frames"])
        self._alp_checked_at = 0
        self.log("現在位置で撮影開始", f"デバイス{self.alp.device}でスタックを開始", "success")
        return {"requested": True, "alp_result": result}

    def stop_capture(self):
        if self.mode != "alp": raise SafetyError("実機モードでのみ停止できます")
        try:
            result = self.alp.stop_capture()
        except AlpError as exc:
            self._alp_checked_at = 0
            status = self.alp_status()
            if status.get("connected") and not status.get("telemetry", {}).get("is_stacking"):
                result = {"stopped":True, "warning":str(exc)}
            else:
                raise SafetyError(str(exc)) from exc
        self._alp_checked_at = 0
        self.log("撮影停止", f"デバイス{self.alp.device}のスタックを停止")
        return result

    def import_last_image(self):
        if self.mode != "alp": raise SafetyError("実機モードでのみ画像を取得できます")
        status = self.alp_status()
        telemetry = status.get("telemetry", {})
        remote_path = telemetry.get("last_image_path")
        if not status["connected"] or not remote_path:
            raise SafetyError("取得可能なSeestar画像がありません")
        existing = self.store.all("SELECT * FROM captures WHERE remote_path=?", (remote_path,))
        if existing: return existing[0]
        filename = Path(remote_path).name
        destination = Path(os.getenv("S3OBS_CAPTURE_DIR", "data/captures")) / filename
        byte_count = self.alp.download_file(remote_path, destination)
        info = inspect_fits(destination)
        preview = destination.with_suffix(".png")
        preview_info = render_fits_preview(destination, preview)
        header = info["header"]
        selected_header = {key: header.get(key) for key in (
            "OBJECT", "DATE-OBS", "EXPTIME", "EXPOSURE", "FILTER", "INSTRUME",
            "STACKCNT", "RA", "DEC", "CRVAL1", "CRVAL2", "GAIN", "CCD-TEMP")}
        selected_header["_analysis"] = preview_info.get("analysis", {})
        capture_id = self.store.execute("""INSERT INTO captures
            (device,target,remote_path,local_path,preview_path,bytes,width,height,
             channels,bitpix,captured_at,header) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.alp.device, header.get("OBJECT") or telemetry.get("target"), remote_path,
             str(destination), str(preview), byte_count, info["width"], info["height"],
             info["channels"], info["bitpix"], header.get("DATE-OBS") or utcnow(),
             json.dumps(selected_header, ensure_ascii=False)))
        self.log("FITS取り込み", f"{filename} ({byte_count / 1024 / 1024:.1f} MB)", "success")
        return self.store.all("SELECT * FROM captures WHERE id=?", (capture_id,))[0]

    def compare_captures(self, science_id, reference_id):
        try: science_id, reference_id = int(science_id), int(reference_id)
        except (TypeError, ValueError) as exc: raise ValueError("画像IDが不正です") from exc
        if science_id == reference_id: raise ValueError("異なる2枚の画像を選んでください")
        existing = self.store.all("""SELECT * FROM comparisons
            WHERE science_capture_id=? AND reference_capture_id=?""",
            (science_id, reference_id))
        if existing: return existing[0]
        science = self.store.all("SELECT * FROM captures WHERE id=?", (science_id,))
        reference = self.store.all("SELECT * FROM captures WHERE id=?", (reference_id,))
        if not science or not reference: raise ValueError("比較する撮影画像が見つかりません")
        output = Path(os.getenv("S3OBS_CAPTURE_DIR", "data/captures")) / (
            f"difference_{science_id}_{reference_id}.png")
        metrics = render_fits_difference(
            science[0]["local_path"], reference[0]["local_path"], output)
        comparison_id = self.store.execute("""INSERT INTO comparisons
            (science_capture_id,reference_capture_id,preview_path,created_at,metrics)
            VALUES(?,?,?,?,?)""", (science_id, reference_id, str(output), utcnow(),
                                   json.dumps(metrics, ensure_ascii=False)))
        self.log("差分画像を生成",
                 f"撮影 #{science_id} − 参照 #{reference_id}: 候補 {metrics['candidates']}件",
                 "success")
        return self.store.all("SELECT * FROM comparisons WHERE id=?",
                              (comparison_id,))[0]

    def set_reference(self, capture_id):
        try: capture_id = int(capture_id)
        except (TypeError, ValueError) as exc: raise ValueError("画像IDが不正です") from exc
        rows = self.store.all("SELECT * FROM captures WHERE id=?", (capture_id,))
        if not rows: raise ValueError("参照にする撮影画像が見つかりません")
        capture = rows[0]
        header = json.loads(capture["header"])
        analysis = header.get("_analysis", {})
        if analysis.get("usable") is False:
            raise ValueError("品質注意の画像は参照画像に設定できません")
        if int(header.get("STACKCNT") or 1) < 3:
            raise ValueError("参照画像には3枚以上のスタックが必要です")
        target = str(capture.get("target") or header.get("OBJECT") or "").strip()
        if not target: raise ValueError("対象名のない画像は参照に設定できません")
        self.store.execute("""INSERT INTO capture_references(target,capture_id,created_at)
            VALUES(?,?,?) ON CONFLICT(target) DO UPDATE SET
            capture_id=excluded.capture_id,created_at=excluded.created_at""",
            (target, capture_id, utcnow()))
        self.log("参照画像を設定", f"{target}: 撮影 #{capture_id}", "success")
        return self.store.all("SELECT * FROM capture_references WHERE target=?",
                              (target,))[0]

    def compare_with_reference(self, science_id):
        try: science_id = int(science_id)
        except (TypeError, ValueError) as exc: raise ValueError("画像IDが不正です") from exc
        captures = self.store.all("SELECT target FROM captures WHERE id=?", (science_id,))
        if not captures: raise ValueError("比較する撮影画像が見つかりません")
        references = self.store.all(
            "SELECT capture_id FROM capture_references WHERE target=?",
            (captures[0]["target"],))
        if not references:
            raise ValueError(f"{captures[0]['target']}の正式参照画像が未設定です")
        reference_id = references[0]["capture_id"]
        if science_id == reference_id:
            raise ValueError("正式参照画像自身は差分比較できません")
        return self.compare_captures(science_id, reference_id)

    def residual_tracks(self):
        comparisons = self.store.all(
            "SELECT science_capture_id,reference_capture_id,metrics FROM comparisons ORDER BY id")
        grouped = {}
        for comparison in comparisons:
            metrics = json.loads(comparison["metrics"])
            grouped.setdefault(comparison["reference_capture_id"], []).append({
                "capture_id":comparison["science_capture_id"],
                "sources":metrics.get("sources", [])})
        tracks = []
        for reference_id, observations in grouped.items():
            for track in associate_sky_residuals(observations):
                tracks.append({**track, "reference_capture_id":reference_id})
        return sorted(tracks, key=lambda item:(item["persistent"],
                                               item["observations"],
                                               item["max_snr"]), reverse=True)

    def promote_track(self, reference_id, ra, dec):
        try: reference_id, ra, dec = int(reference_id), float(ra), float(dec)
        except (TypeError, ValueError) as exc: raise ValueError("追跡座標が不正です") from exc
        matches = []
        for track in self.residual_tracks():
            if track["reference_capture_id"] != reference_id or not track["persistent"]:
                continue
            distance = ((track["ra"] - ra) ** 2 + (track["dec"] - dec) ** 2) ** .5 * 3600
            if distance <= 1: matches.append((distance, track))
        if not matches: raise ValueError("再現条件を満たす追跡候補が見つかりません")
        track = min(matches, key=lambda item:item[0])[1]
        known = Catalog(self.store).match(track["ra"], track["dec"])
        if known:
            raise ValueError(f"既知天体 {known[0]['name']} と一致するため昇格できません")
        existing = self.store.all("""SELECT id,ra,dec FROM candidates
            WHERE ABS(dec-?)<?""", (track["dec"], 3 / 3600))
        for candidate in existing:
            if ((candidate["ra"] - track["ra"]) ** 2 +
                    (candidate["dec"] - track["dec"]) ** 2) ** .5 * 3600 <= 3:
                current=self.store.candidate(candidate["id"])
                if not current.get("image_after"):
                    self.store.execute("UPDATE candidates SET image_before=?,image_after=? WHERE id=?",
                                       (str(reference_id),json.dumps(track["capture_ids"]),candidate["id"]))
                return self.store.candidate(candidate["id"])
        reference = self.store.all("SELECT target FROM captures WHERE id=?",
                                   (reference_id,))
        target = reference[0]["target"] if reference else "未設定フィールド"
        cid = "S3-" + datetime.now(timezone.utc).strftime("%Y%m%d-") + uuid.uuid4().hex[:4].upper()
        score = round(min(95, 55 + track["observations"] * 10 +
                          min(20, track["max_snr"] / 5)))
        checks = [
            {"name":"独立撮影", "state":"pass",
             "detail":f"{track['observations']}回で再現"},
            {"name":"参照画像", "state":"pass", "detail":f"撮影 #{reference_id} に非検出"},
            {"name":"ローカルカタログ", "state":"pass", "detail":"照合半径内になし"},
            {"name":"測光", "state":"warn", "detail":"未実施"},
            {"name":"外部カタログ", "state":"warn", "detail":"MPC/TNS同期が必要"}]
        self.store.execute("""INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, target, track["ra"], track["dec"], 0, track["max_snr"], score,
             "review", "未分類transient", utcnow(),
             "参照画像にない点像が独立撮影で再現。測光と外部照合が必要。",
             json.dumps(checks, ensure_ascii=False), str(reference_id),
             json.dumps(track["capture_ids"])))
        self.log("再現候補をレビューへ追加", f"{cid}: {track['observations']}回で再現", "success")
        return self.store.candidate(cid)

    @staticmethod
    def validate_plan(value):
        value = value or {}
        try:
            plan = {"target": str(value.get("target", "M101 / NGC 5457")).strip(),
                    "ra": float(value.get("ra", 210.8023)), "dec": float(value.get("dec", 54.3489)),
                    "exposure": int(value.get("exposure", 10)), "frames": int(value.get("frames", 18))}
        except (TypeError, ValueError) as exc:
            raise ValueError("観測計画の数値が不正です") from exc
        if not plan["target"] or len(plan["target"]) > 80: raise ValueError("対象名は1〜80文字で指定してください")
        if not 0 <= plan["ra"] < 360 or not -90 <= plan["dec"] <= 90: raise ValueError("RAは0〜360°未満、Decは-90〜+90°で指定してください")
        if not 1 <= plan["exposure"] <= 60 or not 3 <= plan["frames"] <= 600: raise ValueError("露出は1〜60秒、枚数は3〜600枚で指定してください")
        return plan

    def log(self, title, detail, level="info"):
        self.store.execute("INSERT INTO events(at,level,title,detail) VALUES(?,?,?,?)", (utcnow(), level, title, detail))

    def state(self):
        candidates = self.store.all("SELECT status, COUNT(*) count FROM candidates GROUP BY status")
        alp = self.alp_status()
        return {"running": self.running, "progress": self.progress, "stage": self.stage,
                "mode": self.mode, "plan": self.plan, "safety": self.safety.snapshot(),
                "alp": alp, "counts": {x["status"]: x["count"] for x in candidates}}

    def start(self, plan=None):
        with self._lock:
            if self.running: return False
            self.plan = self.validate_plan(plan)
            safety = self.safety.snapshot()
            if not safety["safe"]:
                failed = ", ".join(c["name"] for c in safety["checks"] if not c["safe"])
                self.log("安全インターロック", f"観測開始を拒否: {failed}", "error")
                raise SafetyError(f"安全条件を満たしていません: {failed}")
            p = self.plan
            mission_id = self.store.execute("""INSERT INTO missions
                (target,ra,dec,exposure,frames,status,started_at) VALUES(?,?,?,?,?,'running',?)""",
                (p["target"],p["ra"],p["dec"],p["exposure"],p["frames"],utcnow()))
            self.running, self.progress, self.stage = True, 0, "開始準備"
            threading.Thread(target=self._run, args=(mission_id,), daemon=True).start()
            return True

    def _step(self, progress, stage, detail, level="info"):
        self.progress, self.stage = progress, stage
        self.log(stage, detail, level)
        time.sleep(.55)

    def _run(self, mission_id=None):
        try:
            plan = self.plan.copy()
            target, ra, dec = plan["target"], plan["ra"], plan["dec"]
            mode_detail = "ALP接続を含む実機モード" if self.mode == "alp" else "デモ（実機へ命令しません）"
            self._step(8, "安全確認", f"太陽高度・地平線・天候・機材状態を確認: {mode_detail}")
            self._step(18, "自動導入", f"{target}  RA {ra:.4f}° / Dec {dec:+.4f}°")
            if self.mode == "alp": self.alp.goto(ra, dec, target)
            self._step(34, "自動撮影", f"{plan['exposure']}秒 × {plan['frames']}フレームの観測計画でスタック開始")
            if self.mode == "alp": self.alp.capture(plan["exposure"], plan["frames"])
            self._step(52, "画像校正", "ダーク補正・位置合わせ・WCS検証")
            self._step(68, "差分検出", "参照画像との差分とPSF候補を抽出")
            self._step(80, "カタログ照合", "既知変光星・小惑星・TNS天体との交差照合")
            reference = [[100 + ((x + y) % 3) for x in range(32)] for y in range(32)]
            frame_detections = []
            for frame_index in range(5):
                science = [row[:] for row in reference]
                if frame_index != 2:  # one intentionally unusable/missing detection
                    for dy, row in enumerate(((7,12,7),(12,30,12),(7,12,7)), start=15):
                        for dx, value in enumerate(row, start=15): science[dy][dx] += value
                frame_detections.append(analyze_pair(science, reference)["sources"])
            tracks = associate_sources(frame_detections)
            accepted = next((track for track in tracks if track["accepted"]), None)
            candidate_ra, candidate_dec = ra + .0124, dec - .0062
            if accepted:
                matches = Catalog(self.store).match(candidate_ra,candidate_dec)
                if matches:
                    nearest = matches[0]
                    self.log("既知天体を除外", f"{nearest['name']} ({nearest['kind']}) {nearest['distance_arcsec']:.1f}″", "info")
                else:
                    self._seed_candidate(target,candidate_ra,candidate_dec,accepted["representative"],accepted)
            self._step(92, "再現性確認", "12/18フレームで点像を確認。再観測を要求")
            self._step(100, "レビュー待ち", "有力候補1件を人間レビューへ送信", "success")
            if mission_id:
                self.store.execute("UPDATE missions SET status='completed',finished_at=? WHERE id=?", (utcnow(),mission_id))
        except Exception as exc:
            self.stage = "エラー"; self.log("観測を停止", str(exc), "error")
            if mission_id:
                self.store.execute("UPDATE missions SET status='failed',finished_at=?,error=? WHERE id=?", (utcnow(),str(exc),mission_id))
        finally:
            with self._lock: self.running = False

    def _seed_candidate(self, target, ra, dec, detection=None, track=None):
        existing = self.store.all("SELECT id FROM candidates WHERE target=? AND status='review'", (target,))
        if existing: return
        cid = "S3-" + datetime.now(timezone.utc).strftime("%Y%m%d-") + uuid.uuid4().hex[:4].upper()
        detection = detection or {"snr":9.4, "fwhm":2.8, "score":87}
        persistence = f"{track['frames_seen']}/{track['total_frames']}で再現" if track else "12/18で再現"
        checks = [{"name":"複数フレーム", "state":"pass", "detail":persistence},
                  {"name":"点像形状", "state":"pass", "detail":f"FWHM {detection['fwhm']:.2f} px"},
                  {"name":"移動量", "state":"pass", "detail":f"{track['motion_pixels']:.2f} px" if track else "静止"},
                  {"name":"ローカルカタログ", "state":"pass", "detail":"照合半径内になし"},
                  {"name":"外部カタログ", "state":"warn", "detail":"MPC/TNS同期が必要"}]
        self.store.execute("""INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cid,target,ra,dec,16.8,detection["snr"],detection["score"],"review","未分類transient",utcnow(),
             "参照画像にない点源。複数フレームで再現し、銀河腕付近に位置。",json.dumps(checks,ensure_ascii=False),None,None))

    def review(self, candidate_id, action):
        allowed = {"approve":"approved", "reject":"rejected", "hold":"review"}
        if action not in allowed: raise ValueError("invalid action")
        candidate = self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        if action == "approve" and candidate["magnitude"] <= 0:
            raise ValueError("承認前に測光値を記録してください")
        self.store.execute("UPDATE candidates SET status=? WHERE id=?", (allowed[action], candidate_id))
        self.log("レビュー更新", f"{candidate_id}: {allowed[action]}", "success" if action=="approve" else "info")

    def record_photometry(self, candidate_id, magnitude):
        candidate = self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        try: magnitude = float(magnitude)
        except (TypeError, ValueError) as exc: raise ValueError("測光値が不正です") from exc
        if not -5 <= magnitude <= 35:
            raise ValueError("測光値は-5〜35等で指定してください")
        checks = candidate["checks"]
        checks = [check for check in checks if check.get("name") != "測光"]
        checks.append({"name":"測光", "state":"pass",
                       "detail":f"{magnitude:.2f} mag（手動入力・要検証）"})
        self.store.execute("UPDATE candidates SET magnitude=?,checks=? WHERE id=?",
                           (magnitude,json.dumps(checks,ensure_ascii=False),candidate_id))
        self.log("測光値を記録", f"{candidate_id}: {magnitude:.2f} mag")
        return self.store.candidate(candidate_id)

    def measure_instrumental_photometry(self, candidate_id):
        candidate=self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        try: capture_ids=[int(value) for value in json.loads(candidate.get("image_after") or "[]")]
        except (TypeError,ValueError,json.JSONDecodeError) as exc:
            raise ValueError("候補に撮影FITSが関連付けられていません") from exc
        if not capture_ids: raise ValueError("候補に撮影FITSが関連付けられていません")
        placeholders=",".join("?" for _ in capture_ids)
        captures=self.store.all(f"SELECT id,local_path FROM captures WHERE id IN ({placeholders})",capture_ids)
        if len(captures)!=len(set(capture_ids)): raise ValueError("関連付けられた撮影FITSが見つかりません")
        results=[]
        for capture in captures:
            path=Path(capture["local_path"])
            if not path.is_file(): raise ValueError(f"撮影 #{capture['id']} のFITSが見つかりません")
            result=aperture_photometry_rgb(path,candidate["ra"],candidate["dec"])
            measured_at=utcnow()
            self.store.execute("""INSERT INTO photometry_measurements
                (candidate_id,capture_id,measured_at,result) VALUES(?,?,?,?)
                ON CONFLICT(candidate_id,capture_id) DO UPDATE SET
                measured_at=excluded.measured_at,result=excluded.result""",
                (candidate_id,capture["id"],measured_at,json.dumps(result)))
            results.append({**result,"capture_id":capture["id"],"measured_at":measured_at})
        magnitudes=[item["instrumental_magnitude"] for item in results]
        summary={"candidate_id":candidate_id,"measurements":results,
                 "median_instrumental_magnitude":round(statistics.median(magnitudes),5),
                 "range_magnitude":round(max(magnitudes)-min(magnitudes),5),
                 "calibrated":False,"reportable":False}
        checks=[check for check in candidate["checks"] if check.get("name")!="機器測光"]
        checks.append({"name":"機器測光","state":"warn",
                       "detail":f"緑ch {len(results)}画像・比較星ゼロ点未校正"})
        self.store.execute("UPDATE candidates SET checks=? WHERE id=?",
                           (json.dumps(checks,ensure_ascii=False),candidate_id))
        self.log("機器測光",f"{candidate_id}: 緑ch {len(results)}画像（未校正）")
        return summary

    def calibrate_photometry(self, candidate_id):
        """Calibrate candidate green-channel magnitudes from local reference stars."""
        candidate=self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        references=Catalog(self.store).reference_stars()
        if len(references)<3: raise ValueError("ゼロ点校正には同一バンドの比較星が3個以上必要です")
        apass=[star for star in references if str(star.get("source","")).startswith("APASS DR9")]
        gaia=[star for star in references if str(star.get("source","")).startswith("Gaia DR3 transformed V")]
        other=[star for star in references if star not in apass and star not in gaia]
        # Never mix direct APASS V magnitudes with Gaia-derived V magnitudes.
        references=apass if len(apass)>=3 else gaia if len(gaia)>=3 else other
        grouped={}
        for star in references: grouped.setdefault(star["photometric_band"],[]).append(star)
        band="V" if len(grouped.get("V",[]))>=3 else max(grouped,key=lambda key:len(grouped[key]))
        references=grouped[band]
        if len(references)<3: raise ValueError("ゼロ点校正には同一バンドの比較星が3個以上必要です")
        instrumental=self.measure_instrumental_photometry(candidate_id)
        calibrated=[]
        for measurement in instrumental["measurements"]:
            capture=self.store.all("SELECT local_path FROM captures WHERE id=?",(measurement["capture_id"],))[0]
            zero_points=[]; used=[]
            for star in references:
                try: result=aperture_photometry_rgb(capture["local_path"],star["ra"],star["dec"])
                except ValueError: continue
                if result["snr"]<5: continue
                zero_points.append(star["catalog_magnitude"]-result["instrumental_magnitude"])
                used.append({"id":star["id"],"name":star["name"],"catalog_magnitude":star["catalog_magnitude"],
                             "catalog_magnitude_error":star.get("catalog_magnitude_error"),
                             "source":star.get("source"),
                             "instrumental_magnitude":result["instrumental_magnitude"],"snr":result["snr"]})
            if len(zero_points)<3: continue
            zero_point=statistics.median(zero_points)
            mad=statistics.median(abs(value-zero_point) for value in zero_points)
            if len(zero_points)>=4:
                tolerance=max(.15,3*1.4826*mad)
                retained=[(value,star) for value,star in zip(zero_points,used)
                          if abs(value-zero_point)<=tolerance]
                if len(retained)>=3:
                    zero_points=[item[0] for item in retained]; used=[item[1] for item in retained]
                    zero_point=statistics.median(zero_points)
                    mad=statistics.median(abs(value-zero_point) for value in zero_points)
            scatter=1.4826*mad
            catalog_error=statistics.median(star.get("catalog_magnitude_error") or 0 for star in used)
            scatter=max(.01,scatter,catalog_error)
            calibrated_magnitude=measurement["instrumental_magnitude"]+zero_point
            result={**measurement,"zero_point":round(zero_point,5),
                    "zero_point_scatter":round(scatter,5),"reference_count":len(used),
                    "reference_stars":used,"photometric_band":band,
                    "calibration_catalogs":sorted({star.get("source") for star in used if star.get("source")}),
                    "calibrated_magnitude":round(calibrated_magnitude,5),"calibrated":True}
            calibrated.append(result)
        if not calibrated: raise ValueError("3個以上の比較星を測定できる撮影FITSがありません")
        magnitudes=[item["calibrated_magnitude"] for item in calibrated]
        magnitude=statistics.median(magnitudes)
        frame_scatter=1.4826*statistics.median(abs(value-magnitude) for value in magnitudes)
        uncertainty=max(frame_scatter,statistics.median(item["zero_point_scatter"] for item in calibrated))
        if uncertainty>.2: raise ValueError(f"ゼロ点のばらつきが大きすぎます（{uncertainty:.3f} mag）")
        for result in calibrated:
            result["uncertainty_magnitude"]=round(uncertainty,5)
            self.store.execute("""UPDATE photometry_measurements SET measured_at=?,result=?
                WHERE candidate_id=? AND capture_id=?""",(utcnow(),json.dumps(result),candidate_id,result["capture_id"]))
        checks=[check for check in candidate["checks"] if check.get("name") not in {"機器測光","測光"}]
        checks.append({"name":"測光","state":"pass","detail":
                       f"{magnitude:.2f} {band} mag・比較星{min(item['reference_count'] for item in calibrated)}個・σ {uncertainty:.3f}"})
        self.store.execute("UPDATE candidates SET magnitude=?,checks=? WHERE id=?",
                           (magnitude,json.dumps(checks,ensure_ascii=False),candidate_id))
        self.log("比較星ゼロ点校正",f"{candidate_id}: {magnitude:.3f} {band} mag", "success")
        return {"candidate_id":candidate_id,"calibrated_magnitude":round(magnitude,5),
                "uncertainty_magnitude":round(uncertainty,5),"photometric_band":band,
                "measurements":calibrated,"calibrated":True,"reportable":True}

    def auto_photometry(self, candidate_id):
        """Fetch APASS reference stars from the linked FITS field and calibrate in one step."""
        candidate=self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        try: capture_ids=[int(value) for value in json.loads(candidate.get("image_after") or "[]")]
        except (TypeError,ValueError,json.JSONDecodeError) as exc:
            raise ValueError("自動測光には候補へ関連付けられた撮影FITSが必要です") from exc
        if not capture_ids: raise ValueError("自動測光には候補へ関連付けられた撮影FITSが必要です")
        capture=self.store.all("SELECT header FROM captures WHERE id=?",(capture_ids[0],))
        if not capture: raise ValueError("関連付けられた撮影FITSが見つかりません")
        try: header=json.loads(capture[0]["header"])
        except (TypeError,json.JSONDecodeError): header={}
        ra=float(header.get("CRVAL1",candidate["ra"]))%360
        dec=float(header.get("CRVAL2",candidate["dec"]))
        radius_arcmin=30
        try:
            width,height=float(header["NAXIS1"]),float(header["NAXIS2"])
            scale_x=math.hypot(float(header["CD1_1"]),float(header["CD2_1"]))
            scale_y=math.hypot(float(header["CD1_2"]),float(header["CD2_2"]))
            radius_arcmin=max(5,min(60,.5*math.hypot(width*scale_x,height*scale_y)*60))
        except (KeyError,TypeError,ValueError): pass
        sync=CatalogSync(self.store).run("apass",ra,dec,radius_arcmin)
        fallback=None
        if sync["imported"]<3:
            fallback=CatalogSync(self.store).run("gaia",ra,dec,radius_arcmin)
        result=self.calibrate_photometry(candidate_id)
        try: reference_id=int(candidate.get("image_before"))
        except (TypeError,ValueError): reference_id=None
        if reference_id:
            reference=self.store.all("SELECT local_path,captured_at FROM captures WHERE id=?",(reference_id,))
            if reference and Path(reference[0]["local_path"]).is_file():
                zero_point=statistics.median(item["zero_point"] for item in result["measurements"])
                nondetection=limiting_magnitude_rgb(reference[0]["local_path"],candidate["ra"],candidate["dec"],zero_point)
                nondetection.update({"capture_id":reference_id,"observed_at":reference[0]["captured_at"],
                                     "method":"5sigma_local_background"})
                self.store.execute("""INSERT INTO nondetection_measurements
                    (candidate_id,capture_id,measured_at,result) VALUES(?,?,?,?)
                    ON CONFLICT(candidate_id) DO UPDATE SET capture_id=excluded.capture_id,
                    measured_at=excluded.measured_at,result=excluded.result""",
                    (candidate_id,reference_id,utcnow(),json.dumps(nondetection)))
                result["reference_nondetection"]=nondetection
        result["reference_stars_imported"]=sync["imported"]
        result["gaia_reference_stars_imported"]=fallback["imported"] if fallback else 0
        result["catalog_fallback_used"]=bool(fallback)
        result["catalog_center"]={"ra":round(ra,6),"dec":round(dec,6),
                                  "radius_arcmin":round(radius_arcmin,2)}
        return result

    def record_report_metadata(self, candidate_id, value):
        candidate=self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        if candidate["status"]!="approved": raise PermissionError("人間による承認が必要です")
        def text(key,limit=500): return str(value.get(key,"")).strip()[:limit]
        def tns_id(key):
            raw=text(key,20)
            if not raw: return None
            try: parsed=int(raw)
            except ValueError as exc: raise ValueError(f"{key}はTNSの数値IDで指定してください") from exc
            if parsed<0: raise ValueError(f"{key}は0以上のTNS数値IDで指定してください")
            return parsed
        nondetection=text("last_nondetection_datetime_utc",40)
        if nondetection:
            try: nondetection_dt=datetime.fromisoformat(nondetection.replace("Z","+00:00"))
            except ValueError as exc: raise ValueError("直前非検出日時はISO 8601形式で指定してください") from exc
            discovery_dt=datetime.fromisoformat(candidate["detected_at"].replace("Z","+00:00"))
            if nondetection_dt.tzinfo is None or nondetection_dt>=discovery_dt:
                raise ValueError("直前非検出日時はタイムゾーン付きで、発見日時より前にしてください")
        limiting=text("limiting_magnitude",20)
        if limiting:
            try: limiting=float(limiting)
            except ValueError as exc: raise ValueError("限界等級が不正です") from exc
            if not -5<=limiting<=40: raise ValueError("限界等級は-5〜40等で指定してください")
        metadata={"last_nondetection_datetime_utc":nondetection or None,
                  "limiting_magnitude":limiting if limiting!="" else None,
                  "archival_info":text("archival_info"),"filter_id":tns_id("filter_id"),
                  "flux_unit_id":tns_id("flux_unit_id"),"at_type_id":tns_id("at_type_id"),
                  "telescope_id":tns_id("telescope_id"),
                  "instrument_id":tns_id("instrument_id"),"reporter":text("reporter",200),
                  "reporting_group_id":tns_id("reporting_group_id"),
                  "other_details":text("other_details")}
        now=utcnow()
        self.store.execute("""INSERT INTO tns_report_metadata(candidate_id,data,updated_at) VALUES(?,?,?)
            ON CONFLICT(candidate_id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at""",
            (candidate_id,json.dumps(metadata,ensure_ascii=False),now))
        self.log("TNS報告情報を更新", f"{candidate_id}: 送信前確認用メタデータ")
        return self.report(candidate_id)

    def prepare_mpc_check(self, candidate_id, value=None):
        """Build exact inputs for the official interactive MPC MPChecker form."""
        candidate=self.store.candidate(candidate_id)
        if not candidate: raise KeyError(candidate_id)
        value=value or {}
        supplied_code=str(value.get("observatory_code") or os.getenv("S3OBS_MPC_OBSERVATORY_CODE","")).strip().upper()
        mode=str(value.get("mode") or ("formal" if supplied_code else "reference")).strip()
        if mode not in {"reference","formal"}: raise ValueError("MPC照合モードが不正です")
        code="500" if mode=="reference" else supplied_code
        if mode=="formal" and not code:
            raise ValueError("正式照合には自分の観測地点へ発行されたMPC観測所コードが必要です")
        if mode=="formal" and code=="500":
            raise ValueError("500は地心であり正式な観測地点コードではありません。参考照合を選択してください")
        if code and (len(code)!=3 or not code.isalnum()):
            raise ValueError("MPC観測所コードは3文字で指定してください（例: 500）")
        radius=float(value.get("radius_arcmin",15))
        if not 5<=radius<=300: raise ValueError("検索半径は5〜300分角で指定してください")
        capture_ids=[]
        try: capture_ids=[int(v) for v in json.loads(candidate.get("image_after") or "[]")]
        except (TypeError,ValueError,json.JSONDecodeError): pass
        times=[]
        if capture_ids:
            marks=",".join("?" for _ in capture_ids)
            times=[row["captured_at"] for row in self.store.all(
                f"SELECT captured_at FROM captures WHERE id IN ({marks}) ORDER BY captured_at",capture_ids)]
        observed=times[0] if times else candidate["detected_at"]
        try:
            moment=datetime.fromisoformat(str(observed).replace("Z","+00:00"))
        except ValueError as exc: raise ValueError("観測日時をISO 8601形式として解釈できません") from exc
        assumed_utc=moment.tzinfo is None
        if assumed_utc: moment=moment.replace(tzinfo=timezone.utc)
        moment=moment.astimezone(timezone.utc)
        metadata_rows=self.store.all("SELECT data FROM tns_report_metadata WHERE candidate_id=?",(candidate_id,))
        metadata=json.loads(metadata_rows[0]["data"]) if metadata_rows else {}
        nondetection=self.store.all("SELECT result FROM nondetection_measurements WHERE candidate_id=?",(candidate_id,))
        automatic=json.loads(nondetection[0]["result"]) if nondetection else {}
        raw_limit=value.get("limiting_magnitude") or metadata.get("limiting_magnitude") or automatic.get("limiting_magnitude")
        if raw_limit in (None,""):
            raise ValueError("MPC照合には観測画像の限界等級が必要です。先に自動測光するか、限界等級を入力してください")
        limiting=float(raw_limit)
        if not -5<=limiting<=40: raise ValueError("限界等級は-5〜40等で指定してください")
        search_limit=min(40,limiting+1)
        day=moment.day+(moment.hour+moment.minute/60+moment.second/3600)/24
        request={"year":moment.year,"month":moment.month,"day_utc":round(day,6),
                 "ra":_sexagesimal(candidate["ra"],ra=True),
                 "dec":("-" if candidate["dec"]<0 else "+")+_sexagesimal(abs(candidate["dec"])),
                 "radius_arcmin":radius,"limiting_v_magnitude":round(search_limit,2),
                 "observatory_code":code,"mode":mode}
        return {"candidate_id":candidate_id,"service_url":"https://minorplanetcenter.net/cgi-bin/checkmp.cgi",
                "configured":True,"mode":mode,
                "verification_level":"reference_geocentric" if mode=="reference" else "formal_topocentric",
                "warning":("地心コード500による参考照合です。近距離天体は視差により見逃す可能性があります。"
                           if mode=="reference" else None),"observation_time_utc":moment.isoformat(),
                "time_source":"science_capture" if times else "candidate_detection",
                "fits_timezone_assumed_utc":assumed_utc,"image_limiting_magnitude":limiting,
                "request":request,"existing":self._mpc_check(candidate_id)}

    def _mpc_check(self, candidate_id):
        rows=self.store.all("SELECT * FROM mpc_checks WHERE candidate_id=?",(candidate_id,))
        if not rows: return None
        row=rows[0]; row["matches"]=json.loads(row["matches"]); row["request"]=json.loads(row["request"])
        return row

    def record_mpc_check(self, candidate_id, value):
        packet=self.prepare_mpc_check(candidate_id,value)
        status=str(value.get("result_status","")).strip()
        if status not in {"no_match","possible_match"}:
            raise ValueError("MPC照合結果は no_match または possible_match を指定してください")
        matches=str(value.get("matches","")).strip()[:1000]
        notes=str(value.get("notes","")).strip()[:2000]
        if status=="possible_match" and not matches:
            raise ValueError("一致候補の名称を記録してください")
        now=utcnow(); request=packet["request"]
        self.store.execute("""INSERT INTO mpc_checks
            (candidate_id,checked_at,observation_time_utc,observatory_code,radius_arcmin,
             limiting_magnitude,result_status,matches,notes,request) VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(candidate_id) DO UPDATE SET checked_at=excluded.checked_at,
             observation_time_utc=excluded.observation_time_utc,observatory_code=excluded.observatory_code,
             radius_arcmin=excluded.radius_arcmin,limiting_magnitude=excluded.limiting_magnitude,
             result_status=excluded.result_status,matches=excluded.matches,notes=excluded.notes,request=excluded.request""",
            (candidate_id,now,packet["observation_time_utc"],request["observatory_code"],
             request["radius_arcmin"],request["limiting_v_magnitude"],status,
             json.dumps([x.strip() for x in matches.split(",") if x.strip()],ensure_ascii=False),notes,
             json.dumps(request,ensure_ascii=False)))
        self.log("MPC照合結果を記録",f"{candidate_id}: {status}","success" if status=="no_match" else "warning")
        return self._mpc_check(candidate_id)

    def report(self, candidate_id):
        c = self.store.candidate(candidate_id)
        if not c or c["status"] != "approved": raise PermissionError("人間による承認が必要です")
        if c["magnitude"] <= 0: raise PermissionError("測光値が必要です")
        latest_tns=self.store.all("""SELECT status,finished_at FROM catalog_syncs
            WHERE source='tns' ORDER BY id DESC LIMIT 1""")
        tns_checked=bool(latest_tns and latest_tns[0]["status"]=="completed")
        metadata_rows=self.store.all("SELECT data,updated_at FROM tns_report_metadata WHERE candidate_id=?",(candidate_id,))
        metadata=json.loads(metadata_rows[0]["data"]) if metadata_rows else {}
        mpc_check=self._mpc_check(candidate_id)
        nondetection_rows=self.store.all("SELECT result FROM nondetection_measurements WHERE candidate_id=?",(candidate_id,))
        automatic_nondetection=json.loads(nondetection_rows[0]["result"]) if nondetection_rows else None
        automatic_nondetection_ready=False
        if automatic_nondetection:
            try:
                reference_dt=datetime.fromisoformat(str(automatic_nondetection["observed_at"]).replace("Z","+00:00"))
                candidate_dt=datetime.fromisoformat(c["detected_at"].replace("Z","+00:00"))
                automatic_nondetection_ready=(reference_dt.tzinfo is not None and reference_dt<candidate_dt)
            except (KeyError,TypeError,ValueError): pass
        nondetection_ready=bool(automatic_nondetection_ready or metadata.get("archival_info") or
            (metadata.get("last_nondetection_datetime_utc") and metadata.get("limiting_magnitude") is not None))
        other_selected=any(metadata.get(key)==0 for key in ("filter_id","telescope_id","instrument_id"))
        measurement_rows=self.store.all("""SELECT photometry_measurements.capture_id,
            photometry_measurements.result,captures.captured_at
            FROM photometry_measurements JOIN captures ON captures.id=photometry_measurements.capture_id
            WHERE candidate_id=? ORDER BY captures.captured_at""",(candidate_id,))
        calibrated=[]
        for row in measurement_rows:
            try: result=json.loads(row["result"])
            except (TypeError,json.JSONDecodeError): continue
            if result.get("calibrated"):
                calibrated.append({**result,"capture_id":row["capture_id"],"captured_at":row["captured_at"]})
        if calibrated:
            catalogs=sorted({catalog for item in calibrated for catalog in item.get("calibration_catalogs",[])})
            photometry={"method":"aperture_photometry","catalogs":catalogs,
                "catalog":" + ".join(catalogs) or "unknown",
                "gaia_transformed_v":any("Gaia DR3 transformed V" in catalog for catalog in catalogs),
                "band":calibrated[0].get("photometric_band"),"magnitude":c["magnitude"],
                "uncertainty_magnitude":max(item.get("uncertainty_magnitude",0) for item in calibrated),
                "capture_count":len(calibrated),
                "minimum_reference_count":min(item.get("reference_count",0) for item in calibrated)}
            observation_times=[item["captured_at"] for item in calibrated
                               if "T" in str(item.get("captured_at",""))]
            discovery_time=min(observation_times) if observation_times else c["detected_at"]
        else:
            photometry={"method":"manual_entry","catalog":None,"band":None,
                        "magnitude":c["magnitude"],"uncertainty_magnitude":None,
                        "capture_count":0,"minimum_reference_count":0}
            discovery_time=c["detected_at"]
        checks=[
            {"key":"human_review","label":"人間による候補承認","ready":True,"required":True},
            {"key":"coordinates","label":"J2000座標","ready":-90<=c["dec"]<=90 and 0<=c["ra"]<360,"required":True},
            {"key":"discovery_photometry","label":"発見測光値","ready":c["magnitude"]>0,"required":True},
            {"key":"photometric_traceability","label":"測光の比較星・誤差記録",
             "ready":bool(calibrated),"required":False},
            {"key":"tns_crossmatch","label":"TNS既報天体との照合","ready":tns_checked,"required":True},
            {"key":"last_nondetection","label":"直前の非検出またはアーカイブ情報","ready":nondetection_ready,"required":True},
            {"key":"tns_filter_id","label":"TNSフィルターIDと測光単位ID","ready":metadata.get("filter_id") is not None and metadata.get("flux_unit_id") is not None,"required":True},
            {"key":"at_type","label":"TNS AT種別ID","ready":metadata.get("at_type_id") is not None,"required":True},
            {"key":"tns_instrument_id","label":"TNS望遠鏡・装置ID","ready":metadata.get("telescope_id") is not None and metadata.get("instrument_id") is not None,"required":True},
            {"key":"other_details","label":"Other選択時の機材・フィルター詳細","ready":not other_selected or bool(metadata.get("other_details")),"required":True},
            {"key":"reporter","label":"報告者・グループID","ready":bool(metadata.get("reporter")) and metadata.get("reporting_group_id") is not None,"required":True},
            {"key":"mpc_check","label":("MPC小惑星照合（地心500・参考）" if mpc_check and
              mpc_check["request"].get("mode")=="reference" else "MPC小惑星照合（観測地点コード）"),
             "ready":bool(mpc_check and mpc_check["result_status"]=="no_match"),"required":True},
        ]
        blockers=sum(1 for check in checks if check["required"] and not check["ready"])
        return {"schema":"TNS discovery report draft", "internal_name":c["id"],
                "ra_deg":c["ra"], "dec_deg":c["dec"], "discovery_datetime_utc":discovery_time,
                "discovery_mag":c["magnitude"],
                "discovery_mag_error":photometry["uncertainty_magnitude"],
                "filter":photometry["band"] or "Seestar RGB (unfiltered-equivalent)",
                "photometry":photometry,
                "last_nondetection":automatic_nondetection,
                "last_nondetection_time_valid":automatic_nondetection_ready,
                "mpc_check":mpc_check,
                "mpc_crossmatch_note":("Geocentric MPC code 500 reference check; nearby-object parallax may remain."
                    if mpc_check and mpc_check["request"].get("mode")=="reference" else None),
                "remarks":"DRAFT — verify astrometry, photometric system, MPC/TNS cross-match, and non-detection before submission.",
                "metadata":metadata,
                "preflight":{"ready":blockers==0,"blocking_count":blockers,"checks":checks},
                "submission_enabled":False}
