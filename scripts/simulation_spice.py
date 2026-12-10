"""Run a SPICE deck and return its named real-valued vectors."""

import ctypes
import ctypes.util
import math
import shutil
import subprocess
from pathlib import Path

KICAD = "/Applications/KiCad/KiCad.app/Contents/Frameworks/libngspice.0.dylib"


def make_engine(binary=None, library=None):
    if not binary and not library:
        binary = shutil.which("ngspice")
        library = KICAD if Path(KICAD).exists() else ctypes.util.find_library("ngspice")
    return Engine(binary, library)


class Engine:
    def __init__(self, binary, library):
        self.binary = binary
        if binary:
            # Resolve the executable before the caller moves to an isolated run folder.
            self.binary = shutil.which(binary)
            if not self.binary:
                raise FileNotFoundError(f"ngspice executable unavailable: {binary}")
            self.binary = str(Path(self.binary).resolve())
            version = subprocess.check_output(
                [self.binary, "--version"], text=True, timeout=20
            )
            self.name = next(
                (x.strip(" *") for x in version.splitlines() if "ngspice-" in x),
                "ngspice",
            )
            return
        if not library:
            raise RuntimeError("Install ngspice or pass --libngspice PATH")
        self.lib = ctypes.CDLL(library)
        self.log = []
        factory = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p
        )

        @factory
        def capture(msg, _id, _user):
            self.log.append(msg.decode(errors="replace"))
            return 0

        self.capture = capture
        if self.lib.ngSpice_Init(capture, None, None, None, None, None, None):
            raise RuntimeError("ngspice init failed")
        self.name = next(
            (x.replace("stdout ** ", "") for x in self.log if "shared library" in x),
            str(library),
        )

    def run(self, deck, vectors):
        commands = [
            "set wr_singlescale",
            "set numdgt=12",
            "run",
            "wrdata measurements.dat " + " ".join(vectors),
        ]
        self.last_log = ""
        output = Path("measurements.dat")
        output.unlink(missing_ok=True)
        if self.binary:
            text = deck.splitlines()[:-1] + [
                ".control",
                *commands,
                "quit",
                ".endc",
                ".end",
            ]
            Path("case.cir").write_text("\n".join(text) + "\n")
            p = subprocess.run(
                [self.binary, "-b", "case.cir"],
                capture_output=True,
                text=True,
                timeout=180,
            )
            log = p.stdout + p.stderr
            self.last_log = log
            if p.returncode:
                raise RuntimeError(log[-2500:])
        else:
            self.log.clear()
            lines = deck.splitlines()
            cards = (ctypes.c_char_p * (len(lines) + 1))(
                *[s.encode() for s in lines], None
            )
            try:
                if self.lib.ngSpice_Circ(cards):
                    raise RuntimeError("Deck rejected")
                for c in commands:
                    if self.lib.ngSpice_Command(c.encode()):
                        raise RuntimeError(c)
            finally:
                log = "\n".join(self.log)
                self.last_log = log
                self.lib.ngSpice_Command(b"destroy all")
                self.lib.ngSpice_Command(b"remcirc")
        if not output.exists() or any(
            s in log.lower()
            for s in ("error:", "timestep too small", "simulation(s) aborted")
        ):
            raise RuntimeError(log[-2500:])
        rows = [
            [float(v) for v in s.split()] for s in output.read_text().splitlines() if s
        ]
        if not rows or any(
            len(r) != len(vectors) + 1 or not all(map(math.isfinite, r)) for r in rows
        ):
            raise RuntimeError("Invalid or incomplete ngspice vector set")
        return rows
