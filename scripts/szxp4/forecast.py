"""Deadline-safe retrospective projection challenger using archived SZxP inputs.
No current player attributes enter a past forecast. The current fixture record
is used only for past, completed games and stable team short-code identity.
Predicted opponents come from the archived baseline, not revised schedules.
"""
import json, math, hashlib
from collections import defaultdict, Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from szxp4_core import Fixture, Minutes, poisson, GOAL_POINTS, CS_POINTS, DC_THRESHOLD, fixture_distribution, gameweek_distribution, summarize

VERSION="SZxP 4.0 research challenger"
def stamp(s): return datetime.fromisoformat(s.replace("Z","+00:00"))
def clamp(x,a,b): return max(a,min(b,x))
def num(x): return float(x or 0)
def read(p): return json.loads(Path(p).read_text())
def decay(gw,old,half=6): return 2**(-(gw-old)/half)
def shrunk(total, exposure, prior, prior_exposure):
    return (total+prior*prior_exposure)/(exposure+prior_exposure)

class Archive:
    def __init__(self, root):
        root=Path(root)
        self.root=root
        self.fixtures=read(root/"fixtures.json")
        self.bootstrap=read(root/"bootstrap-static.json")
        self.teams={t["short_name"]:int(t["id"]) for t in self.bootstrap["teams"]}
        self.live={int(p.stem[2:]):read(p) for p in (root/"live").glob("gw*.json")}
        self.snapshots={int(p.stem[2:]):p for p in (root/"snapshots").glob("gw*.json")}
        self.events={int(e["id"]):e for e in self.bootstrap["events"]}
        self.final={g for g,e in self.events.items() if e.get("finished") and e.get("data_checked")}
        self.fixture_by_id={f["id"]:f for f in self.fixtures}
        self.members={}
        for f in self.fixtures:
            bps=next((v for v in f.get("stats",[]) if v["identifier"]=="bps"),None)
            if bps:
                for side in ["h","a"]:
                    for p in bps.get(side,[]):
                        self.members[f["id"],int(p["element"])]=f["team_"+side]
    def past(self, gw, cutoff):
        # A 3-hour conservative lag from kickoff. Finalized archived data
        # may have later official corrections; prospective snapshots will
        # archive raw input and exact available-at time.
        fixtures=[f for f in self.fixtures if f.get("event") in self.final and
                  f["event"]<gw and f.get("finished") and f.get("kickoff_time") and
                  stamp(f["kickoff_time"])+timedelta(hours=3)<=cutoff and
                  f["team_h_score"] is not None and f["team_a_score"] is not None]
        eligible={f["id"] for f in fixtures}
        rows=defaultdict(list); xg=defaultdict(float); coverage=defaultdict(int)
        for g in sorted({f["event"] for f in fixtures}):
            if g not in self.live: raise ValueError(f"Missing final prior GW{g}")
            for item in self.live[g]["elements"]:
                ex=item.get("explain") or []
                # No aggregate gameweek statistics are allocated across
                # multiple fixtures. For double GWs, only fixture-level
                # minutes/scoring stats are used.
                played=[z for z in ex if any(q["identifier"]=="minutes" and num(q["value"])>0 for q in z["stats"])]
                for e in ex:
                    if e["fixture"] not in eligible: continue
                    stat={x["identifier"]:num(x["value"]) for x in e["stats"]}
                    m=stat.get("minutes")
                    if m is None: continue
                    r={"gw":g,"minutes":m, "fixture":e["fixture"]}
                    if len(ex)==1:
                        r.update(item["stats"])
                        # Match-level minutes from explain are authoritative.
                        r["minutes"]=m
                    else:
                        r.update(stat)
                        r["starts"]=None
                    rows[int(item["id"])].append(r)
                    if m>0 and len(played)==1 and "expected_goals" in item["stats"]:
                        team=self.members.get((e["fixture"],int(item["id"])))
                        if team is not None:
                            xg[e["fixture"],team]+=num(item["stats"]["expected_goals"])
                            coverage[e["fixture"],team]+=1
        return fixtures,rows,xg,coverage

