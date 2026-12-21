"""Populate the HexHelper cache (datasets/ + static/) for packaging.

build_windows_release.py stages a bundled seed from
%LOCALAPPDATA%\\HexHelper\\cache, which a fresh CI runner does not have.
This runs the app's own dataset/static syncers (direct, no proxy) into
that cache dir so the Windows build can proceed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def cache_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "HexHelper" / "cache"
    return Path.home() / ".hex_helper" / "cache"


def main() -> int:
    # CI Windows console defaults to cp1252; sync progress messages are Chinese.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    from hex_helper.data.aramhex_sync import AramHexSyncer
    from hex_helper.data.static_assets import StaticAssetsManager

    cache = cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    print(f"[seed] cache dir: {cache}")

    syncer = AramHexSyncer(cache, proxy_url="")
    desc, local_dir = syncer.sync_dataset(patch="latest", mode="normal", progress_cb=print)
    print(f"[seed] dataset synced: {desc.patch}/{desc.mode} -> {local_dir}")

    static = StaticAssetsManager(cache, proxy_url="")
    static.sync_all(progress_cb=print)
    static_files = sorted(p.name for p in (cache / "static").glob("*.json"))
    print(f"[seed] static synced: {static_files}")
    if not static_files:
        raise RuntimeError("static sync produced no JSON files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
