#!/usr/bin/env python3
"""Headless yaw-drift measurement harness for walking ONNX policies.

Quantifies the slow yaw drift seen in `scripts/infer_policy.py` keyboard
control (walking and especially backing up curve off-heading over time).
Runs the exact same CPU simulation stack as infer_policy.py (same scene.xml,
BAM M6 actuator model, 50 Hz / decimation-4 control, new-cmd-obs 61D
observation) so numbers are comparable to what's seen interactively — but
headless, with no viewer and no keyboard, so it can be scripted across
checkpoints.

Observation assembly, action application and the BAM actuator stepping are
NOT reimplemented here: this script loads infer_policy.py as a module (by
file path, since it's a standalone script, not a package module) and reuses
its load_bam_model / load_mujoco_with_bam / PolicyInference directly.
"""

import argparse
import csv
import importlib.util
import math
from pathlib import Path

import mujoco
import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent


def _load_infer_policy_module():
    spec = importlib.util.spec_from_file_location("infer_policy", SCRIPT_DIR / "infer_policy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ip = _load_infer_policy_module()

TIMESTEP = 0.005
DECIMATION = 4
CONTROL_DT = DECIMATION * TIMESTEP  # 0.02 s -> 50 Hz, matches infer_policy.py

# BAM defaults, mirroring infer_policy.py's argparse defaults (--vin 4.93,
# --vin-drop-gain 0.5, --kp-fw BAM_KP_FW, no current limit).
BAM_VIN = 4.93
BAM_VIN_DROP_GAIN = 0.5
BAM_KP_FW = ip.BAM_KP_FW
BAM_CURRENT_LIMIT = None

# Fall detection: body tilt from vertical, or trunk height collapsed well
# below the ~0.125 m standing height (same two signals infer_policy.py's
# --debug prints, just thresholded here).
FALL_TILT_DEG = 60.0
FALL_HEIGHT_M = 0.06


def quat_to_yaw(quat):
    """Yaw (rad) from a [w, x, y, z] quaternion, world frame."""
    w, x, y, z = quat
    return math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))


def wrap_to_pi(angle):
    return math.atan2(math.sin(angle), math.cos(angle))


def body_tilt_deg(data, trunk_body_id):
    """Angle (deg) between the trunk's local +z axis and world up."""
    R = data.xmat[trunk_body_id].reshape(3, 3)
    return math.degrees(math.acos(float(np.clip(R[2, 2], -1.0, 1.0))))


def _foot_touching_floor(data, foot_gid, floor_gid):
    """True if this foot's collision geom has an active contact with the floor
    geom this step. Named-geom pair (not "any contact") so a fallen robot
    lying on e.g. its head/hip doesn't get counted as a footstep."""
    for i in range(data.ncon):
        c = data.contact[i]
        if (c.geom1 == foot_gid and c.geom2 == floor_gid) or (c.geom1 == floor_gid and c.geom2 == foot_gid):
            return True
    return False


def build_sim(onnx_path):
    """Same model/data/bam_ctrl/policy construction as infer_policy.py's
    main() default path (scene.xml, BAM actuators, new-cmd-obs walking-only)."""
    bam_model = ip.load_bam_model(BAM_KP_FW, BAM_VIN, BAM_CURRENT_LIMIT)
    model, data, bam_ctrl, _names = ip.load_mujoco_with_bam(
        ip.MICRODUCK_XML, bam_model, TIMESTEP, BAM_VIN_DROP_GAIN, ip.BAM_VIN_MIN)

    policy = ip.PolicyInference(
        model, data,
        bam_ctrl=bam_ctrl,
        walking_onnx_path=onnx_path,
        action_scale=1.0,
        new_cmd_obs=True,
        use_projected_gravity=True,
    )

    freejoint_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, "trunk_base_freejoint")
    qpos_adr = int(model.jnt_qposadr[freejoint_id])
    qvel_adr = int(model.jnt_dofadr[freejoint_id])

    data.qpos[qpos_adr + 0] = 0.0
    data.qpos[qpos_adr + 1] = 0.0
    data.qpos[qpos_adr + 2] = 0.125
    data.qpos[qpos_adr + 3:qpos_adr + 7] = [1, 0, 0, 0]
    for i, qpos_idx in enumerate(policy.joint_qpos_indices):
        data.qpos[qpos_idx] = policy.default_pose[i]
    bam_ctrl.reset(data.qpos)
    policy.set_position_targets(policy.default_pose)
    mujoco.mj_forward(model, data)

    return model, data, bam_ctrl, policy, qpos_adr, qvel_adr


