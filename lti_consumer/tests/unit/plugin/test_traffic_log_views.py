"""
Tests for the LTI 1.3 traffic log written by the views, the key handlers and the grade signal.

Every test runs with the log on for the tool at `tool.example`, and after each test the lines are checked: one JSON
object per line, at most 4000 bytes, and no credential, name, email, username, browser IP or user agent in them.
"""
import json
import logging
from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit

import ddt
import jwt
from Cryptodome.PublicKey import RSA
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from edx_django_utils.cache import RequestCache
from opaque_keys.edx.keys import UsageKey

from lti_consumer.data import Lti1p3LaunchData
from lti_consumer.lti_1p3.key_handlers import PlatformKeyHandler
from lti_consumer.models import LtiAgsLineItem, LtiAgsScore, LtiConfiguration
from lti_consumer.plugin import traffic_log
from lti_consumer.plugin.traffic_log import TrafficContext, TrafficLogConfig
from lti_consumer.plugin.traffic_log import _hash_id as hash_id
from lti_consumer.tests.traffic_log_utils import (
    AGS_SCOPE,
    BROWSER_AGENT,
    BROWSER_IP,
    LEARNER_COMMENT,
    LEARNER_EMAIL,
    LEARNER_EXTERNAL_ID,
    LEARNER_NAME,
    LEARNER_USER_ID,
    LEARNER_USERNAME,
    TOOL_HOST,
    CaptureHandler,
    ResetSequencesAfterTestMixin,
    TrafficLogTestMixin,
    find_leaks,
    patch_traffic_flag,
    traffic_conf,
)
from lti_consumer.tests.unit.plugin.test_views_lti_ags import LtiAgsLineItemViewSetTestCase
from lti_consumer.tests.unit.plugin.test_views_lti_deep_linking import LtiDeepLinkingTestCase

LINE_ITEM_CONTENT_TYPE = 'application/vnd.ims.lis.v2.lineitem+json'
SCORE_CONTENT_TYPE = 'application/vnd.ims.lis.v1.score+json'
CONTENT_HEADERS = {'Content-Type', 'Content-Length', 'Host'}


class TrafficViewTestCase(ResetSequencesAfterTestMixin, TrafficLogTestMixin, LtiAgsLineItemViewSetTestCase):
    """
    Base class: an LTI 1.3 configuration on an XBlock whose tool is at `tool.example`, with the traffic log on.
    """
    def setUp(self):
        super().setUp()
        self.xblock.lti_advantage_deep_linking_enabled = True
        self.xblock.lti_advantage_deep_linking_launch_url = f'http://{TOOL_HOST}/dl'
        self.list_url = reverse('lti_consumer:lti-ags-view-list', kwargs={'lti_config_id': self.lti_config.id})

    # Helpers

    def bearer_token(self):
        """
        Return the token the test client sends, and remember it (and its signature) as a secret.
        """
        token = self.client._credentials['HTTP_AUTHORIZATION'].split()[1]  # pylint: disable=protected-access
        self.secrets.extend([token, token.split('.')[2]])
        return token

    def authorize(self, *scopes):
        """
        Send a platform-signed token with the AGS scopes `scopes` (names such as `score`).
        """
        self._set_lti_token(' '.join(f'{AGS_SCOPE}{scope}' for scope in scopes))
        self.bearer_token()

    def make_line_item(self, label='Line item', tag='grade', resource_id='res-1', score_maximum=100):
        """
        Create a line item on the configuration, linked to its block.
        """
        return LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config,
            resource_id=resource_id,
            resource_link_id=self.lti_config.location,
            label=label,
            tag=tag,
            score_maximum=score_maximum,
        )

    def score_url(self, line_item, suffix='scores'):
        """
        Return the AGS URL of `suffix` for `line_item`.
        """
        return reverse(f'lti_consumer:lti-ags-view-{suffix}', kwargs={
            'lti_config_id': self.lti_config.id, 'pk': line_item.id,
        })

    def post_score(self, line_item, given=80, timestamp='2027-01-01T00:00:00+00:00', comment=LEARNER_COMMENT,
                   user_id=LEARNER_EXTERNAL_ID, grading_progress='FullyGraded'):
        """
        Post a score as the tool would.
        """
        payload = {
            'timestamp': timestamp, 'scoreGiven': given, 'scoreMaximum': 100, 'comment': comment,
            'activityProgress': 'Completed', 'gradingProgress': grading_progress, 'userId': user_id,
            'attemptId': 'a-1',
        }
        return self.client.post(self.score_url(line_item), data=json.dumps(payload), content_type=SCORE_CONTENT_TYPE)

    def post_line_item(self, **changes):
        """
        Create a line item through the API.
        """
        payload = {'scoreMaximum': 10, 'label': 'Created', 'resourceId': 'ext_cat_1', 'tag': 'grade'}
        payload.update(changes)
        return self.client.post(self.list_url, data=json.dumps(payload), content_type=LINE_ITEM_CONTENT_TYPE)

    def keyset_url(self):
        """
        Return the URL of the platform keyset of the configuration.
        """
        return reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=[self.lti_config.config_id])

    @staticmethod
    def external_keyset_url():
        """
        Return the URL of the keyset of the external configuration `x:y`.
        """
        return reverse('lti_consumer:lti_consumer.public_keyset_endpoint_via_external_id', args=['x', 'y'])

    def launch_data(self, **changes):
        """
        Return launch data for a learner whose name, email and username are fixtures.
        """
        values = {
            'user_id': LEARNER_USER_ID,
            'external_user_id': LEARNER_EXTERNAL_ID,
            'user_role': 'student',
            'config_id': self.lti_config.config_id,
            'resource_link_id': str(self.lti_config.location),
            'name': LEARNER_NAME,
            'email': LEARNER_EMAIL,
            'preferred_username': LEARNER_USERNAME,
            'context_id': 'course-v1:edX+x+1',
            'custom_parameters': {
                'student_email': LEARNER_EMAIL,
                'max_attempts': '3',
                'long_value': 'x' * 500,
                'embedded': 'hiSecretUser2',
                'encoded_name': 'Secret%20Name',
            },
        }
        values.update(changes)
        return Lti1p3LaunchData(**values)

    def launch(self, launch_data=None, **query):
        """
        Run the OIDC login start, then call the launch endpoint the way the tool's redirect does.
        """
        launch_data = launch_data or self.launch_data()
        url = self.lti_config.get_lti_consumer().prepare_preflight_url(launch_data)
        hints = dict(parse_qsl(urlsplit(url).query))
        # The message hint is derived from the LMS user id, so it must only be written as a hash.
        self.secrets.append(hints['lti_message_hint'])
        params = {
            'client_id': self.lti_config.lti_1p3_client_id,
            'redirect_uri': f'http://{TOOL_HOST}/launch',
            'state': 'st',
            'nonce': 'nn',
            'login_hint': hints['login_hint'],
            'lti_message_hint': hints['lti_message_hint'],
        }
        params.update(query)
        return self.client.get(
            reverse('lti_consumer:lti_consumer.launch_gate'),
            params,
            HTTP_USER_AGENT=BROWSER_AGENT,
            REMOTE_ADDR=BROWSER_IP,
            HTTP_COOKIE='sessionid=abc',
        )

    def request_token(self, mode='ok', scope='score'):
        """
        Post a client credentials request signed by a tool whose keyset is fetched from a URL.

        `mode` is `ok`, `expired` (the assertion is past its expiry), `unreachable` (the keyset fetch fails) or
        `static_key` (the tool's key is stored on the block, so no keyset is fetched).
        """
        tool_key = PlatformKeyHandler(self._tool_private_key(), 'tool-key-1')
        if mode == 'static_key':
            self.xblock.lti_1p3_tool_public_key = RSA.import_key(self._tool_private_key()).publickey().export_key()
            self.xblock.lti_1p3_tool_keyset_url = ''
        else:
            self.xblock.lti_1p3_tool_public_key = ''
            self.xblock.lti_1p3_tool_keyset_url = f'http://{TOOL_HOST}/keys'
        assertion = tool_key.encode_and_sign(
            {'iss': 'tool-client', 'sub': 'tool-client', 'jti': 'jti-1'},
            expiration=-10 if mode == 'expired' else 100,
        )
        self.secrets.extend([assertion, assertion.split('.')[2]])
        side_effect = jwt.PyJWKClientConnectionError('connection refused') if mode == 'unreachable' else None
        body = (
            f'grant_type=client_credentials&client_assertion_type=x&scope={AGS_SCOPE}{scope}'
            f'&client_assertion={assertion}'
        )
        with patch('jwt.PyJWKClient.fetch_data', side_effect=side_effect, return_value=tool_key.get_public_jwk()):
            response = self.client.post(
                reverse('lti_consumer:lti_consumer.access_token', args=[self.lti_config.config_id]),
                data=body,
                content_type='application/x-www-form-urlencoded',
                HTTP_USER_AGENT='tool-agent/1.0',
            )
        if response.status_code == 200:
            access_token = response.json()['access_token']
            self.secrets.extend([access_token, access_token.split('.')[2]])
        return response

    _tool_key = None

    @classmethod
    def _tool_private_key(cls):
        """
        Return a throwaway RSA key for the tool, generated once because it is slow.
        """
        if TrafficViewTestCase._tool_key is None:
            TrafficViewTestCase._tool_key = RSA.generate(2048).export_key()
        return TrafficViewTestCase._tool_key


