"""Timestamped, private and deadline-safe prospective challenger capture.
The incumbent remains unchanged. Never overwrite a captured run. 
"""
import argparse, concurrent.futures as cf, hashlib, json, time
from datetime import datetime,timezone
from pathlib import Path
import urllib.request
from forecast import Archive, forecast, stamp, clamp, num

FPL="https://fantasy.premierleague.com/api"
PUBLIC="https://raw.githubusercontent.com/mrsyafiqzamri-lgtm/fantaszy-szentre/main/data"
def utc(): return datetime.now(timezone.utc)
def sha(raw): return hashlib.sha256(raw).hexdigest()
def dump(p,obj):
    p.parent.mkdir(parents=True,exist_ok=True)
    with p.open('x') as f: json.dump(obj,f,allow_nan=False,separators=(',',':'))
def download(url):
    for attempt in range(3):
        try:
            req=urllib.request.Request(url,headers={'User-Agent':'FantaszySzentreShadow/4.0','Accept':'application/json'})
            with urllib.request.urlopen(req,timeout=35) as r:
                data=r.read()
            obj=json.loads(data)
            return obj,data
        except Exception:
            if attempt==2: raise
            time.sleep(2**attempt)
def save_input(root,relative,url,meta):
    payload,raw=download(url)
    p=root/relative;p.parent.mkdir(parents=True,exist_ok=True)
    with p.open('xb') as f: f.write(raw)
    meta[relative]={'url':url,'sha256':sha(raw),'received_at_utc':utc().isoformat()}
    return payload
def official_availability(element,old):
    status=str(element.get('status') or '').lower()
    chance=element.get('chance_of_playing_next_round')
    if status in ('u','n'): return 0.,'official_unavailable'
    if chance is not None: return clamp(num(chance)/100,0,1),'official_chance'
    if status=='a': return 1.,'official_available_not_lineup_confirmation'
    if status in ('i','s'): return 0.,'official_unavailable_no_percentage'
    return min(.5,clamp(num(old.get('availability_factor',.5)),0,1)),'uncertain_no_percentage'
def future_labels(team,fixtures,events,short):
    out=[]
    for gw in events:
        ls=[]
        for f in fixtures:
            if f.get('event')!=gw: continue
            if f['team_h']==team: ls.append('H '+short[f['team_a']])
            elif f['team_a']==team: ls.append('A '+short[f['team_h']])
        out.append(' + '.join(ls) or 'BLANK')
    return out
def official_role(el,old):
    avail,source=official_availability(el,old)
    prev=clamp(num(old.get('availability_factor',0)),0,1)
    # Prefer the old conditional role estimate, separate from old availability.
    role=old.get('role_start_probability')
    if role is None:
        role=num(old.get('start_probability'))/prev if prev else None
    if role is None:
        # New IDs: conservative estimate using current official starts and
        # appearances. Explicitly labeled, not fabricated lineup evidence.
        apps=max(1,num(el.get('minutes'))/90)
        role=clamp((num(el.get('starts'))+1)/(max(apps,num(el.get('starts')))+4),.08,.8)
    role=clamp(num(role),0,1)
    return avail,role,source
def enrich(incumbent,boot,fixtures,gw,now,deadline):
    old={int(p['id']):p for p in incumbent['players']}
    short={int(t['id']):t['short_name'] for t in boot['teams']}
    future=[int(e['id']) for e in boot['events'] if int(e['id'])>=gw][:8]
    rows=[]
    for e in boot['elements']:
        pid=int(e['id']);p=old.get(pid,{})
        avail,role,source=official_role(e,p)
        pos=int(e['element_type'])
        # Rates for unmatched player IDs come from official per-90 fields,
        # with conservative prior for no recorded minutes. No invented news.
        minutes=num(e.get('minutes'))
        def per90(key,prior):
            v=e.get(key)
            return (num(v)*minutes+prior*360)/(minutes+360) if v is not None and minutes>0 else prior
        rates=p.get('rates') or {'xg90':per90('expected_goals_per_90',{1:.005,2:.055,3:.205,4:.33}[pos]),
            'xa90':per90('expected_assists_per_90',{1:.01,2:.06,3:.165,4:.135}[pos]),
            'bonus90':per90('bonus_per_90',.2),'saves90':per90('saves_per_90',3) if pos==1 else 0,
            'dc90':per90('defensive_contribution_per_90',0)}
        labels=future_labels(int(e['team']),fixtures,future,short)
        rows.append({**p,'id':pid,'web_name':e['web_name'],'team':int(e['team']),'element_type':pos,
            'status':e.get('status'),'news':e.get('news'),'now_cost':e['now_cost'],
            'availability_factor':avail,'role_start_probability':role,'start_probability':avail*role,
            'fixtures':labels,'rates':rates,'official_availability_source':source,
            'official_news_added':e.get('news_added'),'baseline_player_present':pid in old})
    if len({p['id'] for p in rows})!=len(rows): raise ValueError('duplicate official ID')
    return {**incumbent,'snapshot_for_gw':gw,'snapshot_at_utc':now.isoformat(),'deadline_time':deadline.isoformat(),
        'next_event_ids':future,'published_gw':gw-1,'players':rows}
