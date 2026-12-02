"""Single operational decision workspace."""
from datetime import date
import altair as alt
import pandas as pd
import streamlit as st
from .supply_plan import plan
from .ui import render_page_hero


def _inventory_chart(df: pd.DataFrame, unit: str):
    base = alt.Chart(df).encode(x=alt.X('Date:T', title='Date'))

    projected = base.mark_line(point=False, strokeWidth=4, color='#d62828').encode(
        y=alt.Y('Projected inventory:Q', title=f'Inventory ({unit})')
    )
    safety = base.mark_line(strokeDash=[8, 6], strokeWidth=2, color='#fcbf49').encode(
        y='Safety stock:Q'
    )
    receipts = base.transform_filter(alt.datum['Suggested receipts'] > 0).mark_circle(
        color='#2a9d8f', size=120, opacity=0.95
    ).encode(
        y='Projected inventory:Q',
        tooltip=['Date:T', 'Demand:Q', 'Suggested receipts:Q', 'Projected inventory:Q', 'Safety stock:Q']
    )
    confirmed = base.transform_filter(alt.datum['Confirmed receipts'] > 0).mark_point(color='#2563eb',shape='diamond',filled=True,size=150).encode(y='Projected inventory:Q',tooltip=['Date:T','Confirmed receipts:Q','Projected inventory:Q'])
    zero = alt.Chart(pd.DataFrame({'y': [0]})).mark_rule(color='#c8a27d', strokeDash=[4, 4]).encode(y='y:Q')
    return alt.layer(projected, safety, receipts, confirmed, zero).properties(height=340)


