"""Official-source GW availability, workload, fixture and role intelligence.
No press report is treated as a confirmed starting XI. No cross-competition
minutes are invented. Recovery scenarios are provisional, not fitted odds.
"""
import re, math
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from forecast import stamp, clamp, decay, shrunk

CLUB_NOTES_GW19={
  'target_gw':19,
  'sources':[
    {'url':'https://www.leedsunited.com/en/news/late-calls-to-be-made-admits-daniel-farke-ahead-of-everton-clash','published_date':'2026-12-30','type':'club_press_conference','notes':[
      {'ids':[329,331,335,336,339],'kind':'late_decision','summary':'Manager flagged fitness, recovery or recent workload; lineup remains uncertain.'},
      {'ids':[335],'kind':'minutes_managed','summary':'Manager explicitly expects managed minutes over the next two weeks.'},
      {'ids':[337],'kind':'unavailable','summary':'Still recovering; unavailable.'}]},
    {'url':'https://www.brightonandhovealbion.com/media-article/every-word-from-fabian-hurzelers-pre-manchester-united-press-conference','published_date':'2026-12-31','type':'club_press_conference','notes':[
      {'ids':[114],'kind':'available','summary':'Manager confirms availability, not a start.'},
      {'ids':[116],'kind':'unavailable','summary':'Still sidelined; possible return in first half of January.'},
      {'ids':[121],'kind':'unavailable','summary':'Training, but manager expects longer than two weeks before returning to squad.'}]},
    {'url':'https://www.brentfordfc.com/en/news/first-team-confirmed-coventry-city-v-brentford-premier-league-team-news-caoimhin-kelleher-kevin-schade','published_date':'2026-12-30','type':'prior_match_lineup','notes':[
      {'ids':[82],'kind':'prior_start','summary':'Returned to starting goalkeeper role in GW18; not a GW19 lineup confirmation.'},
      {'ids':[83,661],'kind':'goalkeeper_competition','summary':'Alternative goalkeepers; prior-match evidence does not confirm GW19.'}]},
    {'url':'https://www.premierleague.com/en/news/4814465/scout-selection-best-fantasy-team-for-gameweek-19','published_date':'2026-12-31','type':'editorial_analysis','notes':[
      {'ids':[],'kind':'editorial_benchmark','summary':'Official Scout prefers Haaland captain; independent editorial benchmark, not a line-up or calibrated probability.'}]}
  ]
}

MONTH={m:i for i,m in enumerate(['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'],1)}
def return_date(news,now):
    m=re.search(r'(?:Expected back|Suspended until)\s+(\d{1,2})\s+([A-Za-z]{3})\b',news or '',re.I)
    if not m:return None
    try:
        d=now.replace(month=MONTH[m.group(2).title()],day=int(m.group(1)),hour=0,minute=0,second=0,microsecond=0)
        if d<now-timedelta(days=180):d=d.replace(year=d.year+1)
        if d>now+timedelta(days=180):d=d.replace(year=d.year-1)
        return d
    except (ValueError,KeyError):return None

def horizon_availability(p, fixtures, events, now):
    status=p.get('status');a=float(p['availability_factor'])
    date=return_date(p.get('news'),now)
    values=[a];basis=['official_current_round']
    for gw in events[1:]:
        kicks=[stamp(f['kickoff_time']) for f in fixtures if f.get('event')==gw and p['team'] in (f['team_h'],f['team_a']) and f.get('kickoff_time')]
        kick=min(kicks) if kicks else None
        if not kick:
            values.append(a);basis.append('no_dated_fixture');continue
        if status in ('s','n') and date and kick>=date and (status=='s' or 'parent club' in (p.get('news') or '').lower()):
            values.append(1.0);basis.append('dated_eligibility_restored')
        elif status=='i' and date and kick>=date:
            # Explicit uncertainty after an expected return date, not a
            # statement that a player has recovered.
            days=(kick-date).total_seconds()/86400
            values.append(max(a,.5 if days<7 else .75 if days<14 else .9));basis.append('provisional_dated_recovery_scenario')
        elif status=='d':
            # No automatic recovery for an unspecified doubtful flag.
            values.append(a);basis.append('unresolved_doubt_carried_forward')
        else:values.append(a);basis.append('official_state_carried_forward')
    return values,basis,date.isoformat() if date else None

