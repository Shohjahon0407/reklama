import pytest

from yadro.config import ScoringSettings
from yadro.scoring import Scored, risk

CFG = ScoringSettings()


@pytest.mark.parametrize("violations,level", [
    ([], "none"),
    ([Scored("high", 0.7, True)], "high"),
    ([Scored("high", 0.69, True)], "medium"),
    ([Scored("high", 0.4, True)], "medium"),
    ([Scored("high", 0.39, True)], "low"),
    ([Scored("medium", 1.0, True)], "medium"),  # a medium rule never gives "high"
    ([Scored("medium", 0.59, True)], "low"),
    ([Scored("low", 1.0, True)], "low"),
    ([Scored("low", 0.49, True)], "none"),
    ([Scored("info", 1.0, True)], "none"),
    ([Scored("high", 0.99, False)], "none"),  # unverified evidence never counts
    ([Scored("high", 0.99, False), Scored("low", 0.9, True)], "low"),
    ([Scored("medium", 0.9, True), Scored("high", 0.8, True)], "high"),
])
def test_levels(violations, level):
    assert risk(violations, CFG)[0] == level


def test_score_range_and_clamping():
    assert risk([Scored("high", 1.5, True)], CFG) == ("high", 1.0)
    assert risk([Scored("medium", 0.6, True)], CFG)[1] == pytest.approx(0.4)