@ddt.ddt
class TrafficLaunchTests(TrafficViewTestCase):
    """
    S1: the LTI 1.3 launch, from the login start to the signed message sent to the tool.
    """
    def test_launch_writes_login_start_request_id_token_and_response_in_order(self):
        response = self.launch()
        self.assertEqual(response.status_code, 200)
        records = self.records()
        self.assertEqual(
            [(record['event'], record['kind']) for record in records],
            [
                ('outbound', 'oidc.login_start'),
                ('request', 'launch'),
                ('outbound', 'launch.id_token'),
                ('response', 'launch'),
            ],
        )

    def test_launch_records_share_one_correlation_id_and_increasing_sequence(self):
        self.launch()
        _, request, id_token, response = self.records()
        self.assertEqual(len({request['corr_id'], id_token['corr_id'], response['corr_id']}), 1)
        self.assertLess(request['seq'], id_token['seq'])
        self.assertLess(id_token['seq'], response['seq'])

    def test_login_start_is_joined_to_the_launch_by_the_message_hint(self):
        self.launch()
        login_start, request, _, _ = self.records()
        self.assertEqual(
            login_start['body']['parameters']['lti_message_hint'],
            request['query']['lti_message_hint'],
        )

    def test_login_start_logs_the_parameters_sent_to_the_tool(self):
        self.launch()
        (login_start,) = self.records(kind='oidc.login_start')
        self.assertEqual(login_start['direction'], 'platform_to_tool')
        self.assertEqual(login_start['body']['url'], f'http://{TOOL_HOST}/oidc')
        self.assertEqual(login_start['body']['message_type'], 'LtiResourceLinkRequest')
        self.assertEqual(login_start['body']['parameters']['login_hint'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertEqual(login_start['body']['parameters']['client_id'], self.lti_config.lti_1p3_client_id)

    def test_launch_request_keeps_the_query_and_hashes_the_login_hint(self):
        self.launch()
        (request,) = self.records(event='request', kind='launch')
        self.assertEqual(request['direction'], 'tool_to_platform')
        self.assertEqual(request['method'], 'GET')
        self.assertEqual(request['query']['login_hint'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertEqual(request['query']['state'], 'st')
        self.assertEqual(request['query']['nonce'], 'nn')

    def test_launch_request_keeps_only_content_headers(self):
        self.launch()
        (request,) = self.records(event='request', kind='launch')
        self.assertLessEqual(set(request['headers']), CONTENT_HEADERS)
        self.assertNotIn('client_ip', request['headers'])

    def test_launch_record_names_the_matched_configuration(self):
        self.launch()
        (request,) = self.records(event='request', kind='launch')
        self.assertEqual(request['lti_config']['pk'], self.lti_config.pk)
        self.assertEqual(request['lti_config']['config_id'], str(self.lti_config.config_id))
        self.assertEqual(request['lti_config']['location'], str(self.lti_config.location))

    def test_id_token_claims_hash_the_learner_id_and_redact_personal_claims(self):
        self.launch()
        (id_token,) = self.records(kind='launch.id_token')
        claims = id_token['body']['id_token']['claims']
        self.assertEqual(claims['sub'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertEqual(claims['name'], '[REDACTED:name]')
        self.assertEqual(claims['email'], '[REDACTED:email]')
        self.assertEqual(claims['preferred_username'], '[REDACTED:username]')
        self.assertEqual(id_token['body']['url'], f'http://{TOOL_HOST}/launch')
        self.assertEqual(id_token['body']['state'], 'st')

    def test_id_token_signature_and_raw_token_are_not_logged(self):
        self.launch()
        (id_token,) = self.records(kind='launch.id_token')
        self.assertEqual(set(id_token['body']['id_token']), {'header', 'claims'})
        self.assertEqual(id_token['body']['id_token']['header']['alg'], 'RS256')

    def test_custom_claim_of_500_chars_is_logged_complete(self):
        self.launch()
        (id_token,) = self.records(kind='launch.id_token')
        custom = id_token['body']['id_token']['claims']['https://purl.imsglobal.org/spec/lti/claim/custom']
        self.assertEqual(custom['long_value'], 'x' * 500)
        self.assertEqual(custom['max_attempts'], '3')

    def test_custom_parameters_holding_learner_values_are_redacted(self):
        self.launch()
        (id_token,) = self.records(kind='launch.id_token')
        custom = id_token['body']['id_token']['claims']['https://purl.imsglobal.org/spec/lti/claim/custom']
        self.assertEqual(custom['student_email'], '[REDACTED:email]')
        self.assertEqual(custom['embedded'], '[REDACTED:pii-match]')
        self.assertEqual(custom['encoded_name'], '[REDACTED:pii-match]')

    def test_learner_values_not_shared_with_the_tool_are_redacted_in_custom_parameters(self):
        user = get_user_model().objects.create_user(
            username=LEARNER_USERNAME, email=LEARNER_EMAIL, first_name='Secret', last_name='Name',
        )
        launch_data = self.launch_data(
            user_id=user.id, name=None, email=None, preferred_username=None,
            custom_parameters={'login': LEARNER_USERNAME, 'who': f'by {LEARNER_NAME}', 'attempt': 'a-1'},
        )
        self.assertEqual(self.launch(launch_data).status_code, 200)
        (id_token,) = self.records(kind='launch.id_token')
        self.assertEqual(
            id_token['body']['id_token']['claims']['https://purl.imsglobal.org/spec/lti/claim/custom'],
            {'login': '[REDACTED:pii-match]', 'who': '[REDACTED:pii-match]', 'attempt': 'a-1'},
        )

    def test_lms_user_id_is_hashed_when_it_is_the_subject(self):
        self.launch(self.launch_data(external_user_id=None))
        (id_token,) = self.records(kind='launch.id_token')
        self.assertEqual(id_token['body']['id_token']['claims']['sub'], hash_id(LEARNER_USER_ID))
        (login_start,) = self.records(kind='oidc.login_start')
        self.assertEqual(login_start['body']['parameters']['login_hint'], hash_id(LEARNER_USER_ID))

    def test_response_record_has_status_and_outcome(self):
        self.launch()
        (response,) = self.records(event='response', kind='launch')
        self.assertEqual(response['status'], 200)
        self.assertEqual(response['body'], {'result': 'launched'})
        self.assertIsNone(response['error'])
        self.assertIsInstance(response['duration_ms'], int)

    def test_deep_linking_launch_logs_the_deep_linking_message(self):
        response = self.launch(
            self.launch_data(user_role='staff', message_type='LtiDeepLinkingRequest'),
            redirect_uri=f'http://{TOOL_HOST}/dl',
        )
        self.assertEqual(response.status_code, 200)
        (id_token,) = self.records(kind='launch.id_token')
        claims = id_token['body']['id_token']['claims']
        self.assertEqual(
            claims['https://purl.imsglobal.org/spec/lti/claim/message_type'], 'LtiDeepLinkingRequest',
        )
        self.assertIn('https://purl.imsglobal.org/spec/lti-dl/claim/deep_linking_settings', claims)
        (login_start,) = self.records(kind='oidc.login_start')
        self.assertEqual(login_start['body']['message_type'], 'LtiDeepLinkingRequest')

    def test_redirect_uri_not_registered_answers_400_and_logs_the_cause(self):
        response = self.launch(redirect_uri='http://evil.example/launch')
        self.assertEqual(response.status_code, 400)
        (logged,) = self.records(event='response', kind='launch')
        self.assertEqual(logged['status'], 400)
        self.assertEqual(logged['body'], {'result': 'launch_error'})
        self.assertEqual(logged['error']['class'], 'PreflightRequestValidationFailure')
        self.assertEqual(logged['error']['causes'][0]['class'], 'AssertionError')
        self.assertFalse(self.records(kind='launch.id_token'))

    def test_unhandled_error_in_the_launch_is_logged_as_500_and_raised_unchanged(self):
        error = ValueError(f'failed for {LEARNER_NAME}')
        with patch('lti_consumer.lti_1p3.consumer.LtiConsumer1p3._get_user_roles', side_effect=error):
            with self.assertRaises(ValueError) as caught:
                self.launch()
        self.assertIs(caught.exception, error)
        (logged,) = self.records(event='response', kind='launch')
        self.assertEqual(logged['status'], 500)
        self.assertEqual(logged['error'], {'class': 'ValueError'})
        self.assertTrue(self.records(event='request', kind='launch'))

    def test_launch_with_an_unknown_config_id_is_not_logged(self):
        self.launch()
        self.capture.lines.clear()
        response = self.client.get(
            reverse('lti_consumer:lti_consumer.launch_gate'),
            {'client_id': 'x', 'redirect_uri': 'http://x', 'login_hint': 'x', 'lti_message_hint': 'missing'},
        )
        self.assertIn(response.status_code, (400, 404))
        self.assertEqual(self.capture.lines, [])


@ddt.ddt
class TrafficKeysetTests(TrafficViewTestCase):
    """
    S2: the platform keyset the tool fetches, and the tool keyset the platform fetches.
    """
    def test_platform_keyset_request_and_response_are_logged(self):
        response = self.client.get(self.keyset_url())
        self.assertEqual(response.status_code, 200)
        request, logged = self.records()
        self.assertEqual(
            (request['event'], request['direction'], request['kind']), ('request', 'tool_to_platform', 'keyset'),
        )
        self.assertEqual(
            (logged['event'], logged['direction'], logged['status']), ('response', 'platform_to_tool', 200),
        )
        self.assertEqual(request['corr_id'], logged['corr_id'])

    def test_platform_keyset_body_holds_public_members_only(self):
        self.client.get(self.keyset_url())
        (logged,) = self.records(event='response')
        (key,) = logged['body']['keys']
        self.assertLessEqual({'kty', 'n', 'e', 'kid'}, set(key))
        for private_member in ('d', 'p', 'q', 'dp', 'dq', 'qi'):
            self.assertNotIn(private_member, key)

    def test_platform_keyset_log_matches_what_the_tool_received(self):
        response = self.client.get(self.keyset_url())
        (logged,) = self.records(event='response')
        received = json.loads(response.content)
        self.assertEqual([key['kid'] for key in logged['body']['keys']], [key['kid'] for key in received['keys']])

    def test_platform_keyset_by_location_is_logged(self):
        url = reverse(
            'lti_consumer:lti_consumer.public_keyset_endpoint_via_location', args=[str(self.lti_config.location)],
        )
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(self.records()), 2)

    def test_platform_keyset_of_an_external_configuration_is_logged_when_its_id_matches(self):
        jwk = {'keys': [{'kty': 'RSA', 'n': 'n1', 'e': 'AQAB', 'd': 'private'}]}
        external = {'version': LtiConfiguration.LTI_1P3, 'lti_1p3_public_jwk': jwk}
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(MATCH={'EXTERNAL_IDS': ['x:y']})), \
                patch('lti_consumer.plugin.views.get_external_config_from_filter', return_value=external):
            response = self.client.get(self.external_keyset_url())
        self.assertEqual(response.status_code, 200)
        request, logged = self.records()
        self.assertEqual(request['lti_config']['external_id'], 'x:y')
        self.assertEqual(logged['body']['keys'], [{'kty': 'RSA', 'n': 'n1', 'e': 'AQAB'}])

    def test_platform_keyset_of_an_external_configuration_is_not_logged_when_its_id_differs(self):
        external = {'version': LtiConfiguration.LTI_1P3, 'lti_1p3_public_jwk': {}}
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(MATCH={'EXTERNAL_IDS': ['other:id']})), \
                patch('lti_consumer.plugin.views.get_external_config_from_filter', return_value=external):
            response = self.client.get(self.external_keyset_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.capture.lines, [])

    def test_keyset_of_a_non_lti_1p3_configuration_answers_404_and_is_logged(self):
        self.lti_config.version = LtiConfiguration.LTI_1P1
        self.lti_config.save()
        self.assertEqual(self.client.get(self.keyset_url()).status_code, 404)
        (logged,) = self.records(event='response')
        self.assertEqual(logged['status'], 404)

    def test_keyset_of_an_unknown_configuration_answers_404_and_is_not_logged(self):
        url = reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=['075194d3-6885-417e-a8a8-6c931e272f00'])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.capture.lines, [])

    def test_post_to_the_keyset_is_not_logged(self):
        self.assertEqual(self.client.post(self.keyset_url()).status_code, 405)
        self.assertEqual(self.capture.lines, [])

    def test_tool_keyset_fetch_is_logged_with_its_public_keys(self):
        self.assertEqual(self.request_token().status_code, 200)
        (fetch,) = self.records(kind='tool_keyset')
        self.assertEqual((fetch['event'], fetch['direction']), ('outbound', 'platform_to_tool'))
        self.assertEqual(fetch['body']['url'], f'http://{TOOL_HOST}/keys')
        self.assertTrue(fetch['body']['ok'])
        self.assertEqual(fetch['body']['keys'][0]['kid'], 'tool-key-1')
        self.assertIsNone(fetch['error'])
        self.assertIsInstance(fetch['duration_ms'], int)

    def test_tool_keyset_fetch_belongs_to_the_request_that_needed_it(self):
        self.request_token()
        (token_request,) = self.records(event='request', kind='token')
        (fetch,) = self.records(kind='tool_keyset')
        self.assertEqual(fetch['corr_id'], token_request['corr_id'])
        self.assertLess(token_request['seq'], fetch['seq'])

    def test_tool_keyset_fetch_failure_is_logged_with_its_cause(self):
        self.request_token('unreachable')
        (fetch,) = self.records(kind='tool_keyset')
        self.assertFalse(fetch['body']['ok'])
        self.assertEqual(fetch['body']['keys'], [])
        self.assertEqual(fetch['error']['class'], 'PyJWKClientConnectionError')

    def test_tool_keyset_is_not_logged_when_the_tool_key_is_stored_on_the_block(self):
        response = self.request_token('static_key')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.records(kind='tool_keyset'))


