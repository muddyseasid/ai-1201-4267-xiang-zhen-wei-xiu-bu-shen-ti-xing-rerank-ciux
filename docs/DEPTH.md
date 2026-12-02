# 规则和回归索引

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 回归测试 |
|---|---|---|---|---|
| M1 budget_terms | 组合词条按业务域和有效期解析，再沿别名展开。 | `budget_terms.service` | `src/repairbids/budget_terms/rewrite.py` `src/repairbids/budget_terms/contracts.py` | `tests/test_budget_terms.py` |
| M2 amendment_inbox | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `amendment_inbox.service` | `src/repairbids/amendment_inbox/retrieval.py` `src/repairbids/amendment_inbox/contracts.py` | `tests/test_amendment_inbox.py` |
| M3 eligibility_signals | 按可申报资金科目筛选补申建议 | `eligibility_signals.service` | `src/repairbids/eligibility_signals/decisions.py` `src/repairbids/eligibility_signals/contracts.py` | `tests/test_eligibility_signals.py` |
| M4 filing_calendar | 临期优先且给出需要的最短审批耗时 | `filing_calendar.service` | `src/repairbids/filing_calendar/decisions.py` `src/repairbids/filing_calendar/contracts.py` | `tests/test_filing_calendar.py` |
| M5 case_similarity | 按工程标签识别跨条目的相邻补申事项 | `case_similarity.service` | `src/repairbids/case_similarity/decisions.py` `src/repairbids/case_similarity/contracts.py` | `tests/test_case_similarity.py` |
| M6 township_balance | 同一辖区配额与重复事项惩罚 | `township_balance.service` | `src/repairbids/township_balance/decisions.py` `src/repairbids/township_balance/contracts.py` | `tests/test_township_balance.py` |
| M7 reminder_digest | 按交付门槛生成业务动作，附参考数据和诊断。 | `reminder_digest.service` | `src/repairbids/reminder_digest/publication.py` `src/repairbids/reminder_digest/contracts.py` | `tests/test_reminder_digest.py` |

## 边界回归

| 编号 | 业务边界 | 处理位置 | 测试 |
|---|---|---|---|
| TRAP-54 | 更新词条后下一次检索使用新展开。 | `src/repairbids/budget_terms/rewrite.py` | `tests/test_budget_terms.py::TestBusinessRules::test_replacement_drops_previous_expansion` |
| TRAP-50 | 两个召回通道用名次合并，重复候选未重复占位。 | `src/repairbids/amendment_inbox/retrieval.py` | `tests/test_amendment_inbox.py::TestBusinessRules::test_reciprocal_ranking` |
| TRAP-42 | 未来版本及撤回记录被排除。 | `src/repairbids/amendment_inbox/retrieval.py` | `tests/test_amendment_inbox.py::TestBusinessRules::test_visibility_clock` |
| TRAP-43 | 没有可交付候选时给出空动作和原因。 | `src/repairbids/reminder_digest/publication.py` | `tests/test_reminder_digest.py::TestBusinessRules::test_empty_decision` |
| TRAP-53 | 同条业务记录重放时其他写请求不会改写结果；重排在预期版本中确定。 | `src/repairbids/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_request_does_not_inherit_previous_candidates` |
| TRAP-26 | 两个调用方不能用同一旧版本各自推进发布。 | `src/repairbids/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_stale_revision_does_not_publish` |
| TRAP-14 | 同一批内重复业务键被一并隔离。 | `src/repairbids/budget_terms/service.py` | `tests/test_budget_terms.py::TestBusinessRules::test_reject_duplicate_references` |
| TRAP-23 | 档期结束端点不能排入新任务。 | `src/repairbids/filing_calendar/decisions.py` | `tests/test_filing_calendar.py::TestBusinessRules::test_exclusive_end` |
| THREAD-1 | 同一对话只问维修部位时沿用上轮工程线索补召回；旧线索权重有界，不翻转两工程共有部位时的直接排序。 | `src/repairbids/amendment_inbox/decisions.py` `src/repairbids/amendment_inbox/retrieval.py` | `tests/test_thread_conversation.py::ThreadConversationTests::test_part_only_followup_carries_project_clue_and_recalls_extra_cards` `tests/test_thread_conversation.py::ThreadConversationTests::test_shared_part_keeps_old_clue_weight_bounded` |
| THREAD-2 | 明确改查另一项工程时旧工程卡以 `thread_project_switch` 退出；线索按经办人、scope、查询时刻隔离；只改审批条件沿原工程用本轮条件重筛。 | `src/repairbids/amendment_inbox/decisions.py` `src/repairbids/journal.py` | `tests/test_thread_conversation.py::ThreadConversationTests::test_explicit_switch_to_another_project_drops_old_project_cards` `tests/test_thread_conversation.py::ThreadConversationTests::test_clue_isolated_by_actor_scope_and_time` `tests/test_thread_conversation.py::ThreadConversationTests::test_changed_approval_conditions_rerun_along_same_project` |
