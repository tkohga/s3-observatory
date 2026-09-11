"""Small, dependency-free FITS and transient-detection core.

It intentionally supports the simple two-dimensional primary images produced by
many capture tools. Compressed and multi-extension FITS should be normalized by
a dedicated worker before entering this boundary.
"""
import math
import statistics
import struct
import zlib
from pathlib import Path
from .astrometry import sky_to_pixel

FITS_BLOCK = 2880

def _value(text):
    raw = text.split("/", 1)[0].strip()
    if raw.startswith("'"): return raw.strip("' ")
    if raw in {"T", "F"}: return raw == "T"
    try: return float(raw.replace("D", "E")) if any(c in raw for c in ".ED") else int(raw)
    except ValueError: return raw

def read_fits_header(path):
    header, end = {}, None
    with Path(path).open("rb") as source:
        for offset in range(0, FITS_BLOCK * 128, 80):
            raw = source.read(80)
            if len(raw) < 80: break
            card = raw.decode("ascii", "replace")
            key = card[:8].strip()
            if key == "END": end = offset + 80; break
            if len(card) > 9 and card[8] == "=": header[key] = _value(card[10:])
    if end is None: raise ValueError("FITS header has no END card")
    if header.get("SIMPLE") is not True: raise ValueError("not a SIMPLE primary FITS image")
    return header, math.ceil(end / FITS_BLOCK) * FITS_BLOCK

def inspect_fits(path, max_pixels=80_000_000):
    header, data_offset = read_fits_header(path)
    axes = [int(header.get(f"NAXIS{i}", 0)) for i in range(1, int(header.get("NAXIS", 0)) + 1)]
    if len(axes) not in (2, 3) or any(axis <= 0 for axis in axes):
        raise ValueError("only two-dimensional or RGB primary FITS images are supported")
    if len(axes) == 3 and axes[2] not in (1, 3):
        raise ValueError("only one- or three-channel FITS images are supported")
    pixel_count = math.prod(axes)
    if pixel_count > max_pixels: raise ValueError("invalid or oversized FITS dimensions")
    bitpix = int(header.get("BITPIX", 0))
    sizes = {8:1, 16:2, 32:4, -32:4, -64:8}
    if bitpix not in sizes: raise ValueError(f"unsupported BITPIX: {bitpix}")
    expected_bytes = pixel_count * sizes[bitpix]
    if Path(path).stat().st_size < data_offset + expected_bytes:
        raise ValueError("truncated FITS pixel data")
    return {"header":header, "width":axes[0], "height":axes[1],
            "channels":axes[2] if len(axes) == 3 else 1,
            "bitpix":bitpix, "data_offset":data_offset,
            "pixel_count":pixel_count, "expected_bytes":expected_bytes}

def read_fits(path, max_pixels=40_000_000):
    info = inspect_fits(path, max_pixels=max_pixels)
    header, width, height = info["header"], info["width"], info["height"]
    if info["channels"] != 1: raise ValueError("RGB FITS requires preview/worker normalization")
    data = Path(path).read_bytes()
    formats = {8:(">B",1), 16:(">h",2), 32:(">i",4), -32:(">f",4), -64:(">d",8)}
    bitpix = info["bitpix"]
    if bitpix not in formats: raise ValueError(f"unsupported BITPIX: {bitpix}")
    fmt, size = formats[bitpix]; start = info["data_offset"]
    expected = width * height * size
    if len(data) < start + expected: raise ValueError("truncated FITS pixel data")
    scale, zero = float(header.get("BSCALE", 1)), float(header.get("BZERO", 0))
    values = [v[0] * scale + zero for v in struct.iter_unpack(fmt, data[start:start + expected])]
    return {"header":header, "width":width, "height":height,
            "pixels":[values[y * width:(y + 1) * width] for y in range(height)]}