class MatchModel:
    """Opponent-adjusted, exponentially weighted, regularized goal strengths."""
    def __init__(self,fixtures,xg,coverage,gw,teams):
        self.teams=list(teams)
        records=[]
        for f in fixtures:
            w=decay(gw,f["event"],8)
            for side,opp,home in [('h','a',True),('a','h',False)]:
                t,o=f['team_'+side],f['team_'+opp]
                observed=f['team_'+side+'_score']
                # Use xG only for adequately covered lineups; mix with goals.
                if coverage.get((f["id"],t),0)>=10:
                    observed=.70*xg[f['id'],t]+.30*observed
                records.append((t,o,home,float(observed),w))
        self.records=records
        self.venue={}
        for h,prior in [(True,1.55),(False,1.25)]:
            subset=[r for r in records if r[2]==h]
            self.venue[h]=shrunk(sum(r[3]*r[4] for r in subset),sum(r[4] for r in subset),prior,12)
        self.attack={t:1. for t in teams}
        self.defence={t:1. for t in teams}
        # Fixed alternating regularized Poisson rate updates.
        for _ in range(8):
            for t in teams:
                a=[r for r in records if r[0]==t]
                self.attack[t]=clamp(shrunk(sum(r[3]*r[4] for r in a),
                    sum(self.venue[r[2]]*self.defence[r[1]]*r[4] for r in a),1.,6),.45,2.2)
            for t in teams:
                a=[r for r in records if r[1]==t]
                self.defence[t]=clamp(shrunk(sum(r[3]*r[4] for r in a),
                    sum(self.venue[r[2]]*self.attack[r[0]]*r[4] for r in a),1.,6),.45,2.2)
    def goals(self,t,o,home):
        return clamp(self.venue[home]*self.attack[t]*self.defence[o],.25,4.0)
    def team_normal(self,t):
        return (.5*self.venue[True]+.5*self.venue[False])*self.attack[t]

def scenario_minutes(player,history,gw,horizon=0):
    enhanced=bool(player.get("availability_by_gw"))
    avail=clamp(num(player["availability_by_gw"][horizon] if enhanced and horizon<len(player["availability_by_gw"]) else player.get("availability_factor")),0,1)
    start=clamp(num(player["role_by_gw"][horizon])*avail if enhanced and horizon<len(player["role_by_gw"]) else num(player.get("start_probability")),0,avail)
    # For later fixtures, no unverified recovery is assumed; future role
    # uncertainty increases toward historical conditional start frequency.
    if horizon and avail>0 and not enhanced:
        old=[(decay(gw,r['gw']),r) for r in history if r.get('starts') is not None]
        if old:
            past=shrunk(sum(w*(num(r['starts'])>0) for w,r in old),sum(w for w,r in old),start/max(avail,1e-8),4)
            start=avail*((1-min(.25,.07*horizon))*start/avail+min(.25,.07*horizon)*past)
    if avail<=0: return (Minutes(0,1.),),0.
    started=[(decay(gw,r['gw']),r['minutes']) for r in history if num(r.get('starts'))>0]
    cameos=[(decay(gw,r['gw']),r['minutes']) for r in history if r.get('starts') is not None and not num(r.get('starts'))]
    # Categorical conditional minutes rather than applying thresholds to a mean.
    b=[(45,0.08),(70,.20),(88,.72)]
    weights=[]
    for i,(m,prior) in enumerate(b):
        count=sum(w for w,v in started if (v<60 if i==0 else 60<=v<80 if i==1 else v>=80))
        weights.append(shrunk(count,sum(w for w,v in started),prior,3))
    cameo_p=shrunk(sum(w for w,v in cameos if v>0),sum(w for w,v in cameos),.01 if enhanced and int(player["element_type"])==1 else .35,5)
    cameo_min=round(clamp(shrunk(sum(w*v for w,v in cameos if v>0),sum(w for w,v in cameos if v>0),15,3),1,59))
    prob_cameo=max(0,avail-start)*cameo_p
    out=(Minutes(0,1-start-prob_cameo),Minutes(cameo_min,prob_cameo),*(Minutes(m,start*w) for (m,_),w in zip(b,weights)))
    return out,start

