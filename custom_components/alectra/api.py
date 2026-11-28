"""API client for Alectra Green Button ESPI endpoints."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from homeassistant.helpers import config_entry_oauth2_flow

from .model import UsagePoint
from .parsers.espi import parse_xml
from .redact import get_logger

_LOGGER = get_logger(__name__)


def _is_safe_url(url: str, allowed_host: str | None) -> bool:
    """Validate that a URL points to the expected API host."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    return parsed.hostname == allowed_host


def _redact_url(url: str) -> str:
    """Mask customer-identifying IDs in a URL so it is safe to log."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<invalid url>"
    path = re.sub(r"/(?=[^/]*\d)[^/]+", "/***", parsed.path)
    return f"{parsed.scheme}://{parsed.hostname}{path}"


class AlectraApiClient:
    """Client for the Green Button ESPI REST API."""

    def __init__(
        self,
        session: config_entry_oauth2_flow.OAuth2Session,
        subscription_uri: str,
        api_url: str,
    ) -> None:
        self._session = session
        self._subscription_uri = subscription_uri
        self._api_url = api_url
        self._allowed_host = urlparse(api_url).hostname

    async def async_get_usage_points(
        self,
        published_min: datetime | None = None,
        published_max: datetime | None = None,
    ) -> list[UsagePoint]:
        """Fetch usage data, trying multiple endpoint patterns."""
        await self._session.async_ensure_token_valid()

        params: dict[str, str] = {}
        if published_min:
            params["published-min"] = published_min.isoformat()
        if published_max:
            params["published-max"] = published_max.isoformat()

        urls_to_try = self._build_candidate_urls()

        last_error: Exception | None = None
        for url in urls_to_try:
            try:
                result = await self._fetch_and_parse(url, params)
                if result is not None:
                    return result
            except AlectraApiError as err:
                _LOGGER.debug("URL %s failed: %s", _redact_url(url), err)
                last_error = err
                continue

        if last_error:
            raise last_error
        return []

    async def async_fetch_meter_readings(
        self, usage_points: list[UsagePoint]
    ) -> None:
        """Fetch MeterReading data for UsagePoints that have none.

        The batch endpoint may only return top-level UsagePoint info with
        related links. This follows those links to get the actual readings.
        """
        await self._session.async_ensure_token_valid()

        for up in usage_points:
            if up.meter_readings:
                continue

            mr_links = [l for l in up.related_links if "/MeterReading" in l]

            for mr_link in mr_links:
                if not _is_safe_url(mr_link, self._allowed_host):
                    _LOGGER.warning(
                        "Skipping untrusted MeterReading URL "
                        "(not HTTPS or host mismatch)"
                    )
                    continue

                _LOGGER.debug(
                    "Fetching MeterReading from related link: %s",
                    _redact_url(mr_link),
                )

                accept_headers = [
                    "application/xml",
                    "application/atom+xml",
                    "text/xml",
                    "*/*",
                ]
                resp = None
                text = ""
                content_type = ""

                for accept in accept_headers:
                    try:
                        resp = await self._session.async_request(
                            "GET",
                            mr_link,
                            headers={"Accept": accept},
                        )
                        text = await resp.text()
                        content_type = resp.headers.get("Content-Type", "")

                        _LOGGER.debug(
                            "MeterReading response (Accept: %s): "
                            "status=%s, content-type=%s, length=%d",
                            accept, resp.status, content_type, len(text),
                        )

                        if resp.status == 200:
                            break
                        if resp.status != 406:
                            break
                    except Exception:
                        _LOGGER.exception(
                            "Error with Accept: %s for %s",
                            accept,
                            _redact_url(mr_link),
                        )
                        continue

                if resp is None or resp.status != 200 or "text/html" in content_type:
                    _LOGGER.warning(
                        "Could not fetch MeterReading from %s "
                        "(status=%s, content-type=%s)",
                        _redact_url(mr_link),
                        resp.status if resp else "no response",
                        content_type,
                    )
                    continue

                try:
                    if text.strip():
                        sub_points = parse_xml(text)
                        for sp in sub_points:
                            up.meter_readings.extend(sp.meter_readings)
                        if not up.meter_readings:
                            _LOGGER.debug(
                                "No meter readings found in sub-feed"
                            )
                except Exception:
                    _LOGGER.exception(
                        "Error parsing MeterReading from %s",
                        _redact_url(mr_link),
                    )

    def _build_candidate_urls(self) -> list[str]:
        """Build a list of candidate API URLs to try."""
        sub_uri = self._subscription_uri
        api_url = self._api_url

        urls = []

        if "://" in sub_uri and not _is_safe_url(sub_uri, self._allowed_host):
            # Never send the bearer token to a non-HTTPS or unexpected host;
            # fall back to building the URL from the trusted API base.
            _LOGGER.warning(
                "Subscription URI is not an HTTPS URL on the expected API host; "
                "building request URLs from the configured API base instead"
            )
            sub_uri = sub_uri.rstrip("/").split("/")[-1]

        if "://" in sub_uri:
            if "/Batch/Subscription/" in sub_uri:
                urls.append(sub_uri)
                urls.append(sub_uri.replace("/Batch/Subscription/", "/Subscription/"))
            elif "/Subscription/" in sub_uri:
                urls.append(
                    sub_uri.replace("/Subscription/", "/Batch/Subscription/")
                )
                urls.append(sub_uri)
            else:
                urls.append(sub_uri)
            plain_sub = sub_uri.replace("/Batch/Subscription/", "/Subscription/")
            urls.append(f"{plain_sub}/UsagePoint")
        else:
            sub_id = sub_uri.rstrip("/").split("/")[-1] if "/" in sub_uri else sub_uri
            urls.extend([
                f"{api_url}/Batch/Subscription/{sub_id}",
                f"{api_url}/Subscription/{sub_id}",
                f"{api_url}/Subscription/{sub_id}/UsagePoint",
            ])

        _LOGGER.debug(
            "Candidate API URLs: %s", [_redact_url(u) for u in urls]
        )
        return urls

    async def _fetch_and_parse(
        self, url: str, params: dict[str, str]
    ) -> list[UsagePoint] | None:
        """Fetch a URL and parse the XML response.

        Returns None if the response is HTML (wrong endpoint).
        Raises AlectraApiError on real errors.
        """
        _LOGGER.debug("Trying URL: %s", _redact_url(url))

        resp = await self._session.async_request(
            "GET",
            url,
            params=params if params else None,
            headers={"Accept": "application/atom+xml"},
        )

        text = await resp.text()
        content_type = resp.headers.get("Content-Type", "")
        _LOGGER.debug(
            "Response from %s: status=%s, content-type=%s, length=%d",
            _redact_url(url), resp.status, content_type, len(text),
        )

        if "text/html" in content_type or text.strip().startswith("<!DOCTYPE"):
            _LOGGER.warning(
                "Got HTML response from %s (probably Blazor SPA catch-all), skipping",
                _redact_url(url),
            )
            return None

        if resp.status == 401:
            raise AlectraApiError("Unauthorized (401)")

        if resp.status == 403:
            raise AlectraApiError("Forbidden (403)")

        if resp.status == 404:
            _LOGGER.warning("Not found (404) from %s", _redact_url(url))
            return None

        if resp.status != 200:
            _LOGGER.error(
                "Error fetching Green Button data: %s %s", resp.status, text[:500]
            )
            raise AlectraApiError(f"API returned status {resp.status}")

        if not text.strip():
            _LOGGER.warning("Empty response from %s", _redact_url(url))
            return []

        try:
            result = parse_xml(text)
            _LOGGER.info(
                "Parsed %d usage points from %s", len(result), _redact_url(url)
            )
            return result
        except Exception as err:
            _LOGGER.error(
                "Failed to parse XML from %s: %s", _redact_url(url), err
            )
            raise AlectraApiError("Failed to parse API response") from err

    async def async_get_recent_usage(
        self, hours: int = 48
    ) -> list[UsagePoint]:
        """Fetch recent usage data (default last 48 hours)."""
        now = datetime.now(tz=timezone.utc)
        return await self.async_get_usage_points(
            published_min=now - timedelta(hours=hours),
            published_max=now,
        )

    async def async_check_connection(self) -> bool:
        """Verify the API connection works."""
        await self._session.async_ensure_token_valid()
        try:
            status_url = f"{self._api_url}/ReadServiceStatus"
            resp = await self._session.async_request("GET", status_url)
            return resp.status == 200
        except Exception:
            _LOGGER.exception("Connection check failed")
            return False


class AlectraApiError(Exception):
    """Error from the Alectra Green Button API."""
