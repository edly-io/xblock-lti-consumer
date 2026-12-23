"""
Traffic log for LTI 1.3 exchanges between the platform and selected tools.

Writes one JSON record per request, response or outbound call to the ``lti_consumer.traffic`` logger, for the LTI
configurations selected by the ``LTI_TRAFFIC_LOG`` setting, while the ``lti_consumer.enable_traffic_log`` waffle flag
is on. Learner ids, the login hint and the message hint are written as keyed hashes. Names, emails, usernames, free text
comments, browser IPs and user agents are redacted. Credentials are never written: a JWT is reduced to its decoded
header and claims.

The functions called by views, key handlers and signals never raise and never change a response. A failure in here is
reported as a warning on this module's own logger, with the exception class only.

.. setting_name: LTI_TRAFFIC_LOG
.. setting_default: {}
.. setting_description: Dictionary that configures the LTI 1.3 traffic log. The log is switched on and off with the
   global waffle flag ``lti_consumer.enable_traffic_log`` in the Django admin (``/admin/waffle/flag/``). An ``ENABLED``
   key in this setting is ignored. ``ENABLED_UNTIL`` is required and must be an ISO 8601 date and time in the future
   (UTC when it has no offset), so that the log stops even if the flag is left on. ``MATCH`` must select the LTI
   configuration, otherwise nothing is written. ``MATCH`` takes the lists ``TOOL_HOSTS``, ``CLIENT_IDS``,
   ``EXTERNAL_IDS`` and ``CONFIG_IDS`` (the ``config_id`` UUID), and one hit in any list is enough.
   ``MAX_BODY_CHARS`` (64000) caps one body, ``MAX_LINE_BYTES`` (at most 4000) caps one line, and
   ``LOG_COMMENT_TEXT`` (``False``) writes the text of AGS comments instead of their structure. Learner ids are written
   as ``hashed:`` values derived from ``SECRET_KEY``.
.. setting_warning: The ``lti_consumer.traffic`` logger needs its own handler with a message-only formatter. Without a
   handler nothing is written.
"""
import base64
import itertools
import json
import logging
import math
import os
import re
import socket
import time
import uuid
from contextvars import ContextVar
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import wraps
from types import TracebackType
from urllib.parse import parse_qsl, quote, quote_plus, unquote, unquote_plus, urlsplit

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.db import transaction
from django.http import Http404
from django.utils.crypto import salted_hmac
from django.utils.functional import Promise
from edx_django_utils.cache import TieredCache, get_cache_key
from opaque_keys import OpaqueKey

from lti_consumer.plugin import compat

log = logging.getLogger(__name__)

traffic_logger = logging.getLogger('lti_consumer.traffic')
# The shared console handler prefixes each line with the request IP, which is the learner's IP on a launch.
traffic_logger.propagate = False

RECORD_VERSION = 3
DEFAULT_MAX_BODY_CHARS = 64000
# A write to a pipe is only atomic up to 4096 bytes, so longer lines from two workers could interleave.
MAX_LINE_BYTES = 4000
MIN_LINE_BYTES = 1000
MATCH_CACHE_TIMEOUT = 600
MIN_KNOWN_VALUE_LENGTH = 3
MAX_ERROR_CHAIN = 5
# Shorter learner ids, such as LMS primary keys, would also match scores and timestamps inside other text.
MIN_TOKEN_ID_LENGTH = 8

# Changing the salt changes every hash, so records written before and after can't be joined.
LEARNER_ID_SALT = 'lti_consumer.traffic_log.learner_id'
LEARNER_ID_MARKER = '[REDACTED:learner-id]'
HASHED_ID_REGEX = re.compile(r'hashed:[0-9a-f]{32}')
# The last segment of an AGS results URL is the learner's id.
RESULTS_USER_REGEX = re.compile(r'(/lti-ags/[^/\s?#]+/results/)([^/?#\r\n]+)')
# Where an id can start: not inside a word, but right after a percent escape such as `%3D` or, encoded twice, `%253D`.
ID_START = r'(?:(?<![^\W_])|(?<=%[0-9A-Fa-f]{2})|(?<=%25[0-9A-Fa-f]{2}))'

TOOL_TO_PLATFORM = 'tool_to_platform'
PLATFORM_TO_TOOL = 'platform_to_tool'

BROWSER_KINDS = frozenset({'launch', 'dl.response'})
BROWSER_HEADERS = frozenset({'content-type', 'content-length', 'host'})
DROPPED_HEADERS = frozenset({'authorization', 'proxy-authorization', 'cookie', 'referer'})
SECRET_HEADER_REGEX = re.compile(r'token|secret|auth|api-?key|session|csrf|password|signature', re.IGNORECASE)
AUTH_SCHEMES = frozenset({'bearer', 'basic', 'digest', 'jwt', 'token'})

CLAIM_PREFIX = 'https://purl.imsglobal.org/spec/lti/claim/'
CUSTOM_CLAIM_KEYS = frozenset({f'{CLAIM_PREFIX}custom', 'custom'})
PLATFORM_CLAIM_KEY = f'{CLAIM_PREFIX}tool_platform'
PERSONAL_CLAIM_KEYS = frozenset({f'{CLAIM_PREFIX}lis'})
SECRET_CLAIM_KEYS = frozenset({'https://purl.imsglobal.org/spec/lti-ap/claim/session_data'})

