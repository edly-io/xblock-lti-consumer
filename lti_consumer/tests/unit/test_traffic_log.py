"""
Unit tests for the LTI 1.3 traffic log: the setting check, the tool matcher, the redactor and the record splitter.
"""
import base64
import json
import logging
import random
import sys
import time
from datetime import timedelta
from unittest.mock import Mock, patch

import ddt
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from edx_django_utils.cache import RequestCache

from lti_consumer.models import LtiConfiguration
from lti_consumer.plugin import compat, traffic_log
from lti_consumer.plugin.traffic_log import Redactor, TrafficContext, TrafficLogConfig, _hash_id
from lti_consumer.tests.traffic_log_utils import (
    JWT_PATTERN,
    LEARNER_EMAIL,
    LEARNER_EXTERNAL_ID,
    LEARNER_NAME,
    LEARNER_USERNAME,
    CaptureHandler,
    TrafficLogTestMixin,
    patch_traffic_flag,
    reassemble,
    traffic_conf,
)


def make_jwt(claims, header=None, signature='sigpart'):
    """
    Return an unsigned JWT-shaped string whose third segment is `signature`.
    """
    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
    return '.'.join([encode(header or {'alg': 'RS256', 'typ': 'JWT'}), encode(claims), signature])


def make_facts(**changes):
    """
    Return the facts about an LTI configuration that the matcher reads.
    """
    facts = {
        'pk': 1, 'config_id': 'cfg-1', 'config_store': 'CONFIG_ON_DB', 'external_id': None,
        'location': None, 'client_id': 'client-1',
    }
    facts.update(changes)
    return facts


@ddt.ddt
class TrafficLogSettingTests(TestCase):
    """
    Test when `LTI_TRAFFIC_LOG` and the waffle flag turn the log on.
    """
    def setUp(self):
        super().setUp()
        flag = patch_traffic_flag()
        flag.start()
        self.addCleanup(flag.stop)

    def test_off_when_setting_is_missing(self):
        self.assertIsNone(traffic_log.get_active_config())

    def test_off_when_the_flag_is_off(self):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf()), patch_traffic_flag(False):
            self.assertIsNone(traffic_log.get_active_config())

    @ddt.data(True, False, None)
    def test_enabled_key_is_ignored(self, enabled):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(ENABLED=enabled)):
            self.assertIsNotNone(traffic_log.get_active_config())
            with patch_traffic_flag(False):
                self.assertIsNone(traffic_log.get_active_config())

    @ddt.data(None, '', 'not a date', '2020-01-01T00:00:00Z', 12345)
    def test_off_when_enabled_until_is_missing_invalid_or_past(self, until):
        with override_settings(LTI_TRAFFIC_LOG={**traffic_conf(), 'ENABLED_UNTIL': until}):
            self.assertIsNone(traffic_log.get_active_config())

    def test_off_when_enabled_until_key_is_absent(self):
        conf = traffic_conf()
        del conf['ENABLED_UNTIL']
        with override_settings(LTI_TRAFFIC_LOG=conf):
            self.assertIsNone(traffic_log.get_active_config())

    @ddt.data(None, {}, 'yes')
    def test_flag_is_not_read_when_the_setting_is_unset_or_empty(self, conf):
        with override_settings(LTI_TRAFFIC_LOG=conf), \
                patch('lti_consumer.plugin.compat.get_traffic_log_waffle_flag') as get_flag:
            self.assertIsNone(traffic_log.get_active_config())
        get_flag.assert_not_called()

    def test_flag_is_not_read_when_the_setting_is_missing(self):
        with override_settings():
            from django.conf import settings  # pylint: disable=import-outside-toplevel
            del settings.LTI_TRAFFIC_LOG
            with patch('lti_consumer.plugin.compat.get_traffic_log_waffle_flag') as get_flag:
                self.assertIsNone(traffic_log.get_active_config())
        get_flag.assert_not_called()

    @ddt.data(None, '', 'not a date', '2020-01-01T00:00:00Z', 12345)
    def test_flag_is_not_read_when_enabled_until_is_missing_invalid_or_past(self, until):
        with override_settings(LTI_TRAFFIC_LOG={**traffic_conf(), 'ENABLED_UNTIL': until}), \
                patch('lti_consumer.plugin.compat.get_traffic_log_waffle_flag') as get_flag:
            self.assertIsNone(traffic_log.get_active_config())
        get_flag.assert_not_called()

    def test_flag_is_read_once_with_a_valid_setting(self):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf()), patch_traffic_flag() as get_flag:
            self.assertIsNotNone(traffic_log.get_active_config())
        get_flag.assert_called_once_with()
        get_flag.return_value.is_enabled.assert_called_once_with()

    def enable_logging(self):
        """
        `test.py` disables logging, so switch it back on for the test.
        """
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)

    def test_flag_getter_import_error_turns_the_log_off_with_one_class_only_warning(self):
        self.enable_logging()
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf()), \
                patch('lti_consumer.plugin.compat.get_traffic_log_waffle_flag',
                      side_effect=ImportError('secret module text')), \
                self.assertLogs(traffic_log.log, level='WARNING') as logs:
            self.assertIsNone(traffic_log.get_active_config())
        self.assertEqual(logs.output, ['WARNING:lti_consumer.plugin.traffic_log:'
                                       'LTI traffic log failed in get_active_config: ImportError.'])

    def test_flag_lookup_error_turns_the_log_off_with_one_class_only_warning(self):
        self.enable_logging()
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf()), \
                patch_traffic_flag() as get_flag, \
                self.assertLogs(traffic_log.log, level='WARNING') as logs:
            get_flag.return_value.is_enabled.side_effect = RuntimeError('secret table text')
            self.assertIsNone(traffic_log.get_active_config())
        self.assertEqual(logs.output, ['WARNING:lti_consumer.plugin.traffic_log:'
                                       'LTI traffic log failed in get_active_config: RuntimeError.'])

    def test_on_until_a_future_time(self):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf()):
            self.assertIsInstance(traffic_log.get_active_config(), TrafficLogConfig)

    def test_expiry_switches_the_log_off(self):
        until = timezone.now() + timedelta(minutes=5)
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(ENABLED_UNTIL=until.isoformat())):
            self.assertIsNotNone(traffic_log.get_active_config())
            later = until + timedelta(seconds=1)
            with patch.object(traffic_log, 'datetime', wraps=traffic_log.datetime) as fake_datetime:
                fake_datetime.now.return_value = later
                self.assertIsNone(traffic_log.get_active_config())

    def test_enabled_until_without_offset_is_read_as_utc(self):
        future = (timezone.now() + timedelta(days=1)).replace(tzinfo=None).isoformat()
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(ENABLED_UNTIL=future)):
            self.assertIsNotNone(traffic_log.get_active_config())

    def test_enabled_until_accepts_a_z_suffix(self):
        future = (timezone.now() + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(ENABLED_UNTIL=future)):
            self.assertIsNotNone(traffic_log.get_active_config())

    def test_setting_that_is_not_a_dict_does_not_raise(self):
        with override_settings(LTI_TRAFFIC_LOG='yes'):
            self.assertIsNone(traffic_log.get_active_config())

    def test_defaults(self):
        config = TrafficLogConfig({})
        self.assertEqual(config.max_body_chars, 64000)
        self.assertEqual(config.max_line_bytes, 4000)
        self.assertFalse(config.log_comment_text)
        self.assertEqual(config.match, {'TOOL_HOSTS': [], 'CLIENT_IDS': [], 'EXTERNAL_IDS': [], 'CONFIG_IDS': []})

    def test_line_limit_cannot_exceed_4000_bytes(self):
        self.assertEqual(TrafficLogConfig({'MAX_LINE_BYTES': 100000}).max_line_bytes, 4000)

    def test_line_limit_cannot_go_below_1000_bytes(self):
        self.assertEqual(TrafficLogConfig({'MAX_LINE_BYTES': 10}).max_line_bytes, 1000)

    @ddt.data(0, -5, 'big', True, None, 1.5)
    def test_invalid_body_limit_falls_back_to_default(self, value):
        self.assertEqual(TrafficLogConfig({'MAX_BODY_CHARS': value}).max_body_chars, 64000)

    def test_comment_text_needs_exactly_true(self):
        self.assertTrue(TrafficLogConfig({'LOG_COMMENT_TEXT': True}).log_comment_text)
        self.assertFalse(TrafficLogConfig({'LOG_COMMENT_TEXT': 'yes'}).log_comment_text)

    def test_tool_hosts_are_reduced_to_host_names(self):
        config = TrafficLogConfig({'MATCH': {'TOOL_HOSTS': ['https://Tool.Example:8443/path', ' other.example ', '']}})
        self.assertEqual(config.match['TOOL_HOSTS'], ['other.example', 'tool.example'])


