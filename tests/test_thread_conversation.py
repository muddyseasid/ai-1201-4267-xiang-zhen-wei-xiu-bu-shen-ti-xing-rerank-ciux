"""同一对话（thread）内补申待办的工程线索接续规则。

覆盖需求边界：
- 只问一个维修部位时，接上一轮工程线索补召回相关卡；
- 两个工程共有该部位时，旧线索权重有界，不翻转本轮直接排序；
- 明确改查另一项工程时，旧工程卡被整体收窄出待办；
- 其他经办人、其他 scope（辖区/工作台）、晚于查询时刻的记录不参与召回；
- 只改审批条件时沿原工程重查，并用本轮条件重新筛选。
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from repairbids.desk import BudgetDesk
from repairbids.schema import BudgetReview, FilingInquiry
from repairbids.amendment_inbox import retrieval as engine
from repairbids.amendment_inbox import service as inbox
from repairbids.amendment_inbox.decisions import THREAD_WEIGHT, encode_clue

SAMPLE = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'budget_repair_amendments.json').read_text(encoding='utf-8'))

CLOCK = 10_000


def card(ref, label, group, location, topics, quality=0.8, pledge=None, starts=CLOCK - 100):
    row = {
        'ref': ref,
        'label': label,
        'group': group,
        'location_code': location,
        'keywords': ['管道维修', '资金补申'],
        'field': f'{label} 管道维修 资金补申。',
        'quality': quality,
        'programs': ['maintenance'],
        'topics': topics,
        'starts': starts,
        'filing_from': CLOCK - 50,
        'filing_by': CLOCK + 50_000,
    }
    if pledge is not None:
        row['pledge_total'] = pledge
    return row


# 两个工程都涉及“管道”这一维修部位：
#   proj-a 石湾工程（A-1 强卡 / A-2 弱卡，部位词只以复合词“管道维修”出现）
#   proj-b 清河风工程（B-1 强卡，同样带“管道维修”）
#   F-1 是查询时刻之后才生效的卡，任何线索都不得召回。
MINIMAL_ROWS = [
    card('A-1', '石湾片区管道补申卡', 'north', 'proj-a', ['pipe', 'shiwan'], quality=0.9, pledge=10.0),
    card('A-2', '石湾同工程管道追加卡', 'north', 'proj-a', ['pipe', 'shiwan'], quality=0.5, pledge=6.0),
    card('B-1', '清河风管网检修卡', 'south', 'proj-b', ['pipe', 'qinghe'], quality=0.95),
    card('F-1', '后续开工管道卡', 'south', 'proj-b', ['pipe', 'qinghe'], quality=0.9, starts=CLOCK + 10_000),
]


def make_request(query, *, thread=None, at=CLOCK + 100, actor='operator', scope='desk', facts=None, limit=20):
    request = {'query': query, 'at': at, 'actor': actor, 'scope': scope, 'limit': limit,
               'facts': facts if facts is not None else {}}
    if thread is not None:
        request['thread'] = thread
    return request


class ThreadConversationTests(TestCase):
    def setUp(self):
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = Path(self.root.name) / 'thread.sqlite'
        self.desk = BudgetDesk(self.db)
        self.desk.publish({'command': 'thread-baseline', 'expected': 0, 'reason': '对话线索场景台账',
                           'operations': {'amendment_inbox': MINIMAL_ROWS}})

    def result_refs(self, reply):
        return [item['ref'] for item in reply['result']]

    def test_part_only_followup_carries_project_clue_and_recalls_extra_cards(self):
        # 第一轮明确落在石湾工程（专名 + repair_scope 标签双重锚定）。
        first = self.desk.lookup(make_request('石湾工程 管道', thread='th-carry', at=CLOCK + 10,
                                              facts={'repair_scope': ['shiwan']}))
        self.assertEqual(self.result_refs(first), ['A-1', 'A-2'])
        self.assertEqual(first['context']['thread']['state'], 'empty')
        # 第二轮只问维修部位“管道”：无对话线索时词语通道零命中（CJK 整词切分）。
        bare_without_thread = self.desk.lookup(make_request('管道', at=CLOCK + 20))
        self.assertEqual(self.result_refs(bare_without_thread), [])
        # 同一对话接上轮工程线索：A 工程的两张卡（含单凭部位词召不回的 A-2）回来。
        follow = self.desk.lookup(make_request('管道', thread='th-carry', at=CLOCK + 20))
        self.assertEqual(self.result_refs(follow), ['A-1', 'A-2'])
        thread_trace = follow['context']['thread']
        self.assertEqual(thread_trace['state'], 'carry')
        self.assertEqual(thread_trace['lane'], ['A-1', 'A-2'])
        self.assertEqual(follow['context']['recall']['thread_clue'], 2)
        self.assertNotIn('F-1', self.result_refs(follow))
        # 线索已落库，进程重开后同一对话仍可接续。
        reopened = BudgetDesk(self.db)
        after_restart = reopened.lookup(make_request('管道', thread='th-carry', at=CLOCK + 30))
        self.assertEqual(self.result_refs(after_restart), ['A-1', 'A-2'])
        with self.desk.journal.transaction() as db:
            row = db.execute("SELECT clue FROM lookups WHERE thread=? ORDER BY id DESC LIMIT 1",
                             ('th-carry',)).fetchone()
        clue = json.loads(row['clue'])
        self.assertEqual(clue['projects'], ['loc:proj-a'])

    def test_shared_part_keeps_old_clue_weight_bounded(self):
        # 两个工程都含“管道维修”时，本轮词语通道按相关性把 B-1 排在首位；
        # 旧工程 A 的线索通道只能有界加分，不能把直接排序翻转。
        clue = encode_clue({'kind': 'repair_project_clue', 'v': 1, 'at': CLOCK + 10,
                            'query': '石湾工程 管道', 'tags': ['shiwan'], 'terms': ['石湾工程', '管道'],
                            'projects': ['loc:proj-a'], 'state': 'carry'})
        frame = BudgetReview(FilingInquiry.parse(
            make_request('管道维修', thread='th-rank', at=CLOCK + 40)))
        frame.previous_amendment = {'clue': clue, 'scope': 'desk', 'search_at': CLOCK + 10}
        inbox.evaluate(frame, MINIMAL_ROWS)
        order = [entry.ref for entry in frame.ordered()]
        self.assertEqual(order[:3], ['B-1', 'A-1', 'A-2'])
        self.assertLess(order.index('B-1'), order.index('A-1'))
        self.assertEqual(frame.filing_trace['thread']['lane'], ['A-1', 'A-2'])
        # 权重契约：线索通道显著低于两条既有通道。
        self.assertLess(THREAD_WEIGHT, engine.DOMAIN_WEIGHT)
        self.assertLess(THREAD_WEIGHT, engine.LEXICAL_WEIGHT)

    def test_explicit_switch_to_another_project_drops_old_project_cards(self):
        self.desk.lookup(make_request('石湾工程 管道', thread='th-switch', at=CLOCK + 10,
                                       facts={'repair_scope': ['shiwan']}))
        # 明确改查清河风工程：查询专名与 repair_scope 同时指向 proj-b。
        switched = self.desk.lookup(make_request('清河风工程 管道维修', thread='th-switch', at=CLOCK + 50,
                                                 facts={'repair_scope': ['qinghe']}))
        self.assertEqual(self.result_refs(switched), ['B-1'])
        self.assertEqual(switched['reasons'].get('thread_project_switch'), 2)
        self.assertEqual(switched['context']['thread']['state'], 'switch')
        self.assertEqual(switched['context']['thread']['switch_projects'], ['loc:proj-b'])
        # 切换之后的部位-only 追问沿新工程线索，旧工程卡不再被部位词带回。
        next_part = self.desk.lookup(make_request('管道', thread='th-switch', at=CLOCK + 60))
        self.assertEqual(self.result_refs(next_part), ['B-1'])
        self.assertEqual(next_part['context']['thread']['state'], 'carry')
        self.assertEqual(next_part['context']['thread']['lane'], ['B-1'])

    def test_clue_is_isolated_by_actor_scope_and_time(self):
        self.desk.lookup(make_request('石湾工程 管道', thread='th-bound', at=CLOCK + 10,
                                      facts={'repair_scope': ['shiwan']}))
        # 其他经办人：同一 thread 也读不到 operator 的线索。
        other_actor = self.desk.lookup(make_request('管道', thread='th-bound', at=CLOCK + 20, actor='partner'))
        self.assertEqual(self.result_refs(other_actor), [])
        self.assertNotIn('thread_clue', other_actor['context']['recall'])
        # 其他辖区/工作台 scope：线索不跨 scope 召回。
        other_scope = self.desk.lookup(make_request('管道', thread='th-bound', at=CLOCK + 20, scope='south-desk'))
        self.assertEqual(self.result_refs(other_scope), [])
        self.assertNotIn('thread_clue', other_scope['context']['recall'])
        # 晚于查询时刻的历史记录（重放更早时钟）不能作为线索参与。
        earlier = self.desk.lookup(make_request('管道', thread='th-bound', at=CLOCK - 50))
        self.assertEqual(self.result_refs(earlier), [])
        self.assertNotIn('thread_clue', earlier['context']['recall'])
        # 未来生效的卡同样不进入任何一轮召回。
        current = self.desk.lookup(make_request('管道', thread='th-bound', at=CLOCK + 70))
        self.assertNotIn('F-1', self.result_refs(current))

    def test_changed_approval_conditions_rerun_along_same_project(self):
        strict = self.desk.lookup(make_request('石湾工程 管道', thread='th-conditions', at=CLOCK + 10,
                                               facts={'repair_scope': ['shiwan'], 'minimum_pledge': 8.0}))
        self.assertEqual(self.result_refs(strict), ['A-1'])
        self.assertEqual(strict['reasons'].get('pledge_total_constraint'), 1)
        # 只放宽审批条件（minimum_pledge 8 -> 6），工程与对话不变：本轮条件重新筛选，A-2 可办。
        relaxed = self.desk.lookup(make_request('石湾工程 管道', thread='th-conditions', at=CLOCK + 20,
                                                 facts={'repair_scope': ['shiwan'], 'minimum_pledge': 6.0}))
        self.assertEqual(self.result_refs(relaxed), ['A-1', 'A-2'])
        self.assertEqual(relaxed['context']['thread']['state'], 'carry')
        self.assertNotIn('pledge_total_constraint', relaxed['reasons'])


class SampleConversationTests(TestCase):
    """用随仓库样本（七个模块齐全）核对真实编排链路。"""

    def setUp(self):
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.desk = BudgetDesk(Path(self.root.name) / 'sample.sqlite')
        self.desk.publish(SAMPLE['seed'])

    def test_sample_thread_switch_and_boundaries(self):
        demand = dict(SAMPLE['demand'])
        demand['thread'] = 'sample-conv'
        first = self.desk.lookup(demand)
        self.assertTrue(first['result'])
        clue_projects = json.loads(self._latest_clue('sample-conv', 'operator'))['projects']
        self.assertEqual(clue_projects, ['loc:focus-a'])

        # 部位-only 追问（“屋面”在现有分词下不命中任何复合词 token）。
        part = self.desk.lookup({
            'query': '屋面', 'at': 20001, 'actor': 'operator', 'scope': 'desk',
            'limit': 20, 'thread': 'sample-conv', 'facts': {}})
        self.assertIn('replacement-c', [item['ref'] for item in part['result']]
                      + part['context']['thread']['lane'])
        self.assertEqual(part['context']['thread']['state'], 'carry')

        # 明确改查清河风工程（focus-b）：石湾工程（focus-a）的卡退出。
        switched = self.desk.lookup({
            'query': '清河风 屋面维修', 'at': 20002, 'actor': 'operator', 'scope': 'desk',
            'limit': 20, 'thread': 'sample-conv',
            'facts': {'repair_scope': ['public', 'storm'], 'budget_class': 'maintenance'}})
        refs = [item['ref'] for item in switched['result']]
        self.assertEqual(refs, ['replacement-b'])
        self.assertEqual(switched['reasons'].get('thread_project_switch'), 2)

    def _latest_clue(self, thread, actor):
        with self.desk.journal.transaction() as db:
            return db.execute('SELECT clue FROM lookups WHERE thread=? AND actor=? ORDER BY id DESC LIMIT 1',
                              (thread, actor)).fetchone()['clue']
