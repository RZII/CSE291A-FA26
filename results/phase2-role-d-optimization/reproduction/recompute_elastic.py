"""Reconcile twelve new runs, their six Adaptive K controls and the fixed FIFO gates."""
import json
import math
from collections import Counter
from pathlib import Path
from statistics import fmean

from scripts.phase2_metrics import analyze_run
from scripts.phase2_plan import digest

import argparse

ARMS = {}
OUTPUT = None
RATES = ('light', 'queued')


def read(path):
    return json.loads(path.read_text())


def rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream if line.strip()]


def p95(values):
    ordered = sorted(values)
    position = 0.95 * (len(ordered)-1)
    lo = math.floor(position)
    return ordered[lo] + (ordered[math.ceil(position)] - ordered[lo]) * (position-lo)


def close(a,b):
    assert math.isclose(a,b,abs_tol=1e-7,rel_tol=1e-10), (a,b)


def reconcile(attempt):
    reviewed = analyze_run(attempt)
    assert reviewed['audit']['valid'], (attempt, reviewed['audit']['errors'])
    saved = read(attempt/'summary.json')
    assert reviewed['tasks'] == saved['tasks'] and reviewed['throughput'] == saved['throughput']
    life = rows(attempt/'task_events.jsonl')
    ends = {row['task_id']:row for row in life if row['event']=='task_terminal'}
    begins = {row['task_id']:row for row in life if row['event']=='task_start'}
    short = [row for row in ends.values() if row['task_type']!='longqa' and row['status']=='completed']
    long = [row for row in ends.values() if row['task_type']=='longqa']
    correct = sum(row['correct'] is True for row in ends.values())
    rate = sum(row['status']=='timeout' for row in long)/len(long)
    latency = p95([row['elapsed_s']-row['arrival_s'] for row in short])
    make = (reviewed['throughput']['common_cutoff_s'] or max(row['elapsed_s'] for row in ends.values())) - min(r['arrival_s'] for r in ends.values())
    close(rate,reviewed['tasks']['long']['rates']['timeout'])
    close(latency,reviewed['tasks']['short']['latency']['success']['end_to_end_s']['p95'])
    close(correct/make,reviewed['throughput']['correct_per_s'])
    assert correct == reviewed['tasks']['all']['counts']['correct'] and len(ends)==20
    restores = [r for r in life if r.get('reason')=='tool_wait:restore_estimate']
    reductions = [r for r in life if r.get('reason')=='tool_wait:retained_context']
    cap = reviewed['run']['parameters'].get('working_set_budget')
    grants = [r for r in life if r['event']=='task_admission_decision' and r.get('allowed') is True]
    grant_over = sum(r.get('total_working_set_tokens',0)>cap for r in grants) if cap else 0
    scheduler = rows(attempt/'scheduler.jsonl')
    admitted = [r for r in scheduler if isinstance(r.get('policy_active_requests_at_admit'), int)]
    ordinary = [r for r in admitted if r.get('policy_reason')=='within_budget']
    assert all(r['policy_active_tokens_at_admit']<=r['policy_budget_tokens'] for r in ordinary)
    assert all(r['policy_active_requests_at_admit']<=r['policy_k_at_admit'] for r in admitted)
    assert all(r['policy_active_requests_at_admit']==1 for r in admitted if r.get('policy_reason') in {'oversize_single','estimate_error_single'})
    cache = reviewed['cache']; requests=reviewed['request_rows']
    active_tokens = [r['policy_active_tokens_at_admit'] for r in ordinary]
    task_budget_peak = max((r['total_working_set_tokens'] for r in life if
                           isinstance(r.get('total_working_set_tokens'), int)), default=0)
    long_prompt=[r['prompt_n'] for r in requests if r['task_type']=='longqa' and str(r['step']).isdigit() and int(r['step'])>=2 and r.get('prompt_n') is not None]
    head = Counter(r['blocked_head_task_id'] for r in life if r['event']=='task_backfill')
    assert max(head.values(),default=0)<=2
    limits = [r for r in life if r['event']=='task_backfill_limit']
    return reviewed['run'], dict(correct=correct, completed=sum(r['status']=='completed' for r in ends.values()), long_timeout_rate=rate,
                short_p95_s=latency, short_entry_mean_s=fmean(begins[row['task_id']]['elapsed_s']-row['arrival_s'] for row in short),
                short_entry_p95_s=p95([begins[row['task_id']]['elapsed_s']-row['arrival_s'] for row in short]),
                goodput_per_min=60*correct/make, reductions=len(reductions), restores=len(restores),
                restores_over_budget=sum(r['total_working_set_tokens']>cap for r in restores),
                restore_peak_tokens=max((r['total_working_set_tokens'] for r in restores),default=0),
                grants_over_budget=grant_over, budget_denials=sum(r['event']=='task_admission_decision' and r.get('reason')=='budget' and r.get('allowed') is False for r in life),
                backfills=sum(head.values()), cap_hits=len(limits), capped_head_events=[{'outcome':ends[r['task_id']]['status'],
                'start_or_terminal_delay_s': (begins.get(r['task_id']) or ends[r['task_id']])['elapsed_s']-r['elapsed_s']} for r in limits],
                task_budget_peak_tokens=task_budget_peak, request_active_peak_tokens=max(active_tokens, default=0),
                request_admits=len(admitted), request_admit_reasons=dict(Counter(r.get('policy_reason') for r in admitted)),
                long_cache_reuse=cache['long_continuation_weighted_reuse'], long_prompt_tokens=sum(long_prompt), long_prompt_samples=len(long_prompt),
                cache_transfers=cache['cache_transfers'], k_changes=reviewed['policy']['k_changes'], warnings=reviewed['audit']['warnings'])


