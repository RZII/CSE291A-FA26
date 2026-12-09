"""Synthetic development tasks only. Exercise gate accounting and the real loopback scheduler."""
import asyncio
import json
import os

import pytest

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.elastic_working_set_gate import ElasticWorkingSetGate
from agent.events import EventLog
from agent.open_loop import make_trace, run_open_loop
from scripts.phase2_experiment import run_attempt
from scripts.phase2_metrics import audit_elastic_reservation
from scripts.phase2_plan import AGENT, ELASTIC_GATE, RESOURCES, SHARED_GROWTH_GATE, digest


@pytest.fixture
def growth(tmp_path):
    def estimate(tokens):
        return {'tokens': tokens, 'sample_count': 5, 'source': 'development_p90',
                'reason': 'sufficient_unique_tasks'}
    path = tmp_path / 'growth.json'
    path.write_text(json.dumps({'schema_version': 1, 'kind': 'development-context-growth',
        'partition': 'development', 'fallback_initial_tokens': 250, 'fallback_growth_tokens': 250,
        'minimum_samples': 5, 'estimates': {'gsm8k': {'initial': estimate(30),
        'steps': {'1': estimate(250), '2': estimate(250)}}, 'longqa': {'initial': estimate(500),
        'steps': {'1': estimate(250), '2': estimate(250)}}}}))
    return path


def signal(gate, tid, event, **kwargs):
    return gate.observe({'task_id': tid, 'task_type': 'gsm8k', 'event': event, **kwargs})


def park(gate, tid):
    signal(gate, tid, 'request_prepared', request_id=tid, input_tokens=20, step=1)
    signal(gate, tid, 'request_end', request_id=tid, predicted_n=1)
    return signal(gate, tid, 'tool_start')


@pytest.mark.parametrize('finish', ['tool_end', 'tool_cancelled', 'request_prepared', 'task_terminal'])
def test_credit_is_shared_and_restoration_never_waits(growth, finish):
    gate = ElasticWorkingSetGate(600, str(growth), 50)
    a, b = [TaskOffer(tid, 'gsm8k', 0) for tid in ('a', 'b')]
    assert gate.try_admit(a, 0).allowed and gate.try_admit(b, 0).allowed
    assert park(gate, 'a')['working_set_tokens'] == 220
    assert park(gate, 'b')['working_set_tokens'] == 270
    assert gate.total == 490
    assert signal(gate, 'a', 'tool_start')['working_set_tokens'] == 220
    if finish == 'task_terminal':
        gate.release(a, 1)
    else:
        assert signal(gate, 'a', finish, step=2, input_tokens=20)['working_set_tokens'] == 270
    assert park(gate, 'b')['working_set_tokens'] == 220
    assert signal(gate, 'b', 'tool_end')['working_set_tokens'] == 270
    if finish != 'task_terminal':
        gate.release(a, 2)
    gate.release(b, 2)
    assert gate.total == 0 and not gate._before_tool


def test_restoration_audit_flags_cap_violation():
    effective = {'group': 'agentgate', 'parameters': {'elastic_tool_reservation': True, 'restore_credit_tokens': 50},
                 'components': {'task_gate': {'factory': ELASTIC_GATE}}}
    events = [{'event': 'task_admission_decision', 'task_id': 'a', 'allowed': True, 'working_set_tokens': 270},
              {'event': 'working_set_update', 'task_id': 'a', 'source': 'tool_start',
               'reason': 'tool_wait:retained_context', 'working_set_tokens': 219},
              {'event': 'working_set_update', 'task_id': 'a', 'source': 'tool_end',
               'reason': 'tool_wait:restore_estimate', 'working_set_tokens': 270}]
    errors = []
    assert audit_elastic_reservation(effective, events, errors)['restore_credit_peak_tokens'] == 51
    assert errors == ['elastic restore credit exceeds its configured cap']
    errors.clear()
    assert audit_elastic_reservation({'group': 'fifo', 'components': effective['components']}, [], errors) == {}
    assert not errors


