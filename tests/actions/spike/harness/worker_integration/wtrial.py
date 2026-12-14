"""The trial in force: the ledger directory and authorization a start may use.

frozen/budget.json and frozen/cases.json name the first trial's ledger and
authorization. That ledger stopped at W04 and stays closed. trial.json names
the ledger and authorization of the fresh trial the owner authorized
afterwards, for the same twelve frozen cases under the frozen cap, order,
dependencies and stop rules. The frozen files stay byte-identical, and the
overlay can name nothing but the new ledger directory and authorization.

Every reader of frozen/cases.json goes through load_cases(). The ledger, the
compiled plan, the guest's signed binding record and the validator must name
one authorization; a reader that took the frozen value would bind the closed
trial, and the validator would stop the sequence at the first resumed case.
"""

import hashlib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN_BUDGET = os.path.join(HERE, "frozen", "budget.json")
FROZEN_CASES = os.path.join(HERE, "frozen", "cases.json")
OVERLAY = os.path.join(HERE, "trial.json")
OVERLAY_KEYS = {"overlay_id", "overlay_revision", "trial", "why", "base", "supersedes", "ledger_dir",
                "authorization"}
AUTHORIZATION = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
AUTHORIZATION_MAX = 100


class TrialError(Exception):
    pass


def _load(path):
    with open(path, "rb") as handle:
        data = handle.read()
    return data, json.loads(data)


def active(budget_path=FROZEN_BUDGET, cases_path=FROZEN_CASES, overlay_path=OVERLAY):
    """Return the trial in force as {"ledger_dir", "authorization", "closed"}.

    closed lists the {"ledger_dir", "authorization"} of every earlier trial.
    Raises TrialError when the overlay does not match the frozen files it was
    written for, names anything beyond a ledger and an authorization, or
    reuses the closed trial's directory or authorization.
    """
    budget_raw, budget = _load(budget_path)
    cases_raw, cases = _load(cases_path)
    _, overlay = _load(overlay_path)
    if not isinstance(overlay, dict) or set(overlay) != OVERLAY_KEYS:
        raise TrialError("trial overlay must hold exactly its known keys")
    if overlay["base"] != {"budget_sha256": hashlib.sha256(budget_raw).hexdigest(),
                           "cases_sha256": hashlib.sha256(cases_raw).hexdigest()}:
        raise TrialError("trial overlay base digests do not match the frozen budget and cases")
    frozen = {"ledger_dir": budget["starts"]["ledger_dir"], "authorization": budget["starts"]["authorization"]}
    if cases["authorization"] != frozen["authorization"]:
        raise TrialError("frozen budget and cases name different authorizations")
    if overlay["supersedes"] != frozen:
        raise TrialError("trial overlay does not supersede the frozen ledger and authorization")
    authorization, ledger_dir = overlay["authorization"], overlay["ledger_dir"]
    if not isinstance(authorization, str) or len(authorization) > AUTHORIZATION_MAX or \
            not AUTHORIZATION.fullmatch(authorization) or authorization == frozen["authorization"]:
        raise TrialError("trial authorization is malformed or repeats the closed trial's")
    # A sibling of the closed ledger: retained review evidence has one parent on this host, and a path
    # elsewhere would be a second place to look for starts.
    if not isinstance(ledger_dir, str) or not os.path.isabs(ledger_dir) or \
            os.path.normpath(ledger_dir) != ledger_dir or \
            os.path.dirname(ledger_dir) != os.path.dirname(frozen["ledger_dir"]) or \
            os.path.realpath(ledger_dir) == os.path.realpath(frozen["ledger_dir"]):
        raise TrialError("trial ledger directory must be a new sibling of the closed ledger")
    return {"ledger_dir": ledger_dir, "authorization": authorization, "closed": [frozen]}


def bind(cases, trial=None):
    """The frozen cases under the trial in force: a copy whose authorization is the trial's."""
    trial = trial or active()
    return dict(cases, authorization=trial["authorization"])


def load_cases():
    with open(FROZEN_CASES) as handle:
        return bind(json.load(handle))


def known_authorizations():
    """The trial in force first, then every closed trial; a saved run must name one of them."""
    trial = active()
    return [trial["authorization"]] + [closed["authorization"] for closed in trial["closed"]]
