#!/usr/bin/env python3
"""
Export a GitLab Merge Request for AI review.

Usage:
  python export_mr_v7.py "https://gitlab-host/group/project/-/merge_requests/123"

Requires:
  - Python 3.9+
  - TAKAMOL_JIRA_EMAIL and TAKAMOL_JIRA_API_TOKEN for Jira Cloud
  - TAKAMOL_GITLAB_TOKEN environment variable with read_api scope
Uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen


USER_AGENT = "gitlab-mr-ai-exporter/2.0"
PER_PAGE = 100


class GitLabAPIError(RuntimeError):
    pass


def parse_mr_url(value: str) -> tuple[str, str, int]:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Pass a full GitLab MR URL, including https://")

    match = re.match(r"^(?P<project>.+)/-/merge_requests/(?P<iid>\d+)(?:/.*)?$", parsed.path.strip("/"))
    if not match:
        raise ValueError(
            "URL format not recognized. Expected "
            "https://gitlab-host/group/project/-/merge_requests/123"
        )

    project_path = match.group("project")
    iid = int(match.group("iid"))
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    return base_url, project_path, iid


class GitLabClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, path: str, accept: str = "application/json"):
        url = f"{self.base_url}/api/v4/{path.lstrip('/')}"
        req = Request(
            url,
            headers={
                "PRIVATE-TOKEN": self.token,
                "Accept": accept,
                "User-Agent": USER_AGENT,
            },
        )
        for attempt in range(4):
            try:
                with urlopen(req, timeout=90) as response:
                    body = response.read()
                    content_type = response.headers.get("Content-Type", "")
                    if accept == "application/json":
                        try:
                            return json.loads(body.decode("utf-8")), response.headers
                        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                            raise GitLabAPIError(
                                f"Expected JSON from {url}, but GitLab returned "
                                f"Content-Type={content_type!r}"
                            ) from exc
                    return body, response.headers
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 or 500 <= exc.code < 600:
                    if attempt < 3:
                        time.sleep(2 ** attempt)
                        continue
                raise GitLabAPIError(
                    f"GitLab API returned HTTP {exc.code} for {url}\n{detail[:1200]}"
                ) from exc
            except (URLError, TimeoutError) as exc:
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise GitLabAPIError(f"Could not connect to GitLab: {exc}") from exc
        raise GitLabAPIError("Request failed after retries")

    def get_json(self, path: str):
        data, _ = self.request(path, "application/json")
        return data

    def get_paginated(self, path: str):
        all_items = []
        page = 1
        while True:
            separator = "&" if "?" in path else "?"
            data, headers = self.request(
                f"{path}{separator}per_page={PER_PAGE}&page={page}",
                "application/json",
            )
            if not isinstance(data, list):
                raise GitLabAPIError(f"Expected a JSON array from {path}")
            all_items.extend(data)

            next_page = headers.get("X-Next-Page")
            if next_page:
                page = int(next_page)
            elif len(data) == PER_PAGE:
                # Fallback for GitLab-compatible servers that omit pagination headers.
                page += 1
            else:
                break
            if not data:
                break
        return all_items


def json_dump(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def md_text(value) -> str:
    if value is None or value == "":
        return "—"
    return str(value).replace("\r\n", "\n")


def user_label(user) -> str:
    if not isinstance(user, dict):
        return "Unknown user"
    name = user.get("name") or user.get("username") or "Unknown user"
    username = user.get("username")
    return f"{name} (@{username})" if username and username != name else name


def is_sonar_or_bot_note(note: dict) -> bool:
    """Exclude SonarQube reports and GitLab automation from review context."""
    author = note.get("author") or {}
    username = str(author.get("username") or "").lower()
    name = str(author.get("name") or "").lower()
    body = str(note.get("body") or "").lower()

    if username in {"gitops.operator", "sonarqube"}:
        return True
    if "sonarqube code analysis" in body or "see analysis details on sonarqube" in body:
        return True
    if name in {"gitops operator", "sonarqube"}:
        return True
    return False


WORKLOG_PROMPT = (
    "Написать worklog по проделанной мной работе. "
    "Если есть мои комментарии (я d.simonchyk) обязательно упомянуть об моих комментариях от моего имени!"
    "\n- Не использовать cite в качестве ссылок."
    "\n- Не используй слово worklog, всё должно выглядеть как описание работы от моего имени."
    "\n- Выведи в блок кода plaintext."
    "\n- Язык английский."
)


def render_mr_header(mr: dict) -> str:
    return "\n".join([
        "# Инструкция для AI",
        "",
        WORKLOG_PROMPT,
        "",
        "---",
        "",
        f"# MR !{mr.get('iid')} — {md_text(mr.get('title'))}",
        "",
        "## Description",
        "",
        md_text(mr.get("description")),
        "",
    ])


def render_position(position: dict | None) -> list[str]:
    if not isinstance(position, dict):
        return ["- **Расположение:** комментарий к MR (без привязки к строке кода)"]
    path = position.get("new_path") or position.get("old_path")
    old_path = position.get("old_path")
    new_path = position.get("new_path")
    old_line = position.get("old_line")
    new_line = position.get("new_line")
    lines = []
    if path:
        lines.append(f"- **Файл:** `{path}`")
    if old_path and new_path and old_path != new_path:
        lines.append(f"- **Путь до изменения:** `{old_path}`")
        lines.append(f"- **Путь после изменения:** `{new_path}`")
    if new_line is not None:
        lines.append(f"- **Строка:** {new_line} (после изменения)")
    elif old_line is not None:
        lines.append(f"- **Строка:** {old_line} (до изменения)")
    else:
        lines.append("- **Строка:** GitLab не предоставил номер строки")
    line_range = position.get("line_range")
    if isinstance(line_range, dict):
        start = line_range.get("start") or {}
        end = line_range.get("end") or {}
        start_line = start.get("new_line") or start.get("old_line")
        end_line = end.get("new_line") or end.get("old_line")
        if start_line is not None or end_line is not None:
            lines.append(f"- **Диапазон:** {start_line or '?'}–{end_line or '?'}")
    return lines


def render_note(note: dict, number: int | None = None) -> list[str]:
    author = user_label(note.get("author"))
    created = md_text(note.get("created_at"))
    heading = f"### {author} — {created}"
    if number is not None:
        heading = f"### Комментарий {number}: {author} — {created}"
    lines = [
        heading,
        "",
        f"- **Note ID:** `{note.get('id', 'unknown')}`",
        "",
        md_text(note.get("body")),
        "",
    ]
    return lines


def render_review_comments(discussions: list[dict], notes: list[dict]) -> str:
    lines = ["## Комментарии и обсуждения ревью", ""]
    seen_note_ids = set()
    thread_number = 0

    for discussion in discussions:
        thread_notes = [
            n for n in (discussion.get("notes") or [])
            if not n.get("system", False)
            and not is_sonar_or_bot_note(n)
            and (n.get("body") or "").strip()
        ]
        if not thread_notes:
            continue

        thread_number += 1
        position = next(
            (n.get("position") for n in thread_notes if n.get("position")),
            None,
        )
        lines.extend([
            f"### Обсуждение {thread_number}",
            "",
            f"- **Discussion ID:** `{discussion.get('id', 'unknown')}`",
            f"- **Статус:** {'решено' if discussion.get('resolved') else 'не решено'}",
            f"- **Можно разрешить:** {'да' if discussion.get('resolvable') else 'нет'}",
        ])
        lines.extend(render_position(position))
        lines.append("")
        lines.append("**Сообщения в обсуждении (в хронологическом порядке):**")
        lines.append("")

        for message_index, note in enumerate(thread_notes):
            seen_note_ids.add(str(note.get("id")))
            label = "Начальный комментарий" if message_index == 0 else f"Ответ {message_index}"
            lines.extend([
                f"#### {label} — {user_label(note.get('author'))} — {md_text(note.get('created_at'))}",
                "",
                f"- **Note ID:** `{note.get('id', 'unknown')}`",
                "",
                md_text(note.get("body")),
                "",
            ])
        lines.extend(["---", ""])

    # Include standalone human-authored MR notes not already represented in a thread.
    standalone = [
        n for n in notes
        if not n.get("system", False)
        and not is_sonar_or_bot_note(n)
        and (n.get("body") or "").strip()
        and str(n.get("id")) not in seen_note_ids
    ]
    if standalone:
        lines.extend([
            "### Отдельные комментарии к MR",
            "",
            "Эти комментарии не входят в отдельную ветку обсуждения.",
            "",
        ])
        for index, note in enumerate(standalone, 1):
            lines.extend(render_position(note.get("position")))
            lines.append("")
            lines.extend(render_note(note, index))
            lines.extend(["---", ""])

    if thread_number == 0 and not standalone:
        lines.append("Комментарии и обсуждения ревью не найдены.")
        lines.append("")
    return "\n".join(lines)



def parse_jira_url(value: str) -> tuple[str, str]:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Jira URL must be a full https:// URL")
    match = re.search(r"/browse/([A-Za-z][A-Za-z0-9_]*-\d+)", parsed.path)
    if not match:
        raise ValueError("Jira URL must look like https://your-site.atlassian.net/browse/PROJ-123")
    return f"{parsed.scheme}://{parsed.netloc}", match.group(1)


def adf_to_text(node) -> str:
    """Convert Jira's Atlassian Document Format description into readable Markdown-like text."""
    if node is None:
        return ""
    if isinstance(node, list):
        return "".join(adf_to_text(item) for item in node)
    if not isinstance(node, dict):
        return str(node)

    node_type = node.get("type")
    content = node.get("content") or []

    if node_type == "text":
        value = str(node.get("text") or "")
        for mark in node.get("marks") or []:
            mark_type = mark.get("type")
            if mark_type == "strong":
                value = f"**{value}**"
            elif mark_type == "em":
                value = f"*{value}*"
            elif mark_type == "code":
                value = f"`{value}`"
            elif mark_type == "link":
                href = (mark.get("attrs") or {}).get("href")
                if href:
                    value = f"[{value}]({href})"
        return value

    rendered = adf_to_text(content)

    if node_type in {"paragraph", "heading"}:
        if node_type == "heading":
            level = (node.get("attrs") or {}).get("level", 2)
            return f"{'#' * max(1, min(int(level), 6))} {rendered.strip()}\n\n"
        return rendered.strip() + "\n\n"
    if node_type == "bulletList":
        return rendered
    if node_type == "orderedList":
        return rendered
    if node_type == "listItem":
        return "- " + rendered.strip() + "\n"
    if node_type == "codeBlock":
        language = (node.get("attrs") or {}).get("language") or ""
        return f"```{language}\n{rendered.strip()}\n```\n\n"
    if node_type == "hardBreak":
        return "\n"
    if node_type == "blockquote":
        return "\n".join("> " + line for line in rendered.strip().splitlines()) + "\n\n"
    return rendered