def hist_rate(history,key,gw,prior,exposure=5):
    obs=[(decay(gw,r["gw"]),r) for r in history if r["minutes"]>0 and key in r and r[key] is not None]
    return shrunk(sum(w*num(r[key]) for w,r in obs),sum(w*r["minutes"]/90 for w,r in obs),prior,exposure)

def player_rates(p,history,gw):
    r=p["rates"];pos=int(p["element_type"])
    xg=hist_rate(history,"expected_goals",gw,num(r["xg90"]),5)
    xa=hist_rate(history,"expected_assists",gw,num(r["xa90"]),5)
    assist=hist_rate(history,"assists",gw,xa,9)
    positive=[(decay(gw,t["gw"]),t) for t in history if t["minutes"]>0 and "bonus" in t]
    # Conditional bonus probabilities; shrink to rate-informed prior.
    bonus_mean=clamp(num(r["bonus90"])*.85,0,1.1)
    prior=(1-.57*bonus_mean,.25*bonus_mean,.21*bonus_mean,.11*bonus_mean)
    bonus=tuple(shrunk(sum(w for w,t in positive if int(t["bonus"])==k),sum(w for w,t in positive),prior[k],6) for k in range(4))
    bonus=tuple(x/sum(bonus) for x in bonus)
    return dict(goals90=clamp(xg,0,2.5),assists90=clamp(.65*xa+.35*assist,0,2),
        saves90=clamp(hist_rate(history,"saves",gw,num(r["saves90"]),5),0,12) if pos==1 else 0,
        defensive90=clamp(hist_rate(history,"defensive_contribution",gw,num(r["dc90"]),4),0,30) if pos!=1 else 0,
        yellow_probability90=clamp(hist_rate(history,"yellow_cards",gw,.12 if pos!=1 else .03,8),0,.7),
        red_probability90=clamp(hist_rate(history,"red_cards",gw,.009,12),0,.15),
        own_goal90=clamp(hist_rate(history,"own_goals",gw,.008 if pos<3 else .002,15),0,.15),
        penalty_miss90=clamp(hist_rate(history,"penalties_missed",gw,.006,15),0,.15),
        penalty_save90=clamp(hist_rate(history,"penalties_saved",gw,.025,10),0,.3) if pos==1 else 0,
        bonus_while_playing=bonus)
def fixtures_for(p,h,team_codes):
    labels=p["fixtures"][h] if h<len(p["fixtures"]) else "—"
    if labels in ("BLANK","—","",None): return []
    out=[]
    for f in labels.split(" + "):
        home,code=f.split(" ",1)
        if home not in ("H","A") or code not in team_codes:
            raise ValueError(f"Unknown fixture label {f}")
        out.append((home=="H",team_codes[code]))
    return out

