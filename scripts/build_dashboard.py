#!/usr/bin/env python3
"""Build the ZeroClaw distribution and repository metrics dashboard.

The live services remain the source of truth. This script writes a timestamped
snapshot plus a self-contained HTML dashboard into this repository.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SNAPSHOT_DIR = DATA_DIR / "snapshots"
INDEX_PATH = ROOT / "index.html"
LATEST_PATH = DATA_DIR / "latest.json"
DAILY_PATH = DATA_DIR / "daily.json"
DATABASE_PATH = DATA_DIR / "metrics.sqlite"
NOW = dt.datetime.now(dt.timezone.utc)
OWNER = "zeroclaw-labs"
REPO = "zeroclaw"
FULL_REPO = f"{OWNER}/{REPO}"
USER_AGENT = "zeroclaw-metrics-dashboard (https://github.com/zeroclaw-labs/zeroclaw)"
SNAPSHOT_SCHEMA_VERSION = 3
GITHUB_API_VERSION = "2022-11-28"
ACTIVITY_WINDOW_DAYS = 28
CORE_SOURCES = ("github_repo", "releases", "ghcr")
PUBLIC_USAGE_SCHEMA_VERSION = 1
OPENROUTER_APP_SLUG = "zeroclaw"
OPENROUTER_APP_URL = f"https://openrouter.ai/apps/{OPENROUTER_APP_SLUG}"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models?limit=1000"
# The app page embeds its chart data in escaped React Server Component JSON. Newest shape first:
# since about 2026-10-08 the chart is {"daily": [...], "weekly": [...]}; before that it was a bare list.
OPENROUTER_DAILY_PATTERNS = (
    r'\\"data\\":\{\\"daily\\":(\[\{\\"x\\":.*?\}\]),\\"weekly\\":',
    r'\\"data\\":(\[\{\\"x\\":.*?\}\]),\\"appName\\":\\"ZeroClaw\\",\\"forecast\\"',
)
PUBLIC_USAGE_SOURCE_NAMES = {
    "openrouter": "OpenRouter",
}
PUBLIC_USAGE_OUTPUT_SHARES = {
    "low": 0.05,
    "central": 0.10,
    "high": 0.20,
}


def run(args: list[str], *, input_text: str | None = None) -> str:
    return subprocess.check_output(args, cwd=ROOT, input=input_text, text=True)


def gh_api(path: str, jq: str | None = None) -> Any:
    args = ["gh", "api", "-H", f"X-GitHub-Api-Version: {GITHUB_API_VERSION}", path]
    if jq:
        args += ["--jq", jq]
    return json.loads(run(args))


def gh_graphql(query: str, **variables: str) -> Any:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value:
            args.extend(["-F", f"{key}={value}"])
    return json.loads(run(args))


def gh_stats(path: str, *, attempts: int = 4) -> list[Any]:
    for attempt in range(attempts):
        value = gh_api(path)
        if isinstance(value, list) and value:
            return value
        if attempt < attempts - 1:
            time.sleep(2**attempt)
    raise RuntimeError(f"GitHub statistics endpoint returned no data after {attempts} attempts: {path}")


def gh_api_paginated(path: str) -> list[Any]:
    raw = run(
        ["gh", "api", "-H", f"X-GitHub-Api-Version: {GITHUB_API_VERSION}", path, "--paginate"]
    )
    decoder = json.JSONDecoder()
    idx = 0
    out: list[Any] = []
    while idx < len(raw):
        while idx < len(raw) and raw[idx].isspace():
            idx += 1
        if idx >= len(raw):
            break
        value, idx = decoder.raw_decode(raw, idx)
        if isinstance(value, list):
            out.extend(value)
        else:
            out.append(value)
    return out


def get_json(url: str, headers: dict[str, str] | None = None) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def get_text(url: str, headers: dict[str, str] | None = None) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as response:
        return response.read().decode("utf-8")


def embedded_json(page: str, pattern: str, label: str) -> Any:
    match = re.search(pattern, page, re.S)
    if not match:
        raise ValueError(f"OpenRouter app page did not contain {label}")
    escaped = match.group(1)
    try:
        decoded = json.loads(f'"{escaped}"')
        return json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise ValueError(f"OpenRouter {label} was not valid embedded JSON") from exc


def parse_openrouter_app_page(page: str) -> dict[str, Any]:
    metadata = re.search(
        r'\\"totalTokens\\":(\d+),\\"rank\\":.*?,\\"modelsUsed\\":(\d+)',
        page,
        re.S,
    )
    if not metadata:
        raise ValueError("OpenRouter app page did not contain usage metadata")

    daily = None
    for pattern in OPENROUTER_DAILY_PATTERNS:
        if re.search(pattern, page, re.S):
            daily = embedded_json(page, pattern, "daily usage chart")
            break
    if daily is None:
        raise ValueError("OpenRouter app page did not contain daily usage chart")
    model_totals = embedded_json(
        page,
        r'\\"appModelAnalytics\\":(\[\{.*?\}\]),\\"appName\\":\\"ZeroClaw\\"',
        "model usage rankings",
    )
    if not isinstance(daily, list) or not isinstance(model_totals, list):
        raise ValueError("OpenRouter usage payload had an unexpected shape")

    return {
        "reported_total_tokens": int(metadata.group(1)),
        "models_used": int(metadata.group(2)),
        "daily": daily,
        "model_totals": model_totals,
    }


def openrouter_price_catalog(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = {}
    for model in payload.get("data", []):
        model_id = str(model.get("id") or "")
        canonical_slug = str(model.get("canonical_slug") or "")
        pricing = model.get("pricing") if isinstance(model.get("pricing"), dict) else {}
        if not model_id or ":" in model_id or not canonical_slug:
            continue
        try:
            prompt = round(float(pricing["prompt"]) * 1_000_000, 9)
            completion = round(float(pricing["completion"]) * 1_000_000, 9)
        except (KeyError, TypeError, ValueError):
            continue
        if prompt < 0 or completion < 0:
            continue
        catalog[canonical_slug] = {
            "model_id": model_id,
            "model_name": model.get("name") or model_id,
            "input_usd_per_million": prompt,
            "output_usd_per_million": completion,
        }
    return catalog


def estimate_public_usage(
    model_tokens: dict[str, int],
    catalog: dict[str, dict[str, Any]],
    *,
    total_tokens: int | None = None,
) -> dict[str, Any]:
    rows = []
    priced_tokens = 0
    scenario_costs = {name: 0.0 for name in PUBLIC_USAGE_OUTPUT_SHARES}
    for model_key, raw_tokens in sorted(model_tokens.items(), key=lambda item: item[1], reverse=True):
        tokens = int(raw_tokens)
        price = catalog.get(model_key)
        row: dict[str, Any] = {"model_key": model_key, "tokens": tokens}
        if price is not None:
            priced_tokens += tokens
            row.update(price)
            row["estimated_spend_usd"] = round(
                tokens
                / 1_000_000
                * (
                    (1 - PUBLIC_USAGE_OUTPUT_SHARES["central"])
                    * price["input_usd_per_million"]
                    + PUBLIC_USAGE_OUTPUT_SHARES["central"]
                    * price["output_usd_per_million"]
                ),
                6,
            )
            for name, output_share in PUBLIC_USAGE_OUTPUT_SHARES.items():
                scenario_costs[name] += (
                    tokens
                    / 1_000_000
                    * (
                        (1 - output_share) * price["input_usd_per_million"]
                        + output_share * price["output_usd_per_million"]
                    )
                )
        rows.append(row)

    observed_tokens = int(total_tokens if total_tokens is not None else sum(model_tokens.values()))
    coverage = priced_tokens / observed_tokens if observed_tokens else 0.0
    scale = observed_tokens / priced_tokens if priced_tokens else None

    def scaled(name: str) -> float | None:
        if scale is None:
            return None
        return round(scenario_costs[name] * scale, 6)

    return {
        "total_tokens": observed_tokens,
        "priced_tokens": priced_tokens,
        "unpriced_tokens": max(observed_tokens - priced_tokens, 0),
        "pricing_coverage_pct": round(coverage * 100, 4),
        "estimated_spend_usd": scaled("central"),
        "estimated_spend_low_usd": scaled("low"),
        "estimated_spend_high_usd": scaled("high"),
        "models": rows,
    }


def collect_openrouter_public_usage() -> dict[str, Any]:
    parsed = parse_openrouter_app_page(get_text(OPENROUTER_APP_URL))
    catalog = openrouter_price_catalog(get_json(OPENROUTER_MODELS_URL))

    daily = []
    for raw in parsed["daily"]:
        day = str(raw.get("x") or "")[:10]
        breakdown = raw.get("ys") if isinstance(raw.get("ys"), dict) else {}
        model_tokens = {
            str(model): int(tokens)
            for model, tokens in breakdown.items()
            if model != "Others" and isinstance(tokens, int | float)
        }
        total_tokens = sum(int(tokens) for tokens in breakdown.values())
        estimated = estimate_public_usage(model_tokens, catalog, total_tokens=total_tokens)
        daily.append(
            {
                "day": day,
                "is_partial": day == NOW.date().isoformat(),
                **estimated,
            }
        )

    top_model_tokens = {
        str(row["model_permaslug"]): int(row["total_tokens"])
        for row in parsed["model_totals"]
        if row.get("model_permaslug") and isinstance(row.get("total_tokens"), int | float)
    }
    estimate = estimate_public_usage(
        top_model_tokens,
        catalog,
        total_tokens=parsed["reported_total_tokens"],
    )
    window_total = sum(int(row["total_tokens"]) for row in daily)
    if window_total != parsed["reported_total_tokens"]:
        raise ValueError(
            "OpenRouter total token counter did not match the sum of the daily usage chart "
            f"({parsed['reported_total_tokens']} != {window_total})"
        )

    return {
        "source": "openrouter",
        "source_kind": "public_app_analytics",
        "entity": OPENROUTER_APP_SLUG,
        "source_url": OPENROUTER_APP_URL,
        "window_start": daily[0]["day"] if daily else None,
        "window_end": daily[-1]["day"] if daily else None,
        "window_days": len(daily),
        "reported_total_tokens": parsed["reported_total_tokens"],
        "models_used": parsed["models_used"],
        "daily": daily,
        "top_models": estimate.pop("models"),
        "estimate": estimate,
        "estimation_method": {
            "currency": "USD",
            "price_basis": "OpenRouter model catalog prices observed during collection",
            "unpriced_tokens": "scaled at the priced-token blended rate",
            "input_output_split": {
                name: {"input": 1 - share, "output": share}
                for name, share in PUBLIC_USAGE_OUTPUT_SHARES.items()
            },
            "excludes": [
                "cache read/write pricing",
                "reasoning-token pricing not represented in total tokens",
                "provider routing differences",
                "long-context price overrides",
                "per-request and tool fees",
                "credit-purchase or platform fees",
            ],
        },
    }


PUBLIC_USAGE_SOURCE_COLLECTORS = (
    ("openrouter", collect_openrouter_public_usage),
)


def collect_public_inference_usage() -> dict[str, Any]:
    sources = []
    statuses = []
    for source_name, collector in PUBLIC_USAGE_SOURCE_COLLECTORS:
        collected_at = dt.datetime.now(dt.timezone.utc).isoformat()
        try:
            sources.append(collector())
            statuses.append({"source": source_name, "ok": True, "collected_at": collected_at})
        except Exception as exc:
            statuses.append(
                {
                    "source": source_name,
                    "ok": False,
                    "collected_at": collected_at,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    return {
        "schema_version": PUBLIC_USAGE_SCHEMA_VERSION,
        "sources": sources,
        "source_status": statuses,
    }


def parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


# Bump when the definition of an installable asset changes. Cumulative release counters are
# not compared across versions, so a definition change never shows up as downloads.
RELEASE_ASSET_FILTER_VERSION = 2
INSTALLABLE_SUFFIXES = (".tar.gz", ".zip", ".exe", ".msi", ".deb", ".rpm", ".AppImage", ".dmg")
NON_INSTALL_MARKERS = ("sigstore", "verification", "sbom", ".spdx.", ".cdx.", "checksum", "sha256", "signature", ".sig")


def is_installable_asset(name: str) -> bool:
    if name == "install.sh":
        return True
    return (
        name.lower().startswith("zeroclaw")
        and name.endswith(INSTALLABLE_SUFFIXES)
        and not any(marker in name.lower() for marker in NON_INSTALL_MARKERS)
    )


def asset_category(name: str) -> str:
    if name == "install.sh":
        return "Install script"
    if name.endswith(".dmg"):
        return "DMG"
    if name.endswith((".exe", ".msi")):
        return "Windows installer"
    if name.endswith((".deb", ".rpm")):
        return "Linux package"
    if name.endswith(".AppImage"):
        return "AppImage"
    if name.endswith(".zip"):
        return "Windows zip"
    if "apple-darwin" in name:
        return "macOS tarball"
    if "linux-android" in name or "androideabi" in name:
        return "Android"
    if "unknown-linux-gnu" in name:
        return "Linux GNU"
    if "unknown-linux-musl" in name:
        return "Linux musl"
    if "gnueabihf" in name:
        return "Linux ARM"
    return "Other installable"


def is_payload_asset(name: str) -> bool:
    return is_installable_asset(name) and name != "install.sh"


def collect_releases() -> dict[str, Any]:
    releases = [
        release
        for release in gh_api_paginated(f"repos/{FULL_REPO}/releases?per_page=100")
        if not release.get("draft") and release.get("published_at")
    ]
    rows: list[dict[str, Any]] = []
    asset_totals: defaultdict[str, int] = defaultdict(int)

    for release in releases:
        published_at = parse_iso(release["published_at"])
        age_days = max((NOW - published_at).total_seconds() / 86400, 1 / 24)
        installable = [a for a in release.get("assets", []) if is_installable_asset(a["name"])]
        payload_assets = [a for a in installable if is_payload_asset(a["name"])]
        total = sum(int(a["download_count"]) for a in installable)
        payload_total = sum(int(a["download_count"]) for a in payload_assets)
        bootstrap_total = sum(int(a["download_count"]) for a in installable if a["name"] == "install.sh")
        if not total:
            continue

        mix: defaultdict[str, int] = defaultdict(int)
        for asset in installable:
            count = int(asset["download_count"])
            mix[asset_category(asset["name"])] += count
            asset_totals[asset_category(asset["name"])] += count

        rows.append(
            {
                "tag": release["tag_name"],
                "name": release.get("name") or release["tag_name"],
                "published_at": release["published_at"],
                "published_date": release["published_at"][:10],
                "prerelease": bool(release["prerelease"]),
                "asset_count": len(installable),
                "downloads": total,
                "payload_downloads": payload_total,
                "bootstrap_downloads": bootstrap_total,
                "age_days": age_days,
                "downloads_per_week": total / (age_days / 7),
                "payload_downloads_per_week": payload_total / (age_days / 7),
                "mix": dict(sorted(mix.items(), key=lambda item: item[1], reverse=True)),
            }
        )

    top_by_rate = sorted(rows, key=lambda row: (row["downloads_per_week"], row["downloads"]), reverse=True)
    stable = [row for row in top_by_rate if not row["prerelease"]]
    recent_stable = sorted(stable, key=lambda row: row["published_at"], reverse=True)

    return {
        "asset_filter_version": RELEASE_ASSET_FILTER_VERSION,
        "release_count": len(releases),
        "published_releases": [
            {
                "tag": release["tag_name"],
                "published_at": release["published_at"],
                "prerelease": bool(release["prerelease"]),
            }
            for release in releases
        ],
        "with_installable_downloads": len(rows),
        "installable_downloads_total": sum(row["downloads"] for row in rows),
        "payload_downloads_total": sum(row["payload_downloads"] for row in rows),
        "bootstrap_downloads_total": sum(row["bootstrap_downloads"] for row in rows),
        "stable_downloads_total": sum(row["downloads"] for row in rows if not row["prerelease"]),
        "prerelease_downloads_total": sum(row["downloads"] for row in rows if row["prerelease"]),
        "top_by_rate": top_by_rate[:15],
        "recent_stable": recent_stable[:12],
        "all_installable": sorted(rows, key=lambda row: row["published_at"], reverse=True),
        "asset_totals": dict(sorted(asset_totals.items(), key=lambda item: item[1], reverse=True)),
    }


def parse_ghcr_html(package_html: str) -> dict[str, Any]:
    total_match = re.search(r"Total downloads</span>\s*<h3 title=\"([0-9]+)\">([^<]+)</h3>", package_html)
    if not total_match:
        raise ValueError("GitHub Packages HTML did not contain the total download counter")
    daily_rows = re.findall(r'data-merge-count="([0-9]+)"\s*data-date="([0-9-]+)"', package_html)
    if not daily_rows:
        raise ValueError("GitHub Packages HTML did not contain the daily download chart")
    daily = sorted({date: int(count) for count, date in daily_rows}.items())

    visible_versions: list[dict[str, Any]] = []
    for item in re.findall(r"<li[^>]*Box-row[^>]*>(.*?)</li>", package_html, re.S):
        if "Version downloads" not in item:
            continue
        labels = re.findall(r"\?tag=([^\"&]+)[^\"]*\">([^<]+)</a>", item)
        count_match = re.search(r'octicon-download.*?</svg>\s*([0-9,]+)\s*<span class="sr-only">Version downloads', item, re.S)
        digest_match = re.search(r"value=\"(sha256:[a-f0-9]+)\"", item)
        if labels and count_match:
            visible_versions.append(
                {
                    "tags": [html.unescape(label_text) for _, label_text in labels],
                    "downloads": int(count_match.group(1).replace(",", "")),
                    "digest": digest_match.group(1) if digest_match else None,
                }
            )

    return {
        "total_downloads": int(total_match.group(1)),
        "total_downloads_display": total_match.group(2),
        "last_30_daily": [{"date": date, "downloads": count} for date, count in daily],
        "last_30_downloads": sum(count for _, count in daily),
        "last_7_downloads": sum(count for _, count in daily[-7:]),
        "visible_versions": visible_versions[:12],
    }


def collect_ghcr() -> dict[str, Any]:
    token = run(["gh", "auth", "token"]).strip()
    package = gh_api(f"orgs/{OWNER}/packages/container/{REPO}")
    versions = gh_api_paginated(f"orgs/{OWNER}/packages/container/{REPO}/versions?per_page=100")
    auth_headers = {"Authorization": f"Bearer {token}"}
    package_html = get_text(f"https://github.com/orgs/{OWNER}/packages/container/package/{REPO}", auth_headers)
    parsed_html = parse_ghcr_html(package_html)

    tagged_versions = [
        version
        for version in versions
        if version.get("metadata", {}).get("container", {}).get("tags")
    ]
    tags = sorted({tag for version in tagged_versions for tag in version["metadata"]["container"]["tags"]})

    return {
        "package": {
            "id": package["id"],
            "visibility": package["visibility"],
            "created_at": package["created_at"],
            "updated_at": package["updated_at"],
            "version_count": package.get("version_count"),
            "html_url": package["html_url"],
        },
        **parsed_html,
        "tag_count": len(tags),
        "release_tags_present": [tag for tag in ["latest", "v0.8.2", "debian", "v0.8.2-debian"] if tag in tags],
    }


def search_count(query: str) -> int:
    encoded = urllib.parse.quote(query, safe="")
    return int(gh_api(f"search/issues?q={encoded}")["total_count"])


def collect_github_repo() -> dict[str, Any]:
    repo = gh_api(f"repos/{FULL_REPO}")
    traffic_views = gh_api(f"repos/{FULL_REPO}/traffic/views?per=day")
    traffic_clones = gh_api(f"repos/{FULL_REPO}/traffic/clones?per=day")
    traffic_referrers = gh_api(f"repos/{FULL_REPO}/traffic/popular/referrers")
    traffic_paths = gh_api(f"repos/{FULL_REPO}/traffic/popular/paths")
    since_at = (NOW - dt.timedelta(days=7)).replace(microsecond=0)
    since = since_at.isoformat().replace("+00:00", "Z")
    default_branch = repo["default_branch"]
    commits = gh_api_paginated(
        f"repos/{FULL_REPO}/commits?sha={urllib.parse.quote(default_branch)}&since={urllib.parse.quote(since)}&per_page=100"
    )
    try:
        contributor_stats = gh_stats(f"repos/{FULL_REPO}/stats/contributors")
    except RuntimeError:
        contributor_stats = []

    top_contributors = sorted(
        [
            {
                "login": item["author"]["login"] if item.get("author") else "unknown",
                "total": item["total"],
                "last_week": item["weeks"][-1].get("c", 0) if item.get("weeks") else 0,
            }
            for item in contributor_stats
        ],
        key=lambda item: item["last_week"],
        reverse=True,
    )[:10]

    return {
        "stars": repo["stargazers_count"],
        "forks": repo["forks_count"],
        "watchers": repo["subscribers_count"],
        "open_issues": search_count(f"repo:{FULL_REPO} is:issue is:open"),
        "open_pull_requests": search_count(f"repo:{FULL_REPO} is:pr is:open"),
        "default_branch": default_branch,
        "pushed_at": repo["pushed_at"],
        "updated_at": repo["updated_at"],
        "traffic": {
            "views_14d": traffic_views["count"],
            "views_uniques_14d": traffic_views["uniques"],
            "clones_14d": traffic_clones["count"],
            "clones_uniques_14d": traffic_clones["uniques"],
            "views_daily": traffic_views["views"],
            "clones_daily": traffic_clones["clones"],
            "top_referrers": traffic_referrers,
            "popular_paths": traffic_paths,
        },
        "pulse_7d": {
            "since": since,
            "prs_opened": search_count(f"repo:{FULL_REPO} is:pr created:>={since}"),
            "prs_merged": search_count(f"repo:{FULL_REPO} is:pr merged:>={since}"),
            "issues_opened": search_count(f"repo:{FULL_REPO} is:issue created:>={since}"),
            "issues_closed": search_count(f"repo:{FULL_REPO} is:issue closed:>={since}"),
            "default_branch_commits": len(commits),
        },
        "top_contributors_latest_week": top_contributors,
    }


def collect_activity_items(kind: str, since: dt.datetime) -> list[dict[str, Any]]:
    if kind not in {"issues", "pullRequests"}:
        raise ValueError(f"Unsupported activity kind: {kind}")
    review_fields = """
          reviews(first: 100) {
            totalCount
            nodes { submittedAt author { login __typename } }
          }
    """ if kind == "pullRequests" else ""
    query = f"""
      query($owner: String!, $repo: String!, $cursor: String) {{
        repository(owner: $owner, name: $repo) {{
          {kind}(first: 100, after: $cursor, orderBy: {{field: CREATED_AT, direction: DESC}}) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{
              number createdAt closedAt authorAssociation
              author {{ login __typename }}
              comments(first: 20) {{
                totalCount
                nodes {{ createdAt author {{ login __typename }} }}
              }}
              {review_fields}
            }}
          }}
        }}
      }}
    """
    cursor = ""
    rows: list[dict[str, Any]] = []
    for _ in range(100):
        response = gh_graphql(query, owner=OWNER, repo=REPO, cursor=cursor)
        connection = response["data"]["repository"][kind]
        nodes = connection.get("nodes") or []
        if not nodes:
            break
        for node in nodes:
            if parse_iso(node["createdAt"]) >= since:
                rows.append(node)
        if parse_iso(nodes[-1]["createdAt"]) < since or not connection["pageInfo"]["hasNextPage"]:
            break
        cursor = connection["pageInfo"]["endCursor"]
    else:
        raise RuntimeError(f"Exceeded GraphQL pagination guard while collecting {kind}")
    return rows


def collect_open_items(kind: str) -> list[dict[str, Any]]:
    """Every open issue or pull request, with the first comments and reviews to judge responses."""
    if kind not in {"issues", "pullRequests"}:
        raise ValueError(f"Unsupported open-item kind: {kind}")
    pr_fields = """
          isDraft
          reviews(first: 100) {
            totalCount
            nodes { submittedAt author { login __typename } }
          }
    """ if kind == "pullRequests" else ""
    query = f"""
      query($owner: String!, $repo: String!, $cursor: String) {{
        repository(owner: $owner, name: $repo) {{
          {kind}(first: 100, after: $cursor, states: OPEN, orderBy: {{field: CREATED_AT, direction: DESC}}) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{
              number createdAt authorAssociation
              author {{ login __typename }}
              comments(first: 20) {{
                totalCount
                nodes {{ createdAt author {{ login __typename }} }}
              }}
              {pr_fields}
            }}
          }}
        }}
      }}
    """
    cursor = ""
    rows: list[dict[str, Any]] = []
    for _ in range(100):
        connection = gh_graphql(query, owner=OWNER, repo=REPO, cursor=cursor)["data"]["repository"][kind]
        rows.extend(connection.get("nodes") or [])
        if not connection["pageInfo"]["hasNextPage"]:
            return rows
        cursor = connection["pageInfo"]["endCursor"]
    raise RuntimeError(f"Exceeded GraphQL pagination guard while collecting open {kind}")


def actor_login(actor: dict[str, Any] | None) -> str | None:
    if not actor:
        return None
    login = actor.get("login")
    if not login or actor.get("__typename") == "Bot" or login.lower().endswith("[bot]"):
        return None
    return str(login)


def first_human_response_at(item: dict[str, Any]) -> dt.datetime | None:
    author = actor_login(item.get("author"))
    candidates: list[dt.datetime] = []
    for row in (item.get("comments") or {}).get("nodes") or []:
        responder = actor_login(row.get("author"))
        if responder and responder != author and row.get("createdAt"):
            candidates.append(parse_iso(row["createdAt"]))
    for row in (item.get("reviews") or {}).get("nodes") or []:
        responder = actor_login(row.get("author"))
        if responder and responder != author and row.get("submittedAt"):
            candidates.append(parse_iso(row["submittedAt"]))
    return min(candidates) if candidates else None


def human_reviewers(item: dict[str, Any]) -> set[str]:
    author = actor_login(item.get("author"))
    return {
        login
        for row in (item.get("reviews") or {}).get("nodes") or []
        if row.get("submittedAt") and (login := actor_login(row.get("author"))) and login != author
    }


def fully_read(item: dict[str, Any], *connections: str) -> bool:
    """True when every comment or review on the item was fetched, so a missing reply is really missing."""
    for name in connections:
        connection = item.get(name) or {}
        total = connection.get("totalCount")
        if isinstance(total, int) and total > len(connection.get("nodes") or []):
            return False
    return True


PR_WAIT_BUCKETS = ((0, 2, "under 2 days"), (2, 7, "2 to 7 days"), (7, 30, "7 to 30 days"), (30, None, "over 30 days"))
ISSUE_WAIT_BUCKETS = ((7, 30, "7 to 30 days"), (30, 90, "30 to 90 days"), (90, None, "over 90 days"))
# Issues maintainers open for themselves are to-do items, not requests waiting on an answer.
MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def age_bucket(age_days: float, buckets: tuple[tuple[int, int | None, str], ...]) -> str | None:
    for low, high, label in buckets:
        if age_days >= low and (high is None or age_days < high):
            return label
    return None


def is_outside_item(item: dict[str, Any]) -> bool:
    return bool(actor_login(item.get("author"))) and item.get("authorAssociation") not in MAINTAINER_ASSOCIATIONS


def summarize_open_backlog(issues: list[dict[str, Any]], pull_requests: list[dict[str, Any]]) -> dict[str, Any]:
    """Outside issues nobody has answered for a week, and ready PRs with no review yet."""
    outside = [item for item in issues if is_outside_item(item)]
    unanswered: dict[str, int] = {label: 0 for _, _, label in ISSUE_WAIT_BUCKETS}
    for item in outside:
        age_days = (NOW - parse_iso(item["createdAt"])).total_seconds() / 86400
        bucket = age_bucket(age_days, ISSUE_WAIT_BUCKETS)
        if bucket and first_human_response_at(item) is None and fully_read(item, "comments"):
            unanswered[bucket] += 1
    ready = [item for item in pull_requests if not item.get("isDraft")]
    waiting: dict[str, int] = {label: 0 for _, _, label in PR_WAIT_BUCKETS}
    for item in ready:
        if human_reviewers(item) or not fully_read(item, "reviews"):
            continue
        bucket = age_bucket((NOW - parse_iso(item["createdAt"])).total_seconds() / 86400, PR_WAIT_BUCKETS)
        if bucket:
            waiting[bucket] += 1
    return {
        "policy": (
            "issues opened by people outside the project (not owner, member or collaborator, not a bot) with no "
            "comment from a non-bot account other than the author; ready PRs with no review from one"
        ),
        "open_issues": len(issues),
        "open_outside_issues": len(outside),
        "issues_unanswered_after_7d": sum(unanswered.values()),
        "issues_unanswered_by_age": unanswered,
        "ready_prs": len(ready),
        "draft_prs": len(pull_requests) - len(ready),
        "prs_awaiting_first_review": sum(waiting.values()),
        "prs_awaiting_first_review_by_age": waiting,
    }


def summarize_review_concentration(pull_requests: list[dict[str, Any]]) -> dict[str, Any]:
    """Of the PRs opened in the window that got a review, the share the two busiest reviewers reviewed."""
    reviewed = [reviewers for item in pull_requests if (reviewers := human_reviewers(item))]
    per_reviewer: defaultdict[str, int] = defaultdict(int)
    for reviewers in reviewed:
        for login in reviewers:
            per_reviewer[login] += 1
    top_two = [login for login, _ in sorted(per_reviewer.items(), key=lambda item: (-item[1], item[0]))[:2]]
    covered = sum(1 for reviewers in reviewed if reviewers & set(top_two))
    return {
        "reviewed_prs": len(reviewed),
        "reviewers": len(per_reviewer),
        "top_two_share_pct": round(covered / len(reviewed) * 100, 1) if reviewed else None,
        "top_reviewers": [
            {"login": login, "prs_reviewed": count}
            for login, count in sorted(per_reviewer.items(), key=lambda item: (-item[1], item[0]))[:5]
        ],
    }


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def summarize_responsiveness(items: list[dict[str, Any]]) -> dict[str, Any]:
    response_hours: list[float] = []
    close_hours: list[float] = []
    within_48h = 0
    response_sla_eligible = 0
    pending_within_48h = 0
    for item in items:
        created = parse_iso(item["createdAt"])
        response = first_human_response_at(item)
        if response:
            hours = max((response - created).total_seconds() / 3600, 0.0)
            response_hours.append(hours)
            response_sla_eligible += 1
            within_48h += hours <= 48
        elif (NOW - created).total_seconds() >= 48 * 3600:
            response_sla_eligible += 1
        else:
            pending_within_48h += 1
        if item.get("closedAt"):
            close_hours.append(max((parse_iso(item["closedAt"]) - created).total_seconds() / 3600, 0.0))
    return {
        "opened": len(items),
        "responded": len(response_hours),
        "unanswered": len(items) - len(response_hours),
        "pending_within_48h": pending_within_48h,
        "response_sla_eligible": response_sla_eligible,
        "responded_within_48h_pct": round(within_48h / response_sla_eligible * 100, 1)
        if response_sla_eligible else None,
        "median_first_response_hours": round(percentile(response_hours, 0.5), 1) if response_hours else None,
        "p90_first_response_hours": round(percentile(response_hours, 0.9), 1) if response_hours else None,
        "closed_from_window": len(close_hours),
        "median_time_to_close_hours": round(percentile(close_hours, 0.5), 1) if close_hours else None,
        "p90_time_to_close_hours": round(percentile(close_hours, 0.9), 1) if close_hours else None,
    }


def contributor_absence_factor(contributions: dict[str, int]) -> int | None:
    counts = sorted((count for count in contributions.values() if count > 0), reverse=True)
    if not counts:
        return None
    threshold = sum(counts) * 0.5
    running = 0
    for index, count in enumerate(counts, start=1):
        running += count
        if running >= threshold:
            return index
    return len(counts)


def stable_release_cadence(releases: dict[str, Any], since: dt.datetime) -> dict[str, Any]:
    stable = sorted(
        (
            parse_iso(row["published_at"])
            for row in releases.get("published_releases", [])
            if not row.get("prerelease") and row.get("published_at")
        ),
        reverse=True,
    )
    recent = [published for published in stable if published >= since]
    intervals = [
        (newer - older).total_seconds() / 86400
        for newer, older in zip(stable, stable[1:])
        if newer > older
    ][:20]
    return {
        "stable_releases": len(recent),
        "latest_stable_at": stable[0].isoformat() if stable else None,
        "days_since_latest_stable": round((NOW - stable[0]).total_seconds() / 86400, 1) if stable else None,
        "median_days_between_stable_releases": round(percentile(intervals, 0.5), 1) if intervals else None,
    }


def collect_chaoss_health(releases: dict[str, Any]) -> dict[str, Any]:
    since_at = (NOW - dt.timedelta(days=ACTIVITY_WINDOW_DAYS)).replace(microsecond=0)
    since = since_at.isoformat().replace("+00:00", "Z")
    issues = collect_activity_items("issues", since_at)
    pull_requests = collect_activity_items("pullRequests", since_at)
    repo = gh_api(f"repos/{FULL_REPO}")
    commits = gh_api_paginated(
        f"repos/{FULL_REPO}/commits?sha={urllib.parse.quote(repo['default_branch'])}&since={urllib.parse.quote(since)}&per_page=100"
    )
    commit_counts: defaultdict[str, int] = defaultdict(int)
    for commit in commits:
        login = actor_login(commit.get("author"))
        if login:
            commit_counts[login] += 1

    pr_summary = summarize_responsiveness(pull_requests)
    open_issues = collect_open_items("issues")
    open_pull_requests = collect_open_items("pullRequests")
    closed_prs = search_count(f"repo:{FULL_REPO} is:pr closed:>={since}")
    pr_summary["closed_during_window"] = closed_prs
    pr_summary["closure_throughput_ratio"] = round(closed_prs / len(pull_requests), 3) if pull_requests else None

    return {
        "window_days": ACTIVITY_WINDOW_DAYS,
        "since": since,
        "response_policy": "first comment or review from a non-bot account other than the author; first 20 comments and reviews inspected",
        "issues": summarize_responsiveness(issues),
        "outside_issues": summarize_responsiveness([item for item in issues if is_outside_item(item)]),
        "pull_requests": pr_summary,
        "contributors": {
            "active_commit_contributors": len(commit_counts),
            "default_branch_commits": len(commits),
            "attributed_default_branch_commits": sum(commit_counts.values()),
            "contributor_absence_factor_50pct": contributor_absence_factor(commit_counts),
            "top_commit_contributors": [
                {"login": login, "commits": count}
                for login, count in sorted(commit_counts.items(), key=lambda item: item[1], reverse=True)[:10]
            ],
        },
        "releases": stable_release_cadence(releases, since_at),
        "backlog": summarize_open_backlog(open_issues, open_pull_requests),
        "review_concentration": summarize_review_concentration(pull_requests),
    }


def collect_homebrew() -> dict[str, Any]:
    formula = get_json("https://formulae.brew.sh/api/formula/zeroclaw.json")

    def analytics(kind: str, period: str) -> dict[str, Any] | None:
        try:
            data = get_json(f"https://formulae.brew.sh/api/analytics/{kind}/{period}.json")
        except urllib.error.HTTPError:
            return None
        for item in data.get("items", []):
            if item.get("formula") == "zeroclaw":
                return item
        return None

    return {
        "version": formula["versions"]["stable"],
        "homepage": formula["homepage"],
        "install": {
            "30d": analytics("install", "30d"),
            "90d": analytics("install", "90d"),
            "365d": analytics("install", "365d"),
        },
        "install_on_request": {
            "30d": analytics("install-on-request", "30d"),
            "90d": analytics("install-on-request", "90d"),
            "365d": analytics("install-on-request", "365d"),
        },
        "build_error_30d": analytics("build-error", "30d"),
    }


def collect_aur() -> dict[str, Any]:
    data = get_json("https://aur.archlinux.org/rpc/v5/info?arg[]=zeroclawlabs&arg[]=zeroclaw")
    return {"packages": sorted(data.get("results", []), key=lambda item: item.get("Name", ""))}


def collect_crates() -> dict[str, Any]:
    crates = []
    for crate_name in ["zeroclaw", "aardvark-sys"]:
        crate = get_json(f"https://crates.io/api/v1/crates/{crate_name}")
        downloads = get_json(f"https://crates.io/api/v1/crates/{crate_name}/downloads")
        rows = downloads.get("version_downloads", [])
        if rows:
            latest = max(dt.date.fromisoformat(row["date"]) for row in rows)
        else:
            latest = NOW.date()

        def window(days: int) -> int:
            start = latest - dt.timedelta(days=days - 1)
            return sum(
                int(row["downloads"])
                for row in rows
                if start <= dt.date.fromisoformat(row["date"]) <= latest
            )

        crates.append(
            {
                "name": crate_name,
                "description": crate["crate"].get("description"),
                "repository": crate["crate"].get("repository"),
                "downloads": crate["crate"]["downloads"],
                "recent_downloads": crate["crate"]["recent_downloads"],
                "max_version": crate["crate"]["max_version"],
                "latest_daily_date": latest.isoformat(),
                "last_7_downloads": window(7),
                "last_30_downloads": window(30),
                "last_90_downloads": window(90),
            }
        )
    return {"crates": crates}


def collect_scoop() -> dict[str, Any]:
    repo = gh_api("repos/zeroclaw-labs/scoop-zeroclaw")
    views = gh_api("repos/zeroclaw-labs/scoop-zeroclaw/traffic/views?per=day")
    clones = gh_api("repos/zeroclaw-labs/scoop-zeroclaw/traffic/clones?per=day")
    manifest_content = run(
        ["gh", "api", "repos/zeroclaw-labs/scoop-zeroclaw/contents/bucket/zeroclaw.json", "--jq", ".content"]
    )
    manifest = json.loads(subprocess.check_output(["base64", "-d"], input=manifest_content, text=True))
    return {
        "repo": {
            "stars": repo["stargazers_count"],
            "forks": repo["forks_count"],
            "updated_at": repo["updated_at"],
            "html_url": repo["html_url"],
        },
        "manifest_version": manifest.get("version"),
        "download_url": manifest.get("architecture", {}).get("64bit", {}).get("url"),
        "traffic": {
            "views_14d": views["count"],
            "views_uniques_14d": views["uniques"],
            "clones_14d": clones["count"],
            "clones_uniques_14d": clones["uniques"],
        },
    }


REQUIRED_SOURCE_FIELDS = {
    "github_repo": ("stars", "open_issues", "open_pull_requests", "traffic.views_14d", "traffic.clones_14d"),
    "releases": ("release_count", "payload_downloads_total", "published_releases"),
    "ghcr": ("total_downloads", "last_30_daily"),
}


def nested_value(data: dict[str, Any], path: str) -> Any:
    value: Any = data
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def validate_source_data(name: str, data: dict[str, Any]) -> None:
    missing = [path for path in REQUIRED_SOURCE_FIELDS.get(name, ()) if nested_value(data, path) is None]
    if missing:
        raise ValueError(f"{name} missing required fields: {', '.join(missing)}")


def safe_collect(name: str, fn) -> dict[str, Any]:
    collected_at = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        data = fn()
        validate_source_data(name, data)
        return {"ok": True, "collected_at": collected_at, "data": data}
    except Exception as exc:  # Keep dashboard useful if one source flakes.
        return {"ok": False, "collected_at": collected_at, "error": f"{type(exc).__name__}: {exc}"}


def collector_commit() -> str | None:
    """The commit the collector runs from, or None if git can't say. In Actions it checks out the
    branch head, which can be newer than GITHUB_SHA, the commit the run was triggered on."""
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True, timeout=10
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return head or None


def collector_commits() -> dict[str, str | None]:
    return {"commit": collector_commit(), "triggered_by_commit": os.environ.get("GITHUB_SHA")}


def require_core_sources(snapshot: dict[str, Any]) -> None:
    failed = [source for source in CORE_SOURCES if not snapshot.get(source, {}).get("ok")]
    if failed:
        details = "; ".join(
            f"{source}: {snapshot[source].get('error', 'unknown failure')}" for source in failed
        )
        raise RuntimeError(f"Refusing to publish an incomplete core snapshot ({details})")


def metric(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:,.1f}"
    if isinstance(value, int):
        return f"{value:,}"
    return html.escape(str(value))


def compact(value: int | None) -> str:
    if value is None:
        return "n/a"
    value = int(value)
    if abs(value) >= 1_000_000_000:
        return f"{value / 1_000_000_000:.1f}B"
    if abs(value) >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if abs(value) >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(value)


def public_usage_source_name(source: dict[str, Any]) -> str:
    source_key = str(source.get("source") or "provider")
    return PUBLIC_USAGE_SOURCE_NAMES.get(source_key, source_key)


def as_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if cleaned and re.fullmatch(r"-?\d+", cleaned):
            return int(cleaned)
    return None


def as_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    return None


def delta(current: int | None, previous: int | None) -> int | None:
    if current is None or previous is None:
        return None
    return current - previous


def signed(value: int | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:+,}"


def data_for(snapshot: dict[str, Any], source: str) -> dict[str, Any]:
    wrapped = snapshot.get(source, {})
    if isinstance(wrapped, dict) and wrapped.get("ok") and isinstance(wrapped.get("data"), dict):
        return wrapped["data"]
    return {}


def first_crate_downloads(crates_data: dict[str, Any], name: str) -> int | None:
    for item in crates_data.get("crates", []):
        if item.get("name") == name:
            return as_int(item.get("downloads"))
    return None


def release_bootstrap_downloads(row: dict[str, Any]) -> int | None:
    explicit = as_int(row.get("bootstrap_downloads"))
    if explicit is not None:
        return explicit
    mix = row.get("mix") if isinstance(row.get("mix"), dict) else {}
    return as_int(mix.get("Install script"))


def release_payload_downloads(row: dict[str, Any]) -> int | None:
    explicit = as_int(row.get("payload_downloads"))
    if explicit is not None:
        return explicit
    total = as_int(row.get("downloads"))
    bootstrap = release_bootstrap_downloads(row)
    if total is None:
        return None
    return total - (bootstrap or 0)


def release_payload_rate(row: dict[str, Any]) -> float | None:
    explicit = row.get("payload_downloads_per_week")
    if isinstance(explicit, int | float):
        return float(explicit)
    payload = release_payload_downloads(row)
    age_days = row.get("age_days")
    if payload is None or not isinstance(age_days, int | float) or age_days <= 0:
        return None
    return payload / (age_days / 7)


def release_payload_total(releases: dict[str, Any]) -> int | None:
    explicit = as_int(releases.get("payload_downloads_total"))
    if explicit is not None:
        return explicit
    total = as_int(releases.get("installable_downloads_total"))
    bootstrap = release_bootstrap_total(releases)
    if total is None:
        return None
    return total - (bootstrap or 0)


def release_bootstrap_total(releases: dict[str, Any]) -> int | None:
    explicit = as_int(releases.get("bootstrap_downloads_total"))
    if explicit is not None:
        return explicit
    asset_totals = releases.get("asset_totals") if isinstance(releases.get("asset_totals"), dict) else {}
    return as_int(asset_totals.get("Install script"))


def snapshot_point(snapshot: dict[str, Any]) -> dict[str, Any]:
    github = data_for(snapshot, "github_repo")
    chaoss = data_for(snapshot, "chaoss_health")
    ghcr = data_for(snapshot, "ghcr")
    releases = data_for(snapshot, "releases")
    homebrew = data_for(snapshot, "homebrew")
    crates = data_for(snapshot, "crates_io")

    generated_at = snapshot.get("generated_at", "")
    try:
        generated_day = parse_iso(generated_at).date().isoformat()
    except ValueError:
        generated_day = generated_at[:10]

    crates_total = sum(
        as_int(item.get("downloads")) or 0 for item in crates.get("crates", [])
    )
    homebrew_365d = as_int(
        ((homebrew.get("install") or {}).get("365d") or {}).get("count")
    )

    return {
        "generated_at": generated_at,
        "day": generated_day,
        "stars": as_int(github.get("stars")),
        "forks": as_int(github.get("forks")),
        "watchers": as_int(github.get("watchers")),
        "open_issues": as_int(github.get("open_issues")),
        "open_pull_requests": as_int(github.get("open_pull_requests")),
        "repo_views_14d": as_int(github.get("traffic", {}).get("views_14d")),
        "repo_clones_14d": as_int(github.get("traffic", {}).get("clones_14d")),
        "prs_merged_7d": as_int(github.get("pulse_7d", {}).get("prs_merged")),
        "issues_opened_7d": as_int(github.get("pulse_7d", {}).get("issues_opened")),
        "ghcr_downloads": as_int(ghcr.get("total_downloads")),
        "release_asset_filter": (as_int(releases.get("asset_filter_version")) or 1) if releases else None,
        "release_downloads": as_int(releases.get("installable_downloads_total")),
        "release_payload_downloads": release_payload_total(releases),
        "release_bootstrap_downloads": release_bootstrap_total(releases),
        "stable_release_downloads": as_int(releases.get("stable_downloads_total")),
        "homebrew_installs_365d": homebrew_365d,
        "crates_downloads": crates_total if crates.get("crates") else None,
        "zeroclaw_crate_downloads": first_crate_downloads(crates, "zeroclaw"),
        "aardvark_sys_crate_downloads": first_crate_downloads(crates, "aardvark-sys"),
        "active_commit_contributors_28d": as_int(chaoss.get("contributors", {}).get("active_commit_contributors")),
        "contributor_absence_factor_28d": as_int(chaoss.get("contributors", {}).get("contributor_absence_factor_50pct")),
        "pr_median_first_response_hours_28d": round(chaoss["pull_requests"]["median_first_response_hours"])
        if isinstance(chaoss.get("pull_requests", {}).get("median_first_response_hours"), int | float)
        else None,
        "issues_unanswered_7d": as_int(chaoss.get("backlog", {}).get("issues_unanswered_after_7d")),
        "prs_awaiting_first_review": as_int(chaoss.get("backlog", {}).get("prs_awaiting_first_review")),
        "pr_closure_throughput_pct_28d": round(chaoss["pull_requests"]["closure_throughput_ratio"] * 100)
        if isinstance(chaoss.get("pull_requests", {}).get("closure_throughput_ratio"), int | float)
        else None,
    }


def load_snapshot_history() -> list[dict[str, Any]]:
    by_timestamp: dict[str, dict[str, Any]] = {}
    for path in sorted(SNAPSHOT_DIR.glob("*.json")):
        try:
            snapshot = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        point = snapshot_point(snapshot)
        if point["generated_at"]:
            by_timestamp[point["generated_at"]] = point
    return sorted(by_timestamp.values(), key=lambda item: item["generated_at"])


def release_rows_from_snapshot(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    releases = data_for(snapshot, "releases")
    by_tag: dict[str, dict[str, Any]] = {}
    for key in ["all_installable", "recent_stable", "top_by_rate"]:
        for row in releases.get(key, []):
            if row.get("tag") and row.get("published_at") and as_int(row.get("downloads")) is not None:
                by_tag[row["tag"]] = row
    return list(by_tag.values())


def load_release_history() -> dict[str, list[dict[str, Any]]]:
    history: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for path in sorted(SNAPSHOT_DIR.glob("*.json")):
        try:
            snapshot = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        generated_at = snapshot.get("generated_at")
        if not generated_at:
            continue
        asset_filter = as_int(data_for(snapshot, "releases").get("asset_filter_version")) or 1
        for row in release_rows_from_snapshot(snapshot):
            history[row["tag"]].append(
                {
                    "generated_at": generated_at,
                    "asset_filter": asset_filter,
                    "downloads": release_payload_downloads(row),
                    "bootstrap": release_bootstrap_downloads(row),
                    "has_install_sh": "Install script" in row["mix"]
                    if isinstance(row.get("mix"), dict)
                    else (release_bootstrap_downloads(row) or 0) > 0,
                    "published_at": row["published_at"],
                    "prerelease": bool(row.get("prerelease")),
                }
            )
    return {
        tag: sorted(points, key=lambda item: item["generated_at"])
        for tag, points in history.items()
    }


# An automated pass over many releases (a mirror, a scanner, a script looping over tags) shows
# up as old releases all moving at once. People fetch the newest releases; an old one sees a few
# downloads a day. On 2026-07-31..08-08, 5 to 33 old releases a day each gained 52 to 554 payload
# downloads, and on 2026-12-08 install.sh went up on 130 releases, 129 of them by exactly one.
SWEEP_RECENT_DAYS = 30  # releases this young, and the newest two stable ones, are left out of the test
SWEEP_MIN_OLD_RELEASES = 5
SWEEP_MIN_DAILY_PER_RELEASE = 50  # payload downloads per 24 h, for each of those old releases
SWEEP_MIN_HOURS = 12  # a shorter interval is held to the 12-hour amount, so a few stray downloads don't scale up
SWEEP_MIN_INSTALL_SH_RELEASES = 20
SWEEP_MIN_INSTALL_SH_SHARE = 0.5  # of the releases seen carrying install.sh at both day closes
# The install.sh test counts releases, not downloads: over a long gap, ordinary traffic spread across
# half the releases that carry it would count too. In practice install.sh moves on 1-10 of ~130 a day.
SWEEP_METHOD = (
    f"An interval between day closes is a payload sweep when at least {SWEEP_MIN_OLD_RELEASES} releases, "
    f"other than the newest two stable ones and any under {SWEEP_RECENT_DAYS} days old, each gain "
    f"{SWEEP_MIN_DAILY_PER_RELEASE}+ payload downloads per 24 h (intervals under {SWEEP_MIN_HOURS} h count as "
    f"{SWEEP_MIN_HOURS} h); an install.sh sweep when install.sh moves on at least "
    f"{SWEEP_MIN_INSTALL_SH_RELEASES} releases and on {SWEEP_MIN_INSTALL_SH_SHARE:.0%} of the releases seen carrying it "
    "at both day closes (the collector lists a release once one of its installable assets has a download); "
    "it counts releases, not downloads, so ordinary traffic spread across that many releases would also count. "
    "The newest two stable releases are ranked from the full release list when the snapshot has one "
    "(from 2026-07-11). "
    "A sweep's release deltas are left out of daily figures (a payload sweep takes install.sh with it), and a "
    "payload sweep is left out of observed weekly rates; cumulative totals and lifetime averages stay as GitHub "
    "counters give them."
)


def load_release_inventory() -> dict[str, list[dict[str, Any]]]:
    """Every published release (tag, published_at, prerelease) by snapshot time, downloaded or not."""
    inventory = {}
    for _, snapshot in load_snapshot_documents():
        published = data_for(snapshot, "releases").get("published_releases")
        if snapshot.get("generated_at") and isinstance(published, list):
            inventory[snapshot["generated_at"]] = published
    return inventory


def release_sweeps(
    release_history: dict[str, list[dict[str, Any]]],
    close_times: list[str],
    release_inventory: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Intervals between consecutive day closes whose release downloads came from a pass over many releases."""
    by_time = {
        tag: {point["generated_at"]: point for point in points}
        for tag, points in release_history.items()
    }
    sweeps = []
    for start, end in zip(close_times, close_times[1:]):
        hours = (parse_iso(end) - parse_iso(start)).total_seconds() / 3600
        pairs = [(tag, at[start], at[end]) for tag, at in by_time.items() if start in at and end in at]
        if hours <= 0 or not pairs:
            continue
        end_time = parse_iso(end)
        # The newest two stable releases published by the end of the interval, by tag: from the full
        # inventory when the snapshot has it, since a release nobody has downloaded yet is not in history.
        published = (release_inventory or {}).get(end) or [
            {"tag": tag, **at[end]} for tag, at in by_time.items() if end in at
        ]
        stable_at_end = sorted(
            (item["published_at"], item["tag"]) for item in published if item.get("tag") and not item.get("prerelease")
        )
        protected = {tag for _, tag in stable_at_end[-2:]}

        old_movers = 0
        # A change in which assets count as payloads moves every counter; it is handled on its own.
        if all(before.get("asset_filter") == after.get("asset_filter") for _, before, after in pairs):
            needed = SWEEP_MIN_DAILY_PER_RELEASE * max(hours, SWEEP_MIN_HOURS) / 24
            for tag, before, after in pairs:
                if tag in protected or (end_time - parse_iso(after["published_at"])).days < SWEEP_RECENT_DAYS:
                    continue
                gained = delta(as_int(after.get("downloads")), as_int(before.get("downloads")))
                if gained is not None and gained >= needed:
                    old_movers += 1

        carriers = [
            (as_int(before.get("bootstrap")), as_int(after.get("bootstrap")))
            for _, before, after in pairs
            if before.get("has_install_sh")
            and after.get("has_install_sh")
            and as_int(before.get("bootstrap")) is not None
            and as_int(after.get("bootstrap")) is not None
        ]
        install_sh_movers = sum(1 for before, after in carriers if after > before)

        kinds = []
        if old_movers >= SWEEP_MIN_OLD_RELEASES:
            kinds.append("payloads")
        if (
            install_sh_movers >= SWEEP_MIN_INSTALL_SH_RELEASES
            and install_sh_movers >= SWEEP_MIN_INSTALL_SH_SHARE * len(carriers)
        ):
            kinds.append("install.sh")
        if kinds:
            sweeps.append(
                {
                    "start": start,
                    "end": end,
                    "kinds": kinds,
                    "old_releases_moving": old_movers,
                    "install_sh_releases_moving": install_sh_movers,
                    "install_sh_releases": len(carriers),
                }
            )
    return sweeps