def matching_runtime(run):
    controls = dict(run['comparison'])
    controls['pins'] = {k:v for k,v in controls['pins'].items() if k!='project_commit'}
    actual = {k:v for k,v in run['runtime'].items() if k!='source_base_commit'}
    return controls, actual


def main():
    measurements={}; meta={}
    for arm,(root,profile) in ARMS.items():
        plan=read(root/'plan.json'); state=read(root/'matrix-state.json'); design=plan['design']
        assert plan['design_sha256']==state['design_sha256']==digest(design)
        selected=[j for j in design['jobs'] if j['mix']=='mixed' and (profile is None or j['profile']==profile)]
        assert len(selected)==6 and design['partition']=='development'
        for job in selected:
            key=(job['arrival_rate'], job['replicate']); item=state['jobs'][job['job_id']]
            assert item['state']=='completed'; attempt=(root/item['attempt']).resolve(); assert attempt.is_relative_to(root.resolve())
            run, result=reconcile(attempt); assert run['matrix_sha256']==plan['design_sha256']
            assert all(run[k]==v for k,v in job.items())
            measurements.setdefault(arm,{})[key]=result; meta.setdefault(key,{})[arm]=run
    paired_runtime_verified=True
    for pair in meta.values():
        assert len({pair[arm]['trace_sha256'] for arm in ARMS})==1
        strict, regular, elastic=(pair[x] for x in ('strict','standard','elastic-tool'))
        assert strict['parameters'] | {'backfill_window':2,'backfill_max_skips':2} == regular['parameters']
        assert regular['parameters'] | {'elastic_tool_reservation':True} == elastic['parameters']
        if not matching_runtime(strict)==matching_runtime(regular)==matching_runtime(elastic):
            paired_runtime_verified=False
    quality={}; paired=[]; order=('fifo','strict','standard','elastic-tool')
    fields=('correct','completed','long_timeout_rate','short_p95_s','short_entry_mean_s','short_entry_p95_s','goodput_per_min',
            'restores','reductions','restores_over_budget','backfills','cap_hits','budget_denials','grants_over_budget',
            'request_admits','long_cache_reuse','long_prompt_tokens','long_prompt_samples','k_changes')
    summary={}
    for rate in RATES:
        summary[rate]={}
        for arm in order:
            each=[measurements[arm][rate,rep] for rep in range(3)]
            summary[rate][arm]={k:fmean(r[k] for r in each if r[k] is not None) if any(r[k] is not None for r in each) else None for k in fields}
        fifo=summary[rate]['fifo']; quality[rate]={}
        for arm in order[1:]:
            obs=summary[rate][arm]
            quality[rate][arm]={'correct':obs['correct']>=fifo['correct'],
                'timeout':obs['long_timeout_rate']<=fifo['long_timeout_rate']+0.05+1e-12,
                'short_p95':obs['short_p95_s']<=1.10*fifo['short_p95_s']+1e-12}
        for i in range(3):
            key=rate,i; left=measurements['strict'][key]; middle=measurements['standard'][key]; right=measurements['elastic-tool'][key]
            for name,a,b in [('backfill',left,middle),('elastic',middle,right)]:
                paired.append({'rate':rate,'replicate':i,'contrast':name, **{k:b[k]-a[k] for k in fields if a[k] is not None and b[k] is not None}})
    result={'summary':summary,'gate':quality,'runtime_matched_across_arms':paired_runtime_verified,'paired_deltas':paired,
            'runs':{a:[{'rate':key[0],'replicate':key[1],**row} for key,row in m.items()] for a,m in measurements.items()}}
    OUTPUT.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({'summary':summary,'gate':quality,'runtime_matched_across_arms':paired_runtime_verified},indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('development', 'tuning', 'standard', 'elastic_tool', 'output'):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    ARMS = {'strict': (args.tuning, 'agentgate-b65536-r2'), 'standard': (args.standard, None),
            'elastic-tool': (args.elastic_tool, None), 'fifo': (args.development, 'fifo-k1')}
    OUTPUT = args.output
    main()
