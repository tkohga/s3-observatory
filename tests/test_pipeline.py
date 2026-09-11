import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from s3obs.db import Store
from s3obs.catalog import Catalog
from s3obs.pipeline import Observatory, SafetyError
from s3obs.alp import AlpError

class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=Store(self.tmp.name+"/test.db"); self.obs=Observatory(self.store)
    def tearDown(self): self.tmp.cleanup()
    def add_capture(self, stack_count=4, target="10P"):
        return self.store.execute("""INSERT INTO captures
            (device,target,remote_path,local_path,preview_path,bytes,width,height,
             channels,bitpix,captured_at,header) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (2,target,f"MyWorks/{target}/{stack_count}.fit",
             f"data/captures/{stack_count}.fit",f"data/captures/{stack_count}.png",
             100,2160,3840,3,16,"now",
             json.dumps({"OBJECT":target,"STACKCNT":stack_count,
                         "_analysis":{"usable":True}})))
    def test_report_requires_human_approval(self):
        self.obs._seed_candidate("M101",210.8,54.3); c=self.store.all("SELECT id FROM candidates")[0]
        with self.assertRaises(PermissionError): self.obs.report(c["id"])
        self.obs.review(c["id"],"approve")
        report=self.obs.report(c["id"])
        self.assertFalse(report["submission_enabled"])
        self.assertFalse(report["preflight"]["ready"])
        self.assertGreater(report["preflight"]["blocking_count"],0)
        checks={item["key"]:item for item in report["preflight"]["checks"]}
        self.assertTrue(checks["human_review"]["ready"])
        self.assertFalse(checks["last_nondetection"]["ready"])

    def test_tns_report_metadata_completes_preflight_without_enabling_submission(self):
        self.obs._seed_candidate("M101",210.8,54.3); c=self.store.all("SELECT id FROM candidates")[0]
        self.obs.review(c["id"],"approve")
        self.store.execute("""INSERT INTO catalog_syncs(source,status,started_at,finished_at,imported)
            VALUES('tns','completed','2026-01-01T00:00:00+00:00','2026-01-01T00:00:01+00:00',1)""")
        report=self.obs.record_report_metadata(c["id"],{
            "archival_info":"No prior source in reference stack", "filter_id":"0",
            "flux_unit_id":"0", "at_type_id":"1", "telescope_id":"0", "instrument_id":"0",
            "other_details":"Seestar S30 integrated RGB camera, unfiltered-equivalent",
            "reporter":"Test Observer", "reporting_group_id":"0"})
        self.obs.record_mpc_check(c["id"],{"observatory_code":"A01","limiting_magnitude":18,
                                          "result_status":"no_match"})
        report=self.obs.report(c["id"])
        self.assertTrue(report["preflight"]["ready"])
        self.assertEqual(report["preflight"]["blocking_count"],0)
        self.assertFalse(report["submission_enabled"])
        self.assertEqual(report["metadata"]["filter_id"],0)

    def test_tns_other_ids_require_descriptive_details(self):
        self.obs._seed_candidate("M101",210.8,54.3); c=self.store.all("SELECT id FROM candidates")[0]
        self.obs.review(c["id"],"approve")
        self.store.execute("""INSERT INTO catalog_syncs(source,status,started_at,finished_at,imported)
            VALUES('tns','completed','2026-01-01','2026-01-01',1)""")
        report=self.obs.record_report_metadata(c["id"],{
            "archival_info":"Reference checked", "filter_id":"0", "flux_unit_id":"0", "at_type_id":"1",
            "telescope_id":"0", "instrument_id":"0", "reporter":"Observer",
            "reporting_group_id":"0"})
        checks={item["key"]:item for item in report["preflight"]["checks"]}
        self.assertFalse(checks["other_details"]["ready"])
        self.assertFalse(report["preflight"]["ready"])

    def test_tns_report_metadata_validates_nondetection_time(self):
        self.obs._seed_candidate("M101",210.8,54.3); c=self.store.all("SELECT id FROM candidates")[0]
        self.obs.review(c["id"],"approve")
        with self.assertRaisesRegex(ValueError,"発見日時より前"):
            self.obs.record_report_metadata(c["id"],{
                "last_nondetection_datetime_utc":"2099-01-01T00:00:00+00:00",
                "limiting_magnitude":"20"})

    def test_mpc_packet_formats_official_form_values_and_records_result(self):
        self.obs._seed_candidate("Field",210.8,-20.5); c=self.store.all("SELECT id FROM candidates")[0]
        packet=self.obs.prepare_mpc_check(c["id"],{"observatory_code":"A01","limiting_magnitude":18})
        self.assertEqual(packet["request"]["ra"],"14 03 12.00")
        self.assertEqual(packet["request"]["dec"],"-20 30 00.00")
        self.assertEqual(packet["request"]["limiting_v_magnitude"],19)
        saved=self.obs.record_mpc_check(c["id"],{"observatory_code":"A01",
            "limiting_magnitude":18,"result_status":"no_match"})
        self.assertEqual(saved["result_status"],"no_match")

    def test_mpc_possible_match_requires_name(self):
        self.obs._seed_candidate("Field",10,20); cid=self.store.all("SELECT id FROM candidates")[0]["id"]
        with self.assertRaisesRegex(ValueError,"名称"):
            self.obs.record_mpc_check(cid,{"observatory_code":"A01","limiting_magnitude":18,
                                           "result_status":"possible_match"})

    def test_mpc_reference_mode_uses_geocenter_and_is_traceable(self):
        self.obs._seed_candidate("Field",10,20); cid=self.store.all("SELECT id FROM candidates")[0]["id"]
        packet=self.obs.prepare_mpc_check(cid,{"mode":"reference","limiting_magnitude":18})
        self.assertEqual(packet["request"]["observatory_code"],"500")
        self.assertEqual(packet["verification_level"],"reference_geocentric")
        saved=self.obs.record_mpc_check(cid,{"mode":"reference","limiting_magnitude":18,
                                             "result_status":"no_match"})
        self.assertEqual(saved["request"]["mode"],"reference")

    def test_formal_mpc_mode_rejects_geocenter(self):
        self.obs._seed_candidate("Field",10,20); cid=self.store.all("SELECT id FROM candidates")[0]["id"]
        with self.assertRaisesRegex(ValueError,"地心"):
            self.obs.prepare_mpc_check(cid,{"mode":"formal","observatory_code":"500",
                                            "limiting_magnitude":18})
    def test_invalid_review_action(self):
        self.obs._seed_candidate("M101",210.8,54.3); c=self.store.all("SELECT id FROM candidates")[0]
        with self.assertRaises(ValueError): self.obs.review(c["id"],"send-now")

    def test_observation_plan_validation(self):
        plan = self.obs.validate_plan({"target":"M31", "ra":10.6847, "dec":41.269, "exposure":20, "frames":30})
        self.assertEqual(plan["target"], "M31")
        for invalid in ({"ra":360}, {"dec":-91}, {"exposure":0}, {"frames":2}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.obs.validate_plan(invalid)

    @patch.dict(os.environ, {"S3OBS_EMERGENCY_STOP":"true"})
    def test_safety_interlock_blocks_start(self):
        with self.assertRaises(SafetyError): self.obs.start({})
        self.assertFalse(self.obs.running)
        self.assertFalse(self.obs.state()["safety"]["safe"])
        self.assertEqual(self.store.all("SELECT COUNT(*) count FROM missions")[0]["count"], 0)

    @patch("s3obs.pipeline.threading.Thread")
    def test_start_persists_running_mission(self, thread):
        self.assertTrue(self.obs.start({"target":"M31", "ra":10, "dec":41, "exposure":10, "frames":18}))
        mission = self.store.all("SELECT * FROM missions")[0]
        self.assertEqual(mission["target"], "M31")
        self.assertEqual(mission["status"], "running")
        thread.return_value.start.assert_called_once()

    def test_seed_candidate_persists_all_fields_once(self):
        self.obs._seed_candidate("M101", 210.8, 54.3)
        self.obs._seed_candidate("M101", 210.8, 54.3)
        candidates = self.store.all("SELECT * FROM candidates")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["status"], "review")
        self.assertEqual(candidates[0]["target"], "M101")

    def test_capture_current_requires_real_connected_device(self):
        with self.assertRaises(SafetyError): self.obs.capture_current()
        self.obs.mode = "alp"
        self.obs.alp.status = MagicMock(return_value={
            "online": True, "connected": True, "device": 2,
            "message": "Seestar接続済み", "telemetry": {},
        })
        self.obs.alp.capture = MagicMock(return_value=True)
        self.assertEqual(self.obs.capture_current()["requested"], True)
        self.obs.alp.capture.assert_called_once_with(
            self.obs.plan["exposure"], self.obs.plan["frames"])
        self.assertTrue(self.store.all(
            "SELECT id FROM events WHERE title='現在位置で撮影開始'"))

    def test_stop_capture_uses_alp_without_goto(self):
        self.obs.mode = "alp"
        self.obs.alp.stop_capture = MagicMock(return_value=True)
        self.assertTrue(self.obs.stop_capture())
        self.obs.alp.stop_capture.assert_called_once()

    def test_stop_timeout_is_accepted_when_device_is_already_stopped(self):
        self.obs.mode = "alp"
        self.obs.alp.stop_capture = MagicMock(side_effect=AlpError("timed out"))
        self.obs.alp.status = MagicMock(return_value={
            "online":True, "connected":True, "device":2, "message":"connected",
            "telemetry":{"is_stacking":False}})
        result = self.obs.stop_capture()
        self.assertTrue(result["stopped"])

    def test_sets_only_usable_stacked_capture_as_reference(self):
        reference_id = self.add_capture(53)
        result = self.obs.set_reference(reference_id)
        self.assertEqual(result["capture_id"], reference_id)
        self.assertEqual(result["target"], "10P")
        short_id = self.add_capture(1, "short")
        with self.assertRaisesRegex(ValueError, "3枚以上"):
            self.obs.set_reference(short_id)

    @patch("s3obs.pipeline.render_fits_difference")
    def test_compares_capture_with_registered_target_reference(self, render):
        reference_id = self.add_capture(53)
        science_id = self.add_capture(4)
        self.obs.set_reference(reference_id)
        render.return_value = {"candidates":0}
        result = self.obs.compare_with_reference(science_id)
        self.assertEqual(result["science_capture_id"],science_id)
        self.assertEqual(result["reference_capture_id"],reference_id)

    def test_promotes_only_persistent_unknown_track_once(self):
        reference_id = self.add_capture(53)
        track = {"reference_capture_id":reference_id, "persistent":True,
                 "ra":123.4, "dec":-20.5, "observations":2, "max_snr":12,
                 "capture_ids":[2,3], "detections":[]}
        self.obs.residual_tracks = MagicMock(return_value=[track])
        first = self.obs.promote_track(reference_id, 123.4, -20.5)
        again = self.obs.promote_track(reference_id, 123.4, -20.5)
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(first["magnitude"], 0)
        self.assertEqual(first["status"], "review")

    def test_repromotion_backfills_capture_links_for_legacy_candidate(self):
        reference_id=self.add_capture(53)
        self.obs.residual_tracks=MagicMock(return_value=[{
            "reference_capture_id":reference_id,"persistent":True,"ra":123.4,"dec":-20.5,
            "observations":2,"max_snr":12,"capture_ids":[7,8],"detections":[]}])
        candidate=self.obs.promote_track(reference_id,123.4,-20.5)
        self.store.execute("UPDATE candidates SET image_before=NULL,image_after=NULL WHERE id=?",(candidate["id"],))
        restored=self.obs.promote_track(reference_id,123.4,-20.5)
        self.assertEqual(json.loads(restored["image_after"]),[7,8])
        self.assertEqual(restored["image_before"],str(reference_id))

    def test_known_object_blocks_track_promotion(self):
        reference_id = self.add_capture(53)
        track = {"reference_capture_id":reference_id, "persistent":True,
                 "ra":123.4, "dec":-20.5, "observations":2, "max_snr":12,
                 "capture_ids":[2,3], "detections":[]}
        self.obs.residual_tracks = MagicMock(return_value=[track])
        Catalog(self.store).add({"name":"Known","kind":"variable_star",
                                 "ra":123.4,"dec":-20.5,
                                 "match_radius_arcsec":10})
        with self.assertRaisesRegex(ValueError, "既知天体"):
            self.obs.promote_track(reference_id, 123.4, -20.5)

    def test_promoted_track_requires_photometry_before_approval(self):
        reference_id = self.add_capture(53)
        self.obs.residual_tracks = MagicMock(return_value=[{
            "reference_capture_id":reference_id, "persistent":True,
            "ra":123.4, "dec":-20.5, "observations":2, "max_snr":12,
            "capture_ids":[2,3], "detections":[]}])
        candidate = self.obs.promote_track(reference_id,123.4,-20.5)
        with self.assertRaisesRegex(ValueError, "測光値"):
            self.obs.review(candidate["id"],"approve")
        measured = self.obs.record_photometry(candidate["id"],18.25)
        self.assertEqual(measured["magnitude"],18.25)
        self.obs.review(candidate["id"],"approve")
        self.assertEqual(self.store.candidate(candidate["id"])["status"],"approved")

    @patch("s3obs.pipeline.aperture_photometry_rgb")
    def test_instrumental_photometry_measures_linked_captures_without_calibrating(self, measure):
        science_ids=[self.add_capture(4,"Field"),self.add_capture(5,"Field")]
        reference_id=self.add_capture(20,"Field")
        for capture_id in science_ids:
            path=Path(self.tmp.name)/f"{capture_id}.fit"; path.write_bytes(b"fits")
            self.store.execute("UPDATE captures SET local_path=? WHERE id=?",(str(path),capture_id))
        self.obs.residual_tracks=MagicMock(return_value=[{
            "reference_capture_id":reference_id,"persistent":True,"ra":123.4,"dec":-20.5,
            "observations":2,"max_snr":12,"capture_ids":science_ids,"detections":[]}])
        candidate=self.obs.promote_track(reference_id,123.4,-20.5)
        measure.side_effect=[
            {"instrumental_magnitude":-5.1,"snr":20,"calibrated":False},
            {"instrumental_magnitude":-5.0,"snr":18,"calibrated":False}]
        result=self.obs.measure_instrumental_photometry(candidate["id"])
        self.assertFalse(result["calibrated"]); self.assertFalse(result["reportable"])
        self.assertEqual(len(result["measurements"]),2)
        self.assertEqual(self.store.candidate(candidate["id"])["magnitude"],0)
        self.assertEqual(self.store.all("SELECT COUNT(*) count FROM photometry_measurements")[0]["count"],2)

    @patch("s3obs.pipeline.aperture_photometry_rgb")
    def test_reference_stars_calibrate_candidate_and_store_zero_point(self, measure):
        science_id=self.add_capture(6,"Field")
        path=Path(self.tmp.name)/"science.fit"; path.write_bytes(b"fits")
        self.store.execute("UPDATE captures SET local_path=? WHERE id=?",(str(path),science_id))
        reference_id=self.add_capture(20,"Field")
        self.obs.residual_tracks=MagicMock(return_value=[{
            "reference_capture_id":reference_id,"persistent":True,"ra":123.4,"dec":-20.5,
            "observations":2,"max_snr":12,"capture_ids":[science_id],"detections":[]}])
        candidate=self.obs.promote_track(reference_id,123.4,-20.5)
        for index,magnitude in enumerate((12.0,13.0,14.0,15.0),1):
            Catalog(self.store).add({"name":f"Ref {index}","kind":"reference_star",
                "ra":123.4+index/100,"dec":-20.5,"catalog_magnitude":magnitude,
                "photometric_band":"V","source":"APASS DR9 / CDS VizieR"})
        Catalog(self.store).add({"name":"B Ref","kind":"reference_star","ra":123.5,"dec":-20.5,
            "catalog_magnitude":13,"photometric_band":"B","source":"test"})
        measure.side_effect=[
            {"instrumental_magnitude":-5.0,"snr":20,"calibrated":False},
            {"instrumental_magnitude":-5.0,"snr":30,"calibrated":False},
            {"instrumental_magnitude":-4.0,"snr":30,"calibrated":False},
            {"instrumental_magnitude":-3.0,"snr":30,"calibrated":False},
            {"instrumental_magnitude":0.0,"snr":30,"calibrated":False}]
        result=self.obs.calibrate_photometry(candidate["id"])
        self.assertTrue(result["calibrated"]); self.assertTrue(result["reportable"])
        self.assertEqual(result["calibrated_magnitude"],12.0)
        self.assertEqual(self.store.candidate(candidate["id"])["magnitude"],12.0)
        stored=json.loads(self.store.all("SELECT result FROM photometry_measurements")[0]["result"])
        self.assertEqual(stored["reference_count"],3)
        self.assertEqual(stored["zero_point"],17.0)
        self.obs.review(candidate["id"],"approve")
        report=self.obs.report(candidate["id"])
        self.assertEqual(report["filter"],"V")
        self.assertEqual(report["discovery_mag_error"],0.01)
        self.assertEqual(report["photometry"]["catalog"],"APASS DR9 / CDS VizieR")
        self.assertEqual(report["photometry"]["minimum_reference_count"],3)

    def test_calibration_requires_three_reference_stars(self):
        self.obs._seed_candidate("Field",123.4,-20.5)
        candidate=self.store.all("SELECT id FROM candidates")[0]
        with self.assertRaisesRegex(ValueError,"3個以上"):
            self.obs.calibrate_photometry(candidate["id"])

    @patch("s3obs.pipeline.CatalogSync")
    @patch("s3obs.pipeline.limiting_magnitude_rgb")
    def test_auto_photometry_uses_linked_fits_wcs_and_runs_calibration(self, limiting, sync_class):
        science_id=self.add_capture(7,"Field"); reference_id=self.add_capture(20,"Field")
        reference_path=Path(self.tmp.name)/"reference.fit"; reference_path.write_bytes(b"fits")
        self.store.execute("UPDATE captures SET local_path=?,captured_at=? WHERE id=?",
                           (str(reference_path),"2026-07-01T01:00:00+00:00",reference_id))
        self.store.execute("UPDATE captures SET header=? WHERE id=?",(json.dumps({
            "CRVAL1":111.2,"CRVAL2":-22.3,"NAXIS1":1000,"NAXIS2":500,
            "CD1_1":-.001,"CD1_2":0,"CD2_1":0,"CD2_2":.001}),science_id))
        self.obs.residual_tracks=MagicMock(return_value=[{
            "reference_capture_id":reference_id,"persistent":True,"ra":111.3,"dec":-22.2,
            "observations":2,"max_snr":12,"capture_ids":[science_id],"detections":[]}])
        candidate=self.obs.promote_track(reference_id,111.3,-22.2)
        sync_class.return_value.run.return_value={"imported":12}
        self.obs.calibrate_photometry=MagicMock(return_value={"calibrated_magnitude":14.2,
            "uncertainty_magnitude":.08,"photometric_band":"V","calibrated":True,
            "measurements":[{"zero_point":20.1}]})
        limiting.return_value={"limiting_magnitude":18.5,"sigma":5}
        result=self.obs.auto_photometry(candidate["id"])
        args=sync_class.return_value.run.call_args.args
        self.assertEqual(args[:3],("apass",111.2,-22.3))
        self.assertAlmostEqual(args[3],33.54,places=2)
        self.assertEqual(result["reference_stars_imported"],12)
        self.assertFalse(result["catalog_fallback_used"])
        self.assertEqual(result["reference_nondetection"]["limiting_magnitude"],18.5)
        stored=json.loads(self.store.all("SELECT result FROM nondetection_measurements")[0]["result"])
        self.assertEqual(stored["capture_id"],reference_id)
        self.store.execute("UPDATE candidates SET magnitude=?,status='approved' WHERE id=?",(14.2,candidate["id"]))
        report=self.obs.report(candidate["id"])
        self.assertTrue(report["last_nondetection_time_valid"])
        self.assertEqual(report["last_nondetection"]["limiting_magnitude"],18.5)

    @patch("s3obs.pipeline.render_fits_preview")
    @patch("s3obs.pipeline.inspect_fits")
    def test_import_last_image_downloads_previews_and_records(self, inspect, render):
        capture_dir = Path(self.tmp.name) / "captures"
        self.obs.mode = "alp"
        self.obs.alp.status = MagicMock(return_value={
            "online": True, "connected": True, "device": 2, "message": "connected",
            "telemetry": {"target": "10P", "last_image_path": "MyWorks/10P/Stacked.fit"},
        })
        def download(_remote, destination):
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b"fits")
            return 4
        self.obs.alp.download_file = MagicMock(side_effect=download)
        inspect.return_value = {
            "header": {"OBJECT": "10P", "DATE-OBS": "2026-07-20T01:00:00",
                       "NAXIS": 3}, "width": 2160, "height": 3840,
            "channels": 3, "bitpix": 16,
        }
        def make_preview(_source, preview):
            Path(preview).write_bytes(b"png")
            return {"analysis": {"usable": True, "sources": 3, "trail_candidates": 0}}
        render.side_effect = make_preview
        with patch.dict(os.environ, {"S3OBS_CAPTURE_DIR": str(capture_dir)}):
            capture = self.obs.import_last_image()
            again = self.obs.import_last_image()
        self.assertEqual(capture["id"], again["id"])
        self.assertEqual(capture["target"], "10P")
        self.assertEqual(self.store.all("SELECT COUNT(*) count FROM captures")[0]["count"], 1)
        self.obs.alp.download_file.assert_called_once()

    @patch("s3obs.pipeline.time.sleep", return_value=None)
    def test_demo_sequence_reaches_review_queue(self, _sleep):
        self.obs.plan = self.obs.validate_plan({"target":"M31", "ra":10.6847, "dec":41.269, "exposure":20, "frames":30})
        self.obs._run()
        state = self.obs.state()
        self.assertEqual(state["progress"], 100)
        self.assertEqual(state["stage"], "レビュー待ち")
        self.assertEqual(state["counts"]["review"], 1)
        self.assertTrue(self.store.all("SELECT id FROM events WHERE level='success'"))
        self.assertEqual(self.store.all("SELECT target FROM candidates")[0]["target"], "M31")

    @patch("s3obs.pipeline.time.sleep", return_value=None)
    def test_mission_is_marked_completed(self, _sleep):
        p = self.obs.plan
        mission_id = self.store.execute("""INSERT INTO missions
            (target,ra,dec,exposure,frames,status,started_at) VALUES(?,?,?,?,?,'running','now')""",
            (p["target"],p["ra"],p["dec"],p["exposure"],p["frames"]))
        self.obs._run(mission_id)
        mission = self.store.all("SELECT * FROM missions WHERE id=?", (mission_id,))[0]
        self.assertEqual(mission["status"], "completed")
        self.assertIsNotNone(mission["finished_at"])

    @patch("s3obs.pipeline.time.sleep", return_value=None)
    def test_known_object_is_excluded_before_review(self, _sleep):
        p=self.obs.plan
        Catalog(self.store).add({"name":"Known object","kind":"known_transient",
                                 "ra":p["ra"]+.0124,"dec":p["dec"]-.0062,
                                 "match_radius_arcsec":30})
        self.obs._run()
        self.assertEqual(self.store.all("SELECT COUNT(*) count FROM candidates")[0]["count"],0)
        self.assertTrue(self.store.all("SELECT id FROM events WHERE title='既知天体を除外'"))

if __name__ == "__main__": unittest.main()