def sweep_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Sweep days as date ranges, and how much the counters rose on them (positive net daily changes)."""
    spans: list[list[Any]] = []
    summary = {"payloads": 0, "payload_days": 0, "install_sh": 0, "install_sh_days": 0}
    for index in range(1, len(rows)):
        previous, row = rows[index - 1], rows[index]
        kinds = (row.get("release_sweep") or {}).get("kinds") or []
        if not kinds:
            continue

        def gained(key: str) -> int:
            # Net change; a removed asset can make it negative, which is not a download.
            return max(
                delta(
                    as_int((row.get("counters") or {}).get(key)),
                    as_int((previous.get("counters") or {}).get(key)),
                ) or 0,
                0,
            )

        if "payloads" in kinds:
            summary["payloads"] += gained("release_payload_downloads")
            summary["payload_days"] += 1
        summary["install_sh"] += gained("release_bootstrap_downloads")  # either kind leaves install.sh out
        summary["install_sh_days"] += 1
        label = " and ".join(kinds)
        adjacent = spans and (dt.date.fromisoformat(row["day"]) - dt.date.fromisoformat(spans[-1][1])).days == 1
        if adjacent and spans[-1][2] == label and spans[-1][3] == index - 1:
            spans[-1][1], spans[-1][3] = row["day"], index
        else:
            spans.append([row["day"], row["day"], label, index])
    summary["text"] = "; ".join(
        f"{first}{'' if first == last else ' to ' + last} ({label})" for first, last, label, _ in spans
    )
    return summary


def overlaps_sweep(start: str, end: str, sweeps: list[dict[str, Any]]) -> bool:
    first, last = parse_iso(start), parse_iso(end)
    return any(first < parse_iso(sweep["end"]) and last > parse_iso(sweep["start"]) for sweep in sweeps)


def history_delta(history: list[dict[str, Any]], key: str) -> tuple[int | None, int | None, int | None]:
    latest = history[-1].get(key) if history else None
    first = history[0].get(key) if history else None
    previous = history[-2].get(key) if len(history) > 1 else None
    return as_int(latest), delta(as_int(latest), as_int(first)), delta(as_int(latest), as_int(previous))


def observed_distribution_delta(history: list[dict[str, Any]], *, latest_interval: bool = False) -> int | None:
    keys = DISTRIBUTION_KEYS
    if len(history) < 2:
        return None
    previous = history[-2] if latest_interval else history[0]
    latest = history[-1]
    if previous.get("release_asset_filter") != latest.get("release_asset_filter"):
        return None
    pieces = [delta(as_int(latest.get(key)), as_int(previous.get(key))) for key in keys]
    if any(piece is None for piece in pieces):
        return None
    return sum(piece or 0 for piece in pieces)


# Distribution events: container pulls, release payloads, and the zeroclaw crate. aardvark-sys is
# ZeroClaw's own hardware-bindings crate, mostly fetched as a dependency, so counting it would
# count one build twice; it is reported on its own line.
DISTRIBUTION_KEYS = ["ghcr_downloads", "release_payload_downloads", "zeroclaw_crate_downloads"]
RELEASE_FILTERED_KEYS = {"release_downloads", "release_payload_downloads"}

DAILY_CUMULATIVE_KEYS = [
    "ghcr_downloads",
    "release_downloads",
    "release_payload_downloads",
    "release_bootstrap_downloads",
    "crates_downloads",
    "zeroclaw_crate_downloads",
    "aardvark_sys_crate_downloads",
    "stars",
    "forks",
    "watchers",
    "open_issues",
    "open_pull_requests",
]

DAILY_ROLLING_KEYS = [
    "homebrew_installs_365d",
    "repo_views_14d",
    "repo_clones_14d",
    "prs_merged_7d",
    "issues_opened_7d",
    "active_commit_contributors_28d",
    "contributor_absence_factor_28d",
    "pr_median_first_response_hours_28d",
    "pr_closure_throughput_pct_28d",
    "issues_unanswered_7d",
    "prs_awaiting_first_review",
]


def close_by_utc_day(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in history:
        day = point.get("day")
        if day:
            candidates[day].append(point)
    closes = {
        day: max(
            points,
            key=lambda point: (
                sum(value is not None for key, value in point.items() if key not in {"day", "generated_at"}),
                point.get("generated_at", ""),
            ),
        )
        for day, points in candidates.items()
    }
    return [closes[day] for day in sorted(closes)]


SWEPT_KEYS = {
    "payloads": ("release_downloads", "release_payload_downloads", "release_bootstrap_downloads"),
    "install.sh": ("release_downloads", "release_bootstrap_downloads"),
}


def daily_metrics(
    history: list[dict[str, Any]],
    release_history: dict[str, list[dict[str, Any]]] | None = None,
    release_inventory: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    closes = close_by_utc_day(history)
    sweeps = release_sweeps(
        load_release_history() if release_history is None else release_history,
        [point["generated_at"] for point in closes],
        release_inventory
        if release_inventory is not None
        else (load_release_inventory() if release_history is None else None),
    )
    sweep_by_end = {sweep["end"]: sweep for sweep in sweeps}
    clone_history = observed_clone_history()
    public_usage_history = observed_public_usage_history()
    rows = []
    for index, point in enumerate(closes):
        previous = closes[index - 1] if index > 0 else {}
        counters = {
            key: as_int(point.get(key))
            for key in [*DAILY_CUMULATIVE_KEYS, *DAILY_ROLLING_KEYS]
        }
        deltas = {
            key: delta(as_int(point.get(key)), as_int(previous.get(key)))
            for key in [*DAILY_CUMULATIVE_KEYS, *DAILY_ROLLING_KEYS]
        }
        if previous and point.get("release_asset_filter") != previous.get("release_asset_filter"):
            for key in RELEASE_FILTERED_KEYS:
                deltas[key] = None
        sweep = sweep_by_end.get(point["generated_at"]) if previous else None
        for kind in sweep["kinds"] if sweep else []:
            for key in SWEPT_KEYS[kind]:
                deltas[key] = None
        distribution_delta_parts = [deltas.get(key) for key in DISTRIBUTION_KEYS]
        distribution_delta = None
        if all(part is not None for part in distribution_delta_parts):
            distribution_delta = sum(part or 0 for part in distribution_delta_parts)

        rows.append(
            {
                "day": point["day"],
                "snapshot_at": point["generated_at"],
                "counters": counters,
                "deltas": deltas,
                "aggregate_distribution_delta": distribution_delta,
                "release_sweep": sweep,
            }
        )

    return {
        "generated_at": NOW.isoformat(),
        "source": "data/snapshots",
        "day_boundary": "UTC",
        "method": "most complete snapshot per UTC day (latest on ties), diffed against prior UTC day close",
        "clone_history_method": "deduplicated GitHub traffic clone day rows from stored snapshots; cumulative values are observed clone events, not all-time GitHub totals",
        "public_usage_history_method": "latest stored observation for each public source/entity/UTC day; overlapping provider windows backfill history and replace partial days",
        "cumulative_delta_keys": DAILY_CUMULATIVE_KEYS,
        "rolling_window_delta_keys": DAILY_ROLLING_KEYS,
        "clone_history": clone_history,
        "public_usage_history": public_usage_history,
        "release_sweep_method": SWEEP_METHOD,
        "release_sweeps": sweeps,
        "rows": rows,
    }


def json_blob(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def count_value(row: dict[str, Any] | None) -> int | None:
    if not row:
        return None
    return as_int(row.get("count"))


def load_snapshot_documents() -> list[tuple[Path, dict[str, Any]]]:
    documents = []
    for path in sorted(SNAPSHOT_DIR.glob("*.json")):
        try:
            documents.append((path, json.loads(path.read_text())))
        except json.JSONDecodeError:
            continue
    return documents


def last_good_public_source() -> tuple[dict[str, Any], str | None]:
    """The newest stored public usage source, for when today's collection failed."""
    for _, snapshot in reversed(load_snapshot_documents()):
        usage = snapshot.get("public_inference_usage") or {}
        sources = (usage.get("data") or {}).get("sources") or [] if usage.get("ok") else []
        if sources:
            return sources[0], str(snapshot.get("generated_at", ""))[:10] or None
    return {}, None