class TrafficTokenTests(TrafficViewTestCase):
    """
    S3: the access token request from the tool and the token the platform answers with.
    """
    def test_token_success_logs_request_keyset_and_response(self):
        response = self.request_token()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(record['event'], record['kind']) for record in self.records()],
            [('request', 'token'), ('outbound', 'tool_keyset'), ('response', 'token')],
        )

    def test_token_request_logs_the_assertion_claims_without_its_signature(self):
        self.request_token()
        (request,) = self.records(event='request', kind='token')
        body = request['body']
        self.assertEqual(body['grant_type'], 'client_credentials')
        self.assertEqual(body['scope'], f'{AGS_SCOPE}score')
        self.assertEqual(body['client_assertion']['claims']['iss'], 'tool-client')
        self.assertEqual(body['client_assertion']['claims']['jti'], 'jti-1')
        self.assertEqual(set(body['client_assertion']), {'header', 'claims'})

    def test_token_request_headers_have_no_credentials(self):
        self.request_token()
        (request,) = self.records(event='request', kind='token')
        self.assertNotIn('Authorization', request['headers'])
        self.assertNotIn('Cookie', request['headers'])

    def test_token_response_logs_the_issued_token_claims_without_the_token(self):
        response = self.request_token()
        (logged,) = self.records(event='response', kind='token')
        claims = logged['body']['access_token']['claims']
        self.assertEqual(claims['scopes'], f'{AGS_SCOPE}score')
        self.assertEqual(logged['body']['token_type'], response.json()['token_type'])
        self.assertEqual(logged['status'], 200)

    def test_token_failure_when_the_keyset_is_unreachable_logs_the_real_cause(self):
        response = self.request_token('unreachable')
        self.assertEqual((response.status_code, response.json()), (400, {'error': 'invalid_client'}))
        (logged,) = self.records(event='response', kind='token')
        self.assertEqual(logged['status'], 400)
        self.assertEqual(logged['error']['class'], 'NoSuitableKeys')
        self.assertEqual(logged['error']['causes'][0]['class'], 'PyJWKClientConnectionError')
        self.assertEqual(logged['body'], {'error': 'invalid_client'})

    def test_expired_assertion_answers_unidentified_error_and_logs_the_real_class(self):
        response = self.request_token('expired')
        # The view does not map `ExpiredSignatureError`, so the tool is told "unidentified_error".
        self.assertEqual((response.status_code, response.json()), (400, {'error': 'unidentified_error'}))
        (logged,) = self.records(event='response', kind='token')
        self.assertEqual(logged['error']['class'], 'ExpiredSignatureError')
        self.assertEqual(logged['body'], {'error': 'unidentified_error'})

    def test_token_request_without_an_assertion_is_logged_with_its_error(self):
        response = self.client.post(
            reverse('lti_consumer:lti_consumer.access_token', args=[self.lti_config.config_id]),
            data='grant_type=client_credentials',
            content_type='application/x-www-form-urlencoded',
        )
        self.assertEqual(response.status_code, 400)
        (logged,) = self.records(event='response', kind='token')
        self.assertEqual(logged['status'], 400)
        self.assertIsNotNone(logged['error'])

    def test_token_for_an_unknown_configuration_is_not_logged(self):
        url = reverse('lti_consumer:lti_consumer.access_token', args=['075194d3-6885-417e-a8a8-6c931e272f00'])
        response = self.client.post(
            url, data='grant_type=client_credentials', content_type='application/x-www-form-urlencoded',
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.capture.lines, [])

    def test_get_to_the_token_endpoint_is_not_logged(self):
        url = reverse('lti_consumer:lti_consumer.access_token', args=[self.lti_config.config_id])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.capture.lines, [])


class TrafficLineItemTests(TrafficViewTestCase):
    """
    S4: line item create, read, update and delete.
    """
    def test_create_logs_request_and_response_with_the_same_correlation_id(self):
        self.authorize('lineitem')
        response = self.post_line_item(label='Created')
        self.assertEqual(response.status_code, 201)
        request, logged = self.records()
        self.assertEqual((request['event'], request['kind'], request['method']), ('request', 'ags.create', 'POST'))
        self.assertEqual((logged['event'], logged['kind'], logged['status']), ('response', 'ags.create', 201))
        self.assertEqual(request['corr_id'], logged['corr_id'])
        self.assertEqual(request['body']['label'], 'Created')
        self.assertEqual(request['body']['resourceId'], 'ext_cat_1')
        self.assertEqual(logged['body']['label'], 'Created')

    def test_request_logs_the_bearer_token_claims_and_scheme(self):
        self.authorize('lineitem')
        self.post_line_item()
        (request,) = self.records(event='request')
        self.assertEqual(request['auth']['scheme'], 'Bearer')
        self.assertEqual(request['auth']['claims']['scopes'], f'{AGS_SCOPE}lineitem')
        self.assertNotIn('Authorization', request['headers'])

    def test_label_of_300_chars_sent_by_the_tool_is_logged_complete(self):
        self.authorize('lineitem')
        self.post_line_item(label='L' * 300)
        (request,) = self.records(event='request', kind='ags.create')
        self.assertEqual(request['body']['label'], 'L' * 300)

    def test_label_of_100_chars_stored_on_a_line_item_is_logged_complete(self):
        label = 'é' * 100
        line_item = self.make_line_item(label=label)
        self.authorize('lineitem')
        self.assertEqual(self.client.get(self.score_url(line_item, 'detail')).status_code, 200)
        (logged,) = self.records(event='response', kind='ags.retrieve')
        self.assertEqual(logged['body']['label'], label)
        self.assertEqual(logged['line_item']['label'], label)

    def test_list_logs_the_line_items_returned(self):
        first, second = self.make_line_item(label='A'), self.make_line_item(label='B')
        self.authorize('lineitem')
        self.assertEqual(self.client.get(self.list_url).status_code, 200)
        (logged,) = self.records(event='response', kind='ags.list')
        self.assertEqual(sorted(item['label'] for item in logged['body']), ['A', 'B'])
        returned_ids = sorted(item['id'].rsplit('/', 1)[-1] for item in logged['body'])
        self.assertEqual(returned_ids, sorted([str(first.id), str(second.id)]))

    def test_retrieve_logs_the_line_item_in_the_request_and_the_response(self):
        line_item = self.make_line_item(label='Quiz 1')
        self.authorize('lineitem')
        self.assertEqual(self.client.get(self.score_url(line_item, 'detail')).status_code, 200)
        request, logged = self.records()
        self.assertEqual(request['kind'], 'ags.retrieve')
        self.assertEqual(request['line_item']['id'], line_item.id)
        self.assertEqual(logged['line_item']['label'], 'Quiz 1')

    def test_update_logs_request_and_response(self):
        line_item = self.make_line_item(label='Old')
        self.authorize('lineitem')
        response = self.client.put(
            self.score_url(line_item, 'detail'),
            data=json.dumps({'scoreMaximum': 50, 'label': 'New', 'resourceId': 'res-1', 'tag': 'grade'}),
            content_type=LINE_ITEM_CONTENT_TYPE,
        )
        self.assertEqual(response.status_code, 200)
        request, logged = self.records()
        self.assertEqual((request['kind'], request['body']['label']), ('ags.update', 'New'))
        # The line item bound to the records is the one loaded when the request arrived.
        self.assertEqual(request['line_item']['label'], 'Old')
        self.assertEqual(logged['status'], 200)
        self.assertEqual(logged['body']['label'], 'New')

    def test_delete_currently_answers_403_and_is_logged(self):
        # `LtiAgsPermissions` lists the action as `delete` but DRF calls it `destroy`, so even a token with the
        # `lineitem` scope is refused. This documents that behaviour; it is not a requirement of the traffic log.
        line_item = self.make_line_item()
        self.authorize('lineitem')
        response = self.client.delete(self.score_url(line_item, 'detail'))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(LtiAgsLineItem.objects.filter(pk=line_item.pk).exists())
        request, logged = self.records()
        self.assertEqual((request['kind'], request['method']), ('ags.destroy', 'DELETE'))
        self.assertEqual(request['line_item']['id'], line_item.id)
        self.assertEqual((logged['kind'], logged['status']), ('ags.destroy', 403))
        self.assertEqual(logged['error']['class'], 'PermissionDenied')

    def test_request_without_a_token_answers_403_and_logs_the_error(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        request, logged = self.records()
        self.assertIsNone(request['auth'])
        self.assertEqual(logged['status'], 403)
        self.assertEqual(logged['error']['class'], 'AuthenticationFailed')

    def test_token_without_the_needed_scope_answers_403_and_is_logged(self):
        self.authorize('score')
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        (logged,) = self.records(event='response')
        self.assertEqual(logged['status'], 403)
        self.assertEqual(logged['error']['class'], 'PermissionDenied')

    def test_invalid_token_is_logged_without_its_value(self):
        self.secrets.append('not-a-real-token')
        self.client.credentials(HTTP_AUTHORIZATION='Bearer not-a-real-token')
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        (request,) = self.records(event='request')
        self.assertEqual(request['auth']['scheme'], 'Bearer')
        self.assertEqual(request['auth']['undecodable'], True)

    def test_unknown_authorization_scheme_is_logged_as_unknown(self):
        self.client.credentials(HTTP_AUTHORIZATION='Negotiate abcdef')
        self.client.get(self.list_url)
        (request,) = self.records(event='request')
        self.assertEqual(request['auth'], {'scheme': '[UNKNOWN]'})

    def test_malformed_json_still_answers_400_and_is_logged_as_unparsed(self):
        self.authorize('lineitem')
        response = self.client.post(self.list_url, data='{bad json', content_type=LINE_ITEM_CONTENT_TYPE)
        self.assertEqual(response.status_code, 400)
        request, logged = self.records()
        self.assertEqual(request['body']['unparsed'], True)
        self.assertEqual(logged['status'], 400)
        self.assertEqual(logged['error']['class'], 'ParseError')

    def test_line_item_of_another_configuration_is_not_attached_to_the_record(self):
        other = LtiConfiguration.objects.create(
            location=UsageKey.from_string('block-v1:edX+Other+Course+type@lti_consumer+block@other'),
            version=LtiConfiguration.LTI_1P3,
        )
        foreign = LtiAgsLineItem.objects.create(
            lti_configuration=other, resource_id='r', resource_link_id=other.location, label='Foreign', score_maximum=1,
        )
        self.authorize('lineitem')
        response = self.client.get(self.score_url(foreign, 'detail'))
        self.assertEqual(response.status_code, 404)
        (request,) = self.records(event='request')
        self.assertIsNone(request['line_item'])

    def test_non_numeric_configuration_id_is_not_logged_and_the_response_is_unchanged(self):
        response = self.client.get('/lti_consumer/v1/lti/abc/lti-ags')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.capture.lines, [])

    def test_unknown_configuration_id_is_not_logged(self):
        response = self.client.get('/lti_consumer/v1/lti/99999/lti-ags')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.capture.lines, [])

    def test_unhandled_error_is_logged_as_500_and_raised_unchanged(self):
        self.authorize('lineitem')
        error = RuntimeError(f'broken for {LEARNER_NAME}')
        with patch('lti_consumer.plugin.views.LtiAgsLineItemViewset.list', side_effect=error):
            with self.assertRaises(RuntimeError) as caught:
                self.client.get(self.list_url)
        self.assertIs(caught.exception, error)
        (logged,) = self.records(event='response')
        self.assertEqual(logged['status'], 500)
        self.assertEqual(logged['error'], {'class': 'RuntimeError'})


