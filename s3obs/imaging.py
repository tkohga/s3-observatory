"""Small, dependency-free FITS and transient-detection core.

It intentionally supports the simple two-dimensional primary images produced by
many capture tools. Compressed and multi-extension FITS should be normalized by
a dedicated worker before entering this boundary.
"""
import math
import statistics
import struct
from pathlib import Path

FITS_BLOCK = 2880

def _value(text):
    raw = text.split("/", 1)[0].strip()
    if raw.startswith("'"): return raw.strip("' ")
    if raw in {"T", "F"}: return raw == "T"
    try: return float(raw.replace("D", "E")) if any(c in raw for c in ".ED") else int(raw)
    except ValueError: return raw

def read_fits(path, max_pixels=40_000_000):
    data = Path(path).read_bytes()
    header, end = {}, None
    for offset in range(0, min(len(data), FITS_BLOCK * 128), 80):
        card = data[offset:offset + 80].decode("ascii", "replace")
        key = card[:8].strip()
        if key == "END": end = offset + 80; break
        if len(card) > 9 and card[8] == "=": header[key] = _value(card[10:])
    if end is None: raise ValueError("FITS header has no END card")
    if header.get("SIMPLE") is not True: raise ValueError("not a SIMPLE primary FITS image")
    if header.get("NAXIS") != 2: raise ValueError("only two-dimensional primary FITS images are supported")
    width, height = int(header.get("NAXIS1", 0)), int(header.get("NAXIS2", 0))
    if width <= 0 or height <= 0 or width * height > max_pixels: raise ValueError("invalid or oversized FITS dimensions")
    formats = {8:(">B",1), 16:(">h",2), 32:(">i",4), -32:(">f",4), -64:(">d",8)}
    bitpix = int(header.get("BITPIX", 0))
    if bitpix not in formats: raise ValueError(f"unsupported BITPIX: {bitpix}")
    fmt, size = formats[bitpix]; start = math.ceil(end / FITS_BLOCK) * FITS_BLOCK
    expected = width * height * size
    if len(data) < start + expected: raise ValueError("truncated FITS pixel data")
    scale, zero = float(header.get("BSCALE", 1)), float(header.get("BZERO", 0))
    values = [v[0] * scale + zero for v in struct.iter_unpack(fmt, data[start:start + expected])]
    return {"header":header, "width":width, "height":height,
            "pixels":[values[y * width:(y + 1) * width] for y in range(height)]}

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
