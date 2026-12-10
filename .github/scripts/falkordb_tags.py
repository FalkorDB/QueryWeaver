"""Print the FalkorDB image tags CI tests against, as a JSON list.

FalkorDB publishes no tag that follows the newest 4.x or 6.x release (there is
no ``v4`` or ``6``), only exact versions plus ``latest``. So CI asks Docker Hub
for the highest ``vX.Y.Z`` / ``X.Y.Z`` tag of each supported major version and
tests those alongside ``latest``. 4.x tags carry a ``v`` prefix, 6.x tags do not.

Fails loudly rather than falling back to an old version: a silent fallback
would report green against a release nobody asked to test.

Usage: python3 .github/scripts/falkordb_tags.py  ->  ["v4.22.6", "6.2.1", "latest"]

When ``FALKORDB_IMAGE_TAG`` is set (the nightly's ``edge``, or the tag chosen on
a manual run) only that tag is printed, with no Docker Hub lookup.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

REPOSITORY = "falkordb/falkordb"
# Major versions QueryWeaver supports, each with the tag shape it is published
# under. Add a line here when a new major version should be tested.
SUPPORTED_MAJORS = {
    4: re.compile(r"^v4\.(\d+)\.(\d+)$"),
    6: re.compile(r"^6\.(\d+)\.(\d+)$"),
}
ATTEMPTS = 3
# Docker's own rule for a tag name.
TAG_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def _fetch_json(url: str) -> dict:
    """GET a Docker Hub API page, retrying transient failures."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return json.load(response)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == ATTEMPTS:
                raise
            print(f"Docker Hub request failed ({exc}), retrying...", file=sys.stderr)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def _tag_names(name_filter: str) -> list[str]:
    """Every tag of REPOSITORY whose name contains ``name_filter``."""
    url = (
        f"https://hub.docker.com/v2/repositories/{REPOSITORY}/tags"
        f"?page_size=100&name={name_filter}"
    )
    names: list[str] = []
    while url:
        page = _fetch_json(url)
        names.extend(result["name"] for result in page.get("results", []))
        url = page.get("next")
    return names


def newest_tag(major: int, pattern: re.Pattern[str]) -> str:
    """The highest exact release tag of one major version."""
    releases = []
    for name in _tag_names(f"{major}."):
        match = pattern.match(name)
        if match:
            releases.append(((int(match.group(1)), int(match.group(2))), name))
    if not releases:
        raise SystemExit(f"No {REPOSITORY} release tags found for FalkorDB {major}.x")
    return max(releases)[1]


def main() -> None:
    override = os.environ.get("FALKORDB_IMAGE_TAG", "").strip()
    if override:
        if not TAG_PATTERN.match(override):
            raise SystemExit(f"Not a valid Docker image tag: {override!r}")
        print(json.dumps([override]))
        return
    tags = [newest_tag(major, pattern) for major, pattern in SUPPORTED_MAJORS.items()]
    tags.append("latest")
    print(json.dumps(tags))


if __name__ == "__main__":
    main()
