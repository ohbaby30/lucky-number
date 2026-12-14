from __future__ import annotations

import secrets
from typing import Any

from lottery import get_lottery


class RandomNumberService:
    """Generate lottery selections without reading draw data or legacy engines."""

    def __init__(self, rng: Any | None = None) -> None:
        self.rng = rng or secrets.SystemRandom()

    def recommend(self, lottery: str, count: Any = None) -> dict[str, Any]:
        definition = get_lottery(lottery)
        normalized_count = definition.normalize_count(count)

        if definition.key == "kl8":
            numbers = self._sample(1, 80, normalized_count)
            return {"selection": {"numbers": numbers}, "play_type": f"快乐8随机{normalized_count}码"}
        if definition.key == "ssq":
            return {
                "selection": {
                    "red": self._sample(1, 33, 6),
                    "blue": self._sample(1, 16, 1),
                },
                "play_type": "双色球随机6+1",
            }
        return {
            "selection": {
                "front": self._sample(1, 35, 5),
                "back": self._sample(1, 12, 2),
            },
            "play_type": "大乐透随机5+2",
        }

    def _sample(self, minimum: int, maximum: int, count: int) -> list[int]:
        return sorted(self.rng.sample(range(minimum, maximum + 1), count))
