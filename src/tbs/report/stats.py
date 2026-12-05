"""Statistics: risk bounds, flakiness, volatility reports."""

from __future__ import annotations


def clopper_pearson_upper(misses: int, trials: int, alpha: float = 0.05) -> float | None:
    """One-sided Clopper-Pearson upper confidence bound on the false-skip rate.

    With 0 misses in n audits this is 1 - alpha^(1/n) (the 'rule of three'
    generalization): you need ~3,000 clean audits to claim <= 0.1%.
    Pure-python bisection on the binomial tail — no scipy needed.
    """
    if trials == 0:
        return None
    if misses == 0:
        return 1.0 - alpha ** (1.0 / trials)

    def binom_cdf_le(k: int, n: int, p: float) -> float:
        """P[X <= k] for X ~ Binomial(n, p), computed in log space."""
        import math

        total = 0.0
        for i in range(k + 1):
            total += math.exp(
                math.lgamma(n + 1)
                - math.lgamma(i + 1)
                - math.lgamma(n - i + 1)
                + i * math.log(p)
                + (n - i) * math.log(1 - p)
            )
        return total

    lo, hi = misses / trials, 1.0
    for _ in range(60):  # bisection: find p where P[X <= misses | p] = alpha
        mid = (lo + hi) / 2
        if binom_cdf_le(misses, trials, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def format_risk(n_audits: int, total_missed: int) -> str:
    bound = clopper_pearson_upper(total_missed, n_audits)
    if bound is None:
        return "risk: no audits recorded yet — run `tbs audit base..head` first"
    return (
        f"risk: {total_missed} false skip(s) in {n_audits} audit(s) -> "
        f"95% CI upper bound on false-skip rate: {bound:.4%}"
    )
