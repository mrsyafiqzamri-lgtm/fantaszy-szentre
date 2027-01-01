"""GW19-only experimental public feed. No manager information is read or emitted.
Refresh from official inputs; atomically publish only complete, deadline-safe data.
The incumbent feed remains untouched. Subsequent GWs require explicit release review.
"""
import argparse, json, math, tempfile, os, gzip, hashlib
from pathlib import Path
from datetime import datetime, timezone
from capture_shadow import capture, stamp, download, FPL

MODEL='SZxP 4.0 GW19 Experimental'
CONTRACT='SZXP4_GW19_EXPERIMENTAL_V1'
KEEP='id web_name team team_code element_type now_cost status news news_added xp xp4 xp_first_half fixtures fixtures_first_half xmins start_probability role_start_probability availability_factor p_play p_60 ceiling_gw1 floor_gw1 p_haul_10 p_blank_le_2 p_negative captain_eligible captain_sentre captain_score lineup_score risk_score minutes_security_score confidence fixture_quality_score role_set_pieces_score p_play_by_gw p60_by_gw xmins_by_gw start_probability_by_gw availability_by_gw sentre_score sentre_label rates availability_evidence'.split()
def compact(v):
    if isinstance(v,float):
        if not math.isfinite(v): raise ValueError('nonfinite')
        return round(v,5)
    if isinstance(v,list):return [compact(x) for x in v]
    if isinstance(v,dict):return {k:compact(x) for k,x in v.items()}
    return v

def publish(root, output):
    raw=json.loads((root/'candidate_feed.json').read_text()); boot=json.loads((root/'bootstrap-static.json').read_text()); fixtures=json.loads((root/'fixtures.json').read_text());
    if raw['snapshot_for_gw']!=19 or raw['next_event_ids']!=list(range(19,27)): raise ValueError('GW19-only release')
    if stamp(raw['generated_at_utc'])>=stamp(raw['deadline_time']):raise ValueError('post-deadline capture')
    by={p['id']:p for p in boot['elements']}; rows=[]
    for p in raw['players']:
        e=by[p['id']]; q={k:p[k] for k in KEEP if k in p}; q['model_version']=MODEL; q['chance_of_playing_next_round']=e.get('chance_of_playing_next_round');
        q['price_change_percent']=e.get('price_change_percent');q['price_change_projections']=e.get('price_change_projections')
        q['intel4']=p.get('intel4') or None
        if len(q['xp_first_half'])!=8 or not 0<=q['p_60']<=q['p_play']<=1: raise ValueError('invalid player')
        rows.append(compact(q))
    if len(rows)!=len(by) or set(by)!=set(p['id'] for p in rows):raise ValueError('roster mismatch')
    actual={(f['team_h'],f['team_a']) for f in fixtures if f.get('event')==19}; predicted={(m['home'],m['away']) for m in raw['matches'] if m['horizon']==0}
    if actual!=predicted:raise ValueError('fixture mismatch')
    doc={k:raw[k] for k in ('generated_at_utc','snapshot_at_utc','snapshot_for_gw','deadline_time','input_as_of_utc','published_gw','next_event_ids','source_snapshot_sha256')}
    doc.update(model_version=MODEL,mode='EXPERIMENTAL_LIVE',projection_contract=CONTRACT,source_health={'official_fpl':'captured','external_lineup_news':'partial reviewed club reports; not confirmed lineups','cross_competition_load':'not verified','prospective_accuracy':'pending GW19 completion'},players=rows,matches=compact(raw['matches']))
    output.parent.mkdir(parents=True,exist_ok=True); tmp=output.with_suffix('.tmp');raw_json=json.dumps(doc,separators=(',',':'),allow_nan=False).encode();tmp.write_bytes(gzip.compress(raw_json,mtime=0) if output.suffix=='.gz' else raw_json);os.replace(tmp,output)
    print('SZXP4_EXPERIMENTAL_FEED',len(rows),doc['generated_at_utc'],output.stat().st_size)

