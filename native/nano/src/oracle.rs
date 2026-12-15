//! Pure pieces of the independent judge node: oracle decoding, observation
//! pairing and task success. None of this reads controller output.
use crate::judge::{Judge, Sample, Verdict};
use anyhow::{Result, ensure};
use nalgebra::{Quaternion, UnitQuaternion, Vector3};

fn base_rotation(state: &[f64]) -> Result<UnitQuaternion<f64>> {
    ensure!(
        state.len() == 24 && state.iter().all(|v| v.is_finite()),
        "Invalid state"
    );
    let norm = state[3..7].iter().map(|v| v * v).sum::<f64>();
    ensure!((norm - 1.).abs() < 0.01, "Invalid base quaternion");
    Ok(UnitQuaternion::new_normalize(Quaternion::new(
        state[6], state[3], state[4], state[5],
    )))
}

/// Base heading from the simulator state: position, XYZW quaternion, 17 joints.
pub fn base_yaw(state: &[f64]) -> Result<f64> {
    Ok(base_rotation(state)?.euler_angles().2)
}

/// Base tilt angle from vertical (+Z) in degrees from the simulator state's XYZW base quaternion.
pub fn base_tilt_deg(state: &[f64]) -> Result<f64> {
    let up_z = (base_rotation(state)? * Vector3::z()).z;
    Ok(up_z.clamp(-1., 1.).acos().to_degrees())
}

/// One oracle row: base XY, cube XYZ, then finger, furniture and robot-cube contact flags.
pub fn sample(stamp: u64, truth: &[f64], yaw: f64) -> Result<Sample> {
    sample_with_tilt(stamp, truth, yaw, 0.)
}

/// One oracle row paired with both base heading and chassis tilt from vertical.
pub fn sample_with_tilt(stamp: u64, truth: &[f64], yaw: f64, tilt_deg: f64) -> Result<Sample> {
    ensure!(
        truth.len() == 8
            && truth.iter().all(|x| x.is_finite())
            && truth[5..].iter().all(|x| *x == 0. || *x == 1.)
            && yaw.is_finite()
            && tilt_deg.is_finite()
            && tilt_deg >= 0.,
        "Bad oracle sample"
    );
    Ok(Sample {
        stamp,
        base: [truth[0], truth[1]],
        yaw,
        tilt_deg,
        cube: [truth[2], truth[3], truth[4]],
        finger_contact: truth[5] == 1.,
        furniture_contact: truth[6] == 1.,
        robot_contact: truth[7] == 1.,
    })
}

/// Task success from a complete evaluation. Inspection only captures the scene,
/// so it has no arrival or placement requirement; every task requires zero
/// furniture contacts and an upright base throughout the trajectory.
pub fn success(task: &str, complete: bool, verdict: &Verdict) -> bool {
    complete
        && verdict.furniture_contacts == 0
        && verdict.upright
        && match task {
            "inspect" => true,
            "navigate" => verdict.navigation,
            _ => verdict.navigation && verdict.placed,
        }
}
pub enum Input<'a> {
    State(&'a [f64]),
    Truth(&'a [f64]),
}
#[derive(Debug, PartialEq)]
pub enum Step {
    /// The other half of this observation has not arrived.
    Pending,
    /// A new observation was judged.
    Observed(Sample),
    /// An identical retransmission of the last judged observation.
    Repeated,
}
/// Pairs each oracle row with the base heading and tilt of the same observation
/// and judges every observation exactly once, in order.
pub struct Feed {
    goal: [f64; 2],
    drop: [f64; 3],
    judge: Option<Judge>,
    last: Option<(u64, Sample)>,
    attitude: Option<(u64, u64, f64, f64)>,
    truth: Option<(u64, u64, Vec<f64>)>,
}
impl Feed {
    pub fn new(goal: [f64; 2], drop: [f64; 3]) -> Self {
        Self {
            goal,
            drop,
            judge: None,
            last: None,
            attitude: None,
            truth: None,
        }
    }
    pub fn offer(&mut self, seq: u64, stamp: u64, input: Input) -> Result<Step> {
        match input {
            Input::State(state) => {
                self.attitude = Some((seq, stamp, base_yaw(state)?, base_tilt_deg(state)?));
            }
            Input::Truth(truth) => self.truth = Some((seq, stamp, truth.to_vec())),
        }
        let (Some((a, heading_stamp, yaw, tilt_deg)), Some((b, truth_stamp, row))) =
            (&self.attitude, &self.truth)
        else {
            return Ok(Step::Pending);
        };
        if a != b {
            return Ok(Step::Pending);
        }
        ensure!(heading_stamp == truth_stamp, "Mismatched oracle clocks");
        let sample = sample_with_tilt(*truth_stamp, row, *yaw, *tilt_deg)?;
        self.attitude = None;
        self.truth = None;
        if let Some((last, previous)) = self.last
            && last == seq
        {
            ensure!(
                previous == sample,
                "Oracle changed an observation during retry"
            );
            return Ok(Step::Repeated);
        }
        // A late duplicate of an observation already left behind changes nothing.
        if self.last.is_some_and(|(last, _)| seq < last) {
            return Ok(Step::Pending);
        }
        ensure!(
            self.last.is_none_or(|(last, _)| seq == last + 1),
            "Missing oracle observation"
        );
        let (goal, drop) = (self.goal, self.drop);
        self.judge
            .get_or_insert_with(|| Judge::new(goal, sample.cube[2], drop))
            .observe(sample)?;
        self.last = Some((seq, sample));
        Ok(Step::Observed(sample))
    }
    /// The last judged observation.
    pub fn last(&self) -> Option<u64> {
        self.last.map(|(seq, _)| seq)
    }
    pub fn verdict(&self) -> Option<Verdict> {
        self.judge.as_ref().map(Judge::result)
    }
}
