# -*- coding: utf-8 -*-
"""
Proactive Idle Behavior (Phase 4).

Runs low-frequency harmless mouse moves, small scrolls, and optional blank-area
micro-errors strictly during idle windows (verified via `is_busy_cb`) so it
never interferes with live rounds, active betting sequences, or page reloads.
"""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Callable, Optional

logger = logging.getLogger("IdleBehavior")


class IdleBehavior:
    """Background task adding low-frequency harmless UI activity while idle."""

    def __init__(
        self,
        page_provider: Callable[[], object],
        is_busy_cb: Optional[Callable[[], bool]] = None,
        rng: Optional[random.Random] = None,
        micro_error_enabled: bool = False,
        min_interval_sec: float = 20.0,
        max_interval_sec: float = 90.0,
    ) -> None:
        self._page_provider = page_provider
        self._is_busy_cb = is_busy_cb or (lambda: False)
        self.rng = rng or random.Random()
        self.micro_error_enabled = bool(micro_error_enabled)
        self.min_interval_sec = max(0.05, float(min_interval_sec))
        self.max_interval_sec = max(self.min_interval_sec, float(max_interval_sec))
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self.actions_performed = 0

    async def _perform_once(self) -> bool:
        if self._is_busy_cb():
            return False
        page = self._page_provider() if callable(self._page_provider) else self._page_provider
        if page is None:
            return False
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                return False
        except Exception:
            return False

        vp = getattr(page, "viewport_size", None) or {"width": 1900, "height": 1000}
        width = max(200, int(vp.get("width", 1900)))
        height = max(200, int(vp.get("height", 1000)))

        choices = ["move", "scroll", "hover"]
        if self.micro_error_enabled:
            choices.append("micro_error")
        choice = self.rng.choice(choices)

        if choice == "move":
            x = self.rng.randint(50, max(51, width - 50))
            y = self.rng.randint(50, max(51, height - 50))
            await page.mouse.move(x, y, steps=self.rng.randint(8, 25))
        elif choice == "scroll":
            delta = self.rng.choice([-1, 1]) * self.rng.randint(40, 200)
            await page.mouse.wheel(0, delta)
        elif choice == "hover":
            x = self.rng.randint(100, min(400, width - 20))
            y = self.rng.randint(100, min(400, height - 20))
            await page.mouse.move(x, y, steps=self.rng.randint(5, 12))
        elif choice == "micro_error":
            # Only click safe outer top margin (blank chrome area) and nudge back
            x = self.rng.randint(8, min(40, width - 10))
            y = self.rng.randint(8, min(28, height - 10))
            await page.mouse.move(x, y, steps=self.rng.randint(6, 14))
            await page.mouse.click(x, y)
            await asyncio.sleep(self.rng.uniform(0.2, 0.6))
            await page.mouse.wheel(0, self.rng.choice([-1, 1]) * self.rng.randint(30, 80))

        self.actions_performed += 1
        return True

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.rng.uniform(self.min_interval_sec, self.max_interval_sec))
                if not self._running:
                    break
                await self._perform_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("IdleBehavior note: %s", e)

    def start(self) -> None:
        if self._running and self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