def baseline_path(output):return output.parent/'predictions-4.0'/'gw19-incumbent-pair.json'
def paired_baseline(root,output):
    source=(root/'incumbent_original.json').read_bytes();inc=json.loads(source)
    raw=output.read_bytes();feed=json.loads(gzip.decompress(raw) if output.suffix=='.gz' else raw)
    if hashlib.sha256(source).hexdigest()!=feed['source_snapshot_sha256']:raise ValueError('incumbent hash mismatch')
    pair={'gameweek':19,'candidate_feed_sha256':hashlib.sha256(raw).hexdigest(),'incumbent_sha256':feed['source_snapshot_sha256'],'generated_at_utc':inc['generated_at_utc'],'rows':[{'id':p['id'],'xp':p['xp'][0]} for p in inc['players'] if p.get('xp')]}
    p=baseline_path(output);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_suffix('.tmp');tmp.write_text(json.dumps(pair,separators=(',',':'),allow_nan=False));os.replace(tmp,p)

def score_final(output,boot):
    event=next(e for e in boot['events'] if e['id']==19)
    if not event.get('finished') or not event.get('data_checked'): print('GW19 not finalized, prospective score pending');return
    p=baseline_path(output);report_path=output.parent/'accuracy-4.0-gw19.json'
    if report_path.exists():print('GW19 prospective score already published');return
    if not p.exists() or not output.exists():raise ValueError('paired pre-deadline forecast absent')
    pair=json.loads(p.read_text());raw=output.read_bytes();f=json.loads(gzip.decompress(raw) if output.suffix=='.gz' else raw)
    if pair['candidate_feed_sha256']!=hashlib.sha256(raw).hexdigest() or f['source_snapshot_sha256']!=pair['incumbent_sha256'] or stamp(f['generated_at_utc'])>=stamp(f['deadline_time']) or stamp(pair['generated_at_utc'])>=stamp(f['deadline_time']):raise ValueError('pre-deadline pair mismatch')
    live,actual_raw=download(FPL+'/event/19/live/');actual={p['id']:p['stats'] for p in live['elements']};old={p['id']:p['xp'] for p in pair['rows']};new={p['id']:p for p in f['players']};ids=sorted(set(actual)&set(old)&set(new))
    if not ids:raise ValueError('empty player intersection')
    def avg(xs):return sum(xs)/len(xs)
    def metrics(group):
        return {'n':len(group),'incumbent_mae':avg([abs(old[i]-actual[i]['total_points']) for i in group]),'candidate_mae':avg([abs(new[i]['xp'][0]-actual[i]['total_points']) for i in group]),'incumbent_bias':avg([old[i]-actual[i]['total_points'] for i in group]),'candidate_bias':avg([new[i]['xp'][0]-actual[i]['total_points'] for i in group])}
    top=sorted(ids,key=lambda i:(-old[i],i))[:100];report={'mode':'PROSPECTIVE_FINALIZED','gameweek':19,'forecast_at_utc':f['generated_at_utc'],'deadline_time':f['deadline_time'],'candidate_feed_sha256':pair['candidate_feed_sha256'],'official_live_sha256':hashlib.sha256(actual_raw).hexdigest(),'all_common':metrics(ids),'incumbent_top100_common':metrics(top),'coverage':{'candidate':len(new),'incumbent':len(old),'official':len(actual),'intersection':len(ids)},'appearance_brier':avg([(new[i]['p_play']-(actual[i]['minutes']>0))**2 for i in ids]),'haul10_brier':avg([(new[i]['p_haul_10']-(actual[i]['total_points']>=10))**2 for i in ids]),'note':'One finalized GW is not sufficient to establish superiority. Only paired public player forecasts; no manager data.'}
    tmp=report_path.with_suffix('.tmp');tmp.write_text(json.dumps(report,separators=(',',':'),allow_nan=False));os.replace(tmp,report_path);print('GW19 prospective score published',len(ids))

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--seed',type=Path);ap.add_argument('--output',type=Path,default=Path('data/szxp-4.0-gw19.json.gz'));ap.add_argument('--local-data',type=Path,default=Path('data'));a=ap.parse_args()
    if a.seed:publish(a.seed,a.output);paired_baseline(a.seed,a.output)
    else:
        boot=json.loads((a.local_data/'bootstrap-static.json').read_text()); nexts=[e for e in boot['events'] if e.get('is_next')];
        if len(nexts)!=1 or nexts[0]['id']!=19 or datetime.now(timezone.utc)>=stamp(nexts[0]['deadline_time']):score_final(a.output,boot);raise SystemExit(0)
        with tempfile.TemporaryDirectory() as t:
            root=Path(t)/'capture';capture(root,enhanced=True,local_data=a.local_data);publish(root,a.output);paired_baseline(root,a.output)
