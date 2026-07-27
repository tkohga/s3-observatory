import struct
import tempfile
import unittest
from pathlib import Path
from s3obs.imaging import (analyze_pair, associate_sky_residuals, associate_sources,
                           aperture_photometry_rgb, classify_residuals, frame_quality,
                           inspect_fits, limiting_magnitude_rgb, read_fits, render_fits_difference,
                           render_fits_preview, subtract)

def card(key, value=None):
    text = key.ljust(8) if value is None else f"{key:<8}= {str(value):>20}"
    return text.ljust(80).encode("ascii")

def fits16(width, height, values):
    header = b"".join((card("SIMPLE", "T"), card("BITPIX", 16), card("NAXIS", 2),
                       card("NAXIS1", width), card("NAXIS2", height), card("END")))
    header += b" " * ((2880 - len(header) % 2880) % 2880)
    pixels = b"".join(struct.pack(">h", value) for value in values)
    return header + pixels + b"\0" * ((2880 - len(pixels) % 2880) % 2880)

def fits16_rgb(width, height, values):
    header = b"".join((card("SIMPLE", "T"), card("BITPIX", 16), card("NAXIS", 3),
                       card("NAXIS1", width), card("NAXIS2", height), card("NAXIS3", 3),
                       card("BZERO", 32768), card("END")))
    header += b" " * ((2880 - len(header) % 2880) % 2880)
    pixels = b"".join(struct.pack(">h", value - 32768) for value in values)
    return header + pixels + b"\0" * ((2880 - len(pixels) % 2880) % 2880)

def fits16_wcs(width, height, values, crpix1, crval1=100.0):
    header = b"".join((card("SIMPLE", "T"), card("BITPIX", 16), card("NAXIS", 2),
        card("NAXIS1", width), card("NAXIS2", height), card("CRPIX1", crpix1),
        card("CRPIX2", height / 2), card("CRVAL1", crval1), card("CRVAL2", -20.0),
        card("CD1_1", -0.001), card("CD1_2", 0.0), card("CD2_1", 0.0),
        card("CD2_2", -0.001), card("END")))
    header += b" " * ((2880 - len(header) % 2880) % 2880)
    pixels = b"".join(struct.pack(">h", value) for value in values)
    return header + pixels + b"\0" * ((2880 - len(pixels) % 2880) % 2880)