# The sets below hold key names reduced to lowercase letters and digits.
JWT_KEYS = frozenset({'clientassertion', 'accesstoken', 'idtoken', 'jwt', 'token'})
SECRET_KEYS = frozenset({'authorization', 'cookie', 'sessionid', 'signature'})
SECRET_KEY_SUFFIXES = ('secret', 'password', 'privatekey', 'apikey', 'token')
USERNAME_KEY_SUFFIX = 'username'
EMAIL_KEY_SUFFIXES = ('email', 'emailaddress')
LEARNER_ID_KEYS = frozenset({'loginhint', 'ltimessagehint', 'userid', 'learnerref'})
NAME_KEYS = frozenset({'name', 'middlename', 'nickname', 'studentname', 'learnername'})
NAME_KEY_SUFFIXES = ('fullname', 'firstname', 'lastname', 'givenname', 'familyname')
PERSONAL_KEYS = frozenset({
    'picture', 'locale', 'zoneinfo', 'birthdate', 'gender', 'phonenumber', 'address',
})
PERSONAL_KEY_PREFIX = 'lisperson'

# Identifiers issued by the platform. They may contain a learner's name or username by coincidence.
PLATFORM_ID_KEYS = frozenset({
    'iss', 'aud', 'azp', 'sub', 'client_id', 'lti_deployment_id',
})
PLATFORM_ID_VALUE_REGEX = re.compile(r'^(?:https?://purl\.imsglobal\.org/|[a-z]+-v1:|lb:|lib:)')

PUBLIC_JWK_MEMBERS = frozenset({
    'kty', 'use', 'key_ops', 'alg', 'kid', 'n', 'e', 'crv', 'x', 'y', 'x5u', 'x5c', 'x5t', 'x5t#S256',
})

# The token endpoint takes large bodies from anyone, so a search over a text must take linear time. That is why JWTs and
# emails are found in two steps instead of with one expression that retries from every character.
JWT_REGEX = re.compile(r'eyJ[\w-]+\.[\w-]+\.[\w-]*')
JWT_START = 'eyJ'
DOTTED_RUN_REGEX = re.compile(r'[\w.-]+')
BEARER_REGEX = re.compile(r'\bbearer\s+\S+', re.IGNORECASE)
EMAIL_DOMAIN_REGEX = re.compile(r'(@|%40)(?:[\w-]+\.)+[A-Za-z]{2,}')
REVERSED_EMAIL_LOCAL_REGEX = re.compile(r'[\w.+%-]+')
QUERY_PARAMETER_REGEX = re.compile(r'(?:^|(?<=[?&]))([^=&?#\s]+)=([^&#\s]+)')
# "type@..." and "block@..." inside a usage key look like the local part of an email.
USAGE_KEY_PART_REGEX = re.compile(r'(?:^|\+|%2B)(?:type|block)$', re.IGNORECASE)
COMMENT_TOKEN_REGEX = re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,31}')

# Messages of these exceptions describe the protocol failure and hold no learner data. Others are logged by class only.
SAFE_MESSAGE_MODULES = (
    'jwt.', 'urllib.error', 'lti_consumer.exceptions', 'lti_consumer.lti_1p3.exceptions', 'rest_framework.exceptions',
)

_UNSET = object()
_context = ContextVar('lti_traffic_context', default=None)
_sequence = itertools.count(1)