def apply_intelligence(adjusted,archive,gw,now):
    events=adjusted['next_event_ids'];fs=archive.fixtures
    _,hist,_,_=archive.past(gw,now)
    notes=defaultdict(list)
    if gw==CLUB_NOTES_GW19['target_gw']:
        for source in CLUB_NOTES_GW19['sources']:
            for note in source['notes']:
                for pid in note['ids']:notes[pid].append({**note,'url':source['url'],'published_date':source['published_date']})
    gks=defaultdict(list)
    for p in adjusted['players']:
        pid=p['id'];h=hist[pid];team=p['team'];r=p['role_start_probability']
        a,b,ret=horizon_availability(p,fs,events,now)
        # Estimate the recovery role from the most recent available match
        # appearances, rather than retaining zero minutes throughout.
        rec=[(decay(gw,x['gw']),x) for x in h if x.get('starts') is not None and x['minutes']>0]
        role_on_return=clamp(shrunk(sum(w*int(x['starts']>0) for w,x in rec),sum(w for w,x in rec),r,6),0,1)
        role=[r if i==0 or a[i]<=a[0] else max(r,role_on_return) for i in range(len(events))]
        # A club-reported minutes management flag is retained as a decision
        # warning; no arbitrary numerical discount is silently imposed.
        ent=[x for x in notes[pid]]
        if any(x['kind']=='unavailable' for x in ent):
            a[0]=0.;b[0]='club_confirmed_unavailable'
        p['availability_factor']=a[0];p['start_probability']=a[0]*role[0]
        p['availability_by_gw']=a;p['role_by_gw']=role
        next_kicks=[stamp(f['kickoff_time']) for f in fs if f.get('event')==gw and team in (f['team_h'],f['team_a']) and f.get('kickoff_time')]
        kickoff=min(next_kicks) if next_kicks else None
        previous=[stamp(f['kickoff_time']) for f in fs if f.get('event') in archive.final and f['event']<gw and team in (f['team_h'],f['team_a']) and f.get('kickoff_time')]
        last=max(previous) if previous else None
        def played(days):
            return round(sum(x['minutes'] for x in h if x['fixture'] in archive.fixture_by_id and archive.fixture_by_id[x['fixture']].get('kickoff_time') and kickoff and timedelta(0)<kickoff-stamp(archive.fixture_by_id[x['fixture']]['kickoff_time'])<=timedelta(days=days)),1)
        rest=round((kickoff-last).total_seconds()/3600,1) if kickoff and last else None
        p['intel4']={'official_availability_origin':p['official_availability_source'],'availability_basis_by_gw':b,
          'expected_return_utc_date':ret,'pl_minutes_last7_before_kickoff':played(7),'pl_minutes_last14_before_kickoff':played(14),
          'club_rest_hours':rest,'recent_starts':[x['starts'] for x in h[-5:] if x.get('starts') is not None],
          'recent_minutes':[x['minutes'] for x in h[-5:]],'club_notes':ent,
          'workload':'PL only; non-PL coverage unknown','rotation_watch':(rest is not None and rest<=76 and played(7)>=150) or any(x['kind'] in ('late_decision','minutes_managed') for x in ent)}
        if p['element_type']==1:gks[team].append(p)
    # Goalkeeper starting probabilities cannot sum to more than one per
    # team in a match. Avoid overconfidence in multiple competing keepers.
    for group in gks.values():
        for i in range(len(events)):
            s=sum(p['availability_by_gw'][i]*p['role_by_gw'][i] for p in group)
            if s>1:
                for p in group:p['role_by_gw'][i]/=s
        for p in group:p['start_probability']=p['availability_factor']*p['role_by_gw'][0]
    return adjusted
