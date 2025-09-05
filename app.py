import os
from flask import Flask, request, jsonify, render_template

# --- Optional: Gemini ---
USE_GEMINI = bool(os.environ.get("GEMINI_API_KEY"))
if USE_GEMINI:
    import google.generativeai as genai
    genai.configure(api_key=os.environ["GEMINI_API_KEY"])
    GEMINI_MODEL_ID = os.environ.get("GEMINI_MODEL_ID", "gemini-1.5-flash")
    gmodel = genai.GenerativeModel(GEMINI_MODEL_ID)

app = Flask(__name__)

# --- Emission factors (simple/consistent for assignment) ---
EF = {
    "electricity_kwh": 0.82,   # kg CO2e per kWh (example)
    "car_km": 0.18,            # kg CO2e / km (avg small petrol car)
    "bus_km": 0.08,
    "train_km": 0.04,
    "flight_short_km": 0.20,
    "flight_long_km": 0.15,
    "food_meat_days": 3.0,     # kg CO2e / day
    "food_veg_days": 1.6,
    "laptop_hours": 0.04,      # kg CO2e / hour
    "phone_hours": 0.005,
}

# period multipliers to convert a user's input period -> monthly & annual estimates
PERIOD_TO_MONTHS = {"day": 30/1, "week": 4.345, "month": 1.0, "year": 1/12}
PERIOD_TO_YEARS  = {"day": 1/365, "week": 1/52, "month": 1/12, "year": 1.0}

def compute_footprint(payload):
    """
    Compute results for the chosen period AND also normalize to monthly & annual.
    Payload includes:
      period: 'day'|'week'|'month'|'year'
      electricity_kwh
      commute_mode: car|bus|train|none
      commute_km_per_day
      commute_days
      flight_short_km
      flight_long_km
      diet: meat|veg|mixed
      diet_days
      laptop_hours
      phone_hours
    """
    period = (payload.get("period") or "month").lower()
    if period not in PERIOD_TO_MONTHS:
        period = "month"

    e = {}

    # Electricity (kWh per selected period)
    kwh = max(float(payload.get("electricity_kwh", 0)), 0.0)
    e["electricity"] = kwh * EF["electricity_kwh"]

    # Commute
    commute_mode = (payload.get("commute_mode") or "none").lower()
    commute_km = max(float(payload.get("commute_km_per_day", 0)), 0.0)
    commute_days = max(int(payload.get("commute_days", 0)), 0)
    if commute_mode == "car":
        e["commute"] = commute_km * commute_days * EF["car_km"]
    elif commute_mode == "bus":
        e["commute"] = commute_km * commute_days * EF["bus_km"]
    elif commute_mode == "train":
        e["commute"] = commute_km * commute_days * EF["train_km"]
    else:
        e["commute"] = 0.0

    # Flights
    short = max(float(payload.get("flight_short_km", 0)), 0.0)
    long_ = max(float(payload.get("flight_long_km", 0)), 0.0)
    e["flights"] = short * EF["flight_short_km"] + long_ * EF["flight_long_km"]

    # Diet
    diet = (payload.get("diet") or "mixed").lower()
    diet_days = max(int(payload.get("diet_days", 0)), 0)
    if diet == "meat":
        e["diet"] = diet_days * EF["food_meat_days"]
    elif diet == "veg":
        e["diet"] = diet_days * EF["food_veg_days"]
    else:
        e["diet"] = diet_days * ((EF["food_meat_days"] + EF["food_veg_days"]) / 2.0)

    # Devices
    laptop_h = max(float(payload.get("laptop_hours", 0)), 0.0)
    phone_h = max(float(payload.get("phone_hours", 0)), 0.0)
    e["devices"] = laptop_h * EF["laptop_hours"] + phone_h * EF["phone_hours"]

    total_sel = sum(e.values())

    # normalize to monthly & annual from "selected period"
    m_mult = PERIOD_TO_MONTHS[period]
    y_mult = 12 * m_mult
    by_cat_month = {k: v * m_mult for k, v in e.items()}
    by_cat_year  = {k: v * y_mult  for k, v in e.items()}

    return {
        "period": period,
        "by_category": e,                    # selected period
        "total_kgco2e": total_sel,           # selected period
        "monthly": {
            "by_category": by_cat_month,
            "total_kgco2e": sum(by_cat_month.values()),
        },
        "annual": {
            "by_category": by_cat_year,
            "total_kgco2e": sum(by_cat_year.values()),
        }
    }

def fun_equivalents(total_kg_year):
    """
    Some playful equivalents for the annual number (approximate, just for UX).
    """
    # using same EF to stay consistent with app logic
    car_km_equiv = total_kg_year / EF["car_km"]               # km by car
    trees_equiv = total_kg_year / 21.0                        # very rough kg CO2e sequestered per tree-year
    return {
        "car_km": car_km_equiv,
        "trees_year": trees_equiv
    }

def gemini_summary(inputs, results):
    if not USE_GEMINI:
        return None
    period = results["period"]

    prompt = f"""
You are a crisp sustainability coach. The user chose period: {period}.
Explain results briefly and give 4 tailored, practical tips tied to the largest categories.
Keep it professional yet friendly.

INPUTS:
- Electricity (kWh/{period}): {inputs.get('electricity_kwh', 0)}
- Commute: mode={inputs.get('commute_mode','none')}, km/day={inputs.get('commute_km_per_day', 0)}, days={inputs.get('commute_days', 0)} per {period}
- Flights (km/{period}): short={inputs.get('flight_short_km', 0)}, long={inputs.get('flight_long_km', 0)}
- Diet: {inputs.get('diet','mixed')} for {inputs.get('diet_days', 0)} days/{period}
- Devices (hours/{period}): laptop={inputs.get('laptop_hours', 0)}, phone={inputs.get('phone_hours', 0)}

SELECTED-PERIOD RESULTS (kg CO2e):
{results['by_category']}, total={results['total_kgco2e']:.2f}

MONTHLY TOTAL: {results['monthly']['total_kgco2e']:.2f} kg
ANNUAL  TOTAL: {results['annual']['total_kgco2e']:.2f} kg

Rules:
- First paragraph: 1–2 lines summarizing the main contributors.
- Second paragraph: what the numbers imply (selected period vs monthly vs annual).
- Then a numbered list of 4 one-line, prioritized actions (specific and measurable).
- No generic advice. Match tips to the top categories. Do not alter numbers.
"""
    try:
        resp = gmodel.generate_content(prompt)
        return getattr(resp, "text", "").strip() or "Tip generation unavailable."
    except Exception as ex:
        return f"(Gemini error: {ex})"

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/estimate", methods=["POST"])
def estimate():
    data = request.get_json(force=True, silent=True) or {}
    results = compute_footprint(data)
    equivalents = fun_equivalents(results["annual"]["total_kgco2e"])
    summary = gemini_summary(data, results)
    return jsonify({
        "ok": True,
        "results": results,
        "equivalents": equivalents,
        "gemini_summary": summary
    })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
