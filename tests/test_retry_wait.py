"""Tests for pw_core.utils._retry_wait — the exponential-jitter wait."""

import warnings

import pytest
from tenacity import RetryCallState, Retrying

from pw_core.utils._retry_wait import _scale_keyword, jitter_wait


def _wait_before(wait, attempt: int) -> float:
    state = RetryCallState(retry_object=Retrying(), fn=None, args=(), kwargs={})
    state.attempt_number = attempt
    return wait(state)


def test_builds_without_a_deprecation_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        jitter_wait(2, 30)


@pytest.mark.parametrize("attempt", range(1, 9))
def test_wait_doubles_from_the_scale_plus_up_to_a_second_under_the_cap(attempt):
    seconds = _wait_before(jitter_wait(0.5, 20), attempt)
    grown = 0.5 * 2 ** (attempt - 1)
    assert min(grown, 20) <= seconds <= min(grown + 1, 20)


class _JitterOf91:
    def __init__(self, initial=1, max=30, exp_base=2, jitter=1): ...


class _JitterOf92:
    def __init__(self, initial=1, max=30, exp_base=2, jitter=1, min=0, multiplier=1): ...


def test_a_wait_without_multiplier_takes_its_scale_as_initial():
    assert _scale_keyword(_JitterOf91) == "initial"


def test_a_wait_with_multiplier_takes_its_scale_as_that():
    assert _scale_keyword(_JitterOf92) == "multiplier"
