#!/usr/bin/env python3
"""
WiFi motion detector for Android (Termux).

People moving between your phone and your WiFi router make the signal
strength (RSSI) wobble. This script watches it and tells you when the room
goes from still to moving. Real RF sensing, no extra hardware.

Setup (once, in Termux):
    pkg install python termux-api
    # also install the "Termux:API" app (same place you got Termux)
    # and give it Location permission (Android needs it to read WiFi info)

Run:
    python wifi_motion.py                 # watch, with live graph
    python wifi_motion.py --vibrate --notify
    python wifi_motion.py --demo          # try it with fake data
    python wifi_motion.py --help
"""
import argparse, csv, json, math, os, random, shutil, statistics, subprocess, sys, time
from collections import deque

# ---------- signal readers ----------
def read_proc():
    """Fast path: /proc/net/wireless (works on some phones/kernels)."""
    try:
        with open('/proc/net/wireless') as f:
            for line in f.readlines()[2:]:
                parts = line.split()
                if len(parts) > 3 and parts[0].endswith(':'):
                    lvl = float(parts[3].rstrip('.'))
                    if lvl > 0: lvl -= 256          # some kernels report unsigned
                    if -100 < lvl < 0: return lvl
    except (OSError, ValueError):
        pass
    return None

def read_termux():
    """Termux:API path: termux-wifi-connectioninfo (about 1-3 readings/s)."""
    try:
        out = subprocess.run(['termux-wifi-connectioninfo'], capture_output=True, text=True, timeout=8).stdout
        d = json.loads(out)
        rssi = d.get('rssi')
        if d.get('supplicant_state') not in (None, 'COMPLETED') or rssi in (None, -127):
            return None
        return float(rssi)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None

class DemoReader:
    """Fake room: still, then someone walks (20-32 s), then someone stands in the path (45-60 s)."""
    def __init__(self, fast):
        self.t = 0.0; self.dt = 0.4; self.fast = fast
    def __call__(self):
        if not self.fast: time.sleep(self.dt)
        self.t += self.dt; t = self.t
        base = -55 + random.gauss(0, 0.6)
        if 20 < t < 32: base += 4 * math.sin(t * 3.1) + random.gauss(0, 2.0)
        if 45 < t < 60: base -= 7
        return float(round(base))
    def now(self): return self.t

# ---------- detector ----------
class Detector:
    def __init__(self, rate, sens, calib_s):
        self.win = deque(maxlen=max(4, round(rate * 4)))       # ~4 s window
        self.calib_n = max(8, round(rate * calib_s))
        self.calib = []
        self.mean = self.std = None
        self.sens = sens
    def feed(self, v):
        if self.mean is None:
            self.calib.append(v)
            if len(self.calib) >= self.calib_n:
                self.mean = statistics.fmean(self.calib)
                self.std = max(0.5, statistics.pstdev(self.calib))
            return 'calibrating', 0.0
        self.win.append(v)
        if len(self.win) < self.win.maxlen // 2:
            return 'quiet', 0.0
        wstd = statistics.pstdev(self.win)
        wmean = statistics.fmean(self.win)
        score = wstd / self.std                                  # how much more it wobbles than the still room
        if score > 2.2 * self.sens and wstd >= 1.2:
            return 'moving', score
        if abs(wmean - self.mean) > max(5.0, 4 * self.std) * self.sens and wstd < 2.0:
            return 'changed', score                               # steady but different: someone standing in the path, or a door moved
        # quiet: let the baseline follow slow drift
        self.mean += 0.02 * (wmean - self.mean)
        return 'quiet', score

# ---------- output helpers ----------
C = {'quiet': '\033[32m', 'moving': '\033[91m', 'changed': '\033[93m', 'calibrating': '\033[36m', 'end': '\033[0m', 'dim': '\033[2m'}
LABEL = {'quiet': 'still', 'moving': 'MOVEMENT', 'changed': 'signal shifted', 'calibrating': 'learning'}

def bar(v, lo=-90, hi=-30, width=None):
    width = width or max(10, min(40, shutil.get_terminal_size((60, 20)).columns - 34))
    n = int(round((min(hi, max(lo, v)) - lo) / (hi - lo) * width))
    return '█' * n + '·' * (width - n)

