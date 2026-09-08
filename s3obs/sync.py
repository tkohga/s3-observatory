import json
import os
import csv
import io
import math
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from .catalog import Catalog

def utcnow(): return datetime.now(timezone.utc).isoformat(timespec="seconds")

def parse_angle(value,is_ra=False):
    text=str(value).strip()
    if ":" not in text: return float(text)
    sign=-1 if text.startswith("-") else 1; parts=text.lstrip("+-").split(":")
    angle=float(parts[0])+float(parts[1])/60+float(parts[2])/3600
    return (angle*15 if is_ra else sign*angle)

def tns_reply(payload, default):
    """Accept both the legacy {data:{reply:...}} and TNS2 {data:...} shapes."""
    data=payload.get("data",default) if isinstance(payload,dict) else default
    if isinstance(data,dict) and "reply" in data: return data["reply"]
    return data

def normalize_aux_items(value):
    items=[]
    if isinstance(value,dict):
        value=[{"id":key,"name":label} for key,label in value.items()]
    for item in value if isinstance(value,list) else []:
        if not isinstance(item,dict): continue
        item_id=item.get("id",item.get("value",item.get("key")))
        name=item.get("name",item.get("label",item.get("value")))
        if item_id is None or name is None: continue
        items.append({"id":str(item_id),"name":str(name)})
    return items

def find_aux_collection(data, aliases):
    if not isinstance(data,dict): return []
    lowered={str(key).lower():value for key,value in data.items()}
    for alias in aliases:
        if alias in lowered: return normalize_aux_items(lowered[alias])
    for value in data.values():
        found=find_aux_collection(value,aliases)
        if found: return found
    return []

class HttpClient:
    def request(self, url, fields=None, headers=None, max_bytes=5_000_000):
        data = urlencode(fields).encode() if fields is not None else None
        request = Request(url,data=data,headers=headers or {},method="POST" if data else "GET")
        with urlopen(request,timeout=25) as response:
            body=response.read(max_bytes+1)
            if len(body)>max_bytes: raise ValueError("catalog response is too large")
            return body

