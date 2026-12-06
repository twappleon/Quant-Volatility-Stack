"""
Quant Volatility Stack — Core Mathematical Models
1. Realized Variance (RV_1, RV_5, RV_15)
2. HAR Volatility Model: ln(v_tau) = b0 + b1*ln(RV_1) + b5*ln(RV_5) + b15*ln(RV_15)
3. Student-t Fair Value Model: p_Up = 1 - T_nu((ln(K/S) - mu_tau) / s_tau)
4. OLS Calibration for HAR parameters
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for incomplete beta function (Lentz's method)."""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-30

    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d

    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c

        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break

    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def student_t_cdf(t_val: float, nu: float) -> float:
    """Exact Student-t cumulative distribution function T_nu(t_val)."""
    if nu <= 0:
        raise ValueError("Degrees of freedom nu must be > 0")
    if math.isnan(t_val):
        return 0.5
    if t_val == 0.0:
        return 0.5
    x = nu / (nu + t_val * t_val)
    ib = betainc(0.5 * nu, 0.5, x)
    if t_val > 0:
        return 1.0 - 0.5 * ib
    return 0.5 * ib


@dataclass
class HARParams:
    beta_0: float = -0.35
    beta_1: float = 0.42
    beta_5: float = 0.34
    beta_15: float = 0.21

    def to_dict(self) -> dict[str, float]:
        return {
            "beta_0": round(self.beta_0, 4),
            "beta_1": round(self.beta_1, 4),
            "beta_5": round(self.beta_5, 4),
            "beta_15": round(self.beta_15, 4),
        }


@dataclass
class ValuationResult:
    rv_1: float
    rv_5: float
    rv_15: float
    ln_v_tau: float
    v_tau: float
    s_tau: float
    mu_tau: float
    z_score: float
    p_up: float
    p_down: float
    implied_vol_ann: float


def compute_realized_variance(
    prices: Sequence[float],
    window_samples: int,
    floor: float = 1e-10,
) -> float:
    """
    Compute realized variance RV_w = sum(r_i^2) over the last `window_samples` prices,
    scaled to per-minute variance rate so RV_1, RV_5, RV_15 are comparable.
    """
    if len(prices) < 2:
        return floor
    slice_prices = prices[-min(len(prices), window_samples + 1) :]
    sq_sum = 0.0
    n = 0
    for i in range(1, len(slice_prices)):
        p0, p1 = slice_prices[i - 1], slice_prices[i]
        if p0 > 0 and p1 > 0:
            r = math.log(p1 / p0)
            sq_sum += r * r
            n += 1
    if n == 0:
        return floor
    # Normalize by number of intervals so RV_1, RV_5, RV_15 represent mean-scaled variance
    # multiplied by a 60-tick (1-minute) reference horizon
    per_step = sq_sum / n
    return max(per_step * 60.0, floor)


def har_predict_variance(
    rv_1: float,
    rv_5: float,
    rv_15: float,
    tau_seconds: float,
    horizon_seconds: float,
    params: HARParams,
) -> tuple[float, float]:
    """
    HAR Volatility Model:
    ln(v_base) = beta_0 + beta_1*ln(RV_1) + beta_5*ln(RV_5) + beta_15*ln(RV_15)
    Scales base 1-minute variance to remaining contract time tau_seconds.
    Returns (ln_v_tau, v_tau).
    """
    eps = 1e-12
    ln_rv1 = math.log(max(rv_1, eps))
    ln_rv5 = math.log(max(rv_5, eps))
    ln_rv15 = math.log(max(rv_15, eps))

    ln_v_1m = (
        params.beta_0
        + params.beta_1 * ln_rv1
        + params.beta_5 * ln_rv5
        + params.beta_15 * ln_rv15
    )
    # Clamp exponent for numerical stability
    ln_v_1m = max(min(ln_v_1m, -1.0), -25.0)
    tau_minutes = max(tau_seconds, 1.0) / 60.0
    v_tau = math.exp(ln_v_1m) * tau_minutes
    ln_v_tau = math.log(max(v_tau, eps))
    return ln_v_tau, v_tau