def to_feed(candidate,inputs,boot,fixtures):
    b={int(p['id']):p for p in inputs['players']};by_team={int(t['id']):t['short_name'] for t in boot['teams']}
    matches={(m['horizon'],m['home'],m['away']):m for m in candidate['matches']}
    players=[]
    for c in candidate['players']:
        p=b[c['id']]; dist=c['distribution']
        xp=c['xp'];xp4=sum(xp[:4]);play=c['p_play'];p60=c['p_60'];score=xp[0]
        # Linear point-scale scores preserve ordering AND additive lineup
        # comparison; old arbitrary double-counted weights are not reused.
        # Scale 10 points per expected point, do not clamp away DGW upside.
        # For display Player Szentre is bounded percentile, set separately.
        r=c['rates']
        players.append({'id':c['id'],'web_name':c['name'],'team':c['team'],'team_code':by_team[c['team']],
            'element_type':c['position'],'now_cost':p['now_cost'],'status':p['status'],'news':p['news'],
            'model_version':candidate['model_version'],'xp':xp[:4], 'xp4':xp4,'xp_first_half':xp,
            'fixtures':c['fixture_labels'][:4],'fixtures_first_half':c['fixture_labels'],'xmins':c['xmins'],
            'start_probability':c['start_probability'],'role_start_probability':p['role_start_probability'],
            'availability_factor':p['availability_factor'],'p_play':play,'p_60':p60,
            'ceiling_gw1':dist['ceiling_p90'],'floor_gw1':dist['floor_p10'],'p_haul_10':dist['p_haul_10'],
            'p_blank_le_2':dist['p_blank_le_2'],'p_negative':dist['p_negative'],
            'captain_eligible':play>=.65 and score>0 and p['status'] not in ('u','n'),
            'captain_sentre':10*score,'captain_score':10*score,'lineup_score':10*score,
            'risk_score':100*play,'minutes_security_score':100*p60,'confidence':'High' if play>=.9 and not p.get('intel4',{}).get('rotation_watch') else 'Medium' if play>=.65 else 'Low',
             'fixture_quality_score':50,'role_set_pieces_score':0,
            'p_play_by_gw':[m['p_play'] for m in c['horizon_meta']], 'p60_by_gw':[m['p_60'] for m in c['horizon_meta']],
            'xmins_by_gw':[m['xmins'] for m in c['horizon_meta']], 'start_probability_by_gw':[m['start_probability'] for m in c['horizon_meta']],
            'intel4':p.get('intel4'), 'availability_by_gw':p.get('availability_by_gw'),'rates':{'xg90':r['goals90'],'xa90':r['assists90'],'dc90':r['defensive90'],'saves90':r['saves90'],
                'bonus90':sum(i*x for i,x in enumerate(r['bonus_while_playing']))},
            'availability_evidence':p['official_availability_source'],'news_added':p['official_news_added'],
            'source_lineup_status':'unverified_external_news','baseline_player_present':p['baseline_player_present'],
            'decision_notes':['Fixture quality and set pieces are not separately scored in this research adapter.']})
    ranks=sorted(set(p['xp4'] for p in players))
    # percentile is a display ranking, not a predictive input.
    import bisect
    for p in players:
        p['sentre_score']=round(100*bisect.bisect_right(ranks,p['xp4'])/max(1,len(ranks)),2) if p['xp4']>0 else 0.
        p['sentre_label']='HIGH_XP4' if p['sentre_score']>=90 else 'PROJECTED_XP4'
    return {'model_version':candidate['model_version'],'mode':'SHADOW_ONLY','generated_at_utc':candidate['snapshot_at_utc'],
        'snapshot_at_utc':candidate['snapshot_at_utc'],'snapshot_for_gw':candidate['snapshot_for_gw'],
        'deadline_time':candidate['deadline_time'],'input_as_of_utc':candidate['input_as_of_utc'],
        'published_gw':inputs['published_gw'],'next_event_ids':inputs['next_event_ids'],
        'players':players,'matches':candidate['matches'],'source_snapshot_sha256':candidate['source_snapshot_sha256'],
        'projection_contract':'SZXP4_SHADOW_V1','source_health':{'official_fpl':'captured','external_lineup_news':'unverified','cross_competition_load':'unverified'}}