class CatalogSync:
    VSX_URL="https://www.aavso.org/vsx/index.php"
    TNS_URL="https://www.wis-tns.org/api/get"
    APASS_URL="https://vizier.cds.unistra.fr/viz-bin/asu-tsv"
    GAIA_URL="https://vizier.cds.unistra.fr/viz-bin/asu-tsv"
    def __init__(self,store,http=None): self.store,self.http=store,http or HttpClient()

    def status(self):
        credentials=(os.getenv("TNS_API_KEY"),os.getenv("TNS_BOT_ID"),os.getenv("TNS_BOT_NAME"))
        rows=self.store.all("""SELECT status,imported,error,started_at,finished_at
            FROM catalog_syncs WHERE source='tns' ORDER BY id DESC LIMIT 1""")
        return {
            "configured":all(credentials),
            "bot_name":credentials[2] if all(credentials) else None,
            "last_sync":rows[0] if rows else None,
            "submission_enabled":False,
        }

    def aux_values(self):
        api_key,bot_id,bot_name=(os.getenv("TNS_API_KEY"),os.getenv("TNS_BOT_ID"),os.getenv("TNS_BOT_NAME"))
        if not all((api_key,bot_id,bot_name)): raise ValueError("TNS_API_KEY / TNS_BOT_ID / TNS_BOT_NAME が必要です")
        marker=json.dumps({"tns_id":int(bot_id),"type":"bot","name":bot_name},separators=(",",":"))
        result=json.loads(self.http.request(self.TNS_URL+"/values",{"api_key":api_key},{"User-Agent":"tns_marker"+marker}))
        data=tns_reply(result,{})
        return {
            "filters":find_aux_collection(data,{"filters","filter"}),
            "flux_units":find_aux_collection(data,{"flux_units","flux units","fluxunits"}),
            "at_types":find_aux_collection(data,{"at_types","at type","at_type"}),
            "instruments":find_aux_collection(data,{"instruments","instrument"}),
            "telescopes":find_aux_collection(data,{"telescopes","telescope"}),
            "groups":find_aux_collection(data,{"groups","reporting_groups","reporting groups"}),
        }

    def run(self,source,ra,dec,radius_arcmin=15):
        ra,dec,radius_arcmin=float(ra),float(dec),float(radius_arcmin)
        if not 0<=ra<360 or not -90<=dec<=90 or not .1<=radius_arcmin<=120: raise ValueError("同期範囲が不正です")
        if source not in {"vsx","tns","apass","gaia"}: raise ValueError("未対応の同期元です")
        sync_id=self.store.execute("INSERT INTO catalog_syncs(source,status,started_at) VALUES(?,'running',?)",(source,utcnow()))
        try:
            if source=="vsx": imported=self._vsx(ra,dec,radius_arcmin)
            elif source=="tns": imported=self._tns(ra,dec,radius_arcmin)
            elif source=="apass": imported=self._apass(ra,dec,radius_arcmin)
            else: imported=self._gaia(ra,dec,radius_arcmin)
            self.store.execute("UPDATE catalog_syncs SET status='completed',finished_at=?,imported=? WHERE id=?",(utcnow(),imported,sync_id))
            return {"sync_id":sync_id,"source":source,"imported":imported}
        except Exception as exc:
            self.store.execute("UPDATE catalog_syncs SET status='failed',finished_at=?,error=? WHERE id=?",(utcnow(),str(exc)[:500],sync_id))
            raise

    def _vsx(self,ra,dec,radius_arcmin):
        query=urlencode({"view":"api.list","ra":ra,"dec":dec,"radius":radius_arcmin/60,"tomag":22,"format":"xml"})
        root=ElementTree.fromstring(self.http.request(self.VSX_URL+"?"+query))
        catalog=Catalog(self.store); imported=0
        for item in root.findall(".//VSXObject"):
            name=item.findtext("Name"); obj_ra=item.findtext("RA2000"); obj_dec=item.findtext("Declination2000")
            if not name or obj_ra is None or obj_dec is None: continue
            catalog.upsert({"name":name,"kind":"variable_star","ra":obj_ra,"dec":obj_dec,
                            "match_radius_arcsec":5,"source":"AAVSO VSX"}); imported+=1
        return imported

    def _apass(self,ra,dec,radius_arcmin):
        query=urlencode({"-source":"II/336/apass9","-c":f"{ra} {dec}",
            "-c.rm":radius_arcmin,"-out":"RAJ2000,DEJ2000,Vmag,e_Vmag,Bmag,e_Bmag",
            "-out.max":100,"-sort":"_r","Vmag":"10..16"})
        text=self.http.request(self.APASS_URL+"?"+query).decode("utf-8","replace")
        lines=[line for line in text.splitlines() if line and not line.startswith("#")]
        try: header_index=next(index for index,line in enumerate(lines) if line.startswith("RAJ2000\t"))
        except StopIteration as exc: raise ValueError("APASS応答に比較星テーブルがありません") from exc
        rows=csv.DictReader(io.StringIO("\n".join([lines[header_index]]+lines[header_index+3:])),delimiter="\t")
        catalog=Catalog(self.store); imported=0
        for row in rows:
            try:
                obj_ra,obj_dec=float(row["RAJ2000"]),float(row["DEJ2000"])
                vmag,error=float(row["Vmag"]),float(row["e_Vmag"])
                bmag=float(row["Bmag"])
            except (KeyError,TypeError,ValueError): continue
            color=bmag-vmag
            if not 0<error<=.1 or not .2<=color<=1.5: continue
            name=f"APASS J{obj_ra:.6f}{obj_dec:+.6f}"
            catalog.upsert({"name":name,"kind":"reference_star","ra":obj_ra,"dec":obj_dec,
                "match_radius_arcsec":3,"source":"APASS DR9 / CDS VizieR",
                "catalog_magnitude":vmag,"catalog_magnitude_error":error,
                "photometric_band":"V"})
            imported+=1
        return imported

    def _gaia(self,ra,dec,radius_arcmin):
        query=urlencode({"-source":"I/355/gaiadr3","-c":f"{ra} {dec}",
            "-c.rm":radius_arcmin,"-out":"Source,RA_ICRS,DE_ICRS,Gmag,BPmag,RPmag,e_Gmag",
            "-out.max":100,"-sort":"_r","Gmag":"10..16"})
        text=self.http.request(self.GAIA_URL+"?"+query).decode("utf-8","replace")
        lines=[line for line in text.splitlines() if line and not line.startswith("#")]
        try: header_index=next(index for index,line in enumerate(lines) if line.startswith("Source\t"))
        except StopIteration as exc: raise ValueError("Gaia応答に比較星テーブルがありません") from exc
        rows=csv.DictReader(io.StringIO("\n".join([lines[header_index]]+lines[header_index+3:])),delimiter="\t")
        catalog=Catalog(self.store); imported=0
        for row in rows:
            try:
                source_id=row["Source"].strip(); obj_ra=float(row["RA_ICRS"]); obj_dec=float(row["DE_ICRS"])
                gmag=float(row["Gmag"]); bp=float(row["BPmag"]); rp=float(row["RPmag"])
                g_error=float(row["e_Gmag"]); color=bp-rp
            except (KeyError,TypeError,ValueError): continue
            if not source_id or not -.5<color<5 or g_error>.05: continue
            g_minus_v=-.02704+.01424*color-.2156*color**2+.01426*color**3
            catalog.upsert({"name":f"Gaia DR3 {source_id}","kind":"reference_star",
                "ra":obj_ra,"dec":obj_dec,"match_radius_arcsec":3,
                "source":"Gaia DR3 transformed V (ESA EDR3 relation)",
                "catalog_magnitude":gmag-g_minus_v,
                "catalog_magnitude_error":math.hypot(g_error,.03017),"photometric_band":"V"})
            imported+=1
        return imported

    def _tns(self,ra,dec,radius_arcmin):
        api_key,bot_id,bot_name=(os.getenv("TNS_API_KEY"),os.getenv("TNS_BOT_ID"),os.getenv("TNS_BOT_NAME"))
        if not all((api_key,bot_id,bot_name)): raise ValueError("TNS_API_KEY / TNS_BOT_ID / TNS_BOT_NAME が必要です")
        marker=json.dumps({"tns_id":int(bot_id),"type":"bot","name":bot_name},separators=(",",":"))
        headers={"User-Agent":"tns_marker"+marker}
        search={"ra":str(ra),"dec":str(dec),"radius":str(radius_arcmin),"units":"arcmin"}
        result=json.loads(self.http.request(self.TNS_URL+"/search",{"api_key":api_key,"data":json.dumps(search)},headers))
        catalog=Catalog(self.store); imported=0
        rows=tns_reply(result,[])
        if not isinstance(rows,list): raise ValueError("TNS検索応答の形式を認識できません")
        for row in rows[:50]:
            if not isinstance(row,dict): continue
            objname=str(row.get("objname","")); name=str(row.get("prefix","")+objname)
            if not name: continue
            detail=json.loads(self.http.request(self.TNS_URL+"/object",{"api_key":api_key,"data":json.dumps({"objname":objname})},headers))
            reply=tns_reply(detail,{})
            if isinstance(reply,list): reply=reply[0] if reply and isinstance(reply[0],dict) else {}
            if not isinstance(reply,dict): continue
            if reply.get("ra") is None or reply.get("dec") is None: continue
            catalog.upsert({"name":name,"kind":"known_transient","ra":parse_angle(reply["ra"],True),
                            "dec":parse_angle(reply["dec"]),"match_radius_arcsec":5,"source":"IAU TNS"}); imported+=1
        return imported