def test_synthetic_queue_makes_progress_with_backfill_and_restoration(tmp_path, growth):
    async def simulate():
        gate = ElasticWorkingSetGate(650, str(growth), 50)
        log = EventLog(tmp_path / 'synthetic.jsonl', 'synthetic', phase2=True)
        offers = [('first', 'gsm8k', 0), ('head', 'longqa', .001)]
        offers += [(f'short-{i}', 'gsm8k', .001) for i in range(5)]
        trace = make_trace(offers, seed=5)
        trace = ArrivalTrace.load(write_trace(tmp_path, trace))
        tasks = {tid: {'id': tid, 'type': kind} for tid, kind, _ in offers}
        events = []

        async def run(task, agent_id):
            tid = task['id']
            if tid == 'first':
                fields = {'task_id': tid, 'task_type': 'gsm8k', 'agent_id': agent_id, 'step': 1}
                for event, attrs in [('request_prepared', {'input_tokens': 20, 'request_id': tid}),
                                     ('request_end', {'predicted_n': 1, 'request_id': tid}), ('tool_start', {})]:
                    log.write(event, **fields, **attrs)
                await asyncio.sleep(.04)
                log.write('tool_end', **fields)
            else:
                await asyncio.sleep(.004)
            return {'status': 'answered', 'final_answer': '2', 'grade': {'correct': True}}

        result = await asyncio.wait_for(run_open_loop(trace, tasks, run,
            lambda event, **fields: events.append({'event': event, **fields}), max_active_tasks=6,
            queue_capacity=10, task_timeout_s=.8, gate=gate, backfill_window=2, backfill_max_skips=2,
            agent_log=log), 1)
        assert len(result) == 7 and all(r['status'] == 'completed' for r in result)
        assert not gate._active and not gate._before_tool
        head = next(i for i, e in enumerate(events) if e['event'] == 'task_start' and e['task_id'] == 'head')
        starts = [e for e in events[:head] if e['event'] == 'task_start' and e['task_id'].startswith('short')]
        assert len(starts) == 2
        assert sum(e['event'] == 'task_backfill_limit' for e in events) == 1
    asyncio.run(simulate())


def write_trace(tmp_path, trace):
    path = tmp_path / 'trace.json'
    path.write_text(json.dumps(trace))
    return path