class TrafficScoreTests(TrafficViewTestCase):
    """
    S5, S6 and S7: score passback.
    """
    def setUp(self):
        super().setUp()
        self.xblock.due = timezone.now() + timedelta(days=9)
        self.xblock.has_score = True
        patcher = patch.object(type(self.xblock), 'set_user_module_score')
        self.set_user_module_score = patcher.start()
        self.addCleanup(patcher.stop)
        self.authorize('score')

    def test_score_post_logs_request_grade_publish_and_response(self):
        line_item = self.make_line_item()
        response = self.post_score(line_item, given=80)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            [(record['event'], record['kind']) for record in self.records()],
            [
                ('request', 'ags.scores'),
                ('grade_publish', 'grade_publish'),
                ('ags.score.persistence', 'ags.score.persistence'),
                ('response', 'ags.scores'),
            ],
        )
        self.assertEqual(len({record['corr_id'] for record in self.records()}), 1)

    def test_score_request_logs_the_values_the_tool_sent(self):
        line_item = self.make_line_item(label='Quiz', tag='grade')
        self.post_score(line_item, given=80)
        (request,) = self.records(event='request')
        self.assertEqual(request['body']['scoreGiven'], 80)
        self.assertEqual(request['body']['scoreMaximum'], 100)
        self.assertEqual(request['body']['userId'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertEqual(request['body']['attemptId'], 'a-1')
        self.assertEqual(request['body']['gradingProgress'], 'FullyGraded')
        self.assertEqual(request['body']['timestamp'], '2027-01-01T00:00:00+00:00')
        self.assertEqual(request['line_item']['label'], 'Quiz')

    def test_score_response_logs_the_saved_score_and_no_previous_score_for_a_first_post(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=80)
        (logged,) = self.records(event='response')
        self.assertEqual(logged['status'], 201)
        self.assertEqual(logged['body']['scoreGiven'], 80.0)
        self.assertEqual(logged['body']['userId'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertIsNone(logged['prev'])
        self.assertEqual(logged['line_item']['id'], line_item.id)

    def test_grade_publish_record_gives_the_normalized_score(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=80)
        (publish,) = self.records(event='grade_publish')
        self.assertEqual(publish['body']['outcome'], 'published')
        self.assertAlmostEqual(publish['body']['normalized_score'], 0.8)
        self.assertEqual(publish['body']['score']['scoreGiven'], 80.0)
        self.assertEqual(publish['line_item']['id'], line_item.id)
        self.set_user_module_score.assert_called_once()

    def test_interim_score_logs_that_it_was_not_published(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=10, grading_progress='Pending')
        (publish,) = self.records(event='grade_publish')
        self.assertEqual(publish['body']['outcome'], 'not_fully_graded')
        self.set_user_module_score.assert_not_called()

    def test_comment_text_is_replaced_by_a_length_marker(self):
        line_item = self.make_line_item()
        self.post_score(line_item, comment=LEARNER_COMMENT)
        (request,) = self.records(event='request')
        self.assertEqual(
            request['body']['comment'],
            {'kind': 'text', 'len': len(LEARNER_COMMENT), 'lines': 1, 'has_digits': False},
        )
        (logged,) = self.records(event='response')
        self.assertEqual(logged['body']['comment']['kind'], 'text')

    def test_json_comment_logs_keys_and_scalar_values_only(self):
        line_item = self.make_line_item()
        comment = json.dumps({'attempt': 2, 'note': LEARNER_COMMENT, 'status': 'done'})
        self.post_score(line_item, comment=comment)
        (request,) = self.records(event='request')
        self.assertEqual(
            request['body']['comment']['value'],
            {'attempt': 2, 'note': {'str_len': len(LEARNER_COMMENT)}, 'status': 'done'},
        )

    def test_comment_text_is_logged_only_with_the_separate_flag(self):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(LOG_COMMENT_TEXT=True)):
            self.post_score(self.make_line_item(), comment='plain feedback text')
        (request,) = self.records(event='request')
        self.assertEqual(request['body']['comment'], 'plain feedback text')

    def test_email_in_a_comment_stays_redacted_even_with_the_flag(self):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(LOG_COMMENT_TEXT=True)):
            self.post_score(self.make_line_item(), comment=f'write to {LEARNER_EMAIL}')
        (request,) = self.records(event='request')
        self.assertEqual(request['body']['comment'], 'write to [REDACTED:email]')

    def test_several_line_items_keep_their_own_scores_and_records(self):
        first = self.make_line_item(label='First', resource_id='r1')
        second = self.make_line_item(label='Second', resource_id='r2')
        self.post_score(first, given=90)
        self.post_score(second, given=40, user_id='ext-other-789')
        responses = self.records(event='response')
        self.assertEqual(
            [(r['line_item']['id'], r['line_item']['label'], r['body']['scoreGiven']) for r in responses],
            [(first.id, 'First', 90.0), (second.id, 'Second', 40.0)],
        )
        self.assertEqual(
            LtiAgsScore.objects.get(line_item=first).score_given, 90,
        )
        self.assertEqual(LtiAgsScore.objects.get(line_item=second).score_given, 40)

    def test_scores_of_different_line_items_are_not_taken_as_previous_scores(self):
        first, second = self.make_line_item(label='First'), self.make_line_item(label='Second')
        self.post_score(first, given=90)
        self.post_score(second, given=40)
        second_response = self.records(event='response')[1]
        self.assertIsNone(second_response['prev'])

    def test_repeated_score_logs_the_previous_score_it_replaces(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=80, timestamp='2027-01-01T00:00:00+00:00')
        self.post_score(line_item, given=60, timestamp='2027-01-02T00:00:00+00:00')
        first, second = self.records(event='response')
        self.assertIsNone(first['prev'])
        self.assertEqual(second['prev']['scoreGiven'], 80.0)
        self.assertEqual(second['body']['scoreGiven'], 60.0)
        self.assertEqual(second['status'], 201)

    def test_first_score_is_logged_as_created_once_committed(self):
        self.post_score(self.make_line_item(), given=80)

        (record,) = self.records(event='ags.score.persistence')
        stored = LtiAgsScore.objects.get()
        body = record['body']
        self.assertEqual(body['operation'], 'created')
        self.assertEqual(body['score_record_id'], stored.pk)
        self.assertEqual(body['line_item_id'], stored.line_item_id)
        self.assertEqual(body['lti_config_id'], stored.line_item.lti_configuration_id)
        self.assertEqual(body['learner_ref'], hash_id(stored.user_id))
        self.assertEqual(body['incoming']['scoreGiven'], 80.0)
        self.assertIsNone(body['previous'])
        self.assertIsNone(body['numeric_value_changed'])
        self.assertTrue(body['transaction_committed'])
        self.assertEqual(record['corr_id'], self.records(event='response')[0]['corr_id'])

    def test_repeated_score_is_logged_as_updated_with_the_value_comparison(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=80, timestamp='2027-01-01T00:00:00+00:00')
        self.post_score(line_item, given=80, timestamp='2027-01-02T00:00:00+00:00')
        self.post_score(line_item, given=90, timestamp='2027-01-03T00:00:00+00:00')

        _, same, changed = [record['body'] for record in self.records(event='ags.score.persistence')]
        self.assertEqual(same['operation'], 'updated')
        self.assertFalse(same['numeric_value_changed'])
        self.assertNotEqual(same['previous']['timestamp'], same['incoming']['timestamp'])
        self.assertTrue(changed['numeric_value_changed'])
        self.assertEqual(changed['previous']['scoreGiven'], 80.0)
        self.assertEqual(changed['incoming']['scoreGiven'], 90.0)
        self.assertEqual(changed['score_record_id'], same['score_record_id'])

    def test_score_is_logged_as_persisted_only_after_the_commit(self):
        line_item = self.make_line_item()
        with transaction.atomic():
            self.post_score(line_item, given=80)
            self.assertEqual(self.records(event='ags.score.persistence'), [])

        self.assertEqual(len(self.records(event='ags.score.persistence')), 1)

    def test_rolled_back_score_is_not_logged_as_persisted(self):
        line_item = self.make_line_item()
        with transaction.atomic():
            self.post_score(line_item, given=80)
            transaction.set_rollback(True)

        self.assertFalse(LtiAgsScore.objects.exists())
        self.assertEqual(self.records(event='ags.score.persistence'), [])

    def test_previous_score_is_only_the_same_learners_score(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=80, user_id='ext-a')
        self.post_score(line_item, given=60, user_id='ext-b', timestamp='2027-01-02T00:00:00+00:00')
        self.assertIsNone(self.records(event='response')[1]['prev'])

    def test_score_with_a_timestamp_already_stored_answers_400_and_logs_the_reason(self):
        line_item = self.make_line_item()
        self.post_score(line_item, given=80)
        response = self.post_score(line_item, given=60)
        self.assertEqual(response.status_code, 400)
        logged = self.records(event='response')[-1]
        self.assertEqual(logged['status'], 400)
        self.assertEqual(logged['body'], {'timestamp': ['Score already exists for the provided timestamp']})
        self.assertEqual(logged['error']['class'], 'ValidationError')
        self.assertEqual(logged['prev']['scoreGiven'], 80.0)
        self.assertEqual(LtiAgsScore.objects.get().score_given, 80)

    def test_every_repeated_post_writes_its_own_records(self):
        line_item = self.make_line_item()
        for day in (1, 2, 3):
            self.post_score(line_item, given=50 + day, timestamp=f'2027-01-0{day}T00:00:00+00:00')
        self.assertEqual(len(self.records(event='request')), 3)
        self.assertEqual(len(self.records(event='response')), 3)
        self.assertEqual(len({record['corr_id'] for record in self.records()}), 3)

    def test_score_without_the_score_scope_answers_403_and_is_logged(self):
        line_item = self.make_line_item()
        self.authorize('lineitem')
        response = self.post_score(line_item)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.records(event='response')[0]['status'], 403)
        self.assertFalse(LtiAgsScore.objects.exists())

    def test_publish_failure_is_logged_with_its_class_and_still_raised(self):
        line_item = self.make_line_item()
        self.set_user_module_score.side_effect = RuntimeError(f'cannot save for {LEARNER_NAME}')
        with self.assertRaises(RuntimeError):
            self.post_score(line_item)
        (publish,) = self.records(event='grade_publish')
        self.assertEqual(publish['body']['outcome'], 'error')
        self.assertEqual(publish['error'], {'class': 'RuntimeError'})
        self.assertEqual(self.records(event='response')[-1]['status'], 500)


class TrafficResultsTests(TrafficViewTestCase):
    """
    S8: reading results back.
    """
    def setUp(self):
        super().setUp()
        self.authorize('result.readonly')

    def add_scores(self, line_item, count, prefix='ext', comment='plain'):
        for number in range(count):
            LtiAgsScore.objects.create(
                line_item=line_item, user_id=f'{prefix}-{number}', score_given=1, score_maximum=2,
                timestamp=timezone.now() - timedelta(minutes=number), activity_progress='Completed',
                grading_progress='Pending', comment=comment,
            )

    def test_results_request_and_response_are_logged(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 2)
        response = self.client.get(self.score_url(line_item, 'results'))
        self.assertEqual(response.status_code, 200)
        request, logged = self.records()
        self.assertEqual((request['kind'], request['method']), ('ags.results', 'GET'))
        self.assertEqual(request['line_item']['id'], line_item.id)
        self.assertEqual(logged['status'], 200)
        self.assertEqual(len(logged['body']), 2)
        self.assertEqual({row['userId'] for row in logged['body']}, {hash_id('ext-0'), hash_id('ext-1')})

    def test_results_hash_the_user_ids_and_keep_the_scores(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 1)
        self.client.get(self.score_url(line_item, 'results'))
        (logged,) = self.records(event='response')
        row = logged['body'][0]
        self.assertEqual((row['userId'], row['resultScore'], row['resultMaximum']), (hash_id('ext-0'), 1.0, 2.0))

    def test_results_of_one_line_item_do_not_include_another(self):
        first, second = self.make_line_item(label='A'), self.make_line_item(label='B')
        self.add_scores(first, 2, prefix='first')
        self.add_scores(second, 3, prefix='second')
        self.client.get(self.score_url(first, 'results'))
        (logged,) = self.records(event='response')
        self.assertEqual({row['userId'] for row in logged['body']}, {hash_id('first-0'), hash_id('first-1')})

    def test_results_for_one_user_log_only_that_users_row(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 3)
        url = reverse('lti_consumer:lti-ags-view-results', kwargs={
            'lti_config_id': self.lti_config.id, 'pk': line_item.id, 'user_id': 'ext-1',
        })
        self.assertEqual(self.client.get(url).status_code, 200)
        (request,) = self.records(event='request')
        self.assertTrue(request['path'].endswith(f"/results/{hash_id('ext-1')}"))
        (logged,) = self.records(event='response')
        self.assertEqual([row['userId'] for row in logged['body']], [hash_id('ext-1')])

    def test_results_leave_out_scores_without_a_value(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 1)
        LtiAgsScore.objects.create(
            line_item=line_item, user_id='ext-empty', score_given=None, score_maximum=None, timestamp=timezone.now(),
            activity_progress='Initialized', grading_progress='NotReady',
        )
        self.client.get(self.score_url(line_item, 'results'))
        (logged,) = self.records(event='response')
        self.assertEqual([row['userId'] for row in logged['body']], [hash_id('ext-0')])

    def test_results_limit_is_logged_in_the_query_and_applied_to_the_body(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 5)
        self.client.get(self.score_url(line_item, 'results'), {'limit': 2})
        (request,) = self.records(event='request')
        self.assertEqual(request['query'], {'limit': '2'})
        (logged,) = self.records(event='response')
        self.assertEqual(len(logged['body']), 2)

    def test_comment_text_in_results_is_replaced_by_a_marker(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 1, comment=LEARNER_COMMENT)
        self.client.get(self.score_url(line_item, 'results'))
        (logged,) = self.records(event='response')
        self.assertEqual(logged['body'][0]['comment']['kind'], 'text')

    def test_results_of_about_20_kb_are_logged_in_reassemblable_parts(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 100)
        self.assertEqual(self.client.get(self.score_url(line_item, 'results')).status_code, 200)
        lines = self.capture.lines
        self.assertGreater(len(lines), 2)
        self.assertTrue(all(len(line.encode()) <= 4000 for line in lines))
        (logged,) = self.records(event='response')
        self.assertGreater(logged['body_len'], 20000)
        self.assertFalse(logged['body_truncated'])
        self.assertEqual(len(logged['body']), 100)
        self.assertEqual({row['userId'] for row in logged['body']}, {hash_id(f'ext-{n}') for n in range(100)})

    def test_parts_of_a_split_record_are_numbered_and_share_one_record_id(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 80)
        self.client.get(self.score_url(line_item, 'results'))
        parts = [json.loads(line) for line in self.capture.lines if 'chunk' in json.loads(line)]
        by_record = {}
        for part in parts:
            by_record.setdefault(part['rec_id'], []).append(part)
        (record_parts,) = [parts for parts in by_record.values() if parts[0]['event'] == 'response']
        self.assertEqual([part['part'] for part in record_parts], list(range(1, len(record_parts) + 1)))
        self.assertEqual({part['parts_total'] for part in record_parts}, {len(record_parts)})

    def test_results_body_above_the_cap_is_truncated_and_flagged(self):
        line_item = self.make_line_item()
        self.add_scores(line_item, 80)
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(MAX_BODY_CHARS=5000)):
            response = self.client.get(self.score_url(line_item, 'results'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 80)
        (logged,) = self.records(event='response')
        self.assertTrue(logged['body_truncated'])
        self.assertGreater(logged['body_len'], 5000)
        self.assertEqual(len(logged['body']), 5000)


class TrafficDeepLinkingResponseTests(ResetSequencesAfterTestMixin, TrafficLogTestMixin, LtiDeepLinkingTestCase):
    """
    S9: the deep linking response the tool posts back.
    """
    def setUp(self):
        super().setUp()
        for name, value in (
            ('lti_1p3_launch_url', f'http://{TOOL_HOST}/launch'),
            ('lti_1p3_oidc_url', f'http://{TOOL_HOST}/oidc'),
        ):
            setattr(self.xblock, name, value)
        compat_mock = patch('lti_consumer.signals.signals.compat')
        self.addCleanup(compat_mock.stop)
        compat_mock.start().user_has_studio_write_access.return_value = True
        access = patch('lti_consumer.plugin.views.compat.user_has_studio_write_access', return_value=True)
        self.addCleanup(access.stop)
        self.has_access = access.start()
        self.url = f'/lti_consumer/v1/lti/{self.lti_config.id}/lti-dl/response'

    def build_response(self, content_items=None):
        """
        Return a deep linking response signed with the platform key, which the tests use as the tool key.
        """
        consumer = self.lti_config.get_lti_consumer()
        token = consumer.key_handler.encode_and_sign({
            'iss': consumer.client_id,
            'aud': consumer.iss,
            'https://purl.imsglobal.org/spec/lti/claim/deployment_id': consumer.deployment_id,
            'https://purl.imsglobal.org/spec/lti/claim/message_type': 'LtiDeepLinkingResponse',
            'https://purl.imsglobal.org/spec/lti/claim/version': '1.3.0',
            'https://purl.imsglobal.org/spec/lti-dl/claim/content_items': content_items or [],
        })
        self.secrets.extend([token, token.split('.')[2]])
        return token

    def post(self, content_items=None, token=None):
        return self.client.post(
            self.url,
            {'JWT': token or self.build_response(content_items)},
            HTTP_USER_AGENT=BROWSER_AGENT,
            REMOTE_ADDR=BROWSER_IP,
        )

    def test_saved_response_logs_the_decoded_content_items_and_the_outcome(self):
        item = {
            'type': 'ltiResourceLink', 'url': f'http://{TOOL_HOST}/activity/1', 'title': 'Activity',
            'custom': {'attempt': '1'}, 'lineItem': {'tag': 'grade', 'scoreMaximum': 10},
        }
        self.assertEqual(self.post([item]).status_code, 200)
        request, logged = self.records()
        self.assertEqual((request['kind'], request['direction']), ('dl.response', 'tool_to_platform'))
        claims = request['body']['JWT']['claims']
        self.assertEqual(claims['https://purl.imsglobal.org/spec/lti-dl/claim/content_items'][0]['url'], item['url'])
        self.assertEqual(set(request['body']['JWT']), {'header', 'claims'})
        self.assertEqual((logged['status'], logged['body']), (200, {'result': 'saved', 'items_saved': 1}))
        self.assertEqual(request['corr_id'], logged['corr_id'])

    def test_deep_linking_request_keeps_only_content_headers(self):
        self.post()
        (request,) = self.records(event='request')
        self.assertLessEqual(set(request['headers']), CONTENT_HEADERS)

    def test_invalid_token_answers_403_and_logs_the_decode_error(self):
        response = self.client.post(self.url, {'JWT': 'bad-token'})
        self.assertEqual(response.status_code, 403)
        request, logged = self.records()
        self.assertEqual(request['body']['JWT'], {'undecodable': True, 'len': 9})
        self.assertEqual(logged['status'], 403)
        self.assertEqual(logged['body'], {'result': 'permission_denied'})
        self.assertEqual(logged['error']['class'], 'DecodeError')

    def test_unsupported_content_type_answers_400_and_logs_why(self):
        response = self.post([{'type': 'invalid_content_type'}])
        self.assertEqual(response.status_code, 400)
        (logged,) = self.records(event='response')
        self.assertEqual(logged['status'], 400)
        self.assertEqual(logged['body'], {'result': 'content_type_not_supported'})
        self.assertIsNotNone(logged['error'])

    def test_user_without_studio_access_answers_403_and_logs_it(self):
        self.has_access.return_value = False
        self.assertEqual(self.post().status_code, 403)
        (logged,) = self.records(event='response')
        self.assertEqual(logged['status'], 403)
        self.assertEqual(logged['body'], {'result': 'permission_denied'})

    def test_unknown_configuration_answers_404_and_is_not_logged(self):
        response = self.client.post('/lti_consumer/v1/lti/12345/lti-dl/response')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.capture.lines, [])

    def test_get_is_not_logged(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.capture.lines, [])