def render_fits_preview(path, output_path, max_width=720, max_height=720):
    """Render a dependency-free stretched PNG from mono or planar RGB FITS."""
    sampled = sample_fits(path, max_width, max_height)
    info, planes = sampled["info"], sampled["planes"]
    width, height, channels = info["width"], info["height"], info["channels"]
    out_width, out_height = sampled["width"], sampled["height"]
    if channels == 1: planes = planes * 3
    stretched = []
    for plane in planes[:3]:
        low, high = _percentiles(plane, .50, .999)
        span = max(1e-9, high - low)
        stretched.append(bytes(min(255, round(255 * math.asinh(max(0, value - low) / span * 10) / math.asinh(10)))
                               for value in plane))
    _write_rgb_png(output_path, out_width, out_height, stretched)
    luminance_flat = [sum(plane[index] for plane in planes[:3]) / 3
                      for index in range(out_width * out_height)]
    luminance = [luminance_flat[y * out_width:(y + 1) * out_width]
                 for y in range(out_height)]
    quality = frame_quality(luminance)
    sources = detect_sources(luminance, sigma=6, max_sources=200)
    trails = sum(source["elongation"] >= 2.5 for source in sources)
    return {"path":str(output_path), "width":out_width, "height":out_height,
            "source_width":width, "source_height":height, "channels":channels,
            "analysis":{"background":round(quality["background"], 3),
                        "noise":round(quality["noise"], 3),
                        "saturation_fraction":round(quality["saturation_fraction"], 6),
                        "usable":quality["usable"], "sources":len(sources),
                        "trail_candidates":trails}}

def sample_fits(path, max_width=720, max_height=720):
    """Read a display-sized, vertically oriented sample of a planar FITS."""
    info = inspect_fits(path)
    width, height, channels = info["width"], info["height"], info["channels"]
    scale = max(width / max_width, height / max_height, 1)
    out_width, out_height = max(1, round(width / scale)), max(1, round(height / scale))
    bitpix = info["bitpix"]
    formats = {8:(">B",1), 16:(">h",2), 32:(">i",4), -32:(">f",4), -64:(">d",8)}
    fmt, size = formats[bitpix]
    bscale, bzero = float(info["header"].get("BSCALE", 1)), float(info["header"].get("BZERO", 0))
    planes = [[] for _ in range(channels)]
    with Path(path).open("rb") as source:
        for out_y in range(out_height):
            source_y = min(height - 1, int((out_height - 1 - out_y) * scale))
            for out_x in range(out_width):
                source_x = min(width - 1, int(out_x * scale))
                pixel = source_y * width + source_x
                for channel in range(channels):
                    offset = info["data_offset"] + (channel * width * height + pixel) * size
                    source.seek(offset)
                    value = struct.unpack(fmt, source.read(size))[0] * bscale + bzero
                    planes[channel].append(float(value))
    return {"info":info, "width":out_width, "height":out_height,
            "scale":scale, "planes":planes}

