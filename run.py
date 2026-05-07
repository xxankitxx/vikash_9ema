#!/usr/bin/env python3
"""
EMA9 Simple — Launcher.
"""
import multiprocessing as mp
import sys
import time

if __name__ == "__main__":
    mp.freeze_support()
    print("Loading ICICI connection...", end="", flush=True)
    t0 = time.time()
    try:
        from breeze_connect import BreezeConnect
        print(f" done ({time.time()-t0:.1f}s)")
    except Exception as e:
        print(f"\nFATAL: breeze_connect failed: {e}")
        sys.exit(1)
    from trader import main
    main()
