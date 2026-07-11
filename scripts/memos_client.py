#!/usr/bin/env python3
"""
memos_client.py - A command-line client for the Memos (usememos.com) REST API.

Works against ANY Memos instance - the official cloud, a self-hosted Docker
deployment, or a bare-metal binary - as long as you can supply:
  1. A server URL (e.g. https://memos.example.com)
  2. A Bearer token (a Personal Access Token is strongly recommended for
     scripting; a short-lived session access token from `signin` also works)

Configuration (checked in this order):
  --server / -s flag        or  MEMOS_URL   environment variable
  --token / -t flag         or  MEMOS_API_KEY environment variable (MEMOS_TOKEN also accepted)

No third-party dependencies - uses only the Python standard library so this
script runs anywhere Python 3.7+ is available, with no `pip install` step.

This file wraps the most commonly used RPCs with friendly subcommands, and
also exposes a `raw` passthrough command so ANY endpoint - including ones
added to the API after this script was written - can be called directly.
See references/api_reference.md for the full endpoint catalogue and the
request/response quirks (especially the "unwrapped body" behavior) that
are easy to get wrong when calling this API by hand.

Examples:
  export MEMOS_URL=https://memos.example.com
  export MEMOS_API_KEY=memos_pat_xxxxxxxx

  python3 memos_client.py profile
  python3 memos_client.py memo create --content "Hello #world"
  python3 memos_client.py memo list --all
  python3 memos_client.py attachment create --file ./photo.png --memo memos/abc123
  python3 memos_client.py raw GET /api/v1/memos --query pageSize=5
"""

import argparse
import base64
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


class MemosAPIError(Exception):
    """Raised when the Memos server returns a non-2xx response."""

    def __init__(self, status, code, message, details=None):
        self.status = status
        self.code = code
        self.message = message
        self.details = details or []
        super().__init__(f"HTTP {status} (grpc code {code}): {message}")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def resolve_config(args):
    server = args.server or os.environ.get("MEMOS_URL")
    token = args.token or os.environ.get("MEMOS_API_KEY") or os.environ.get("MEMOS_TOKEN")
    if not server:
        sys.exit(
            "Error: no server URL configured. Pass --server https://your-memos-instance.com "
            "or set the MEMOS_URL environment variable."
        )
    server = server.rstrip("/")
    if not token and args.command not in ("signin",):
        sys.exit(
            "Error: no API token configured. Pass --token <value> or set the MEMOS_API_KEY "
            "environment variable. Create a Personal Access Token with:\n"
            "  python3 memos_client.py signin --username <you> --password <password>\n"
            "  python3 memos_client.py user pat create users/<you> --description 'cli'"
        )
    return server, token


# --------------------------------------------------------------------------
# Core HTTP request
# --------------------------------------------------------------------------

