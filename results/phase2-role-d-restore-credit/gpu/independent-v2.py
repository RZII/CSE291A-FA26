"""Independent reconciliation of the 18 synchronized development rounds."""
import argparse
from collections import Counter
from hashlib import sha256
import csv
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import fmean
import tarfile

from agent import tasks as task_source
from scripts.phase2_metrics import analyze_run
from scripts.phase2_plan import digest

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("CSE291_DATA_DIR", "data")).resolve()
ARM = {'fifo-k1': 'FIFO K1', 'agentgate-b65536-r2-elastic-original': '原弹性预留',
       'agentgate-b65536-r2-elastic-credit': 'Restore Credit'}
SUMMARY = ('correct', 'completed', 'long_timeout_rate', 'short_p95_s', 'short_entry_s', 'correct_per_min',
           'long_service_s', 'long_service_per_offered_task_s', 'long_queue_s', 'makespan_s')
PAIRED = ('long_service_s', 'long_service_per_offered_task_s', 'correct_per_min', 'short_p95_s', 'restores_over_budget', 'restore_peak_tokens',
          'logical_over_budget_s', 'correct')


def read(path):
    return json.loads(path.read_text())


def events(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream if line.strip()]


def average(values):
    chosen = [v for v in values if v is not None]
    return fmean(chosen) if chosen else None


def p95(values):
    ordered = sorted(values)
    if not ordered:
        return None
    position = .95 * (len(ordered) - 1)
    low = math.floor(position)
    return ordered[low] + (ordered[math.ceil(position)]-ordered[low]) * (position-low)


def compare_value(x, y):
    if x is None or y is None:
        assert x is y, (x, y)
    else:
        assert math.isclose(x, y, abs_tol=1e-7, rel_tol=1e-10), (x, y)


def examine(folder, job, plan):
    effective = read(folder/'effective.json')
    assert effective['matrix_sha256'] == plan['design_sha256']
    assert all(effective[k] == v for k,v in job.items())
    assert effective['comparison']['partition'] == 'development'
    assert effective['runtime']['runtime_verified']['shared_kv_context_tokens'] == 65536
    assert effective['runtime']['runtime_verified']['slots'] == 8
    audited = analyze_run(folder)
    assert audited['audit']['valid'], audited['audit']['errors']
    saved = read(folder/'summary.json')
    for key in ('tasks','throughput','policy'):
        assert audited[key] == saved[key], (folder,key)
    raw = events(folder/'task_events.jsonl')
    ends = {e['task_id']: e for e in raw if e['event']=='task_terminal'}
    starts = {e['task_id']: e for e in raw if e['event']=='task_start'}
    trace = plan['design']['traces'][job['trace']]
    assert set(ends) == {r['task_id'] for r in trace['tasks']}
    short = [e for e in ends.values() if e['task_type']!='longqa' and e['status']=='completed']
    long = [e for e in ends.values() if e['task_type']=='longqa']
    correct = sum(e['correct'] is True for e in ends.values())
    last_terminal = max(e['elapsed_s'] for e in ends.values())
    makespan = (audited['throughput']['common_cutoff_s'] or last_terminal) - min(e['arrival_s'] for e in ends.values())
    tail = p95([e['elapsed_s']-e['arrival_s'] for e in short])
    rate = sum(e['status']=='timeout' for e in long)/len(long)
    assert correct == audited['tasks']['all']['counts']['correct']
    compare_value(tail,audited['tasks']['short']['latency']['success']['end_to_end_s']['p95'])
    compare_value(rate,audited['tasks']['long']['rates']['timeout'])
    compare_value(correct/makespan,audited['throughput']['correct_per_s'])
    request = events(folder/'scheduler.jsonl')
    grants = [e for e in request if isinstance(e.get('policy_active_requests_at_admit'),int)]
    normal = [e for e in grants if e['policy_reason']=='within_budget']
    assert all(e['policy_active_requests_at_admit'] <= e['policy_k_at_admit'] for e in grants)
    assert all(e['policy_active_tokens_at_admit'] <= e['policy_budget_tokens']==58982 for e in normal)
    assert all(e['policy_active_requests_at_admit']==1 for e in grants if e['policy_reason'] in {'oversize_single','estimate_error_single'})
    long_requests = [e for e in request if e.get('task_type')=='longqa']
    long_model_s = [e['model_request_ms']/1000 for e in long_requests if e.get('model_request_ms') is not None]
    long_service_s = average(long_model_s)
    long_service_per_offered_task_s = sum(long_model_s)/len(long)
    long_queue_s = average([e['queue_ms']/1000 for e in long_requests if e.get('queue_ms') is not None])
    changes = [e for e in raw if e['event'] in {'working_set_update','task_admission_decision'} and isinstance(e.get('total_working_set_tokens'),int)]
    cap = job['parameters'].get('working_set_budget')
    overs = [e for e in changes if cap and e.get('reason')=='tool_wait:restore_estimate' and e['total_working_set_tokens']>cap]
    states = [e for e in changes if e['event']=='working_set_update' or e.get('allowed') is True]
    times = [(e['elapsed_s'],e['total_working_set_tokens']) for e in states] + [(last_terminal,0)]
    over_after_restore = sum(max(0,t1-t0) for (t0,v),(t1,_) in zip(times,times[1:]) if cap and v>cap)
    grants_over = sum(e.get('allowed') is True and e['total_working_set_tokens']>cap for e in changes) if cap else 0
    backs = Counter(e['blocked_head_task_id'] for e in raw if e['event']=='task_backfill')
    assert all(n<=2 for n in backs.values())
    limit = [e['task_id'] for e in raw if e['event']=='task_backfill_limit']
    peak_credit = audited['policy'].get('restore_credit_peak_tokens')
    if 'restore_credit_tokens' in job['parameters']:
        assert peak_credit is not None and peak_credit <= job['parameters']['restore_credit_tokens']
    return {'job_id':job['job_id'],'arm':job['profile'],'rate':job['arrival_rate'],'repeat':job['replicate'],
            'trace_sha256':trace['trace_sha256'],'makespan_s':makespan,'correct':correct,
            'completed':sum(e['status']=='completed' for e in ends.values()),'long_timeout_rate':rate,
            'short_p95_s':tail,'short_entry_s':average([starts[e['task_id']]['elapsed_s']-e['arrival_s'] for e in short]),
            'correct_per_min':60*correct/makespan,'long_service_s':long_service_s,'long_queue_s':long_queue_s,
            'long_requests':len(long_requests),'long_service_per_offered_task_s':long_service_per_offered_task_s,
            'restores_over_budget':len(overs),
            'restore_peak_tokens':max((e['total_working_set_tokens'] for e in changes if e.get('reason')=='tool_wait:restore_estimate'),default=0),
            'logical_over_budget_s':over_after_restore,'grants_over_budget':grants_over,
            'request_admits':len(grants),'request_reasons':dict(Counter(e['policy_reason'] for e in grants)),
            'backfills':sum(backs.values()),'cap_hits':len(limit),'capped_head_outcomes':[ends[t]['status'] for t in limit],
            'restore_credit_peak_tokens':peak_credit,'cache_reuse_long':audited['cache']['long_continuation_weighted_reuse'],
            'runtime':effective['runtime'],'audit_warnings':audited['audit']['warnings']}


