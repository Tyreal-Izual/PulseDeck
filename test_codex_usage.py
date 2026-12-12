from __future__ import annotations

import json
import csv
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import codex_usage as codex
from usage_common import CollectionError


class CodexLocalReportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.file = self.home / 'sessions/2026/10/05/test.jsonl'
        self.file.parent.mkdir(parents=True)

    def row(self, total):
        return json.dumps({'payload': {'model': 'example-model', 'cwd': '/example',
                          'info': {'total_token_usage': {'total_tokens': total}}}}) + '\n'

    def test_unchanged_files_are_read_once_and_final_cumulative_total_is_used(self):
        self.file.write_text(self.row(10) + self.row(25))
        first = codex.scan_sessions_metadata(self.home)
        second = codex.scan_sessions_metadata(self.home)
        self.assertGreater(first['refresh']['bytes_read'], 0)
        self.assertEqual(second['refresh']['bytes_read'], 0)
        self.assertEqual(first['final_token_totals_sum'], second['final_token_totals_sum'])
        self.assertEqual(first['final_token_totals_sum']['total_tokens'], 25)

    def test_bad_rows_and_nonfinite_tokens_do_not_discard_valid_history(self):
        self.file.write_text('not-json\n[]\n'+self.row(10)+'\n'+self.row(float('nan')))
        result = codex.scan_sessions_metadata(self.home)
        self.assertGreater(result['parse_or_read_errors'], 0)
        self.assertEqual(result['final_token_totals_sum']['total_tokens'], 10)
        # Non-finite values are never emitted as token totals.
        json.dumps(result, allow_nan=False)

    def test_empty_home_has_empty_statistics(self):
        result = codex.collect_local_usage(self.home, 10)
        self.assertEqual(result['sessions']['session_files'], 0)
        self.assertEqual(result['sessions']['final_token_totals_sum'], {})

    def test_missing_home_raises_message_without_replacing_stderr(self):
        original = sys.stderr
        with self.assertRaisesRegex(CollectionError, 'Codex home not found'):
            codex.collect_local_usage(self.home / 'missing', 10)
        self.assertIs(sys.stderr, original)

    def test_csv_export_contains_event_models_and_honours_output_directory(self):
        target = self.home / 'exports'
        self.file.write_text(json.dumps({'type':'token_usage_record', 'payload':{
            'model':'example-model','response_id':'r1','usage':{'total_tokens':25}}})+'\n')
        data = codex.collect_local_usage(self.home, 10)
        with patch.object(codex, 'export_json', return_value=data):
            result = codex.export_report('local-usage', 'csv', 10, 30, 7, output_dir=target)
        self.assertEqual(result.parent, target)
        with result.open(encoding='utf-8', newline='') as handle:
            models = [row for row in csv.DictReader(handle) if row['section']=='local_model_usage']
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]['model'], 'example-model')
        self.assertEqual(models[0]['total_tokens'], '25')

    def test_cli_export_passes_output_option(self):
        args = codex.build_parser().parse_args(['export', '--output-dir', str(self.home)])
        with patch.object(codex, 'export_report', return_value=self.home / 'report.json') as export, patch('builtins.print'):
            args.func(args)
        self.assertEqual(export.call_args.kwargs['output_dir'], self.home)

    def test_daily_export_limit_applies_to_both_views_without_changing_totals(self):
        rows = [{"date": "2026-10-01"}, {"date": "2026-10-02"}]
        data = {"sessions": {"daily_usage": rows}, "usage": {"daily_usage": rows, "token_totals": {"total_tokens": 9}}}
        codex.limit_local_usage_days(data, 1)
        for key in ("sessions", "usage"):
            self.assertEqual(data[key]["daily_usage"], rows[-1:])
        self.assertEqual(data["usage"]["token_totals"]["total_tokens"], 9)

    def test_legacy_commands_accept_old_flags_and_report_disabled(self):
        for argv in (["online-usage", "--top", "2"], ["api-usage", "--bucket-width", "1h",
                     "--group-by", "project_id", "--limit", "20", "--no-costs"]):
            with self.subTest(argv=argv), patch.object(codex, "print_json") as output:
                codex.main([*argv, "--json"])
                self.assertTrue(output.call_args.args[0]["disabled"])

    def test_cli_failure_retains_clean_exit_message(self):
        import os
        env = {**os.environ, 'CODEX_HOME': str(self.home / 'missing')}
        result = subprocess.run([sys.executable, '-B', str(Path(codex.__file__)), 'local-usage'],
                                env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn('Codex home not found', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