def aperture_photometry_rgb(path, ra, dec, aperture_radius=6,
                            annulus_inner=10, annulus_outer=15):
    """Measure uncalibrated green-channel aperture photometry at a sky position."""
    info=inspect_fits(path)
    if info["channels"]!=3: raise ValueError("green-channel photometry requires an RGB FITS")
    if not 1<=aperture_radius<annulus_inner<annulus_outer<=50:
        raise ValueError("invalid aperture or annulus radii")
    x,y=sky_to_pixel(info["header"],ra,dec)
    width,height=info["width"],info["height"]
    margin=annulus_outer+1
    if x<margin or y<margin or x>=width-margin or y>=height-margin:
        raise ValueError("photometry aperture falls outside the FITS image")
    formats={8:(">B",1),16:(">h",2),32:(">i",4),-32:(">f",4),-64:(">d",8)}
    fmt,size=formats[info["bitpix"]]
    scale=float(info["header"].get("BSCALE",1)); zero=float(info["header"].get("BZERO",0))
    aperture,sky=[],[]
    xmin,xmax=math.floor(x-annulus_outer),math.ceil(x+annulus_outer)
    ymin,ymax=math.floor(y-annulus_outer),math.ceil(y+annulus_outer)
    plane_offset=width*height*size
    with Path(path).open("rb") as source:
        for py in range(ymin,ymax+1):
            for px in range(xmin,xmax+1):
                radius=math.hypot(px-x,py-y)
                if radius>annulus_outer or aperture_radius<radius<annulus_inner: continue
                offset=info["data_offset"]+plane_offset+(py*width+px)*size
                source.seek(offset); raw=source.read(size)
                if len(raw)!=size: raise ValueError("truncated FITS pixel data")
                value=struct.unpack(fmt,raw)[0]*scale+zero
                if radius<=aperture_radius: aperture.append(float(value))
                elif radius>=annulus_inner: sky.append(float(value))
    if not aperture or len(sky)<20: raise ValueError("insufficient photometry pixels")
    background=statistics.median(sky)
    mad=statistics.median(abs(value-background) for value in sky)
    noise=max(1e-9,1.4826*mad)
    flux=sum(value-background for value in aperture)
    if flux<=0: raise ValueError("background-subtracted aperture flux is not positive")
    exptime=max(1e-9,float(info["header"].get("EXPTIME",info["header"].get("EXPOSURE",1))))
    snr=flux/math.sqrt(max(flux,0)+len(aperture)*noise*noise)
    return {"channel":"green","x":round(x,3),"y":round(y,3),
            "aperture_radius":aperture_radius,"annulus_inner":annulus_inner,
            "annulus_outer":annulus_outer,"background":round(background,4),
            "background_noise":round(noise,4),"net_flux":round(flux,4),
            "snr":round(snr,3),"instrumental_magnitude":round(-2.5*math.log10(flux/exptime),5),
            "exposure_seconds":exptime,"calibrated":False}

def limiting_magnitude_rgb(path, ra, dec, zero_point, sigma=5,
                           aperture_radius=6, annulus_inner=10, annulus_outer=15):
    """Estimate a green-channel point-source limit from local background noise."""
    if not 3<=sigma<=10: raise ValueError("limiting magnitude sigma must be 3 to 10")
    info=inspect_fits(path)
    if info["channels"]!=3: raise ValueError("green-channel limiting magnitude requires an RGB FITS")
    x,y=sky_to_pixel(info["header"],ra,dec); width,height=info["width"],info["height"]
    if x<annulus_outer+1 or y<annulus_outer+1 or x>=width-annulus_outer-1 or y>=height-annulus_outer-1:
        raise ValueError("limiting magnitude aperture falls outside the FITS image")
    formats={8:(">B",1),16:(">h",2),32:(">i",4),-32:(">f",4),-64:(">d",8)}
    fmt,size=formats[info["bitpix"]]; scale=float(info["header"].get("BSCALE",1))
    zero=float(info["header"].get("BZERO",0)); sky=[]; aperture_pixels=0
    plane_offset=width*height*size
    with Path(path).open("rb") as source:
        for py in range(math.floor(y-annulus_outer),math.ceil(y+annulus_outer)+1):
            for px in range(math.floor(x-annulus_outer),math.ceil(x+annulus_outer)+1):
                radius=math.hypot(px-x,py-y)
                if radius<=aperture_radius: aperture_pixels+=1
                if not annulus_inner<=radius<=annulus_outer: continue
                offset=info["data_offset"]+plane_offset+(py*width+px)*size
                source.seek(offset); raw=source.read(size)
                if len(raw)!=size: raise ValueError("truncated FITS pixel data")
                sky.append(struct.unpack(fmt,raw)[0]*scale+zero)
    if len(sky)<20 or not aperture_pixels: raise ValueError("insufficient limiting magnitude pixels")
    background=statistics.median(sky)
    noise=max(1e-9,1.4826*statistics.median(abs(value-background) for value in sky))
    flux_limit=sigma*noise*math.sqrt(aperture_pixels)
    exptime=max(1e-9,float(info["header"].get("EXPTIME",info["header"].get("EXPOSURE",1))))
    magnitude=-2.5*math.log10(flux_limit/exptime)+float(zero_point)
    return {"channel":"green","sigma":sigma,"x":round(x,3),"y":round(y,3),
            "background":round(background,4),"background_noise":round(noise,4),
            "aperture_pixels":aperture_pixels,"flux_limit":round(flux_limit,4),
            "zero_point":round(float(zero_point),5),"exposure_seconds":exptime,
            "limiting_magnitude":round(magnitude,5)}

