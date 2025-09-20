
import os, json, re, math, urllib.parse, io, datetime, uuid
from collections import defaultdict
from flask import Flask, render_template, request
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib import colors
import config

app = Flask(__name__)

# ---------------- helpers ----------------
def clean_query(name: str):
    name = re.sub(r"[^A-Za-z0-9 ]+", " ", name).strip().lower()
    name = re.sub(r"\s+", " ", name)
    return urllib.parse.quote_plus(name)

def instacart_search_url(query: str):
    # Use user's working pattern: /store/s?k=... plus unique ids; include UTM tags
    q = clean_query(query)
    sid = uuid.uuid4()
    pvid = uuid.uuid4()
    return f"https://www.instacart.com/store/s?k={q}&search_id={sid}&page_view_id={pvid}&utm_campaign={urllib.parse.quote_plus(getattr(config,'UTM_CAMPAIGN','corporate-cut'))}"

def load_catalog():
    with open(os.path.join("data","catalog.json"),"r") as f:
        return json.load(f)

def tdee_from_goal(goal, bodyweight):
    mult = {"Fat loss": 11, "Recomp": 12, "Maintenance": 14}.get(goal, 12)
    return int(bodyweight * mult)

# ---------------- selection ----------------
def score_item(item, per_meal_k):
    P = max(1, item["macros"]["P"])
    ppd = float(item["price"]) / (P/25.0)
    return abs(item["macros"]["K"] - per_meal_k) * 0.7 + ppd * 0.3

def choose_items(catalog, total_meals, time_per_cook, per_meal_k):
    rte = list(catalog["rte"])
    recipes = list(catalog["recipes"])
    rte.sort(key=lambda x: score_item(x, per_meal_k))
    recipes.sort(key=lambda r: abs(r["macros"]["K"] - per_meal_k))

    ratio = 0.6 if int(time_per_cook) > 10 else 0.75
    target_rte = int(total_meals * ratio)
    out = []
    i=j=0
    guard=0
    while len(out) < total_meals and guard < 10000:
        guard += 1
        made_progress = False

        need_rte = (len([x for x in out if x["type"]=="rte"]) < target_rte)
        # If recipes exhausted, fall back to rte (ignore quota)
        if j >= len(recipes) and i < len(rte):
            out.append({"type":"rte","ref":rte[i]}); i+=1; made_progress=True
        # If rte exhausted, use recipes
        elif i >= len(rte) and j < len(recipes):
            out.append({"type":"recipe","ref":recipes[j]}); j+=1; made_progress=True
        else:
            if i < len(rte) and need_rte:
                out.append({"type":"rte","ref":rte[i]}); i+=1; made_progress=True
            elif j < len(recipes):
                out.append({"type":"recipe","ref":recipes[j]}); j+=1; made_progress=True
            elif i < len(rte):
                out.append({"type":"rte","ref":rte[i]}); i+=1; made_progress=True

        if not made_progress:
            break

    # If we still need more meals, repeat from the top of the shorter list safely.
    k=0
    while len(out) < total_meals and (rte or recipes) and k < 1000:
        k+=1
        if len(out) % 2 == 0 and rte:
            out.append({"type":"rte","ref":rte[len(out)%len(rte)]})
        elif recipes:
            out.append({"type":"recipe","ref":recipes[len(out)%len(recipes)]})
        else:
            break
    return out

def build_week_plan(chosen, meals_per_day, days, per_meal_target_k, catalog):
    side_pool = [i for i in catalog["rte"] if (100<=i["macros"]["K"]<=300)]
    days_plan = []
    idx=0
    extras=[]
    for d in range(days):
        meals=[]
        for m in range(meals_per_day):
            if idx>=len(chosen): break
            it = chosen[idx]; idx+=1
            if it["type"]=="rte":
                title = it["ref"]["name"]; macros = it["ref"]["macros"].copy()
            else:
                title = it["ref"]["title"]; macros = it["ref"]["macros"].copy()
            # pad to approach per-meal target
            tries=0
            for s in side_pool:
                if tries>2: break
                if macros["K"]>=per_meal_target_k-120: break
                if macros["K"] + s["macros"]["K"] <= per_meal_target_k + 120:
                    for k in ("P","C","F","K"): macros[k]+=s["macros"][k]
                    title += " + " + s["name"]
                    extras.append({"type":"rte","ref":s,"day":d,"meal":len(meals)})
                    tries+=1
            meals.append({"title":title,"macros":macros})
        days_plan.append({"meals":meals,"total_protein":sum(m["macros"]["P"] for m in meals),"total_calories":sum(m["macros"]["K"] for m in meals)})
    return days_plan, extras

