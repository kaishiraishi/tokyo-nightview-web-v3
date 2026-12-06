#!/usr/bin/env python3
"""Build the z15 "近づくと細かく見える" potential tiles from the dense 30 m road lattice (PLAN.md 023).

Why: the base heatmap is a 90 m grid. Around 高・中 places the lab PC computed the same 10 m score
on a 30 m lattice of road cells (gpu_dense). Here those points become a 30 m raster that is colored
with the same ramp and cut into z15 tiles. Tiles are written only where dense points exist; outside,
MapLibre has no z15 tile and over-zooms the z14 tile (= the 90 m look), so nothing changes there.

Inside the dense region, blocks with no road point nearby stay empty instead of taking the 90 m
value, because the point of the dense data is that off-road / blocked spots are not good.

Usage:
  python scripts/make-dense-tiles.py <gpu_dense dir> [<gpu_dense dir> ...] [--sigma 1.0]
Writes tiles-work/dense/* and the 3 display scopes into public/*/15/.
Keep the ramp and thresholds in sync with make-potential-tiles.sh / potentialSampler.ts.
"""
from __future__ import annotations

import argparse
import glob
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from osgeo import gdal, osr
from scipy.ndimage import binary_dilation, gaussian_filter

gdal.UseExceptions()
ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "tiles-work" / "dense"
CELL = 30.0
NODATA = -9999.0
SCOPES = (  # (public dir, threshold) — same as make-potential-tiles.sh
    ("NightViewPotential_tiles", "0.006"),
    ("NightViewPotential_mid_tiles", "0.0138"),
    ("NightViewPotential_top10_tiles", "0.0234"),
)


def load(paths: list[str]) -> pd.DataFrame:
    files = []
    for path in paths:
        found = sorted(glob.glob(str(Path(path) / "shards" / "*.parquet"))) if Path(path).is_dir() else [path]
        if not found:
            raise SystemExit(f"no parquet under {path}")
        files += found
    d = pd.concat(pd.read_parquet(f, columns=["candidate_id", "x", "y", "status", "refined"]) for f in files)
    d = d.drop_duplicates("candidate_id")
    ok = d[(d.status == "ok") & np.isfinite(d.refined)]
    print(f"dense points {len(d):,}, usable {len(ok):,}")
    return ok


def rasterize(d: pd.DataFrame, sigma: float) -> Path:
    # Lattice node of each point: road cells were snapped within the 3x3 block around the node.
    ix = np.round((d.x.values - 5.0) / CELL).astype(np.int64)
    iy = np.round((d.y.values - 5.0) / CELL).astype(np.int64)
    x0, x1, y0, y1 = ix.min() - 4, ix.max() + 4, iy.min() - 4, iy.max() + 4
    w, h = int(x1 - x0 + 1), int(y1 - y0 + 1)
    vals = np.zeros((h, w)); mask = np.zeros((h, w))
    r = (y1 - iy).astype(int); c = (ix - x0).astype(int)
    np.maximum.at(vals, (r, c), d.refined.values)
    mask[r, c] = 1.0
    # Mask-aware blur (same idea as smooth-potential-raster.py) so roads read as a field, not dots.
    bv = gaussian_filter(vals, sigma); bm = gaussian_filter(mask, sigma)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = np.where(bm > 0.05, bv / bm, NODATA)
    # Within 300 m of a dense point, blocks without a road value stay empty (0 = baked transparent):
    # off-road / blocked spots are what the dense data is for. Farther out the cell stays NODATA and is
    # filled with the 90 m value in composite(), so a z15 tile that straddles the edge matches its
    # over-zoomed z14 neighbours.
    near = binary_dilation(mask > 0, iterations=10)
    out = np.where(near & (out == NODATA), 0.0, out)
    WORK.mkdir(parents=True, exist_ok=True)
    p = WORK / "dense_32654.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(p), w, h, 1, gdal.GDT_Float32, options=["COMPRESS=DEFLATE"])
    left = x0 * CELL + 5.0 - CELL / 2; top = y1 * CELL + 5.0 + CELL / 2
    ds.SetGeoTransform((left, CELL, 0, top, 0, -CELL))
    srs = osr.SpatialReference(); srs.ImportFromEPSG(32654); ds.SetProjection(srs.ExportToWkt())
    b = ds.GetRasterBand(1); b.WriteArray(out.astype(np.float32)); b.SetNoDataValue(NODATA); ds = None
    print(f"raster {w}x{h} ({w*CELL/1000:.0f} x {h*CELL/1000:.0f} km), valid {(out != NODATA).sum():,} cells")
    return p