def _percentiles(values, low_fraction, high_fraction):
    ordered = sorted(values)
    last = len(ordered) - 1
    return ordered[int(last * low_fraction)], ordered[int(last * high_fraction)]

def _write_rgb_png(output_path, width, height, planes):
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        start = y * width
        for x in range(width):
            index = start + x
            rows.extend((planes[0][index], planes[1][index], planes[2][index]))
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    png = (b"\x89PNG\r\n\x1a\n" +
           chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
           chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b""))
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    Path(output_path).write_bytes(png)

def render_fits_difference(science_path, reference_path, output_path,
                           max_width=720, max_height=720):
    """WCS-align two Seestar FITS samples and render a signed difference PNG."""
    science = sample_fits(science_path, max_width, max_height)
    reference = sample_fits(reference_path, max_width, max_height)
    if (science["info"]["width"], science["info"]["height"]) != (
            reference["info"]["width"], reference["info"]["height"]):
        raise ValueError("science and reference FITS dimensions differ")
    if (science["width"], science["height"]) != (reference["width"], reference["height"]):
        raise ValueError("science and reference samples differ")
    sh, rh = science["info"]["header"], reference["info"]["header"]
    required = ("CRPIX1", "CRPIX2", "CRVAL1", "CRVAL2", "CD1_1", "CD1_2", "CD2_1", "CD2_2")
    if any(sh.get(key) is None or rh.get(key) is None for key in required):
        raise ValueError("both FITS images require linear WCS headers")
    mean_dec = math.radians((sh["CRVAL2"] + rh["CRVAL2"]) / 2)
    delta_ra = (sh["CRVAL1"] - rh["CRVAL1"] + 180) % 360 - 180
    center_separation = math.hypot(
        delta_ra * math.cos(mean_dec),
        sh["CRVAL2"] - rh["CRVAL2"])
    pixel_scale_x = math.hypot(sh["CD1_1"], sh["CD2_1"])
    pixel_scale_y = math.hypot(sh["CD1_2"], sh["CD2_2"])
    field_diagonal = math.hypot(science["info"]["width"] * pixel_scale_x,
                                science["info"]["height"] * pixel_scale_y)
    if center_separation > field_diagonal:
        raise ValueError(
            f"FITS fields do not overlap (center separation {center_separation:.2f} deg)")
    # Same-camera Seestar stacks have matching scale/rotation; CRPIX plus the
    # small CRVAL delta gives the display-grid translation.
    det = rh["CD1_1"] * rh["CD2_2"] - rh["CD1_2"] * rh["CD2_1"]
    world_x = delta_ra
    world_y = sh["CRVAL2"] - rh["CRVAL2"]
    ref_dx = (rh["CD2_2"] * world_x - rh["CD1_2"] * world_y) / det
    ref_dy = (-rh["CD2_1"] * world_x + rh["CD1_1"] * world_y) / det
    full_dx = rh["CRPIX1"] + ref_dx - sh["CRPIX1"]
    full_dy = rh["CRPIX2"] + ref_dy - sh["CRPIX2"]
    width, height = science["width"], science["height"]
    science_planes = science["planes"] if len(science["planes"]) == 3 else science["planes"] * 3
    reference_planes = reference["planes"] if len(reference["planes"]) == 3 else reference["planes"] * 3
    channel_diffs, valid = [[] for _ in range(3)], []
    for y in range(height):
        for x in range(width):
            science_x = x * science["scale"] + 1
            science_y = (height - 1 - y) * science["scale"] + 1
            science_dx = science_x - sh["CRPIX1"]
            science_dy = science_y - sh["CRPIX2"]
            local_world_x = (delta_ra + sh["CD1_1"] * science_dx +
                             sh["CD1_2"] * science_dy)
            local_world_y = (sh["CRVAL2"] - rh["CRVAL2"] +
                             sh["CD2_1"] * science_dx + sh["CD2_2"] * science_dy)
            reference_dx = (rh["CD2_2"] * local_world_x -
                            rh["CD1_2"] * local_world_y) / det
            reference_dy = (-rh["CD2_1"] * local_world_x +
                            rh["CD1_1"] * local_world_y) / det
            reference_x = reference_dx + rh["CRPIX1"]
            reference_y = reference_dy + rh["CRPIX2"]
            rx = (reference_x - 1) / reference["scale"]
            ry = height - 1 - (reference_y - 1) / reference["scale"]
            x0, y0 = math.floor(rx), math.floor(ry)
            x1, y1 = x0 + 1, y0 + 1
            ok = 0 <= x0 and x1 < width and 0 <= y0 and y1 < height
            valid.append(ok)
            for channel in range(3):
                if ok:
                    fx, fy = rx - x0, ry - y0
                    plane = reference_planes[channel]
                    top = plane[y0 * width + x0] * (1 - fx) + plane[y0 * width + x1] * fx
                    bottom = plane[y1 * width + x0] * (1 - fx) + plane[y1 * width + x1] * fx
                    reference_value = top * (1 - fy) + bottom * fy
                    value = science_planes[channel][y * width + x] - reference_value
                else:
                    value = 0
                channel_diffs[channel].append(value)
    # Remove per-channel sky offsets, then use a symmetric robust stretch.
    centered = []
    for plane in channel_diffs:
        background = statistics.median(v for v, ok in zip(plane, valid) if ok)
        centered.append([v - background if ok else 0 for v, ok in zip(plane, valid)])
    luminance = [sum(plane[i] for plane in centered) / 3 for i in range(width * height)]
    valid_abs = sorted(abs(v) for v, ok in zip(luminance, valid) if ok)
    stretch = max(1e-9, valid_abs[int((len(valid_abs) - 1) * .995)])
    red = bytes(min(255, round(max(0, v) / stretch * 255)) for v in luminance)
    blue = bytes(min(255, round(max(0, -v) / stretch * 255)) for v in luminance)
    green = bytes(min(255, round(abs(v) / stretch * 110)) for v in luminance)
    _write_rgb_png(output_path, width, height, (red, green, blue))
    rows = [luminance[y * width:(y + 1) * width] for y in range(height)]
    components = classify_residuals(rows, sigma=8)
    point_sources = [item for item in components
                     if item["classification"] == "point_source"]
    for source in point_sources:
        full_x = source["x"] * science["scale"] + 1
        full_y = (height - 1 - source["y"]) * science["scale"] + 1
        delta_x, delta_y = full_x - sh["CRPIX1"], full_y - sh["CRPIX2"]
        source["ra"] = round(sh["CRVAL1"] + sh["CD1_1"] * delta_x +
                             sh["CD1_2"] * delta_y, 7)
        source["dec"] = round(sh["CRVAL2"] + sh["CD2_1"] * delta_x +
                              sh["CD2_2"] * delta_y, 7)
    reference_luminance = [sum(plane[index] for plane in reference_planes) / 3
                           for index in range(width * height)]
    reference_rows = [reference_luminance[y * width:(y + 1) * width]
                      for y in range(height)]
    reference_sources = detect_sources(reference_rows, sigma=6, max_sources=500)
    for source in reference_sources:
        full_x = source["x"] * reference["scale"] + 1
        full_y = (height - 1 - source["y"]) * reference["scale"] + 1
        px, py = full_x - rh["CRPIX1"], full_y - rh["CRPIX2"]
        source["ra"] = rh["CRVAL1"] + rh["CD1_1"] * px + rh["CD1_2"] * py
        source["dec"] = rh["CRVAL2"] + rh["CD2_1"] * px + rh["CD2_2"] * py
    unmatched = []
    for source in point_sources:
        distances = []
        for known in reference_sources:
            dec = math.radians((source["dec"] + known["dec"]) / 2)
            dra = ((source["ra"] - known["ra"] + 180) % 360 - 180) * math.cos(dec)
            distances.append(math.hypot(dra, source["dec"] - known["dec"]) * 3600)
        nearest = min(distances, default=float("inf"))
        source["reference_distance_arcsec"] = round(nearest, 2)
        if nearest <= 15:
            source["classification"] = "reference_source_residual"
        else:
            unmatched.append(source)
    summary = {}
    for component in components:
        kind = component["classification"]
        summary[kind] = summary.get(kind, 0) + 1
    point_sources = unmatched
    stack_count = int(sh.get("STACKCNT", 1))
    review_eligible = stack_count >= 3
    candidates = point_sources if review_eligible else []
    return {"path":str(output_path), "width":width, "height":height,
            "offset_x":round(full_dx, 3), "offset_y":round(full_dy, 3),
            "center_separation_deg":round(center_separation, 5),
            "valid_fraction":round(sum(valid) / len(valid), 4),
            "residual_noise":round(frame_quality(rows)["noise"], 3),
            "stack_count":stack_count, "review_eligible":review_eligible,
            "point_residuals":len(point_sources), "candidates":len(candidates),
            "classification_counts":summary, "sources":point_sources[:100],
            "eligible_sources":candidates[:100],
            "residuals":components[:100]}

