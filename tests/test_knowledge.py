import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('kb', ROOT / 'knowledge/kb.py')
kb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kb)

class KnowledgeTests(unittest.TestCase):
    def setUp(self): self.data = kb.load()
    def test_integrity(self): self.assertEqual(kb.validate(self.data), [])
    def test_aliases(self):
        for query, expected in [('MM','measured-move'),('双底','double-bottom'),('micro gap','micro-gap'),('实际风险','actual-risk')]:
            self.assertEqual(kb.search(self.data,query)[0]['id'], expected)
    def test_empty_unknown(self):
        self.assertEqual(kb.search(self.data,''), [])
        self.assertEqual(kb.search(self.data,'xyznonexistent'), [])
    def test_dangling_source(self):
        self.data['concepts'][0]['sources'][0]['source_id']='unknown'
        self.assertTrue(kb.validate(self.data))
    def test_duplicate_id(self):
        self.data['concepts'].append(copy.deepcopy(self.data['concepts'][0]))
        self.assertTrue(kb.validate(self.data))
    def test_missing_provenance(self):
        self.data['sources'][0]['review_method']=''
        self.assertTrue(kb.validate(self.data))
    def test_bad_relation(self):
        self.data['concepts'][0]['related']=['missing']
        self.assertTrue(kb.validate(self.data))
    def test_index_current(self):
        self.assertEqual((ROOT/'knowledge/INDEX.md').read_text(),kb.render(self.data))
    def test_cli_outside_cwd(self):
        r=subprocess.run([sys.executable,str(ROOT/'knowledge/kb.py'),'show','micro-gap'],cwd='/tmp',capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(json.loads(r.stdout)['id'],'micro-gap')
    def test_cli_unknown(self):
        r=subprocess.run([sys.executable,str(ROOT/'knowledge/kb.py'),'show','no-such-id'],capture_output=True,text=True)
        self.assertNotEqual(r.returncode,0)
    def test_no_implementation_claim(self):
        self.assertTrue(all(c['implementation_status']!='fully_implemented' for c in self.data['concepts']))
        self.assertTrue(all(c['engineering_interpretation']['status']=='design_guidance_not_source_prescribed_rule' for c in self.data['concepts']))

    def test_malformed_records(self):
        for data in [None, [], {}, {'schema_version':1,'sources':[None],'concepts':[[]]}]:
            self.assertTrue(kb.validate(data))
    def test_missing_locator(self):
        self.data['concepts'][0]['sources'][0]['locator']=''
        self.assertTrue(kb.validate(self.data))
    def test_invalid_status(self):
        self.data['concepts'][0]['evidence_status']='fully_proven'
        self.assertTrue(kb.validate(self.data))
    def test_category_filter(self):
        self.assertEqual(kb.search(self.data,'MM',category='risk'),[])
    def test_alias_case_and_unicode(self):
        self.assertEqual(kb.search(self.data,'  ｍｍ  ')[0]['id'],'measured-move')

    def test_wrong_method_type(self):
        self.data['sources'][0]['review_method']=[]
        self.assertTrue(kb.validate(self.data))

    def test_code_mappings(self):
        for c in self.data['concepts']:
            self.assertEqual(c['implementation_status'],c['code_mapping']['status'])
            for f in c['code_mapping']['files']:
                self.assertTrue((ROOT/f['path']).is_file())
                self.assertEqual(f['sha256'], hashlib.sha256((ROOT/f['path']).read_bytes()).hexdigest(),
                                 f"{c['id']}: {f['path']}")
    def test_missing_code_mapping(self):
        del self.data['concepts'][0]['code_mapping']
        self.assertTrue(kb.validate(self.data))
    def test_search_causal_constraint(self):
        self.assertIn('micro-gap',[c['id'] for c in kb.search(self.data,'t+1收盘')])
    def test_index_provenance_fields(self):
        text=kb.render(self.data)
        self.assertIn('Reviewed at:',text)
        self.assertIn('Review scope:',text)
        self.assertIn('License:',text)
    def test_index_cannot_support_concept(self):
        ref=self.data['concepts'][0]['sources'][0]
        ref.update(source_id='brooks-course-index',support_role='concept_support')
        self.assertTrue(kb.validate(self.data))
    def test_bad_url_and_date(self):
        self.data['sources'][0]['url']='https://'
        self.data['sources'][0]['reviewed_at']='tomorrow'
        self.assertTrue(kb.validate(self.data))
    def test_alias_precision(self):
        byid={c['id']:c for c in self.data['concepts']}
        self.assertNotIn('突破失败',byid['failed-failure']['aliases'])
        self.assertNotIn('三推',byid['parabolic-wedge']['aliases'])
        self.assertIn('三推',byid['parabolic-wedge']['related_search_terms'])
    def test_substantive_card_requires_nonindex_support(self):
        self.data['concepts'][0]['sources']=[{
            'source_id':'brooks-course-index',
            'locator':'193 core entries',
            'support_role':'coverage_only',
        }]
        self.assertTrue(kb.validate(self.data))
    def test_counterexample_alone_not_concept_support(self):
        for ref in self.data['concepts'][0]['sources']:
            ref['support_role']='counterexample_support'
        self.assertTrue(kb.validate(self.data))
    def test_five_sample_review_boundaries(self):
        samples=[s for s in self.data['sources'] if s['review_method']=='full_captions_sampled_frames']
        self.assertEqual(len(samples),5)
        for s in samples:
            self.assertFalse(s['media_review']['audio_heard'])
            self.assertFalse(s['media_review']['continuous_video_review'])
            self.assertEqual(s['media_review']['caption_review'],'all_cues_fully_read')
        self.assertEqual(sum(s['media_review']['cues'] for s in samples),2109)
    def test_new_research_concepts(self):
        for query, expected in [('开盘突破模式','opening-breakout-mode'),('量度缺口与衰竭缺口','measuring-vs-exhaustion'),('确认与风险距离','confirmation-risk-tradeoff')]:
            self.assertEqual(kb.search(self.data,query)[0]['id'],expected)
    def test_foundation_gap_coverage(self):
        for query,expected in [('支撑阻力','support-resistance'),('Always In','always-in'),('微通道','micro-channel'),('ii','inside-sequences'),('最后旗形','final-flag'),('跟随','breakout-follow-through')]:
            self.assertEqual(kb.search(self.data,query)[0]['id'],expected)
    def test_claim_layers_explicit(self):
        for c in self.data['concepts']:
            self.assertEqual(c['claim_layers']['research_conclusion'],'source_grounded_paraphrase')
            self.assertEqual(c['claim_layers']['engineering_interpretation'],'project_synthesis_not_author_rule')
            self.assertEqual(c['claim_layers']['open_questions'],'unverified_research_questions')
    def test_missing_claim_layers_rejected(self):
        del self.data['concepts'][0]['claim_layers']
        self.assertTrue(kb.validate(self.data))
    def test_barbwire_is_related_not_synonym(self):
        c=next(c for c in self.data['concepts'] if c['id']=='tight-trading-range')
        self.assertNotIn('barbwire',c['aliases'])
        self.assertIn('barbwire',c['related_search_terms'])
    def test_microchannel_counterexample_provenance(self):
        c=next(c for c in self.data['concepts'] if c['id']=='micro-channel')
        self.assertTrue(any(r['source_id']=='brooks-37ab-sample' and r['support_role']=='counterexample_support' for r in c['sources']))
    def test_duplicate_summary_consistency(self):
        self.data['concepts'][0]['research_conclusion']='different meaning'
        self.assertTrue(kb.validate(self.data))
    def test_duplicate_constraints_consistency(self):
        self.data['concepts'][0]['engineering_interpretation']['constraints']=['different rule']
        self.assertTrue(kb.validate(self.data))
    def test_twelve_core_pa_cards_present_and_grounded(self):
        expected_ids={
            'wedge','spike-and-channel','broad-channel','small-pullback-trend',
            'triangle-and-ledge','always-in-flip','range-location-blsh',
            'limit-vs-stop-market','magnets-and-vacuum','disappointment-and-management',
            'bar-counting-h1-h4','stocks-gap-and-options-bridge',
        }
        byid={c['id']:c for c in self.data['concepts']}
        smap={s['id']:s for s in self.data['sources']}
        self.assertGreaterEqual(len(self.data['concepts']),56)
        self.assertTrue(expected_ids.issubset(byid))
        for cid in expected_ids:
            card=byid[cid]
            self.assertIn('/',card['title'])
            self.assertTrue(card['aliases'])
            self.assertTrue(card['causal_constraints'])
            self.assertTrue(card['counterexample'].strip())
            self.assertTrue(card['open_questions'])
            self.assertEqual(card['research_conclusion'],card['summary'])
            self.assertEqual(card['engineering_interpretation']['constraints'],card['causal_constraints'])
            self.assertFalse(card['claim_layers'].get('general_knowledge_added_without_source'))
            self.assertTrue(any(
                r['support_role']=='concept_support' and smap[r['source_id']]['review_method']!='index_only'
                for r in card['sources']
            ))
    def test_new_bilingual_aliases_retrieval(self):
        queries=[
            ('wedge','wedge'),
            ('常规楔形','wedge'),
            ('spike and channel','spike-and-channel'),
            ('脉冲与通道','spike-and-channel'),
            ('broad channel','broad-channel'),
            ('宽通道','broad-channel'),
            ('small pullback trend','small-pullback-trend'),
            ('小回调强趋势','small-pullback-trend'),
            ('expanding triangle','triangle-and-ledge'),
            ('水平台阶','triangle-and-ledge'),
            ('Always In 翻转','always-in-flip'),
            ('BLSHS','range-location-blsh'),
            ('低买高卖','range-location-blsh'),
            ('限价单市场','limit-vs-stop-market'),
            ('stop order market','limit-vs-stop-market'),
            ('流动性真空','magnets-and-vacuum'),
            ('vacuum test','magnets-and-vacuum'),
            ('预期落空','disappointment-and-management'),
            ('scalp vs swing','disappointment-and-management'),
            ('H1-H4','bar-counting-h1-h4'),
            ('ABC回调','bar-counting-h1-h4'),
            ('隔夜跳空风险','stocks-gap-and-options-bridge'),
            ('vertical spread','stocks-gap-and-options-bridge'),
            # Existing foundation cards remain top-ranked for their canonical terms
            ('Always In','always-in'),
            ('实际风险','actual-risk'),
            ('H2','second-entry'),
        ]
        for query,expected in queries:
            results=kb.search(self.data,query)
            self.assertTrue(results,f'empty search for {query}')
            self.assertEqual(results[0]['id'],expected,f'query {query} returned {results[0]["id"]}')
        three_push_ids=[c['id'] for c in kb.search(self.data,'三推')]
        self.assertEqual(three_push_ids[0],'wedge')
        self.assertIn('parabolic-wedge',three_push_ids)
    def test_new_code_mapping_integrity(self):
        byid={c['id']:c for c in self.data['concepts']}
        wedge=byid['wedge']
        self.assertEqual(wedge['implementation_status'],'experimental_candidate_only')
        self.assertEqual(wedge['code_mapping']['files'][0]['path'],'pa_lens/advanced.py')
        self.assertIn('AdvancedDetector._wedge',wedge['code_mapping']['files'][0]['symbols'])
        self.assertEqual(byid['parabolic-wedge']['implementation_status'],'not_implemented')
        mag=byid['magnets-and-vacuum']
        self.assertEqual(mag['implementation_status'],'experimental_observation_only')
        self.assertEqual(mag['code_mapping']['files'][0]['path'],'pa_lens/context_summary.py')
        self.assertEqual(byid['spike-and-channel']['implementation_status'], 'experimental_candidate_only')
        for cid in ('broad-channel', 'always-in-flip', 'disappointment-and-management'):
            self.assertEqual(byid[cid]['implementation_status'], 'experimental_observation_only')
        for cid in ('range-location-blsh', 'limit-vs-stop-market', 'stocks-gap-and-options-bridge'):
            self.assertEqual(byid[cid]['implementation_status'], 'partial_engineering_approximation')
        for cid in ('small-pullback-trend', 'triangle-and-ledge', 'bar-counting-h1-h4'):
            self.assertEqual(byid[cid]['implementation_status'], 'not_implemented')
            self.assertEqual(byid[cid]['code_mapping']['files'], [])