def observed_clone_history() -> list[dict[str, Any]]:
    by_day: dict[str, dict[str, Any]] = {}
    for path, snapshot in load_snapshot_documents():
        source_snapshot_at = snapshot.get("generated_at") or path.stem
        traffic = data_for(snapshot, "github_repo").get("traffic", {})
        for row in traffic.get("clones_daily", []):
            timestamp = row.get("timestamp")
            if not timestamp:
                continue
            day = str(timestamp)[:10]
            existing = by_day.get(day)
            if existing is not None and str(source_snapshot_at) < str(existing.get("source_snapshot_at") or ""):
                continue
            by_day[day] = {
                "day": day,
                "timestamp": timestamp,
                "count": as_int(row.get("count")),
                "uniques": as_int(row.get("uniques")),
                "source_snapshot_at": source_snapshot_at,
            }

    cumulative_count = 0
    cumulative_uniques_sum = 0
    rows = []
    for day in sorted(by_day):
        row = by_day[day]
        cumulative_count += as_int(row.get("count")) or 0
        cumulative_uniques_sum += as_int(row.get("uniques")) or 0
        rows.append(
            {
                **row,
                "cumulative_count": cumulative_count,
                "cumulative_uniques_sum": cumulative_uniques_sum,
            }
        )
    return rows


