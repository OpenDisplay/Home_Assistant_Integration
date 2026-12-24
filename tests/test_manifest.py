"""Checks on the integration's manifest."""

from importlib.metadata import requires
import json
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

MANIFEST = (
    Path(__file__).parent.parent / "custom_components" / "opendisplay" / "manifest.json"
)


def test_the_packages_of_every_extra_are_requirements_too() -> None:
    """Home Assistant ignores extras: once the package itself is installed, theirs never are."""
    requirements = [
        Requirement(line) for line in json.loads(MANIFEST.read_text())["requirements"]
    ]
    named = {canonicalize_name(requirement.name) for requirement in requirements}
    from_extras = {
        canonicalize_name(dependency.name)
        for requirement in requirements
        for extra in requirement.extras
        for dependency in map(Requirement, requires(requirement.name) or [])
        if dependency.marker is not None
        and dependency.marker.evaluate({"extra": extra})
        and not dependency.marker.evaluate({"extra": ""})
    }

    assert from_extras
    assert from_extras <= named