def associate_sky_residuals(observations, tolerance_arcsec=8, min_observations=2):
    """Associate point residuals from independent captures in sky coordinates."""
    tracks = []
    for observation in observations:
        capture_id = observation["capture_id"]
        for source in observation.get("sources", []):
            if source.get("ra") is None or source.get("dec") is None: continue
            best = None
            for track in tracks:
                if capture_id in track["capture_ids"]: continue
                dec = math.radians((track["dec"] + source["dec"]) / 2)
                dra = (track["ra"] - source["ra"]) * math.cos(dec)
                distance = math.hypot(dra, track["dec"] - source["dec"]) * 3600
                if distance <= tolerance_arcsec and (best is None or distance < best[0]):
                    best = (distance, track)
            if best:
                track = best[1]
                track["detections"].append({**source, "capture_id":capture_id})
                track["capture_ids"].append(capture_id)
                track["ra"] = statistics.mean(item["ra"] for item in track["detections"])
                track["dec"] = statistics.mean(item["dec"] for item in track["detections"])
            else:
                tracks.append({"ra":source["ra"], "dec":source["dec"],
                               "capture_ids":[capture_id],
                               "detections":[{**source, "capture_id":capture_id}]})
    for track in tracks:
        track["observations"] = len(track["capture_ids"])
        track["persistent"] = track["observations"] >= min_observations
        track["ra"] = round(track["ra"], 7); track["dec"] = round(track["dec"], 7)
        track["max_snr"] = max(item.get("snr", 0) for item in track["detections"])
    return sorted(tracks, key=lambda item:(item["persistent"], item["observations"],
                                           item["max_snr"]), reverse=True)

