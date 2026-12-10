"""A tiny seeded property runner for these tests (standard library only).

`forall(gen, prop)` calls `prop(gen(rng))` for generated inputs. A failure names the seed, the
case index and the input, so it can be replayed: PROP_SEED and PROP_CASES override the
defaults (a fixed seed, so a run is reproducible).
"""

import os
import random

DEFAULT_SEED = 20261204


def forall(gen, prop, cases=200, seed=None):
    seed = int(os.environ.get("PROP_SEED", DEFAULT_SEED if seed is None else seed))
    cases = int(os.environ.get("PROP_CASES", cases))
    rng = random.Random(seed)
    for index in range(cases):
        value = gen(rng)
        try:
            prop(value)
        except Exception as err:
            shown = repr(value)
            if len(shown) > 1500:
                shown = f"{shown[:1500]}... ({len(shown)} characters)"
            raise AssertionError(
                f"seed={seed} case={index} input={shown}: {type(err).__name__}: {err}"
            ) from err
