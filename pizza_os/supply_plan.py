"""Calendar-aware, consolidated replenishment. Advisory, deterministic heuristic."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from math import ceil, isfinite
from .db import Ingredient, SupplierIngredient, PurchaseOrder, PurchaseOrderLine
from .policies import SupplierPolicy, IngredientPolicy, ReceiptDate
from .forecast import build_forecast
from .agents import ConsumptionAgent
from .inventory import inventory_on_hand
from .units import convert
from .business import received


def plan(session,start,days,safety_fraction=1.,target_days=4,now=None):
    now=now or datetime.now(); today=now.date()
    if start!=today or not 1<=days<=90: raise ValueError('Plan must start today and cover 1–90 days.')
    dates=[today+timedelta(days=j) for j in range(days)]
    # Extra forecast days prevent the end of the display horizon from truncating order coverage.
    rows,_,_=build_forecast(session,today,days+30)
    by_day=defaultdict(dict)
    for r in rows: by_day[r['date']][r['configuration_id']]=r['forecast']
    consumption={d:ConsumptionAgent().run(session,v) for d,v in by_day.items()}
    balances=inventory_on_hand(session); confirmed=defaultdict(lambda:defaultdict(float)); notes=defaultdict(list)
    for line in session.query(PurchaseOrderLine).join(PurchaseOrder).filter(PurchaseOrder.status.in_(['submitted','confirmed'])).all():
        rd=session.get(ReceiptDate,line.purchase_order_id)
        if rd and rd.arrival>=today:
            try: confirmed[line.ingredient_id][(rd.arrival-today).days]+=convert((line.packs-received(session,line))*line.pack_size,line.pack_unit,line.ingredient.base_unit)
            except ValueError as e: notes[line.ingredient_id].append(str(e))
        else: notes[line.ingredient_id].append(f'PO #{line.purchase_order_id}: missing or overdue delivery date; verify before buying.')
    orders=[]; projections=[]; summary=[]; actions=[]
    for ing in session.query(Ingredient).all():
        ip=session.get(IngredientPolicy,ing.id)
        sd=ip.safety_days if ip else safety_fraction; td=ip.target_days if ip else target_days
        cap=min(ip.max_days,ip.shelf_days) if ip else 7
        td=min(td,cap); mode=ip.mode if ip else 'Periodic review'
        demand=[max(0.,consumption.get(today+timedelta(days=j),{}).get(ing.id,0.)) for j in range(days+30)]
        safety=sum(demand[:days])/days*sd; opening=balances.get(ing.id,0.); projected=opening; raw=opening
        options=[]; receipts=defaultdict(float)
        for link in session.query(SupplierIngredient).filter_by(ingredient_id=ing.id):
            try:
                pack=convert(link.pack_size,link.pack_unit,ing.base_unit)
                if not isfinite(pack) or pack<=0 or link.minimum_packs<1 or link.lead_time_days<0 or link.unit_cost<0: raise ValueError('Invalid supplier terms')
                sp=session.get(SupplierPolicy,link.supplier_id)
                weekdays=set(map(int,sp.weekdays.split(','))) if sp else {1,4}
                cutoff=sp.cutoff_hour if sp else 14
                # Order must be placed before cutoff on its order date. No same-day delivery after cutoff.
                earliest_order=1 if now.hour>=cutoff else 0
                arrivals=[j for j in range(days+15) if (today+timedelta(days=j)).weekday() in weekdays and j>=earliest_order+link.lead_time_days]
                if arrivals: options.append((link,pack,arrivals,sp.minimum_order if sp else 0.,cutoff))
            except ValueError as e: notes[ing.id].append(f'{link.supplier.name}: {e}')
        def balance_at(j,k,balance):
            return balance+sum(receipts[t]+confirmed[ing.id][t]-demand[t] for t in range(j,k+1))
        for j,d in enumerate(dates):
            # Find the next safety-stock breach, including confirmed and already planned receipts.
            end=balance_at(j,j,projected)
            need=next((k for k in range(j, min(days,j+max(1,td)+1)) if balance_at(j,k,projected)<safety-1e-8),None)
            if need is not None and options:
                candidates=[]
                for link,pack,arrivals,minimum,cutoff in options:
                    feasible=[a for a in arrivals if j<=a<=need]
                    arrival=max(feasible) if feasible else next((a for a in arrivals if a>=j),None)
                    if arrival is None or arrival>=days: continue
                    if mode=='Min/max' and need>j: continue
                    next_delivery=next((a for a in arrivals if a>arrival),arrival+td)
                    coverage=min(cap,max(td,next_delivery-arrival) if mode=='Periodic review' else td)
                    last=arrival+max(1,coverage)-1
                    net=max(0., max(safety-balance_at(j,k,projected) for k in range(arrival,last+1)))
                    if net<=1e-8: continue
                    packs=max(link.minimum_packs,ceil(net/pack-1e-10)); cost=packs*link.unit_cost
                    preferred=ip is not None and ip.preferred_supplier_id==link.supplier_id
                    candidates.append(((arrival>need, max(0,arrival-need),not preferred,cost, -arrival,link.id),link,pack,arrival,packs,minimum,cutoff,need,coverage,net))
                if candidates:
                    _,link,pack,a,packs,minimum,cutoff,need,coverage,net=min(candidates,key=lambda x:x[0]); qty=packs*pack
                    receipts[a]+=qty
                    orders.append({'Ingredient ID':ing.id,'Ingredient':ing.name,'Supplier ID':link.supplier_id,'Supplier':link.supplier.name,'Order date':dates[a]-timedelta(days=link.lead_time_days),'Receive date':dates[a],'Packs':packs,'Order quantity':packs*link.pack_size,'Pack unit':link.pack_unit,'Quantity (base)':qty,'Base unit':ing.base_unit,'Cost ($)':round(packs*link.unit_cost,2),'Minimum order ($)':minimum,'Cutoff':f'{cutoff:02d}:00','Status':'Late delivery – expedite or adjust demand' if a>need else 'Ready for review','Coverage days':coverage})
                    if packs*pack>net+1e-8 and qty>sum(demand[a:a+cap]): notes[ing.id].append('Pack size or minimum may exceed coverage/shelf-life target; review quantity.')
            raw+=confirmed[ing.id][j]-demand[j]; projected+=receipts[j]+confirmed[ing.id][j]-demand[j]
            projections.append({'Ingredient ID':ing.id,'Ingredient':ing.name,'Date':d,'Demand':demand[j],'Suggested receipts':receipts[j],'Confirmed receipts':confirmed[ing.id][j],'Without purchases':raw,'With purchases':projected,'Safety stock':safety,'Unit':ing.base_unit})
        p=[r for r in projections if r['Ingredient ID']==ing.id]
        residual=next((r['Date'] for r in p if r['With purchases']< -1e-8),None)
        breach=next((r['Date'] for r in p if r['With purchases']<safety-1e-8),None)
        if residual: notes[ing.id].append(f'Shortage on {residual}; expedite, source alternative or adjust demand.')
        elif breach: notes[ing.id].append(f'Below safety stock on {breach}; review delivery timing.')
        if not options and sum(demand[:days])>0: notes[ing.id].append('No valid supplier delivery available; add or update supplier terms.')
        if notes[ing.id]: actions.append({'Ingredient':ing.name,'Status':'Action required','Recommended action':' '.join(dict.fromkeys(notes[ing.id]))})
        summary.append({'Ingredient ID':ing.id,'Ingredient':ing.name,'On hand':opening,'Forecast usage':sum(demand[:days]),'Safety stock':safety,'First stockout with purchases':residual,'Ending stock with purchases':projected,'Unit':ing.base_unit})
    # Combine individual lines that share supplier and delivery date. Never silently inflate orders to meet dollar minimum.
    grouped={}
    for o in orders:
        key=(o['Supplier ID'],o['Receive date']); g=grouped.setdefault(key,{'Supplier':o['Supplier'],'Order date':o['Order date'],'Receive date':o['Receive date'],'Cost ($)':0.,'Minimum order ($)':o['Minimum order ($)'],'Lines':[]})
        g['Order date']=min(g['Order date'],o['Order date']); g['Cost ($)']+=o['Cost ($)']; g['Lines'].append(o)
    for g in grouped.values():
        g['Cost ($)']=round(g['Cost ($)'],2); short=max(0,g['Minimum order ($)']-g['Cost ($)']); g['Status']=f'Below minimum by ${short:,.2f} – consolidate or contact supplier' if short>0 else 'Ready for review'
        if any(o['Status']!='Ready for review' for o in g['Lines']): g['Status']+='; late delivery – review'
    return {'daily':projections,'orders':orders,'groups':sorted(grouped.values(),key=lambda g:(g['Order date'],g['Supplier'])),'actions':actions,'summary':summary,'forecast_units':sum(r['forecast'] for r in rows if r['date'] in dates)}
