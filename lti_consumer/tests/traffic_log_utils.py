"""
Helpers shared by the tests of the LTI 1.3 traffic log.

All values below are synthetic. None of them is a real credential, person or address.
"""
import json
import logging
import re
from collections import defaultdict
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from edx_django_utils.cache import RequestCache

from lti_consumer.plugin import traffic_log

TOOL_HOST = 'tool.example'

# Learner data that must never be written to the traffic log.
LEARNER_NAME = 'Secret Name'
LEARNER_EMAIL = 'secret@example.com'
LEARNER_USERNAME = 'secretuser'
LEARNER_COMMENT = 'secret comment from learner'
BROWSER_IP = '203.0.113.9'
BROWSER_AGENT = 'SecretBrowser/1.0'

# Opaque learner identifiers, which are only written as hashes.
LEARNER_USER_ID = 'learner-opaque-123'
LEARNER_EXTERNAL_ID = 'ext-opaque-456'

PERSONAL_VALUES = (
    LEARNER_NAME, LEARNER_EMAIL, LEARNER_USERNAME, LEARNER_COMMENT, BROWSER_IP, BROWSER_AGENT,
    'SecretBrowser', 'secret%40example.com',
)
JWT_PATTERN = re.compile(r'eyJ[\w-]+\.[\w-]+\.[\w-]+')
BEARER_PATTERN = re.compile(r'Bearer\s+\S', re.IGNORECASE)

AGS_SCOPE = 'https://purl.imsglobal.org/spec/lti-ags/scope/'


def traffic_conf(**changes):
    """
    Return a `LTI_TRAFFIC_LOG` setting that selects `TOOL_HOST`, with `changes` applied.
    """
    conf = {
        'ENABLED_UNTIL': (timezone.now() + timedelta(days=1)).isoformat(),
        'MATCH': {'TOOL_HOSTS': [TOOL_HOST]},
    }
    conf.update(changes)
    return conf


def patch_traffic_flag(enabled=True):
    """
    Return a patcher that makes the traffic log waffle flag answer `enabled`. The flag class needs edx-platform.
    """
    return patch(
        'lti_consumer.plugin.compat.get_traffic_log_waffle_flag',
        **{'return_value.is_enabled.return_value': enabled},
    )


class CaptureHandler(logging.Handler):
    """
    Keeps the message of every record it receives.
    """
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def reassemble(lines):
    """
    Return the records written in `lines` in order, with split records joined back into one.
    """
    records, parts = [], defaultdict(list)
    for line in lines:
        record = json.loads(line)
        if 'chunk' not in record:
            records.append(record)
            continue
        parts[record['rec_id']].append(record)
        if len(parts[record['rec_id']]) == record['parts_total']:
            ordered = sorted(parts[record['rec_id']], key=lambda part: part['part'])
            records.append(json.loads(''.join(part['chunk'] for part in ordered)))
    return records


# Learner ids that must only be written as hashes.
RAW_LEARNER_IDS = (LEARNER_USER_ID, LEARNER_EXTERNAL_ID)


def find_leaks(lines, extra_secrets=()):
    """
    Return what in `lines` must not be there: personal values, raw learner ids, credentials and raw tokens.
    """
    text = '\n'.join(lines)
    leaks = [value for value in (*PERSONAL_VALUES, *RAW_LEARNER_IDS, *extra_secrets) if value and value in text]
    leaks += JWT_PATTERN.findall(text)
    leaks += BEARER_PATTERN.findall(text)
    return leaks


class TrafficLogTestMixin:
    """
    Turns the traffic log on, captures its lines and checks every line after the test.

    Put it before the test case class. `test.py` disables logging, so it is switched back on here. Set
    `self.secrets` to the credentials a test used, to have them checked as well.
    """
    traffic_setting = None

    def setUp(self):
        super().setUp()
        cache.clear()
        RequestCache.clear_all_namespaces()
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)

        self.secrets = []
        self.capture = CaptureHandler()
        traffic_log.traffic_logger.addHandler(self.capture)
        self.addCleanup(traffic_log.traffic_logger.removeHandler, self.capture)
        previous_level = traffic_log.traffic_logger.level
        traffic_log.traffic_logger.setLevel(logging.INFO)
        self.addCleanup(traffic_log.traffic_logger.setLevel, previous_level)

        # Failures inside the traffic log are reported on the module logger. There must be none.
        self.hook_failures = CaptureHandler()
        traffic_log.log.addHandler(self.hook_failures)
        self.addCleanup(traffic_log.log.removeHandler, self.hook_failures)

        setting = override_settings(LTI_TRAFFIC_LOG=self.traffic_setting or traffic_conf())
        setting.enable()
        self.addCleanup(setting.disable)

        flag = patch_traffic_flag()
        flag.start()
        self.addCleanup(flag.stop)

    def tearDown(self):
        if self.check_lines_on_teardown:
            self.assertEqual(find_leaks(self.capture.lines, self.secrets), [])
            for line in self.capture.lines:
                self.assertLessEqual(len(line.encode('utf-8')), traffic_log.MAX_LINE_BYTES)
                self.assertTrue(line.startswith('{"edl_lti_traffic": 1, '))
                self.assertNotIn('\n', line)
            self.assertEqual(self.hook_failures.lines, [])
        self.assertIsNone(traffic_log._context.get())  # pylint: disable=protected-access
        super().tearDown()

    check_lines_on_teardown = True

    def records(self, **filters):
        """
        Return the records written so far, only those whose fields equal `filters`.
        """
        return [
            record for record in reassemble(self.capture.lines)
            if all(record.get(key) == value for key, value in filters.items())
        ]


class ResetSequencesAfterTestMixin:
    """
    For `TransactionTestCase` subclasses: restart the primary key counters after each test.

    Some existing tests expect the first row they create to have id 1, and a flush does not restart the counters.
    """
    def _fixture_teardown(self):
        super()._fixture_teardown()
        for db_name in self._databases_names(include_mirrors=False):
            self._reset_sequences(db_name)