def classify_residuals(difference, sigma=8.0, max_components=1000):
    """Classify connected difference residuals by polarity and morphology."""
    quality = frame_quality(difference)
    background, noise = quality["background"], quality["noise"]
    height, width = len(difference), len(difference[0])
    components = []
    for polarity in (1, -1):
        active = {(x, y) for y, row in enumerate(difference) for x, value in enumerate(row)
                  if polarity * (value - background) >= sigma * noise}
        while active and len(components) < max_components:
            seed = active.pop()
            stack, pixels = [seed], [seed]
            while stack:
                x, y = stack.pop()
                for yy in range(max(0, y - 1), min(height, y + 2)):
                    for xx in range(max(0, x - 1), min(width, x + 2)):
                        point = (xx, yy)
                        if point in active:
                            active.remove(point); stack.append(point); pixels.append(point)
            weights = [max(noise, polarity * (difference[y][x] - background))
                       for x, y in pixels]
            flux = sum(weights)
            cx = sum(x * weight for (x, _), weight in zip(pixels, weights)) / flux
            cy = sum(y * weight for (_, y), weight in zip(pixels, weights)) / flux
            var_x = sum((x - cx) ** 2 * weight for (x, _), weight in zip(pixels, weights)) / flux
            var_y = sum((y - cy) ** 2 * weight for (_, y), weight in zip(pixels, weights)) / flux
            cov = sum((x - cx) * (y - cy) * weight
                      for (x, y), weight in zip(pixels, weights)) / flux
            variance = (var_x + var_y) / 2
            root = math.sqrt(max(0, ((var_x - var_y) / 2) ** 2 + cov ** 2))
            major, minor = variance + root, max(variance - root, .04)
            elongation = math.sqrt(max(major, 0) / minor)
            xs, ys = [p[0] for p in pixels], [p[1] for p in pixels]
            length = max(max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)
            area = len(pixels)
            if area == 1:
                classification = "single_pixel"
            elif elongation >= 3.5 and length >= 6:
                classification = "linear_artifact"
            elif area <= 45 and elongation < 2.8 and length <= 9:
                classification = "point_source"
            else:
                classification = "extended_residual"
            components.append({
                "x":round(cx, 3), "y":round(cy, 3), "polarity":polarity,
                "area":area, "length":length, "elongation":round(elongation, 2),
                "snr":round(max(weights) / noise, 2),
                "classification":classification})
    # Adjacent positive/negative blobs are the characteristic dipoles left by
    # sub-pixel star-registration errors, not new astronomical sources.
    positives = [c for c in components if c["polarity"] == 1]
    negatives = [c for c in components if c["polarity"] == -1]
    for positive in positives:
        matches = [(math.hypot(positive["x"] - negative["x"],
                              positive["y"] - negative["y"]), negative)
                   for negative in negatives]
        if matches:
            distance, negative = min(matches, key=lambda item:item[0])
            if distance <= 4 and .2 <= positive["area"] / negative["area"] <= 5:
                positive["classification"] = "subtraction_residual"
                negative["classification"] = "subtraction_residual"
    order = {"point_source":0, "linear_artifact":1, "subtraction_residual":2,
             "extended_residual":3, "single_pixel":4}
    return sorted(components, key=lambda item:(order[item["classification"]],
                                               -item["snr"], -item["area"]))

