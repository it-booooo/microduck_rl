#!/usr/bin/env python3
"""Single-servo check of a BAM XL330 m6 parameter file (motor-group report §5, T1-T4).

CPU MuJoCo, one hinge, bam.mujoco.MujocoController (same equations as training).
Runs each test with the official BAM xl330/m6 and with the given JSON, and prints
both next to the bench measurements.

  uv run python scripts/single_servo_check.py --json src/mjlab_microduck/robot/params/xl330_m6_nthu_20261123.json
"""

import argparse
import math

import mujoco
import numpy as np
from bam.model import load_model
from bam.mujoco import MujocoController

G = 9.80665
VIN = 4.93          # bench H-bridge voltage (report §1)
DT = 0.0005         # physics step [s] (report: <= 1 ms)
RPM = 2 * math.pi / 60.0


def build(load_mass=0.0, load_r=0.0, arm=0.038, gravity=False):
    """One hinge about x. q = 0: arm hanging down. Optional cylinder load at `arm`."""
    spec = mujoco.MjSpec()
    spec.option.gravity = [0.0, 0.0, -G if gravity else 0.0]
    spec.option.timestep = DT
    spec.option.noslip_iterations = 1
    spec.compiler.inertiafromgeom = mujoco.mjtInertiaFromGeom.mjINERTIAFROMGEOM_FALSE
    body = spec.worldbody.add_body(name="arm")
    body.add_joint(name="servo", type=mujoco.mjtJoint.mjJNT_HINGE, axis=[1, 0, 0])
    if load_mass > 0:
        # cylinder (axis // hinge) at distance `arm`: J_pivot = m (l^2 + r^2/2)
        body.mass = load_mass
        body.ipos = [0.0, 0.0, -arm]
        i_com = 0.5 * load_mass * load_r**2
        body.inertia = [i_com, i_com, i_com]
    else:
        body.mass = 0.005                       # horn only (no arm)
        body.ipos = [0.0, 0.0, 0.0]
        body.inertia = [1e-7, 1e-7, 1e-7]
    act = spec.add_actuator(name="servo", target="servo")
    act.trntype = mujoco.mjtTrn.mjTRN_JOINT
    act.set_to_motor()
    model = spec.compile()
    data = mujoco.MjData(model)
    return model, data


def make_bam(json_path, kp):
    bam = load_model(json_path) if json_path else load_model(motor_name="xl330", model="m6")
    bam.actuator.vin = VIN
    bam.actuator.kp = kp
    return bam


def run(bam, model, data, target_fn, t_end, q0=0.0, delay_s=0.0):
    """Simulate; target_fn(t) -> target angle. Returns arrays t, q, dq, duty."""
    data.qpos[0] = q0
    mujoco.mj_forward(model, data)
    ctrl = MujocoController(bam, "servo", model, data)
    ctrl.reset(data.qpos)
    act = bam.actuator
    n = int(round(t_end / DT))
    out = np.zeros((n, 4))
    for i in range(n):
        t = data.time
        ctrl.set_q_target("servo", target_fn(t - delay_s))
        q, dq = data.qpos[0], data.qvel[0]
        duty = act.compute_control(ctrl.q_target, np.array([q]), np.array([dq]), DT)[0] / act.vin
        ctrl.update()
        mujoco.mj_step(model, data)
        out[i] = (t, q, dq, duty)
    return out[:, 0], out[:, 1], out[:, 2], out[:, 3]


def step_metrics(t, q, duty, amp):
    q_rel = q / amp
    i10 = np.argmax(q_rel >= 0.1)
    i90 = np.argmax(q_rel >= 0.9)
    rise = (t[i90] - t[i10]) * 1000 if q_rel.max() >= 0.9 else float("nan")
    overshoot = max(0.0, (q_rel.max() - 1.0) * 100)
    peak = np.abs(duty).max() * 100
    sat = np.sum(np.abs(duty) >= 0.999) * DT * 1000
    start = t[np.argmax(np.abs(q) >= math.radians(0.088))] * 1000   # one encoder count
    return rise, overshoot, peak, sat, start


