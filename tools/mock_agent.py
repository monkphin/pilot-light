#!/usr/bin/env python3
"""
Fake PC: the REAL pc/pilot_light_agent.py (same HTTP API, same history recorder), but with
its sensor reading swapped for made-up, plausible numbers for a 5900X + 3090 + custom loop
on a Crosshair VIII Hero.

Use it to build and test the Pi side, or run the whole stack on your Mac, without the PC:
  python3 tools/mock_agent.py                       # port 9876, no token, history in /tmp
  PILOTLIGHT_AGENT_TOKEN=abc python3 tools/mock_agent.py
"""

import math
import os
import random
import sys
import tempfile
import time
import uuid

os.environ.setdefault("PILOTLIGHT_AGENT_HISTORY_DB", os.path.join(tempfile.gettempdir(), "pilot-light-mock-history.db"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc"))
import pilot_light_agent as agent  # noqa: E402

BOOT = str(uuid.uuid4())
START = time.time()


def wave(period, lo, hi, phase=0.0):
    return lo + (hi - lo) * (0.5 + 0.5 * math.sin(2 * math.pi * time.time() / period + phase))


def fake_sample(self=None):
    load = max(0.0, min(100.0, wave(120, 4, 96) + random.uniform(-3, 3)))
    gload = max(0.0, min(100.0, wave(90, 0, 99, 1.3) + random.uniform(-2, 2)))
    w_in = 27 + gload * 0.07 + load * 0.03
    w_out = w_in + 1.2 + gload * 0.035
    tctl = w_in + 14 + load * 0.33
    gtemp = w_in + 7 + gload * 0.14
    per_core = [round(max(0, min(100, load + random.uniform(-30, 30))), 1) for _ in range(24)]
    t = lambda v: {"kind": "temp", "value": round(v, 2)}  # noqa: E731
    fan = lambda v: {"kind": "fan", "value": int(v)}  # noqa: E731
    return {
        "ok": True, "agent": "mock", "history": agent.RECORDER is not None, "ts": time.time(),
        "hostname": "bazzite", "boot_id": BOOT, "uptime_s": round(time.time() - START + 3 * 3600),
        "summary": {
            "cpu_load": round(load, 1), "cpu_temp": round(tctl, 1),
            "gpu_load": round(gload, 1), "gpu_temp": round(gtemp, 1),
            "gpu_power_w": round(28 + gload * 3.3, 1), "gpu_mem_pct": round(12 + gload * 0.45, 1),
            "mem_pct": round(wave(600, 22, 48), 1),
            "net_rx_bps": int(wave(30, 2e4, 4e7)), "net_tx_bps": int(wave(45, 1e4, 3e6)),
        },
        "cpu": {"load": round(load, 1), "per_core": per_core,
                "freq": {"avg_mhz": int(3700 + load * 9), "max_mhz": int(4500 + load * 4)},
                "loadavg": [round(load / 8, 2), round(load / 9, 2), round(load / 10, 2)]},
        "memory": {"total": 68719476736, "used": int(68719476736 * wave(600, 0.22, 0.48))},
        "gpus": [{"name": "NVIDIA GeForce RTX 3090", "temperature_gpu": round(gtemp, 1),
                  "utilization_gpu": round(gload, 1), "power_draw": round(28 + gload * 3.3, 1),
                  "power_limit": 370.0, "fan_speed": None}],
        "disk": {"home": {"total": 2e12, "used": 1.1e12, "used_pct": 55.0}},
        "net": {"rx_bps": int(wave(30, 2e4, 4e7)), "tx_bps": int(wave(45, 1e4, 3e6))},
        "hwmon": {
            "k10temp": {"Tctl": t(tctl), "Tccd1": t(tctl - 3), "Tccd2": t(tctl - 6)},
            "asusec": {"Chipset": t(52 + load * 0.05), "CPU": t(tctl - 4), "Motherboard": t(34),
                       "T_Sensor": t(w_in + 0.3), "VRM": t(41 + load * 0.2), "CPU_Opt": fan(0)},
            # Aqua Computer High Flow NEXT (aquacomputer_d5next driver). Labels as best known: verify on the real PC.
            "highflownext": {"Coolant temp": t(w_out), "External sensor": t(w_in),
                             "Flow [dL/h]": fan(1850 + random.uniform(-25, 25)),
                             "Dissipated power": {"kind": "power", "value": round(40 + load * 1.2 + gload * 3.1, 1)},
                             "+5V voltage": {"kind": "in", "value": 5.02}},
            "nct6798": {"fan1": fan(0), "fan2": fan(820 + load * 4), "fan3": fan(760 + gload * 5),
                        "fan4": fan(3150 + random.uniform(-20, 20)), "fan5": fan(0)},
            "nvme": {"Composite": t(38 + load * 0.05)},
        },
    }


if __name__ == "__main__":
    agent.Sampler.sample = fake_sample
    agent.SAMPLER.nvsmi = "mock"
    agent.SAMPLER._prev_t = 0.0  # record from the first sample
    print("mock PC (real agent code, fake sensors)", flush=True)
    agent.main()
