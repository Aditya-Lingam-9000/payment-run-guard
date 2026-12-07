"""A short run of the differential fuzzer (tests/fuzz/fuzz.py): 300 random packs must get the same
answer from the engine and from the independent implementation. The full run is 20,000 packs."""
import random
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "fuzz"))
from fuzz import make_pack, signature  # noqa: E402
from reference_rules import reference_run  # noqa: E402

from prg.rules import run  # noqa: E402


def test_engine_agrees_with_the_independent_implementation():
    differ = []
    for i in range(300):
        with tempfile.TemporaryDirectory() as tmp:
            applied = make_pack(random.Random(7_000_000 + i), Path(tmp), mutation_rate=0.85)
            if signature(run(tmp)) != signature(reference_run(tmp)):
                differ.append((i, applied))
    assert not differ, differ[:5]