def request(server, token, method, path, query=None, json_body=None, timeout=60):
    """Make one HTTP request against the Memos API and return the parsed JSON body.

    `path` should start with /api/v1 (or /file for attachment downloads).
    `json_body`, if given, is sent as-is (already shaped per the endpoint's
    body-mapping rules - see references/api_reference.md). Pass None for
    requests with no body (GET/DELETE).
    """
    url = server + path
    if query:
        # Drop empty values so optional filters don't get sent as "".
        clean_query = {k: v for k, v in query.items() if v not in (None, "")}
        if clean_query:
            url += "?" + urllib.parse.urlencode(clean_query, doseq=True)

    data = None
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body = json.loads(raw.decode("utf-8"))
            raise MemosAPIError(e.code, body.get("code"), body.get("message", raw.decode("utf-8", "replace")),
                                 body.get("details"))
        except json.JSONDecodeError:
            raise MemosAPIError(e.code, None, raw.decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        sys.exit(f"Error: could not reach {server} ({e.reason}). Check the server URL and network access.")


def download_binary(server, token, path):
    url = server + path
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise MemosAPIError(e.code, None, e.read().decode("utf-8", "replace"))


# --------------------------------------------------------------------------
# Helpers shared across subcommands
# --------------------------------------------------------------------------

def parse_set_pairs(pairs):
    """Turn repeated --set key=value flags into a list of (dotted_key, value)
    tuples, JSON-decoding each value where possible so booleans/numbers/
    objects/arrays work naturally, falling back to a plain string (so
    --set visibility=PUBLIC works without needing quotes). The key may use
    dot notation (e.g. --set generalSetting.disallowUserRegistration=true)
    to reach into a nested/oneof field - see build_nested_body()."""
    result = []
    for pair in pairs or []:
        if "=" not in pair:
            sys.exit(f"Error: --set expects key=value, got: {pair!r}")
        key, value = pair.split("=", 1)
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            pass
        result.append((key, value))
    return result


def build_nested_body(pairs):
    """Turn parse_set_pairs() output into a (possibly nested) JSON-ready dict.
    A key of "a.b.c" becomes {"a": {"b": {"c": value}}} - required for
    oneof-wrapped settings messages (InstanceSetting, UserSetting) and any
    other nested sub-object, since the wire body must be real nested JSON,
    not a literal key containing a dot."""
    body = {}
    for key, value in pairs:
        parts = key.split(".")
        cursor = body
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
    return body


def camel_to_snake(name):
    """Convert a camelCase JSON field path to the snake_case proto field path
    that Memos' updateMask actually expects (e.g. displayName -> display_name,
    generalSetting.disallowUserRegistration -> general_setting.disallow_user_registration).
    This is easy to get wrong by hand: request bodies are camelCase JSON, but
    field masks must reference the underlying snake_case proto field paths -
    the server rejects camelCase mask entries with "invalid update path"."""
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def update_mask_query(explicit_mask, pairs):
    if explicit_mask:
        return explicit_mask
    if pairs:
        return ",".join(camel_to_snake(key) for key, _ in pairs)
    sys.exit("Error: an update needs either --update-mask or at least one --set key=value.")


def paginate(fetch_page, list_key, all_pages, page_size=None, page_token=None):
    """Call fetch_page(page_size, page_token) repeatedly while all_pages is
    True and the server returns a nextPageToken, concatenating list_key."""
    if not all_pages:
        return fetch_page(page_size, page_token)

    items = []
    token = page_token
    result = None
    while True:
        result = fetch_page(page_size, token)
        items.extend(result.get(list_key, []))
        token = result.get("nextPageToken", "")
        if not token:
            break
    if result is not None:
        result[list_key] = items
        result["nextPageToken"] = ""
    return result


def output(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def read_file_b64(file_path):
    with open(file_path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def guess_mime_type(file_path):
    mime_type, _ = mimetypes.guess_type(file_path)
    return mime_type or "application/octet-stream"


# --------------------------------------------------------------------------
# Subcommand implementations
# One function per leaf command; each returns the value to print via output().
# All bodies are built to match the exact wire shape Memos expects - see
# references/api_reference.md for why some bodies are "unwrapped".
# --------------------------------------------------------------------------

def cmd_profile(server, token, args):
    return request(server, token, "GET", "/api/v1/instance/profile")


def cmd_whoami(server, token, args):
    return request(server, token, "GET", "/api/v1/auth/me")


def cmd_signin(server, token, args):
    if args.username:
        body = {"passwordCredentials": {"username": args.username, "password": args.password}}
    else:
        sso = {"idpName": args.idp, "code": args.code, "redirectUri": args.redirect_uri}
        if args.code_verifier:
            sso["codeVerifier"] = args.code_verifier
        body = {"ssoCredentials": sso}
    result = request(server, token, "POST", "/api/v1/auth/signin", json_body=body)
    print("Signed in. This access token is short-lived (session-based) - for scripts and", file=sys.stderr)
    print("automation, create a long-lived Personal Access Token instead:", file=sys.stderr)
    print(f"  python3 {sys.argv[0]} --token '{result.get('accessToken', '')}' user pat-create "
          f"users/{result.get('user', {}).get('username', '<username>')} --description 'cli'", file=sys.stderr)
    return result


def cmd_signout(server, token, args):
    return request(server, token, "POST", "/api/v1/auth/signout")


def cmd_refresh_token(server, token, args):
    return request(server, token, "POST", "/api/v1/auth/refresh")


# --- memo ---

def cmd_memo_create(server, token, args):
    # NOTE: CreateMemo only persists content/visibility (and create/update_time
    # if supplied) - the server silently ignores any other fields on create,
    # including `pinned`. So a --pinned request is honored here as a create
    # followed by an immediate update, to avoid silently doing nothing.
    body = {"content": args.content}
    if args.visibility:
        body["visibility"] = args.visibility
    body.update(build_nested_body(parse_set_pairs(args.set)))
    query = {}
    if args.memo_id:
        query["memoId"] = args.memo_id
    memo = request(server, token, "POST", "/api/v1/memos", query=query, json_body=body)
    if args.pinned:
        memo = request(server, token, "PATCH", f"/api/v1/{memo['name']}",
                        query={"updateMask": "pinned"}, json_body={"pinned": True})
    return memo


def cmd_memo_list(server, token, args):
    def fetch(page_size, page_token):
        query = {
            "pageSize": page_size, "pageToken": page_token, "state": args.state,
            "orderBy": args.order_by, "filter": args.filter,
            "showDeleted": "true" if args.show_deleted else None,
        }
        return request(server, token, "GET", "/api/v1/memos", query=query)
    return paginate(fetch, "memos", args.all, args.page_size, args.page_token)


def cmd_memo_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}")


def cmd_memo_update(server, token, args):
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    mask = update_mask_query(args.update_mask, pairs)
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": mask}, json_body=body)


def cmd_memo_delete(server, token, args):
    query = {"force": "true"} if args.force else None
    return request(server, token, "DELETE", f"/api/v1/{args.name}", query=query)


def cmd_memo_set_attachments(server, token, args):
    attachments = [{"name": n} for n in args.names.split(",")]
    return request(server, token, "PATCH", f"/api/v1/{args.name}/attachments", json_body={"attachments": attachments})


def cmd_memo_list_attachments(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.name}/attachments",
                        query={"pageSize": page_size, "pageToken": page_token})
    return paginate(fetch, "attachments", args.all, args.page_size, args.page_token)


def cmd_memo_set_relations(server, token, args):
    relations = json.loads(args.json)
    return request(server, token, "PATCH", f"/api/v1/{args.name}/relations", json_body={"relations": relations})


def cmd_memo_list_relations(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.name}/relations",
                        query={"pageSize": page_size, "pageToken": page_token})
    return paginate(fetch, "relations", args.all, args.page_size, args.page_token)


