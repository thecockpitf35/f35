# -*- coding: utf-8 -*-
"""
Coherent Per-Session Browser Fingerprint Generator (Phases 2 & 5).

Generates internally consistent browser fingerprint profiles once per session
so UA, platform, locale, timezone, viewport/screen, hardwareConcurrency,
deviceMemory, and WebGL vendor/renderer remain stable throughout a session and
differentiate across consecutive sessions.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import sys
from typing import Callable, Optional

# Only used when spoof_user_agent=True is explicitly enabled.
CHROME_VERSIONS = [
    "131.0.0.0",
    "132.0.0.0",
    "133.0.0.0",
    "134.0.0.0",
    "135.0.0.0",
    "136.0.0.0",
]

# Keep Nairobi timezone aligned with scraper_rebuilt._NAIROBI_TZ and SportPesa KE.
OS_PROFILES = [
    ("Windows NT 10.0; Win64; x64", "Win32", "Africa/Nairobi", "en-US"),
    ("Windows NT 10.0; Win64; x64", "Win32", "Africa/Nairobi", "en-GB"),
    ("Macintosh; Intel Mac OS X 10_15_7", "MacIntel", "Africa/Nairobi", "en-US"),
    ("Macintosh; Intel Mac OS X 10_15_7", "MacIntel", "Africa/Nairobi", "en-GB"),
    ("X11; Linux x86_64", "Linux x86_64", "Africa/Nairobi", "en-US"),
]

SCREEN_POOL = [
    (1920, 1080),
    (1904, 1078),
    (1912, 1072),
    (1896, 1066),
    (1888, 1052),
    (1680, 1050),
    (1600, 900),
]

WEBGL_PROFILES = [
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 Ti Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 Series Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
]

MAC_WEBGL_PROFILES = [
    ("Google Inc. (Apple)", "ANGLE (Apple, Apple M1, OpenGL 4.1)"),
    ("Google Inc. (Apple)", "ANGLE (Apple, Apple M2, OpenGL 4.1)"),
    ("Google Inc. (Intel Inc.)", "ANGLE (Intel Inc., Intel(R) Iris(TM) Plus Graphics 655, OpenGL 4.1)"),
]

LINUX_WEBGL_PROFILES = [
    ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 630 (CFL GT2), OpenGL 4.6)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 Ti/PCIe/SSE2, OpenGL 4.6)"),
]


def detect_host_platform() -> str:
    """Return the navigator.platform label matching the current host OS."""
    if os.name == "nt":
        return "Win32"
    if sys.platform == "darwin":
        return "MacIntel"
    return "Linux x86_64"


def generate_fingerprint(
    seed: Optional[str] = None,
    timezone_id: str = "Africa/Nairobi",
    prefer_platform: Optional[str] = None,
) -> dict:
    """
    Generate a coherent fingerprint dict.
    Deterministic when `seed` is provided; random otherwise.
    """
    rng = random.Random(seed) if seed is not None else random.SystemRandom()
    chrome = rng.choice(CHROME_VERSIONS)

    candidates = OS_PROFILES
    if prefer_platform:
        plat_l = prefer_platform.lower()
        filtered = [p for p in OS_PROFILES if plat_l in p[1].lower() or plat_l in p[0].lower()]
        if filtered:
            candidates = filtered

    os_str, platform, _default_tz, locale = rng.choice(candidates)
    width, height = rng.choice(SCREEN_POOL)
    if platform == "MacIntel":
        webgl_pool = MAC_WEBGL_PROFILES
    elif "Linux" in platform:
        webgl_pool = LINUX_WEBGL_PROFILES
    else:
        webgl_pool = WEBGL_PROFILES
    webgl_vendor, webgl_renderer = rng.choice(webgl_pool)
    hw_concurrency = rng.choice([4, 6, 8, 12, 16])
    device_memory = rng.choice([4, 8, 16])

    ua = (
        f"Mozilla/5.0 ({os_str}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{chrome} Safari/537.36"
    )
    raw_seed = (
        str(seed)
        if seed is not None
        else hashlib.sha256(
            f"{ua}|{platform}|{locale}|{width}x{height}|{hw_concurrency}|{device_memory}|{webgl_renderer}".encode("utf-8")
        ).hexdigest()[:16]
    )
    return {
        "user_agent": ua,
        "platform": platform,
        "locale": locale,
        "timezone": timezone_id,
        "viewport": {"width": width, "height": height},
        "screen": {"width": width, "height": height},
        "hardware_concurrency": hw_concurrency,
        "device_memory": device_memory,
        "webgl_vendor": webgl_vendor,
        "webgl_renderer": webgl_renderer,
        "seed": raw_seed,
    }


def choose_non_correlated_fingerprint(
    last_fp: Optional[dict],
    should_rotate_fn: Optional[Callable[[Optional[dict], dict], bool]] = None,
    max_attempts: int = 8,
    timezone_id: str = "Africa/Nairobi",
    prefer_platform: Optional[str] = None,
) -> dict:
    """Generate a fingerprint that differs cleanly from the previous session."""
    candidate = generate_fingerprint(timezone_id=timezone_id, prefer_platform=prefer_platform)
    if not last_fp or should_rotate_fn is None:
        return candidate
    for _ in range(max(1, int(max_attempts))):
        if should_rotate_fn(last_fp, candidate):
            return candidate
        candidate = generate_fingerprint(timezone_id=timezone_id, prefer_platform=prefer_platform)
    return candidate


def build_stealth_init_script(fp: dict) -> str:
    """
    Build a minimal, coherent init script aligning navigator/screen properties
    with the active session fingerprint dict.
    """
    cfg_json = json.dumps(
        {
            "platform": fp.get("platform", "Win32"),
            "hardwareConcurrency": int(fp.get("hardware_concurrency", 8)),
            "deviceMemory": int(fp.get("device_memory", 8)),
            "screenW": int((fp.get("screen") or {}).get("width", 1920)),
            "screenH": int((fp.get("screen") or {}).get("height", 1080)),
            "languages": [fp.get("locale", "en-US"), "en"],
        }
    )
    return f"""(() => {{
    const fp = {cfg_json};
    const defineSafe = (obj, prop, getter) => {{
        try {{
            Object.defineProperty(obj, prop, {{ get: getter, configurable: true }});
        }} catch (_) {{}}
    }};
    defineSafe(navigator, 'platform', () => fp.platform);
    defineSafe(navigator, 'hardwareConcurrency', () => fp.hardwareConcurrency);
    defineSafe(navigator, 'deviceMemory', () => fp.deviceMemory);
    defineSafe(navigator, 'languages', () => fp.languages.slice());
    defineSafe(screen, 'width', () => fp.screenW);
    defineSafe(screen, 'height', () => fp.screenH);
    defineSafe(screen, 'availWidth', () => fp.screenW);
    defineSafe(screen, 'availHeight', () => Math.max(400, fp.screenH - 40));
}})();"""