def balance_macros_for_week(plan_days, target, catalog, extra_items):
    boosters = [i for i in catalog["rte"] if i["macros"]["P"]>=25 and i["macros"]["K"]<=220]
    boosters.sort(key=lambda x:x["macros"]["K"])
    carb_sides = [i for i in catalog["rte"] if i["macros"]["C"]>=20]
    carb_sides.sort(key=lambda x:-x["macros"]["C"])

    target_K = int(target["calories"])
    target_P = int(target["protein_g"])
    target_F = int(target["fat_g"])
    target_C = int(target["carb_g"])

    def totals(day):
        P=sum(m["macros"]["P"] for m in day["meals"])
        C=sum(m["macros"]["C"] for m in day["meals"])
        F=sum(m["macros"]["F"] for m in day["meals"])
        K=sum(m["macros"]["K"] for m in day["meals"])
        return P,C,F,K

    for d_i, day in enumerate(plan_days):
        for _ in range(36):
            P,C,F,K = totals(day)
            p_pct=(P*4)/max(1,K); c_pct=(C*4)/max(1,K); f_pct=(F*9)/max(1,K)

            if (target_K*0.95<=K<=target_K*1.05) and (P>=target_P) and (0.37<=p_pct<=0.43) and (0.27<=c_pct<=0.33) and (0.27<=f_pct<=0.33):
                break

            if K>target_K*1.05 and extra_items:
                cands=[ex for ex in extra_items if ex.get("day")==d_i]
                if cands:
                    cands.sort(key=lambda ex:(ex["ref"]["macros"]["C"],ex["ref"]["macros"]["K"]), reverse=True)
                    ex=cands[0]; m_idx=ex.get("meal",0)
                    if m_idx<len(day["meals"]):
                        meal=day["meals"][m_idx]
                        for k in ("P","C","F","K"):
                            meal["macros"][k]=max(0, meal["macros"][k]-ex["ref"]["macros"][k])
                        extra_items.remove(ex)
                        continue
                break

            margin = target_K - K

            if P<target_P or p_pct<0.38:
                cand = next((b for b in boosters if b["macros"]["K"]<=max(100,margin)), None)
                if not cand: break
                m_idx = min(range(len(day["meals"])), key=lambda i: day["meals"][i]["macros"]["K"])
                meal = day["meals"][m_idx]
                if meal["macros"]["K"] + cand["macros"]["K"] > target_K*1.05 - (K - meal["macros"]["K"]):
                    light = next((b for b in boosters if b["macros"]["K"]<=150), None)
                    if not light: break
                    cand = light
                    if meal["macros"]["K"] + cand["macros"]["K"] > target_K*1.05 - (K - meal["macros"]["K"]):
                        break
                for k in ("P","C","F","K"): meal["macros"][k]+=cand["macros"][k]
                extra_items.append({"type":"rte","ref":cand,"day":d_i,"meal":m_idx})
                continue

            if c_pct>0.35 and extra_items and boosters:
                carb_ex=[ex for ex in extra_items if ex.get("day")==d_i and ex["ref"] in carb_sides]
                if carb_ex:
                    carb_ex.sort(key=lambda ex: ex["ref"]["macros"]["C"], reverse=True)
                    ex=carb_ex[0]; m_idx=ex.get("meal",0)
                    meal=day["meals"][m_idx]
                    for k in ("P","C","F","K"): meal["macros"][k]=max(0, meal["macros"][k]-ex["ref"]["macros"][k])
                    extra_items.remove(ex)
                    repl = next((b for b in boosters if b["macros"]["K"]<=ex["ref"]["macros"]["K"]), boosters[0])
                    for k in ("P","C","F","K"): meal["macros"][k]+=repl["macros"][k]
                    extra_items.append({"type":"rte","ref":repl,"day":d_i,"meal":m_idx})
                    continue

            if c_pct<0.27 and margin>90 and carb_sides:
                add = next((x for x in sorted(carb_sides, key=lambda x:x["macros"]["K"]) if x["macros"]["K"]<=margin), None)
                if add:
                    m_idx = min(range(len(day["meals"])), key=lambda i: day["meals"][i]["macros"]["K"])
                    meal = day["meals"][m_idx]
                    for k in ("P","C","F","K"): meal["macros"][k]+=add["macros"][k]
                    extra_items.append({"type":"rte","ref":add,"day":d_i,"meal":m_idx})
                    continue

            break
        day["total_protein"]=sum(m["macros"]["P"] for m in day["meals"])
        day["total_calories"]=sum(m["macros"]["K"] for m in day["meals"])
    return plan_days, extra_items