class ImagingTests(unittest.TestCase):
    @staticmethod
    def source(x, y, fwhm=2.0, elongation=1.1):
        return {"x":x, "y":y, "fwhm":fwhm, "elongation":elongation,
                "score":90, "snr":12, "flux":100}
    def test_reads_two_dimensional_fits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "frame.fits"
            path.write_bytes(fits16(3, 2, [1,2,3,4,5,6]))
            image = read_fits(path)
        self.assertEqual((image["width"], image["height"]), (3,2))
        self.assertEqual(image["pixels"], [[1,2,3],[4,5,6]])

    def test_rejects_truncated_fits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.fits"
            path.write_bytes(fits16(3, 2, [1,2,3,4,5,6])[:2882])
            with self.assertRaises(ValueError): read_fits(path)

    def test_inspects_and_previews_seestar_rgb_fits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, preview = Path(tmp) / "rgb.fit", Path(tmp) / "preview.png"
            values = list(range(100, 124)) * 3
            path.write_bytes(fits16_rgb(6, 4, values))
            info = inspect_fits(path)
            rendered = render_fits_preview(path, preview, max_width=6, max_height=4)
            self.assertEqual((info["width"], info["height"], info["channels"]), (6, 4, 3))
            self.assertEqual((rendered["width"], rendered["height"]), (6, 4))
            self.assertIn("sources", rendered["analysis"])
            self.assertTrue(preview.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            with self.assertRaisesRegex(ValueError, "RGB FITS"):
                read_fits(path)

    def test_green_channel_aperture_photometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"phot.fit"; width=height=41
            planes=[]
            for channel in range(3):
                plane=[1000]*(width*height)
                if channel==1:
                    for y in range(18,23):
                        for x in range(18,23): plane[y*width+x]+=500
                planes.extend(plane)
            header=(card("SIMPLE","T")+card("BITPIX",16)+card("NAXIS",3)+
                    card("NAXIS1",width)+card("NAXIS2",height)+card("NAXIS3",3)+
                    card("BZERO",32768)+card("CRPIX1",21)+card("CRPIX2",21)+card("CRVAL1",100.0)+
                 card("CRVAL2",-20.0)+card("CD1_1",-0.001)+card("CD1_2",0.0)+
                 card("CD2_1",0.0)+card("CD2_2",0.001)+card("EXPTIME",10)+card("END"))
            header+=b" "*((2880-len(header)%2880)%2880)
            pixels=b"".join(struct.pack(">h",value-32768) for value in planes)
            path.write_bytes(header+pixels)
            result=aperture_photometry_rgb(path,100,-20,4,7,10)
            self.assertFalse(result["calibrated"])
            self.assertGreater(result["net_flux"],10000)
            self.assertAlmostEqual(result["x"],20,places=2)

            limit=limiting_magnitude_rgb(path,100,-20,20)
            self.assertEqual(limit["sigma"],5)
            self.assertGreater(limit["limiting_magnitude"],20)

    def test_detects_new_point_source(self):
        reference = [[100 + (x+y)%3 for x in range(15)] for y in range(15)]
        science = [row[:] for row in reference]
        for dy,row in enumerate(((6,12,6),(12,35,12),(6,12,6)), start=6):
            for dx,value in enumerate(row,start=6): science[dy][dx] += value
        result = analyze_pair(science, reference)
        self.assertEqual(len(result["sources"]), 1)
        source = result["sources"][0]
        self.assertAlmostEqual(source["x"], 7, places=1)
        self.assertAlmostEqual(source["y"], 7, places=1)
        self.assertGreaterEqual(source["score"], 80)

    def test_quality_and_dimension_guard(self):
        quality = frame_quality([[1,1,1],[1,9,1],[1,1,1]])
        self.assertEqual(quality["background"], 1)
        with self.assertRaises(ValueError): subtract([[1]], [[1,2]])

    def test_renders_wcs_aligned_difference(self):
        with tempfile.TemporaryDirectory() as tmp:
            science, reference, preview = (Path(tmp) / name for name in
                                           ("science.fit", "reference.fit", "diff.png"))
            base = [100] * 64
            ref, sci = base[:], base[:]
            ref[3 * 8 + 3] = 500
            sci[3 * 8 + 4] = 500
            science.write_bytes(fits16_wcs(8, 8, sci, 5))
            reference.write_bytes(fits16_wcs(8, 8, ref, 4))
            result = render_fits_difference(science, reference, preview, 8, 8)
            self.assertAlmostEqual(result["offset_x"], -1)
            self.assertFalse(result["review_eligible"])
            self.assertEqual(result["candidates"], 0)
            self.assertTrue(preview.read_bytes().startswith(b"\x89PNG"))

    def test_rejects_non_overlapping_wcs_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            science, reference = Path(tmp) / "science.fit", Path(tmp) / "reference.fit"
            values = [100] * 64
            science.write_bytes(fits16_wcs(8, 8, values, 4, 100))
            reference.write_bytes(fits16_wcs(8, 8, values, 4, 120))
            with self.assertRaisesRegex(ValueError, "do not overlap"):
                render_fits_difference(science, reference, Path(tmp) / "diff.png", 8, 8)

    def test_classifies_point_trail_noise_and_registration_dipole(self):
        image = [[0.0 for _ in range(30)] for _ in range(30)]
        for y, row in enumerate(((8, 16, 8), (16, 40, 16), (8, 16, 8)), 3):
            for x, value in enumerate(row, 3): image[y][x] = value
        for x in range(8, 24): image[15][x] = 30
        image[25][25] = 20
        for y in range(20, 22):
            for x in range(4, 6): image[y][x] = 25
            for x in range(7, 9): image[y][x] = -25
        kinds = [item["classification"] for item in
                 classify_residuals(image, sigma=5)]
        self.assertIn("point_source", kinds)
        self.assertIn("linear_artifact", kinds)
        self.assertIn("single_pixel", kinds)
        self.assertIn("subtraction_residual", kinds)

    def test_associates_only_independent_sky_observations(self):
        observations = [
            {"capture_id":1, "sources":[{"ra":10.0, "dec":20.0, "snr":8},
                                        {"ra":11.0, "dec":20.0, "snr":7}]},
            {"capture_id":2, "sources":[{"ra":10.0003, "dec":20.0002, "snr":9}]},
        ]
        tracks = associate_sky_residuals(observations, tolerance_arcsec=2)
        self.assertTrue(tracks[0]["persistent"])
        self.assertEqual(tracks[0]["observations"], 2)
        self.assertFalse(tracks[-1]["persistent"])

    def test_associates_persistent_source_and_rejects_single_frame(self):
        frames = [[self.source(10,10)], [self.source(10.1,10)], [],
                  [self.source(9.9,10.1)], [self.source(10,10)]]
        tracks = associate_sources(frames)
        self.assertEqual(tracks[0]["classification"], "persistent_point_source")
        self.assertTrue(tracks[0]["accepted"])
        self.assertEqual(tracks[0]["frames_seen"], 4)
        single = associate_sources([[self.source(3,3)], [], [], [], []])[0]
        self.assertEqual(single["classification"], "single_frame")

    def test_classifies_hot_pixel_linear_artifact_and_motion(self):
        hot = associate_sources([[self.source(4,4,.2)] for _ in range(4)])[0]
        self.assertEqual(hot["classification"], "hot_pixel")
        line = associate_sources([[self.source(5,5,2,3.2)] for _ in range(4)])[0]
        self.assertEqual(line["classification"], "linear_artifact")
        moving_frames = [[self.source(5+i,8)] for i in range(5)]
        moving = associate_sources(moving_frames, tolerance=1.5)[0]
        self.assertEqual(moving["classification"], "moving_object")
        self.assertFalse(moving["accepted"])

if __name__ == "__main__": unittest.main()
