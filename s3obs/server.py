import json
import mimetypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse
from .db import Store
from .catalog import Catalog
from .sync import CatalogSync
from .pipeline import Observatory, SafetyError

ROOT = Path(__file__).resolve().parent.parent
store = Store(); observatory = Observatory(store)

class Handler(BaseHTTPRequestHandler):
    def send_json(self, value, status=200):
        body=json.dumps(value,ensure_ascii=False).encode(); self.send_response(status)
        self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Content-Length",len(body)); self.end_headers(); self.wfile.write(body)

    def body(self):
        try: return json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
        except json.JSONDecodeError: return {}

    def do_GET(self):
        path=urlparse(self.path).path
        if path=="/api/state": return self.send_json(observatory.state())
        if path=="/api/alp/status": return self.send_json(observatory.alp_status())
        if path=="/api/alp/live":
            if observatory.mode != "alp": return self.send_json({"error":"ライブ画像は実機モードで利用できます"},503)
            self.send_response(302); self.send_header("Location",observatory.alp.image_url); self.end_headers(); return
        if path=="/api/captures":
            rows=store.all("""SELECT captures.*,
                target_reference.capture_id reference_capture_id,
                CASE WHEN target_reference.capture_id=captures.id THEN 1 ELSE 0 END is_reference
                FROM captures LEFT JOIN capture_references target_reference
                ON target_reference.target=captures.target
                ORDER BY captures.id DESC LIMIT 20""")
            for row in rows:
                row["header"]=json.loads(row["header"])
                row["preview_url"]=f"/api/captures/{row['id']}/preview"
                row["fits_url"]=f"/api/captures/{row['id']}/fits"
            return self.send_json(rows)
        if path=="/api/comparisons":
            rows=store.all("""SELECT comparisons.*, science.target science_target,
                reference.target reference_target FROM comparisons
                JOIN captures science ON science.id=science_capture_id
                JOIN captures reference ON reference.id=reference_capture_id
                ORDER BY comparisons.id DESC LIMIT 20""")
            for row in rows:
                row["metrics"]=json.loads(row["metrics"])
                row["preview_url"]=f"/api/comparisons/{row['id']}/preview"
            return self.send_json(rows)
        if path=="/api/residual-tracks":
            return self.send_json(observatory.residual_tracks())
        if path=="/api/references":
            return self.send_json(store.all("""SELECT capture_references.*,captures.target,
                captures.preview_path FROM capture_references JOIN captures
                ON captures.id=capture_references.capture_id ORDER BY created_at DESC"""))
        if path.startswith("/api/comparisons/") and path.endswith("/preview"):
            try: comparison_id=int(path.split("/")[3])
            except (ValueError,IndexError): return self.send_error(404)
            rows=store.all("SELECT preview_path FROM comparisons WHERE id=?",(comparison_id,))
            if not rows: return self.send_error(404)
            preview=(ROOT/rows[0]["preview_path"]).resolve()
            if (ROOT/"data"/"captures").resolve() not in preview.parents or not preview.is_file(): return self.send_error(404)
            data=preview.read_bytes(); self.send_response(200); self.send_header("Content-Type","image/png"); self.send_header("Content-Length",len(data)); self.end_headers(); return self.wfile.write(data)
        if path.startswith("/api/captures/") and path.endswith("/preview"):
            try: capture_id=int(path.split("/")[3])
            except (ValueError,IndexError): return self.send_error(404)
            rows=store.all("SELECT preview_path FROM captures WHERE id=?",(capture_id,))
            if not rows: return self.send_error(404)
            preview=(ROOT/rows[0]["preview_path"]).resolve()
            if (ROOT/"data"/"captures").resolve() not in preview.parents or not preview.is_file(): return self.send_error(404)
            data=preview.read_bytes(); self.send_response(200); self.send_header("Content-Type","image/png"); self.send_header("Content-Length",len(data)); self.end_headers(); return self.wfile.write(data)
        if path.startswith("/api/captures/") and path.endswith("/fits"):
            try: capture_id=int(path.split("/")[3])
            except (ValueError,IndexError): return self.send_error(404)
            rows=store.all("SELECT local_path FROM captures WHERE id=?",(capture_id,))
            if not rows: return self.send_error(404)
            source=(ROOT/rows[0]["local_path"]).resolve()
            if (ROOT/"data"/"captures").resolve() not in source.parents or not source.is_file(): return self.send_error(404)
            self.send_response(200); self.send_header("Content-Type","application/fits")
            self.send_header("Content-Disposition",f'attachment; filename="{source.name.replace(chr(34), "")}"')
            self.send_header("Content-Length",source.stat().st_size); self.end_headers()
            with source.open("rb") as stream:
                while chunk:=stream.read(1024*1024): self.wfile.write(chunk)
            return
        if path=="/api/candidates":
            rows=store.all("SELECT * FROM candidates ORDER BY detected_at DESC")
            for r in rows:
                r["checks"]=json.loads(r["checks"])
                measurements=store.all("""SELECT capture_id,measured_at,result FROM photometry_measurements
                    WHERE candidate_id=? ORDER BY capture_id""",(r["id"],))
                for item in measurements: item["result"]=json.loads(item["result"])
                r["instrumental_photometry"]=measurements
            return self.send_json(rows)
        if path=="/api/events": return self.send_json(store.all("SELECT * FROM events ORDER BY id DESC LIMIT 20"))
        if path=="/api/missions": return self.send_json(store.all("SELECT * FROM missions ORDER BY id DESC LIMIT 20"))
        if path=="/api/catalog": return self.send_json(store.all("SELECT * FROM known_objects ORDER BY id DESC LIMIT 200"))
        if path=="/api/catalog/status": return self.send_json(CatalogSync(store).status())
        if path=="/api/tns/values":
            try: return self.send_json(CatalogSync(store).aux_values())
            except ValueError as e: return self.send_json({"error":str(e)},400)
            except Exception as e: return self.send_json({"error":f"TNS選択肢の取得に失敗しました: {e}"},502)
        if path=="/api/catalog/syncs": return self.send_json(store.all("SELECT * FROM catalog_syncs ORDER BY id DESC LIMIT 20"))
        if path.startswith("/api/report/"):
            try: return self.send_json(observatory.report(path.rsplit('/',1)[-1]))
            except PermissionError as e: return self.send_json({"error":str(e)},403)
        file = ROOT / "web" / ("index.html" if path=="/" else path.lstrip("/"))
        if file.is_file() and (ROOT/"web") in file.resolve().parents:
            data=file.read_bytes(); self.send_response(200); self.send_header("Content-Type",mimetypes.guess_type(file)[0] or "application/octet-stream"); self.end_headers(); return self.wfile.write(data)
        self.send_error(404)

    def do_POST(self):
        path=urlparse(self.path).path
        if path=="/api/run":
            try: return self.send_json({"started":observatory.start(self.body())},202)
            except ValueError as e: return self.send_json({"error":str(e)},400)
            except SafetyError as e: return self.send_json({"error":str(e)},409)
        if path=="/api/catalog":
            try: return self.send_json({"id":Catalog(store).add(self.body())},201)
            except ValueError as e: return self.send_json({"error":str(e)},400)
        if path=="/api/catalog/sync":
            value=self.body()
            try: return self.send_json(CatalogSync(store).run(value.get("source"),value.get("ra"),value.get("dec"),value.get("radius_arcmin",15)),201)
            except ValueError as e: return self.send_json({"error":str(e)},400)
            except Exception as e: return self.send_json({"error":f"外部カタログ同期に失敗しました: {e}"},502)
        if path=="/api/alp/capture-current":
            try: return self.send_json({"ok":True,"result":observatory.capture_current()},202)
            except SafetyError as e: return self.send_json({"error":str(e)},409)
        if path=="/api/alp/stop-capture":
            try: return self.send_json({"ok":True,"result":observatory.stop_capture()})
            except SafetyError as e: return self.send_json({"error":str(e)},409)
            except Exception as e: return self.send_json({"error":f"撮影停止の確認に失敗しました: {e}"},502)
        if path=="/api/alp/import-last":
            try: return self.send_json(observatory.import_last_image(),201)
            except SafetyError as e: return self.send_json({"error":str(e)},409)
            except Exception as e: return self.send_json({"error":f"FITS取り込みに失敗しました: {e}"},502)
        if path=="/api/comparisons":
            value=self.body()
            try: return self.send_json(observatory.compare_captures(
                value.get("science_id"), value.get("reference_id")),201)
            except ValueError as e: return self.send_json({"error":str(e)},400)
            except Exception as e: return self.send_json({"error":f"差分生成に失敗しました: {e}"},502)
        if path=="/api/references":
            try: return self.send_json(
                observatory.set_reference(self.body().get("capture_id")),201)
            except ValueError as e: return self.send_json({"error":str(e)},400)
        if path=="/api/residual-tracks/promote":
            value=self.body()
            try: return self.send_json(observatory.promote_track(
                value.get("reference_id"),value.get("ra"),value.get("dec")),201)
            except ValueError as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/captures/") and path.endswith("/compare-reference"):
            try: capture_id=int(path.split("/")[3])
            except (ValueError,IndexError): return self.send_json({"error":"画像IDが不正です"},400)
            try: return self.send_json(observatory.compare_with_reference(capture_id),201)
            except ValueError as e: return self.send_json({"error":str(e)},400)
            except Exception as e: return self.send_json({"error":f"差分生成に失敗しました: {e}"},502)
        if path.startswith("/api/candidates/") and path.endswith("/review"):
            cid=path.split("/")[3]
            try: observatory.review(cid,self.body().get("action")); return self.send_json({"ok":True})
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/candidates/") and path.endswith("/photometry"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.record_photometry(
                cid,self.body().get("magnitude")))
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/candidates/") and path.endswith("/instrumental-photometry"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.measure_instrumental_photometry(cid))
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/candidates/") and path.endswith("/calibrate-photometry"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.calibrate_photometry(cid))
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/candidates/") and path.endswith("/auto-photometry"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.auto_photometry(cid))
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
            except Exception as e: return self.send_json({"error":f"APASS比較星の取得に失敗しました: {e}"},502)
        if path.startswith("/api/candidates/") and path.endswith("/mpc-check/prepare"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.prepare_mpc_check(cid,self.body()))
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/candidates/") and path.endswith("/mpc-check/result"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.record_mpc_check(cid,self.body()),201)
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if path.startswith("/api/candidates/") and path.endswith("/report-metadata"):
            cid=path.split("/")[3]
            try: return self.send_json(observatory.record_report_metadata(cid,self.body()))
            except (ValueError,KeyError,PermissionError) as e: return self.send_json({"error":str(e)},400)
        self.send_error(404)

    def log_message(self, fmt, *args): pass

def run(host="127.0.0.1", port=8787):
    print(f"S3 Observatory: http://{host}:{port}")
    try: ThreadingHTTPServer((host,port),Handler).serve_forever()
    except KeyboardInterrupt: print("\n停止しました")
