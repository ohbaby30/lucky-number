from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LotteryDefinition:
    key: str
    label: str
    subtitle: str
    result_shape: str
    allowed_counts: tuple[int, ...]
    default_count: int

    def normalize_count(self, count: Any = None) -> int:
        if self.key == "kl8":
            if count is None:
                return self.default_count
            if isinstance(count, bool) or not isinstance(count, int):
                raise ValueError("快乐8号码数必须是5到11之间的整数")
            if count not in self.allowed_counts:
                raise ValueError("快乐8号码数必须是5到11之间的整数")
            return count
        if count is not None:
            raise ValueError(f"{self.label}的号码数量固定，不能自定义")
        return self.default_count


LOTTERIES: dict[str, LotteryDefinition] = {
    "kl8": LotteryDefinition(
        "kl8",
        "快乐8",
        "快乐8 1-80，选择 N 个号码",
        "single_pool",
        (5, 6, 7, 8, 9, 10, 11),
        11,
    ),
    "ssq": LotteryDefinition(
        "ssq",
        "双色球",
        "双色球 红球 1-33 选 6 个 · 蓝球 1-16 选 1 个",
        "red_blue",
        (),
        6,
    ),
    "dlt": LotteryDefinition(
        "dlt",
        "大乐透",
        "大乐透 前区 1-35 选 5 个 · 后区 1-12 选 2 个",
        "front_back",
        (),
        5,
    ),
}


def get_lottery(key: str) -> LotteryDefinition:
    try:
        return LOTTERIES[str(key).strip().lower()]
    except (KeyError, AttributeError) as exc:
        raise ValueError("lottery must be kl8, ssq, or dlt") from exc


def _valid_pool(values: Any, expected: int, minimum: int, maximum: int) -> bool:
    if not isinstance(values, list) or len(values) != expected:
        return False
    if any(type(value) is not int or not minimum <= value <= maximum for value in values):
        return False
    return len(set(values)) == expected


def validate_selection(key: str, selection: Any, count: Any = None) -> bool:
    definition = get_lottery(key)
    expected_count = definition.normalize_count(count)
    if not isinstance(selection, dict):
        return False
    if definition.result_shape == "single_pool":
        return set(selection) == {"numbers"} and _valid_pool(
            selection.get("numbers"), expected_count, 1, 80
        )
    if definition.result_shape == "red_blue":
        return set(selection) == {"red", "blue"} and _valid_pool(
            selection.get("red"), 6, 1, 33
        ) and _valid_pool(selection.get("blue"), 1, 1, 16)
    if definition.result_shape == "front_back":
        return set(selection) == {"front", "back"} and _valid_pool(
            selection.get("front"), 5, 1, 35
        ) and _valid_pool(selection.get("back"), 2, 1, 12)
    return False


def normalize_count(key: str, count: Any = None) -> int:
    return get_lottery(key).normalize_count(count)
