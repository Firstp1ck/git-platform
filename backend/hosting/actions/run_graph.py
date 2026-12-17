"""Project immutable attempt metadata into the member-visible dependency graph."""

from ..errors import Unavailable
from . import graph
from .requirements import JOB_KEY


def serialize(run):
    latest = run.attempts.only("attempt_number").order_by("-attempt_number").first()
    stored = getattr(latest, "graph", None)
    return {
        "run_id": run.pk,
        "attempt_id": latest.pk if latest else None,
        "attempt_number": latest.attempt_number if latest else None,
        "nodes": nodes(stored) if stored is not None else None,
    }


def nodes(stored):
    templates = stored.templates
    if not isinstance(templates, dict) or not isinstance(stored.contexts, dict):
        raise Unavailable("Reading the Actions graph")
    if not isinstance(stored.contexts.get(graph.CALLS_KEY, {}), dict):
        raise Unavailable("Reading the Actions graph")
    calls = graph.graph_calls(stored)
    if len(templates) + len(calls) > graph.MAX_GRAPH_TEMPLATES or templates.keys() & calls.keys():
        raise Unavailable("Reading the Actions graph")

    declared = templates | calls
    for key in declared:
        if (
            len(key) > graph.MAX_JOB_KEY
            or not JOB_KEY.fullmatch(key)
            or key.count("/") > graph.MAX_CALL_DEPTH
        ):
            raise Unavailable("Reading the Actions graph")

    result = []
    for key in sorted(declared):
        node = declared[key]
        if not isinstance(node, dict):
            raise Unavailable("Reading the Actions graph")
        scope = key.rpartition("/")[0]
        parent = node.get("call")
        needs = node.get("needs")
        if (
            parent != (scope or None)
            or (parent is not None and parent not in calls)
            or not isinstance(needs, list)
        ):
            raise Unavailable("Reading the Actions graph")
        direct = {}
        for target in needs:
            if (
                not isinstance(target, str)
                or target not in declared
                or target == key
                or target.rpartition("/")[0] != scope
            ):
                raise Unavailable("Reading the Actions graph")
            direct[target] = None
        result.append(
            {
                "key": key,
                "kind": "call" if key in calls else "job",
                "parent": parent,
                "needs": list(direct),
            }
        )
    return result
