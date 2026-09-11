import math

def angular_distance_arcsec(ra1, dec1, ra2, dec2):
    ra1,dec1,ra2,dec2 = map(math.radians,(ra1,dec1,ra2,dec2))
    value = math.sin(dec1)*math.sin(dec2)+math.cos(dec1)*math.cos(dec2)*math.cos(ra1-ra2)
    return math.degrees(math.acos(max(-1,min(1,value))))*3600

class Catalog:
    ALLOWED_KINDS = {"variable_star","minor_planet","known_transient","artifact","reference_star"}
    def __init__(self, store): self.store = store

    def add(self, value):
        try:
            name, kind = str(value["name"]).strip(), str(value["kind"])
            ra,dec = float(value["ra"]),float(value["dec"])
            radius = float(value.get("match_radius_arcsec",30))
        except (KeyError,TypeError,ValueError) as exc: raise ValueError("既知天体データが不正です") from exc
        if not name or len(name)>120 or kind not in self.ALLOWED_KINDS: raise ValueError("天体名または種別が不正です")
        if not 0<=ra<360 or not -90<=dec<=90 or not .1<=radius<=3600: raise ValueError("座標または照合半径が不正です")
        magnitude,error,band=None,None,None
        if kind=="reference_star":
            try: magnitude=float(value["catalog_magnitude"])
            except (KeyError,TypeError,ValueError) as exc: raise ValueError("比較星にはカタログ等級が必要です") from exc
            band=str(value.get("photometric_band","")).strip().upper()
            if not -5<=magnitude<=30 or not band or len(band)>20:
                raise ValueError("比較星の等級または測光バンドが不正です")
            raw_error=value.get("catalog_magnitude_error")
            if raw_error not in (None,""):
                try: error=float(raw_error)
                except (TypeError,ValueError) as exc: raise ValueError("比較星の等級誤差が不正です") from exc
                if not 0<=error<=2: raise ValueError("比較星の等級誤差が不正です")
        return self.store.execute("""INSERT INTO known_objects
            (name,kind,ra,dec,match_radius_arcsec,source,catalog_magnitude,
             catalog_magnitude_error,photometric_band)
            VALUES(?,?,?,?,?,?,?,?,?)""",(name,kind,ra,dec,radius,
            str(value.get("source","local"))[:120],magnitude,error,band))

    def upsert(self, value):
        source, name, kind = str(value.get("source","local"))[:120], str(value.get("name","")).strip(), str(value.get("kind",""))
        existing = self.store.all("SELECT id FROM known_objects WHERE name=? AND kind=? AND source=?",(name,kind,source))
        if not existing: return self.add(value)
        validated = dict(value); validated["source"] = source
        # Reuse validation without creating a row, then update the existing cache entry.
        try:
            ra,dec,radius = float(validated["ra"]),float(validated["dec"]),float(validated.get("match_radius_arcsec",30))
        except (KeyError,TypeError,ValueError) as exc: raise ValueError("既知天体データが不正です") from exc
        if kind not in self.ALLOWED_KINDS or not 0<=ra<360 or not -90<=dec<=90 or not .1<=radius<=3600: raise ValueError("座標または照合半径が不正です")
        magnitude=value.get("catalog_magnitude"); error=value.get("catalog_magnitude_error")
        band=value.get("photometric_band")
        if kind=="reference_star":
            try: magnitude=float(magnitude)
            except (TypeError,ValueError) as exc: raise ValueError("比較星にはカタログ等級が必要です") from exc
            band=str(band or "").strip().upper()
            if not -5<=magnitude<=30 or not band or len(band)>20:
                raise ValueError("比較星の等級または測光バンドが不正です")
            if error not in (None,""):
                try: error=float(error)
                except (TypeError,ValueError) as exc: raise ValueError("比較星の等級誤差が不正です") from exc
                if not 0<=error<=2: raise ValueError("比較星の等級誤差が不正です")
            else: error=None
        self.store.execute("""UPDATE known_objects SET ra=?,dec=?,match_radius_arcsec=?,
            catalog_magnitude=?,catalog_magnitude_error=?,photometric_band=? WHERE id=?""",
            (ra,dec,radius,magnitude,error,band,existing[0]["id"]))
        return existing[0]["id"]

    def reference_stars(self):
        return self.store.all("""SELECT * FROM known_objects
            WHERE kind='reference_star' AND catalog_magnitude IS NOT NULL
            ORDER BY id""")

    def match(self, ra, dec, limit=5):
        # Declination prefilter keeps this usable for a moderate local cache without extensions.
        rows = self.store.all("SELECT * FROM known_objects WHERE dec BETWEEN ? AND ?",(dec-1,dec+1))
        matches=[]
        for row in rows:
            distance=angular_distance_arcsec(ra,dec,row["ra"],row["dec"])
            if distance<=row["match_radius_arcsec"]:
                row["distance_arcsec"]=round(distance,3); matches.append(row)
        return sorted(matches,key=lambda row:row["distance_arcsec"])[:limit]