def observed_public_usage_history() -> list[dict[str, Any]]:
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for path, snapshot in load_snapshot_documents():
        source_snapshot_at = snapshot.get("generated_at") or path.stem
        public_usage = data_for(snapshot, "public_inference_usage")
        for source in public_usage.get("sources", []):
            source_name = str(source.get("source") or "")
            entity = str(source.get("entity") or "")
            if not source_name or not entity:
                continue
            for row in source.get("daily", []):
                day = str(row.get("day") or "")[:10]
                if not day or as_int(row.get("total_tokens")) is None:
                    continue
                key = (source_name, entity, day)
                existing = by_key.get(key)
                if existing is not None and str(source_snapshot_at) < str(
                    existing.get("source_snapshot_at") or ""
                ):
                    continue
                by_key[key] = {
                    "source": source_name,
                    "entity": entity,
                    "day": day,
                    "total_tokens": as_int(row.get("total_tokens")),
                    "priced_tokens": as_int(row.get("priced_tokens")),
                    "pricing_coverage_pct": row.get("pricing_coverage_pct"),
                    "estimated_spend_usd": row.get("estimated_spend_usd"),
                    "estimated_spend_low_usd": row.get("estimated_spend_low_usd"),
                    "estimated_spend_high_usd": row.get("estimated_spend_high_usd"),
                    "is_partial": bool(row.get("is_partial")),
                    "source_snapshot_at": source_snapshot_at,
                }

    cumulative: defaultdict[tuple[str, str], dict[str, float | int]] = defaultdict(
        lambda: {"tokens": 0, "estimated_spend_usd": 0.0}
    )
    rows = []
    for key in sorted(by_key, key=lambda item: (item[0], item[1], item[2])):
        row = by_key[key]
        group = (row["source"], row["entity"])
        cumulative[group]["tokens"] += as_int(row.get("total_tokens")) or 0
        spend = row.get("estimated_spend_usd")
        if isinstance(spend, int | float):
            cumulative[group]["estimated_spend_usd"] += float(spend)
        rows.append(
            {
                **row,
                "observed_cumulative_tokens": int(cumulative[group]["tokens"]),
                "observed_cumulative_estimated_spend_usd": round(
                    float(cumulative[group]["estimated_spend_usd"]), 6
                ),
            }
        )
    return rows