def cmd_memo_comment_create(server, token, args):
    body = {"content": args.content}
    query = {"commentId": args.comment_id} if args.comment_id else None
    return request(server, token, "POST", f"/api/v1/{args.name}/comments", query=query, json_body=body)


def cmd_memo_comment_list(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.name}/comments",
                        query={"pageSize": page_size, "pageToken": page_token, "orderBy": args.order_by})
    return paginate(fetch, "memos", args.all, args.page_size, args.page_token)


def cmd_memo_reaction_list(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.name}/reactions",
                        query={"pageSize": page_size, "pageToken": page_token})
    return paginate(fetch, "reactions", args.all, args.page_size, args.page_token)


def cmd_memo_reaction_add(server, token, args):
    body = {"reaction": {"contentId": args.name, "reactionType": args.type}}
    return request(server, token, "POST", f"/api/v1/{args.name}/reactions", json_body=body)


def cmd_memo_reaction_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


def cmd_memo_share_create(server, token, args):
    body = {}
    if args.expire_time:
        body["expireTime"] = args.expire_time
    return request(server, token, "POST", f"/api/v1/{args.name}/shares", json_body=body)


def cmd_memo_share_list(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}/shares")


def cmd_memo_share_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


def cmd_memo_get_by_share(server, token, args):
    return request(server, token, "GET", f"/api/v1/shares/{args.share_id}")


def cmd_memo_link_metadata(server, token, args):
    return request(server, token, "GET", "/api/v1/memos/-/linkMetadata", query={"url": args.url})


def cmd_memo_batch_link_metadata(server, token, args):
    return request(server, token, "POST", "/api/v1/memos/-/linkMetadata:batchGet", json_body={"urls": args.urls})


# --- attachment ---

def cmd_attachment_create(server, token, args):
    filename = args.filename or os.path.basename(args.file)
    body = {
        "filename": filename,
        "type": args.type or guess_mime_type(args.file),
        "content": read_file_b64(args.file),
    }
    if args.memo:
        body["memo"] = args.memo
    query = {"attachmentId": args.attachment_id} if args.attachment_id else None
    return request(server, token, "POST", "/api/v1/attachments", query=query, json_body=body)


def cmd_attachment_list(server, token, args):
    def fetch(page_size, page_token):
        query = {"pageSize": page_size, "pageToken": page_token, "filter": args.filter, "orderBy": args.order_by}
        return request(server, token, "GET", "/api/v1/attachments", query=query)
    return paginate(fetch, "attachments", args.all, args.page_size, args.page_token)


def cmd_attachment_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}")


def cmd_attachment_update(server, token, args):
    body = {"filename": args.filename}
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": "filename"}, json_body=body)


def cmd_attachment_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


def cmd_attachment_batch_delete(server, token, args):
    return request(server, token, "POST", "/api/v1/attachments:batchDelete", json_body={"names": args.names})


def cmd_attachment_download(server, token, args):
    attachment = request(server, token, "GET", f"/api/v1/{args.name}")
    filename = attachment["filename"]
    blob = download_binary(server, token, f"/file/{args.name}/{urllib.parse.quote(filename)}")
    out_path = args.output or filename
    with open(out_path, "wb") as f:
        f.write(blob)
    return {"saved_to": out_path, "bytes": len(blob), "attachment": attachment}


# --- user ---

def cmd_user_create(server, token, args):
    body = {"username": args.username}
    if args.password:
        body["password"] = args.password
    if args.role:
        body["role"] = args.role
    body.update(build_nested_body(parse_set_pairs(args.set)))
    query = {}
    if args.user_id:
        query["userId"] = args.user_id
    if args.validate_only:
        query["validateOnly"] = "true"
    return request(server, token, "POST", "/api/v1/users", query=query, json_body=body)


def cmd_user_list(server, token, args):
    def fetch(page_size, page_token):
        query = {"pageSize": page_size, "pageToken": page_token, "filter": args.filter,
                  "showDeleted": "true" if args.show_deleted else None}
        return request(server, token, "GET", "/api/v1/users", query=query)
    return paginate(fetch, "users", args.all, args.page_size, args.page_token)


def cmd_user_batch_get(server, token, args):
    return request(server, token, "POST", "/api/v1/users:batchGet", json_body={"usernames": args.usernames})


def cmd_user_get(server, token, args):
    name = args.name if args.name.startswith("users/") else f"users/{args.name}"
    return request(server, token, "GET", f"/api/v1/{name}")