class TrafficMatchTests(TestCase):
    """
    Test which LTI configurations the `MATCH` lists select.
    """
    def setUp(self):
        super().setUp()
        cache.clear()
        RequestCache.clear_all_namespaces()

    def matches(self, match, facts=None, urls=('https://tool.example/launch',)):
        """
        Return whether a context built with `match` binds a configuration, and the URL getter it used.
        """
        context = TrafficContext(TrafficLogConfig({'MATCH': match}), 'keyset')
        get_urls = Mock(return_value=list(urls))
        context.bind(facts or make_facts(), get_urls)
        return context.config is not None, get_urls

    def test_empty_match_matches_nothing(self):
        empty_lists = {'TOOL_HOSTS': [], 'CLIENT_IDS': [], 'EXTERNAL_IDS': [], 'CONFIG_IDS': []}
        for match in ({}, {'TOOL_HOSTS': []}, empty_lists):
            matched, get_urls = self.matches(match)
            self.assertFalse(matched)
            get_urls.assert_not_called()

    def test_match_with_blank_entries_matches_nothing(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['', '  '], 'CLIENT_IDS': [''], 'EXTERNAL_IDS': [' ']})
        self.assertFalse(matched)

    def test_unrelated_tool_is_not_matched(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['selected-tool.example']}, urls=['https://other-tool.example/launch'])
        self.assertFalse(matched)

    def test_tool_host_matches(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['tool.example']})
        self.assertTrue(matched)

    def test_tool_host_match_ignores_case_and_port(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['TOOL.example']}, urls=['https://Tool.Example:8443/launch'])
        self.assertTrue(matched)

    def test_tool_host_matches_any_of_the_tool_urls(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['tool.example']}, urls=[None, '', 'https://tool.example/keys'])
        self.assertTrue(matched)

    def test_subdomain_is_not_matched(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['tool.example']}, urls=['https://sub.tool.example/launch'])
        self.assertFalse(matched)

    def test_look_alike_hosts_are_not_matched(self):
        for url in ('https://eviltool.example/x', 'https://tool.example.evil.test/x', 'https://evil.test/tool.example'):
            matched, _ = self.matches({'TOOL_HOSTS': ['tool.example']}, urls=[url])
            self.assertFalse(matched, url)

    def test_client_id_matches_without_reading_urls(self):
        matched, get_urls = self.matches({'CLIENT_IDS': ['client-1']})
        self.assertTrue(matched)
        get_urls.assert_not_called()

    def test_other_client_id_is_not_matched(self):
        matched, _ = self.matches({'CLIENT_IDS': ['client-2']})
        self.assertFalse(matched)

    def test_external_id_matches_without_reading_urls(self):
        matched, get_urls = self.matches({'EXTERNAL_IDS': ['ext:cat']}, make_facts(external_id='ext:cat'))
        self.assertTrue(matched)
        get_urls.assert_not_called()

    def test_other_external_id_is_not_matched(self):
        matched, _ = self.matches({'EXTERNAL_IDS': ['ext:cat']}, make_facts(external_id='ext:dog'))
        self.assertFalse(matched)

    def test_missing_external_id_is_not_matched(self):
        matched, _ = self.matches({'EXTERNAL_IDS': ['None', '']}, make_facts(external_id=None))
        self.assertFalse(matched)

    def test_config_id_matches_without_reading_urls(self):
        matched, get_urls = self.matches({'CONFIG_IDS': ['cfg-1']})
        self.assertTrue(matched)
        get_urls.assert_not_called()

    def test_primary_key_is_not_a_config_id(self):
        matched, _ = self.matches({'CONFIG_IDS': ['1']}, make_facts(pk=1, config_id='cfg-1'))
        self.assertFalse(matched)

    def test_one_hit_in_any_list_is_enough(self):
        matched, _ = self.matches({'TOOL_HOSTS': ['nope.example'], 'CLIENT_IDS': ['client-1']})
        self.assertTrue(matched)

    def test_host_result_is_cached_per_configuration_and_hosts(self):
        match = {'TOOL_HOSTS': ['tool.example']}
        _, first = self.matches(match)
        _, second = self.matches(match)
        first.assert_called_once()
        second.assert_not_called()

    def test_cached_miss_stays_a_miss(self):
        match = {'TOOL_HOSTS': ['nope.example']}
        self.matches(match)
        matched, get_urls = self.matches(match)
        self.assertFalse(matched)
        get_urls.assert_not_called()

    def test_cache_is_not_shared_between_configurations(self):
        match = {'TOOL_HOSTS': ['tool.example']}
        self.matches(match, make_facts(pk=1))
        matched, get_urls = self.matches(match, make_facts(pk=2), urls=['https://other.example'])
        self.assertFalse(matched)
        get_urls.assert_called_once()

    def test_database_configuration_is_matched_on_its_stored_urls(self):
        lti_config = LtiConfiguration.objects.create(
            version=LtiConfiguration.LTI_1P3,
            config_store=LtiConfiguration.CONFIG_ON_DB,
            lti_1p3_launch_url='https://tool.example/launch',
            lti_1p3_oidc_url='https://tool.example/oidc',
        )
        other = LtiConfiguration.objects.create(
            version=LtiConfiguration.LTI_1P3,
            config_store=LtiConfiguration.CONFIG_ON_DB,
            lti_1p3_launch_url='https://other.example/launch',
        )
        conf = TrafficLogConfig({'MATCH': {'TOOL_HOSTS': ['tool.example']}})
        for model, expected in ((lti_config, True), (other, False)):
            context = TrafficContext(conf, 'keyset')
            context.bind_model(model)
            self.assertEqual(context.config is not None, expected)

    def test_external_configuration_is_matched_on_its_external_urls(self):
        external = {'lti_1p3_launch_url': 'https://tool.example/launch', 'lti_1p3_client_id': 'ext-client'}
        conf = TrafficLogConfig({'MATCH': {'TOOL_HOSTS': ['tool.example']}})
        with patch('lti_consumer.plugin.traffic_log._context') as holder:
            context = TrafficContext(conf, 'keyset')
            holder.get.return_value = context
            traffic_log.bind_external_config('ext:cat', external)
        self.assertEqual(context.config['external_id'], 'ext:cat')
        self.assertEqual(context.config['client_id'], 'ext-client')

    def test_external_configuration_of_another_tool_is_not_bound(self):
        conf = TrafficLogConfig({'MATCH': {'TOOL_HOSTS': ['tool.example']}})
        with patch('lti_consumer.plugin.traffic_log._context') as holder:
            context = TrafficContext(conf, 'keyset')
            holder.get.return_value = context
            traffic_log.bind_external_config('x:y', {'lti_1p3_launch_url': 'https://other.example/launch'})
        self.assertIsNone(context.config)

    def test_nothing_is_written_for_a_tool_that_is_not_matched(self):
        capture = CaptureHandler()
        traffic_log.traffic_logger.addHandler(capture)
        self.addCleanup(traffic_log.traffic_logger.removeHandler, capture)
        context = TrafficContext(TrafficLogConfig({'MATCH': {'TOOL_HOSTS': ['tool.example']}}), 'keyset')
        context.bind(make_facts(), lambda: ['https://other.example'])
        with patch('lti_consumer.plugin.traffic_log._context') as holder:
            holder.get.return_value = context
            traffic_log.log_request({'a': 1})
            traffic_log.note_result('x')
        self.assertEqual(capture.lines, [])


