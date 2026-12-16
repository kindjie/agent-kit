"""Independent synthetic ledger expectations across duplicate transcripts."""
import importlib.util
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

PATH = Path(__file__).resolve().parents[1] / 'bin/agent_efficiency.py'


class EfficiencyTest(unittest.TestCase):
  def setUp(self):
    spec = importlib.util.spec_from_file_location('efficiency', PATH)
    self.mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(self.mod)
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.base = Path(self.tmp.name)

  def write(self, name, events):
    path = self.base / name
    path.write_text('\n'.join(json.dumps(e) for e in events) + '\n')
    return path

  def codex_tool(self, ident, command, result, wrapper=False):
    name = 'functions.exec' if wrapper else 'functions.exec_command'
    args = json.dumps({'cmd': command})
    if wrapper:
      args = 'text(await tools.exec_command(' + args + '));'
    return [
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'response_item',
       'payload': {'type': 'function_call', 'call_id': ident,
                   'name': name, 'arguments': args}},
      {'timestamp': '2026-01-01T12:01:00Z', 'type': 'response_item',
       'payload': {'type': 'function_call_output', 'call_id': ident,
                   'output': result}}]

  def coordination(self, events):
    path = self.write('coordination.jsonl', events)
    return self.mod.audit([('codex', path)], 0, 9999999999)

  def receipt(self, name='receipts.json', **changes):
    row = dict(epoch='epoch-a', generation=1, run_id='run-a', lane='test',
      operational='released', semantic='pending', timestamps={
        'granted_at': '2026-01-01T12:00:00Z',
        'started_at': '2026-01-01T12:00:01Z',
        'terminal_at': '2026-01-01T12:00:03Z',
        'quiescent_at': '2026-01-01T12:00:05Z',
        'released_at': '2026-01-01T12:00:08Z', 'semantic_at': None})
    row.update(changes)
    path = self.base / name
    path.write_text(json.dumps(dict(schema_version=1,
      kind='agent-scheduler-receipts', scheduler_id='scheduler-a', runs=[row])))
    return path

  def test_scheduler_receipts_dedup_and_half_open_release_window(self):
    path = self.receipt()
    start = self.mod.timestamp('2026-01-01T12:00:00Z')
    end = self.mod.timestamp('2026-01-01T12:00:09Z')
    report = self.mod.scheduler_metrics([path, path], start, end)
    self.assertTrue(report['complete'])
    self.assertEqual(report['released_runs'], 1)
    self.assertEqual(report['quiescence_to_release']['sample_count'], 1)
    self.assertEqual(report['quiescence_to_release']['total_seconds'], 3)
    self.assertEqual(report['terminal_to_release']['total_seconds'], 5)
    excluded = self.mod.scheduler_metrics([path], start, end - 1)
    self.assertEqual(excluded['released_runs'], 0)

  def test_scheduler_missing_times_are_unknown_and_never_zero_samples(self):
    path = self.receipt(timestamps={
      'granted_at': '2026-01-01T12:00:00Z',
      'started_at': None, 'terminal_at': None, 'quiescent_at': None,
      'released_at': '2026-01-01T12:00:08Z', 'semantic_at': None})
    report = self.mod.scheduler_metrics([path], 0, 9999999999)
    self.assertEqual(report['released_runs'], 1)
    self.assertEqual(report['quiescence_to_release']['sample_count'], 0)
    self.assertIsNone(report['quiescence_to_release']['total_seconds'])
    self.assertEqual(report['quiescence_to_release']['unknown_count'], 1)

  def test_scheduler_conflicts_and_bad_time_are_excluded(self):
    first = self.receipt('first.json')
    second = self.receipt('second.json', lane='other')
    report = self.mod.scheduler_metrics([first, second], 0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['released_runs'], 0)
    self.assertEqual(report['diagnostics']['conflicting_runs'], 1)
    bad = self.receipt('bad.json')
    doc = json.loads(bad.read_text())
    doc['runs'][0]['timestamps']['quiescent_at'] = '2026-01-01T13:00:00Z'
    bad.write_text(json.dumps(doc))
    report = self.mod.scheduler_metrics([bad], 0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['released_runs'], 0)
    self.assertNotIn('scheduler-a', json.dumps(report))
    for paths in ([first, bad], [bad, first]):
      report = self.mod.scheduler_metrics(paths, 0, 9999999999)
      self.assertFalse(report['complete'])
      self.assertEqual(report['released_runs'], 0)

  def test_scheduler_requires_status_fields_and_utc_but_grant_can_be_unknown(self):
    path = self.receipt()
    doc = json.loads(path.read_text())
    doc['runs'][0]['timestamps']['granted_at'] = None
    path.write_text(json.dumps(doc))
    report = self.mod.scheduler_metrics([path], 0, 9999999999)
    self.assertTrue(report['complete'])
    self.assertEqual(report['quiescence_to_release']['total_seconds'], 3)
    for field in ('operational', 'semantic'):
      broken = json.loads(json.dumps(doc))
      del broken['runs'][0][field]
      path.write_text(json.dumps(broken))
      self.assertFalse(self.mod.scheduler_metrics(
        [path], 0, 9999999999)['complete'])
    doc['runs'][0]['timestamps']['started_at'] = '2026-01-01T13:00:01+01:00'
    path.write_text(json.dumps(doc))
    self.assertFalse(self.mod.scheduler_metrics(
      [path], 0, 9999999999)['complete'])

  def test_scheduler_compatible_partial_exports_merge_and_failures_visible(self):
    first = self.receipt('first.json')
    partial = self.receipt('partial.json')
    doc = json.loads(partial.read_text())
    doc['runs'][0]['timestamps']['released_at'] = None
    doc['runs'][0]['operational'] = 'quiescent'
    partial.write_text(json.dumps(doc))
    report = self.mod.scheduler_metrics([partial, first], 0, 9999999999)
    self.assertTrue(report['complete'])
    self.assertEqual(report['released_runs'], 1)
    report = self.mod.scheduler_metrics([self.base / 'missing'], 0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['diagnostics']['unreadable_or_invalid_exports'], 1)
    self.assertNotIn(str(self.base), json.dumps(report))

  def test_receipts_only_cli_never_scans_transcripts(self):
    path = self.receipt()
    output = io.StringIO()
    with patch.object(self.mod.sys, 'argv', [
        'agent-efficiency', '--receipts-only', '--scheduler-receipts', str(path),
        '--since', '2026-01-01T00:00:00Z', '--until', '2026-01-02T00:00:00Z']), \
        patch.object(Path, 'rglob', side_effect=AssertionError('transcript scan')), \
        contextlib.redirect_stdout(output):
      self.assertEqual(self.mod.main(), 0)
    report = json.loads(output.getvalue())
    self.assertEqual(report['scheduler_lifecycle']['released_runs'], 1)
    self.assertEqual(report['mode'], 'receipts-only')

  def test_scheduler_duplicate_json_fields_are_invalid(self):
    path = self.receipt()
    text = path.read_text().replace('"scheduler_id": "scheduler-a"',
      '"scheduler_id": "other", "scheduler_id": "scheduler-a"')
    path.write_text(text)
    report = self.mod.scheduler_metrics([path], 0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['released_runs'], 0)

  def test_empty_events_and_failed_attempts_are_result_based(self):
    empty = {'schema_version': 1, 'cursor': {}, 'events': [],
             'rewritten': []}
    notice = ('agent-task events: immediate baseline only. '
              'Pass the cursor to --after to wait.\n')
    events = self.codex_tool('empty', 'agent-task events T-0001',
      json.dumps({'exit_code': 0, 'output': notice + json.dumps(empty)}))
    events += self.codex_tool('timeout',
      "agent-task events T-0001 --after '{}'", {'exit_code': 4,
        'output': json.dumps(empty)})
    events += self.codex_tool('failed', 'agent-task claim T-0001',
                             {'exit_code': 2, 'output': 'refused'})
    events += self.codex_tool('pending', 'agent-task claim T-0001',
                             {'session_id': 12, 'output': ''})
    report = self.coordination(events + events)
    counters = report['coordination']
    self.assertEqual(counters['empty_events_returns'], 2)
    self.assertEqual(counters['empty_events_bootstrap_returns'], 1)
    self.assertEqual(counters['empty_events_timeout_returns'], 1)
    self.assertEqual(counters['failed_cli_attempts'], 1)
    self.assertEqual(counters['completed_cli_attempts'], 3)

  def test_nested_results_require_correlated_literal_shell_calls(self):
    empty = {'schema_version': 1, 'cursor': {}, 'events': [],
             'rewritten': []}
    result = {'content': [{'type': 'text', 'text': json.dumps({
      'status': 'fulfilled', 'value': {'exit_code': 0,
      'output': json.dumps(empty)}})}]}
    events = self.codex_tool('wrapped', 'agent-task events T-0001',
                             result, wrapper=True)
    events += self.codex_tool('echo',
      "echo 'agent-task events T-0001'", {'exit_code': 0,
        'output': json.dumps(empty)})
    # Arbitrary tool output and free prose are not CLI evidence.
    events.append({'timestamp': '2026-01-01T12:02:00Z',
      'type': 'response_item', 'payload': {'type': 'function_call_output',
        'call_id': 'unknown', 'output': {'exit_code': 2}}})
    report = self.coordination(events)
    self.assertEqual(report['coordination']['empty_events_returns'], 1)
    self.assertEqual(report['coordination']['failed_cli_attempts'], 0)
    self.assertIsNone(report['coordination'][
      'release_to_confirmation_seconds'])

  def test_common_exec_js_keys_and_input_text_outputs(self):
    batch = {'schema_version': 1, 'cursor': {}, 'events': [], 'rewritten': []}
    output = [{'type': 'input_text', 'text':
               'Script completed\nWall time 0.3 seconds\nOutput:\n'},
              {'type': 'input_text', 'text': json.dumps({
                'exit_code': 0, 'output': json.dumps(batch)})}]
    events = self.codex_tool('common', 'agent-task events T-0001', output,
                             wrapper=True)
    events[0]['payload']['arguments'] = (
      'const r = await tools.exec_command({cmd: "agent-task events T-0001",'
      ' max_output_tokens: 1000}); text(r);')
    report = self.coordination(events)
    self.assertEqual(report['coordination']['empty_events_returns'], 1)
    self.assertEqual(report['coordination']['recognized_cli_calls'], 1)
    self.assertEqual(report['coordination']['unsupported_cli_results'], 0)

  def test_batch_wrapper_and_textual_shell_result(self):
    result = ('Chunk ID: example\nWall time: 0.1 seconds\n'
              'Process exited with code 2\nFinal output:\nrefused')
    events = self.codex_tool('textual', 'agent-task claim T-0001', result)
    more = self.codex_tool('batch', 'unused', [
      {'type': 'input_text', 'text': json.dumps({'status': 'fulfilled',
        'value': {'exit_code': 0, 'output': 'ok'}})},
      {'type': 'input_text', 'text': json.dumps({'status': 'fulfilled',
        'value': {'exit_code': 1, 'output': 'no'}})}], wrapper=True)
    more[0]['payload']['arguments'] = (
      'const results = await Promise.allSettled(['
      'tools.exec_command({cmd: "true"}), '
      'tools.exec_command({cmd: "false"})]); results.forEach(text);')
    report = self.coordination(events + more)
    self.assertEqual(report['coordination']['completed_cli_attempts'], 3)
    self.assertEqual(report['coordination']['failed_cli_attempts'], 2)

  def test_malformed_coordination_does_not_crash_or_count(self):
    batch = {'schema_version': 1, 'cursor': {}, 'rewritten': [],
             'events': [{'task': [], 'log': [], 'fields': {'expires': []}}]}
    events = self.codex_tool('malformed', 'agent-task events T-0001',
      {'exit_code': 0, 'output': json.dumps(batch)})
    events += [{'timestamp': '2026-01-01T12:00:00Z',
                'type': 'response_item', 'payload': []}]
    events += [{'timestamp': '2026-01-01T12:00:00Z',
                'type': 'response_item', 'payload': {
                  'type': 'function_call', 'call_id': 'bad-name',
                  'name': None, 'arguments': '{}'}}]
    report = self.coordination(events)
    self.assertEqual(report['coordination']['renewal_only_wakeups'], 0)

  def test_global_options_keep_timeout_semantics(self):
    batch = {'schema_version': 1, 'cursor': {}, 'events': [], 'rewritten': []}
    events = self.codex_tool('global',
      "agent-task --dir /example --agent reader events T-0001 --after='{}'",
      {'exit_code': 4, 'output': json.dumps(batch)})
    report = self.coordination(events)
    self.assertEqual(report['coordination']['empty_events_timeout_returns'], 1)
    self.assertEqual(report['coordination']['failed_cli_attempts'], 0)

  def test_pending_wait_option_is_recognized(self):
    batch = {'schema_version': 1, 'cursor': {}, 'events': [], 'rewritten': []}
    events = self.codex_tool('pending-wait',
      "agent-task events T-0001 --after '{}' --pending-wait 0",
      {'exit_code': 4, 'output': json.dumps(batch)})
    report = self.coordination(events)
    self.assertEqual(report['coordination']['empty_events_timeout_returns'], 1)

  def test_async_sessions_correlate_terminal_results_once(self):
    batch = {'schema_version': 1, 'cursor': {}, 'events': [], 'rewritten': []}
    events = self.codex_tool('start',
      "agent-task events T-0001 --after '{}'",
      {'session_id': 12, 'exit_code': None, 'output': ''}, wrapper=True)
    for ident, session, output in [
      ('wrong', 99, {'exit_code': 2, 'output': ''}),
      ('poll', 12, {'session_id': 12, 'output': ''}),
      ('done', 12, {'exit_code': 4, 'output': json.dumps(batch)}),
      ('duplicate', 12, {'exit_code': 4, 'output': json.dumps(batch)})]:
      more = self.codex_tool(ident, 'unused', output, wrapper=True)
      more[0]['payload']['arguments'] = (
        'text(await tools.write_stdin({session_id: ' + str(session) + '}));')
      events += more
    report = self.coordination(events)
    counters = report['coordination']
    self.assertEqual(counters['completed_cli_attempts'], 1)
    self.assertEqual(counters['recognized_cli_calls'], 1)
    self.assertEqual(counters['empty_events_timeout_returns'], 1)
    self.assertEqual(counters['failed_cli_attempts'], 0)
    self.assertEqual(counters['unmatched_cli_resumptions'], 1)
    self.assertEqual(counters['unsupported_cli_results'], 0)

  def test_same_task_in_different_roots_is_not_a_renewal(self):
    mark = {'T-0001': {'log': '0:' + 'a' * 16, 'header': 'a' * 64}}
    events = []
    for index, expires in enumerate(['12:00', '13:00']):
      batch = {'schema_version': 1, 'cursor': mark, 'rewritten': [],
        'events': [{'task': 'T-0001', 'log': [], 'fields': {'owner': 'example',
          'status': 'in-progress', 'expires': f'2026-01-01T{expires}:00Z'}}]}
      command = ('agent-task --dir /example/' + str(index) +
                 ' events T-0001 --after ' + repr(json.dumps(mark)))
      events += self.codex_tool(str(index), command,
                                {'exit_code': 0, 'output': json.dumps(batch)})
    self.assertEqual(self.coordination(events)['coordination'][
      'renewal_only_wakeups'], 0)

  def cell_wait(self, ident, cell, output):
    events = self.codex_tool(ident, 'unused', output)
    events[0]['payload'].update(name='wait',
      arguments=json.dumps({'cell_id': cell}))
    return events

  def running_cell(self, cell):
    return f'Script running with cell ID {cell}\nWall time 31.0 seconds\nOutput:\n'

  def test_exec_cells_resume_batch_attempts_once(self):
    events = self.codex_tool('cell-start', 'unused', self.running_cell('7'),
                             wrapper=True)
    events[0]['payload']['arguments'] = (
      'const results = await Promise.allSettled(['
      'tools.exec_command({cmd: "true"}), '
      'tools.exec_command({cmd: "false"})]); results.forEach(text);')
    events += self.cell_wait('cell-poll', '7', self.running_cell('7'))
    result = [{'type': 'input_text', 'text':
               'Script completed\nWall time 0.2 seconds\nOutput:\n'},
              {'type': 'input_text', 'text': json.dumps([
                {'status': 'fulfilled', 'value': {'exit_code': 0}},
                {'status': 'fulfilled', 'value': {'exit_code': 2}}])}]
    events += self.cell_wait('cell-done', '7', result)
    events += self.cell_wait('cell-copy', '7', result)
    counters = self.coordination(events + events)['coordination']
    self.assertEqual(counters['recognized_cli_calls'], 2)
    self.assertEqual(counters['completed_cli_attempts'], 2)
    self.assertEqual(counters['failed_cli_attempts'], 1)
    self.assertEqual(counters['unsupported_cli_results'], 0)

  def test_pending_cell_never_implies_completion(self):
    events = self.codex_tool('cell-start', 'true', self.running_cell('8'),
                             wrapper=True)
    counters = self.coordination(events)['coordination']
    self.assertEqual(counters['recognized_cli_calls'], 1)
    self.assertEqual(counters['completed_cli_attempts'], 0)
    self.assertEqual(counters['unsupported_cli_results'], 0)
    self.assertEqual(counters['running_cli_cell_returns'], 1)

  def test_cell_completion_without_status_stays_unknown(self):
    events = self.codex_tool('cell-start', 'true', self.running_cell('8'),
                             wrapper=True)
    result = [{'type': 'input_text', 'text':
               'Script completed\nWall time 0.2 seconds\nOutput:\n'},
              {'type': 'input_text', 'text': 'command printed ok'}]
    events += self.cell_wait('cell-done', '8', result)
    counters = self.coordination(events)['coordination']
    self.assertEqual(counters['completed_cli_attempts'], 0)
    self.assertEqual(counters['unsupported_cli_results'], 1)
    self.assertEqual(counters['running_cli_cell_returns'], 1)

  def test_wrong_thread_cell_and_reused_cell_are_not_correlated(self):
    c = self.mod.Coordination()
    for event in self.codex_tool('start', 'true', self.running_cell('8'),
                                wrapper=True):
      c.feed(event, 'codex', 'first', 1)
    for ident, cell, thread in [('wrong-thread', '8', 'second'),
                                ('wrong-cell', '9', 'first')]:
      for event in self.cell_wait(ident, cell, {'exit_code': 0}):
        c.feed(event, 'codex', thread, 2)
    for event in self.codex_tool('reuse', 'false', self.running_cell('8'),
                                wrapper=True):
      c.feed(event, 'codex', 'first', 3)
    for event in self.cell_wait('ambiguous', '8', {'exit_code': 0}):
      c.feed(event, 'codex', 'first', 4)
    counters = c.report(0, 10)
    self.assertEqual(counters['completed_cli_attempts'], 0)
    self.assertEqual(counters['unmatched_exec_cell_resumptions'], 3)

  def test_running_envelopes_are_exact_and_native_sessions_resume(self):
    prefix = ('Chunk ID: example\nWall time: 0.1 seconds\n'
              'Process running with session ID 12\nFinal output:\n')
    events = self.codex_tool('native-start', 'true', prefix)
    resume = self.codex_tool('native-done', 'unused', {'exit_code': 0})
    resume[0]['payload'].update(name='write_stdin',
      arguments=json.dumps({'session_id': 12}))
    events += resume
    events += self.codex_tool('prose', 'true', 'Reported:\n' + prefix)
    events += self.codex_tool('partial-cell', 'true',
                             self.running_cell('8') + 'partial output',
                             wrapper=True)
    counters = self.coordination(events)['coordination']
    self.assertEqual(counters['completed_cli_attempts'], 1)
    self.assertEqual(counters['unsupported_cli_results'], 2)

  def test_native_session_reuse_and_wrong_thread_stay_unmatched(self):
    c = self.mod.Coordination()
    for ident in ('first-start', 'second-start'):
      for event in self.codex_tool(ident, 'true', {'session_id': 12}):
        c.feed(event, 'codex', 'first', 1)
    for ident, thread in [('wrong-thread', 'second'), ('reused', 'first')]:
      resume = self.codex_tool(ident, 'unused', {'exit_code': 0})
      resume[0]['payload'].update(name='write_stdin',
        arguments=json.dumps({'session_id': 12}))
      for event in resume:
        c.feed(event, 'codex', thread, 2)
    counters = c.report(0, 10)
    self.assertEqual(counters['completed_cli_attempts'], 0)
    self.assertEqual(counters['unmatched_cli_resumptions'], 2)

  def test_unsupported_results_explain_unknown_and_truncated_coverage(self):
    events = self.codex_tool('unknown', 'true', 'ok')
    events += self.codex_tool('truncated', 'true', [
      {'type': 'input_text', 'text':
        'Warning: truncated output (original token count: 999)\n'
        'Total output lines: 100\n\n{"exit_code":'}])
    counters = self.coordination(events)['coordination']
    self.assertEqual(counters['unsupported_cli_results'], 2)
    self.assertEqual(counters['unsupported_result_reasons'], {
      'missing_or_unrecognized_status': 1, 'truncated_output': 1})

  def test_renewal_classification_requires_structured_proof(self):
    cursor = {'T-0001': {'log': '0:' + 'a' * 16, 'header': 'a' * 64}}
    base = {'schema_version': 1, 'cursor': cursor, 'rewritten': []}
    initial = dict(base, events=[{'task': 'T-0001', 'log': [],
      'fields': {'expires': '2026-01-01T12:00:00Z', 'owner': 'example',
                 'status': 'in-progress'}}])
    renewal = dict(base, events=[{'task': 'T-0001', 'log': [],
      'fields': {'expires': '2026-01-01T13:00:00Z', 'owner': 'example',
                 'status': 'in-progress'}}])
    prose = dict(base, events=[{'task': 'T-0001',
      'log': ['Renewed claim'], 'fields': {}}])
    mixed = dict(base, events=renewal['events'] + prose['events'])
    events = []
    for ident, batch in [('initial', initial), ('renewal', renewal),
                         ('prose', prose),
                         ('mixed', mixed)]:
      command = 'agent-task events T-0001 --after ' + repr(json.dumps(cursor))
      events += self.codex_tool(ident, command,
        {'exit_code': 0, 'output': json.dumps(batch)})
    report = self.coordination(events)
    self.assertEqual(report['coordination']['renewal_only_wakeups'], 1)

  def test_claude_tool_results_count_explicit_failures(self):
    events = [
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'assistant',
       'sessionId': 'c', 'message': {'id': 'm', 'model': 'example',
         'usage': {'input_tokens': 1, 'output_tokens': 1},
         'content': [{'type': 'tool_use', 'id': 't', 'name': 'Bash',
                     'input': {'command': 'agent-task claim T-0001'}}]}},
      {'timestamp': '2026-01-01T12:01:00Z', 'type': 'user',
       'sessionId': 'c', 'message': {'content': [
         {'type': 'tool_result', 'tool_use_id': 't', 'is_error': True,
          'content': 'Exit code 2\nrefused'}]}}]
    report = self.mod.audit([('claude', self.write('claude.jsonl', events))],
                            0, 9999999999)
    self.assertEqual(report['coordination']['failed_cli_attempts'], 1)

  def test_compaction_counts_unknown_duration_and_per_thread_totals(self):
    events = []
    for ident, begin, end in [('one', 0, 3000), ('two', 3000, 8000),
                             ('three', None, None)]:
      events.append({'timestamp': '2026-01-01T12:00:00Z',
        'type': 'event_msg', 'payload': {'type': 'item_completed',
          'item': {'type': 'ContextCompaction', 'id': ident},
          'started_at_ms': begin, 'completed_at_ms': end}})
    report = self.coordination(events + events)
    self.assertEqual(report['compaction_count'], 3)
    self.assertEqual(report['compaction_unknown_duration_count'], 1)
    self.assertEqual(report['compaction_agent_seconds'], 8)
    self.assertEqual(report['compactions_by_thread'][0]['count'], 3)
    self.assertEqual(report['compactions_by_thread'][0]['seconds'], 8)

  def test_cross_file_dedup_and_provider_math(self):
    codex = {'timestamp': '2026-01-01T12:00:00Z',
             'type': 'token_usage_record', 'payload': {
               'thread_id': 'a', 'response_id': 'r1', 'usage': {
                 'input_tokens': 100, 'cached_input_tokens': 80,
                 'output_tokens': 10, 'total_tokens': 110}}}
    claude = {'timestamp': '2026-01-01T12:01:00Z', 'type': 'assistant',
              'sessionId': 'c', 'message': {'id': 'm1', 'model': 'example',
              'usage': {'input_tokens': 5, 'cache_read_input_tokens': 30,
                        'cache_creation_input_tokens': 15,
                        'output_tokens': 7}}}
    paths = [('codex', self.write('a.jsonl', [codex])),
             ('codex', self.write('copy.jsonl', [codex])),
             ('claude', self.write('c.jsonl', [claude, claude]))]
    report = self.mod.audit(paths, self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T13:00:00Z'))
    self.assertEqual(report['totals']['total_tokens'], 167)
    self.assertEqual(report['totals']['cached_input_tokens'], 110)
    self.assertEqual(report['totals']['output_tokens'], 17)
    self.assertEqual(report['duplicate_records'], 2)

  def test_compressed_codex_rollouts_are_read(self):
    codex = {'timestamp': '2026-01-01T12:00:00Z',
             'type': 'token_usage_record', 'payload': {
               'thread_id': 'z', 'response_id': 'rz', 'usage': {
                 'input_tokens': 40, 'cached_input_tokens': 30,
                 'output_tokens': 2, 'total_tokens': 42}}}
    root = self.base / 'sessions'
    (root / '2026/01/01').mkdir(parents=True)
    plain = self.write('sessions/2026/01/01/a.jsonl', [codex])
    subprocess.run(['zstd', '-q', '--rm', str(plain)], check=True)
    broken = root / 'b.jsonl.zst'
    broken.write_bytes(b'not zstd')
    stale = self.write('sessions/stale.jsonl', [codex])
    os.utime(stale, (1, 1))
    paths, skipped = self.mod.transcripts(root, 1000)
    self.assertEqual([p.name for p in paths], ['a.jsonl.zst', 'b.jsonl.zst'])
    self.assertEqual(skipped, 1)
    report = self.mod.audit([('codex', p) for p in paths],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T13:00:00Z'))
    self.assertEqual(report['totals']['total_tokens'], 42)
    self.assertEqual(report['diagnostics']['unreadable_files'], 1)
    self.assertFalse(report['complete'])
    garbled = root / 'c.jsonl'
    garbled.write_bytes(json.dumps(codex).encode() + b'\n\xff\xfe\n')
    subprocess.run(['zstd', '-q', '--rm', str(garbled)], check=True)
    report = self.mod.audit([('codex', root / 'c.jsonl.zst')],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T13:00:00Z'))
    self.assertEqual(report['totals']['total_tokens'], 42)
    self.assertEqual(report['diagnostics']['malformed_lines'], 1)

  def test_cumulative_baseline_and_reset(self):
    events = []
    for hour, n in ((10, 100), (12, 160), (13, 20)):
      events.append({'timestamp': f'2026-01-01T{hour}:00:00Z',
                     'type': 'event_msg', 'payload': {'type': 'token_count',
                     'info': {'total_token_usage': {'input_tokens': n,
                       'cached_input_tokens': 0, 'output_tokens': 0,
                       'total_tokens': n}}}})
    report = self.mod.audit([('codex', self.write('old.jsonl', events))],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T14:00:00Z'))
    self.assertEqual(report['totals']['total_tokens'], 80)
    self.assertIn('counter_resets', report['diagnostics'])

  def test_counters_matching_request_sums_are_covered(self):
    def count(at, inp, out):
      return {'timestamp': at, 'type': 'event_msg', 'payload': {
        'type': 'token_count', 'info': {'total_token_usage': {
          'input_tokens': inp, 'cached_input_tokens': 0,
          'output_tokens': out, 'total_tokens': inp + out}}}}
    def request(at, rid, inp, out):
      return {'timestamp': at, 'type': 'token_usage_record', 'payload': {
        'thread_id': 'a', 'response_id': rid, 'usage': {
          'input_tokens': inp, 'output_tokens': out,
          'total_tokens': inp + out}}}
    meta = {'timestamp': '2026-01-01T11:59:00Z', 'type': 'session_meta',
            'payload': {'id': 'a', 'timestamp': '2026-01-01T11:59:00Z'}}
    window = (self.mod.timestamp('2026-01-01T11:00:00Z'),
              self.mod.timestamp('2026-01-01T13:00:00Z'))
    covered = self.write('covered.jsonl', [
      meta, request('2026-01-01T12:00:00Z', 'r1', 9, 1),
      count('2026-01-01T12:00:00Z', 9, 1),
      request('2026-01-01T12:01:00Z', 'r2', 5, 2),
      count('2026-01-01T12:01:00Z', 14, 3)])
    report = self.mod.audit([('codex', covered)], *window)
    self.assertNotIn('mixed_accounting_coverage_unverified',
                     report['diagnostics'])
    self.assertEqual(report['totals']['total_tokens'], 17)
    extra = self.write('extra.jsonl', [
      meta, request('2026-01-01T12:00:00Z', 'r1', 9, 1),
      request('2026-01-01T12:00:30Z', 'compact', 50, 5),
      count('2026-01-01T12:01:00Z', 9, 1)])
    report = self.mod.audit([('codex', extra)], *window)
    self.assertNotIn('mixed_accounting_coverage_unverified',
                     report['diagnostics'])
    fork = dict(meta, payload=dict(meta['payload'], forked_from_id='p'))
    forked = self.write('forked.jsonl', [
      fork, count('2026-01-01T12:00:00Z', 500, 50),
      request('2026-01-01T12:01:00Z', 'r1', 9, 1),
      count('2026-01-01T12:01:00Z', 509, 51)])
    report = self.mod.audit([('codex', forked)], *window)
    self.assertNotIn('mixed_accounting_coverage_unverified',
                     report['diagnostics'])
    self.assertEqual(report['totals']['total_tokens'], 10)
    gap = self.write('gap.jsonl', [
      meta, request('2026-01-01T12:00:00Z', 'r1', 9, 1),
      count('2026-01-01T12:01:00Z', 30, 3),
      request('2026-01-01T12:02:00Z', 'r2', 50, 5)])
    report = self.mod.audit([('codex', gap)], *window)
    self.assertEqual(
      report['diagnostics']['mixed_accounting_coverage_unverified'], 1)
    self.assertFalse(report['complete'])
    # A repeated counter is fine; one that grows by more than the requests
    # since the previous counter is missed usage, even below their sum.
    repeat = self.write('repeat.jsonl', [
      meta, request('2026-01-01T12:00:00Z', 'r1', 90, 10),
      count('2026-01-01T12:00:00Z', 9, 1),
      count('2026-01-01T12:01:00Z', 9, 1)])
    report = self.mod.audit([('codex', repeat)], *window)
    self.assertNotIn('mixed_accounting_coverage_unverified',
                     report['diagnostics'])
    surplus = self.write('surplus.jsonl', [
      meta, request('2026-01-01T12:00:00Z', 'r1', 90, 10),
      count('2026-01-01T12:00:00Z', 9, 1),
      count('2026-01-01T12:01:00Z', 18, 2)])
    report = self.mod.audit([('codex', surplus)], *window)
    self.assertEqual(
      report['diagnostics']['mixed_accounting_coverage_unverified'], 1)
    smaller = self.write('smaller.jsonl', [
      meta, request('2026-01-01T12:00:00Z', 'r1', 90, 10),
      count('2026-01-01T12:00:00Z', 9, 1),
      request('2026-01-01T12:00:30Z', 'r2', 1, 0),
      count('2026-01-01T12:01:00Z', 18, 2)])
    report = self.mod.audit([('codex', smaller)], *window)
    self.assertEqual(
      report['diagnostics']['mixed_accounting_coverage_unverified'], 1)

  def test_request_records_override_cumulative(self):
    path = self.write('new.jsonl', [
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'event_msg',
       'payload': {'type': 'token_count', 'info': {'total_token_usage':
         {'input_tokens': 1000, 'output_tokens': 0, 'total_tokens': 1000}}}},
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'token_usage_record',
       'payload': {'response_id': 'r', 'thread_id': 'a', 'usage':
         {'input_tokens': 9, 'output_tokens': 1, 'total_tokens': 10}}}])
    report = self.mod.audit([('codex', path)],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T13:00:00Z'))
    self.assertEqual(report['totals']['total_tokens'], 10)

  def test_partial_input_is_visible(self):
    path = self.write('broken.jsonl', [])
    path.write_text('{broken\n')
    report = self.mod.audit([('codex', path)], 0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['diagnostics']['malformed_lines'], 1)

  def test_compaction_payload_timing_and_half_open_window(self):
    path = self.write('compact.jsonl', [
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'event_msg',
       'payload': {'type': 'item_completed',
                   'item': {'type': 'ContextCompaction'},
                   'started_at_ms': 1000, 'completed_at_ms': 11000}}])
    report = self.mod.audit([('codex', path)],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T13:00:00Z'))
    self.assertEqual(report['compaction_agent_seconds'], 10)
    report = self.mod.audit([('codex', path)],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T12:00:00Z'))
    self.assertEqual(report['compaction_agent_seconds'], 0)

  def test_claude_children_keep_their_identity(self):
    events = []
    for ident in ('parent', 'child'):
      event = {'timestamp': '2026-01-01T12:00:00Z', 'type': 'assistant',
               'sessionId': 'parent', 'message': {'id': ident, 'model': 'm',
               'usage': {'input_tokens': 10, 'output_tokens': 1}}}
      if ident == 'child':
        event['agentId'] = 'child'
      events.append(event)
    report = self.mod.audit([('claude', self.write('children.jsonl', events))],
                            0, 9999999999)
    self.assertEqual({r['thread'] for r in report['groups']},
                      {'parent', 'child'})

  def test_mixed_epoch_and_unsupported_activity_are_incomplete(self):
    events = [
      {'timestamp': '2026-01-01T11:00:00Z', 'type': 'event_msg',
       'payload': {'type': 'token_count', 'info': {'total_token_usage':
         {'input_tokens': 20, 'output_tokens': 0, 'total_tokens': 20}}}},
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'token_usage_record',
       'payload': {'response_id': 'r', 'usage':
         {'input_tokens': 9, 'output_tokens': 1, 'total_tokens': 10}}}]
    report = self.mod.audit([('codex', self.write('mixed.jsonl', events))],
                            0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['diagnostics']['uncovered_legacy_observations'], 1)
    unsupported = self.write('unsupported.jsonl', [
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'response_item',
       'payload': {'role': 'assistant', 'type': 'message'}}])
    report = self.mod.audit([('codex', unsupported)], 0, 9999999999)
    self.assertFalse(report['complete'])
    self.assertEqual(report['diagnostics']['assistant_files_without_usage'], 1)

  def test_legacy_after_request_cannot_claim_complete(self):
    path = self.write('later.jsonl', [
      {'timestamp': '2026-01-01T10:00:00Z', 'type': 'token_usage_record',
       'payload': {'response_id': 'r', 'usage':
         {'input_tokens': 9, 'output_tokens': 1, 'total_tokens': 10}}},
      {'timestamp': '2026-01-01T12:00:00Z', 'type': 'event_msg',
       'payload': {'type': 'token_count', 'info': {'total_token_usage':
         {'input_tokens': 20, 'output_tokens': 0, 'total_tokens': 20}}}}])
    report = self.mod.audit([('codex', path)],
                            self.mod.timestamp('2026-01-01T11:00:00Z'),
                            self.mod.timestamp('2026-01-01T13:00:00Z'))
    self.assertFalse(report['complete'])
    self.assertEqual(report['diagnostics'][
      'mixed_accounting_coverage_unverified'], 1)
