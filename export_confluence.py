#!/usr/bin/env python3
"""
Export a Confluence Cloud page and its comments to Markdown.

Usage:
  python export_confluence.py
  python export_confluence.py "https://is-takamol.atlassian.net/wiki/spaces/IP1/pages/4342382605/ADR-26..."
  python export_confluence.py 4342382605

Environment variables:
  TAKAMOL_JIRA_EMAIL
  TAKAMOL_JIRA_API_TOKEN
  TAKAMOL_CONFLUENCE_BASE_URL (optional; defaults to https://is-takamol.atlassian.net)

The Jira email/API token are also used for Confluence Cloud Basic authentication.
Uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

USER_AGENT = "confluence-page-context-exporter/1.1"
REQUEST_TIMEOUT = 20
MAX_PAGES = 500
MAX_COMMENT_DEPTH = 20
DEFAULT_BASE_URL = "https://is-takamol.atlassian.net"
PAGE_ID_RE = re.compile(r"/pages/(\d+)(?:/|$)", re.IGNORECASE)


class ConfluenceAPIError(RuntimeError):
    pass


def parse_page_input(value: str, default_base_url: str) -> tuple[str, str]:
    value = value.strip()
    if not value:
        raise ValueError("Confluence page URL or page ID is required.")

    if value.isdigit():
        return default_base_url.rstrip("/"), value

    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Enter a full Confluence URL or a numeric page ID.")

    match = PAGE_ID_RE.search(parsed.path)
    if not match:
        raise ValueError(
            "Could not find a Confluence page ID in the URL. "
            "Expected a URL containing /pages/123456789/..."
        )

    # Confluence Cloud REST API is hosted below /wiki on the site.
    return f"{parsed.scheme}://{parsed.netloc}", match.group(1)


class StorageToText(HTMLParser):
    """Convert Confluence storage XHTML into readable Markdown."""

    BLOCK_TAGS = {
        "p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6",
        "ul", "ol", "li", "table", "tr", "blockquote", "pre",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.list_stack: list[dict] = []
        self.in_pre = False
        self.link_stack: list[str] = []
        self.inline_tags: list[str] = []
        self.in_list_item = 0
        self.table_stack: list[dict] = []
        self.current_table = None
        self.current_row = None
        self.in_table_cell = False

    def _newline(self, count: int = 1):
        current = "".join(self.parts)
        trailing = len(current) - len(current.rstrip("\n"))
        self.parts.append("\n" * max(0, count - trailing))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)

        if tag == "table":
            self._newline(2)
            self.table_stack.append({"outer_parts": self.parts, "rows": []})
            self.current_table = self.table_stack[-1]
            self.parts = []
        elif tag == "tr" and self.current_table is not None:
            self.current_row = []
        elif tag in {"td", "th"} and self.current_table is not None:
            self.parts = []
            self.in_table_cell = True
        elif tag in {"ul", "ol"}:
            self._newline(1)
            self.list_stack.append({"type": tag, "count": 0})
        elif tag == "li":
            self._newline(1)
            self.in_list_item += 1
            if self.list_stack:
                current = self.list_stack[-1]
                current["count"] += 1
                prefix = (
                    f"{current['count']}. "
                    if current["type"] == "ol"
                    else "- "
                )
            else:
                prefix = "- "
            self.parts.append(prefix)
        elif tag in {"p", "div", "section", "article"}:
            # A paragraph inside a list item must not push the marker onto
            # a separate line ("-" followed by the actual text).
            if self.in_list_item:
                if self.parts and not self.parts[-1].endswith((" ", "\n")):
                    self.parts.append(" ")
            else:
                self._newline(2)
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._newline(2)
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag == "br":
            self._newline(1)
        elif tag == "a":
            href = attrs.get("href", "")
            self.link_stack.append(href)
            self.parts.append("[")
        elif tag in {"strong", "b"}:
            self.parts.append("**")
            self.inline_tags.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
            self.inline_tags.append("*")
        elif tag == "code":
            self.parts.append("`")
            self.inline_tags.append("`")
        elif tag == "pre":
            self._newline(2)
            self.parts.append("```\n")
            self.in_pre = True
        elif tag == "blockquote":
            self._newline(2)
            self.parts.append("> ")

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.current_table is not None:
            cell = "".join(self.parts).strip()
            cell = re.sub(r"\s*\n\s*", "<br>", cell)
            cell = cell.replace("|", r"\|")
            if self.current_row is not None:
                self.current_row.append(cell)
            self.parts = []
            self.in_table_cell = False
        elif tag == "tr" and self.current_table is not None:
            if self.current_row:
                self.current_table["rows"].append(self.current_row)
            self.current_row = None
        elif tag == "table" and self.table_stack:
            table = self.table_stack.pop()
            rows = table["rows"]
            outer_parts = table["outer_parts"]
            if rows:
                width = max(map(len, rows))
                rows = [row + [""] * (width - len(row)) for row in rows]
                outer_parts.append("| " + " | ".join(rows[0]) + " |\n")
                outer_parts.append("| " + " | ".join(["---"] * width) + " |\n")
                for row in rows[1:]:
                    outer_parts.append("| " + " | ".join(row) + " |\n")
                outer_parts.append("\n")
            self.parts = outer_parts
            self.current_table = self.table_stack[-1] if self.table_stack else None
        elif tag == "a":
            href = self.link_stack.pop() if self.link_stack else ""
            self.parts.append(f"]({href})" if href else "]")
        elif tag in {"strong", "b", "em", "i", "code"}:
            marker = {"strong": "**", "b": "**", "em": "*", "i": "*", "code": "`"}[tag]
            if self.inline_tags:
                self.inline_tags.pop()
            self.parts.append(marker)
        elif tag == "pre":
            self.parts.append("\n```\n")
            self.in_pre = False
            self._newline(2)
        elif tag == "li":
            self.in_list_item = max(0, self.in_list_item - 1)
            self._newline(1)
        elif tag in {"ul", "ol"}:
            if self.list_stack:
                self.list_stack.pop()
            self._newline(1)
        elif tag in {"p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}:
            self._newline(2 if not self.in_list_item else 1)
        elif tag == "tr":
            self._newline(1)

    def handle_data(self, data):
        value = data if self.in_pre else re.sub(r"\s+", " ", data)
        if not value:
            return

        # Avoid introducing spaces immediately after an opening block/marker.
        if self.parts and self.parts[-1].endswith("\n") and value.startswith(" "):
            value = value.lstrip()
        self.parts.append(value)

    def get_text(self) -> str:
        text = "".join(self.parts)
        text = html.unescape(text).replace("\xa0", " ")
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", text)

        # Repair malformed list markers from nested Confluence paragraph tags.
        text = re.sub(r"(?m)^[ \t]*([-*])[ \t]*\n[ \t]*(?=\S)", r"\1 ", text)
        text = re.sub(r"(?m)^([0-9]+)\.[ \t]*\n[ \t]*(?=\S)", r"\1. ", text)

        # Remove empty list markers and excessive blank lines.
        text = re.sub(r"(?m)^[ \t]*[-*][ \t]*$", "", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def storage_to_text(value) -> str:
    if not value:
        return "—"
    parser = StorageToText()
    try:
        parser.feed(str(value))
        result = parser.get_text()
        return result or "—"
    except Exception:
        # Keep the original storage body rather than silently dropping content.
        return str(value)


class ConfluenceClient:
    def __init__(self, base_url: str, email: str, api_token: str):
        self.api_root = base_url.rstrip("/") + "/wiki/api/v2"
        credentials = f"{email}:{api_token}".encode("utf-8")
        self.authorization = "Basic " + base64.b64encode(credentials).decode("ascii")

    def get_json(self, url_or_path: str) -> dict:
        if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
            url = url_or_path
        elif url_or_path.startswith("/wiki/"):
            origin = self.api_root.split("/wiki/api/v2", 1)[0]
            url = origin + url_or_path
        else:
            url = self.api_root + "/" + url_or_path.lstrip("/")

        request = Request(
            url,
            headers={
                "Authorization": self.authorization,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )

        for attempt in range(4):
            try:
                with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                    return json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if (exc.code == 429 or 500 <= exc.code < 600) and attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                hint = ""
                if exc.code in (401, 403):
                    hint = " Check the Atlassian email/API token and page permissions."
                elif exc.code == 404:
                    hint = " Check the page ID and whether your account can access it."
                raise ConfluenceAPIError(
                    f"Confluence API returned HTTP {exc.code}.{hint}\n{detail[:1500]}"
                ) from exc
            except (URLError, TimeoutError) as exc:
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise ConfluenceAPIError(f"Could not connect to Confluence: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise ConfluenceAPIError("Confluence returned an invalid JSON response.") from exc

        raise ConfluenceAPIError("Confluence request failed after retries.")

    def get_page(self, page_id: str) -> dict:
        return self.get_json(f"pages/{page_id}?body-format=storage")

    def get_all_comments(self, page_id: str, comment_type: str) -> list[dict]:
        """Get root comments and replies, with visible progress and loop protection."""
        print(f"  Requesting root {comment_type} ...", flush=True)
        roots_url = (
            f"{self.api_root}/pages/{page_id}/{comment_type}"
            "?limit=100&body-format=storage"
        )
        roots = self._get_paginated_results(roots_url, label=f"{comment_type} roots")
        print(f"  Found {len(roots)} root {comment_type}.", flush=True)

        seen_ids: set[str] = set()
        request_count = 0

        def attach_replies(comment: dict, depth: int = 0) -> dict:
            nonlocal request_count
            comment = dict(comment)
            comment["_children"] = []

            comment_id = str(comment.get("id") or "")
            if not comment_id or comment_id in seen_ids or depth >= MAX_COMMENT_DEPTH:
                return comment
            seen_ids.add(comment_id)

            endpoint_type = "footer-comments" if comment_type == "footer-comments" else "inline-comments"
            children_url = (
                f"{self.api_root}/{endpoint_type}/{comment_id}/children"
                "?limit=100&body-format=storage"
            )
            request_count += 1
            print(
                f"  Loading replies {request_count} for {comment_type} "
                f"(comment {comment_id}, depth {depth + 1}) ...",
                flush=True,
            )
            children = self._get_paginated_results(
                children_url, label=f"{comment_type} replies for {comment_id}"
            )
            comment["_children"] = [
                attach_replies(child, depth + 1)
                for child in children
                if str(child.get("id") or "") not in seen_ids
            ]
            return comment

        result = [attach_replies(comment) for comment in roots]
        print(f"  Finished {comment_type}: {request_count} reply requests.", flush=True)
        return result

    def _get_paginated_results(self, first_url: str, label: str = "results") -> list[dict]:
        items: list[dict] = []
        next_url = first_url
        visited_urls: set[str] = set()
        page_number = 0

        while next_url:
            if next_url in visited_urls:
                raise ConfluenceAPIError(
                    f"Pagination loop detected while loading {label}; "
                    "the API returned the same next URL more than once."
                )
            visited_urls.add(next_url)
            page_number += 1
            if page_number > MAX_PAGES:
                raise ConfluenceAPIError(
                    f"Stopped loading {label}: exceeded the safety limit of {MAX_PAGES} pages."
                )

            print(f"    {label}: fetching API page {page_number} ...", flush=True)
            payload = self.get_json(next_url)
            batch = payload.get("results") or []
            items.extend(batch)
            print(
                f"    {label}: received {len(batch)} items "
                f"(total {len(items)}).",
                flush=True,
            )

            next_link = (payload.get("_links") or {}).get("next")
            if next_link:
                if next_link.startswith("http://") or next_link.startswith("https://"):
                    next_url = next_link
                else:
                    origin = self.api_root.split("/wiki/api/v2", 1)[0]
                    next_url = (
                        origin + next_link
                        if next_link.startswith("/")
                        else self.api_root + "/" + next_link
                    )
            else:
                next_url = None

        return items


def comment_body(comment: dict) -> str:
    body = comment.get("body") or {}
    if isinstance(body, dict):
        storage = body.get("storage") or {}
        if storage.get("value") is not None:
            return storage_to_text(storage.get("value"))
        # Some API responses expose a different body representation.
        if body.get("value") is not None:
            return storage_to_text(body.get("value"))
        if body.get("atlas_doc_format"):
            return json.dumps(body["atlas_doc_format"], ensure_ascii=False, indent=2)
    return storage_to_text(body) if body else "—"


def comment_author(comment: dict) -> str:
    version = comment.get("version") or {}
    return (
        comment.get("author", {}).get("displayName")
        or comment.get("owner", {}).get("displayName")
        or comment.get("ownerId")
        or version.get("authorId")
        or "Unknown user (author ID not provided)"
    )


def sanitize_filename(title: str, max_length: int = 120) -> str:
    """Make a Confluence page title safe for use in a file name."""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title)
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", cleaned)
    cleaned = re.sub(r"\s+", "-", cleaned.strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(" .-_")
    return cleaned[:max_length].rstrip(" .-_")


def build_output_filename(title: str | None) -> str:
    slug = sanitize_filename(title or "")
    return f"{slug}.md" if slug else "confluence-page.md"


def render_page(page: dict, footer_comments: list[dict], inline_comments: list[dict],
                base_url: str, page_id: str) -> str:
    title = page.get("title") or f"Confluence page {page_id}"
    webui = (page.get("_links") or {}).get("webui")
    page_url = base_url.rstrip("/") + (webui if webui else f"/wiki/pages/viewpage.action?pageId={page_id}")

    body = page.get("body") or {}
    storage = body.get("storage") or {}
    page_text = storage_to_text(storage.get("value"))

    lines = [
        f"# {title}", "",
        f"**Confluence:** {page_url}",
        f"**Page ID:** {page_id}",
        f"**Status:** {page.get('status') or '—'}",
        f"**Version:** {(page.get('version') or {}).get('number', '—')}",
        f"**Last updated:** {(page.get('version') or {}).get('createdAt', '—')}",
        "", "---", "", "## Page content", "", page_text,
        "", "---", "",
    ]

    def append_comment_tree(comment: dict, index: str, depth: int = 0):
        author = comment_author(comment)
        version = comment.get("version") or {}
        created = version.get("createdAt") or comment.get("createdAt") or "Date unknown"
        indent = "  " * depth
        lines.append(f"{indent}### {index}. {author}")
        lines.append(f"{indent}- **Created:** {created}")
        if comment.get("status"):
            lines.append(f"{indent}- **Status:** {comment['status']}")
        lines.extend(["", indent + comment_body(comment), ""])
        for child_index, child in enumerate(comment.get("_children") or [], 1):
            append_comment_tree(child, f"{index}.{child_index}", depth + 1)

    def append_section(title: str, comments: list[dict]):
        lines.append(f"## {title} ({len(comments)} root comments)")
        lines.append("")
        if not comments:
            lines.extend(["Комментарии не найдены.", ""])
            return
        comments.sort(key=lambda c: (c.get("version") or {}).get("createdAt") or "")
        for index, comment in enumerate(comments, 1):
            append_comment_tree(comment, str(index))
            lines.extend(["---", ""])

    append_section("Page comments / footer comments", footer_comments)
    append_section("Inline comments", inline_comments)
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export a Confluence page and its footer/inline comments to Markdown."
    )
    parser.add_argument("page", nargs="?", help="Confluence page URL or numeric page ID")
    parser.add_argument("-o", "--output", default=".", help="Output directory (default: current directory)")
    args = parser.parse_args()

    email = os.environ.get("TAKAMOL_JIRA_EMAIL")
    api_token = os.environ.get("TAKAMOL_JIRA_API_TOKEN")
    if not email or not api_token:
        print(
            "ERROR: Set TAKAMOL_JIRA_EMAIL and TAKAMOL_JIRA_API_TOKEN environment variables.",
            file=sys.stderr,
        )
        return 2

    page_input = args.page
    if not page_input:
        try:
            page_input = input("Enter Confluence page URL or ID: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 2

    try:
        default_base = os.environ.get("TAKAMOL_CONFLUENCE_BASE_URL", DEFAULT_BASE_URL)
        base_url, page_id = parse_page_input(page_input, default_base)
        client = ConfluenceClient(base_url, email, api_token)

        print(f"Downloading Confluence page {page_id} ...", flush=True)
        page = client.get_page(page_id)

        footer_comments = []
        inline_comments = []
        warnings = []

        print("Downloading footer comments ...", flush=True)
        try:
            footer_comments = client.get_all_comments(page_id, "footer-comments")
        except ConfluenceAPIError as exc:
            warnings.append(f"Could not retrieve footer comments: {exc}")

        print("Downloading inline comments ...", flush=True)
        try:
            inline_comments = client.get_all_comments(page_id, "inline-comments")
        except ConfluenceAPIError as exc:
            warnings.append(f"Could not retrieve inline comments: {exc}")

        output_dir = Path(args.output).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / build_output_filename(page.get("title"))

        content = render_page(page, footer_comments, inline_comments, base_url, page_id)
        if warnings:
            content += "\n## Export warnings\n\n" + "\n\n".join(warnings) + "\n"
        output_file.write_text(content, encoding="utf-8")

        print("\nExport completed.")
        print(f"File: {output_file}")
        print(f"Page: {page.get('title') or page_id}")
        def count_tree(items):
            return sum(1 + count_tree(item.get("_children") or []) for item in items)

        print(f"Footer comments (including replies): {count_tree(footer_comments)}")
        print(f"Inline comments (including replies): {count_tree(inline_comments)}")
        if warnings:
            print("WARNING: Some comment types could not be retrieved; see the Markdown file.")
        return 0

    except (ValueError, ConfluenceAPIError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