class TrafficLeakTests(TrafficViewTestCase):
    """
    No credential, name, email, username, browser IP or user agent in any scenario, and learner ids only as hashes.
    """
    def run_every_scenario(self):
        """
        Run a launch, both keyset directions, a token, line item calls, scores and results in one test.
        """
        self.launch()
        self.launch(self.launch_data(external_user_id=None))
        self.client.get(self.keyset_url())
        self.request_token()
        self.request_token('unreachable')
        self.request_token('expired')
        self.launch(redirect_uri='http://evil.example/launch')

        with patch.object(type(self.xblock), 'set_user_module_score'):
            self.xblock.due = timezone.now() + timedelta(days=9)
            self.xblock.has_score = True
            self.authorize('lineitem', 'score', 'result.readonly')
            self.post_line_item(label='Created')
            line_item = self.make_line_item()
            self.post_score(line_item, given=80)
            note = json.dumps({'note': LEARNER_COMMENT})
            self.post_score(line_item, given=60, timestamp='2027-01-02T00:00:00+00:00', comment=note)
            self.post_score(line_item, given=60, timestamp='2027-01-02T00:00:00+00:00')
            self.client.get(self.score_url(line_item, 'results'))
            self.client.get(self.list_url)
            self.client.delete(self.score_url(line_item, 'detail'))

    def test_no_secret_or_personal_value_appears_in_any_scenario(self):
        self.run_every_scenario()
        self.assertGreater(len(self.capture.lines), 20)
        self.assertEqual(find_leaks(self.capture.lines, self.secrets), [])

    def test_learner_ids_appear_only_hashed(self):
        self.run_every_scenario()
        text = '\n'.join(self.capture.lines)
        for opaque in (LEARNER_EXTERNAL_ID, LEARNER_USER_ID):
            self.assertNotIn(opaque, text)
        hashed = hash_id(LEARNER_EXTERNAL_ID)
        self.assertIn('"login_hint": "' + hashed + '"', text)
        self.assertIn('"sub": "' + hashed + '"', text)

    def test_the_leak_check_detects_a_leak(self):
        raw_jwt = 'eyJhbGciOiJSUzI1NiJ9.eyJhIjoxfQ.c2ln'
        for leak in (LEARNER_NAME, LEARNER_EMAIL, BROWSER_IP, BROWSER_AGENT, 'Bearer abc.def', raw_jwt):
            self.assertTrue(find_leaks([f'{{"x": "{leak}"}}']), leak)
        for raw_id in (LEARNER_USER_ID, LEARNER_EXTERNAL_ID):
            self.assertTrue(find_leaks([f'{{"sub": "{raw_id}"}}']), raw_id)
        self.assertEqual(find_leaks([f'{{"sub": "{hash_id(LEARNER_EXTERNAL_ID)}"}}']), [])


