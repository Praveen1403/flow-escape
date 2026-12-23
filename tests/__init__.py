from pathlib import Path

ROOT = Path(__file__).parent.parent
SAMPLES = ROOT / "samples" / "pnp"
# The sample tests count all of them, so a partial download (the quick start's one) skips them too.
ALL_SAMPLES = len(list(SAMPLES.glob("*/*.json"))) >= 46
NO_SAMPLES = "needs all 46 public samples, see README.md"
