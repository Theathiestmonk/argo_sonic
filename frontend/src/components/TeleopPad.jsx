import { useState, useEffect, useRef, useCallback } from 'react'
import { ros } from '../ros'

const ChUp    = () => <svg width="22" height="22" viewBox="0 0 24 24" fill="none"><polyline points="4 15 12 7 20 15" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"/></svg>
const ChDown  = () => <svg width="22" height="22" viewBox="0 0 24 24" fill="none"><polyline points="4 9 12 17 20 9"  stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"/></svg>
const ChLeft  = () => <svg width="22" height="22" viewBox="0 0 24 24" fill="none"><polyline points="15 4 7 12 15 20" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"/></svg>
const ChRight = () => <svg width="22" height="22" viewBox="0 0 24 24" fill="none"><polyline points="9 4 17 12 9 20"  stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"/></svg>
const StopIcon = () => <svg width="18" height="18" viewBox="0 0 18 18" fill="currentColor"><rect x="2" y="2" width="14" height="14" rx="3"/></svg>

// serial_bridge.py ramps commanded RPM toward the target by at most
// _RPM_RAMP (5.0) per /cmd_vel message received, not per second — so a
// single zero-velocity publish only steps speed down a little, not to a
// full stop. At VMAX=0.45 m/s (~56 RPM), fully ramping down needs roughly
// 56/5 = 11 messages; STOP_REPEAT_MS/STOP_REPEAT_COUNT below send enough
// zero commands, at the same 80ms cadence press() already uses, to
// actually reach zero regardless of current speed — confirmed as a real
// bug otherwise (a single stopNow()/release() call left the robot still
// moving, just slightly slower).
const STOP_REPEAT_MS    = 80
const STOP_REPEAT_COUNT = 15   // 1.2s of zero commands — comfortably covers the worst-case ramp-down

// Drive commands, before the speed slider multiplies BOTH linear and angular.
const HALF_BASE = 0.41 / 2     // must match WHEEL_BASE in serial_bridge.py
const FWD  = 0.3
const BACK = 0.2
// Turning on the spot: each wheel runs as fast as it does driving forward.
const SPIN = FWD / HALF_BASE
// Diagonals steer like a car: the outer wheel keeps the straight-line speed and
// the inner one runs at this fraction of it. Lower = sharper curve.
const CURVE_INNER = 0.6
const curve = (v, side) => [               // side: +1 = left, -1 = right
  v * (1 + CURVE_INNER) / 2,
  // v is negative in reverse, which flips the rotation like a car backing up:
  // back+right moves the robot back and to the right.
  side * v * (1 - CURVE_INNER) / 2 / HALF_BASE,
]
const DRIVE = {
  fwd:       [ FWD,   0],
  back:      [-BACK,  0],
  left:      [ 0,     SPIN],
  right:     [ 0,    -SPIN],
  fwdLeft:   curve( FWD,   1),
  fwdRight:  curve( FWD,  -1),
  backLeft:  curve(-BACK,  1),
  backRight: curve(-BACK, -1),
}

const KEY_AXES = {
  arrowup: 'up', w: 'up', arrowdown: 'down', s: 'down',
  arrowleft: 'left', a: 'left', arrowright: 'right', d: 'right',
}

// Direction for the keys currently held, listed oldest first. When two opposite
// keys are both held, the most recently pressed one wins.
const directionFor = (keys) => {
  const axes = keys.map(k => KEY_AXES[k])
  const latest = (a, b) => axes.reduce((found, x) => (x === a || x === b ? x : found), null)
  const drive = latest('up', 'down')
  const turn  = latest('left', 'right')
  if (!drive) return turn
  const base = drive === 'up' ? 'fwd' : 'back'
  return turn ? base + (turn === 'left' ? 'Left' : 'Right') : base
}

const Diagonal = ({ deg }) => <span style={{ display: 'flex', transform: `rotate(${deg}deg)` }}><ChUp /></span>

