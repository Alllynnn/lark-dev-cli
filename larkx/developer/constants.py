"""Verified constants, status enums, and field definitions for Developer Console APIs."""

from __future__ import annotations

DEVELOPERS_PREFIX = "/developers"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Event & callback delivery modes
EVENT_MODE_TO_NAME = {
    1: "webhook",
    3: "cloud_function",
    4: "websocket",
}
NAME_TO_EVENT_MODE = {
    "webhook": 1,
    "http": 1,
    "cloud_function": 3,
    "websocket": 4,
    "ws": 4,
    "long_connection": 4,
}

CALLBACK_MODE_TO_NAME = EVENT_MODE_TO_NAME
NAME_TO_CALLBACK_MODE = NAME_TO_EVENT_MODE

ROBOT_CARD_MODE_TO_NAME = {
    0: "unset",
    1: "webhook",
    2: "cloud_function",
}
NAME_TO_ROBOT_CARD_MODE = {
    "webhook": 1,
    "cloud_function": 2,
}

# Scope identity types
IDENTITY_USER = 1
IDENTITY_APP = 2
IDENTITY_TO_NAME = {
    1: "user",
    2: "app",
}

# Scope statuses
SCOPE_STATUS_TO_NAME = {
    0: "disabled",
    1: "draft_add",
    2: "draft_remove",
    3: "auditing_add",
    4: "auditing_remove",
    5: "enabled",
    6: "debug",
}

# Version statuses
VERSION_STATUS_TO_NAME = {
    0: "init",
    1: "under_audit",
    2: "published",
    3: "rejected",
    4: "draft",
    5: "wait_publish",
    10: "testing",
    11: "unshelved",
    12: "offline",
    100: "archived",
}

# App statuses in /v1/app/:clientId
APP_STATUS_TO_NAME = {
    0: "unpublished",
    1: "published",
    2: "unshelved",
    3: "offline",
    4: "stopped_by_developer",
    5: "stopped_by_platform",
    6: "unshelved_by_platform",
    7: "deleted",
}

# App list statuses in /v1/app/list
APP_LIST_STATUS_TO_NAME = {
    0: "wait_online",
    1: "wait_active",
    2: "active",
    3: "stopped_by_admin",
    4: "offline",
    5: "wait_shelve",
    6: "shelving",
    7: "unshelved",
    8: "unshelved_by_platform",
    9: "quit",
    10: "banned",
    11: "stopped_by_developer",
}

SAFE_SETTING_LIST_FIELDS = (
    "redirectURL",
    "ipWhiteList",
    "safeWebURL",
    "safeServerDomain",
    "gadgetSafeURL",
    "schemaURL",
)

# App collaborator role types (Xo.p_ in open.feishu.cn/app bundle)
ROLE_TYPE_TO_NAME = {
    1: "owner",
    2: "admin",
    4: "developer",
    8: "operation",
}
NAME_TO_ROLE_TYPE = {
    "owner": 1,
    "admin": 2,
    "developer": 4,
    "dev": 4,
    "operation": 8,
    "ops": 8,
}

# Visible search target types
VISIBLE_SEARCH_TYPE = {
    "user": 1,
    "department": 2,
    "dept": 2,
    "group": 3,
}

SENSITIVE_KEY_TOKENS = (
    "secret",
    "token",
    "encryptkey",
    "encrypt_key",
    "verificationtoken",
    "verification_token",
    "password",
    "cookie",
    "session",
    "csrf",
)