def capture(root,enhanced=False,local_data=None):
    root.mkdir(parents=True,exist_ok=False);meta={}
    def source(relative,url):
        if local_data is None: return save_input(root,relative,url,meta)
        source_name='szxp-3.0.json' if relative=='incumbent_original.json' else relative
        raw=(local_data/source_name).read_bytes();p=root/relative;p.write_bytes(raw)
        meta[relative]={'url':url,'sha256':sha(raw),'received_at_utc':utc().isoformat(),'origin':'current workflow local output'}
        return json.loads(raw)
    boot=source('bootstrap-static.json',FPL+'/bootstrap-static/')
    nxt=[e for e in boot['events'] if e.get('is_next')]
    if len(nxt)!=1: raise ValueError('unique next GW required')
    gw=int(nxt[0]['id']);deadline=stamp(nxt[0]['deadline_time'])
    if utc()>=deadline: raise ValueError('deadline passed')
    fixtures=source('fixtures.json',FPL+'/fixtures/')
    incumbent=source('incumbent_original.json',PUBLIC+'/szxp-3.0.json')
    source_time=stamp(incumbent['generated_at_utc'])
    if incumbent['next_event_ids'][0]!=gw or source_time>=deadline: raise ValueError('incumbent GW/time mismatch')
    max_age=45 if (deadline-utc()).total_seconds()<3600 else 180
    if (utc()-source_time).total_seconds()/60>max_age or source_time>utc(): raise ValueError('stale or future incumbent')
    finals=[int(e['id']) for e in boot['events'] if e['id']<gw and e.get('finished') and e.get('data_checked')]
    if finals!=list(range(1,gw)): raise ValueError('prior gameweeks incomplete; explicit shadow block')
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda g:save_input(root,f'live/gw{g}.json',FPL+f'/event/{g}/live/',meta),finals))
    now=utc()
    if now>=deadline:raise ValueError('input capture crossed deadline')
    adjusted=enrich(incumbent,boot,fixtures,gw,now,deadline)
    if enhanced:
        from intelligence4 import apply_intelligence,CLUB_NOTES_GW19
        # Archive can read finalized live data before a target snapshot exists.
        adjusted=apply_intelligence(adjusted,Archive(root),gw,now)
        if gw==CLUB_NOTES_GW19['target_gw']:
            dump(root/'reviewed_club_sources.json',CLUB_NOTES_GW19)
            meta['reviewed_club_sources.json']={'sha256':sha((root/'reviewed_club_sources.json').read_bytes()),'received_at_utc':now.isoformat(),'origin':'reviewed public club reports; summary only'}
    dump(root/f'snapshots/gw{gw}.json',adjusted)
    candidate=forecast(Archive(root),gw,distribution=True,horizons=len(adjusted['next_event_ids']))
    if utc()>=deadline: raise ValueError('model run crossed deadline')
    candidate['policy']='prospective shadow; immutable official FPL and incumbent input snapshot'
    if enhanced:candidate['model_version']='SZxP 4.0 GW19 RC2' 
    candidate['input_as_of_utc']=now.isoformat()
    candidate['snapshot_at_utc']=utc().isoformat()
    candidate['source_snapshot_sha256']=meta['incumbent_original.json']['sha256']
    dump(root/'candidate.json',candidate)
    feed=to_feed(candidate,adjusted,boot,fixtures);dump(root/'candidate_feed.json',feed)
    # Exact original incumbent player universe for fair scorer; any ID
    # mismatch is reported rather than silently filling missing projections.
    baseline={**incumbent,'snapshot_for_gw':gw,'snapshot_at_utc':source_time.isoformat(),'deadline_time':deadline.isoformat()}
    dump(root/'incumbent.json',baseline)
    dump(root/'manifest.json',{'status':'CAPTURED_SHADOW_ONLY','gameweek':gw,'deadline_time':deadline.isoformat(),
        'captured_at_utc':candidate['snapshot_at_utc'],'source_files':meta,'candidate_sha256':sha((root/'candidate.json').read_bytes()),
        'candidate_feed_sha256':sha((root/'candidate_feed.json').read_bytes()),'incumbent_sha256':sha((root/'incumbent.json').read_bytes()),
        'adjusted_input_sha256':sha((root/f'snapshots/gw{gw}.json').read_bytes()),
        'candidate_count':len(candidate['players']),'incumbent_count':len(incumbent['players']),
        'external_lineup_news':'unverified','cross_competition_workload':'unverified'})
    print('CAPTURED_SHADOW_ONLY',gw,len(candidate['players']),candidate['snapshot_at_utc'])
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('output',type=Path);ap.add_argument('--enhanced',action='store_true');a=ap.parse_args();capture(a.output,a.enhanced)