class TrafficLearnerIdTests(TrafficViewTestCase):
    """
    One learner has one hash in every record that names them, and different learners have different hashes.
    """
    def setUp(self):
        super().setUp()
        self.xblock.due = timezone.now() + timedelta(days=9)
        self.xblock.has_score = True
        patcher = patch.object(type(self.xblock), 'set_user_module_score')
        patcher.start()
        self.addCleanup(patcher.stop)

    def results_url(self, line_item, user_id):
        return reverse('lti_consumer:lti-ags-view-results', kwargs={
            'lti_config_id': self.lti_config.id, 'pk': line_item.id, 'user_id': user_id,
        })

    def test_one_learner_has_one_hash_from_login_start_to_results(self):
        self.launch()
        self.authorize('score', 'result.readonly')
        line_item = self.make_line_item()
        self.post_score(line_item, given=50)
        self.post_score(line_item, given=60, timestamp='2027-01-02T00:00:00+00:00')
        self.client.get(self.results_url(line_item, LEARNER_EXTERNAL_ID))

        (login_start,) = self.records(kind='oidc.login_start')
        (launch,) = self.records(event='request', kind='launch')
        (id_token,) = self.records(kind='launch.id_token')
        request = self.records(event='request', kind='ags.scores')[-1]
        response = self.records(event='response', kind='ags.scores')[-1]
        persistence = self.records(event='ags.score.persistence')[-1]
        publish = self.records(event='grade_publish')[-1]
        (results_request,) = self.records(event='request', kind='ags.results')
        (results,) = self.records(event='response', kind='ags.results')

        expected = hash_id(LEARNER_EXTERNAL_ID)
        self.assertEqual(
            {
                'login_start': login_start['body']['parameters']['login_hint'],
                'launch': launch['query']['login_hint'],
                'sub': id_token['body']['id_token']['claims']['sub'],
                'score request': request['body']['userId'],
                'score response': response['body']['userId'],
                'previous score': response['prev']['userId'],
                'persistence': persistence['body']['learner_ref'],
                'grade publish': publish['body']['score']['userId'],
                'results path': results_request['path'].rsplit('/', 1)[1],
                'results row': results['body'][0]['userId'],
                'results id url': results['body'][0]['id'].rstrip('/').rsplit('/', 1)[1],
            },
            dict.fromkeys([
                'login_start', 'launch', 'sub', 'score request', 'score response', 'previous score', 'persistence',
                'grade publish', 'results path', 'results row', 'results id url',
            ], expected),
        )

    def test_message_hint_is_hashed_in_login_start_and_launch(self):
        self.launch()
        (login_start,) = self.records(kind='oidc.login_start')
        (launch,) = self.records(event='request', kind='launch')
        hint = login_start['body']['parameters']['lti_message_hint']
        self.assertRegex(hint, r'^hashed:[0-9a-f]{32}$')
        self.assertEqual(launch['query']['lti_message_hint'], hint)

    def test_two_learners_in_one_results_list_keep_distinct_hashes(self):
        self.authorize('result.readonly')
        line_item = self.make_line_item()
        for user_id in (LEARNER_EXTERNAL_ID, 'second-learner-789'):
            LtiAgsScore.objects.create(
                line_item=line_item, user_id=user_id, score_given=1, score_maximum=2, timestamp=timezone.now(),
                activity_progress='Completed', grading_progress='Pending',
            )
        self.client.get(self.score_url(line_item, 'results'))
        (logged,) = self.records(event='response')
        rows = {row['userId']: row['id'].rstrip('/').rsplit('/', 1)[1] for row in logged['body']}
        expected = [hash_id(LEARNER_EXTERNAL_ID), hash_id('second-learner-789')]
        self.assertEqual(rows, {value: value for value in expected})
        self.assertNotIn('second-learner-789', '\n'.join(self.capture.lines))

    def test_learner_in_a_one_word_comment_of_an_unfiltered_results_list_is_hashed(self):
        self.authorize('result.readonly')
        line_item = self.make_line_item()
        LtiAgsScore.objects.create(
            line_item=line_item, user_id=LEARNER_EXTERNAL_ID, score_given=1, score_maximum=2, timestamp=timezone.now(),
            activity_progress='Completed', grading_progress='Pending', comment=LEARNER_EXTERNAL_ID,
        )
        self.client.get(self.score_url(line_item, 'results'))
        (logged,) = self.records(event='response')
        self.assertEqual(logged['body'][0]['comment'], hash_id(LEARNER_EXTERNAL_ID))

    def test_learner_named_in_the_results_url_is_hashed_in_the_line_item_label(self):
        self.authorize('result.readonly')
        line_item = self.make_line_item(label=f'Quiz for {LEARNER_EXTERNAL_ID}')
        self.client.get(self.results_url(line_item, LEARNER_EXTERNAL_ID))
        (request,) = self.records(event='request')
        self.assertEqual(request['line_item']['label'], f'Quiz for {hash_id(LEARNER_EXTERNAL_ID)}')

    def test_learner_named_in_the_results_query_is_hashed_in_the_line_item_label(self):
        self.authorize('result.readonly')
        line_item = self.make_line_item(label=f'Quiz for {LEARNER_EXTERNAL_ID}')
        self.client.get(self.score_url(line_item, 'results'), {'userId': LEARNER_EXTERNAL_ID})
        (request,) = self.records(event='request')
        self.assertEqual(request['query']['userId'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertEqual(request['line_item']['label'], f'Quiz for {hash_id(LEARNER_EXTERNAL_ID)}')

    def test_learner_named_in_the_score_body_is_hashed_in_a_one_word_comment_and_the_label(self):
        self.authorize('score')
        line_item = self.make_line_item(label=f'Quiz for {LEARNER_EXTERNAL_ID}')
        self.post_score(line_item, comment=LEARNER_EXTERNAL_ID)
        (request,) = self.records(event='request')
        self.assertEqual(request['body']['comment'], hash_id(LEARNER_EXTERNAL_ID))
        self.assertEqual(request['line_item']['label'], f'Quiz for {hash_id(LEARNER_EXTERNAL_ID)}')

    def test_launch_learner_ids_inside_custom_parameter_text_are_hashed(self):
        self.launch(self.launch_data(custom_parameters={
            'external': f'for {LEARNER_EXTERNAL_ID}', 'internal': f'for {LEARNER_USER_ID}',
        }))
        (id_token,) = self.records(kind='launch.id_token')
        self.assertEqual(
            id_token['body']['id_token']['claims']['https://purl.imsglobal.org/spec/lti/claim/custom'],
            {'external': f'for {hash_id(LEARNER_EXTERNAL_ID)}', 'internal': f'for {hash_id(LEARNER_USER_ID)}'},
        )

    def test_token_records_keep_the_client_id_as_the_subject(self):
        client_id = self.lti_config.lti_1p3_client_id
        self.assertEqual(self.request_token().status_code, 200)
        (response,) = self.records(event='response', kind='token')
        self.assertEqual(response['body']['access_token']['claims']['sub'], client_id)


@ddt.ddt
class TrafficOffAndFilterTests(TrafficViewTestCase):
    """
    The log is silent when it is off or the tool is not selected, and the responses do not change.
    """
    # list, score, results, keyset, token, launch
    NORMAL_STATUSES = [200, 201, 200, 200, 200, 200]

    def run_requests(self):
        """
        Run requests on every endpoint family and return their `(status, content)`.
        """
        results = []
        self.xblock.due = timezone.now() + timedelta(days=9)
        self.xblock.has_score = True
        with patch.object(type(self.xblock), 'set_user_module_score'):
            self.authorize('lineitem', 'score', 'result.readonly')
            line_item = self.make_line_item()
            results.append(self.client.get(self.list_url))
            results.append(self.post_score(line_item))
            results.append(self.client.get(self.score_url(line_item, 'results')))
        results.append(self.client.get(self.keyset_url()))
        results.append(self.request_token())
        results.append(self.launch())
        return [response.status_code for response in results]

    @ddt.data(
        {},
        {'ENABLED_UNTIL': '2020-01-01T00:00:00Z'},
        {'ENABLED_UNTIL': ''},
        {'ENABLED_UNTIL': 'junk'},
        {'MATCH': {}},
        {'MATCH': {'TOOL_HOSTS': []}},
        {'MATCH': {'TOOL_HOSTS': ['other.example']}},
        {'MATCH': {'TOOL_HOSTS': ['sub.tool.example']}},
        {'MATCH': {'CLIENT_IDS': ['not-this-client']}},
        {'MATCH': {'EXTERNAL_IDS': ['not:this']}},
        {'MATCH': {'CONFIG_IDS': ['075194d3-6885-417e-a8a8-6c931e272f00']}},
    )
    def test_no_line_is_written_and_the_responses_are_the_normal_ones(self, overrides):
        conf = {**traffic_conf(), **overrides} if overrides else {}
        with override_settings(LTI_TRAFFIC_LOG=conf):
            statuses = self.run_requests()
        self.assertEqual(statuses, self.NORMAL_STATUSES)
        self.assertEqual(self.capture.lines, [])

    def test_flag_off_writes_nothing_and_the_responses_are_the_normal_ones(self):
        with patch_traffic_flag(False):
            statuses = self.run_requests()
        self.assertEqual(statuses, self.NORMAL_STATUSES)
        self.assertEqual(self.capture.lines, [])

    def test_setting_missing_entirely_writes_nothing(self):
        with override_settings():
            from django.conf import settings  # pylint: disable=import-outside-toplevel
            del settings.LTI_TRAFFIC_LOG
            self.run_requests()
        self.assertEqual(self.capture.lines, [])

    def test_nothing_is_built_when_the_log_is_off(self):
        with patch_traffic_flag(False), \
                patch.object(traffic_log, 'TrafficContext') as context_class, \
                patch.object(traffic_log, '_get_model') as get_model:
            self.run_requests()
        context_class.assert_not_called()
        get_model.assert_not_called()

    def test_error_responses_are_identical_with_the_log_on_and_off(self):
        def run():
            self.authorize('lineitem')
            line_item = self.make_line_item()
            responses = [
                self.client.post(self.list_url, data='{bad json', content_type=LINE_ITEM_CONTENT_TYPE),
                self.client.delete(self.score_url(line_item, 'detail')),
                self.client.get('/lti_consumer/v1/lti/abc/lti-ags'),
            ]
            self.client.credentials()
            responses.append(self.client.get(self.list_url))
            responses.append(self.request_token('unreachable'))
            responses.append(self.request_token('expired'))
            responses.append(self.launch(redirect_uri='http://evil.example/launch'))
            return [(response.status_code, response.content) for response in responses]

        with override_settings(LTI_TRAFFIC_LOG={}):
            off = run()
        self.assertEqual(self.capture.lines, [])
        LtiAgsLineItem.objects.all().delete()
        RequestCache.clear_all_namespaces()
        on = run()
        self.assertEqual([status for status, _ in on], [400, 403, 403, 403, 400, 400, 400])
        self.assertEqual(on, off)
        self.assertTrue(self.capture.lines)

    def test_matching_by_client_id_logs_the_tool(self):
        client_id = self.lti_config.lti_1p3_client_id
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(MATCH={'CLIENT_IDS': [client_id]})):
            self.client.get(self.keyset_url())
        self.assertEqual(len(self.records()), 2)

    def test_matching_by_config_id_logs_the_tool(self):
        with override_settings(LTI_TRAFFIC_LOG=traffic_conf(MATCH={'CONFIG_IDS': [str(self.lti_config.config_id)]})):
            self.client.get(self.keyset_url())
        self.assertEqual(len(self.records()), 2)

    def test_another_configuration_of_a_different_tool_stays_silent(self):
        other_block_location = UsageKey.from_string('block-v1:edX+Other+Course+type@lti_consumer+block@other')
        other = LtiConfiguration.objects.create(
            location=other_block_location, version=LtiConfiguration.LTI_1P3,
        )
        other_xblock = Mock(
            lti_1p3_oidc_url='http://other.example/oidc', lti_1p3_launch_url='http://other.example/launch',
            lti_1p3_tool_keyset_url='http://other.example/keys', lti_advantage_deep_linking_launch_url='',
        )
        with patch('lti_consumer.plugin.compat.load_enough_xblock', return_value=other_xblock):
            response = self.client.get(
                reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=[other.config_id]),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.capture.lines, [])

    def test_extra_queries_while_on_are_few(self):
        from django.db import connection  # pylint: disable=import-outside-toplevel
        from django.test.utils import CaptureQueriesContext  # pylint: disable=import-outside-toplevel
        self.authorize('lineitem')
        self.make_line_item()
        with override_settings(LTI_TRAFFIC_LOG={}), CaptureQueriesContext(connection) as off:
            self.client.get(self.list_url)
        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as on:
            self.client.get(self.list_url)
        self.assertLessEqual(len(on), len(off) + 3)


