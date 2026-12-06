"""対象範囲の形（public/target-area.geojson）を作る。

入力は dataofjapan/land の japan.geojson（国土地理院「地球地図日本」の都道府県界）。
  curl -L -o <dir>/japan.geojson https://raw.githubusercontent.com/dataofjapan/land/master/japan.geojson
  python3 scripts/make-target-area.py <dir>/japan.geojson public/target-area.geojson

出力する地物（kind）:
  mask  範囲外を暗くする面（世界全体から対象範囲をくり抜いたもの）
  area  対象範囲の外周（淡い紫の実線）
  pref  対象の都県どうしの境（破線）。同じ境を二重に描かないよう、各境は先に出てくる都県の側にだけ入れる
"""

import json
import sys

from shapely.geometry import LineString, MultiLineString, MultiPolygon, Polygon, mapping, shape
from shapely.ops import linemerge, unary_union

# ポテンシャルのデータ（merged5）の範囲に合わせる: 1都3県 + 山梨（2026-11-08 に山梨を追加）
PREFS = [(12, '千葉県'), (13, '東京都'), (11, '埼玉県'), (14, '神奈川県'), (19, '山梨県')]
# 伊豆諸島・小笠原はデータの範囲外なので除く（南端がこれより南の部分）
MIN_SOUTH_LAT = 34.8
# 小さな島（度² 単位、約 1km² 未満）は線がうるさいだけなので除く
MIN_PART_AREA = 1e-4
SIMPLIFY = 0.002
BORDER_TOLERANCE = 1e-6


def polygon_parts(geometry):
    if isinstance(geometry, Polygon):
        return [geometry]
    if isinstance(geometry, MultiPolygon):
        return list(geometry.geoms)
    raise ValueError(f'unexpected geometry: {geometry.geom_type}')


def line_parts(geometry):
    if geometry.is_empty:
        return []
    if isinstance(geometry, LineString):
        return [geometry]
    if isinstance(geometry, MultiLineString):
        return list(geometry.geoms)
    # GeometryCollection（点が混ざる）から線だけを取る
    return [part for g in getattr(geometry, 'geoms', []) for part in line_parts(g)]


def main(src: str, dst: str) -> None:
    with open(src, encoding='utf-8') as f:
        features = json.load(f)['features']
    by_id = {f['properties']['id']: f for f in features}

    prefs = []
    for pref_id, name in PREFS:
        if pref_id not in by_id:
            raise SystemExit(f'prefecture id {pref_id} ({name}) not found in {src}')
        parts = [
            p for p in polygon_parts(shape(by_id[pref_id]['geometry']))
            if p.bounds[1] >= MIN_SOUTH_LAT and p.area >= MIN_PART_AREA
        ]
        prefs.append((name, unary_union(parts)))

    area = unary_union([geometry for _, geometry in prefs]).simplify(SIMPLIFY)
    area_parts = polygon_parts(area)
    world = Polygon([(-180, -85), (180, -85), (180, 85), (-180, 85)])
    mask = world.difference(area)

    out = [
        {'type': 'Feature', 'properties': {'kind': 'mask'}, 'geometry': mapping(mask)},
        {'type': 'Feature', 'properties': {'kind': 'area'}, 'geometry': mapping(MultiPolygon(area_parts))},
    ]
    for index, (name, geometry) in enumerate(prefs):
        later = unary_union([g for _, g in prefs[index + 1:]]) if index + 1 < len(prefs) else None
        if later is None:
            continue
        shared = geometry.boundary.intersection(later.buffer(BORDER_TOLERANCE))
        lines = line_parts(linemerge(line_parts(shared))) if not shared.is_empty else []
        if not lines:
            continue
        merged = MultiLineString(lines).simplify(SIMPLIFY)
        out.append({'type': 'Feature', 'properties': {'kind': 'pref', 'name': name}, 'geometry': mapping(merged)})

    def rounded(value):
        if isinstance(value, float):
            return round(value, 5)
        if isinstance(value, (list, tuple)):
            return [rounded(v) for v in value]
        if isinstance(value, dict):
            return {k: rounded(v) for k, v in value.items()}
        return value

    with open(dst, 'w', encoding='utf-8') as f:
        json.dump({'type': 'FeatureCollection', 'features': rounded(out)}, f, ensure_ascii=False, separators=(',', ':'))
    print(f'wrote {dst}: {len(out)} features, area parts {len(area_parts)}, bounds {tuple(round(b, 3) for b in area.bounds)}')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: make-target-area.py <japan.geojson> <out.geojson>')
    main(sys.argv[1], sys.argv[2])