def expected(f):
    """Analytic mean under the kernel's scenario/Poisson assumptions."""
    value=0.; pos=f.position
    for m in f.minutes:
        if not m.minutes: continue
        s=m.minutes/90
        mu=f.conceded90*s
        gc=poisson(mu)
        # Bonus is conditional on playing (including cameos), as in kernel.
        pts=1+(m.minutes>=60)+f.goals90*s*GOAL_POINTS[pos]+3*f.assists90*s
        if m.minutes>=60: pts+=CS_POINTS[pos]*math.exp(-mu)
        if pos in (1,2): pts-=sum((k//2)*p for k,p in gc.items())
        if pos==1:
            pts+=sum((k//3)*p for k,p in poisson(f.saves90*s).items())+5*f.penalty_save90*s
        else:
            pts+=2*sum(p for k,p in poisson(f.defensive90*s).items() if k>=DC_THRESHOLD[pos])
        pts-=s*(f.yellow_probability90+3*f.red_probability90+2*f.own_goal90+2*f.penalty_miss90)
        pts+=sum(k*p for k,p in enumerate(f.bonus_while_playing))
        value+=m.probability*pts
    return value
def forecast(archive,gw,distribution=False,horizons=4,pmf_ids=None):
    raw=archive.snapshots[gw].read_bytes();base=json.loads(raw)
    cutoff=stamp(base['snapshot_at_utc']); deadline=stamp(base['deadline_time'])
    if cutoff>=deadline: raise ValueError("late snapshot")
    historical,hist,xg,cov=archive.past(gw,cutoff)
    model=MatchModel(historical,xg,cov,gw,list(archive.teams.values()))
    rows=[];matches={}
    for p in base["players"]:
        pid=int(p["id"]);team=int(p["team"]);pos=int(p["element_type"]);history=hist[pid]
        rates=player_rates(p,history,gw)
        xp=[];horizon_meta=[];next_meta={"p_play":0.,"p_60":0.,"start_probability":0.,"xmins":0.}
        dist_summary=None;pmf=None
        for horizon in range(horizons):
            fs=[];prob_start=[]
            for home,opp in fixtures_for(p,horizon,archive.teams):
                att=model.goals(team,opp,home);con=model.goals(opp,team,not home)
                factor=clamp(att/max(.3,model.team_normal(team)),.55,1.65)
                minutes,sp=scenario_minutes(p,history,gw,horizon)
                # Fade availability uncertainty across fixtures only through
                # the documented minutes model; no arbitrary DGW bonus.
                r={**rates,"goals90":rates["goals90"]*factor,"assists90":rates["assists90"]*factor}
                f=Fixture(position=pos,minutes=minutes,conceded90=con,**r)
                fs.append(f);prob_start.append(sp)
                key=(horizon,team,opp) if home else (horizon,opp,team)
                if key not in matches:
                    matches[key]={"horizon":horizon,"home":key[1],"away":key[2],
                         "lambda_home":att if home else con,"lambda_away":con if home else att}
            xp.append(sum(expected(f) for f in fs))
            meta={"p_play":1-math.prod(sum(m.probability for m in f.minutes if m.minutes==0) for f in fs),
                    "p_60":1-math.prod(1-sum(m.probability for m in f.minutes if m.minutes>=60) for f in fs),
                    "start_probability":1-math.prod(1-s for s in prob_start),
                    "xmins":sum(sum(m.minutes*m.probability for m in f.minutes) for f in fs)}
            horizon_meta.append(meta)
            if horizon==0:
                next_meta=meta
                if distribution or (pmf_ids and pid in pmf_ids):
                    raw_pmf=gameweek_distribution(tuple(fs))
                    dist_summary=summarize(raw_pmf)
                    if pmf_ids and pid in pmf_ids:pmf=raw_pmf
                    if abs(dist_summary["xp"]-xp[0])>1e-7: raise AssertionError("kernel mean disagreement")
        rows.append({"id":pid,"team":team,"position":pos,"name":p.get("web_name"),"xp":xp,
            "xp4":sum(xp[:4]),"fixture_labels":p["fixtures"],"rates":rates,**next_meta,
            "distribution":dist_summary,"horizon_meta":horizon_meta,**({"pmf":pmf} if pmf is not None else {}),
            "intel_state":"available" if p.get("lineup_intelligence",{}).get("applied") else "unverified"})
    return {"model_version":VERSION,"snapshot_for_gw":gw,"deadline_time":base["deadline_time"],
        "snapshot_at_utc":datetime.now(timezone.utc).isoformat(),
        "input_as_of_utc":base["snapshot_at_utc"],"source_snapshot_sha256":hashlib.sha256(raw).hexdigest(),
        "policy":"retrospective replay; finalized past data may contain subsequent revisions",
        "training_match_count":len(historical),"players":rows,"matches":list(matches.values())}
