"""Bangun file peta jalan bawaan VRP Studio dari data OpenStreetMap (.osm.pbf).

    python tools/bangun_peta.py java                     # unduh java-latest.osm.pbf dari Geofabrik lalu bangun
    python tools/bangun_peta.py java --pbf peta.osm.pbf  # pakai file .pbf yang sudah ada
    python tools/bangun_peta.py semua                    # semua pulau di REGIONS

Hasil: dist_peta/vrp_peta_<pulau>_<YYYYMMDD>.npz dan dist_peta/peta.json (daftar file + SHA-256 + ukuran,
ditempel ke halaman admin "Peta jalan" di portal lisensi).

Butuh (hanya di komputer pembangun, bukan di aplikasi): pip install osmium numpy scipy
RAM: Jawa ±6–10 GB. Lama: Jawa ±10–25 menit.

Isi file (.npz, numpy):
  lat, lon       float32[N]     titik simpang / ujung jalan (hanya komponen terhubung terbesar)
  indptr         int32[N+1]     graf berarah format CSR
  idx            int32[E]       simpul tujuan tiap sisi
  d              float32[E]     panjang sisi (meter)
  t              float32[E]     waktu tempuh sisi (detik) dari kecepatan jenis jalan / maxspeed
  tt             float32[E]     waktu tempuh TRUK (detik); 0 = sisi terlarang untuk truk (hgv=no, batas tinggi/lebar/
                                berat/panjang di bawah ukuran truk, living_street)
  gptr           int64[E+1]     titik bentuk jalan per sisi (untuk menggambar rute), di glat/glon
  glat, glon     float32[G]
  meta           json (str)     pulau, tanggal data, sumber, versi format
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

import numpy as np

FORMAT = 1
GEOFABRIK = "https://download.geofabrik.de/asia/indonesia"
REGIONS = {
    "java": "Jawa", "sumatra": "Sumatra", "nusa-tenggara": "Bali & Nusa Tenggara", "sulawesi": "Sulawesi",
    "kalimantan": "Kalimantan", "maluku": "Maluku", "papua": "Papua",
}

# Kecepatan bawaan (km/jam) mengikuti profil mobil OSRM (car.lua), supaya hasilnya dekat dengan OSRM.
SPEED = {
    "motorway": 90, "motorway_link": 45, "trunk": 85, "trunk_link": 40, "primary": 65, "primary_link": 30,
    "secondary": 55, "secondary_link": 25, "tertiary": 40, "tertiary_link": 20, "unclassified": 25,
    "residential": 25, "living_street": 10, "service": 15, "road": 20,
}
# Profil truk: truk sedang/besar (tinggi 4,0 m, lebar 2,5 m, panjang 12 m, berat 16 t), seperti profil truk VRP Studio
# sebelumnya (car.lua OSRM yang diubah). Kecepatan truk = min(kecepatan mobil, batas kelas jalan untuk truk).
TRUCK = {"height": 4.0, "width": 2.5, "length": 12.0, "weight": 16.0}
TRUCK_SPEED = {
    "motorway": 70, "motorway_link": 35, "trunk": 60, "trunk_link": 30, "primary": 50, "primary_link": 25,
    "secondary": 45, "secondary_link": 20, "tertiary": 35, "tertiary_link": 18, "unclassified": 20,
    "residential": 20, "service": 10, "road": 15,
}
NO_SERVICE = {"parking_aisle", "driveway", "drive-through", "emergency_access"}
NO_ACCESS = {"no", "private", "agricultural", "forestry", "delivery", "emergency"}
ONEWAY_IMPLIED = {"motorway", "motorway_link"}
SIMPLIFY_M = 8.0          # toleransi Douglas-Peucker titik bentuk (meter)
FERRY_KMH = 15.0          # kapal penyeberangan tanpa tag duration
FERRY_WAIT_S = 1800.0     # tambahan waktu antre/naik kapal per penyeberangan (detik)
MIN_COMPONENT = 100       # pulau/jaringan jalan terpisah dengan simpang sebanyak ini atau lebih ikut disimpan


def haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = p2 - p1, np.radians(lon2 - lon1)
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * 6371008.8 * np.arcsin(np.sqrt(np.minimum(a, 1.0)))


def _speed(tags) -> float | None:
    hw = tags.get("highway")
    if hw not in SPEED:
        return None
    if hw == "service" and tags.get("service") in NO_SERVICE:
        return None
    if tags.get("area") == "yes":
        return None
    for k in ("motor_vehicle", "motorcar", "vehicle", "access"):
        v = tags.get(k)
        if v is not None:
            if v in NO_ACCESS:
                return None
            break
    v = SPEED[hw]
    ms = tags.get("maxspeed")
    if ms:
        try:
            x = float(str(ms).split()[0].split(";")[0])
            if "mph" in str(ms):
                x *= 1.609
            if 5 <= x <= 140:
                v = min(v, x * 0.8) if hw in ("residential", "living_street", "service") else x * 0.8
        except ValueError:
            pass
    return v


def _duration_s(v) -> float | None:
    """Tag duration OSM ('1:30', '01:30:00', '45', 'PT1H30M') -> detik."""
    if not v:
        return None
    x = str(v).strip().upper()
    try:
        if x.startswith("PT"):
            import re
            h = re.search(r"(\d+(?:\.\d+)?)H", x)
            m = re.search(r"(\d+(?:\.\d+)?)M", x)
            sec = (float(h.group(1)) if h else 0) * 3600 + (float(m.group(1)) if m else 0) * 60
            return sec or None
        parts = [float(t) for t in x.split(":")]
        if len(parts) == 1:
            return parts[0] * 60
        sec = parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)
        return sec or None
    except ValueError:
        return None


def _ferry(tags) -> bool:
    """Lintasan kapal penyeberangan yang mengangkut mobil (seperti profil mobil OSRM)."""
    if tags.get("route") != "ferry":
        return False
    for k in ("motor_vehicle", "motorcar"):
        if tags.get(k) in ("no", "private"):
            return False
    return True


def _num(v) -> float | None:
    """'3.5', '3,5 m', '12 t', '4.2;3.8' -> angka pertama (m / t). None bila tidak terbaca."""
    if v is None:
        return None
    x = str(v).split(";")[0].strip().lower().replace(",", ".")
    for suf in ("m", "t", "ton", "tons"):
        if x.endswith(suf) and not x.endswith("mph"):
            x = x[: -len(suf)].strip()
    try:
        return float(x)
    except ValueError:
        return None


def _truck_speed(tags, car_speed: float) -> float:
    """Kecepatan truk (km/jam), atau 0 bila jalan ini terlarang untuk truk."""
    hw = tags.get("highway")
    if hw not in TRUCK_SPEED:
        return 0.0
    if tags.get("hgv") in ("no", "private") or tags.get("goods") == "no":
        return 0.0
    for key, lim in (("maxheight", TRUCK["height"]), ("maxwidth", TRUCK["width"]), ("maxlength", TRUCK["length"]),
                     ("maxweight", TRUCK["weight"]), ("maxweight:hgv", TRUCK["weight"])):
        v = _num(tags.get(key))
        if v is not None and v < lim:
            return 0.0
    v = min(car_speed, TRUCK_SPEED[hw])
    ms = _num(tags.get("maxspeed:hgv"))
    if ms and 5 <= ms <= 120:
        v = min(v, ms * 0.8)
    return float(v)


def _oneway(tags) -> int:
    o = tags.get("oneway")
    if o in ("yes", "1", "true"):
        return 1
    if o == "-1":
        return -1
    if o == "no":
        return 0
    if tags.get("junction") in ("roundabout", "circular") or tags.get("highway") in ONEWAY_IMPLIED:
        return 1
    return 0


def read_ways(pbf: Path):
    """Jalan yang bisa dilalui mobil: daftar (node_ids, lats, lons, kecepatan, arah)."""
    import osmium

    ways = []

    class H(osmium.SimpleHandler):
        def way(self, w):
            tags = w.tags
            ferry = _ferry(tags)
            sp = -1.0 if ferry else _speed(tags)
            if sp is None or len(w.nodes) < 2:
                return
            try:
                ids = [n.ref for n in w.nodes]
                la = [n.location.lat for n in w.nodes]
                lo = [n.location.lon for n in w.nodes]
            except osmium.InvalidLocationError:
                return
            if ferry:   # kecepatan dari durasi pelayaran bila ada; truk ikut kecuali hgv=no
                length = float(haversine_m(np.asarray(la[:-1]), np.asarray(lo[:-1]),
                                           np.asarray(la[1:]), np.asarray(lo[1:])).sum())
                dur = _duration_s(tags.get("duration"))
                sp = length / dur * 3.6 if dur and length > 0 else FERRY_KMH
                sp = min(max(sp, 3.0), 60.0)
                ways.append((ids, la, lo, -sp, 0, 0.0 if tags.get("hgv") == "no" else -sp))
                return
            ways.append((ids, la, lo, sp, _oneway(tags), _truck_speed(tags, sp)))

    H().apply_file(str(pbf), locations=True, idx="flex_mem")
    return ways


def _dp(lat: np.ndarray, lon: np.ndarray, tol_m: float) -> np.ndarray:
    """Indeks titik yang dipertahankan (Douglas-Peucker, proyeksi lokal)."""
    n = len(lat)
    if n <= 2:
        return np.arange(n)
    k = math.cos(math.radians(float(lat[0])))
    x = (lon - lon[0]) * 111320.0 * k
    y = (lat - lat[0]) * 110540.0
    keep = np.zeros(n, bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        dx, dy = x[b] - x[a], y[b] - y[a]
        seg = math.hypot(dx, dy) or 1e-9
        px, py = x[a + 1:b] - x[a], y[a + 1:b] - y[a]
        dist = np.abs(dx * py - dy * px) / seg
        i = int(np.argmax(dist))
        if dist[i] > tol_m:
            m = a + 1 + i
            keep[m] = True
            stack += [(a, m), (m, b)]
    return np.nonzero(keep)[0]


def build_graph(ways, log=print):
    """Simpang = node yang dipakai >1 jalan atau ujung jalan. Sisi = potongan jalan antar simpang."""
    if not ways:
        raise SystemExit("Tidak ada jalan yang bisa dilalui mobil di file ini.")
    allids = np.concatenate([np.asarray(w[0], np.int64) for w in ways])
    uniq, counts = np.unique(allids, return_counts=True)
    log(f"  {len(ways):,} jalan, {len(uniq):,} node OSM")
    ends = np.concatenate([np.asarray([w[0][0], w[0][-1]], np.int64) for w in ways])
    is_junc = np.zeros(len(uniq), bool)
    is_junc[counts > 1] = True
    is_junc[np.searchsorted(uniq, ends)] = True
    jid = -np.ones(len(uniq), np.int64)
    jid[is_junc] = np.arange(int(is_junc.sum()))
    nlat = np.zeros(int(is_junc.sum()), np.float64)
    nlon = np.zeros_like(nlat)

    src, dst, dl, tl, ttl, geo = [], [], [], [], [], []
    for ids, la, lo, sp, ow, tsp in ways:
        ids = np.asarray(ids, np.int64)
        la, lo = np.asarray(la), np.asarray(lo)
        pos = np.searchsorted(uniq, ids)
        j = jid[pos]
        cut = np.nonzero(j >= 0)[0]
        nlat[j[cut]], nlon[j[cut]] = la[cut], lo[cut]
        seg = haversine_m(la[:-1], lo[:-1], la[1:], lo[1:])
        cum = np.concatenate([[0.0], np.cumsum(seg)])
        for a, b in zip(cut[:-1], cut[1:]):
            u, v = int(j[a]), int(j[b])
            if u == v:
                continue
            length = float(cum[b] - cum[a])
            ferry = sp < 0          # kecepatan negatif = kapal penyeberangan (+ waktu antre)
            tt = length / (abs(sp) / 3.6) + (FERRY_WAIT_S if ferry else 0.0)
            tk = length / (abs(tsp) / 3.6) + (FERRY_WAIT_S if ferry else 0.0) if tsp != 0 else 0.0
            sl, so = la[a:b + 1], lo[a:b + 1]
            kp = _dp(sl, so, SIMPLIFY_M)[1:-1]
            g = (sl[kp].astype(np.float32), so[kp].astype(np.float32))
            if ow >= 0:
                src.append(u); dst.append(v); dl.append(length); tl.append(tt); ttl.append(tk); geo.append(g)
            if ow <= 0:
                src.append(v); dst.append(u); dl.append(length); tl.append(tt); ttl.append(tk)
                geo.append((g[0][::-1], g[1][::-1]))
    src, dst = np.asarray(src, np.int64), np.asarray(dst, np.int64)
    dl, tl, ttl = np.asarray(dl, np.float64), np.asarray(tl, np.float64), np.asarray(ttl, np.float64)
    log(f"  {len(nlat):,} simpang, {len(src):,} sisi berarah ({int((ttl == 0).sum()):,} terlarang untuk truk)")
    return nlat, nlon, src, dst, dl, tl, ttl, geo


def main_components(n, src, dst, min_size: int = MIN_COMPONENT, log=print):
    """Simpang di komponen terhubung kuat yang cukup besar: jaringan utama tiap pulau (bukan hanya yang terbesar),
    supaya pulau-pulau di satu wilayah (mis. Bali, Lombok, Flores) semuanya ikut. Antar pulau tanpa kapal
    penyeberangan di OSM tidak terhubung; aplikasi melaporkannya sebagai tidak terjangkau."""
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import connected_components
    g = csr_matrix((np.ones(len(src)), (src, dst)), shape=(n, n))
    k, lab = connected_components(g, directed=True, connection="strong")
    size = np.bincount(lab)
    big = size >= min(min_size, int(size.max()))
    log(f"  {int(big.sum())} jaringan jalan disimpan (>= {min_size} simpang); terbesar {int(size.max()):,} simpang")
    return big[lab]


def to_csr(nlat, nlon, src, dst, dl, tl, ttl, geo, log=print):
    keep = main_components(len(nlat), src, dst, log=log)
    newid = -np.ones(len(nlat), np.int64)
    newid[keep] = np.arange(int(keep.sum()))
    ok = keep[src] & keep[dst]
    src, dst, dl, tl, ttl = newid[src[ok]], newid[dst[ok]], dl[ok], tl[ok], ttl[ok]
    geo = [g for g, o in zip(geo, ok) if o]
    lat, lon = nlat[keep], nlon[keep]
    # sisi sejajar (u, v) yang sama: simpan yang tercepat (waktu & jarak dari sisi itu); waktu truk = tercepat di
    # antara sisi sejajar yang boleh dilalui truk (0 bila semuanya terlarang)
    order = np.lexsort((tl, dst, src))
    src, dst, dl, tl, ttl = src[order], dst[order], dl[order], tl[order], ttl[order]
    geo = [geo[i] for i in order]
    first = np.ones(len(src), bool)
    first[1:] = (src[1:] != src[:-1]) | (dst[1:] != dst[:-1])
    grp = np.cumsum(first) - 1
    tk = np.where(ttl > 0, ttl, np.inf)
    best = np.full(int(first.sum()), np.inf)
    np.minimum.at(best, grp, tk)
    src, dst, dl, tl = src[first], dst[first], dl[first], tl[first]
    ttl = np.where(np.isfinite(best), best, 0.0)
    geo = [g for g, f in zip(geo, first) if f]
    n = len(lat)
    indptr = np.zeros(n + 1, np.int64)
    np.add.at(indptr, src + 1, 1)
    indptr = np.cumsum(indptr)
    gl = np.array([len(g[0]) for g in geo], np.int64)
    gptr = np.concatenate([[0], np.cumsum(gl)])
    glat = np.concatenate([g[0] for g in geo]) if geo else np.zeros(0, np.float32)
    glon = np.concatenate([g[1] for g in geo]) if geo else np.zeros(0, np.float32)
    log(f"  disimpan: {n:,} simpang ({n / max(1, len(nlat)):.0%}), {len(src):,} sisi, {len(glat):,} titik bentuk")
    return dict(lat=lat.astype(np.float32), lon=lon.astype(np.float32), indptr=indptr.astype(np.int32),
                idx=dst.astype(np.int32), d=dl.astype(np.float32), t=tl.astype(np.float32), tt=ttl.astype(np.float32),
                gptr=gptr, glat=glat.astype(np.float32), glon=glon.astype(np.float32))


def download(region: str, folder: Path, log=print) -> Path:
    name = f"{region}-latest.osm.pbf"
    out = folder / name
    if out.exists():
        log(f"  memakai {out}")
        return out
    url = f"{GEOFABRIK}/{name}"
    log(f"  mengunduh {url}")
    tmp = out.with_suffix(".part")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "VRP-Studio-bangun-peta"})) as r, \
            open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
    tmp.rename(out)
    return out


def build(region: str, pbf: Path, out_dir: Path, data_date: str | None = None, log=print) -> dict:
    t0 = time.time()
    log(f"== {REGIONS.get(region, region)}: membaca {pbf.name}")
    ways = read_ways(pbf)
    arrs = to_csr(*build_graph(ways, log), log=log)
    del ways
    stamp = (data_date or date.today().isoformat()).replace("-", "")
    meta = {"format": FORMAT, "region": region, "name": REGIONS.get(region, region), "data_date": stamp,
            "source": "OpenStreetMap contributors (ODbL), via Geofabrik", "profile": "car (kecepatan car.lua OSRM) + truck (tt: truk 4,0 m / 2,5 m / 12 m / 16 t)",
            "truck": True,
            "nodes": int(len(arrs["lat"])), "edges": int(len(arrs["idx"]))}
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"vrp_peta_{region}_{stamp}.npz"
    np.savez_compressed(out, meta=np.array(json.dumps(meta)), **arrs)
    sha = hashlib.sha256(out.read_bytes()).hexdigest()
    info = dict(meta, file=out.name, size=out.stat().st_size, sha256=sha)
    log(f"   -> {out} ({info['size'] / 1e6:.1f} MB) dalam {time.time() - t0:.0f} dtk")
    return info


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("region", help="java | sumatra | ... | semua")
    ap.add_argument("--pbf", type=Path, help="file .osm.pbf yang sudah ada")
    ap.add_argument("--out", type=Path, default=Path("dist_peta"))
    ap.add_argument("--unduh", type=Path, default=Path("dist_peta/osm"), help="folder unduhan .pbf")
    ap.add_argument("--tanggal", help="tanggal data (YYYY-MM-DD); bawaan: hari ini")
    a = ap.parse_args(argv)
    regions = list(REGIONS) if a.region == "semua" else [a.region]
    for r in regions:
        if r not in REGIONS and not a.pbf:
            sys.exit(f"Pulau tidak dikenal: {r}. Pilih: {', '.join(REGIONS)}")
    infos = []
    man = a.out / "peta.json"
    if man.exists():
        infos = [x for x in json.loads(man.read_text(encoding="utf-8")).get("peta", []) if x["region"] not in regions]
    for r in regions:
        a.unduh.mkdir(parents=True, exist_ok=True)
        pbf = a.pbf or download(r, a.unduh)
        infos.append(build(r, pbf, a.out, a.tanggal))
    man.write_text(json.dumps({"format": FORMAT, "peta": infos}, indent=1), encoding="utf-8")
    print(f"Daftar file: {man}")


if __name__ == "__main__":
    main()