# ---------------- groceries ----------------
def groceries_from_plan(base_items, extras, household=1):
    by_aisle=defaultdict(list); csv_rows=[]; queries=[]
    counter={}
    def add(name, aisle, package, price, P, K, query):
        key=(name,aisle,package)
        counter[key]=counter.get(key,0)+household
        queries.append(query)

    for ch in base_items:
        if ch["type"]=="rte":
            r=ch["ref"]; add(r["name"], r["aisle"], r["package"], r["price"], r["macros"]["P"], r["macros"]["K"], r.get("insta_query", r["name"]))
        else:
            r=ch["ref"]
            for ing in r["ingredients"][:4]:
                add(f"{ing} ({r['title']})", r.get("aisles",["Center Aisle"])[0], "varies", r["price_per_serv"]/2, r["macros"]["P"], r["macros"]["K"], ing)

    for ex in extras:
        r=ex["ref"]; add(r["name"], r["aisle"], r["package"], r["price"], r["macros"]["P"], r["macros"]["K"], r.get("insta_query", r["name"]))

    total=0.0
    for (name,aisle,package),qty in counter.items():
        price_est=2.0
        total += price_est*max(1,qty/household)
        by_aisle[aisle].append({"name":name,"package":package,"price_estimate":price_est,"instacart_url":instacart_search_url(name)})
        csv_rows.append({"name":name,"aisle":aisle,"qty":qty,"unit":package,"price":price_est,"protein":0,"cals":0})
    return by_aisle, csv_rows, total, "\n".join(queries)

# ---------------- globals for export ----------------
LAST_META={}
LAST_DAYS=[]
LAST_CSV=[]
LAST_GROCERY={}
LAST_BASE=[]
LAST_EXTRAS=[]

# ---------------- routes ----------------
@app.route("/")
def index():
    return render_template("index.html", APP_NAME=config.APP_NAME, BRAND_NAME=config.BRAND_NAME, TERMS_URL=config.TERMS_URL, FAVICON=config.FAVICON, now=datetime.datetime.utcnow())

@app.route("/plan", methods=["POST"])
def plan():
    goal=request.form.get("goal","Fat loss")
    bodyweight=int(request.form.get("bodyweight","185"))
    calories_str=request.form.get("calories","").strip()
    meals_per_day=int(request.form.get("meals_per_day","4"))
    budget=float(request.form.get("budget","150"))
    time_per_cook=int(request.form.get("time_per_cook","10"))
    days=7

    calories=int(calories_str) if calories_str else tdee_from_goal(goal, bodyweight)
    protein_g=max(bodyweight, int(0.40*calories/4))
    fat_g=int(0.30*calories/9)
    carb_g=int(0.30*calories/4)
    target={"calories":calories,"protein_g":protein_g,"fat_g":fat_g,"carb_g":carb_g}

    per_meal_k=int(calories/meals_per_day)
    catalog=load_catalog()

    total_meals=meals_per_day*days
    chosen=choose_items(catalog, total_meals, time_per_cook, per_meal_k)
    days_plan, extras=build_week_plan(chosen, meals_per_day, days, per_meal_k, catalog)
    days_plan, extras=balance_macros_for_week(days_plan, target, catalog, extras)

    # budget enforcement (trim extras by price desc)
    def est_cost(base, exs):
        c=0.0
        for it in base: c+= float(it["ref"]["price"] if it["type"]=="rte" else it["ref"]["price_per_serv"])
        for ex in exs: c+= float(ex["ref"]["price"])
        return c
    cost=est_cost(chosen, extras)
    if cost>budget:
        extras.sort(key=lambda e: float(e["ref"]["price"]), reverse=True)
        for ex in list(extras):
            if cost<=budget: break
            d=ex.get("day",0); m=ex.get("meal",0)
            if d<len(days_plan) and m<len(days_plan[d]["meals"]):
                meal=days_plan[d]["meals"][m]
                for k in ("P","C","F","K"):
                    meal["macros"][k]=max(0, meal["macros"][k]-ex["ref"]["macros"][k])
            cost-=float(ex["ref"]["price"]); extras.remove(ex)
        for d in days_plan:
            d["total_protein"]=sum(m["macros"]["P"] for m in d["meals"])
            d["total_calories"]=sum(m["macros"]["K"] for m in d["meals"])

    grocery, csv_rows, total_cost, queries = groceries_from_plan(chosen, extras, household=1)

    global LAST_META, LAST_DAYS, LAST_CSV, LAST_GROCERY, LAST_BASE, LAST_EXTRAS
    LAST_META={"calories":calories,"protein_g":protein_g,"budget":budget}
    LAST_DAYS=days_plan
    LAST_CSV=csv_rows
    LAST_GROCERY=grocery
    LAST_BASE=chosen
    LAST_EXTRAS=extras

    plan={
        "days":days_plan,"grocery":grocery,"csv_rows":csv_rows,"queries":queries,
        "total_cost":total_cost,"calories":calories,"protein_target":protein_g,"budget":budget
    }
    return render_template("plan.html", plan=plan, APP_NAME=config.APP_NAME, BRAND_NAME=config.BRAND_NAME, TERMS_URL=config.TERMS_URL, FAVICON=config.FAVICON, now=datetime.datetime.utcnow())