def frame_quality(pixels):
    flat = [float(v) for row in pixels for v in row if math.isfinite(v)]
    if not flat: raise ValueError("image has no finite pixels")
    background = statistics.median(flat)
    mad = statistics.median(abs(v - background) for v in flat)
    noise = max(1e-9, 1.4826 * mad)
    peak = max(flat)
    saturation = sum(v >= peak * .999 for v in flat) / len(flat) if peak > background else 0
    return {"background":background, "noise":noise, "peak":peak,
            "saturation_fraction":saturation, "usable":saturation < .02}

def subtract(science, reference):
    if len(science) != len(reference) or any(len(a) != len(b) for a,b in zip(science,reference)):
        raise ValueError("science and reference dimensions differ")
    return [[float(a)-float(b) for a,b in zip(sa,ra)] for sa,ra in zip(science,reference)]

def detect_sources(difference, sigma=5.0, max_sources=100):
    quality = frame_quality(difference); threshold = quality["background"] + sigma * quality["noise"]
    height, width = len(difference), len(difference[0])
    found = []
    for y in range(1, height - 1):
        for x in range(1, width - 1):
            value = difference[y][x]
            neighbors = [difference[yy][xx] for yy in range(y-1,y+2) for xx in range(x-1,x+2) if (xx,yy)!=(x,y)]
            if value <= threshold or value < max(neighbors): continue
            samples = [(xx,yy,max(0.0,difference[yy][xx]-quality["background"])) for yy in range(y-1,y+2) for xx in range(x-1,x+2)]
            flux = sum(v for _,_,v in samples)
            if flux <= 0: continue
            cx = sum(xx*v for xx,_,v in samples)/flux; cy = sum(yy*v for _,yy,v in samples)/flux
            var_x = sum((xx-cx)**2*v for xx,_,v in samples)/flux
            var_y = sum((yy-cy)**2*v for _,yy,v in samples)/flux
            cov = sum((xx-cx)*(yy-cy)*v for xx,yy,v in samples)/flux
            variance = (var_x + var_y) / 2
            root = math.sqrt(max(0, ((var_x-var_y)/2)**2 + cov**2))
            major, minor = variance + root, max(variance - root, 1e-9)
            elongation = math.sqrt(max(major, 0) / minor)
            snr = flux/(quality["noise"]*math.sqrt(9))
            fwhm = 2.355*math.sqrt(max(variance,0))
            score = round(min(100, 35 + min(45,snr*2) + max(0,20-abs(fwhm-2)*10)))
            found.append({"x":round(cx,3), "y":round(cy,3), "flux":round(flux,3),
                          "snr":round(snr,2), "fwhm":round(fwhm,2),
                          "elongation":round(elongation,2), "score":score})
    return sorted(found,key=lambda s:s["score"],reverse=True)[:max_sources]