class TrafficFailureIsolationTests(TrafficViewTestCase):
    """
    A failure inside the traffic log never changes what the tool receives.
    """
    check_lines_on_teardown = False

    def test_logger_failure_does_not_change_the_keyset_response(self):
        url = reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=[self.lti_config.config_id])
        expected = self.client.get(url).content
        with patch.object(traffic_log.traffic_logger, 'info', side_effect=OSError('disk full')):
            response = self.client.get(url)
        self.assertEqual((response.status_code, response.content), (200, expected))
        self.assertTrue(self.hook_failures.lines)
        self.assertTrue(all('OSError' in line and 'disk full' not in line for line in self.hook_failures.lines))

    def flag_failure_lines(self):
        """
        Return the warnings written for a failed flag lookup.
        """
        return [line for line in self.hook_failures.lines if 'get_active_config' in line]

    def test_flag_import_error_does_not_change_the_keyset_response(self):
        url = reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=[self.lti_config.config_id])
        expected = self.client.get(url).content
        self.capture.lines.clear()
        self.hook_failures.lines.clear()
        with patch('lti_consumer.plugin.compat.get_traffic_log_waffle_flag',
                   side_effect=ImportError('secret module text')):
            response = self.client.get(url)
        self.assertEqual((response.status_code, response.content), (200, expected))
        self.assertEqual(self.capture.lines, [])
        self.assertTrue(self.flag_failure_lines())
        self.assertTrue(all(
            line == 'LTI traffic log failed in get_active_config: ImportError.' for line in self.hook_failures.lines
        ))

    def test_flag_lookup_error_does_not_change_the_token_response(self):
        with patch_traffic_flag() as get_flag:
            get_flag.return_value.is_enabled.side_effect = RuntimeError('secret table text')
            response = self.request_token('unreachable')
        self.assertEqual((response.status_code, response.json()), (400, {'error': 'invalid_client'}))
        self.assertEqual(self.capture.lines, [])
        self.assertTrue(self.flag_failure_lines())
        self.assertTrue(all(
            line == 'LTI traffic log failed in get_active_config: RuntimeError.' for line in self.hook_failures.lines
        ))

    def test_logger_failure_does_not_change_the_token_response(self):
        with patch.object(traffic_log.traffic_logger, 'info', side_effect=OSError('disk full')):
            response = self.request_token('unreachable')
        self.assertEqual((response.status_code, response.json()), (400, {'error': 'invalid_client'}))

    def test_logger_failure_does_not_stop_the_score_from_being_saved_and_published(self):
        self.xblock.due = timezone.now() + timedelta(days=9)
        self.xblock.has_score = True
        self.authorize('score')
        line_item = self.make_line_item()
        with patch.object(type(self.xblock), 'set_user_module_score') as publish, \
                patch.object(traffic_log.traffic_logger, 'info', side_effect=OSError('disk full')):
            response = self.post_score(line_item)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(LtiAgsScore.objects.get().score_given, 80)
        publish.assert_called_once()

    def test_failure_writing_the_request_record_keeps_the_response_record(self):
        with patch.object(TrafficContext, '_request_headers', side_effect=ValueError('secret')):
            response = self.client.get(self.keyset_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual([record['event'] for record in self.records()], ['response'])
        self.assertEqual(self.hook_failures.lines, ['LTI traffic log failed in write_request: ValueError.'])

    def test_redactor_failure_does_not_change_the_response(self):
        self.authorize('lineitem')
        with patch.object(traffic_log.Redactor, 'redact', side_effect=ValueError(LEARNER_NAME)):
            response = self.post_line_item()
        self.assertEqual(response.status_code, 201)
        self.assertTrue(all(LEARNER_NAME not in line for line in self.hook_failures.lines))

    def test_failure_building_the_context_does_not_change_the_response(self):
        url = reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=[self.lti_config.config_id])
        with patch.object(traffic_log, 'TrafficContext', side_effect=KeyError('x')):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_failure_while_binding_the_configuration_does_not_change_the_response(self):
        url = reverse('lti_consumer:lti_consumer.public_keyset_endpoint', args=[self.lti_config.config_id])
        with patch.object(traffic_log.TrafficContext, 'bind_model', side_effect=KeyError('x')):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_failure_finishing_a_failed_request_raises_the_original_error(self):
        self.authorize('lineitem')
        error = RuntimeError('original')
        with patch('lti_consumer.plugin.views.LtiAgsLineItemViewset.list', side_effect=error), \
                patch.object(traffic_log.traffic_logger, 'info', side_effect=OSError('disk full')):
            with self.assertRaises(RuntimeError) as caught:
                self.client.get(self.list_url)
        self.assertIs(caught.exception, error)

    def test_hashing_failure_keeps_the_responses_and_writes_no_learner_id(self):
        self.xblock.due = timezone.now() + timedelta(days=9)
        self.xblock.has_score = True
        with patch.object(type(self.xblock), 'set_user_module_score'), \
                patch.object(traffic_log, 'salted_hmac', side_effect=ValueError(LEARNER_EXTERNAL_ID)):
            self.assertEqual(self.launch().status_code, 200)
            self.authorize('score', 'result.readonly')
            line_item = self.make_line_item()
            self.assertEqual(self.post_score(line_item, comment=LEARNER_EXTERNAL_ID).status_code, 201)
            results = self.client.get(self.score_url(line_item, 'results'), {'userId': LEARNER_EXTERNAL_ID})
            self.assertEqual(results.status_code, 200)
        self.assertEqual(find_leaks(self.capture.lines, self.secrets), [])
        (request,) = self.records(event='request', kind='ags.scores')
        self.assertEqual(request['body']['userId'], '[REDACTED:learner-id]')
        self.assertTrue(self.hook_failures.lines)
        self.assertTrue(all(
            line == 'LTI traffic log could not hash a learner id: ValueError.' for line in self.hook_failures.lines
        ))

    def test_context_is_cleared_after_a_failure(self):
        self.authorize('lineitem')
        with patch('lti_consumer.plugin.views.LtiAgsLineItemViewset.list', side_effect=RuntimeError('x')):
            with self.assertRaises(RuntimeError):
                self.client.get(self.list_url)
        self.assertIsNone(traffic_log._context.get())  # pylint: disable=protected-access


