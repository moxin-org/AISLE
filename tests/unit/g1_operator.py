"""An operator for tests of the G1 driver (SPEC 560 HLT-5, HLT-6)."""

import json

HERE = json.dumps({"operator": "tester", "stamp_ns": 1})


def arm_request(driver, **changes) -> str:
    body = {"disarm_id": driver.arming.disarm_id, "reason": "test", "operator": "tester"}
    return json.dumps({**body, "stamp_ns": 1, **changes})


def arm(driver) -> bool:
    driver.on_operator_present(HERE)
    return driver.on_operator_arm(arm_request(driver))


def attended(driver):
    """The driver, armed once, with an operator who is there from now on."""
    check = driver._check_operator

    def present_and_check() -> None:
        driver.arming.on_present(HERE)
        check()

    driver._check_operator = present_and_check
    arm(driver)
    return driver


def leave(driver) -> None:
    """The console is killed: from now on nothing comes from it."""
    del driver._check_operator