def build_sqlite_database(daily: dict[str, Any]) -> None:
    tmp_path = DATABASE_PATH.with_suffix(".sqlite.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(tmp_path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.executescript(
        """
        CREATE TABLE metadata (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );
        CREATE TABLE snapshots (
          snapshot_at TEXT PRIMARY KEY,
          day TEXT NOT NULL,
          repo TEXT,
          path TEXT NOT NULL,
          raw_json TEXT NOT NULL
        );
        CREATE TABLE source_status (
          snapshot_at TEXT NOT NULL,
          source TEXT NOT NULL,
          ok INTEGER NOT NULL,
          error TEXT,
          data_json TEXT,
          PRIMARY KEY (snapshot_at, source)
        );
        CREATE TABLE metric_points (
          snapshot_at TEXT NOT NULL,
          day TEXT NOT NULL,
          metric TEXT NOT NULL,
          value INTEGER,
          PRIMARY KEY (snapshot_at, metric)
        );
        CREATE TABLE daily_metrics (
          day TEXT PRIMARY KEY,
          snapshot_at TEXT NOT NULL,
          aggregate_distribution_delta INTEGER,
          counters_json TEXT NOT NULL,
          deltas_json TEXT NOT NULL
        );
        CREATE TABLE daily_deltas (
          day TEXT NOT NULL,
          metric TEXT NOT NULL,
          value INTEGER,
          PRIMARY KEY (day, metric)
        );
        CREATE TABLE observed_clone_history (
          day TEXT PRIMARY KEY,
          timestamp TEXT NOT NULL,
          count INTEGER,
          uniques INTEGER,
          cumulative_count INTEGER,
          cumulative_uniques_sum INTEGER,
          source_snapshot_at TEXT NOT NULL
        );
        CREATE TABLE public_usage_windows (
          snapshot_at TEXT NOT NULL,
          source TEXT NOT NULL,
          entity TEXT NOT NULL,
          source_url TEXT,
          window_start TEXT,
          window_end TEXT,
          window_days INTEGER,
          total_tokens INTEGER,
          models_used INTEGER,
          priced_tokens INTEGER,
          pricing_coverage_pct REAL,
          estimated_spend_usd REAL,
          estimated_spend_low_usd REAL,
          estimated_spend_high_usd REAL,
          estimation_method_json TEXT NOT NULL,
          raw_json TEXT NOT NULL,
          PRIMARY KEY (snapshot_at, source, entity)
        );
        CREATE TABLE public_usage_daily_observations (
          snapshot_at TEXT NOT NULL,
          source TEXT NOT NULL,
          entity TEXT NOT NULL,
          day TEXT NOT NULL,
          total_tokens INTEGER,
          priced_tokens INTEGER,
          pricing_coverage_pct REAL,
          estimated_spend_usd REAL,
          estimated_spend_low_usd REAL,
          estimated_spend_high_usd REAL,
          is_partial INTEGER NOT NULL,
          raw_json TEXT NOT NULL,
          PRIMARY KEY (snapshot_at, source, entity, day)
        );
        CREATE TABLE public_usage_daily_models (
          snapshot_at TEXT NOT NULL,
          source TEXT NOT NULL,
          entity TEXT NOT NULL,
          day TEXT NOT NULL,
          model_key TEXT NOT NULL,
          model_id TEXT,
          model_name TEXT,
          tokens INTEGER,
          input_usd_per_million REAL,
          output_usd_per_million REAL,
          estimated_spend_usd REAL,
          PRIMARY KEY (snapshot_at, source, entity, day, model_key)
        );
        CREATE TABLE public_usage_model_totals (
          snapshot_at TEXT NOT NULL,
          source TEXT NOT NULL,
          entity TEXT NOT NULL,
          rank INTEGER NOT NULL,
          model_key TEXT NOT NULL,
          model_id TEXT,
          model_name TEXT,
          tokens INTEGER,
          input_usd_per_million REAL,
          output_usd_per_million REAL,
          estimated_spend_usd REAL,
          PRIMARY KEY (snapshot_at, source, entity, model_key)
        );
        CREATE TABLE observed_public_usage_history (
          source TEXT NOT NULL,
          entity TEXT NOT NULL,
          day TEXT NOT NULL,
          total_tokens INTEGER,
          priced_tokens INTEGER,
          pricing_coverage_pct REAL,
          estimated_spend_usd REAL,
          estimated_spend_low_usd REAL,
          estimated_spend_high_usd REAL,
          is_partial INTEGER NOT NULL,
          observed_cumulative_tokens INTEGER,
          observed_cumulative_estimated_spend_usd REAL,
          source_snapshot_at TEXT NOT NULL,
          PRIMARY KEY (source, entity, day)
        );
        CREATE TABLE release_totals (
          snapshot_at TEXT NOT NULL,
          tag TEXT NOT NULL,
          published_at TEXT,
          published_date TEXT,
          prerelease INTEGER NOT NULL,
          downloads INTEGER,
          payload_downloads INTEGER,
          bootstrap_downloads INTEGER,
          downloads_per_week REAL,
          payload_downloads_per_week REAL,
          age_days REAL,
          asset_count INTEGER,
          mix_json TEXT,
          PRIMARY KEY (snapshot_at, tag)
        );
        CREATE TABLE ghcr_daily_chart (
          snapshot_at TEXT NOT NULL,
          day TEXT NOT NULL,
          downloads INTEGER,
          PRIMARY KEY (snapshot_at, day)
        );
        CREATE TABLE ghcr_versions (
          snapshot_at TEXT NOT NULL,
          tags_json TEXT NOT NULL,
          downloads INTEGER,
          digest TEXT,
          PRIMARY KEY (snapshot_at, tags_json, digest)
        );
        CREATE TABLE github_traffic (
          snapshot_at TEXT NOT NULL,
          kind TEXT NOT NULL,
          timestamp TEXT NOT NULL,
          count INTEGER,
          uniques INTEGER,
          PRIMARY KEY (snapshot_at, kind, timestamp)
        );
        CREATE TABLE github_traffic_referrers (
          snapshot_at TEXT NOT NULL,
          rank INTEGER NOT NULL,
          referrer TEXT NOT NULL,
          count INTEGER,
          uniques INTEGER,
          PRIMARY KEY (snapshot_at, referrer)
        );
        CREATE TABLE github_traffic_paths (
          snapshot_at TEXT NOT NULL,
          rank INTEGER NOT NULL,
          path TEXT NOT NULL,
          title TEXT,
          count INTEGER,
          uniques INTEGER,
          PRIMARY KEY (snapshot_at, path)
        );
        CREATE TABLE homebrew_analytics (
          snapshot_at TEXT NOT NULL,
          kind TEXT NOT NULL,
          period TEXT NOT NULL,
          formula TEXT,
          count INTEGER,
          number INTEGER,
          percent TEXT,
          PRIMARY KEY (snapshot_at, kind, period)
        );
        CREATE TABLE crates (
          snapshot_at TEXT NOT NULL,
          name TEXT NOT NULL,
          version TEXT,
          downloads INTEGER,
          recent_downloads INTEGER,
          last_7_downloads INTEGER,
          last_30_downloads INTEGER,
          last_90_downloads INTEGER,
          latest_daily_date TEXT,
          description TEXT,
          repository TEXT,
          PRIMARY KEY (snapshot_at, name)
        );
        CREATE TABLE aur_packages (
          snapshot_at TEXT NOT NULL,
          name TEXT NOT NULL,
          version TEXT,
          votes INTEGER,
          popularity REAL,
          maintainer TEXT,
          raw_json TEXT NOT NULL,
          PRIMARY KEY (snapshot_at, name)
        );
        CREATE TABLE scoop_metrics (
          snapshot_at TEXT NOT NULL,
          metric TEXT NOT NULL,
          value TEXT,
          PRIMARY KEY (snapshot_at, metric)
        );
        -- Docker Hub search results; no longer collected since 2026-12, kept for older snapshots.
        CREATE TABLE docker_hub_results (
          snapshot_at TEXT NOT NULL,
          repo_name TEXT NOT NULL,
          pull_count INTEGER,
          star_count INTEGER,
          description TEXT,
          raw_json TEXT NOT NULL,
          PRIMARY KEY (snapshot_at, repo_name)
        );
        CREATE INDEX idx_metric_points_metric_day ON metric_points(metric, day);
        CREATE INDEX idx_daily_deltas_metric_day ON daily_deltas(metric, day);
        CREATE INDEX idx_release_totals_tag ON release_totals(tag, snapshot_at);
        CREATE INDEX idx_public_usage_daily_source_day
          ON public_usage_daily_observations(source, entity, day);
        CREATE INDEX idx_public_usage_model_source
          ON public_usage_model_totals(source, entity, model_key, snapshot_at);
        """
    )

    conn.executemany(
        "INSERT INTO metadata(key, value) VALUES (?, ?)",
        [
            ("generated_at", NOW.isoformat()),
            ("repo", FULL_REPO),
            ("snapshot_schema_version", str(SNAPSHOT_SCHEMA_VERSION)),
            ("source", "data/snapshots"),
            ("method", "derived from immutable JSON snapshots"),
        ],
    )

    source_names = [
        "github_repo",
        "chaoss_health",
        "releases",
        "ghcr",
        "homebrew",
        "aur",
        "crates_io",
        "scoop",
        "docker_hub",
        "public_inference_usage",
    ]
    for path, snapshot in load_snapshot_documents():
        generated_at = snapshot.get("generated_at")
        if not generated_at:
            continue
        day = snapshot_point(snapshot)["day"]
        conn.execute(
            "INSERT INTO snapshots(snapshot_at, day, repo, path, raw_json) VALUES (?, ?, ?, ?, ?)",
            (generated_at, day, snapshot.get("repo"), str(path.relative_to(ROOT)), json_blob(snapshot)),
        )

        for source in source_names:
            if source not in snapshot:
                continue
            wrapped = snapshot.get(source, {})
            if isinstance(wrapped, dict):
                conn.execute(
                    """
                    INSERT INTO source_status(snapshot_at, source, ok, error, data_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        generated_at,
                        source,
                        1 if wrapped.get("ok") else 0,
                        wrapped.get("error"),
                        json_blob(wrapped.get("data")) if "data" in wrapped else None,
                    ),
                )

        point = snapshot_point(snapshot)
        for metric_name, value in point.items():
            if metric_name in {"generated_at", "day"}:
                continue
            int_value = as_int(value)
            if int_value is not None:
                conn.execute(
                    "INSERT INTO metric_points(snapshot_at, day, metric, value) VALUES (?, ?, ?, ?)",
                    (generated_at, day, metric_name, int_value),
                )

        for row in release_rows_from_snapshot(snapshot):
            conn.execute(
                """
                INSERT INTO release_totals(
                  snapshot_at, tag, published_at, published_date, prerelease,
                  downloads, payload_downloads, bootstrap_downloads,
                  downloads_per_week, payload_downloads_per_week,
                  age_days, asset_count, mix_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    row.get("tag"),
                    row.get("published_at"),
                    row.get("published_date"),
                    1 if row.get("prerelease") else 0,
                    as_int(row.get("downloads")),
                    as_int(row.get("payload_downloads")),
                    as_int(row.get("bootstrap_downloads")),
                    row.get("downloads_per_week"),
                    row.get("payload_downloads_per_week"),
                    row.get("age_days"),
                    as_int(row.get("asset_count")),
                    json_blob(row.get("mix", {})),
                ),
            )

        ghcr = data_for(snapshot, "ghcr")
        for row in ghcr.get("last_30_daily", []):
            conn.execute(
                "INSERT OR REPLACE INTO ghcr_daily_chart(snapshot_at, day, downloads) VALUES (?, ?, ?)",
                (generated_at, row.get("date"), as_int(row.get("downloads"))),
            )
        for row in ghcr.get("visible_versions", []):
            conn.execute(
                "INSERT OR REPLACE INTO ghcr_versions(snapshot_at, tags_json, downloads, digest) VALUES (?, ?, ?, ?)",
                (generated_at, json_blob(row.get("tags", [])), as_int(row.get("downloads")), row.get("digest")),
            )

        github = data_for(snapshot, "github_repo")
        traffic = github.get("traffic", {})
        for kind, rows in [("views", traffic.get("views_daily", [])), ("clones", traffic.get("clones_daily", []))]:
            for row in rows:
                conn.execute(
                    "INSERT OR REPLACE INTO github_traffic(snapshot_at, kind, timestamp, count, uniques) VALUES (?, ?, ?, ?, ?)",
                    (
                        generated_at,
                        kind,
                        row.get("timestamp"),
                        as_int(row.get("count")),
                        as_int(row.get("uniques")),
                    ),
                )
        for rank, row in enumerate(traffic.get("top_referrers", []), start=1):
            conn.execute(
                """
                INSERT OR REPLACE INTO github_traffic_referrers(snapshot_at, rank, referrer, count, uniques)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    rank,
                    row.get("referrer"),
                    as_int(row.get("count")),
                    as_int(row.get("uniques")),
                ),
            )
        for rank, row in enumerate(traffic.get("popular_paths", []), start=1):
            conn.execute(
                """
                INSERT OR REPLACE INTO github_traffic_paths(snapshot_at, rank, path, title, count, uniques)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    rank,
                    row.get("path"),
                    row.get("title"),
                    as_int(row.get("count")),
                    as_int(row.get("uniques")),
                ),
            )

        homebrew = data_for(snapshot, "homebrew")
        for kind in ["install", "install_on_request"]:
            for period, row in (homebrew.get(kind) or {}).items():
                conn.execute(
                    """
                    INSERT OR REPLACE INTO homebrew_analytics(snapshot_at, kind, period, formula, count, number, percent)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generated_at,
                        kind,
                        period,
                        row.get("formula"),
                        count_value(row),
                        as_int(row.get("number")),
                        row.get("percent"),
                    ),
                )
        build_error = homebrew.get("build_error_30d")
        if build_error:
            conn.execute(
                """
                INSERT OR REPLACE INTO homebrew_analytics(snapshot_at, kind, period, formula, count, number, percent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    "build_error",
                    "30d",
                    build_error.get("formula"),
                    count_value(build_error),
                    as_int(build_error.get("number")),
                    build_error.get("percent"),
                ),
            )

        for row in data_for(snapshot, "crates_io").get("crates", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO crates(
                  snapshot_at, name, version, downloads, recent_downloads,
                  last_7_downloads, last_30_downloads, last_90_downloads,
                  latest_daily_date, description, repository
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    row.get("name"),
                    row.get("max_version"),
                    as_int(row.get("downloads")),
                    as_int(row.get("recent_downloads")),
                    as_int(row.get("last_7_downloads")),
                    as_int(row.get("last_30_downloads")),
                    as_int(row.get("last_90_downloads")),
                    row.get("latest_daily_date"),
                    row.get("description"),
                    row.get("repository"),
                ),
            )

        for row in data_for(snapshot, "aur").get("packages", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO aur_packages(snapshot_at, name, version, votes, popularity, maintainer, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    row.get("Name"),
                    row.get("Version"),
                    as_int(row.get("NumVotes")),
                    row.get("Popularity"),
                    row.get("Maintainer"),
                    json_blob(row),
                ),
            )

        scoop = data_for(snapshot, "scoop")
        for metric_name, value in [
            ("manifest_version", scoop.get("manifest_version")),
            ("download_url", scoop.get("download_url")),
            ("repo_stars", scoop.get("repo", {}).get("stars")),
            ("repo_forks", scoop.get("repo", {}).get("forks")),
            ("traffic_views_14d", scoop.get("traffic", {}).get("views_14d")),
            ("traffic_clones_14d", scoop.get("traffic", {}).get("clones_14d")),
        ]:
            if value is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO scoop_metrics(snapshot_at, metric, value) VALUES (?, ?, ?)",
                    (generated_at, metric_name, str(value)),
                )

        for row in data_for(snapshot, "docker_hub").get("top_community_results", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO docker_hub_results(snapshot_at, repo_name, pull_count, star_count, description, raw_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    row.get("repo_name"),
                    as_int(row.get("pull_count")),
                    as_int(row.get("star_count")),
                    row.get("short_description"),
                    json_blob(row),
                ),
            )

        public_usage = data_for(snapshot, "public_inference_usage")
        for source in public_usage.get("sources", []):
            source_name = source.get("source")
            entity = source.get("entity")
            if not source_name or not entity:
                continue
            estimate = source.get("estimate") if isinstance(source.get("estimate"), dict) else {}
            conn.execute(
                """
                INSERT OR REPLACE INTO public_usage_windows(
                  snapshot_at, source, entity, source_url,
                  window_start, window_end, window_days,
                  total_tokens, models_used, priced_tokens, pricing_coverage_pct,
                  estimated_spend_usd, estimated_spend_low_usd, estimated_spend_high_usd,
                  estimation_method_json, raw_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generated_at,
                    source_name,
                    entity,
                    source.get("source_url"),
                    source.get("window_start"),
                    source.get("window_end"),
                    as_int(source.get("window_days")),
                    as_int(source.get("reported_total_tokens")),
                    as_int(source.get("models_used")),
                    as_int(estimate.get("priced_tokens")),
                    estimate.get("pricing_coverage_pct"),
                    estimate.get("estimated_spend_usd"),
                    estimate.get("estimated_spend_low_usd"),
                    estimate.get("estimated_spend_high_usd"),
                    json_blob(source.get("estimation_method", {})),
                    json_blob(source),
                ),
            )
            for rank, row in enumerate(source.get("top_models", []), start=1):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO public_usage_model_totals(
                      snapshot_at, source, entity, rank, model_key, model_id, model_name,
                      tokens, input_usd_per_million, output_usd_per_million, estimated_spend_usd
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generated_at,
                        source_name,
                        entity,
                        rank,
                        row.get("model_key"),
                        row.get("model_id"),
                        row.get("model_name"),
                        as_int(row.get("tokens")),
                        row.get("input_usd_per_million"),
                        row.get("output_usd_per_million"),
                        row.get("estimated_spend_usd"),
                    ),
                )
            for row in source.get("daily", []):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO public_usage_daily_observations(
                      snapshot_at, source, entity, day, total_tokens, priced_tokens,
                      pricing_coverage_pct, estimated_spend_usd,
                      estimated_spend_low_usd, estimated_spend_high_usd,
                      is_partial, raw_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generated_at,
                        source_name,
                        entity,
                        row.get("day"),
                        as_int(row.get("total_tokens")),
                        as_int(row.get("priced_tokens")),
                        row.get("pricing_coverage_pct"),
                        row.get("estimated_spend_usd"),
                        row.get("estimated_spend_low_usd"),
                        row.get("estimated_spend_high_usd"),
                        1 if row.get("is_partial") else 0,
                        json_blob(row),
                    ),
                )
                for model in row.get("models", []):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO public_usage_daily_models(
                          snapshot_at, source, entity, day, model_key, model_id, model_name,
                          tokens, input_usd_per_million, output_usd_per_million,
                          estimated_spend_usd
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            generated_at,
                            source_name,
                            entity,
                            row.get("day"),
                            model.get("model_key"),
                            model.get("model_id"),
                            model.get("model_name"),
                            as_int(model.get("tokens")),
                            model.get("input_usd_per_million"),
                            model.get("output_usd_per_million"),
                            model.get("estimated_spend_usd"),
                        ),
                    )

    for row in daily.get("rows", []):
        conn.execute(
            """
            INSERT OR REPLACE INTO daily_metrics(day, snapshot_at, aggregate_distribution_delta, counters_json, deltas_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                row["day"],
                row["snapshot_at"],
                as_int(row.get("aggregate_distribution_delta")),
                json_blob(row.get("counters", {})),
                json_blob(row.get("deltas", {})),
            ),
        )
        for metric_name, value in row.get("deltas", {}).items():
            conn.execute(
                "INSERT OR REPLACE INTO daily_deltas(day, metric, value) VALUES (?, ?, ?)",
                (row["day"], metric_name, as_int(value)),
            )
        conn.execute(
            "INSERT OR REPLACE INTO daily_deltas(day, metric, value) VALUES (?, ?, ?)",
            (row["day"], "aggregate_distribution_delta", as_int(row.get("aggregate_distribution_delta"))),
        )

    for row in daily.get("clone_history", []):
        conn.execute(
            """
            INSERT OR REPLACE INTO observed_clone_history(
              day, timestamp, count, uniques,
              cumulative_count, cumulative_uniques_sum, source_snapshot_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["day"],
                row["timestamp"],
                as_int(row.get("count")),
                as_int(row.get("uniques")),
                as_int(row.get("cumulative_count")),
                as_int(row.get("cumulative_uniques_sum")),
                row.get("source_snapshot_at"),
            ),
        )

    for row in daily.get("public_usage_history", []):
        conn.execute(
            """
            INSERT OR REPLACE INTO observed_public_usage_history(
              source, entity, day, total_tokens, priced_tokens, pricing_coverage_pct,
              estimated_spend_usd, estimated_spend_low_usd, estimated_spend_high_usd,
              is_partial, observed_cumulative_tokens,
              observed_cumulative_estimated_spend_usd, source_snapshot_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row.get("source"),
                row.get("entity"),
                row.get("day"),
                as_int(row.get("total_tokens")),
                as_int(row.get("priced_tokens")),
                row.get("pricing_coverage_pct"),
                row.get("estimated_spend_usd"),
                row.get("estimated_spend_low_usd"),
                row.get("estimated_spend_high_usd"),
                1 if row.get("is_partial") else 0,
                as_int(row.get("observed_cumulative_tokens")),
                row.get("observed_cumulative_estimated_spend_usd"),
                row.get("source_snapshot_at"),
            ),
        )

    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    tmp_path.replace(DATABASE_PATH)