def cmd_user_update(server, token, args):
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    mask = update_mask_query(args.update_mask, pairs)
    query = {"updateMask": mask}
    if args.allow_missing:
        query["allowMissing"] = "true"
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query=query, json_body=body)


def cmd_user_delete(server, token, args):
    query = {"force": "true"} if args.force else None
    return request(server, token, "DELETE", f"/api/v1/{args.name}", query=query)


def cmd_user_stats(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}:getStats")


def cmd_user_stats_all(server, token, args):
    query = {"state": args.state, "filter": args.filter}
    return request(server, token, "GET", "/api/v1/users:stats", query=query)


def cmd_user_setting_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}")


def cmd_user_setting_list(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.parent}/settings",
                        query={"pageSize": page_size, "pageToken": page_token})
    return paginate(fetch, "settings", args.all, args.page_size, args.page_token)


def cmd_user_setting_update(server, token, args):
    # NOTE: like instance settings, UserSetting is a oneof - the server
    # currently replaces the whole chosen setting variant rather than
    # merging individual fields. GET the current setting first if you only
    # want to change one field within it, and re-send the full sub-object.
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    mask = update_mask_query(args.update_mask, pairs)
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": mask}, json_body=body)


def cmd_user_linked_identity_list(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.parent}/linkedIdentities")


def cmd_user_linked_identity_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}")


def cmd_user_linked_identity_create(server, token, args):
    body = {"idpName": args.idp_name, "code": args.code, "redirectUri": args.redirect_uri}
    if args.code_verifier:
        body["codeVerifier"] = args.code_verifier
    return request(server, token, "POST", f"/api/v1/{args.parent}/linkedIdentities", json_body=body)


def cmd_user_linked_identity_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


def cmd_user_pat_list(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.parent}/personalAccessTokens",
                        query={"pageSize": page_size, "pageToken": page_token})
    return paginate(fetch, "personalAccessTokens", args.all, args.page_size, args.page_token)


def cmd_user_pat_create(server, token, args):
    body = {}
    if args.description:
        body["description"] = args.description
    if args.expires_in_days is not None:
        body["expiresInDays"] = args.expires_in_days
    result = request(server, token, "POST", f"/api/v1/{args.parent}/personalAccessTokens", json_body=body)
    print("IMPORTANT: the raw token value is only ever shown once, right now.", file=sys.stderr)
    return result


def cmd_user_pat_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


def cmd_user_webhook_list(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.parent}/webhooks")


def cmd_user_webhook_create(server, token, args):
    body = {"url": args.url}
    if args.display_name:
        body["displayName"] = args.display_name
    if args.signing_secret:
        body["signingSecret"] = args.signing_secret
    return request(server, token, "POST", f"/api/v1/{args.parent}/webhooks", json_body=body)


def cmd_user_webhook_update(server, token, args):
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    mask = update_mask_query(args.update_mask, pairs)
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": mask}, json_body=body)


def cmd_user_webhook_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


def cmd_user_notification_list(server, token, args):
    def fetch(page_size, page_token):
        return request(server, token, "GET", f"/api/v1/{args.parent}/notifications",
                        query={"pageSize": page_size, "pageToken": page_token, "filter": args.filter})
    return paginate(fetch, "notifications", args.all, args.page_size, args.page_token)


def cmd_user_notification_update(server, token, args):
    body = {"status": args.status}
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": "status"}, json_body=body)


def cmd_user_notification_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


# --- shortcut ---

def cmd_shortcut_list(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.parent}/shortcuts")


def cmd_shortcut_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}")


def cmd_shortcut_create(server, token, args):
    body = {"title": args.title}
    if args.filter:
        body["filter"] = args.filter
    query = {"validateOnly": "true"} if args.validate_only else None
    return request(server, token, "POST", f"/api/v1/{args.parent}/shortcuts", query=query, json_body=body)


def cmd_shortcut_update(server, token, args):
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    mask = update_mask_query(args.update_mask, pairs)
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": mask}, json_body=body)


def cmd_shortcut_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


# --- identity provider (admin only) ---

def cmd_idp_list(server, token, args):
    return request(server, token, "GET", "/api/v1/identity-providers")


def cmd_idp_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/{args.name}")


def cmd_idp_create(server, token, args):
    body = {"type": args.type, "title": args.title, "config": json.loads(args.config)}
    if args.identifier_filter:
        body["identifierFilter"] = args.identifier_filter
    query = {"identityProviderId": args.idp_id} if args.idp_id else None
    return request(server, token, "POST", "/api/v1/identity-providers", query=query, json_body=body)


def cmd_idp_update(server, token, args):
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    if args.config:
        body["config"] = json.loads(args.config)
        pairs = pairs + [("config", None)]
    mask = update_mask_query(args.update_mask, pairs)
    return request(server, token, "PATCH", f"/api/v1/{args.name}", query={"updateMask": mask}, json_body=body)


def cmd_idp_delete(server, token, args):
    return request(server, token, "DELETE", f"/api/v1/{args.name}")


# --- instance (admin only for writes) ---