class TrafficLoggerSetupTests(TrafficViewTestCase):
    """
    Record format: one JSON object per line on its own logger, never handed to the shared handlers.
    """
    def test_every_record_is_one_json_object_with_the_marker_first(self):
        self.client.get(self.keyset_url())
        self.assertTrue(self.capture.lines)
        for line in self.capture.lines:
            self.assertTrue(line.startswith('{"edl_lti_traffic": 1, '))
            self.assertEqual(json.loads(line)['edl_lti_traffic'], 1)

    def test_lines_are_written_by_the_traffic_logger_only(self):
        self.assertEqual(traffic_log.traffic_logger.name, 'lti_consumer.traffic')
        self.assertFalse(traffic_log.traffic_logger.propagate)

    def test_records_are_not_passed_on_to_the_root_or_package_loggers(self):
        handlers = []
        for name in ('', 'lti_consumer', 'lti_consumer.plugin.views'):
            handler = CaptureHandler()
            logging.getLogger(name).addHandler(handler)
            handlers.append((name, handler))
            self.addCleanup(logging.getLogger(name).removeHandler, handler)
        self.client.get(self.keyset_url())
        for name, handler in handlers:
            self.assertFalse([line for line in handler.lines if 'edl_lti_traffic' in line], name)

    def test_records_carry_the_documented_fields(self):
        self.client.get(self.keyset_url())
        for record in self.records():
            for field in ('v', 'rec_id', 'corr_id', 'event', 'kind', 'direction', 'ts', 'seq', 'part', 'parts_total'):
                self.assertIn(field, record)
            self.assertEqual(record['logger'], 'lti_consumer.traffic')

    def test_each_record_has_its_own_record_id(self):
        self.client.get(self.keyset_url())
        ids = [record['rec_id'] for record in self.records()]
        self.assertEqual(len(set(ids)), len(ids))

    def test_existing_loggers_are_not_used_by_the_traffic_log(self):
        existing = CaptureHandler()
        logger = logging.getLogger('lti_consumer.plugin.views')
        logger.addHandler(existing)
        self.addCleanup(logger.removeHandler, existing)
        self.client.get(self.keyset_url())
        self.assertFalse([line for line in existing.lines if 'edl_lti_traffic' in line])


class GradePublishLogTests(TrafficLogTestMixin, TestCase):
    """
    The `grade_publish` record for each outcome of `publish_grade_on_score_update`.
    """
    def setUp(self):
        super().setUp()
        self.location = UsageKey.from_string('block-v1:course+test+2020+type@problem+block@test')
        self.lti_config = LtiConfiguration.objects.create(location=self.location, version=LtiConfiguration.LTI_1P3)
        self.block = Mock()
        self.block.max_score.return_value = 1.0
        self.block.has_score = True
        self.block.is_past_due.return_value = False
        compat_mock = patch('lti_consumer.signals.signals.compat')
        self.addCleanup(compat_mock.stop)
        self.compat = compat_mock.start()
        self.compat.get_user_from_external_user_id.return_value = Mock()
        self.compat.load_block_as_user.return_value = self.block

    def line_item(self, resource_link_id=None):
        return LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config, resource_id='r', resource_link_id=resource_link_id or self.location,
            label='Quiz', score_maximum=100,
        )

    def save_score(self, line_item, **changes):
        """
        Save a score while a matched request is in scope, as the AGS view does.
        """
        context = TrafficContext(TrafficLogConfig({}), 'ags.scores')
        context.config = {'pk': self.lti_config.pk}
        token = traffic_log._context.set(context)  # pylint: disable=protected-access
        try:
            values = {
                'line_item': line_item, 'user_id': LEARNER_EXTERNAL_ID, 'score_given': 80, 'score_maximum': 100,
                'timestamp': timezone.now(), 'activity_progress': 'Completed', 'grading_progress': 'FullyGraded',
            }
            values.update(changes)
            return LtiAgsScore.objects.create(**values)
        finally:
            traffic_log._context.reset(token)  # pylint: disable=protected-access

    def outcome(self):
        (record,) = self.records(event='grade_publish')
        return record

    def test_published_score_logs_normalized_score_and_max_score(self):
        self.save_score(self.line_item())
        record = self.outcome()
        self.assertEqual(record['body']['outcome'], 'published')
        self.assertAlmostEqual(record['body']['normalized_score'], 0.8)
        self.assertEqual(record['body']['max_score'], 1.0)
        self.assertEqual(record['body']['score']['userId'], hash_id(LEARNER_EXTERNAL_ID))
        self.block.set_user_module_score.assert_called_once()

    def test_score_above_the_maximum_logs_the_capped_normalized_score(self):
        self.save_score(self.line_item(), score_given=150)
        self.assertEqual(self.outcome()['body']['normalized_score'], 1.0)

    def test_score_of_another_block_is_logged_as_out_of_scope(self):
        other = UsageKey.from_string('block-v1:course+test+2020+type@problem+block@different')
        self.save_score(self.line_item(resource_link_id=other))
        self.assertEqual(self.outcome()['body']['outcome'], 'out_of_scope')
        self.block.set_user_module_score.assert_not_called()

    def test_score_not_fully_graded_is_logged(self):
        self.save_score(self.line_item(), grading_progress='Pending')
        self.assertEqual(self.outcome()['body']['outcome'], 'not_fully_graded')
        self.block.set_user_module_score.assert_not_called()

    def test_score_without_a_value_is_logged_as_not_publishable(self):
        self.save_score(self.line_item(), score_given=None, score_maximum=None)
        self.assertEqual(self.outcome()['body']['outcome'], 'not_publishable')
        self.block.set_user_module_score.assert_not_called()

    def test_zero_score_maximum_is_logged_as_not_publishable(self):
        score = self.save_score(self.line_item(), score_given=None, score_maximum=0)
        self.assertEqual(self.outcome()['body']['outcome'], 'not_publishable')
        self.assertEqual(score.score_maximum, 0)

    def test_block_without_a_score_is_logged_as_not_scored(self):
        self.block.has_score = False
        self.save_score(self.line_item())
        self.assertEqual(self.outcome()['body']['outcome'], 'not_scored')
        self.block.set_user_module_score.assert_not_called()

    def test_past_due_block_is_logged_as_past_due(self):
        self.block.is_past_due.return_value = True
        self.block.accept_grades_past_due = False
        self.save_score(self.line_item())
        self.assertEqual(self.outcome()['body']['outcome'], 'past_due')
        self.block.set_user_module_score.assert_not_called()

    def test_past_due_block_that_accepts_late_grades_is_published(self):
        self.block.is_past_due.return_value = True
        self.block.accept_grades_past_due = True
        self.save_score(self.line_item())
        self.assertEqual(self.outcome()['body']['outcome'], 'published')

    def test_publish_error_is_logged_by_class_and_still_raised(self):
        self.compat.load_block_as_user.side_effect = RuntimeError(f'cannot load for {LEARNER_NAME}')
        with self.assertRaises(RuntimeError):
            self.save_score(self.line_item())
        record = self.outcome()
        self.assertEqual(record['body']['outcome'], 'error')
        self.assertEqual(record['error'], {'class': 'RuntimeError'})

    def test_line_item_is_attached_to_the_record(self):
        line_item = self.line_item()
        self.save_score(line_item)
        self.assertEqual(self.outcome()['line_item']['id'], line_item.id)

    def test_nothing_is_logged_outside_a_logged_request(self):
        LtiAgsScore.objects.create(
            line_item=self.line_item(), user_id='u', score_given=1, score_maximum=2, timestamp=timezone.now(),
            activity_progress='Completed', grading_progress='FullyGraded',
        )
        self.assertEqual(self.capture.lines, [])
        self.block.set_user_module_score.assert_called_once()

    def test_publish_call_is_unchanged_by_the_log(self):
        self.save_score(self.line_item(), score_given=50)
        user = self.compat.get_user_from_external_user_id.return_value
        self.block.set_user_module_score.assert_called_once_with(user, 0.5, 1.0, None)
        self.block.max_score.assert_called_once()