def weekly_observed_release_rate(
    points: list[dict[str, Any]],
    start: dt.datetime,
    end: dt.datetime,
    sweeps: list[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Payload downloads per week between snapshots, leaving out a definition change and payload sweeps."""
    sweeps = [sweep for sweep in sweeps if "payloads" in sweep.get("kinds", ())]
    window = [
        point
        for point in points
        if start <= parse_iso(point["generated_at"]) <= end and as_int(point.get("downloads")) is not None
    ]
    downloads = 0
    elapsed_days = 0.0
    excluded_days = 0.0
    for previous, point in zip(window, window[1:]):
        days = (parse_iso(point["generated_at"]) - parse_iso(previous["generated_at"])).total_seconds() / 86400
        if previous.get("asset_filter", 1) != point.get("asset_filter", 1) or overlaps_sweep(
            previous["generated_at"], point["generated_at"], sweeps
        ):
            excluded_days += days
            continue
        downloads += (as_int(point["downloads"]) or 0) - (as_int(previous["downloads"]) or 0)
        elapsed_days += days
    if elapsed_days <= 0:
        return {"rate": None, "downloads": None, "days": None, "points": len(window), "excluded_days": excluded_days}
    return {
        "rate": downloads / elapsed_days * 7,
        "downloads": downloads,
        "days": elapsed_days,
        "points": len(window),
        "excluded_days": excluded_days,
    }


def release_velocity_rows(
    current_rows: list[dict[str, Any]],
    release_history: dict[str, list[dict[str, Any]]],
    sweeps: list[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    stable_rows = sorted(
        [row for row in current_rows if not row.get("prerelease")],
        key=lambda row: row["published_at"],
    )
    next_stable_by_tag = {
        row["tag"]: stable_rows[index + 1]["published_at"] if index + 1 < len(stable_rows) else None
        for index, row in enumerate(stable_rows)
    }

    out = []
    for row in sorted(stable_rows, key=lambda item: item["published_at"], reverse=True):
        published = parse_iso(row["published_at"])
        latest_until = parse_iso(next_stable_by_tag[row["tag"]]) if next_stable_by_tag[row["tag"]] else NOW
        points = release_history.get(row["tag"], [])
        first_21d = weekly_observed_release_rate(
            points, published, min(published + dt.timedelta(days=21), NOW), sweeps
        )
        latest_stable = weekly_observed_release_rate(points, published, min(latest_until, NOW), sweeps)
        out.append(
            {
                **row,
                "first_21d_observed": first_21d,
                "latest_stable_observed": latest_stable,
                "latest_stable_until": latest_until.isoformat(),
            }
        )
    return out


def rate_cell(rate: dict[str, Any]) -> str:
    if rate.get("rate") is None:
        if rate.get("excluded_days"):
            return "n/a (left out)"
        if rate.get("points") == 1:
            return "n/a (1 point)"
        return "n/a"
    return f"{rate['rate']:.0f}"


def coverage_cell(rate: dict[str, Any]) -> str:
    if rate.get("days") is None:
        return f"n/a ({rate['excluded_days']:.1f}d left out)" if rate.get("excluded_days") else "n/a"
    cell = f"{rate['downloads']:+,} over {rate['days']:.1f}d"
    if rate.get("excluded_days"):
        cell += f" ({rate['excluded_days']:.1f}d left out)"
    return cell


def metric_coverage(kind: str, tracking_start_day: str | None = None) -> str:
    if kind == "cumulative":
        return "Cumulative · includes pre-tracking activity"
    if kind == "current":
        history = (
            f"history since {tracking_start_day}"
            if tracking_start_day
            else "history starts at first snapshot"
        )
        return f"Current snapshot · {history}"
    if kind == "observed":
        return f"Tracked since {tracking_start_day or 'first stored day'}"
    raise ValueError(f"Unknown metric coverage kind: {kind}")


def metric_list(rows: list[tuple[str, Any, str]]) -> str:
    items = "\n".join(
        '<li><span class="metric-list-label">'
        f"<strong>{html.escape(label)}</strong><small>{html.escape(note)}</small>"
        f'</span><span class="metric-list-value">{metric(value)}</span></li>'
        for label, value, note in rows
    )
    return f'<ul class="metric-list">{items}</ul>'


def age_breakdown(buckets: dict[str, int] | None) -> str:
    parts = [f"{label}: {count}" for label, count in (buckets or {}).items() if count]
    return f" ({'; '.join(parts)})" if parts else ""


def table(headers: list[str], rows: list[list[Any]]) -> str:
    body = "\n".join(
        "<tr>" + "".join(f"<td>{metric(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    head = "".join(f'<th scope="col">{html.escape(header)}</th>' for header in headers)
    caption = html.escape("; ".join(headers))
    return f'<div class="table-wrap"><table><caption class="sr-only">{caption}</caption><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def svg_bars(
    rows: list[dict[str, Any]],
    *,
    date_key: str,
    value_key: str,
    height: int = 92,
    aria_label: str = "Daily values",
) -> str:
    if not rows:
        return "<p class=\"muted\">No daily data available.</p>"
    max_value = max(max(int(row[value_key]) for row in rows), 1)
    bar_gap = 3
    bar_width = 9
    width = len(rows) * (bar_width + bar_gap)
    bars = []
    for index, row in enumerate(rows):
        value = int(row[value_key])
        bar_height = max(2, round((value / max_value) * (height - 20)))
        x = index * (bar_width + bar_gap)
        y = height - bar_height - 14
        date = html.escape(str(row[date_key]))
        bars.append(
            f'<rect x="{x}" y="{y}" width="{bar_width}" height="{bar_height}" rx="2">'
            f'<title>{date}: {value:,}</title></rect>'
        )
    return f'<svg class="bars" viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(aria_label)}">{"" .join(bars)}</svg>'


def svg_line(
    rows: list[dict[str, Any]],
    *,
    date_key: str,
    value_key: str,
    height: int = 118,
    value_prefix: str = "",
) -> str:
    points = [
        (str(row[date_key]), as_number(row.get(value_key)))
        for row in rows
        if as_number(row.get(value_key)) is not None
    ]
    if len(points) < 2:
        return "<p class=\"muted\">Not enough historical snapshots yet.</p>"

    values = [value for _, value in points if value is not None]
    min_value = min(values)
    max_value = max(values)
    span = max(max_value - min_value, 1)
    width = max(220, (len(points) - 1) * 48)
    left = 10
    right = width - 10
    top = 10
    bottom = height - 22
    x_step = (right - left) / max(len(points) - 1, 1)
    coords = []
    dots = []
    for index, (date, value) in enumerate(points):
        if value is None:
            continue
        x = left + index * x_step
        y = bottom - ((value - min_value) / span) * (bottom - top)
        coords.append(f"{x:.1f},{y:.1f}")
        value_text = f"{value:,}" if isinstance(value, int) else f"{value:,.2f}"
        dots.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3"><title>{html.escape(date)}: {html.escape(value_prefix)}{value_text}</title></circle>'
        )
    return (
        f'<svg class="line-chart" viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(value_key)} over time">'
        f'<polyline points="{" ".join(coords)}"></polyline>{"".join(dots)}'
        f'<text x="{left}" y="{height - 4}">{html.escape(points[0][0])}</text>'
        f'<text x="{right}" y="{height - 4}" text-anchor="end">{html.escape(points[-1][0])}</text>'
        "</svg>"
    )


def render_dashboard(snapshot: dict[str, Any]) -> str:
    github = snapshot["github_repo"]
    chaoss = snapshot.get("chaoss_health", {"ok": False, "error": "not collected"})
    releases = snapshot["releases"]
    ghcr = snapshot["ghcr"]
    homebrew = snapshot["homebrew"]
    aur = snapshot["aur"]
    crates = snapshot["crates_io"]
    scoop = snapshot["scoop"]
    public_usage = snapshot.get(
        "public_inference_usage", {"ok": False, "error": "not collected"}
    )

    release_data = releases["data"] if releases["ok"] else {}
    ghcr_data = ghcr["data"] if ghcr["ok"] else {}
    github_data = github["data"] if github["ok"] else {}
    chaoss_data = chaoss["data"] if chaoss.get("ok") else {}
    homebrew_data = homebrew["data"] if homebrew["ok"] else {}
    aur_data = aur["data"] if aur["ok"] else {}
    crates_data = crates["data"] if crates["ok"] else {}
    scoop_data = scoop["data"] if scoop["ok"] else {}
    public_usage_data = public_usage["data"] if public_usage.get("ok") else {}
    public_sources = public_usage_data.get("sources", [])
    primary_public_source = public_sources[0] if public_sources else {}
    public_source_stale_since = None
    if not primary_public_source:
        primary_public_source, public_source_stale_since = last_good_public_source()
    primary_public_source_name = public_usage_source_name(primary_public_source)
    public_window = (
        f"{primary_public_source.get('window_start', 'n/a')} to {primary_public_source.get('window_end', 'n/a')}"
        + (f" · last collected {public_source_stale_since}; collection is failing" if public_source_stale_since else "")
    )

    history = load_snapshot_history()
    daily = daily_metrics(history)
    clone_history = daily.get("clone_history", [])
    public_usage_history = [
        row
        for row in daily.get("public_usage_history", [])
        if row.get("source") == primary_public_source.get("source")
        and row.get("entity") == primary_public_source.get("entity")
    ]
    clone_first_day = clone_history[0]["day"] if clone_history else None
    clone_latest_day = clone_history[-1]["day"] if clone_history else None
    observed_clone_events = clone_history[-1]["cumulative_count"] if clone_history else None
    release_history = load_release_history()
    first_point = history[0] if history else {}
    latest_point = history[-1] if history else {}
    tracking_start_day = first_point.get("day")
    chaoss_backlog = chaoss_data.get("backlog", {})
    cards = [
        ("GHCR Downloads", compact(ghcr_data.get("total_downloads")), "Cumulative total"),
        (
            "Prebuilt Payloads",
            compact(release_data.get("payload_downloads_total")),
            f"Cumulative · snapshots since {tracking_start_day or 'first snapshot'}",
        ),
        (
            "Unique Visitors — 14 Days",
            compact(github_data.get("traffic", {}).get("views_uniques_14d")),
            "GitHub repository traffic, latest window",
        ),
        (
            f"{primary_public_source_name} Tokens — Last 30 Days",
            compact(primary_public_source.get("reported_total_tokens")),
            public_window,
        ),
        (
            "Outside Issues Waiting 7+ Days",
            compact(chaoss_backlog.get("issues_unanswered_after_7d")),
            f"No answer yet · of {metric(chaoss_backlog.get('open_outside_issues'))} open from outside the project",
        ),
        (
            "Bootstrap Script",
            compact(release_data.get("bootstrap_downloads_total")),
            f"Cumulative · snapshots since {tracking_start_day or 'first snapshot'}",
        ),
        (
            "PRs Awaiting First Review",
            compact(chaoss_backlog.get("prs_awaiting_first_review")),
            f"Of {metric(chaoss_backlog.get('ready_prs'))} open PRs marked ready",
        ),
        ("GHCR — 30 Days", compact(ghcr_data.get("last_30_downloads")), "Recent container downloads"),
    ]

    current_release_rows = release_rows_from_snapshot(snapshot)
    release_velocity = release_velocity_rows(current_release_rows, release_history, daily["release_sweeps"])
    release_rows = [
        [
            row["tag"],
            row["published_date"],
            f"{row['age_days']:.1f}d",
            release_payload_downloads(row),
            release_bootstrap_downloads(row),
            f"{release_payload_rate(row) or 0:.0f}",
            rate_cell(row["first_21d_observed"]),
            rate_cell(row["latest_stable_observed"]),
            coverage_cell(row["latest_stable_observed"]),
        ]
        for row in release_velocity[:12]
    ]

    ghcr_version_rows = [
        [", ".join(item["tags"]), item["downloads"], item.get("digest", "")[:19] + "..."]
        for item in ghcr_data.get("visible_versions", [])[:8]
    ]

    hb_rows = []
    for period in ["30d", "90d", "365d"]:
        install = (homebrew_data.get("install") or {}).get(period) or {}
        request = (homebrew_data.get("install_on_request") or {}).get(period) or {}
        hb_rows.append([period, install.get("count"), request.get("count")])

    aur_rows = [
        [
            item.get("Name"),
            item.get("Version"),
            item.get("Maintainer"),
        ]
        for item in aur_data.get("packages", [])
    ]

    crate_rows = [
        [
            item["name"],
            item["max_version"],
            item["downloads"],
            item["last_7_downloads"],
            item["last_30_downloads"],
            item["last_90_downloads"],
        ]
        for item in crates_data.get("crates", [])
    ]

    pulse = github_data.get("pulse_7d", {})
    pulse_rows = [
        ["PRs opened", pulse.get("prs_opened")],
        ["PRs merged", pulse.get("prs_merged")],
        ["Issues opened", pulse.get("issues_opened")],
        ["Issues closed", pulse.get("issues_closed")],
        ["Default-branch commits", pulse.get("default_branch_commits")],
    ]

    chaoss_prs = chaoss_data.get("pull_requests", {})
    chaoss_issues = chaoss_data.get("issues", {})
    chaoss_contributors = chaoss_data.get("contributors", {})
    chaoss_releases = chaoss_data.get("releases", {})
    chaoss_review = chaoss_data.get("review_concentration", {})
    chaoss_outside_issues = chaoss_data.get("outside_issues", {})
    chaoss_rows = [
        ["Issue first response", chaoss_issues.get("median_first_response_hours"), "Median hours", "First non-author, non-bot comment"],
        ["Issues answered within 48h", f"{chaoss_issues['responded_within_48h_pct']:.1f}%" if chaoss_issues.get("responded_within_48h_pct") is not None else None, "Eligible issues", "Unanswered items younger than 48 hours are pending, not late"],
        ["Outside issues answered within 48h", f"{chaoss_outside_issues['responded_within_48h_pct']:.1f}%" if chaoss_outside_issues.get("responded_within_48h_pct") is not None else None, "Eligible issues", "Issues from people outside the project only" + (f"; median first response {metric(chaoss_outside_issues['median_first_response_hours'])} h" if chaoss_outside_issues.get("median_first_response_hours") is not None else "")],
        ["PR first response", chaoss_prs.get("median_first_response_hours"), "Median hours", "First non-author, non-bot comment or review"],
        ["PRs answered within 48h", f"{chaoss_prs['responded_within_48h_pct']:.1f}%" if chaoss_prs.get("responded_within_48h_pct") is not None else None, "Eligible PRs", "Unanswered items younger than 48 hours are pending, not late"],
        ["PR closure throughput", f"{chaoss_prs['closure_throughput_ratio'] * 100:.1f}%" if chaoss_prs.get("closure_throughput_ratio") is not None else None, "Closed / opened", "Closures during window divided by PRs opened during window"],
        ["Active commit contributors", chaoss_contributors.get("active_commit_contributors"), "People", "Non-bot default-branch commit authors"],
        ["Contributor absence factor", chaoss_contributors.get("contributor_absence_factor_50pct"), "People for 50%", "Smallest commit-author set responsible for half of commits"],
        ["Outside issues waiting 7+ days", chaoss_backlog.get("issues_unanswered_after_7d"), "Open issues", "From people outside the project, with no reply yet" + age_breakdown(chaoss_backlog.get("issues_unanswered_by_age"))],
        ["PRs awaiting first review", chaoss_backlog.get("prs_awaiting_first_review"), "Ready PRs", "No review from anyone but the author" + age_breakdown(chaoss_backlog.get("prs_awaiting_first_review_by_age"))],
        ["Review share of busiest two", f"{chaoss_review['top_two_share_pct']:.1f}%" if chaoss_review.get("top_two_share_pct") is not None else None, "Reviewed PRs", f"PRs opened in the window that got a review, reviewed by either of the two busiest reviewers ({metric(chaoss_review.get('reviewers'))} reviewers in all)"],
        ["Stable releases", chaoss_releases.get("stable_releases"), "Count", "Published non-prerelease releases"],
        ["Stable release interval", chaoss_releases.get("median_days_between_stable_releases"), "Median days", "Most recent 20 stable-release intervals"],
    ]

    contributor_rows = [
        [item["login"], item["last_week"], item["total"]]
        for item in github_data.get("top_contributors_latest_week", [])
    ]
    traffic = github_data.get("traffic", {})
    referrer_rows = [
        [item.get("referrer"), item.get("count"), item.get("uniques")]
        for item in traffic.get("top_referrers", [])[:10]
    ]
    popular_path_rows = [
        [item.get("path"), item.get("title"), item.get("count"), item.get("uniques")]
        for item in traffic.get("popular_paths", [])[:10]
    ]

    public_daily_rows = [
        [
            row.get("day"),
            row.get("total_tokens"),
            "partial" if row.get("is_partial") else "closed",
        ]
        for row in public_usage_history[-14:]
    ]
    public_model_rows = [
        [
            row.get("model_name") or row.get("model_key"),
            row.get("tokens"),
        ]
        for row in primary_public_source.get("top_models", [])[:12]
    ]

    swept = sweep_summary(daily["rows"])
    cumulative_scale_rows = [
        (
            "Container downloads",
            latest_point.get("ghcr_downloads") if latest_point else None,
            "GHCR package total",
        ),
        (
            "Prebuilt release payloads",
            latest_point.get("release_payload_downloads") if latest_point else None,
            "Currently published assets"
            + (
                f"; its daily rises on {swept['payload_days']} days flagged as sweeps add up to {swept['payloads']:,}"
                if swept["payload_days"]
                else ""
            ),
        ),
        (
            "Bootstrap install.sh",
            latest_point.get("release_bootstrap_downloads") if latest_point else None,
            "Currently published asset"
            + (
                f"; its daily rises on {swept['install_sh_days']} days flagged as sweeps add up to {swept['install_sh']:,}"
                if swept["install_sh_days"]
                else ""
            ),
        ),
        (
            "zeroclaw crate",
            latest_point.get("zeroclaw_crate_downloads") if latest_point else None,
            "crates.io total",
        ),
        (
            "aardvark-sys crate",
            latest_point.get("aardvark_sys_crate_downloads") if latest_point else None,
            "Hardware bindings, mostly fetched as a dependency; not counted as distribution",
        ),
    ]
    current_repo_rows = [
        (
            "Repository stars",
            latest_point.get("stars") if latest_point else None,
            "GitHub",
        ),
        (
            "Repository forks",
            latest_point.get("forks") if latest_point else None,
            "GitHub",
        ),
    ]

    clone_history_rows = [
        [
            row["day"],
            row.get("count"),
            row.get("uniques"),
            row.get("cumulative_count"),
        ]
        for row in clone_history[-14:]
    ]

    rolling_metric_rows = []
    for label, key, note in [
        ("Homebrew installs 365d", "homebrew_installs_365d", "Rolling 365-day Homebrew install events"),
        ("Repo views 14d", "repo_views_14d", "Rolling 14-day GitHub repository views"),
        ("PRs merged 7d", "prs_merged_7d", "Rolling 7-day merged pull requests"),
        ("Issues opened 7d", "issues_opened_7d", "Rolling 7-day opened issues"),
    ]:
        current = latest_point.get(key) if latest_point else None
        rolling_metric_rows.append([label, current, note])
    rolling_metric_rows.insert(
        2,
        [
            "Repo unique visitors 14d",
            github_data.get("traffic", {}).get("views_uniques_14d"),
            "Rolling 14-day unique GitHub visitors",
        ],
    )

    methodology_rows = [
        ["GitHub stars/forks", "Context only", metric_coverage("current", tracking_start_day), "GitHub repository metadata counters. They mostly accumulate, so they are context, not adoption measures."],
        ["GitHub unique visitors", "Attention", "Rolling 14d", "GitHub Insights traffic API; no lifetime total is exposed."],
        ["Observed clone history", "Diagnostic", metric_coverage("observed", clone_first_day), "Deduped daily clone rows from the rolling GitHub traffic API. Clone events are dominated by automation; unique cloners are the usable figure."],
        ["Referrers and paths", "Discovery channels", "Rolling top 10", "GitHub Insights top referrers and popular content for the recent traffic window."],
        ["GHCR downloads", "Container distribution", metric_coverage("cumulative"), "Authenticated package UI counters; REST package objects omit pulls."],
        ["Release payload assets", "Binary distribution", metric_coverage("cumulative"), "Currently published GitHub release asset counters: archives, desktop installers (.exe, .msi, .deb, AppImage, .dmg), excluding install.sh bootstrap downloads, checksums, signatures, SBOMs and verification archives. Daily changes are not computed across a change in this definition."],
        [
            "Release sweeps",
            "Downloads that look like one pass over many releases, left out",
            "Between day closes",
            f"{SWEEP_METHOD} Found: {swept['text'] or 'none'}.",
        ],
        ["crates.io downloads", "Rust package distribution", metric_coverage("cumulative"), "crates.io counters. Only the zeroclaw crate counts toward distribution; aardvark-sys is reported on its own line."],
        ["Open backlog", "Maintainer load", "Current", "Issues from people outside the project with no non-author, non-bot reply after 7 days; ready PRs with no review yet."],
        ["Review concentration", "Maintainer dependence", f"Rolling {ACTIVITY_WINDOW_DAYS}d", "Of PRs opened in the window that got a review, the share reviewed by the two busiest reviewers."],
        ["Homebrew installs", "Package-manager adoption", "Rolling 30d/90d/365d", "Homebrew anonymous install analytics, not lifetime downloads."],
        ["CHAOSS starter health", "Responsiveness, sustainability, release cadence", f"Rolling {ACTIVITY_WINDOW_DAYS}d", "Human responses exclude authors and bot accounts; definitions are recorded in each snapshot."],
        [f"{primary_public_source_name} usage", "Provider-attributed ecosystem activity", "Provider-published rolling window", "Daily provider observations are deduplicated by source, entity, and UTC day."],
    ]

    status_rows = [
        ["GitHub repo + traffic", "ok" if github["ok"] else github.get("error")],
        ["CHAOSS health", "ok" if chaoss.get("ok") else chaoss.get("error")],
        ["GitHub releases", "ok" if releases["ok"] else releases.get("error")],
        ["GHCR package UI", "ok" if ghcr["ok"] else ghcr.get("error")],
        ["Homebrew", "ok" if homebrew["ok"] else homebrew.get("error")],
        ["AUR", "ok" if aur["ok"] else aur.get("error")],
        ["crates.io", "ok" if crates["ok"] else crates.get("error")],
        ["Scoop", "ok" if scoop["ok"] else scoop.get("error")],
        [
            f"{primary_public_source_name} usage",
            (
                f"ok ({len(public_sources)} source{'s' if len(public_sources) != 1 else ''})"
                if public_usage.get("ok")
                else public_usage.get("error")
            ),
        ],
    ]
    status_rows.extend(
        [
            public_usage_source_name(row),
            "ok" if row.get("ok") else row.get("error", "collection failed"),
        ]
        for row in public_usage_data.get("source_status", [])
    )

    css = """
    :root {
      color-scheme: light;
      --bg: #f7f8fa;
      --panel: #ffffff;
      --ink: #17202a;
      --muted: #667085;
      --line: #d8dee8;
      --blue: #2563eb;
      --green: #168a5b;
      --amber: #b7791f;
      --red: #c24132;
      --teal: #0f766e;
      --shadow: 0 1px 2px rgb(16 24 40 / 7%);
    }
    * { box-sizing: border-box; }
    a { color: var(--blue); }
    header a { color: #bfdbfe; }
    .sr-only {
      position: absolute;
      width: 1px;
      height: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }
    body {
      margin: 0;
      font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--ink);
    }
    header {
      background: #17202a;
      color: white;
      padding: 28px max(24px, calc((100vw - 1180px) / 2));
    }
    h1, h2, h3, p { margin: 0; }
    h1 { font-size: 28px; font-weight: 700; letter-spacing: 0; }
    header p { color: #d6dde8; margin-top: 8px; max-width: 840px; }
    main {
      width: min(1180px, calc(100% - 32px));
      margin: 24px auto 48px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
    }
    .card, section {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: var(--shadow);
    }
    .card {
      min-height: 112px;
      padding: 16px;
    }
    .label {
      color: var(--muted);
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0;
      font-weight: 700;
    }
    .value {
      display: block;
      margin: 8px 0 4px;
      font-size: 30px;
      line-height: 1.05;
      font-weight: 760;
      white-space: nowrap;
    }
    .note, .muted { color: var(--muted); }
    .note { font-size: 13px; }
    section {
      margin-top: 16px;
      padding: 18px;
    }
    .section-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 12px;
    }
    h2 { font-size: 18px; }
    .split {
      display: grid;
      grid-template-columns: minmax(0, 1.1fr) minmax(300px, .9fr);
      gap: 16px;
      align-items: start;
    }
    .table-wrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; }
    table { width: 100%; border-collapse: collapse; min-width: 560px; }
    th, td { padding: 10px 12px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
    th { background: #f1f4f8; color: #344054; font-size: 12px; text-transform: uppercase; letter-spacing: 0; }
    tr:last-child td { border-bottom: 0; }
    .bars {
      width: 100%;
      height: 108px;
      display: block;
      overflow: visible;
    }
    .bars rect { fill: var(--teal); }
    .bars rect:nth-child(3n) { fill: var(--blue); }
    .bars rect:nth-child(5n) { fill: var(--green); }
    .line-chart {
      width: 100%;
      height: 132px;
      display: block;
      overflow: visible;
    }
    .line-chart polyline {
      fill: none;
      stroke: var(--blue);
      stroke-width: 3;
      stroke-linecap: round;
      stroke-linejoin: round;
    }
    .line-chart circle { fill: var(--green); stroke: white; stroke-width: 1.5; }
    .line-chart text { fill: var(--muted); font-size: 11px; }
    .callout {
      border-left: 4px solid var(--amber);
      padding: 12px 14px;
      background: #fff8e8;
      border-radius: 6px;
      margin-top: 12px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      height: 24px;
      padding: 0 8px;
      border-radius: 999px;
      background: #eef2ff;
      color: #3342a0;
      font-size: 12px;
      font-weight: 700;
      margin-right: 6px;
      margin-top: 6px;
    }
    footer {
      width: min(1180px, calc(100% - 32px));
      margin: 0 auto 32px;
      color: var(--muted);
      font-size: 13px;
    }
    @media (max-width: 960px) {
      .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .split { grid-template-columns: 1fr; }
    }
    @media (max-width: 560px) {
      header { padding: 22px 16px; }
      main { width: calc(100% - 24px); margin-top: 16px; }
      .grid { grid-template-columns: 1fr; }
      .value { font-size: 26px; }
      section { padding: 14px; }
      .section-head { display: block; }
      .section-head .muted { margin-top: 4px; }
    }
    """

    cards_html = "\n".join(
        f'<article class="card"><span class="label">{html.escape(title)}</span>'
        f'<span class="value">{value}</span><p class="note">{html.escape(note)}</p></article>'
        for title, value, note in cards
    )

    ghcr_daily_rows = ghcr_data.get("last_30_daily", [])
    repo_view_rows = github_data.get("traffic", {}).get("views_daily", [])
    repo_clone_rows = github_data.get("traffic", {}).get("clones_daily", [])

    release_mix = release_data.get("asset_totals", {})
    mix_rows = [
        [name, count, f"{count / max(sum(release_mix.values()), 1) * 100:.1f}%"]
        for name, count in sorted(release_mix.items(), key=lambda item: item[1], reverse=True)
    ]

    error_banner = ""
    failed = [name for name, wrapped in snapshot.items() if isinstance(wrapped, dict) and wrapped.get("ok") is False]
    if failed:
        error_banner = (
            '    <section><h2>Partial Data</h2><p class="callout">'
            f'Some sources failed: {html.escape(", ".join(failed))}. See source status for details.'
            "</p></section>\n"
        )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#050810">
  <meta name="description" content="Daily adoption, distribution, community-health, and inference metrics for ZeroClaw.">
  <meta property="og:title" content="ZeroClaw Metrics">
  <meta property="og:description" content="A clear, daily view of ZeroClaw adoption and project health.">
  <meta property="og:type" content="website">
  <meta property="og:url" content="https://zeroclaw-labs.github.io/zeroclaw-metrics/">
  <link rel="icon" type="image/png" href="assets/zeroclaw-labs-mark.png">
  <title>ZeroClaw Metrics — Project telemetry</title>
  <style>{css}</style>
  <link rel="stylesheet" href="assets/style.css">
</head>
<body>
  <header class="hero">
    <div class="hero-inner">
      <nav class="topbar" aria-label="Primary navigation">
        <a class="brand-lockup" href="https://github.com/{html.escape(FULL_REPO)}" aria-label="ZeroClaw on GitHub">
          <img src="assets/zeroclaw-labs-mark.png" alt="" width="38" height="38">
          <span>ZeroClaw</span><span class="brand-slash">/</span><span class="brand-product">Metrics</span>
        </a>
        <div class="nav-links">
          <a href="#overview">Overview</a>
          <a href="#openrouter">OpenRouter</a>
          <a href="#activity">Activity</a>
          <a href="#methodology">Methodology</a>
          <a href="https://github.com/{html.escape(FULL_REPO)}">GitHub ↗</a>
        </div>
      </nav>
      <div class="hero-content">
        <div class="hero-copy">
          <p class="eyebrow"><span class="live-dot" aria-hidden="true"></span>Daily project telemetry</p>
          <h1>ZeroClaw,<br><span>by the numbers.</span></h1>
          <p class="hero-lede">Daily signals for adoption, distribution, community health, and inference.</p>
          <div class="hero-meta" aria-label="Dataset summary">
            <span class="meta-chip">Updated {html.escape(snapshot["generated_at"][:10])}</span>
            <span class="meta-chip">{metric(len(history))} immutable snapshots</span>
            <span class="meta-chip">UTC day boundaries</span>
          </div>
        </div>
        <div class="hero-art" aria-hidden="true">
          <img src="assets/zeroclaw-wordmark-transparent.png" alt="" width="1536" height="1024">
        </div>
      </div>
    </div>
  </header>
  <main>
{error_banner}    <div class="grid" aria-label="Key metrics">{cards_html}</div>

	    <section id="overview">
	      <div class="section-head">
	        <h2>Current Scale</h2>
	        <p class="muted">Source totals, current repository state, and the history behind them.</p>
	      </div>
	      <div class="split">
	        <div class="metric-groups">
	          <article class="metric-group" aria-labelledby="cumulative-heading">
	            <div class="metric-group-head">
	              <div>
	                <p class="metric-group-kicker">Provider totals</p>
	                <h3 id="cumulative-heading">Cumulative distribution</h3>
	              </div>
	              <span class="coverage-badge">Cumulative</span>
	            </div>
	            <p class="metric-group-copy">Includes activity from before tracking began. Release counts cover assets currently published on GitHub; daily snapshots begin {html.escape(tracking_start_day or "at the first snapshot")}.</p>
	            {metric_list(cumulative_scale_rows)}
	          </article>
	          <article class="metric-group" aria-labelledby="repository-heading">
	            <div class="metric-group-head">
	              <div>
	                <p class="metric-group-kicker">Point in time</p>
	                <h3 id="repository-heading">Current repository</h3>
	              </div>
	              <span class="coverage-badge coverage-badge--current">Current</span>
	            </div>
	            <p class="metric-group-copy">Context, not adoption: stars and forks mostly accumulate and say little about use. Daily history is stored from {html.escape(tracking_start_day or "the first snapshot")} forward.</p>
	            {metric_list(current_repo_rows)}
	          </article>
	        </div>
	        <div class="scale-chart">
	          <p class="metric-group-kicker">Trend</p>
	          <h3>Container downloads</h3>
	          <p class="metric-group-copy">Daily snapshots since {html.escape(tracking_start_day or "the first snapshot")}.</p>
	          {svg_line(history, date_key="day", value_key="ghcr_downloads")}
	        </div>
	      </div>
	      <h3 style="margin-top:16px;">Rolling windows</h3>
	      <p class="note">Latest values only; these sources do not expose lifetime totals.</p>
	      {table(["Metric", "Current window", "Window"], rolling_metric_rows)}
		    </section>

    <section id="openrouter">
      <div class="section-head">
        <h2>{html.escape(primary_public_source_name)} Usage — Last 30 Days</h2>
        <p class="muted">{html.escape(public_window)}</p>
      </div>
      <h3>Attributed tokens by UTC day</h3>
      {svg_bars(public_usage_history, date_key="day", value_key="total_tokens", aria_label="OpenRouter-attributed tokens by UTC day")}
      <h3 style="margin-top:16px;">Recent observations</h3>
      {table(["UTC day", "Tokens", "State"], public_daily_rows)}
      <h3 style="margin-top:16px;">Top models in the current provider window</h3>
      {table(["Model", "Tokens"], public_model_rows)}
      <p class="callout">OpenRouter attributes this ecosystem usage to ZeroClaw and publishes it as a rolling last-30-days window. Overlapping daily observations are preserved so the historical series can grow over time.</p>
    </section>

    <section id="health">
      <div class="section-head">
        <h2>CHAOSS Starter Health</h2>
        <p class="muted">Rolling {metric(chaoss_data.get("window_days"))}-day window since {html.escape(str(chaoss_data.get("since", "n/a")))}</p>
      </div>
      {table(["Metric", "Value", "Unit", "Definition"], chaoss_rows)}
      <p class="callout">These signals follow the <a href="https://www.chaoss.community/kb/metrics-model-starter-project-health/">CHAOSS Starter Project Health model</a>. They are trends for this project, not a score or cross-project ranking. {html.escape(str(chaoss_data.get("response_policy", "Response policy unavailable.")))}</p>
    </section>

    <section id="distribution">
      <div class="section-head">
        <h2>GHCR Container Downloads</h2>
        <p class="muted">Total {metric(ghcr_data.get("total_downloads"))}; last 7 days {metric(ghcr_data.get("last_7_downloads"))}</p>
      </div>
      <div class="split">
        <div>
          {svg_bars(ghcr_daily_rows, date_key="date", value_key="downloads")}
          <p class="note">Daily values are scraped from the authenticated GitHub Packages chart because REST package objects omit pull/download counts.</p>
        </div>
        <div>
          {table(["Tags", "Downloads", "Digest"], ghcr_version_rows)}
        </div>
      </div>
    </section>

    <section>
      <div class="section-head">
        <h2>GitHub Release Assets</h2>
        <p class="muted">Prebuilt payloads are separated from install.sh bootstrap downloads</p>
      </div>
      <div class="split">
	        <div>{table(["Release", "Published", "Age", "Payload downloads", "install.sh", "Payload avg/wk", "Observed first 21d/wk", "Observed latest-stable/wk", "Observed latest-stable window"], release_rows)}</div>
        <div>{table(["Asset category", "Downloads", "Share"], mix_rows)}</div>
      </div>
      <p class="callout"><code>install.sh</code> is a bootstrap path: default installs clone and build the repo, while <code>--prebuilt</code> downloads release payload assets. Unique cloners are a rough proxy for source-build installs; raw clone events are not. First-21-day and latest-stable rates are computed only from stored snapshots.</p>
    </section>

	    <section id="activity">
	      <div class="section-head">
	        <h2>Repository Activity</h2>
	        <p class="muted">Pulse-like window since {html.escape(str(pulse.get("since", "n/a")))}</p>
	      </div>
      <div class="split">
        <div>
          <h3>Views</h3>
          {svg_bars(repo_view_rows, date_key="timestamp", value_key="count")}
          <h3 style="margin-top:16px;">Clones</h3>
          {svg_bars(repo_clone_rows, date_key="timestamp", value_key="count")}
          <p class="note">Views: {metric(github_data.get("traffic", {}).get("views_14d"))} total, {metric(github_data.get("traffic", {}).get("views_uniques_14d"))} unique. Clones: {metric(github_data.get("traffic", {}).get("clones_14d"))} total, {metric(github_data.get("traffic", {}).get("clones_uniques_14d"))} unique.</p>
          <p class="note">Clone events are a diagnostic, not an adoption measure: CI systems and mirrors clone repeatedly, and events per unique cloner have climbed from about 14 in July to over 30. Read unique cloners instead.</p>
          <h3 style="margin-top:16px;">Observed clone history</h3>
          <p class="note">Observed from {html.escape(clone_first_day or "the first stored clone day")} through {html.escape(clone_latest_day or "n/a")}. GitHub exposes only 14 days at a time; unique cloners may repeat across days.</p>
          {table(["UTC day", "Clone events", "Daily unique cloners", "Observed cumulative"], clone_history_rows)}
        </div>
	        <div>
	          {table(["Pulse metric", "Count"], pulse_rows)}
	          {table(["Contributor", "Latest week commits", "Total commits"], contributor_rows)}
	        </div>
	      </div>
	      <h3 style="margin-top:16px;">Top referrers</h3>
	      {table(["Referrer", "Views", "Unique visitors"], referrer_rows)}
	      <h3 style="margin-top:16px;">Popular content</h3>
	      {table(["Path", "Title", "Views", "Unique visitors"], popular_path_rows)}
	    </section>

    <section id="ecosystem">
      <div class="section-head">
        <h2>Package Managers</h2>
        <p class="muted">External package surfaces with usable metrics</p>
      </div>
      <div class="split">
        <div>
          <h3>Homebrew Core</h3>
          {table(["Window", "Installs", "Install on request"], hb_rows)}
          <h3 style="margin-top:16px;">crates.io</h3>
          {table(["Crate", "Version", "Total", "7d", "30d", "90d"], crate_rows)}
        </div>
        <div>
          <h3>AUR</h3>
          {table(["Package", "Version", "Maintainer"], aur_rows)}
          <h3 style="margin-top:16px;">Scoop Bucket</h3>
          {table(["Metric", "Value"], [
              ["Manifest version", scoop_data.get("manifest_version")],
          ])}
          <p class="note">AUR and Scoop are shown for packaging freshness only. Votes, popularity, and bucket traffic are not adoption measures.</p>
        </div>
      </div>
      <p class="callout">Do not add package-manager counts together as unique users. Homebrew, Scoop, and installers can ultimately fetch GitHub release assets, and GHCR counts image pulls rather than people.</p>
    </section>

	    <section id="about">
	      <div class="section-head">
	        <h2>Recommended Permanent Home</h2>
	        <p class="muted">Keep snapshots separate from source code</p>
      </div>
      <p>This repository is the durable home for ZeroClaw metrics. The collector runs from <code>scripts/build_dashboard.py</code>, writes immutable snapshots under <code>data/snapshots/</code>, refreshes <code>data/latest.json</code>, derives <code>data/daily.json</code> and <code>data/metrics.sqlite</code>, and publishes this static <code>index.html</code> through GitHub Pages. The main application repository should link here rather than storing metrics snapshots in product source.</p>
      <div>
        <span class="pill">Collector: scripts/metrics</span>
        <span class="pill">Snapshots: separate metrics store</span>
        <span class="pill">SQLite: data/metrics.sqlite</span>
        <span class="pill">Dashboard: GitHub Pages /metrics</span>
        <span class="pill">Docs link: maintainer docs</span>
      </div>
	    </section>

	    <section id="methodology">
	      <div class="section-head">
	        <h2>Methodology</h2>
	        <p class="muted">Investor-readable metric definitions and caveats</p>
	      </div>
	      {table(["Metric family", "Meaning", "Window", "Method"], methodology_rows)}
	      <p class="callout">This dashboard follows a snapshot-first model aligned with CHAOSS project-health reporting. Versioned normalized source records are preserved under <code>data/snapshots/</code>, and aggregate JSON, SQLite, and HTML views are regenerated from those records.</p>
	    </section>

	    <section id="sources">
      <div class="section-head">
        <h2>Source Status</h2>
        <p class="muted">Collector health for this snapshot</p>
      </div>
      {table(["Source", "Status"], status_rows)}
    </section>
  </main>
  <footer>
    <div class="footer-links">
      <a href="data/latest.json">Latest snapshot</a>
      <a href="data/daily.json">Daily history</a>
      <a href="data/metrics.sqlite">SQLite database</a>
      <a href="https://github.com/{html.escape(FULL_REPO)}">GitHub</a>
    </div>
    <p class="footer-note">Live platforms remain canonical. This dashboard is a point-in-time operational view.</p>
  </footer>
</body>
</html>
"""


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "generated_at": NOW.isoformat(),
        "repo": FULL_REPO,
        "collector": {
            "name": "scripts/build_dashboard.py",
            "github_api_version": GITHUB_API_VERSION,
            **collector_commits(),
            "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        },
        "github_repo": safe_collect("github_repo", collect_github_repo),
        "releases": safe_collect("releases", collect_releases),
        "ghcr": safe_collect("ghcr", collect_ghcr),
        "homebrew": safe_collect("homebrew", collect_homebrew),
        "aur": safe_collect("aur", collect_aur),
        "crates_io": safe_collect("crates_io", collect_crates),
        "scoop": safe_collect("scoop", collect_scoop),
        "public_inference_usage": safe_collect(
            "public_inference_usage", collect_public_inference_usage
        ),
        "notes": [
            "GHCR download counts are scraped from authenticated GitHub package HTML because REST objects omit those fields.",
            "GitHub release downloads are cumulative per asset; downloads/week is an average since release publication.",
            "install.sh is a bootstrap asset; default source installs clone and build the repo, so clone traffic is the better proxy for that path.",
            "Traffic endpoints expose only the last 14 days; observed clone history is built from stored daily rows, not a GitHub lifetime total.",
            "GitHub top referrers and popular paths are rolling-window Insights metrics and are snapshot daily.",
            "Scoop installs ultimately hit GitHub release assets, so avoid double-counting with release downloads.",
            "npm packages named zeroclaw/zerocode are unrelated and intentionally excluded.",
            "Public provider token counts describe attributed ecosystem usage, not a ZeroClaw Labs bill; spend is explicitly estimated from stored pricing assumptions.",
        ],
    }
    require_core_sources(snapshot)
    release_data = data_for(snapshot, "releases")
    snapshot["chaoss_health"] = safe_collect(
        "chaoss_health", lambda: collect_chaoss_health(release_data)
    )
    snapshot_text = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
    snapshot_name = NOW.isoformat(timespec="seconds").replace(":", "-").replace("+", "-") + ".json"
    (SNAPSHOT_DIR / snapshot_name).write_text(snapshot_text)
    LATEST_PATH.write_text(snapshot_text)
    daily = daily_metrics(load_snapshot_history())
    DAILY_PATH.write_text(json.dumps(daily, indent=2, sort_keys=True) + "\n")
    build_sqlite_database(daily)
    INDEX_PATH.write_text(render_dashboard(snapshot))
    print(INDEX_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
