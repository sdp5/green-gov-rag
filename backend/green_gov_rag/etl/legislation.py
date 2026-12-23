"""Find the current version of legislation on the Federal Register.

The register publishes each compilation at a dated address, so a direct link
keeps serving the old law after an amendment. The document config therefore
uses undated "latest" links, which are resolved here on every ingest.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import requests

from green_gov_rag.types import DEFAULT_DOWNLOAD_TIMEOUT, DEFAULT_HTTP_HEADERS

logger = logging.getLogger(__name__)

REGISTER_API = "https://api.prod.legislation.gov.au/v1"
LATEST_LINK = re.compile(
    r"https://www\.legislation\.gov\.au/(\w+)/latest/text/original/pdf"
)


def _query(resource: str, query: str, orderby: str = "") -> list[dict[str, Any]]:
    """Return the matching rows of a register API resource."""
    response = requests.get(
        f"{REGISTER_API}/{resource}",
        params={"$filter": query, **({"$orderby": orderby} if orderby else {})},
        headers=DEFAULT_HTTP_HEADERS,
        timeout=DEFAULT_DOWNLOAD_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()["value"]


def resolve_download_url(url: str) -> list[tuple[str, str]]:
    """Resolve a configured link to the files to download.

    Args:
        url: Link from the document config

    Returns:
        Pairs of (stable link, download link). The stable link identifies the
        document and stays the same between compilations. A title published in
        volumes gives one pair per volume, and any link that isn't a register
        "latest" link is returned unchanged.

    Raises:
        requests.RequestException: If the register can't be reached
        ValueError: If the title is not in force or has no PDF
    """
    match = LATEST_LINK.fullmatch(url)
    if not match:
        return [(url, url)]

    title_id = match[1]
    versions = _query("versions", f"titleId eq '{title_id}' and isCurrent eq true")
    if not versions:
        raise ValueError(f"No version of {title_id} is in force")
    in_force = versions[0]["start"][:10]

    # An amendment can be in force before the register has compiled its PDF
    documents = _query(
        "documents",
        f"titleId eq '{title_id}' and start le {in_force} "
        "and format eq 'Pdf' and type eq 'Primary'",
        orderby="start desc",
    )
    if not documents:
        raise ValueError(f"No PDF of {title_id} is published")
    start = documents[0]["start"][:10]
    if start != in_force:
        logger.warning(
            "%s: using the PDF of %s, as the version of %s has none yet",
            title_id,
            start,
            in_force,
        )

    compilation = [d for d in documents if d["start"][:10] == start]
    volumes = sorted({document["volumeNumber"] for document in compilation})
    retrospective_start = compilation[0]["retrospectiveStart"][:10]
    current = url.replace("/latest/", f"/{start}/{retrospective_start}/")
    # Volume 0 means the title is a single file
    return [
        (f"{url}/{volume}", f"{current}/{volume}") if volume else (url, current)
        for volume in volumes
    ]


def dropped_volume_candidates(url: str, current: list[str]) -> list[str]:
    """List stable links that an earlier compilation may have used.

    Args:
        url: Link from the document config
        current: Stable links of the current compilation

    Returns:
        Links to check for stored copies, or nothing for ordinary links
    """
    if not LATEST_LINK.fullmatch(url):
        return []
    possible = [url, *(f"{url}/{volume}" for volume in range(1, 11))]
    return [link for link in possible if link not in current]
