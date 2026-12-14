"""Versioned API v1 endpoints for M1 Actions capability manifest and policy management."""

from .. import automation
from ..api import endpoint, fields, newest
from ..collaboration import cursor
from . import definitions, manifest, validator


@endpoint("GET", anonymous=True)
def capabilities(request):
    fields(request)
    return manifest.document()


@endpoint("GET", member=True, atomic_read=True)
def collection(request, repo):
    fields(request)
    return {
        "items": [
            definitions.serialize_policy(row, include_pins=False)
            for row in definitions.latest(repo).order_by("path")
        ]
    }


@endpoint("POST", admin=True)
def validate(request, repo):
    def prepare(work, data):
        validated = validator.validate_at_commit(work, data["ref"], data["path"])
        return lambda current: definitions.build_preview(current, validated)

    return automation.write(
        request, repo, ("path", "ref"), prepare, owner=True, validate=True
    )


@endpoint("POST", admin=True)
def approve(request, repo):
    def prepare(work, data):
        expected_version = definitions.parse_version(data["version"])
        validated = validator.validate_at_commit(work, data["ref"], data["path"])
        return lambda current: definitions.approve(
            current, request.principal, expected_version, validated
        )

    return automation.write(
        request, repo, ("path", "ref", "version"), prepare, owner=True
    )


@endpoint("GET", member=True, atomic_read=True)
def detail(request, repo, policy_id, history=False):
    row = definitions.lookup(repo, policy_id)
    if history:
        return newest(
            definitions.history(repo, row.path),
            cursor(request),
            lambda item: definitions.serialize_policy(item, include_pins=True),
        )
    fields(request)
    return definitions.serialize_policy(row, include_pins=True)


@endpoint("POST", admin=True)
def disable(request, repo, policy_id):
    def commit(current):
        return definitions.disable(current, request.principal, policy_id)

    return automation.write(
        request, repo, (), lambda work, data: commit, owner=True
    )
