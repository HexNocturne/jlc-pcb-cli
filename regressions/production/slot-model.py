"""Exercise LCEDA G85 plated slot geometry, units, and following drill modes."""

from pathlib import Path
import runpy
import math
from gerbonara import graphic_primitives as gp
from gerbonara.utils import MM

parse = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "scripts/production-dfm.py")
)["parse_drill"]
for unit, factor in (("METRIC", 1), ("INCH", 25.4)):
    tape = f"M48\n{unit},LZ\nT01C0.60\n%\nG90\nT01\nX1.00Y-2.00G85X1.00Y-1.37\nX3.00Y1.00\nM30"
    objects = parse(tape, True).objects
    assert len(objects) == 2
    slot, hit = [list(o.to_primitives(unit=MM))[0] for o in objects]
    assert isinstance(slot, gp.Line) and isinstance(hit, gp.Circle)
    for got, nominal in zip(
        (slot.x1, slot.y1, slot.x2, slot.y2, slot.width, hit.x, hit.y),
        (1, -2, 1, -1.37, 0.60, 3, 1),
    ):
        assert math.isclose(got, nominal * factor)
for bad in (tape.replace("G90", "G91"), tape.replace("G85X1.00", "G85")):
    try:
        parse(bad, True)
    except ValueError as e:
        assert "unsupported G85" in str(e)
    else:
        raise AssertionError("unsupported slot passed")
print("G85 slot geometry, inch/metric scaling, drill hits and rejected forms passed")
