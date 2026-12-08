"""Inspect completed development archives without loading task payloads."""
import argparse
import bisect
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def read(path):
    return json.loads(path.read_text())


def rows(path):
    with path.open() as lines:
        return [json.loads(line) for line in lines]


def distribution(values):
    return {"n": len(values), "min": min(values), "median": median(values), "max": max(values)} if values else {"n": 0}


def snapshot(series, stamps, timestamp):
    index = bisect.bisect_right(stamps, timestamp) - 1
    return series[index] if index >= 0 and timestamp - stamps[index] <= 1 else {}


def analyze(root):
    counts = Counter()
    pressure = defaultdict(Counter)
    denied_values = defaultdict(list)
    type_values = defaultdict(lambda: defaultdict(list))
    tails = []
    limit_holds = []
    state = read(root / 'matrix-state.json')
    for name, job in state["jobs"].items():
        if job['state'] != 'completed':
            continue
        folder = root / job['attempt']
        summary = read(folder / 'summary.json')
        if not summary['audit']['valid']:
            raise ValueError(f'invalid archived audit: {name}')
        counts['runs'] += 1
        if summary['run']['group'] != 'agentgate':
            continue
        counts['gate_runs'] += 1
        category = 'queued' if summary['run']['arrival_rate'] == 'queued' else 'light'
        if 'b65536-r2' in name:
            category += '-reference'
        budget = summary['run']['parameters']['working_set_budget']
        mem = sorted(rows(folder/'memory.jsonl'), key=lambda value: value['ts'])
        gpu = sorted(rows(folder/'gpu.jsonl'), key=lambda value: value['ts'])
        mt = [x['ts'] for x in mem]
        gt = [x['ts'] for x in gpu]
        scheduler = rows(folder/'scheduler.jsonl')
        rq_budget = next(r['policy_budget_tokens'] for r in scheduler if r.get('policy_budget_tokens') is not None)
        intervals = [(r['model_started_unix_s'], r['model_started_unix_s']+r['model_request_ms']/1000,
                      r['policy_reservation_tokens']) for r in scheduler
                     if all(r.get(k) is not None for k in ('model_started_unix_s','model_request_ms','policy_reservation_tokens'))]
        active, fallback, waiting_tool = {}, set(), {}
        task_max, observed_max, request_max = {}, {}, {}
        initial, kind, start, backfilled, limited = {}, {}, {}, set(), {}
        prepared, retained = {}, {}
        task_rows = {t['task_id']: t for t in summary['task_rows']}
        for r in summary['request_rows']:
            t = r['task_id']
            if r['input_tokens'] is not None and r['predicted_n'] is not None:
                observed_max[t] = max(observed_max.get(t, 0), r['input_tokens'] + r['predicted_n'])
            if r['request_reservation_tokens'] is not None:
                request_max[t] = max(request_max.get(t, 0), r['request_reservation_tokens'])
        events = rows(folder/'task_events.jsonl') + [e for e in rows(folder/'events.jsonl')
                                                     if e['event'] in ('tool_start','tool_end','request_prepared','request_end')]
        for e in sorted(events, key=lambda x: x['ts']):
            ev, t = e['event'], e.get('task_id')
            if ev == 'task_start':
                start[t] = e['ts']
            if ev == 'task_backfill':
                backfilled.add(t)
            if ev == 'task_backfill_limit':
                limited[t] = e['ts']
            if ev == 'request_prepared':
                prepared[t] = (e['request_id'], e['input_tokens'])
                retained.pop(t, None)
            if ev == 'request_end' and t in prepared:
                request_id, tokens = prepared[t]
                if request_id == e['request_id'] and type(tokens) is int and type(e.get('predicted_n')) is int:
                    retained[t] = tokens + e['predicted_n']
            if ev == 'tool_start':
                waiting_tool[t] = (e['ts'], active.get(t), t in fallback)
            if ev == 'tool_end' and t in waiting_tool:
                began, estimate, used_fallback = waiting_tool.pop(t)
                if estimate is not None:
                    vals = type_values[kind[t]]
                    vals['tool_wait_reservation'].append(estimate)
                    vals['tool_wait_s'].append(e['ts']-began)
                    if used_fallback:
                        vals['fallback_tool_wait_s'].append(e['ts']-began)
            if ev == 'task_admission_decision':
                kind[t] = e['task_type']
                estimate = e['working_set_tokens']
                if e['allowed']:
                    active[t] = task_max[t] = initial[t] = estimate
                    continue
                if e['reason'] != 'budget':
                    continue
                p = pressure[category]
                p['denial_attempts'] += 1
                denied_values[category+':task_reserved'].append(e['total_working_set_tokens'])
                demand = e['total_working_set_tokens'] + estimate
                model_reserved = sum(value for a, b, value in intervals if a <= e['ts'] < b)
                p['no_inflight_model_interval'] += model_reserved == 0
                p['request_residual_can_fit_gate_offer_proxy'] += rq_budget - model_reserved >= estimate
                denied_values[category+':model_reservations_proxy'].append(model_reserved)
                p['fallback_active'] += bool(fallback)
                p['remove_full_fallback_growth_would_fit'] += bool(fallback) and demand - 32768*len(fallback) <= budget
                p['tool_wait_active'] += bool(waiting_tool)
                tool_savings = sum(max(0,active[a]-retained[a]) for a in waiting_tool if a in active and a in retained)
                p['drop_only_unrealized_tool_growth_would_fit'] += tool_savings > 0 and demand - tool_savings <= budget
                p['remove_all_tool_phase_reservation_would_fit'] += bool(waiting_tool) and demand - sum(active.get(a,0) for a in waiting_tool) <= budget
                m = snapshot(mem, mt, e['ts'])
                if m.get('active_slot_tokens') is not None and m.get('idle_slot_tokens') is not None:
                    p['coarse_slot_samples'] += 1
                    for key in ('active_slot_tokens','idle_slot_tokens'):
                        denied_values[category+':'+key].append(m[key])
                g = snapshot(gpu, gt, e['ts'])
                if g.get('gpu_mem_total_mb') is not None and g.get('gpu_mem_used_mb') is not None:
                    denied_values[category+':gpu_spare_mib'].append(g['gpu_mem_total_mb']-g['gpu_mem_used_mb'])
            if ev == 'working_set_update':
                if e['source'] == 'task_terminal':
                    active.pop(t, None)
                    fallback.discard(t)
                elif e['source'] == 'request_prepared':
                    counts['prepared'] += 1
                    tokens = e['working_set_tokens']
                    active[t] = tokens
                    task_max[t] = max(task_max[t], tokens)
                    if e['reason'] == 'request_prepared:conservative_fallback':
                        fallback.add(t)
                        counts['prepared_fallback'] += 1
                    else:
                        fallback.discard(t)
        for t, peak in task_max.items():
            if t in observed_max and t in request_max:
                vals = type_values[kind[t]]
                vals['initial_estimate'].append(initial[t])
                vals['gate_peak'].append(peak)
                vals['prompt_plus_decode_peak'].append(observed_max[t])
                vals['request_reservation_peak'].append(request_max[t])
                vals['gate_minus_observed'].append(peak-observed_max[t])
                vals['initial_minus_observed'].append(initial[t]-observed_max[t])
        for t, ts in limited.items():
            limit_holds.append({"job":name, "task":t, "type":kind[t], "until_start_s":start[t]-ts})
        if backfilled:
            for t, row in task_rows.items():
                if row['task_type'] != 'longqa' and row['status'] == 'completed':
                    tails.append({k: row[k] for k in ('task_id','task_type','end_to_end_s','admission_wait_s','request_queue_s','model_service_s')} |
                                 {'job':name, 'backfilled':t in backfilled,
                                  'after_limit_until_start_s':sum(max(0,min(start[t],start[head])-max(ts,events[0]['ts']+row['arrived_s'])) for head,ts in limited.items())})
    return {"counts":counts,"pressure":pressure,"denied":{k:distribution(v) for k,v in denied_values.items()},
            "types":{k:{name:distribution(v) for name,v in vals.items()} for k,vals in type_values.items()},
            "longest_short":sorted(tails, key=lambda r:r['end_to_end_s'], reverse=True)[:6], "limit_holds":limit_holds}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for label in ("baseline", "adaptive", "strict_k1", "backfill_k1"):
        cli.add_argument(label, type=Path, help="archived matrix result directory")
    args = cli.parse_args()
    result = {label: analyze(path) for label, path in vars(args).items()}
    expected = {"baseline": 54, "adaptive": 36, "strict_k1": 6, "backfill_k1": 6}
    if {label: data["counts"]["runs"] for label, data in result.items()} != expected:
        cli.error("expected development archives with 54, 36, 6, and 6 completed runs")
    print(json.dumps(result, indent=2))
