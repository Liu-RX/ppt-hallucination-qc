import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run_archive_qc as runner
from lite_engine import gate


class PreflightTests(unittest.TestCase):
    def run_probe(self, invoke):
        cfg = {'web': {'reader': {'timeout': 90}, 'search': {}}}
        with tempfile.TemporaryDirectory() as d:
            with patch.object(runner, 'complete', return_value={'choices': [{}]}), \
                    patch.object(runner, 'WebServices') as services:
                services.return_value.invoke.side_effect = invoke
                result = runner.service_preflight(cfg, Path(d))
                self.assertEqual(json.loads((Path(d)/'preflight/result.json').read_text()), result)
                self.assertEqual(cfg['web']['reader']['timeout'], 90)
                self.assertEqual(services.call_args.args[0]['reader']['timeout'], 20)
                return result

    def test_one_bad_target_does_not_block_other_targets(self):
        def invoke(tool, args):
            if tool == 'web_search':
                return json.dumps({'results': [{'url': 'http://bad.test'}, {'url': 'https://good.test'}]})
            if args['url'] == 'http://bad.test':
                raise ValueError('target inaccessible')
            return 'Actual opened source text'
        result = self.run_probe(invoke)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual([a['ok'] for a in result['reader_attempts']], [False, True])

    def test_all_reader_failures_are_degraded_without_synthetic_page_text(self):
        def invoke(tool, args):
            if tool == 'web_search':
                return json.dumps({'results': [{'url': 'https://bad.test'}]})
            raise ValueError('target inaccessible')
        result = self.run_probe(invoke)
        self.assertEqual(result['status'], 'degraded')
        self.assertTrue(result['model'])
        self.assertFalse(result['reader'])
        self.assertEqual(result['reader_characters'], 0)

    def test_failed_search_preserves_unavailable_status(self):
        def invoke(tool, args):
            self.assertEqual(tool, 'web_search')
            raise ValueError('search unavailable')
        result = self.run_probe(invoke)
        self.assertFalse(result['search'])
        self.assertEqual(result['reader_attempts'], [])
        self.assertEqual(result['status'], 'degraded')

    def test_model_failure_still_stops_the_run(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(runner, 'complete', side_effect=ValueError('model unavailable')), \
                    patch.object(runner, 'WebServices') as services:
                with self.assertRaises(ValueError):
                    runner.service_preflight({'web': {}}, Path(d))
                services.assert_not_called()

    def test_external_verdict_without_readable_evidence_remains_unresolved(self):
        candidate = {'id': 'C1', 'kind': 'external', 'original_blocks': []}
        proposed = {'items': [{'id': 'C1', 'status': 'cleared', 'claim_relation': 'A is true',
                              'source_relation': 'No source read', 'reason': 'reader failed',
                              'evidence_ids': []}]}
        rows, _ = gate(proposed, [candidate], {}, set())
        self.assertEqual(rows[0]['status'], 'unresolved')
        self.assertIn('external verdict lacks opened-source evidence', rows[0]['validation_errors'])


if __name__ == '__main__':
    unittest.main()
