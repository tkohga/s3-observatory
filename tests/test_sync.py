import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from s3obs.db import Store
from s3obs.sync import CatalogSync, parse_angle

class FakeHttp:
    def __init__(self,responses): self.responses=list(responses); self.calls=[]
    def request(self,url,fields=None,headers=None,max_bytes=5_000_000):
        self.calls.append((url,fields,headers)); return self.responses.pop(0)

class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=Store(self.tmp.name+"/test.db")
    def tearDown(self): self.tmp.cleanup()

    def test_vsx_sync_imports_and_upserts(self):
        xml=b"""<VSXObjects><VSXObject><Name>V Test</Name><RA2000>10.25</RA2000>
          <Declination2000>-2.5</Declination2000></VSXObject></VSXObjects>"""
        sync=CatalogSync(self.store,FakeHttp([xml,xml]))
        self.assertEqual(sync.run("vsx",10,-2,5)["imported"],1)
        sync.run("vsx",10,-2,5)
        self.assertEqual(self.store.all("SELECT COUNT(*) count FROM known_objects")[0]["count"],1)

    def test_apass_sync_imports_only_reliable_moderate_color_v_stars(self):
        response=b"""# VizieR\nRAJ2000\tDEJ2000\tVmag\te_Vmag\tBmag\te_Bmag
deg\tdeg\tmag\tmag\tmag\tmag
----------\t----------\t------\t------\t------\t------
210.802242\t+54.348799\t13.641\t0.049\t14.369\t0.025
210.810710\t+54.370307\t12.855\t0.150\t13.356\t0.006
210.792353\t+54.397048\t15.463\t0.008\t17.463\t0.026
"""
        http=MagicMock(); http.request.return_value=response
        result=CatalogSync(self.store,http).run("apass",210.8,54.3,15)
        self.assertEqual(result["imported"],1)
        star=self.store.all("SELECT * FROM known_objects")[0]
        self.assertEqual(star["kind"],"reference_star")
        self.assertEqual(star["catalog_magnitude"],13.641)
        self.assertEqual(star["catalog_magnitude_error"],0.049)
        self.assertEqual(star["photometric_band"],"V")
        self.assertIn("-source=II%2F336%2Fapass9",http.request.call_args.args[0])
        self.assertEqual(self.store.all("SELECT status FROM catalog_syncs ORDER BY id DESC")[0]["status"],"completed")

    def test_gaia_sync_transforms_bp_rp_to_v_with_systematic_error(self):
        response=b"""# Gaia DR3\nSource\tRA_ICRS\tDE_ICRS\tGmag\tBPmag\tRPmag\te_Gmag
 \tdeg\tdeg\tmag\tmag\tmag\tmag
-------------------\t---------------\t---------------\t---------\t---------\t---------\t---------
123456\t210.81\t+54.37\t12.802347\t13.058239\t12.389627\t0.002765
"""
        http=MagicMock(); http.request.return_value=response
        result=CatalogSync(self.store,http).run("gaia",210.8,54.3,15)
        self.assertEqual(result["imported"],1)
        star=self.store.all("SELECT * FROM known_objects")[0]
        self.assertEqual(star["photometric_band"],"V")
        self.assertGreater(star["catalog_magnitude"],star["catalog_magnitude_error"])
        self.assertGreaterEqual(star["catalog_magnitude_error"],.03017)
        self.assertIn("Gaia DR3 transformed V",star["source"])

    @patch.dict(os.environ,{"TNS_API_KEY":"secret","TNS_BOT_ID":"42","TNS_BOT_NAME":"s3obs"})
    def test_tns_sync_fetches_exact_object_coordinates(self):
        search=json.dumps({"data":{"reply":[{"prefix":"AT","objname":"2026abc"}]}}).encode()
        detail=json.dumps({"data":{"reply":{"ra":"12:00:00","dec":"+30:00:00"}}}).encode()
        http=FakeHttp([search,detail]); result=CatalogSync(self.store,http).run("tns",180,30,5)
        self.assertEqual(result["imported"],1)
        obj=self.store.all("SELECT * FROM known_objects")[0]
        self.assertEqual((obj["ra"],obj["dec"]),(180,30))
        self.assertNotIn("secret",str(http.calls[0][2]))

    @patch.dict(os.environ,{"TNS_API_KEY":"secret","TNS_BOT_ID":"42","TNS_BOT_NAME":"s3obs"})
    def test_tns_sync_accepts_tns2_data_arrays(self):
        search=json.dumps({"data":[{"prefix":"AT","objname":"2026xyz"}]}).encode()
        detail=json.dumps({"data":[{"ra":"01:00:00","dec":"-10:30:00"}]}).encode()
        result=CatalogSync(self.store,FakeHttp([search,detail])).run("tns",15,-10,5)
        self.assertEqual(result["imported"],1)
        obj=self.store.all("SELECT * FROM known_objects")[0]
        self.assertEqual((obj["ra"],obj["dec"]),(15,-10.5))

    def test_tns_requires_credentials_and_records_failure(self):
        with patch.dict(os.environ,{},clear=True), self.assertRaises(ValueError):
            CatalogSync(self.store,FakeHttp([])).run("tns",10,20,5)
        row=self.store.all("SELECT * FROM catalog_syncs")[0]
        self.assertEqual(row["status"],"failed")

    def test_tns_status_never_exposes_credentials(self):
        with patch.dict(os.environ,{"TNS_API_KEY":"top-secret","TNS_BOT_ID":"42","TNS_BOT_NAME":"s3obs"}):
            status=CatalogSync(self.store,FakeHttp([])).status()
        self.assertTrue(status["configured"])
        self.assertEqual(status["bot_name"],"s3obs")
        self.assertFalse(status["submission_enabled"])
        self.assertNotIn("top-secret",json.dumps(status))

    def test_tns_status_includes_latest_sync_result(self):
        self.store.execute("""INSERT INTO catalog_syncs(source,status,started_at,finished_at,imported)
            VALUES('tns','completed','2026-01-01T00:00:00Z','2026-01-01T00:00:01Z',12)""")
        with patch.dict(os.environ,{},clear=True): status=CatalogSync(self.store,FakeHttp([])).status()
        self.assertFalse(status["configured"])
        self.assertEqual(status["last_sync"]["imported"],12)

    @patch.dict(os.environ,{"TNS_API_KEY":"secret","TNS_BOT_ID":"42","TNS_BOT_NAME":"s3obs"})
    def test_tns_aux_values_normalizes_nested_collections(self):
        payload=json.dumps({"data":{"reply":{"filters":[{"id":1,"name":"Clear"}],
            "flux_units":[{"id":2,"name":"ABMag"}],"at_types":[{"id":3,"name":"PSN"}],
            "instruments":{"3":"Other"},"telescopes":[{"value":2,"label":"Seestar"}],
            "reporting_groups":[{"id":4,"name":"Independent"}]}}}).encode()
        http=FakeHttp([payload]); values=CatalogSync(self.store,http).aux_values()
        self.assertEqual(values["filters"],[{"id":"1","name":"Clear"}])
        self.assertEqual(values["flux_units"],[{"id":"2","name":"ABMag"}])
        self.assertEqual(values["at_types"],[{"id":"3","name":"PSN"}])
        self.assertEqual(values["instruments"],[{"id":"3","name":"Other"}])
        self.assertEqual(values["telescopes"],[{"id":"2","name":"Seestar"}])
        self.assertEqual(values["groups"],[{"id":"4","name":"Independent"}])
        self.assertNotIn("secret",str(http.calls[0][2]))

    def test_angle_parsing_and_range_validation(self):
        self.assertEqual(parse_angle("01:00:00",True),15)
        self.assertEqual(parse_angle("-30:30:00"),-30.5)
        with self.assertRaises(ValueError): CatalogSync(self.store,FakeHttp([])).run("vsx",400,0,5)

if __name__=="__main__": unittest.main()
