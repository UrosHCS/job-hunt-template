"""Regenerate pipeline/to-apply.md from the ads under pipeline/ads/: python3 scripts/gen_to_apply.py [--root DIR]"""
import datetime,os,sys
from jobs import ROOT, age_days, company_key, load_ads, setting
lane_ord={'S':0,'A':1,'B':2,'C':3,'':4}
def by_lane_newest(rows):
    """Lane order; within a lane, newest posted_at first, ads without one last."""
    rows=sorted(rows,key=lambda r:r.get('posted_at',''),reverse=True)
    return sorted(rows,key=lambda r:(lane_ord.get(r['lane'],4),not r.get('posted_at')))
def tbl(rows,cols):
    out=['| '+' | '.join(h for h,_ in cols)+' |','|'+'|'.join('---' for _ in cols)+'|']
    for r in rows: out.append('| '+' | '.join(str(f(r)).replace('|','/').replace('\n',' ') for _,f in cols)+' |')
    return '\n'.join(out)
def render(root=ROOT):
    """Write <root>/pipeline/to-apply.md; return the section counts."""
    P=os.path.join(root,'pipeline')+os.sep
    a=load_ads(root)
    # A company that has seen one answer set keeps it (answers/set-b/README.md, answers/set-a/README.md)
    locked={}
    for r in a:
        if r.get('set'): locked.setdefault(company_key(r['company']), r['set'])
    def set_for(r):
        k=locked.get(company_key(r['company']))
        return f"{k} only" if k else 'any'
    op=[r for r in a if r['decision']=='OPEN']; ap=[r for r in a if r['decision']=='APPLIED']; dn=[r for r in a if r['decision']=='DO NOT APPLY']
    prep=by_lane_newest(r for r in op if r['status']=='preparing')
    cand=by_lane_newest(r for r in op if r['status']=='candidate')
    need=by_lane_newest(r for r in op if r['status']=='needs-decision')
    old=by_lane_newest(r for r in op if r['status'].startswith('candidate (older'))
    fresh=setting(root,'pipeline','fresh_days',7)
    def age(r):
        d=age_days(r.get('posted_at',''))
        return '' if d is None else f"{d} d"+(' · fresh' if d<=fresh else '')
    folder=lambda r:f"[`{r['folder'].split('/')[-1]}`]({r['folder']}/)" if r['folder'] else ''
    pc=[('Company',lambda r:r['company']),('Role',lambda r:r['role']),('Lane',lambda r:r['lane']),('Set',set_for),('Folder',folder),('URL',lambda r:r['url'])]
    oc=[('Company',lambda r:r['company']),('Role',lambda r:r['role']),('Lane',lambda r:r['lane']),('Age',age),('Set',set_for),('Open unknowns / flags',lambda r:r['reason_or_open_unknown']),('URL',lambda r:r['url'])]
    nongate=[r for r in dn if r['status']!='rejected (gate)' and not r['reason_or_open_unknown'].startswith('LinkedIn sweep: Title outside scope') and not r['reason_or_open_unknown'].startswith('LinkedIn sweep: Country-scoped')]
    gate=len(dn)-len(nongate)
    s=f"""# Job ads to apply for

Generated from the ads in [`ads/`](ads/) (`open.csv`, `declined/`, and one folder per prepared ad), updated {datetime.date.today().isoformat()}. The candidate decides and submits every application; nothing here is authorised yet. Every ad is exactly one of: **APPLIED**, **OPEN** (still a candidate), or **DO NOT APPLY** (skipped, ruled out or failing a gate, with the reason in the file).

Column **Set**: `A only` / `B only` means the company already got that answer set and keeps it; `any` means the batch's set applies. Column **Age**: days since the ad was posted, `fresh` within {fresh} days; each lane lists the newest ads first.\n\nCounts: {len(ap)} applied · {len(op)} open · {len(dn)} do not apply.

## OPEN: being prepared ({len(prep)})

{tbl(prep,pc) if prep else '_None._'}

## OPEN: candidates awaiting your pick ({len(cand)})

{tbl(cand,oc) if cand else '_None._'}

## OPEN: need your decision (must-have gap or years flag) ({len(need)})

{tbl(need,oc)}

## OPEN: older roles, not yet screened for a batch ({len(old)})

{tbl(old,oc)}

## APPLIED ({len(ap)})

{tbl(ap,[('Company',lambda r:r['company']),('Role',lambda r:r['role']),('Status',lambda r:r['status']),('Lane',lambda r:r['lane']),('Set',lambda r:r.get('set','')),('Folder',folder),('Note',lambda r:r['reason_or_open_unknown']),('URL',lambda r:r['url'])])}

## DO NOT APPLY ({len(dn)})

Do not propose these again. Reason in the last column; the status column says whether the candidate skipped it, ruled it out, or it failed a hard gate. Full list with URLs: [`ads/declined/`](ads/declined/), one CSV per month the ad was first seen, and the `dropped/` folders. Roles the candidate ruled out by name: [`not-applicable.md`](not-applicable.md).

{tbl(nongate,[('Company',lambda r:r['company']),('Role',lambda r:r['role']),('Status',lambda r:r['status']),('Reason',lambda r:r['reason_or_open_unknown'])])}

Plus {gate} ads that failed a hard gate or were skipped unopened as out of scope (listed with reasons in `ads/declined/`: status `rejected (gate)`, or `skipped` with a LinkedIn-sweep title/country reason).
"""
    with open(P+'to-apply.md','w',encoding='utf-8') as f: f.write(s)
    return (len(prep),len(cand),len(need),len(old),len(ap),len(dn),len(nongate),gate)
if __name__=='__main__':
    root=sys.argv[sys.argv.index('--root')+1] if '--root' in sys.argv else ROOT
    print(*render(root))
