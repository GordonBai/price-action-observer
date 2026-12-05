import json, subprocess,sys,tempfile,unittest
from pathlib import Path
class CLITests(unittest.TestCase):
    def test_mm(self):
        r=subprocess.run([sys.executable,'-m','pa_lens','mm','--a','100','--b','110','--c','105'],capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(json.loads(r.stdout)['target'],115)
    def test_help(self):
        r=subprocess.run([sys.executable,'-m','pa_lens','--help'],capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn('replay',r.stdout)
        self.assertIn('swing',r.stdout)
        self.assertIn('audit-edge',r.stdout)
    def test_thread_import_can_run_twice_against_open_journal(self):
        from pa_lens.service import Journal

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'journal.sqlite'
            command = [
                sys.executable, '-m', 'pa_lens', 'thread-import',
                'examples/pa/synthetic_thread_ledger.jsonl', '--db', str(db),
            ]
            journal = Journal(db)
            try:
                for new, replayed in ((5, 0), (0, 5)):
                    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), {
                        'new_events': new, 'replayed_events': replayed,
                        'thread_revisions': {'A': 2, 'B': 3},
                    })
                    states = journal.threads_at(as_of='2026-12-04T15:10:00Z')
                    self.assertEqual([(s['thread_id'], s['allocated_shares']) for s in states],
                                     [('A', 100), ('B', 0)])
            finally:
                journal.close()

    def test_thread_import_conflicting_row_rolls_back_batch(self):
        from pa_lens.service import Journal

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'journal.sqlite'
            ledger = Path(tmp) / 'bad.jsonl'
            lines = Path('examples/pa/synthetic_thread_ledger.jsonl').read_text(encoding='utf-8').splitlines()
            duplicate = json.loads(lines[1])
            duplicate['price_usd'] = '101'
            ledger.write_text('\n'.join([*lines[:2], json.dumps(duplicate)]) + '\n', encoding='utf-8')
            result = subprocess.run([sys.executable, '-m', 'pa_lens', 'thread-import', str(ledger),
                                     '--db', str(db)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('line 3: operation ID', result.stderr)
            journal = Journal(db)
            try:
                self.assertEqual(journal.threads_at(as_of='2026-12-04T15:10:00Z'), [])
            finally:
                journal.close()

    def test_serve_without_token_rejected(self):
        import os
        env=dict(os.environ);env.pop('PA_LENS_TOKEN',None)
        r=subprocess.run([sys.executable,'-m','pa_lens','serve'],capture_output=True,text=True,env=env,timeout=5)
        self.assertNotEqual(r.returncode,0)
        self.assertIn('PA_LENS_TOKEN',r.stderr)

    def test_synthetic_replay_bars_require_explicit_session(self):
        import os
        env=dict(os.environ, PA_LENS_TOKEN='test-only-main-secret-123')
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/'test.sqlite'
            command=[sys.executable,'-m','pa_lens','serve','--db',str(db),'--synthetic-bars',
                     'examples/pa/synthetic_double_bottom.jsonl']
            r=subprocess.run(command,capture_output=True,text=True,env=env,timeout=5)
            self.assertEqual(r.returncode,2,r.stderr)
            self.assertIn('--synthetic-bars requires --replay-session',r.stderr)
            self.assertFalse(db.exists())

    def test_replay_open_time_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'raw.csv'
            path.write_text('symbol,timestamp,open,high,low,close,volume,source,feed,adjustment\nSOXL,2026-11-17T14:30:00Z,10,11,9,10,100,alpaca,sip,unverified\n')
            out=Path(tmp)/'output'
            r=subprocess.run([sys.executable,'-m','pa_lens','replay',str(path),'--open-time-minutes','1','--out',str(out)],capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stderr)
            result=json.loads((out/'result.json').read_text())
            self.assertEqual(result['summary']['first_bar'],'2026-11-17T14:31:00+00:00')
            self.assertNotIn('evaluation',result)
    def test_benchmark_cli_reports_legacy_archive_as_unavailable(self):
        from contextlib import closing
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'old.sqlite3'
            with closing(sqlite3.connect(db)):
                pass
            command = [sys.executable, '-m', 'pa_lens', 'benchmark-replay',
                       'examples/pa/synthetic_double_bottom.jsonl', '--start', '2026-11-17T14:30:00Z',
                       '--end', '2026-11-17T21:00:00Z', '--cost-bps', '10']
            result = subprocess.run([*command, '--db', str(db), '--thread-id', 'A'],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report['schema'], 'pa-lens/replay-benchmark-v1')
            self.assertEqual(report['archive']['status'], 'no_thread_decisions_in_window')
            self.assertIsNone(report['primary']['paired_policies']['archived_live']['jev']['net_return'])
            self.assertEqual(set(report['cost_scenarios']), {'0', '10', '25'})
            self.assertEqual(len(report['input_file_sha256']), 64)
            missing_pair = subprocess.run([*command, '--db', str(db)],
                                          capture_output=True, text=True, timeout=10)
            self.assertEqual(missing_pair.returncode, 2)
            self.assertIn('--db and --thread-id must be supplied together', missing_pair.stderr)

    def test_evaluate_thread_cli_emits_unknown_for_empty_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases, output = root / 'cases.json', root / 'report.json'
            cases.write_text(json.dumps({
                'schema': 'pa-lens/thread-judgment-cases-v1', 'tune_from': '2026-12-02',
                'holdout_from': '2026-12-04', 'labels_file': 'labels.json', 'predictions_file': 'predictions.json',
                'versions': dict.fromkeys(('rule', 'jev_v1', 'jev_full', 'jev_compact'), 'test-fixture'),
                'cases': [],
            }))
            for name in ('labels.json', 'predictions.json'):
                (root / name).write_text('[]')
            result = subprocess.run([sys.executable, '-m', 'pa_lens', 'evaluate-thread-decisions', str(cases),
                                     '--output', str(output)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(output.read_text())
            self.assertEqual(report['rollout']['status'], 'rule_research_only')
            self.assertEqual(report['splits']['holdout']['observed_latency']['source_to_receive']['status'], 'unknown')

    def test_evaluate_command_outputs_chronological_splits(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=subprocess.run([sys.executable,'-m','pa_lens','evaluate','examples/pa/synthetic_double_bottom.jsonl','--out',tmp],capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stderr)
            result=json.loads((Path(tmp)/'evaluation.json').read_text())
            self.assertEqual(result['splits']['development']['status'],'no_data')
            self.assertEqual(result['splits']['known_case_2026_11_17']['bars'],14)
    def test_poll_fails_clearly_without_credentials(self):
        import os
        env=dict(os.environ);env.pop('APCA_API_KEY_ID',None);env.pop('APCA_API_SECRET_KEY',None)
        r=subprocess.run([sys.executable,'-m','pa_lens','poll-alpaca','--once'],capture_output=True,text=True,env=env)
        self.assertNotEqual(r.returncode,0)
        self.assertIn('APCA_API_KEY_ID',r.stderr)
    def test_tv_ingress_explicit_opt_in_requires_separate_secret(self):
        import os
        env=dict(os.environ);env['PA_LENS_TOKEN']='test-only-main-secret-123';env.pop('PA_LENS_TV_TOKEN',None)
        r=subprocess.run([sys.executable,'-m','pa_lens','serve','--enable-tradingview'],capture_output=True,text=True,env=env,timeout=5)
        self.assertNotEqual(r.returncode,0)
        self.assertIn('PA_LENS_TV_TOKEN',r.stderr)

    def test_audit_edge_command_json_text_and_out_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir=Path(tmp)/'edge_out'
            r=subprocess.run(
                [sys.executable,'-m','pa_lens','audit-edge','examples/pa/synthetic_double_bottom.jsonl',
                 '--horizon','5','--min-samples','3','--out',str(out_dir)],
                capture_output=True,text=True,
            )
            self.assertEqual(r.returncode,0,r.stderr)
            payload=json.loads(r.stdout)
            self.assertEqual(payload['schema'],'pa-lens/audit-edge-v1')
            self.assertEqual(payload['bars'],14)
            self.assertEqual(payload['horizon'],5)
            self.assertEqual(payload['min_samples'],3)
            self.assertTrue(payload['prefix_checks_passed'])
            self.assertNotIn('win_rate',payload['audit_summary'])
            self.assertNotIn('net_return',payload['audit_summary'])
            self.assertEqual(payload['conditional_edge']['evidence_role'],'in_sample_posthoc_baseline_not_live_probability')
            self.assertGreater(payload['conditional_edge']['group_count'],0)
            self.assertTrue((out_dir/'audit_edge.json').exists())
            self.assertTrue((out_dir/'edge_summary.json').exists())
            self.assertTrue((out_dir/'audit_summary.json').exists())

            # Test CSV + --open-time-minutes + --format text + .json --out
            raw_csv=Path(tmp)/'raw.csv'
            raw_csv.write_text(
                'symbol,timestamp,open,high,low,close,volume,source,feed,adjustment\n'
                'SOXL,2026-11-17T14:30:00Z,10,11,9,10,100,alpaca,sip,unverified\n'
                'SOXL,2026-11-17T14:31:00Z,10,10.8,9.2,10.2,100,alpaca,sip,unverified\n',
                encoding='utf-8',
            )
            out_file=Path(tmp)/'edge.json'
            r_txt=subprocess.run(
                [sys.executable,'-m','pa_lens','audit-edge',str(raw_csv),
                 '--open-time-minutes','1','--horizon','3','--min-samples','2',
                 '--out',str(out_file),'--format','text'],
                capture_output=True,text=True,
            )
            self.assertEqual(r_txt.returncode,0,r_txt.stderr)
            self.assertIn('in_sample_posthoc_baseline_not_live_probability',r_txt.stdout)
            self.assertIn('inside_bar:observed',r_txt.stdout)
            self.assertIn('triggered_resolved_n=0 triggered_tgt_first=None',r_txt.stdout)
            self.assertIn('[LOW_TRIGGER_SAMPLE]',r_txt.stdout)
            self.assertTrue(out_file.exists())
            saved=json.loads(out_file.read_text(encoding='utf-8'))
            self.assertEqual(saved['bars'],2)
