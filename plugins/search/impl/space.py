"""参数空间的采样、变异、编码与离散化。"""

import math

from iceengine.public import check_search_space


def normalize(space):
    return check_search_space(space)


def _clamp(value, low, high):
    return min(high, max(low, value))


def value_in_space(spec, value):
    kind = spec["kind"]
    if kind == "int":
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and spec["low"] <= value <= spec["high"]
        )
    if kind == "float":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and spec["low"] <= value <= spec["high"]
        )
    return any(type(item) is type(value) and item == value for item in spec["values"])


def sample_value(spec, rng):
    kind = spec["kind"]
    if kind == "int":
        return rng.randint(spec["low"], spec["high"])
    if kind == "float":
        if spec.get("log"):
            return math.exp(
                rng.uniform(math.log(spec["low"]), math.log(spec["high"]))
            )
        return rng.uniform(spec["low"], spec["high"])
    return rng.choice(spec["values"])


def sample_params(space, rng):
    return {name: sample_value(spec, rng) for name, spec in space.items()}


def base_genome(model, space, rng):
    """优先用模型当前基础参数，越界或没给的参数再随机采样。"""
    base = model.get_params()
    genome = {}
    for name, spec in space.items():
        value = base.get(name)
        genome[name] = value if value_in_space(spec, value) else sample_value(spec, rng)
    return genome


def mutate_value(spec, value, rng, scale):
    """把单个基因扰动到邻域；数值参数自动夹在上下限内。"""
    kind = spec["kind"]
    if kind == "choice":
        values = spec["values"]
        if len(values) == 1:
            return values[0]
        for _ in range(8):
            candidate = rng.choice(values)
            if type(candidate) is not type(value) or candidate != value:
                return candidate
        return values[0]

    if kind == "int":
        span = spec["high"] - spec["low"]
        if span == 0:
            return spec["low"]
        delta = rng.gauss(0.0, max(1.0, scale * span))
        return int(round(_clamp(value + delta, spec["low"], spec["high"])))

    low, high = spec["low"], spec["high"]
    if low == high:
        return low
    if spec.get("log"):
        lo, hi = math.log(low), math.log(high)
        current = math.log(_clamp(value, low, high))
        return math.exp(_clamp(current + rng.gauss(0.0, scale * (hi - lo)), lo, hi))
    return _clamp(value + rng.gauss(0.0, scale * (high - low)), low, high)


def genome_key(params):
    return tuple(sorted((name, type(value).__name__, repr(value)) for name, value in params.items()))


def format_value(value):
    return "null" if value is None else str(value)


def levels(spec, bins):
    """把参数离散成 ACO 用的候选层；choice 直接用原值。"""
    kind = spec["kind"]
    if kind == "choice":
        return list(spec["values"])
    low, high = spec["low"], spec["high"]
    if kind == "int":
        span = high - low
        if span + 1 <= bins:
            return list(range(low, high + 1))
        return sorted({int(round(low + span * i / (bins - 1))) for i in range(bins)})
    if low == high:
        return [low]
    if spec.get("log"):
        lo, hi = math.log(low), math.log(high)
        return [math.exp(lo + (hi - lo) * i / (bins - 1)) for i in range(bins)]
    return [low + (high - low) * i / (bins - 1) for i in range(bins)]


def encode_normalized(spec, value):
    """把参数值映射到 [0,1]，PSO 用。"""
    kind = spec["kind"]
    if kind == "choice":
        values = spec["values"]
        if len(values) == 1:
            return 0.0
        index = next(
            i for i, item in enumerate(values) if type(item) is type(value) and item == value
        )
        return index / (len(values) - 1)
    low, high = spec["low"], spec["high"]
    if low == high:
        return 0.0
    if kind == "float" and spec.get("log"):
        return (math.log(value) - math.log(low)) / (math.log(high) - math.log(low))
    return (value - low) / (high - low)


def decode_normalized(spec, unit):
    """把 [0,1] 映射回参数值，PSO 用。"""
    unit = _clamp(unit, 0.0, 1.0)
    kind = spec["kind"]
    if kind == "choice":
        values = spec["values"]
        if len(values) == 1:
            return values[0]
        index = int(round(unit * (len(values) - 1)))
        return values[min(len(values) - 1, max(0, index))]
    low, high = spec["low"], spec["high"]
    if low == high:
        return low
    if kind == "int":
        return int(round(low + (high - low) * unit))
    if spec.get("log"):
        lo, hi = math.log(low), math.log(high)
        return math.exp(lo + (hi - lo) * unit)
    return low + (high - low) * unit