def run_trial(onnx_path, vx, duration, warmup, wz=0.0):
    model, data, bam_ctrl, policy, qpos_adr, qvel_adr = build_sim(onnx_path)
    policy.set_vel_cmd(vx, 0.0, wz)
    trunk_body_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, "trunk_base")
    foot_gids = {
        "left": mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, "left_foot_collision"),
        "right": mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, "right_foot_collision"),
    }
    floor_gid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, "floor")

    n_warmup_steps = int(round(warmup / CONTROL_DT))
    n_total_steps = int(round(duration / CONTROL_DT))

    prev_yaw = quat_to_yaw(data.qpos[qpos_adr + 3:qpos_adr + 7])
    yaw_unwrapped = prev_yaw

    warmup_yaw = None
    warmup_xy = None
    if n_warmup_steps <= 0:
        warmup_yaw = yaw_unwrapped
        warmup_xy = (float(data.qpos[qpos_adr + 0]), float(data.qpos[qpos_adr + 1]))

    # Footstep count: a foot counts as a step when its sole geom makes a new
    # floor contact (0->1 edge) after being off the floor. Contact is sampled
    # at every BAM/physics substep (200 Hz) and OR'd across the 4 substeps of
    # a control step, so a brief touchdown within one 50 Hz control tick isn't
    # missed; the edge itself is then evaluated at the 50 Hz control-step rate.
    # Both feet start on the floor (initial stand pose), so only a later
    # lift-off + landing counts, and only once warmup has elapsed.
    prev_contact = {"left": True, "right": True}
    footsteps = 0

    fwd_vel_samples = []
    fell = False
    fell_time = None
    last_step = 0

    for step in range(1, n_total_steps + 1):
        action = policy.infer()
        policy.apply_action(action)
        contact_now = {"left": False, "right": False}
        for _ in range(DECIMATION):
            bam_ctrl.update()
            mujoco.mj_step(model, data)
            for foot, gid in foot_gids.items():
                if _foot_touching_floor(data, gid, floor_gid):
                    contact_now[foot] = True
        last_step = step

        for foot in ("left", "right"):
            if contact_now[foot] and not prev_contact[foot] and step > n_warmup_steps:
                footsteps += 1
            prev_contact[foot] = contact_now[foot]

        quat = data.qpos[qpos_adr + 3:qpos_adr + 7].astype(np.float64)
        yaw = quat_to_yaw(quat)
        yaw_unwrapped += wrap_to_pi(yaw - prev_yaw)
        prev_yaw = yaw

        tilt = body_tilt_deg(data, trunk_body_id)
        height = float(data.qpos[qpos_adr + 2])
        if tilt > FALL_TILT_DEG or height < FALL_HEIGHT_M:
            fell = True
            fell_time = step * CONTROL_DT
            break

        if warmup_yaw is None and step == n_warmup_steps:
            warmup_yaw = yaw_unwrapped
            warmup_xy = (float(data.qpos[qpos_adr + 0]), float(data.qpos[qpos_adr + 1]))

        if warmup_yaw is not None:
            v_world = data.qvel[qvel_adr:qvel_adr + 3].astype(np.float32)
            v_body = policy.quat_rotate_inverse(quat.astype(np.float32), v_world)
            fwd_vel_samples.append(float(v_body[0]))

    result = {
        "onnx": onnx_path,
        "vx_cmd": vx,
        "wz_cmd": wz,
        "yaw_drift_rate_rad_s": float("nan"),
        "total_heading_change_deg": float("nan"),
        "lateral_offset_m": float("nan"),
        "achieved_vx_m_s": float("nan"),
        "footsteps": footsteps,
        "fell": fell,
        "fell_time_s": fell_time,
    }

    measured_time = last_step * CONTROL_DT - n_warmup_steps * CONTROL_DT
    if warmup_yaw is not None and measured_time > 0:
        final_xy = (float(data.qpos[qpos_adr + 0]), float(data.qpos[qpos_adr + 1]))
        dx = final_xy[0] - warmup_xy[0]
        dy = final_xy[1] - warmup_xy[1]
        lateral = -dx * math.sin(warmup_yaw) + dy * math.cos(warmup_yaw)

        heading_change = yaw_unwrapped - warmup_yaw
        result["yaw_drift_rate_rad_s"] = heading_change / measured_time
        result["total_heading_change_deg"] = math.degrees(heading_change)
        result["lateral_offset_m"] = lateral
        if fwd_vel_samples:
            result["achieved_vx_m_s"] = float(np.mean(fwd_vel_samples))

    return result


