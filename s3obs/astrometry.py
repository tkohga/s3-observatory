import math

def pixel_to_sky(header, x, y):
    """Convert zero-based pixel coordinates using a standard two-axis TAN WCS."""
    required = ("CRPIX1","CRPIX2","CRVAL1","CRVAL2")
    if any(key not in header for key in required): raise ValueError("incomplete WCS header")
    dx, dy = x + 1 - float(header["CRPIX1"]), y + 1 - float(header["CRPIX2"])
    if "CD1_1" in header:
        cd11, cd12 = float(header["CD1_1"]), float(header.get("CD1_2",0))
        cd21, cd22 = float(header.get("CD2_1",0)), float(header["CD2_2"])
    else:
        if "CDELT1" not in header or "CDELT2" not in header: raise ValueError("WCS has no CD matrix or CDELT scale")
        angle = math.radians(float(header.get("CROTA2",0)))
        c1, c2 = float(header["CDELT1"]), float(header["CDELT2"])
        cd11, cd12 = c1*math.cos(angle), -c2*math.sin(angle)
        cd21, cd22 = c1*math.sin(angle), c2*math.cos(angle)
    xi, eta = math.radians(cd11*dx + cd12*dy), math.radians(cd21*dx + cd22*dy)
    ra0, dec0 = math.radians(float(header["CRVAL1"])), math.radians(float(header["CRVAL2"]))
    denom = math.cos(dec0) - eta*math.sin(dec0)
    ra = ra0 + math.atan2(xi, denom)
    dec = math.atan2(math.sin(dec0) + eta*math.cos(dec0), math.hypot(denom,xi))
    return math.degrees(ra) % 360, math.degrees(dec)

def sky_to_pixel(header, ra, dec):
    """Convert J2000 sky coordinates to zero-based pixels for a TAN WCS."""
    required=("CRPIX1","CRPIX2","CRVAL1","CRVAL2")
    if any(key not in header for key in required): raise ValueError("incomplete WCS header")
    ra0,dec0=math.radians(float(header["CRVAL1"])),math.radians(float(header["CRVAL2"]))
    ra,dec=math.radians(float(ra)),math.radians(float(dec))
    dra=(ra-ra0+math.pi)%(2*math.pi)-math.pi
    denom=math.sin(dec)*math.sin(dec0)+math.cos(dec)*math.cos(dec0)*math.cos(dra)
    if denom<=0: raise ValueError("sky coordinate is outside the TAN projection")
    xi=math.degrees(math.cos(dec)*math.sin(dra)/denom)
    eta=math.degrees((math.sin(dec)*math.cos(dec0)-math.cos(dec)*math.sin(dec0)*math.cos(dra))/denom)
    if "CD1_1" in header:
        cd11,cd12=float(header["CD1_1"]),float(header.get("CD1_2",0))
        cd21,cd22=float(header.get("CD2_1",0)),float(header["CD2_2"])
    else:
        if "CDELT1" not in header or "CDELT2" not in header: raise ValueError("WCS has no CD matrix or CDELT scale")
        angle=math.radians(float(header.get("CROTA2",0)))
        c1,c2=float(header["CDELT1"]),float(header["CDELT2"])
        cd11,cd12=c1*math.cos(angle),-c2*math.sin(angle)
        cd21,cd22=c1*math.sin(angle),c2*math.cos(angle)
    det=cd11*cd22-cd12*cd21
    if abs(det)<1e-15: raise ValueError("singular WCS matrix")
    dx=(cd22*xi-cd12*eta)/det; dy=(-cd21*xi+cd11*eta)/det
    return dx+float(header["CRPIX1"])-1,dy+float(header["CRPIX2"])-1