def composite(w3857: Path) -> None:
    """Fill NODATA cells of the dense raster with the smoothed 90 m value (same grid, bilinear)."""
    ds = gdal.Open(str(w3857), gdal.GA_Update)
    gt = ds.GetGeoTransform(); w, h = ds.RasterXSize, ds.RasterYSize
    base = gdal.Warp("", str(ROOT / "tiles-work/work/potential_3857_smooth.tif"), format="MEM", dstSRS="EPSG:3857",
                     outputBounds=(gt[0], gt[3] + gt[5] * h, gt[0] + gt[1] * w, gt[3]), width=w, height=h,
                     resampleAlg="bilinear", dstNodata=NODATA)
    b90 = base.GetRasterBand(1).ReadAsArray()
    band = ds.GetRasterBand(1); a = band.ReadAsArray()
    filled = np.where(a == NODATA, b90, a)
    print(f"composite: dense {(a != NODATA).sum():,} cells, filled from 90 m {((a == NODATA) & (b90 != NODATA)).sum():,}")
    band.WriteArray(filled); band.FlushCache(); ds = None


def region_tiles(d: pd.DataFrame) -> set[tuple[int, int]]:
    from pyproj import Transformer
    lon, lat = Transformer.from_crs(32654, 4326, always_xy=True).transform(d.x.values, d.y.values)
    n = 2 ** 15
    tx = np.floor((np.asarray(lon) + 180.0) / 360.0 * n).astype(int)
    lr = np.radians(np.asarray(lat))
    ty = np.floor((1.0 - np.log(np.tan(lr) + 1.0 / np.cos(lr)) / np.pi) / 2.0 * n).astype(int)
    return set(zip(tx.tolist(), ty.tolist()))


def run(*cmd: str) -> None:
    print("+", " ".join(cmd[:3]), "...", flush=True)
    subprocess.run(cmd, check=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", nargs="+", help="gpu_dense output dirs (or parquet files); runs are merged")
    ap.add_argument("--sigma", type=float, default=1.0)
    a = ap.parse_args()
    d = load(a.src)
    tif = rasterize(d, a.sigma)
    keep = region_tiles(d)
    print(f"z15 tiles with dense points: {len(keep):,}")
    py = sys.executable
    bindir = Path(py).parent
    w3857 = WORK / "dense_3857.tif"; rgba = WORK / "dense_rgba.tif"; png = WORK / "png"
    run(str(bindir / "gdalwarp"), "-q", "-overwrite", "-t_srs", "EPSG:3857", "-r", "bilinear", "-dstnodata", str(NODATA),
        "-co", "COMPRESS=DEFLATE", str(tif), str(w3857))
    composite(w3857)
    run(str(bindir / "gdaldem"), "color-relief", "-q", "-alpha", str(w3857), str(ROOT / "tiles-work/work/ramp.txt"), str(rgba),
        "-of", "GTiff", "-co", "COMPRESS=DEFLATE")
    shutil.rmtree(png, ignore_errors=True)
    run(py, str(bindir / "gdal2tiles.py"), "--xyz", "-z", "15", "--resampling", "bilinear", "--webviewer", "none", "--processes", "8", "-q", str(rgba), str(png))
    for name, th in SCOPES:
        tmp = WORK / f"baked_{name}"
        run(py, str(ROOT / "scripts/bake-potential-tiles.py"), "--src", str(png), "--dst", str(tmp), "--threshold", th)
        dst = ROOT / "public" / name / "15"
        shutil.rmtree(dst, ignore_errors=True)
        # Only tiles that contain dense points. Elsewhere there is no z15 tile on purpose: MapLibre
        # over-zooms the z14 tile there, which is the existing 90 m look.
        for f in (tmp / "15").glob("*/*.webp"):
            if (int(f.parent.name), int(f.stem)) in keep:
                (dst / f.parent.name).mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dst / f.parent.name / f.name)
        n = sum(1 for _ in dst.glob("*/*.webp")); size = sum(f.stat().st_size for f in dst.glob("*/*.webp"))
        print(f"{name}/15: {n:,} tiles, {size/1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
