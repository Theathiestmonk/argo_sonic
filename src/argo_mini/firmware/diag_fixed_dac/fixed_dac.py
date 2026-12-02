#!/usr/bin/env python3
"""Usage: python3 fixed_dac.py <left_dac> <right_dac> [seconds]   (Ctrl+C stops)"""
import serial, sys, time

if len(sys.argv) < 3:
    sys.exit(__doc__)
dl, dr = int(sys.argv[1]), int(sys.argv[2])
secs = float(sys.argv[3]) if len(sys.argv) > 3 else 2.0
s = serial.Serial(); s.port = '/dev/esp32'; s.baudrate = 115200; s.timeout = 0.2
s.dtr = False; s.rts = False; s.exclusive = True; s.open()

def line():
    return s.readline().decode(errors='ignore').strip()

# let any reset-on-open finish, then confirm the diagnostic sketch is on the board
time.sleep(6); s.reset_input_buffer()
rows = []
try:
    s.write(f'T {dl} {dr} {secs}\n'.encode())
    end = time.time() + secs + 4
    started = False
    while time.time() < end:
        t = line()
        if t.startswith('GO '):
            started = True; print(t)
        elif t.startswith('H ') and len(t.split()) == 14:
            rows.append([int(x) for x in t.split()[1:]])
        elif t == 'DONE':
            break
    if not started:
        sys.exit('No reply. Is the diag_fixed_dac sketch flashed?')
finally:
    s.write(b'S\n'); s.flush()

print('\n  time   LEFT ticks/s  RIGHT ticks/s')
for a, b in zip(rows, rows[1:]):
    dt = (b[0] - a[0]) / 1000
    if dt > 0.05:
        print(f'  {b[0]/1000:4.2f}s  {(sum(b[1:4])-sum(a[1:4]))/dt:10.0f}  {(sum(b[4:7])-sum(a[4:7]))/dt:12.0f}')
if rows:
    f = rows[-1]
    for name, c, g in (('LEFT ', f[1:4], f[7:10]), ('RIGHT', f[4:7], f[10:13])):
        print(f'{name} wires A/B/C: {c}  total={sum(c)}  too-fast edges: {g}')