def never_raises(func):
    """
    Return `func` wrapped so that any exception becomes a warning and a `None` result.

    Only the exception class is logged, because the message could hold the data being redacted.
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning('LTI traffic log failed in %s: %s.', func.__name__, type(exc).__name__)
            return None
    return wrapper


# Settings

class TrafficLogConfig:
    """
    Validated values of the `LTI_TRAFFIC_LOG` setting.
    """
    def __init__(self, raw):
        match = raw.get('MATCH') or {}
        self.match = {
            key: _match_values(match.get(key))
            for key in ('TOOL_HOSTS', 'CLIENT_IDS', 'EXTERNAL_IDS', 'CONFIG_IDS')
        }
        self.match['TOOL_HOSTS'] = sorted({
            _host(value if '//' in value else f'//{value}') for value in self.match['TOOL_HOSTS']
        } - {''})
        self.max_body_chars = _positive_int(raw.get('MAX_BODY_CHARS'), DEFAULT_MAX_BODY_CHARS)
        self.max_line_bytes = max(
            MIN_LINE_BYTES,
            min(MAX_LINE_BYTES, _positive_int(raw.get('MAX_LINE_BYTES'), MAX_LINE_BYTES)),
        )
        self.log_comment_text = raw.get('LOG_COMMENT_TEXT') is True


def _match_values(values):
    """
    Return a `MATCH` list as sorted, non-empty strings.
    """
    if isinstance(values, str):
        values = [values]
    return sorted({str(value).strip() for value in values or []} - {''})


def _positive_int(value, default):
    """
    Return `value` when it is a positive integer, else `default`.
    """
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def _is_before(until):
    """
    Return whether now is before the ISO 8601 value `until`. A value that can't be parsed counts as passed.
    """
    try:
        parsed = datetime.fromisoformat(str(until or '').strip())
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < parsed


@never_raises
def get_active_config():
    """
    Return the `TrafficLogConfig` when the traffic log is on right now, else `None`.

    The waffle flag is looked up last, so that a platform without the setting never pays for the lookup.
    """
    raw = getattr(settings, 'LTI_TRAFFIC_LOG', None)
    if not raw or not _is_before(raw.get('ENABLED_UNTIL')):
        return None
    if not compat.get_traffic_log_waffle_flag().is_enabled():
        return None
    return TrafficLogConfig(raw)


# Matching

def _host(url):
    """
    Return the lowercase host name of `url`, or an empty string.
    """
    try:
        return (urlsplit(str(url or '').strip()).hostname or '').lower()
    except ValueError:
        return ''


def _external_config_urls(external_config):
    """
    Return the tool URLs of an external configuration.
    """
    return [
        external_config.get('lti_1p3_oidc_url'),
        external_config.get('lti_1p3_launch_url'),
        external_config.get('lti_1p3_tool_keyset_url'),
        external_config.get('lti_advantage_deep_linking_launch_url'),
    ]


def _tool_urls(lti_config):
    """
    Return the tool URLs of an `LtiConfiguration`, read from wherever it stores them.
    """
    if lti_config.config_store == lti_config.CONFIG_EXTERNAL:
        return _external_config_urls(lti_config.external_config or {})
    source = lti_config
    if lti_config.config_store == lti_config.CONFIG_ON_XBLOCK:
        source = compat.load_enough_xblock(lti_config.location)
    return [
        source.lti_1p3_oidc_url,
        source.lti_1p3_launch_url,
        source.lti_1p3_tool_keyset_url,
        source.lti_advantage_deep_linking_launch_url,
    ]


def _describe_config(lti_config):
    """
    Return the identifying fields of an `LtiConfiguration`. Keys and secrets are never read.
    """
    client_id = lti_config.lti_1p3_client_id
    if lti_config.config_store == lti_config.CONFIG_EXTERNAL:
        client_id = (lti_config.external_config or {}).get('lti_1p3_client_id')
    return {
        'pk': lti_config.pk,
        'config_id': str(lti_config.config_id),
        'config_store': lti_config.config_store,
        'external_id': lti_config.external_id,
        'location': str(lti_config.location) if lti_config.location else None,
        'client_id': client_id,
    }


def _is_match(conf, facts, get_urls):
    """
    Return whether the configuration described by `facts` is selected by the `MATCH` lists.

    `get_urls` is only called when no id matches and the host result is not cached, because it can load a block.
    """
    match = conf.match
    if (
        facts['client_id'] in match['CLIENT_IDS'] or
        facts['external_id'] in match['EXTERNAL_IDS'] or
        facts['config_id'] in match['CONFIG_IDS']
    ):
        return True
    if not match['TOOL_HOSTS']:
        return False

    cache_key = get_cache_key(
        app='lti',
        key='traffic_log_match',
        config=facts['pk'] or facts['external_id'],
        hosts=json.dumps(match['TOOL_HOSTS']),
    )
    cached = TieredCache.get_cached_response(cache_key)
    if cached.is_found:
        return cached.value
    result = any(_host(url) in match['TOOL_HOSTS'] for url in get_urls())
    TieredCache.set_all_tiers(cache_key, result, django_cache_timeout=MATCH_CACHE_TIMEOUT)
    return result


# Redaction

def _replace_jwt(match):
    """
    Return a run of dotted segments without the JWT in it and what follows the JWT.
    """
    run = match.group()
    start = run.find(JWT_START)
    if start < 0 or run.count('.', start) < 2:
        return run
    return f'{run[:start]}[REDACTED:jwt]'


def _replace_emails(text):
    """
    Return `text` with email addresses, also URL-encoded ones, replaced.
    """
    is_usage_key = '-v1:' in text or '-v1%3a' in text.lower()
    pieces = []
    end = 0
    for domain in EMAIL_DOMAIN_REGEX.finditer(text):
        before = text[end:domain.start()]
        reversed_local = REVERSED_EMAIL_LOCAL_REGEX.match(before[::-1])
        local_length = reversed_local.end() if reversed_local else 0
        local = before[len(before) - local_length:]
        if not local or (is_usage_key and USAGE_KEY_PART_REGEX.search(local)):
            # Not an email, but what follows the separator can be the local part of the next one.
            pieces.append(text[end:domain.end(1)])
            end = domain.end(1)
        else:
            pieces.extend([before[:len(before) - local_length], '[REDACTED:email]'])
            end = domain.end()
    return ''.join(pieces) + text[end:]


def _key_name(key):
    """
    Return `key` reduced to lowercase letters and digits, as the key name sets hold them.
    """
    return re.sub(r'[^a-z0-9]', '', key.lower())


def _hash_id(value):
    """
    Return the keyed hash that stands for the learner identifier `value`, so that records can still be joined.

    A value that is already a hash or the marker is returned unchanged. A value that can't be hashed becomes the
    marker, never the input.
    """
    try:
        text = str(value)
        if text == LEARNER_ID_MARKER or HASHED_ID_REGEX.fullmatch(text):
            return text
        return f"hashed:{salted_hmac(LEARNER_ID_SALT, text, algorithm='sha256').hexdigest()[:32]}"
    except Exception as exc:  # pylint: disable=broad-except
        log.warning('LTI traffic log could not hash a learner id: %s.', type(exc).__name__)
        return LEARNER_ID_MARKER


def _hash_learner_value(value):
    """
    Return the replacement of the value of a learner id key. A list is hashed item by item.
    """
    if isinstance(value, (list, tuple)):
        return [_hash_learner_value(item) for item in value]
    if value in (None, ''):
        return value
    if isinstance(value, (str, int, float, Promise, uuid.UUID, Decimal)):
        return _hash_id(value)
    return LEARNER_ID_MARKER


class Redactor:
    """
    Builds JSON-safe copies of values with personal data and credentials removed. The input is never changed.

    Arguments:
        known_values (iterable): the learner's name, email and username when the launch data is available
        log_comment_text (bool): keep the text of comments instead of their structure
        client_id (str): the client id of the tool, which is the only `sub` that is not hashed
    """
    def __init__(self, known_values=(), log_comment_text=False, client_id=None):
        self.known_values = []
        self.add_known_values(known_values)
        self.learner_ids = set()
        self.log_comment_text = log_comment_text
        self.client_id = client_id

    def add_known_values(self, values):
        """
        Add names, emails and usernames to look for.
        """
        self.known_values += [
            value.strip().casefold() for value in values
            if isinstance(value, str) and len(value.strip()) >= MIN_KNOWN_VALUE_LENGTH
        ]

    def add_learner_ids(self, *values):
        """
        Add learner ids, to be replaced with their hash also where no key name points at them.
        """
        self.learner_ids.update(
            str(value) for value in values if isinstance(value, (str, int)) and str(value)
        )

    def redact(self, value, key=None, in_custom=False, in_platform=False):
        """
        Return the redacted copy of `value`, which was found under `key`.

        `in_custom` marks custom parameters, where any occurrence of a known value is removed. `in_platform` marks the
        platform claim, where `name` is the name of the site.
        """
        if key is not None:
            replaced = self._redact_by_key(value, key, in_platform)
            if replaced is not _UNSET:
                return replaced

        if isinstance(value, dict):
            return self._redact_dict(value, in_custom, in_platform)
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self.redact(child, None, in_custom, in_platform) for child in value]
        if value is None or isinstance(value, (bool, int)):
            return _hash_id(value) if in_custom and str(value) in self.learner_ids else value
        if isinstance(value, float):
            return value if math.isfinite(value) else str(value)
        if isinstance(value, (str, Promise)):
            value = str(value)
            if JWT_REGEX.fullmatch(value):
                return self.decode_jwt(value)
            value = self._redact_json_text(value, in_custom, in_platform)
            return self.scrub(value, in_custom, is_platform_id=key in PLATFORM_ID_KEYS)
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if isinstance(value, (OpaqueKey, uuid.UUID, Decimal)):
            return str(value)
        # The text form of an unknown object, such as a user, could be personal data.
        return f'[UNSUPPORTED:{type(value).__name__}]'

    def _redact_dict(self, value, in_custom, in_platform):
        """
        Return the redacted copy of a dictionary.

        A learner id under one of its keys is also replaced in its other values, such as the comment of a results row.
        It is forgotten afterwards, so that the cost of a long results list does not grow with the square of its length.
        """
        outer_ids = self.learner_ids
        self.learner_ids = set(outer_ids)
        self.add_learner_ids(*(
            child for child_key, child in value.items() if _key_name(str(child_key)) in LEARNER_ID_KEYS
        ))
        try:
            return {
                self.scrub(str(child_key), in_custom): self.redact(
                    child,
                    key=str(child_key),
                    in_custom=in_custom or child_key in CUSTOM_CLAIM_KEYS,
                    in_platform=in_platform or child_key == PLATFORM_CLAIM_KEY,
                )
                for child_key, child in value.items()
            }
        finally:
            self.learner_ids = outer_ids

    def _redact_by_key(self, value, key, in_platform):
        """
        Return the replacement required by the key name, or `_UNSET` when the key is not sensitive.
        """
        name = _key_name(key)
        if name == 'comment':
            return self.comment(value)
        if value in (None, ''):
            return _UNSET
        if name in LEARNER_ID_KEYS or (name == 'sub' and (not self.client_id or value != self.client_id)):
            return _hash_learner_value(value)
        if name in JWT_KEYS:
            return self.decode_jwt(value)
        if name in SECRET_KEYS or key in SECRET_CLAIM_KEYS or name.endswith(SECRET_KEY_SUFFIXES):
            return '[REDACTED:credential]'
        if name.endswith(USERNAME_KEY_SUFFIX):
            return '[REDACTED:username]'
        if name.endswith(EMAIL_KEY_SUFFIXES):
            return '[REDACTED:email]'
        if not in_platform and (name in NAME_KEYS or name.endswith(NAME_KEY_SUFFIXES)):
            return '[REDACTED:name]'
        if name in PERSONAL_KEYS or name.startswith(PERSONAL_KEY_PREFIX) or key in PERSONAL_CLAIM_KEYS:
            return '[REDACTED:personal]'
        return _UNSET

    def _redact_json_text(self, text, in_custom, in_platform):
        """
        Return `text` with the JSON object or list it holds redacted. Any other text is returned as is.
        """
        if text.lstrip()[:1] not in ('{', '['):
            return text
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        redacted = self.redact(parsed, None, in_custom, in_platform)
        return text if redacted == parsed else json.dumps(redacted)

    def _redact_query_parameter(self, match):
        """
        Return a `key=value` pair of a query string or form body, without its value when the key is sensitive.
        """
        key, value = match.groups()
        key_name = unquote_plus(key)
        if _key_name(key_name) in LEARNER_ID_KEYS | {'sub'}:
            # Hashed as decoded, so that it equals the hash of the same id found elsewhere.
            value = unquote_plus(value)
        replaced = self._redact_by_key(value, key_name, in_platform=False)
        if replaced is _UNSET:
            return match.group()
        return f'{key}={replaced if isinstance(replaced, str) else "[REDACTED]"}'

    def scrub(self, text, in_custom=False, is_platform_id=False):
        """
        Return `text` with tokens, email addresses, sensitive query parameters, known values and learner ids removed.
        """
        # Before the email search, which would otherwise take an id that looks like an email out of its URL.
        text = RESULTS_USER_REGEX.sub(lambda match: match.group(1) + _hash_id(unquote(match.group(2))), text)
        text = BEARER_REGEX.sub('[REDACTED:bearer]', DOTTED_RUN_REGEX.sub(_replace_jwt, text))
        text = _replace_emails(QUERY_PARAMETER_REGEX.sub(self._redact_query_parameter, text))
        is_platform_value = not in_custom and (is_platform_id or PLATFORM_ID_VALUE_REGEX.match(text))
        if not is_platform_value and self._has_known_value(text, whole_words=not in_custom):
            return '[REDACTED:pii-match]'
        return self._replace_learner_ids(text, exact_short_ids=in_custom)

    def _replace_learner_ids(self, text, exact_short_ids):
        """
        Return `text` with the added learner ids, plain or URL-encoded, replaced by their hash.

        An id under `MIN_TOKEN_ID_LENGTH` is only replaced when `exact_short_ids` is set and it is the whole text.
        """
        for learner_id in sorted(self.learner_ids, key=len, reverse=True):
            if len(learner_id) < MIN_TOKEN_ID_LENGTH:
                if exact_short_ids and text == learner_id:
                    return _hash_id(learner_id)
                continue
            forms = {
                learner_id,
                quote(learner_id, safe='', errors='replace'),
                quote_plus(learner_id, errors='replace'),
            }
            for form in forms:
                if form in text:
                    text = re.sub(rf'{ID_START}{re.escape(form)}(?![^\W_])', _hash_id(learner_id), text)
        return text

    def _has_known_value(self, text, whole_words):
        """
        Return whether `text`, as is or URL-decoded, contains a known name, email or username.

        Outside custom parameters only whole words count, so that a short username does not blank unrelated values.
        """
        haystacks = {text.casefold(), unquote_plus(text).casefold()}
        for known in self.known_values:
            pattern = re.escape(known)
            if whole_words:
                pattern = rf'(?<![^\W_]){pattern}(?![^\W_])'
            if any(re.search(pattern, haystack) for haystack in haystacks):
                return True
        return False

    def comment(self, value):
        """
        Return the structure of an AGS comment: keys and scalar values are kept, free text becomes its length.
        """
        if value is None or isinstance(value, (bool, int, float)):
            return self.redact(value)
        if isinstance(value, (dict, list, tuple)):
            return {'kind': 'json', 'value': self._comment_json(value)}

        text = str(value)
        if not text:
            return {'kind': 'empty'}
        if self.log_comment_text:
            return self.scrub(text, in_custom=True)
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            return {'kind': 'json', 'len': len(text), 'value': self._comment_json(parsed)}
        if self._is_token(text):
            return self._replace_learner_ids(text, exact_short_ids=True)
        return {
            'kind': 'text',
            'len': len(text),
            'lines': len(text.splitlines()),
            'has_digits': any(char.isdigit() for char in text),
        }

    def _comment_json(self, value, key=None):
        """
        Return the structure of a JSON comment.
        """
        if key is not None:
            replaced = self._redact_by_key(value, key, in_platform=False)
            if replaced is not _UNSET:
                return replaced
        if isinstance(value, dict):
            return {
                self.scrub(str(child_key), in_custom=True): self._comment_json(child, str(child_key))
                for child_key, child in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self._comment_json(child) for child in value]
        if isinstance(value, str):
            if not self._is_token(value):
                return {'str_len': len(value)}
            return self._replace_learner_ids(self.redact(value), exact_short_ids=True)
        return self.redact(value)

    def _is_token(self, text):
        """
        Return whether `text` looks like an identifier or enum value rather than free text.
        """
        return bool(COMMENT_TOKEN_REGEX.fullmatch(text)) and text.casefold() not in self.known_values

    def decode_jwt(self, token):
        """
        Return the redacted header and claims of a JWT. The signature and the raw token are dropped.
        """
        if not isinstance(token, str):
            return '[REDACTED:credential]'
        parts = token.split('.')
        try:
            header, claims = (_decode_jwt_segment(part) for part in parts[:2])
        except ValueError:
            return {'undecodable': True, 'len': len(token)}
        return {'header': self.redact(header), 'claims': self.redact(claims)}


def _decode_jwt_segment(segment):
    """
    Return the JSON object in a base64url encoded JWT segment. Raises `ValueError` when it isn't one.
    """
    decoded = json.loads(base64.urlsafe_b64decode(segment + '=' * (-len(segment) % 4)))
    if not isinstance(decoded, dict):
        raise ValueError('Not a JSON object.')
    return decoded


def _public_keys(keyset):
    """
    Return the public members of each key in a JWKS dictionary.
    """
    return {
        'keys': [
            {member: value for member, value in key.items() if member in PUBLIC_JWK_MEMBERS}
            for key in keyset.get('keys') or []
        ]
    }


def _describe_error(exc, redactor):
    """
    Return the class of `exc` and of its causes, with the message where it holds no learner data.
    """
    chain = []
    while exc is not None and len(chain) < MAX_ERROR_CHAIN:
        entry = {'class': type(exc).__name__}
        has_safe_message = (
            isinstance(exc, KeyError) or f'{type(exc).__module__}.'.startswith(SAFE_MESSAGE_MODULES)
        ) and not any(isinstance(arg, TracebackType) for arg in exc.args)
        if has_safe_message:
            entry['message'] = redactor.scrub(str(exc), in_custom=True)
        if isinstance(getattr(exc, 'code', None), int):
            entry['code'] = exc.code
        chain.append(entry)
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if not chain:
        return None
    error = chain[0]
    if chain[1:]:
        error['causes'] = chain[1:]
    return error


# Records

def _timestamp():
    """
    Return the current UTC time with microseconds.
    """
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _to_line(record):
    """
    Return `record` as one ASCII JSON line that starts with the `edl_lti_traffic` marker.
    """
    return '{"edl_lti_traffic": 1, ' + json.dumps(record, sort_keys=True, ensure_ascii=True)[1:]


def split_record(record, max_line_bytes):
    """
    Return the lines for `record`: one line when it fits, else numbered parts.

    Joining the `chunk` values of the parts in order gives back the line of the whole record.
    """
    whole = _to_line({**record, 'part': 1, 'parts_total': 1})
    if len(whole) <= max_line_bytes:
        return [whole]

    envelope = {
        key: record[key] for key in ('logger', 'rec_id', 'corr_id', 'event', 'kind', 'ts', 'seq')
    }
    # Room is reserved for the longest possible part numbers, which are not known yet.
    widest = _to_line({**envelope, 'chunk': '', 'part': len(whole), 'parts_total': len(whole)})
    budget = max_line_bytes - len(widest)

    chunks = []
    start = 0
    while start < len(whole):
        size = budget
        while True:
            chunk = whole[start:start + size]
            overflow = len(json.dumps(chunk)) - 2 - budget
            if overflow <= 0:
                break
            # A removed character frees one or two bytes, so half the overflow can't remove too much.
            size = min(size, len(chunk)) - math.ceil(overflow / 2)
        chunks.append(chunk)
        start += len(chunk)

    return [
        _to_line({**envelope, 'chunk': chunk, 'part': number, 'parts_total': len(chunks)})
        for number, chunk in enumerate(chunks, start=1)
    ]


def _learner_values(launch_data):
    """
    Return the name, email and username of the learner in `launch_data`.

    The launch data only has the values that are shared with the tool, but a custom parameter can hold any of them, so
    they are read from the user as well.
    """
    values = [launch_data.name, launch_data.email, launch_data.preferred_username]
    try:
        user = get_user_model().objects.filter(pk=launch_data.user_id).first()
    except ValueError:
        # The launch data accepts ids that are not numbers.
        user = None
    if user:
        values += [user.get_username(), user.email, user.get_full_name()]
        values.append(getattr(getattr(user, 'profile', None), 'name', None))
    return values


class TrafficContext:
    """
    State of the request being logged. Nothing is written until `config` is set, which means the tool is matched.
    """
    def __init__(self, conf, kind, request=None):
        self.conf = conf
        self.kind = kind
        self.request = request
        self.corr_id = uuid.uuid4().hex
        self.received_at = _timestamp()
        self.started = time.monotonic()
        self.redactor = Redactor(log_comment_text=conf.log_comment_text)
        self.config = None
        self.request_written = False
        self.body = _UNSET
        self.line_item = _UNSET
        self.previous_score = _UNSET
        self.error = None
        self.result = {}

    def bind(self, facts, get_urls, launch_data=None):
        """
        Attach the LTI configuration when the setting selects it, with the learner values to look for while redacting.
        """
        if _is_match(self.conf, facts, get_urls):
            self.redactor.client_id = facts['client_id']
            if launch_data:
                self.redactor.add_known_values(_learner_values(launch_data))
                self.redactor.add_learner_ids(launch_data.external_user_id, launch_data.user_id)
            self.config = facts

    def bind_model(self, lti_config, launch_data=None):
        """
        Attach an `LtiConfiguration`, and the launch data when there is one.
        """
        self.bind(_describe_config(lti_config), lambda: _tool_urls(lti_config), launch_data)

    def write(self, event, direction, kind=None, ts=None, body=None, **fields):
        """
        Write one record to the traffic logger.
        """
        redacted_body = self.redactor.redact(body)
        serialized = json.dumps(redacted_body, sort_keys=True, ensure_ascii=True)
        is_truncated = len(serialized) > self.conf.max_body_chars
        record = {
            'logger': traffic_logger.name,
            'v': RECORD_VERSION,
            'rec_id': uuid.uuid4().hex,
            'corr_id': self.corr_id,
            'event': event,
            'kind': kind or self.kind,
            'direction': direction,
            'ts': ts or _timestamp(),
            'seq': next(_sequence),
            'pod': socket.gethostname(),
            'pid': os.getpid(),
            'lti_config': self.config,
            'body': serialized[:self.conf.max_body_chars] if is_truncated else redacted_body,
            'body_len': 0 if body is None else len(serialized),
            'body_truncated': is_truncated,
            **fields,
        }
        for line in split_record(record, self.conf.max_line_bytes):
            traffic_logger.info(line)

    @never_raises
    def write_request(self):
        """
        Write the request record once.

        The body is read here, after the view has read it, because a second read of a body that can't be parsed
        succeeds with empty data and would hide the error from the view. A failure here doesn't stop the caller from
        writing the response record.
        """
        if self.request_written:
            return
        self.request_written = True
        self.write(
            'request',
            TOOL_TO_PLATFORM,
            ts=self.received_at,
            body=self._request_body(),
            headers=self._request_headers(),
            auth=self._request_auth(),
            query=self.redactor.redact(_flatten(self.request.GET)),
            **self._request_line(),
            **self._line_item_fields(),
        )

    def write_response(self, status, body, content_type=None):
        """
        Write the response record.
        """
        fields = self._line_item_fields()
        if self.previous_score is not _UNSET:
            fields['prev'] = self.redactor.redact(self.previous_score)
        self.write(
            'response',
            PLATFORM_TO_TOOL,
            body=body,
            headers={'Content-Type': content_type},
            status=status,
            duration_ms=self.elapsed_ms(self.started),
            error=self.error,
            **self._request_line(),
            **fields,
        )

    @never_raises
    def write_score_persistence(self, body):
        """
        Write what was stored for a score. It is called after the commit, when the request scope has already ended.
        """
        self.write(
            'ags.score.persistence',
            TOOL_TO_PLATFORM,
            kind='ags.score.persistence',
            body={**body, 'transaction_committed': True},
        )

    @staticmethod
    def elapsed_ms(started):
        """
        Return the milliseconds since the monotonic time `started`.
        """
        return round((time.monotonic() - started) * 1000)

    def _request_line(self):
        return {'method': self.request.method, 'path': self.redactor.scrub(self.request.path)}

    def _line_item_fields(self):
        if self.line_item is _UNSET:
            return {}
        return {'line_item': self.redactor.redact(self.line_item)}

    def _request_body(self):
        """
        Return the parsed request body, or a marker with its length when it can't be parsed.
        """
        if self.body is not _UNSET:
            return self.body
        if self.request.method not in ('POST', 'PUT', 'PATCH'):
            return None
        if self.kind == 'token':
            # Parsed like the token endpoint does, whatever the content type is.
            return dict(parse_qsl(self.request.body.decode('utf-8', 'replace'), keep_blank_values=True))
        if self.kind in BROWSER_KINDS:
            return _flatten(self.request.POST)
        return {'unparsed': True, 'len': self.request.META.get('CONTENT_LENGTH')}

    def _request_headers(self):
        """
        Return the request headers without credentials. Requests from a browser keep only the content headers.
        """
        headers = self.request.headers
        is_browser = (
            self.kind in BROWSER_KINDS or
            'Cookie' in headers or
            'Mozilla/' in headers.get('User-Agent', '')
        )
        if is_browser:
            kept = {name: value for name, value in headers.items() if name.lower() in BROWSER_HEADERS}
        else:
            kept = {
                name: value for name, value in headers.items()
                if name.lower() not in DROPPED_HEADERS and not SECRET_HEADER_REGEX.search(name)
            }
            forwarded_for = headers.get('X-Forwarded-For', '').split(',')[0].strip()
            kept['client_ip'] = forwarded_for or self.request.META.get('REMOTE_ADDR')
        return self.redactor.redact(kept)

    def _request_auth(self):
        """
        Return the scheme and the decoded token of the `Authorization` header.
        """
        parts = self.request.headers.get('Authorization', '').split()
        if not parts:
            return None
        if parts[0].lower() not in AUTH_SCHEMES:
            return {'scheme': '[UNKNOWN]'}
        auth = {'scheme': parts[0]}
        if parts[0].lower() == 'bearer' and len(parts) > 1:
            auth.update(self.redactor.decode_jwt(parts[1]))
        return auth


def _flatten(query_dict):
    """
    Return a `QueryDict` as a dictionary, with a list only for keys sent more than once.
    """
    return {key: values if len(values) > 1 else values[0] for key, values in query_dict.lists() if values}


def _matched_context():
    """
    Return the context of the current request when its tool is matched, else `None`.
    """
    context = _context.get()
    return context if context and context.config else None


# Request scope

@never_raises
def _start(kind, request):
    """
    Return a new context when the traffic log is on, else `None`.
    """
    conf = get_active_config()
    return TrafficContext(conf, kind, request) if conf else None


def _status_for(exc):
    """
    Return the status Django answers with when a view raises `exc`.
    """
    if isinstance(exc, Http404):
        return 404
    if isinstance(exc, PermissionDenied):
        return 403
    if isinstance(exc, SuspiciousOperation):
        return 400
    return 500


@never_raises
def _finish_with_error(context, exc):
    """
    Write the records of a request whose view raised `exc`.
    """
    if context.config:
        context.write_request()
        context.error = _describe_error(exc, context.redactor)
        context.write_response(_status_for(exc), context.result or None)


@never_raises
def _finish(context, response):
    """
    Write the records of a request that got `response`.
    """
    if not context.config:
        return
    context.write_request()
    body = context.result
    content_type = response.get('Content-Type')
    if hasattr(response, 'data'):
        body = response.data
        content_type = getattr(response, 'accepted_media_type', None) or content_type
    elif context.kind == 'keyset':
        body = _public_keys(json.loads(response.content))
    elif context.kind == 'token':
        body = json.loads(response.content)
    context.write_response(response.status_code, body, content_type)


def lti_traffic_logged(kind):
    """
    Return a view decorator that logs the request and the response once the view has bound a matching configuration.

    Exceptions raised by the view are logged and raised again unchanged.
    """
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            context = _start(kind, request)
            if context is None:
                return view(request, *args, **kwargs)
            token = _context.set(context)
            try:
                response = view(request, *args, **kwargs)
                _finish(context, response)
                return response
            except Exception as exc:
                _finish_with_error(context, exc)
                raise
            finally:
                _context.reset(token)
        return wrapper
    return decorator


# Hooks

def _get_model(name):
    """
    Return a model of this app. The models import the key handlers, which import this module.
    """
    return apps.get_model('lti_consumer', name)


@never_raises
def bind_config(lti_config, launch_data=None):
    """
    Attach an `LtiConfiguration`, and the launch data when there is one, to the current request.
    """
    context = _context.get()
    if context:
        context.bind_model(lti_config, launch_data)


@never_raises
def bind_external_config(external_id, external_config):
    """
    Attach a configuration that only exists in an external service to the current request.
    """
    context = _context.get()
    if context:
        facts = {
            'pk': None,
            'config_id': None,
            'config_store': 'CONFIG_EXTERNAL',
            'external_id': external_id,
            'location': None,
            'client_id': external_config.get('lti_1p3_client_id'),
        }
        context.bind(facts, lambda: _external_config_urls(external_config))


@never_raises
def bind_ags_request(action, lti_config_pk, line_item_pk=None, user_id=None):
    """
    Attach the configuration and line item named in the URL of an AGS request to the current request.

    `user_id` is the learner named in the URL, so that the id is also hashed where it appears in other text.

    They are looked up by primary key here because authentication, which also loads them, can fail.
    """
    context = _context.get()
    if not context:
        return
    context.kind = f"ags.{action or 'unknown'}"
    context.redactor.add_learner_ids(user_id)
    try:
        lti_config = _get_model('LtiConfiguration').objects.filter(pk=lti_config_pk).first()
    except ValueError:
        # The URL accepts ids that are not numbers.
        return
    if not lti_config:
        return
    context.bind_model(lti_config)
    if not context.config or line_item_pk is None:
        return
    try:
        line_item = _get_model('LtiAgsLineItem').objects.filter(
            lti_configuration=lti_config,
            pk=line_item_pk,
        ).first()
    except ValueError:
        line_item = None
    context.line_item = _describe_line_item(line_item)


def _describe_line_item(line_item):
    """
    Return the fields of an `LtiAgsLineItem` under their AGS names, or `None`.
    """
    if line_item is None:
        return None
    return {
        'id': line_item.pk,
        'label': line_item.label,
        'tag': line_item.tag,
        'resourceId': line_item.resource_id,
        'resourceLinkId': line_item.resource_link_id,
        'scoreMaximum': line_item.score_maximum,
        'startDateTime': line_item.start_date_time,
        'endDateTime': line_item.end_date_time,
    }


def _describe_score(score):
    """
    Return the fields of an `LtiAgsScore` under their AGS names, or `None`.
    """
    if score is None:
        return None
    return {
        'userId': score.user_id,
        'scoreGiven': score.score_given,
        'scoreMaximum': score.score_maximum,
        'timestamp': score.timestamp,
        'activityProgress': score.activity_progress,
        'gradingProgress': score.grading_progress,
        'comment': score.comment,
    }


@never_raises
def log_request(body):
    """
    Write the request record now, with the `body` the view has already parsed.
    """
    context = _matched_context()
    if context:
        context.body = body
        context.redactor.add_learner_ids(*(
            source.get('userId') for source in (body, getattr(context.request, 'GET', None)) if hasattr(source, 'get')
        ))
        context.write_request()


@never_raises
def note_previous_score(score):
    """
    Remember the stored score that this request is about to overwrite, or `None` for a first score.
    """
    context = _matched_context()
    if context:
        context.previous_score = _describe_score(score)


@never_raises
def log_score_persistence(score):
    """
    Write, once the database has committed, how the saved `score` changed the stored one.

    A transaction that is rolled back writes no record. `note_previous_score` has to be called before the save.
    """
    context = _matched_context()
    if not context or context.previous_score is _UNSET:
        return
    previous = context.previous_score
    incoming = _describe_score(score)
    fields = ('scoreGiven', 'scoreMaximum', 'timestamp')
    body = {
        'lti_config_id': context.config['pk'],
        'line_item_id': score.line_item_id,
        'score_record_id': score.pk,
        'learner_ref': score.user_id,
        'operation': 'created' if previous is None else 'updated',
        'previous': None if previous is None else {field: previous[field] for field in fields},
        'incoming': {field: incoming[field] for field in fields},
        'numeric_value_changed': None if previous is None else any(
            previous[field] != incoming[field] for field in ('scoreGiven', 'scoreMaximum')
        ),
    }
    transaction.on_commit(lambda: context.write_score_persistence(body))


@never_raises
def note_result(result, **details):
    """
    Remember the outcome of a view that answers with a page, since the page itself is not logged.
    """
    context = _matched_context()
    if context:
        context.result = {'result': result, **details}


@never_raises
def note_error(exc):
    """
    Remember an exception that the view turns into a response.
    """
    context = _matched_context()
    if context:
        context.error = _describe_error(exc, context.redactor)


@never_raises
def log_login_start(launch_data, oidc_url, parameters):
    """
    Write the parameters of the OIDC login request that the browser will send to the tool.

    This runs outside the request scope, so it is joined to the launch by `lti_message_hint`.
    """
    conf = get_active_config()
    if not conf:
        return
    lti_config = _get_model('LtiConfiguration').objects.filter(config_id=launch_data.config_id).first()
    if not lti_config:
        return
    context = TrafficContext(conf, 'oidc.login_start')
    context.bind_model(lti_config, launch_data)
    if context.config:
        context.write(
            'outbound',
            PLATFORM_TO_TOOL,
            body={'url': oidc_url, 'message_type': launch_data.message_type, 'parameters': parameters},
        )


@never_raises
def log_id_token(launch_url, launch_request):
    """
    Write the claims of the signed launch message that the browser will post to the tool.
    """
    context = _matched_context()
    if context:
        context.write_request()
        context.write(
            'outbound',
            PLATFORM_TO_TOOL,
            kind='launch.id_token',
            body={'url': launch_url, **launch_request},
        )


@never_raises
def tool_keyset_fetch_started():
    """
    Write the pending request record, so that it is not lost if the fetch hangs, and return the start time.
    """
    context = _matched_context()
    if context:
        context.write_request()
    return time.monotonic()


@never_raises
def log_tool_keyset(url, started, jwk_set=None, error=None):
    """
    Write the outcome of fetching the tool's public keys, as part of the request that needed them.
    """
    context = _matched_context()
    if not context:
        return
    keys = [getattr(key, '_jwk_data', {}) for key in jwk_set.keys] if jwk_set else []
    context.write(
        'outbound',
        PLATFORM_TO_TOOL,
        kind='tool_keyset',
        body={'url': url, 'ok': error is None, **_public_keys({'keys': keys})},
        duration_ms=context.elapsed_ms(started),
        error=_describe_error(error, context.redactor),
    )


@never_raises
def log_grade_publish(outcome, score, normalized_score=None, max_score=None, error=None):
    """
    Write what happened to a stored AGS `score` on its way to the gradebook.
    """
    context = _matched_context()
    if context:
        context.write(
            'grade_publish',
            TOOL_TO_PLATFORM,
            kind='grade_publish',
            body={
                'outcome': outcome,
                'normalized_score': normalized_score,
                'max_score': max_score,
                'score': _describe_score(score),
            },
            line_item=context.redactor.redact(_describe_line_item(score.line_item)),
            error=_describe_error(error, context.redactor),
        )
