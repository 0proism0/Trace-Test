"""Statistics: risk bounds, flakiness, volatility reports."""

from __future__ import annotations


def clopper_pearson_upper(misses: int, trials: int, alpha: float = 0.05) -> float | None:
    """One-sided Clopper-Pearson upper confidence bound."""
    import math

    # Validate inputs
    if trials < 0 or misses < 0 or misses > trials:
        raise ValueError("Invalid number of trials or misses")

    if not 0 < alpha < 1:
        raise ValueError("Invalid alpha")

    # Boundary cases
    if trials == 0:
        return None
    if misses >= trials:
        return 1.0  # 全部审计都有遗漏：上界为 1，而不是 log(0) 崩溃

    if misses == 0:
        return 1.0 - alpha ** (1.0 / trials)

    def binom_cdf_le(k: int, n: int, p: float) -> float:
        """P[X <= k] for X ~ Binomial(n, p)."""

        if p <= 0:
            return 1.0

        if p >= 1:
            return 1.0 if k >= n else 0.0

        p = min(max(p, 1e-12), 1.0 - 1e-12)  # 防止 log(0)
        total = 0.0

        for i in range(k + 1):
            total += math.exp(
                math.lgamma(n + 1)
                - math.lgamma(i + 1)
                - math.lgamma(n - i + 1)
                + i * math.log(p)
                + (n - i) * math.log1p(-p)
            )

        return total

    lo, hi = misses / trials, 1.0

    for _ in range(60):
        mid = (lo + hi) / 2

        if binom_cdf_le(misses, trials, mid) > alpha:
            lo = mid
        else:
            hi = mid

    return (lo + hi) / 2


def format_risk(n_audits: int, n_audits_with_miss: int, total_missed: int | None = None) -> str:
    """Risk report. The binomial event is AN AUDIT WITH >=1 MISS
    (评审 #1), not the number of missed tests."""
    bound = clopper_pearson_upper(n_audits_with_miss, n_audits)
    if bound is None:
        return "risk: no audits recorded yet — run `tbs audit base..head` first"
    detail = f" ({total_missed} missed tests total)" if total_missed is not None else ""
    return (
        f"risk: {n_audits_with_miss}/{n_audits} audits had false skips{detail} -> "
        f"95% CI upper bound on P(audit misses >= 1 test): {bound:.4%}"
    )


def unseen_probability_bound(n_stable_runs: int, alpha: float = 0.05) -> float:
    """未观测依赖概率的单侧上界（评审 #2）。

    若某个以概率 p 出现的依赖在连续 n 次独立同分布运行中从未出现，
    则 P(观测不到) = (1-p)^n；令其为 alpha 得 p 的 95% 上界：
        p <= 1 - alpha^(1/n)   （rule of three 的推广，n 大时约 3/n）

    注意：轨迹完全相同（Jaccard=1）不代表依赖已经找全。1% 的依赖在
    10 次运行中不被发现的概率仍高达 0.99^10 ≈ 90.4%。
    """
    if n_stable_runs <= 0:
        return 1.0
    return 1.0 - alpha ** (1.0 / n_stable_runs)


def fisher_exact_greater(head_fail: int, head_pass: int, base_fail: int, base_pass: int) -> float:
    """Fisher 精确检验（单侧，greater）：代码修改后失败率是否显著升高。

    2x2 表:  head = [fail, pass], base = [fail, pass]
    在原假设（两组失败率相同）下，给定边际合计，观测到 head_fail >=
    实际值的超几何概率。用于评审 #6：flaky 测试也可能发生真回归。
    数据不足（如修改后仅运行一次）时返回 1.0 —— 证据不足，不断言。
    """
    import math

    n = head_fail + head_pass + base_fail + base_pass
    k = head_fail + base_fail  # 总失败数
    n1 = head_fail + head_pass  # head 组总数
    if n == 0 or k == 0:
        return 1.0

    def log_comb(a: int, b: int) -> float:
        return math.lgamma(a + 1) - math.lgamma(b + 1) - math.lgamma(a - b + 1)

    denom = log_comb(n, n1)
    p_value = 0.0
    for x in range(head_fail, min(k, n1) + 1):
        if k - x > n - n1:
            continue
        p_value += math.exp(log_comb(k, x) + log_comb(n - k, n1 - x) - denom)
    return min(1.0, p_value)


def canary_detection_probability(n: int, f: int, k: int) -> float:
    """Probability of detecting at least one failing test."""
    import math

    if n < 0 or not 0 <= f <= n or not 0 <= k <= n:
        raise ValueError("Invalid sampling parameters")

    if f == 0 or k == 0:
        return 0.0

    if k > n - f:
        return 1.0

    return 1.0 - math.comb(n - f, k) / math.comb(n, k)


def minimum_canary_count(n: int, f: int, target: float = 0.95) -> int:
    """Minimum sample size for a target detection probability."""

    if n < 0 or not 0 <= f <= n:
        raise ValueError("Invalid sampling parameters")

    if not 0 < target <= 1:
        raise ValueError("Invalid target probability")

    if f == 0:
        raise ValueError("No failing tests to detect")

    lo, hi = 0, n

    while lo < hi:
        mid = (lo + hi) // 2

        if canary_detection_probability(n, f, mid) >= target:
            hi = mid
        else:
            lo = mid + 1

    return lo