def alert(args, kind, when):
    msg = 'Movement detected' if kind == 'moving' else 'WiFi signal changed (someone standing in the way?)'
    if args.vibrate: subprocess.run(['termux-vibrate', '-d', '400'], capture_output=True)
    if args.notify: subprocess.run(['termux-notification', '--id', 'wifimotion', '--title', 'WiFi motion', '--content', f'{msg} at {when}'], capture_output=True)
    if args.speak: subprocess.run(['termux-tts-speak', msg], capture_output=True)

def main():
    ap = argparse.ArgumentParser(description='Detect movement from WiFi signal strength (Termux).')
    ap.add_argument('--sens', type=float, default=1.0, help='sensitivity: 0.7 = more sensitive, 1.5 = less (default 1.0)')
    ap.add_argument('--calib', type=float, default=20, help='seconds to learn the still room (default 20)')
    ap.add_argument('--vibrate', action='store_true', help='vibrate on movement')
    ap.add_argument('--notify', action='store_true', help='show an Android notification on movement')
    ap.add_argument('--speak', action='store_true', help='say it out loud')
    ap.add_argument('--log', metavar='FILE', help='save every reading to a CSV file')
    ap.add_argument('--demo', action='store_true', help='use simulated data (no WiFi needed)')
    ap.add_argument('--fast', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--duration', type=float, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.demo:
        demo = DemoReader(args.fast); reader, src, clock = demo, 'demo data', demo.now
    elif read_proc() is not None:
        reader, src, clock = read_proc, '/proc/net/wireless', time.monotonic
    elif shutil.which('termux-wifi-connectioninfo'):
        if read_termux() is None:
            sys.exit('Could not read WiFi signal. Check that:\n'
                     '  - WiFi is on and connected\n'
                     '  - the Termux:API app is installed\n'
                     '  - Termux:API has Location permission (Android settings > Apps > Termux:API)')
        reader, src, clock = read_termux, 'Termux:API', time.monotonic
    else:
        sys.exit('No way to read WiFi signal found.\nRun:  pkg install termux-api\nand install the Termux:API app.')

    # measure how fast we can read
    t0 = clock(); probe = [reader() for _ in range(5)]
    rate = 5 / max(0.05, clock() - t0) if not args.fast else 2.5
    probe = [p for p in probe if p is not None]
    print(f'Reading WiFi signal from {src} at about {rate:.1f} readings/s.')
    if rate < 0.7: print(C['dim'] + 'That is slow; quick movements may be missed.' + C['end'])
    print(f'Keep the room still for {args.calib:.0f} s while it learns. Ctrl+C to stop.\n')

    det = Detector(rate, args.sens, args.calib)
    for p in probe: det.feed(p)
    logf = open(args.log, 'w', newline='') if args.log else None
    logw = csv.writer(logf) if logf else None
    if logw: logw.writerow(['time', 'rssi_dbm', 'state', 'score'])
    prev, last_alert, events, start = 'calibrating', -1e9, 0, clock()
    try:
        while True:
            v = reader()
            if v is None:
                print(C['dim'] + 'no reading (WiFi disconnected?)' + C['end']); time.sleep(1); continue
            st, score = det.feed(v)
            now = clock(); stamp = time.strftime('%H:%M:%S') if not args.demo else f'{now:6.1f}s'
            if prev == 'calibrating' and st != 'calibrating':
                print(f"{C['quiet']}Learned: still room ≈ {det.mean:.0f} dBm ± {det.std:.1f}. Watching…{C['end']}")
            print(f"{stamp}  {v:4.0f} dBm  {bar(v)}  {C[st]}{LABEL[st]}{C['end']}")
            if st in ('moving', 'changed') and st != prev and now - last_alert > 10:
                events += 1; last_alert = now; alert(args, st, stamp)
                print(f"{C[st]}  >>> {('Movement detected' if st == 'moving' else 'Signal shifted and stayed (someone in the way, or a door moved)')}{C['end']}")
            if logw: logw.writerow([time.strftime('%Y-%m-%d %H:%M:%S'), v, st, f'{score:.2f}'])
            prev = st
            if args.duration and now - start >= args.duration: break
    except KeyboardInterrupt:
        pass
    finally:
        if logf: logf.close(); print(f'\nSaved readings to {args.log}')
        print(f'\nStopped. {events} event(s) detected.')

if __name__ == '__main__':
    main()