export default function TeleopPad({ connected, compact = false }) {
  const holdRef  = useRef(null)
  const stopRef  = useRef(null)
  const [active, setActive] = useState(null)
  const [speed, setSpeed]   = useState(0.45)

  useEffect(() => {
    return () => { clearInterval(holdRef.current); clearInterval(stopRef.current) }
  }, [])

  // Build the topic fresh on every publish rather than caching it once at
  // mount — the underlying rosbridge connection object gets torn down and
  // replaced on every reconnect (see ros.js), which would otherwise leave
  // a cached Topic silently publishing into a dead connection forever.
  const publish = useCallback((lx, az) => {
    try {
      const topic = ros.topic('/cmd_vel_teleop', 'geometry_msgs/Twist')
      if (!topic) {
        console.warn('cmd_vel topic not available')
        return
      }
      topic.publish({
        linear: { x: lx * speed, y: 0, z: 0 },
        angular: { x: 0, y: 0, z: az * speed },
      })
    } catch (e) {
      console.warn('Failed to publish cmd_vel:', e)
    }
  }, [speed])

  const publishStopUntilZero = useCallback(() => {
    clearInterval(stopRef.current)
    let count = 0
    publish(0, 0)
    stopRef.current = setInterval(() => {
      publish(0, 0)
      if (++count >= STOP_REPEAT_COUNT) clearInterval(stopRef.current)
    }, STOP_REPEAT_MS)
  }, [publish])

  const press = useCallback((dir, lx, az) => {
    if (!connected) return
    clearInterval(stopRef.current)
    // Switching direction without releasing the previous one (e.g. 'd'
    // pressed while 'w' is still held) used to overwrite holdRef.current
    // with the new interval, orphaning the old one — its id was lost, so
    // it could never be cleared again and kept publishing that stale
    // direction forever, racing the new one. Always clear before
    // reassigning so there's ever only one live interval.
    clearInterval(holdRef.current)
    setActive(dir)
    publish(lx, az)
    holdRef.current = setInterval(() => publish(lx, az), 80)
  }, [connected, publish])

  const release = useCallback(() => {
    setActive(null)
    clearInterval(holdRef.current)
    publishStopUntilZero()
  }, [publishStopUntilZero])

  const stopNow = useCallback(() => {
    setActive(null)
    clearInterval(holdRef.current)
    publishStopUntilZero()
  }, [publishStopUntilZero])

  // Keyboard driving — arrow keys + WASD, mirroring the on-screen buttons
  // exactly (same press()/release(), same continuous-hold behavior). The
  // listener is attached for as long as this component is mounted, which
  // is exactly "the teleop window is open" — nothing else to gate on.
  const heldKeysRef = useRef([])
  useEffect(() => {
    const isTypingTarget = (el) =>
      !!el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)

    const handleKeyDown = (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return          // don't eat browser/OS shortcuts
      if (isTypingTarget(document.activeElement)) return      // e.g. the "save spot" name field
      if (e.key === 'Escape') {                                // always-available keyboard stop
        e.preventDefault()
        heldKeysRef.current = []
        stopNow()
        return
      }
      const key = e.key.toLowerCase()
      if (!KEY_AXES[key]) return
      e.preventDefault()                                       // stop arrow keys from scrolling the page
      if (e.repeat) return                                     // OS key-repeat — press()'s own interval already drives movement
      heldKeysRef.current = [...heldKeysRef.current.filter(k => k !== key), key]
      const dir = directionFor(heldKeysRef.current)
      press(dir, ...DRIVE[dir])
    }
    const handleKeyUp = (e) => {
      const key = e.key.toLowerCase()
      if (!heldKeysRef.current.includes(key)) return
      e.preventDefault()
      // Letting go of one key of a combination carries on with what is still
      // held (e.g. release Right while Up stays down -> straight ahead).
      heldKeysRef.current = heldKeysRef.current.filter(k => k !== key)
      const dir = directionFor(heldKeysRef.current)
      if (dir) press(dir, ...DRIVE[dir])
      else release()
    }
    // If the window loses focus while a key is held (alt-tab, clicking
    // outside the page, a browser dialog stealing focus, ...), the
    // browser never delivers that key's keyup — activeKeyRef would stay
    // set and press()'s interval would keep publishing indefinitely with
    // no keyboard event left to stop it. Force a release whenever focus
    // leaves, same as physically letting go of the key.
    const handleBlur = () => {
      if (heldKeysRef.current.length) {
        heldKeysRef.current = []
        release()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    window.addEventListener('keyup', handleKeyUp)
    window.addEventListener('blur', handleBlur)
    return () => {
      window.removeEventListener('keydown', handleKeyDown)
      window.removeEventListener('keyup', handleKeyUp)
      window.removeEventListener('blur', handleBlur)
    }
  }, [press, release, stopNow])

  const sz = compact ? 68 : 80
  const br = compact ? 18 : 22

  const Btn = ({ id, icon, label }) => {
    const [lx, az] = DRIVE[id]
    const on = active === id
    return (
      <button
        onPointerDown={e => { e.preventDefault(); press(id, lx, az) }}
        onPointerUp={release}
        onPointerLeave={release}
        style={{
          width: sz, height: sz, borderRadius: br,
          display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 4,
          background: on ? 'rgba(226,179,92,0.2)' : connected ? 'rgba(255,255,255,0.05)' : 'rgba(255,255,255,0.02)',
          border: `1.5px solid ${on ? 'rgba(226,179,92,0.55)' : connected ? 'rgba(255,255,255,0.12)' : 'rgba(255,255,255,0.04)'}`,
          color: on ? 'var(--gold-bright)' : connected ? 'rgba(255,255,255,0.75)' : 'rgba(255,255,255,0.18)',
          boxShadow: on ? '0 0 28px rgba(226,179,92,0.2), inset 0 1px 0 rgba(255,255,255,0.12)' : 'none',
          transform: on ? 'scale(0.93)' : 'scale(1)',
          transition: 'background 0.08s, border-color 0.08s, color 0.08s, transform 0.08s, box-shadow 0.08s',
          cursor: connected ? 'pointer' : 'not-allowed',
          userSelect: 'none', touchAction: 'none',
        }}
      >
        {icon}
        {!compact && <span style={{ fontSize: 8.5, fontWeight: 800, letterSpacing: '0.1em', opacity: 0.6 }}>{label}</span>}
      </button>
    )
  }

  const speedLabel = speed < 0.4 ? 'Slow' : speed < 1.5 ? 'Normal' : 'Fast'

  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 18 }}>
      <div style={{
        display: 'grid',
        gridTemplateAreas: `"nw up ne" "left stop right" "sw down se"`,
        gridTemplateColumns: `${sz}px ${sz}px ${sz}px`,
        gridTemplateRows: `${sz}px ${sz}px ${sz}px`,
        gap: compact ? 8 : 10,
      }}>
        <div style={{ gridArea: 'nw' }}>    <Btn id="fwdLeft"   icon={<Diagonal deg={-45} />}  label="FWD L" /></div>
        <div style={{ gridArea: 'up' }}>    <Btn id="fwd"       icon={<ChUp />}                label="FORWARD" /></div>
        <div style={{ gridArea: 'ne' }}>    <Btn id="fwdRight"  icon={<Diagonal deg={45} />}   label="FWD R" /></div>
        <div style={{ gridArea: 'left' }}>  <Btn id="left"      icon={<ChLeft />}              label="LEFT" /></div>
        <div style={{ gridArea: 'stop' }}>
          <button
            onPointerDown={stopNow}
            style={{
              width: sz, height: sz, borderRadius: br,
              display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 4,
              background: 'rgba(255,94,94,0.1)', border: '1.5px solid rgba(255,94,94,0.28)',
              color: 'var(--danger)', cursor: 'pointer', userSelect: 'none', touchAction: 'none',
              transition: 'background 0.12s',
            }}
            onPointerEnter={e => { e.currentTarget.style.background = 'rgba(255,94,94,0.2)' }}
            onPointerLeave={e => { e.currentTarget.style.background = 'rgba(255,94,94,0.1)' }}
          >
            <StopIcon />
            {!compact && <span style={{ fontSize: 8.5, fontWeight: 800, letterSpacing: '0.1em' }}>STOP</span>}
          </button>
        </div>
        <div style={{ gridArea: 'right' }}> <Btn id="right"     icon={<ChRight />}             label="RIGHT" /></div>
        <div style={{ gridArea: 'sw' }}>    <Btn id="backLeft"  icon={<Diagonal deg={-135} />} label="BACK L" /></div>
        <div style={{ gridArea: 'down' }}>  <Btn id="back"      icon={<ChDown />}              label="BACK" /></div>
        <div style={{ gridArea: 'se' }}>    <Btn id="backRight" icon={<Diagonal deg={135} />}  label="BACK R" /></div>
      </div>

      {/* Speed */}
      <div style={{ width: '100%', padding: '0 2px' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 8 }}>
          <span style={{ fontSize: 10, color: 'var(--muted)', fontWeight: 700, letterSpacing: '0.1em', textTransform: 'uppercase' }}>Speed</span>
          <span style={{ fontSize: 10.5, color: 'var(--gold-bright)', fontWeight: 700 }}>{speedLabel}</span>
        </div>
        <div style={{ position: 'relative', paddingBottom: 4 }}>
          <div style={{ height: 5, borderRadius: 99, background: 'rgba(255,255,255,0.07)' }}>
            <div style={{ height: '100%', width: `${((speed - 0.2) / 2.8) * 100}%`, background: 'linear-gradient(90deg,var(--gold),var(--gold-bright))', borderRadius: 99, transition: 'width 0.08s' }} />
          </div>
          <input
            type="range" min={0.2} max={3.0} step={0.05} value={speed}
            onChange={e => setSpeed(Number(e.target.value))}
            style={{ position: 'absolute', top: -8, left: 0, width: '100%', margin: 0, opacity: 0, cursor: 'pointer', height: 24 }}
          />
        </div>
      </div>

      {!connected && (
        <p style={{ fontSize: 11.5, color: 'rgba(255,94,94,0.7)', textAlign: 'center' }}>
          Connect to Argo to enable controls
        </p>
      )}
    </div>
  )
}