def render_operations(s, ingredients):
    render_page_hero(
        'Operations',
        'Your day-to-day decision center for purchasing, supply risk, and projected inventory.',
        'Action center',
    )
    a,b = st.columns([2,1], vertical_alignment='bottom')
    days = a.selectbox('Planning horizon', [7,14,21,28,60,90], index=1, format_func=lambda n:f'{n} days')
    with b.popover('Planning preferences', use_container_width=True):
        buffer = st.slider('Default safety stock (days of average usage)', 0.0, 5.0, 1.0, 0.5)
        target = st.slider('Default target coverage (days)',1,7,4)
        st.caption('Ingredient-specific settings in Inventory take precedence.')
    try:
        result = plan(s, date.today(), days, buffer, target)
    except ValueError as e:
        st.error(str(e))
        return

    orders = result['orders']
    summary = result['summary']
    c1, c2, c3, c4 = st.columns(4)
    c1.metric('Forecast units', f"{result['forecast_units']:,.0f}")
    c2.metric('Purchase recommendations', len(result['groups']))
    c3.metric('Suggested spend', f"${sum(o['Cost ($)'] for o in orders):,.2f}")
    c4.metric('Remaining shortage risks', sum(x['First stockout with purchases'] is not None for x in summary))

    top_tabs = st.tabs(['Purchase recommendations', 'Inventory outlook', 'Ingredient overview'])

    with top_tabs[0]:
        st.caption('Recommendations consider supplier lead time, pack size, minimum order quantity, and forecasted usage. Planning recommendations only. No orders are created or sent to suppliers.')
        groups=result['groups']
        st.markdown('### Suggested supplier purchases')
        a,b = st.columns(2)
        supplier = a.selectbox('Supplier', ['All suppliers']+sorted({g['Supplier'] for g in groups}))
        status = b.selectbox('Order status', ['All orders','Ready for review','Needs attention'])
        filtered = [g for g in groups if (supplier=='All suppliers' or g['Supplier']==supplier) and (status=='All orders' or (g['Status']=='Ready for review')==(status=='Ready for review'))]
        if filtered:
            st.caption(f'{len(filtered)} orders · ${sum(g["Cost ($)"] for g in filtered):,.2f} suggested spend')
            for g in filtered:
                with st.container(border=True):
                    x,y=st.columns([3,1]); x.markdown(f"**{g['Supplier']}**"); x.caption(f"Order {g['Order date']:%a, %b %d} · Deliver {g['Receive date']:%a, %b %d}"); y.markdown(f"**${g['Cost ($)']:,.2f}**")
                    if g['Status']=='Ready for review': st.caption('Ready for review')
                    else: st.warning(g['Status'])
                    with st.expander(f"View {len(g['Lines'])} ingredient lines"):
                        detail=pd.DataFrame(g['Lines'])[['Ingredient','Packs','Order quantity','Pack unit','Cost ($)','Status']]
                        st.dataframe(detail,hide_index=True,use_container_width=True,column_config={'Cost ($)':st.column_config.NumberColumn(format='$%.2f')})
            df=pd.DataFrame([o for g in filtered for o in g['Lines']]).drop(columns=['Ingredient ID','Supplier ID'])
            st.download_button('Export purchase recommendations',df.to_csv(index=False),'purchase_recommendations.csv','text/csv')
        elif groups: st.info('No orders match these filters.')
        if result['actions']:
            st.markdown('### Additional purchasing actions')
            for action in result['actions']:
                with st.container(border=True):
                    st.markdown('**'+action['Ingredient']+'**')
                    st.write(action['Recommended action'])
        if not groups and not result['actions']:
            st.success('No purchasing action required for this horizon.')

    with top_tabs[1]:
        if not ingredients:
            st.info('Add ingredients first.')
            return
        selected = st.selectbox('Select ingredient', [i.id for i in ingredients], format_func=lambda k: next(i.name for i in ingredients if i.id == k))
        df = pd.DataFrame([r for r in result['daily'] if r['Ingredient ID'] == selected])
        df['Date'] = pd.to_datetime(df['Date'])
        unit = str(df['Unit'].iloc[0])
        chart_df = df.rename(columns={'With purchases': 'Projected inventory', 'Safety stock': 'Safety stock', 'Suggested receipts': 'Suggested receipts', 'Demand': 'Demand'})
        st.altair_chart(_inventory_chart(chart_df[['Date', 'Projected inventory', 'Safety stock', 'Suggested receipts', 'Confirmed receipts', 'Demand']].copy(), unit), use_container_width=True)
        st.caption('Red line: projected stock · Yellow dashed line: safety stock. Projected inventory includes recommended replenishment receipts. Green circles indicate suggested receipts; blue diamonds indicate dated existing orders.')
        display = df[['Date', 'Demand', 'Suggested receipts', 'Confirmed receipts', 'With purchases', 'Safety stock']].rename(columns={'With purchases': 'Projected inventory'}).copy()
        display[['Demand', 'Suggested receipts', 'Confirmed receipts', 'Projected inventory', 'Safety stock']] = display[['Demand', 'Suggested receipts', 'Confirmed receipts', 'Projected inventory', 'Safety stock']].round(2)
        st.dataframe(display, use_container_width=True, hide_index=True)

    with top_tabs[2]:
        if summary:
            overview = pd.DataFrame(summary).drop(columns=['Ingredient ID']).rename(columns={
                'On hand': 'On hand',
                'Forecast usage': 'Forecast usage',
                'Safety stock': 'Safety stock',
                
                'First stockout with purchases': 'Remaining shortage date',
                'Ending stock with purchases': 'Projected ending stock',
                'Above horizon demand + buffer': 'Potential excess vs horizon'
            })
            numeric_cols = [c for c in overview.columns if c not in ['Ingredient', 'First stockout risk (no action)', 'Remaining shortage date', 'Unit']]
            overview[numeric_cols] = overview[numeric_cols].round(2)
            st.dataframe(overview, use_container_width=True, hide_index=True)
        else:
            st.info('No ingredient forecast data available.')

    st.caption('Current limits: no lot-level expiry tracking, no modifier-specific demand mix forecast, and no automatic order submission. Existing submitted purchase orders without delivery dates are flagged rather than assumed into receipts.')