def t1(json_path):
    print("\nT1 no-load step (rise 10-90 % [ms] / overshoot [%] / PWM peak [%] / saturated [ms])")
    meas = {(400, 10): "121 / 0 / 20", (800, 10): "58 / 7.9 / 40", (1600, 10): "37 / 22.8 / 79",
            (3200, 10): "32 / 36.8 / 100 (sat 21 ms)", (400, 40): "124 / - / -", (400, 90): "152 / - / 100 (sat 103 ms)"}
    for (kp, deg), m in meas.items():
        row = f"  P{kp:<5d}{deg:>3d} deg  bench: {m:<28s}"
        for tag, jp in (("BAM", None), ("ours", json_path)):
            model, data = build()
            amp = math.radians(deg)
            t, q, dq, duty = run(make_bam(jp, kp), model, data, lambda s: amp if s >= 0 else 0.0, 0.5)
            r, o, p, s, _ = step_metrics(t, q, duty, amp)
            row += f" | {tag}: {r:5.0f} / {o:4.1f} / {p:3.0f} / {s:3.0f}"
        print(row)


def t2(json_path):
    print("\nT2 no-load constant speed, kp = 400, steady |duty| [%]")
    bench = {0.229: 0.51, 0.916: 0.83, 5.04: 4.50, 10.1: 9.24, 19.9: 18.25, 102: 96.9}
    for rpm, d_meas in bench.items():
        w = rpm * RPM
        row = f"  {rpm:7.3f} rpm  bench {d_meas:6.2f}"
        for tag, jp in (("BAM", None), ("ours", json_path)):
            model, data = build()
            t_end = min(max(3.0, 1.5 * math.pi / w), 30.0)
            t, q, dq, duty = run(make_bam(jp, 400), model, data, lambda s: w * max(s, 0.0), t_end)
            sel = t > 0.6 * t_end
            row += f" | {tag} {100 * np.abs(duty[sel]).mean():6.2f}"
        print(row)


def t3(json_path):
    print("\nT3 vertical load, kp = 400, duty [%] at q = 90 deg (lift) / 270 deg (lower), +-5 deg")
    cases = [(0.05, 0.008, 10, "13.9 / 7.0"), (0.2, 0.015, 5, "24.1 / (~0, excluded)"),
             (0.2, 0.015, 10, "29.4 / 0.6"), (0.2, 0.015, 20, "39.0 / 9.2")]
    for m, r, rpm, bench in cases:
        w = rpm * RPM
        row = f"  {m * 1000:3.0f} g {rpm:2d} rpm  bench {bench:<22s}"
        for tag, jp in (("BAM", None), ("ours", json_path)):
            model, data = build(load_mass=m, load_r=r, gravity=True)
            t_end = 1.3 * 2 * math.pi / w
            t, q, dq, duty = run(make_bam(jp, 400), model, data, lambda s: w * max(s, 0.0), t_end)
            qd = np.degrees(q) % 360
            up = duty[(np.abs(qd - 90) < 5) & (t > 0.2)].mean() * 100
            down = duty[(np.abs(qd - 270) < 5) & (t > 0.2)].mean() * 100
            row += f" | {tag} {up:5.1f} / {down:5.1f}"
        print(row)


def t4(json_path):
    print("\nT4 delay: P400 10 deg step, time until q moves one encoder count (0.088 deg)")
    for tag, jp in (("BAM", None), ("ours", json_path)):
        model, data = build()
        amp = math.radians(10)
        t, q, dq, duty = run(make_bam(jp, 400), model, data, lambda s: amp if s >= 0 else 0.0, 0.3)
        start = step_metrics(t, q, duty, amp)[4]
        print(f"  {tag}: sim starts moving after {start:.1f} ms; bench 15-17 ms "
              f"-> missing command delay ~ {15 - start:.0f} to {17 - start:.0f} ms")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--json", required=True, help="BAM m6 JSON to compare with the official xl330/m6")
    a = p.parse_args()
    print(f"vin = {VIN} V, dt = {DT * 1000} ms, columns: bench | official BAM m6 | {a.json}")
    t1(a.json)
    t2(a.json)
    t3(a.json)
    t4(a.json)