def cmd_instance_setting_get(server, token, args):
    return request(server, token, "GET", f"/api/v1/instance/settings/{args.key}")


def cmd_instance_setting_batch_get(server, token, args):
    names = [f"instance/settings/{k}" for k in args.keys]
    return request(server, token, "POST", "/api/v1/instance/settings:batchGet", json_body={"names": names})


def cmd_instance_setting_update(server, token, args):
    # NOTE: InstanceSetting is a oneof - as of Memos 0.29, UpdateInstanceSetting
    # replaces the ENTIRE chosen setting variant with what you send; updateMask
    # is accepted but not yet applied server-side for partial merges. If you
    # only want to change one field, fetch the current setting first (see
    # `instance setting-get`) and pass every field back, changed or not, or
    # you will silently reset the rest to defaults. See references/api_reference.md.
    pairs = parse_set_pairs(args.set)
    body = build_nested_body(pairs)
    mask = update_mask_query(args.update_mask, pairs)
    return request(server, token, "PATCH", f"/api/v1/instance/settings/{args.key}",
                   query={"updateMask": mask}, json_body=body)


def cmd_instance_test_email(server, token, args):
    body = {}
    email_fields = build_nested_body(parse_set_pairs(args.set))
    if email_fields:
        body["email"] = email_fields
    if args.recipient:
        body["recipientEmail"] = args.recipient
    return request(server, token, "POST", "/api/v1/instance/settings/notification:testEmail", json_body=body)


def cmd_instance_stats(server, token, args):
    return request(server, token, "GET", "/api/v1/instance/stats")


# --- ai ---

def cmd_ai_transcribe(server, token, args):
    body = {
        "audio": {
            "content": read_file_b64(args.file),
            "filename": args.filename or os.path.basename(args.file),
            "contentType": args.content_type or guess_mime_type(args.file),
        }
    }
    return request(server, token, "POST", "/api/v1/ai:transcribe", json_body=body)


# --- raw passthrough (escape hatch for anything not wrapped above) ---

def cmd_raw(server, token, args):
    query = {}
    for pair in args.query or []:
        if "=" not in pair:
            sys.exit(f"Error: --query expects key=value, got: {pair!r}")
        k, v = pair.split("=", 1)
        query[k] = v
    body = None
    if args.body_file:
        with open(args.body_file) as f:
            body = json.load(f)
    elif args.body:
        body = json.loads(args.body)
    path = args.path if args.path.startswith("/") else "/" + args.path
    return request(server, token, args.method.upper(), path, query=query, json_body=body)


