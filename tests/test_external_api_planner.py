import base64
import ast
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import external_api_planner as api


PNG = base64.b64encode(b'\x89PNG\r\n\x1a\nfixture').decode()


def reply(plan=None, status=200, finish='STOP'):
    response = Mock(status_code=status)
    response.json.return_value = {'candidates': [{'finishReason': finish, 'content': {
        'parts': [{'text': json.dumps(plan or {'actions': [{'action': 'stuck'}]})}]}}]}
    return response


class APIPlannerTests(unittest.TestCase):
    def planner(self, post):
        return api.GeminiAPIPlanner('gemini-test', post=post, sleep=Mock(), log=Mock())

    @patch.object(api, 'api_key', return_value='private-test-key')
    def test_schema_and_current_screenshot_are_sent_and_never_logged(self, key):
        post = Mock(return_value=reply())
        planner = self.planner(post)
        self.assertEqual(json.loads(planner('Current facts', PNG))['actions'][0]['action'], 'stuck')
        body = post.call_args.kwargs['json']
        self.assertEqual(body['generationConfig']['responseMimeType'], 'application/json')
        self.assertEqual(body['contents'][0]['parts'][1]['inlineData']['data'], PNG)
        self.assertNotIn('private-test-key', str(planner.log.call_args_list))
        self.assertNotIn('tools', body)

    @patch.object(api, 'api_key', return_value='key')
    def test_transient_retries_are_bounded_but_quota_is_not_retried(self, key):
        for status, count in ((503, 3), (429, 1), (401, 1)):
            post = Mock(return_value=reply(status=status))
            with self.assertRaises(api.PlannerError):
                self.planner(post)('facts', PNG)
            self.assertEqual(post.call_count, count)

    @patch.object(api, 'api_key', return_value='key')
    def test_partial_response_is_rejected_even_if_json_looks_complete(self, key):
        with self.assertRaisesRegex(api.PlannerError, 'incomplete'):
            self.planner(Mock(return_value=reply(finish='MAX_TOKENS')))('facts', PNG)

    def test_invalid_actions_do_not_reach_executor(self):
        for plan in ({'actions': []}, {'actions': [{'action': 'javascript', 'text': 'alert(1)'}]},
                     {'actions': [{'action': 'click', 'x': 1001}]},
                     {'actions': [{'action': 'click', 'x': True}]},
                     {'actions': [{'action': 'click', 'script': 'x'}]},
                     {'actions': [{'action': 'scroll'}, {'action': 'click'}]},
                     {'actions': [{'action': 'scroll'}] * 7}):
            with self.assertRaises(api.PlannerError):
                api.validate_plan(json.dumps(plan))

    def test_text_and_selection_actions_need_an_actual_answer(self):
        for verb in ('type', 'paste', 'select'):
            for value in (None, '', '   '):
                action = {'action': verb, 'ref': 's1ax5'}
                if value is not None:
                    action['text'] = value
                with self.assertRaisesRegex(api.PlannerError, 'nonempty'):
                    api.validate_plan(json.dumps({'actions': [action]}))
            for value in ('0', 'No', 'Yes, from December 1, 2026.'):
                self.assertEqual(json.loads(api.validate_plan(json.dumps({
                    'actions': [{'action': verb, 'ref': 's1ax5', 'text': value}]
                })))['actions'][0]['text'], value)

    def test_easy_apply_is_unchanged_and_does_not_read_api_settings(self):
        browser = Mock()
        with patch.object(api, 'planner_settings', side_effect=AssertionError('must not read')):
            self.assertEqual(api.external_planner(browser, easy_apply=True), (browser, False))

    def test_gmail_always_uses_existing_browser_and_api_failure_falls_back_once(self):
        browser = Mock(return_value='browser reply')
        planner = api.ExternalPlanner(browser, 'gemini-test', log=Mock())
        planner.api = Mock(side_effect=api.PlannerError('quota exhausted'))
        self.assertEqual(planner('ACCOUNT EMAIL VERIFICATION TASK', PNG), 'browser reply')
        planner.api.assert_not_called()
        for _ in range(2):
            self.assertEqual(planner('current facts', PNG), 'browser reply')
        self.assertEqual(planner.api.call_count, 1)

    def test_missing_screenshot_never_calls_api(self):
        post = Mock()
        with self.assertRaises(api.PlannerError):
            self.planner(post)('facts')
        post.assert_not_called()

    def test_api_prompt_is_self_contained_each_turn(self):
        source = (Path(__file__).resolve().parents[1] / 'visual_apply_driver.py').read_text(encoding='utf-8')
        assignment = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == '_full_prompt_turn' for target in node.targets))
        self.assertIsInstance(assignment.value, ast.BoolOp)
        self.assertIsInstance(assignment.value.op, ast.Or)
        self.assertEqual(assignment.value.values[0].id, '_api_planner')


if __name__ == '__main__':
    unittest.main()