def main():
    parser = argparse.ArgumentParser(description="Measure yaw drift of walking ONNX policies (headless).")
    parser.add_argument("--onnx", type=str, nargs="+", required=True,
                         help="One or more walking ONNX files to compare.")
    parser.add_argument("--vx", type=float, nargs="+", default=[0.3, 0.15, -0.15, -0.3],
                         help="Forward/backward velocity commands to test (vy=0). Default: %(default)s")
    parser.add_argument("--wz", type=float, default=0.0,
                         help="Angular velocity command (rad/s, +=left/CCW) applied to every trial. Default: 0.0")
    parser.add_argument("--duration", type=float, default=12.0, help="Seconds per (onnx, vx) trial.")
    parser.add_argument("--warmup", type=float, default=2.0, help="Seconds excluded from the start of each trial.")
    parser.add_argument("--out", type=str, default=None, help="Optional CSV path to save results.")
    args = parser.parse_args()

    results = []
    for onnx_path in args.onnx:
        for vx in args.vx:
            print(f"Running {onnx_path}  vx={vx:+.2f}  wz={args.wz:+.2f} ...")
            results.append(run_trial(onnx_path, vx, args.duration, args.warmup, wz=args.wz))

    headers = ["onnx", "vx_cmd", "wz_cmd", "yaw_drift(deg/s)", "heading_Δ(deg)", "lateral(mm)",
               "achieved_vx", "footsteps", "fell", "fell_t(s)"]
    rows = []
    for r in results:
        rows.append([
            Path(r["onnx"]).name,
            f"{r['vx_cmd']:+.2f}",
            f"{r['wz_cmd']:+.2f}",
            f"{math.degrees(r['yaw_drift_rate_rad_s']):+.3f}" if not math.isnan(r["yaw_drift_rate_rad_s"]) else "n/a",
            f"{r['total_heading_change_deg']:+.1f}" if not math.isnan(r["total_heading_change_deg"]) else "n/a",
            f"{r['lateral_offset_m'] * 1000:+.1f}" if not math.isnan(r["lateral_offset_m"]) else "n/a",
            f"{r['achieved_vx_m_s']:+.3f}" if not math.isnan(r["achieved_vx_m_s"]) else "n/a",
            str(r["footsteps"]),
            "YES" if r["fell"] else "no",
            f"{r['fell_time_s']:.2f}" if r["fell_time_s"] is not None else "-",
        ])

    widths = [max(len(h), *(len(row[i]) for row in rows)) if rows else len(h) for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print()
    print(fmt.format(*headers))
    print(fmt.format(*["-" * w for w in widths]))
    for row in rows:
        print(fmt.format(*row))

    if args.out:
        with open(args.out, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["onnx", "vx_cmd", "wz_cmd", "yaw_drift_rate_rad_s", "total_heading_change_deg",
                              "lateral_offset_m", "achieved_vx_m_s", "footsteps", "fell", "fell_time_s"])
            for r in results:
                writer.writerow([r["onnx"], r["vx_cmd"], r["wz_cmd"], r["yaw_drift_rate_rad_s"],
                                  r["total_heading_change_deg"], r["lateral_offset_m"],
                                  r["achieved_vx_m_s"], r["footsteps"], r["fell"], r["fell_time_s"]])
        print(f"\nSaved CSV: {args.out}")


if __name__ == "__main__":
    main()