@app.route("/export/csv")
def export_csv():
    if not LAST_CSV: return "No plan generated", 400
    import csv
    buf=io.StringIO()
    w=csv.writer(buf)
    w.writerow(["Item","Aisle","Qty","Unit","Est Price","Protein/Serving","Cals/Serving"])
    for r in LAST_CSV:
        w.writerow([r["name"], r["aisle"], r["qty"], r["unit"], r["price"], r["protein"], r["cals"]])
    buf.seek(0)
    return app.response_class(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition":"attachment; filename=grocery.csv"})

@app.route("/export/plan.pdf")
def export_plan_pdf():
    if not LAST_DAYS: return "No plan generated", 400
    buff=io.BytesIO()
    doc=SimpleDocTemplate(buff, pagesize=letter, title="Meal Plan")
    styles=getSampleStyleSheet()
    elems=[Paragraph("ActivBlaze Corporate Cut — 7-Day Plan", styles["Title"]),
           Paragraph(f"Calories/day target: {LAST_META.get('calories')} • Protein target: {LAST_META.get('protein_g')} g • Budget: ${LAST_META.get('budget')}", styles["Normal"]),
           Spacer(1,12)]
    for i, day in enumerate(LAST_DAYS, start=1):
        elems.append(Paragraph(f"Day {i} — {day.get('total_protein',0)} g protein, ~{int(day.get('total_calories',0))} kcal", styles["Heading3"]))
        data=[["Meal","P","C","F","K"]]
        for m in day["meals"]:
            mc=m["macros"]; data.append([m["title"], mc["P"], mc["C"], mc["F"], mc["K"]])
        t=Table(data, repeatRows=1)
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#1f2937')),
                               ('TEXTCOLOR',(0,0),(-1,0),colors.whitesmoke),
                               ('GRID',(0,0),(-1,-1),0.25,colors.grey),
                               ('BACKGROUND',(0,1),(-1,-1),colors.HexColor('#0b1220'))]))
        elems.extend([t, Spacer(1,10)])
    doc.build(elems)
    pdf=buff.getvalue(); buff.close()
    return app.response_class(pdf, mimetype="application/pdf", headers={"Content-Disposition":"attachment; filename=plan.pdf"})

@app.route("/export/grocery.pdf")
def export_grocery_pdf():
    if not LAST_GROCERY: return "No plan generated", 400
    buff=io.BytesIO()
    doc=SimpleDocTemplate(buff, pagesize=letter, title="Grocery List")
    styles=getSampleStyleSheet()
    elems=[Paragraph("ActivBlaze Corporate Cut — Grocery List", styles["Title"]), Spacer(1,10)]
    total=0.0
    for aisle, items in LAST_GROCERY.items():
        elems.append(Paragraph(aisle, styles["Heading3"]))
        data=[["Item","Package","Est Price","Instacart"]]
        for it in items:
            total += float(it.get("price_estimate",0))
            data.append([it["name"], it["package"], f"${it.get('price_estimate',0):.2f}", instacart_search_url(it["name"])])
        t=Table(data, repeatRows=1)
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#1f2937')),
                               ('TEXTCOLOR',(0,0),(-1,0),colors.whitesmoke),
                               ('GRID',(0,0),(-1,-1),0.25,colors.grey),
                               ('BACKGROUND',(0,1),(-1,-1),colors.HexColor('#0b1220'))]))
        elems.extend([t, Spacer(1,6)])
    elems.append(Paragraph(f"Estimated Total: ${total:.2f}", styles["Heading2"]))
    doc.build(elems)
    pdf=buff.getvalue(); buff.close()
    return app.response_class(pdf, mimetype="application/pdf", headers={"Content-Disposition":"attachment; filename=grocery.pdf"})

@app.route("/healthz")
def healthz():
    return "ok", 200

if __name__=="__main__":
    app.run(debug=True, port=5001)
