# -*- coding: utf-8 -*-
"""
GARCH(1,1) Volatility Estimator for Aviator Multipliers.
Computes conditional volatility from log-returns of crash multipliers.
Designed for zero-dependency Python environments.
"""

import math

class GARCH11:
    """
    GARCH(1,1) Model:
    sigma_t^2 = omega + alpha * (e_{t-1})^2 + beta * (sigma_{t-1})^2
    """
    def __init__(self, omega=0.02, alpha=0.10, beta=0.85):
        self.omega = omega
        self.alpha = alpha
        self.beta = beta
        self.variance = 1.0  # Initial variance estimate
        self.last_residual = 0.0

    def update(self, return_val: float) -> float:
        """
        Updates the conditional variance given a new log-return value.
        Clips returns and variance to prevent overflow/explosion.
        """
        # Clip log-return to prevent extreme outlier explosion (e.g. huge multiplier spikes)
        clipped_ret = max(-5.0, min(5.0, return_val))
        self.last_residual = clipped_ret
        
        new_var = self.omega + self.alpha * (clipped_ret ** 2) + self.beta * self.variance
        # Keep variance bounded reasonably
        self.variance = max(0.01, min(100.0, new_var))
        return self.variance

    def forecast(self) -> float:
        """Returns the current standard deviation (volatility forecast)."""
        return math.sqrt(self.variance)
