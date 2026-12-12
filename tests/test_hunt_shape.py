"""hunt_core.s_shape: an exact, unique instruction shape is evidence; a shared one is not."""
import hunt_core as H

COMMON = ["push", "mov", "sub", "mov", "call", "add", "pop", "retn"]
RARE_A = ["cvtsi2ss", "mulss", "comiss", "jbe", "movaps", "xorps", "sqrtss", "retn"]
RARE_B = ["lock", "cmpxchg", "jnz", "pause", "bsf", "shl", "or", "retn"]


class Binary:
    """functions: {start: [mnemonic]}, one byte an instruction."""

    def __init__(self, functions):
        self.functions = functions

    def exec_regions(self):
        end = max(start + len(m) for start, m in self.functions.items())
        return [(0x1000, b"\x90" * (end - 0x1000))]

    def next_func(self, ea):
        later = sorted(start for start in self.functions if start > ea)
        return later[0] if later else None

    def get_func(self, ea):
        for start, mnems in self.functions.items():
            if start <= ea < start + len(mnems):
                return start, start + len(mnems)
        return None

    def func_items(self, start):
        return list(range(start, start + len(self.functions[start])))

    def mnem(self, ea):
        start, _end = self.get_func(ea)
        return self.functions[start][ea - start]


def hunter(functions, symbols):
    self = H.Hunter.__new__(H.Hunter)
    self.b = Binary(functions)
    self.facts = {"symbols": {name: {"category": "func", "mnem": mnems} for name, mnems in symbols.items()}}
    return self


def test_unique_exact_shape_votes_for_that_function():
    h = hunter({0x1000: COMMON, 0x1100: COMMON, 0x1200: RARE_A, 0x1300: RARE_B}, {"A": RARE_A, "B": RARE_B})
    votes = h.s_shape("A", h.facts["symbols"]["A"], {})
    assert [va for va, _how in votes] == [0x1200]
    assert votes[0][1].startswith("shape margin ")


def test_shared_shape_votes_nothing():
    # twins: two live functions with the baseline's shape - margin 0
    h = hunter({0x1000: RARE_A, 0x1100: RARE_A, 0x1200: RARE_B}, {"A": RARE_A})
    assert h.s_shape("A", h.facts["symbols"]["A"], {}) == []


def test_another_baseline_symbol_with_the_same_shape_votes_nothing():
    # the reverse match: the live function fits symbol B exactly as well as A
    h = hunter({0x1000: COMMON, 0x1200: RARE_A, 0x1300: RARE_B}, {"A": RARE_A, "B": RARE_A})
    assert h.s_shape("A", h.facts["symbols"]["A"], {}) == []


def test_changed_function_votes_nothing():
    changed = RARE_A[:4] + ["nop", "nop"] + RARE_A[4:]
    h = hunter({0x1000: COMMON, 0x1200: changed, 0x1300: RARE_B}, {"A": RARE_A})
    assert h.s_shape("A", h.facts["symbols"]["A"], {}) == []


def test_short_function_votes_nothing():
    h = hunter({0x1000: COMMON, 0x1200: RARE_A[:5]}, {"A": RARE_A[:5]})
    assert h.s_shape("A", h.facts["symbols"]["A"], {}) == []


def test_index_is_kept_on_the_backend():
    h = hunter({0x1000: COMMON, 0x1200: RARE_A}, {"A": RARE_A})
    h.s_shape("A", h.facts["symbols"]["A"], {})
    first = h.b._shape_index
    h.s_shape("A", h.facts["symbols"]["A"], {})
    assert h.b._shape_index is first


def test_shape_is_strong_evidence():
    assert H.Hunter._strong_families(["shape margin 0.40 back 0.30", "neighbour score 1.00"]) == {"shape"}
