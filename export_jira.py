
#!/usr/bin/env python3
"""
Export a Jira issue description and all comments to Markdown.

Usage:
  python export_jira.py
  python export_jira.py "https://is-takamol.atlassian.net/browse/IST-6819"
  python export_jira.py IST-6819
  python export_jira.py "https://is-takamol.atlassian.net/browse/IST-6819" -o ./exports

Environment variables:
  TAKAMOL_JIRA_EMAIL
  TAKAMOL_JIRA_API_TOKEN
  TAKAMOL_JIRA_BASE_URL (optional; defaults to https://is-takamol.atlassian.net)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse, urlencode
from urllib.request import Request, urlopen

USER_AGENT = "jira-issue-context-exporter/1.0"
PER_PAGE = 100
DEFAULT_JIRA_BASE_URL = "https://is-takamol.atlassian.net"


class JiraAPIError(RuntimeError):
  pass


def parse_issue_input(value: str, default_base_url: str) -> tuple[str, str]:
  value = value.strip()
  if not value:
    raise ValueError("Jira issue URL or key is required.")

  if "://" not in value:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", value):
      raise ValueError("Enter a Jira URL or issue key such as IST-6819.")
    return default_base_url.rstrip("/"), value.upper()

  parsed = urlparse(value)
  if parsed.scheme not in ("http", "https") or not parsed.netloc:
    raise ValueError("Jira URL must start with http:// or https://")

  match = re.search(r"/browse/([A-Za-z][A-Za-z0-9_]*-\d+)", parsed.path)
  if not match:
    raise ValueError(
      "Could not find issue key in URL. Expected "
      "https://your-site.atlassian.net/browse/PROJ-123"
    )

  return f"{parsed.scheme}://{parsed.netloc}", match.group(1).upper()


def render_table_cell(cell: dict) -> str:
  """Render a table cell and keep its content on one Markdown table row."""
  rendered = adf_to_markdown(cell.get("content") or [])
  rendered = rendered.strip()

  # Markdown tables require escaped pipe characters inside cells.
  rendered = rendered.replace("|", r"\|")

  # Convert line breaks and paragraphs to HTML breaks inside a cell.
  rendered = re.sub(r"\n\s*\n", "<br><br>", rendered)
  rendered = rendered.replace("\n", "<br>")

  return rendered


def render_table(node: dict) -> str:
  """Convert an ADF table into a Markdown table."""
  rows = []

  for row_node in node.get("content") or []:
    if row_node.get("type") != "tableRow":
      continue

    cells = []

    for cell_node in row_node.get("content") or []:
      if cell_node.get("type") not in ("tableCell", "tableHeader"):
        continue

      cells.append(render_table_cell(cell_node))

    if cells:
      rows.append(cells)

  if not rows:
    return ""

  column_count = max(len(row) for row in rows)

  # Normalize rows so every row has the same number of columns.
  normalized_rows = [
    row + [""] * (column_count - len(row))
    for row in rows
  ]

  # Use the first row as the Markdown header.
  header = normalized_rows[0]
  separator = ["---"] * column_count

  result = [
    "| " + " | ".join(header) + " |",
    "| " + " | ".join(separator) + " |",
    ]

  for row in normalized_rows[1:]:
    result.append("| " + " | ".join(row) + " |")

  return "\n".join(result) + "\n\n"


def adf_to_markdown(node) -> str:
  """Convert Jira Atlassian Document Format (ADF) to readable Markdown."""
  if node is None:
    return ""

  if isinstance(node, list):
    return "".join(adf_to_markdown(item) for item in node)

  if not isinstance(node, dict):
    return str(node)

  node_type = node.get("type")
  attrs = node.get("attrs") or {}
  content = node.get("content") or []

  if node_type == "text":
    value = str(node.get("text") or "")

    for mark in node.get("marks") or []:
      mark_type = mark.get("type")
      mark_attrs = mark.get("attrs") or {}

      if mark_type == "strong":
        value = f"**{value}**"
      elif mark_type == "em":
        value = f"*{value}*"
      elif mark_type == "code":
        value = f"`{value}`"
      elif mark_type == "strike":
        value = f"~~{value}~~"
      elif mark_type == "link" and mark_attrs.get("href"):
        value = f"[{value}]({mark_attrs['href']})"

    return value

  # Handle tables separately before recursively rendering their children.
  if node_type == "table":
    return render_table(node)

  rendered = adf_to_markdown(content)

  if node_type == "paragraph":
    return rendered.strip() + "\n\n"

  if node_type == "heading":
    level = max(1, min(int(attrs.get("level", 2)), 6))
    return f"{'#' * level} {rendered.strip()}\n\n"

  if node_type in ("bulletList", "orderedList"):
    return rendered

  if node_type == "listItem":
    return "- " + rendered.strip().replace("\n", "\n  ") + "\n"

  if node_type == "codeBlock":
    language = attrs.get("language") or ""
    return f"```{language}\n{rendered.strip()}\n```\n\n"

  if node_type == "hardBreak":
    return "\n"

  if node_type == "blockquote":
    return (
        "\n".join("> " + line for line in rendered.strip().splitlines())
        + "\n\n"
    )

  if node_type == "rule":
    return "\n---\n\n"

  return rendered


def plain_text(value) -> str:
  if value is None:
    return "—"

  if isinstance(value, dict):
    return adf_to_markdown(value).strip() or "—"

  return str(value).strip() or "—"


def sanitize_filename(title: str, max_length: int = 120) -> str:
  """Make a Jira issue summary safe for use in a file name."""
  cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title)
  cleaned = re.sub(r"[\x00-\x1f\x7f]", "", cleaned)
  cleaned = re.sub(r"\s+", "-", cleaned.strip())
  cleaned = re.sub(r"-{2,}", "-", cleaned).strip(" .-_")

  if not cleaned:
    return ""

  return cleaned[:max_length].rstrip(" .-_")


def build_output_filename(issue_key: str, summary: str | None) -> str:
  raw_title = "" if summary is None else plain_text(summary)

  if raw_title == "—":
    raw_title = ""

  slug = sanitize_filename(raw_title)

  if not slug:
    return f"{issue_key}.md"

  return f"{issue_key}-{slug}.md"


def user_name(user) -> str:
  if not isinstance(user, dict):
    return "Unknown user"

  return (
      user.get("displayName")
      or user.get("emailAddress")
      or user.get("accountId")
      or "Unknown user"
  )


class JiraClient:
  def __init__(self, base_url: str, email: str, api_token: str):
    self.base_url = base_url.rstrip("/")

    credentials = f"{email}:{api_token}".encode("utf-8")
    encoded = base64.b64encode(credentials).decode("ascii")

    self.authorization = f"Basic {encoded}"

  def get_json(self, path: str, params: dict | None = None) -> dict:
    url = f"{self.base_url}{path}"

    if params:
      url += "?" + urlencode(params)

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
        with urlopen(request, timeout=60) as response:
          return json.loads(response.read().decode("utf-8"))

      except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")

        if (exc.code == 429 or 500 <= exc.code < 600) and attempt < 3:
          time.sleep(2 ** attempt)
          continue

        if exc.code in (401, 403):
          hint = " Check Jira email/API token and issue permissions."
        elif exc.code == 404:
          hint = " Check the issue key and whether your account can access it."
        else:
          hint = ""

        raise JiraAPIError(
          f"Jira API returned HTTP {exc.code}.{hint}\n{detail[:1500]}"
        ) from exc

      except (URLError, TimeoutError) as exc:
        if attempt < 3:
          time.sleep(2 ** attempt)
          continue

        raise JiraAPIError(f"Could not connect to Jira: {exc}") from exc

      except json.JSONDecodeError as exc:
        raise JiraAPIError("Jira returned an invalid JSON response.") from exc

    raise JiraAPIError("Jira request failed after retries.")

  def get_issue(self, issue_key: str) -> dict:
    return self.get_json(
      f"/rest/api/3/issue/{quote(issue_key, safe='')}",
      {
        "fields": (
          "summary,description,issuetype,status,assignee,"
          "reporter,created,updated,priority"
        )
      },
    )

  def get_all_comments(self, issue_key: str) -> list[dict]:
    comments = []
    start_at = 0

    while True:
      payload = self.get_json(
        f"/rest/api/3/issue/{quote(issue_key, safe='')}/comment",
        {
          "startAt": start_at,
          "maxResults": PER_PAGE,
          "orderBy": "created",
        },
      )

      batch = payload.get("comments") or []
      comments.extend(batch)

      total = payload.get("total")
      start_at += len(batch)

      if not batch or (total is not None and start_at >= total):
        break

      if total is None and len(batch) < PER_PAGE:
        break

    comments.sort(key=lambda item: item.get("created") or "")

    return comments


def render_issue(
    issue_payload: dict,
    comments: list[dict],
    base_url: str,
    issue_key: str,
) -> str:
  fields = issue_payload.get("fields") or {}
  issue_url = f"{base_url.rstrip('/')}/browse/{issue_key}"

  lines = [
    f"# {issue_key} — {plain_text(fields.get('summary'))}",
    "",
    f"**Jira:** {issue_url}",
    f"**Type:** {plain_text((fields.get('issuetype') or {}).get('name'))}",
    f"**Status:** {plain_text((fields.get('status') or {}).get('name'))}",
    f"**Priority:** {plain_text((fields.get('priority') or {}).get('name'))}",
    f"**Reporter:** {plain_text(user_name(fields.get('reporter')) if fields.get('reporter') else None)}",
    f"**Assignee:** {plain_text(user_name(fields.get('assignee')) if fields.get('assignee') else None)}",
    f"**Created:** {plain_text(fields.get('created'))}",
    f"**Updated:** {plain_text(fields.get('updated'))}",
    "",
    "---",
    "",
    "## Description",
    "",
    plain_text(fields.get("description")),
    "",
    "---",
    "",
    f"## Comments ({len(comments)})",
    "",
  ]

  if not comments:
    lines.extend(["Комментарии отсутствуют.", ""])

  else:
    for index, comment in enumerate(comments, 1):
      author = user_name(comment.get("author"))
      created = comment.get("created") or "Date unknown"
      updated = comment.get("updated")

      lines.extend([
        f"### Comment {index} — {author}",
        "",
        f"- **Created:** {created}",
      ])

      if updated and updated != created:
        lines.append(f"- **Updated:** {updated}")

      lines.extend([
        "",
        plain_text(comment.get("body")),
        "",
        "---",
        "",
      ])

  return "\n".join(lines).rstrip() + "\n"


def main() -> int:
  parser = argparse.ArgumentParser(
    description="Export a Jira issue description and all comments to Markdown."
  )

  parser.add_argument(
    "issue",
    nargs="?",
    help="Jira URL or issue key, e.g. https://.../browse/IST-6819 or IST-6819",
  )

  parser.add_argument(
    "-o",
    "--output",
    default=".",
    help="Output directory (default: current directory)",
  )

  args = parser.parse_args()

  email = os.environ.get("TAKAMOL_JIRA_EMAIL")
  api_token = os.environ.get("TAKAMOL_JIRA_API_TOKEN")

  if not email or not api_token:
    print(
      "ERROR: Set TAKAMOL_JIRA_EMAIL and TAKAMOL_JIRA_API_TOKEN environment variables.",
      file=sys.stderr,
    )
    return 2

  issue_input = args.issue

  if not issue_input:
    try:
      issue_input = input("Enter Jira issue URL or key: ").strip()
    except (EOFError, KeyboardInterrupt):
      print("\nCancelled.")
      return 2

  try:
    default_base = os.environ.get(
      "TAKAMOL_JIRA_BASE_URL",
      DEFAULT_JIRA_BASE_URL,
    )

    base_url, issue_key = parse_issue_input(issue_input, default_base)
    client = JiraClient(base_url, email, api_token)

    print(f"Downloading Jira issue {issue_key} ...")
    issue = client.get_issue(issue_key)

    print("Downloading all comments ...")
    comments = client.get_all_comments(issue_key)

    fields = issue.get("fields") or {}
    filename = build_output_filename(issue_key, fields.get("summary"))

    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    output_file = output_dir / filename

    output_file.write_text(
      render_issue(issue, comments, base_url, issue_key),
      encoding="utf-8",
    )

    print("\nExport completed.")
    print(f"File: {output_file}")
    print(f"Issue: {issue_key}")
    print(f"Comments: {len(comments)}")

    return 0

  except (ValueError, JiraAPIError) as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
