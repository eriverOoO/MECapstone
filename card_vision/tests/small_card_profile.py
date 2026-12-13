"""config_turntable.yaml for the synthetic test scenes.

The rig profile only accepts a whole card at the real camera height (~0.08 of the view). The
synthetic scenes draw smaller cards, so the tests use the same profile with the old lower limit.
"""
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def small_card_profile() -> Path:
    text = (ROOT / "config_turntable.yaml").read_text(encoding="utf-8")
    for old, new in (("min_area_fraction: 0.060", "min_area_fraction: 0.020"),
                     ("learned_model: models/rig_chip.npz", f"learned_model: '{(ROOT / 'models' / 'rig_chip.npz').as_posix()}'")):
        assert old in text, old
        text = text.replace(old, new)
    path = Path(tempfile.mkdtemp()) / "config_turntable_small_card.yaml"
    path.write_text(text, encoding="utf-8")
    return path