@ddt.ddt
class RedactorTests(TestCase):
    """
    Test what the redactor keeps, replaces and removes.
    """
    def setUp(self):
        super().setUp()
        self.redactor = Redactor([LEARNER_NAME, LEARNER_EMAIL, LEARNER_USERNAME])

    def test_learner_ids_are_hashed(self):
        body = {
            'sub': LEARNER_EXTERNAL_ID, 'userId': LEARNER_EXTERNAL_ID, 'login_hint': 'learner-opaque-123',
            'user_id': 42, 'lti_message_hint': 'abc123',
        }
        self.assertEqual(self.redactor.redact(body), {key: _hash_id(value) for key, value in body.items()})

    def test_credentials_are_replaced_by_key_name(self):
        body = {'client_secret': 'zz', 'password': 'pw', 'refresh_token': 'rt', 'Cookie': 'a=b', 'private_key': 'k'}
        self.assertEqual(
            self.redactor.redact(body),
            {key: '[REDACTED:credential]' for key in body},
        )

    def test_authorization_value_is_removed(self):
        redacted = self.redactor.redact({'Authorization': 'Bearer abc.def'})
        self.assertEqual(redacted, {'Authorization': '[REDACTED:credential]'})

    def test_bearer_token_inside_text_is_removed(self):
        redacted = self.redactor.redact({'note': 'sent Bearer abcdef123 earlier'})
        self.assertNotIn('abcdef123', json.dumps(redacted))

    def test_jwt_key_is_reduced_to_header_and_claims(self):
        token = make_jwt({'iss': 'c', 'sub': LEARNER_EXTERNAL_ID}, signature='SIGNATUREVALUE')
        redacted = self.redactor.redact({'client_assertion': token})
        self.assertEqual(redacted['client_assertion']['claims'], {'iss': 'c', 'sub': _hash_id(LEARNER_EXTERNAL_ID)})
        self.assertEqual(redacted['client_assertion']['header'], {'alg': 'RS256', 'typ': 'JWT'})
        self.assertNotIn('SIGNATUREVALUE', json.dumps(redacted))
        self.assertNotIn(token, json.dumps(redacted))

    def test_jwt_in_an_unknown_field_is_reduced_too(self):
        token = make_jwt({'iss': 'c'}, signature='SIGNATUREVALUE')
        redacted = self.redactor.redact({'state': token})
        self.assertEqual(redacted['state']['claims'], {'iss': 'c'})
        self.assertIsNone(JWT_PATTERN.search(json.dumps(redacted)))

    def test_jwt_embedded_in_text_is_replaced(self):
        token = make_jwt({'iss': 'c'})
        redacted = self.redactor.redact({'url': f'https://tool.example/x?t={token}'})
        self.assertIn('[REDACTED:jwt]', redacted['url'])
        self.assertNotIn(token, redacted['url'])

    def test_undecodable_jwt_key_keeps_only_its_length(self):
        self.assertEqual(
            self.redactor.redact({'access_token': 'not.a.token'}),
            {'access_token': {'undecodable': True, 'len': 11}},
        )

    def test_claims_of_a_jwt_are_redacted_as_well(self):
        token = make_jwt({'sub': 'x', 'name': LEARNER_NAME, 'email': LEARNER_EMAIL})
        claims = self.redactor.redact({'id_token': token})['id_token']['claims']
        self.assertEqual(claims, {'sub': _hash_id('x'), 'name': '[REDACTED:name]', 'email': '[REDACTED:email]'})

    @ddt.data(
        ('name', '[REDACTED:name]'),
        ('given_name', '[REDACTED:name]'),
        ('family_name', '[REDACTED:name]'),
        ('full_name', '[REDACTED:name]'),
        ('email', '[REDACTED:email]'),
        ('student_email', '[REDACTED:email]'),
        ('preferred_username', '[REDACTED:username]'),
        ('username', '[REDACTED:username]'),
        ('lis_person_sourcedid', '[REDACTED:personal]'),
        ('picture', '[REDACTED:personal]'),
        ('locale', '[REDACTED:personal]'),
        ('https://purl.imsglobal.org/spec/lti/claim/lis', '[REDACTED:personal]'),
    )
    @ddt.unpack
    def test_personal_keys_are_replaced(self, key, expected):
        self.assertEqual(self.redactor.redact({key: 'Anything Here'}), {key: expected})

    def test_empty_personal_values_are_left_as_they_are(self):
        self.assertEqual(self.redactor.redact({'name': '', 'email': None}), {'name': '', 'email': None})

    def test_site_name_in_the_platform_claim_is_kept(self):
        claim = 'https://purl.imsglobal.org/spec/lti/claim/tool_platform'
        redacted = self.redactor.redact({claim: {'name': 'Example Platform', 'guid': 'g-1'}})
        self.assertEqual(redacted[claim], {'name': 'Example Platform', 'guid': 'g-1'})

    def test_email_inside_text_is_replaced(self):
        redacted = self.redactor.redact({'q': 'x?e=other@example.org&y=1'})
        self.assertEqual(redacted['q'], 'x?e=[REDACTED:email]&y=1')

    def test_url_encoded_email_is_replaced(self):
        redacted = self.redactor.redact({'q': 'x?e=other%40example.org'})
        self.assertNotIn('example.org', redacted['q'])

    def test_known_value_as_a_whole_word_is_replaced(self):
        self.assertEqual(self.redactor.redact({'w': f'hi {LEARNER_USERNAME}!'}), {'w': '[REDACTED:pii-match]'})

    def test_known_value_matches_ignoring_case_and_url_encoding(self):
        self.assertEqual(self.redactor.redact({'w': 'SECRET%20name'}), {'w': '[REDACTED:pii-match]'})

    def test_known_value_inside_a_longer_word_is_kept_outside_custom_parameters(self):
        self.assertEqual(self.redactor.redact({'w': 'xxsecretuserxx'}), {'w': 'xxsecretuserxx'})

    def test_known_value_inside_a_longer_word_is_removed_in_custom_parameters(self):
        custom = {'https://purl.imsglobal.org/spec/lti/claim/custom': {'team': 'hiSecretUser2', 'n': 'ok'}}
        redacted = self.redactor.redact(custom)
        self.assertEqual(
            redacted['https://purl.imsglobal.org/spec/lti/claim/custom'],
            {'team': '[REDACTED:pii-match]', 'n': 'ok'},
        )

    def test_known_value_in_a_dictionary_key_is_removed(self):
        redacted = self.redactor.redact({LEARNER_USERNAME: 'x'})
        self.assertNotIn(LEARNER_USERNAME, json.dumps(redacted))

    def test_usage_keys_and_role_uris_are_not_mistaken_for_personal_data(self):
        redactor = Redactor(['edx', 'learner'], client_id='learner')
        body = {
            'resource': 'block-v1:edX+DemoX+Demo_Course+type@lti_consumer+block@abc',
            'roles': ['http://purl.imsglobal.org/vocab/lis/v2/membership#Learner'],
            'iss': 'https://edx.example',
            'aud': 'edx',
            'sub': 'learner',
        }
        self.assertEqual(redactor.redact(body), body)

    def test_short_known_values_are_ignored(self):
        self.assertEqual(Redactor(['ab', '  ', None, 5]).redact({'w': 'ab cd'}), {'w': 'ab cd'})

    def test_non_finite_floats_become_text(self):
        self.assertEqual(self.redactor.redact({'f': float('nan')}), {'f': 'nan'})

    def test_unknown_objects_are_not_written(self):
        self.assertEqual(self.redactor.redact({'o': object()}), {'o': '[UNSUPPORTED:object]'})

    def test_dates_and_ids_become_text(self):
        when = timezone.now()
        self.assertEqual(self.redactor.redact({'t': when}), {'t': when.isoformat()})

    @ddt.data(
        ('https://tool.example/x?a=1&username=bob&b=2', 'https://tool.example/x?a=1&username=[REDACTED:username]&b=2'),
        ('https://tool.example/x?access_token=opaque1', 'https://tool.example/x?access_token=[REDACTED]'),
        ('grant_type=x&client_secret=opaque1', 'grant_type=x&client_secret=[REDACTED:credential]'),
        ('https://tool.example/x?activity=7&mode=quiz', 'https://tool.example/x?activity=7&mode=quiz'),
    )
    @ddt.unpack
    def test_sensitive_query_parameters_inside_text_are_replaced(self, text, expected):
        self.assertEqual(self.redactor.redact({'url': text}), {'url': expected})

    def test_json_inside_text_is_redacted_by_key(self):
        text = json.dumps({'user': {'first_name': 'Bob'}, 'token': 'opaque1', 'attempt': 2})
        redacted = json.loads(self.redactor.redact({'data': text})['data'])
        self.assertEqual(redacted['user'], {'first_name': '[REDACTED:name]'})
        self.assertEqual(redacted['token'], {'undecodable': True, 'len': 7})
        self.assertEqual(redacted['attempt'], 2)

    @ddt.data('{"attempt":  2}', '[1,2]', '{not json', '[draft] Quiz')
    def test_text_that_looks_like_json_is_kept_when_nothing_is_sensitive(self, text):
        self.assertEqual(self.redactor.redact({'data': text}), {'data': text})

    @ddt.data('session_token', 'token', 'signature', 'sessionid')
    def test_opaque_tokens_are_never_written(self, key):
        self.assertNotIn('opaque1', json.dumps(self.redactor.redact({key: 'opaque1'})))

    def test_every_email_in_a_run_of_text_is_replaced(self):
        redacted = self.redactor.redact({
            'chain': 'a@example.org,b@example.org;@c.d@example.org',
            'key': 'block-v1:x+y+z+type@lti.a+bob@example.org',
        })
        self.assertEqual(redacted['chain'], '[REDACTED:email],[REDACTED:email];@[REDACTED:email]')
        self.assertNotIn('bob', redacted['key'])

    def test_encrypted_token_with_five_segments_is_replaced(self):
        self.assertEqual(self.redactor.redact({'x': 'pre eyJhbGci.k.iv.ct.tag post'}), {'x': 'pre [REDACTED:jwt] post'})

    @ddt.data('a', 'eyJ', 'eyJa.', 'a@', 'a%40', ' @b.co', 'a@b.co', 'x=', '&token=1', 'bearer ')
    def test_redaction_time_is_linear_in_the_text_length(self, unit):
        """
        The token endpoint accepts large bodies from anyone. Quadratic time would need minutes for this text.
        """
        started = time.monotonic()
        self.redactor.redact({'state': unit * (1000000 // len(unit))})
        self.assertLess(time.monotonic() - started, 20)

    def test_input_is_not_changed(self):
        body = {'name': LEARNER_NAME, 'nested': {'email': LEARNER_EMAIL}, 'list': [LEARNER_USERNAME]}
        snapshot = json.dumps(body, sort_keys=True)
        self.redactor.redact(body)
        self.assertEqual(json.dumps(body, sort_keys=True), snapshot)

    def test_output_is_json_serialisable_for_odd_keys(self):
        json.dumps(self.redactor.redact({5: 6, None: 'x', ('a',): {1, 2}}))


@ddt.ddt
class CommentRedactionTests(TestCase):
    """
    Test how AGS comments are logged: structure and scalar values, never free text.
    """
    def setUp(self):
        super().setUp()
        self.redactor = Redactor([LEARNER_NAME, LEARNER_EMAIL, LEARNER_USERNAME])

    def test_missing_comment_stays_missing(self):
        self.assertIsNone(self.redactor.redact({'comment': None})['comment'])

    def test_empty_comment_is_marked_empty(self):
        self.assertEqual(self.redactor.redact({'comment': ''})['comment'], {'kind': 'empty'})

    def test_free_text_is_replaced_by_a_length_marker(self):
        comment = self.redactor.redact({'comment': 'two words'})['comment']
        self.assertEqual(comment, {'kind': 'text', 'len': 9, 'lines': 1, 'has_digits': False})

    def test_free_text_marker_counts_lines_and_digits(self):
        comment = self.redactor.redact({'comment': 'line one\nline 2'})['comment']
        self.assertEqual(comment, {'kind': 'text', 'len': 15, 'lines': 2, 'has_digits': True})

    def test_comment_text_is_absent_from_the_output(self):
        text = 'the learner wrote this secret sentence'
        self.assertNotIn('secret sentence', json.dumps(self.redactor.redact({'comment': text})))

    def test_single_enum_like_word_is_kept(self):
        self.assertEqual(self.redactor.redact({'comment': 'done'})['comment'], 'done')

    def test_known_learner_value_is_never_kept_as_a_word(self):
        comment = self.redactor.redact({'comment': LEARNER_USERNAME})['comment']
        self.assertEqual(comment['kind'], 'text')

    def test_number_in_a_string_is_not_a_word(self):
        self.assertEqual(self.redactor.redact({'comment': '3'})['comment']['kind'], 'text')

    def test_json_comment_keeps_keys_and_scalar_values(self):
        text = '{"attempt": 2, "passed": true, "score": 1.5, "grade": "A"}'
        comment = self.redactor.redact({'comment': text})['comment']
        self.assertEqual(comment['kind'], 'json')
        self.assertEqual(comment['value'], {'attempt': 2, 'passed': True, 'score': 1.5, 'grade': 'A'})

    def test_json_comment_replaces_free_strings_with_their_length(self):
        comment = self.redactor.redact({'comment': json.dumps({'note': 'a free sentence', 'attempt': 2})})['comment']
        self.assertEqual(comment['value'], {'note': {'str_len': 15}, 'attempt': 2})

    def test_json_comment_redacts_personal_keys(self):
        comment = self.redactor.redact({'comment': json.dumps({'name': 'Bob', 'email': 'b@example.org'})})['comment']
        self.assertEqual(comment['value'], {'name': '[REDACTED:name]', 'email': '[REDACTED:email]'})

    def test_json_comment_in_lists_keeps_shape(self):
        comment = self.redactor.redact({'comment': '[1, "two words", "ok"]'})['comment']
        self.assertEqual(comment['value'], [1, {'str_len': 9}, 'ok'])

    def test_comment_sent_as_an_object_is_handled_the_same_way(self):
        comment = self.redactor.redact({'comment': {'attempt': 3, 'note': 'free text here'}})['comment']
        self.assertEqual(comment, {'kind': 'json', 'value': {'attempt': 3, 'note': {'str_len': 14}}})

    def test_scalar_comment_values_are_kept(self):
        self.assertEqual(self.redactor.redact({'comment': 7})['comment'], 7)
        self.assertIs(self.redactor.redact({'comment': True})['comment'], True)

    def test_full_text_is_kept_only_with_the_flag(self):
        redactor = Redactor([], log_comment_text=True)
        self.assertEqual(redactor.redact({'comment': 'a free sentence'})['comment'], 'a free sentence')

    def test_flag_does_not_stop_email_removal(self):
        redactor = Redactor([], log_comment_text=True)
        comment = redactor.redact({'comment': 'mail me at who@example.org please'})['comment']
        self.assertEqual(comment, 'mail me at [REDACTED:email] please')

    def test_flag_does_not_stop_known_value_removal(self):
        redactor = Redactor([LEARNER_NAME], log_comment_text=True)
        comment = redactor.redact({'comment': f'from {LEARNER_NAME}'})['comment']
        self.assertEqual(comment, '[REDACTED:pii-match]')

    def test_context_passes_the_flag_to_its_redactor(self):
        on = TrafficContext(TrafficLogConfig({'LOG_COMMENT_TEXT': True}), 'ags.scores')
        off = TrafficContext(TrafficLogConfig({}), 'ags.scores')
        self.assertTrue(on.redactor.log_comment_text)
        self.assertFalse(off.redactor.log_comment_text)


@ddt.ddt
class LearnerIdHashTests(TestCase):
    """
    Test that a learner id has the same hash wherever it is found, and that it is never written raw.
    """
    RAW = 'learner-opaque-123'
    MARKER = '[REDACTED:learner-id]'

    def setUp(self):
        super().setUp()
        self.redactor = Redactor(client_id='client-1')
        self.redactor.add_learner_ids(self.RAW)
        self.hashed = _hash_id(self.RAW)

    def test_hash_is_prefixed_and_32_hex_characters(self):
        self.assertRegex(self.hashed, r'^hashed:[0-9a-f]{32}$')

    def test_different_ids_have_different_hashes(self):
        self.assertNotEqual(self.hashed, _hash_id('learner-opaque-124'))

    def test_another_secret_key_gives_another_hash(self):
        with override_settings(SECRET_KEY='another-synthetic-key'):
            self.assertNotEqual(_hash_id(self.RAW), self.hashed)

    def test_number_and_text_form_of_an_id_have_the_same_hash(self):
        redacted = self.redactor.redact([{'user_id': 42}, {'userId': '42'}])
        self.assertEqual(redacted[0]['user_id'], redacted[1]['userId'])

    def test_a_hash_is_not_hashed_again(self):
        self.assertEqual(_hash_id(self.hashed), self.hashed)

    @ddt.data('sub', 'userId', 'user_id', 'login_hint', 'lti_message_hint', 'learner_ref')
    def test_key_holding_an_id_gets_the_hash(self, key):
        self.assertEqual(Redactor().redact({key: self.RAW}), {key: self.hashed})

    @ddt.data(
        ({'url': 'https://lms.example/x?login_hint=learner-opaque-123&a=1'},
         {'url': 'https://lms.example/x?login_hint={h}&a=1'}),
        ({'note': 'seen learner-opaque-123 today'}, {'note': 'seen {h} today'}),
        ({'learner-opaque-123': 1}, {'{h}': 1}),
    )
    @ddt.unpack
    def test_id_in_text_and_keys_gets_the_same_hash(self, value, expected):
        expected = {key.format(h=self.hashed): item if item == 1 else item.format(h=self.hashed)
                    for key, item in expected.items()}
        self.assertEqual(self.redactor.redact(value), expected)

    def test_url_encoded_query_value_has_the_hash_of_the_decoded_id(self):
        redacted = self.redactor.redact({'q': 'a=1&login_hint=who%3Aone%20two'})
        self.assertEqual(redacted, {'q': f"a=1&login_hint={_hash_id('who:one two')}"})

    def test_url_encoded_registered_id_is_replaced_in_text(self):
        redactor = Redactor()
        redactor.add_learner_ids('who:one/two')
        redacted = redactor.redact({'w': 'seen who%3Aone%2Ftwo here'})
        self.assertEqual(redacted, {'w': f"seen {_hash_id('who:one/two')} here"})

    @ddt.data('%3FuserId%3D', '%3FuserId%3d', '%2F', '%253FuserId%253D')
    def test_registered_id_after_an_encoded_delimiter_is_replaced(self, delimiter):
        redacted = self.redactor.redact({'w': f'next=https%3A%2F%2Flms.example%2Fx{delimiter}{self.RAW}'})
        self.assertEqual(redacted, {'w': f'next=https%3A%2F%2Flms.example%2Fx{delimiter}{self.hashed}'})

    def test_registered_id_inside_a_longer_word_is_not_replaced(self):
        value = {'w': f'x{self.RAW} {self.RAW}4'}
        self.assertEqual(self.redactor.redact(value), value)

    def test_id_of_a_row_is_hashed_in_the_other_values_of_that_row_only(self):
        redacted = Redactor().redact([
            {'comment': 'first-learner', 'userId': 'first-learner'},
            {'comment': 'first-learner', 'userId': 'second-learner'},
        ])
        self.assertEqual(redacted, [
            {'comment': _hash_id('first-learner'), 'userId': _hash_id('first-learner')},
            {'comment': 'first-learner', 'userId': _hash_id('second-learner')},
        ])

    def test_number_in_a_custom_parameter_equal_to_the_id_is_hashed(self):
        redactor = Redactor()
        redactor.add_learner_ids(42)
        redacted = redactor.redact({'custom': {'uid': 42, 'attempt': 3, 'last': True}, 'scoreGiven': 42})
        self.assertEqual(
            redacted, {'custom': {'uid': _hash_id(42), 'attempt': 3, 'last': True}, 'scoreGiven': 42},
        )

    def test_id_inside_json_text_is_hashed_once(self):
        redacted = self.redactor.redact({'w': json.dumps({'userId': self.RAW})})
        self.assertEqual(json.loads(redacted['w']), {'userId': self.hashed})

    @ddt.data('/lti-ags/3/results/{}', 'https://lms.example/lti_consumer/v1/lti/1/lti-ags/3/results/{}?limit=2')
    def test_id_in_a_results_url_is_hashed_without_being_registered(self, url):
        self.assertEqual(Redactor().redact({'w': url.format(self.RAW)}), {'w': url.format(self.hashed)})

    @ddt.data(('a%3Ab', 'a:b'), ('one%40school.example', 'one@school.example'), ("o'neil-1", "o'neil-1"))
    @ddt.unpack
    def test_id_with_special_characters_in_a_results_url_has_the_hash_of_the_id(self, segment, learner_id):
        redacted = Redactor().redact({'w': f'/lti-ags/3/results/{segment}'})
        self.assertEqual(redacted, {'w': f'/lti-ags/3/results/{_hash_id(learner_id)}'})

    def test_login_hint_inside_a_jwt_state_is_hashed(self):
        redacted = self.redactor.redact({'state': make_jwt({'login_hint': self.RAW, 'sub': self.RAW})})
        self.assertEqual(redacted['state']['claims'], {'login_hint': self.hashed, 'sub': self.hashed})

    def test_sub_equal_to_the_client_id_is_kept(self):
        self.assertEqual(self.redactor.redact({'sub': 'client-1'}), {'sub': 'client-1'})

    def test_sub_is_hashed_when_the_client_id_is_not_known(self):
        self.assertEqual(Redactor().redact({'sub': 'client-1'}), {'sub': _hash_id('client-1')})

    def test_every_item_of_an_id_list_is_hashed(self):
        redacted = self.redactor.redact({'userId': [self.RAW, 'other-learner-1']})
        self.assertEqual(redacted, {'userId': [self.hashed, _hash_id('other-learner-1')]})

    @ddt.data(None, '')
    def test_empty_id_stays_empty(self, value):
        self.assertEqual(self.redactor.redact({'userId': value}), {'userId': value})

    def test_one_word_comment_equal_to_an_id_is_hashed(self):
        self.assertEqual(self.redactor.redact({'comment': self.RAW}), {'comment': self.hashed})

    def test_id_value_in_a_json_comment_is_hashed(self):
        redacted = self.redactor.redact({'comment': json.dumps({'who': self.RAW})})
        self.assertEqual(redacted['comment']['value'], {'who': self.hashed})

    def test_id_is_hashed_when_comment_text_is_logged(self):
        redactor = Redactor(log_comment_text=True)
        redactor.add_learner_ids(self.RAW)
        redacted = redactor.redact({'comment': f'work of {self.RAW}.'})
        self.assertEqual(redacted, {'comment': f'work of {self.hashed}.'})

    def test_id_in_a_logged_error_message_is_hashed(self):
        error = traffic_log._describe_error(  # pylint: disable=protected-access
            KeyError(f'no score for {self.RAW}'), self.redactor,
        )
        self.assertIn(self.hashed, error['message'])
        self.assertNotIn(self.RAW, error['message'])

    def test_longer_id_is_replaced_before_an_id_it_starts_with(self):
        redactor = Redactor()
        redactor.add_learner_ids('abcd-efgh', 'abcd-efgh-ijkl')
        self.assertEqual(redactor.redact({'w': 'x abcd-efgh-ijkl'}), {'w': f"x {_hash_id('abcd-efgh-ijkl')}"})

    def test_short_id_does_not_change_scores_timestamps_or_text(self):
        redactor = Redactor()
        redactor.add_learner_ids(42)
        value = {'scoreGiven': 42, 'timestamp': '2027-01-01T00:00:42+00:00', 'note': 'attempt 42'}
        self.assertEqual(redactor.redact(value), value)
        custom = redactor.redact({'custom': {'uid': '42', 'note': 'try 42'}})
        self.assertEqual(custom, {'custom': {'uid': _hash_id(42), 'note': 'try 42'}})

    @ddt.data(
        {'userId': 'learner-opaque-123'},
        {'login_hint': 'learner-opaque-123'},
        {'url': 'https://lms.example/x?userId=learner-opaque-123'},
        {'url': '/lti-ags/3/results/learner-opaque-123'},
        {'note': 'seen learner-opaque-123'},
        {'comment': 'learner-opaque-123'},
        {'sub': 'learner-opaque-123'},
    )
    def test_hashing_failure_writes_the_marker_and_never_the_id(self, value):
        with patch.object(traffic_log, 'salted_hmac', side_effect=RuntimeError(self.RAW)), \
                self.assertLogs(traffic_log.log, 'WARNING') as logs:
            # `test.py` disables logging.
            logging.disable(logging.NOTSET)
            self.addCleanup(logging.disable, logging.CRITICAL)
            redacted = json.dumps(self.redactor.redact(value))
        self.assertIn(self.MARKER, redacted)
        self.assertNotIn(self.RAW, redacted)
        self.assertNotIn(self.RAW, ''.join(logs.output))

    def test_id_with_a_lone_surrogate_becomes_the_marker(self):
        self.assertEqual(self.redactor.redact({'userId': 'learner-\ud800'}), {'userId': self.MARKER})

    def test_object_under_an_id_key_becomes_the_marker(self):
        redacted = self.redactor.redact({'userId': {'value': self.RAW}})
        self.assertEqual(redacted, {'userId': self.MARKER})


class SplitRecordTests(TestCase):
    """
    Test that long records are chunked into reassemblable lines of bounded size.
    """
    ENVELOPE = {
        'logger': 'lti_consumer.traffic', 'rec_id': 'r1', 'corr_id': 'c1', 'event': 'response', 'kind': 'ags.results',
        'ts': '2026-01-01T00:00:00Z', 'seq': 1,
    }

    def record(self, body):
        return {**self.ENVELOPE, 'body': body}

    def test_short_record_is_one_line_with_part_numbers(self):
        lines = traffic_log.split_record(self.record({'a': 1}), 4000)
        self.assertEqual(len(lines), 1)
        parsed = json.loads(lines[0])
        self.assertEqual((parsed['part'], parsed['parts_total']), (1, 1))
        self.assertEqual(parsed['body'], {'a': 1})

    def test_line_starts_with_the_marker(self):
        line = traffic_log.split_record(self.record('x'), 4000)[0]
        self.assertTrue(line.startswith('{"edl_lti_traffic": 1, '))

    def test_long_record_is_split_and_every_line_fits(self):
        lines = traffic_log.split_record(self.record('y' * 20000), 4000)
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(len(line.encode()) <= 4000 for line in lines))

    def test_parts_carry_the_envelope_and_numbers(self):
        lines = traffic_log.split_record(self.record('y' * 20000), 4000)
        parsed = [json.loads(line) for line in lines]
        self.assertEqual([part['part'] for part in parsed], list(range(1, len(lines) + 1)))
        self.assertEqual({part['parts_total'] for part in parsed}, {len(lines)})
        self.assertEqual({part['rec_id'] for part in parsed}, {'r1'})
        self.assertEqual({part['corr_id'] for part in parsed}, {'c1'})

    def test_parts_join_back_into_the_record(self):
        body = 'é"\\\n' * 6000
        records = reassemble(traffic_log.split_record(self.record(body), 4000))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['body'], body)

    def test_random_bodies_always_fit_and_reassemble(self):
        rng = random.Random(20261222)
        for _ in range(25):
            body = ''.join(rng.choice('"\\aé\n\u2603') for _ in range(rng.randint(0, 9000)))
            for limit in (1000, 4000):
                lines = traffic_log.split_record(self.record(body), limit)
                self.assertTrue(all(len(line.encode()) <= limit for line in lines))
                self.assertEqual(reassemble(lines)[0]['body'], body)


class TrafficContextWriteTests(TrafficLogTestMixin, TestCase):
    """
    Test the records `TrafficContext.write` puts on the logger.
    """
    def write(self, body, **config):
        context = TrafficContext(TrafficLogConfig(config), 'ags.results')
        context.write('response', 'platform_to_tool', body=body)
        return self.records()

    def test_record_has_the_documented_fields(self):
        (record,) = self.write({'a': 1})
        for field in (
            'v', 'rec_id', 'corr_id', 'event', 'kind', 'direction', 'ts', 'seq', 'pod', 'pid', 'lti_config', 'body',
            'body_len', 'body_truncated', 'part', 'parts_total', 'logger',
        ):
            self.assertIn(field, record)
        self.assertEqual(record['logger'], 'lti_consumer.traffic')
        self.assertFalse(record['body_truncated'])

    def test_each_record_is_one_line(self):
        self.write({'a': 'multi\nline'})
        self.assertEqual(len(self.capture.lines), 1)

    def test_sequence_numbers_increase(self):
        first, second = self.write({}), self.write({})
        self.assertLess(first[0]['seq'], second[1]['seq'])

    def test_body_of_20_kb_is_logged_complete_in_parts(self):
        body = {'rows': [f'row-{n:05d}-' + 'z' * 20 for n in range(600)]}
        self.assertGreater(len(json.dumps(body)), 20000)
        (record,) = self.write(body)
        self.assertEqual(record['body'], body)
        self.assertGreater(len(self.capture.lines), 1)
        self.assertTrue(all(len(line.encode()) <= 4000 for line in self.capture.lines))
        self.assertFalse(record['body_truncated'])

    def test_parts_of_a_big_body_are_numbered(self):
        self.write({'rows': ['z' * 50] * 400})
        parts = [json.loads(line) for line in self.capture.lines]
        self.assertEqual([part['part'] for part in parts], list(range(1, len(parts) + 1)))
        self.assertEqual({part['parts_total'] for part in parts}, {len(parts)})
        self.assertEqual(len({part['rec_id'] for part in parts}), 1)

    def test_body_below_the_cap_is_not_truncated(self):
        (record,) = self.write('a' * 63000)
        self.assertEqual(record['body'], 'a' * 63000)
        self.assertFalse(record['body_truncated'])

    def test_body_above_64000_chars_is_truncated_and_flagged(self):
        (record,) = self.write({'text': 'a' * 70000})
        self.assertTrue(record['body_truncated'])
        self.assertEqual(len(record['body']), 64000)
        self.assertGreater(record['body_len'], 70000)

    def test_body_len_is_the_full_length_of_the_serialized_body(self):
        body = {'text': 'a' * 70000}
        (record,) = self.write(body)
        self.assertEqual(record['body_len'], len(json.dumps(body, sort_keys=True)))

    def test_body_cap_is_configurable(self):
        (record,) = self.write({'text': 'a' * 500}, MAX_BODY_CHARS=100)
        self.assertTrue(record['body_truncated'])
        self.assertEqual(len(record['body']), 100)

    def test_truncated_body_with_quotes_still_fits_in_lines(self):
        self.write({'text': '"\\' * 40000})
        self.assertTrue(all(len(line.encode()) <= 4000 for line in self.capture.lines))
        (record,) = self.records()
        self.assertTrue(record['body_truncated'])

    def test_missing_body_is_logged_as_null_with_zero_length(self):
        (record,) = self.write(None)
        self.assertIsNone(record['body'])
        self.assertEqual(record['body_len'], 0)

    def test_non_ascii_text_is_escaped_so_lines_stay_ascii(self):
        self.write({'t': 'caf\u00e9 \u2603'})
        self.assertTrue(self.capture.lines[0].isascii())
        self.assertEqual(self.records()[0]['body'], {'t': 'caf\u00e9 \u2603'})

    def test_records_are_not_passed_to_the_root_logger(self):
        root_capture = CaptureHandler()
        logging.getLogger().addHandler(root_capture)
        self.addCleanup(logging.getLogger().removeHandler, root_capture)
        self.write({'a': 1})
        self.assertFalse(traffic_log.traffic_logger.propagate)
        self.assertEqual(root_capture.lines, [])


class HookSafetyTests(TrafficLogTestMixin, TestCase):
    """
    Test that a failure inside a hook is reported by class only and never raised.
    """
    check_lines_on_teardown = False

    def test_hook_failure_is_swallowed_and_logged_by_class_only(self):
        context = TrafficContext(TrafficLogConfig({}), 'ags.scores')
        context.config = {'pk': 1}
        secret_message = f'boom {LEARNER_NAME}'
        with patch('lti_consumer.plugin.traffic_log._context') as holder, \
                patch.object(TrafficContext, 'write_request', side_effect=ValueError(secret_message)):
            holder.get.return_value = context
            self.assertIsNone(traffic_log.log_request({'a': 1}))
        self.assertEqual(len(self.hook_failures.lines), 1)
        self.assertIn('ValueError', self.hook_failures.lines[0])
        self.assertNotIn(LEARNER_NAME, self.hook_failures.lines[0])

    def test_logger_failure_does_not_reach_the_caller(self):
        context = TrafficContext(TrafficLogConfig({}), 'ags.scores', RequestFactory().get('/x'))
        context.config = {'pk': 1}
        with patch('lti_consumer.plugin.traffic_log._context') as holder, \
                patch.object(traffic_log.traffic_logger, 'info', side_effect=OSError('disk full')):
            holder.get.return_value = context
            traffic_log.log_request({'a': 1})
            traffic_log.note_error(ValueError('x'))
            traffic_log.log_grade_publish('published', Mock())
        self.assertEqual(len(self.hook_failures.lines), 2)
        self.assertTrue(all('OSError' in line for line in self.hook_failures.lines))
        self.assertFalse(any('disk full' in line for line in self.hook_failures.lines))

    def test_hooks_do_nothing_outside_a_request(self):
        traffic_log.log_request({'a': 1})
        traffic_log.note_result('x')
        traffic_log.note_error(ValueError('x'))
        traffic_log.note_previous_score(None)
        self.assertEqual(self.capture.lines, [])
        self.assertEqual(self.hook_failures.lines, [])

    def test_scope_is_cleared_after_an_exception(self):
        @traffic_log.lti_traffic_logged('keyset')
        def view(request):
            raise RuntimeError('view failed')

        request = Mock(method='GET', path='/x')
        with self.assertRaises(RuntimeError):
            view(request)
        self.assertIsNone(traffic_log._context.get())  # pylint: disable=protected-access

    def test_view_exception_is_raised_unchanged(self):
        error = RuntimeError('view failed')

        @traffic_log.lti_traffic_logged('keyset')
        def view(request):
            raise error

        with self.assertRaises(RuntimeError) as caught:
            view(Mock(method='GET', path='/x'))
        self.assertIs(caught.exception, error)

    def test_view_response_is_returned_unchanged_when_setup_fails(self):
        response = object()

        @traffic_log.lti_traffic_logged('keyset')
        def view(request):
            return response

        with patch.object(traffic_log, 'TrafficContext', side_effect=KeyError('x')):
            self.assertIs(view(Mock(method='GET', path='/x')), response)
        self.assertEqual(len(self.hook_failures.lines), 1)

    def test_view_is_untouched_when_the_log_is_off(self):
        response = object()

        @traffic_log.lti_traffic_logged('keyset')
        def view(request):
            return response

        with override_settings(LTI_TRAFFIC_LOG={}), \
                patch.object(traffic_log, 'TrafficContext') as context_class:
            self.assertIs(view(Mock()), response)
        context_class.assert_not_called()
        self.assertEqual(self.capture.lines, [])


class RequestHeaderTests(TestCase):
    """
    Test which request headers are logged: browsers keep content headers only, tools also give their client IP.
    """
    def headers(self, kind='ags.list', cookie=False, **extra):
        """
        Return the logged headers of a request built from `extra` META values.
        """
        request = RequestFactory().get('/x', **extra)
        # The test client always sends a `Cookie` header, a real tool request usually has none.
        request.META.pop('HTTP_COOKIE', None)
        if cookie:
            request.META['HTTP_COOKIE'] = 'sessionid=abc'
        context = TrafficContext(TrafficLogConfig({}), kind, request)
        return context._request_headers()  # pylint: disable=protected-access

    def test_tool_request_logs_its_client_ip(self):
        self.assertEqual(self.headers(REMOTE_ADDR='198.51.100.7')['client_ip'], '198.51.100.7')

    def test_tool_request_behind_a_proxy_logs_the_first_forwarded_address(self):
        headers = self.headers(REMOTE_ADDR='10.0.0.1', HTTP_X_FORWARDED_FOR='198.51.100.7, 10.0.0.1')
        self.assertEqual(headers['client_ip'], '198.51.100.7')

    def test_tool_request_drops_authorization_and_secret_looking_headers(self):
        headers = self.headers(
            HTTP_AUTHORIZATION='Bearer abc', HTTP_X_API_KEY='k', HTTP_X_CSRF_TOKEN='t', HTTP_ACCEPT='x',
        )
        self.assertEqual(set(headers) - {'client_ip', 'Cookie'}, {'Accept'})

    def test_browser_request_by_kind_keeps_content_headers_only(self):
        headers = self.headers(
            'launch', REMOTE_ADDR='203.0.113.9', HTTP_ACCEPT='text/html', HTTP_USER_AGENT='SecretBrowser/1.0',
        )
        self.assertLessEqual(set(headers), {'Content-Type', 'Content-Length', 'Host'})

    def test_request_with_a_cookie_is_treated_as_a_browser(self):
        headers = self.headers(cookie=True, REMOTE_ADDR='203.0.113.9')
        self.assertNotIn('client_ip', headers)
        self.assertNotIn('Cookie', headers)

    def test_request_with_a_browser_user_agent_is_treated_as_a_browser(self):
        headers = self.headers(REMOTE_ADDR='203.0.113.9', HTTP_USER_AGENT='Mozilla/5.0 (X11)')
        self.assertNotIn('client_ip', headers)
        self.assertNotIn('User-Agent', headers)


class TrafficLogWaffleFlagTests(TestCase):
    """
    Test the compat getter of the traffic log waffle flag, with a fake `edx_toggles.toggles` module.
    """
    def test_flag_has_the_documented_name_and_no_course(self):
        flag_class = Mock()
        fake_toggles = Mock(WaffleFlag=flag_class)
        fake_package = Mock(toggles=fake_toggles)
        with patch.dict(sys.modules, {'edx_toggles': fake_package, 'edx_toggles.toggles': fake_toggles}):
            flag = compat.get_traffic_log_waffle_flag()
            flag.is_enabled()
        self.assertEqual(flag_class.call_args.args[0], 'lti_consumer.enable_traffic_log')
        flag_class.return_value.is_enabled.assert_called_once_with()

    def test_flag_name_constant(self):
        self.assertEqual(f'{compat.WAFFLE_NAMESPACE}.{compat.ENABLE_TRAFFIC_LOG}', 'lti_consumer.enable_traffic_log')