def metric_fmt(v):
    return '—' if v is None else f'{v:.3f}'


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--check-first',action='store_true')
    args=cli.parse_args()
    plan_bytes=(ROOT/'plan.json').read_bytes()
    assert sha256(plan_bytes).hexdigest()=='776e2d334e66ab79343bee2effc9ae677856479baffad475ed9c204d094060d6'
    plan=json.loads(plan_bytes)
    assert digest(plan['design'])==plan['design_sha256'] and plan['design']['partition']=='development'
    dev_ref=plan['design']['split']['development']
    manifest=DATA.parent/'role_c'/'development.json'
    assert sha256(manifest.read_bytes()).hexdigest()==dev_ref['sha256']
    allowed={row['task_id']:row['task_type'] for row in read(manifest)['tasks']}
    for trace in plan['design']['traces'].values():
        assert all(allowed.get(row['task_id'])==row['task_type'] for row in trace['tasks'])

    task_source.DATA=DATA
    raw=ROOT/'rounds'; expanded=ROOT/'verified-rounds'; expanded.mkdir(exist_ok=True)
    measurements=[]
    for job in plan['design']['jobs']:
        archives = list(raw.glob(job['job_id']+'--attempt-*.tar.gz'))
        assert len(archives)==1, (job['job_id'],len(archives))
        archive,=archives
        with archive.open('rb') as stream:
            assert hashlib.file_digest(stream,'sha256').hexdigest()==archive.with_suffix('.gz.sha256').read_text().strip()
        with tarfile.open(archive) as stream:
            stream.extractall(expanded,filter='data')
        path=expanded/'runs'/job['job_id']/archive.name.split('--attempt-')[-1].removesuffix('.tar.gz')
        path=path.with_name('attempt-'+path.name)
        assert read(path/'status.json')['state']=='completed'
        measurements.append(examine(path,job,plan))
        if args.check_first:
            print(json.dumps(measurements[0],indent=2))
            return
    for row in measurements[1:]:
        assert row['runtime']==measurements[0]['runtime'], 'runtime changed across arms'
    by_rate={}; gates={}; paired=[]
    fifo,elastic,credit=ARM
    for rate in ('light','queued'):
        by_rate[rate]={arm:{key:average([r[key] for r in measurements if r['arm']==arm and r['rate']==rate])
                            for key in set(SUMMARY)|set(PAIRED)} for arm in ARM}
        base=by_rate[rate][fifo]; gates[rate]={}
        for arm in (elastic,credit):
            cell=by_rate[rate][arm]
            gates[rate][arm]={'correct':cell['correct']>=base['correct'],
                 'long_timeouts':cell['long_timeout_rate']<=base['long_timeout_rate']+.05+1e-12,
                 'short_p95':cell['short_p95_s'] is not None and base['short_p95_s'] is not None
                         and cell['short_p95_s']<=1.1*base['short_p95_s']+1e-12}
        for repeat in range(3):
            actual={r['arm']:r for r in measurements if r['rate']==rate and r['repeat']==repeat}
            assert set(actual)==set(ARM) and len({r['trace_sha256'] for r in actual.values()})==1
            for other in (fifo,elastic):
                paired.append({'rate':rate,'repeat':repeat,'comparison':f'{credit} minus {other}',
                    **{k:None if actual[credit][k] is None or actual[other][k] is None else actual[credit][k]-actual[other][k] for k in PAIRED}})
    for item in measurements:
        item.pop('runtime')
    beat_fifo = all(all(gates[r][credit].values()) and by_rate[r][credit]['correct_per_min']>=by_rate[r][fifo]['correct_per_min'] for r in by_rate)
    (ROOT/'independent-results.json').write_text(json.dumps({'by_rate':by_rate,'quality_gates':gates,'paired':paired,
                  'beat_fifo_on_gates_and_goodput':beat_fifo,'runs':measurements},indent=2)+'\n')
    with (ROOT/'paired.csv').open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(paired[0]),lineterminator='\n'); writer.writeheader(); writer.writerows(paired)
    report=['# Restore Credit · 18 轮正式开发集对照','',f'冻结设计 `{plan["design_sha256"]}`。18 轮独立重算已核对。','',
            '| 负载 | 组别 | 正确 / 20 | 正确/分钟 | 长题服务秒/请求 | 短题 p95 秒 | 长题超时率 | 原门槛 |',
            '| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |']
    for rate,arms in by_rate.items():
        for arm,v in arms.items():
            gate=gates[rate].get(arm)
            text='基准' if gate is None else ('通过' if all(gate.values()) else '未通过（'+','.join(k for k,x in gate.items() if not x)+'）')
            report.append('| '+' | '.join((rate,ARM[arm],*(metric_fmt(v[k]) for k in ('correct','correct_per_min','long_service_s','short_p95_s','long_timeout_rate')),text))+' |')
    report.extend(['','短题 p95 在每轮成功完成的短题上计算。正确吞吐以正确题数除以从首个计划到达到最后终态的时间。长题服务时间使用 scheduler 记录的模型请求耗时；每道长题的服务秒数按所有计划长题归一化。','',
            '下表为 Restore Credit 相对原弹性预留的配对均值差。每档负载使用三条完全匹配的轨迹。','',
            '| 负载 | 长题服务秒/请求 | 模型服务秒/计划长题 | 正确/分钟 | 短题 p95 秒 | 恢复超额次数/轮 | 逻辑超额秒/轮 |',
            '| --- | ---: | ---: | ---: | ---: | ---: | ---: |'])
    for rate in by_rate:
        diff=[r for r in paired if r['rate']==rate and r['comparison'].endswith(elastic)]
        report.append('| '+' | '.join([rate,*[metric_fmt(average([r[k] for r in diff])) for k in
          ('long_service_s','long_service_per_offered_task_s','correct_per_min','short_p95_s','restores_over_budget','logical_over_budget_s')]])+' |')
    report+=['',f'按两档全部原质量门槛并且正确吞吐至少持平的标准，Restore Credit **{"达到" if beat_fifo else "未超过"}同机 FIFO**。','']
    for arm in (elastic,credit):
        each=[r for r in measurements if r['arm']==arm]
        report.append(f'- {ARM[arm]}：恢复超额 {sum(r["restores_over_budget"] for r in each)} 次，恢复时工作集峰值 {max(r["restore_peak_tokens"] for r in each):,} tokens；超额新放行 {sum(r["grants_over_budget"] for r in each)} 次。')
    (ROOT/'findings.md').write_text('\n'.join(report)+'\n')
    print(f'18/18 independently reconciled. Findings: {ROOT / "findings.md"}')


if __name__=='__main__':
    main()