def student_t_valuation(
    spot: float,
    strike: float,
    tau_seconds: float,
    horizon_seconds: float,
    prices: Sequence[float],
    har_params: HARParams,
    nu: float = 4.5,
    mu_annual: float = 0.0,
    samples_per_minute: int = 60,
    min_vol_ann: float = 0.0,
) -> ValuationResult:
    """
    Compute HAR volatility + Student-t fair probability p_Up and p_Down.
    p_Up = 1 - T_nu((ln(K / S) - mu_tau) / s_tau)
    """
    rv_1 = compute_realized_variance(prices, samples_per_minute * 1)
    rv_5 = compute_realized_variance(prices, samples_per_minute * 5)
    rv_15 = compute_realized_variance(prices, samples_per_minute * 15)

    ln_v_tau, v_tau = har_predict_variance(
        rv_1, rv_5, rv_15, tau_seconds, horizon_seconds, har_params
    )

    if min_vol_ann > 0.0:
        tau_min_eff = max(tau_seconds, 1.0) / 60.0
        min_v_1m = (min_vol_ann ** 2) / 525600.0
        if (v_tau / tau_min_eff) < min_v_1m:
            v_tau = min_v_1m * tau_min_eff
            ln_v_tau = math.log(max(v_tau, 1e-12))

    # Scale parameter s_tau for Student-t with nu > 2: Var = s^2 * nu / (nu - 2)
    nu_eff = max(nu, 2.05)
    s_tau = math.sqrt(max(v_tau * (nu_eff - 2.0) / nu_eff, 1e-12))

    # Expected log return over remaining time tau
    year_seconds = 365.0 * 24.0 * 3600.0
    mu_tau = mu_annual * (max(tau_seconds, 0.0) / year_seconds)

    log_moneyness = math.log(max(strike, 1e-9) / max(spot, 1e-9))
    z_score = (log_moneyness - mu_tau) / s_tau
    z_score = max(min(z_score, 12.0), -12.0)

    p_up = 1.0 - student_t_cdf(z_score, nu_eff)
    p_up = max(min(p_up, 0.995), 0.005)
    p_down = 1.0 - p_up

    # Annualized implied volatility from 1m variance
    tau_min = max(tau_seconds, 1.0) / 60.0
    v_1m = v_tau / tau_min
    implied_vol_ann = math.sqrt(max(v_1m * 525600.0, 0.0))

    return ValuationResult(
        rv_1=rv_1,
        rv_5=rv_5,
        rv_15=rv_15,
        ln_v_tau=ln_v_tau,
        v_tau=v_tau,
        s_tau=s_tau,
        mu_tau=mu_tau,
        z_score=z_score,
        p_up=p_up,
        p_down=p_down,
        implied_vol_ann=implied_vol_ann,
    )


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve Ax = b using Gauss-Jordan elimination with partial pivoting."""
    n = len(b)
    mat = [row[:] + [b[i]] for i, row in enumerate(a)]

    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(mat[r][col]))
        mat[col], mat[pivot] = mat[pivot], mat[col]
        if abs(mat[col][col]) < 1e-12:
            raise ValueError("Singular matrix in OLS calibration")
        div = mat[col][col]
        for j in range(col, n + 1):
            mat[col][j] /= div
        for r in range(n):
            if r != col:
                factor = mat[r][col]
                for j in range(col, n + 1):
                    mat[r][j] -= factor * mat[col][j]

    return [mat[i][n] for i in range(n)]


def calibrate_har_ols(
    rv1_list: Sequence[float],
    rv5_list: Sequence[float],
    rv15_list: Sequence[float],
    target_v_list: Sequence[float],
    ridge: float = 0.5,
) -> HARParams:
    """
    Calibrate HAR parameters [beta_0, beta_1, beta_5, beta_15] via Ridge-regularized OLS
    on log-variances: ln(v_target) = b0 + b1*ln(RV1) + b5*ln(RV5) + b15*ln(RV15).
    """
    n = min(len(rv1_list), len(rv5_list), len(rv15_list), len(target_v_list))
    if n < 10:
        return HARParams()

    eps = 1e-12
    xtx = [[0.0] * 4 for _ in range(4)]
    xty = [0.0] * 4

    for i in range(n):
        row = [
            1.0,
            math.log(max(rv1_list[i], eps)),
            math.log(max(rv5_list[i], eps)),
            math.log(max(rv15_list[i], eps)),
        ]
        y = math.log(max(target_v_list[i], eps))
        for r in range(4):
            xty[r] += row[r] * y
            for c in range(4):
                xtx[r][c] += row[r] * row[c]

    for d in range(1, 4):
        xtx[d][d] += ridge * n * 0.05

    betas = _solve_linear_system(xtx, xty)
    # Guard against collinearity explosion while allowing realistic negative ln(v_1m) intercepts
    b0 = max(-12.0, min(2.0, betas[0]))
    b1 = max(0.05, min(0.8, betas[1]))
    b5 = max(0.05, min(0.8, betas[2]))
    b15 = max(0.05, min(0.8, betas[3]))
    return HARParams(
        beta_0=b0,
        beta_1=b1,
        beta_5=b5,
        beta_15=b15,
    )
