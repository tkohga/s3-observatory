import tempfile
import unittest
from s3obs.astrometry import pixel_to_sky, sky_to_pixel
from s3obs.catalog import Catalog, angular_distance_arcsec
from s3obs.db import Store

class AstrometryCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=Store(self.tmp.name+"/test.db")
    def tearDown(self): self.tmp.cleanup()

    def test_tan_wcs_center_and_offset(self):
        header={"CRPIX1":16,"CRPIX2":16,"CRVAL1":210,"CRVAL2":54,
                "CD1_1":-.001,"CD1_2":0,"CD2_1":0,"CD2_2":.001}
        center_ra,center_dec=pixel_to_sky(header,15,15)
        self.assertAlmostEqual(center_ra,210); self.assertAlmostEqual(center_dec,54)
        ra,dec=pixel_to_sky(header,16,15)
        self.assertLess(ra,210); self.assertAlmostEqual(dec,54,places=4)
        x,y=sky_to_pixel(header,ra,dec)
        self.assertAlmostEqual(x,16,places=5); self.assertAlmostEqual(y,15,places=5)

    def test_wcs_requires_complete_scale(self):
        with self.assertRaises(ValueError): pixel_to_sky({"CRPIX1":1},0,0)

    def test_catalog_matches_by_spherical_distance(self):
        catalog=Catalog(self.store)
        catalog.add({"name":"Known nova","kind":"known_transient","ra":359.999,"dec":10,
                     "match_radius_arcsec":20,"source":"test"})
        matches=catalog.match(.001,10)
        self.assertEqual(matches[0]["name"],"Known nova")
        self.assertLess(matches[0]["distance_arcsec"],20)
        self.assertEqual(catalog.match(.02,10),[])

    def test_catalog_validation(self):
        with self.assertRaises(ValueError): Catalog(self.store).add({"name":"bad","kind":"unknown","ra":1,"dec":2})
        self.assertAlmostEqual(angular_distance_arcsec(10,20,10,20),0)

    def test_reference_star_requires_magnitude_and_band(self):
        catalog=Catalog(self.store)
        with self.assertRaisesRegex(ValueError,"カタログ等級"):
            catalog.add({"name":"Ref 1","kind":"reference_star","ra":10,"dec":20})
        catalog.add({"name":"Ref 1","kind":"reference_star","ra":10,"dec":20,
                     "catalog_magnitude":12.3,"catalog_magnitude_error":.04,
                     "photometric_band":"v"})
        star=catalog.reference_stars()[0]
        self.assertEqual(star["catalog_magnitude"],12.3)
        self.assertEqual(star["photometric_band"],"V")
        self.assertEqual(star["catalog_magnitude_error"],.04)

if __name__=="__main__": unittest.main()