# --------------------------------------------------------------------------
# Argument parser
# --------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        description="Client for the Memos (usememos.com) REST API - works with any self-hosted or cloud instance.",
    )
    p.add_argument("-s", "--server", help="Memos server base URL, e.g. https://memos.example.com "
                                           "(or set MEMOS_URL)")
    p.add_argument("-t", "--token", help="Bearer token / Personal Access Token (or set MEMOS_API_KEY)")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        sp = sub.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    add("profile", cmd_profile, "Get instance profile (version, admin, needs_setup)")
    add("whoami", cmd_whoami, "Get the authenticated user")

    sp = add("signin", cmd_signin, "Sign in with a password or SSO code and get a session access token")
    sp.add_argument("--username")
    sp.add_argument("--password")
    sp.add_argument("--idp", help="Identity provider resource name, e.g. identity-providers/abc")
    sp.add_argument("--code", help="SSO authorization code")
    sp.add_argument("--redirect-uri")
    sp.add_argument("--code-verifier")

    add("signout", cmd_signout, "Sign out and revoke the refresh token")
    add("refresh-token", cmd_refresh_token, "Exchange the refresh token cookie for a new access token")

    # memo
    memo = sub.add_parser("memo", help="Memo operations").add_subparsers(dest="memo_command", required=True)

    def memo_add(name, func, help_text):
        sp = memo.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    sp = memo_add("create", cmd_memo_create, "Create a memo")
    sp.add_argument("--content", required=True)
    sp.add_argument("--visibility", choices=["PRIVATE", "PROTECTED", "PUBLIC"])
    sp.add_argument("--pinned", action="store_true")
    sp.add_argument("--memo-id", help="Custom ID instead of a generated one")
    sp.add_argument("--set", action="append", help="Extra field, e.g. --set location.placeholder=Home")

    sp = memo_add("list", cmd_memo_list, "List memos")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true", help="Auto-page through all results")
    sp.add_argument("--state", choices=["NORMAL", "ARCHIVED"])
    sp.add_argument("--order-by", help='e.g. "pinned desc, create_time desc"')
    sp.add_argument("--filter", help="CEL filter, e.g. visibility == \"PUBLIC\"")
    sp.add_argument("--show-deleted", action="store_true")

    sp = memo_add("get", cmd_memo_get, "Get one memo")
    sp.add_argument("name", help="Resource name, e.g. memos/abc123")

    sp = memo_add("update", cmd_memo_update, "Update a memo (only fields you --set are changed)")
    sp.add_argument("name")
    sp.add_argument("--set", action="append", required=False,
                     help="Repeatable key=value, e.g. --set content='new text' --set pinned=true")
    sp.add_argument("--update-mask", help="Comma-separated field list; inferred from --set if omitted")

    sp = memo_add("delete", cmd_memo_delete, "Delete a memo")
    sp.add_argument("name")
    sp.add_argument("--force", action="store_true")

    sp = memo_add("set-attachments", cmd_memo_set_attachments, "Attach existing attachments to a memo")
    sp.add_argument("name")
    sp.add_argument("--names", required=True, help="Comma-separated attachment resource names")

    sp = memo_add("list-attachments", cmd_memo_list_attachments, "List attachments linked to a memo")
    sp.add_argument("name")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")

    sp = memo_add("set-relations", cmd_memo_set_relations, "Set memo relations (references/comments)")
    sp.add_argument("name")
    sp.add_argument("--json", required=True, help='JSON list of MemoRelation objects, see api_reference.md')

    sp = memo_add("list-relations", cmd_memo_list_relations, "List a memo's relations")
    sp.add_argument("name")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")

    sp = memo_add("comment-create", cmd_memo_comment_create, "Add a comment to a memo")
    sp.add_argument("name")
    sp.add_argument("--content", required=True)
    sp.add_argument("--comment-id")

    sp = memo_add("comment-list", cmd_memo_comment_list, "List a memo's comments")
    sp.add_argument("name")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--order-by")
    sp.add_argument("--all", action="store_true")

    sp = memo_add("reaction-list", cmd_memo_reaction_list, "List a memo's reactions")
    sp.add_argument("name")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")

    sp = memo_add("reaction-add", cmd_memo_reaction_add, "Add/upsert a reaction to a memo")
    sp.add_argument("name")
    sp.add_argument("--type", required=True, help='e.g. "\U0001F44D"')

    sp = memo_add("reaction-delete", cmd_memo_reaction_delete, "Delete a reaction")
    sp.add_argument("name", help="Reaction resource name, e.g. memos/abc/reactions/xyz")

    sp = memo_add("share-create", cmd_memo_share_create, "Create a public share link for a memo")
    sp.add_argument("name")
    sp.add_argument("--expire-time", help="RFC3339 timestamp; omit for a link that never expires")

    sp = memo_add("share-list", cmd_memo_share_list, "List a memo's share links")
    sp.add_argument("name")

    sp = memo_add("share-delete", cmd_memo_share_delete, "Revoke a share link")
    sp.add_argument("name", help="Share resource name, e.g. memos/abc/shares/xyz")

    sp = memo_add("get-by-share", cmd_memo_get_by_share, "Resolve a share token to its memo (no auth needed)")
    sp.add_argument("share_id")

    sp = memo_add("link-metadata", cmd_memo_link_metadata, "Fetch OpenGraph metadata for one URL")
    sp.add_argument("--url", required=True)

    sp = memo_add("batch-link-metadata", cmd_memo_batch_link_metadata, "Fetch OpenGraph metadata for several URLs")
    sp.add_argument("urls", nargs="+")

    # attachment
    attachment = sub.add_parser("attachment", help="Attachment operations").add_subparsers(
        dest="attachment_command", required=True)

    def att_add(name, func, help_text):
        sp = attachment.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    sp = att_add("create", cmd_attachment_create, "Upload a local file as an attachment")
    sp.add_argument("--file", required=True, help="Path to the local file to upload")
    sp.add_argument("--filename", help="Override the stored filename (defaults to the local basename)")
    sp.add_argument("--type", help="MIME type override (auto-detected if omitted)")
    sp.add_argument("--memo", help="Memo resource name to link this attachment to, e.g. memos/abc123")
    sp.add_argument("--attachment-id", help="Custom ID instead of a generated one")

    sp = att_add("list", cmd_attachment_list, "List attachments")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--filter", help='e.g. mime_type=="image/png"')
    sp.add_argument("--order-by", help='e.g. "create_time desc"')

    sp = att_add("get", cmd_attachment_get, "Get attachment metadata (does not include file bytes)")
    sp.add_argument("name")

    sp = att_add("update", cmd_attachment_update, "Rename an attachment")
    sp.add_argument("name")
    sp.add_argument("--filename", required=True)

    sp = att_add("delete", cmd_attachment_delete, "Delete an attachment")
    sp.add_argument("name")

    sp = att_add("batch-delete", cmd_attachment_batch_delete, "Delete multiple attachments at once")
    sp.add_argument("names", nargs="+")

    sp = att_add("download", cmd_attachment_download, "Download an attachment's file bytes to disk")
    sp.add_argument("name")
    sp.add_argument("--output", help="Local path to save to (defaults to the stored filename)")

    # user
    user = sub.add_parser("user", help="User operations (most writes require admin)").add_subparsers(
        dest="user_command", required=True)

    def user_add(name, func, help_text):
        sp = user.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    sp = user_add("create", cmd_user_create, "Create a user (the very first user becomes admin automatically, "
                                              "even unauthenticated)")
    sp.add_argument("--username", required=True)
    sp.add_argument("--password")
    sp.add_argument("--role", choices=["ADMIN", "USER"])
    sp.add_argument("--set", action="append", help="e.g. --set email=a@b.com --set displayName='Ada'")
    sp.add_argument("--user-id")
    sp.add_argument("--validate-only", action="store_true")

    sp = user_add("list", cmd_user_list, "List users (admin only)")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--filter", help='e.g. username == "steven"')
    sp.add_argument("--show-deleted", action="store_true")

    sp = user_add("batch-get", cmd_user_batch_get, "Get several users by username at once")
    sp.add_argument("usernames", nargs="+")

    sp = user_add("get", cmd_user_get, "Get one user")
    sp.add_argument("name", help="Username, or full resource name users/{username}")

    sp = user_add("update", cmd_user_update, "Update a user")
    sp.add_argument("name")
    sp.add_argument("--set", action="append")
    sp.add_argument("--update-mask")
    sp.add_argument("--allow-missing", action="store_true")

    sp = user_add("delete", cmd_user_delete, "Delete a user (admin only)")
    sp.add_argument("name")
    sp.add_argument("--force", action="store_true")

    sp = user_add("stats", cmd_user_stats, "Get one user's memo/tag statistics")
    sp.add_argument("name")

    sp = user_add("stats-all", cmd_user_stats_all, "Get statistics for all users (admin only)")
    sp.add_argument("--state", choices=["NORMAL", "ARCHIVED"])
    sp.add_argument("--filter")

    sp = user_add("setting-get", cmd_user_setting_get, "Get one user setting")
    sp.add_argument("name", help="e.g. users/steven/settings/GENERAL")

    sp = user_add("setting-list", cmd_user_setting_list, "List a user's settings")
    sp.add_argument("parent", help="e.g. users/steven")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")

    sp = user_add("setting-update", cmd_user_setting_update, "Update a user setting")
    sp.add_argument("name")
    sp.add_argument("--set", action="append")
    sp.add_argument("--update-mask")

    sp = user_add("linked-identity-list", cmd_user_linked_identity_list, "List a user's linked SSO identities")
    sp.add_argument("parent")

    sp = user_add("linked-identity-get", cmd_user_linked_identity_get, "Get one linked SSO identity")
    sp.add_argument("name")

    sp = user_add("linked-identity-create", cmd_user_linked_identity_create, "Link an SSO identity to a user")
    sp.add_argument("parent")
    sp.add_argument("--idp-name", required=True)
    sp.add_argument("--code", required=True)
    sp.add_argument("--redirect-uri", required=True)
    sp.add_argument("--code-verifier")

    sp = user_add("linked-identity-delete", cmd_user_linked_identity_delete, "Unlink an SSO identity")
    sp.add_argument("name")

    sp = user_add("pat-list", cmd_user_pat_list, "List a user's Personal Access Tokens (metadata only)")
    sp.add_argument("parent")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--all", action="store_true")

    sp = user_add("pat-create", cmd_user_pat_create, "Create a Personal Access Token (value shown once)")
    sp.add_argument("parent")
    sp.add_argument("--description")
    sp.add_argument("--expires-in-days", type=int, help="0 or omitted = never expires")

    sp = user_add("pat-delete", cmd_user_pat_delete, "Revoke a Personal Access Token")
    sp.add_argument("name")

    sp = user_add("webhook-list", cmd_user_webhook_list, "List a user's webhooks")
    sp.add_argument("parent")

    sp = user_add("webhook-create", cmd_user_webhook_create, "Create a webhook for a user")
    sp.add_argument("parent")
    sp.add_argument("--url", required=True)
    sp.add_argument("--display-name")
    sp.add_argument("--signing-secret", help="HMAC-SHA256 secret used to sign the payload")

    sp = user_add("webhook-update", cmd_user_webhook_update, "Update a user webhook")
    sp.add_argument("name")
    sp.add_argument("--set", action="append")
    sp.add_argument("--update-mask")

    sp = user_add("webhook-delete", cmd_user_webhook_delete, "Delete a user webhook")
    sp.add_argument("name")

    sp = user_add("notification-list", cmd_user_notification_list, "List a user's notifications")
    sp.add_argument("parent")
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--page-token")
    sp.add_argument("--filter")
    sp.add_argument("--all", action="store_true")

    sp = user_add("notification-update", cmd_user_notification_update, "Mark a notification read/archived")
    sp.add_argument("name")
    sp.add_argument("--status", required=True, choices=["UNREAD", "ARCHIVED"])

    sp = user_add("notification-delete", cmd_user_notification_delete, "Delete a notification")
    sp.add_argument("name")

    # shortcut
    shortcut = sub.add_parser("shortcut", help="Saved-filter shortcut operations").add_subparsers(
        dest="shortcut_command", required=True)

    def sc_add(name, func, help_text):
        sp = shortcut.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    sp = sc_add("list", cmd_shortcut_list, "List a user's shortcuts")
    sp.add_argument("parent", help="e.g. users/steven")

    sp = sc_add("get", cmd_shortcut_get, "Get one shortcut")
    sp.add_argument("name")

    sp = sc_add("create", cmd_shortcut_create, "Create a shortcut (a saved, reusable CEL filter)")
    sp.add_argument("parent")
    sp.add_argument("--title", required=True)
    sp.add_argument("--filter", help="CEL filter string, same grammar as memo list --filter")
    sp.add_argument("--validate-only", action="store_true")

    sp = sc_add("update", cmd_shortcut_update, "Update a shortcut")
    sp.add_argument("name")
    sp.add_argument("--set", action="append")
    sp.add_argument("--update-mask")

    sp = sc_add("delete", cmd_shortcut_delete, "Delete a shortcut")
    sp.add_argument("name")

    # identity provider
    idp = sub.add_parser("idp", help="SSO identity provider operations (admin only)").add_subparsers(
        dest="idp_command", required=True)

    def idp_add(name, func, help_text):
        sp = idp.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    idp_add("list", cmd_idp_list, "List configured identity providers")

    sp = idp_add("get", cmd_idp_get, "Get one identity provider")
    sp.add_argument("name")

    sp = idp_add("create", cmd_idp_create, "Create an OAuth2 identity provider")
    sp.add_argument("--title", required=True)
    sp.add_argument("--type", default="OAUTH2", choices=["OAUTH2"])
    sp.add_argument("--config", required=True,
                     help='JSON for IdentityProviderConfig, e.g. '
                          '\'{"oauth2Config":{"clientId":"..","clientSecret":"..","authUrl":"..",'
                          '"tokenUrl":"..","userInfoUrl":"..","scopes":["openid"],'
                          '"fieldMapping":{"identifier":"sub","displayName":"name","email":"email"}}}\'')
    sp.add_argument("--identifier-filter")
    sp.add_argument("--idp-id")

    sp = idp_add("update", cmd_idp_update, "Update an identity provider")
    sp.add_argument("name")
    sp.add_argument("--set", action="append", help="e.g. --set title='New Title'")
    sp.add_argument("--config", help="Replacement JSON for the config field")
    sp.add_argument("--update-mask")

    sp = idp_add("delete", cmd_idp_delete, "Delete an identity provider")
    sp.add_argument("name")

    # instance
    instance = sub.add_parser("instance", help="Instance-wide settings and stats (admin only for writes)"
                              ).add_subparsers(dest="instance_command", required=True)

    def inst_add(name, func, help_text):
        sp = instance.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        return sp

    sp = inst_add("setting-get", cmd_instance_setting_get, "Get one instance setting")
    sp.add_argument("key", choices=["GENERAL", "STORAGE", "MEMO_RELATED", "TAGS", "NOTIFICATION", "AI"])

    sp = inst_add("setting-batch-get", cmd_instance_setting_batch_get, "Get several instance settings at once")
    sp.add_argument("keys", nargs="+", choices=["GENERAL", "STORAGE", "MEMO_RELATED", "TAGS", "NOTIFICATION", "AI"])

    sp = inst_add("setting-update", cmd_instance_setting_update, "Update one instance setting")
    sp.add_argument("key", choices=["GENERAL", "STORAGE", "MEMO_RELATED", "TAGS", "NOTIFICATION", "AI"])
    sp.add_argument("--set", action="append",
                     help="Nested path per setting kind, e.g. --set generalSetting.disallowUserRegistration=true "
                          "or --set storageSetting.storageType=S3")
    sp.add_argument("--update-mask")

    sp = inst_add("test-email", cmd_instance_test_email, "Send a test email using the stored (or overridden) SMTP settings")
    sp.add_argument("--recipient", help="Defaults to the current user's email if omitted")
    sp.add_argument("--set", action="append", help="Override SMTP fields, e.g. --set smtpHost=smtp.example.com")

    inst_add("stats", cmd_instance_stats, "Get database size and storage usage stats (admin only)")

    # ai
    ai = sub.add_parser("ai", help="AI-assisted operations").add_subparsers(dest="ai_command", required=True)
    sp = ai.add_parser("transcribe", help="Transcribe an audio file using the instance's configured AI provider")
    sp.set_defaults(func=cmd_ai_transcribe)
    sp.add_argument("--file", required=True)
    sp.add_argument("--filename")
    sp.add_argument("--content-type")

    # raw passthrough
    sp = add("raw", cmd_raw, "Call any endpoint directly - the escape hatch for anything not wrapped above")
    sp.add_argument("method", help="HTTP method: GET, POST, PATCH, DELETE")
    sp.add_argument("path", help="e.g. /api/v1/memos or /api/v1/memos/abc123")
    sp.add_argument("--query", action="append", help="Repeatable key=value query parameters")
    sp.add_argument("--body", help="Raw JSON string request body")
    sp.add_argument("--body-file", help="Path to a JSON file to use as the request body")

    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    server, token = resolve_config(args)
    try:
        result = args.func(server, token, args)
    except MemosAPIError as e:
        print(f"Memos API error: {e}", file=sys.stderr)
        sys.exit(1)
    output(result)


if __name__ == "__main__":
    main()
