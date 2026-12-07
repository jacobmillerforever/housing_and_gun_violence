import itertools
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from rvr_model_features import decode, neighbor


def test_sequence_decoder_agrees_with_exhaustive_paths():
    rng = np.random.default_rng(24)
    probabilities = rng.dirichlet(np.ones(3), size=(3, 5))
    gates = rng.uniform(.02, .88, size=(3, 5))
    for switch, reversal, adaptive in [(0, 0, 0), (.75, 1.5, .6), (0, 2.5, 1.4)]:
        decoded = decode(probabilities, gates, switch=switch, reversal=reversal, adaptive=adaptive)
        for i, observed in enumerate(decoded):
            def score(path):
                value = sum(np.log(probabilities[i, t, state]) for t, state in enumerate(path))
                for t in range(1, len(path)):
                    if path[t] != path[t - 1]:
                        odds = np.log((1 - gates[i, t]) / gates[i, t])
                        value -= max(0, switch + adaptive * np.clip(odds, -1, 3))
                        if t > 1 and path[t - 2] == path[t]:
                            value -= reversal
                return value

            optimal = max(itertools.product(range(3), repeat=5), key=score)
            assert tuple(observed) == optimal


def test_future_and_past_stop_at_parcel_endpoints():
    values = np.arange(32).reshape(2, 16, 1)
    np.testing.assert_array_equal(neighbor(values, 2)[:, -2:, 0], [[15, 15], [31, 31]])
    np.testing.assert_array_equal(neighbor(values, -2)[:, :2, 0], [[0, 0], [16, 16]])