def analyze_pair(science, reference, sigma=5.0):
    return {"science_quality":frame_quality(science),
            "reference_quality":frame_quality(reference),
            "sources":detect_sources(subtract(science,reference),sigma)}

def associate_sources(frames, tolerance=1.5, min_frames=3):
    """Associate detections by position and classify persistent/moving artifacts."""
    tracks = []
    for frame_index, sources in enumerate(frames):
        used = set()
        for track in tracks:
            last = track["detections"][-1]
            choices = [(math.hypot(s["x"]-last["x"],s["y"]-last["y"]),i,s)
                       for i,s in enumerate(sources) if i not in used]
            if choices:
                distance,index,source = min(choices,key=lambda item:item[0])
                if distance <= tolerance:
                    track["detections"].append({**source,"frame":frame_index}); used.add(index)
        for index,source in enumerate(sources):
            if index not in used: tracks.append({"detections":[{**source,"frame":frame_index}]})
    total_frames = max(1,len(frames)); results = []
    for track in tracks:
        detections = track["detections"]
        persistence = len(detections)/total_frames
        motion = math.hypot(detections[-1]["x"]-detections[0]["x"],detections[-1]["y"]-detections[0]["y"])
        fwhm = statistics.median(d.get("fwhm",0) for d in detections)
        elongation = statistics.median(d.get("elongation",1) for d in detections)
        if len(detections) < min_frames or persistence < .5: classification = "single_frame"
        elif fwhm < .65 and motion < .35: classification = "hot_pixel"
        elif elongation > 2.5: classification = "linear_artifact"
        elif motion > tolerance: classification = "moving_object"
        else: classification = "persistent_point_source"
        results.append({"classification":classification, "accepted":classification=="persistent_point_source",
                        "frames_seen":len(detections), "total_frames":total_frames,
                        "persistence":round(persistence,3), "motion_pixels":round(motion,3),
                        "median_fwhm":round(fwhm,3), "median_elongation":round(elongation,3),
                        "representative":max(detections,key=lambda d:d.get("score",0))})
    return sorted(results,key=lambda t:(t["accepted"],t["persistence"],t["representative"].get("score",0)),reverse=True)
