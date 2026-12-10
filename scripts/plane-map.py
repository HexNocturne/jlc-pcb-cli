"""Render the verified copper polygons and evaluated constriction cross sections as a local SVG."""

from html import escape
from math import ceil


def paths(shape):
    if shape.geom_type == "MultiPolygon":
        return " ".join(paths(p) for p in shape.geoms)
    return " ".join(
        "M" + " L".join(f"{x:.5f},{y:.5f}" for x, y in ring.coords) + " Z"
        for ring in (shape.exterior, *shape.interiors)
    )


def render(planes, report, file):
    spec = report["resolvedSpec"]
    nets = [spec["source"][k]["net"] for k in ("positive", "negative")]
    rows = report["bottlenecks"]
    keys = list(dict.fromkeys((r["net"], r["layer"]) for r in rows))
    for net in nets:
        if not any(key[0] == net for key in keys):
            keys.append(
                max((k for k in planes if k[0] == net), key=lambda k: planes[k].area)
            )
    keys.sort(key=lambda key: (nets.index(key[0]), key[1]))
    xmin = min(planes[key].bounds[0] for key in keys)
    xmax = max(planes[key].bounds[2] for key in keys)
    height = max(planes[k].bounds[3] - planes[k].bounds[1] for k in keys)
    width = 880
    scale = min(816 / max(0.1, xmax - xmin), 235 / max(0.1, height))
    panels = []
    y = 83
    for key in keys:
        net, layer = key
        _, ymin, _, ymax = planes[key].bounds
        drawing = ceil((ymax - ymin) * scale) + 20
        color = "#a04a31" if net == nets[0] else "#26637a"
        title = (
            escape(net)
            + " · "
            + ("供电" if net == nets[0] else "回流")
            + f" · EDA 层 {layer}"
        )
        panels.append(
            f'<text x="32" y="{y}" font-size="20" font-weight="600" fill="{color}">{title}</text>'
        )
        y += 15
        dx = 32 - xmin * scale
        dy = y + ymax * scale
        panels.append(
            f'<g transform="translate({dx:.5f} {dy:.5f}) scale({scale:.5f} {-scale:.5f})"><path fill-rule="evenodd" fill="{color}" fill-opacity=".25" stroke="{color}" stroke-width="{1 / scale:.6f}" d="{paths(planes[key])}"/>'
        )
        selected = [r for r in rows if (r["net"], r["layer"]) == key]
        for i, r in enumerate(selected, 1):
            a, b = r["section"]["endsMm"]
            panels.append(
                f'<line x1="{a[0]}" y1="{a[1]}" x2="{b[0]}" y2="{b[1]}" stroke="#ba2026" stroke-width="{3 / scale}"/>'
            )
        for via in report["coverage"]["barrels"]:
            if via["net"] == net and layer in via["layers"]:
                panels.append(
                    f'<circle cx="{via["x"]}" cy="{via["y"]}" r="{via["holeMm"] / 2}" fill="white" stroke="#273948" stroke-width="{1 / scale}"/>'
                )
        panels.append("</g>")
        for i, r in enumerate(selected, 1):
            x, cy = r["atMm"]
            panels.append(
                f'<text x="{dx + x * scale + 5}" y="{dy - cy * scale - 5}" font-size="14" fill="#a8141f" font-weight="bold">{i}</text>'
            )
        y += drawing
        for i, r in enumerate(selected, 1):
            x, cy = r["atMm"]
            section = r["section"]
            panels.append(
                f'<text x="32" y="{y}" font-size="15">{i}　({x:.3f}, {cy:.3f}) mm　截宽 {section["widthMm"]:.3f} mm　截面电流 {section["estimatedSectionCurrentA"]:.3f} A</text>'
            )
            y += 22
        y += 27
    header = f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{y}" viewBox="0 0 {width} {y}"><title>供电与回流窄颈位置</title><rect width="100%" height="100%" fill="white"/><g font-family="sans-serif" fill="#263444"><text x="32" y="34" font-size="25" font-weight="bold">供电与回流窄颈</text><text x="32" y="57" font-size="14">红线表示计算截面，圆孔表示金属化孔。各层采用同一比例，坐标相对于 PCB 原点。</text>'
    with file.open("x", encoding="utf-8") as f:
        f.write(header + "".join(panels) + "</g></svg>")