@pytest.mark.parametrize('gate_kind,credit', [
    pytest.param('elastic', None, id='elastic-original'),
    pytest.param('elastic', 50, id='elastic-credit'),
    pytest.param('shared-growth', None, id='shared-growth-k1'),
])
def test_loopback_scheduler_with_synthetic_development_data(tmp_path, growth, gate_kind, credit, monkeypatch):
    from agent import tasks as task_data

    data = tmp_path / 'synthetic-data'
    data.mkdir()
    (tmp_path / 'sitecustomize.py').write_text(
        'from pathlib import Path\nfrom agent import tasks\n' + f'tasks.DATA = Path({str(data)!r})\n')
    monkeypatch.setattr(task_data, 'DATA', data)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join((str(tmp_path), os.getcwd(), os.environ.get('PYTHONPATH', ''))))
    ids = ['gsm8k-dev-synthetic-a', 'gsm8k-dev-synthetic-b', 'gsm8k-dev-synthetic-c']
    (data/'gsm8k_50.jsonl').write_text(''.join(json.dumps({'id': tid, 'type': 'gsm8k',
        'question': 'What is 1 plus 1?', 'answer': '2'})+'\n' for tid in ids))
    for name in ('hotpotqa_50.jsonl', 'longqa_50.jsonl'):
        (data/name).touch()
    trace = make_trace([(tid, 'gsm8k', 0) for tid in ids], seed=3)
    design = {'mode': 'fixture', 'stage': 'smoke', 'partition': 'development', 'pins': {}, 'data_sha256': {},
              'k_diagnostic': {'adaptive_control_design_sha256': 'fixture-control'}, 'traces': {'synthetic': trace},
              'agent': AGENT | {'agent.task_timeout_s': 4, 'tools.python_delay_s': .12},
              'resource': RESOURCES | {'network_timeout_s': 4, 'request_queue_timeout_s': 4, 'drain_timeout_s': 4,
                                      'memory_interval_s': .05, 'cooldown_s': 0}}
    params = {'working_set_budget': 1000, 'kv_budget': 2400, 'kv_headroom': .9, 'kv_margin_tokens': 256,
              'reuse_low': .6, 'reuse_high': .85, 'min_k': 1, 'max_k': 4, 'window_requests': 20,
              'elastic_tool_reservation': True, 'backfill_window': 2, 'backfill_max_skips': 2}
    if gate_kind == 'shared-growth':
        params.pop('elastic_tool_reservation')
        params |= {'shared_growth': True, 'working_set_budget': 65536, 'min_k': 1, 'max_k': 1}
    elif credit is not None:
        params['restore_credit_tokens'] = credit
    job = {'group': 'agentgate', 'profile': f'fixture-{gate_kind}', 'k': 1 if gate_kind == 'shared-growth' else 2,
           'trace': 'synthetic', 'scenario': 'synthetic',
           'mix': 'short', 'arrival_rate': 'queued', 'replicate': 0, 'job_id': 'synthetic', 'parameters': params}
    factory = SHARED_GROWTH_GATE if gate_kind == 'shared-growth' else ELASTIC_GATE
    components = {'task_gate': {'factory': factory, 'config': {'growth_table_path': str(growth)}},
                  'adaptive_k': {'factory': 'agent.adaptive_k:AdaptiveKController'}}
    attempt = tmp_path/'attempt'
    attempt.mkdir()
    status = run_attempt(attempt, design, job, digest(design), {}, components, None, None, None, None)
    assert status['state'] == 'completed', status
    summary = json.loads((attempt/'summary.json').read_text())
    assert summary['audit']['valid'] and summary['drain']['verified_idle']
    assert summary['tasks']['all']['counts']['completed'] == 3
    if gate_kind == 'shared-growth':
        assert summary['policy']['shared_growth_updates'] > 0
        assert summary['policy']['shared_prefix_peak_tokens'] > 0
        assert summary['policy']['shared_growth_reserve_peak_tokens'] == 250
        lifecycle = [json.loads(line) for line in (attempt/'task_events.jsonl').read_text().splitlines()]
        updates = [row for row in lifecycle if row['event'] == 'working_set_update']
        assert all(row['working_set_tokens'] == row['prefix_tokens'] + row['remaining_growth_tokens']
                   and row['total_working_set_tokens'] == row['total_prefix_tokens'] + row['shared_growth_tokens']
                   for row in updates)
        transfers = [row for row in updates if row['reason'] == 'request_end:decoded_transferred']
        assert len(transfers) == 6
        released = [row for row in updates if row['source'] == 'task_terminal']
        assert len(released) == 3
        assert all(row['prefix_tokens'] == row['remaining_growth_tokens'] == row['working_set_tokens'] == 0
                   for row in released)
        assert updates[-1]['total_prefix_tokens'] == updates[-1]['shared_growth_tokens'] == 0
    else:
        assert summary['policy']['elastic_tool_reductions'] > 0
    if gate_kind == 'elastic' and credit is not None:
        assert summary['policy']['restore_credit_peak_tokens'] == credit
    request_rows = summary['request_rows']
    assert len(request_rows) == 6
    assert all(r['decision_reason'] == 'within_budget' and r['active_request_tokens'] <= 2160 for r in request_rows)
    if gate_kind == 'shared-growth':
        assert all(row['k_current'] == 1 for row in request_rows)
