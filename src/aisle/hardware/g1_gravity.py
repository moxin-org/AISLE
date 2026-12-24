"""Gravity torque of the G1 right arm, from the vendored URDF (ADR-g1-driver
amendment on arm authority; HWP-5).

The arm SDK is a PD loop with a torque term. With no torque term a kp of 60
holds the arm only by sagging: shoulder pitch needs about 6.9 Nm in the home
pose, which is 0.115 rad of error. `right_arm_gravity` is that torque term.

Assumes an upright torso. A torso leaning by a few degrees changes the
torque by a few percent; the PD loop covers the rest. Masses are the URDF's,
not measured. Pure, no I/O after the first call (CON-5).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from functools import cache

import numpy as np

from aisle.embodiment import G1_RIGHT_ARM_JOINTS
from aisle.kinematics import _G1_URDF, UrdfChain, load_urdf_chain

GRAVITY_M_S2 = 9.81
WRIST_LINK = "right_wrist_yaw_link"


def _inertials(root: ET.Element) -> dict[str, tuple[float, np.ndarray]]:
    """Mass and centre of mass (link frame) of every link that has one."""
    found = {}
    for link in root.findall("link"):
        inertial = link.find("inertial")
        if inertial is None:
            continue
        com = [float(v) for v in inertial.find("origin").get("xyz").split()]
        found[link.get("name")] = (float(inertial.find("mass").get("value")), np.array(com))
    return found


@cache
def _model() -> tuple[tuple[UrdfChain, ...], np.ndarray, np.ndarray, np.ndarray]:
    """(chain up to each joint, joint axes, link masses, centres of mass).

    Everything past the wrist (the Dex1-1 and its fingers at zero) is lumped
    into the wrist link: it does not move relative to it, apart from the
    fingers, which move apart symmetrically."""
    root = ET.parse(_G1_URDF).getroot()
    inertials = _inertials(root)
    chain = load_urdf_chain(_G1_URDF, "torso_link", WRIST_LINK)
    if chain.joint_names != G1_RIGHT_ARM_JOINTS:
        raise ValueError(f"arm chain {chain.joint_names!r} is not the TC-5 order")
    child = {j.get("name"): j.find("child").get("link") for j in root.findall("joint")}
    parent = {j.find("child").get("link"): j.find("parent").get("link") for j in root.iter("joint")}

    def hangs_from_wrist(link: str) -> bool:
        while link in parent:
            if link == WRIST_LINK:
                return True
            link = parent[link]
        return False

    masses, coms = [], []
    for joint in chain.joints[:-1]:
        mass, com = inertials[child[joint.name]]
        masses.append(mass)
        coms.append(com)
    hand = []
    for link in filter(hangs_from_wrist, inertials):
        tip = load_urdf_chain(_G1_URDF, WRIST_LINK, link)
        position, rotation = tip.forward(np.zeros(len(tip.actuated)))
        mass, com = inertials[link]
        hand.append((mass, position + rotation @ com))
    hand_mass = sum(mass for mass, _ in hand)
    masses.append(hand_mass)
    coms.append(sum(mass * com for mass, com in hand) / hand_mass)
    prefixes = tuple(UrdfChain(chain.joints[: i + 1]) for i in range(len(chain.joints)))
    axes = np.array([j.axis / np.linalg.norm(j.axis) for j in chain.joints])
    return prefixes, axes, np.array(masses), np.array(coms)


def right_arm_gravity(q: np.ndarray) -> np.ndarray:
    """Torque (Nm, wire order) that holds the empty-handed arm still at `q`."""
    q = np.asarray(q, dtype=float).reshape(-1)
    prefixes, axes, masses, coms = _model()
    frames = [chain.forward(q[: i + 1]) for i, chain in enumerate(prefixes)]
    origins = np.array([position for position, _ in frames])
    world_axes = np.array([rotation @ axes[i] for i, (_, rotation) in enumerate(frames)])
    centres = np.array([p + r @ coms[i] for i, (p, r) in enumerate(frames)])
    support = masses[:, None] * np.array([0.0, 0.0, GRAVITY_M_S2])
    return np.array(
        [
            world_axes[i] @ np.cross(centres[i:] - origins[i], support[i:]).sum(axis=0)
            for i in range(len(axes))
        ]
    )