class JiraClient:
    def __init__(self, base_url: str, email: str, api_token: str):
        self.base_url = base_url.rstrip("/")
        credentials = f"{email}:{api_token}".encode("utf-8")
        encoded = base64.b64encode(credentials).decode("ascii")
        self.authorization = f"Basic {encoded}"

    def get_issue(self, issue_key: str) -> dict:
        url = f"{self.base_url}/rest/api/3/issue/{quote(issue_key, safe='')}"
        req = Request(
            url,
            headers={
                "Authorization": self.authorization,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urlopen(req, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise GitLabAPIError(
                f"Jira API returned HTTP {exc.code} for {url}\n{detail[:1000]}"
            ) from exc
        except (URLError, TimeoutError) as exc:
            raise GitLabAPIError(f"Could not connect to Jira: {exc}") from exc

        fields = payload.get("fields") or {}
        return {
            "key": payload.get("key") or issue_key,
            "url": f"{self.base_url}/browse/{payload.get('key') or issue_key}",
            "summary": fields.get("summary"),
            "issue_type": (fields.get("issuetype") or {}).get("name"),
            "status": (fields.get("status") or {}).get("name"),
            "description": adf_to_text(fields.get("description")).strip(),
        }


    def get_remote_links(self, issue_key: str) -> list[dict]:
        url = f"{self.base_url}/rest/api/3/issue/{quote(issue_key, safe='')}/remotelink"
        req = Request(url, headers={
            "Authorization": self.authorization,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            with urlopen(req, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return payload if isinstance(payload, list) else []
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise GitLabAPIError(
                f"Could not read Jira remote links (HTTP {exc.code}): {detail[:500]}"
            ) from exc
        except (URLError, TimeoutError) as exc:
            raise GitLabAPIError(f"Could not connect to Jira remote links: {exc}") from exc


def find_gitlab_mr_url(issue: dict, remote_links: list[dict]) -> str:
    candidates = set()
    for link in remote_links:
        obj = link.get("object") or {}
        for value in (obj.get("url"), link.get("url")):
            if value and "/-/merge_requests/" in value:
                candidates.add(value)

    description = issue.get("description") or ""
    candidates.update(re.findall(
        r"https?://[^\s)\]<>]+/-/merge_requests/\d+(?:/[^\s)\]<>]*)?",
        description,
    ))
    candidates = {url.rstrip(".,;:") for url in candidates}

    if not candidates:
        raise GitLabAPIError(
            "Jira issue was loaded, but no GitLab MR URL was found. "
            "Add the MR as a Jira remote link or paste its URL into the Jira description."
        )
    if len(candidates) > 1:
        raise GitLabAPIError(
            "Several GitLab MRs are linked to this Jira issue; cannot choose automatically:\n"
            + "\n".join(sorted(candidates))
        )
    return next(iter(candidates))


def render_jira_section(issue: dict | None, warning: str | None = None) -> str:
    if warning:
        return "\n".join([
            "## Jira Ticket",
            "",
            f"Не удалось загрузить описание Jira: {warning}",
            "",
        ])
    if not issue:
        return ""

    lines = [
        f"## Jira Ticket — {issue.get('key')}",
        "",
        f"**Link:** {issue.get('url')}",
    ]
    if issue.get("issue_type"):
        lines.append(f"**Type:** {issue['issue_type']}")
    if issue.get("status"):
        lines.append(f"**Status:** {issue['status']}")
    lines.extend(["", "### Summary", "", md_text(issue.get("summary")), "",
                  "### Description", "", md_text(issue.get("description")), ""])
    return "\n".join(lines)


def render_final_context(mr: dict, discussions: list[dict], notes: list[dict],
                         diff_text: str, diff_warning: str | None,
                         jira_issue: dict | None = None,
                         jira_warning: str | None = None) -> str:
    parts = [
        render_mr_header(mr),
        render_jira_section(jira_issue, jira_warning),
        "## Diff",
        "",
        "````diff",
        diff_text.rstrip() if diff_text.strip() else "Diff не получен из GitLab API.",
        "````",
        "",
        render_review_comments(discussions, notes),
    ]
    if diff_warning:
        parts.extend([
            "## Предупреждение об экспорте diff",
            "",
            diff_warning,
            "",
        ])
    return "\n".join(parts)


def find_jira_issues(mr_description: str) -> tuple[str | None, dict[str, str]]:
    """Return Jira base URL and candidate issue keys found in the MR description."""
    description = mr_description or ""

    def extract_candidates(text: str) -> dict[str, str]:
        found: dict[str, str] = {}
        urls = re.findall(r"https?://[^\s<>\]\)\"']+", text, flags=re.IGNORECASE)
        for raw_url in urls:
            try:
                base_url, issue_key = parse_jira_url(raw_url.rstrip(".,;:"))
            except (ValueError, TypeError):
                continue
            found.setdefault(issue_key.upper(), base_url)
        return found

    heading_lines = "\n".join(
        line for line in description.splitlines()
        if re.match(r"^\s{0,3}#{1,6}\s+", line)
    )
    candidates = extract_candidates(heading_lines)
    if candidates:
        return next(iter(candidates.values())), candidates

    jira_section_parts = []
    in_jira_section = False
    for line in description.splitlines():
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
        if heading:
            if in_jira_section:
                break
            section_name = heading.group(1).strip().lower()
            in_jira_section = section_name in {
                "jira ticket", "jira", "jira issue", "related jira"
            }
            continue
        if in_jira_section:
            jira_section_parts.append(line)

    candidates = extract_candidates("\n".join(jira_section_parts))
    if candidates:
        return next(iter(candidates.values())), candidates

    candidates = extract_candidates(description)
    if candidates:
        return next(iter(candidates.values())), candidates
    return None, {}


def select_jira_issue_keys(base_url: str | None,
                           candidates: dict[str, str]) -> tuple[str, list[str]]:
    """Interactively select one or more Jira issues; accepts keys or candidate numbers."""
    default_base_url = (
        base_url
        or os.environ.get("TAKAMOL_JIRA_BASE_URL", "https://is-takamol.atlassian.net")
    ).rstrip("/")

    if len(candidates) == 1:
        key = next(iter(candidates))
        return candidates[key], [key]

    candidate_keys = sorted(candidates)
    if candidates:
        print("\nSeveral Jira issues are referenced by this MR:")
        for index, key in enumerate(candidate_keys, 1):
            print(f"  {index}. {candidates[key]}/browse/{key}")
        print("Enter Jira issue keys separated by spaces, or numbers from the list.")
        print("You can enter a subset or all issues.")
    else:
        print("\nNo Jira issue link was found in the MR description.")
        print("Enter one or more Jira issue keys separated by spaces (e.g. IST-6965 IST-6972).")

    while True:
        try:
            answer = input("Jira issues to download: ").strip()
        except (EOFError, KeyboardInterrupt):
            raise GitLabAPIError("Jira issue selection cancelled.")
        if not answer:
            print("Please enter at least one Jira issue key.")
            continue

        selected, invalid = [], []
        for token in answer.split():
            if token.isdigit() and candidates:
                number = int(token)
                if 1 <= number <= len(candidate_keys):
                    key = candidate_keys[number - 1]
                else:
                    invalid.append(token)
                    continue
            else:
                key = token.upper()
                if not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", key):
                    invalid.append(token)
                    continue
            if key not in selected:
                selected.append(key)

        if invalid:
            print("Invalid Jira key(s) or selection number(s): " + ", ".join(invalid))
            continue
        if selected:
            selected_base = next(
                (candidates[key] for key in selected if key in candidates),
                default_base_url,
            )
            return selected_base, selected
        print("No Jira issues selected. Try again.")


def main():
    parser = argparse.ArgumentParser(
        description="Start from a GitLab MR, find its Jira issue link in the MR description, then export review context."
    )
    parser.add_argument(
        "mr_url",
        nargs="?",
        help="GitLab MR URL, e.g. https://gitlab-host/group/project/-/merge_requests/123",
    )
    parser.add_argument("-o", "--output", default=".", help="Output directory (default: current directory)")
    args = parser.parse_args()

    # When started from the IDE gutter Run button, no command-line arguments
    # are supplied. Ask for the MR URL interactively in that case.
    mr_url = args.mr_url
    if not mr_url:
        try:
            mr_url = input("Enter GitLab MR URL: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\\nCancelled.")
            return 2
        if not mr_url:
            print("ERROR: GitLab MR URL is required.", file=sys.stderr)
            return 2

    gitlab_token = os.environ.get("TAKAMOL_GITLAB_TOKEN")
    if not gitlab_token:
        print("ERROR: TAKAMOL_GITLAB_TOKEN is not set.", file=sys.stderr)
        return 2

    jira_email = os.environ.get("TAKAMOL_JIRA_EMAIL")
    jira_token = os.environ.get("TAKAMOL_JIRA_API_TOKEN")
    if not jira_email or not jira_token:
        print(
            "ERROR: TAKAMOL_JIRA_EMAIL and TAKAMOL_JIRA_API_TOKEN must be set.",
            file=sys.stderr,
        )
        return 2

    try:
        # Start with GitLab: the MR description contains the Jira browse link.
        base_url, project_path, iid = parse_mr_url(mr_url)
        project_encoded = quote(project_path, safe="")
        api_root = f"projects/{project_encoded}/merge_requests/{iid}"
        client = GitLabClient(base_url, gitlab_token)

        print(f"Step 1/2: Downloading GitLab MR !{iid} ...")
        mr = client.get_json(api_root)

        jira_base_url, jira_candidates = find_jira_issues(mr.get("description") or "")
        jira_base_url, jira_keys = select_jira_issue_keys(jira_base_url, jira_candidates)
        print("  Jira issues selected: " + ", ".join(jira_keys))

        print(f"Step 2/2: Downloading {len(jira_keys)} Jira issue(s) ...")
        jira_client = JiraClient(jira_base_url, jira_email, jira_token)
        jira_issues = []
        for jira_key in jira_keys:
            print(f"  Downloading Jira issue {jira_key} ...")
            jira_issues.append(jira_client.get_issue(jira_key))

        print("  Downloading review comments and discussions ...")
        notes = client.get_paginated(f"{api_root}/notes")
        discussions = client.get_paginated(f"{api_root}/discussions")

        print("  Downloading code diff ...")
        diff_text = ""
        diff_warning = None
        try:
            structured = client.get_paginated(f"{api_root}/diffs")
            diff_parts, diff_warnings = [], []
            for item in structured:
                old_path = item.get("old_path") or item.get("new_path") or "unknown"
                new_path = item.get("new_path") or item.get("old_path") or "unknown"
                patch = item.get("diff") or ""
                if not patch.strip():
                    diff_warnings.append(
                        f"{new_path}: empty patch (collapsed={item.get('collapsed', False)}, "
                        f"too_large={item.get('too_large', False)})"
                    )
                    continue

                if item.get("new_file"):
                    mode = f"new file mode {item.get('b_mode', '100644')}\n"
                    old_header, new_header = "--- /dev/null\n", f"+++ b/{new_path}\n"
                elif item.get("deleted_file"):
                    mode = f"deleted file mode {item.get('a_mode', '100644')}\n"
                    old_header, new_header = f"--- a/{old_path}\n", "+++ /dev/null\n"
                else:
                    mode = ""
                    old_header, new_header = f"--- a/{old_path}\n", f"+++ b/{new_path}\n"

                diff_parts.append(
                    f"diff --git a/{old_path} b/{new_path}\n{mode}"
                    f"{old_header}{new_header}{patch.rstrip()}"
                )
                if item.get("collapsed") or item.get("too_large"):
                    diff_warnings.append(
                        f"{new_path}: diff may be incomplete "
                        f"(collapsed={item.get('collapsed')}, too_large={item.get('too_large')})"
                    )

            diff_text = "\n\n".join(diff_parts)
            if not structured:
                diff_warning = "GitLab returned no file diffs."
            elif not diff_text:
                diff_warning = "GitLab returned file entries but no patch content."
            elif diff_warnings:
                diff_warning = "\n".join(diff_warnings)
        except GitLabAPIError as exc:
            diff_warning = "Could not retrieve code diff: " + str(exc)

        if diff_text.strip() and not (
            "diff --git " in diff_text and ("@@ " in diff_text or "Binary files " in diff_text)
        ):
            diff_warning = (diff_warning + "\n" if diff_warning else "") + "Invalid diff response omitted."
            diff_text = ""

        out_dir = Path(args.output).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        project_name = project_path.rsplit("/", 1)[-1]
        jira_file_prefix = "_".join(jira_keys)
        output_file = out_dir / f"{jira_file_prefix}-MR-{iid}-{project_name}-review-context.md"
        jira_sections = "\n\n".join(render_jira_section(issue) for issue in jira_issues)
        content = "\n\n".join([
            render_mr_header(mr), jira_sections,
            render_review_comments(discussions, notes),
            "## Diff", "", "````diff",
            diff_text.rstrip() if diff_text.strip() else "Diff не получен из GitLab API.",
            "````", "",
        ])
        output_file.write_text(content, encoding="utf-8")

        comment_count = sum(
            1 for d in discussions for n in (d.get("notes") or [])
            if not n.get("system", False)
            and not is_sonar_or_bot_note(n)
            and (n.get("body") or "").strip()
        )
        print("\nExport completed.")
        print(f"File: {output_file}")
        print(f"Jira issues: {', '.join(jira_keys)} | GitLab MR: !{iid}")
        print(f"Discussion messages: {comment_count}")
        return 0

    except (ValueError, GitLabAPIError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
